@echo off
title Local LLM Server (Muse Glimmer 1.5 30B UD-Q3_K_XL + DFlash2 + Vision)
echo ===================================================================
echo Starting Local LLM Server - Muse Glimmer 1.5 30B (UD-Q3_K_XL + DFlash2)
echo Mode: 4 Parallel Slots - Unified 512K Context - KV q4_0 + prompt sharing
echo Speculative Decoding: DFlash2 draft model (draft-dflash, 15 tokens max)
echo Hardware: Dual GPU (RTX 5070 Ti + RTX 5060 Ti) - Layer Split + Flash Attention
echo Requires: llama.cpp b13526+ (Muse Glimmer 1.5 support)
echo ===================================================================
cd /d "%~dp0"

REM mtmd/vision requires ffmpeg+ffprobe on PATH (image decode probe)
set "PATH=D:\My-Projects\Stock\tools\ffmpeg\ffmpeg-9.1-essentials_build\bin;%PATH%"

set "LLM_LOG=D:\My-Projects\Stock\logs\llama_server.log"
if exist "%LLM_LOG%" del /f /q "%LLM_LOG%"

REM -m: Muse Glimmer 1.5 30B UD-Q3_K_XL (Unsloth Dynamic v3.1, 14.1GB)
REM --mmproj: 1.5 vision projector Q4_K_M (image input for deep research charts)
REM -md + --spec-type draft-dflash: DFlash2 ~2.8B drafter, Meta-recommended n-max 15
REM -ngld 999: keep drafter fully on GPU
REM -c 524288 --parallel 4 -kvu: 512K unified KV pool shared by 4 slots
REM   (131,072 ctx/slot average — sized for 100k+ token deep-research prompts +
REM   chart images; note: prompt sharing across slots needs --swa-full).
REM -ctk q4_0 -ctv q4_0: 4-bit KV cache (~10 GB free VRAM headroom on dual 16 GB GPUs;
REM   1M + q8_0 + --parallel 8 OOMs device 0 while loading mmproj).
REM -fa on: Flash Attention
REM -ngl 999 --split-mode layer: full GPU offload split across both GPUs
REM Est. footprint: ~27GB of 32.6GB - VERIFY with nvidia-smi on first load
REM Measured speed (smoke test): ~76 t/s decode w/ DFlash, draft acceptance ~10-17%
REM Sampling per Meta/Unsloth: temp 1.0, top-p 0.95, top-k 64
REM --reasoning-effort high: named effort levels low/medium/high/xhigh (default xhigh)
REM Note: reasoning_effort burns tokens before content; llm_client.py auto-probes
REM /v1/models (15s TTL) and maps disable_thinking to reasoning_effort=low for Glimmer.

D:\My-Projects\Stock\llama-cpp-server-b13526\llama-server.exe -m "D:\My-Projects\Stock\models\Muse-Glimmer-1.5-30B-GGUF\Muse-Glimmer-1.5-30B-UD-Q3_K_XL.gguf" --mmproj "D:\My-Projects\Stock\models\Muse-Glimmer-1.5-30B-GGUF\mmproj-Muse-Glimmer-1.5-30B-Q4_K_M.gguf" -md "D:\My-Projects\Stock\models\Muse-Glimmer-1.5-30B-GGUF\dflash-Muse-Glimmer-1.5-30B-Q4_K_M.gguf" --spec-type draft-dflash --spec-draft-n-max 15 -ngld 999 --host 0.0.0.0 --port 8000 -c 524288 --parallel 4 -kvu -fa on -ctk q4_0 -ctv q4_0 -b 1024 -ub 256 -ngl 999 --split-mode layer --temp 1.0 --top-p 0.95 --top-k 64 --reasoning-effort high -a "muse-glimmer,muse,gpt-4,qwen" --jinja -lv 3 --log-file "%LLM_LOG%"

pause
