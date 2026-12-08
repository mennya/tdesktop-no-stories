import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
from fork_update_tools import counter_from_env, UpdateError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    kind = os.environ.get("BUILD_KIND", "production")
    if kind not in ("production", "verification"):
        sys.exit("Unknown BUILD_KIND.")
    features = os.environ.get("FORK_FEATURE_ACCEPTANCE", "false")
    if features not in ("true", "false") or (features == "true" and kind != "verification"):
        sys.exit("Feature acceptance is available only in an explicit verification build.")
    api_id = os.environ.get("TDESKTOP_API_ID", "")
    api_hash = os.environ.get("TDESKTOP_API_HASH", "")
    if kind == "production":
        if not re.fullmatch(r"[1-9][0-9]*", api_id):
            sys.exit("Production requires a valid TDESKTOP_API_ID repository secret.")
        if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
            sys.exit("Production requires a valid TDESKTOP_API_HASH repository secret.")
        if api_id == "17349":
            sys.exit("Test credentials are not allowed in a production build.")
    try:
        counter = counter_from_env()
    except UpdateError as error:
        sys.exit(str(error))
    print("Build kind:", kind)
    print("Fork build:", counter)
    if args.validate_only:
        return
    root = Path(__file__).resolve().parents[3]
    cache = root / "out" / "fork-api-cache.cmake"
    cache.parent.mkdir(exist_ok=True)
    try:
        if kind == "production":
            contents = (
                'set(TDESKTOP_API_TEST OFF CACHE BOOL "" FORCE)\n'
                f'set(TDESKTOP_API_ID "{api_id}" CACHE STRING "" FORCE)\n'
                f'set(TDESKTOP_API_HASH "{api_hash}" CACHE STRING "" FORCE)\n'
            )
        else:
            contents = 'set(TDESKTOP_API_TEST ON CACHE BOOL "" FORCE)\n'
        cache.write_text(contents, encoding="utf-8")
        subprocess.run([
            sys.executable, str(root / "Telegram" / "configure.py"),
            "-G", "Ninja Multi-Config", "-C", str(cache),
            "-DCMAKE_CONFIGURATION_TYPES=Release",
            "-DCMAKE_OBJECT_PATH_MAX=220",
            "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
            "-DCMAKE_COMPILE_WARNING_AS_ERROR=ON",
            "-DCMAKE_MSVC_DEBUG_INFORMATION_FORMAT=",
            "-DDESKTOP_APP_DISABLE_AUTOUPDATE=OFF",
            "-DTDESKTOP_FORK_AUTOUPDATE=ON",
            f"-DTDESKTOP_FORK_BUILD_COUNTER={counter}",
            "-DTDESKTOP_BUILD_UPDATE_TESTS=ON",
            "-DDESKTOP_APP_DISABLE_CRASH_REPORTS=ON",
            "-DTDESKTOP_RELEASE_TEST_HARNESS=" + ("ON" if features == "true" else "OFF"),
            "-DTDESKTOP_FORK_FEATURE_ACCEPTANCE=" + ("ON" if features == "true" else "OFF"),
            *(["-DDESKTOP_APP_ENABLE_LTO=OFF"] if features == "true" else []),
        ], cwd=root / "Telegram", check=True)
    finally:
        cache.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
