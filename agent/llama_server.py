"""
Cliente do llama-server (llama.cpp nativo no Windows), que substitui o Ollama no Docker/WSL.

Dois modos, decididos pelo modelo escolhido:
- Modelos do Radiance (TROCA_MODELS, o oficial desde 14/12/2026): o agente não sobe nada. Fala com o roteador
  troca (porta 8090), que liga o Radiance do modelo pedido e desliga o que estiver no ar.
- GGUF em models\\: o agente sobe o llama-server como processo filho e o encerra ao sair:
  um servidor = um modelo, e a VRAM volta ao sistema quando o agente termina.

  main.py ──CreateProcess──> llama-server.exe -m <gguf> -c NUM_CTX -ngl 99 ...
     │  HTTP 127.0.0.1:8080  (API compatível com OpenAI: /v1/chat/completions, /health, /props)
     └─ Job Object com KILL_ON_JOB_CLOSE: se o Python morrer de qualquer jeito (Ctrl+C, janela
        fechada, crash), o kernel do Windows fecha o handle do job e mata o servidor junto.
        Sem isso, um llama-server órfão seguraria ~7,8 GB de VRAM e a porta 8080.

Pastas (LLM_HOME, padrão C:\\Users\\<você>\\llm):
  llama.cpp\\rocm\\llama-server.exe     build ROCm (HIP), precisa do HIP SDK no PATH
  llama.cpp\\vulkan\\llama-server.exe   build Vulkan, só precisa do driver Adrenalin
  models\\<nome>.gguf                    um arquivo por modelo; <nome> é o que o menu mostra
                                        (ou uma pasta <nome> com um único GGUF de pesos; LoRA e mmproj não contam)
"""

import os
import re
import shlex
import subprocess
import time
from pathlib import Path

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LLM_HOME = Path(os.environ.get("LLM_HOME", Path.home() / "llm"))
MODELS_DIR = LLM_HOME / "models"
LOG_FILE = PROJECT_ROOT / "logs" / "llama-server.log"

# Modelos servidos pelo roteador troca (tools/troca.py, porta 8090), que liga o Radiance certo sozinho. Com eles o
# agente não sobe servidor nenhum: só fala HTTP com o troca, mandando o "model" de cada pedido (é por ele que o troca
# escolhe o servidor). "kwargs" vai como chat_template_kwargs; "pid" é o arquivo de PID do Radiance (VRAM).
TROCA_URL = os.environ.get("AGENT_TROCA_URL", "http://127.0.0.1:8090")
TROCA_MODELS = {
    "inkling2-mini-abl": {"kwargs": {"reasoning_effort": "medium"},
                          "pid": LLM_HOME / "radiance" / "inkling-abl.pid"},
    "qwen4-35b": {"kwargs": {}, "pid": LLM_HOME / "radiance" / "radiance.pid"},
}

# Modelo oficial do agente: desde 14/12/2026 o Inkling 2 Mini abliterated no Radiance, pelo troca (o GGUF Unbound
# v3.1, oficial de 07/12 a 14/12, foi apagado). Antes: qwen4-35b-a3b (05/12, 27/27 na prompt_traps),
# qwen3.8-27b (25/11), gemma4-12b-heretic (19/11) e gemma4-12b (27/10).
OFFICIAL_MODEL = "inkling2-mini-abl"

# Argumentos padrão por modelo (pasta em MODELS_DIR), para os que não cabem inteiros nos 16 GiB. Valem quando
# AGENT_EXTRA_ARGS está vazio. Inkling: os mesmos do preset do models.ini (experts de 10 camadas externas na CPU,
# ub512, esforço medium, sampler oficial); "-lm none" (o --no-mmap saiu no b13001) porque, com mmap, os experts na
# CPU viram CPU_Mapped e a RAM pagina (visto em 04/12 com o Qwen 4).
MODEL_ARGS: dict[str, list[str]] = {}

# Backend do llama.cpp: "vulkan" (oficial, decidido em 05/11/2026) ou "rocm". Trocar com AGENT_BACKEND.
# Na bateria do agente o Vulkan fez 27/27 em 210 s de média contra 233 s do ROCm: o gemma4 pensa
# 100 a 300 tokens por chamada e a geração domina. O ROCm só ganha quando o cache do prefixo se perde.
BACKEND = os.environ.get("AGENT_BACKEND", "vulkan")
# O build ROCm carrega amdhip64/hipblas do HIP SDK; o instalador não põe a pasta no PATH.
HIP_BIN = Path(os.environ.get("HIP_PATH", r"C:\Program Files\AMD\ROCm\7.2")) / "bin"

# Janela de contexto, em tokens. Só o prompt de sistema mais o schema das ferramentas ocupam ~1.650.
# No gemma4 o KV cache custa ~8,5 KiB/token (só 8 das 48 camadas têm atenção global; as outras 40
# usam janela deslizante de 1024 e um cache fixo). 32768 tokens = ~272 MiB de KV.
# Trocar com AGENT_NUM_CTX; o valor vale para o servidor inteiro (o KV é alocado na subida).
NUM_CTX = int(os.environ.get("AGENT_NUM_CTX", "32768"))

HOST = "127.0.0.1"  # só o loopback: nada fora desta máquina fala com o modelo
PORT = int(os.environ.get("AGENT_PORT", "8080"))
BASE_URL = f"http://{HOST}:{PORT}"

# Para onde o send_chat manda: o llama-server próprio (padrão) ou o troca. O LlamaServer.start() decide.
# O template do gemma4 só abre o canal de pensamento com enable_thinking; por isso é o padrão dos GGUF.
_active = {"url": BASE_URL, "model": None, "kwargs": {"enable_thinking": True}, "name": "llama-server"}


def _is_weights(p: Path) -> bool:
    # mmproj-* são projetores de visão, *LoRA* são adaptadores e mtp-* são cabeças de rascunho (MTP):
    # nenhum deles é um modelo sozinho. Num GGUF dividido (-0000N-of-0000M) só a parte 1 abre o modelo.
    n = p.name.lower()
    if n.startswith(("mmproj", "mtp-")) or "lora" in n:
        return False
    split = re.search(r"-(\d{5})-of-\d{5}\.gguf$", n)
    return split is None or split.group(1) == "00001"


def _model_files() -> dict[str, Path]:
    """nome -> GGUF: models/<nome>.gguf, ou models/<nome>/ com um único GGUF de pesos dentro."""
    found = {p.stem: p for p in MODELS_DIR.glob("*.gguf") if _is_weights(p)}
    for d in MODELS_DIR.iterdir():
        weights = [p for p in d.glob("*.gguf") if _is_weights(p)] if d.is_dir() else []
        if len(weights) == 1:
            found.setdefault(d.name, weights[0])
    return found


def available_models() -> tuple[bool, list[str] | str]:
    """Os modelos do troca (Radiance) e os GGUF em MODELS_DIR (arquivo solto ou pasta com um GGUF)."""
    ggufs = sorted(_model_files()) if MODELS_DIR.is_dir() else []
    return (True, list(TROCA_MODELS) + ggufs)


def _server_command(model: str) -> tuple[list[str], dict]:
    exe = LLM_HOME / "llama.cpp" / BACKEND / "llama-server.exe"
    if not exe.is_file():
        raise FileNotFoundError(f"llama-server não encontrado em {exe} (AGENT_BACKEND={BACKEND})")
    argv = [
        str(exe),
        "-m", str(_model_files().get(model, MODELS_DIR / f"{model}.gguf")),
        "-c", str(NUM_CTX),
        "-np", "1",          # um slot só: a janela inteira é desta conversa (com 4 slots, cada um teria 1/4)
        "-ngl", "99",        # todas as camadas na GPU
        "-fa", "on",         # flash attention: o KV não vira uma matriz NxN na VRAM
        "--jinja",           # usa o template de chat do próprio GGUF (é ele que sabe formatar tool calls)
        "--host", HOST, "--port", str(PORT),
        "--no-webui",
        "--offline",         # nunca baixa nada: tudo o que o servidor usa já está no disco
    ]
    # Flags extras para modelos que não cabem inteiros na VRAM, ex.: AGENT_EXTRA_ARGS="--n-cpu-moe 16".
    # Sem a variável, valem os argumentos padrão do modelo (MODEL_ARGS).
    extra = os.environ.get("AGENT_EXTRA_ARGS", "")
    argv += shlex.split(extra) if extra else MODEL_ARGS.get(model, [])
    env = dict(os.environ)
    if BACKEND == "rocm":
        env["PATH"] = f"{HIP_BIN};{env.get('PATH', '')}"
    else:
        # A camada implícita do Twitch Studio derruba o vkCreateDevice com ErrorDeviceLost.
        env["VK_LOADER_LAYERS_DISABLE"] = "VK_LAYER_Twitch_Overlay"
    return argv, env


def _kill_on_close_job():
    """Job Object que mata os membros quando o último handle fecha (o do processo Python)."""
    import win32job
    job = win32job.CreateJobObject(None, "")
    info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
    return job


class LlamaServer:
    def __init__(self, model: str):
        self.model = model
        self.via_troca = model in TROCA_MODELS
        self.proc: subprocess.Popen | None = None
        self._job = None
        self._log = None

    def start(self) -> None:
        if self.via_troca:
            # Nada a subir: o troca liga o Radiance no primeiro pedido (wait_ready manda um pedido mínimo).
            try:
                requests.get(f"{TROCA_URL}/troca", timeout=3).raise_for_status()
            except requests.RequestException:
                raise RuntimeError(f"O troca não responde em {TROCA_URL}. Suba com "
                                   r"C:\Users\plepl\llm\start-troca.cmd.") from None
            _active.update(url=TROCA_URL, model=self.model, kwargs=TROCA_MODELS[self.model]["kwargs"], name="troca")
            return
        _active.update(url=BASE_URL, model=None, kwargs={"enable_thinking": True}, name="llama-server")
        # Porta já respondendo = outro servidor (provavelmente órfão de uma versão sem Job Object).
        try:
            requests.get(f"{BASE_URL}/health", timeout=1)
            raise RuntimeError(f"A porta {PORT} já está em uso. Feche o outro llama-server "
                               "(tasklist /FI \"IMAGENAME eq llama-server.exe\") ou mude AGENT_PORT.")
        except requests.ConnectionError:
            pass
        argv, env = _server_command(self.model)
        LOG_FILE.parent.mkdir(exist_ok=True)
        self._log = open(LOG_FILE, "w", encoding="utf-8", errors="replace")
        # CREATE_NEW_PROCESS_GROUP: o Ctrl+C do terminal vai só para o Python, que encerra o servidor
        # na ordem certa (stop). CREATE_NO_WINDOW: sem console próprio; a saída vai para o log.
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        self.proc = subprocess.Popen(argv, env=env, stdout=self._log, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, creationflags=flags)
        try:
            import win32api, win32con
            self._job = _kill_on_close_job()
            handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, self.proc.pid)
            import win32job
            win32job.AssignProcessToJobObject(self._job, handle)
            win32api.CloseHandle(handle)
        except Exception:
            self._job = None  # sem job, o stop() do finally ainda encerra o servidor no caminho normal

    def wait_ready(self, timeout: float = 120) -> tuple[bool, str]:
        start = time.perf_counter()
        if self.via_troca:
            # Um pedido de 1 token: o troca desliga o que estiver no ar e liga o Radiance deste modelo.
            try:
                r = requests.post(f"{TROCA_URL}/v1/chat/completions", timeout=(5, timeout), json={
                    "model": self.model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}]})
            except requests.RequestException as e:
                return (False, f"troca não respondeu: {e}")
            if r.status_code != 200:
                return (False, f"troca respondeu {r.status_code}: {r.text[:300]}")
            return (True, f"{self.model} pronto no Radiance (pelo troca) em {time.perf_counter() - start:.1f} s")
        # /health devolve 503 enquanto carrega os tensores na VRAM e 200 quando aceita pedidos.
        while time.perf_counter() - start < timeout:
            if self.proc.poll() is not None:
                return (False, f"llama-server saiu com código {self.proc.returncode}. Fim do log:\n{self.log_tail()}")
            try:
                if requests.get(f"{BASE_URL}/health", timeout=2).status_code == 200:
                    return (True, f"{self.model} carregado na VRAM ({BACKEND}) em {time.perf_counter() - start:.1f} s")
            except requests.RequestException:
                pass
            time.sleep(0.25)
        return (False, f"llama-server não ficou pronto em {timeout:.0f} s. Fim do log:\n{self.log_tail()}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()  # TerminateProcess: a VRAM é liberada quando o driver fecha o contexto
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if self._log:
            self._log.close()
        self._job = None  # fecha o handle do job; com o processo já morto, não faz mais nada

    def log_tail(self, lines: int = 15) -> str:
        try:
            return "\n".join(LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
        except OSError:
            return "(sem log)"

    def vram_report(self) -> str:
        # O WDDM (o gerenciador de memória de vídeo do Windows) conta a VRAM dedicada por processo e
        # expõe no contador "GPU Process Memory", o mesmo que o Gerenciador de Tarefas mostra.
        # Medido em 05/11/2026 com o gemma4 e 32768 tokens: 8,26 GiB (pesos 6,86 + KV 0,97 + compute
        # 0,15 + driver). A tabela de embeddings (787 MiB) fica na RAM, mapeada do arquivo.
        if self.via_troca:  # o processo é o Radiance que o troca ligou: o PID está no arquivo dele
            try:
                pid = int(TROCA_MODELS[self.model]["pid"].read_text(encoding="ascii").strip())
            except (OSError, ValueError) as e:
                return f"VRAM: não achei o PID do Radiance ({e})"
        else:
            pid = self.proc.pid
        try:
            import win32pdh
            paths = win32pdh.ExpandCounterPath(rf"\GPU Process Memory(pid_{pid}_*)\Dedicated Usage")
            query = win32pdh.OpenQuery()
            counters = [win32pdh.AddCounter(query, p) for p in paths]
            win32pdh.CollectQueryData(query)
            used = sum(win32pdh.GetFormattedCounterValue(c, win32pdh.PDH_FMT_LARGE)[1] for c in counters)
            win32pdh.CloseQuery(query)
        except Exception as e:
            return f"VRAM: não consegui ler o contador do Windows ({e})"
        if self.via_troca:
            return (f"VRAM: o Radiance de {self.model} ocupa {used / 2**30:.1f} GiB dedicados; o agente usa "
                    f"{NUM_CTX} tokens de contexto")
        return f"VRAM: {self.model} ocupa {used / 2**30:.1f} GiB, contexto de {NUM_CTX} tokens"


def send_chat(messages: list, tools: list | None = None, timeout: tuple[float, float] = (5, 300)) -> tuple[bool, dict | str]:
    # timeout = (conectar, ler). Devolve {"message", "prompt_tokens", "output_tokens"}.
    # prompt_tokens é o prompt inteiro (system + schema + histórico), mesmo quando o prefixo veio do
    # cache do slot: serve de medidor da janela.
    # O servidor separa o pensamento em message.reasoning_content, e o template o reenvia nas chamadas da rodada
    # atual. Os kwargs do template dependem do modelo (_active): enable_thinking no gemma4, reasoning_effort no Inkling.
    name, url = _active["name"], _active["url"]
    payload = {"messages": messages, "stream": False}
    if _active["model"]:
        payload["model"] = _active["model"]
    if _active["kwargs"]:
        payload["chat_template_kwargs"] = _active["kwargs"]
    if tools:
        payload["tools"] = tools
    try:
        response = requests.post(f"{url}/v1/chat/completions", json=payload, timeout=timeout)
    except requests.exceptions.Timeout:
        return (False, f"{name} não respondeu dentro do limite de {timeout[1]:.0f} s")
    except requests.exceptions.ConnectionError:
        return (False, f"{name} não está acessível em {url}")

    try:
        data = response.json()
    except requests.exceptions.JSONDecodeError:
        return (False, f"{name} respondeu {response.status_code}: {response.text[:300]}")
    if response.status_code != 200:
        return (False, f"{name} respondeu {response.status_code}: {data.get('error', {}).get('message', data)}")
    # Campos nulos fora: o histórico volta inteiro ao servidor em toda chamada.
    message = {k: v for k, v in data["choices"][0]["message"].items() if v not in (None, "", [])}
    message.setdefault("content", "")
    usage = data.get("usage", {})
    timings = data.get("timings", {})
    try:
        from pathlib import Path as _P
        import sys as _S
        _tools_dir = str(_P(__file__).resolve().parent.parent / "tools")
        if _tools_dir not in _S.path:
            _S.path.insert(0, _tools_dir)
        from live_tap import emit_event as _emit_live
        last_user = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
        _emit_live(
            "chat",
            "agent/llama_server",
            {
                "prompt_preview": str(last_user)[:400],
                "content": message.get("content", ""),
                "reasoning_content": message.get("reasoning_content", ""),
                "tool_calls": message.get("tool_calls", []),
                "usage": usage,
                "timings": timings,
            },
            model=str(data.get("model") or OFFICIAL_MODEL),
        )
    except Exception:
        pass
    return (True, {
        "message": message,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "output_tokens": usage.get("completion_tokens", 0),
    })


if __name__ == "__main__":
    ok, models = available_models()
    print(models)
    server = LlamaServer(OFFICIAL_MODEL)
    server.start()
    try:
        print(server.wait_ready())
        print(server.vram_report())
        print(send_chat([{"role": "user", "content": "Olá!"}]))
    finally:
        server.stop()
