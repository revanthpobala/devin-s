@echo off
title Local LLM Server (Inkling-2-Mini UD-IQ4_XS + DSpark Speculative Decoding + Vision - 3 Slots)
echo ===================================================================
echo Starting Local LLM Server - Inkling 2 Mini (UD-IQ4_XS + Vision + DSpark)
echo Architecture: Looped MoE (26.4B physical / 3B active per token)
echo Speculative Decoding: DSpark Q8_0 (3-token draft)
echo Concurrency: 3 Parallel Slots - Unified 256k Context (-kvu) = 85,381 min per slot
echo Hardware: Dual GPU (RTX 5070 Ti + RTX 5060 Ti) - Layer Split + Flash Attention
echo ===================================================================
cd /d "%~dp0"

set "LLM_LOG=D:\My-Projects\Stock\logs\llama_server_inkling_mini.log"
if exist "%LLM_LOG%" del /f /q "%LLM_LOG%"

REM The portable CUDA bundle ships ggml-cuda.dll without its cudart/cublas deps, so the
REM CUDA backend fails to load and llama.cpp silently runs the whole model on system RAM.
for %%F in (cudart64_12.dll cublas64_12.dll cublasLt64_12.dll) do (
  if not exist "D:\My-Projects\Stock\llama-cpp-server-b12631\%%F" copy /y "D:\My-Projects\Stock\llama-cpp-server-b12608\%%F" "D:\My-Projects\Stock\llama-cpp-server-b12631\" >nul
)

REM Refuse to start CPU-only instead of quietly burning 18GB of RAM
D:\My-Projects\Stock\llama-cpp-server-b12631\llama-server.exe --list-devices 2>&1 | findstr /c:"CUDA0" >nul
if errorlevel 1 (
  echo [FATAL] No CUDA device detected - refusing to start on CPU.
  pause
  exit /b 1
)

REM -m: Inkling-2-Mini-UD-Q4_K_XL (16.42 GB)
REM --mmproj: Vision Projector (mmproj-Inkling-2-Mini-F16.gguf, 0.60 GB)
REM --model-draft: DSpark Speculative Decoding (dspark-Inkling-2-Mini-Q8_0.gguf, 0.37 GB)
REM -c 262144: 256k unified KV (matches LLM_LOCAL_KV_BUDGET=240000); 512k left <900 MiB free on CUDA0 -> cudaMalloc OOM on ~2.5 GB graph realloc for mtmd vision & >100k prompts
REM --mmproj-device CUDA1: keep 0.6 GB vision projector off CUDA0 (which carries draft model + main-gpu buffers)
REM --parallel 3: 3 parallel slots = 2 Deep Research + 1 Local Triage (plus chat when it needs one)
REM -kvu: Single unified KV cache buffer dynamically shared across all 3 slots
REM -fa on: Flash Attention
REM -ctk q4_0 -ctv q4_0: 4-bit Quantized KV Cache (256k KV = 2.3 GB)
REM -ngl 999: 100% GPU Offload across dual GPUs
REM -ts 50,50: Balance free VRAM (~4.8 GB free/GPU) across RTX 5070 Ti (main+draft) + RTX 5060 Ti (mmproj)
REM -b 128 -ub 128: Looped-MoE graph buffer scales ~19.4 MiB/tok (~2.5 GB at ub=128 vs ~5.0 GB OOM at ub=256); mtmd auto-chunks vision tokens into ub=128 slices
REM CUDA Graphs ENABLED (~3.4 GB) for 35+ t/s Looped-MoE decode speed
REM --split-mode layer: Parallel tensor distribution across dual GPUs
REM Aliases: "inkling,inkling-mini,gpt-4,qwen" for drop-in compatibility with all tools

REM --reasoning off: keeps thinking out of `content`. Do NOT use --reasoning-budget 0 with this model —
REM it injects the end-of-thinking token and the model loops on raw <|content_thinking|> control tokens.
REM --reasoning-effort none: the Inkling template reads `reasoning_effort` (default 0.9 = heavy thinking);
REM at 0.9 the model burns small max_tokens budgets in reasoning_content and returns empty `content`
REM (finish_reason='length' at 0 chars) -> "API returned empty content" -> lexicon fallback.
REM CUDA Graphs ENABLED for 35+ t/s Looped-MoE decode speed
D:\My-Projects\Stock\llama-cpp-server-b12631\llama-server.exe ^
  -m "D:\My-Projects\Stock\models\Inkling-2-Mini-UD-IQ4_XS.gguf" ^
  --mmproj "D:\My-Projects\Stock\models\mmproj-Inkling-2-Mini-F16.gguf" ^
  --mmproj-device CUDA1 ^
  --model-draft "D:\My-Projects\Stock\models\dspark-Inkling-2-Mini-Q8_0.gguf" ^
  --spec-type draft-dspark ^
  --spec-draft-n-max 3 ^
  --n-gpu-layers-draft 99 ^
  --host 127.0.0.1 ^
  --port 8000 ^
  -c 262144 ^
  --parallel 3 ^
  -kvu ^
  -fa on ^
  -ctk q4_0 ^
  -ctv q4_0 ^
  -b 128 ^
  -ub 128 ^
  -ngl 999 ^
  -ts 50,50 ^
  --split-mode layer ^
  --temp 1.0 ^
  --top-p 1.0 ^
  --top-k 0 ^
  --min-p 0.0 ^
  -a "inkling,inkling-mini,gpt-4,qwen" ^
  --jinja ^
  --reasoning off ^
  --reasoning-effort none ^
  -lv 3 ^
  --log-file "%LLM_LOG%"

pause
