"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json."""

import shutil
from pathlib import Path


def main():
    src = Path("/bot/PREDICTED.json")
    if not src.exists():
        src = Path(__file__).resolve().parent / "PREDICTED.json"
    dst = Path("/output/PREDICTED.json")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    print(f"copied {src} -> {dst} ({dst.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
