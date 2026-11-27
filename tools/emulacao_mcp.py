"""Ferramentas de leitura para o projeto Emulação (MCP, stdio).

Modelos locais erram ao ler um log de 60 mil linhas por amostra (head/tail/grep) e ao garimpar o JSON
das releases. Estas ferramentas fazem a contagem no arquivo inteiro e devolvem um resumo pequeno, com
número de linha, para o modelo citar e interpretar sem ler o log.

  resumo_log       pausas de quadro, esperas de shader, draws retidos, memória e erros de um eden_log
  releases_lichii  releases do Lichii depois de uma build, com data, commit, zip PGO e changelog

Só leitura: não executa nada da build, não baixa artefatos.
Uso: python emulacao_mcp.py            (servidor MCP stdio)
     python emulacao_mcp.py --teste    (imprime as duas saídas no terminal)
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path
from pydantic import Field
from typing import Annotated

EMU_ROOT = Path(r"C:\Users\plepl\Downloads\07-Games-e-Emuladores\Emulacao")
REPO = "zortos293/Lichii"

RE_TS = re.compile(r"^\[\s*([\d.]+)\]")
RE_PRES = re.compile(r"last 600 presents: frame (\d+) us \(max (\d+), (\d+) over 100 ms\)")
RE_COMPUTE = re.compile(r"Compute dispatch waited ([\d.]+) ms for pipeline (\w+)")
RE_HELD = re.compile(r"([\d.]+) ms of draws held for unbuilt pipelines")
RE_MARGIN = re.compile(r"out of memory (\d+) MiB, host spill (\d+) MiB.*?budget (\d+) MiB")
RE_ASTC = re.compile(r"ASTC GPU decodes: (\d+) in (\d+) ms, (\d+) ms waiting")
RE_FSR = re.compile(r"FSR \d+ evaluated frame=\d+ (\d+x\d+) -> (\d+x\d+)")
RE_TITLE = re.compile(r"\b(0[0-9A-Fa-f]{15})\b")


def _n(x: int) -> str:
    return f"{x:,}".replace(",", ".")


def _ts(line: str) -> float | None:
    m = RE_TS.match(line)
    return float(m.group(1)) if m else None


def _default_log() -> Path:
    logs = sorted(EMU_ROOT.glob("Lichii-*/user/log/eden_log.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not logs:
        raise FileNotFoundError("nenhum Lichii-*/user/log/eden_log.txt na pasta Emulação")
    return logs[0]


def resumo_log_texto(caminho: str | None = None) -> str:
    p = Path(caminho) if caminho else _default_log()
    if not p.is_absolute():
        p = EMU_ROOT / p
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    version = next((ln.split("Lichii Version:")[1].strip() for ln in lines[:40] if "Lichii Version:" in ln), "?")
    gpu = next((ln.split(":", 3)[-1].strip()[:90] for ln in lines if "AMD Radeon" in ln or "NVIDIA GeForce" in ln), "?")
    titles: dict[str, int] = {}
    pres, compute, held, margins, astc_wait, errors, criticals = [], [], [], [], 0, [], []
    fsr = None
    last_ts = 0.0
    for n, ln in enumerate(lines, 1):
        t = _ts(ln)
        if t is not None:
            last_ts = t
        if m := RE_PRES.search(ln):
            pres.append((n, t, int(m.group(1)), int(m.group(2)), int(m.group(3))))
        elif m := RE_COMPUTE.search(ln):
            compute.append((n, t, float(m.group(1))))
        elif m := RE_HELD.search(ln):
            v = float(m.group(1))
            if v > 0:
                held.append((n, t, v))
        elif m := RE_MARGIN.search(ln):
            margins.append((n, int(m.group(1)), int(m.group(2)), int(m.group(3))))
        elif m := RE_ASTC.search(ln):
            astc_wait += int(m.group(3))
        elif fsr is None and (m := RE_FSR.search(ln)):
            fsr = f"{m.group(1)} -> {m.group(2)}"
        if "<Critical>" in ln:
            criticals.append(n)
        elif "<Error>" in ln:
            errors.append(n)
        if "title" in ln.lower() or "program" in ln.lower():
            for tid in RE_TITLE.findall(ln):
                titles[tid.upper()] = titles.get(tid.upper(), 0) + 1

    out = [f"Arquivo: {p} ({_n(p.stat().st_size)} bytes, {_n(len(lines))} linhas)",
           f"Versão: {version} | GPU: {gpu} | FSR: {fsr or 'não registrado'}",
           f"Duração do log: {_n(round(last_ts))} s (~{last_ts / 3600:.1f} h)"]
    if titles:
        out.append("Title IDs citados: " + ", ".join(f"{k} ({v}x)" for k, v in sorted(titles.items(), key=lambda x: -x[1])[:3]))

    out.append("")
    out.append("## Pausas de quadro (estatística a cada 600 apresentações, arquivo inteiro)")
    if pres:
        bad = [r for r in pres if r[4] > 0]
        out.append(f"Janelas: {len(pres)} | com quadro >100 ms: {len(bad)} ({100 * len(bad) / len(pres):.0f}%) | "
                   f"quadros >100 ms somados: {sum(r[4] for r in bad)} | média típica: {sorted(r[2] for r in pres)[len(pres) // 2] / 1000:.1f} ms")
        if last_ts:
            thirds = [0, 0, 0]
            for r in bad:
                thirds[min(2, int(3 * (r[1] or 0) / last_ts))] += 1
            out.append(f"Janelas com pausa por terço da sessão (início/meio/fim): {thirds[0]}/{thirds[1]}/{thirds[2]}")
        out.append("Piores (pausa máxima | linha | tempo | quadros >100 ms na janela):")
        for r in sorted(bad, key=lambda r: -r[3])[:6]:
            out.append(f"  {r[3] / 1e6:.2f} s | L{r[0]} | {r[1]:.0f} s | {r[4]}")
        out.append(f"Última janela: L{pres[-1][0]}, máx {pres[-1][3] / 1000:.0f} ms, {pres[-1][4]} acima de 100 ms "
                   "(não representa a sessão inteira)")
    else:
        out.append("Nenhuma linha 'last 600 presents' no arquivo.")

    out.append("")
    out.append("## Shaders/pipelines em tempo de jogo")
    if compute:
        big = [c for c in compute if c[2] >= 100]
        out.append(f"Esperas de compute por pipeline não pronto: {len(compute)} (>=100 ms: {len(big)}), "
                   f"máx {max(c[2] for c in compute):.0f} ms, soma {sum(c[2] for c in compute) / 1000:.1f} s. Piores: "
                   + ", ".join(f"L{c[0]} {c[2]:.0f} ms" for c in sorted(compute, key=lambda c: -c[2])[:4]))
    else:
        out.append("Esperas de compute: nenhuma registrada.")
    if held:
        out.append(f"Janelas com draws retidos por pipeline gráfico não compilado: {len(held)}, máx {max(h[2] for h in held):.0f} ms, "
                   f"soma {sum(h[2] for h in held) / 1000:.1f} s. Piores: "
                   + ", ".join(f"L{h[0]} {h[2]:.0f} ms" for h in sorted(held, key=lambda h: -h[2])[:4]))
    else:
        out.append("Draws retidos por pipeline não compilado: nenhum.")

    out.append("")
    out.append("## Memória e texturas")
    if margins:
        out.append(f"Margens: OOM máx {max(m[1] for m in margins)} MiB, transbordo para RAM (host spill) máx "
                   f"{max(m[2] for m in margins)} MiB, menor orçamento {min(m[3] for m in margins)} MiB ({len(margins)} registros)")
    out.append(f"ASTC: espera total por decodificação {astc_wait} ms (em 'N decodes in X ms', X é a janela do registro, não a duração)")
    out.append(f"Linhas <Error>: {len(errors)} (primeiras: {', '.join('L%d' % n for n in errors[:4]) or '—'}) | "
               f"<Critical>: {len(criticals)} ({', '.join('L%d' % n for n in criticals[:3]) or '—'})")
    out.append("")
    out.append("Contagens feitas no arquivo inteiro. Cite as linhas (L...) ao afirmar algo sobre o log.")
    return "\n".join(out)


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "emulacao-mcp", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def releases_lichii_texto(desde: str = "build-341", filtro: str | None = None, max_itens: int = 40) -> str:
    rels = _get_json(f"https://api.github.com/repos/{REPO}/releases?per_page=15")
    rels = sorted(rels, key=lambda r: r["published_at"])
    base = next((r for r in rels if r["tag_name"] == desde), None)
    if base is None:
        return f"Release '{desde}' não está entre as 15 mais recentes de {REPO}."
    newer = [r for r in rels if r["published_at"] > base["published_at"]]
    if not newer:
        return f"Nenhuma release depois de {desde} ({base['published_at']}). Mais recente: {rels[-1]['tag_name']}."
    keys = [k.strip().lower() for k in filtro.split(",")] if filtro else []
    out = [f"{len(newer)} release(s) depois de {desde} ({base['published_at'][:10]}), em {REPO}:"]
    for r in reversed(newer):
        body = r.get("body") or ""
        commit = re.search(r"at `?([0-9a-f]{7,40})", body)
        pgo = next((a for a in r.get("assets") or [] if a["name"] == "lichii-windows-x86_64-pgo.zip"), None)
        out.append("")
        out.append(f"### {r['tag_name']} | publicada {r['published_at']} | commit {commit.group(1)[:10] if commit else '?'}")
        out.append(f"URL: {r['html_url']}")
        if pgo:
            out.append(f"Zip PGO Windows: {_n(pgo['size'])} bytes, digest {pgo.get('digest') or '—'}")
        body = body.split("## Downloads")[0].split("\n---")[0]
        section = ""
        items = []
        for ln in body.splitlines():
            if ln.startswith("#"):
                section = ln.lstrip("# ").strip()
            elif ln.lstrip().startswith("- "):
                txt = re.sub(r"\[(#\d+)\]\([^)]*\)", r"\1", ln.strip()[2:])
                if not keys or any(k in (txt + " " + section).lower() for k in keys):
                    items.append(f"- [{section}] {txt[:220]}")
        out.extend(items[:max_itens])
        if len(items) > max_itens:
            out.append(f"(+{len(items) - max_itens} itens; refine com filtro)")
    return "\n".join(out)


def _server():
    from pydantic import Field
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("emulacao", instructions=(
        "Leitura do projeto Emulação (Lichii). Para qualquer afirmação sobre o log do emulador use resumo_log: "
        "ele conta o arquivo inteiro; head/tail/grep mostram só uma amostra e levam a conclusões erradas. "
        "Para builds novas do Lichii use releases_lichii em vez de garimpar a API do GitHub."))

    @mcp.tool()
    def resumo_log(
        caminho: Annotated[str | None, Field(description=(
            "Caminho do eden_log.txt (absoluto ou relativo à pasta Emulação). Vazio = o log mais recente "
            "de Lichii-*/user/log/."))] = None,
    ) -> str:
        """Resumo do log do Lichii no arquivo inteiro: pausas de quadro >100 ms (contagem, piores com linha e distribuição na sessão), esperas de shader de compute, draws retidos por pipeline não compilado, transbordo de memória, ASTC e erros. Use antes de afirmar qualquer coisa sobre gargalos do log."""
        try:
            return resumo_log_texto(caminho)
        except Exception as e:  # noqa: BLE001
            return f"ERRO: {e}"

    @mcp.tool()
    def releases_lichii(
        desde: Annotated[str, Field(description="Tag da build instalada; lista as publicadas depois dela.")] = "build-341",
        filtro: Annotated[str | None, Field(description=(
            "Palavras separadas por vírgula para filtrar o changelog (ex.: 'shader,ocarina,amd,memory'). "
            "Vazio = todos os itens."))] = None,
    ) -> str:
        """Releases do Lichii (zortos293/Lichii) publicadas depois de uma build: data, commit, tamanho e digest do zip PGO de Windows e os itens do changelog por seção. Só leitura, não baixa nada."""
        try:
            return releases_lichii_texto(desde, filtro)
        except Exception as e:  # noqa: BLE001
            return f"ERRO: {e}"

    return mcp


if __name__ == "__main__":
    if "--teste" in sys.argv:
        print(resumo_log_texto())
        print("\n" + "=" * 60 + "\n")
        print(releases_lichii_texto())
    else:
        _server().run(transport="stdio")
