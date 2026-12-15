"""Roteador local (porta 8090): um endereço só para o OpenCode, que liga o servidor certo para cada modelo.

- qwen4-35b -> Radiance (porta 8000, start-radiance.cmd / stop-radiance.cmd)
- inkling2-mini-abl -> um segundo Radiance (porta 8001, start-radiance-inkling.cmd / stop-radiance-inkling.cmd),
  desde 14/12/2026. Os dois Radiance são o mesmo radiance.exe: cada um é reconhecido pelo seu arquivo de PID.
  (No mesmo YAML, num grupo exclusive, nenhum dos dois carregava: "the fleet has no room for it".)
- qualquer outro (presets do models.ini, como o Gemma) -> router do llama.cpp (porta 8080)

A VRAM é de um só: antes de ligar um, desliga o outro. A troca espera os pedidos em andamento no servidor atual
terminarem; pedidos para o mesmo servidor passam direto. Respostas em streaming (SSE) são repassadas como chegam.

uso: python tools/troca.py   (sobe pelo C:\\Users\\plepl\\llm\\start-troca.cmd, no boot)
Estado: GET /troca  -> {"ativo": "radiance" | "inkling" | "llama" | null, "em_andamento": n}

Harnesses de escrita (09/12/2026):
- GET /mikupad serve o Mikupad (um HTML só) da mesma origem do troca, então ele nem precisa de CORS.
- CORS só para páginas locais (http://127.0.0.1:* e http://localhost:*): um site qualquer aberto no navegador
  não consegue usar o modelo nem provocar troca.
- GET desconhecido (ex.: /props) é repassado ao servidor que já está no ar; POST sem "model" também. Nenhum dos
  dois provoca troca.
"""
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LLM = Path(os.environ.get("TROCA_LLM_DIR", r"C:\Users\plepl\llm"))
PORT = int(os.environ.get("TROCA_PORT", "8090"))
LOG = LLM / "troca.log"
MIKUPAD = LLM / "mikupad" / "mikupad.html"
LOCAL_ORIGIN = re.compile(r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")
# Modelo -> servidor; o que não estiver aqui vai ao router do llama.cpp.
MODEL_BACKEND = {"qwen4-35b": "radiance", "inkling2-mini-abl": "inkling"}
# Modelos em que a mensagem de sistema vira mensagem de usuário. Medido em 09/12/2026 no Gemma 4 heretic: com
# texto de sistema + histórico ele pulou o raciocínio em 0 de 5 tentativas (enable_thinking ligado); com o mesmo
# texto no papel de usuário pensou em 8 de 8. O Gemma 3 já não tinha papel de sistema.
SYSTEM_AS_USER_PREFIXES = ("gemma4",)
BACKENDS = {
    "radiance": {"port": 8000, "exe": "radiance.exe", "ready": "/v1/models", "pid": LLM / "radiance" / "radiance.pid",
                 "start": LLM / "start-radiance.cmd", "stop": LLM / "stop-radiance.cmd"},
    "inkling": {"port": 8001, "exe": "radiance.exe", "ready": "/v1/models",
                "pid": LLM / "radiance" / "inkling-abl.pid",
                "start": LLM / "start-radiance-inkling.cmd", "stop": LLM / "stop-radiance-inkling.cmd"},
    "llama": {"port": 8080, "exe": "llama-server.exe", "ready": "/v1/models",
              "start": LLM / "start-opencode-router.cmd", "stop": LLM / "stop-opencode-router.cmd"},
}
START_TIMEOUT_S = 300
NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200  # CREATE_NEW_PROCESS_GROUP

# System32 na frente: aberto de um Git Bash, o find.exe do Unix vinha antes e quebrava os .cmd.
SYS = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
ENV = {**os.environ, "PATH": SYS + os.pathsep + os.environ.get("PATH", "")}

cond = threading.Condition()
state = {"ativo": None, "em_andamento": 0}


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    if sys.stdout:  # pythonw (boot) não tem console
        print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def running(name: str) -> bool:
    """Com arquivo de PID (os dois Radiance, mesmo radiance.exe): aquele PID vivo e com o nome do programa.
    Sem ele (o router do llama.cpp): qualquer processo com o nome do programa."""
    b = BACKENDS[name]
    filtro = [f"IMAGENAME eq {b['exe']}"]
    if "pid" in b:
        try:
            filtro += ["/FI", f"PID eq {int(b['pid'].read_text(encoding='ascii').strip())}"]
        except (OSError, ValueError):
            return False
    out = subprocess.run(["tasklist", "/FI", *filtro], capture_output=True,
                         text=True, errors="replace", creationflags=NO_WINDOW).stdout
    return b["exe"].lower() in (out or "").lower()


def ready(name: str) -> bool:
    b = BACKENDS[name]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{b['port']}{b['ready']}", timeout=3) as r:
            return r.status == 200
    except OSError:
        return False


def detect() -> str | None:
    return next((n for n in BACKENDS if running(n)), None)


def stop(name: str) -> None:
    log(f"desligando {name}")
    subprocess.run(["cmd", "/c", str(BACKENDS[name]["stop"])], capture_output=True, creationflags=NO_WINDOW, env=ENV)
    for _ in range(60):
        if not running(name):
            return
        time.sleep(1)
    raise RuntimeError(f"{name} não desligou em 60 s")


def start(name: str) -> None:
    log(f"ligando {name}")
    script = str(BACKENDS[name]["start"])
    if name != "llama":  # os scripts do Radiance esperam o servidor responder e voltam
        subprocess.run(["cmd", "/c", script], capture_output=True, creationflags=NO_WINDOW, env=ENV)
    else:  # o router roda em primeiro plano: fica num processo à parte
        # Sem DETACHED_PROCESS: com ele o llama-server não subia (07/12). Saída do console em router-console.log.
        out = open(LLM / "router-console.log", "w", encoding="utf-8", errors="replace")
        subprocess.Popen(["cmd", "/c", script], stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                         creationflags=NEW_GROUP | NO_WINDOW, env=ENV)
    t0 = time.time()
    while time.time() - t0 < START_TIMEOUT_S:
        if ready(name):
            log(f"{name} pronto em {time.time() - t0:.0f} s")
            return
        time.sleep(1)
    raise RuntimeError(f"{name} não ficou pronto em {START_TIMEOUT_S} s")


def acquire(target: str) -> None:
    """Garante o servidor `target` ligado (e o outro desligado) e conta o pedido como em andamento."""
    with cond:
        while state["ativo"] not in (None, target) and state["em_andamento"] > 0:
            cond.wait()
        if state["ativo"] != target or not running(target):
            for other in BACKENDS:  # a VRAM é de um só: desliga qualquer outro que esteja no ar
                if other != target and running(other):
                    stop(other)
            state["ativo"] = None
            if not running(target) or not ready(target):
                start(target)
            state["ativo"] = target
        state["em_andamento"] += 1


def release() -> None:
    with cond:
        state["em_andamento"] -= 1
        cond.notify_all()


def backend_for(model: str) -> str:
    return MODEL_BACKEND.get(model.split("/")[-1], "llama")


def system_as_user(model: str, data: dict) -> bool:
    """Troca o papel system por user nas mensagens, para os modelos de SYSTEM_AS_USER_PREFIXES. True se mudou."""
    if not model.split("/")[-1].startswith(SYSTEM_AS_USER_PREFIXES):
        return False
    changed = False
    for m in data.get("messages") or []:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            m["role"] = "user"
            changed = True
    return changed


def router_models() -> list[str]:
    ini = (LLM / "models.ini").read_text(encoding="utf-8", errors="replace")
    return [l.strip()[1:-1] for l in ini.splitlines() if l.strip().startswith("[") and l.strip() != "[*]"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # fecha a conexão no fim: o streaming vai sem Content-Length

    def log_message(self, *a):
        pass

    def cors(self) -> None:
        """Libera só origens locais. Sem cabeçalho, o navegador barra a página de fora."""
        origin = self.headers.get("Origin", "")
        if LOCAL_ORIGIN.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             self.headers.get("Access-Control-Request-Headers") or "*")

    def send_body(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.cors()
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code: int, obj) -> None:
        self.send_body(code, json.dumps(obj).encode(), "application/json")

    def do_OPTIONS(self):  # preflight do navegador
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path in ("/troca", "/health"):
            return self.send_json(200, {"ativo": state["ativo"], "em_andamento": state["em_andamento"]})
        if self.path.rstrip("/") == "/v1/models":
            ids = sorted(MODEL_BACKEND) + router_models()
            return self.send_json(200, {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]})
        if self.path.rstrip("/") == "/mikupad":
            if not MIKUPAD.is_file():
                return self.send_json(404, {"error": {"message": f"Mikupad não instalado em {MIKUPAD}"}})
            return self.send_body(200, MIKUPAD.read_bytes(), "text/html; charset=utf-8")
        # Qualquer outro GET (ex.: /props) vai ao servidor que já está no ar, sem provocar troca.
        target = state["ativo"]
        if not target or not running(target):
            return self.send_json(404, {"error": {"message": f"rota desconhecida e nenhum servidor no ar: {self.path}"}})
        self.serve(target, "GET", b"")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            data = json.loads(body)
        except ValueError:
            return self.send_json(400, {"error": {"message": "corpo não é JSON"}})
        model = data.get("model") if isinstance(data, dict) else None
        if model:
            target = backend_for(model)
        else:  # sem "model" (ex.: /tokenize): fica no servidor atual, não derruba o que está na VRAM
            target = state["ativo"]
            if not target:
                return self.send_json(400, {"error": {"message": 'troca: pedido sem "model" e nenhum servidor no ar'}})
        if model and system_as_user(model, data):
            body = json.dumps(data).encode()
        self.serve(target, "POST", body)

    def serve(self, target: str, method: str, body: bytes) -> None:
        try:
            acquire(target)
        except Exception as e:  # noqa: BLE001 - o erro vai ao cliente
            log(f"falha ao ligar {target}: {e}")
            return self.send_json(503, {"error": {"message": f"troca: {e}"}})
        try:
            self.forward(target, method, body)
        finally:
            release()

    def forward(self, target: str, method: str, body: bytes) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", BACKENDS[target]["port"], timeout=3600)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length", "connection")}
        headers["Content-Length"] = str(len(body))
        try:
            conn.request(method, self.path, body=body or None, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                # O CORS é decidido aqui: os cabeçalhos access-control-* do servidor de modelo não passam.
                if (k.lower() not in ("transfer-encoding", "connection", "content-length", "vary")
                        and not k.lower().startswith("access-control-")):
                    self.send_header(k, v)
            self.cors()
            self.end_headers()
            while chunk := resp.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # o cliente desistiu
        finally:
            conn.close()


def main() -> None:
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8")
    state["ativo"] = detect()
    log(f"troca na porta {PORT}; servidor ativo: {state['ativo']}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
