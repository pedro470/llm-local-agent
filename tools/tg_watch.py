"""Vigia de velocidade de geração do llama-server, lida dos próprios logs.

Por que: o transbordo de VRAM para a RAM é invisível para o llama.cpp (o driver do Windows despeja a memória
por baixo), mas o efeito aparece no log. Cada token gerado lê os pesos e o KV cache inteiros; se parte deles
está na RAM, essa leitura atravessa o PCIe (~32 GB/s contra ~640 GB/s da VRAM) e a velocidade despenca.

Como: lê as linhas `tg_3s = X t/s` (velocidade dos últimos 3 s) dos logs, agrupa por modelo e por faixa de
contexto preenchido (a velocidade cai um pouco com o contexto) e compara a mediana das últimas leituras com a
melhor mediana já vista para o mesmo modelo e faixa nesta máquina. A referência fica em tg_referencia.json.

Uso isolado (diagnóstico):  python tools/tg_watch.py
"""

from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REF_FILE = HERE / "tg_referencia.json"

# Logs conhecidos do llama-server nesta máquina. Globs pegam os servidores das bancadas.
LOG_SOURCES = [
    r"C:\Users\plepl\llm\router.log",
    str(HERE.parent / "logs" / "llama-server.log"),
    r"C:\Users\plepl\llm\bench\*\resultados\server-*.log",
    r"C:\Users\plepl\llm\bench\logs\*.log",                                  # bench_kv_ctx.py (porta 8090)
    r"C:\Users\plepl\llm\strata-local\Strata\runtime\launch-*.server.log",   # Strata (Flash-Next), outro formato
]
# O Strata não escreve tg_3s: as linhas de progresso trazem a média da resposta em curso
# ("[strata] answering: 895 of max 8192 tokens, 36.0 tok/s, 26 s") e o tamanho do prompt
# ("[strata] reading the prompt: 95,907 of 95,912 tokens"). O modelo sai do nome do arquivo.
STRATA_MODELO = "Flash-Next Coder (Strata)"
RE_STRATA_TG = re.compile(r"^\[strata\] (?:thinking|answering|writing)[^\n]*?([\d.]+) tok/s, \d+ s\s*$")
RE_STRATA_NTOK = re.compile(r"^\[strata\] reading the prompt: [\d,]+ of ([\d,]+) tokens")
ATIVO_S = 90          # sem linha nova há mais que isso: o servidor está ocioso, não alerta
JANELA = 3            # mediana das últimas N leituras de tg_3s (o MTP faz a leitura isolada oscilar)
MIN_AMOSTRAS = 5      # leituras necessárias antes de a referência valer
LIMIAR = 0.6          # abaixo de 60% da referência: alerta (transbordo de ~0,8 GB derruba ~55%)
FAIXAS_K = [8, 16, 32, 64, 128, 256]

ANSI = re.compile(r"\x1b\[[0-9;]*m")
RE_PID = re.compile(r"^\[(\d+)\]\s*")
RE_MODEL = re.compile(r"loading model '([^']+)'")
RE_TG = re.compile(r"tg_3s =\s*([\d.]+) t/s")
RE_NTOK = re.compile(r"n_tokens =\s*(\d+)")


def faixa(n_tokens: int) -> str:
    for k in FAIXAS_K:
        if n_tokens <= k * 1024:
            return f"<={k}K"
    return ">256K"


class Fluxo:
    """Estado de um servidor (um arquivo de log, ou um [pid] dentro do log do roteador)."""

    def __init__(self) -> None:
        self.modelo = "?"
        self.n_tokens = 0
        self.leituras: list[float] = []
        self.visto = 0.0


class TgWatch:
    def __init__(self, fontes: list[str] | None = None, ref_file: Path = REF_FILE) -> None:
        self.fontes = fontes or LOG_SOURCES
        self.ref_file = ref_file
        self.offsets: dict[Path, int] = {}
        self.fluxos: dict[tuple[str, str], Fluxo] = {}
        try:
            self.ref = json.loads(ref_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.ref = {}
        self._ref_sujo = False

    def _arquivos(self) -> list[Path]:
        out = []
        for f in self.fontes:
            p = Path(f)
            if "*" in f:
                out += [x for x in Path(p.anchor).glob(str(p.relative_to(p.anchor)))
                        if time.time() - x.stat().st_mtime < 3600]
            elif p.exists():
                out.append(p)
        return out

    def _linhas_novas(self, arq: Path) -> list[str]:
        try:
            tam = arq.stat().st_size
            ini = self.offsets.get(arq, 0)
            if tam < ini:  # arquivo recriado
                ini = 0
            if tam == ini:
                return []
            with arq.open("rb") as f:
                f.seek(ini)
                dados = f.read(tam - ini)
            corte = dados.rfind(b"\n") + 1  # só linhas completas
            self.offsets[arq] = ini + corte
            return dados[:corte].decode("utf-8", errors="replace").splitlines()
        except OSError:
            return []

    def poll(self) -> list[dict]:
        agora = time.time()
        for arq in self._arquivos():
            historico = arq not in self.offsets  # 1ª leitura: o passado alimenta a referência, não o "agora"
            strata = arq.name.endswith(".server.log") and "strata" in str(arq).lower()
            for bruta in self._linhas_novas(arq):
                ln = ANSI.sub("", bruta)
                if strata:
                    fl = self.fluxos.setdefault((str(arq), ""), Fluxo())
                    fl.modelo = STRATA_MODELO
                    if mm := RE_STRATA_NTOK.match(ln):
                        fl.n_tokens = int(mm.group(1).replace(",", ""))
                    if mm := RE_STRATA_TG.match(ln):
                        fl.leituras = (fl.leituras + [float(mm.group(1))])[-JANELA:]
                        fl.visto = 0.0 if historico else agora
                        if len(fl.leituras) == JANELA:
                            self._atualizar_ref(fl)
                    continue
                m = RE_PID.match(ln)
                fl = self.fluxos.setdefault((str(arq), m.group(1) if m else ""), Fluxo())
                if mm := RE_MODEL.search(ln):
                    fl.modelo, fl.leituras = Path(mm.group(1)).name, []
                if mm := RE_NTOK.search(ln):
                    fl.n_tokens = int(mm.group(1))
                if mm := RE_TG.search(ln):
                    fl.leituras = (fl.leituras + [float(mm.group(1))])[-JANELA:]
                    fl.visto = 0.0 if historico else agora
                    if len(fl.leituras) == JANELA:
                        self._atualizar_ref(fl)
        if self._ref_sujo:
            try:
                self.ref_file.write_text(json.dumps(self.ref, indent=1, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            self._ref_sujo = False
        return self.estado(agora)

    def _atualizar_ref(self, fl: Fluxo) -> None:
        r = self.ref.setdefault(f"{fl.modelo}|{faixa(fl.n_tokens)}", {"melhor": 0.0, "amostras": 0})
        r["amostras"] += 1
        med = statistics.median(fl.leituras)
        if med > r["melhor"]:
            r["melhor"] = round(med, 1)
        self._ref_sujo = True

    def estado(self, agora: float | None = None) -> list[dict]:
        """Servidores gerando agora, com a velocidade atual, a referência e se está lento."""
        agora = agora or time.time()
        out = []
        for fl in self.fluxos.values():
            if not fl.leituras or agora - fl.visto > ATIVO_S:
                continue
            f = faixa(fl.n_tokens)
            r = self.ref.get(f"{fl.modelo}|{f}", {})
            atual = statistics.median(fl.leituras)
            valida = r.get("amostras", 0) >= MIN_AMOSTRAS and r.get("melhor", 0) > 0
            out.append({"modelo": fl.modelo, "faixa": f, "tg": round(atual, 1),
                        "referencia": r.get("melhor") if valida else None,
                        "lento": bool(valida and atual < LIMIAR * r["melhor"])})
        return out


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    w = TgWatch()
    w.poll()
    print("Referências (melhor mediana de tg_3s por modelo e faixa de contexto):")
    for k, v in sorted(w.ref.items()):
        print(f"  {k}: {v['melhor']} t/s ({v['amostras']} amostras)")
    print("Gerando agora:", w.estado() or "nenhum servidor")
