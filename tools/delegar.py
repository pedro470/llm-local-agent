"""Delega uma tarefa de código ao modelo local (OpenCode + llama-server) e devolve um relatório curto.

Núcleo usado por dois clientes:
  - a skill /delegar do Claude Code, pela linha de comando (main);
  - o servidor MCP tools/delegar_mcp.py (Claude Code, Antigravity, qualquer cliente MCP), por delegate().

Fluxo: o arquiteto escreve a especificação; delegate() a entrega ao agente `delegado` do OpenCode
(~/.config/opencode/agents/delegado.md, com a cerca de permissões), espera, roda a verificação por
conta própria (não confia no relatório do modelo) e devolve o necessário para a revisão: arquivos
mexidos, diff --stat, resultado do teste e o relatório final do executor.

Uso (da raiz do projeto):
    .venv/Scripts/python tools/delegar.py SPEC.md --verify ".venv/Scripts/python -m unittest ..."
    .venv/Scripts/python tools/delegar.py SPEC.md --session ses_xxx      # volta de correção
    .venv/Scripts/python tools/delegar.py SPEC.md --workdir C:/outro/repo

Cada execução grava o fluxo bruto em logs/delegar/<carimbo>.jsonl e uma linha de métrica em
logs/delegar.jsonl (deste repositório, qualquer que seja a pasta de trabalho).

Travas (para todos os clientes): a especificação precisa declarar o escopo na seção `## Arquivos`
(`- criar:` / `- alterar:`; a volta de correção herda o da sessão); arquivo mexido fora dele sai no
relatório e dá código 4; cada sessão aceita até MAX_ROUNDS execuções (--forcar passa do limite).
Códigos: 0 ok · 1 verificação falhou · 2 pré-condição ou trava · 3 timeout/OpenCode · 4 fora do escopo/conflito · 5 testes originais falharam (--travar-testes).

Modo consulta (--consulta): o arquivo traz uma pergunta; o agente `consulta` do OpenCode lê sem editar
e responde com fontes. Aceita pasta sem git. Códigos: 0 OK · 1 INCONCLUSIVO · 2 pré-condição · 3 timeout.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import fnmatch
import hashlib
import json
import msvcrt
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections import Counter, deque
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

HOME_REPO = Path(__file__).resolve().parent.parent
LOG_DIR = HOME_REPO / "logs"
DEFAULT_CLI = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/ai.opencode.desktop/resources/opencode-cli.exe"
OPENCODE_CLI = Path(os.environ.get("OPENCODE_CLI", DEFAULT_CLI))
ROUTER_URL = os.environ.get("DELEGAR_ROUTER_URL", "http://127.0.0.1:8080")
# 05/12/2026: Qwen 3.8 27B e Cyber-Tiel saíram do disco. Ficam o Qwen 4 35B-A3B (normal e abliterated, 128K e
# 256K) e o Inkling. Padrão: Qwen 4 normal 128K. LIGHT_MODEL e QWEN_MODEL ficam como aliases do padrão.
DEFAULT_MODEL = "llama-local/qwen4-35b-128k"
LIGHT_MODEL = DEFAULT_MODEL
QWEN_MODEL = DEFAULT_MODEL
# Apelidos aceitos pela CLI e pelo MCP (além do nome completo llama-local/<preset>). Sufixo #<esforço> passa adiante
# (ex.: abl#low); o Qwen 4 aceita off/low/high/xhigh, e o padrão do opencode.json é high.
MODEL_ALIASES = {
    "normal": "llama-local/qwen4-35b-128k",
    "normal-128k": "llama-local/qwen4-35b-128k",
    "normal-256k": "llama-local/qwen4-35b-256k",
    "abl": "llama-local/qwen4-35b-abl-128k",
    "abl-128k": "llama-local/qwen4-35b-abl-128k",
    "abl-256k": "llama-local/qwen4-35b-abl-256k",
    "inkling": "llama-local/inkling2-mini-unbound-v31",
}


def resolve_model(name: str | None) -> str:
    """Apelido ou preset -> llama-local/<preset>[#esforço]. Vazio = padrão."""
    if not name:
        return DEFAULT_MODEL
    base, sep, variant = name.strip().partition("#")
    if base in MODEL_ALIASES:
        base = MODEL_ALIASES[base]
    elif not base.startswith("llama-local/"):
        base = f"llama-local/{base}"
    return base + (sep + variant if variant else "")
ARGV_LIMIT = 20_000  # acima disso a especificação vai como anexo (--file), longe do limite de 32k do Windows
# Raízes onde a delegação pode escrever (separadas por ;). Padrão: a pasta do usuário.
ALLOWED_ROOTS = [Path(p).resolve() for p in
                 os.environ.get("DELEGAR_ROOTS", os.environ.get("USERPROFILE", str(Path.home()))).split(";") if p]
# Travas que antes eram só texto na skill (valem para qualquer cliente: CLI, MCP, Codex, Antigravity).
MAX_ROUNDS = 3        # 1 execução + 2 voltas de correção por sessão; depois disso o arquiteto assume
SPEC_WARN_LINES = 60  # acima disso a especificação provavelmente está do tamanho do código

# 05/12/2026: modo conversa (opt-in, --conversa ID). O executor ganha a ferramenta arquiteto_perguntar
# (tools/arquiteto_mcp.py, injetada por OPENCODE_CONFIG_CONTENT, sem tocar no opencode.json global) e o agente
# delegado-conversa. A pergunta bloqueia o passo até o arquiteto responder; a tarefa segue no mesmo ponto.
CONV_DIR = LOG_DIR / "delegar" / "conversa"
ARQUITETO_MCP = Path(__file__).resolve().parent / "arquiteto_mcp.py"
CONV_AGENT = "delegado-conversa"
CONV_MAX_PERGUNTAS = 3
# Espera máxima por resposta: 600 s foi o testado no spike (OpenCode 2.4.2) e fica abaixo dos 900 s do sleep-idle do
# roteador, que descarregaria o modelo e o cache.
CONV_ESPERA_S = 600


class DelegarError(Exception):
    """Pré-condição não atendida (pasta, roteador, CLI). A mensagem vai direto ao arquiteto."""


# ---------------------------------------------------------------- pré-condições

def router_ok() -> bool:
    try:
        with urllib.request.urlopen(f"{ROUTER_URL}/health", timeout=5) as r:
            return r.status == 200
    except OSError:
        return False


def git(workdir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=workdir, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)


def check_workdir(path: str | Path, require_git: bool = True) -> Path:
    """A pasta precisa estar dentro de uma raiz permitida e, para edição, ser um repositório git:
    o git é a rede de segurança (tudo o que o executor fizer é revisável e reversível). A consulta
    não edita (o agente `consulta` nega edição) e aceita qualquer pasta."""
    p = Path(path).resolve()
    if not p.is_dir():
        raise DelegarError(f"pasta não existe: {p}")
    if not any(p == r or r in p.parents for r in ALLOWED_ROOTS):
        raise DelegarError(f"pasta fora das raízes permitidas ({'; '.join(map(str, ALLOWED_ROOTS))}): {p}")
    if p in ALLOWED_ROOTS:
        raise DelegarError(f"a raiz inteira não pode ser pasta de trabalho, aponte para o repositório: {p}")
    r = git(p, "rev-parse", "--show-toplevel")
    if r.returncode != 0:
        if not require_git:
            return p
        raise DelegarError(f"não é um repositório git (sem git não há como revisar nem reverter): {p}")
    return Path(r.stdout.strip()).resolve() if require_git else p


def preflight(workdir: str | Path, require_git: bool = True) -> Path:
    if not OPENCODE_CLI.exists():
        raise DelegarError(f"opencode-cli não encontrado em {OPENCODE_CLI} (defina OPENCODE_CLI).")
    root = check_workdir(workdir, require_git)
    if not router_ok():
        raise DelegarError(f"llama-server não responde em {ROUTER_URL}/health. Suba o roteador: "
                           r"C:\Users\plepl\llm\start-opencode-router.cmd (e feche o agent/main.py, "
                           "que usa a mesma porta).")
    return root


# ---------------------------------------------------------------- trava da GPU

@contextlib.contextmanager
def gpu_lock(on_wait: Callable[[], None] | None = None) -> Iterator[None]:
    """Uma delegação por vez na máquina inteira, mesmo entre processos (cada cliente MCP sobe o
    seu servidor). Trava de arquivo do Windows (msvcrt): o SO solta sozinha se o processo morrer."""
    (LOG_DIR / "delegar").mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / "delegar" / "gpu.lock", "a+b") as fh:
        warned = False
        while True:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if on_wait and not warned:
                    on_wait()
                    warned = True
                time.sleep(2)
        try:
            yield
        finally:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


# ---------------------------------------------------------------- git: o que o executor mexeu

def snapshot(workdir: Path) -> dict[str, str]:
    """Arquivo sujo -> hash do conteúdo. Separa o que o executor mexeu do que já estava sujo."""
    snap = {}
    for line in git(workdir, "status", "--porcelain", "--untracked-files=all").stdout.splitlines():
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        p = workdir / path
        snap[path] = hashlib.sha1(p.read_bytes()).hexdigest() if p.is_file() else "<ausente>"
    return snap


def changed_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(p for p, h in after.items() if before.get(p) != h) + \
        sorted(p for p in before if p not in after)  # sujo antes e limpo depois = executor reverteu


# ---------------------------------------------------------------- worktree, EOL e auditoria de testes (v4)

def _create_worktree(root: Path, stamp: str, path: Path | None = None) -> Path:
    """Cria um git worktree destacado em HEAD dentro do diretório temporário do sistema.
    path: caminho exato (volta com --session: o OpenCode amarra a sessão à pasta onde ela nasceu e recusa
    retomá-la em outra, com "Location not found")."""
    wt = path or Path(tempfile.gettempdir()) / f"delegar-wt-{stamp}-{os.getpid()}"
    r = git(root, "worktree", "add", "--detach", str(wt), "HEAD")
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        raise DelegarError(f"falha ao criar git worktree em {wt}: {msg}")
    return wt.resolve()


def _sync_dirty_to_worktree(root: Path, wt: Path, dirty_before: dict[str, str]) -> None:
    """Replica arquivos sujos/não-rastreados de `root` para `wt` antes de o executor rodar."""
    for rel, h in dirty_before.items():
        src = root / rel
        dst = wt / rel
        if h != "<ausente>" and src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        elif dst.exists():
            dst.unlink()


def _apply_delta_to_root(root: Path, wt: Path, files: list[str], before: dict[str, str]) -> list[str]:
    """Aplica apenas os arquivos alterados pelo executor de `wt` para `root`.
    Se algum arquivo em `files` foi modificado concorrentemente em `root` desde `before`,
    não escreve nada em `root` e devolve a lista de conflitos."""
    now = snapshot(root)
    conflicts = [f for f in files if now.get(f) != before.get(f)]
    if conflicts:
        return conflicts
    for rel in files:
        src = wt / rel
        dst = root / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        elif dst.exists():
            dst.unlink()
    return []


def _remove_worktree(root: Path, wt: Path) -> None:
    """Remove o worktree descartável; se o Windows segurar algum handle brevemente, faz fallback."""
    git(root, "worktree", "remove", "--force", str(wt))
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
        git(root, "worktree", "prune")


def _capture_lf_files(wt: Path) -> set[str]:
    """Conjunto de caminhos relativos em `wt` que são texto LF puro antes do executor."""
    tracked = git(wt, "ls-files").stdout.splitlines()
    candidates = set(tracked) | set(snapshot(wt).keys())
    lf_files: set[str] = set()
    for rel in candidates:
        p = wt / rel
        if not p.is_file():
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in data:
            continue
        if b"\n" in data and b"\r\n" not in data:
            lf_files.add(rel.replace("\\", "/"))
    return lf_files


def _normalize_crlf_regressions(wt: Path, files: list[str], lf_before: set[str]) -> list[str]:
    """Se um arquivo que era LF puro passou a ter CRLF (ex.: script Python no Windows), normaliza para LF."""
    normalized: list[str] = []
    for rel in files:
        norm_rel = rel.replace("\\", "/")
        if norm_rel not in lf_before:
            continue
        p = wt / rel
        if not p.is_file():
            continue
        data = p.read_bytes()
        if b"\x00" in data or b"\r\n" not in data:
            continue
        p.write_bytes(data.replace(b"\r\n", b"\n"))
        normalized.append(rel)
    return normalized


def _is_test_file(path: str) -> bool:
    """Heurística de arquivo de teste (Python/JS/TS)."""
    p = path.replace("\\", "/").lower()
    parts = [seg for seg in p.split("/") if seg]
    if not parts:
        return False
    if any(seg in ("test", "tests", "__tests__") for seg in parts[:-1]):
        return True
    name = parts[-1]
    return name.startswith("test_") or name.endswith("_test.py") or ".test." in name or ".spec." in name


def _pre_executor_bytes(root: Path, rel: str, before: dict[str, str]) -> bytes | None:
    """Conteúdo exato de `rel` antes de o executor rodar (do working tree se já estava sujo, ou do HEAD)."""
    if rel in before:
        if before[rel] == "<ausente>":
            return None
        p = root / rel
        return p.read_bytes() if p.is_file() else None
    r = subprocess.run(["git", "show", f"HEAD:{rel.replace(chr(92), '/')}"], cwd=root,
                       capture_output=True, stdin=subprocess.DEVNULL)
    return r.stdout if r.returncode == 0 else None


def _audit_original_tests(root: Path, wt: Path, files: list[str], before: dict[str, str],
                          verify: str | None) -> dict | None:
    """Detecta alterações em arquivos de teste pré-existentes e, quando há `--verify`,
    re-roda a verificação temporariamente com os testes pré-executor restaurados."""
    originals: dict[str, bytes] = {}
    for rel in files:
        if not _is_test_file(rel):
            continue
        orig = _pre_executor_bytes(root, rel, before)
        if orig is not None:
            originals[rel] = orig
    if not originals:
        return None

    modified_tests = []
    saved_executor: dict[str, bytes | None] = {}
    for rel, orig_bytes in originals.items():
        p = wt / rel
        cur_bytes = p.read_bytes() if p.is_file() else None
        saved_executor[rel] = cur_bytes
        orig_lines = orig_bytes.decode("utf-8", errors="replace").splitlines()
        cur_lines = (cur_bytes or b"").decode("utf-8", errors="replace").splitlines()
        added = removed = 0
        for dl in difflib.unified_diff(orig_lines, cur_lines, lineterm=""):
            if dl.startswith("+++") or dl.startswith("---"):
                continue
            if dl.startswith("+"):
                added += 1
            elif dl.startswith("-"):
                removed += 1
        modified_tests.append({"path": rel, "added": added, "removed": removed})

    baseline_verify = None
    if verify:
        try:
            for rel, orig_bytes in originals.items():
                p = wt / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(orig_bytes)
            baseline_verify = run_verify(verify, wt)
        finally:
            for rel, cur_bytes in saved_executor.items():
                p = wt / rel
                if cur_bytes is not None:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(cur_bytes)
                elif p.exists():
                    p.unlink()

    return {"modified_tests": modified_tests, "baseline_verify": baseline_verify}


# ---------------------------------------------------------------- execução

# 29/11/2026: o Inkling alternou `git status` (passa) e `git diff | tail` (negado) por 25 passos. O doom_loop
# do OpenCode só detecta a MESMA chamada repetida em sequência, então A,B,A,B passa. Este cão de guarda mata
# o executor quando uma chamada se repete demais numa janela curta ou quando as negações se acumulam.
LOOP_WINDOW = 12   # últimas N chamadas de ferramenta
LOOP_REPEATS = 4   # a mesma chamada (ferramenta + entrada idênticas) N vezes dentro da janela
LOOP_DENIALS = 5   # negações de permissão na execução inteira

# 01/12/2026: trava de raciocínio. No A/B do Inkling (isolado/ab2-20261201) o executor ficou 10+ min num passo
# só pensando, girando na mesma dúvida (especificação x teste existente) até o timeout HTTP do OpenCode, sem
# emitir nenhuma ação; o laço acima não pega isso porque não há chamada de ferramenta. Durante o raciocínio o
# `opencode run` não emite evento, então "tempo sem evento" = tempo preso num passo. Ao passar de STALL_S, o
# passo é morto e a MESMA sessão é retomada com UNBLOCK_MSG (o raciocínio interrompido não fica no histórico),
# que pede a dúvida em forma de pergunta (STATUS: BLOQUEADO) para o arquiteto responder com --session.
# Custo conhecido: um plano legítimo mais longo que STALL_S também é cortado; aí o executor responde (b) e segue.
STALL_S = int(os.environ.get("DELEGAR_TRAVA_S", "480"))
UNBLOCK_MSG = (
    "Você passou {s} segundos só raciocinando, sem nenhuma ação. Isso costuma ser uma dúvida circular. "
    "Não retome esse raciocínio. Faça UMA destas e termine com o relatório de quatro linhas:\n"
    "(a) se a dúvida é de interpretação (a especificação é ambígua ou contradiz um teste existente), devolva "
    "STATUS: BLOQUEADO e, em NOTAS, a pergunta em uma frase e as opções que você considerou (no máximo 3, uma "
    "por frase, dizendo qual escolheria). Não edite nada antes de devolver a pergunta;\n"
    "(b) se não havia dúvida, continue a tarefa agora, com edições pequenas, e rode a verificação."
)
UNBLOCK_MSG_CONVERSA = (  # modo conversa: a dúvida vira pergunta pela ferramenta, não fim de execução
    "Você passou {s} segundos só raciocinando, sem nenhuma ação. Isso costuma ser uma dúvida circular. "
    "Não retome esse raciocínio. Faça UMA destas:\n"
    "(a) se a dúvida é de interpretação (a especificação é ambígua ou contradiz um teste existente), pergunte "
    "agora com a ferramenta arquiteto_perguntar: a dúvida em uma frase, as opções (no máximo 3) e a sua "
    "recomendação. Não edite nada antes da resposta; com ela, siga a tarefa;\n"
    "(b) se não havia dúvida, continue a tarefa agora, com edições pequenas, e rode a verificação."
)


def _kill_tree(proc: subprocess.Popen) -> None:
    """Mata o `opencode run` e os filhos (o `serve` do --standalone mantinha a requisição viva no llama-server)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    if proc.poll() is None:
        proc.kill()


def loop_reason(recent: deque[str], denied: int) -> str | None:
    if denied >= LOOP_DENIALS:
        return f"{denied} comandos negados pela cerca de permissões"
    if recent:
        sig, n = Counter(recent).most_common(1)[0]
        if n >= LOOP_REPEATS:
            return f"a mesma chamada {n}x nas últimas {len(recent)}: {sig[:120]}"
    return None


# ---------------------------------------------------------------- modo conversa

def conversa_dir(conv_id: str) -> Path:
    if not conv_id or not all(c.isalnum() or c in "-_" for c in conv_id):
        raise DelegarError(f"id de conversa inválido: {conv_id!r} (use letras, números, - e _)")
    return CONV_DIR / conv_id


def conversa_env(conv: Path) -> dict[str, str]:
    """Variáveis que ligam o MCP arquiteto só neste processo do OpenCode (timeout de ferramenta folgado,
    sem Code Mode, que o agente nega)."""
    py = Path(sys.executable)
    server = {"type": "local", "command": [str(py), str(ARQUITETO_MCP)], "codemode": False,
              "timeout": (CONV_ESPERA_S + 60) * 1000,
              "environment": {"PYTHONIOENCODING": "utf-8", "DELEGAR_CONVERSA_DIR": str(conv),
                              "DELEGAR_MAX_PERGUNTAS": str(CONV_MAX_PERGUNTAS),
                              "DELEGAR_ESPERA_S": str(CONV_ESPERA_S)}}
    return {"OPENCODE_CONFIG_CONTENT": json.dumps({"mcp": {"servers": {"arquiteto": server}}})}


def conversa_pendente(conv: Path) -> dict | None:
    """A pergunta que espera resposta agora, ou None."""
    p = conv / "pendente"
    if not p.exists():
        return None
    try:
        n = int(p.read_text(encoding="utf-8").strip())
        return json.loads((conv / f"pergunta-{n}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def conversa_responder(conv: Path, texto: str) -> str:
    """Grava a resposta da pergunta pendente. Devolve uma linha de confirmação (ou erro)."""
    q = conversa_pendente(conv)
    if q is None:
        return "ERRO: não há pergunta pendente nesta conversa (já respondida, expirada ou a execução acabou)."
    texto = texto.strip()
    if not texto:
        return "ERRO: resposta vazia."
    path = conv / f"resposta-{q['n']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"n": q["n"], "resposta": texto, "quando": datetime.now().isoformat(timespec="seconds")},
                              ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return f"resposta {q['n']} entregue ao executor ({len(texto)} caracteres)."


def format_pergunta(q: dict, conv_id: str) -> str:
    lines = [f"== PERGUNTA {q['n']} DO EXECUTOR (conversa {conv_id})", q["pergunta"]]
    lines += [f"  opção {i}: {o}" for i, o in enumerate(q.get("opcoes") or [], 1)]
    if q.get("recomendacao"):
        lines.append(f"  recomendação dele: {q['recomendacao']}")
    lines.append(f"Ele espera até {CONV_ESPERA_S} s; depois disso devolve BLOQUEADO.")
    return "\n".join(lines)


def conversa_resumo(conv: Path) -> list[dict]:
    """Perguntas, respostas e quanto cada uma esperou (para o relatório e a métrica)."""
    out = []
    for qp in sorted(conv.glob("pergunta-*.json"), key=lambda p: int(p.stem.split("-")[1])):
        q = json.loads(qp.read_text(encoding="utf-8"))
        rp = conv / f"resposta-{q['n']}.json"
        a = json.loads(rp.read_text(encoding="utf-8")) if rp.exists() else None
        wait = None
        if a:
            wait = (datetime.fromisoformat(a["quando"]) - datetime.fromisoformat(q["quando"])).total_seconds()
        out.append({"n": q["n"], "pergunta": q["pergunta"], "opcoes": q.get("opcoes") or [],
                    "recomendacao": q.get("recomendacao", ""), "resposta": a["resposta"] if a else None,
                    "espera_s": wait})
    return out


def run_executor(message: str, workdir: Path, model: str, title: str, session: str | None,
                 timeout: int, raw_log: Path, on_start: Callable[[int], None] | None = None,
                 agent: str = "delegado", stall_s: int = 0, conv: Path | None = None,
                 on_question: Callable[[dict | None], None] | None = None) -> dict:
    # --standalone: servidor privado na pasta de trabalho. Sem ele, o `run` usa o serviço de fundo do
    # OpenCode, que ignora o cwd e trabalha na pasta do serviço (o executor escreveu no repo errado).
    cmd = [str(OPENCODE_CLI), "run", "--standalone", "--agent", agent, "-m", model,
           "--format", "json", "--auto", "--title", title]
    if session:
        cmd += ["--session", session]
    if len(message) > ARGV_LIMIT:
        spec_file = raw_log.with_suffix(".spec.md")
        spec_file.write_text(message, encoding="utf-8")
        cmd += ["--file", str(spec_file), "Execute a especificação do arquivo anexo."]
    else:
        cmd.append(message)

    info = {"session": session, "texts": [], "events": Counter(), "tools": Counter(),
            "tokens": Counter(), "steps": 0, "timeout": False, "exit": None, "loop": None, "stall": None}
    last_event = [time.monotonic()]  # atualizado a cada evento JSON do opencode (lido pelo vigia da trava)
    recent: deque[str] = deque(maxlen=LOOP_WINDOW)  # assinaturas (ferramenta + entrada) das últimas chamadas
    denied = 0
    last_progress_snap = snapshot(workdir) if (workdir / ".git").exists() else None
    t0 = time.monotonic()
    with raw_log.open("w", encoding="utf-8") as raw:
        # stdin fechado: com stdin que não é TTY, o `opencode run` lê dele e espera EOF (travou assim).
        # PWD=workdir: o opencode (Bun) usa a variável PWD, se existir, como pasta do projeto, antes do
        # cwd real. Herdada do Git Bash ou de quem subiu o MCP, ela apontava para outra pasta (o LLMs).
        env = dict(os.environ, PWD=str(workdir))
        if conv is not None:
            env.update(conversa_env(conv))
        proc = subprocess.Popen(cmd, cwd=workdir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        if on_start:
            on_start(proc.pid)

        def _kill() -> None:  # cão de guarda: mata mesmo se o executor travar sem emitir nada
            info["timeout"] = True
            proc.kill()

        waited = [0.0]  # modo conversa: segundos esperando o arquiteto, somados ao prazo do cão de guarda
        if conv is None:
            watchdog = threading.Timer(timeout, _kill)
        else:
            stop = threading.Event()

            def _deadline_watch() -> None:
                while not stop.wait(2):
                    if time.monotonic() - t0 - waited[0] > timeout and proc.poll() is None:
                        _kill()
                        return

            watchdog = threading.Thread(target=_deadline_watch, daemon=True)
            watchdog.cancel = stop.set  # mesma interface do Timer no finally
        watchdog.start()

        def _stall_watch() -> None:  # vigia da trava: passo sem nenhum evento por mais de stall_s
            while proc.poll() is None:
                idle = time.monotonic() - last_event[0]
                if idle > stall_s:
                    info["stall"] = f"{int(idle)} s num passo sem nenhuma ação"
                    _kill_tree(proc)
                    return
                time.sleep(2)

        def _conv_watch() -> None:  # modo conversa: pergunta pendente não é trava; avisa quem acompanha
            seen: int | None = None
            while proc.poll() is None:
                q = conversa_pendente(conv)
                if q is not None:
                    last_event[0] = time.monotonic()  # o passo está esperando o arquiteto, não preso
                    waited[0] += 2  # a espera não come o prazo do executor
                    if q["n"] != seen:
                        seen = q["n"]
                        if on_question:
                            on_question(q)
                elif seen is not None:
                    seen = None
                    if on_question:
                        on_question(None)
                time.sleep(2)

        if conv is not None:
            threading.Thread(target=_conv_watch, daemon=True).start()
        if stall_s > 0:
            threading.Thread(target=_stall_watch, daemon=True).start()
        try:
            for line in proc.stdout:
                raw.write(line)
                raw.flush()
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                last_event[0] = time.monotonic()
                kind = ev.get("type", "?")
                info["events"][kind] += 1
                info["session"] = ev.get("sessionID", info["session"])
                part = ev.get("part") or {}
                if kind == "text" and part.get("text"):
                    info["texts"].append(part["text"])
                if part.get("tool"):
                    info["tools"][part["tool"]] += 1
                if kind == "tool_use" and part.get("tool"):
                    st = part.get("state") or {}
                    sig = part["tool"] + " " + json.dumps(st.get("input"), sort_keys=True, ensure_ascii=False)
                    # Edição nova que deu certo = progresso: zera a janela, para que rodar o mesmo teste
                    # depois de cada correção (testa, corrige, testa) não conte como laço.
                    if part["tool"] in ("edit", "write") and st.get("status") == "completed" and sig not in recent:
                        recent.clear()
                        if last_progress_snap is not None:
                            last_progress_snap = snapshot(workdir)
                    recent.append(sig)
                    if "Permission denied" in str(st.get("error") or ""):
                        denied += 1
                    reason = loop_reason(recent, denied)
                    if reason and denied < LOOP_DENIALS and last_progress_snap is not None:
                        # No v4 o executor pode editar via script no `bash`: só mata por repetição
                        # se o working tree realmente não mudou desde a última verificação.
                        cur_snap = snapshot(workdir)
                        if cur_snap != last_progress_snap:
                            last_progress_snap = cur_snap
                            recent.clear()
                            reason = None
                    if reason:  # cão de guarda do laço: o doom_loop do OpenCode só pega repetição seguida
                        info["loop"] = reason
                        proc.kill()
                        break
                if kind == "step_finish":
                    info["steps"] += 1
                    tok = part.get("tokens") or {}
                    for k in ("input", "output", "reasoning"):
                        info["tokens"][k] += tok.get(k, 0)
            proc.wait(timeout=30)
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()
    info["exit"] = proc.returncode
    info["seconds"] = round(time.monotonic() - t0, 1)
    return info


def run_verify(cmd: str, workdir: Path) -> dict:
    """Roda sem shell quando dá: o cmd.exe não entende `.venv/Scripts/python` (barra normal).
    Com pipe ou redirecionamento, cai no shell e o caminho precisa vir no formato do Windows."""
    t0 = time.monotonic()
    if any(c in cmd for c in "|&<>"):
        argv, shell = cmd, True
    else:
        argv, shell = shlex.split(cmd), False
        exe = workdir / argv[0]
        if exe.exists() or exe.with_suffix(".exe").exists():
            argv[0] = str(exe)
    try:
        r = subprocess.run(argv, cwd=workdir, shell=shell, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=600)
        out, code = (r.stdout + r.stderr).strip().splitlines(), r.returncode
    except (OSError, subprocess.TimeoutExpired) as e:
        out, code = [f"{type(e).__name__}: {e}"], -1
    return {"cmd": cmd, "exit": code, "tail": out[-25:], "seconds": round(time.monotonic() - t0, 1)}


# ---------------------------------------------------------------- travas: escopo e voltas

def parse_scope(spec: str) -> list[str] | None:
    """Caminhos das linhas `- criar: X` e `- alterar: X (...)` da seção `## Arquivos`.
    Aceita glob (`src/*.py`). None quando a especificação não declara escopo."""
    paths, inside = [], False
    for line in spec.splitlines():
        s = line.strip()
        if s.startswith("#"):
            inside = s.lstrip("#").strip().lower().startswith("arquivos")
            continue
        if not inside or not s.startswith(("-", "*")):
            continue
        kind, _, rest = s[1:].strip().partition(":")
        if kind.strip().lower() not in ("criar", "alterar") or not rest.strip():
            continue
        path = rest.strip().split()[0].strip("`'\",")
        if path:
            paths.append(path.replace("\\", "/").removeprefix("./"))
    return paths or None


def out_of_scope(files: list[str], scope: list[str]) -> list[str]:
    return [f for f in files
            if not any(fnmatch.fnmatch(f.replace("\\", "/"), pat) for pat in scope)]


def session_history(session: str) -> list[dict]:
    """Linhas de métrica já gravadas para esta sessão (a primeira guarda o escopo original)."""
    path = LOG_DIR / "delegar.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("session") == session:
            rows.append(row)
    return rows


def session_worktree(session: str) -> Path | None:
    """Pasta do worktree onde a sessão nasceu: o campo worktree_path da métrica; nas linhas antigas (sem o
    campo), o nome é refeito do stamp e do pid do log bruto (delegar-wt-{stamp}-{pid})."""
    for row in session_history(session):
        if row.get("worktree_path"):
            return Path(row["worktree_path"])
        logs = [p for p in (LOG_DIR / "delegar").glob(f"{row.get('when', '')}-*.jsonl")
                if not p.stem.endswith("-destravar")]
        if row.get("when") and len(logs) == 1:
            return Path(tempfile.gettempdir()) / f"delegar-wt-{logs[0].stem}"
    return None


def resolve_scope(spec: str, session: str | None, force: bool) -> tuple[list[str], list[str]]:
    """Devolve (escopo, avisos). Recusa (DelegarError) a especificação sem escopo e a sessão que
    já gastou as voltas. Uma volta de correção sem seção Arquivos herda o escopo da sessão."""
    warnings = []
    lines = len(spec.strip().splitlines())
    if lines > SPEC_WARN_LINES:
        warnings.append(f"especificação com {lines} linhas (> {SPEC_WARN_LINES}): talvez valha escrever o código")
    scope = parse_scope(spec)
    if session:
        history = session_history(session)
        if len(history) >= MAX_ROUNDS and not force:
            raise DelegarError(f"a sessão {session} já teve {len(history)} execuções (limite {MAX_ROUNDS}): "
                               "assuma a tarefa ou repita com --forcar")
        if scope is None:
            scope = next((h["scope"] for h in history if h.get("scope")), None)
    if scope is None:
        raise DelegarError("a especificação não declara escopo: inclua a seção '## Arquivos' com linhas "
                           "'- criar: <caminho>' ou '- alterar: <caminho>'")
    return scope, warnings


def parse_status(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip().upper().startswith("STATUS:"):
            return line.split(":", 1)[1].strip()
    return "SEM RELATÓRIO"


def run_status(info: dict, reported: str) -> str:
    """TIMEOUT e LAÇO vêm do cão de guarda e valem mais que o relatório (que nem existe nesses casos)."""
    if info["timeout"]:
        return "TIMEOUT"
    if info.get("loop"):
        return f"LAÇO ({info['loop']})"
    if info.get("stall"):
        # Destravamento rodou: vale o relatório da volta de destravamento (BLOQUEADO com a pergunta, ou OK/FALHOU
        # se o executor seguiu sem dúvida). Se ele travou de novo ou não relatou nada, fica TRAVOU.
        unblock = info.get("unblock") or {}
        if unblock.get("stall") or not unblock.get("status") or unblock["status"] == "SEM RELATÓRIO":
            return "TRAVOU"
        return unblock["status"]
    return reported


def build_message(spec: str, verify: str | None, dirty_before: dict[str, str]) -> str:
    """Especificação + verificação + aviso de árvore suja. 29/11/2026: o executor achou mudanças não
    commitadas que não eram dele e gastou passos tentando entender o diff em vez de editar."""
    message = spec.strip()
    if dirty_before:
        files = sorted(dirty_before)
        shown = "\n".join(f"- {f}" for f in files[:30])
        more = f"\n- ... e mais {len(files) - 30}" if len(files) > 30 else ""
        message += ("\n\nArquivos que JÁ estavam modificados antes de você começar (as mudanças não são "
                    "suas; não investigue o diff delas, trabalhe por cima do conteúdo atual):\n"
                    f"{shown}{more}")
    if verify:
        message += f"\n\nComando de verificação (rode no fim): {verify}"
    return message


def _unblock(info: dict, wt: Path, model: str, title: str, timeout: int, raw_log: Path, stall_s: int,
             notify: Callable[[str, dict], None], agent: str = "delegado", conv: Path | None = None,
             on_question: Callable[[dict | None], None] | None = None) -> dict:
    """Retoma a sessão travada com UNBLOCK_MSG e soma a volta em `info` (textos, passos, tokens, tempo).
    Devolve o resumo da volta: status relatado, se travou de novo e o log bruto."""
    notify("destravando", {"trava": info["stall"]})
    log2 = raw_log.with_name(raw_log.stem + "-destravar.jsonl")
    msg = (UNBLOCK_MSG_CONVERSA if conv is not None else UNBLOCK_MSG).format(s=stall_s)
    i2 = run_executor(msg, wt, model, title + "-destravar", info["session"], timeout, log2,
                      on_start=lambda pid: notify("destravando", {"pid": pid}), stall_s=stall_s,
                      agent=agent, conv=conv, on_question=on_question)
    info["texts"] += i2["texts"]
    info["steps"] += i2["steps"]
    info["tokens"] = Counter(info["tokens"]) + Counter(i2["tokens"])
    info["tools"] = Counter(info["tools"]) + Counter(i2["tools"])
    info["seconds"] = round(info["seconds"] + i2["seconds"], 1)
    info["timeout"] = info["timeout"] or i2["timeout"]
    info["exit"] = i2["exit"]
    final = i2["texts"][-1].strip() if i2["texts"] else ""
    return {"status": parse_status(final), "stall": i2.get("stall"), "seconds": i2["seconds"],
            "loop": i2.get("loop"), "raw_log": str(log2)}


def delegate(spec: str, workdir: str | Path = HOME_REPO, verify: str | None = None,
             session: str | None = None, model: str = DEFAULT_MODEL, title: str = "delegar",
             timeout: int = 1800, on_state: Callable[[str, dict], None] | None = None,
             force: bool = False, lock_tests: bool = False, stall_s: int = STALL_S,
             conversa: str | None = None) -> dict:
    """Executa uma delegação inteira num git worktree isolado e devolve o resultado estruturado.
    on_state(estado, dados) é chamado em 'fila', 'executando', 'pergunta', 'destravando' e 'verificando'.
    stall_s: segundos de um passo sem nenhuma ação até o destravamento (0 desliga; ver STALL_S).
    conversa: id do modo conversa (o executor pode perguntar; ver CONV_DIR). None = modo de sempre."""
    scope, warnings = resolve_scope(spec, session, force)
    if conversa and any(conversa_dir(conversa).glob("pergunta-*.json")):  # o limite e a métrica contam a pasta toda
        raise DelegarError(f"a conversa {conversa} já foi usada: use um id novo para cada execução")
    root = preflight(workdir)
    conv: Path | None = None
    agent = "delegado"
    on_question = None
    if conversa:
        conv = conversa_dir(conversa)
        conv.mkdir(parents=True, exist_ok=True)
        (conv / "fim").unlink(missing_ok=True)
        agent = CONV_AGENT
        on_question = lambda q: (notify("pergunta", {"pergunta": q}) if q  # noqa: E731
                                 else notify("executando", {"pergunta": None}))

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (LOG_DIR / "delegar").mkdir(parents=True, exist_ok=True)
    raw_log = LOG_DIR / "delegar" / f"{stamp}-{os.getpid()}.jsonl"
    notify = on_state or (lambda *_: None)

    wt: Path | None = None
    worktree_preserved: str | None = None
    apply_conflicts: list[str] = []
    eol_normalized: list[str] = []
    test_audit: dict | None = None
    tests_locked_failed = False

    with gpu_lock(on_wait=lambda: notify("fila", {})):
        before = snapshot(root)
        message = build_message(spec, verify, before)
        if before:
            warnings.append(f"a pasta já tinha {len(before)} arquivo(s) sujo(s) antes do executor "
                            "(listados para ele na especificação)")
        prev = session_worktree(session) if session else None
        if prev is not None and prev.exists():
            wt = prev.resolve()  # worktree preservado da volta anterior: segue nele
        else:
            wt = _create_worktree(root, stamp, prev)
        worktree_path = str(wt)
        try:
            _sync_dirty_to_worktree(root, wt, before)
            lf_before = _capture_lf_files(wt)
            wt_before = snapshot(wt)
            notify("executando", {})
            try:
                info = run_executor(message, wt, model, title, session, timeout, raw_log,
                                    on_start=lambda pid: notify("executando", {"pid": pid}), stall_s=stall_s,
                                    agent=agent, conv=conv, on_question=on_question)
                if info.get("stall") and info.get("session") and not info["timeout"]:
                    info["unblock"] = _unblock(info, wt, model, title, max(60, timeout - int(info["seconds"])),
                                               raw_log, stall_s, notify, agent, conv, on_question)
            finally:
                if conv is not None:  # executor morto no meio da espera deixa o "pendente" para trás
                    (conv / "pendente").unlink(missing_ok=True)
                    (conv / "fim").write_text(stamp, encoding="utf-8")

            wt_after_raw = snapshot(wt)
            files_raw = changed_files(wt_before, wt_after_raw)
            eol_normalized = _normalize_crlf_regressions(wt, files_raw, lf_before)
            if eol_normalized:
                warnings.append("fim de linha CRLF normalizado de volta para LF em: " + ", ".join(eol_normalized))
            wt_after = snapshot(wt)
            files = changed_files(wt_before, wt_after)
            oos = out_of_scope(files, scope)

            notify("verificando", {})
            vres = run_verify(verify, wt) if verify else None
            test_audit = _audit_original_tests(root, wt, files, before, verify)
            if test_audit:
                bv = test_audit.get("baseline_verify")
                if bv and bv["exit"] != 0:
                    warnings.append("testes pré-existentes foram alterados e a versão original FALHOU na verificação")
                    if lock_tests:
                        tests_locked_failed = True
                else:
                    warnings.append("arquivo(s) de teste pré-existente(s) alterado(s) pelo executor "
                                    "(ver seção AUDITORIA DE TESTES ORIGINAIS)")

            tracked = [f for f in files if git(wt, "ls-files", "--", f).stdout.strip()]
            new = []
            for f in files:
                if f in tracked:
                    continue
                p = wt / f
                n = len(p.read_text(encoding="utf-8", errors="replace").splitlines()) if p.is_file() else 0
                new.append({"path": f, "lines": n})
            diff_stat = git(wt, "diff", "--stat", "--", *tracked).stdout.strip() if tracked else ""

            should_preserve = False
            if files:
                if oos or tests_locked_failed:
                    should_preserve = True
                else:
                    apply_conflicts = _apply_delta_to_root(root, wt, files, before)
                    if apply_conflicts:
                        should_preserve = True
                        warnings.append("conflito ao aplicar no repo principal (modificado durante a execução): "
                                        + ", ".join(apply_conflicts))
            if should_preserve:
                worktree_preserved = str(wt)
            else:
                _remove_worktree(root, wt)
                wt = None
        except Exception:
            if wt is not None and wt.exists():
                _remove_worktree(root, wt)
            raise

    final = info["texts"][-1].strip() if info["texts"] else ""
    result = {
        "when": stamp, "workdir": str(root), "model": model, "retry": bool(session),
        "session": info["session"], "status": run_status(info, parse_status(final)),
        "seconds": info["seconds"], "steps": info["steps"], "opencode_exit": info["exit"],
        "tokens": dict(info["tokens"]), "tools": dict(info["tools"]),
        "files": files, "new_files": new,
        "diff_stat": diff_stat,
        "verify": vres, "verify_exit": vres["exit"] if vres else None,
        "executor_report": final, "raw_log": str(raw_log), "spec_chars": len(spec),
        "scope": scope, "out_of_scope": oos, "warnings": warnings,
        "eol_normalized": eol_normalized, "test_audit": test_audit,
        "tests_locked_failed": tests_locked_failed,
        "apply_conflicts": apply_conflicts, "worktree_preserved": worktree_preserved,
        "worktree_path": worktree_path,
        "stall": info.get("stall"), "unblock": info.get("unblock"),
    }
    keep = ["when", "workdir", "session", "model", "retry", "status", "seconds", "steps",
            "tokens", "tools", "files", "spec_chars", "verify_exit", "scope", "out_of_scope",
            "stall", "unblock"]
    if conv is not None:
        perguntas = conversa_resumo(conv)
        espera = round(sum(p["espera_s"] or 0 for p in perguntas), 1)
        result["conversa"] = {"id": conversa, "perguntas": perguntas, "espera_s": espera,
                              "resposta_chars": sum(len(p["resposta"] or "") for p in perguntas)}
        # seconds inclui a espera pelo arquiteto; executor_s é o comparável com o modo de sempre
        result["executor_s"] = round(result["seconds"] - espera, 1)
        keep += ["conversa", "executor_s"]
    with (LOG_DIR / "delegar.jsonl").open("a", encoding="utf-8") as m:
        m.write(json.dumps({k: result[k] for k in keep}, ensure_ascii=False) + "\n")
    return result


def consult(question: str, workdir: str | Path, session: str | None = None, model: str = DEFAULT_MODEL,
            title: str = "consulta", timeout: int = 900,
            on_state: Callable[[str, dict], None] | None = None) -> dict:
    """Modo consulta: o agente `consulta` (edição negada, shell só de leitura) lê e responde.
    Não exige git, não tem escopo nem verificação; a resposta traz as fontes para o arquiteto conferir."""
    root = preflight(workdir, require_git=False)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    (LOG_DIR / "delegar").mkdir(parents=True, exist_ok=True)
    raw_log = LOG_DIR / "delegar" / f"{stamp}-{os.getpid()}-consulta.jsonl"
    notify = on_state or (lambda *_: None)
    with gpu_lock(on_wait=lambda: notify("fila", {})):
        notify("executando", {})
        info = run_executor(question.strip(), root, model, title, session, timeout, raw_log,
                            on_start=lambda pid: notify("executando", {"pid": pid}), agent="consulta")
    final = info["texts"][-1].strip() if info["texts"] else ""
    status = parse_status(final)
    if status not in ("OK", "INCONCLUSIVO", "SEM RELATÓRIO"):
        status = f"STATUS INVÁLIDO ({status})"  # ex.: o modelo copiou o molde "OK | INCONCLUSIVO"
    result = {
        "mode": "consulta", "when": stamp, "workdir": str(root), "model": model, "retry": bool(session),
        "session": info["session"], "status": run_status(info, status),
        "seconds": info["seconds"], "steps": info["steps"], "opencode_exit": info["exit"],
        "tokens": dict(info["tokens"]), "tools": dict(info["tools"]), "answer": final,
        "raw_log": str(raw_log), "spec_chars": len(question),
    }
    with (LOG_DIR / "delegar.jsonl").open("a", encoding="utf-8") as m:
        keep = ("mode", "when", "workdir", "session", "model", "retry", "status", "seconds", "steps",
                "tokens", "tools", "spec_chars")
        m.write(json.dumps({k: result[k] for k in keep}, ensure_ascii=False) + "\n")
    return result


def format_consult_report(r: dict) -> str:
    tok = r["tokens"]
    return "\n".join([
        f"== CONSULTA · status: {r['status']}",
        f"pasta: {r['workdir']}",
        f"sessão: {r['session']}   tempo: {r['seconds']} s   passos: {r['steps']}   "
        f"tokens: entrada {tok.get('input', 0)}, saída {tok.get('output', 0)}",
        "", "-- resposta do leitor (confira as fontes antes de usar)",
        r["answer"] or "(o leitor não devolveu texto)", "", f"log bruto: {r['raw_log']}",
    ])


def format_report(r: dict) -> str:
    if r.get("mode") == "consulta":
        return format_consult_report(r)
    tok = r["tokens"]
    lines = [
        f"== DELEGAR · status do executor: {r['status']}",
        f"pasta: {r['workdir']}",
        f"sessão: {r['session']}   tempo: {r['seconds']} s   passos: {r['steps']}   "
        f"saída do opencode: {r['opencode_exit']}",
        f"tokens do executor: entrada {tok.get('input', 0)}, saída {tok.get('output', 0)}, "
        f"raciocínio {tok.get('reasoning', 0)}",
        "ferramentas: " + (", ".join(f"{k}×{v}" for k, v in
                                     sorted(r["tools"].items(), key=lambda kv: -kv[1])) or "nenhuma"),
        "",
        "-- arquivos mexidos" + ("" if r["files"] else ": nenhum"),
    ]
    if r["diff_stat"]:
        lines.append(r["diff_stat"])
    lines += [f" {n['path']} (novo, {n['lines']} linhas)" for n in r["new_files"]]
    if r.get("out_of_scope"):
        lines += ["", "-- FORA DO ESCOPO (devolva ou reverta): " + ", ".join(r["out_of_scope"])]
    if r.get("apply_conflicts"):
        lines += ["", "-- CONFLITO AO APLICAR NO REPO PRINCIPAL: " + ", ".join(r["apply_conflicts"])]
    if r.get("worktree_preserved"):
        lines += ["", f"-- WORKTREE PRESERVADO (repo principal não foi alterado): {r['worktree_preserved']}"]
    lines += [f"-- aviso: {w}" for w in r.get("warnings", [])]
    if r.get("stall"):
        u = r.get("unblock") or {}
        lines += ["", f"-- TRAVA: {r['stall']}; sessão retomada com o pedido de destravamento",
                  f"   destravamento: status {u.get('status', '?')} em {u.get('seconds', '?')} s"
                  + (f"; travou de novo ({u['stall']})" if u.get("stall") else "")]
        if r["status"] == "BLOQUEADO":
            lines.append("   >> responda a pergunta (NOTAS abaixo) e delegue de novo com --session "
                         f"{r['session']}")
    if r["verify"]:
        v = r["verify"]
        lines += ["", f"-- verificação (rodada pelo delegar, não pelo executor): exit {v['exit']} em {v['seconds']} s"]
        lines += ["   " + x for x in v["tail"]]
    if r.get("test_audit"):
        ta = r["test_audit"]
        mods = ", ".join(f"{m['path']} (+{m['added']}/-{m['removed']})" for m in ta["modified_tests"])
        lines += ["", f"-- AUDITORIA DE TESTES ORIGINAIS: {mods}"]
        bv = ta.get("baseline_verify")
        if bv:
            verdict = "PASSOU" if bv["exit"] == 0 else "FALHOU"
            lines += [f"   testes pré-executor: {verdict} (exit {bv['exit']} em {bv['seconds']} s)"]
            if bv["exit"] != 0:
                lines += ["   " + x for x in bv["tail"][-15:]]
    if r.get("conversa"):
        c = r["conversa"]
        lines += ["", f"-- CONVERSA {c['id']}: {len(c['perguntas'])} pergunta(s), {c['espera_s']} s esperando o "
                      f"arquiteto, executor {r.get('executor_s')} s"]
        for p in c["perguntas"]:
            lines.append(f"   P{p['n']}: {p['pergunta']}")
            lines.append(f"   R{p['n']}: {p['resposta'] if p['resposta'] is not None else '(sem resposta)'}")
    lines += ["", "-- relatório do executor", r["executor_report"] or "(o executor não devolveu texto)",
              "", f"log bruto: {r['raw_log']}"]
    return "\n".join(lines)


def esperar_pergunta(conv_id: str, timeout: int) -> int:
    """Para o arquiteto na linha de comando: rode em segundo plano junto da delegação; o processo sai (e o
    aviso de término chega) quando surge uma pergunta (10) ou quando a execução acaba (0). 3 = tempo esgotado."""
    try:
        conv = conversa_dir(conv_id)
    except DelegarError as e:
        print(f"ERRO: {e}")
        return 2
    t0 = time.time()
    while time.time() - t0 < timeout:
        q = conversa_pendente(conv)
        if q is not None:
            print(format_pergunta(q, conv_id))
            print(f"\nResponda com: delegar.py --responder {conv_id} <arquivo>  (e rode --esperar {conv_id} de novo)")
            return 10
        fim = conv / "fim"
        # fim velho de uma execução anterior: a nova o apaga ao começar; dá 20 s de folga para ela começar
        if fim.exists() and (fim.stat().st_mtime >= t0 - 5 or time.time() - t0 > 20):
            print(f"a execução da conversa {conv_id} terminou; o relatório sai na saída da delegação.")
            return 0
        time.sleep(2)
    print(f"tempo esgotado ({timeout} s) sem pergunta nem fim.")
    return 3


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec", nargs="?",
                    help="arquivo com a especificação (ou com a resposta, em --responder), ou - para ler do stdin")
    ap.add_argument("--verify", help="comando que prova que está pronto (rodado depois do executor)")
    ap.add_argument("--session", help="ID de sessão do OpenCode para uma volta de correção")
    ap.add_argument("--workdir", default=str(HOME_REPO), help="repositório onde o executor trabalha")
    ap.add_argument("--model", default=DEFAULT_MODEL, type=resolve_model,
                    help="preset (llama-local/<id>) ou apelido: " + ", ".join(MODEL_ALIASES)
                    + "; sufixo #esforço opcional (ex.: abl#low)")
    ap.add_argument("--title", default="delegar")
    ap.add_argument("--timeout", type=int, default=1800, help="segundos (padrão 1800)")
    ap.add_argument("--forcar", action="store_true",
                    help=f"passa do limite de {MAX_ROUNDS} execuções por sessão (só com motivo)")
    ap.add_argument("--travar-testes", action="store_true",
                    help="falha (código 5) e não aplica no repo se os testes originais falharem após edição de teste")
    ap.add_argument("--consulta", action="store_true",
                    help="modo leitura: o arquivo é uma pergunta; não exige git nem --verify, nada é editado")
    ap.add_argument("--trava", type=int, default=STALL_S,
                    help=f"segundos de um passo sem ação até o destravamento (padrão {STALL_S}; 0 desliga)")
    ap.add_argument("--conversa", metavar="ID",
                    help="modo conversa: o executor pode perguntar no meio da tarefa (acompanhe com --esperar ID)")
    ap.add_argument("--esperar", metavar="ID",
                    help="espera a conversa ID ter uma pergunta (imprime e sai com 10) ou a execução acabar (sai com 0)")
    ap.add_argument("--responder", metavar="ID",
                    help="entrega a resposta (o arquivo posicional, ou - para stdin) à pergunta pendente da conversa ID")
    args = ap.parse_args()

    if args.esperar:
        return esperar_pergunta(args.esperar, args.timeout)
    if args.spec is None:
        ap.error("falta o arquivo da especificação")
    spec = sys.stdin.read() if args.spec == "-" else Path(args.spec).read_text(encoding="utf-8")
    if args.responder:
        try:
            out = conversa_responder(conversa_dir(args.responder), spec)
        except DelegarError as e:
            out = f"ERRO: {e}"
        print(out)
        return 2 if out.startswith("ERRO") else 0
    on_wait = lambda s, _: s == "fila" and print("outra delegação está usando a GPU; na fila...")  # noqa: E731
    if args.consulta:
        if args.verify:
            print("ERRO: --verify não se aplica à consulta")
            return 2
        try:
            r = consult(spec, args.workdir, args.session, args.model,
                        args.title if args.title != "delegar" else "consulta", min(args.timeout, 1800), on_wait)
        except DelegarError as e:
            print(f"ERRO: {e}")
            return 2
        print(format_report(r))
        if r["status"] == "TIMEOUT" or r["opencode_exit"] not in (0, None):
            return 3
        return 0 if r["status"] == "OK" else 1
    def on_state(s: str, d: dict) -> None:
        if s == "fila":
            print("outra delegação está usando a GPU; na fila...", flush=True)
        elif s == "pergunta" and d.get("pergunta"):
            print(format_pergunta(d["pergunta"], args.conversa), flush=True)

    try:
        r = delegate(spec, args.workdir, args.verify, args.session, args.model, args.title, args.timeout,
                     on_state=on_state, force=args.forcar, lock_tests=args.travar_testes, stall_s=args.trava,
                     conversa=args.conversa)
    except DelegarError as e:
        print(f"ERRO: {e}")
        return 2
    print(format_report(r))
    if r["status"] == "TIMEOUT" or r["opencode_exit"] not in (0, None):
        return 3
    if r["out_of_scope"] or r.get("apply_conflicts"):
        return 4
    if r.get("tests_locked_failed"):
        return 5
    return 1 if r["verify_exit"] not in (None, 0) else 0


if __name__ == "__main__":
    sys.exit(main())
