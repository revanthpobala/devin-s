@echo off
title Local LLM Server (Qwen4-35B-A3B UD-IQ3_XXS + MTP + Vision - 512k Unified Context)
echo ===================================================================
echo Starting Local LLM Server - Qwen4-35B-A3B (UD-IQ3_XXS + MTP + Vision)
echo Mode: 4 Parallel Slots - Unified 512k Context (524,288 tokens) - KV Unified
echo Speculative Decoding: Built-in Multi-Token Prediction (draft-mtp, 2 tokens max)
echo Hardware: Dual GPU (RTX 5070 Ti + RTX 5060 Ti) - Layer Split + Flash Attention
echo Engram: lazy memory-mapped from CPU RAM (per_layer_token_embd=CPU)
echo ===================================================================
cd /d "%~dp0"

set "LLM_LOG=D:\My-Projects\Stock\logs\llama_server.log"
if exist "%LLM_LOG%" del /f /q "%LLM_LOG%"

REM Requires llama.cpp build b12973+ (Qwen4 hybrid DeltaNet support) - the old llama-cpp-server folder will NOT work.
REM -m: Qwen4-35B-A3B UD-IQ3_XXS shard 1 (shard 2 = engram tensors, auto-loaded, hardlinked to save 11.5GB disk)
REM --mmproj: Vision Projector (mmproj-BF16.gguf)
REM --spec-type draft-mtp --spec-draft-n-max 2: built-in MTP head, measured ~0.63 draft acceptance
REM -c 327680: 320k-token unified KV pool shared by all 4 slots (tuned down from 512k after CUDA0 OOM on 64k+ tool round)
REM --kv-unified-per-slot 131072: cap any single slot to 128k inside the shared pool
REM -ctxcp 8 -cms 16384: cap hybrid DeltaNet checkpoints per slot (default 32/8192 bloated VRAM & RAM copies)
REM --no-cache-idle-slots: keep hot slot KV in VRAM instead of spilling/evicting between tool-call rounds
REM --cache-ram 8192: 8GB of system RAM for evicted prompt caches (down from 24GB to stop thrash)
REM -kvu: Single unified KV buffer dynamically allocated across all 4 slots
REM --parallel 4: 4 concurrency slots (2 deep research, 1 triage, 1 interactive chat/copilot)
REM -lm mmap -lzm on -ot per_layer_token_embd=CPU: keep the 11.5GB engram out of VRAM, paged lazily from RAM/disk
REM -fa on: Flash Attention for fast prefill (~2400 tok/s measured on large prompts)
REM -ctk q4_0 -ctv q4_0: 4-bit KV cache - REQUIRED, without it both GPUs overflow and compute buffers fail to allocate
REM -b 1024 -ub 256: batch sizing validated in eval (ubatch must stay 256 for hybrid cache)
REM -ngl 999: 100% GPU offload of expert/attention layers across both GPUs
REM --split-mode layer: parallel tensor distribution across dual GPUs
REM Measured speed: ~71 tok/s median decode, ~3.4x faster than Qwen3.8-27B Q3

D:\My-Projects\Stock\llama-cpp-server-b12973\llama-server.exe -m "D:\My-Projects\Stock\models\Qwen4-35B-A3B-GGUF\UD-IQ3_XXS\Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf" --mmproj "D:\My-Projects\Stock\models\Qwen4-35B-A3B-GGUF\mmproj-BF16.gguf" --spec-type draft-mtp --spec-draft-n-max 2 --host 0.0.0.0 --port 8000 -c 327680 --parallel 4 -kvu --kv-unified-per-slot 131072 -ctxcp 8 -cms 16384 --no-cache-idle-slots --cache-ram 8192 -lm mmap -lzm on -ot per_layer_token_embd=CPU -fa on -ctk q4_0 -ctv q4_0 -b 1024 -ub 256 -ngl 999 --split-mode layer --temp 0.7 --top-p 0.80 --top-k 20 --min-p 0.0 --presence-penalty 1.5 --repeat-penalty 1.0 -a "qwen,gpt-4,qwen-coder,qwen4-35b-a3b" --jinja --reasoning off -lv 3 --log-file "%LLM_LOG%"

pause
