#!/usr/bin/env python3
"""Regenerate ``pinned-manifest.json`` from the reviewed plugin files.

This helper is only a convenience for the example.  In CI the manifest is the
reviewed artifact: every ``path`` must be absolute and every ``sha256`` must
match the raw plugin bytes.  Run with the project interpreter, for example::

    python examples/pinned_plugins/build_manifest.py

The generated manifest uses each plugin file stem as its JSON key (a single
Python identifier that is not a keyword).
"""

from __future__ import annotations

import hashlib
import json
import keyword
from pathlib import Path

EXAMPLE_DIR = Path(__file__).resolve().parent
PLUGINS_DIR = EXAMPLE_DIR / "plugins"
MANIFEST = EXAMPLE_DIR / "pinned-manifest.json"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    entries: dict[str, dict[str, str]] = {}
    for plugin_path in sorted(PLUGINS_DIR.glob("*.py")):
        key = plugin_path.stem
        if not key.isidentifier() or keyword.iskeyword(key):
            raise SystemExit(f"Plugin file stem {key!r} is not a valid manifest key.")
        entries[key] = {
            "path": str(plugin_path.resolve()),
            "sha256": sha256_file(plugin_path),
        }
    if not entries:
        raise SystemExit(f"No .py plugins found in {PLUGINS_DIR}")
    MANIFEST.write_text(
        json.dumps(entries, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Wrote {MANIFEST} with {len(entries)} plugin(s).")


if __name__ == "__main__":
    main()
