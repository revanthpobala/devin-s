import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src import config
from src.data.tv_scraper import profile_tv_session_state, signed_in_profiles, sync_session_to_signed_out

if __name__ == "__main__":
    src_arg = sys.argv[1] if len(sys.argv) > 1 else None
    source_dir = config.BASE_DIR / src_arg if src_arg else None
    if source_dir and profile_tv_session_state(source_dir) != "in":
        print(f"ERROR: '{src_arg}' is not signed in — pick a signed-in source.")
        sys.exit(1)
    if not src_arg and not signed_in_profiles():
        print("ERROR: No signed-in profile found to use as source. "
              "Log into TradingView manually on one profile, then rerun.")
        sys.exit(1)
    synced = sync_session_to_signed_out(source_dir)
    print(f"Synced session to: {synced}" if synced else "Nothing to sync.")
    print("\nAll profiles:")
    for prof in sorted(config.BASE_DIR.glob("tv_chrome_profile*")):
        if prof.is_dir():
            print(f"  {prof.name:22} : {profile_tv_session_state(prof)}")
