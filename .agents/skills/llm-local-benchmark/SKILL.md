---
name: llm-local-benchmark
description: >-
  Runbook for designing, running, and auditing local A/B hardware and reasoning
  benchmarks on RX 9070 XT (llama.cpp Vulkan/ROCm). Use when comparing GGUFs,
  quantizations, n-cpu-moe settings, or debugging reasoning model regressions.
---

# Benchmark Local de LLMs (`llama.cpp` Windows / RX 9070 XT)

Use este fluxo sempre que montar ou auditar um benchmark comparativo em `C:\Users\plepl\llm\bench\`.

## 1. Pré-checagem obrigatória
1. Confirmar que nenhum `llama-server.exe` está ativo (`tasklist /FI "IMAGENAME eq llama-server.exe"`) para evitar disputa de VRAM/porta.
2. Informar espaço livre em disco e modelos existentes antes de baixar novos GGUFs; baixar por fases após validação.
3. Configurar `sys.stdout.reconfigure(encoding="utf-8")` e gerenciar o `llama-server.exe` via Windows Job Object (`KILL_ON_JOB_CLOSE`).

## 2. Bancada 1 — Hardware, Backend e WDDM
1. Backend padrão: **Vulkan** para todos os modelos desde 24/11/2026 (sem a camada do Twitch). ROCm (com `HIP_BIN` no `PATH`) só entra como comparação explícita.
2. Ao calibrar `--n-cpu-moe`, extrair `Vulkan_Host` dos logs e calcular `spill_real = max(0, Shared - Vulkan_Host)`.
   Exceção: buffer de host que falha ao fixar memória (`Failed to allocate pinned memory`) vai para RAM comum e some
   do `Shared`; então compare também a demanda do `Vulkan0` (model + KV + compute) com a VRAM livre.
   - Rode o bench com `-lm none` (igual ao roteador): com mmap, `-ot ...=CPU` vira `CPU_Mapped` e não pesa no `Shared`.
   - `llama-bench -p 2048` só aloca ~2K de contexto: não reproduz o transbordo do roteador (65K). Meça a reserva com
     `llama-fit-params -c <ctx> -ub <ub> ... -v` (1 s, sem pesos) e `GGML_SCHED_DEBUG=2` para ver que operação foi à CPU.
   - Leia o tamanho dos experts por camada do GGUF (`-ot 'ffn_.*_exps\.=CPU' -v`): quantização UD mistura tipos.
   - Modelos com loop (Inkling: `loop.start/end/count` no GGUF): experts do loop na CPU custam N× na geração.
   - Geração com `-r 1` oscila ±20%: use `-r 3` antes de atribuir diferença ao `ubatch`.
   - Mude o `ubatch` com KL contra uma base (`llama-perplexity --kl-divergence-base`) e meça antes o piso de ruído
     (base × base = 0 indica execução determinística).
   - Nunca edite um `.sh` enquanto o bash o executa: ele lê o arquivo aos pedaços. Rode cópias.
3. Garantir margem segura dupla: `VRAM_ded <= 14,35 GiB` e `Vulkan_Host <= 14,4 GiB` (teto WDDM de 50% de 32 GiB RAM = 16 GiB; passar disso causa penhasco para `~1 t/s`).
4. Incluir smoke test de `enable_thinking=True` + tool calling e teste de contexto longo (`128K q4_0` KV + agulha).

## 3. Bancada 2 — Qualidade, Código Executável e Orçamento Real
1. **Regra crítica de `max_tokens`**: definir `max_tokens` igual ao teto real de produção (ex.: `32768` no `opencode.json`), com timeout HTTP proporcional (`>= 1200 s`). Modelos *reasoning* consomem `max_tokens` com `<think>` + resposta final.
2. Para tarefas de código/AppSec/concorrência, validar o código extraído executando testes unitários em **subprocesso Python isolado** com `timeout`.
3. Antes de gastar GPU, validar todos os scorers e harnesses com `--dry-run` (casos positivos **e** negativos reais, usando `auto_step` se houver relógio sintético injetado).

## 4. Auditoria Forense e `--rescore`
1. Gravar traces completos (`reasoning_content`, `content`, `finish_reason`, `usage`, `timings`) para permitir `--rescore` offline em 1 segundo.
2. Nunca aceitar placar bruto sem abrir todas as falhas:
   - Se houver `finish_reason == "length"` com `content == ""`, verificar se foi viés de `max_tokens` antes de culpar o modelo.
   - Separar falsos negativos de regex (LaTeX, variações de negação) de bugs reais (ex.: `except ValueError` engolindo exceção).
3. Comparar qualidade interna além de acerto/erro: volume de `<think>`, taxa `"wait" / 10k chars` e tempo mediano descontando eventuais suspensões do Windows observadas no log.
