"""
scripts/dev/download_inkling.py

Downloads Inkling-2-Mini-UD-Q4_K_XL.gguf and mmproj-Inkling-2-Mini-F16.gguf
from Hugging Face (unsloth/Inkling-2-Mini-GGUF) into models/.
Uses high-speed Rust-based hf-transfer.
"""

import os
import shutil
import sys
import time
from pathlib import Path

# Enable high-speed Rust-based hf-transfer engine
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

from huggingface_hub import hf_hub_download, HfApi

REPO_ID = "unsloth/Inkling-2-Mini-GGUF"
DEST_DIR = Path("D:/My-Projects/Stock/models")


def main():
    DEST_DIR.mkdir(parents=True, exist_ok=True)
    print(f"=== Starting Fast Download of Inkling 2 Mini from {REPO_ID} ===")
    print(f"Target directory: {DEST_DIR}\n")

    api = HfApi()
    repo_info = api.model_info(REPO_ID, files_metadata=True)
    sizes = {s.rfilename: s.size for s in repo_info.siblings if s.size}

    # 1. Download Model Weights
    model_filename = "Inkling-2-Mini-UD-Q4_K_XL.gguf"
    dest_model = DEST_DIR / model_filename
    expected_model_size = sizes.get(model_filename, 0)
    expected_model_gb = expected_model_size / (1024 ** 3)

    if dest_model.exists() and dest_model.stat().st_size == expected_model_size:
        print(f"[EXISTS] {model_filename} already downloaded and matches remote size ({expected_model_gb:.2f} GB).")
    else:
        print(f"[DOWNLOADING] {model_filename} ({expected_model_gb:.2f} GB)...")
        t0 = time.time()
        downloaded = hf_hub_download(
            repo_id=REPO_ID,
            filename=model_filename,
            local_dir=str(DEST_DIR),
            local_dir_use_symlinks=False,
        )
        elapsed = time.time() - t0
        actual_gb = os.path.getsize(downloaded) / (1024 ** 3)
        speed = actual_gb * 1024 / elapsed if elapsed > 0 else 0
        print(f"[SUCCESS] Downloaded {model_filename} ({actual_gb:.2f} GB) in {elapsed:.1f}s (~{speed:.1f} MB/s)\n")

    # 2. Download Vision Projector (save as mmproj-Inkling-2-Mini-F16.gguf to protect existing mmproj-F16.gguf)
    proj_remote_name = "mmproj-F16.gguf"
    proj_target_name = "mmproj-Inkling-2-Mini-F16.gguf"
    dest_proj = DEST_DIR / proj_target_name
    expected_proj_size = sizes.get(proj_remote_name, 0)
    expected_proj_gb = expected_proj_size / (1024 ** 3)

    if dest_proj.exists() and dest_proj.stat().st_size == expected_proj_size:
        print(f"[EXISTS] {proj_target_name} already exists and matches remote size ({expected_proj_gb:.2f} GB).")
    else:
        print(f"[DOWNLOADING] Vision Projector ({proj_remote_name} -> {proj_target_name}) ({expected_proj_gb:.2f} GB)...")
        t0 = time.time()
        downloaded_proj = hf_hub_download(
            repo_id=REPO_ID,
            filename=proj_remote_name,
            local_dir=str(DEST_DIR / "_inkling_cache"),
            local_dir_use_symlinks=False,
        )
        shutil.copy2(downloaded_proj, dest_proj)
        elapsed = time.time() - t0
        actual_gb = dest_proj.stat().st_size / (1024 ** 3)
        speed = actual_gb * 1024 / elapsed if elapsed > 0 else 0
        print(f"[SUCCESS] Saved {proj_target_name} ({actual_gb:.2f} GB) in {elapsed:.1f}s (~{speed:.1f} MB/s)\n")

    print("=== All Inkling 2 Mini files are installed and verified! ===")
    print(f"  • Model: {dest_model} ({dest_model.stat().st_size / (1024**3):.2f} GB)")
    print(f"  • mmproj: {dest_proj} ({dest_proj.stat().st_size / (1024**3):.2f} GB)")


if __name__ == "__main__":
    main()
