#!/usr/bin/env bash
set -euo pipefail

# Locate project root (3 levels up from .agents/skills/update-plan-from-data/scripts/)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/../../../.." && pwd)"

JSON_PATH="${1:-$PROJECT_DIR/data.json}"
BLEND_PATH="${2:-$PROJECT_DIR/plan.blend}"
shift $(( $# >= 2 ? 2 : $# ))

if [[ ! -f "$JSON_PATH" ]]; then
  echo "Error: JSON file not found: $JSON_PATH" >&2
  exit 1
fi

if [[ -f "$BLEND_PATH" ]]; then
  cp "$BLEND_PATH" "${BLEND_PATH}.pre_update.bak"
fi

exec "$PROJECT_DIR/blender-5.2.6-linux-x64/blender" \
  --background \
  --python-exit-code 1 \
  --python "$PROJECT_DIR/homeplan_to_blend.py" \
  -- "$JSON_PATH" "$BLEND_PATH" "$@"
