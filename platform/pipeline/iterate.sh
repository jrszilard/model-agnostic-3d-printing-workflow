#!/usr/bin/env bash
# iterate.sh — thin wrapper for platform/pipeline/iterate.py.
# Usage: iterate.sh <part_dir> [--lock-spec|--unlock-spec|--check-lock|--no-render|--json]
set -euo pipefail
HERE=$(dirname "$(readlink -f "$0")")
exec python3 "$HERE/iterate.py" "$@"
