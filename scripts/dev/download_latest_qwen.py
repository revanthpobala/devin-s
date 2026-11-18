"""
scripts/dev/download_latest_qwen.py

Downloads or updates the latest Qwen3.8-27B GGUF weights and vision projector
from Hugging Face (unsloth/Qwen3.8-27B-GGUF).
"""

import os
import sys
import time
import argparse
from pathlib import Path

# Enable high-speed Rust-based hf-transfer engine
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

from huggingface_hub import hf_hub_download, list_repo_files, HfApi


REPO_ID = "unsloth/Qwen3.8-27B-GGUF"
MODELS_DIR = Path("D:/My-Projects/Stock/models")


def check_and_download(quant: str = "Q4_K_XL", include_mmproj: bool = True, force: bool = False):
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== Inspecting {REPO_ID} on Hugging Face ===")
    
    api = HfApi()
    info = api.model_info(REPO_ID, files_metadata=True)
    matching_models = [s for s in info.siblings if quant in s.rfilename and s.rfilename.endswith(".gguf")]
    
    if not matching_models:
        print(f"No files matching quant '{quant}' found. Available GGUFs:")
        for s in sorted(info.siblings, key=lambda x: x.rfilename):
            if s.rfilename.endswith(".gguf"):
                sz = s.size / (1024 ** 3) if s.size else 0
                print(f"  • {s.rfilename:35} ({sz:5.2f} GB)")
        return

    target_sibling = matching_models[0]
    target_model_file = target_sibling.rfilename
    remote_size = target_sibling.size or 0
    remote_size_gb = remote_size / (1024 ** 3)
    print(f"\n[Target Model]: {target_model_file} ({remote_size_gb:.2f} GB)")
    
    local_model_path = MODELS_DIR / os.path.basename(target_model_file)
    needs_download = force
    if not needs_download:
        if not local_model_path.exists():
            needs_download = True
        elif local_model_path.stat().st_size != remote_size:
            print(f"Local file size ({local_model_path.stat().st_size} bytes) does not match remote ({remote_size} bytes). Update needed.")
            needs_download = True
        else:
            print(f"[EXISTS] {local_model_path.name} is already up to date ({remote_size_gb:.2f} GB).")

    if needs_download:
        print(f"Downloading model to: {local_model_path} ...")
        t0 = time.time()
        downloaded_path = hf_hub_download(
            repo_id=REPO_ID,
            filename=target_model_file,
            local_dir=str(MODELS_DIR),
            local_dir_use_symlinks=False,
            force_download=force or (local_model_path.exists() and local_model_path.stat().st_size != remote_size),
        )
        elapsed = max(0.1, time.time() - t0)
        speed = remote_size_gb * 1024 / elapsed
        print(f"✓ Model ready at: {downloaded_path} ({remote_size_gb:.2f} GB in {elapsed:.1f}s, ~{speed:.1f} MB/s)")

    # Download mmproj if requested
    if include_mmproj:
        mmproj_siblings = [s for s in info.siblings if "mmproj-F16" in s.rfilename or "mmproj-Qwen3.8-27B-F16" in s.rfilename]
        target_mmproj_sibling = mmproj_siblings[0] if mmproj_siblings else None
        target_mmproj = target_mmproj_sibling.rfilename if target_mmproj_sibling else "mmproj-F16.gguf"
        mmproj_size = target_mmproj_sibling.size or 0 if target_mmproj_sibling else 0
        local_mmproj_path = MODELS_DIR / os.path.basename(target_mmproj)
        
        if not local_mmproj_path.exists() or (mmproj_size and local_mmproj_path.stat().st_size != mmproj_size):
            print(f"\n[Target Vision Projector]: {target_mmproj}")
            t0 = time.time()
            downloaded_mmproj = hf_hub_download(
                repo_id=REPO_ID,
                filename=target_mmproj,
                local_dir=str(MODELS_DIR),
                local_dir_use_symlinks=False,
            )
            elapsed = max(0.1, time.time() - t0)
            print(f"✓ Vision Projector ready at: {downloaded_mmproj} in {elapsed:.1f}s")
        else:
            print(f"✓ Vision Projector already up to date at: {local_mmproj_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--quant", default="Q4_K_XL", help="Quant name (e.g. Q4_K_XL, Q3_K_XL, Q6_K, Q6_K_XL)")
    parser.add_argument("--force", action="store_true", help="Force re-download even if local exists")
    parser.add_argument("--no-mmproj", action="store_true")
    args = parser.parse_args()

    check_and_download(quant=args.quant, include_mmproj=not args.no_mmproj, force=args.force)
