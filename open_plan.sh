#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/blender-5.2.6-linux-x64/blender" "$SCRIPT_DIR/plan.blend" "$@"
