#!/usr/bin/env bash
# Run the context-matrix demo from any checkout location.
#
# It generates a matrix JSON with absolute paths derived from this script's
# location (the committed matrix_dual.json already uses /workspace paths for
# the task container), then invokes Pylint in context-matrix mode.
#
# Usage:
#   ./run_demo.sh                      # -j 2, json2, default checks
#   JOBS=1 ./run_demo.sh               # single worker
#   ./run_demo.sh --disable=all --enable=E0401,R0401   # focused checks
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MATRIX="$(mktemp "${TMPDIR:-/tmp}/context-matrix-demo.XXXXXX.json")"

python3 - "$SCRIPT_DIR" "$MATRIX" <<'PY'
import json
import sys

base, matrix_path = sys.argv[1], sys.argv[2]
matrix = {
    "full-deployment": {
        "roots": [f"{base}/demo/app", f"{base}/demo/deploy_full"],
        "files": [f"{base}/demo/app/main.py"],
    },
    "minimal-deployment": {
        "roots": [f"{base}/demo/app", f"{base}/demo/deploy_minimal"],
        "files": [f"{base}/demo/app/main.py"],
    },
}
with open(matrix_path, "w", encoding="utf-8") as handle:
    json.dump(matrix, handle, indent=2)
PY

JOBS="${JOBS:-2}"
exec pylint --context-matrix "$MATRIX" -j "$JOBS" -f json2 "$@"
