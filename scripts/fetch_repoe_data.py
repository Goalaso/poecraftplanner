#!/usr/bin/env python3
"""Pull the RePoE (poe1 fork) data files this planner depends on.

Source: https://github.com/repoe-fork/repoe-fork.github.io (poe1 export)
Re-run this after each league/patch — RePoE data is static between pulls,
never fetched per-request.
"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

RAW_BASE = "https://raw.githubusercontent.com/repoe-fork/repoe-fork.github.io/master"
DATA_FILES = [
    "data/mods.json",
    "data/essences.json",
    "data/fossils.json",
    "data/crafting_bench_options.json",
    "data/base_items.json",
]
VERSION_FILES = ["version.txt", "exported-version.txt"]

OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "repoe"


def fetch(path: str) -> bytes:
    url = f"{RAW_BASE}/{path}"
    with urllib.request.urlopen(url) as resp:
        return resp.read()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for rel_path in DATA_FILES:
        name = Path(rel_path).name
        dest = OUT_DIR / name
        print(f"Fetching {rel_path} -> {dest}")
        raw = fetch(rel_path)
        # Round-trip through json.loads to fail fast on truncated/bad downloads.
        json.loads(raw)
        dest.write_bytes(raw)
        print(f"  {len(raw):,} bytes")

    version = fetch("version.txt").decode().strip()
    (OUT_DIR / "VERSION").write_text(version + "\n")
    print(f"Game version: {version}")


if __name__ == "__main__":
    main()
