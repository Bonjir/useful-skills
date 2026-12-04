#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="$(readlink -f -- "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd -- "$(dirname -- "$SCRIPT_PATH")" && pwd)"

export PYTHONDONTWRITEBYTECODE=1
exec python3 "${SCRIPT_DIR}/codex_pilot.py" "$@"
