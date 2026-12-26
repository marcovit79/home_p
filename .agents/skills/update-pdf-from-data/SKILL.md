---
name: update-pdf-from-data
description: >-
  Regenerate the floorplanner.space-style vector floor plan PDF (plan.pdf) from
  data.json by executing run_pdf_docker.sh inside the Python 3.12 Docker
  container, then visually verify the output PDF. Use when the user asks to
  "update PDF from data", "update pdf from data", regenerate plan.pdf, or
  export data.json to PDF.
---

# Update PDF From Data

Regenerates `plan.pdf` (or a user-specified PDF output) from `data.json` in the
clean 2D `floorplanner.space` vector style using the reproducible Python 3.12 +
ReportLab Docker container (`run_pdf_docker.sh`), then visually verifies the
rendered page.

## Prerequisites

- Docker daemon running on the host.
- Project root files present:
  - `data.json` (source floorplanner.space `.homeplan.json`)
  - `homeplan_to_pdf.py` (vector PDF generator)
  - `Dockerfile.pdf` (`python:3.12-slim` + `reportlab`)
  - `run_pdf_docker.sh` (executable Docker runner)

## Steps

### 1. Run the Docker PDF Generator

Execute `./run_pdf_docker.sh` from the project root. Pass any user-requested
options (default with no arguments maps `data.json` → `plan.pdf`):

```bash
./run_pdf_docker.sh
```

Common option examples:

```bash
./run_pdf_docker.sh data.json plan.pdf --scale 100
./run_pdf_docker.sh data.json plan_a3.pdf --paper A3 --scale 50 --title "Casa — Piano Terra"
./run_pdf_docker.sh data.json plan_mono.pdf --style mono --no-grid
./run_pdf_docker.sh --rebuild data.json plan.pdf
```

- Always attempt the command inside the standard sandbox first. If Docker
  cannot connect to `/var/run/docker.sock` inside the sandbox, retry the exact
  `./run_pdf_docker.sh ...` command by itself with `BypassSandbox: true` (using
  the same `toolSummary`).
- Confirm the command exits with code `0` and prints the generated PDF summary
  (paper size, scale, room/wall/door/window counts, and net m²). If it fails,
  stop and report the error.

### 2. Visually Verify the Generated PDF

Inspect page 1 of the generated PDF using `read_file` with:

- `DocumentOptions.ContentLayers`: `["page_image"]`
- `DocumentOptions.StartPage`: `1`
- `DocumentOptions.EndPage`: `1`
- `DocumentOptions.MediaResolution`: `"high"`

Confirm that walls, doors, windows, room names, centimeter dimensions, and the
footer scale bar / room schedule are crisp and free of overlaps.

### 3. Report Result

Reply concisely with a clickable `file://` link to the updated PDF along with
the scale, paper size, element counts, and total net interior/outdoor area.
