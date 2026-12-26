---
name: update-plan-from-data
description: >-
  Sync wall, door, window, floor, and live-measurement updates from data.json
  into plan.blend while preserving all furniture and scene objects, then reload
  the updated file in the live Blender window. Use when the user asks to
  "update plan from data", "update plan form data", refresh walls/floor from
  data.json, or re-import floorplan changes into the open Blender scene.
---

# Update Plan From Data

Safely updates the room geometry (walls, door/window openings, floor slab, and
live interior wall measurements) in `plan.blend` from `data.json` without
losing furniture, lights, cameras, materials, or viewport layout, and reloads
the updated scene directly in the live Blender window.

## Prerequisites

- The `blender-mcp_blender` MCP server must be connected to the live Blender
  window (listening on `localhost:9876`).
- Target files in the project root:
  - `data.json` (updated floorplanner.space JSON)
  - `plan.blend` (active Blender scene)
  - `homeplan_to_blend.py` (non-destructive updater)

## Steps

### 1. Check the Live Blender Scene

Call `blender-mcp_blender` → `execute_blender_code` to inspect the currently
open file path and verify it is `plan.blend`:

```python
import bpy
print("filepath:", bpy.data.filepath)
print("dirty:", bpy.data.is_dirty)
furn = bpy.data.collections.get("Furniture")
print("furniture_count:", len(furn.objects) if furn else 0)
```

- If `bpy.data.filepath` is empty (unsaved new file) or points to a different
  `.blend` file than the intended `plan.blend`, stop and confirm with the user
  before overwriting anything.

### 2. Save the Live Blender File

Before running the external updater script, save any unsaved furniture or
layout changes from the live Blender window to disk via
`blender-mcp_blender` → `execute_blender_code`:

```python
import bpy
bpy.ops.wm.save_mainfile()
print("Saved:", bpy.data.filepath)
```

### 3. Run the Floor-Plan Updater Script

Run the helper script [update_plan.sh](./scripts/update_plan.sh) from the
project root (it saves a safety backup `plan.blend.pre_update.bak` and runs
`homeplan_to_blend.py` in Blender background mode):

```bash
./.agents/skills/update-plan-from-data/scripts/update_plan.sh
```

- Optional arguments: pass a custom JSON path, target `.blend` path, or flags
  such as `--recenter` (e.g., `./.agents/skills/update-plan-from-data/scripts/update_plan.sh data.json plan.blend`).
- Confirm the command exits with code `0` and prints the summary of updated
  walls, doors, windows, and floor. If it fails, stop and report the error—do
  not reload the file.

### 4. Reload `plan.blend` in the Live Blender Window

Reload the updated file in place without disrupting the open multi-view layout
using `blender-mcp_blender` → `execute_blender_code`:

```python
import bpy
path = bpy.data.filepath
bpy.ops.wm.open_mainfile(filepath=path, load_ui=False)
for window in bpy.context.window_manager.windows:
    for area in window.screen.areas:
        if area.type == "VIEW_3D":
            area.tag_redraw()
print("Reloaded:", bpy.data.filepath)
```

### 5. Verify the Reloaded Scene

Call `blender-mcp_blender` → `get_scene_info` (with
`fields=["location", "size", "settings"]`) and confirm:

1. Updated `Wall_*`, `WindowGlass_*`, and `Floor` objects are present.
2. All `Furniture` objects (and cameras/lights) from Step 1 are still intact.
3. Report the updated counts (walls, doors, windows, floor, and preserved
   furniture) concisely to the user.
