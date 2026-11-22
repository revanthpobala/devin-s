@echo off
title Local LLM Server (Inkling-2-Mini UD-Q4_K_XL + DSpark Speculative Decoding + Vision - 3 Slots)
echo ===================================================================
echo Starting Local LLM Server - Inkling 2 Mini (UD-Q4_K_XL + Vision + DSpark)
echo Architecture: Looped MoE (26.4B physical / 3B active per token)
echo Speculative Decoding: DSpark Q8_0 (3-token draft)
echo Concurrency: 3 Parallel Slots - Unified Context (-kvu)
echo Hardware: Dual GPU (RTX 5070 Ti + RTX 5060 Ti) - Layer Split + Flash Attention
echo ===================================================================
cd /d "%~dp0"

set "LLM_LOG=D:\My-Projects\Stock\logs\llama_server_inkling_mini.log"
if exist "%LLM_LOG%" del /f /q "%LLM_LOG%"

REM -m: Inkling-2-Mini-UD-Q4_K_XL (16.42 GB)
REM --mmproj: Vision Projector (mmproj-Inkling-2-Mini-F16.gguf, 0.60 GB)
REM --model-draft: DSpark Speculative Decoding (dspark-Inkling-2-Mini-Q8_0.gguf, 0.37 GB)
REM -c 65536: 64k tokens unified context shared across 3 slots
REM --parallel 3: 3 parallel slots (Deep Research, Local Triage, Copilot Chat)
REM -kvu: Single unified KV cache buffer dynamically shared across all 3 slots
REM -fa on: Flash Attention
REM -ctk q4_0 -ctv q4_0: 4-bit Quantized KV Cache
REM -ngl 999: 100% GPU Offload across dual GPUs
REM -ts 53,47: Layer balance across RTX 5070 Ti (16GB) + RTX 5060 Ti (16GB)
REM --split-mode layer: Parallel tensor distribution across dual GPUs
REM Aliases: "inkling,inkling-mini,gpt-4,qwen" for drop-in compatibility with all tools

D:\My-Projects\Stock\llama-cpp-server-unsloth\llama-server.exe ^
  -m "D:\My-Projects\Stock\models\Inkling-2-Mini-UD-Q4_K_XL.gguf" ^
  --mmproj "D:\My-Projects\Stock\models\mmproj-Inkling-2-Mini-F16.gguf" ^
  --model-draft "D:\My-Projects\Stock\models\dspark-Inkling-2-Mini-Q8_0.gguf" ^
  --spec-type draft-dspark ^
  --spec-draft-n-max 3 ^
  --n-gpu-layers-draft 99 ^
  --host 127.0.0.1 ^
  --port 8000 ^
  -c 65536 ^
  --parallel 3 ^
  -kvu ^
  -fa on ^
  -ctk q4_0 ^
  -ctv q4_0 ^
  -b 2048 ^
  -ub 512 ^
  -ngl 999 ^
  -ts 53,47 ^
  --split-mode layer ^
  --temp 1.0 ^
  --top-p 1.0 ^
  --top-k 0 ^
  --min-p 0.0 ^
  -a "inkling,inkling-mini,gpt-4,qwen" ^
  --jinja ^
  -lv 3 ^
  --log-file "%LLM_LOG%"

pause
