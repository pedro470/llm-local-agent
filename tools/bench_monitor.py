#!/usr/bin/env python3
"""Monitor visual nativo (Tkinter GDI, 0 MB VRAM) para acompanhar benchmarks locais.

Uso:
    .venv\\Scripts\\pythonw.exe tools\\bench_monitor.py [pasta_bench]
    .venv\\Scripts\\python.exe  tools\\bench_monitor.py --snapshot [pasta_bench]
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from pathlib import Path
from tkinter import ttk
from typing import Any

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

try:
    from bench_suite_defs import load_suite_defs
except Exception:
    def load_suite_defs(bench_dir: Path | None = None) -> dict[str, Any]:  # type: ignore[misc]
        return {"b2_cases": {}, "b1_tests": []}

try:
    from live_tap import read_live_generation
except Exception:
    def read_live_generation(bench_dir: Path | None = None) -> dict[str, Any] | None:  # type: ignore[misc]
        return None

BENCH_ROOT = Path(r"C:\Users\plepl\llm\bench")
DEFAULT_BENCH_DIR = BENCH_ROOT / "inkling2-mini"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def discover_bench_dirs() -> list[Path]:
    """Descobre dinamicamente pastas de benchmark em C:\\Users\\plepl\\llm\\bench\\ por mtime desc."""
    if not BENCH_ROOT.is_dir():
        return [DEFAULT_BENCH_DIR]
    found: list[tuple[float, Path]] = []
    markers = ("STATUS.txt", "hw_results.json", "reasoning_results.jsonl", "results.jsonl")
    for p in BENCH_ROOT.iterdir():
        if not p.is_dir():
            continue
        mtimes = [(p / m).stat().st_mtime for m in markers if (p / m).is_file()]
        if mtimes:
            found.append((max(mtimes), p))
    found.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in found] or [DEFAULT_BENCH_DIR]


def pick_default_bench_dir() -> Path:
    return discover_bench_dirs()[0]

CASES = [
    "r1-restricoes-multiturno",
    "r2-modelagem-contestacao",
    "r3-sintese-conflito-isca",
    "r4-tool-multiturno",
]

CASE_LABELS = {
    "r1-restricoes-multiturno": "R1 Restrições",
    "r2-modelagem-contestacao": "R2 Modelagem",
    "r3-sintese-conflito-isca": "R3 Síntese/Isca",
    "r4-tool-multiturno": "R4 Tools+TCO",
}

DEFAULT_MODELS_R = [
    "qwen3.8-27b-normal",
    "gemma4-26b-qat-q4",
    "gemma4-26b-q6",
]

COLORS = {
    "bg": "#121214",
    "card_bg": "#1a1a1e",
    "card_border": "#2a2a30",
    "fg": "#f4f4f5",
    "muted": "#a1a1aa",
    "accent": "#38bdf8",
    "accent_alt": "#a855f7",
    "bar_bg": "#27272a",
    "good": "#22c55e",
    "warn": "#eab308",
    "danger": "#ef4444",
    "row_alt": "#161619",
    "running_bg": "#0c2d3f",
}


# --------------------------------------------------------------------------- leitura leve do sistema e arquivos

def has_active_llama_server() -> bool:
    """Detecta llama-server.exe via Toolhelp32Snapshot (< 1 ms, sem subprocesso)."""
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == ctypes.c_void_p(-1).value:
        return False
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == "llama-server.exe":
                return True
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return False


def read_text_safe(path: Path) -> str:
    for _ in range(2):
        try:
            if path.is_file():
                return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            time.sleep(0.03)
    return ""


def read_json_safe(path: Path) -> dict[str, Any] | None:
    txt = read_text_safe(path).strip()
    if not txt:
        return None
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def read_jsonl_safe(path: Path) -> list[dict[str, Any]]:
    txt = read_text_safe(path)
    out: list[dict[str, Any]] = []
    for line in txt.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def read_tail_lines(path: Path, max_bytes: int = 12288, n_lines: int = 30) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            raw = f.read()
        txt = ANSI_RE.sub("", raw.decode("utf-8", errors="replace"))
        lines = txt.splitlines()
        if size > max_bytes and len(lines) > 1:
            lines = lines[1:]
        return lines[-n_lines:]
    except OSError:
        return []


def parse_live_log(logs_dir: Path) -> dict[str, Any]:
    """Le telemetria ao vivo das ultimas linhas do log mais recente."""
    info: dict[str, Any] = {
        "log_name": None,
        "age_s": None,
        "phase": "ocioso",
        "detail": "",
        "tail_lines": [],
    }
    if not logs_dir.is_dir():
        return info
    logs = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not logs:
        return info
    latest = logs[0]
    info["log_name"] = latest.name
    info["age_s"] = round(max(0.0, time.time() - latest.stat().st_mtime), 1)
    lines = read_tail_lines(latest, max_bytes=12288, n_lines=30)
    info["tail_lines"] = lines
    joined = "\n".join(lines)

    if not lines:
        info["phase"] = "carregando"
        info["detail"] = "Subindo servidor e alocando tensores..."
        return info

    last_line = lines[-1]
    m_tg = re.findall(r"n_gen\s*=\s*(\d+),\s*tg\s*=\s*([\d.]+)\s*t/s,\s*tg_3s\s*=\s*([\d.]+)\s*t/s", joined)
    m_pp = re.findall(r"prompt processing,\s*n_tokens\s*=\s*(\d+),\s*progress\s*=\s*([\d.]+),.*?/\s*([\d.]+)\s*tokens per second", joined)
    m_eval = re.findall(r"eval time\s*=\s*[\d.]+\s*ms\s*/\s*(\d+)\s*tokens.*?([\d.]+)\s*tokens per second", joined)

    if "server_on_li: listening" in last_line or "all slots are idle" in last_line:
        info["phase"] = "aguardando"
        info["detail"] = "Servidor pronto / trocando de prompt"
    elif "tg_3s" in last_line and m_tg:
        ngen, tg, tg3 = m_tg[-1]
        info["phase"] = "gerando"
        info["detail"] = f"Gerando: {tg3} t/s agora (média {tg} t/s | {ngen} tok)"
    elif "prompt processing" in last_line and m_pp:
        ntok, prog, pps = m_pp[-1]
        pct = float(prog) * 100.0
        info["phase"] = "prefill"
        info["detail"] = f"Lendo contexto: {pct:.0f}% ({ntok} tok @ {pps} t/s)"
    elif "loading model" in joined and "model loaded" not in joined:
        info["phase"] = "carregando"
        info["detail"] = "Carregando pesos do modelo na GPU/RAM..."
    elif m_tg:
        ngen, tg, tg3 = m_tg[-1]
        info["phase"] = "ativo"
        info["detail"] = f"Última geração: {tg3} t/s ({ngen} tok)"
    elif m_eval:
        ntok, tps = m_eval[-1]
        info["phase"] = "ativo"
        info["detail"] = f"Último eval: {tps} t/s ({ntok} tok)"
    else:
        info["phase"] = "carregando"
        info["detail"] = f"Log: {latest.name}"
    return info


# --------------------------------------------------------------------------- montagem de visões humanas (Bancada 1 e 2)

def fmt_num(val: Any, suffix: str = "", digits: int = 1) -> str:
    if val is None:
        return "—"
    try:
        return f"{float(val):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def format_hw_obs(r: dict[str, Any], is_cal: bool = False) -> str:
    if r.get("error"):
        return str(r["error"])[:65]
    notes: list[str] = []
    if r.get("n_cpu_moe") is not None:
        notes.append(f"ncmoe={r['n_cpu_moe']}")
    if is_cal and r.get("clean_vram") is not None:
        notes.append("limpo" if r["clean_vram"] else "spill/estouro")
    if r.get("vulkan_host_buf_gib"):
        notes.append(f"RAM-host {r['vulkan_host_buf_gib']:.1f}G")
    if r.get("mtp_acceptance") is not None:
        notes.append(f"MTP {r['mtp_acceptance']*100:.1f}%")
    if r.get("smoke_think_tool"):
        st = r["smoke_think_tool"]
        notes.append(f"think+tool {'OK' if st.get('ok') else 'FALHA'}")
    if r.get("needle_ok") is not None:
        toks = r.get("needle_prompt_tokens") or 0
        notes.append(f"Agulha {toks//1000}K {'OK' if r['needle_ok'] else 'ERRO'}")
    elif r.get("needle_16k_ok") is not None:
        notes.append(f"Agulha 16K {'OK' if r['needle_16k_ok'] else 'ERRO'}")
    return " | ".join(notes) if notes else "OK"


def hw_row_from_record(r: dict[str, Any], label: str | None = None, is_cal: bool = False) -> dict[str, Any]:
    tag = r.get("tag", "")
    err = r.get("error")
    bad_clean = is_cal and not r.get("clean_vram", True)
    if err:
        status = "❌ Erro"
        tag_style = "fail"
    elif bad_clean:
        status = "⚠ Spill"
        tag_style = "warn"
    else:
        status = "✅ OK"
        tag_style = "ok"

    prefill = r.get("needle_prefill_tps") if r.get("needle_prefill_tps") is not None else r.get("prefill_16k_tps")
    decode = r.get("needle_decode_tps") if r.get("needle_decode_tps") is not None else r.get("decode_tps")
    unexp = r.get("unexpected_shared_gib")
    if unexp is None:
        sha = float(r.get("vram_compartilhada_pico_gib") or r.get("vram_compartilhada_gib") or 0.0)
        vhost = float(r.get("vulkan_host_buf_gib") or 0.0)
        unexp = max(0.0, sha - vhost)

    return {
        "key": tag,
        "status": status,
        "tag_style": tag_style,
        "teste": label or tag,
        "backend": (r.get("backend") or "—").upper(),
        "mtp": "Sim" if r.get("mtp") else "Não",
        "decode": fmt_num(decode, " t/s"),
        "prefill": fmt_num(prefill, " t/s", 0),
        "vram": fmt_num(r.get("vram_dedicada_pico_gib") or r.get("vram_dedicada_gib"), " GiB", 2),
        "spill": fmt_num(unexp, " GiB", 2),
        "ram": fmt_num(r.get("ram_ws_pico_gib") or r.get("ram_ws_gib"), " GiB", 2),
        "obs": format_hw_obs(r, is_cal=is_cal),
        "raw": r,
        "log_file": r.get("log_file"),
    }


def build_hw_view(hw: dict[str, Any] | None, status_txt: str, live_log: dict[str, Any], plan: dict[str, Any] | None = None) -> dict[str, Any]:
    dec = (hw or {}).get("decision") or (hw or {}).get("step_3b_decision") or {}
    win_backend = dec.get("winner_backend") or "vulkan"
    q6_best = dec.get("q6_best_n_cpu_moe") or 15

    active_tag = None
    if live_log.get("log_name") and not str(live_log["log_name"]).startswith("reasoning-"):
        active_tag = Path(live_log["log_name"]).stem
    if "Bancada 1" in status_txt:
        m = re.search(r"\b((?:3[a-e]|f2-[^:\s]+)-[^\s.]+)", status_txt)
        if m:
            active_tag = m.group(1)

    rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def add_existing(items: list[dict[str, Any]], is_cal: bool = False) -> None:
        for r in items:
            row = hw_row_from_record(r, is_cal=is_cal)
            seen_keys.add(row["key"])
            rows.append(row)

    def add_planned(key: str, teste: str, backend: str, mtp: str, obs: str) -> None:
        if key in seen_keys:
            return
        seen_keys.add(key)
        running = active_tag == key and "Bancada 1 CONCLUIDA" not in status_txt
        rows.append({
            "key": key,
            "status": "▶ Rodando" if running else "⬜ Na fila",
            "tag_style": "running" if running else "pending",
            "teste": teste,
            "backend": backend.upper(),
            "mtp": mtp,
            "decode": "…",
            "prefill": "…",
            "vram": "…",
            "spill": "…",
            "ram": "…",
            "obs": live_log.get("detail", obs) if running else obs,
        })

    if hw and "planned_hw_tags" in hw:
        for sec_key, is_cal in (
            ("step_1_q4ks_cal", True),
            ("step_1_q4ks_bench", False),
            ("step_1_smoke", False),
            ("step_2_q8_cal", True),
            ("step_2_q8_bench", False),
            ("step_3_needle_128k", False),
            ("step_5_qat_heretic", False),
        ):
            add_existing(hw.get(sec_key) or [], is_cal=is_cal)
        if hw.get("step_4_qwen_baseline"):
            add_existing([hw["step_4_qwen_baseline"]])
        for item in hw.get("planned_hw_tags") or []:
            add_planned(
                item["key"],
                item.get("teste") or item["key"],
                item.get("backend") or "vulkan",
                item.get("mtp") or "Não",
                item.get("obs") or "Na fila",
            )
    elif (hw and any(k.startswith("step") and not k.startswith("step_3") for k in hw)) or (plan is not None and "planned_hw_tags" in plan):
        # Formato generico (ex.: inkling2-mini) + manifesto PLAN.json
        if hw:
            for k, val in hw.items():
                if not k.startswith("step"):
                    continue
                is_cal = "cal" in k
                if isinstance(val, list):
                    add_existing([x for x in val if isinstance(x, dict)], is_cal=is_cal)
                elif isinstance(val, dict) and "tag" in val:
                    add_existing([val], is_cal=is_cal)
        planned_items = (plan or {}).get("planned_hw_tags") or (hw or {}).get("planned_hw_tags") or []
        for item in planned_items:
            add_planned(
                item["key"],
                item.get("teste") or item["key"],
                item.get("backend") or "vulkan",
                item.get("mtp") or "Não",
                item.get("obs") or "Na fila",
            )
        if active_tag and active_tag not in seen_keys and "Bancada 1 CONCLUIDA" not in status_txt:
            bk_guess = "vulkan" if "vulkan" in active_tag else ("rocm" if "rocm" in active_tag else "—")
            add_planned(active_tag, active_tag, bk_guess, "Não", "Executando agora...")
    else:
        if hw:
            add_existing(hw.get("step_3a_backend_mtp") or [])
        for b in ("vulkan", "rocm"):
            for use_mtp in (False, True):
                k = f"3a-qat_q4-{b}-{'mtp' if use_mtp else 'nomtp'}"
                add_planned(k, k, b, "Sim" if use_mtp else "Não", "Comparação backend + MTP (64K)")

        if hw:
            add_existing(hw.get("step_3b_smoke") or [])
        add_planned(f"3b-smoke-custom-{win_backend}", f"3b-smoke-custom-{win_backend}", win_backend, "—", "Teste thinking + tool call")

        if hw:
            add_existing(hw.get("step_3c_q6_calibration") or [], is_cal=True)
        for ncm in (12, 15, 18, 20):
            k = f"3c-cal-q6-{win_backend}-ncmoe{ncm}"
            add_planned(k, k, win_backend, "—", f"Calibração n-cpu-moe={ncm}")

        if hw:
            add_existing(hw.get("step_3c_q6_bench") or [])
        for mtp_flag in (False, True):
            k = f"3c-q6-{win_backend}-ncmoe{q6_best}-{'mtp' if mtp_flag else 'nomtp'}"
            add_planned(k, k, win_backend, "Sim" if mtp_flag else "Não", f"Benchmark 16K Q6 (ncmoe={q6_best})")

        if hw:
            d3 = hw.get("step_3d_needle_128k") or []
            add_existing(d3)
        add_planned("3d-qat_q4-128k-q8_0", "3d-qat_q4-128k-q8_0", win_backend, "Não", "Contexto 128K + Agulha")
        add_planned("3d-q6-128k-q8_0", "3d-q6-128k-q8_0", win_backend, "—", f"Contexto 128K + Agulha (ncmoe={q6_best})")

        if hw and hw.get("step_3e_qwen_baseline"):
            add_existing([hw["step_3e_qwen_baseline"]])
        add_planned("3e-qwen3.8-27b-normal-rocm", "3e-qwen3.8-27b-normal-rocm", "rocm", "Sim", "Baseline Qwen 3.8 27B (64K)")

    done_count = sum(1 for r in rows if r["tag_style"] in ("ok", "warn", "fail"))
    return {
        "decision": dec,
        "rows": rows,
        "done": done_count,
        "total": len(rows),
    }


def format_failed_checks(row: dict[str, Any]) -> str:
    if row.get("error"):
        return f"ERRO: {str(row['error'])[:70]}"
    if row.get("passed") is None:
        return row.get("nota") or "Rodou; falta a avaliação contra o gabarito"
    checks = row.get("checks") or {}
    failed = [k for k, ok in checks.items() if not ok]
    if not failed:
        extra: list[str] = []
        if row.get("total_reasoning_chars"):
            extra.append(f"think {row['total_reasoning_chars']}c")
        if row.get("english_leak_count"):
            extra.append(f"leaks EN={row['english_leak_count']}")
        return "Todos os checks OK" + (f" ({', '.join(extra)})" if extra else "")
    return "Falhou: " + ", ".join(failed)


def build_reasoning_view(
    jsonl_rows: list[dict[str, Any]],
    status_txt: str,
    hw_done: bool,
    planned_models: list[str] | None = None,
    cases: list[str] | None = None,
    case_labels: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Bancadas novas declaram os casos em PLAN.json (planned_cases/case_labels); as antigas usam R1-R4.
    CASES = list(cases or globals()["CASES"])  # noqa: N806
    CASE_LABELS = {**globals()["CASE_LABELS"], **(case_labels or {})}  # noqa: N806
    by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
    models_seen: list[str] = []
    for r in jsonl_rows:
        m = r.get("model")
        c = r.get("case")
        rep = r.get("rep")
        if not (m and c and rep is not None):
            continue
        if m not in models_seen:
            models_seen.append(m)
        by_key[(str(m), str(c), int(rep))] = r

    if planned_models is not None:
        models_order = list(planned_models)
    elif models_seen:
        models_order = list(models_seen)
    else:
        models_order = []
    for m in models_seen:
        if m not in models_order:
            models_order.append(m)

    active_tuple: tuple[str, str, int] | None = None
    m_act = re.search(r"Rodando\s+([^\s|]+)\s*\|\s*([^\s|]+)\s*\|\s*rep\s*(\d+)", status_txt)
    if m_act and "Bancada 2 CONCLUIDA" not in status_txt:
        active_tuple = (m_act.group(1), m_act.group(2), int(m_act.group(3)))

    reps = max([1 if cases else 2] + [int(r.get("rep", 1)) for r in jsonl_rows])
    rows: list[dict[str, Any]] = []
    for mname in models_order:
        for rep in range(1, reps + 1):
            for cid in CASES:
                key = (mname, cid, rep)
                rec = by_key.get(key)
                if rec:
                    ok = bool(rec.get("passed"))
                    pending_grade = rec.get("passed") is None  # rodou, mas a nota é manual e ainda não veio
                    rows.append({
                        "key": key,
                        "status": "⏳ Avaliar" if pending_grade else ("✅ Passou" if ok else "❌ Falhou"),
                        "tag_style": "pending" if pending_grade else ("ok" if ok else "fail"),
                        "modelo": mname,
                        "caso": CASE_LABELS.get(cid, cid),
                        "case_id": cid,
                        "rep": f"#{rep}",
                        "rep_int": rep,
                        "tempo": fmt_num(rec.get("elapsed_s"), "s"),
                        "tokens": str(rec.get("total_out_tokens") or "—"),
                        "detalhes": format_failed_checks(rec),
                    })
                else:
                    running = active_tuple == key
                    rows.append({
                        "key": key,
                        "status": "▶ Rodando" if running else "⬜ Na fila",
                        "tag_style": "running" if running else "pending",
                        "modelo": mname,
                        "caso": CASE_LABELS.get(cid, cid),
                        "case_id": cid,
                        "rep": f"#{rep}",
                        "rep_int": rep,
                        "tempo": "…",
                        "tokens": "…",
                        "detalhes": "Executando agora..." if running else ("Aguardando na fila" if hw_done else "Aguardando fim da Bancada 1"),
                    })

    cards: list[dict[str, Any]] = []
    for mname in models_order:
        m_recs = [r for k, r in by_key.items() if k[0] == mname]
        passed = sum(1 for r in m_recs if r.get("passed"))
        times = [float(r["elapsed_s"]) for r in m_recs if r.get("elapsed_s") is not None]
        med_s = round(statistics.median(times), 1) if times else None
        cards.append({
            "model": mname,
            "passed": passed,
            "done": len(m_recs),
            "target": reps * len(CASES),
            "median_s": med_s,
        })

    return {
        "cards": cards,
        "rows": rows,
        "done": len(by_key),
        "total": len(models_order) * reps * len(CASES),
    }


def collect_snapshot(bench_dir: Path) -> dict[str, Any]:
    status_txt = read_text_safe(bench_dir / "STATUS.txt")
    hw = read_json_safe(bench_dir / "hw_results.json")
    plan = read_json_safe(bench_dir / "PLAN.json") or {}
    jsonl_rows = read_jsonl_safe(bench_dir / "reasoning_results.jsonl")
    live_log = parse_live_log(bench_dir / "logs")
    llama_alive = has_active_llama_server()

    hw_view = build_hw_view(hw, status_txt, live_log, plan=plan)
    hw_done = (
        hw_view["total"] == 0
        or "Bancada 1 CONCLUIDA" in status_txt
        or (
            hw is not None
            and (hw.get("step_3e_qwen_baseline") is not None or hw.get("step_4_qwen_baseline") is not None)
            and hw_view["done"] >= hw_view["total"] - 1
        )
    )
    planned_models = plan.get("planned_models") or (hw.get("planned_models") if isinstance(hw, dict) else None)
    r_view = build_reasoning_view(
        jsonl_rows, status_txt, hw_done=hw_done, planned_models=planned_models,
        cases=plan.get("planned_cases"), case_labels=plan.get("case_labels"),
    )
    live_gen = read_live_generation(bench_dir)

    return {
        "bench_dir": str(bench_dir),
        "status_txt": status_txt,
        "llama_alive": llama_alive,
        "live_log": live_log,
        "live_gen": live_gen,
        "hw": hw_view,
        "reasoning": r_view,
    }


def print_snapshot(snap: dict[str, Any]) -> None:
    print(f"=== Bench Monitor Snapshot ({snap['bench_dir']}) ===")
    print(f"llama-server ativo: {snap['llama_alive']} | Log: {snap['live_log'].get('log_name')} | {snap['live_log'].get('detail')}")
    if snap["status_txt"]:
        print("--- STATUS.txt ---")
        print(snap["status_txt"].strip())
    hw = snap["hw"]
    print(f"\n--- Bancada 1 ({hw['done']}/{hw['total']}) ---")
    if hw["decision"]:
        print("Decisão:", json.dumps(hw["decision"], ensure_ascii=False))
    for r in hw["rows"]:
        print(f"  {r['status']:10s} {r['teste']:30s} {r['backend']:6s} MTP={r['mtp']:3s} tg={r['decode']:9s} pp={r['prefill']:9s} vram={r['vram']:9s} spill={r['spill']:8s} | {r['obs']}")
    rv = snap["reasoning"]
    print(f"\n--- Bancada 2 ({rv['done']}/{rv['total']}) ---")
    for c in rv["cards"]:
        print(f"  {c['model']:22s}: {c['passed']}/{c['done']} (meta {c['target']}) | mediana {fmt_num(c['median_s'], 's')}")
    active_or_done = [r for r in rv["rows"] if r["tag_style"] != "pending"]
    for r in active_or_done:
        print(f"  {r['status']:10s} {r['modelo']:20s} {r['caso']:16s} {r['rep']} {r['tempo']:7s} | {r['detalhes']}")
    pending_n = sum(1 for r in rv["rows"] if r["tag_style"] == "pending")
    if pending_n:
        print(f"  ... + {pending_n} sessões na fila.")


# --------------------------------------------------------------------------- GUI Tkinter (Zero VRAM)

class BenchMonitorPanel(tk.Frame):
    """Painel reutilizavel (Tkinter GDI, 0 MB VRAM) para acompanhar e inspecionar Bancada 1 e 2."""

    def __init__(self, parent: tk.Widget, bench_dir: Path, *, embedded: bool = False) -> None:
        super().__init__(parent, bg=COLORS["bg"])
        self.bench_dir = bench_dir
        self.embedded = embedded
        self.running = True
        self.inspector_open = True
        self._latest_snap: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._last_tab_auto_switched = False
        self._hw_by_key: dict[str, dict[str, Any]] = {}
        self._r_by_key: dict[str, dict[str, Any]] = {}
        self._last_insp_text: dict[str, str] = {}
        self._last_log_tail: str = ""
        self._selected_r_iid: str | None = None
        self._wake_event = threading.Event()
        self._suite_defs: dict[str, Any] = load_suite_defs(bench_dir)

        self._setup_styles()
        self._build_ui()

        self.worker = threading.Thread(target=self._poll_loop, daemon=True)
        self.worker.start()
        self.after(150, self._ui_tick)

    def stop(self) -> None:
        self.running = False
        self._wake_event.set()

    def _setup_styles(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background=COLORS["bg"], borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=COLORS["card_bg"],
            foreground=COLORS["muted"],
            padding=(12, 6),
            font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLORS["card_border"])],
            foreground=[("selected", COLORS["fg"])],
        )
        style.configure(
            "Bench.Treeview",
            background=COLORS["card_bg"],
            foreground=COLORS["fg"],
            fieldbackground=COLORS["card_bg"],
            borderwidth=0,
            rowheight=24,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Bench.Treeview.Heading",
            background=COLORS["bar_bg"],
            foreground=COLORS["fg"],
            relief="flat",
            font=("Segoe UI", 9, "bold"),
        )
        style.map("Bench.Treeview", background=[("selected", "#27273a")])
        style.configure(
            "Bench.Horizontal.TProgressbar",
            troughcolor=COLORS["bar_bg"],
            background=COLORS["accent"],
            bordercolor=COLORS["bar_bg"],
            lightcolor=COLORS["accent"],
            darkcolor=COLORS["accent"],
        )

    def _build_ui(self) -> None:
        # Cabeçalho ao vivo
        hdr = tk.Frame(self, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        hdr.pack(fill="x", padx=6, pady=(6, 4))

        top_row = tk.Frame(hdr, bg=COLORS["card_bg"])
        top_row.pack(fill="x", padx=10, pady=(6, 4))

        self.lbl_title = tk.Label(
            top_row,
            text=f"📊 Bancada:",
            bg=COLORS["card_bg"],
            fg=COLORS["fg"],
            font=("Segoe UI", 10, "bold"),
        )
        self.lbl_title.pack(side="left")

        dirs = discover_bench_dirs()
        self._bench_dirs_map = {d.name: d for d in dirs}
        if self.bench_dir.name not in self._bench_dirs_map:
            self._bench_dirs_map[self.bench_dir.name] = self.bench_dir
        self.var_bench = tk.StringVar(value=self.bench_dir.name)
        self.cmb_bench = ttk.Combobox(
            top_row,
            textvariable=self.var_bench,
            values=list(self._bench_dirs_map.keys()),
            state="readonly",
            width=24,
            font=("Segoe UI", 9, "bold"),
        )
        self.cmb_bench.pack(side="left", padx=(6, 10))
        self.cmb_bench.bind("<<ComboboxSelected>>", self._on_bench_change)

        btn_frame = tk.Frame(top_row, bg=COLORS["card_bg"])
        btn_frame.pack(side="right")

        self.btn_insp = tk.Button(
            btn_frame,
            text="🔍 Inspetor: ON",
            command=self._toggle_inspector,
            bg="#1e3a5f",
            fg=COLORS["accent"],
            relief="flat",
            padx=8,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        self.btn_insp.pack(side="left", padx=4)

        btn_dir = tk.Button(
            btn_frame,
            text="📂 Pasta",
            command=self._open_dir,
            bg=COLORS["bar_bg"],
            fg=COLORS["fg"],
            relief="flat",
            padx=8,
            pady=2,
            font=("Segoe UI", 8, "bold"),
            cursor="hand2",
        )
        btn_dir.pack(side="left")

        self.lbl_status_line = tk.Label(
            hdr,
            text="Carregando...",
            bg=COLORS["card_bg"],
            fg=COLORS["accent"],
            font=("Segoe UI", 9, "bold"),
            anchor="w",
        )
        self.lbl_status_line.pack(fill="x", padx=10, pady=(0, 2))

        self.lbl_live_line = tk.Label(
            hdr,
            text="",
            bg=COLORS["card_bg"],
            fg=COLORS["muted"],
            font=("Consolas", 8),
            anchor="w",
        )
        self.lbl_live_line.pack(fill="x", padx=10, pady=(0, 4))

        prog_row = tk.Frame(hdr, bg=COLORS["card_bg"])
        prog_row.pack(fill="x", padx=10, pady=(0, 6))
        self.prog = ttk.Progressbar(prog_row, style="Bench.Horizontal.TProgressbar", maximum=100, value=0)
        self.prog.pack(side="left", fill="x", expand=True)
        self.lbl_prog = tk.Label(
            prog_row,
            text="0/0",
            bg=COLORS["card_bg"],
            fg=COLORS["fg"],
            font=("Segoe UI", 8, "bold"),
            width=26,
            anchor="e",
        )
        self.lbl_prog.pack(side="right", padx=(8, 0))

        # PanedWindow vertical: tabelas em cima + Inspetor clicavel embaixo
        self.paned = tk.PanedWindow(self, orient=tk.VERTICAL, bg=COLORS["bg"], sashwidth=5, sashrelief="flat")
        self.paned.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        top_pane = tk.Frame(self.paned, bg=COLORS["bg"])
        self.nb = ttk.Notebook(top_pane)
        self.nb.pack(fill="both", expand=True)

        self.tab_hw = tk.Frame(self.nb, bg=COLORS["bg"])
        self.tab_r = tk.Frame(self.nb, bg=COLORS["bg"])
        self.tab_defs = tk.Frame(self.nb, bg=COLORS["bg"])
        self.tab_log = tk.Frame(self.nb, bg=COLORS["bg"])

        self.nb.add(self.tab_hw, text="Bancada 1: Hardware & Velocidade")
        self.nb.add(self.tab_r, text="Bancada 2: Reasoning & Multi-turno")
        self.nb.add(self.tab_defs, text="Definições da Bancada")
        self.nb.add(self.tab_log, text="Log ao vivo")

        self._build_hw_tab()
        self._build_r_tab()
        self._build_defs_tab()
        self._build_log_tab()

        self.insp_pane = tk.Frame(self.paned, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        self._build_inspector_pane()

        self.paned.add(top_pane, minsize=180, stretch="always")
        self.paned.add(self.insp_pane, minsize=160, stretch="always")

    def _build_hw_tab(self) -> None:
        self.lbl_hw_dec = tk.Label(
            self.tab_hw,
            text="Decisão automática: aguardando Etapa 3a...",
            bg=COLORS["card_bg"],
            fg=COLORS["fg"],
            font=("Segoe UI", 9),
            anchor="w",
            padx=10,
            pady=6,
        )
        self.lbl_hw_dec.pack(fill="x", pady=(6, 4))

        cols = ("status", "teste", "backend", "mtp", "decode", "prefill", "vram", "spill", "ram", "obs")
        self.tree_hw = self._make_tree(
            self.tab_hw,
            cols,
            {
                "status": ("Status", 86, "center"),
                "teste": ("Teste", 210, "w"),
                "backend": ("Backend", 68, "center"),
                "mtp": ("MTP", 46, "center"),
                "decode": ("Decode", 76, "e"),
                "prefill": ("Prefill", 76, "e"),
                "vram": ("VRAM Ded.", 78, "e"),
                "spill": ("Spill Real", 74, "e"),
                "ram": ("RAM", 70, "e"),
                "obs": ("Observações", 220, "w"),
            },
        )
        self.tree_hw.bind("<<TreeviewSelect>>", self._on_hw_select)

    def _build_r_tab(self) -> None:
        cards_wrap = tk.Frame(self.tab_r, bg=COLORS["bg"])
        cards_wrap.pack(fill="x", pady=(6, 6))
        self.r_cards: list[tuple[tk.Label, tk.Label]] = []
        for idx in range(3):
            card = tk.Frame(cards_wrap, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
            card.pack(side="left", fill="x", expand=True, padx=(0 if idx == 0 else 6, 0))
            lbl_m = tk.Label(card, text="—", bg=COLORS["card_bg"], fg=COLORS["fg"], font=("Segoe UI", 9, "bold"), anchor="w")
            lbl_m.pack(fill="x", padx=10, pady=(6, 0))
            lbl_s = tk.Label(card, text="0/0 acertos", bg=COLORS["card_bg"], fg=COLORS["muted"], font=("Segoe UI", 9), anchor="w")
            lbl_s.pack(fill="x", padx=10, pady=(0, 6))
            self.r_cards.append((lbl_m, lbl_s))

        hint = tk.Label(
            self.tab_r,
            text="Dica: dê duplo clique em qualquer sessão concluída para ler os turnos, thinking e checks sem abrir JSON.",
            bg=COLORS["bg"],
            fg=COLORS["muted"],
            font=("Segoe UI", 8),
            anchor="w",
        )
        hint.pack(fill="x", pady=(0, 4))

        cols = ("status", "modelo", "caso", "rep", "tempo", "tokens", "detalhes")
        self.tree_r = self._make_tree(
            self.tab_r,
            cols,
            {
                "status": ("Status", 86, "center"),
                "modelo": ("Modelo", 160, "w"),
                "caso": ("Caso", 125, "w"),
                "rep": ("Rep", 42, "center"),
                "tempo": ("Tempo", 64, "e"),
                "tokens": ("Out Tok", 68, "e"),
                "detalhes": ("Checks / Motivo", 420, "w"),
            },
        )
        self.tree_r.bind("<Double-1>", self._on_r_double_click)
        self.tree_r.bind("<<TreeviewSelect>>", self._on_r_select)

    def _build_defs_tab(self) -> None:
        paned = tk.PanedWindow(self.tab_defs, orient=tk.HORIZONTAL, bg=COLORS["bg"], sashwidth=5, sashrelief="flat")
        paned.pack(fill="both", expand=True, pady=(6, 0))

        left = tk.Frame(paned, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        tk.Label(
            left,
            text="Casos & Ensaios da Bancada",
            bg=COLORS["bar_bg"],
            fg=COLORS["fg"],
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            padx=8,
            pady=5,
        ).pack(fill="x")
        self.lst_defs = tk.Listbox(
            left,
            bg=COLORS["card_bg"],
            fg=COLORS["fg"],
            selectbackground="#1e3a5f",
            selectforeground=COLORS["accent"],
            relief="flat",
            borderwidth=0,
            activestyle="none",
            font=("Segoe UI", 9),
        )
        self.lst_defs.pack(fill="both", expand=True, padx=4, pady=4)
        self.lst_defs.bind("<<ListboxSelect>>", self._on_def_select)

        right = tk.Frame(paned, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        self.txt_defs = tk.Text(
            right,
            bg=COLORS["bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Consolas", 9),
            wrap="word",
            padx=10,
            pady=8,
        )
        vsb = ttk.Scrollbar(right, orient="vertical", command=self.txt_defs.yview)
        self.txt_defs.configure(yscrollcommand=vsb.set)
        self.txt_defs.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.txt_defs.tag_configure("title", foreground=COLORS["accent"], font=("Segoe UI", 10, "bold"))
        self.txt_defs.tag_configure("head", foreground=COLORS["accent"], font=("Consolas", 9, "bold"))
        self.txt_defs.tag_configure("ok", foreground=COLORS["good"])
        self.txt_defs.tag_configure("muted", foreground=COLORS["muted"])
        self.txt_defs.tag_configure("code", foreground="#e2e8f0", background="#1c1c22")
        self.txt_defs.configure(state="disabled")

        paned.add(left, minsize=210, width=240)
        paned.add(right, minsize=400, stretch="always")
        self._defs_items: list[dict[str, Any]] = []
        self._populate_defs_list()

    def _populate_defs_list(self) -> None:
        self.lst_defs.delete(0, "end")
        self._defs_items = []
        b2 = self._suite_defs.get("b2_cases") or {}
        for cid in CASES:
            if cid in b2:
                self._defs_items.append(b2[cid])
                self.lst_defs.insert("end", f"B2 · {b2[cid].get('label', cid)}")
        for cid, item in b2.items():
            if cid not in CASES:
                self._defs_items.append(item)
                self.lst_defs.insert("end", f"B2 · {item.get('label', cid)}")
        for item in self._suite_defs.get("b1_tests") or []:
            self._defs_items.append(item)
            self.lst_defs.insert("end", item.get("label") or item.get("id", "B1"))
        if self._defs_items:
            self.lst_defs.selection_set(0)
            self._render_def_item(self._defs_items[0])

    def _on_def_select(self, _event: Any = None) -> None:
        sel = self.lst_defs.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._defs_items):
            self._render_def_item(self._defs_items[idx])

    def _render_def_item(self, item: dict[str, Any]) -> None:
        txt = self.txt_defs
        txt.configure(state="normal")
        txt.delete("1.0", "end")

        def add(s: str, tag: str | None = None) -> None:
            if tag:
                txt.insert("end", s, tag)
            else:
                txt.insert("end", s)

        add(f"{item.get('titulo') or item.get('id')}\n", "title")
        add(f"ID: {item.get('id', '—')}\n\n", "muted")

        add("=== OBJETIVO ALMEJADO ===\n", "head")
        add(f"{item.get('objetivo', '—')}\n\n")

        add("=== SYSTEM PROMPT ===\n", "head")
        add(f"{item.get('system_prompt', '—')}\n\n", "muted")

        add("=== PROMPTS POR TURNO ===\n", "head")
        for t in item.get("turns") or []:
            add(f"--- Turno {t.get('turn')}: {t.get('label', '')} ---\n", "ok")
            add(f"{t.get('prompt', '')}\n\n")

        tools = item.get("tools") or []
        if tools:
            add("=== FERRAMENTAS SIMULADAS ===\n", "head")
            for tl in tools:
                add(f"• {tl.get('name')}: ", "ok")
                add(f"{tl.get('descricao', '')}\n")
                if tl.get("retorno_simulado"):
                    add(f"  Retorno: {tl['retorno_simulado']}\n", "code")
            add("\n")

        add("=== CHECKS REALIZADOS & COMO FUNCIONAM ===\n", "head")
        for chk in item.get("checks") or []:
            add(f"✓ {chk.get('key')}", "ok")
            add(f" — {chk.get('oque', '')}\n")
            if chk.get("como"):
                add(f"   Como: {chk['como']}\n", "muted")
        txt.configure(state="disabled")

    def _build_log_tab(self) -> None:
        self.lbl_log_file = tk.Label(
            self.tab_log,
            text="Nenhum log encontrado ainda.",
            bg=COLORS["card_bg"],
            fg=COLORS["muted"],
            font=("Consolas", 9),
            anchor="w",
            padx=8,
            pady=4,
        )
        self.lbl_log_file.pack(fill="x", pady=(6, 4))
        self.txt_log = tk.Text(
            self.tab_log,
            bg=COLORS["card_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Consolas", 9),
            wrap="none",
        )
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.configure(state="disabled")

    def _make_tree(self, parent: tk.Frame, cols: tuple[str, ...], spec: dict[str, tuple[str, int, str]]) -> ttk.Treeview:
        wrap = tk.Frame(parent, bg=COLORS["card_bg"])
        wrap.pack(fill="both", expand=True)
        tree = ttk.Treeview(wrap, columns=cols, show="headings", style="Bench.Treeview")
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        for c in cols:
            title, width, anchor = spec[c]
            tree.heading(c, text=title, anchor=anchor)
            tree.column(c, width=width, minwidth=40, anchor=anchor, stretch=(c in ("obs", "detalhes")))
        tree.tag_configure("ok", foreground=COLORS["good"])
        tree.tag_configure("warn", foreground=COLORS["warn"])
        tree.tag_configure("fail", foreground=COLORS["danger"])
        tree.tag_configure("running", background=COLORS["running_bg"], foreground=COLORS["accent"])
        tree.tag_configure("pending", foreground=COLORS["muted"])
        return tree

    def _build_inspector_pane(self) -> None:
        hdr = tk.Frame(self.insp_pane, bg="#202026")
        hdr.pack(fill="x")
        self.lbl_insp_title = tk.Label(
            hdr,
            text="🔍 Inspetor de Teste — clique em qualquer linha da Bancada 1 ou Bancada 2",
            bg="#202026",
            fg=COLORS["accent"],
            font=("Segoe UI", 9, "bold"),
            anchor="w",
            padx=8,
            pady=4,
        )
        self.lbl_insp_title.pack(side="left", fill="x", expand=True)

        self.nb_insp = ttk.Notebook(self.insp_pane)
        self.nb_insp.pack(fill="both", expand=True)

        self.insp_tabs: dict[str, tk.Text] = {}
        for tab_key, tab_title in (
            ("checks", "Checks & Resumo"),
            ("prompts", "Prompt & Turnos"),
            ("output", "Output & <think>"),
        ):
            frm = tk.Frame(self.nb_insp, bg=COLORS["bg"])
            self.nb_insp.add(frm, text=tab_title)
            txt = tk.Text(
                frm,
                bg=COLORS["bg"],
                fg=COLORS["fg"],
                insertbackground=COLORS["fg"],
                relief="flat",
                font=("Consolas", 9),
                wrap="word",
                padx=8,
                pady=6,
            )
            vsb = ttk.Scrollbar(frm, orient="vertical", command=txt.yview)
            txt.configure(yscrollcommand=vsb.set)
            txt.pack(side="left", fill="both", expand=True)
            vsb.pack(side="right", fill="y")
            txt.tag_configure("ok", foreground=COLORS["good"])
            txt.tag_configure("fail", foreground=COLORS["danger"])
            txt.tag_configure("head", foreground=COLORS["accent"], font=("Consolas", 9, "bold"))
            txt.tag_configure("muted", foreground=COLORS["muted"])
            txt.configure(state="disabled")
            self.insp_tabs[tab_key] = txt

    def _set_insp_text(self, tab_key: str, chunks: list[tuple[str, str | None]]) -> None:
        full_str = "".join(s for s, _ in chunks)
        if self._last_insp_text.get(tab_key) == full_str:
            return
        self._last_insp_text[tab_key] = full_str
        txt = self.insp_tabs[tab_key]
        y_first = txt.yview()[0]
        txt.configure(state="normal")
        txt.delete("1.0", "end")
        for s, tag in chunks:
            if tag:
                txt.insert("end", s, tag)
            else:
                txt.insert("end", s)
        txt.yview_moveto(y_first)
        txt.configure(state="disabled")

    def _toggle_inspector(self) -> None:
        self.inspector_open = not self.inspector_open
        if self.inspector_open:
            self.paned.add(self.insp_pane, minsize=160, stretch="always")
            self.btn_insp.configure(text="🔍 Inspetor: ON", bg="#1e3a5f", fg=COLORS["accent"])
        else:
            self.paned.forget(self.insp_pane)
            self.btn_insp.configure(text="🔍 Inspetor: OFF", bg=COLORS["bar_bg"], fg=COLORS["muted"])

    def _on_bench_change(self, _event: Any = None) -> None:
        name = self.var_bench.get()
        if name in self._bench_dirs_map:
            self.bench_dir = self._bench_dirs_map[name]
            self._last_tab_auto_switched = False
            self._selected_r_iid = None
            self._last_log_tail = ""
            self._last_insp_text.clear()
            self._suite_defs = load_suite_defs(self.bench_dir)
            if hasattr(self, "lst_defs"):
                self._populate_defs_list()
            self.lbl_hw_dec.configure(text="Decisão automática: aguardando...")
            with self._lock:
                self._latest_snap = None
            self._wake_event.set()

    def _open_dir(self) -> None:
        if self.bench_dir.exists():
            os.startfile(str(self.bench_dir))

    def _poll_loop(self) -> None:
        while self.running:
            try:
                snap = collect_snapshot(self.bench_dir)
                with self._lock:
                    self._latest_snap = snap
            except Exception:
                pass
            self._wake_event.wait(0.4)
            self._wake_event.clear()

    def _ui_tick(self) -> None:
        if not self.running:
            return
        with self._lock:
            snap = self._latest_snap
        if snap is not None:
            self._render(snap)
        self.after(350, self._ui_tick)

    def _render(self, snap: dict[str, Any]) -> None:
        hw = snap["hw"]
        rv = snap["reasoning"]
        live = snap["live_log"]
        status_lines = [ln.strip() for ln in snap["status_txt"].splitlines() if ln.strip()]
        etapa = next((ln for ln in status_lines if ln.startswith(("Etapa atual:", "Progresso:"))), status_lines[0] if status_lines else "Aguardando execução")
        upd = next((ln for ln in status_lines if ln.startswith("Atualizado:")), "")

        total_all = hw["total"] + rv["total"]
        done_all = hw["done"] + rv["done"]
        pct = (done_all / total_all * 100.0) if total_all else 0.0
        self.prog["value"] = pct
        self.lbl_prog.configure(text=f"Total {done_all}/{total_all} (B1 {hw['done']}/{hw['total']} · B2 {rv['done']}/{rv['total']})")

        if "Bancada 2 CONCLUIDA" in snap["status_txt"]:
            self.lbl_status_line.configure(text=f"✅ {etapa}   ({upd})", fg=COLORS["good"])
        elif snap["llama_alive"] or (live.get("age_s") is not None and live["age_s"] < 15):
            self.lbl_status_line.configure(text=f"▶ {etapa}   ({upd})", fg=COLORS["accent"])
        else:
            self.lbl_status_line.configure(text=f"⏸ {etapa}   ({upd})", fg=COLORS["warn"])

        srv_txt = "llama-server ATIVO" if snap["llama_alive"] else "llama-server parado"
        log_txt = live.get("log_name") or "sem log"
        det_txt = live.get("detail") or "—"
        self.lbl_live_line.configure(text=f"{srv_txt}  |  {log_txt}  |  {det_txt}")

        # Auto-foco na aba 2 apenas uma vez quando Bancada 2 começar
        if not self._last_tab_auto_switched and (rv["done"] > 0 or "Bancada 2" in snap["status_txt"]):
            self.nb.select(self.tab_r)
            self._last_tab_auto_switched = True

        # Decisão da Bancada 1
        dec = hw["decision"]
        if dec:
            if "win_backend" in dec:
                dec_txt = (
                    f"Backend: {str(dec.get('win_backend') or '—').upper()}  |  "
                    f"KV: {dec.get('best_kv', '…')}  |  "
                    f"Q4 cfg: {dec.get('q4_best_cfg', '…')} ({dec.get('q4_best_ot') or 'sem -ot'})"
                )
            elif "q4ks_ncmoe" in dec or "q8_backend" in dec:
                dec_txt = (
                    f"Q4_K_S: {dec.get('q4ks_backend', 'vulkan').upper()} ncmoe={dec.get('q4ks_ncmoe', '…')}  |  "
                    f"Q8_0: {(dec.get('q8_backend') or '…').upper()} ncmoe={dec.get('q8_ncmoe', '…')}  |  "
                    f"Template custom: {'OK' if dec.get('use_custom_template') else 'Embutido'}"
                )
            else:
                dec_txt = (
                    f"Backend: {(dec.get('winner_backend') or '—').upper()}  |  "
                    f"Q4 MTP: {'Sim' if dec.get('use_mtp') else 'Não'}  |  "
                    f"Q6 n-cpu-moe: {dec.get('q6_best_n_cpu_moe', '…')}  |  "
                    f"Q6 MTP: {'Sim' if dec.get('q6_use_mtp') else ('Não' if 'q6_use_mtp' in dec else '…')}  |  "
                    f"Template custom: {'OK' if dec.get('use_custom_template') else 'Embutido'}"
                )
            self.lbl_hw_dec.configure(text=dec_txt)

        self._hw_by_key = {r["key"]: r for r in hw["rows"]}
        self._r_by_key = {f"{r['modelo']}::{r['case_id']}::{r['rep_int']}": r for r in rv["rows"]}

        self._sync_tree(
            self.tree_hw,
            hw["rows"],
            lambda r: (r["status"], r["teste"], r["backend"], r["mtp"], r["decode"], r["prefill"], r["vram"], r["spill"], r["ram"], r["obs"]),
            iid_fn=lambda r: r["key"],
        )

        for idx, card_info in enumerate(rv["cards"][:3]):
            lbl_m, lbl_s = self.r_cards[idx]
            lbl_m.configure(text=card_info["model"])
            med = fmt_num(card_info["median_s"], "s")
            lbl_s.configure(
                text=f"{card_info['passed']}/{card_info['done']} acertos (meta {card_info['target']}) · med {med}",
                fg=COLORS["good"] if card_info["done"] and card_info["passed"] == card_info["done"] else COLORS["fg"],
            )
        for idx in range(len(rv["cards"]), 3):
            lbl_m, lbl_s = self.r_cards[idx]
            lbl_m.configure(text="—")
            lbl_s.configure(text="—", fg=COLORS["muted"])

        self._sync_tree(
            self.tree_r,
            rv["rows"],
            lambda r: (r["status"], r["modelo"], r["caso"], r["rep"], r["tempo"], r["tokens"], r["detalhes"]),
            iid_fn=lambda r: f"{r['modelo']}::{r['case_id']}::{r['rep_int']}",
        )

        # Log ao vivo (so atualiza o widget quando o tail muda)
        self.lbl_log_file.configure(text=f"Arquivo: {live.get('log_name') or '—'}   |   {det_txt}")
        tail = "\n".join(live.get("tail_lines") or [])
        if tail != self._last_log_tail:
            self._last_log_tail = tail
            self.txt_log.configure(state="normal")
            self.txt_log.delete("1.0", "end")
            self.txt_log.insert("1.0", tail)
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")

        # Atualiza o inspetor de B2 ao vivo se houver linha selecionada
        if self._selected_r_iid and self._selected_r_iid in self._r_by_key:
            self._render_r_inspector(self._selected_r_iid, snap)

    def _sync_tree(self, tree: ttk.Treeview, rows: list[dict[str, Any]], values_fn: Any, iid_fn: Any) -> None:
        sel = tree.selection()
        existing = list(tree.get_children())
        wanted = [iid_fn(r) for r in rows]
        if existing != wanted:
            for item in existing:
                tree.delete(item)
            for r in rows:
                tree.insert("", "end", iid=iid_fn(r), values=values_fn(r), tags=(r["tag_style"],))
            valid_sel = [s for s in sel if tree.exists(s)]
            if valid_sel:
                tree.selection_set(valid_sel)
        else:
            for r in rows:
                tree.item(iid_fn(r), values=values_fn(r), tags=(r["tag_style"],))

    def _on_r_double_click(self, _event: Any) -> None:
        sel = self.tree_r.selection()
        if not sel:
            return
        iid = sel[0]
        parts = iid.split("::")
        if len(parts) != 3:
            return
        modelo, cid, rep = parts
        trace_path = self.bench_dir / "traces" / f"{modelo}__{cid}__rep{rep}.json"
        trace = read_json_safe(trace_path)
        if trace is None:
            return
        self._open_trace_window(modelo, cid, rep, trace)

    def _open_trace_window(self, modelo: str, cid: str, rep: str, trace: dict[str, Any]) -> None:
        win = tk.Toplevel(self.winfo_toplevel())
        win.title(f"Trace — {modelo} | {cid} | rep {rep}")
        win.geometry("880x620")
        win.configure(bg=COLORS["bg"])

        summ = trace.get("summary") or {}
        top = tk.Label(
            win,
            text=f"{modelo}  |  {cid} rep #{rep}  |  {'✅ PASSOU' if summ.get('passed') else '❌ FALHOU'}  |  {summ.get('elapsed_s')}s  |  out={summ.get('total_out_tokens')} tok",
            bg=COLORS["card_bg"],
            fg=COLORS["good"] if summ.get("passed") else COLORS["danger"],
            font=("Segoe UI", 10, "bold"),
            anchor="w",
            padx=10,
            pady=8,
        )
        top.pack(fill="x")

        txt = tk.Text(win, bg=COLORS["bg"], fg=COLORS["fg"], font=("Consolas", 9), wrap="word", relief="flat", padx=10, pady=8)
        txt.pack(fill="both", expand=True)

        lines: list[str] = ["=== CHECKS ==="]
        for k, v in (summ.get("checks") or {}).items():
            lines.append(f"  {'✅' if v else '❌'} {k}")
        if summ.get("english_leaks"):
            lines.append(f"  Leaks EN: {summ['english_leaks']}")
        for step in trace.get("steps") or []:
            lines.append(f"\n=== TURNO {step.get('turn')} (finish={step.get('finish_reason')}) ===")
            if step.get("reasoning_content"):
                lines.append(f"[THINKING]\n{step['reasoning_content']}\n")
            if step.get("tool_calls"):
                for tc in step["tool_calls"]:
                    fn = (tc.get("function") or {}).get("name")
                    args = (tc.get("function") or {}).get("arguments")
                    lines.append(f"[TOOL CALL] {fn}({args})")
            if step.get("content"):
                lines.append(f"[RESPOSTA]\n{step['content']}")

        txt.insert("1.0", "\n".join(lines))
        txt.configure(state="disabled")

    def _on_hw_select(self, _event: Any = None) -> None:
        sel = self.tree_hw.selection()
        if not sel:
            return
        row = self._hw_by_key.get(sel[0])
        if not row:
            return
        raw = row.get("raw") or {}
        self.lbl_insp_title.configure(text=f"🔍 B1: {row['teste']} ({row['status']})")
        chunks: list[tuple[str, str | None]] = [
            ("=== PARAMETROS & METRICAS ===\n", "head"),
            (json.dumps(raw, ensure_ascii=False, indent=2) + "\n", None),
        ]
        self._set_insp_text("checks", chunks)

        prompt_chunks: list[tuple[str, str | None]] = [
            ("=== CONFIG / ARGS ===\n", "head"),
            (f"backend={raw.get('backend')}  ctx={raw.get('ctx')}  kv={raw.get('kv')}\n", None),
            (f"extra_args: {raw.get('extra_args')}\n\n", None),
            ("=== PROMPTS DA BANCADA 1 ===\n", "head"),
            ("- Curto: Write a 250-word technical explanation of how a hydraulic accumulator smooths pressure ripple.\n", "muted"),
            (f"- Agulha ({raw.get('needle_prompt_tokens') or raw.get('long_prompt_tokens') or '—'} tok): haystack + Question: what is the secret access code for the north vault?\n", "muted"),
            ("- Smoke Tool: Verifique o servico ERP-01 e diga em 1 frase se a latencia esta abaixo de 50 ms.\n", "muted"),
        ]
        self._set_insp_text("prompts", prompt_chunks)

        out_chunks: list[tuple[str, str | None]] = []
        if raw.get("short_sample"):
            out_chunks.extend([("=== RESPOSTA CURTA ===\n", "head"), (raw["short_sample"] + "\n\n", None)])
        if raw.get("needle_answer") is not None:
            ok_tag = "ok" if raw.get("needle_ok") else "fail"
            out_chunks.extend([(f"=== AGULHA ({'OK' if raw.get('needle_ok') else 'ERRO'}) ===\n", ok_tag), (str(raw["needle_answer"]) + "\n\n", None)])
        if raw.get("long_answer") is not None:
            ok_tag = "ok" if raw.get("long_needle_ok") else "fail"
            out_chunks.extend([(f"=== PROMPT LONGO ({'OK' if raw.get('long_needle_ok') else 'ERRO'}) ===\n", ok_tag), (str(raw["long_answer"]) + "\n\n", None)])
        for sk_key, sk_lbl in (("smoke_tool_think_on", "SMOKE TOOL (think=ON)"), ("smoke_tool_think_off", "SMOKE TOOL (think=OFF)")):
            sk = raw.get(sk_key)
            if isinstance(sk, dict):
                ok_tag = "ok" if sk.get("ok") else "fail"
                out_chunks.append((f"=== {sk_lbl} ({'OK' if sk.get('ok') else 'FALHA'}) ===\n", ok_tag))
                out_chunks.append((f"reasoning_chars={sk.get('turn1_reasoning_chars')} | tool_calls={sk.get('turn1_tool_calls')}\n", "muted"))
                if sk.get("turn2_content"):
                    out_chunks.append((sk["turn2_content"] + "\n\n", None))
                if sk.get("error"):
                    out_chunks.append((f"ERRO: {sk['error']}\n\n", "fail"))
        if not out_chunks:
            out_chunks = [("(Nenhuma resposta de texto registrada neste teste ainda; veja a aba Log ao vivo para logs do servidor.)\n", "muted")]
        self._set_insp_text("output", out_chunks)

    def _on_r_select(self, _event: Any = None) -> None:
        sel = self.tree_r.selection()
        if not sel:
            return
        self._selected_r_iid = sel[0]
        with self._lock:
            snap = self._latest_snap
        self._render_r_inspector(sel[0], snap)

    def _render_r_inspector(self, iid: str, snap: dict[str, Any] | None) -> None:
        parts = iid.split("::")
        if len(parts) != 3:
            return
        modelo, cid, rep = parts
        trace_path = self.bench_dir / "traces" / f"{modelo}__{cid}__rep{rep}.json"
        trace = read_json_safe(trace_path)
        case_def = (self._suite_defs.get("b2_cases") or {}).get(cid) or {}
        row = self._r_by_key.get(iid) or {}
        self.lbl_insp_title.configure(text=f"🔍 B2: {modelo} | {cid} | rep #{rep}")

        # 1) Checks & Resumo (sempre populado, mesmo antes de haver trace)
        check_desc = {c.get("key"): c for c in case_def.get("checks") or []}
        if trace is not None:
            summ = trace.get("summary") or {}
            chk_chunks: list[tuple[str, str | None]] = [
                (
                    f"Resultado: {'PASSOU' if summ.get('passed') else 'FALHOU'} | Tempo: {summ.get('elapsed_s')}s | Out tokens: {summ.get('total_out_tokens')} | Thinking: {summ.get('total_reasoning_chars')} chars\n\n",
                    "ok" if summ.get("passed") else "fail",
                ),
                ("=== CHECKS ===\n", "head"),
            ]
            for k, v in (summ.get("checks") or {}).items():
                info = check_desc.get(k) or {}
                desc = f" — {info['oque']}" if info.get("oque") else ""
                chk_chunks.append((f"  {'✓' if v else '✗'} {k}", "ok" if v else "fail"))
                chk_chunks.append((f"{desc}\n", "muted" if v else None))
            if summ.get("error"):
                chk_chunks.append((f"\nERRO: {summ['error']}\n", "fail"))
            if summ.get("english_leak_count"):
                chk_chunks.append((f"\nEnglish leaks ({summ['english_leak_count']}): {summ.get('english_leaks')}\n", "muted"))
            if summ.get("called_tools"):
                chk_chunks.append((f"\nTools chamadas: {summ['called_tools']}\n", None))
            if summ.get("t4_words") is not None:
                chk_chunks.append((f"Palavras T4: {summ['t4_words']}\n", None))
        else:
            chk_chunks = [
                (f"Status atual: {row.get('status', 'Na fila')} — {row.get('detalhes', '')}\n", "head"),
                (f"Objetivo: {case_def.get('objetivo', '—')}\n\n", "muted"),
                ("=== CHECKS PREVISTOS NESTE CASO ===\n", "head"),
            ]
            for c in case_def.get("checks") or []:
                chk_chunks.append((f"  ⬜ {c.get('key')}", "muted"))
                chk_chunks.append((f" — {c.get('oque', '')}\n", None))
                if c.get("como"):
                    chk_chunks.append((f"     Como: {c['como']}\n", "muted"))
        self._set_insp_text("checks", chk_chunks)

        # 2) Prompt & Turnos (sem depender de trace: usa trace se tiver, senao definicao da suite)
        prompt_chunks: list[tuple[str, str | None]] = []
        sys_p = (trace or {}).get("system_prompt") or case_def.get("system_prompt")
        if sys_p:
            prompt_chunks.append(("=== SYSTEM PROMPT ===\n", "head"))
            prompt_chunks.append((sys_p + "\n\n", "muted"))

        steps = (trace or {}).get("steps") or []
        steps_by_turn: dict[int, list[dict[str, Any]]] = {}
        for st in steps:
            t_num = int(st.get("turn") or 0)
            steps_by_turn.setdefault(t_num, []).append(st)

        live_gen = (snap or {}).get("live_gen") or read_live_generation(self.bench_dir)
        live_matches = (
            isinstance(live_gen, dict)
            and live_gen.get("active")
            and live_gen.get("model") == modelo
            and live_gen.get("case") == cid
            and live_gen.get("rep") in (None, int(rep))
        )
        live_turn = int(live_gen.get("turn") or 0) if live_matches else 0

        def_turns = case_def.get("turns") or []
        if def_turns:
            for dt in def_turns:
                t_num = int(dt.get("turn") or 0)
                t_lbl = dt.get("label") or f"Turno {t_num}"
                if t_num in steps_by_turn:
                    t_state = "CONCLUÍDO"
                    t_tag = "ok"
                elif live_matches and t_num == live_turn:
                    t_state = f"EM ANDAMENTO ({str(live_gen.get('phase') or '').upper()})"
                    t_tag = "head"
                elif live_matches and any(int(cs.get("turn") or 0) == t_num for cs in (live_gen.get("completed_steps") or [])):
                    t_state = "CONCLUÍDO (ao vivo)"
                    t_tag = "ok"
                else:
                    t_state = "NA FILA"
                    t_tag = "muted"
                prompt_chunks.append((f"=== TURNO {t_num}: {t_lbl} [{t_state}] ===\n", t_tag))
                user_p = next((s.get("user_prompt") for s in steps_by_turn.get(t_num, []) if s.get("user_prompt")), None)
                def_prompt = dt.get("prompt") or (
                    read_text_safe(self.bench_dir / dt["prompt_file"]) if dt.get("prompt_file") else ""
                )
                prompt_chunks.append(((user_p or def_prompt or "") + "\n\n", None))
                for st in steps_by_turn.get(t_num, []):
                    if st.get("tool_calls"):
                        prompt_chunks.append((f"--- Tool Calls (Turno {t_num}) ---\n", "head"))
                        for tc in st["tool_calls"]:
                            fn = (tc.get("function") or {}).get("name")
                            args = (tc.get("function") or {}).get("arguments")
                            prompt_chunks.append((f"{fn}({args})\n", None))
                        prompt_chunks.append(("\n", None))
        elif steps:
            for st in steps:
                turn = st.get("turn")
                if st.get("user_prompt"):
                    prompt_chunks.append((f"=== TURNO {turn} (USER) ===\n", "head"))
                    prompt_chunks.append((st["user_prompt"] + "\n\n", None))
                if st.get("tool_calls"):
                    prompt_chunks.append((f"--- Tool Calls (Turno {turn}) ---\n", "head"))
                    for tc in st["tool_calls"]:
                        fn = (tc.get("function") or {}).get("name")
                        args = (tc.get("function") or {}).get("arguments")
                        prompt_chunks.append((f"{fn}({args})\n", None))
                    prompt_chunks.append(("\n", None))
        if not prompt_chunks:
            prompt_chunks = [(f"Caso: {cid}\n(Sem definição cadastrada para este ID.)\n", "muted")]
        self._set_insp_text("prompts", prompt_chunks)

        # 3) Output & <think> (trace gravado OU streaming ao vivo)
        out_chunks: list[tuple[str, str | None]] = []
        if steps:
            for st in steps:
                turn = st.get("turn")
                fin = st.get("finish_reason")
                out_chunks.append((f"=== TURNO {turn} (finish={fin}) ===\n", "head"))
                if st.get("reasoning_content"):
                    out_chunks.append(("[THINKING]\n", "muted"))
                    out_chunks.append((st["reasoning_content"] + "\n\n", None))
                if st.get("tool_calls"):
                    for tc in st["tool_calls"]:
                        fn = (tc.get("function") or {}).get("name")
                        args = (tc.get("function") or {}).get("arguments")
                        out_chunks.append((f"[TOOL CALL] {fn}({args})\n", "head"))
                    out_chunks.append(("\n", None))
                if st.get("content"):
                    out_chunks.append(("[RESPOSTA]\n", "ok"))
                    out_chunks.append((st["content"] + "\n\n", None))
        elif live_matches:
            for cs in live_gen.get("completed_steps") or []:
                out_chunks.append((f"=== TURNO {cs.get('turn')} (passo {cs.get('step')}, concluído) ===\n", "head"))
                if cs.get("reasoning_content"):
                    out_chunks.append(("[THINKING]\n", "muted"))
                    out_chunks.append((cs["reasoning_content"] + "\n\n", None))
                if cs.get("tool_calls"):
                    for tc in cs["tool_calls"]:
                        fn = (tc.get("function") or {}).get("name")
                        args = (tc.get("function") or {}).get("arguments")
                        out_chunks.append((f"[TOOL CALL] {fn}({args})\n", "head"))
                    out_chunks.append(("\n", None))
                if cs.get("content"):
                    out_chunks.append(("[RESPOSTA]\n", "ok"))
                    out_chunks.append((cs["content"] + "\n\n", None))
            phase = str(live_gen.get("phase") or "prefill").upper()
            out_chunks.append((f"=== TURNO {live_gen.get('turn')} AO VIVO ({phase} · {live_gen.get('elapsed_s', 0)}s) ===\n", "head"))
            if live_gen.get("reasoning_content"):
                out_chunks.append(("[THINKING AO VIVO]\n", "muted"))
                out_chunks.append((live_gen["reasoning_content"] + "\n\n", None))
            if live_gen.get("tool_calls"):
                for tc in live_gen["tool_calls"]:
                    fn = (tc.get("function") or {}).get("name")
                    args = (tc.get("function") or {}).get("arguments")
                    out_chunks.append((f"[TOOL CALL AO VIVO] {fn}({args})\n", "head"))
                out_chunks.append(("\n", None))
            if live_gen.get("content"):
                out_chunks.append(("[RESPOSTA AO VIVO]\n", "ok"))
                out_chunks.append((live_gen["content"] + "\n\n", None))
            if not (live_gen.get("reasoning_content") or live_gen.get("content") or live_gen.get("tool_calls")):
                out_chunks.append(("(Aguardando primeiros tokens do modelo / prefill em andamento...)\n", "muted"))
        else:
            if row.get("tag_style") == "running":
                out_chunks.append(("Sessão em execução sem canal SSE ativo (iniciada antes da atualização).\nAcompanhe tokens/s na aba 'Log ao vivo'; os próximos casos exibirão <think> e resposta em tempo real aqui e na aba 'Live Output / MCP'.\n", "muted"))
            else:
                out_chunks.append(("Sessão ainda na fila — veja os prompts na aba 'Prompt & Turnos' e os critérios na aba 'Checks & Resumo'.\n", "muted"))

        self._set_insp_text("output", out_chunks or [("(vazio)", "muted")])


class BenchMonitorApp:
    """Wrapper standalone para abrir BenchMonitorPanel em janela propria."""

    def __init__(self, root: tk.Tk, bench_dir: Path) -> None:
        self.root = root
        self.root.title(f"📊 Bench Monitor — {bench_dir.name}")
        self.root.geometry("1080x740")
        self.root.minsize(820, 520)
        self.root.configure(bg=COLORS["bg"])
        self.panel = BenchMonitorPanel(root, bench_dir, embedded=False)
        self.panel.pack(fill="both", expand=True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_close(self) -> None:
        self.panel.stop()
        self.root.destroy()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("bench_dir", nargs="?", default=None)
    ap.add_argument("--snapshot", action="store_true", help="Imprime o resumo parseado em stdout e sai.")
    args = ap.parse_args()

    bdir = Path(args.bench_dir) if args.bench_dir else pick_default_bench_dir()
    if args.snapshot:
        print_snapshot(collect_snapshot(bdir))
        return

    root = tk.Tk()
    BenchMonitorApp(root, bdir)
    root.mainloop()


if __name__ == "__main__":
    main()
