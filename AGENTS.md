# LLM Local — instruções para o agente

Agente LLM local, offline, que organiza arquivos, roda rotinas de limpeza e segue checklists de troubleshooting,
mais as ferramentas que ligam modelos locais ao OpenCode e ao Claude Code (delegação, MCP "casa", roteador troca).

**O que está rodando hoje (modelos, servidores, portas, scripts): leia `STATUS.md` antes de mexer em modelo,
servidor ou VRAM.** Arquitetura e como rodar: `README.md`. Fases e roteiro: `TODO.md`. Evidência de cada decisão:
`logs/<tema>-<data>/RESULTADO.md`.

## Quem é o usuário e como trabalhar

- Quase engenheiro mecânico (UFPE): álgebra linear, cálculo, controle e física são terreno firme; não simplifique
  a matemática. 3+ anos de SAP e 1+ de integrações (APIs, middleware). Pontos cegos: arquitetura de computadores
  (CPU-RAM-GPU, PCIe, DMA), drivers, virtualização, administração de SO. Use engenharia e sistemas corporativos
  como ponte para explicar hardware e SO.
- Pair programming ativo: você escreve o código e roda os comandos; explique o que fez, por que e o que acontece
  por baixo. Sem perguntas socráticas. O usuário é arquiteto e revisor: define requisitos e valida. Um passo por vez.
- Português claro e direto, informação principal primeiro.
- Trocar de modelo, baixar modelo ou apagar arquivo grande é decisão do usuário. Antes de baixar, informe o espaço
  em disco.

## Mapa do código

- `agent/`: o agente (`main.py` cliente MCP e laço de conversa; `mcp_server.py` as 8 ferramentas; `guard.py` a
  cerca de raízes e programas; `routines.py` rotinas YAML de `routines/`; `system_prompt.py`; `llama_server.py`).
- `tools/`: `delegar.py` + `delegar_mcp.py` (delegação ao modelo local pelo OpenCode), `casa_mcp.py` (MCP genérico),
  `troca.py` (roteador que alterna os servidores de modelo), testes `test_*.py`.
- `evals/prompt_traps.py`: bateria de casos-armadilha do prompt contra o modelo real.
- `teste_sandbox/`: única raiz de escrita padrão do agente (fora do git). `logs/`: resultados de testes e benches.

## Comandos

- Python: sempre `.venv\Scripts\python` (Git Bash: `.venv/Scripts/python`), da raiz. Ambiente recriado com
  `py -3.12 -m venv .venv` + `requirements.txt`. Sem pytest: `python -m unittest tools.test_delegar_core`.
- Saída redirecionada no Windows é cp1252: scripts fazem `sys.stdout.reconfigure(encoding="utf-8")`.

## Regras

- **Uma coisa na GPU por vez.** Radiance, router do llama.cpp, `agent/main.py` e `prompt_traps.py` disputam a
  mesma VRAM. Pare o que está no ar antes de subir outro. Radiance para com `stop-radiance.cmd` (Ctrl-Break), nunca
  `taskkill /F` com a GPU em uso.
- **VRAM é dedicada + compartilhada**: olhar só a dedicada esconde transbordo para a RAM (geração cai a ~1 t/s).
  Use `vram_agora` do MCP casa. O Radiance de produção (256K) ocupa ~15,3 GiB dedicados; acima disso, transbordo.
- **Vulkan** precisa de `VK_LOADER_LAYERS_DISABLE=VK_LAYER_Twitch_Overlay` (sem isso, ErrorDeviceLost).
- **Segurança do agente**: a proteção real é a cerca (`guard.py`) e a confirmação humana (elicitation, fail-closed),
  não o prompt. Ferramenta nova que escreve ou executa passa pelo `guard.py`.
- **Prompt**: mudou `agent/system_prompt.py` ou uma rotina? Rode `evals/prompt_traps.py` antes de commitar. Não
  cite no prompt exemplos que o modelo não deva copiar.
- **Benchmarks de modelos com raciocínio**: não corte `max_tokens` abaixo do teto de produção (thinking e resposta
  dividem o orçamento). `finish_reason == "length"` com `content` vazio é suspeita do script antes do modelo.
  Audite o raciocínio e rode o código gerado de verdade, não só regex.
- **Git**: commit e push só quando o usuário pedir. Remoto: GitHub pessoal `pedro470/llm-local-agent` (autor
  configurado só neste repositório), nunca a conta da empresa. Push:
  `git -c credential.helper= -c "credential.helper=!gh auth git-credential" push`.
