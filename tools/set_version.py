# -*- coding: utf-8 -*-
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VERSION_FILE = os.path.join(REPO, "VERSION")


def _read_current() -> str:
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return "1.0.0"


def _normalize(v: str) -> tuple[str, tuple[int, int, int, int]]:
    v = v.strip().lstrip("vV").strip()
    if not re.fullmatch(r"\d+(\.\d+){0,3}", v):
        raise SystemExit(f"плохая версия: {v!r} (нужно вида 1.0.0)")
    parts = [int(x) for x in v.split(".")]
    while len(parts) < 4:
        parts.append(0)
    parts = parts[:4]
    canonical = ".".join(str(x) for x in parts[:3])
    return canonical, (parts[0], parts[1], parts[2], parts[3])


def main() -> None:
    raw = sys.argv[1] if len(sys.argv) > 1 else _read_current()
    canonical, quad = _normalize(raw)
    with open(VERSION_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(canonical + "\n")
    print(f"VERSION={canonical}  quad={quad}")
    print(f"  -> {VERSION_FILE}")
    print("SET_VERSION_OK")


if __name__ == "__main__":
    main()
