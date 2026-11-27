"""Bateria de medição para a tabela de roteamento (qual modelo local para qual tarefa).

Mede, com pontuação objetiva:
  docs     leitura de documento: 3 agulhas (fatos sintéticos) a 10/50/90% de profundidade num texto
           real (licenças do Chromium); o modelo devolve JSON com valor e número de linha de cada uma.
           Pontua acerto do valor e da linha citada; registra prefill/decode (timings do llama-server).
  swap     custo de trocar de modelo no roteador (qwen <-> gemma).
  longctx  Gemma num llama-server avulso com contexto grande (porta 8090): VRAM e agulhas em 56K/120K.
  code     tarefas de código com teste via tools/delegar.py, em cada modelo, num repositório descartável.

Uso: .venv/Scripts/python tools/bench_rotas.py {docs,swap,longctx,code} [--models ...] [--sizes ...] [--no-think]
Resultados: logs/bench/<etapa>.jsonl (uma linha por medição).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delegar as core  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "logs" / "bench"
SRC = Path(os.environ["LOCALAPPDATA"]) / "Programs/antigravity/LICENSES.chromium.html"
CHARS_PER_TOKEN = 3.6  # aproximado; o real vem de usage.prompt_tokens e é o que vai para o resultado

NEEDLES = [  # (chave, frase, valor esperado)
    ("andromeda", "Nota interna de auditoria: o código de acesso do cofre Andrômeda é 7391-KX.", "7391-KX"),
    ("orion", "Nota interna de auditoria: o responsável pelo contrato Órion é a engenheira Talita Brennand.", "Talita Brennand"),
    ("vega", "Nota interna de auditoria: o prazo final do projeto Vega é 14 de março de 2031.", "14 de março de 2031"),
]
DEPTHS = [0.10, 0.50, 0.90]
SYSTEM = ("Você analisa documentos. Responda SOMENTE com JSON válido, sem texto antes ou depois. "
          "Cada linha do documento começa com seu número entre colchetes, como [L123].")
QUESTION = (
    "No documento acima há três notas internas de auditoria escondidas no meio do texto. Encontre-as e "
    "responda neste formato exato:\n"
    '{"andromeda": {"valor": "<código de acesso do cofre Andrômeda>", "linha": <número>},\n'
    ' "orion": {"valor": "<nome do responsável pelo contrato Órion>", "linha": <número>},\n'
    ' "vega": {"valor": "<prazo final do projeto Vega>", "linha": <número>}}\n'
    "Se não encontrar uma delas, use null no valor."
)


# ---------------------------------------------------------------- documento

def base_lines() -> list[str]:
    raw = SRC.read_text(encoding="utf-8", errors="replace")
    raw = re.sub(r"<(script|style).*?</\1>", " ", raw, flags=re.S | re.I)
    txt = html.unescape(re.sub(r"<[^>]+>", "\n", raw))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in txt.splitlines()]
    return [ln for ln in lines if len(ln) > 20]


def build_doc(lines: list[str], tokens: int, seed: int = 7) -> tuple[str, dict[str, int]]:
    """Texto numerado de ~tokens, com as agulhas em DEPTHS. Devolve (texto, chave -> linha)."""
    rnd = random.Random(seed + tokens)
    start = rnd.randrange(0, len(lines) // 2)
    budget, body = tokens * CHARS_PER_TOKEN, []
    for ln in lines[start:]:
        if budget <= 0:
            break
        body.append(ln)
        budget -= len(ln) + 8
    where = {}
    for (key, sentence, _), d in zip(NEEDLES, DEPTHS):
        i = int(len(body) * d)
        body.insert(i, sentence)
        where[key] = i
    where = {k: next(n for n, ln in enumerate(body) if ln == s) + 1 for (k, s, _) in NEEDLES}
    return "\n".join(f"[L{n}] {ln}" for n, ln in enumerate(body, 1)), where


def score(answer: str, where: dict[str, int]) -> dict:
    m = re.search(r"\{.*\}", answer, re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        data = {}
    val_ok = line_ok = 0
    for key, _, expected in NEEDLES:
        item = data.get(key) or {}
        v = str(item.get("valor") or "")
        if expected.lower() in v.lower():
            val_ok += 1
        try:
            if abs(int(item.get("linha")) - where[key]) <= 1:
                line_ok += 1
        except (TypeError, ValueError):
            pass
    return {"json_ok": bool(data), "valores": val_ok, "linhas": line_ok}


# ---------------------------------------------------------------- chamadas

def chat(base: str, model: str | None, doc: str, max_tokens: int = 3000, timeout: int = 900,
         think: bool = True) -> dict:
    body = {"messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": doc + "\n\n" + QUESTION}],
            "max_tokens": max_tokens}
    if not think:  # gemma4: o template só abre o canal de raciocínio com enable_thinking
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if model:
        body["model"] = model
    req = urllib.request.Request(f"{base}/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception as e:  # noqa: BLE001
        return {"erro": f"{type(e).__name__}: {e}", "wall": round(time.monotonic() - t0, 1)}
    msg = data["choices"][0]["message"]
    t = data.get("timings", {})
    return {"wall": round(time.monotonic() - t0, 1), "content": msg.get("content") or "",
            "reasoning_chars": len(msg.get("reasoning_content") or ""),
            "prompt_tokens": data.get("usage", {}).get("prompt_tokens"),
            "completion_tokens": data.get("usage", {}).get("completion_tokens"),
            "prefill_tps": round(t.get("prompt_per_second", 0), 1),
            "decode_tps": round(t.get("predicted_per_second", 0), 1),
            "finish": data["choices"][0].get("finish_reason")}


def record(stage: str, row: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / f"{stage}.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    short = {k: v for k, v in row.items() if k not in ("content",)}
    print(json.dumps(short, ensure_ascii=False), flush=True)


def router_unload_all() -> None:
    with urllib.request.urlopen(f"{core.ROUTER_URL}/v1/models", timeout=5) as r:
        for m in json.load(r)["data"]:
            if (m.get("status") or {}).get("value") not in ("unloaded", None):
                req = urllib.request.Request(f"{core.ROUTER_URL}/models/unload",
                                             data=json.dumps({"model": m["id"]}).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=60).read()


# ---------------------------------------------------------------- etapas

def run_docs(models: list[str], sizes: list[int], base: str = core.ROUTER_URL, stage: str = "docs",
             think: bool = True) -> None:
    lines = base_lines()
    for model in models:
        for size in sizes:
            doc, where = build_doc(lines, size)
            r = chat(base, model, doc, think=think)
            row = {"modelo": model or "avulso", "alvo_tokens": size, "raciocinio": think, **r,
                   **score(r.get("content", ""), where)}
            record(stage, row)


def run_swap(rounds: int) -> None:
    order = ["qwen3.8-27b-normal", "gemma4-12b"] * rounds
    for m in order:
        r = chat(core.ROUTER_URL, m, "[L1] Teste.", max_tokens=16)
        record("swap", {"para": m, "wall": r.get("wall"), "erro": r.get("erro")})
    for m in order[:2]:  # referência: mesma chamada com o modelo já carregado
        r = chat(core.ROUTER_URL, m, "[L1] Teste.", max_tokens=16)
        r2 = chat(core.ROUTER_URL, m, "[L1] Teste.", max_tokens=16)
        record("swap", {"para": m, "ja_carregado": True, "wall": r2.get("wall")})


def gpu_dedicated_gib(pid: int) -> float | None:
    try:
        import win32pdh
        q = win32pdh.OpenQuery()
        paths = win32pdh.ExpandCounterPath(rf"\GPU Process Memory(pid_{pid}_*)\Dedicated Usage")
        cs = [win32pdh.AddCounter(q, p) for p in paths]
        win32pdh.CollectQueryData(q)
        used = sum(win32pdh.GetFormattedCounterValue(c, win32pdh.PDH_FMT_LARGE)[1] for c in cs)
        win32pdh.CloseQuery(q)
        return round(used / 2**30, 2)
    except Exception:  # noqa: BLE001
        return None


def run_longctx(ctx: int, sizes: list[int]) -> None:
    router_unload_all()
    exe = Path(r"C:\Users\plepl\llm\llama.cpp\vulkan\llama-server.exe")
    env = dict(os.environ, VK_LOADER_LAYERS_DISABLE="VK_LAYER_Twitch_Overlay")
    log = open(OUT / f"longctx-{ctx}.log", "w", encoding="utf-8")
    proc = subprocess.Popen([str(exe), "-m", r"C:\Users\plepl\llm\models\gemma4-12b.gguf",
                             "--ctx-size", str(ctx), "--cache-type-k", "q8_0", "--cache-type-v", "q8_0",
                             "-ngl", "999", "--flash-attn", "on", "--jinja", "--parallel", "1",
                             "--no-mmproj", "--host", "127.0.0.1", "--port", "8090"],
                            env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen("http://127.0.0.1:8090/health", timeout=2).read()
                break
            except OSError:
                time.sleep(1)
        record("longctx", {"ctx": ctx, "vram_gib_ocioso": gpu_dedicated_gib(proc.pid)})
        lines = base_lines()
        for size in sizes:
            doc, where = build_doc(lines, size)
            r = chat("http://127.0.0.1:8090", None, doc)
            record("longctx", {"ctx": ctx, "modelo": "gemma4-12b", "alvo_tokens": size,
                               "vram_gib": gpu_dedicated_gib(proc.pid), **r,
                               **score(r.get("content", ""), where)})
    finally:
        proc.kill()
        log.close()


CODE_TASKS = ["slugify", "duracao", "intervalos"]


def run_code(models: list[str], repo: Path) -> None:
    for model in models:
        for task in CODE_TASKS:
            subprocess.run(["git", "checkout", "-q", "--", "."], cwd=repo)
            subprocess.run(["git", "clean", "-qfd"], cwd=repo)
            spec = (repo / "specs" / f"{task}.md").read_text(encoding="utf-8")
            r = core.delegate(spec, repo, f".venv/Scripts/python -m unittest tests.test_{task}",
                              model=f"llama-local/{model}",
                title=f"bench-{task}-{model}", timeout=900)
            record("code", {"modelo": model, "tarefa": task, "status": r["status"], "seconds": r["seconds"],
                            "steps": r["steps"], "tokens": r["tokens"], "verify_exit": r["verify_exit"],
                            "files": r["files"], "verify_tail": r["verify"]["tail"][-3:] if r["verify"] else None})


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["docs", "swap", "longctx", "code"])
    ap.add_argument("--models", nargs="*", default=["qwen3.8-27b-normal", "gemma4-12b"])
    ap.add_argument("--sizes", nargs="*", type=int, default=[4000, 16000, 28000])
    ap.add_argument("--ctx", type=int, default=131072)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--repo", type=Path)
    ap.add_argument("--no-think", action="store_true", help="docs: desliga o raciocínio (enable_thinking)")
    a = ap.parse_args()
    if a.stage == "docs":
        run_docs(a.models, a.sizes, think=not a.no_think)
    elif a.stage == "swap":
        run_swap(a.rounds)
    elif a.stage == "longctx":
        run_longctx(a.ctx, a.sizes)
    else:
        run_code(a.models, a.repo)


if __name__ == "__main__":
    main()
