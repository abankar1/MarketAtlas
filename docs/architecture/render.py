"""
Render research-mode-architecture.html to a 16x9 PNG with headless Chrome.

    python docs/architecture/render.py            # 3840x2160 (2x)
    python docs/architecture/render.py --scale 1  # 1920x1080

Needs Google Chrome (or set CHROME to another Chromium binary) and network
access for the IBM Plex fonts.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "research-mode-architecture.html"
OUT = HERE / "research-mode-architecture-16x9.png"
_CANDIDATES = [
    os.environ.get("CHROME", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "google-chrome", "chromium", "chromium-browser",
]


def chrome() -> str:
    for c in _CANDIDATES:
        if c and (Path(c).exists() or shutil.which(c)):
            return c
    raise SystemExit("Chrome not found: set CHROME to a Chromium binary.")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", type=float, default=2.0)
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as profile:
        subprocess.run([
            chrome(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
            f"--user-data-dir={profile}", "--window-size=1920,1080",
            f"--force-device-scale-factor={args.scale}",
            "--virtual-time-budget=8000", f"--screenshot={OUT}", SRC.as_uri(),
        ], check=True, capture_output=True)
    print(OUT)


if __name__ == "__main__":
    main()
