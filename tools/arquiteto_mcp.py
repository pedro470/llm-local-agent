"""MCP do executor: deixa o modelo local perguntar ao arquiteto no meio da tarefa, sem encerrar a sessão.

Quem sobe este servidor é o OpenCode do executor, e só na delegação em modo conversa: o `delegar.py`
injeta a configuração pela variável OPENCODE_CONFIG_CONTENT, sem tocar no opencode.json global.

A ferramenta `perguntar` grava a pergunta num arquivo e bloqueia até a resposta aparecer. Enquanto ela
espera, o passo do executor fica parado com o KV cache intacto no llama-server, e a resposta volta como
resultado da ferramenta, dentro do mesmo passo. Do outro lado, o arquiteto lê a pergunta pelo `status` do
MCP de delegação ou pelo `delegar.py --esperar`, e responde com `responder` / `delegar.py --responder`.

Protocolo (pasta DELEGAR_CONVERSA_DIR):
  pergunta-<n>.json   {n, pergunta, opcoes, recomendacao, quando}
  resposta-<n>.json   {n, resposta, quando}   (escrito pelo arquiteto)
  pendente            existe enquanto a pergunta <n> espera; o vigia de trava do delegar.py o respeita
  fim                 escrito pelo delegar.py quando a execução termina

Variáveis: DELEGAR_CONVERSA_DIR (obrigatória), DELEGAR_MAX_PERGUNTAS (padrão 3) e DELEGAR_ESPERA_S
(padrão 600: o testado no spike, abaixo dos 900 s do sleep-idle do roteador, que descarregaria o modelo e o cache).
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated

from pydantic import Field

from mcp.server.mcpserver import MCPServer

CONV = Path(os.environ["DELEGAR_CONVERSA_DIR"])
MAX_PERGUNTAS = int(os.environ.get("DELEGAR_MAX_PERGUNTAS", "3"))
ESPERA_S = int(os.environ.get("DELEGAR_ESPERA_S", "600"))

mcp = MCPServer("arquiteto", instructions=(
    "Canal com o arquiteto que escreveu a sua especificação. Use `perguntar` quando uma dúvida mudaria o "
    "resultado e a especificação, o código e os testes não a resolvem."))


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


@mcp.tool()
def perguntar(
    pergunta: Annotated[str, Field(description=(
        "A dúvida em uma ou duas frases, com o que você já viu que a causa (ex.: 'a especificação pede "
        "grupo >= 4, mas o teste X tem um grupo de 3 notas')."))],
    opcoes: Annotated[list[str], Field(description="As saídas que você considera, no máximo 3.")] = [],
    recomendacao: Annotated[str, Field(description="Qual opção você escolheria e por quê, em uma frase.")] = "",
) -> str:
    """Pergunta ao arquiteto e espera a resposta (pode levar alguns minutos). A tarefa continua depois,
    no mesmo ponto. Vale para dúvida de interpretação: especificação ambígua, especificação que contradiz
    um teste ou o código existente, decisão de contrato. Não vale para o que você descobre lendo o código."""
    CONV.mkdir(parents=True, exist_ok=True)
    feitas = len(list(CONV.glob("pergunta-*.json")))
    if feitas >= MAX_PERGUNTAS:
        return (f"Limite de {MAX_PERGUNTAS} perguntas atingido. Não adivinhe: termine agora com STATUS: "
                "BLOQUEADO e ponha esta dúvida em NOTAS.")
    n = feitas + 1
    _write_json(CONV / f"pergunta-{n}.json", {
        "n": n, "pergunta": pergunta, "opcoes": opcoes[:3], "recomendacao": recomendacao,
        "quando": datetime.now().isoformat(timespec="seconds")})
    (CONV / "pendente").write_text(str(n), encoding="utf-8")
    resposta_path = CONV / f"resposta-{n}.json"
    limite = time.monotonic() + ESPERA_S
    try:
        while time.monotonic() < limite:
            if resposta_path.exists():
                try:
                    texto = json.loads(resposta_path.read_text(encoding="utf-8"))["resposta"]
                except (json.JSONDecodeError, KeyError):
                    time.sleep(1)  # escrita em andamento
                    continue
                return f"Resposta do arquiteto: {texto}\n\nSiga a tarefa a partir daqui."
            time.sleep(2)
    finally:
        (CONV / "pendente").unlink(missing_ok=True)
    return (f"O arquiteto não respondeu em {ESPERA_S} s. Não adivinhe: termine agora com STATUS: BLOQUEADO "
            "e ponha a pergunta em NOTAS.")


if __name__ == "__main__":
    mcp.run()
