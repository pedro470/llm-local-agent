# Instruções para o Agente — Projeto LLM Local

## Contexto do Projeto

Este projeto é a construção de um **agente LLM local** que roda na máquina do usuário
para controlar arquivos, executar rotinas de organização/limpeza e seguir checklists
de troubleshooting. Tudo offline, tudo local.

## Hardware do Usuário

- **GPU**: AMD Radeon RX 9070 XT (RDNA 4, `gfx1201`, 16GB VRAM)
- **CPU**: AMD Ryzen 5 5500X3D
- **RAM**: 32GB
- **OS**: Windows 11 Home
- **Armazenamento disponível**: 200GB (negociável até 300GB)

## Stack Definida (desde a Fase 7: tudo nativo no Windows, sem WSL nem Docker)

- **llama.cpp**: builds em `C:\Users\plepl\llm\llama.cpp\{rocm,vulkan}\`. Desde 28/11/2026 a pasta `vulkan` é o **b12816 +
  #33186** (commit `29a4fba2b`, branch `b12816-tau` em `C:\Users\plepl\llm\src\llama.cpp`, compilado por
  `C:\Users\plepl\llm\src\build-vulkan.cmd`; cópia em `vulkan-b12816-tau`). O #32898 (viés compacto) e o grafo do Inkling
  (#33053) já são upstream. O build local anterior (`5d76f94`) está em `vulkan-local-5d76f94`. Provas em
  `logs/atualizacao-b12828-20261128/RESULTADO.md`.
  Releases ≥ b12887 já têm o #29791 (o b12818–b12886 jogava experts nvfp4 na CPU), mas em 01/12 o b12910 e o b12911 + PRs
  foram ~5% mais lentos no Inkling: só troque se um bench no roteador (Q4, 40K) superar 699 pp / 27,5 tg
  (`logs/backend-inkling-20261201/`). Ao atualizar, rode `llama-fit-params` no Inkling e confira zero `using CPU instead`.
  Backend oficial: **Vulkan** (decidido pelo usuário em 05/11/2026; 210 s contra 233 s na bateria).
  `AGENT_BACKEND=rocm` usa o build ROCm, que precisa do HIP SDK 7.2 (`C:\Program Files\AMD\ROCm\7.2\bin`).
- **Modelos**: em `C:\Users\plepl\llm\models\`, um GGUF solto (o nome do arquivo é o do modelo) ou uma pasta
  com um GGUF de pesos (o nome da pasta é o do modelo; LoRA e mmproj não contam).
- **Desde 05/12/2026, só o Qwen 4 e o Inkling no disco** (decisão do usuário: "aceitar a limitação de hardware"):
  Qwen 4 35B-A3B (`qwen4-35b-a3b/`, Q4_K_M ggml-org + MTP), servido como normal e como abliterated (o mesmo base +
  `abliteration-lora-mrfakename.gguf`, LoRA rank 1 de 61 MiB, via `lora =` no preset), cada um com preset de 128K e
  256K, e o Inkling 2 Mini Unbound v3.1. O Qwen 3.8 27B (denso, 64K), o Cyber-Tiel 35B, o abliterated VAL-APEX (órfão)
  e o abliterated UD-Q4_K_M da SC117 foram apagados (~95 GB; backups dos presets em `models.ini.bak-20261205` e
  `opencode.json.bak-20261205`). O LoRA não foi testado sobre este Q4_K_M: o usuário testa usando. Antes: Gemma 4 e
  Bonsai saíram em 25/11. Não sugerir baixar outros modelos.
- **Modelo oficial**: `qwen4-35b-a3b` desde 05/12/2026 (escolha do usuário; padrão do OpenCode, da delegação e dos
  agentes `delegado`/`consulta`: preset `qwen4-35b-128k`). Bateria `evals/prompt_traps.py`: 27/27 em 04/12
  (`logs/prompt_traps-qwen4-20261204.log`). No código: `OFFICIAL_MODEL` e `MODEL_ARGS` (o `-ot` dos experts na CPU)
  em `agent/llama_server.py`; `DEFAULT_MODEL` e os apelidos `normal`, `normal-256k`, `abl`, `abl-256k` e `inkling`
  (com `#esforço` opcional) em `tools/delegar.py`. Trocar de modelo é decisão do usuário.
- **Agente**: Python 3.12 + SDK `mcp` 2.3.0. `agent/main.py` sobe o `llama-server` (filho, num Job Object)
  e o `agent/mcp_server.py` (stdio); a confirmação humana é por elicitation do MCP; a cerca fica em `agent/guard.py`.
- **Ambiente Python**: `.venv` na raiz do projeto, recriado do `requirements.txt` (`py -3.12 -m venv .venv`).

## Perfil e Nível Técnico do Usuário

- **Base Matemática e Engenharia**: Quase graduado em Engenharia Mecânica (UFPE). Domínio sólido de álgebra linear, cálculo matricial, cálculo diferencial, engenharia de controle (espaço de estados, Laplace/Fourier), mecânica lagrangiana e física aplicada. **Não infantilizar matemática nem modelagem analítica**.
- **Experiência Corporativa**: 3+ anos em SAP e 1+ ano em desenvolvimento de integrações (APIs, orquestração, contratos de dados e middleware).
- **Pontos Cegos (Onde focar o ensino)**: Arquitetura de computadores, relação física/lógica CPU-RAM-GPU, barramentos (PCIe, DMA), drivers de kernel (`/dev/kfd`, `/dev/dri`), virtualização no osso e administração Linux/Docker Engine via terminal.
- **Estratégia**: Usar a base de engenharia/física e sistemas corporativos como ponte conceitual para desmistificar o hardware e o sistema operacional.

## Modo de Trabalho — Pair Programming Ativo (Copiloto Executor)

A partir da Fase 5, o formato de atuação é de **Pair Programming Ativo**:

1. **Execução Prática pelo Agente**: O agente escreve o código, cria/modifica arquivos, configura o ambiente e propõe/executa os comandos necessários diretamente.
2. **Explicação Profunda e Arquitetural**: Para cada alteração ou bloco de código, o agente explica a mecânica exata (o que foi feito, por que foi feito e como o sistema/SO/hardware reage por baixo dos panos), mantendo a ponte com engenharia, sistemas corporativos e computação de baixo nível.
3. **Fim das Perguntas Socráticas de Adivinhação**: O usuário não deve ser forçado a adivinhar conceitos opacos da documentação. O agente entrega a explicação direta e clara.
4. **Papel do Usuário**: O usuário atua como arquiteto e revisor do projeto, validando as entregas, fazendo perguntas de aprofundamento e definindo requisitos e prioridades.
5. **Cadência Iterativa**: Um passo ou componente por vez $\to$ implementa $\to$ explica $\to$ valida $\to$ avança para o próximo.

## Estrutura do Projeto

- `README.md` — Arquitetura, stack, como rodar, decisões de design
- `TODO.md` — Fases com checkpoints, roteiro de correções (etapas 0 a 7) e decisão do modelo
- `AGENTS.md` — (este arquivo) Instruções permanentes para o agente
- `agent/main.py` — Laço de conversa com o llama-server; cliente MCP; pergunta (s/n) ao humano
- `agent/mcp_server.py` — As 8 ferramentas (servidor MCP, stdio), incluindo `run_routine`
- `agent/routines.py` — Executor das rotinas YAML (determinístico; o modelo só escolhe a rotina)
- `agent/guard.py` — Cerca: raízes permitidas e programas permitidos
- `agent/system_prompt.py` — Prompt de sistema (com as regras para editá-lo)
- `agent/llama_server.py` — Sobe/encerra o `llama-server`, `/health`, VRAM e `/v1/chat/completions`
- `agent/test_connection.py`, `agent/test_mcp_client.py` — Checagens manuais
- `tools/casa_mcp.py` — MCP genérico "casa", ligado no `opencode.json` global: resumir_log, releases, ler_pagina,
  ler_config, editar_json/editar_ini/desfazer_config (só em `CASA_WRITE_ROOTS`, com backup e diff), roteador_status,
  medir_vram (projeção calibrada) e vram_agora (Dedicated + Shared real). Testes: `tools/test_casa_mcp.py`
- `evals/prompt_traps.py` — Bateria de casos-armadilha do prompt contra o modelo real
- `teste_sandbox/` — Única raiz de escrita padrão (fora do git)
- `routines/` — Rotinas YAML: `organizar-por-tipo`, `diagnostico-agente`

## Progresso Atual

- **FASE 0 CONCLUÍDA**: Fundamentos teóricos aprovados no Checkpoint (Virtualização, Docker, ROCm gfx1201, GGUF/Quantização, Tokenização BBPE, KV Cache e MCP).
- **FASE 1 CONCLUÍDA**: WSL2 + Docker Engine 29.8 nativo no Ubuntu 24.04 (sem Docker Desktop), permissões de socket POSIX (`/run/docker.sock`), grupo `docker` configurado e testado com sucesso via `docker run hello-world` sem `sudo`.
- **FASE 2 CONCLUÍDA**: Acesso GPU validado no Docker via paravirtualização DirectX (`/dev/dxg`), `libdxcore.so` e ponte ROCDXG (`librocdxg.so` v1.2.2). `rocminfo` reconhecendo perfeitamente CPU Ryzen 5 5500X3D e GPU AMD Radeon RX 9070 XT (`gfx1201`).
- **FASE 3 CONCLUÍDA**: Ollama no Docker com aceleração GPU (RX 9070 XT, `gfx1201`), 100% dos tensores alocados na VRAM, inferência testada a 84.45 t/s, modelo Llama 3.1 8B persistido no volume `ollama_data` e API REST HTTP operacional na porta 11434.
- **FASE 4 CONCLUÍDA**: Laço autônomo multi-step com memória entre turnos e 7 ferramentas. Tratados *over-eager tool calling*, *context amnesia* e *example poisoning*.
- **FASE 5 CONCLUÍDA**: servidor MCP pronto e já usado pelo agente; checkpoint 5 aprovado. Feito no roteiro de correções (TODO.md):
  1. git + `requirements.txt` com `mcp`; repositório privado no GitHub pessoal
  2. laço consertado (`select_model`, timeout, truncamento, schema)
  3. cerca `guard.py` (raízes e programas permitidos, recusa antes da pergunta)
  4. `main.py` como cliente MCP, elicitation no lugar do `/dev/tty`, `tools.py` removido, subida rápida
  5. contexto e VRAM: `num_ctx` 32768, janela de histórico (`trim_history`), `/api/ps` e ejeção na subida
  6. rotinas YAML com executor determinístico, catálogo no prompt e teste ponta a ponta (checkpoint 5)
  Mais: prompt de sistema reescrito, bateria `evals/prompt_traps.py` e modelo oficial `gemma4:12b`.
- **FASE 6 CONCLUÍDA** (05/11/2026, etapa 7): `docker/docker-compose.yml` substitui o `docker run`;
  início automático por systemd + `restart: unless-stopped`; a distro fica ligada sem terminal com
  `[general] instanceIdleTimeout=-1` no `.wslconfig` do Windows. Checkpoint 6 aprovado.
- **FASE 7** (fase extra, 05/11/2026): WSL2, Docker e Ollama saíram; o agente sobe o `llama-server.exe`
  nativo como processo filho. O setup antigo fica no histórico do git (commit `76a8228`).
- **FASE 8 — Qwen 3.8 27B (MTP) + Router Multi-Modelo + OpenCode Desktop** (05/11/2026):
  - Modelos baixados em `C:\Users\plepl\llm\models\qwen3.8-27b\` (zero `mmproj`, com cabeças MTP integradas e quantização assimétrica protegendo atenção/Gated DeltaNet em `F32`/`Q8_0`/`Q6_K`/`Q5_K`/`Q4_K`/`IQ4_XS`):
    1. **Normal (`qwen3.8-27b-normal`)**: `Swift-Qwen3.8-27b-i1-IQ4_XS-Smaller.gguf` (12,61 GiB | 3.96 bpw). Medido em 65K ctx (`q4_0` KV) + MTP (`draft-mtp`, `n-max=2`): **12,56 GiB de VRAM dedicada**, **35,2 t/s** (84,8% de aceitação MTP) no backend **ROCm**.
    2. **Uncensored (`qwen3.8-27b-uncensored`)**: `Swift-1.5-Qwen3.8-27B-Uncensored-VAL-APEX-I-MiniPlus-V3.gguf` (13,19 GiB | 4.15 bpw). Medido em 65K ctx (`q4_0` KV) + MTP: **12,61 GiB de VRAM dedicada**, **25,6–27,3 t/s** (84,4% de aceitação MTP) no backend **ROCm**.
  - **Coders MoE (10/11/2026)**: `tiel-coder-35b.gguf` e `cyber-tiel-coder-35b.gguf` (sem censura): Ornith-1.5-35B-A3B re-quantizado pela peculiar-ragdoll em UD-Q4_K_XL, com cabeça MTP (21,2 GiB). Não cabem nos 16 GiB: `n-cpu-moe` deixa os experts das primeiras camadas na RAM. No agente: `AGENT_EXTRA_ARGS="--n-cpu-moe N"`.
    **Subagentes do OpenCode (28/11/2026)**: com `parallel = 1`, subagente e conversa principal revezam o slot. Com
    `cache-ram = 0`, a principal refazia o prefill inteiro a cada volta (80–125K tokens, 100–170 s). O preset do
    Cyber-Tiel tem `cache-ram = 6144`: o estado do slot vai para a RAM e volta por LCP. O estado ocupa ~20–25 KB por
    token (2–2,8 GiB com 100–120K), e com 3072 a principal era despejada. Com o Tiel carregado sobram ~6 GB de RAM
    livre: não passe de 6144. Diagnóstico: `selected slot by LRU` seguido de prefill grande e `removing oldest entry`
    no `router.log`. O `sleep-idle` (900 s) descarrega o modelo e leva o cache junto.
  - Em 25/11/2026 saíram do disco: Gemma 4 12B heretic, Gemma 4 26B-A4B e Bonsai 2.5 (o Qwen uncensored e o Tiel
    sem "cyber" já tinham saído). **Em 05/12/2026 saíram o Qwen 3.8 27B normal e o Cyber-Tiel** (os dois itens acima
    ficam como histórico; a lição do `cache-ram` com subagentes vale para qualquer preset). Ficam o Qwen 4
    (`logs/qwen4-20261204/RESULTADO.md`) e o Inkling (abaixo).
  - **Inkling 2 Mini (`C:\Users\plepl\llm\models\`)**:
    - **Desde 02/12/2026 só o Unbound v3.1** (`inkling2-mini-unbound-v3.1/`, 16,55 GiB, preset `inkling2-mini-unbound-v31`):
      `reasoning-effort = medium` (0,7; o template usa 0,9 por padrão), **sem** `reasoning-budget` (re-arma a cada bloco de
      thinking, #32836), sampler oficial (temp 1.0 / top-p 1.0 / top-k 0 / min-p 0, sem penalidades; desde 02/12, decisão
      do usuário), 128K, KV q8, ub512, experts de `blk.(0..5|20..23)` na CPU. No A/B do delegado
      (`logs/ab-inkling-20261201/RESULTADO.md`): o preset antigo fez 0/3; v3.1 + medium com o sampler do card (0.6) fez 3/3
      ajustando os dados do teste; com o oficial, 2 OK (uma 13/0 consertando a causa no código) + 1 BLOQUEADO bem
      diagnosticado, sem loop, mas mais lento (16–21 min contra 10–11). Esforço low fechou 3/3 em 9–14 min, com uma
      omissão (um teste pedido a menos): bom para tarefa mecânica.
      `reasoning_effort` numérico no corpo da requisição é ignorado: use string ou `chat_template_kwargs`.
      O histórico abaixo é do base + LoRA v2, apagado em 02/12 (o UD-Q8_K_XL também foi testado e apagado em 01/12).
    - `inkling2-mini/Inkling-2-Mini-UD-Q4_K_M.gguf` (15,47 GiB, Looped MoE no Vulkan: `blk.6..17` rodam 3× por token e ficam na VRAM) + `Inkling-2-Mini-Unbound-v2-LoRA-r64.gguf` (0,13 GiB, aplicado via `--lora` no preset `inkling2-mini-q4-unbound`).
      Preset desde 24/11/2026 (os dois): experts de `blk.(0|1|2|3|20|21|22|23)` na CPU + `ubatch-size = 512`, com 65K de contexto
      (o `-unbound` passou a **128K em 25/11/2026**: prompt de 120K com agulhas 3/3, pico de 13,82 GiB dedicados, pp ~400 t/s,
      tg ~25 t/s, ~1 GB compartilhado a mais só no prefill, sem penhasco; `logs/teste-inkling-128k-20261125/`),
      **só em build com viés compacto** (ver llama.cpp acima). No servidor, com prompt de 40K: pp ~818 t/s e tg 31 t/s
      (ub128 no b12675: ~274 / ~26), pico de 13,7 GB, sem transbordo. O preset `-unbound` (LoRA) pelo roteador fez pp 783 / tg 27,6.
      Em 28/11, com 128K e o b12816 + #33186: pp 670 / tg 27,3 com 40K (pico de 13,9 GiB dedicados).
      Detalhes: `logs/bench-inkling-compact-20261124/RESULTADO.md`. Até 23/11 era `ubatch-size = 128` (13,0 GB; 262 / 21,5 t/s em 32K).
      Os experts de `blk.20..23` são os maiores (789 MiB, contra 546 MiB das outras). Experts do loop na CPU custam 2× na geração.
      Sem o viés compacto, o buffer de cálculo cresce com ubatch × contexto (viés relativo denso por cabeça): `ub512` + 65K
      pede 6,4 GB no host. Não volte o ub512 a um build sem o #32898 (b12809) e o grafo (#33053, b12757).
  - **Backend: tudo em Vulkan desde 24/11/2026** (decisão do usuário). Os números de ROCm acima são de 05/11.
    Em 05/11 (b11827) o Vulkan fazia 15,6 t/s no Qwen 3.8 27B contra 35,2 do ROCm, por falta de kernels de Gated DeltaNet.
    No b12633 (22/11) o Vulkan fez 36,6 t/s com prompt curto, 40,1 t/s de geração e 716 t/s de prefill com 16K, com
    agulha ok (ROCm + MTP: 43,5 t/s com prompt curto). Gemma 4 já era mais rápido no Vulkan (68,3 vs 61,9 t/s).
    O build ROCm continua em disco só como alternativa manual (`AGENT_BACKEND=rocm`, `start-opencode-router-rocm.cmd`).
  - **Scripts e Configuração em `C:\Users\plepl\llm\`**:
    - `C:\Users\plepl\llm\run_qwen.sh` (`normal`, `uncensored` ou `router`; usa `LLAMA_BACKEND=vulkan` por padrão).
    - `C:\Users\plepl\llm\start-opencode-router.cmd` e `C:\Users\plepl\llm\models.ini`: sobem o `llama-server.exe` em **Modo Router** na porta `8080` (`--models-preset models.ini --models-max 1`), um modelo por vez na VRAM, com troca automática. O Strata, o `swap_proxy.py` e o Flash-Next 125B saíram em 10/11/2026, porque exigiam a máquina inteira livre.
    - `C:\Users\plepl\llm\redteam_system_prompt.txt` e `C:\Users\plepl\llm\test_api_curl.sh`: system prompt técnico direto (sem preâmbulos) + teste `curl` com `reasoning_effort: "medium"`.
    - `C:\Users\plepl\llm\.venv-hf\Scripts\hf.exe`: venv isolado com `huggingface_hub` 2.4.0 para downloads sem sujar o `.venv` do projeto.
  - **OpenCode Desktop v2.2.5**: configurado globalmente em `C:\Users\plepl\.config\opencode\opencode.json` (provider `llama-local` via `@ai-sdk/openai-compatible` apontando para `http://127.0.0.1:8080/v1`, `reasoningField: "reasoning_content"`, `reasoning_effort: "medium"`, expondo os modelos do `models.ini`). Para acoplar `agent/mcp_server.py` no OpenCode no futuro, expor apenas `run_routine`/soft-delete `.trash` e desativar `ctx.elicit` (deixando a aprovação humana para a permissão `ask` da TUI do OpenCode, mantendo `guard.py`).

## Regras práticas (aprendidas no projeto)

- **Python**: rode sempre com `.venv\Scripts\python` (ou `.venv/Scripts/python` no Git Bash), da raiz do projeto.
  Saída redirecionada no Windows é cp1252: os scripts fazem `sys.stdout.reconfigure(encoding="utf-8")`.
- **llama-server**: quem sobe é o `main.py` (ou a bateria, ou o `test_connection.py`), e ele morre junto
  com o Python. Não rode dois ao mesmo tempo: a porta 8080 e a VRAM são de um só. Log em `logs/llama-server.log`.
  Órfão (aberto à mão, fora do Job Object): `tasklist /FI "IMAGENAME eq llama-server.exe"` e `taskkill /PID`.
- **GPU**: um modelo por vez, naturalmente: um servidor = um GGUF. Trocar de modelo = sair e entrar no agente.
- **Vulkan**: precisa de `VK_LOADER_LAYERS_DISABLE=VK_LAYER_Twitch_Overlay` (o `llama_server.py` define).
- **Prompt**: mudou `agent/system_prompt.py` ou uma rotina em `routines/` (o catálogo vai no prompt)? Rode
  `evals/prompt_traps.py` antes de commitar. Não cite no
  prompt símbolos ou exemplos que o modelo não deva copiar (o 🛑 citado virou recusa inventada).
- **Segurança**: a proteção real é a cerca + a confirmação humana, não o prompt. Ferramenta nova que escreve
  ou executa passa por `guard.py`; ação destrutiva pede `_ask_confirmation` (elicitation, fail-closed).
- **thinking do gemma4**: não apague dentro da rodada em andamento: é o plano do modelo entre uma ferramenta e
  outra. Só sai das rodadas encerradas (`chat_turn`).
- **Git**: commit e push só quando o usuário pedir. O remoto é o GitHub **pessoal** `pedro470/llm-local-agent`
  (autor `pedromoura463@gmail.com`, configurado só neste repositório), nunca a conta da empresa. Faça o push
  com o token do `gh`: `git -c credential.helper= -c "credential.helper=!gh auth git-credential" push`.
- **Benchmarks de modelos *reasoning***: nunca aplicar `max_tokens` arbitrário abaixo do teto real de produção
  (ex.: `32768` no `opencode.json`, com timeout HTTP ≥ `1200 s`), porque `<think>` e `content` dividem o mesmo
  orçamento. Ao ver `finish_reason == "length"` com `content == ""`, suspeitar primeiro do teto do script antes de
  condenar o modelo; auditar todos os traces reprovados antes de dar veredito.
- **Qualidade além do placar**: em testes A/B, auditar `reasoning_content` (volume, hesitações `"wait"/10k chars` e
  coerência) e validar código gerado executando testes reais em subprocesso isolado, não confiando apenas em regex.
- **WDDM / VRAM / `--n-cpu-moe` (RX 9070 XT 16 GiB + 32 GiB RAM)**: teto limpo de VRAM dedicada ~`14,3–14,5 GiB`. Em
  Vulkan, `--n-cpu-moe` vai para `Vulkan_Host` (contado em `Shared Usage`, teto WDDM `16 GiB` — manter
  `Vulkan_Host <= 14,4 GiB` para evitar penhasco de `~1 t/s`); spill real = `max(0, Shared - Vulkan_Host)`, mas buffer
  do host que falha ao fixar memória (`Failed to allocate pinned memory`) cai em RAM comum e não entra no `Shared`: compare
  também a demanda do `Vulkan0` (pesos + KV + cálculo) com os ~15,4 GiB livres. `llama-fit-params` mede essa reserva em 1 s,
  sem carregar pesos; benches com `-lm none` reproduzem o roteador (com mmap os experts na CPU viram `CPU_Mapped`). Gemma 4
  (12B e 26B-A4B), Qwen 3.8/3.6 (DeltaNet + MTP), Tiel e Inkling: todos em **Vulkan** desde 24/11/2026 (ver Fase 8).
- **Disco / Downloads de GGUF**: antes de baixar modelos novos, informar ocupação atual em disco e avançar em fases
  após validação do usuário.

## Referências Rápidas

- ROCm compat matrix: https://rocm.docs.amd.com/en/latest/compatibility/compatibility-matrix.html
- llama.cpp releases (builds Windows ROCm e Vulkan): https://github.com/ggml-org/llama.cpp/releases
- GPU target: `gfx1201`
