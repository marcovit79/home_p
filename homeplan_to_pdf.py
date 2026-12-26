#!/usr/bin/env python3
"""
Generate a crisp, true-vector architectural PDF from a floorplanner.space
(.homeplan.json) file in the clean 2D graphic style of floorplanner.space.

Features:
  - True architectural scale (auto-selects cleanest standard scale like 1:50, 1:75,
    1:100, 1:150, or honors an explicit --scale N).
  - Subtle 100 cm architectural background grid (optional, --no-grid to hide).
  - Soft architectural room fills extracted automatically via half-edge planar face
    traversal, with centered room names and net interior areas (m²).
  - Seamless solid walls (distinguishing exterior, interior, and low parapet walls),
    cleanly cut at door and window openings.
  - Classic floorplanner.space 2D door symbols (frame jambs, open leaf, 90° swing arc)
    and multi-line glazed window symbols.
  - Interior wall length annotations (cm or m) + overall exterior dimension chains.
  - Minimalist architectural title block, graphic scale bar, north arrow, and room
    area schedule.

Usage:
    python3 homeplan_to_pdf.py data.json [output.pdf]
    python3 homeplan_to_pdf.py data.json plan.pdf --paper A4 --scale 100 --title "Casa"
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A3, A4, LETTER, landscape, portrait
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas


# ---------------------------------------------------------------------------
# Color Palette (clean modern floorplanner.space 2D aesthetic)
# ---------------------------------------------------------------------------
COL_BG = colors.HexColor("#FFFFFF")
COL_CANVAS_BG = colors.HexColor("#FAFBFC")
COL_GRID_MINOR = colors.HexColor("#EEF2F6")
COL_GRID_MAJOR = colors.HexColor("#E2E8F0")

COL_WALL_FILL = colors.HexColor("#1E293B")       # Full-height walls (slate-800)
COL_WALL_STROKE = colors.HexColor("#0F172A")     # Crisp wall outline (slate-900)
COL_PARAPET_FILL = colors.HexColor("#64748B")    # Balcony / low walls < 2 m (slate-500)
COL_PARAPET_STROKE = colors.HexColor("#334155")

COL_DOOR_LEAF = colors.HexColor("#334155")
COL_DOOR_ARC = colors.HexColor("#94A3B8")
COL_DOOR_SWING_FILL = colors.Color(0.96, 0.62, 0.04, alpha=0.07)

COL_WIN_BG = colors.HexColor("#FFFFFF")
COL_WIN_GLASS = colors.HexColor("#DBEAFE")
COL_WIN_LINE = colors.HexColor("#2563EB")
COL_WIN_FRAME = colors.HexColor("#334155")

COL_DIM_LINE = colors.HexColor("#64748B")
COL_DIM_TEXT = colors.HexColor("#334155")
COL_DIM_PILL = colors.Color(1.0, 1.0, 1.0, alpha=0.86)
COL_EXT_DIM_LINE = colors.HexColor("#475569")
COL_EXT_DIM_TEXT = colors.HexColor("#0F172A")

COL_ROOM_NAME = colors.HexColor("#0F172A")
COL_ROOM_AREA = colors.HexColor("#64748B")

COL_HEADER_TEXT = colors.HexColor("#0F172A")
COL_MUTED_TEXT = colors.HexColor("#64748B")
COL_BORDER = colors.HexColor("#CBD5E1")

# Soft architectural room fills by room type keyword
ROOM_TINTS = {
    "balcony": colors.HexColor("#EFECE6"),
    "wet": colors.HexColor("#EFF6FF"),
    "kitchen": colors.HexColor("#FEFCE8"),
    "circulation": colors.HexColor("#F8FAFC"),
    "storage": colors.HexColor("#F1F5F9"),
    "living": colors.HexColor("#FAF8F5"),
}

STANDARD_SCALES = (25, 50, 75, 100, 125, 150, 200, 250, 300, 500)


# ---------------------------------------------------------------------------
# Geometry Helpers (matching homeplan_to_blend.py planar extraction)
# ---------------------------------------------------------------------------
def load_homeplan(filepath: Path) -> dict[str, Any]:
    with filepath.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if data.get("format") != "homeplan" or "doc" not in data:
        raise ValueError("File does not appear to be a valid floorplanner.space 'homeplan' JSON.")
    return data["doc"]


def _signed_area(pts: list[tuple[float, float]]) -> float:
    return 0.5 * sum(
        pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
        for i in range(len(pts))
    )


def _point_in_polygon(px: float, py: float, poly: list[tuple[float, float]]) -> bool:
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


def _dist_point_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _dist_to_poly_edges(px: float, py: float, poly: list[tuple[float, float]]) -> float:
    n = len(poly)
    best = 1e9
    for i in range(n):
        a = poly[i]
        b = poly[(i + 1) % n]
        d = _dist_point_to_segment(px, py, a[0], a[1], b[0], b[1])
        if d < best:
            best = d
    return best


def _visual_label_point(
    poly: list[tuple[float, float]],
    preferred: tuple[float, float] | None = None,
    label_text: str = "",
) -> tuple[float, float]:
    """Return a clean interior point so the room label text never crosses a wall."""
    if len(poly) < 3:
        return preferred or (0.0, 0.0)
    # Approximate half-width of the label in meters (rough ~0.09 m per char at 1:100)
    need_half_x = max(0.45, len(label_text) * 0.075 + 0.15)
    need_half_y = 0.28

    def _box_clearance(px: float, py: float) -> float:
        d_c = _dist_to_poly_edges(px, py, poly)
        # Penalize heavily if left/right edges of text fall outside polygon
        ok_lr = (
            _point_in_polygon(px - need_half_x, py, poly)
            and _point_in_polygon(px + need_half_x, py, poly)
            and _point_in_polygon(px, py - need_half_y, poly)
            and _point_in_polygon(px, py + need_half_y, poly)
        )
        return d_c + (2.0 if ok_lr else 0.0)

    if preferred is not None and _point_in_polygon(preferred[0], preferred[1], poly):
        if _box_clearance(preferred[0], preferred[1]) >= 2.35:
            return preferred

    min_x = min(p[0] for p in poly)
    max_x = max(p[0] for p in poly)
    min_y = min(p[1] for p in poly)
    max_y = max(p[1] for p in poly)
    nx, ny = 24, 24
    best_pt = _polygon_centroid(poly)
    best_score = _box_clearance(best_pt[0], best_pt[1]) if _point_in_polygon(best_pt[0], best_pt[1], poly) else -1.0

    for ix in range(1, nx):
        x = min_x + (max_x - min_x) * (ix / nx)
        for iy in range(1, ny):
            y = min_y + (max_y - min_y) * (iy / ny)
            if not _point_in_polygon(x, y, poly):
                continue
            sc = _box_clearance(x, y)
            if preferred is not None:
                sc -= 0.02 * math.hypot(x - preferred[0], y - preferred[1])
            if sc > best_score:
                best_score = sc
                best_pt = (x, y)
    return best_pt


def _polygon_centroid(pts: list[tuple[float, float]]) -> tuple[float, float]:
    a = _signed_area(pts)
    if abs(a) < 1e-9:
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
    cx = 0.0
    cy = 0.0
    n = len(pts)
    for i in range(n):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    return (cx / (6.0 * a), cy / (6.0 * a))


def _extract_room_faces(
    nodes_m: dict[str, tuple[float, float]],
    wall_edges: list[tuple[str, str, float, float]],
    min_area_m2: float = 0.05,
) -> list[dict[str, Any]]:
    """Extract all minimal bounded CCW faces from the planar wall graph."""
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
    rooms: list[dict[str, Any]] = []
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
                nxt = cv_nbrs[(idx - 1) % len(cv_nbrs)]
                cu, cv = cv, nxt
                steps += 1

            if cu != u or cv != v or len(face_nodes) < 3:
                continue
            pts = [nodes_m[nid] for nid in face_nodes]
            area = _signed_area(pts)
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
            inner_pts = _compute_inner_polygon(pts, thicknesses)
            net_area = abs(_signed_area(inner_pts)) if len(inner_pts) >= 3 else area
            rooms.append(
                {
                    "pts": pts,
                    "inner_pts": inner_pts,
                    "thicknesses": thicknesses,
                    "heights": heights,
                    "centerline_area": area,
                    "net_area": net_area,
                    "is_balcony": is_balcony,
                    "name": "",
                    "anchor": _polygon_centroid(inner_pts if len(inner_pts) >= 3 else pts),
                }
            )

    rooms.sort(key=lambda r: r["net_area"], reverse=True)
    return rooms


def _simplify_collinear_edges(
    pts: list[tuple[float, float]],
    thicknesses: list[float],
    angle_tol_deg: float = 2.0,
) -> tuple[list[tuple[float, float]], list[float]]:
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


def _compute_inner_polygon(
    pts: list[tuple[float, float]],
    thicknesses: list[float],
) -> list[tuple[float, float]]:
    """Offset a CCW room polygon inward by half each wall's thickness."""
    s_pts, s_th = _simplify_collinear_edges(pts, thicknesses)
    n = len(s_pts)
    offset_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for i in range(n):
        p1, p2 = s_pts[i], s_pts[(i + 1) % n]
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 1e-8:
            offset_lines.append((p1, (1.0, 0.0)))
            continue
        ux, uy = dx / length, dy / length
        nx, ny = -uy, ux  # inward normal for CCW polygon
        half_t = s_th[i] * 0.5
        offset_lines.append(((p1[0] + nx * half_t, p1[1] + ny * half_t), (ux, uy)))

    inner: list[tuple[float, float]] = []
    for i in range(n):
        q_prev, d_prev = offset_lines[(i - 1) % n]
        q_curr, d_curr = offset_lines[i]
        hit = _intersect_2d_lines(q_prev, d_prev, q_curr, d_curr)
        inner.append(hit if hit is not None else q_curr)
    return inner


def _classify_room_tint(room: dict[str, Any]):
    if room["is_balcony"]:
        return ROOM_TINTS["balcony"]
    nm = (room.get("name") or "").lower()
    if any(k in nm for k in ("bagno", "bath", "wc", "toilet", "lavanderia")):
        return ROOM_TINTS["wet"]
    if any(k in nm for k in ("cucina", "kitchen")):
        return ROOM_TINTS["kitchen"]
    if any(k in nm for k in ("ingresso", "disimpegno", "corridoio", "hall", "entry")):
        return ROOM_TINTS["circulation"]
    if any(k in nm for k in ("ripostiglio", "sgabuzzino", "closet", "storage")):
        return ROOM_TINTS["storage"]
    if any(k in nm for k in ("poggiolo", "balcon", "terrazz")):
        return ROOM_TINTS["balcony"]
    return ROOM_TINTS["living"]


def _format_length(meters: float, unit: str) -> str:
    if unit == "m":
        return f"{meters:.2f} m"
    cm = meters * 100.0
    if abs(cm - round(cm)) < 0.08:
        return f"{int(round(cm))} cm"
    return f"{cm:.1f} cm"


# ---------------------------------------------------------------------------
# PDF Renderer
# ---------------------------------------------------------------------------
def render_homeplan_pdf(
    input_json: Path,
    output_pdf: Path,
    *,
    paper: str = "A4",
    orientation: str = "landscape",
    scale: int | None = None,
    units: str | None = None,
    title: str | None = None,
    show_grid: bool = True,
    show_dims: bool = True,
    show_outer_dims: bool = True,
    show_areas: bool = True,
    show_schedule: bool = True,
    style: str = "color",
) -> dict[str, Any]:
    doc = load_homeplan(input_json)
    entities = doc.get("entities", {})
    settings = doc.get("settings", {})
    meta = doc.get("meta", {})
    levels = doc.get("levels", {})
    level_order = doc.get("levelOrder", list(levels.keys()))
    level_id = level_order[0] if level_order else None
    level_info = levels.get(level_id, {}) if level_id else {}

    disp_units = units or settings.get("displayUnits", "cm")
    if disp_units not in ("cm", "m"):
        disp_units = "cm"
    grid_mm = float(settings.get("gridSize", 100))
    # floorplanner.space uses 100 cm (1 m) major grid when gridSize=100 (cm) or 1000 mm
    major_grid_m = 1.0 if grid_mm in (100, 1000) else max(0.5, grid_mm / 1000.0)

    # 1. Extract wall nodes & walls (converted to meters)
    nodes_m: dict[str, tuple[float, float]] = {}
    walls: dict[str, dict[str, Any]] = {}
    doors: list[dict[str, Any]] = []
    windows: list[dict[str, Any]] = []
    room_entities: list[dict[str, Any]] = []

    for ent in entities.values():
        if level_id and ent.get("levelId") and ent.get("levelId") != level_id:
            continue
        etype = ent.get("type")
        props = ent.get("props", {})
        if etype == "wallNode":
            pos = props["position"]
            nodes_m[ent["id"]] = (float(pos["x"]) / 1000.0, float(pos["y"]) / 1000.0)
        elif etype == "wall":
            walls[ent["id"]] = {
                "id": ent["id"],
                "start": props["start"],
                "end": props["end"],
                "thickness": float(props.get("thickness", 150)) / 1000.0,
                "height": float(props.get("height", 2700)) / 1000.0,
            }
        elif etype == "door":
            doors.append({
                "id": ent["id"],
                "wallId": props["wallId"],
                "offset": float(props["offset"]) / 1000.0,
                "width": float(props["width"]) / 1000.0,
                "height": float(props.get("height", 2100)) / 1000.0,
                "hinge": props.get("hinge", "start"),
                "side": int(props.get("side", 1)),
            })
        elif etype == "window":
            windows.append({
                "id": ent["id"],
                "wallId": props["wallId"],
                "offset": float(props["offset"]) / 1000.0,
                "width": float(props["width"]) / 1000.0,
                "height": float(props.get("height", 1200)) / 1000.0,
                "sill": float(props.get("sill", 900)) / 1000.0,
            })
        elif etype == "room":
            anc = props.get("anchor", {})
            room_entities.append({
                "name": str(props.get("name", "")).strip(),
                "x": float(anc.get("x", 0.0)) / 1000.0,
                "y": float(anc.get("y", 0.0)) / 1000.0,
            })

    # Precompute wall geometry & openings per wall
    wall_edges: list[tuple[str, str, float, float]] = []
    wall_geom: dict[str, dict[str, Any]] = {}
    min_x, min_y = 1e9, 1e9
    max_x, max_y = -1e9, -1e9

    for wid, w in walls.items():
        if w["start"] not in nodes_m or w["end"] not in nodes_m:
            continue
        p1 = nodes_m[w["start"]]
        p2 = nodes_m[w["end"]]
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        length = math.hypot(dx, dy)
        if length < 1e-6:
            continue
        ux, uy = dx / length, dy / length
        nx, ny = -uy, ux
        ht = w["thickness"] * 0.5
        wall_edges.append((w["start"], w["end"], w["thickness"], w["height"]))
        wall_geom[wid] = {
            **w,
            "p1": p1,
            "p2": p2,
            "length": length,
            "u": (ux, uy),
            "n": (nx, ny),
            "openings": [],
        }
        for px, py in (p1, p2):
            min_x = min(min_x, px - ht)
            max_x = max(max_x, px + ht)
            min_y = min(min_y, py - ht)
            max_y = max(max_y, py + ht)

    for d in doors:
        if d["wallId"] in wall_geom:
            wall_geom[d["wallId"]]["openings"].append(("door", d))
    for win in windows:
        if win["wallId"] in wall_geom:
            wall_geom[win["wallId"]]["openings"].append(("window", win))

    # 2. Extract rooms & match room labels
    rooms = _extract_room_faces(nodes_m, wall_edges)
    for re_item in room_entities:
        rx, ry = re_item["x"], re_item["y"]
        matched = None
        for r in rooms:
            if _point_in_polygon(rx, ry, r["pts"]):
                matched = r
                break
        if matched is not None:
            matched["name"] = re_item["name"]
            ref_poly = matched["inner_pts"] if len(matched["inner_pts"]) >= 3 else matched["pts"]
            matched["anchor"] = _visual_label_point(ref_poly, (rx, ry), re_item["name"])

    # 3. Page setup & true architectural scaling
    base_size = {"A4": A4, "A3": A3, "LETTER": LETTER}.get(paper.upper(), A4)
    page_w, page_h = landscape(base_size) if orientation == "landscape" else portrait(base_size)

    margin_l = 14 * mm
    margin_r = 14 * mm
    header_h = 16 * mm
    footer_h = 22 * mm if show_schedule else 15 * mm
    margin_t = 10 * mm + header_h
    margin_b = 10 * mm + footer_h

    # Reserve inner padding inside viewport box for outer dimension chains
    dim_pad = (15 * mm) if show_outer_dims else (6 * mm)
    draw_x0 = margin_l
    draw_y0 = margin_b
    draw_w = page_w - margin_l - margin_r
    draw_h = page_h - margin_t - margin_b

    avail_w = draw_w - 2.0 * dim_pad
    avail_h = draw_h - 2.0 * dim_pad

    plan_w_m = max(0.1, max_x - min_x)
    plan_h_m = max(0.1, max_y - min_y)

    # 1 meter at scale 1:S occupies (1000 / S) mm on paper
    if scale is not None and scale > 0:
        chosen_scale = int(scale)
    else:
        chosen_scale = STANDARD_SCALES[-1]
        for s_cand in STANDARD_SCALES:
            pts_per_m = (1000.0 / s_cand) * mm
            if plan_w_m * pts_per_m <= avail_w and plan_h_m * pts_per_m <= avail_h:
                chosen_scale = s_cand
                break

    pts_per_m = (1000.0 / chosen_scale) * mm
    plan_cx = (min_x + max_x) * 0.5
    plan_cy = (min_y + max_y) * 0.5
    view_cx = draw_x0 + draw_w * 0.5
    view_cy = draw_y0 + draw_h * 0.5

    def to_pt(x_m: float, y_m: float) -> tuple[float, float]:
        return (
            view_cx + (x_m - plan_cx) * pts_per_m,
            view_cy + (y_m - plan_cy) * pts_per_m,
        )

    # 4. Begin drawing PDF
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(output_pdf), pagesize=(page_w, page_h))
    plan_title = title or meta.get("name") or input_json.stem
    if plan_title.lower() == "untitled plan":
        plan_title = f"Planimetria — {level_info.get('name', 'Ground floor')}"
    c.setTitle(plan_title)
    c.setAuthor("homeplan_to_pdf.py (floorplanner.space style)")

    # Crisp page background
    c.setFillColor(COL_BG)
    c.rect(0, 0, page_w, page_h, fill=1, stroke=0)

    # Drawing frame background & clipped architectural grid
    c.saveState()
    c.setFillColor(COL_CANVAS_BG if style == "color" else COL_BG)
    c.setStrokeColor(COL_BORDER)
    c.setLineWidth(0.6)
    c.roundRect(draw_x0, draw_y0, draw_w, draw_h, 2.5 * mm, fill=1, stroke=1)

    # Clip to drawing frame
    clip_path = c.beginPath()
    clip_path.roundRect(draw_x0, draw_y0, draw_w, draw_h, 2.5 * mm)
    c.clipPath(clip_path, stroke=0, fill=0)

    if show_grid:
        # World bounds visible inside drawing frame
        vis_x0 = plan_cx - (draw_w * 0.5) / pts_per_m
        vis_x1 = plan_cx + (draw_w * 0.5) / pts_per_m
        vis_y0 = plan_cy - (draw_h * 0.5) / pts_per_m
        vis_y1 = plan_cy + (draw_h * 0.5) / pts_per_m
        # Minor 0.5 m grid + Major 1.0 m grid aligned to world origin
        minor_step = major_grid_m * 0.5
        gx = math.floor(vis_x0 / minor_step) * minor_step
        while gx <= vis_x1:
            is_major = abs((gx / major_grid_m) - round(gx / major_grid_m)) < 1e-4
            px, _ = to_pt(gx, 0.0)
            c.setStrokeColor(COL_GRID_MAJOR if is_major else COL_GRID_MINOR)
            c.setLineWidth(0.45 if is_major else 0.25)
            c.line(px, draw_y0, px, draw_y0 + draw_h)
            gx += minor_step
        gy = math.floor(vis_y0 / minor_step) * minor_step
        while gy <= vis_y1:
            is_major = abs((gy / major_grid_m) - round(gy / major_grid_m)) < 1e-4
            _, py = to_pt(0.0, gy)
            c.setStrokeColor(COL_GRID_MAJOR if is_major else COL_GRID_MINOR)
            c.setLineWidth(0.45 if is_major else 0.25)
            c.line(draw_x0, py, draw_x0 + draw_w, py)
            gy += minor_step

    # 5. Room fills (subtle pastel tints + subtle balcony tile hatch)
    for r in rooms:
        poly = r["pts"]
        if len(poly) < 3:
            continue
        fill_col = _classify_room_tint(r) if style == "color" else colors.HexColor("#F8FAFC")
        p = c.beginPath()
        x0, y0 = to_pt(poly[0][0], poly[0][1])
        p.moveTo(x0, y0)
        for vx, vy in poly[1:]:
            p.lineTo(*to_pt(vx, vy))
        p.close()
        c.setFillColor(fill_col)
        c.drawPath(p, fill=1, stroke=0)

        # Subtle tile lines on balconies (Poggiolo)
        if r["is_balcony"] and style == "color":
            c.saveState()
            c.clipPath(p, stroke=0, fill=0)
            r_min_x = min(v[0] for v in poly)
            r_max_x = max(v[0] for v in poly)
            r_min_y = min(v[1] for v in poly)
            r_max_y = max(v[1] for v in poly)
            c.setStrokeColor(colors.HexColor("#E2DDD3"))
            c.setLineWidth(0.3)
            tile = 0.40  # 40 cm balcony tiles
            tx = math.floor(r_min_x / tile) * tile
            while tx <= r_max_x:
                c.line(*to_pt(tx, r_min_y), *to_pt(tx, r_max_y))
                tx += tile
            ty = math.floor(r_min_y / tile) * tile
            while ty <= r_max_y:
                c.line(*to_pt(r_min_x, ty), *to_pt(r_max_x, ty))
                ty += tile
            c.restoreState()

    # 6. Walls — Two-pass seamless solid fills with clean square node caps and opening cutouts
    #    Split each wall around doors & windows into solid wall segments.
    def _draw_wall_quad(ax: float, ay: float, bx: float, by: float, nx: float, ny: float, ht: float, fill_col, stroke_col=None):
        q = [
            to_pt(ax - nx * ht, ay - ny * ht),
            to_pt(bx - nx * ht, by - ny * ht),
            to_pt(bx + nx * ht, by + ny * ht),
            to_pt(ax + nx * ht, ay + ny * ht),
        ]
        path = c.beginPath()
        path.moveTo(q[0][0], q[0][1])
        for qx, qy in q[1:]:
            path.lineTo(qx, qy)
        path.close()
        c.setFillColor(fill_col)
        if stroke_col is not None:
            c.setStrokeColor(stroke_col)
            c.setLineWidth(0.4)
            c.drawPath(path, fill=1, stroke=1)
        else:
            c.drawPath(path, fill=1, stroke=0)

    # First draw wall-node junction squares so every L/T/+-corner fuses seamlessly without gaps
    node_max_thick: dict[str, tuple[float, bool]] = {}
    for w in wall_geom.values():
        is_low = w["height"] < 2.0
        for nid in (w["start"], w["end"]):
            prev = node_max_thick.get(nid)
            if prev is None or w["thickness"] > prev[0] or (prev[1] and not is_low):
                node_max_thick[nid] = (
                    max(w["thickness"], prev[0] if prev else 0.0),
                    is_low and (prev[1] if prev else True),
                )

    for nid, (thick, is_low_only) in node_max_thick.items():
        px, py = nodes_m[nid]
        ht = thick * 0.5
        c.setFillColor(COL_PARAPET_FILL if is_low_only else COL_WALL_FILL)
        x0, y0 = to_pt(px - ht, py - ht)
        x1, y1 = to_pt(px + ht, py + ht)
        c.rect(x0, y0, x1 - x0, y1 - y0, fill=1, stroke=0)

    # Draw solid wall segments (skipping door & window spans)
    # Draw low walls first so full-height walls win at junctions
    ordered_walls = sorted(wall_geom.values(), key=lambda w: (0 if w["height"] < 2.0 else 1, w["thickness"]))
    for w in ordered_walls:
        p1 = w["p1"]
        ux, uy = w["u"]
        nx, ny = w["n"]
        ht = w["thickness"] * 0.5
        L = w["length"]
        is_low = w["height"] < 2.0
        fill_col = COL_PARAPET_FILL if is_low else COL_WALL_FILL

        cuts = []
        for _kind, op in w["openings"]:
            c0 = max(0.0, op["offset"] - op["width"] * 0.5)
            c1 = min(L, op["offset"] + op["width"] * 0.5)
            if c1 > c0:
                cuts.append((c0, c1))
        cuts.sort()

        # Merge overlapping cuts if any
        merged: list[tuple[float, float]] = []
        for c0, c1 in cuts:
            if merged and c0 <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], c1))
            else:
                merged.append((c0, c1))

        cursor = 0.0
        segs: list[tuple[float, float]] = []
        for c0, c1 in merged:
            if c0 > cursor + 1e-4:
                segs.append((cursor, c0))
            cursor = max(cursor, c1)
        if cursor < L - 1e-4:
            segs.append((cursor, L))

        for s0, s1 in segs:
            ax, ay = p1[0] + ux * s0, p1[1] + uy * s0
            bx, by = p1[0] + ux * s1, p1[1] + uy * s1
            _draw_wall_quad(ax, ay, bx, by, nx, ny, ht, fill_col)

        # Crisp end-cap edges along openings
        c.setStrokeColor(COL_PARAPET_STROKE if is_low else COL_WALL_STROKE)
        c.setLineWidth(0.55)
        for c0, c1 in merged:
            for pos in (c0, c1):
                cx, cy = p1[0] + ux * pos, p1[1] + uy * pos
                c.line(*to_pt(cx - nx * ht, cy - ny * ht), *to_pt(cx + nx * ht, cy + ny * ht))

    # 7. Windows — Crisp floorplanner.space multi-line glazed architectural symbol
    for win in windows:
        w = wall_geom.get(win["wallId"])
        if not w:
            continue
        p1 = w["p1"]
        ux, uy = w["u"]
        nx, ny = w["n"]
        ht = w["thickness"] * 0.5
        s0 = win["offset"] - win["width"] * 0.5
        s1 = win["offset"] + win["width"] * 0.5
        ax, ay = p1[0] + ux * s0, p1[1] + uy * s0
        bx, by = p1[0] + ux * s1, p1[1] + uy * s1

        # White wall cutout + light blue glass band
        _draw_wall_quad(ax, ay, bx, by, nx, ny, ht, COL_WIN_BG)
        if style == "color":
            _draw_wall_quad(ax, ay, bx, by, nx, ny, ht * 0.42, COL_WIN_GLASS)

        # Outer wall-face sill lines
        c.setStrokeColor(COL_WIN_FRAME)
        c.setLineWidth(0.55)
        for side_s in (-1.0, 1.0):
            c.line(
                *to_pt(ax + nx * ht * side_s, ay + ny * ht * side_s),
                *to_pt(bx + nx * ht * side_s, by + ny * ht * side_s),
            )
        # Jamb end ticks
        for px, py in ((ax, ay), (bx, by)):
            c.line(*to_pt(px - nx * ht, py - ny * ht), *to_pt(px + nx * ht, py + ny * ht))

        # Twin central glazing lines
        c.setStrokeColor(COL_WIN_LINE if style == "color" else COL_WIN_FRAME)
        c.setLineWidth(0.75)
        for g_off in (-ht * 0.22, ht * 0.22):
            c.line(
                *to_pt(ax + nx * g_off, ay + ny * g_off),
                *to_pt(bx + nx * g_off, by + ny * g_off),
            )

    # 8. Doors — Clean architectural jambs, leaf blade, and 90° swing arc
    for d in doors:
        w = wall_geom.get(d["wallId"])
        if not w:
            continue
        p1 = w["p1"]
        ux, uy = w["u"]
        ht = w["thickness"] * 0.5
        side_sign = 1.0 if d["side"] >= 0 else -1.0
        nx, ny = -uy * side_sign, ux * side_sign

        ox = p1[0] + ux * d["offset"]
        oy = p1[1] + uy * d["offset"]
        hw = d["width"] * 0.5

        if d["hinge"] == "end":
            hx = ox + ux * hw + nx * ht
            hy = oy + uy * hw + ny * ht
            closed_dir = (-ux, -uy)
        else:
            hx = ox - ux * hw + nx * ht
            hy = oy - uy * hw + ny * ht
            closed_dir = (ux, uy)
        open_dir = (nx, ny)
        R = d["width"]

        # Subtle threshold dashed line across opening
        c.saveState()
        c.setStrokeColor(colors.HexColor("#CBD5E1"))
        c.setLineWidth(0.35)
        c.setDash([2, 2])
        c.line(
            *to_pt(ox - ux * hw, oy - uy * hw),
            *to_pt(ox + ux * hw, oy + uy * hw),
        )
        c.restoreState()

        # Subtle translucent swing fill (in color style) + crisp 90° arc
        arc_pts = []
        segs = 24
        for k in range(segs + 1):
            theta = (math.pi * 0.5) * (k / segs)
            ct, st = math.cos(theta), math.sin(theta)
            px = hx + (closed_dir[0] * ct + open_dir[0] * st) * R
            py = hy + (closed_dir[1] * ct + open_dir[1] * st) * R
            arc_pts.append(to_pt(px, py))

        h_pt = to_pt(hx, hy)
        if style == "color":
            sp = c.beginPath()
            sp.moveTo(h_pt[0], h_pt[1])
            for apx, apy in arc_pts:
                sp.lineTo(apx, apy)
            sp.close()
            c.setFillColor(COL_DOOR_SWING_FILL)
            c.drawPath(sp, fill=1, stroke=0)

        # 90° dashed architectural swing arc
        c.saveState()
        c.setStrokeColor(COL_DOOR_ARC)
        c.setLineWidth(0.55)
        c.setDash([2.2, 1.8])
        ap = c.beginPath()
        ap.moveTo(arc_pts[0][0], arc_pts[0][1])
        for apx, apy in arc_pts[1:]:
            ap.lineTo(apx, apy)
        c.drawPath(ap, fill=0, stroke=1)
        c.restoreState()

        # Door leaf blade (thick crisp bar open at 90°)
        leaf_thick = 0.045  # 4.5 cm architectural leaf visual thickness
        tip_x = hx + open_dir[0] * R
        tip_y = hy + open_dir[1] * R
        # Leaf extends inward toward closed_dir by leaf_thick
        l0 = to_pt(hx, hy)
        l1 = to_pt(tip_x, tip_y)
        l2 = to_pt(tip_x + closed_dir[0] * leaf_thick, tip_y + closed_dir[1] * leaf_thick)
        l3 = to_pt(hx + closed_dir[0] * leaf_thick, hy + closed_dir[1] * leaf_thick)
        lp = c.beginPath()
        lp.moveTo(*l0)
        lp.lineTo(*l1)
        lp.lineTo(*l2)
        lp.lineTo(*l3)
        lp.close()
        c.setFillColor(COL_WIN_BG)
        c.setStrokeColor(COL_DOOR_LEAF)
        c.setLineWidth(0.75)
        c.drawPath(lp, fill=1, stroke=1)

    # 9. Interior Room Wall Dimensions (clean pill-backed cm labels inside each room)
    placed_labels: list[tuple[float, float, float, float]] = []

    def _overlaps_existing(x0: float, y0: float, x1: float, y1: float) -> bool:
        for ox0, oy0, ox1, oy1 in placed_labels:
            if not (x1 < ox0 or x0 > ox1 or y1 < oy0 or y0 > oy1):
                return True
        return False

    # Reserve room label boxes first so wall dimensions never collide with room titles!
    room_label_data: list[tuple[dict[str, Any], float, float]] = []
    for r in rooms:
        ax, ay = to_pt(r["anchor"][0], r["anchor"][1])
        room_label_data.append((r, ax, ay))
        box_w = max(36.0, len(r.get("name") or "") * 4.8 + 8.0)
        box_h = 18.0 if show_areas else 11.0
        placed_labels.append((ax - box_w * 0.5, ay - box_h * 0.5, ax + box_w * 0.5, ay + box_h * 0.5))

    if show_dims:
        dim_font = 6.2
        inset_m = 0.20  # 20 cm inset from interior wall face
        for r in rooms:
            ipts = r["inner_pts"]
            n = len(ipts)
            if n < 3:
                continue
            for i in range(n):
                a = ipts[i]
                b = ipts[(i + 1) % n]
                dx, dy = b[0] - a[0], b[1] - a[1]
                length = math.hypot(dx, dy)
                if length < 0.45:  # skip tiny architectural jogs < 45 cm
                    continue
                ux, uy = dx / length, dy / length
                nx, ny = -uy, ux  # inward normal for CCW room

                # Dimension line slightly inset from inner wall face
                pa_m = (a[0] + nx * inset_m, a[1] + ny * inset_m)
                pb_m = (b[0] + nx * inset_m, b[1] + ny * inset_m)
                mid_m = ((pa_m[0] + pb_m[0]) * 0.5, (pa_m[1] + pb_m[1]) * 0.5)
                if not _point_in_polygon(mid_m[0], mid_m[1], r["pts"]):
                    continue

                pa = to_pt(*pa_m)
                pb = to_pt(*pb_m)
                seg_pt_len = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
                if seg_pt_len < 22.0:
                    continue

                text = _format_length(length, disp_units)
                tw = c.stringWidth(text, "Helvetica", dim_font)
                pad_x, pad_y = 2.2, 1.4
                mx, my = (pa[0] + pb[0]) * 0.5, (pa[1] + pb[1]) * 0.5

                # Readable angle (-90..+90 deg)
                ang_deg = math.degrees(math.atan2(pb[1] - pa[1], pb[0] - pa[0]))
                if ang_deg > 90.0:
                    ang_deg -= 180.0
                elif ang_deg <= -90.0:
                    ang_deg += 180.0

                # Approximate axis-aligned footprint for collision avoidance
                rad = math.radians(ang_deg)
                bw = abs((tw + 2 * pad_x) * math.cos(rad)) + abs((dim_font + 2 * pad_y) * math.sin(rad))
                bh = abs((tw + 2 * pad_x) * math.sin(rad)) + abs((dim_font + 2 * pad_y) * math.cos(rad))

                if _overlaps_existing(mx - bw * 0.5, my - bh * 0.5, mx + bw * 0.5, my + bh * 0.5):
                    continue
                placed_labels.append((mx - bw * 0.5, my - bh * 0.5, mx + bw * 0.5, my + bh * 0.5))

                # Subtle dimension line + short perpendicular end ticks
                c.setStrokeColor(COL_DIM_LINE)
                c.setLineWidth(0.35)
                c.line(pa[0], pa[1], pb[0], pb[1])
                tnx = -(pb[1] - pa[1]) / seg_pt_len * 2.2
                tny = (pb[0] - pa[0]) / seg_pt_len * 2.2
                c.line(pa[0] - tnx, pa[1] - tny, pa[0] + tnx, pa[1] + tny)
                c.line(pb[0] - tnx, pb[1] - tny, pb[0] + tnx, pb[1] + tny)

                # Pill-backed rotated label
                c.saveState()
                c.translate(mx, my)
                c.rotate(ang_deg)
                c.setFillColor(COL_DIM_PILL)
                c.roundRect(
                    -(tw * 0.5 + pad_x),
                    -(dim_font * 0.5 + pad_y - 0.5),
                    tw + 2 * pad_x,
                    dim_font + 2 * pad_y,
                    1.6,
                    fill=1,
                    stroke=0,
                )
                c.setFillColor(COL_DIM_TEXT)
                c.setFont("Helvetica", dim_font)
                c.drawCentredString(0.0, -dim_font * 0.34, text)
                c.restoreState()

    # 10. Room Name & Net Area Stamps (drawn crisp on top of dims)
    for r, ax, ay in room_label_data:
        rname = r.get("name") or ""
        area_str = f"{r['net_area']:.1f} m²"
        # Adaptive font size for smaller rooms
        r_font = 8.0 if r["net_area"] >= 8.0 else 6.8
        a_font = 6.6 if r["net_area"] >= 8.0 else 5.8

        c.setFont("Helvetica-Bold", r_font)
        nw = c.stringWidth(rname, "Helvetica-Bold", r_font) if rname else 0.0
        aw = c.stringWidth(area_str, "Helvetica", a_font) if show_areas else 0.0
        pw = max(nw, aw) + 6.0
        ph = (r_font + a_font + 5.5) if (rname and show_areas) else (r_font + 4.5)

        c.setFillColor(colors.Color(1.0, 1.0, 1.0, alpha=0.72))
        c.roundRect(ax - pw * 0.5, ay - ph * 0.5, pw, ph, 2.2, fill=1, stroke=0)

        if rname and show_areas:
            c.setFillColor(COL_ROOM_NAME)
            c.setFont("Helvetica-Bold", r_font)
            c.drawCentredString(ax, ay + 1.2, rname)
            c.setFillColor(COL_ROOM_AREA)
            c.setFont("Helvetica", a_font)
            c.drawCentredString(ax, ay - a_font - 1.0, area_str)
        elif rname:
            c.setFillColor(COL_ROOM_NAME)
            c.setFont("Helvetica-Bold", r_font)
            c.drawCentredString(ax, ay - r_font * 0.35, rname)
        elif show_areas:
            c.setFillColor(COL_ROOM_AREA)
            c.setFont("Helvetica", a_font)
            c.drawCentredString(ax, ay - a_font * 0.35, area_str)

    # 11. Overall Exterior Dimension Chains (Top total width & Left total depth)
    if show_outer_dims:
        bx0, by0 = to_pt(min_x, min_y)
        bx1, by1 = to_pt(max_x, max_y)
        ext_off = 8.0 * mm
        tick = 2.6

        def _draw_outer_dim(p0: tuple[float, float], p1: tuple[float, float], ref0: tuple[float, float], ref1: tuple[float, float], label: str, vertical: bool = False):
            c.setStrokeColor(COL_EXT_DIM_LINE)
            c.setLineWidth(0.5)
            # Extension lines
            c.setDash([])
            c.setStrokeColor(colors.HexColor("#94A3B8"))
            c.line(ref0[0], ref0[1], p0[0], p0[1])
            c.line(ref1[0], ref1[1], p1[0], p1[1])
            # Main dim line
            c.setStrokeColor(COL_EXT_DIM_LINE)
            c.setLineWidth(0.6)
            c.line(p0[0], p0[1], p1[0], p1[1])
            # Architectural 45° slash ticks
            for px, py in (p0, p1):
                c.line(px - tick, py - tick, px + tick, py + tick)

            mx, my = (p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5
            ef = 7.5
            tw = c.stringWidth(label, "Helvetica-Bold", ef)
            c.saveState()
            c.translate(mx, my)
            if vertical:
                c.rotate(90.0)
            c.setFillColor(COL_CANVAS_BG if style == "color" else COL_BG)
            c.rect(-(tw * 0.5 + 3.0), -ef * 0.55, tw + 6.0, ef + 2.0, fill=1, stroke=0)
            c.setFillColor(COL_EXT_DIM_TEXT)
            c.setFont("Helvetica-Bold", ef)
            c.drawCentredString(0.0, -ef * 0.34, label)
            c.restoreState()

        # Top overall width
        _draw_outer_dim(
            (bx0, by1 + ext_off), (bx1, by1 + ext_off),
            (bx0, by1 + 2.0 * mm), (bx1, by1 + 2.0 * mm),
            _format_length(plan_w_m, disp_units),
            vertical=False,
        )
        # Left overall depth
        _draw_outer_dim(
            (bx0 - ext_off, by0), (bx0 - ext_off, by1),
            (bx0 - 2.0 * mm, by0), (bx0 - 2.0 * mm, by1),
            _format_length(plan_h_m, disp_units),
            vertical=True,
        )

    c.restoreState()  # End drawing frame clip

    # 12. Minimalist Architectural Header
    top_y = page_h - 12 * mm
    c.setFillColor(COL_HEADER_TEXT)
    c.setFont("Helvetica-Bold", 13.5)
    c.drawString(margin_l, top_y, plan_title)

    ceiling_cm = round(float(level_info.get("height", 2700)) / 10.0)
    total_net_m2 = sum(r["net_area"] for r in rooms if not r["is_balcony"])
    balcony_m2 = sum(r["net_area"] for r in rooms if r["is_balcony"])
    sub_parts = [
        f"Livello: {level_info.get('name', 'Ground floor')}",
        f"H soffitto: {ceiling_cm} cm",
        f"Superficie netta interna: {total_net_m2:.1f} m²",
    ]
    if balcony_m2 > 0.05:
        sub_parts.append(f"Esterni/Poggiolo: {balcony_m2:.1f} m²")
    c.setFillColor(COL_MUTED_TEXT)
    c.setFont("Helvetica", 8.2)
    c.drawString(margin_l, top_y - 4.8 * mm, "  ·  ".join(sub_parts))

    # Scale pill badge on top-right
    scale_text = f"SCALA 1:{chosen_scale}"
    c.setFont("Helvetica-Bold", 8.5)
    sw = c.stringWidth(scale_text, "Helvetica-Bold", 8.5) + 12.0
    pill_x = page_w - margin_r - sw
    pill_y = top_y - 2.2 * mm
    c.setFillColor(colors.HexColor("#F1F5F9"))
    c.setStrokeColor(COL_BORDER)
    c.setLineWidth(0.5)
    c.roundRect(pill_x, pill_y, sw, 6.2 * mm, 2.0 * mm, fill=1, stroke=1)
    c.setFillColor(COL_HEADER_TEXT)
    c.drawCentredString(pill_x + sw * 0.5, pill_y + 1.9 * mm, scale_text)

    # Subtle North Arrow right next to the scale pill
    na_x = pill_x - 8.5 * mm
    na_y = pill_y + 3.1 * mm
    na_r = 3.2 * mm
    c.setStrokeColor(COL_HEADER_TEXT)
    c.setLineWidth(0.6)
    c.circle(na_x, na_y, na_r, fill=0, stroke=1)
    np_path = c.beginPath()
    np_path.moveTo(na_x, na_y + na_r - 0.6)
    np_path.lineTo(na_x - 1.5 * mm, na_y - 1.2 * mm)
    np_path.lineTo(na_x, na_y - 0.4 * mm)
    np_path.lineTo(na_x + 1.5 * mm, na_y - 1.2 * mm)
    np_path.close()
    c.setFillColor(COL_HEADER_TEXT)
    c.drawPath(np_path, fill=1, stroke=0)
    c.setFont("Helvetica-Bold", 5.5)
    c.drawCentredString(na_x, na_y + na_r + 1.0 * mm, "N")

    # 13. Footer: True Graphic Scale Bar + Compact Room Area Schedule
    foot_y = 10.5 * mm
    # Graphic scale bar (5 m or 4 m depending on scale)
    bar_meters = 5 if (5.0 * pts_per_m <= 75 * mm) else 3
    bar_x = margin_l
    bar_y = foot_y + 3.5 * mm
    bar_h = 2.0 * mm
    for m_i in range(bar_meters):
        sx0 = bar_x + m_i * pts_per_m
        c.setFillColor(COL_WALL_FILL if (m_i % 2 == 0) else COL_BG)
        c.setStrokeColor(COL_WALL_FILL)
        c.setLineWidth(0.5)
        c.rect(sx0, bar_y, pts_per_m, bar_h, fill=1, stroke=1)
    c.setFillColor(COL_MUTED_TEXT)
    c.setFont("Helvetica", 6.5)
    for m_i in range(bar_meters + 1):
        lbl = f"{m_i} m" if m_i == bar_meters else str(m_i)
        c.drawCentredString(bar_x + m_i * pts_per_m, bar_y - 3.0 * mm, lbl)
    c.setFont("Helvetica-Bold", 6.8)
    c.setFillColor(COL_HEADER_TEXT)
    c.drawString(bar_x, bar_y + 3.2 * mm, f"Scala 1:{chosen_scale}  ({disp_units})")

    # Compact room area schedule on the right half of footer
    if show_schedule and rooms:
        sched_x0 = bar_x + bar_meters * pts_per_m + 12 * mm
        sched_w = (page_w - margin_r) - sched_x0
        if sched_w > 65 * mm:
            named_rooms = [r for r in rooms if r.get("name")]
            cols = 3 if len(named_rooms) > 8 else 2
            col_w = sched_w / cols
            rows_per_col = max(1, math.ceil(len(named_rooms) / cols))
            c.setFont("Helvetica-Bold", 6.6)
            c.setFillColor(COL_HEADER_TEXT)
            c.drawString(sched_x0, foot_y + 11.2 * mm, "RIEPILOGO SUPERFICI NETTE")
            c.setStrokeColor(COL_BORDER)
            c.setLineWidth(0.4)
            c.line(sched_x0, foot_y + 10.2 * mm, page_w - margin_r, foot_y + 10.2 * mm)

            row_h = min(2.9 * mm, (10.0 * mm) / max(1, rows_per_col))
            for idx, r in enumerate(named_rooms):
                ci = idx // rows_per_col
                ri = idx % rows_per_col
                rx = sched_x0 + ci * col_w
                ry = foot_y + 7.6 * mm - ri * row_h
                c.setFillColor(COL_DIM_TEXT)
                c.setFont("Helvetica", 6.3)
                c.drawString(rx, ry, r["name"])
                c.setFillColor(COL_MUTED_TEXT)
                c.drawRightString(rx + col_w - 4.0 * mm, ry, f"{r['net_area']:.1f} m²")

    c.showPage()
    c.save()

    return {
        "output_pdf": str(output_pdf),
        "paper": f"{paper.upper()} {orientation}",
        "scale": f"1:{chosen_scale}",
        "rooms": len(rooms),
        "walls": len(wall_geom),
        "doors": len(doors),
        "windows": len(windows),
        "total_net_m2": round(total_net_m2, 2),
        "balcony_m2": round(balcony_m2, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="homeplan_to_pdf.py",
        description="Generate a floorplanner.space-style vector PDF from a .homeplan.json file.",
    )
    parser.add_argument("input_json", help="Path to data.json (.homeplan.json)")
    parser.add_argument("output_pdf", nargs="?", default=None, help="Output PDF path (default: <input>.pdf)")
    parser.add_argument("--paper", choices=("A4", "A3", "LETTER"), default="A4", help="Paper size (default: A4)")
    parser.add_argument("--orientation", choices=("landscape", "portrait"), default="landscape", help="Page orientation")
    parser.add_argument("--scale", type=int, default=None, help="Exact scale denominator (e.g. 100 for 1:100; default: auto)")
    parser.add_argument("--units", choices=("cm", "m"), default=None, help="Override display units (default: from JSON)")
    parser.add_argument("--title", default=None, help="Custom plan title in header")
    parser.add_argument("--style", choices=("color", "mono"), default="color", help="Color-tinted rooms or monochrome technical")
    parser.add_argument("--no-grid", action="store_true", help="Hide background metric grid")
    parser.add_argument("--no-dims", action="store_true", help="Hide interior wall dimensions")
    parser.add_argument("--no-outer-dims", action="store_true", help="Hide overall exterior dimensions")
    parser.add_argument("--no-areas", action="store_true", help="Hide m² room areas")
    parser.add_argument("--no-schedule", action="store_true", help="Hide footer room area schedule")

    args = parser.parse_args()
    in_path = Path(args.input_json).resolve()
    out_path = Path(args.output_pdf).resolve() if args.output_pdf else in_path.with_suffix(".pdf")

    info = render_homeplan_pdf(
        in_path,
        out_path,
        paper=args.paper,
        orientation=args.orientation,
        scale=args.scale,
        units=args.units,
        title=args.title,
        show_grid=not args.no_grid,
        show_dims=not args.no_dims,
        show_outer_dims=not args.no_outer_dims,
        show_areas=not args.no_areas,
        show_schedule=not args.no_schedule,
        style=args.style,
    )
    print(
        f"Generated {info['output_pdf']} ({info['paper']}, scale {info['scale']}) — "
        f"{info['rooms']} rooms, {info['walls']} walls, {info['doors']} doors, {info['windows']} windows | "
        f"Net interior: {info['total_net_m2']} m² (+ {info['balcony_m2']} m² outdoor)"
    )


if __name__ == "__main__":
    main()
