"""Opt-in local env wrapper; values never enter command-line arguments or output.

Example: python -m scripts.local_env -m scripts.leads check
The app itself continues to use process environment on production.
"""
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def environment(path=None, parent=None):
    values = dict(os.environ if parent is None else parent)
    source = path or ROOT / ".env.local"
    for line in source.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", key):
            raise ValueError("Invalid local environment format; values omitted")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values.setdefault(key, value)
    return values


def main():
    args = sys.argv[1:]
    if not args:
        raise SystemExit("Usage: python -m scripts.local_env -m scripts.leads check")
    try:
        values = environment()
    except (OSError, ValueError):
        raise SystemExit("Could not load local environment; values omitted") from None
    raise SystemExit(subprocess.call([sys.executable, *args], env=values))


if __name__ == "__main__":
    main()
