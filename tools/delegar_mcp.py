"""Servidor MCP de delegação: qualquer cliente MCP (Claude Code, Antigravity, ...) manda uma tarefa
de código para o modelo local (OpenCode + llama-server) sem gastar os próprios tokens de saída.

Genérico de propósito: o servidor não sabe nada do projeto. O cliente manda uma especificação, uma
pasta (repositório git) e um comando de verificação; recebe de volta o relatório para revisar.

Ferramentas
  delegar(...)          dispara a tarefa e devolve um job_id na hora (a execução leva minutos)
  status(job_id, ...)   estado do job; quando termina, o relatório (máx. 120 s por chamada, DELEGAR_MAX_WAIT);
                        no modo conversa, volta na hora com a pergunta do executor
  responder(job_id, ..) responde a pergunta pendente (modo conversa); o executor segue no mesmo ponto
  cancelar(job_id)      mata o executor
  diagnostico(alvo)     passo a passo de uma execução (contexto, leituras, compactação) + linha do tempo do job
  modelos()             modelos do roteador local e qual está carregado na VRAM
  antigravity(...)      manda um prompt a um agente do Antigravity (Gemini) — o caminho cruzado
  antigravity_conversa  metadados de uma conversa do Antigravity

Os jobs ficam em logs/delegar/jobs/<id>.json, então qualquer cópia do servidor enxerga os jobs das
outras (cada cliente MCP sobe a sua). A GPU é protegida por uma trava de arquivo entre processos.

Variáveis de ambiente
  DELEGAR_SEM_ANTIGRAVITY=1   esconde as ferramentas do Antigravity (use no registro DENTRO do
                              Antigravity, para ele não chamar a si mesmo em laço)
  DELEGAR_ROOTS               raízes permitidas como pasta de trabalho (padrão: a pasta do usuário)
  DELEGAR_MAX_WAIT            teto de espera por chamada de status (padrão 120 s)
  DELEGAR_OPENCODE_LOG        nível dos logs do OpenCode por execução (padrão info)

Depuração: cada chamada MCP (argumentos, resposta, duração, erro) vai para logs/delegar/mcp-calls.jsonl;
cada execução deixa, em logs/delegar/, o stream JSON (.jsonl), os logs do OpenCode (.opencode.log) e a
sessão inteira exportada, com raciocínio (.sessao.json).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Annotated

from pydantic import Field

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delegar as core  # noqa: E402
try:
    from live_tap import emit_event as _emit_live
except Exception:
    def _emit_live(*_a, **_kw):  # type: ignore[misc]
        pass

from mcp.server.mcpserver import MCPServer  # noqa: E402


def _tap_rpc(tool_name: str, params: dict, result_text: str, status_str: str = "ok") -> str:
    _emit_live(
        "mcp_rpc",
        "delegar_mcp",
        {
            "request": {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": tool_name, "arguments": params}},
            "response": {"jsonrpc": "2.0", "result": {"content": [{"type": "text", "text": result_text[:1500]}]}},
        },
        model=str(params.get("modelo") or ""),
        status="err" if result_text.startswith("ERRO:") else status_str,
    )
    return result_text

JOBS = core.LOG_DIR / "delegar" / "jobs"
CALLS = core.LOG_DIR / "delegar" / "mcp-calls.jsonl"


def _log_call(entry: dict) -> None:
    """Uma linha por evento de chamada MCP (início e fim). Nunca derruba a ferramenta."""
    try:
        CALLS.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "epoch": round(time.time(), 3),
                 "pid": os.getpid(), "ppid": os.getppid(), **entry}
        with CALLS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def _traced(fn):
    """Registra cada chamada em logs/delegar/mcp-calls.jsonl: argumentos e resposta completos, duração e erro.
    O início vai numa linha própria: em 06/12 um status ficou 310 s sem resposta, e só o par início/fim mostra
    se o servidor recebeu a chamada, quando, e se ela terminou (ver CALLS no diagnóstico)."""
    import functools
    import inspect
    import traceback

    def _start(args: tuple, kwargs: dict) -> tuple[str, float]:
        call = uuid.uuid4().hex[:8]
        bound = inspect.signature(fn).bind_partial(*args, **kwargs).arguments
        _log_call({"event": "inicio", "call": call, "tool": fn.__name__, "args": dict(bound)})
        return call, time.monotonic()

    def _end(call: str, t0: float, out=None, err: BaseException | None = None) -> None:
        e = {"event": "fim", "call": call, "tool": fn.__name__, "elapsed_s": round(time.monotonic() - t0, 2)}
        if err is None:
            e["result"] = out
        else:
            e["error"] = "".join(traceback.format_exception(err))
        _log_call(e)

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            call, t0 = _start(args, kwargs)
            try:
                out = await fn(*args, **kwargs)
            except BaseException as err:
                _end(call, t0, err=err)
                raise
            _end(call, t0, out)
            return out
    else:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            call, t0 = _start(args, kwargs)
            try:
                out = fn(*args, **kwargs)
            except BaseException as err:
                _end(call, t0, err=err)
                raise
            _end(call, t0, out)
            return out
    return wrapper
# O Antigravity corta chamadas MCP em 180 s (06/12: status com 240 s morreu em 3m0s); 120 s voltou em ~2m01s.
# DELEGAR_MAX_WAIT muda o teto para um cliente com outro limite.
MAX_WAIT = int(os.environ.get("DELEGAR_MAX_WAIT", "120"))
RECOMMENDED_WAIT = min(90, MAX_WAIT)  # aguardar recomendado por chamada de status
ANTIGRAVITY = os.environ.get("DELEGAR_SEM_ANTIGRAVITY") != "1"
AG_DIR = Path.home() / ".gemini" / "antigravity"
AG_AGENTAPI = AG_DIR / "bin" / "agentapi.bat"

# 06/12: estas instruções são tudo o que um cliente MCP (Antigravity, Codex) lê sobre o método; a skill
# ~/.claude/skills/delegar só chega ao Claude Code. Por isso o molde da especificação está aqui também.
# Evidência: logs/delegar-uso-real-20261206/RESULTADO.md.
mcp = MCPServer("delegar", instructions=(
    "Delegação de tarefas de código a um modelo local (git worktree isolado, guarda de EOL, auditoria de testes "
    "originais). Modelos (parâmetro modelo, apelido, radiance/<id> ou llama-local/<preset>): 'qwen' (padrão, Qwen 4 "
    "35B-A3B oficial com MTP no Radiance, 256K, ~70-80 t/s). No router do llama.cpp: 'abl' ou 'inkling' (Inkling 2 "
    "Mini abliterated, 128K, mais lento). O roteador troca (porta 8090) liga o servidor certo sozinho; a troca leva ~30 s. Sufixo #esforço opcional no Qwen 4: "
    "off/low/high/xhigh (ex.: 'qwen#low').\n\n"
    "O EXECUTOR: capaz (lê, usa grep, roda testes e edita sozinho), mas não vê a sua conversa e cumpre a "
    "especificação ao pé da letra: todo número ou condição que você escrever vira regra dura. Ele tem 40 passos. "
    "Ele planeja antes de editar e o raciocínio de cada passo fica no contexto.\n\n"
    "QUANDO DELEGAR: o 'como' já está decidido, existe um comando que prova o resultado em segundos e a "
    "especificação sai menor que o código. Se você se pegar ditando código, escreva você.\n\n"
    "ESCOPO E CONTEXTO: uma tarefa por delegação, com 1 a 3 arquivos para alterar (máx. 4; o script avisa acima "
    "disso). Em 06/12, as tarefas de 2 e 3 arquivos fecharam com 48K a 53K de contexto; as de 5 e 8 esgotaram os 40 "
    "passos sem editar. Some o tamanho do que ele vai precisar ler: se passar de ~50K tokens (~175 mil caracteres), "
    "fatie. Perto de 111K o OpenCode compacta a conversa e o executor perde o fio. O 256K adia a compactação, mas "
    "não aumenta os passos e deixa o prefill mais lento: use só quando uma tarefa pequena precisa de leitura grande. "
    "Nomeie os símbolos (funções, rotas, ids) que importam; ele acha as linhas com grep.\n\n"
    "ANTES DE ESCREVER: (1) rode a verificação no estado atual e anote quantos passam e quais falham; (2) confira "
    "cada regra da especificação contra os testes existentes; (3) confirme que cada teste novo que você pede é "
    "observável no harness (ex.: não peça para testar um laço que o harness não executa).\n\n"
    "MOLDE DA ESPECIFICAÇÃO (apague a seção que não se aplica):\n"
    "# Tarefa: <uma linha>\n"
    "## Por quê — o problema e o resultado que o usuário quer (é o que o executor usa quando o texto não cobre um caso)\n"
    "## Arquivos — '- alterar: <caminho> (<o que muda>)', '- criar: <caminho>', '- não tocar: <...>' (obrigatória: "
    "o script tira daqui o escopo)\n"
    "## Comportamento — comportamento observável e contrato público (assinaturas, formatos, erros). Número só quando "
    "é requisito; palpite vira 'ponto de partida, ajuste se um teste exigir'.\n"
    "## Restrições conhecidas — testes que limitam a solução, invariantes, armadilhas\n"
    "## Se houver conflito — qual vence (ex.: 'testes existentes > números desta especificação')\n"
    "## Decida você — o que fica a critério dele\n"
    "## Pronto quando — o comando de verificação, o estado de partida ('hoje: 11 passam, 2 falham: X e Y') e os "
    "testes novos\n\n"
    "Sempre passe 'verificacao' (.venv/Scripts/python.exe relativo é resolvido a partir do repositório, porque o "
    "worktree não tem o .venv). Para o executor poder te perguntar no meio do trabalho em vez de parar, use "
    "conversa=True e responda com responder.\n\n"
    f"ESPERA: depois de delegar, chame status(job_id, aguardar_segundos={RECOMMENDED_WAIT}) (máx. {MAX_WAIT} s "
    "por chamada, abaixo do corte de 3 min de alguns clientes). Se o seu cliente tiver timer ou agendamento, "
    "você pode usá-lo em vez de chamar status em série. No modo conversa, o status volta na hora com a pergunta.\n\n"
    "DEPOIS: leia o relatório e o diff (git diff). Um OK com '(VERIFICAÇÃO NÃO RODOU)' ou '(VERIFICAÇÃO FALHOU)' "
    "não está pronto. BLOQUEADO é o caminho barato: a pergunta está em NOTAS; responda com uma regra curta numa "
    "volta delegar(..., sessao=<sessão do relatório>), em vez de assumir a tarefa. Para corrigir, mande só o erro "
    "na mesma sessão. Depois de 2 voltas de correção sem acerto, escreva você. Para depurar uma delegação, veja "
    "a ferramenta diagnostico."
))


# ---------------------------------------------------------------- jobs (em disco)

def _job_path(job_id: str) -> Path:
    if not job_id.isalnum():
        raise ValueError("job_id inválido")
    return JOBS / f"{job_id}.json"


def _save(job: dict) -> None:
    JOBS.mkdir(parents=True, exist_ok=True)
    tmp = _job_path(job["id"]).with_suffix(".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
    # No Windows o replace falha ("Acesso negado") se outro leitor (status de outro cliente, antivírus) segura o
    # destino naquele instante; sem as novas tentativas a exceção derrubava a thread do job.
    for attempt in range(20):
        try:
            os.replace(tmp, _job_path(job["id"]))
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05 * (attempt + 1))


def _load(job_id: str) -> dict | None:
    p = _job_path(job_id)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _run_job(job: dict) -> None:
    def on_state(state: str, data: dict) -> None:
        job.update(state=state, updated=time.time(), **data)
        # linha do tempo do job: o estado atual sobrescreve o anterior, a lista guarda a sequência
        job.setdefault("events", []).append({"t": round(time.time(), 1), "state": state,
                                             **{k: v for k, v in data.items() if k != "pergunta"}})
        _save(job)

    try:
        if job.get("mode") == "consulta":
            r = core.consult(job["spec"], job["workdir"], job["session"], job["model"], job["title"],
                             job["timeout"], on_state=on_state)
        else:
            r = core.delegate(job["spec"], job["workdir"], job["verify"], job["session"],
                              job["model"], job["title"], job["timeout"], on_state=on_state,
                              lock_tests=job.get("lock_tests", False),
                              conversa=job["id"] if job.get("conversa") else None)
        job.update(state="concluido", result=r, report=core.format_report(r))
    except core.DelegarError as e:
        job.update(state="erro", error=str(e))
    except Exception as e:  # noqa: BLE001 — o job precisa terminar com estado, nunca sumir
        job.update(state="erro", error=f"{type(e).__name__}: {e}")
    job["updated"] = time.time()
    _save(job)


def _describe(job: dict) -> str:
    el = round(time.time() - job["created"])
    head = f"job {job['id']} · estado: {job['state']} · {el} s desde a criação · pasta: {job['workdir']}"
    if job["state"] == "concluido":
        return head + "\n\n" + job["report"]
    if job["state"] == "erro":
        return head + "\nERRO: " + job["error"]
    if job["state"] == "cancelado":
        return head + "\n(cancelado)"
    if job["state"] == "pergunta" and job.get("pergunta"):
        return (head + "\n\n" + core.format_pergunta(job["pergunta"], job["id"])
                + f"\n\nResponda com responder(job_id='{job['id']}', resposta=...). Uma regra de prioridade curta "
                  "(\"testes existentes valem mais que os números da especificação\") costuma bastar. Depois, "
                  "volte a chamar status.")
    tip = {"fila": "outra delegação está usando a GPU; este job espera a vez.",
           "executando": "o modelo local está trabalhando.",
           "destravando": "o executor travou num passo sem ação; a sessão foi retomada pedindo a dúvida "
                          "em forma de pergunta (se vier BLOQUEADO, responda e delegue com a mesma sessão).",
           "verificando": "o executor terminou; rodando o comando de verificação."}.get(job["state"], "")
    return (f"{head}\n{tip}\nChame status de novo com aguardar_segundos={RECOMMENDED_WAIT} (máx. {MAX_WAIT} s), "
            "ou use o timer do seu cliente, se ele tiver.")


# ---------------------------------------------------------------- ferramentas de delegação

@mcp.tool()
@_traced
def delegar(
    especificacao: Annotated[str, Field(description=(
        "Especificação no molde das instruções do servidor: Por quê, Arquivos (1 a 3 para alterar), "
        "Comportamento, Restrições conhecidas, Se houver conflito, Decida você e Pronto quando (com o estado "
        "de partida da verificação)."))],
    pasta: Annotated[str | None, Field(description=(
        "Caminho absoluto do repositório git onde o executor trabalha. Vazio = a pasta do projeto "
        "onde este servidor foi iniciado pelo cliente."))] = None,
    verificacao: Annotated[str | None, Field(description=(
        "Comando que prova que está pronto, rodado na pasta depois do executor "
        "(ex.: '.venv/Scripts/python -m unittest tests.test_x'). Fortemente recomendado."))] = None,
    sessao: Annotated[str | None, Field(description=(
        "ID de sessão (ses_...) de um relatório anterior, para uma volta de correção com o contexto mantido."))] = None,
    modelo: Annotated[str | None, Field(description=(
        "Apelido (" + ", ".join(core.MODEL_ALIASES) + "), radiance/<id> ou llama-local/<id> (veja a ferramenta "
        f"modelos); sufixo #esforço opcional (ex.: 'qwen#low'). Padrão: {core.DEFAULT_MODEL}."))] = None,
    titulo: Annotated[str | None, Field(description="Título curto da sessão no OpenCode.")] = None,
    timeout_segundos: Annotated[int, Field(ge=60, le=7200, description="Limite da execução.")] = 1800,
    travar_testes: Annotated[bool, Field(description=(
        "Se True, falha e não aplica no repo principal caso o executor altere testes pré-existentes e a "
        "versão original falhe na verificação."))] = False,
    conversa: Annotated[bool, Field(description=(
        "Se True, o executor pode te perguntar no meio da tarefa em vez de parar com BLOQUEADO: status "
        "volta na hora com a pergunta e você responde com responder. Ele espera até 10 min por resposta."))] = False,
) -> str:
    """Delega uma tarefa de código ao modelo local. Devolve um job_id na hora; acompanhe com status."""
    try:
        workdir = str(core.check_workdir(pasta or os.getcwd()))
    except core.DelegarError as e:
        return f"ERRO: {e}"
    job = {"id": uuid.uuid4().hex[:10], "state": "criado", "created": time.time(), "updated": time.time(),
           "spec": especificacao, "workdir": workdir, "verify": verificacao, "session": sessao,
           "model": core.resolve_model(modelo), "title": titulo or "delegar-mcp",
           "timeout": timeout_segundos, "lock_tests": travar_testes, "conversa": conversa,
           "server_pid": os.getpid()}
    _save(job)
    threading.Thread(target=_run_job, args=(job,), daemon=True, name=f"job-{job['id']}").start()
    out = (f"job_id: {job['id']}\nDisparado em {workdir} com {job['model']}"
           + (" (modo conversa: o status volta na hora se ele perguntar)" if conversa else "") + ". "
           f"Acompanhe com status(job_id='{job['id']}', aguardar_segundos={RECOMMENDED_WAIT}) (máx. {MAX_WAIT} s), "
           "ou use o timer do seu cliente, se ele tiver.")
    return _tap_rpc("delegar", {"pasta": workdir, "modelo": job["model"], "titulo": job["title"], "spec": especificacao[:300]}, out)


@mcp.tool()
@_traced
def consultar(
    pergunta: Annotated[str, Field(description=(
        "Pergunta fechada: o que responder, onde olhar (caminhos exatos, inclusive fora da pasta) e o "
        "formato da resposta. O leitor não edita nada e cita arquivo:linha."))],
    pasta: Annotated[str | None, Field(description=(
        "Pasta de trabalho (não precisa ser git). Vazio = a pasta onde este servidor foi iniciado."))] = None,
    sessao: Annotated[str | None, Field(description="ID de sessão (ses_...) para uma pergunta de seguimento.")] = None,
    modelo: Annotated[str | None, Field(description=(
        "Apelido (" + ", ".join(core.MODEL_ALIASES) + "), radiance/<id> ou llama-local/<id>; sufixo #esforço opcional. "
        f"Padrão: {core.DEFAULT_MODEL}."))] = None,
    timeout_segundos: Annotated[int, Field(ge=60, le=1800, description="Limite da execução.")] = 900,
) -> str:
    """Pede ao modelo local uma leitura com resumo (logs, hashes, configs), sem editar. Devolve um job_id; acompanhe com status."""
    try:
        workdir = str(core.check_workdir(pasta or os.getcwd(), require_git=False))
    except core.DelegarError as e:
        return f"ERRO: {e}"
    job = {"id": uuid.uuid4().hex[:10], "state": "criado", "created": time.time(), "updated": time.time(),
           "mode": "consulta", "spec": pergunta, "workdir": workdir, "verify": None, "session": sessao,
           "model": core.resolve_model(modelo), "title": "consulta-mcp",
           "timeout": timeout_segundos, "server_pid": os.getpid()}
    _save(job)
    threading.Thread(target=_run_job, args=(job,), daemon=True, name=f"job-{job['id']}").start()
    out = (f"job_id: {job['id']}\nConsulta disparada em {workdir} com {job['model']}. "
           f"Acompanhe com status(job_id='{job['id']}', aguardar_segundos={RECOMMENDED_WAIT}) (máx. {MAX_WAIT} s), "
           "ou use o timer do seu cliente, se ele tiver.")
    return _tap_rpc("consultar", {"pasta": workdir, "modelo": job["model"], "pergunta": pergunta[:300]}, out)


@mcp.tool()
@_traced
async def status(
    job_id: Annotated[str, Field(description="O job_id devolvido por delegar.")],
    aguardar_segundos: Annotated[int, Field(ge=0, le=MAX_WAIT, description=(
        f"Espera até o job terminar, no máximo {MAX_WAIT} s (recomendado {RECOMMENDED_WAIT}; 0 = responde já)."))] = 0,
) -> str:
    """Estado de um job de delegação. Quando concluído, devolve o relatório completo para revisão."""
    deadline = time.monotonic() + aguardar_segundos
    while True:
        job = _load(job_id)
        if job is None:
            return f"ERRO: job {job_id} não existe."
        if job["state"] in ("concluido", "erro", "cancelado", "pergunta") or time.monotonic() >= deadline:
            return _tap_rpc("status", {"job_id": job_id, "aguardar_segundos": aguardar_segundos}, _describe(job))
        await asyncio.sleep(3)


@mcp.tool()
@_traced
def responder(
    job_id: Annotated[str, Field(description="O job_id (modo conversa) com pergunta pendente.")],
    resposta: Annotated[str, Field(description=(
        "A resposta ao executor. Prefira uma decisão ou regra de prioridade, em poucas linhas; ele segue a "
        "tarefa no mesmo ponto com isso."))],
) -> str:
    """Responde a pergunta pendente de um job em modo conversa. Depois, acompanhe com status."""
    job = _load(job_id)
    if job is None:
        return f"ERRO: job {job_id} não existe."
    if not job.get("conversa"):
        return f"ERRO: o job {job_id} não está em modo conversa."
    out = core.conversa_responder(core.conversa_dir(job_id), resposta)
    if not out.startswith("ERRO") and job["state"] == "pergunta":
        job.update(state="executando", pergunta=None, updated=time.time())  # status não devolve a mesma pergunta
        _save(job)
    return _tap_rpc("responder", {"job_id": job_id, "resposta": resposta[:300]}, out)


@mcp.tool()
@_traced
def cancelar(job_id: Annotated[str, Field(description="O job_id a cancelar.")]) -> str:
    """Mata o executor de um job em andamento (a árvore de processos do opencode)."""
    job = _load(job_id)
    if job is None:
        return f"ERRO: job {job_id} não existe."
    if job["state"] in ("concluido", "erro", "cancelado"):
        return f"job {job_id} já terminou ({job['state']})."
    pid = job.get("pid")
    if pid:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    job.update(state="cancelado", updated=time.time())
    _save(job)
    out = (f"job {job_id} cancelado. Arquivos que ele já tinha alterado continuam alterados em "
           f"{job['workdir']}: confira com git status.")
    return _tap_rpc("cancelar", {"job_id": job_id}, out)


@mcp.tool()
@_traced
def diagnostico(
    alvo: Annotated[str, Field(description=(
        "job_id de uma delegação ou consulta, ou um id de sessão do OpenCode (ses_...)."))],
) -> str:
    """Passo a passo de uma execução: contexto e saída por passo, raciocínio, cada leitura (inteira ou por
    trecho), edições, compactações e como terminou, mais a linha do tempo do job e as chamadas MCP dele. Use
    quando um relatório vier SEM RELATÓRIO, BLOQUEADO, TRAVOU ou FALHOU, antes de concluir a causa."""
    parts: list[str] = []
    target = alvo
    job = None
    if not alvo.startswith("ses_"):
        try:
            job = _load(alvo)
        except ValueError:
            job = None
        if job is None:
            return _tap_rpc("diagnostico", {"alvo": alvo}, f"ERRO: {alvo} não é job_id conhecido nem ses_...")
        r = job.get("result") or {}
        target = r.get("session_export") or r.get("session") or r.get("raw_log") or ""
        t0 = job["created"]
        parts.append(f"job {job['id']} · estado {job['state']} · modelo {job['model']}")
        parts += [f"  +{e['t'] - t0:7.1f} s  {e['state']}" + (f" (pid {e['pid']})" if e.get("pid") else "")
                  for e in job.get("events", [])]
        calls = _calls_for(job["id"])
        if calls:
            parts += ["", "chamadas MCP deste job (início → fim):"] + calls
        if not target:
            parts.append("\n(o job ainda não tem sessão: chame de novo quando terminar)")
            return _tap_rpc("diagnostico", {"alvo": alvo}, "\n".join(parts))
    try:
        parts += ["", core.diagnose_target(target)]
    except (core.DelegarError, OSError, ValueError) as e:
        parts.append(f"\nERRO no passo a passo: {e}")
    return _tap_rpc("diagnostico", {"alvo": alvo}, "\n".join(parts))


def _calls_for(job_id: str, limit: int = 40) -> list[str]:
    """Pares início/fim de mcp-calls.jsonl que citam o job. Um início sem fim é uma chamada que não voltou."""
    if not CALLS.exists():
        return []
    starts: dict[str, dict] = {}
    out: list[str] = []
    for line in CALLS.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("event") == "inicio" and e.get("tool") != "diagnostico" \
                and job_id in json.dumps(e.get("args"), ensure_ascii=False):
            starts[e["call"]] = e
        elif e.get("event") == "fim" and e.get("call") in starts:
            s = starts.pop(e["call"])
            out.append(f"  {s['ts']} {s['tool']}({_short_args(s['args'])}) → {e['elapsed_s']} s"
                       + (" ERRO" if e.get("error") else ""))
        elif e.get("event") == "fim" and e.get("tool") == "delegar" and job_id in str(e.get("result", "")):
            out.append(f"  {e['ts']} delegar → {e['elapsed_s']} s")
    out += [f"  {s['ts']} {s['tool']}({_short_args(s['args'])}) → SEM RESPOSTA (servidor caiu ou ainda esperando)"
            for s in starts.values()]
    return out[-limit:]


def _short_args(args: dict) -> str:
    return ", ".join(f"{k}={str(v)[:30]!s}" for k, v in (args or {}).items() if k != "especificacao")


@mcp.tool()
@_traced
def modelos() -> str:
    """Lista os modelos dos servidores locais: o Radiance (porta 8000, o padrão) e o router do llama.cpp (porta
    8080). Os dois não cabem juntos na VRAM: o roteador troca (porta 8090) alterna. Mostra o estado de cada um."""
    lines = []

    def add(full: str, st: str) -> None:
        alias = [a for a, v in core.MODEL_ALIASES.items() if v == full and "-" not in a] or \
                [a for a, v in core.MODEL_ALIASES.items() if v == full]
        lines.append(f"{full}  [{st}]" + (f"  apelido: {alias[0]}" if alias else "")
                     + ("  (padrão)" if full == core.DEFAULT_MODEL else ""))

    for prefix, url, state in (("radiance", core.RADIANCE_URL, lambda m: m.get("state", "?")),
                               ("llama-local", core.ROUTER_URL,
                                lambda m: (m.get("status") or {}).get("value", "?"))):
        try:
            with urllib.request.urlopen(f"{url}/v1/models", timeout=5) as r:
                data = json.load(r)["data"]
        except OSError as e:
            lines.append(f"{prefix}: fora do ar em {url} ({type(e).__name__})")
            continue
        for m in data:
            add(f"{prefix}/{m['id']}", state(m))
    return _tap_rpc("modelos", {}, "\n".join(lines))


# ---------------------------------------------------------------- Antigravity (caminho cruzado)

def _pid_alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                         capture_output=True, text=True, errors="replace").stdout
    return f'"{pid}"' in out


def _antigravity_env() -> dict[str, str]:
    """O agentapi só fala com um Antigravity aberto. O app grava a porta e o token CSRF do seu
    servidor de linguagem em ~/.gemini/antigravity/daemon/hub_<porta>.json; pegamos o vivo mais novo."""
    hubs = sorted((AG_DIR / "daemon").glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for h in hubs:
        info = json.loads(h.read_text(encoding="utf-8"))
        if _pid_alive(int(info["pid"])):
            env = dict(os.environ)
            fmt = os.environ.get("DELEGAR_AG_ADDRESS", "127.0.0.1:{httpPort}")
            env["ANTIGRAVITY_LS_ADDRESS"] = fmt.format(**info)
            env["ANTIGRAVITY_CSRF_TOKEN"] = info["csrfToken"]
            return env
    raise RuntimeError("Antigravity não está aberto (nenhum hub vivo em ~/.gemini/antigravity/daemon). "
                       "Abra o Antigravity e tente de novo.")


def _agentapi(*args: str, timeout: int = 120) -> str:
    try:
        env = _antigravity_env()
    except RuntimeError as e:
        return f"ERRO: {e}"
    r = subprocess.run(["cmd", "/c", str(AG_AGENTAPI), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env, timeout=timeout, stdin=subprocess.DEVNULL)
    return (r.stdout + r.stderr).strip() or f"(agentapi saiu com {r.returncode} sem texto)"


def _pb_strings(b: bytes, path: tuple = (), depth: int = 0) -> list[tuple[tuple, str]] | None:
    """Decodificador protobuf genérico (sem schema): devolve (caminho de campos, texto) de cada
    string. Devolve None se o blob não for protobuf válido (aí ele é tratado como string)."""
    def varint(i: int) -> tuple[int, int]:
        r = s = 0
        while True:
            x = b[i]; i += 1; r |= (x & 0x7F) << s; s += 7
            if x < 0x80:
                return r, i
    out, i = [], 0
    try:
        while i < len(b):
            key, i = varint(i)
            f, wt = key >> 3, key & 7
            if f == 0:
                return None
            if wt == 0:
                _, i = varint(i)
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            elif wt == 2:
                n, i = varint(i)
                chunk = b[i:i + n]; i += n
                sub = _pb_strings(chunk, path + (f,), depth + 1) if depth < 12 else None
                if sub:
                    out.extend(sub)
                else:
                    try:
                        out.append((path + (f,), chunk.decode("utf-8")))
                    except UnicodeDecodeError:
                        pass
            else:
                return None
    except IndexError:
        return None
    return out


AG_USER_STEP, AG_REPLY_STEP, AG_STEP_DONE = 14, 15, 3


def _ag_reply(conversa: str) -> tuple[bool, list[str]]:
    """Lê as respostas do agente direto do SQLite da conversa (só leitura). O agentapi não devolve
    o texto; ele fica em ~/.gemini/antigravity/conversations/<id>.db, tabela steps, em protobuf:
    passo tipo 15 = resposta do agente, texto no campo 20.1. Formato interno, sem documentação:
    pode quebrar numa atualização do Antigravity. Devolve (terminou, respostas desde a última pergunta)."""
    import sqlite3
    db = AG_DIR / "conversations" / f"{conversa}.db"
    if not db.exists():
        return False, []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("select step_type, status, step_payload from steps order by idx").fetchall()
    finally:
        con.close()
    last_user = max((i for i, r in enumerate(rows) if r[0] == AG_USER_STEP), default=-1)
    replies, done = [], False
    for st, status, payload in rows[last_user + 1:]:
        if st == AG_REPLY_STEP and payload:
            txt = [s for p, s in (_pb_strings(payload) or []) if p == (20, 1)]
            if txt:
                replies.append(txt[0])
                done = status == AG_STEP_DONE
    return done, replies


async def _ag_wait(conversa: str, wait: int) -> str:
    deadline = time.monotonic() + wait
    while True:
        done, replies = _ag_reply(conversa)
        if done or time.monotonic() >= deadline:
            state = "concluída" if done else "em andamento (chame antigravity_conversa para esperar mais)"
            body = "\n\n".join(replies) if replies else "(sem resposta ainda)"
            return f"conversa: {conversa} · {state}\n\n{body}"
        await asyncio.sleep(3)


if ANTIGRAVITY:
    @mcp.tool()
    @_traced
    async def antigravity(
        prompt: Annotated[str, Field(description="O pedido ao agente do Antigravity (Gemini).")],
        modelo: Annotated[str, Field(description="flash_lite, flash, pro ou um model_id.")] = "flash",
        conversa: Annotated[str | None, Field(description=(
            "ID de uma conversa existente para continuar; vazio cria uma nova."))] = None,
        titulo: Annotated[str | None, Field(description="Título da conversa nova.")] = None,
        aguardar_segundos: Annotated[int, Field(ge=0, le=MAX_WAIT, description=(
            "Espera a resposta por até isso; 0 devolve só o ID da conversa."))] = 120,
    ) -> str:
        """Manda um prompt a um agente do Antigravity (Gemini) e devolve a resposta. Precisa do app
        aberto; usa a cota Google do usuário, não a GPU local. A conversa não tem workspace aberto:
        cite caminhos absolutos se o pedido envolver arquivos."""
        if conversa:
            out = _agentapi("send-message", conversa, prompt)
        else:
            args = ["new-conversation", f"--model={modelo}"]
            if titulo:
                args.append(f"--title={titulo}")
            out = _agentapi(*args, prompt)
            try:
                conversa = json.loads(out)["response"]["newConversation"]["conversationId"]
            except (ValueError, KeyError, TypeError):
                return out  # erro do agentapi (ex.: app fechado): devolve como veio
        if out.startswith("ERRO"):
            return out
        if aguardar_segundos == 0:
            return f"conversa: {conversa} (disparada; leia com antigravity_conversa)"
        await asyncio.sleep(2)  # o agente leva um instante para registrar a pergunta nova
        return await _ag_wait(conversa, aguardar_segundos)

    @mcp.tool()
    @_traced
    async def antigravity_conversa(
        conversa: Annotated[str, Field(description="ID da conversa.")],
        aguardar_segundos: Annotated[int, Field(ge=0, le=MAX_WAIT)] = 0,
    ) -> str:
        """Respostas do agente do Antigravity desde a última pergunta (espera até terminar, se pedido)."""
        return await _ag_wait(conversa, aguardar_segundos)


if __name__ == "__main__":
    mcp.run(transport="stdio")
