"""Saída ao vivo das sessões do OpenCode, lida do banco local (somente leitura).

O OpenCode grava cada mensagem do assistente em `session_message` enquanto ela é gerada
(raciocínio, chamadas de ferramenta e texto crescem a cada poucos segundos). Isso vale para
qualquer sessão: o app, `opencode run` com ou sem `--standalone`, o /delegar e as bancadas.
Este módulo converte a sessão mais recente para o formato `live_generation` que os painéis
já sabem desenhar, e também gera traces no formato das bancadas (`summary` + `steps`).

Abre o banco com `mode=ro`: nunca escreve nem trava o OpenCode.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

# OPENCODE_DB aceita vários bancos separados por ";" (30/11/2026): OpenCodes isolados (XDG_DATA_HOME próprio,
# como o A/B em llm\isolado) gravam em outro banco. A sessão "viva" é a atualizada por último entre todos.
_GLOBAL_DB = Path.home() / ".local/share/opencode/opencode.db"
OPENCODE_DBS = [Path(p) for p in (os.environ.get("OPENCODE_DB") or str(_GLOBAL_DB)).split(";") if p.strip()]
OPENCODE_DB = OPENCODE_DBS[0]
TOOL_OUT_CHARS = 400


def _connect(db: Path | None = None) -> sqlite3.Connection | None:
    db = db or OPENCODE_DB
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=1.0)
        con.execute("PRAGMA query_only = 1")
        return con
    except sqlite3.Error:
        return None


def _tool_call(item: dict[str, Any]) -> dict[str, Any]:
    st = item.get("state") or {}
    args = json.dumps(st.get("input") or {}, ensure_ascii=False)
    out = " ".join(str(c.get("text") or "") for c in st.get("content") or [] if isinstance(c, dict))
    out = out.strip().replace("\r", "")
    if len(out) > TOOL_OUT_CHARS:
        out = out[:TOOL_OUT_CHARS] + "…"
    return {"function": {"name": item.get("name") or "?", "arguments": args},
            "status": st.get("status"), "output": out}


def _split_content(msg: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]], str]:
    """Junta raciocínio, texto e tools de uma mensagem do assistente; devolve também a fase."""
    rc, ct, tools, phase = [], [], [], "prefill"
    for item in msg.get("content") or []:
        t = item.get("type")
        if t == "reasoning" and item.get("text"):
            rc.append(item["text"]); phase = "thinking"
        elif t == "text" and item.get("text"):
            ct.append(item["text"]); phase = "output"
        elif t == "tool":
            tools.append(_tool_call(item))
            phase = "tool" if (item.get("state") or {}).get("status") not in ("completed", "error") else phase
    return "\n".join(rc), "\n".join(ct), tools, phase


def _session_row(con: sqlite3.Connection, session_id: str | None) -> dict[str, Any] | None:
    cols = "id, title, model, directory, time_created, time_updated, tokens_input, tokens_output, tokens_cache_read"
    if session_id:
        row = con.execute(f"SELECT {cols} FROM session_v2 WHERE id = ?", (session_id,)).fetchone()
    else:
        # A sessão "viva" é a da mensagem atualizada por último (session_v2 só muda no fim de cada passo).
        last = con.execute("SELECT session_id FROM session_message ORDER BY time_updated DESC LIMIT 1").fetchone()
        if not last:
            return None
        row = con.execute(f"SELECT {cols} FROM session_v2 WHERE id = ?", (last[0],)).fetchone()
    if not row:
        return None
    keys = [c.strip() for c in cols.split(",")]
    return dict(zip(keys, row))


def _messages(con: sqlite3.Connection, session_id: str) -> list[tuple[str, int, dict[str, Any]]]:
    out = []
    for typ, upd, data in con.execute(
        "SELECT type, time_updated, data FROM session_message WHERE session_id = ? ORDER BY seq", (session_id,)
    ):
        try:
            out.append((typ, int(upd or 0), json.loads(data)))
        except (TypeError, ValueError):
            continue
    return out


def _model_id(raw: Any) -> str:
    try:
        obj = json.loads(raw) if isinstance(raw, str) else (raw or {})
        return str(obj.get("id") or "—")
    except (TypeError, ValueError):
        return str(raw or "—")


def read_opencode_live(session_id: str | None = None, *, active_window_s: float = 20.0) -> dict[str, Any] | None:
    """Estado da sessão do OpenCode no formato `live_generation` (ou None se não houver banco/sessão).
    Com vários bancos, vence a sessão ativa; entre ativas (ou nenhuma), a atualizada por último."""
    states = [s for db in OPENCODE_DBS if (s := _read_live_db(db, session_id, active_window_s))]
    if not states:
        return None
    return max(states, key=lambda s: (bool(s.get("active")), float(s.get("epoch") or 0)))


def _read_live_db(db: Path, session_id: str | None, active_window_s: float) -> dict[str, Any] | None:
    con = _connect(db)
    if con is None:
        return None
    try:
        sess = _session_row(con, session_id)
        if not sess:
            return None
        msgs = _messages(con, sess["id"])
    except sqlite3.Error:
        return None
    finally:
        con.close()

    now_ms = time.time() * 1000
    completed: list[dict[str, Any]] = []
    live: dict[str, Any] | None = None
    user_prompt = ""
    turn = 0
    last_upd = 0
    finished = False
    for typ, upd, d in msgs:
        last_upd = max(last_upd, upd)
        if typ == "user":
            user_prompt = str(d.get("text") or "")
            continue
        if typ == "idle":
            finished = True
            continue
        if typ != "assistant":
            continue
        finished = False
        turn += 1
        rc, ct, tools, phase = _split_content(d)
        step = {
            "turn": turn, "step": turn, "user_prompt": user_prompt if turn == 1 else "",
            "reasoning_content": rc, "content": ct, "tool_calls": tools,
            "finish_reason": d.get("finish") or ("ok" if (d.get("time") or {}).get("completed") else None),
        }
        if (d.get("time") or {}).get("completed"):
            completed.append(step)
        else:
            live = dict(step, phase=phase)

    active = live is not None and not finished and (now_ms - last_upd) < active_window_s * 1000
    created = float(sess.get("time_created") or now_ms)
    state: dict[str, Any] = {
        "source": "opencode",
        "session_id": sess["id"],
        "active": active,
        "model": _model_id(sess.get("model")),
        "case": sess.get("title") or sess["id"],
        "rep": None,
        "turn": live["turn"] if live else turn,
        "step": live["turn"] if live else turn,
        "phase": (live or {}).get("phase") or ("done" if finished else "aguardando"),
        "elapsed_s": round(((last_upd or now_ms) - created) / 1000, 1),
        # O prompt já aparece no 1º passo concluído; repetir no passo ao vivo só polui o painel.
        "user_prompt": "" if completed else user_prompt,
        "session_prompt": user_prompt,
        "reasoning_content": (live or {}).get("reasoning_content", ""),
        "content": (live or {}).get("content", ""),
        "tool_calls": (live or {}).get("tool_calls", []),
        "completed_steps": completed,
        "tokens": {"input": sess.get("tokens_input"), "output": sess.get("tokens_output"),
                   "cache_read": sess.get("tokens_cache_read")},
        "directory": sess.get("directory"),
        "epoch": round(last_upd / 1000, 3) if last_upd else None,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(last_upd / 1000)) if last_upd else None,
    }
    return state


def find_session(title: str) -> str | None:
    """ID da sessão mais recente com esse título (em qualquer um dos bancos)."""
    best: tuple[float, str] | None = None
    for db in OPENCODE_DBS:
        con = _connect(db)
        if con is None:
            continue
        try:
            row = con.execute("SELECT id, time_created FROM session_v2 WHERE title = ? "
                              "ORDER BY time_created DESC LIMIT 1", (title,)).fetchone()
            if row and (best is None or float(row[1] or 0) > best[0]):
                best = (float(row[1] or 0), row[0])
        except sqlite3.Error:
            pass
        finally:
            con.close()
    return best[1] if best else None


def session_trace(session_id: str) -> dict[str, Any] | None:
    """Trace no formato das bancadas (`steps` com turn/reasoning/content/tool_calls) de uma sessão."""
    st = read_opencode_live(session_id, active_window_s=0)
    if st is None:
        return None
    steps = list(st["completed_steps"])
    if st["reasoning_content"] or st["content"] or st["tool_calls"]:
        steps.append({k: st[k] for k in ("turn", "reasoning_content", "content", "tool_calls")} | {"finish_reason": "incompleto"})
    return {"session_id": session_id, "model": st["model"], "title": st["case"], "elapsed_s": st["elapsed_s"],
            "tokens": st["tokens"], "user_prompt": st["session_prompt"], "steps": steps}


if __name__ == "__main__":
    s = read_opencode_live()
    if not s:
        print("Sem banco ou sessão do OpenCode.")
    else:
        print(f"{'▶' if s['active'] else '■'} {s['model']} | {s['case']} | passo {s['turn']} | {s['phase']} | "
              f"{s['elapsed_s']}s | think={len(s['reasoning_content'])}c out={len(s['content'])}c tools={len(s['tool_calls'])}")
        print("concluídos:", len(s["completed_steps"]))
        print((s["reasoning_content"] or s["content"])[-600:])
