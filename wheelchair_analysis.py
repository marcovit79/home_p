"""
Automated Wheelchair Accessibility & Opening-Conflict Analyzer for Blender 5.2+

Computes on a 5 cm 2D grid from the live Blender scene:
  1. Solid obstacle map (walls + furniture overlapping wheelchair height Z in [0.04, 1.25] m).
  2. SE(2) configuration-space reachability (BFS over X, Y, and 8 orientations) for a
     standard wheelchair (default 70 x 115 cm, D.M. 236/89) starting from Ingresso.
  3. 360-degree turning circle availability (default diameter 150 cm) & max inscribable
     turning diameter per room.
  4. Opening-clearance conflict check for every door (DoorClearance_*) and
     appliance/cabinet (ApplianceSwing_*, *_Swings): verifies whether a reachable
     wheelchair pose exists within arm's reach (50 cm) completely OUTSIDE the swing zone
     (and for doors, checks BOTH sides of the doorway so tight inward-swinging rooms
     are accurately flagged!).
  5. Builds a non-selectable color-coded floor overlay in collection `AccessibilityMap`:
       - Green  : Reachable with full 150 cm 360° turning circle
       - Yellow : Reachable (passage / straight maneuver), no full 360° turn
       - Orange : Reachable floor overlapping a door or appliance/cabinet opening swing
       - Red    : Open interior floor unreachable / too tight for the wheelchair
"""

from collections import deque
import json
import math
import bpy
import bmesh
import numpy as np
from mathutils import Vector


GRID_STEP = 0.05  # 5 cm cells
WHEELCHAIR_W = 0.70  # 70 cm width
WHEELCHAIR_L = 1.15  # 115 cm length
TURN_DIAM = 1.50     # 150 cm turning circle (D.M. 236/89)
Z_MIN_OBS = 0.04     # ignore flat rugs / floor skins (< 4 cm)
Z_MAX_OBS = 1.25     # ignore overhead wall cabinets / mirrors above wheelchair


def _point_in_tri_grid(ax, ay, bx, by, cx, cy, xs, ys):
    """Vectorized 2D point-in-triangle test over meshgrid (xs, ys)."""
    v0x, v0y = cx - ax, cy - ay
    v1x, v1y = bx - ax, by - ay
    v2x, v2y = xs - ax, ys - ay

    dot00 = v0x * v0x + v0y * v0y
    dot01 = v0x * v1x + v0y * v1y
    dot11 = v1x * v1x + v1y * v1y
    denom = dot00 * dot11 - dot01 * dot01
    if abs(denom) < 1e-12:
        return np.zeros_like(xs, dtype=bool)
    inv_d = 1.0 / denom
    dot02 = v0x * v2x + v0y * v2y
    dot12 = v1x * v2x + v1y * v2y
    u = (dot11 * dot02 - dot01 * dot12) * inv_d
    v = (dot00 * dot12 - dot01 * dot02) * inv_d
    eps = -1e-4
    return (u >= eps) & (v >= eps) & (u + v <= 1.0 - eps)


def _rasterize_segment(mask, x0, y0, x1, y1, ox, oy, step, nx, ny):
    """Mark grid cells touched by a 2D segment (handles vertical faces cleanly)."""
    length = math.hypot(x1 - x0, y1 - y0)
    steps = max(1, int(math.ceil(length / (step * 0.45))))
    for s in range(steps + 1):
        t = s / steps
        px = x0 + (x1 - x0) * t
        py = y0 + (y1 - y0) * t
        ix = int(math.floor((px - ox) / step))
        iy = int(math.floor((py - oy) / step))
        if 0 <= ix < nx and 0 <= iy < ny:
            mask[ix, iy] = True


def _clip_poly_z(pts, z_val, keep_above=True):
    """Clip a 3D convex polygon against horizontal plane z = z_val."""
    if not pts:
        return []
    out = []
    n = len(pts)
    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        a_in = (a.z >= z_val) if keep_above else (a.z <= z_val)
        b_in = (b.z >= z_val) if keep_above else (b.z <= z_val)
        if a_in:
            out.append(a)
        if a_in != b_in:
            dz = b.z - a.z
            if abs(dz) > 1e-9:
                t = (z_val - a.z) / dz
                out.append(a.lerp(b, t))
    return out


def _rasterize_mesh_2d(obj, mask, ox, oy, step, nx, ny, z_min=None, z_max=None, depsgraph=None):
    """Rasterize world-space mesh triangles clipped to [z_min, z_max] into boolean `mask`."""
    obj_eval = obj.evaluated_get(depsgraph) if depsgraph else obj
    mesh = obj_eval.to_mesh()
    try:
        mesh.calc_loop_triangles()
        mw = obj.matrix_world
        verts_w = [mw @ v.co for v in mesh.vertices]
        if not verts_w:
            return
        if z_min is not None or z_max is not None:
            zs = [v.z for v in verts_w]
            if z_min is not None and max(zs) <= z_min:
                return
            if z_max is not None and min(zs) >= z_max:
                return

        for tri in mesh.loop_triangles:
            pts = [verts_w[tri.vertices[0]], verts_w[tri.vertices[1]], verts_w[tri.vertices[2]]]
            if z_min is not None:
                if max(p.z for p in pts) <= z_min:
                    continue
                if min(p.z for p in pts) < z_min:
                    pts = _clip_poly_z(pts, z_min, keep_above=True)
            if z_max is not None and pts:
                if min(p.z for p in pts) >= z_max:
                    continue
                if max(p.z for p in pts) > z_max:
                    pts = _clip_poly_z(pts, z_max, keep_above=False)
            if len(pts) < 3:
                continue

            # Fan-triangulate the (guaranteed convex) clipped polygon
            a = pts[0]
            for k in range(1, len(pts) - 1):
                b = pts[k]
                c = pts[k + 1]
                area2 = abs((b.x - a.x) * (c.y - a.y) - (c.x - a.x) * (b.y - a.y))
                if area2 < 1e-6:
                    # Vertical face: rasterize its 2D footprint edges
                    _rasterize_segment(mask, a.x, a.y, b.x, b.y, ox, oy, step, nx, ny)
                    _rasterize_segment(mask, b.x, b.y, c.x, c.y, ox, oy, step, nx, ny)
                    _rasterize_segment(mask, c.x, c.y, a.x, a.y, ox, oy, step, nx, ny)
                    continue

                min_x = min(a.x, b.x, c.x)
                max_x = max(a.x, b.x, c.x)
                min_y = min(a.y, b.y, c.y)
                max_y = max(a.y, b.y, c.y)
                ix0 = max(0, int(math.floor((min_x - ox) / step)))
                ix1 = min(nx - 1, int(math.floor((max_x - ox) / step)))
                iy0 = max(0, int(math.floor((min_y - oy) / step)))
                iy1 = min(ny - 1, int(math.floor((max_y - oy) / step)))
                if ix0 > ix1 or iy0 > iy1:
                    continue
                gx = ox + (np.arange(ix0, ix1 + 1) + 0.5) * step
                gy = oy + (np.arange(iy0, iy1 + 1) + 0.5) * step
                xs, ys = np.meshgrid(gx, gy, indexing="ij")
                inside = _point_in_tri_grid(a.x, a.y, b.x, b.y, c.x, c.y, xs, ys)
                mask[ix0 : ix1 + 1, iy0 : iy1 + 1] |= inside
    finally:
        obj_eval.to_mesh_clear()


def _fft_dilate(mask: np.ndarray, kernel: np.ndarray) -> np.ndarray:
    """Fast exact 2D binary dilation via real FFT convolution (centered kernel)."""
    nx, ny = mask.shape
    kx, ky = kernel.shape
    fx = nx + kx - 1
    fy = ny + ky - 1
    # Next power of 2 for blazing speed
    px = 1 << (fx - 1).bit_length()
    py = 1 << (fy - 1).bit_length()
    conv = np.fft.irfft2(
        np.fft.rfft2(mask.astype(np.float32), (px, py))
        * np.fft.rfft2(kernel.astype(np.float32), (px, py)),
        (px, py),
    )
    cx, cy = kx // 2, ky // 2
    cropped = conv[cx : cx + nx, cy : cy + ny]
    return cropped > 0.5


def _make_rect_kernel(w_m: float, l_m: float, angle_rad: float, step: float) -> np.ndarray:
    """Centered binary kernel for a rotated rectangle (w_m x l_m)."""
    half_diag = 0.5 * math.hypot(w_m, l_m)
    r = int(math.ceil(half_diag / step)) + 1
    coords = (np.arange(-r, r + 1) * step)
    xx, yy = np.meshgrid(coords, coords, indexing="ij")
    ca, sa = math.cos(-angle_rad), math.sin(-angle_rad)
    rx = xx * ca - yy * sa
    ry = xx * sa + yy * ca
    # Slight 1 cm inset tolerance avoids false clipping on exact grid-aligned doors
    hw = max(0.05, w_m * 0.5 - 0.01)
    hl = max(0.05, l_m * 0.5 - 0.01)
    return (np.abs(rx) <= hw) & (np.abs(ry) <= hl)


def _make_disk_kernel(radius_m: float, step: float) -> np.ndarray:
    r = int(math.ceil(radius_m / step)) + 1
    coords = (np.arange(-r, r + 1) * step)
    xx, yy = np.meshgrid(coords, coords, indexing="ij")
    return (xx * xx + yy * yy) <= (radius_m - 0.01) ** 2


def _make_overlay_mat(name, rgba):
    mat = bpy.data.materials.get(name) or bpy.data.materials.new(name)
    mat.diffuse_color = rgba
    bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf:
        bsdf.inputs["Base Color"].default_value = (rgba[0], rgba[1], rgba[2], 1.0)
        bsdf.inputs["Roughness"].default_value = 0.85
        if "Alpha" in bsdf.inputs:
            bsdf.inputs["Alpha"].default_value = rgba[3]
    if hasattr(mat, "blend_method"):
        mat.blend_method = "BLEND"
    return mat


def _build_mask_mesh(name, mask, ox, oy, step, z_height, mat, vp_color, col):
    """Build a compact merged-quad mesh for boolean grid `mask` (merges runs along Y)."""
    bm = bmesh.new()
    nx, ny = mask.shape
    for ix in range(nx):
        col_arr = mask[ix]
        if not col_arr.any():
            continue
        x0 = ox + ix * step
        x1 = x0 + step
        iy = 0
        while iy < ny:
            if not col_arr[iy]:
                iy += 1
                continue
            iy_start = iy
            while iy < ny and col_arr[iy]:
                iy += 1
            y0 = oy + iy_start * step
            y1 = oy + iy * step
            v0 = bm.verts.new((x0, y0, z_height))
            v1 = bm.verts.new((x1, y0, z_height))
            v2 = bm.verts.new((x1, y1, z_height))
            v3 = bm.verts.new((x0, y1, z_height))
            bm.faces.new((v0, v1, v2, v3))

    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-4)
    mesh = bpy.data.meshes.new(name)
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new(name, mesh)
    obj.data.materials.append(mat)
    obj.color = vp_color
    obj.hide_select = True
    obj.hide_render = True
    col.objects.link(obj)
    return obj


def _distance_to_obstacle(obs_mask: np.ndarray, step: float) -> np.ndarray:
    """Exact-enough chamfer / Euclidean distance transform in meters (pure numpy)."""
    nx, ny = obs_mask.shape
    inf = 1e6
    dist = np.where(obs_mask, 0.0, inf).astype(np.float32)
    # 2-pass chamfer (weights 1 and sqrt(2))
    d1 = step
    d2 = step * 1.41421356
    for ix in range(nx):
        for iy in range(ny):
            v = dist[ix, iy]
            if v == 0.0:
                continue
            if ix > 0:
                v = min(v, dist[ix - 1, iy] + d1)
                if iy > 0:
                    v = min(v, dist[ix - 1, iy - 1] + d2)
                if iy + 1 < ny:
                    v = min(v, dist[ix - 1, iy + 1] + d2)
            if iy > 0:
                v = min(v, dist[ix, iy - 1] + d1)
            dist[ix, iy] = v
    for ix in range(nx - 1, -1, -1):
        for iy in range(ny - 1, -1, -1):
            v = dist[ix, iy]
            if v == 0.0:
                continue
            if ix + 1 < nx:
                v = min(v, dist[ix + 1, iy] + d1)
                if iy > 0:
                    v = min(v, dist[ix + 1, iy - 1] + d2)
                if iy + 1 < ny:
                    v = min(v, dist[ix + 1, iy + 1] + d2)
            if iy + 1 < ny:
                v = min(v, dist[ix, iy + 1] + d1)
            dist[ix, iy] = v
    return dist


def run_accessibility_analysis(
    wheelchair_w=WHEELCHAIR_W,
    wheelchair_l=WHEELCHAIR_L,
    turn_diam=TURN_DIAM,
    step=GRID_STEP,
    build_overlay=True,
):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    floor_col = bpy.data.collections.get("FloorPlan")
    furn_col = bpy.data.collections.get("Furniture")
    clear_col = bpy.data.collections.get("OpeningClearances")

    floor_objs = [
        o for o in (floor_col.objects if floor_col else bpy.data.objects)
        if o.type == "MESH" and o.name.startswith("Floor_")
    ]
    if not floor_objs:
        raise RuntimeError("No Floor_* objects found in FloorPlan collection.")

    # Compute overall XY bounds from Floor_* objects
    min_x, min_y = 1e9, 1e9
    max_x, max_y = -1e9, -1e9
    for o in floor_objs:
        for c in o.bound_box:
            p = o.matrix_world @ Vector(c)
            min_x = min(min_x, p.x)
            min_y = min(min_y, p.y)
            max_x = max(max_x, p.x)
            max_y = max(max_y, p.y)

    pad = 0.25
    ox, oy = min_x - pad, min_y - pad
    nx = int(math.ceil((max_x - min_x + 2 * pad) / step))
    ny = int(math.ceil((max_y - min_y + 2 * pad) / step))

    # 1. Rasterize each room's floor
    room_masks = {}
    all_floor = np.zeros((nx, ny), dtype=bool)
    for o in sorted(floor_objs, key=lambda x: x.name):
        rname = o.name[len("Floor_"):]
        rmask = np.zeros((nx, ny), dtype=bool)
        _rasterize_mesh_2d(o, rmask, ox, oy, step, nx, ny, depsgraph=depsgraph)
        room_masks[rname] = rmask
        all_floor |= rmask

    # 2. Rasterize obstacles: walls + solid furniture within [Z_MIN_OBS, Z_MAX_OBS]
    obs_mask = np.zeros((nx, ny), dtype=bool)
    wall_objs = [
        o for o in (floor_col.objects if floor_col else [])
        if o.type == "MESH" and o.name.startswith("Wall_")
    ]
    for w in wall_objs:
        _rasterize_mesh_2d(w, obs_mask, ox, oy, step, nx, ny, z_min=Z_MIN_OBS, z_max=Z_MAX_OBS, depsgraph=depsgraph)

    skip_prefixes = ("Tiles_", "Sog_Rug")
    furn_objs = [
        o for o in (furn_col.objects if furn_col else [])
        if o.type == "MESH" and not o.name.startswith(skip_prefixes) and o.visible_get()
    ]
    for f in furn_objs:
        _rasterize_mesh_2d(f, obs_mask, ox, oy, step, nx, ny, z_min=Z_MIN_OBS, z_max=Z_MAX_OBS, depsgraph=depsgraph)

    # Outside the apartment is also impassable
    solid_or_outside = obs_mask | (~all_floor)
    free_floor = all_floor & (~obs_mask)

    # 3. Precompute valid poses for 8 orientations (0..157.5 deg, step 22.5 deg)
    n_angles = 8
    kernels = []
    valid_pose = np.zeros((n_angles, nx, ny), dtype=bool)
    for k in range(n_angles):
        ang = k * (math.pi / n_angles)
        kern = _make_rect_kernel(wheelchair_w, wheelchair_l, ang, step)
        kernels.append(kern)
        blocked = _fft_dilate(solid_or_outside, kern)
        valid_pose[k] = all_floor & (~blocked)

    # 4. Turning circle clearance (full 150 cm diameter)
    turn_kern = _make_disk_kernel(turn_diam * 0.5, step)
    turn_ok_all = all_floor & (~_fft_dilate(solid_or_outside, turn_kern))

    # 5. SE(2) BFS starting from Ingresso (or first valid cell near Ingresso)
    start_room = "Ingresso" if "Ingresso" in room_masks else next(iter(room_masks))
    seed_mask = room_masks[start_room] & valid_pose.any(axis=0)
    seed_pts = np.argwhere(seed_mask)
    if len(seed_pts) == 0:
        seed_pts = np.argwhere(valid_pose.any(axis=0))

    visited = np.zeros((n_angles, nx, ny), dtype=bool)
    q = deque()
    if len(seed_pts) > 0:
        # Pick centroid-nearest valid cell inside Ingresso
        center = seed_pts.mean(axis=0)
        best_idx = int(np.argmin(((seed_pts - center) ** 2).sum(axis=1)))
        sx, sy = int(seed_pts[best_idx, 0]), int(seed_pts[best_idx, 1])
        for k in range(n_angles):
            if valid_pose[k, sx, sy]:
                visited[k, sx, sy] = True
                q.append((sx, sy, k))

    while q:
        ix, iy, k = q.popleft()
        # Translate (4-neighbors)
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx_i, ny_i = ix + dx, iy + dy
            if 0 <= nx_i < nx and 0 <= ny_i < ny:
                if valid_pose[k, nx_i, ny_i] and not visited[k, nx_i, ny_i]:
                    visited[k, nx_i, ny_i] = True
                    q.append((nx_i, ny_i, k))
        # Rotate ±22.5 deg in place
        for dk in (-1, 1):
            nk = (k + dk) % n_angles
            if valid_pose[nk, ix, iy] and not visited[nk, ix, iy]:
                visited[nk, ix, iy] = True
                q.append((ix, iy, nk))

    reachable_center = visited.any(axis=0)  # cells where wheelchair center can sit
    # Also compute swept floor actually covered by any reachable wheelchair pose
    reachable_swept = np.zeros((nx, ny), dtype=bool)
    for k in range(n_angles):
        if visited[k].any():
            reachable_swept |= _fft_dilate(visited[k], kernels[k])
    reachable_swept &= free_floor

    reachable_turn360_center = reachable_center & turn_ok_all
    # Show green across the actual floor of reachable 360-turn centers (dilated slightly by 30cm for readability,
    # or exact center zone — let's use exact center zone dilated by 0.25m clipped to free_floor so it reads clearly!)
    # Actually: keep turning-center exact OR show the 35cm inner radius of turning centers so green clearly means
    # "wheelchair can turn 360° here"!
    turn_vis_kern = _make_disk_kernel(0.35, step)
    green_mask = _fft_dilate(reachable_turn360_center, turn_vis_kern) & free_floor

    # 6. Rasterize OpeningClearances (doors + appliances/cabinets, skip WindowClearance_*)
    all_swings = np.zeros((nx, ny), dtype=bool)
    opening_reports = []
    if clear_col:
        reach_arm_kern = _make_disk_kernel(0.50, step)  # 50 cm arm reach to handle
        for o in sorted(clear_col.objects, key=lambda x: x.name):
            if o.type != "MESH" or o.name.startswith("WindowClearance_"):
                continue
            smask = np.zeros((nx, ny), dtype=bool)
            _rasterize_mesh_2d(o, smask, ox, oy, step, nx, ny, depsgraph=depsgraph)
            if not smask.any():
                continue
            all_swings |= smask

            # Check poses that do NOT collide with this opening's swing volume
            # AND whose footprint comes within 50 cm arm reach of the opening
            near_opening = _fft_dilate(smask, reach_arm_kern)
            safe_poses_count = 0
            # Separate check for room doors: which rooms touch this swing?
            rooms_touched = [r for r, rm in room_masks.items() if (rm & smask).any()]
            # Check for each room touching the swing if a reachable pose exists INSIDE that room
            # completely outside the swing (crucial for closing an inward door behind you!)
            safe_pose_mask = np.zeros((nx, ny), dtype=bool)
            for k in range(n_angles):
                if not visited[k].any():
                    continue
                hits_swing = _fft_dilate(smask, kernels[k])
                # Pose is near opening AND completely outside swing!
                near_pose = _fft_dilate(near_opening, kernels[k])
                ok_k = visited[k] & (~hits_swing) & near_pose
                safe_pose_mask |= ok_k
                safe_poses_count += int(ok_k.sum())

            in_room_status = {}
            for r in rooms_touched:
                in_room_safe = int((safe_pose_mask & room_masks[r]).sum())
                in_room_reach = int((reachable_center & room_masks[r]).sum())
                in_room_status[r] = {
                    "room_reachable": in_room_reach > 0,
                    "can_operate_outside_swing": in_room_safe > 0,
                }

            label = str(o.get("opening_label", o.name))
            kind = "door" if o.name.startswith("DoorClearance_") else "appliance"
            if kind == "door":
                # For a door, check if the room it swings INTO has a safe pose outside the swing
                swing_room = rooms_touched[0] if rooms_touched else None
                if swing_room and not in_room_status[swing_room]["room_reachable"]:
                    status = "UNREACHABLE"
                elif swing_room and not in_room_status[swing_room]["can_operate_outside_swing"]:
                    status = "CONFLICT_INSIDE"
                elif safe_poses_count == 0:
                    status = "CONFLICT"
                else:
                    status = "OK"
            else:
                if safe_poses_count > 0:
                    status = "OK"
                else:
                    # Check if any wheelchair can even reach the room
                    any_room_reach = any(in_room_status[r]["room_reachable"] for r in rooms_touched)
                    status = "CONFLICT" if any_room_reach else "UNREACHABLE"

            opening_reports.append({
                "name": o.name,
                "label": label,
                "kind": kind,
                "rooms": rooms_touched,
                "status": status,
                "safe_poses": safe_poses_count,
                "in_room": in_room_status,
            })

    # 7. Per-room accessibility metrics & max inscribable turning diameter
    dist_obs = _distance_to_obstacle(solid_or_outside, step)
    room_reports = []
    cell_area = step * step
    for rname, rmask in sorted(room_masks.items()):
        r_free = rmask & free_floor
        r_reach_swept = rmask & reachable_swept
        r_reach_ctr = rmask & reachable_center
        r_turn360 = rmask & reachable_turn360_center
        free_m2 = float(r_free.sum()) * cell_area
        reach_pct = (100.0 * float(r_reach_swept.sum()) / float(r_free.sum())) if r_free.any() else 0.0
        max_turn_cm = 0.0
        if r_reach_ctr.any():
            max_turn_cm = float(dist_obs[r_reach_ctr].max()) * 200.0  # diameter in cm
        elif r_free.any():
            max_turn_cm = float(dist_obs[r_free].max()) * 200.0
        room_reports.append({
            "room": rname,
            "reachable": bool(r_reach_ctr.any()),
            "free_m2": round(free_m2, 2),
            "reachable_pct": round(reach_pct, 1),
            "turn_150_ok": bool(r_turn360.any()),
            "max_turn_cm": round(max_turn_cm, 1),
        })

    # 8. Build color-coded floor overlay in `AccessibilityMap` collection
    if build_overlay:
        acc_col = bpy.data.collections.get("AccessibilityMap")
        if acc_col is None:
            acc_col = bpy.data.collections.new("AccessibilityMap")
            bpy.context.scene.collection.children.link(acc_col)
        for obj in list(acc_col.objects):
            m = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if m and m.users == 0:
                bpy.data.meshes.remove(m)

        # Partition free_floor cleanly into 4 non-overlapping layers (priority: Orange > Green > Yellow > Red)
        orange_mask = reachable_swept & all_swings
        green_clean = green_mask & (~orange_mask)
        yellow_mask = reachable_swept & (~green_clean) & (~orange_mask)
        red_mask = free_floor & (~reachable_swept)

        mat_green = _make_overlay_mat("AccessGreenMat", (0.16, 0.78, 0.34, 0.34))
        mat_yellow = _make_overlay_mat("AccessYellowMat", (0.95, 0.80, 0.16, 0.34))
        mat_orange = _make_overlay_mat("AccessOrangeMat", (0.98, 0.45, 0.10, 0.40))
        mat_red = _make_overlay_mat("AccessRedMat", (0.90, 0.16, 0.16, 0.38))

        _build_mask_mesh("Access_Turn360_Green", green_clean, ox, oy, step, 0.014, mat_green, (0.16, 0.78, 0.34, 0.36), acc_col)
        _build_mask_mesh("Access_PassOnly_Yellow", yellow_mask, ox, oy, step, 0.014, mat_yellow, (0.95, 0.80, 0.16, 0.36), acc_col)
        _build_mask_mesh("Access_SwingZone_Orange", orange_mask, ox, oy, step, 0.016, mat_orange, (0.98, 0.45, 0.10, 0.42), acc_col)
        _build_mask_mesh("Access_TightOrBlocked_Red", red_mask, ox, oy, step, 0.014, mat_red, (0.90, 0.16, 0.16, 0.40), acc_col)

        report_payload = {
            "wheelchair_cm": [round(wheelchair_w * 100), round(wheelchair_l * 100)],
            "turn_diam_cm": round(turn_diam * 100),
            "rooms": room_reports,
            "openings": opening_reports,
        }
        acc_col["report_json"] = json.dumps(report_payload)

    return {
        "wheelchair_cm": [round(wheelchair_w * 100), round(wheelchair_l * 100)],
        "turn_diam_cm": round(turn_diam * 100),
        "rooms": room_reports,
        "openings": opening_reports,
    }


if __name__ == "__main__":
    res = run_accessibility_analysis()
    print("=== WHEELCHAIR ACCESSIBILITY REPORT ===")
    print(f"Wheelchair: {res['wheelchair_cm'][0]}x{res['wheelchair_cm'][1]} cm | Turning circle: Ø {res['turn_diam_cm']} cm\n")
    print("ROOMS:")
    for r in res["rooms"]:
        st = "OK (360°)" if (r["reachable"] and r["turn_150_ok"]) else ("PASS ONLY" if r["reachable"] else "BLOCKED")
        print(f"  {r['room']:14s}: {st:10s} | reach={r['reachable_pct']:5.1f}% | max_turn=Ø {r['max_turn_cm']:5.1f} cm | free={r['free_m2']:.2f} m2")
    print("\nDOORS & APPLIANCE OPENINGS:")
    for op in res["openings"]:
        rooms_s = ",".join(op["rooms"])
        print(f"  [{op['status']:15s}] {op['label']:32s} ({op['name']}, rooms={rooms_s}, safe_poses={op['safe_poses']})")
