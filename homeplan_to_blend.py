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
GENERATED_PREFIXES = (
    "Wall_",
    "WindowGlass_",
    "DoorCutter_",
    "WindowCutter_",
    "Floor_",
    "Room_",
    "DoorClearance_",
    "WindowClearance_",
)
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
    parser.add_argument(
        "--no-clearances",
        action="store_true",
        help="Do not generate door and window opening clearance zones",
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
    update_existing: bool = True,
) -> bpy.types.Material:
    mat = bpy.data.materials.get(name)
    created = mat is None
    if created:
        mat = bpy.data.materials.new(name=name)
    if not created and not update_existing:
        return mat

    mat.diffuse_color = base_color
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


def get_or_create_wood_material(name: str = "FloorMaterial") -> bpy.types.Material:
    """Create or update a warm natural oak wood material (viewport color + procedural grain)."""
    wood_viewport = (0.56, 0.36, 0.19, 1.0)
    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = bpy.data.materials.new(name=name)
    mat.diffuse_color = wood_viewport
    if mat.node_tree is None:
        mat.use_nodes = True

    nodes = mat.node_tree.nodes
    links = mat.node_tree.links
    nodes.clear()

    out = nodes.new(type="ShaderNodeOutputMaterial")
    out.location = (500, 0)

    bsdf = nodes.new(type="ShaderNodeBsdfPrincipled")
    bsdf.location = (220, 0)
    bsdf.inputs["Roughness"].default_value = 0.42
    links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    tex_coord = nodes.new(type="ShaderNodeTexCoord")
    tex_coord.location = (-720, 0)

    mapping = nodes.new(type="ShaderNodeMapping")
    mapping.location = (-520, 0)
    # Stretch coordinates along X to form subtle longitudinal wood grain
    mapping.inputs["Scale"].default_value = (1.5, 14.0, 1.5)
    links.new(tex_coord.outputs["Object"], mapping.inputs["Vector"])

    noise = nodes.new(type="ShaderNodeTexNoise")
    noise.location = (-300, 0)
    noise.inputs["Scale"].default_value = 3.5
    noise.inputs["Detail"].default_value = 6.0
    noise.inputs["Roughness"].default_value = 0.55
    links.new(mapping.outputs["Vector"], noise.inputs["Vector"])

    ramp = nodes.new(type="ShaderNodeValToRGB")
    ramp.location = (-60, 0)
    ramp.color_ramp.elements[0].position = 0.25
    ramp.color_ramp.elements[0].color = (0.34, 0.19, 0.08, 1.0)
    ramp.color_ramp.elements[1].position = 0.78
    ramp.color_ramp.elements[1].color = (0.60, 0.39, 0.20, 1.0)
    links.new(noise.outputs["Fac"], ramp.inputs["Fac"])
    links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])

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
        if (obj.name == "Floor" or obj.name.startswith("Floor_")) and not include_floor:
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


def _extract_room_faces(
    nodes_m: dict[str, tuple[float, float]],
    wall_edges: list[tuple[str, str, float, float]],
    min_area_m2: float = 0.05,
) -> list[dict]:
    """
    Extract all bounded interior room faces from a planar wall graph using
    half-edge face traversal (handles single-room and multi-room plans with
    T-junctions and 4-way intersections).

    Each wall_edge is (start_id, end_id, thickness_m, height_m).
    Returns a list of dicts sorted by area descending:
        {"pts": [(x, y), ...], "thicknesses": [...], "heights": [...], "area": float, "is_balcony": bool}
    """
    adj: dict[str, list[tuple[float, str]]] = {}
    edge_meta: dict[tuple[str, str], tuple[float, float]] = {}

    for u, v, thick, height in wall_edges:
        if u == v or u not in nodes_m or v not in nodes_m:
            continue
        p1, p2 = nodes_m[u], nodes_m[v]
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        if math.hypot(dx, dy) < 1e-6:
            continue
        adj.setdefault(u, []).append((math.atan2(dy, dx), v))
        adj.setdefault(v, []).append((math.atan2(-dy, -dx), u))
        edge_meta[(u, v)] = (thick, height)
        edge_meta[(v, u)] = (thick, height)

    if not adj:
        return []

    for u in adj:
        adj[u].sort(key=lambda item: item[0])

    visited: set[tuple[str, str]] = set()
    rooms: list[dict] = []
    max_steps = len(wall_edges) * 2 + 10

    for u, nbrs in adj.items():
        for _, v in nbrs:
            if (u, v) in visited:
                continue

            face_nodes: list[str] = []
            cu, cv = u, v
            steps = 0
            while (cu, cv) not in visited and steps < max_steps:
                visited.add((cu, cv))
                face_nodes.append(cu)
                cv_nbrs = [n for _, n in adj[cv]]
                idx = cv_nbrs.index(cu)
                # Turning to previous CCW neighbor traces minimal CCW bounded faces
                nxt = cv_nbrs[(idx - 1) % len(cv_nbrs)]
                cu, cv = cv, nxt
                steps += 1

            if cu != u or cv != v or len(face_nodes) < 3:
                continue

            pts = [nodes_m[nid] for nid in face_nodes]
            area = 0.5 * sum(
                pts[i][0] * pts[(i + 1) % len(pts)][1]
                - pts[(i + 1) % len(pts)][0] * pts[i][1]
                for i in range(len(pts))
            )
            if area < min_area_m2:
                continue

            thicknesses = []
            heights = []
            n = len(face_nodes)
            for i in range(n):
                a, b = face_nodes[i], face_nodes[(i + 1) % n]
                t, h = edge_meta[(a, b)]
                thicknesses.append(t)
                heights.append(h)

            is_balcony = any(h < 2.0 for h in heights)
            rooms.append(
                {
                    "pts": pts,
                    "thicknesses": thicknesses,
                    "heights": heights,
                    "area": area,
                    "is_balcony": is_balcony,
                }
            )

    rooms.sort(key=lambda r: r["area"], reverse=True)
    return rooms


def _simplify_collinear_edges(
    pts: list[tuple[float, float]],
    thicknesses: list[float],
    angle_tol_deg: float = 2.0,
) -> tuple[list[tuple[float, float]], list[float]]:
    """Merge consecutive collinear edges along a room boundary so wall measures show full room spans."""
    if len(pts) <= 3:
        return pts, thicknesses

    cos_thresh = math.cos(math.radians(angle_tol_deg))
    cur_pts = list(pts)
    cur_th = list(thicknesses)

    changed = True
    while changed and len(cur_pts) > 3:
        changed = False
        n = len(cur_pts)
        for i in range(n):
            p_prev = cur_pts[(i - 1) % n]
            p_curr = cur_pts[i]
            p_next = cur_pts[(i + 1) % n]
            d1x, d1y = p_curr[0] - p_prev[0], p_curr[1] - p_prev[1]
            d2x, d2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
            l1, l2 = math.hypot(d1x, d1y), math.hypot(d2x, d2y)
            if l1 < 1e-6 or l2 < 1e-6:
                cur_pts.pop(i)
                cur_th.pop(i)
                changed = True
                break
            dot = (d1x * d2x + d1y * d2y) / (l1 * l2)
            # Only merge collinear edges if wall thicknesses match closely
            if dot >= cos_thresh and abs(cur_th[(i - 1) % n] - cur_th[i]) < 0.02:
                cur_pts.pop(i)
                cur_th.pop(i)
                changed = True
                break

    return cur_pts, cur_th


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
    pts, thicknesses = _simplify_collinear_edges(pts, thicknesses)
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
        if math.hypot(b[0] - a[0], b[1] - a[1]) >= 0.15:
            segments.append([a[0], a[1], z, b[0], b[1], z])
    return segments


def _point_in_polygon(px: float, py: float, poly: list[tuple[float, float]]) -> bool:
    """Standard ray-casting point-in-polygon test."""
    inside = False
    n = len(poly)
    j = n - 1
    for i in range(n):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) or 1e-12) + xi):
            inside = not inside
        j = i
    return inside


def _create_room_marker(
    room_name: str,
    location: tuple[float, float, float],
    area_m2: float | None,
    plan_col: bpy.types.Collection,
) -> bpy.types.Object:
    """Create a named Empty marker at the room anchor for Outliner/MCP reference."""
    obj = bpy.data.objects.new(f"Room_{room_name}", None)
    obj.empty_display_type = "PLAIN_AXES"
    obj.empty_display_size = 0.12
    obj.location = location
    obj.show_name = False
    obj[GENERATED_PROP] = True
    obj["room_name"] = room_name
    if area_m2 is not None:
        obj["room_area_m2"] = round(area_m2, 2)
    plan_col.objects.link(obj)
    return obj


def get_or_create_clearance_material(
    name: str,
    color_rgba: tuple[float, float, float, float],
) -> bpy.types.Material:
    """Create or update a translucent architectural clearance material."""
    mat = bpy.data.materials.get(name)
    if mat is None:
        mat = bpy.data.materials.new(name=name)
    mat.diffuse_color = color_rgba
    if mat.node_tree is None:
        mat.use_nodes = True
    bsdf = next(
        (n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"),
        None,
    )
    if bsdf is not None:
        bsdf.inputs["Base Color"].default_value = (color_rgba[0], color_rgba[1], color_rgba[2], 1.0)
        bsdf.inputs["Roughness"].default_value = 0.4
        if "Alpha" in bsdf.inputs:
            bsdf.inputs["Alpha"].default_value = color_rgba[3]
    if hasattr(mat, "blend_method"):
        try:
            mat.blend_method = "BLEND"
        except Exception:
            pass
    return mat


def _add_sector_with_cage(
    bm: bmesh.types.BMesh,
    hinge_xy: tuple[float, float],
    closed_dir: tuple[float, float],
    open_dir: tuple[float, float],
    radius: float,
    z_bot: float,
    z_top: float,
    segments: int = 20,
) -> None:
    """
    Add a 90-degree flat swing sector at z_bot plus a clean edges-only 3D height
    envelope up to z_top (visible as architectural lines without occluding rooms).
    """
    hx, hy = hinge_xy
    cx, cy = closed_dir
    ox, oy = open_dir

    # Bottom flat sector vertices (hinge + arc from closed_dir to open_dir)
    v_hinge_bot = bm.verts.new((hx, hy, z_bot))
    arc_bot = []
    for k in range(segments + 1):
        theta = (math.pi * 0.5) * (k / segments)
        ct, st = math.cos(theta), math.sin(theta)
        px = hx + (cx * ct + ox * st) * radius
        py = hy + (cy * ct + oy * st) * radius
        arc_bot.append(bm.verts.new((px, py, z_bot)))

    # Flat sector face on z_bot (ensure normal points +Z via signed area)
    face_verts = [v_hinge_bot] + arc_bot
    cross_z = cx * oy - cy * ox
    if cross_z < 0:
        face_verts = [v_hinge_bot] + list(reversed(arc_bot))
    try:
        bm.faces.new(face_verts)
    except ValueError:
        pass

    # Top edges-only 3D clearance outline at z_top + 3 vertical guide edges
    v_hinge_top = bm.verts.new((hx, hy, z_top))
    arc_top = [bm.verts.new((v.co.x, v.co.y, z_top)) for v in arc_bot]

    bm.edges.new((v_hinge_bot, v_hinge_top))
    bm.edges.new((arc_bot[0], arc_top[0]))
    bm.edges.new((arc_bot[-1], arc_top[-1]))
    bm.edges.new((v_hinge_top, arc_top[0]))
    bm.edges.new((v_hinge_top, arc_top[-1]))
    for k in range(segments):
        bm.edges.new((arc_top[k], arc_top[k + 1]))


def _create_door_clearance(
    name: str,
    meta: dict,
    offset_m: float,
    width_m: float,
    height_m: float,
    hinge: str,
    side: int,
    mat: bpy.types.Material,
    collection: bpy.types.Collection,
) -> bpy.types.Object:
    """Create a 90-degree door swing floor sector + 3D height cage."""
    ux, uy = meta["u"]
    # In Blender's right-handed XY plane, side * (-uy, ux) matches floorplanner.space swing direction
    side_sign = 1.0 if side >= 0 else -1.0
    nx, ny = -uy * side_sign, ux * side_sign

    ox = meta["p1"][0] + ux * offset_m
    oy = meta["p1"][1] + uy * offset_m

    # Anchor hinge on the inner wall face on the swing side
    half_w = width_m * 0.5
    half_t = meta["thickness"] * 0.5
    if hinge == "end":
        hx = ox + ux * half_w + nx * half_t
        hy = oy + uy * half_w + ny * half_t
        closed_dir = (-ux, -uy)
    else:
        hx = ox - ux * half_w + nx * half_t
        hy = oy - uy * half_w + ny * half_t
        closed_dir = (ux, uy)

    z_bot = meta["elevation"] + 0.008
    z_top = meta["elevation"] + height_m

    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()
    _add_sector_with_cage(bm, (hx, hy), closed_dir, (nx, ny), width_m, z_bot, z_top)
    bm.to_mesh(mesh)
    bm.free()

    obj = bpy.data.objects.new(name, mesh)
    collection.objects.link(obj)
    obj[GENERATED_PROP] = True
    obj["opening_type"] = "door"
    obj["opening_width_cm"] = round(width_m * 100.0, 1)
    obj["opening_height_cm"] = round(height_m * 100.0, 1)
    obj.data.materials.append(mat)
    obj.color = (0.95, 0.52, 0.12, 0.45)
    obj.show_transparent = True
    obj.hide_select = True
    return obj


def _resolve_window_inward_normal(
    ox: float,
    oy: float,
    ux: float,
    uy: float,
    rooms: list[dict],
) -> tuple[float, float]:
    """Determine which side of a window wall points into an interior room (preferring non-balcony)."""
    nx, ny = -uy, ux
    probe = 0.55
    p_plus = (ox + nx * probe, oy + ny * probe)
    p_minus = (ox - nx * probe, oy - ny * probe)

    def room_score(pt: tuple[float, float]) -> int:
        best = 0
        for r in rooms:
            if _point_in_polygon(pt[0], pt[1], r["pts"]):
                best = max(best, 1 if r["is_balcony"] else 2)
        return best

    s_plus = room_score(p_plus)
    s_minus = room_score(p_minus)
    if s_minus > s_plus:
        return (-nx, -ny)
    return (nx, ny)


def _create_window_clearance(
    name: str,
    meta: dict,
    offset_m: float,
    width_m: float,
    height_m: float,
    sill_m: float,
    rooms: list[dict],
    hinge: str | None,
    mat: bpy.types.Material,
    collection: bpy.types.Collection,
) -> bpy.types.Object:
    """
    Create inward window opening clearance zone from sill_m up to sill_m + height_m:
      - If width > 1.05 m (and no single hinge specified): double-leaf (two symmetric 90° arcs of radius width/2).
      - If hinge is specified ('start' or 'end'): single 90° arc of radius width.
      - Otherwise (single-leaf width <= 1.05 m, hinge unspecified): full width x width inward clearance
        envelope so either left- or right-hinged casements stay unobstructed above the sill.
    """
    ux, uy = meta["u"]
    ox = meta["p1"][0] + ux * offset_m
    oy = meta["p1"][1] + uy * offset_m
    nx, ny = _resolve_window_inward_normal(ox, oy, ux, uy, rooms)

    half_w = width_m * 0.5
    half_t = meta["thickness"] * 0.5
    jamb_start = (ox - ux * half_w + nx * half_t, oy - uy * half_w + ny * half_t)
    jamb_end = (ox + ux * half_w + nx * half_t, oy + uy * half_w + ny * half_t)

    z_bot = meta["elevation"] + sill_m
    z_top = meta["elevation"] + sill_m + height_m

    mesh = bpy.data.meshes.new(name)
    bm = bmesh.new()

    if hinge in ("start", "end"):
        if hinge == "end":
            _add_sector_with_cage(bm, jamb_end, (-ux, -uy), (nx, ny), width_m, z_bot, z_top)
        else:
            _add_sector_with_cage(bm, jamb_start, (ux, uy), (nx, ny), width_m, z_bot, z_top)
        leaf_mode = f"single_{hinge}"
    elif width_m > 1.05:
        # Double-leaf casement window: two symmetrical inward 90° leaves
        leaf_r = width_m * 0.5
        _add_sector_with_cage(bm, jamb_start, (ux, uy), (nx, ny), leaf_r, z_bot, z_top)
        _add_sector_with_cage(bm, jamb_end, (-ux, -uy), (nx, ny), leaf_r, z_bot, z_top)
        leaf_mode = "double_leaf"
    else:
        # Single-leaf casement window (either hinge possible): full W x W inward clearance above sill
        depth = width_m
        p0 = jamb_start
        p1 = jamb_end
        p2 = (jamb_end[0] + nx * depth, jamb_end[1] + ny * depth)
        p3 = (jamb_start[0] + nx * depth, jamb_start[1] + ny * depth)
        bot = [bm.verts.new((x, y, z_bot)) for x, y in (p0, p1, p2, p3)]
        top = [bm.verts.new((x, y, z_top)) for x, y in (p0, p1, p2, p3)]
        cross_z = ux * ny - uy * nx
        face_verts = bot if cross_z >= 0 else list(reversed(bot))
        try:
            bm.faces.new(face_verts)
        except ValueError:
            pass
        for k in range(4):
            bm.edges.new((bot[k], top[k]))
            bm.edges.new((top[k], top[(k + 1) % 4]))
        leaf_mode = "single_full"

    bm.to_mesh(mesh)
    bm.free()

    obj = bpy.data.objects.new(name, mesh)
    collection.objects.link(obj)
    obj[GENERATED_PROP] = True
    obj["opening_type"] = "window"
    obj["opening_leaf_mode"] = leaf_mode
    obj["opening_width_cm"] = round(width_m * 100.0, 1)
    obj["opening_height_cm"] = round(height_m * 100.0, 1)
    obj["opening_sill_cm"] = round(sill_m * 100.0, 1)
    obj.data.materials.append(mat)
    obj.color = (0.18, 0.68, 0.96, 0.40)
    obj.show_transparent = True
    obj.hide_select = True
    return obj


def _create_floor_slab(
    name: str,
    pts: list[tuple[float, float]],
    elevation_m: float,
    plan_col: bpy.types.Collection,
    *,
    is_balcony: bool = False,
) -> bpy.types.Object:
    """Create a 5 cm thick floor slab whose top surface sits strictly at elevation_m."""
    mesh = bpy.data.meshes.new(name)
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

    floor_obj = bpy.data.objects.new(name, mesh)
    plan_col.objects.link(floor_obj)
    floor_obj[GENERATED_PROP] = True

    if is_balcony:
        mat = get_or_create_material(
            "BalconyFloorMaterial",
            base_color=(0.68, 0.70, 0.72, 1.0),
            roughness=0.75,
        )
        floor_obj.color = (0.68, 0.70, 0.72, 1.0)
    else:
        mat = get_or_create_wood_material("FloorMaterial")
        floor_obj.color = (0.56, 0.36, 0.19, 1.0)

    floor_obj.data.materials.append(mat)
    return floor_obj


def update_floorplan(
    doc: dict,
    *,
    is_fresh: bool,
    recenter: bool = False,
    build_floor: bool = True,
    build_clearances: bool = True,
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

    # Manage separate OpeningClearances collection (preserves visibility toggle)
    clear_col = bpy.data.collections.get("OpeningClearances")
    prev_clear_hide_viewport = clear_col.hide_viewport if clear_col else False
    if build_clearances:
        if clear_col is None:
            clear_col = bpy.data.collections.new("OpeningClearances")
            scene.collection.children.link(clear_col)
        clear_col.hide_select = False
        clear_col.hide_viewport = False
        removed_count += _clear_generated_objects(clear_col, include_floor=False)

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
    room_entities = [e for e in entities.values() if e.get("type") == "room"]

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

    # 1. Create walls (matte white)
    wall_mat = get_or_create_material(
        "WallMaterial",
        base_color=(0.97, 0.97, 0.96, 1.0),
        roughness=0.85,
    )
    wall_objects: dict[str, bpy.types.Object] = {}
    wall_meta: dict[str, dict] = {}
    wall_edges: list[tuple[str, str, float, float]] = []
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
        wall_obj.data.materials.append(wall_mat)
        wall_obj.color = (0.98, 0.98, 0.97, 1.0)

        wall_objects[wid] = wall_obj
        wall_meta[wid] = {
            "p1": p1,
            "u": (dx / length_m, dy / length_m),
            "angle": angle,
            "thickness": thickness_m,
            "elevation": elevation_m,
        }
        wall_edges.append((start_id, end_id, thickness_m, height_m))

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

    # 4. Update per-room Floor slabs, room labels, & interior wall measurement segments
    floor_created = 0
    label_created = 0
    rooms = _extract_room_faces(nodes_m, wall_edges)

    # Parse room label anchors from data.json
    parsed_labels: list[dict] = []
    for re_ent in room_entities:
        rprops = re_ent.get("props", {})
        rname = str(rprops.get("name", "")).strip()
        anchor = rprops.get("anchor")
        if not rname or not anchor:
            continue
        rlevel = levels.get(re_ent.get("levelId"), {})
        relev = to_m(rlevel.get("elevation", 0.0))
        ax, ay = pt_to_m(anchor)
        parsed_labels.append(
            {
                "name": rname,
                "x": ax,
                "y": ay,
                "z": relev,
                "matched": False,
                "area": None,
            }
        )

    if rooms:
        all_inner_segments: list[list[float]] = []
        used_floor_names: set[str] = set()
        for idx, room in enumerate(rooms, start=1):
            all_inner_segments.extend(
                _compute_inner_wall_segments(
                    room["pts"], room["thicknesses"], z=min_elevation_m + 0.02
                )
            )

            # Match a room label whose anchor falls inside this room polygon
            matched_label = None
            for lbl in parsed_labels:
                if not lbl["matched"] and _point_in_polygon(lbl["x"], lbl["y"], room["pts"]):
                    matched_label = lbl
                    lbl["matched"] = True
                    lbl["area"] = round(room["area"], 2)
                    break

            if build_floor:
                if matched_label is not None:
                    base_name = f"Floor_{matched_label['name']}"
                    name = base_name
                    suffix = 2
                    while name in used_floor_names:
                        name = f"{base_name}_{suffix}"
                        suffix += 1
                else:
                    name = "Floor" if len(rooms) == 1 else f"Floor_{idx:02d}"
                used_floor_names.add(name)

                floor_obj = _create_floor_slab(
                    name,
                    room["pts"],
                    min_elevation_m,
                    plan_col,
                    is_balcony=room["is_balcony"],
                )
                floor_obj["room_area_m2"] = round(room["area"], 2)
                if matched_label is not None:
                    floor_obj["room_name"] = matched_label["name"]
                floor_created += 1
        plan_col["inner_wall_segments"] = all_inner_segments
    elif "inner_wall_segments" in plan_col:
        del plan_col["inner_wall_segments"]

    # Create Room_<Name> Empty markers and store room_labels_json for live viewport overlay
    label_records = []
    for lbl in parsed_labels:
        _create_room_marker(
            lbl["name"],
            (lbl["x"], lbl["y"], lbl["z"] + 0.05),
            lbl["area"],
            plan_col,
        )
        label_records.append(
            {
                "name": lbl["name"],
                "x": lbl["x"],
                "y": lbl["y"],
                "z": lbl["z"] + 0.08,
                "area": lbl["area"],
            }
        )
        label_created += 1

    if label_records:
        plan_col["room_labels_json"] = json.dumps(label_records)
    elif "room_labels_json" in plan_col:
        del plan_col["room_labels_json"]

    # 5. Create door and window opening clearance zones inside OpeningClearances
    clearances_created = 0
    if build_clearances and clear_col is not None:
        door_clear_mat = get_or_create_clearance_material(
            "DoorClearanceMaterial", (0.95, 0.52, 0.12, 0.30)
        )
        win_clear_mat = get_or_create_clearance_material(
            "WindowClearanceMaterial", (0.18, 0.68, 0.96, 0.25)
        )

        for i, entity in enumerate(doors, start=1):
            props = entity["props"]
            wid = props["wallId"]
            if wid not in wall_meta:
                continue
            _create_door_clearance(
                f"DoorClearance_{i:02d}",
                wall_meta[wid],
                to_m(props["offset"]),
                to_m(props["width"]),
                to_m(props.get("height", 2100.0)),
                str(props.get("hinge", "start")),
                int(props.get("side", 1)),
                door_clear_mat,
                clear_col,
            )
            clearances_created += 1

        for i, entity in enumerate(windows, start=1):
            props = entity["props"]
            wid = props["wallId"]
            if wid not in wall_meta:
                continue
            _create_window_clearance(
                f"WindowClearance_{i:02d}",
                wall_meta[wid],
                to_m(props["offset"]),
                to_m(props["width"]),
                to_m(props.get("height", 1200.0)),
                to_m(props.get("sill", 900.0)),
                rooms,
                props.get("hinge"),
                win_clear_mat,
                clear_col,
            )
            clearances_created += 1

        clear_col.hide_select = True
        clear_col.hide_viewport = prev_clear_hide_viewport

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
        "labels": label_created,
        "clearances": clearances_created,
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
        build_clearances=not args.no_clearances,
    )

    bpy.ops.wm.save_as_mainfile(filepath=str(args.output_path))
    mode_label = "Updated existing" if updating_existing else "Created new"
    print(
        f"{mode_label} Blender file: {args.output_path} "
        f"(replaced {stats['removed']} old plan objects -> "
        f"{stats['walls']} walls, {stats['doors']} doors, "
        f"{stats['windows']} windows, {stats['floor']} floors, "
        f"{stats['labels']} room labels, {stats['clearances']} opening clearances)"
    )


if __name__ == "__main__":
    main()
