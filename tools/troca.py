"""Roteador local (porta 8090): um endereço só para o OpenCode, que liga o servidor certo para cada modelo.

- qwen4-35b -> Radiance (porta 8000, start-radiance.cmd / stop-radiance.cmd)
- qualquer outro (presets do models.ini, como o Inkling) -> router do llama.cpp (porta 8080)

A VRAM é de um só: antes de ligar um, desliga o outro. A troca espera os pedidos em andamento no servidor atual
terminarem; pedidos para o mesmo servidor passam direto. Respostas em streaming (SSE) são repassadas como chegam.

uso: python tools/troca.py   (sobe pelo C:\\Users\\plepl\\llm\\start-troca.cmd, no boot)
Estado: GET /troca  -> {"ativo": "radiance" | "llama" | null, "em_andamento": n}
"""
import http.client
import json
import os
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
RADIANCE_MODELS = {"qwen4-35b"}
BACKENDS = {
    "radiance": {"port": 8000, "exe": "radiance.exe", "ready": "/v1/models",
                 "start": LLM / "start-radiance.cmd", "stop": LLM / "stop-radiance.cmd"},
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
    out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {BACKENDS[name]['exe']}"], capture_output=True,
                         text=True, creationflags=NO_WINDOW).stdout
    return BACKENDS[name]["exe"].lower() in out.lower()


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
    if name == "radiance":  # o script espera o modelo carregar e volta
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
            other = next(n for n in BACKENDS if n != target)
            if running(other):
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
    return "radiance" if model.split("/")[-1] in RADIANCE_MODELS else "llama"


def router_models() -> list[str]:
    ini = (LLM / "models.ini").read_text(encoding="utf-8", errors="replace")
    return [l.strip()[1:-1] for l in ini.splitlines() if l.strip().startswith("[") and l.strip() != "[*]"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # fecha a conexão no fim: o streaming vai sem Content-Length

    def log_message(self, *a):
        pass

    def send_json(self, code: int, obj) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/troca", "/health"):
            return self.send_json(200, {"ativo": state["ativo"], "em_andamento": state["em_andamento"]})
        if self.path.rstrip("/") == "/v1/models":
            ids = sorted(RADIANCE_MODELS) + router_models()
            return self.send_json(200, {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]})
        self.send_json(404, {"error": {"message": f"rota desconhecida: {self.path}"}})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            model = json.loads(body).get("model", "")
        except ValueError:
            return self.send_json(400, {"error": {"message": "corpo não é JSON"}})
        target = backend_for(model)
        try:
            acquire(target)
        except Exception as e:  # noqa: BLE001 - o erro vai ao cliente
            log(f"falha ao ligar {target}: {e}")
            return self.send_json(503, {"error": {"message": f"troca: {e}"}})
        try:
            self.forward(target, body)
        finally:
            release()

    def forward(self, target: str, body: bytes) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", BACKENDS[target]["port"], timeout=3600)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length", "connection")}
        headers["Content-Length"] = str(len(body))
        try:
            conn.request("POST", self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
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
