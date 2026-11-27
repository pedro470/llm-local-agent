"""Telemetria unificada leve (JSONL append-only, fail-safe) para Live Output / MCP."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

LIVE_STREAM_PATH = Path(r"C:\Users\plepl\llm\logs\live_stream.jsonl")
LIVE_GEN_PATH = Path(r"C:\Users\plepl\llm\logs\live_generation.json")
MAX_BYTES = 20 * 1024 * 1024
_LOCK = threading.Lock()
_GEN_LOCK = threading.Lock()


def emit_event(
    kind: str,
    source: str,
    payload: dict[str, Any],
    *,
    model: str = "",
    status: str = "ok",
    elapsed_s: float | None = None,
) -> None:
    """Grava um evento no stream unificado sem nunca levantar excecao."""
    try:
        LIVE_STREAM_PATH.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "epoch": round(time.time(), 3),
            "kind": kind,
            "source": source,
            "model": model,
            "status": status,
            "elapsed_s": round(elapsed_s, 2) if elapsed_s is not None else None,
            "payload": payload,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with _LOCK:
            if LIVE_STREAM_PATH.exists() and LIVE_STREAM_PATH.stat().st_size > MAX_BYTES:
                bak = LIVE_STREAM_PATH.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink()
                os.replace(LIVE_STREAM_PATH, bak)
            with LIVE_STREAM_PATH.open("a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def write_live_generation(state: dict[str, Any], *, bench_dir: Path | None = None) -> None:
    """Grava snapshot atomico do turno em andamento (thinking/output/tool_calls) sem falhar."""
    try:
        payload = dict(state)
        payload.setdefault("updated_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
        payload.setdefault("epoch", round(time.time(), 3))
        with _GEN_LOCK:
            _atomic_write_json(LIVE_GEN_PATH, payload)
            if bench_dir is not None:
                _atomic_write_json(Path(bench_dir) / "live_generation.json", payload)
    except Exception:
        pass


def read_live_generation(bench_dir: Path | None = None) -> dict[str, Any] | None:
    """Geração ao vivo mais relevante: o snapshot dos scripts de bancada ou a sessão do OpenCode.

    Vence a que estiver ativa; se as duas estiverem (ou nenhuma), a atualizada por último.
    """
    snap = _read_snapshot(bench_dir)
    try:
        from opencode_tap import read_opencode_live
        oc = read_opencode_live()
    except Exception:
        oc = None
    if snap and snap.get("active") and time.time() - float(snap.get("epoch") or 0) > 120:
        snap = dict(snap, active=False)  # snapshot abandonado por um script que morreu no meio
    options = [s for s in (snap, oc) if s]
    if not options:
        return None
    return max(options, key=lambda s: (bool(s.get("active")), float(s.get("epoch") or 0)))


def _read_snapshot(bench_dir: Path | None = None) -> dict[str, Any] | None:
    """Le o snapshot gravado por write_live_generation (da bancada especifica ou global)."""
    candidates: list[Path] = []
    if bench_dir is not None:
        candidates.append(Path(bench_dir) / "live_generation.json")
    candidates.append(LIVE_GEN_PATH)
    for path in candidates:
        try:
            if path.is_file():
                raw = path.read_text(encoding="utf-8", errors="replace").strip()
                if not raw:
                    continue
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return obj
        except Exception:
            continue
    return None
