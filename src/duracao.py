"""
Duração: converte entre texto compacto ("2d3h", "1h30m15s", "45m") e segundos.

Contrato (especificação da tarefa; unidades d, h, m, s):
- parse_duracao: texto -> segundos. Cada unidade no máximo uma vez, em ordem
  d antes de h antes de m antes de s. Espaços em qualquer lugar são ignorados.
  Número puro sem unidade = segundos. ValueError: vazio, unidade desconhecida,
  unidade sem número, unidade repetida, ou fora de ordem.
- formata_duracao: segundos -> texto (inverso). Omite unidades zeradas; 0 vira "0s".

Só biblioteca padrão.
"""

import re

# Um termo é um número seguido de, no máximo, uma unidade (d/h/m/s).
_TERMO = re.compile(r"\d+[dhms]?")
# Peso em segundos de cada unidade; o número puro (sem unidade) ocupa o lugar de "s".
_SEGUNDOS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
# Ordem canônica: d < h < m < s.
_ORDEM = {"d": 0, "h": 1, "m": 2, "s": 3}


def parse_duracao(s: str) -> int:
    """Converte um texto de duração em segundos.

    Aceita "2d3h", "1h30m15s", "45m" e "90" (número puro = segundos).
    Espaços em qualquer lugar são ignorados. Levanta ValueError para entrada
    vazia, unidade desconhecida, unidade sem número, unidade repetida ou
    unidades fora de ordem.
    """
    texto = re.sub(r"\s+", "", s)
    if not texto:
        raise ValueError("duração vazia")

    termos = _TERMO.findall(texto)
    # Se a reconstrução não bate com o texto, sobrou caractere inválido
    # (unidade desconhecida) ou uma unidade sem número.
    if "".join(termos) != texto:
        raise ValueError(f"duração inválida: {s!r}")

    total = 0
    ultimo_ordem = -1
    usadas = set()
    for termo in termos:
        unidade = termo[-1] if termo[-1] in _ORDEM else "s"
        numero = int(termo.rstrip("dhms"))
        ordem = _ORDEM[unidade]
        if ordem < ultimo_ordem:
            raise ValueError(f"unidades fora de ordem: {s!r}")
        if unidade in usadas:
            raise ValueError(f"unidade repetida: {s!r}")
        usadas.add(unidade)
        ultimo_ordem = ordem
        total += numero * _SEGUNDOS[unidade]
    return total


def formata_duracao(n: int) -> str:
    """Converte segundos em texto de duração (inverso de parse_duracao).

    Omite as unidades zeradas; 0 vira "0s". Levanta ValueError para n negativo.
    """
    if n < 0:
        raise ValueError("duração negativa")
    if n == 0:
        return "0s"
    partes = []
    dias, resto = divmod(n, 86400)
    if dias:
        partes.append(f"{dias}d")
    horas, resto = divmod(resto, 3600)
    if horas:
        partes.append(f"{horas}h")
    minutos, segundos = divmod(resto, 60)
    if minutos:
        partes.append(f"{minutos}m")
    if segundos:
        partes.append(f"{segundos}s")
    return "".join(partes)
