"""MCP genérico "casa": ferramentas que digerem antes de entregar, para modelos locais no OpenCode.

Modelos locais erram ao garimpar arquivos grandes, páginas cruas e configs na mão. Cada ferramenta aqui faz o
trabalho determinístico e devolve pouco texto, com a prova junto (arquivo:linha, URL, diff).

Leitura
  resumir_log      conta padrões (regex) no arquivo inteiro; piores casos e exemplos com número de linha
  releases         releases de um repositório do GitHub depois de uma tag, com changelog filtrável
  ler_pagina       página web como texto limpo (sem script/estilo/menu), com título, data e corte
  ler_config       JSON (subárvore por caminho a/b/c) ou INI (uma seção) sem despejar o arquivo inteiro
Escrita de configuração (só dentro de CASA_WRITE_ROOTS; backup antes; validação depois; devolve o diff)
  editar_json      define ou remove um valor por caminho a/b/c
  editar_ini       define ou remove uma chave, ou remove uma seção, preservando comentários
  desfazer_config  volta o arquivo ao backup mais recente feito por estas ferramentas
Ambiente LLM
  roteador_status  modelos do llama-server (roteador) e quais estão carregados
  medir_vram       projeção de VRAM de um preset do models.ini com o llama-fit-params (1 s, sem carregar pesos)
  vram_agora       VRAM real do modelo carregado (dedicada + compartilhada do Windows) e o transbordo

Variáveis de ambiente
  CASA_WRITE_ROOTS  raízes de escrita separadas por ';' (padrão: <projeto>/teste_sandbox)
  CASA_MODELS_INI   models.ini usado por medir_vram (padrão: C:/Users/plepl/llm/models.ini)
  CASA_ROUTER_URL   URL do roteador (padrão: http://127.0.0.1:8080)
  CASA_LLAMA_BIN    pasta do llama.cpp (padrão: C:/Users/plepl/llm/llama.cpp/vulkan)

Uso: python casa_mcp.py           (servidor MCP stdio)
     python casa_mcp.py --teste   (exercita as ferramentas de leitura no terminal)
"""

from __future__ import annotations

import difflib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS_INI = Path(os.environ.get("CASA_MODELS_INI", r"C:\Users\plepl\llm\models.ini"))
ROUTER_URL = os.environ.get("CASA_ROUTER_URL", "http://127.0.0.1:8080").rstrip("/")
LLAMA_BIN = Path(os.environ.get("CASA_LLAMA_BIN", r"C:\Users\plepl\llm\llama.cpp\vulkan"))
VRAM_TETO_MIB = 14694  # 14,35 GiB: teto limpo de VRAM dedicada na RX 9070 XT (AGENTS.md)
# O fit-params não conta o contexto do rascunho MTP nem a sobra do driver. Calibração de 24/11/2026 contra
# Dedicated + Shared do Windows (descontada a base de ~500 MiB compartilhados que todo modelo mostra):
# Qwen 128K x3 fit 14.975 x real 17.086 (+2.111, MTP); Bonsai 128K x3 11.921 x 13.847 (+1.926, MTP);
# Gemma 128K x3 16.004 x 15.816 (-188, sem MTP). Erro de ±0,5 GiB: confirme com vram_agora depois de carregar.
MTP_FOLGA_MIB = 1500  # meio-termo entre +2.111 (Qwen 128K x3) e ~+700 (Qwen 64K x1, Tiel): o rascunho MTP cresce com o ctx
SEM_MTP_FOLGA_MIB = 0
SHARED_BASE_MIB = 500
BACKUP_TAG = ".casa-bak-"
UA = "casa-mcp (local agent tools)"


def _write_roots() -> list[Path]:
    raw = os.environ.get("CASA_WRITE_ROOTS")
    if not raw:
        return [(PROJECT_ROOT / "teste_sandbox").resolve()]
    return [Path(p).expanduser().resolve() for p in raw.split(";") if p.strip()]


def _n(x: float) -> str:
    return f"{x:,.0f}".replace(",", ".")


# ---------------------------------------------------------------- leitura de log

def resumir_log_texto(caminho: str, padroes: list[str], exemplos: int = 3, max_linhas: int = 2_000_000) -> str:
    """padroes: 'rotulo=regex'. Se a regex tiver um grupo nomeado v (número), soma, máximo e piores por v."""
    p = Path(caminho).expanduser()
    if not p.is_file():
        return f"ERRO: arquivo não encontrado: {p}"
    if not padroes:
        return "ERRO: informe ao menos um padrão 'rotulo=regex' (ex.: 'erro=<Error>', 'espera=waited (?P<v>[\\d.]+) ms')."
    regs = []
    for item in padroes:
        rot, sep, rx = item.partition("=")
        if not sep:
            rot, rx = item, item
        try:
            regs.append((rot.strip(), re.compile(rx)))
        except re.error as e:
            return f"ERRO: regex inválida em '{item}': {e}"
    stats = {rot: {"n": 0, "linhas": [], "vals": []} for rot, _ in regs}
    total = 0
    with p.open(encoding="utf-8", errors="replace") as f:
        for total, ln in enumerate(f, 1):
            if total > max_linhas:
                break
            for rot, rx in regs:
                m = rx.search(ln)
                if not m:
                    continue
                s = stats[rot]
                s["n"] += 1
                v = None
                if "v" in rx.groupindex and m.group("v") is not None:
                    try:
                        v = float(m.group("v"))
                    except ValueError:
                        v = None
                if v is not None:
                    s["vals"].append((v, total, ln.strip()[:200]))
                elif len(s["linhas"]) < exemplos:
                    s["linhas"].append((total, ln.strip()[:200]))
    out = [f"Arquivo: {p} ({_n(p.stat().st_size)} bytes, {_n(total)} linhas lidas, arquivo inteiro)"]
    for rot, _rx in regs:
        s = stats[rot]
        out.append("")
        out.append(f"## {rot}: {s['n']} ocorrência(s)")
        if s["vals"]:
            vals = [v for v, _, _ in s["vals"]]
            pos = sum(1 for v in vals if v > 0)
            out.append(f"v: máx {max(vals):g}, soma {sum(vals):g}, média {sum(vals) / len(vals):.3g} "
                       f"({len(vals)} com valor, {pos} com v > 0)")
            out.append("Piores (maior v):")
            for v, n, txt in sorted(s["vals"], key=lambda x: -x[0])[:exemplos]:
                out.append(f"  L{n} (v={v:g}): {txt}")
        for n, txt in s["linhas"]:
            out.append(f"  L{n}: {txt}")
    out.append("")
    out.append("Contagens no arquivo inteiro. Cite L<n> ao afirmar algo; para ver uma linha inteira, leia o arquivo nela.")
    return "\n".join(out)


# ---------------------------------------------------------------- releases

def _get(url: str, accept: str = "*/*", timeout: int = 30) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get_content_charset() or "utf-8"


def releases_texto(repo: str, desde: str | None = None, filtro: str | None = None, max_itens: int = 30,
                   quantas: int = 10) -> str:
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
        return "ERRO: repo deve ser 'dono/nome' (ex.: zortos293/Lichii)."
    raw, _ = _get(f"https://api.github.com/repos/{repo}/releases?per_page=30", "application/vnd.github+json")
    rels = sorted(json.loads(raw), key=lambda r: r.get("published_at") or "")
    if not rels:
        return f"{repo}: nenhuma release publicada."
    if desde:
        base = next((r for r in rels if r["tag_name"] == desde), None)
        if base is None:
            return (f"Tag '{desde}' não está entre as 30 releases mais recentes de {repo}. "
                    f"Mais recentes: {', '.join(r['tag_name'] for r in rels[-5:])}.")
        sel = [r for r in rels if (r.get("published_at") or "") > (base.get("published_at") or "")]
        if not sel:
            return f"Nenhuma release depois de {desde} ({base['published_at'][:10]}). Mais recente: {rels[-1]['tag_name']}."
        head = f"{len(sel)} release(s) de {repo} depois de {desde} ({base['published_at'][:10]}):"
    else:
        sel = rels[-quantas:]
        head = f"As {len(sel)} releases mais recentes de {repo}:"
    keys = [k.strip().lower() for k in filtro.split(",") if k.strip()] if filtro else []
    out = [head]
    for r in reversed(sel):
        out.append("")
        out.append(f"### {r['tag_name']} | publicada {(r.get('published_at') or '?')[:10]}"
                   f"{' | pré-release' if r.get('prerelease') else ''} | {r['html_url']}")
        assets = r.get("assets") or []
        if assets:
            out.append("Arquivos: " + "; ".join(f"{a['name']} ({_n(a['size'])} B)" for a in assets[:6])
                       + (f"; +{len(assets) - 6}" if len(assets) > 6 else ""))
        section, items = "", []
        for ln in (r.get("body") or "").splitlines():
            if ln.startswith("#"):
                section = ln.lstrip("# ").strip()
            elif ln.lstrip().startswith(("- ", "* ")):
                txt = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", ln.strip()[2:])
                if not keys or any(k in (txt + " " + section).lower() for k in keys):
                    items.append(f"- [{section or 'geral'}] {txt[:220]}")
        out.extend(items[:max_itens])
        if len(items) > max_itens:
            out.append(f"(+{len(items) - max_itens} itens; refine com filtro)")
        if not items:
            out.append("(nenhum item de lista no changelog" + (" com esse filtro)" if keys else ")"))
    return "\n".join(out)


# ---------------------------------------------------------------- página web

class _Texto(HTMLParser):
    PULA = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside", "iframe"}
    BLOCO = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.partes: list[str] = []
        self.pula = 0
        self.titulo = ""
        self._no_titulo = False
        self.datas: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag in self.PULA:
            self.pula += 1
        elif tag == "title":
            self._no_titulo = True
        elif tag == "meta" and (a.get("property") or a.get("name") or "").lower() in (
                "article:published_time", "article:modified_time", "date", "og:updated_time", "dc.date"):
            if a.get("content"):
                self.datas.append(a["content"][:25])
        elif tag == "time" and a.get("datetime"):
            self.datas.append(a["datetime"][:25])
        if tag in self.BLOCO:
            self.partes.append("\n")
        if tag.startswith("h") and len(tag) == 2 and tag[1].isdigit():
            self.partes.append("#" * int(tag[1]) + " ")
        if tag == "li":
            self.partes.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.PULA and self.pula:
            self.pula -= 1
        elif tag == "title":
            self._no_titulo = False
        if tag in self.BLOCO:
            self.partes.append("\n")

    def handle_data(self, data: str) -> None:
        if self._no_titulo:
            self.titulo += data
        elif not self.pula:
            self.partes.append(data)


def ler_pagina_texto(url: str, max_chars: int = 6000, inicio: int = 0, procurar: str | None = None) -> str:
    if not url.startswith(("http://", "https://")):
        return "ERRO: a URL precisa começar com http:// ou https://"
    try:
        raw, cs = _get(url, "text/html,application/json,text/plain;q=0.9,*/*;q=0.5")
    except Exception as e:  # noqa: BLE001
        return f"ERRO ao abrir {url}: {e}"
    txt = raw.decode(cs, errors="replace")
    titulo, datas = "", []
    if "<html" in txt[:2000].lower() or "<body" in txt.lower():
        p = _Texto()
        p.feed(txt)
        titulo, datas = html.unescape(p.titulo.strip()), p.datas
        txt = "".join(p.partes)
    txt = re.sub(r"[ \t\r\f\v]+", " ", txt)
    txt = re.sub(r"\n\s*\n+", "\n\n", txt).strip()
    total = len(txt)
    if procurar:
        idx = txt.lower().find(procurar.lower())
        if idx < 0:
            return f"URL: {url}\nTítulo: {titulo or '—'}\n'{procurar}' não aparece no texto ({_n(total)} caracteres)."
        inicio = max(0, idx - max_chars // 4)
    trecho = txt[inicio:inicio + max_chars]
    cab = [f"URL: {url}", f"Título: {titulo or '—'}"]
    if datas:
        cab.append("Datas na página: " + ", ".join(dict.fromkeys(datas))[:120])
    cab.append(f"Texto limpo: {_n(total)} caracteres; mostrando {_n(inicio)}–{_n(inicio + len(trecho))}"
               + (" (há mais: chame de novo com inicio maior ou use procurar)" if inicio + len(trecho) < total else ""))
    return "\n".join(cab) + "\n\n" + trecho


# ---------------------------------------------------------------- configs

def _resolver(caminho: str) -> Path:
    return Path(caminho).expanduser().resolve()


def _checar_escrita(p: Path) -> str | None:
    roots = _write_roots()
    if any(p.is_relative_to(r) for r in roots):
        return None
    return (f"RECUSADO: {p} está fora das raízes de escrita ({'; '.join(str(r) for r in roots)}). "
            "Edite uma cópia dentro delas ou peça ao usuário para mudar CASA_WRITE_ROOTS.")


def _json_load(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8"))


def _partes(caminho_chave: str) -> list[str]:
    return [k for k in (caminho_chave or "").split("/") if k != ""]


def _ini_parse(texto: str) -> tuple[list[str], dict[str, dict[str, tuple[int, str]]], dict[str, tuple[int, int]]]:
    """Devolve linhas, {secao: {chave: (indice_linha, valor)}} e {secao: (inicio, fim_exclusivo)}."""
    linhas = texto.splitlines()
    secoes: dict[str, dict[str, tuple[int, str]]] = {"": {}}
    limites: dict[str, tuple[int, int]] = {}
    atual, ini = "", 0
    for i, ln in enumerate(linhas):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            limites[atual] = (ini, i)
            atual, ini = s[1:-1].strip(), i
            if atual in secoes:
                raise ValueError(f"seção duplicada [{atual}] na linha {i + 1}")
            secoes[atual] = {}
        elif s and not s.startswith((";", "#")):
            k, sep, v = s.partition("=")
            if not sep:
                raise ValueError(f"linha {i + 1} sem '=': {s[:60]}")
            secoes[atual][k.strip()] = (i, v.strip())
    limites[atual] = (ini, len(linhas))
    return linhas, secoes, limites


def ler_config_texto(caminho: str, chave: str | None = None, max_chars: int = 5000) -> str:
    p = _resolver(caminho)
    if not p.is_file():
        return f"ERRO: arquivo não encontrado: {p}"
    if p.suffix.lower() in (".json", ".jsonc"):
        try:
            d = _json_load(p)
        except Exception as e:  # noqa: BLE001
            return f"ERRO: JSON inválido em {p}: {e}"
        no = d
        for k in _partes(chave or ""):
            if isinstance(no, dict) and k in no:
                no = no[k]
            elif isinstance(no, list) and k.isdigit() and int(k) < len(no):
                no = no[int(k)]
            else:
                filhos = list(no.keys())[:40] if isinstance(no, dict) else []
                return f"Caminho '{chave}' não existe em {p}. Chaves disponíveis neste nível: {filhos}"
        txt = json.dumps(no, ensure_ascii=False, indent=2)
        extra = ""
        if isinstance(no, dict):
            extra = f"\nChaves neste nível: {list(no.keys())[:60]}"
        corte = f"\n(cortado em {max_chars} de {len(txt)} caracteres; peça uma subárvore)" if len(txt) > max_chars else ""
        return f"{p} :: {chave or '(raiz)'}{extra}\n{txt[:max_chars]}{corte}"
    try:
        linhas, secoes, limites = _ini_parse(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return f"ERRO: INI inválido em {p}: {e}"
    if not chave:
        return (f"{p}: {len(secoes) - 1} seção(ões): " + ", ".join(f"[{s}]" for s in secoes if s)
                + (f"\nChaves globais (antes da 1ª seção): {list(secoes[''])}" if secoes[""] else ""))
    if chave not in secoes:
        return f"Seção [{chave}] não existe em {p}. Seções: {[s for s in secoes if s]}"
    a, b = limites[chave]
    while a > 0 and linhas[a - 1].strip().startswith((";", "#")):
        a -= 1  # comentários colados acima da seção pertencem a ela
    while b > a and (not linhas[b - 1].strip() or linhas[b - 1].strip().startswith((";", "#"))):
        b -= 1  # e os do fim pertencem à próxima
    return f"{p} :: [{chave}] (linhas {a + 1}–{b})\n" + "\n".join(linhas[a:b])


def _backup(p: Path) -> Path:
    bak = p.with_name(p.name + BACKUP_TAG + time.strftime("%Y%m%d-%H%M%S"))
    n = 1
    while bak.exists():
        bak = p.with_name(p.name + BACKUP_TAG + time.strftime("%Y%m%d-%H%M%S") + f"-{n}")
        n += 1
    shutil.copy2(p, bak)
    return bak


def _diff(antes: str, depois: str, nome: str, max_linhas: int = 60) -> str:
    d = list(difflib.unified_diff(antes.splitlines(), depois.splitlines(), f"{nome} (antes)", f"{nome} (depois)",
                                  n=1, lineterm=""))
    if not d:
        return "(nenhuma mudança)"
    return "\n".join(d[:max_linhas]) + (f"\n(+{len(d) - max_linhas} linhas de diff)" if len(d) > max_linhas else "")


def editar_json_texto(caminho: str, chave: str, valor_json: str | None = None, remover: bool = False) -> str:
    p = _resolver(caminho)
    if err := _checar_escrita(p):
        return err
    if not p.is_file():
        return f"ERRO: arquivo não encontrado: {p}"
    partes = _partes(chave)
    if not partes:
        return "ERRO: informe o caminho da chave no formato a/b/c (ex.: providers/llama-local/models/x/limit/context)."
    antes = p.read_text(encoding="utf-8")
    try:
        d = json.loads(antes)
    except Exception as e:  # noqa: BLE001
        return f"ERRO: o arquivo já está com JSON inválido ({e}); nada foi alterado."
    if not remover:
        if valor_json is None:
            return "ERRO: informe valor_json (um JSON: 131072, \"texto\", true, {\"a\": 1}) ou remover=true."
        try:
            valor = json.loads(valor_json)
        except Exception as e:  # noqa: BLE001
            return f"ERRO: valor_json não é JSON válido ({e}). Texto precisa de aspas: \"\\\"medium\\\"\"."
    no = d
    for k in partes[:-1]:
        if not isinstance(no, dict):
            return f"ERRO: '{k}' está dentro de um valor que não é objeto; nada foi alterado."
        if k not in no:
            if remover:
                return f"Nada a remover: '{chave}' não existe."
            no[k] = {}
        no = no[k]
    ult = partes[-1]
    if not isinstance(no, dict):
        return "ERRO: o pai da chave não é um objeto; nada foi alterado."
    if remover:
        if ult not in no:
            return f"Nada a remover: '{chave}' não existe."
        del no[ult]
    else:
        no[ult] = valor
    depois = json.dumps(d, ensure_ascii=False, indent=2) + "\n"
    json.loads(depois)  # validação
    bak = _backup(p)
    p.write_text(depois, encoding="utf-8")
    return f"OK: {p} alterado (backup: {bak.name}).\n{_diff(antes, depois, p.name)}"


def editar_ini_texto(caminho: str, secao: str, chave: str | None = None, valor: str | None = None,
                     remover: bool = False, comentario: str | None = None) -> str:
    p = _resolver(caminho)
    if err := _checar_escrita(p):
        return err
    if not p.is_file():
        return f"ERRO: arquivo não encontrado: {p}"
    antes = p.read_text(encoding="utf-8")
    try:
        linhas, secoes, limites = _ini_parse(antes)
    except Exception as e:  # noqa: BLE001
        return f"ERRO: o arquivo já está com INI inválido ({e}); nada foi alterado."
    secao = (secao or "").strip()
    if remover and not chave:
        if secao not in secoes or not secao:
            return f"Nada a remover: seção [{secao}] não existe."
        a, b = limites[secao]
        # leva junto os comentários colados logo acima da seção
        while a > 0 and linhas[a - 1].strip().startswith((";", "#")):
            a -= 1
        del linhas[a:b]
    elif remover:
        if secao not in secoes or chave not in secoes[secao]:
            return f"Nada a remover: [{secao}] {chave} não existe."
        del linhas[secoes[secao][chave][0]]
    else:
        if not chave or valor is None:
            return "ERRO: para definir, informe secao, chave e valor (ou remover=true)."
        if "\n" in valor or "\n" in chave:
            return "ERRO: chave e valor não podem ter quebra de linha."
        nova = f"{chave} = {valor}"
        if secao in secoes and chave in secoes[secao]:
            linhas[secoes[secao][chave][0]] = nova
        elif secao in secoes:
            _, b = limites[secao]
            while b > limites[secao][0] + 1 and not linhas[b - 1].strip():
                b -= 1
            ins = ([f"; {c}" for c in comentario.splitlines()] if comentario else []) + [nova]
            linhas[b:b] = ins
        else:
            while linhas and not linhas[-1].strip():
                linhas.pop()
            linhas += [""] + ([f"; {c}" for c in comentario.splitlines()] if comentario else []) + [f"[{secao}]", nova]
    depois = "\n".join(linhas) + "\n"
    try:
        _ini_parse(depois)
    except Exception as e:  # noqa: BLE001
        return f"ERRO: a mudança deixaria o INI inválido ({e}); nada foi alterado."
    bak = _backup(p)
    p.write_text(depois, encoding="utf-8")
    return f"OK: {p} alterado (backup: {bak.name}).\n{_diff(antes, depois, p.name)}"


def desfazer_config_texto(caminho: str) -> str:
    p = _resolver(caminho)
    if err := _checar_escrita(p):
        return err
    baks = sorted(p.parent.glob(p.name + BACKUP_TAG + "*"), key=lambda b: b.stat().st_mtime)
    if not baks:
        return f"Nenhum backup de {p.name} feito por estas ferramentas."
    atual = p.read_text(encoding="utf-8") if p.exists() else ""
    ultimo = baks[-1]
    shutil.copy2(ultimo, p)
    ultimo.unlink()
    return f"OK: {p.name} restaurado de {ultimo.name} ({len(baks) - 1} backup(s) restantes).\n" + _diff(
        atual, p.read_text(encoding="utf-8"), p.name)


# ---------------------------------------------------------------- ambiente LLM

def roteador_status_texto() -> str:
    try:
        raw, _ = _get(f"{ROUTER_URL}/models", "application/json", timeout=5)
    except Exception as e:  # noqa: BLE001
        return f"Roteador em {ROUTER_URL} não respondeu ({e}). Ele pode estar desligado."
    d = json.loads(raw)
    out = [f"Roteador {ROUTER_URL}: {len(d.get('data', []))} preset(s)"]
    for m in d.get("data", []):
        st = m.get("status")
        st = st.get("value") if isinstance(st, dict) else st
        out.append(f"- {m.get('id')}: {st or '?'}")
    return "\n".join(out)


FIT_FLAGS = {  # chave do models.ini -> opção do llama-fit-params
    "model": "-m", "ctx-size": "-c", "parallel": "-np", "cache-type-k": "-ctk", "cache-type-v": "-ctv",
    "n-cpu-moe": "--n-cpu-moe", "override-tensor": "-ot", "ubatch-size": "-ub", "batch-size": "-b",
    "n-gpu-layers": "-ngl", "flash-attn": "-fa", "lora": "--lora",
}


def medir_vram_texto(preset: str, ctx: int | None = None, parallel: int | None = None,
                     models_ini: str | None = None) -> str:
    ini = Path(models_ini).expanduser() if models_ini else MODELS_INI
    try:
        _, secoes, _ = _ini_parse(ini.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return f"ERRO ao ler {ini}: {e}"
    if preset not in secoes:
        return f"Preset [{preset}] não existe em {ini}. Presets: {[s for s in secoes if s and s != '*']}"
    cfg = {k: v for k, (_, v) in secoes.get("*", {}).items()}
    cfg.update({k: v for k, (_, v) in secoes[preset].items()})
    if ctx:
        cfg["ctx-size"] = str(ctx)
    if parallel:
        cfg["parallel"] = str(parallel)
    if "model" not in cfg:
        return f"Preset [{preset}] não tem 'model'."
    if not Path(cfg["model"]).is_file():
        return f"Arquivo do modelo não existe: {cfg['model']}"
    exe = LLAMA_BIN / "llama-fit-params.exe"
    args = [str(exe)]
    for k, flag in FIT_FLAGS.items():
        if k in cfg:
            args += [flag, cfg[k]]
    args += ["-v"]
    env = dict(os.environ, VK_LOADER_LAYERS_DISABLE="VK_LAYER_Twitch_Overlay")
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=env)
    except Exception as e:  # noqa: BLE001
        return f"ERRO ao rodar llama-fit-params: {e}"
    log = r.stdout + r.stderr
    m = re.search(r"Vulkan0[^|]*\|\s*\d+\s*=\s*\d+\s*\+\s*\(\s*(\d+)\s*=\s*(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)\s*\)", log)
    if not m:
        tail = "\n".join(log.strip().splitlines()[-8:])
        return f"Não achei a linha de memória do Vulkan0 na saída. Final da saída:\n{tail}"
    self_, model, context, compute = map(int, m.groups())
    mh = re.search(r"-\s*Host\s*\|\s*(\d+)\s*=\s*(\d+)\s*\+", log)
    host_total = int(mh.group(1)) if mh else 0
    kv = re.findall(r"llama_kv_cache: size =\s*([\d.]+) MiB", log)
    rec = re.search(r"llama_memory_recurrent: size =\s*([\d.]+) MiB", log)
    host = re.search(r"Vulkan_Host compute buffer size =\s*([\d.]+) MiB", log)
    spec = "spec-type" in cfg
    estimado = self_ + (MTP_FOLGA_MIB if spec else SEM_MTP_FOLGA_MIB)
    margem = 500  # erro da calibração
    veredito = ("CABE" if estimado <= VRAM_TETO_MIB - margem else
                "NO LIMITE (dentro do erro de ±0,5 GiB: carregue e confira com vram_agora)" if estimado <= VRAM_TETO_MIB + margem
                else "NÃO CABE")
    cabe = estimado <= VRAM_TETO_MIB + margem
    out = [f"Preset [{preset}] (de {ini.name}): ctx {cfg.get('ctx-size', '?')}, parallel {cfg.get('parallel', '1')}, "
           f"KV {cfg.get('cache-type-k', 'f16')}/{cfg.get('cache-type-v', 'f16')}"
           + (f", n-cpu-moe {cfg['n-cpu-moe']}" if "n-cpu-moe" in cfg else ""),
           f"Projeção do llama-fit-params (Vulkan0): {_n(self_)} MiB = pesos {_n(model)} + contexto {_n(context)} "
           f"+ cálculo {_n(compute)}",
           f"  KV cache: {' + '.join(kv) or '?'} MiB | estado recorrente: {rec.group(1) if rec else '—'} MiB"
           f" | cálculo no host: {host.group(1) if host else '—'} MiB",
           f"  Na RAM do host (experts com n-cpu-moe/override-tensor e buffers): {_n(host_total)} MiB"
           + (" (teto WDDM: manter abaixo de 14.400 MiB)" if host_total > 2000 else ""),
           f"Estimativa real: ~{_n(estimado)} MiB ({estimado / 1024:.1f} GiB), somando "
           f"{'~1,5 GiB do rascunho MTP e da sobra do driver' if spec else 'nada (sem MTP a projeção já bate)'} "
           "(calibrado contra Dedicated + Shared em 24/11/2026; erro de ±0,5 GiB).",
           f"Teto limpo: {_n(VRAM_TETO_MIB)} MiB (14,35 GiB). Veredito: {veredito}"
           + ("" if cabe else f" (passa {_n(estimado - VRAM_TETO_MIB)} MiB; reduza ctx, use KV q4_0 ou n-cpu-moe)"),
           "Depois de carregar, confirme com vram_agora (o que vale é a medida real)."]
    return "\n".join(out)


def _host_do_preset_carregado() -> tuple[str | None, int]:
    """Preset carregado no roteador e quanto dele fica, por desenho, na RAM do host (fit-params, linha Host)."""
    try:
        raw, _ = _get(f"{ROUTER_URL}/models", "application/json", timeout=5)
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None, 0
    for m in d.get("data", []):
        st = m.get("status")
        st = st.get("value") if isinstance(st, dict) else st
        if st == "loaded":
            txt = medir_vram_texto(m["id"])
            mh = re.search(r"Na RAM do host[^:]*: ([\d.]+) MiB", txt)
            return m["id"], int(mh.group(1).replace(".", "")) if mh else 0
    return None, 0


def vram_agora_texto() -> str:
    """VRAM real dos processos llama-server: Dedicated + Shared do contador do Windows."""
    ps = ("$ids = @(Get-Process llama-server -ErrorAction SilentlyContinue | ForEach-Object { $_.Id }); "
          "if ($ids.Count -eq 0) { 'NENHUM'; exit }; "
          "Get-Counter '\\GPU Process Memory(*)\\Dedicated Usage','\\GPU Process Memory(*)\\Shared Usage' | "
          "Select-Object -ExpandProperty CounterSamples | ForEach-Object { "
          "$p = [int]($_.InstanceName.Split('_')[1]); if ($ids -contains $p) { "
          "$_.Path.Split('\\')[-1] + ';' + $p + ';' + [math]::Round($_.CookedValue/1MB) } }")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=60)
    if "NENHUM" in r.stdout:
        return "Nenhum llama-server rodando: nada carregado na GPU."
    por_pid: dict[str, dict[str, int]] = {}
    for ln in r.stdout.splitlines():
        partes = ln.strip().split(";")
        if len(partes) == 3 and partes[2].isdigit():
            tipo = "ded" if "dedicated" in partes[0].lower() else "sh"
            por_pid.setdefault(partes[1], {})[tipo] = por_pid.get(partes[1], {}).get(tipo, 0) + int(partes[2])
    if not por_pid:
        return f"Não consegui ler os contadores de GPU. Saída: {(r.stdout + r.stderr)[:300]}"
    preset, host = _host_do_preset_carregado()
    out = []
    for pid, v in por_pid.items():
        ded, sh = v.get("ded", 0), v.get("sh", 0)
        if ded < 300 and sh < 300:
            continue  # o processo do roteador em si, sem modelo
        # os experts na CPU (Vulkan_Host) contam como Shared por desenho; somam-se ~250 MiB de buffers de apoio
        base = host + 250 if host > SHARED_BASE_MIB else SHARED_BASE_MIB
        spill = max(0, sh - base)
        ok = ded <= VRAM_TETO_MIB and spill < 300 and sh <= 14400
        out.append(f"llama-server PID {pid}{f' ({preset})' if preset else ''}: dedicada {_n(ded)} MiB ({ded / 1024:.2f} GiB), "
                   f"compartilhada {_n(sh)} MiB -> transbordo estimado {_n(spill)} MiB (descontados ~{_n(base)} MiB "
                   f"{'que o preset põe na RAM de propósito' if host > SHARED_BASE_MIB else 'de base'}). "
                   + ("OK" if ok else "ACIMA DO TETO: risco de queda para poucos t/s; reduza ctx/KV/slots ou ajuste n-cpu-moe"))
    return "\n".join(out) or "Só o processo do roteador está rodando: nenhum modelo carregado."


# ---------------------------------------------------------------- servidor

def _server():
    # Field fica no topo do módulo: com 'from __future__ import annotations' o SDK avalia as anotações
    # nos globals do módulo, e um import local derruba o servidor na partida (NameError).
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("casa", instructions=(
        "Ferramentas que digerem antes de entregar. Para logs grandes use resumir_log (conta o arquivo inteiro) em vez "
        "de head/grep. Para releases do GitHub use releases em vez de webfetch na API. Para páginas use ler_pagina "
        "(texto limpo e cortado). Para mudar configuração use editar_json/editar_ini (backup e diff automáticos) e "
        "confira com ler_config; se errar, desfazer_config. Antes de mudar contexto ou slots de um modelo, use medir_vram."))

    def _safe(fn, *a, **kw) -> str:
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            return f"ERRO: {type(e).__name__}: {e}"

    @mcp.tool()
    def resumir_log(
        caminho: Annotated[str, Field(description="Caminho absoluto do arquivo de log.")],
        padroes: Annotated[list[str], Field(description=(
            "Lista de 'rotulo=regex'. Grupo nomeado (?P<v>...) com um número ativa máximo, soma e piores casos. "
            "Ex.: ['erros=<Error>', 'espera_ms=waited (?P<v>[\\d.]+) ms', 'pausa=max (?P<v>\\d+), [1-9]\\d* over']"))],
        exemplos: Annotated[int, Field(description="Exemplos ou piores casos por padrão.")] = 3,
    ) -> str:
        """Conta padrões regex no arquivo INTEIRO e devolve, por padrão, a contagem, os piores casos (com v) ou exemplos, sempre com número de linha. Use em logs grandes antes de afirmar qualquer coisa sobre eles."""
        return _safe(resumir_log_texto, caminho, padroes, max(1, min(exemplos, 10)))

    @mcp.tool()
    def releases(
        repo: Annotated[str, Field(description="Repositório do GitHub no formato dono/nome.")],
        desde: Annotated[str | None, Field(description="Tag instalada; lista só as releases publicadas depois dela.")] = None,
        filtro: Annotated[str | None, Field(description="Palavras separadas por vírgula para filtrar o changelog.")] = None,
    ) -> str:
        """Releases de um repositório do GitHub: tag, data, URL, arquivos e itens do changelog por seção (filtráveis). Sem 'desde', as 10 mais recentes. Só leitura."""
        return _safe(releases_texto, repo, desde, filtro)

    @mcp.tool()
    def ler_pagina(
        url: Annotated[str, Field(description="URL http(s) da página.")],
        max_chars: Annotated[int, Field(description="Máximo de caracteres do trecho (até 20000).")] = 6000,
        inicio: Annotated[int, Field(description="Posição inicial no texto limpo, para paginar.")] = 0,
        procurar: Annotated[str | None, Field(description="Texto a procurar; o trecho começa perto dele.")] = None,
    ) -> str:
        """Abre uma página e devolve texto limpo (sem script, estilo, menus), com título, datas encontradas e um trecho cortado. Use no lugar do webfetch para não encher o contexto; pagine com inicio ou procurar."""
        return _safe(ler_pagina_texto, url, max(500, min(max_chars, 20000)), max(0, inicio), procurar)

    @mcp.tool()
    def ler_config(
        caminho: Annotated[str, Field(description="Arquivo .json/.jsonc ou .ini (ex.: models.ini, opencode.json).")],
        chave: Annotated[str | None, Field(description=(
            "JSON: caminho a/b/c da subárvore. INI: nome da seção. Vazio: JSON inteiro (cortado) ou lista de seções."))] = None,
    ) -> str:
        """Lê só a parte que interessa de um JSON (subárvore por caminho a/b/c) ou INI (uma seção, com comentários), sem despejar o arquivo inteiro."""
        return _safe(ler_config_texto, caminho, chave)

    @mcp.tool()
    def editar_json(
        caminho: Annotated[str, Field(description="Arquivo JSON dentro das raízes de escrita.")],
        chave: Annotated[str, Field(description="Caminho a/b/c da chave (objetos intermediários são criados).")],
        valor_json: Annotated[str | None, Field(description="Valor em JSON: 131072, \"medium\", true, {\"a\": 1}.")] = None,
        remover: Annotated[bool, Field(description="true remove a chave.")] = False,
    ) -> str:
        """Define ou remove um valor num JSON. Faz backup antes, valida depois e devolve o diff. Recusa arquivos fora das raízes de escrita."""
        return _safe(editar_json_texto, caminho, chave, valor_json, remover)

    @mcp.tool()
    def editar_ini(
        caminho: Annotated[str, Field(description="Arquivo INI dentro das raízes de escrita (ex.: cópia do models.ini).")],
        secao: Annotated[str, Field(description="Nome da seção, sem colchetes (é criada se não existir).")],
        chave: Annotated[str | None, Field(description="Chave a definir ou remover. Vazia com remover=true remove a seção.")] = None,
        valor: Annotated[str | None, Field(description="Valor da chave, como texto.")] = None,
        remover: Annotated[bool, Field(description="true remove a chave (ou a seção, sem chave).")] = False,
        comentario: Annotated[str | None, Field(description="Comentário ('; ...') posto antes de uma chave ou seção nova.")] = None,
    ) -> str:
        """Define ou remove uma chave num INI (ou remove uma seção) preservando os comentários. Faz backup, valida e devolve o diff. Recusa arquivos fora das raízes de escrita."""
        return _safe(editar_ini_texto, caminho, secao, chave, valor, remover, comentario)

    @mcp.tool()
    def desfazer_config(
        caminho: Annotated[str, Field(description="Arquivo alterado por editar_json/editar_ini.")],
    ) -> str:
        """Restaura o arquivo a partir do backup mais recente feito por editar_json/editar_ini e mostra o diff."""
        return _safe(desfazer_config_texto, caminho)

    @mcp.tool()
    def roteador_status() -> str:
        """Lista os presets do llama-server (roteador) e quais estão carregados."""
        return _safe(roteador_status_texto)

    @mcp.tool()
    def medir_vram(
        preset: Annotated[str, Field(description="Nome do preset (seção) no models.ini.")],
        ctx: Annotated[int | None, Field(description="Contexto a testar no lugar do ctx-size do preset.")] = None,
        parallel: Annotated[int | None, Field(description="Slots a testar no lugar do parallel do preset.")] = None,
        models_ini: Annotated[str | None, Field(description="Outro models.ini (ex.: uma cópia editada).")] = None,
    ) -> str:
        """Projeta a VRAM de um preset do models.ini com o llama-fit-params (1 s, sem carregar pesos) e diz se cabe no teto de 14,35 GiB. Use antes de mudar contexto, slots, KV ou n-cpu-moe."""
        return _safe(medir_vram_texto, preset, ctx, parallel, models_ini)

    @mcp.tool()
    def vram_agora() -> str:
        """VRAM real do modelo carregado agora (contadores do Windows: dedicada + compartilhada) e o transbordo para a RAM. É a medida que vale; medir_vram é só projeção."""
        return _safe(vram_agora_texto)

    return mcp


if __name__ == "__main__":
    if "--teste" in sys.argv:
        sys.stdout.reconfigure(encoding="utf-8")
        log = r"C:\Users\plepl\Downloads\07-Games-e-Emuladores\Emulacao\Lichii-build341-win64-pgo\user\log\eden_log.txt"
        print(resumir_log_texto(log, ["erros=<Error>", r"compute_ms=Compute dispatch waited (?P<v>[\d.]+) ms",
                                      r"draws_ms=(?P<v>[\d.]+) ms of draws held"]))
        print("\n" + "=" * 60 + "\n" + releases_texto("zortos293/Lichii", "build-341", "shader,ocarina"))
        print("\n" + "=" * 60 + "\n" + ler_config_texto(str(MODELS_INI), "inkling2-mini-unbound-v31"))
        print("\n" + "=" * 60 + "\n" + medir_vram_texto("inkling2-mini-unbound-v31"))
    else:
        _server().run(transport="stdio")
