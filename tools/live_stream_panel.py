"""Painel Live Output / MCP (Tkinter GDI, 0 MB VRAM) para acompanhar todas as geracoes e JSON-RPC 2.0."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any

COLORS = {
    "bg": "#121214",
    "card_bg": "#1a1a1e",
    "card_border": "#2a2a30",
    "fg": "#f4f4f5",
    "muted": "#a1a1aa",
    "accent": "#38bdf8",
    "purple": "#a855f7",
    "good": "#22c55e",
    "warn": "#eab308",
    "danger": "#ef4444",
    "bar_bg": "#27272a",
}

LIVE_STREAM_PATH = Path(r"C:\Users\plepl\llm\logs\live_stream.jsonl")
BENCH_ROOT = Path(r"C:\Users\plepl\llm\bench")
ROUTER_LOG = Path(r"C:\Users\plepl\llm\router.log")
REPO_LOGS_JOBS = Path(__file__).resolve().parent.parent / "logs" / "delegar" / "jobs"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_TOOLS_DIR = str(Path(__file__).resolve().parent)
if _TOOLS_DIR not in sys.path if "sys" in globals() else False:
    pass
import sys
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

try:
    from live_tap import read_live_generation
except Exception:
    def read_live_generation(bench_dir: Path | None = None) -> dict[str, Any] | None:  # type: ignore[misc]
        return None


class LiveStreamPanel(tk.Frame):
    """Stream unificado de geracoes (chat/bench/delegar), JSON-RPC 2.0 do MCP e logs do llama-server."""

    def __init__(self, parent: tk.Widget) -> None:
        super().__init__(parent, bg=COLORS["bg"])
        self.running = True
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._max_events = 400
        self._stream_offset = 0
        self._seen_files: dict[str, float] = {}
        self._log_offsets: dict[str, int] = {}
        self._dirty = False
        self._selected_raw: str = ""
        self._live_gen: dict[str, Any] | None = None
        self._last_live_key: tuple[Any, ...] | None = None
        self._live_full_text: str = ""
        self._wake_event = threading.Event()

        self.var_filter = tk.StringVar(value="Tudo")
        self.var_autoscroll = tk.BooleanVar(value=True)
        self.var_live_autoscroll = tk.BooleanVar(value=True)

        self._build_ui()
        self.worker = threading.Thread(target=self._poll_loop, daemon=True)
        self.worker.start()
        self.after(200, self._ui_tick)

    def stop(self) -> None:
        self.running = False
        self._wake_event.set()

    def _build_ui(self) -> None:
        outer = tk.PanedWindow(self, orient=tk.VERTICAL, bg=COLORS["bg"], sashwidth=5, sashrelief="flat")
        outer.pack(fill="both", expand=True, padx=6, pady=6)

        # Painel superior: Streaming ao vivo de Thinking & Output
        live_box = tk.Frame(outer, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        live_hdr = tk.Frame(live_box, bg="#202026")
        live_hdr.pack(fill="x")

        tk.Label(
            live_hdr,
            text="⚡ Streaming ao Vivo (Thinking & Output)",
            bg="#202026",
            fg=COLORS["accent"],
            font=("Segoe UI", 9, "bold"),
            padx=8,
            pady=4,
        ).pack(side="left")

        self.lbl_live_status = tk.Label(
            live_hdr,
            text="Aguardando geração ao vivo...",
            bg="#202026",
            fg=COLORS["muted"],
            font=("Consolas", 8),
            anchor="w",
        )
        self.lbl_live_status.pack(side="left", fill="x", expand=True, padx=(6, 6))

        tk.Button(
            live_hdr, text="📋 Copiar texto", command=self._copy_live_text,
            bg=COLORS["bar_bg"], fg=COLORS["fg"], relief="flat", padx=8, pady=2,
            font=("Segoe UI", 8, "bold"), cursor="hand2",
        ).pack(side="right", padx=(4, 8), pady=3)

        tk.Checkbutton(
            live_hdr, text="Auto-scroll", variable=self.var_live_autoscroll,
            bg="#202026", fg=COLORS["muted"], selectcolor="#27272a",
            activebackground="#202026", activeforeground=COLORS["fg"],
            font=("Segoe UI", 8),
        ).pack(side="right", padx=6)

        live_body = tk.Frame(live_box, bg=COLORS["bg"])
        live_body.pack(fill="both", expand=True)
        self.txt_live = tk.Text(
            live_body,
            bg=COLORS["bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Consolas", 9),
            wrap="word",
            padx=10,
            pady=6,
            height=12,
        )
        lvsb = ttk.Scrollbar(live_body, orient="vertical", command=self.txt_live.yview)
        self.txt_live.configure(yscrollcommand=lvsb.set)
        self.txt_live.pack(side="left", fill="both", expand=True)
        lvsb.pack(side="right", fill="y")
        self.txt_live.tag_configure("head", foreground=COLORS["accent"], font=("Consolas", 9, "bold"))
        self.txt_live.tag_configure("prompt", foreground=COLORS["purple"])
        self.txt_live.tag_configure("think", foreground="#cbd5e1")
        self.txt_live.tag_configure("tool", foreground=COLORS["warn"])
        self.txt_live.tag_configure("answer", foreground=COLORS["good"])
        self.txt_live.tag_configure("muted", foreground=COLORS["muted"])
        self.txt_live.insert("1.0", "Nenhuma geração SSE ativa no momento.\nQuando a bancada iniciar um turno com streaming, o <think>, tool calls e resposta aparecerão aqui em tempo real.\n", "muted")
        self.txt_live.configure(state="disabled")

        # Painel inferior: Eventos MCP / Traces / Logs
        events_box = tk.Frame(outer, bg=COLORS["bg"])

        bar = tk.Frame(events_box, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        bar.pack(fill="x", pady=(0, 4))

        tk.Label(bar, text="Filtro:", bg=COLORS["card_bg"], fg=COLORS["muted"], font=("Segoe UI", 8, "bold")).pack(side="left", padx=(8, 4), pady=5)
        for opt in ("Tudo", "Gerações", "MCP / JSON-RPC", "Logs llama-server"):
            rb = tk.Radiobutton(
                bar,
                text=opt,
                variable=self.var_filter,
                value=opt,
                command=self._refresh_tree,
                bg=COLORS["card_bg"],
                fg=COLORS["fg"],
                selectcolor="#27272a",
                activebackground=COLORS["card_bg"],
                activeforeground=COLORS["accent"],
                font=("Segoe UI", 8),
                indicatoron=False,
                padx=8,
                pady=2,
                relief="flat",
                cursor="hand2",
            )
            rb.pack(side="left", padx=2, pady=4)

        tk.Button(
            bar, text="📋 Copiar JSON", command=self._copy_json,
            bg=COLORS["bar_bg"], fg=COLORS["fg"], relief="flat", padx=8, pady=2,
            font=("Segoe UI", 8, "bold"), cursor="hand2",
        ).pack(side="right", padx=(4, 8), pady=4)

        tk.Button(
            bar, text="🗑 Limpar", command=self._clear,
            bg=COLORS["bar_bg"], fg=COLORS["fg"], relief="flat", padx=8, pady=2,
            font=("Segoe UI", 8, "bold"), cursor="hand2",
        ).pack(side="right", padx=4, pady=4)

        tk.Checkbutton(
            bar, text="Auto-scroll", variable=self.var_autoscroll,
            bg=COLORS["card_bg"], fg=COLORS["muted"], selectcolor="#27272a",
            activebackground=COLORS["card_bg"], activeforeground=COLORS["fg"],
            font=("Segoe UI", 8),
        ).pack(side="right", padx=6)

        paned = tk.PanedWindow(events_box, orient=tk.HORIZONTAL, bg=COLORS["bg"], sashwidth=5, sashrelief="flat")
        paned.pack(fill="both", expand=True)

        left = tk.Frame(paned, bg=COLORS["card_bg"])
        cols = ("hora", "tipo", "fonte", "status", "resumo")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", style="Custom.Treeview", selectmode="browse")
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        specs = {
            "hora": ("Hora", 64, "center"),
            "tipo": ("Tipo", 78, "center"),
            "fonte": ("Modelo / Fonte", 150, "w"),
            "status": ("Status", 64, "center"),
            "resumo": ("Resumo", 240, "w"),
        }
        for c, (t, w, a) in specs.items():
            self.tree.heading(c, text=t, anchor=a)
            self.tree.column(c, width=w, minwidth=45, anchor=a, stretch=(c == "resumo"))
        self.tree.tag_configure("mcp_rpc", foreground=COLORS["purple"])
        self.tree.tag_configure("chat", foreground=COLORS["accent"])
        self.tree.tag_configure("bench", foreground=COLORS["good"])
        self.tree.tag_configure("log", foreground=COLORS["muted"])
        self.tree.tag_configure("err", foreground=COLORS["danger"])
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        right = tk.Frame(paned, bg=COLORS["card_bg"], highlightbackground=COLORS["card_border"], highlightthickness=1)
        self.txt = tk.Text(
            right, bg=COLORS["bg"], fg=COLORS["fg"], insertbackground=COLORS["fg"],
            relief="flat", font=("Consolas", 9), wrap="word", padx=8, pady=6,
        )
        rvsb = ttk.Scrollbar(right, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=rvsb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        rvsb.pack(side="right", fill="y")
        self.txt.tag_configure("key", foreground=COLORS["accent"])
        self.txt.tag_configure("rpc", foreground=COLORS["purple"])
        self.txt.tag_configure("err", foreground=COLORS["danger"])
        self.txt.tag_configure("good", foreground=COLORS["good"])
        self.txt.configure(state="disabled")

        paned.add(left, minsize=340, stretch="always")
        paned.add(right, minsize=300, stretch="always")

        outer.add(live_box, minsize=180, stretch="always")
        outer.add(events_box, minsize=180, stretch="always")

    def _add_event(self, ev: dict[str, Any]) -> None:
        self._events.append(ev)
        if len(self._events) > self._max_events:
            self._events = self._events[-self._max_events:]
        self._dirty = True

    def _poll_loop(self) -> None:
        # Na primeira passagem, le apenas os ultimos 64 KB do stream para iniciar rapido
        if LIVE_STREAM_PATH.is_file():
            sz = LIVE_STREAM_PATH.stat().st_size
            self._stream_offset = max(0, sz - 65536)

        while self.running:
            try:
                live_gen = read_live_generation()
                with self._lock:
                    self._live_gen = live_gen
                self._read_stream_jsonl()
                self._scan_traces_and_jobs()
                self._read_active_llama_log()
            except Exception:
                pass
            self._wake_event.wait(0.35)
            self._wake_event.clear()

    def _read_stream_jsonl(self) -> None:
        if not LIVE_STREAM_PATH.is_file():
            return
        sz = LIVE_STREAM_PATH.stat().st_size
        if sz < self._stream_offset:
            self._stream_offset = 0
        if sz == self._stream_offset:
            return
        with LIVE_STREAM_PATH.open("rb") as f:
            f.seek(self._stream_offset)
            chunk = f.read()
            self._stream_offset = f.tell()
        for ln in chunk.decode("utf-8", errors="replace").splitlines():
            s = ln.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except Exception:
                continue
            kind = str(rec.get("kind") or "chat")
            ts = str(rec.get("ts") or "")[-8:]
            fonte = rec.get("model") or rec.get("source") or "—"
            status = str(rec.get("status") or "ok")
            pay = rec.get("payload") or {}
            resumo = self._summarize_payload(kind, pay)
            with self._lock:
                self._add_event({
                    "id": f"ev_{len(self._events)}_{time.monotonic_ns()}",
                    "hora": ts,
                    "tipo": kind,
                    "fonte": fonte,
                    "status": status,
                    "resumo": resumo,
                    "raw": rec,
                })

    def _scan_traces_and_jobs(self) -> None:
        candidates: list[Path] = []
        if BENCH_ROOT.is_dir():
            for tr in BENCH_ROOT.glob("*/traces/*.json"):
                candidates.append(tr)
        if REPO_LOGS_JOBS.is_dir():
            for jb in REPO_LOGS_JOBS.glob("*.json"):
                candidates.append(jb)
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        for p in candidates[:25]:
            key = str(p)
            mt = p.stat().st_mtime
            if self._seen_files.get(key) == mt:
                continue
            first_seen = key not in self._seen_files
            self._seen_files[key] = mt
            # Na inicializacao, carrega os 5 mais recentes para dar contexto
            if first_seen and len(self._seen_files) > 8:
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if "summary" in data and "steps" in data:
                summ = data["summary"]
                kind = "bench"
                fonte = p.stem.split("__")[0]
                status = "ok" if summ.get("passed") else "falhou"
                resumo = f"{data.get('case')} ({summ.get('elapsed_s')}s, {summ.get('total_out_tokens')} tok)"
            else:
                kind = "mcp_rpc"
                fonte = data.get("model") or "delegar"
                status = str(data.get("state") or "?")
                resumo = f"job {data.get('id')} | {data.get('title') or str(data.get('spec', ''))[:60]}"
            with self._lock:
                self._add_event({
                    "id": f"file_{hash(key)}_{int(mt)}",
                    "hora": time.strftime("%H:%M:%S", time.localtime(mt)),
                    "tipo": kind,
                    "fonte": fonte,
                    "status": status,
                    "resumo": resumo,
                    "raw": data,
                })

    def _read_active_llama_log(self) -> None:
        logs: list[Path] = []
        if ROUTER_LOG.is_file():
            logs.append(ROUTER_LOG)
        if BENCH_ROOT.is_dir():
            logs.extend(BENCH_ROOT.glob("*/logs/*.log"))
        if not logs:
            return
        latest = max(logs, key=lambda p: p.stat().st_mtime)
        if time.time() - latest.stat().st_mtime > 120:
            return
        k = str(latest)
        sz = latest.stat().st_size
        if k not in self._log_offsets:
            self._log_offsets[k] = max(0, sz - 4096)
        if sz <= self._log_offsets[k]:
            return
        with latest.open("rb") as f:
            f.seek(self._log_offsets[k])
            chunk = f.read()
            self._log_offsets[k] = f.tell()
        lines = [ANSI_RE.sub("", x).strip() for x in chunk.decode("utf-8", errors="replace").splitlines() if x.strip()]
        interesting = [x for x in lines if any(t in x for t in ("prompt processing", "eval time", "print_timing", "error", "HTTP", "slot"))]
        if not interesting:
            return
        fonte = latest.stem[:24]
        is_err = any("error" in x.lower() for x in interesting)
        with self._lock:
            existing_log = next(
                (ev for ev in reversed(self._events) if ev["tipo"] == "log" and ev["fonte"] == fonte),
                None,
            )
            if existing_log is not None:
                prev_lines = list((existing_log.get("raw") or {}).get("lines") or [])
                merged = (prev_lines + interesting)[-40:]
                existing_log["hora"] = time.strftime("%H:%M:%S")
                existing_log["status"] = "err" if is_err else "ok"
                existing_log["resumo"] = interesting[-1][:110]
                existing_log["raw"] = {"file": str(latest), "lines": merged}
                self._dirty = True
            else:
                self._add_event({
                    "id": f"log_{time.monotonic_ns()}",
                    "hora": time.strftime("%H:%M:%S"),
                    "tipo": "log",
                    "fonte": fonte,
                    "status": "err" if is_err else "ok",
                    "resumo": interesting[-1][:110],
                    "raw": {"file": str(latest), "lines": interesting[-40:]},
                })

    @staticmethod
    def _summarize_payload(kind: str, pay: dict[str, Any]) -> str:
        if kind == "mcp_rpc":
            req = pay.get("request") or pay
            method = req.get("method") or pay.get("tool") or "rpc"
            params = req.get("params") or {}
            name = params.get("name") or ""
            return f"{method} {name}".strip()
        content = str(pay.get("content") or pay.get("prompt_preview") or "").replace("\n", " ")
        return content[:100] or json.dumps(pay, ensure_ascii=False)[:100]

    def _matches_filter(self, ev: dict[str, Any]) -> bool:
        flt = self.var_filter.get()
        t = ev["tipo"]
        if flt == "Tudo":
            return True
        if flt == "Gerações":
            return t in ("chat", "bench", "tool")
        if flt == "MCP / JSON-RPC":
            return t == "mcp_rpc"
        if flt == "Logs llama-server":
            return t == "log"
        return True

    def _ui_tick(self) -> None:
        if not self.running:
            return
        self._render_live_gen()
        if self._dirty:
            self._refresh_tree()
            self._dirty = False
        self.after(300, self._ui_tick)

    def _render_live_gen(self) -> None:
        with self._lock:
            lg = self._live_gen
        if not lg:
            return
        key = (
            lg.get("active"),
            lg.get("updated_at"),
            lg.get("phase"),
            lg.get("turn"),
            lg.get("step"),
            len(lg.get("reasoning_content") or ""),
            len(lg.get("content") or ""),
            len(lg.get("tool_calls") or []),
            len(lg.get("completed_steps") or []),
        )
        if key == self._last_live_key:
            return
        self._last_live_key = key

        active = bool(lg.get("active"))
        model = lg.get("model") or "—"
        case = lg.get("case") or "—"
        rep = f" rep #{lg['rep']}" if lg.get("rep") is not None else ""
        turn = lg.get("turn") or "?"
        phase = str(lg.get("phase") or "—").upper()
        elapsed = lg.get("elapsed_s") or 0
        rc = lg.get("reasoning_content") or ""
        ct = lg.get("content") or ""
        tcalls = lg.get("tool_calls") or []

        icon = "▶" if active else "✅"
        src = "OpenCode · " if lg.get("source") == "opencode" else ""
        tok = lg.get("tokens") or {}
        tok_txt = f" | in={tok.get('input')} out={tok.get('output')} cache={tok.get('cache_read')}" if tok.get("input") is not None else ""
        self.lbl_live_status.configure(
            text=f"{icon} {src}{model} | {case}{rep} | Passo {turn} | {phase} | think={len(rc)}c out={len(ct)}c | {elapsed}s{tok_txt}",
            fg=COLORS["accent"] if active else COLORS["good"],
        )

        chunks: list[tuple[str, str | None]] = []
        for cs in lg.get("completed_steps") or []:
            chunks.append((f"=== TURNO {cs.get('turn')} (passo {cs.get('step')}, {cs.get('finish_reason') or 'ok'}) ===\n", "head"))
            if cs.get("user_prompt"):
                chunks.append(("[PROMPT]\n" + cs["user_prompt"] + "\n\n", "prompt"))
            if cs.get("reasoning_content"):
                chunks.append(("[THINKING]\n" + cs["reasoning_content"] + "\n\n", "think"))
            if cs.get("tool_calls"):
                for tc in cs["tool_calls"]:
                    fn = (tc.get("function") or {}).get("name")
                    args = (tc.get("function") or {}).get("arguments")
                    chunks.append((f"[TOOL CALL] {fn}({args})\n", "tool"))
                    if tc.get("output"):
                        chunks.append((f"   → {tc['output']}\n", "muted"))
                chunks.append(("\n", None))
            if cs.get("content"):
                chunks.append(("[RESPOSTA]\n" + cs["content"] + "\n\n", "answer"))

        if active:
            chunks.append((f"=== TURNO {turn} AO VIVO ({phase} · {elapsed}s) ===\n", "head"))
            if lg.get("user_prompt"):
                chunks.append(("[PROMPT]\n" + lg["user_prompt"] + "\n\n", "prompt"))
            if rc:
                chunks.append(("[THINKING AO VIVO]\n" + rc + "\n\n", "think"))
            if tcalls:
                for tc in tcalls:
                    fn = (tc.get("function") or {}).get("name")
                    args = (tc.get("function") or {}).get("arguments")
                    st = f" [{tc['status']}]" if tc.get("status") else ""
                    chunks.append((f"[TOOL CALL AO VIVO]{st} {fn}({args})\n", "tool"))
                    if tc.get("output"):
                        chunks.append((f"   → {tc['output']}\n", "muted"))
                chunks.append(("\n", None))
            if ct:
                chunks.append(("[RESPOSTA AO VIVO]\n" + ct + "\n\n", "answer"))
            if not (rc or ct or tcalls):
                chunks.append(("(Prefill / aguardando primeiros tokens do modelo...)\n", "muted"))

        self._live_full_text = "".join(s for s, _ in chunks)
        y_first = self.txt_live.yview()[0]
        self.txt_live.configure(state="normal")
        self.txt_live.delete("1.0", "end")
        for s, tag in chunks:
            if tag:
                self.txt_live.insert("end", s, tag)
            else:
                self.txt_live.insert("end", s)
        if self.var_live_autoscroll.get():
            self.txt_live.see("end")
        else:
            self.txt_live.yview_moveto(y_first)
        self.txt_live.configure(state="disabled")

    def _copy_live_text(self) -> None:
        if not self._live_full_text:
            return
        self.clipboard_clear()
        self.clipboard_append(self._live_full_text)

    def _refresh_tree(self) -> None:
        with self._lock:
            evs = [e for e in self._events if self._matches_filter(e)]
        sel = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self._ev_map: dict[str, dict[str, Any]] = {}
        for ev in evs:
            eid = ev["id"]
            self._ev_map[eid] = ev
            tag = "err" if ev["status"] in ("err", "erro", "falhou") else ev["tipo"]
            self.tree.insert("", "end", iid=eid, values=(ev["hora"], ev["tipo"], ev["fonte"], ev["status"], ev["resumo"]), tags=(tag,))
        if sel and self.tree.exists(sel[0]):
            self.tree.selection_set(sel[0])
        elif self.var_autoscroll.get() and evs:
            last_id = evs[-1]["id"]
            self.tree.see(last_id)

    def _on_select(self, _event: Any = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        ev = getattr(self, "_ev_map", {}).get(sel[0])
        if not ev:
            return
        formatted = json.dumps(ev["raw"], ensure_ascii=False, indent=2)
        self._selected_raw = formatted
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", formatted)
        self.txt.configure(state="disabled")

    def _clear(self) -> None:
        with self._lock:
            self._events.clear()
        self.tree.delete(*self.tree.get_children())
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")

    def _copy_json(self) -> None:
        if not self._selected_raw:
            return
        self.clipboard_clear()
        self.clipboard_append(self._selected_raw)
