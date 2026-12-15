# Situação atual (14/12/2026)

Retrato do que está rodando hoje. O histórico das decisões está nos logs de cada teste (`logs/`) e no git
(o `AGENTS.md` antigo, com todas as fases, está no commit `2ef5444`).

## Máquina

RX 9070 XT (RDNA 4, `gfx1201`, 16 GiB), Ryzen 5 5500X3D, 32 GiB de RAM, Windows 11 Home. Tudo nativo no Windows
(sem WSL nem Docker desde a Fase 7). A VRAM só comporta um servidor de modelo por vez.

## Os três modelos

| Modelo | Servidor | Porta | Arquivo | Uso |
|---|---|---|---|---|
| Qwen 4 35B-A3B **oficial** (sem abliteração), IQ4R-V4 com MTP | Radiance (Brilliance 0.4.0) | 8000 | `C:\Users\plepl\llm\radiance\models\qwen4-35b-a3b-iq4r-v4.rad` (39,8 GiB, do `davetha/Qwen4-35B-A3B-Radiance-IQ4R-V4`) | Padrão de tudo |
| Inkling 2 Mini **abliterated** (orcarouter), IQ4R-V4 com DFlash2 | segundo Radiance (Brilliance 0.4.0) | 8001 | `C:\Users\plepl\llm\radiance\models\inkling-2-mini-abliterated-iq4r-v4.rad` (14,5 GiB, do `stigma604/inkling-2-mini-abliterated-iq4r-v4-radiance`) | Quando o Qwen recusa |
| Gemma 4 26B-A4B it heretic (**abliterated**), Q6_K | router do llama.cpp (Vulkan b13001) | 8080 | `C:\Users\plepl\llm\models\gemma-4-26b-a4b-it-heretic\...q6_k.gguf` (23,2 GB, do `nohurry/gemma-4-26B-A4B-it-heretic-GUFF`) | Escrita criativa (SillyTavern e Mikupad) |

- **Qwen no Radiance** (`radiance\qwen4.yaml`): **256K** desde 07/12 (noite), KV int8, experts divididos (parte na
  VRAM, 9,1 GiB na RAM fixada), teto de **15 GiB** de VRAM (`gpu-memory-mib: 15360`), MTP com 2 rascunhos, sampler
  do card (temp 1.0, top-p 0.95, top-k 20). Descarrega após 15 min ocioso e volta em ~17 s. A placa inteira fica
  em ~15,3 GiB dedicados: sobram ~0,6 GiB para o Windows (jogo ou navegador pesado com o modelo no ar pode
  transbordar). Medido em 07/12 com esta config: 69–76 t/s de geração e 3,3–4,6K t/s de prefill com 1K–10K, e
  ~4.900 t/s com 67–70 t/s em 179K e 246K, agulha ok (`logs/radiance-20261207/bench-radiance-iq4r-256k-15g.log`).
  Qualidade 5/5 e ferramentas ok no 128K (`logs/radiance-20261207/RESULTADO.md`). A config 128K/14 GiB anterior
  está em `radiance\qwen4.yaml.bak-20261207-128k`.
- **Inkling no Radiance** desde 14/12 (`radiance\inkling-abl.yaml`, processo próprio na porta 8001, modelo
  `inkling2-mini-abl`): 128K, KV int8, 2,3 GiB de experts no pool fixado, DFlash2 com 7 rascunhos, esforço `medium`,
  sampler oficial (temp 1.0, top-p 1.0). Carga ~10–13 s, 14,2 GiB dedicados, 95–107 t/s em código e conta, ~50 t/s
  em prosa, 65 t/s com 127K no contexto, prefill ~3.500 t/s, agulha e ferramentas ok
  (`logs/radiance-inkling-abl-20261214/RESULTADO.md`). Sobe e para com `start-radiance-inkling.cmd` /
  `stop-radiance-inkling.cmd`. Não está no mesmo YAML do Qwen: com os dois num grupo `exclusive` nenhum carregava
  ("the fleet has no room for it"; tentativa em `radiance\qwen4.yaml.falhou-20261214-dois-modelos`). O GGUF Unbound
  v3.1 e o preset dele foram apagados em 14/12 a pedido do usuário (preset em `models.ini.bak-20261214-com-inkling`).
- **Gemma no llama.cpp** (preset `gemma4-26b-heretic-q6`, Q6_K desde 09/12): 64K (nativo 262K), KV q8,
  `n-cpu-moe 16`, sampler de escrita criativa do card (temp 1.0, min-p 0.05, top-n-sigma 1.0, adaptive-target 0.7).
  Medido em 09/12: 28 t/s com contexto curto; com 64K no contexto, 457 t/s de prefill, ~27 t/s de geração (amostra
  curta), 13,4 GiB dedicados, transbordo 0, ~11,5 GiB de experts na RAM. Com `n-cpu-moe 17`: 12,7 GiB dedicados.
  Reuso de cache ok (segunda pergunta sobre os mesmos 64K em 1 s). **Sem `--swa-full`**: o KV das 25 camadas de
  janela deslizante iria de 159 MiB para 13.600 MiB em 128K. Raciocínio desligado por padrão; liga com
  `chat_template_kwargs: {enable_thinking: true}`. Não está no `opencode.json` nem nos apelidos do `delegar`.
  O Q4_K_M (preset `gemma4-26b-heretic`, 128K, `n-cpu-moe 11`, 43 t/s curto e 34–35 t/s em 64K) foi apagado em
  09/12 a pedido do usuário, que preferiu qualidade a velocidade. Se o Xet do Hugging Face engasgar num download,
  usar `HF_HUB_DISABLE_XET=1` (4 MB/s contra 92 MiB/s em 09/12).
- **Por que 15 GiB:** com teto de 14 GiB o 256K não sobe. O KV de 256K (3,06 GiB) tira ~620 MiB de experts da
  VRAM; pôr esse resto na RAM fixada estoura o limite de pin do Windows (13,2 GiB) e na RAM comum
  (`weights-disk-tier`) o Radiance exige 6 GiB de RAM livre no pico da carga.
- **Conversão própria do Inkling para o Radiance não vale**: o plugin só aceita os experts no formato IQR (trellis, horas de CPU para
  converter, e a tentativa de 07/12 foi cancelada após 4h40) ou bf16 (~50 GB, não cabe). RTN é recusado.
- **Sem Qwen no llama.cpp e sem Qwen abliterated**: o GGUF, o LoRA de abliteração e o `.rad` abliterated foram
  apagados em 07/12 (presets antigos em `models.ini.bak-20261207`). Se surgir um container abliterated pronto
  para o Radiance, baixar e testar.

## Roteador troca (porta 8090)

`tools/troca.py` é o único endereço que o OpenCode usa. Ele lê o `model` de cada pedido: `qwen4-35b` vai ao
Radiance da porta 8000, `inkling2-mini-abl` ao Radiance da 8001, o resto (Gemma) ao router do llama.cpp. Antes de
ligar um servidor, desliga qualquer outro e espera os pedidos em andamento terminarem. Os dois Radiance são o mesmo
`radiance.exe`: o troca reconhece cada um pelo arquivo de PID (`radiance\radiance.pid`, `radiance\inkling-abl.pid`).
Trocas medidas em 14/12 (pedido curto, do pedido à resposta): Inkling do zero 12,6 s; Inkling → Qwen 22 s;
Qwen → Inkling 18 s; Inkling → Gemma 49 s; Gemma → Inkling 16 s.

- Estado: `curl http://127.0.0.1:8090/troca` (`ativo`: `radiance`, `inkling`, `llama` ou `null`). Log em `C:\Users\plepl\llm\troca.log`.
- Os scripts de partida também se recusam a subir com o outro no ar (`start-radiance.cmd` checa `llama-server.exe`,
  `start-opencode-router.cmd` checa `radiance.exe`).

## Harnesses de escrita criativa (desde 09/12)

Os dois falam só com o troca, pedindo `gemma4-26b-heretic-q6`.

- **SillyTavern 1.19.1** em `C:\Users\plepl\llm\sillytavern`, porta **8100** (a 8000 padrão é a do Radiance). Sobe
  com `start-sillytavern.cmd`. Conexão: Chat Completion > Custom, `http://127.0.0.1:8090/v1`. Dados em
  `sillytavern\data\default-user`.
- **Mikupad** (release592, um HTML em `C:\Users\plepl\llm\mikupad\mikupad.html`), servido pelo próprio troca em
  `http://127.0.0.1:8090/mikupad`. No painel: Server `http://127.0.0.1:8090`, API `OpenAI Compatible`, Model
  `gemma4-26b-heretic-q6`. Ele manda texto cru (`/v1/completions`): o documento precisa começar com o template do
  Gemma 4 (`mikupad\modelo-gemma4.txt`), senão a saída degenera. A contagem de tokens dele dá 404 (sem efeito).
- **troca**: CORS só para origens locais (`127.0.0.1`/`localhost`); GET desconhecido (ex.: `/props`) e POST sem
  `model` vão ao servidor já no ar, sem provocar troca.

## Scripts e inicialização (`C:\Users\plepl\llm\`)

- `start-troca.cmd`: sobe o troca (pythonw, sem janela). Atalho `Troca.lnk` na pasta Inicializar.
- `start-radiance.cmd` / `stop-radiance.cmd`: Radiance com `radiance\qwen4.yaml`. Atalho `Radiance-Server.lnk` na
  pasta Inicializar (o Qwen já fica no ar no boot). Parar sempre pelo `stop-radiance.cmd` (Ctrl-Break), nunca
  `taskkill /F` com a GPU em uso.
- `start-opencode-router.cmd` / `stop-opencode-router.cmd`: router do llama.cpp (o troca chama sozinho).

## OpenCode e delegação

- `C:\Users\plepl\.config\opencode\opencode.json`: modelo padrão `radiance/qwen4-35b`; o provider `radiance` aponta
  para o troca (`http://127.0.0.1:8090/v1`) e tem os modelos `qwen4-35b` e `inkling2-mini-abl` (o provider
  `llama-local` saiu em 14/12 junto com o Inkling do llama.cpp; backup `opencode.json.bak-20261214`). Agentes `consulta`, `delegado` e
  `delegado-conversa` usam `radiance/qwen4-35b`.
- `tools/delegar.py` (CLI e MCP `tools/delegar_mcp.py`, skill `delegar`): padrão `radiance/qwen4-35b`; apelidos
  `qwen`/`radiance` e `abl`/`inkling` (desde 14/12 `radiance/inkling2-mini-abl`). Com o troca no ar, a checagem de servidor passa para qualquer modelo.
  Testes: `.venv\Scripts\python -m unittest tools.test_delegar_core tools.test_delegar_conversa` (48 OK em 14/12).

## O agente do projeto (`agent/`)

Só roda à mão (nada no boot nem no OpenCode o chama). Desde 14/12 o `OFFICIAL_MODEL` de `agent/llama_server.py` é
o **Inkling no Radiance** (`inkling2-mini-abl`): para os modelos de `TROCA_MODELS` (Inkling e Qwen) o agente não sobe
servidor, fala com o troca (porta 8090) mandando o `model`, e o troca liga o Radiance certo. Com um GGUF escolhido
no menu (hoje só o Gemma), ele ainda sobe o próprio `llama-server` na 8080, como antes; nesse caso pare o troca e
os servidores dele primeiro. `test_connection.py` ok em 14/12: Inkling pronto em 9,4 s, 14,1 GiB dedicados.
A rotina `diagnostico-agente` reconhece o Radiance e o llama-server (uma só lista de processos).

- `evals/prompt_traps.py` em 14/12, depois do ajuste da regra 6 do prompt (conferir o caminho antes; uma recusa da
  cerca encerra o pedido): Inkling 27/27 e Qwen 27/27. Antes do ajuste o Inkling fazia 24/27.

## Pendências

- Inkling no Radiance: falta uma tarefa real pelo `delegar` (só houve testes curtos e uma chamada pelo OpenCode).

- Gemma: falta medir acima de 64K de contexto e o custo em RAM dos checkpoints numa sessão longa.
- Nada commitado desde `2ef5444`: as mudanças de 07/12 (Radiance, troca, delegar, docs) esperam o pedido de commit.
