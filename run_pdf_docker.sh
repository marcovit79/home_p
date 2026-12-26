#!/usr/bin/env bash
set -euo pipefail

# Run homeplan_to_pdf.py inside a reproducible Python 3.12 Docker container.
#
# Usage:
#   ./run_pdf_docker.sh                         # defaults to: data.json plan.pdf
#   ./run_pdf_docker.sh data.json out.pdf --paper A3 --scale 50
#   ./run_pdf_docker.sh --rebuild data.json plan.pdf

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_NAME="homeplan-pdf:py312"
DOCKERFILE="$SCRIPT_DIR/Dockerfile.pdf"

REBUILD=0
ARGS=()
for arg in "$@"; do
    if [[ "$arg" == "--rebuild" ]]; then
        REBUILD=1
    else
        ARGS+=("$arg")
    fi
done

if ! command -v docker >/dev/null 2>&1; then
    echo "Error: 'docker' command not found. Please install Docker first." >&2
    exit 1
fi

# Build the lightweight Python 3.12 + ReportLab image once (0-byte build context)
if [[ "$REBUILD" -eq 1 ]] || ! docker image inspect "$IMAGE_NAME" >/dev/null 2>&1; then
    echo "Building Docker image $IMAGE_NAME (python:3.12-slim + reportlab)..."
    docker build -t "$IMAGE_NAME" - < "$DOCKERFILE"
fi

# Default to data.json -> plan.pdf when invoked with no arguments
if [[ ${#ARGS[@]} -eq 0 ]]; then
    ARGS=("data.json" "plan.pdf")
fi

# Run as current UID:GID so generated PDFs are owned by you (not root)
exec docker run --rm \
    --user "$(id -u):$(id -g)" \
    -v "$SCRIPT_DIR:/work" \
    -w /work \
    "$IMAGE_NAME" \
    "${ARGS[@]}"
