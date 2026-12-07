# Situação atual (07/12/2026)

Retrato do que está rodando hoje. O histórico das decisões está nos logs de cada teste (`logs/`) e no git
(o `AGENTS.md` antigo, com todas as fases, está no commit `2ef5444`).

## Máquina

RX 9070 XT (RDNA 4, `gfx1201`, 16 GiB), Ryzen 5 5500X3D, 32 GiB de RAM, Windows 11 Home. Tudo nativo no Windows
(sem WSL nem Docker desde a Fase 7). A VRAM só comporta um servidor de modelo por vez.

## Os dois modelos

| Modelo | Servidor | Porta | Arquivo | Uso |
|---|---|---|---|---|
| Qwen 4 35B-A3B **oficial** (sem abliteração), IQ4R-V4 com MTP | Radiance (Brilliance 0.4.0) | 8000 | `C:\Users\plepl\llm\radiance\models\qwen4-35b-a3b-iq4r-v4.rad` (39,8 GiB, do `davetha/Qwen4-35B-A3B-Radiance-IQ4R-V4`) | Padrão de tudo |
| Inkling 2 Mini Unbound v3.1 (**abliterated**) | router do llama.cpp (Vulkan b13001) | 8080 | `C:\Users\plepl\llm\models\inkling2-mini-unbound-v3.1\...Q4_K_M.gguf` | Quando o Qwen recusa |

- **Qwen no Radiance** (`radiance\qwen4.yaml`): 128K, KV int8, experts divididos (parte na VRAM, 9 GiB na RAM
  fixada), teto de **14 GiB** de VRAM (`gpu-memory-mib: 14336`), MTP com 2 rascunhos, sampler do card (temp 1.0,
  top-p 0.95, top-k 20). Descarrega após 15 min ocioso e volta em ~17 s. Medido em 07/12: ~80 t/s de geração e
  5–7K t/s de prefill em prompts de 10K+, qualidade 5/5 (`logs/radiance-20261207/RESULTADO.md`). Pelo troca, já
  com o teto de 14 GiB: 67–68 t/s com prompt curto, primeiro token em 0,1–0,9 s, chamada de ferramenta ok; a
  placa inteira fica em ~14,6 GiB dedicados.
- **Inkling no llama.cpp** (`C:\Users\plepl\llm\models.ini`, único preset): 128K, KV q8, experts de 10 camadas na
  CPU, esforço `medium`, sampler oficial (temp 1.0, top-p 1.0, top-k 0). ~27 t/s de geração, ~670 t/s de prefill.
  Mais lento e mais demorado para fechar tarefas (A/B de 01/12: 16–21 min).
- **O Inkling não roda no Radiance**: o plugin só aceita os experts no formato IQR (trellis, horas de CPU para
  converter, e a tentativa de 07/12 foi cancelada após 4h40) ou bf16 (~50 GB, não cabe). RTN é recusado.
- **Sem Qwen no llama.cpp e sem Qwen abliterated**: o GGUF, o LoRA de abliteração e o `.rad` abliterated foram
  apagados em 07/12 (presets antigos em `models.ini.bak-20261207`). Se surgir um container abliterated pronto
  para o Radiance, baixar e testar.

## Roteador troca (porta 8090)

`tools/troca.py` é o único endereço que o OpenCode usa. Ele lê o `model` de cada pedido: `qwen4-35b` vai ao
Radiance, o resto ao router do llama.cpp. Antes de ligar um servidor, desliga o outro e espera os pedidos em
andamento terminarem. Troca medida em 07/12: Qwen → Inkling em 28 s e Inkling → Qwen em 27 s.

- Estado: `curl http://127.0.0.1:8090/troca` (`ativo`: `radiance`, `llama` ou `null`). Log em `C:\Users\plepl\llm\troca.log`.
- Os scripts de partida também se recusam a subir com o outro no ar (`start-radiance.cmd` checa `llama-server.exe`,
  `start-opencode-router.cmd` checa `radiance.exe`).

## Scripts e inicialização (`C:\Users\plepl\llm\`)

- `start-troca.cmd`: sobe o troca (pythonw, sem janela). Atalho `Troca.lnk` na pasta Inicializar.
- `start-radiance.cmd` / `stop-radiance.cmd`: Radiance com `radiance\qwen4.yaml`. Atalho `Radiance-Server.lnk` na
  pasta Inicializar (o Qwen já fica no ar no boot). Parar sempre pelo `stop-radiance.cmd` (Ctrl-Break), nunca
  `taskkill /F` com a GPU em uso.
- `start-opencode-router.cmd` / `stop-opencode-router.cmd`: router do llama.cpp (o troca chama sozinho).

## OpenCode e delegação

- `C:\Users\plepl\.config\opencode\opencode.json`: modelo padrão `radiance/qwen4-35b`; os providers `radiance` e
  `llama-local` apontam para o troca (`http://127.0.0.1:8090/v1`). Agentes `consulta`, `delegado` e
  `delegado-conversa` usam `radiance/qwen4-35b`.
- `tools/delegar.py` (CLI e MCP `tools/delegar_mcp.py`, skill `delegar`): padrão `radiance/qwen4-35b`; apelidos
  `qwen`/`radiance` e `abl`/`inkling`. Com o troca no ar, a checagem de servidor passa para qualquer modelo.
  Testes: `.venv\Scripts\python -m unittest tools.test_delegar_core tools.test_delegar_conversa` (48 OK em 07/12).

## O agente do projeto (`agent/`)

Só roda à mão (nada no boot nem no OpenCode o chama). O `agent/main.py` sobe o próprio `llama-server` na porta
8080 com o modelo de `OFFICIAL_MODEL` em `agent/llama_server.py`: desde 07/12 o **Inkling** (`MODEL_ARGS` com o
mesmo preset do `models.ini`, contexto de 32K). `test_connection.py` ok em 07/12: carrega em 29 s, 11,3 GiB.
Antes de rodar o agente, o `test_connection.py` ou a `evals/prompt_traps.py`, pare o Radiance e o router
(`stop-radiance.cmd`, `stop-opencode-router.cmd`): eles disputam a VRAM e a porta 8080.

## Pendências

- A bateria `evals/prompt_traps.py` ainda não rodou com o Inkling (o 27/27 de 04/12 foi com o Qwen 4).
- Nada commitado desde `2ef5444`: as mudanças de 07/12 (Radiance, troca, delegar, docs) esperam o pedido de commit.
