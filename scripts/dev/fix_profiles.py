import shutil
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import config
from src.data.tv_scraper import profile_tv_session_state, signed_in_profiles

ALL_PROFILES = [
    "tv_chrome_profile_1",
    "tv_chrome_profile_2",
    "tv_chrome_profile_3",
    "tv_chrome_profile_4",
    "tv_chrome_profile_5",
    "tv_chrome_profile",
]


def clear_locks(ud: Path):
    if ud.exists():
        for it in ud.rglob("*"):
            if it.is_file() and (
                it.name.upper() in ("SINGLETONLOCK", "SINGLETONCOOKIE", "SINGLETONSOCKET", "LOCKFILE", "LOCK")
                or "_kilo_job.lock" in it.name.lower()
            ):
                try:
                    it.unlink()
                except Exception:
                    pass


def sync_profiles(source_profile: str = None):
    # Auto-detect signed in source if not specified
    if not source_profile:
        signed = signed_in_profiles()
        if not signed:
            # Check base profile as well
            if profile_tv_session_state(config.BASE_DIR / "tv_chrome_profile") == "in":
                source_profile = "tv_chrome_profile"
            else:
                print("ERROR: No signed-in profile found to use as source.")
                sys.exit(1)
        else:
            source_profile = signed[0]

    src_p = config.BASE_DIR / source_profile
    print(f"Using '{source_profile}' as authoritative source profile.")

    c_src = src_p / "Default" / "Network" / "Cookies"
    if not c_src.exists():
        print(f"ERROR: Cookies file not found at {c_src}")
        sys.exit(1)

    for dst_name in ALL_PROFILES:
        if dst_name == source_profile:
            continue
        dst_p = config.BASE_DIR / dst_name
        if not dst_p.exists():
            continue

        print(f"Syncing state to {dst_name}...")
        clear_locks(dst_p)

        # 0. Local State (contains the DPAPI master key for cookie encryption)
        ls_src = src_p / "Local State"
        ls_dst = dst_p / "Local State"
        if ls_src.exists():
            shutil.copy2(ls_src, ls_dst)

        # 1. Cookies & Network State
        c_dst = dst_p / "Default" / "Network" / "Cookies"
        c_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(c_src, c_dst)

        for suffix in ("-wal", "-journal", "-shm"):
            side_dst = c_dst.with_name(c_dst.name + suffix)
            if side_dst.exists():
                try:
                    side_dst.unlink()
                except Exception:
                    pass
            side_src = c_src.with_name(c_src.name + suffix)
            if side_src.exists():
                shutil.copy2(side_src, side_dst)

        net_src = src_p / "Default" / "Network"
        net_dst = dst_p / "Default" / "Network"
        for net_file in ("Network Persistent State", "TransportSecurity"):
            nf_src = net_src / net_file
            if nf_src.exists():
                try:
                    shutil.copy2(nf_src, net_dst / net_file)
                except Exception:
                    pass

        # 2. LevelDB storage folders (Local Storage, IndexedDB, Session Storage)
        for folder_name in ("Local Storage", "IndexedDB", "Session Storage"):
            s_dir = src_p / "Default" / folder_name
            d_dir = dst_p / "Default" / folder_name
            if s_dir.exists():
                d_dir.mkdir(parents=True, exist_ok=True)
                for item in s_dir.rglob("*"):
                    rel = item.relative_to(s_dir)
                    target = d_dir / rel
                    if item.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif item.is_file():
                        try:
                            shutil.copy2(item, target)
                        except Exception:
                            pass

        # 3. Preferences
        for pref in ("Preferences", "Secure Preferences"):
            s_file = src_p / "Default" / pref
            d_file = dst_p / "Default" / pref
            if s_file.exists():
                shutil.copy2(s_file, d_file)

        clear_locks(dst_p)
        print(f"  -> {dst_name}: session state is now '{profile_tv_session_state(dst_p)}'")

    print("\nSync complete! All profiles verified:")
    for prof in sorted(config.BASE_DIR.glob("tv_chrome_profile*")):
        if prof.is_dir():
            print(f"  {prof.name:22} : {profile_tv_session_state(prof)}")


if __name__ == "__main__":
    src_arg = sys.argv[1] if len(sys.argv) > 1 else None
    sync_profiles(src_arg)

