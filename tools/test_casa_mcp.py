"""Testes das ferramentas de escrita do MCP casa (sem modelo, sem rede): casos positivos e negativos.

Uso: .venv/Scripts/python tools/test_casa_mcp.py
"""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
SANDBOX = Path(tempfile.mkdtemp(prefix="casa-teste-"))
os.environ["CASA_WRITE_ROOTS"] = str(SANDBOX)
sys.path.insert(0, str(Path(__file__).parent))
import casa_mcp as c  # noqa: E402

falhas = 0


def confere(nome: str, cond: bool, saida: str = "") -> None:
    global falhas
    print(("ok   " if cond else "FALHA ") + nome)
    if not cond:
        falhas += 1
        print("     " + saida.replace("\n", "\n     ")[:600])


ini = SANDBOX / "models.ini"
ini.write_text("version = 1\n\n[*]\nparallel = 1\n\n; comentário do qwen\n[qwen]\nmodel = a.gguf\nctx-size = 65536\n\n"
               "; comentário do gemma\n[gemma]\nmodel = b.gguf\n", encoding="utf-8")
js = SANDBOX / "opencode.json"
js.write_text(json.dumps({"providers": {"llama-local": {"models": {"qwen": {"limit": {"context": 65536}}}}}}),
              encoding="utf-8")

# INI: alterar valor existente, criar chave, criar seção, remover chave, remover seção
s = c.editar_ini_texto(str(ini), "qwen", "ctx-size", "131072")
confere("ini altera valor", s.startswith("OK") and "ctx-size = 131072" in ini.read_text(encoding="utf-8"), s)
s = c.editar_ini_texto(str(ini), "qwen", "parallel", "3", comentario="3 slots")
txt = ini.read_text(encoding="utf-8")
confere("ini cria chave na seção certa", "parallel = 3" in txt and txt.index("parallel = 3") < txt.index("[gemma]"), s)
s = c.editar_ini_texto(str(ini), "bonsai", "model", "c.gguf", comentario="novo modelo")
confere("ini cria seção no fim com comentário", "; novo modelo\n[bonsai]\nmodel = c.gguf" in ini.read_text(encoding="utf-8"), s)
s = c.editar_ini_texto(str(ini), "qwen", "parallel", remover=True)
confere("ini remove chave", "parallel = 3" not in ini.read_text(encoding="utf-8"), s)
s = c.editar_ini_texto(str(ini), "gemma", remover=True)
txt = ini.read_text(encoding="utf-8")
confere("ini remove seção e o comentário dela", "[gemma]" not in txt and "comentário do gemma" not in txt
        and "comentário do qwen" in txt, s)
s = c.ler_config_texto(str(ini), "qwen")
confere("ler_config INI traz o comentário da seção", "comentário do qwen" in s and "ctx-size = 131072" in s, s)

# INI: negativos
s = c.editar_ini_texto(str(ini), "qwen", "x", "a\nb")
confere("ini recusa quebra de linha", s.startswith("ERRO"), s)
s = c.editar_ini_texto(str(ini), "qwen", "x")
confere("ini recusa definir sem valor", s.startswith("ERRO"), s)
fora = Path(tempfile.gettempdir()) / "casa-fora.ini"
fora.write_text("[a]\nb = 1\n", encoding="utf-8")
s = c.editar_ini_texto(str(fora), "a", "b", "2")
confere("ini recusa fora das raízes", s.startswith("RECUSADO") and "b = 1" in fora.read_text(encoding="utf-8"), s)
s = c.editar_ini_texto(str(SANDBOX / ".." / "casa-fora.ini"), "a", "b", "2")
confere("ini recusa escapar com ..", s.startswith("RECUSADO") or s.startswith("ERRO"), s)

# JSON: definir (cria intermediários), remover, negativos
s = c.editar_json_texto(str(js), "providers/llama-local/models/bonsai/limit/context", "131072")
d = json.loads(js.read_text(encoding="utf-8"))
confere("json cria caminho novo", d["providers"]["llama-local"]["models"]["bonsai"]["limit"]["context"] == 131072, s)
s = c.editar_json_texto(str(js), "providers/llama-local/models/qwen/body/reasoning_effort", '"medium"')
d = json.loads(js.read_text(encoding="utf-8"))
confere("json define texto", d["providers"]["llama-local"]["models"]["qwen"]["body"]["reasoning_effort"] == "medium", s)
s = c.editar_json_texto(str(js), "providers/llama-local/models/qwen/body/reasoning_effort", "medium")
confere("json recusa texto sem aspas", s.startswith("ERRO") and "Texto precisa de aspas" in s, s)
s = c.editar_json_texto(str(js), "providers/llama-local/models/bonsai", remover=True)
d = json.loads(js.read_text(encoding="utf-8"))
confere("json remove chave", "bonsai" not in d["providers"]["llama-local"]["models"], s)
s = c.editar_json_texto(str(js), "providers/llama-local/models/nada", remover=True)
confere("json remover inexistente não mexe", s.startswith("Nada a remover"), s)
s = c.ler_config_texto(str(js), "providers/llama-local/models")
confere("ler_config JSON subárvore", "qwen" in s and "Chaves neste nível" in s, s)

# desfazer: volta um passo por vez
antes = js.read_text(encoding="utf-8")
c.editar_json_texto(str(js), "x", "1")
s = c.desfazer_config_texto(str(js))
confere("desfazer restaura o último backup", js.read_text(encoding="utf-8") == antes, s)

# log: regex inválida e arquivo ausente
log = SANDBOX / "a.log"
log.write_text("x waited 10 ms\nx waited 0 ms\n<Error> y\nx waited 250.5 ms\n", encoding="utf-8")
s = c.resumir_log_texto(str(log), [r"espera=waited (?P<v>[\d.]+) ms", "erro=<Error>"])
confere("log conta e acha o pior", "3 ocorrência" in s and "L4 (v=250.5)" in s and "2 com v > 0" in s, s)
s = c.resumir_log_texto(str(log), ["ruim=(("])
confere("log recusa regex inválida", s.startswith("ERRO"), s)
s = c.resumir_log_texto(str(SANDBOX / "nao.log"), ["a=b"])
confere("log com arquivo ausente", s.startswith("ERRO"), s)

shutil.rmtree(SANDBOX, ignore_errors=True)
fora.unlink(missing_ok=True)
print(f"\n{'TODOS OK' if not falhas else f'{falhas} FALHA(S)'}")
sys.exit(1 if falhas else 0)
