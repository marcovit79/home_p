#!/usr/bin/env python3
"""
Convert a floorplanner.space (.homeplan.json) file into a 3D Blender (.blend) file,
or non-destructively update the walls, openings, floor slab, and room measurements
inside an existing .blend file without touching furniture, cameras, lights,
materials, or workspace layouts.

Usage:
    blender --background --python homeplan_to_blend.py -- <input.json> [output.blend] [--fresh] [--recenter] [--no-floor]

Options:
    --fresh     Ignore any existing output.blend and build a brand-new file from scratch.
    --recenter  Recompute the room (0, 0) center from the JSON instead of preserving
                the existing plan's origin (useful if you want to re-center everything).
    --no-floor  Skip generating/updating the Floor slab mesh.
"""

import argparse
import json
import math
import sys
from pathlib import Path

import bmesh
import bpy


GENERATED_PROP = "homeplan_generated"
ORIGIN_PROP = "homeplan_origin_mm"
GENERATED_PREFIXES = ("Wall_", "WindowGlass_", "DoorCutter_", "WindowCutter_")
GENERATED_EXACT_NAMES = {"Floor"}


def parse_args() -> argparse.Namespace:
    if "--" not in sys.argv:
        print(
            "Usage: blender --background --python homeplan_to_blend.py -- "
            "<input.json> [output.blend] [--fresh] [--recenter] [--no-floor]"
        )
        sys.exit(1)

    raw_args = sys.argv[sys.argv.index("--") + 1 :]
    parser = argparse.ArgumentParser(
        prog="homeplan_to_blend.py",
        description="Build or update a floor plan in a Blender file without touching furniture.",
    )
    parser.add_argument("input_json", help="Path to the .homeplan.json file")
    parser.add_argument(
        "output_blend",
        nargs="?",
        default=None,
        help="Path to the target .blend file (defaults to <input>.blend)",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Create a new .blend file from scratch instead of updating an existing one",
    )
    parser.add_argument(
        "--recenter",
        action="store_true",
        help="Recompute the room origin from JSON bounds instead of keeping the saved origin",
    )
    parser.add_argument(
        "--no-floor",
        action="store_true",
        help="Do not generate or update the Floor slab mesh",
    )
    args = parser.parse_args(raw_args)

    args.input_path = Path(args.input_json).resolve()
    args.output_path = (
        Path(args.output_blend).resolve()
        if args.output_blend
        else args.input_path.with_suffix(".blend")
    )
    return args


def load_homeplan(filepath: Path) -> dict:
    with filepath.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != "homeplan" or "doc" not in data:
        raise ValueError("File does not appear to be a valid floorplanner.space 'homeplan' JSON.")
    return data["doc"]


def create_box(
    name: str,
    size: tuple[float, float, float],
    location: tuple[float, float, float],
    rotation_z: float,
    collection: bpy.types.Collection,
) -> bpy.types.Object:
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    collection.objects.link(obj)

    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    bmesh.ops.scale(bm, vec=size, verts=bm.verts)
    bm.to_mesh(mesh)
    bm.free()

    obj.location = location
    obj.rotation_euler = (0.0, 0.0, rotation_z)
    obj[GENERATED_PROP] = True
    return obj


def apply_boolean_cut(wall_obj: bpy.types.Object, cutter_obj: bpy.types.Object) -> None:
    mod = wall_obj.modifiers.new(name="CutOpening", type="BOOLEAN")
    mod.operation = "DIFFERENCE"
    mod.object = cutter_obj

    bpy.context.view_layer.objects.active = wall_obj
    wall_obj.select_set(True)
    bpy.ops.object.modifier_apply(modifier=mod.name)
    wall_obj.select_set(False)

    cutter_mesh = cutter_obj.data
    bpy.data.objects.remove(cutter_obj, do_unlink=True)
    if cutter_mesh and cutter_mesh.users == 0:
        bpy.data.meshes.remove(cutter_mesh)


def get_or_create_material(
    name: str,
    base_color: tuple[float, float, float, float],
    roughness: float,
    transmission: float | None = None,
) -> bpy.types.Material:
    existing = bpy.data.materials.get(name)
    if existing is not None:
        return existing

    mat = bpy.data.materials.new(name=name)
    if mat.node_tree is None:
        mat.use_nodes = True
    bsdf = next(
        (n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"),
        None,
    )
    if bsdf is not None:
        bsdf.inputs["Base Color"].default_value = base_color
        bsdf.inputs["Roughness"].default_value = roughness
        if transmission is not None and "Transmission Weight" in bsdf.inputs:
            bsdf.inputs["Transmission Weight"].default_value = transmission
    return mat


def _is_generated_plan_object(obj: bpy.types.Object) -> bool:
    if obj.get(GENERATED_PROP, False):
        return True
    if obj.name in GENERATED_EXACT_NAMES:
        return True
    return obj.name.startswith(GENERATED_PREFIXES)


def _clear_generated_objects(plan_col: bpy.types.Collection, include_floor: bool) -> int:
    """Remove only generated floor-plan objects inside FloorPlan, leaving user objects untouched."""
    to_remove = []
    for obj in list(plan_col.objects):
        if obj.name == "Floor" and not include_floor:
            continue
        if _is_generated_plan_object(obj):
            to_remove.append(obj)

    removed_meshes = []
    for obj in to_remove:
        if obj.type == "MESH" and obj.data is not None:
            removed_meshes.append(obj.data)
        bpy.data.objects.remove(obj, do_unlink=True)

    for mesh in removed_meshes:
        if mesh.users == 0:
            bpy.data.meshes.remove(mesh)

    return len(to_remove)


def _trace_primary_loop(
    nodes_m: dict[str, tuple[float, float]],
    wall_edges: list[tuple[str, str, float]],
) -> tuple[list[tuple[float, float]], list[float]] | None:
    """
    Trace the main closed perimeter wall loop from wall edges and orient it
    counter-clockwise (CCW) so inward normals always point into the room.
    Returns (loop_points_m, edge_thicknesses_m) or None if no closed loop exists.
    """
    adj: dict[str, list[tuple[str, float]]] = {}
    for u, v, t in wall_edges:
        adj.setdefault(u, []).append((v, t))
        adj.setdefault(v, []).append((u, t))

    if not adj:
        return None

    # Prefer starting from a degree-2 corner
    start_candidates = [nid for nid, nbrs in adj.items() if len(nbrs) == 2]
    if not start_candidates:
        return None

    visited_edges: set[tuple[str, str]] = set()
    best_loop: tuple[list[tuple[float, float]], list[float]] | None = None
    best_area = -1.0

    for start in start_candidates:
        for first_next, first_t in adj[start]:
            edge_key = (min(start, first_next), max(start, first_next))
            if edge_key in visited_edges:
                continue

            node_seq = [start]
            thick_seq = [first_t]
            prev = start
            curr = first_next
            closed = False

            for _ in range(len(wall_edges) + 2):
                if curr == start:
                    closed = True
                    break
                if curr in node_seq:
                    break
                node_seq.append(curr)
                nbrs = adj.get(curr, [])
                next_step = None
                for nxt, t in nbrs:
                    if nxt != prev:
                        next_step = (nxt, t)
                        break
                if next_step is None:
                    break
                prev, curr = curr, next_step[0]
                thick_seq.append(next_step[1])

            if closed and len(node_seq) >= 3:
                for i in range(len(node_seq)):
                    a = node_seq[i]
                    b = node_seq[(i + 1) % len(node_seq)]
                    visited_edges.add((min(a, b), max(a, b)))

                pts = [nodes_m[nid] for nid in node_seq]
                area2 = sum(
                    pts[i][0] * pts[(i + 1) % len(pts)][1]
                    - pts[(i + 1) % len(pts)][0] * pts[i][1]
                    for i in range(len(pts))
                )
                abs_area = abs(area2) * 0.5
                if abs_area > best_area:
                    best_area = abs_area
                    if area2 < 0:
                        # Reverse vertex order and align per-edge thicknesses to reversed edges
                        pts = list(reversed(pts))
                        thick_seq = list(reversed(thick_seq))
                        # Edge i now goes from pts[i] to pts[(i+1)%n], which was the previous edge
                        thick_seq = [thick_seq[-1]] + thick_seq[:-1]
                    best_loop = (pts, thick_seq)

    return best_loop


def _intersect_2d_lines(
    p1: tuple[float, float],
    d1: tuple[float, float],
    p2: tuple[float, float],
    d2: tuple[float, float],
) -> tuple[float, float] | None:
    det = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(det) < 1e-8:
        return None
    rx = p2[0] - p1[0]
    ry = p2[1] - p1[1]
    t = (rx * d2[1] - ry * d2[0]) / det
    return (p1[0] + t * d1[0], p1[1] + t * d1[1])


def _compute_inner_wall_segments(
    pts: list[tuple[float, float]],
    thicknesses: list[float],
    z: float = 0.02,
) -> list[list[float]]:
    """Offset each CCW room edge inward by half its wall thickness and intersect adjacent faces."""
    n = len(pts)
    offset_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for i in range(n):
        p1 = pts[i]
        p2 = pts[(i + 1) % n]
        dx = p2[0] - p1[0]
        dy = p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 1e-8:
            offset_lines.append((p1, (1.0, 0.0)))
            continue
        ux, uy = dx / length, dy / length
        # Inward normal for CCW polygon
        nx, ny = -uy, ux
        half_t = thicknesses[i] * 0.5
        q = (p1[0] + nx * half_t, p1[1] + ny * half_t)
        offset_lines.append((q, (ux, uy)))

    inner_corners: list[tuple[float, float]] = []
    for i in range(n):
        q_prev, d_prev = offset_lines[(i - 1) % n]
        q_curr, d_curr = offset_lines[i]
        hit = _intersect_2d_lines(q_prev, d_prev, q_curr, d_curr)
        inner_corners.append(hit if hit is not None else q_curr)

    segments: list[list[float]] = []
    for i in range(n):
        a = inner_corners[i]
        b = inner_corners[(i + 1) % n]
        segments.append([a[0], a[1], z, b[0], b[1], z])
    return segments


def _create_floor_slab(
    pts: list[tuple[float, float]],
    elevation_m: float,
    plan_col: bpy.types.Collection,
) -> bpy.types.Object:
    """Create a 5 cm thick floor slab whose top surface sits strictly at elevation_m."""
    mesh = bpy.data.meshes.new("Floor")
    bm = bmesh.new()

    top_verts = [bm.verts.new((x, y, elevation_m)) for x, y in pts]
    bot_verts = [bm.verts.new((x, y, elevation_m - 0.05)) for x, y in pts]

    bm.faces.new(top_verts)
    bm.faces.new(list(reversed(bot_verts)))
    n = len(top_verts)
    for i in range(n):
        j = (i + 1) % n
        bm.faces.new([bot_verts[i], bot_verts[j], top_verts[j], top_verts[i]])

    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    bm.to_mesh(mesh)
    bm.free()

    floor_obj = bpy.data.objects.new("Floor", mesh)
    plan_col.objects.link(floor_obj)
    floor_obj[GENERATED_PROP] = True

    floor_mat = get_or_create_material(
        "FloorMaterial",
        base_color=(0.76, 0.72, 0.64, 1.0),
        roughness=0.65,
    )
    floor_obj.data.materials.append(floor_mat)
    floor_obj.color = (0.76, 0.72, 0.64, 1.0)
    return floor_obj


def update_floorplan(
    doc: dict,
    *,
    is_fresh: bool,
    recenter: bool = False,
    build_floor: bool = True,
) -> dict[str, int]:
    scene = bpy.context.scene
    view_layer = bpy.context.view_layer

    # Save user state as plain names (avoid stale RNA refs after object removal)
    prev_active_obj = view_layer.objects.active
    prev_active_name = prev_active_obj.name if prev_active_obj else None
    prev_selected_names = [o.name for o in bpy.context.selected_objects]
    prev_active_lc_name = (
        view_layer.active_layer_collection.collection.name
        if view_layer.active_layer_collection
        else None
    )
    prev_mode = prev_active_obj.mode if prev_active_obj else "OBJECT"

    if prev_active_obj and prev_mode != "OBJECT":
        bpy.ops.object.mode_set(mode="OBJECT")

    # Ensure FloorPlan collection exists
    plan_col = bpy.data.collections.get("FloorPlan")
    if plan_col is None:
        plan_col = bpy.data.collections.new("FloorPlan")
        scene.collection.children.link(plan_col)

    # Remember lock/visibility states so we can restore them after editing
    prev_col_hide_select = plan_col.hide_select
    prev_col_hide_viewport = plan_col.hide_viewport
    plan_col.hide_select = False
    plan_col.hide_viewport = False

    # Ensure Furniture collection exists on fresh builds (never touch existing Furniture)
    furn_col = bpy.data.collections.get("Furniture")
    if is_fresh:
        scene.unit_settings.system = "METRIC"
        scene.unit_settings.length_unit = "CENTIMETERS"
        scene.unit_settings.scale_length = 1.0
        scene["room_layout_pending"] = True
        if furn_col is None:
            furn_col = bpy.data.collections.new("Furniture")
            scene.collection.children.link(furn_col)

    # Clear selection before running boolean modifier ops
    for obj in list(bpy.context.selected_objects):
        obj.select_set(False)

    # Remove ONLY previously generated walls/windows/(floor) in FloorPlan
    removed_count = _clear_generated_objects(plan_col, include_floor=build_floor)

    levels = doc.get("levels", {})
    entities = doc.get("entities", {})

    nodes = {
        eid: e["props"]["position"]
        for eid, e in entities.items()
        if e.get("type") == "wallNode"
    }
    walls = {
        eid: e
        for eid, e in entities.items()
        if e.get("type") == "wall"
    }
    doors = [e for e in entities.values() if e.get("type") == "door"]
    windows = [e for e in entities.values() if e.get("type") == "window"]

    if not nodes or not walls:
        raise ValueError("No wall nodes or walls found in the plan.")

    # Preserve existing origin so moving one wall never shifts furniture relative to other walls
    saved_origin = plan_col.get(ORIGIN_PROP)
    if saved_origin is not None and len(saved_origin) == 2 and not recenter and not is_fresh:
        cx, cy = float(saved_origin[0]), float(saved_origin[1])
    else:
        xs = [p["x"] for p in nodes.values()]
        ys = [p["y"] for p in nodes.values()]
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
    plan_col[ORIGIN_PROP] = [cx, cy]

    def to_m(val_mm: float) -> float:
        return val_mm / 1000.0

    def pt_to_m(p: dict) -> tuple[float, float]:
        return (to_m(p["x"] - cx), to_m(p["y"] - cy))

    nodes_m = {nid: pt_to_m(pos) for nid, pos in nodes.items()}

    # 1. Create walls
    wall_objects: dict[str, bpy.types.Object] = {}
    wall_meta: dict[str, dict] = {}
    wall_edges: list[tuple[str, str, float]] = []
    min_elevation_m = 0.0
    elevations: list[float] = []

    for i, (wid, entity) in enumerate(walls.items(), start=1):
        props = entity["props"]
        level = levels.get(entity.get("levelId"), {})
        elevation_m = to_m(level.get("elevation", 0.0))
        elevations.append(elevation_m)

        start_id = props["start"]
        end_id = props["end"]
        p1 = nodes_m[start_id]
        p2 = nodes_m[end_id]
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        length_m = math.hypot(dx, dy)
        if length_m == 0:
            continue

        thickness_m = to_m(props.get("thickness", 300.0))
        height_m = to_m(props.get("height", level.get("height", 2700.0)))
        angle = math.atan2(dy, dx)

        mid_x = (p1[0] + p2[0]) / 2.0
        mid_y = (p1[1] + p2[1]) / 2.0
        mid_z = elevation_m + height_m / 2.0

        # Extend length by thickness so corners overlap cleanly without gaps
        wall_obj = create_box(
            name=f"Wall_{i:02d}",
            size=(length_m + thickness_m, thickness_m, height_m),
            location=(mid_x, mid_y, mid_z),
            rotation_z=angle,
            collection=plan_col,
        )
        wall_obj.color = (0.87, 0.87, 0.85, 1.0)

        wall_objects[wid] = wall_obj
        wall_meta[wid] = {
            "p1": p1,
            "u": (dx / length_m, dy / length_m),
            "angle": angle,
            "thickness": thickness_m,
            "elevation": elevation_m,
        }
        wall_edges.append((start_id, end_id, thickness_m))

    if elevations:
        min_elevation_m = min(elevations)

    # 2. Cut door openings
    door_count = 0
    for i, entity in enumerate(doors, start=1):
        props = entity["props"]
        wid = props["wallId"]
        if wid not in wall_objects:
            continue

        meta = wall_meta[wid]
        offset_m = to_m(props["offset"])
        width_m = to_m(props["width"])
        height_m = to_m(props.get("height", 2100.0))

        ux, uy = meta["u"]
        ox = meta["p1"][0] + ux * offset_m
        oy = meta["p1"][1] + uy * offset_m
        oz = meta["elevation"] + height_m / 2.0

        cutter = create_box(
            name=f"DoorCutter_{i:02d}",
            size=(width_m, meta["thickness"] + 0.1, height_m + 0.02),
            location=(ox, oy, oz),
            rotation_z=meta["angle"],
            collection=plan_col,
        )
        apply_boolean_cut(wall_objects[wid], cutter)
        door_count += 1

    # 3. Cut window openings and add simple glass panes
    glass_mat = get_or_create_material(
        "WindowGlass",
        base_color=(0.7, 0.85, 0.95, 1.0),
        roughness=0.05,
        transmission=0.85,
    )

    window_count = 0
    for i, entity in enumerate(windows, start=1):
        props = entity["props"]
        wid = props["wallId"]
        if wid not in wall_objects:
            continue

        meta = wall_meta[wid]
        offset_m = to_m(props["offset"])
        width_m = to_m(props["width"])
        height_m = to_m(props.get("height", 1200.0))
        sill_m = to_m(props.get("sill", 900.0))

        ux, uy = meta["u"]
        ox = meta["p1"][0] + ux * offset_m
        oy = meta["p1"][1] + uy * offset_m
        oz = meta["elevation"] + sill_m + height_m / 2.0

        cutter = create_box(
            name=f"WindowCutter_{i:02d}",
            size=(width_m, meta["thickness"] + 0.1, height_m),
            location=(ox, oy, oz),
            rotation_z=meta["angle"],
            collection=plan_col,
        )
        apply_boolean_cut(wall_objects[wid], cutter)

        glass = create_box(
            name=f"WindowGlass_{i:02d}",
            size=(width_m, 0.02, height_m),
            location=(ox, oy, oz),
            rotation_z=meta["angle"],
            collection=plan_col,
        )
        glass.data.materials.append(glass_mat)
        glass.color = (0.50, 0.78, 0.96, 0.45)
        window_count += 1

    # 4. Update Floor slab & interior wall measurement segments from closed room loop
    floor_created = 0
    loop = _trace_primary_loop(nodes_m, wall_edges)
    if loop is not None:
        loop_pts, loop_thicknesses = loop
        plan_col["inner_wall_segments"] = _compute_inner_wall_segments(
            loop_pts, loop_thicknesses, z=min_elevation_m + 0.02
        )
        if build_floor:
            _create_floor_slab(loop_pts, min_elevation_m, plan_col)
            floor_created = 1
    elif "inner_wall_segments" in plan_col:
        del plan_col["inner_wall_segments"]

    # Restore FloorPlan lock/visibility state on collection and newly generated objects
    plan_col.hide_select = prev_col_hide_select
    plan_col.hide_viewport = prev_col_hide_viewport
    if prev_col_hide_select:
        for obj in plan_col.objects:
            if _is_generated_plan_object(obj):
                obj.hide_select = True

    # Restore user's active collection (or default to Furniture on fresh build)
    target_lc_name = "Furniture" if (is_fresh and furn_col is not None) else prev_active_lc_name
    if target_lc_name:
        for lc in view_layer.layer_collection.children:
            if lc.collection.name == target_lc_name:
                view_layer.active_layer_collection = lc
                break

    # Restore selection of still-existing objects (e.g. user's furniture)
    for name in prev_selected_names:
        obj = bpy.data.objects.get(name)
        if obj is not None and not obj.hide_select:
            obj.select_set(True)
    restored_active = bpy.data.objects.get(prev_active_name) if prev_active_name else None
    if restored_active is not None and not restored_active.hide_select:
        view_layer.objects.active = restored_active
    else:
        view_layer.objects.active = None

    return {
        "removed": removed_count,
        "walls": len(wall_objects),
        "doors": door_count,
        "windows": window_count,
        "floor": floor_created,
    }


def main() -> None:
    args = parse_args()
    doc = load_homeplan(args.input_path)

    updating_existing = args.output_path.exists() and not args.fresh
    if updating_existing:
        bpy.ops.wm.open_mainfile(filepath=str(args.output_path))
    else:
        bpy.ops.wm.read_factory_settings(use_empty=True)

    stats = update_floorplan(
        doc,
        is_fresh=not updating_existing,
        recenter=args.recenter,
        build_floor=not args.no_floor,
    )

    bpy.ops.wm.save_as_mainfile(filepath=str(args.output_path))
    mode_label = "Updated existing" if updating_existing else "Created new"
    print(
        f"{mode_label} Blender file: {args.output_path} "
        f"(replaced {stats['removed']} old plan objects -> "
        f"{stats['walls']} walls, {stats['doors']} doors, "
        f"{stats['windows']} windows, {stats['floor']} floor)"
    )


if __name__ == "__main__":
    main()
