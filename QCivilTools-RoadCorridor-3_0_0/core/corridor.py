# -*- coding: utf-8 -*-
"""
QCT Road Corridor - Corridor cross-section engine
-----------------------------------------------------
Resolves a cross-section template as an ordered dependency chain radiating
outward from the centreline, per row type (SL):

    SL=0 (Point)      : H and V required, exact fixed coordinate.
                         Grade ignored. Thickness optional.
    SL=1 (Slope)       : ONE fixed direction (Grade's sign - always the
                         designer's explicit choice: >0 = UP, <0 = DOWN).
    SL=2 (Auto-Slope)  : BIDIRECTIONAL - direction is auto-detected per
                         station by comparing the starting point to the
                         target surface at that location: above the
                         surface -> slope DOWN to meet it, below -> slope
                         UP. Grade's sign is not used for SL=2, only its
                         magnitude.

For BOTH SL=1 and SL=2, once the direction (rise/run) is known, the
stopping rule is identical: H and V blank/0 -> project until the target
surface is crossed. H and/or V > 0 -> stop at whichever of {reaching H,
reaching V, crossing the target surface} comes first (the surface is
always an active condition, never only a fallback). Thickness optional
on SL=0/SL=1; must be 0 on SL=2.

The template must include exactly one SL=0 row with H=0 (or H left
blank/0) marking the centreline - rows before it are the left side
(resolved nearest-centreline-outward), rows after it are the right side
(resolved the same way in the other direction).

Subgrade points (core.CrossSection.subgrade_points) are generated
wherever a row's Thickness > 0 (offset straight down by that thickness),
AND at every daylight/surface-catch point regardless of thickness - the
subgrade surface needs to tie into the existing ground at the daylight
edges to be a closed, usable model.

Pure Python/numpy-free (only math) except for the injected sample_fn
callback (so this stays independently testable without QGIS - the caller
supplies a plain `sample_fn(x, y) -> float|None` wrapping whatever raster
access it likes).
"""

import math
from dataclasses import dataclass, field


@dataclass
class TemplatePoint:
    sl: int                    # 0=Point, 1=Slope, 2=Auto-Slope
    h: float = None            # required for SL=0; optional H limit for SL=1/SL=2
    v: float = None            # required for SL=0; optional V limit for SL=1/SL=2
    grade: float = None        # ignored for SL=0; required (nonzero) for SL=1/SL=2
    thickness: float = 0.0     # m; > 0 means a layer this thick sits below this point (SL=2 must be 0)
    description: str = ""


@dataclass
class CrossSectionTemplate:
    points: list   # list[TemplatePoint], in table order (left edge ... centreline ... right edge)


@dataclass
class SectionPoint:
    offset: float
    x: float
    y: float
    z: float
    kind: str            # 'point', 'slope', 'daylight', 'subgrade'
    description: str = ""
    row_index: int = None  # index into the original template.points - identifies
                            # the same "feature" (e.g. pavement edge) across every
                            # station, for road-string export


@dataclass
class CrossSection:
    chainage: float
    center_x: float
    center_y: float
    design_elev: float
    tangent_angle: float = 0.0   # radians - needed to resample the ground line for charting
    points: list = field(default_factory=list)          # list[SectionPoint] - top surface, left to right
    subgrade_points: list = field(default_factory=list)  # list[SectionPoint] - layer-bottom + daylight tie-in points
    warnings: list = field(default_factory=list)


class TemplateError(ValueError):
    """Raised for template definition problems (missing centreline,
    missing/zero Grade on a Slope row, etc.) - distinct from a per-station
    daylighting failure, which is reported as a warning instead."""


def _find_centerline_index(points):
    for i, p in enumerate(points):
        if p.sl == 0 and (p.h is None or abs(p.h) < 1e-9):
            return i
    return None


def _rise_per_run(grade, row_index):
    """Fixed-direction rise/run for SL=1 (Slope) - sign always the
    designer's explicit choice, never inferred. >0 = UP, <0 = DOWN."""
    if grade is None or grade == 0:
        raise TemplateError(
            f"Row {row_index + 1}: Grade is required (and non-zero) for a "
            f"Slope/Auto-Slope row - sign chooses fixed UP (>0) or DOWN (<0).")
    n = abs(grade)
    return 1.0 / n if grade > 0 else -1.0 / n


def _grade_magnitude(grade, row_index):
    """Magnitude-only extraction for SL=2 (Auto-Slope) - direction is
    auto-detected from the surface, not taken from Grade's sign."""
    if grade is None or grade == 0:
        raise TemplateError(
            f"Row {row_index + 1}: Grade is required (and non-zero) for an "
            f"Auto-Slope row - magnitude only, direction is auto-detected.")
    return abs(grade)


def _search_to_surface(cursor_h, cursor_v, direction, rise_per_run, center_x, center_y,
                        normal_x, normal_y, sample_fn, max_distance, step):
    """Marches outward from (cursor_h, cursor_v) [cursor_v already an
    absolute world Z] at the given fixed grade until the surface is
    crossed. Returns (SectionPoint | None, warning_or_None)."""
    prev_run = 0.0
    x0 = center_x + normal_x * cursor_h
    y0 = center_y + normal_y * cursor_h
    g0 = sample_fn(x0, y0)
    prev_diff = None if g0 is None else g0 - cursor_v

    run = step
    while run <= max_distance:
        offset = cursor_h + direction * run
        x = center_x + normal_x * offset
        y = center_y + normal_y * offset
        slope_elev = cursor_v + rise_per_run * run
        ground = sample_fn(x, y)
        if ground is None:
            prev_run, prev_diff = run, None
            run += step
            continue
        diff = ground - slope_elev
        if prev_diff is not None and (diff == 0 or (diff > 0) != (prev_diff > 0)):
            t = 0.0 if diff == prev_diff else prev_diff / (prev_diff - diff)
            catch_run = prev_run + t * (run - prev_run)
            catch_offset = cursor_h + direction * catch_run
            catch_x = center_x + normal_x * catch_offset
            catch_y = center_y + normal_y * catch_offset
            catch_z = cursor_v + rise_per_run * catch_run
            return SectionPoint(catch_offset, catch_x, catch_y, catch_z, "daylight"), None
        prev_run, prev_diff = run, diff
        run += step

    n = abs(1.0 / rise_per_run) if rise_per_run != 0 else float("inf")
    return None, f"no surface catch found within {max_distance:.0f} m (1:{n:.1f})"


def _resolve_slope_row(row, cursor_h, cursor_v, direction, rise, idx, center_x, center_y,
                        normal_x, normal_y, sample_fn, max_distance, step, warnings):
    """Shared H/V-limit-or-surface resolution for a single SL=1 or SL=2
    row, given an already-determined rise (fixed sign for SL=1,
    auto-detected for SL=2). H/V blank or 0 -> search the surface with no
    cap. H and/or V > 0 -> stop at whichever of {H, V, surface} comes
    first. Returns (pt_h, pt_v, kind) or None if unresolved (a warning
    has already been appended in that case)."""
    have_h = row.h is not None and row.h != 0
    have_v = row.v is not None and row.v != 0

    dh_for_h = abs(row.h - cursor_h) if have_h else None

    dh_for_v = None
    if have_v:
        dv = row.v - cursor_v
        if dv == 0:
            dh_for_v = 0.0
        elif (dv > 0) == (rise > 0):
            dh_for_v = abs(dv) / abs(rise) if rise != 0 else 0.0
        else:
            warnings.append(
                f"Row {idx + 1}: V={row.v:.2f} is unreachable in the "
                f"resolved slope direction (sign mismatch) - V limit "
                f"ignored here; using the H limit and/or target surface "
                f"instead.")

    candidates = [d for d in (dh_for_h, dh_for_v) if d is not None]
    cap_run = min(candidates) if candidates else None

    effective_max = cap_run if cap_run is not None else max_distance
    catch, warn = _search_to_surface(
        cursor_h, cursor_v, direction, rise, center_x, center_y,
        normal_x, normal_y, sample_fn, effective_max, step)
    if catch is not None:
        return catch.offset, catch.z, "daylight"
    elif cap_run is not None:
        pt_h = cursor_h + direction * cap_run
        pt_v = cursor_v + rise * cap_run
        return pt_h, pt_v, "slope"
    else:
        warnings.append(f"Row {idx + 1}: {warn}")
        return None


def _resolve_side(rows, direction, start_h, start_v_abs, center_x, center_y,
                   normal_x, normal_y, sample_fn, max_distance, step, row_offset):
    """Resolves one side's rows (already ordered nearest-centreline-first)
    into a list[(SectionPoint, thickness)]. start_v_abs is the absolute
    world Z of the centreline (the starting cursor). row_offset is added
    to indices for both clearer error/warning messages and row_index
    tracking (road-string export)."""
    resolved = []
    warnings = []
    cursor_h, cursor_v = start_h, start_v_abs

    for i, row in enumerate(rows):
        idx = i + row_offset
        if row.sl == 0:
            if row.h is None or row.v is None:
                raise TemplateError(f"Row {idx + 1}: H and V are required for a Point row.")
            pt_h = row.h
            pt_v = row.v  # already converted to absolute world Z by to_abs() in the caller
            kind = "point"

        elif row.sl == 1:
            rise = _rise_per_run(row.grade, idx)
            result = _resolve_slope_row(
                row, cursor_h, cursor_v, direction, rise, idx, center_x, center_y,
                normal_x, normal_y, sample_fn, max_distance, step, warnings)
            if result is None:
                break
            pt_h, pt_v, kind = result

        elif row.sl == 2:
            n = _grade_magnitude(row.grade, idx)
            x0 = center_x + normal_x * cursor_h
            y0 = center_y + normal_y * cursor_h
            ground0 = sample_fn(x0, y0)
            if ground0 is None:
                warnings.append(
                    f"Row {idx + 1}: no surface data at the starting point - "
                    f"can't auto-detect the Auto-Slope direction.")
                break
            rise = -1.0 / n if cursor_v >= ground0 else 1.0 / n
            result = _resolve_slope_row(
                row, cursor_h, cursor_v, direction, rise, idx, center_x, center_y,
                normal_x, normal_y, sample_fn, max_distance, step, warnings)
            if result is None:
                break
            pt_h, pt_v, kind = result

        else:
            raise TemplateError(f"Row {idx + 1}: unknown SL value {row.sl!r} (must be 0, 1 or 2).")

        x = center_x + normal_x * pt_h
        y = center_y + normal_y * pt_h
        sp = SectionPoint(pt_h, x, y, pt_v, kind, row.description, row_index=idx)
        resolved.append((sp, row.thickness))
        cursor_h, cursor_v = pt_h, pt_v

    return resolved, warnings


def build_cross_section(chainage, center_x, center_y, tangent_angle, design_elev,
                         template, sample_fn, max_catch_distance=30.0, step=0.5):
    normal_x = math.sin(tangent_angle)
    normal_y = -math.cos(tangent_angle)

    section = CrossSection(chainage=chainage, center_x=center_x, center_y=center_y,
                            design_elev=design_elev, tangent_angle=tangent_angle)

    center_idx = _find_centerline_index(template.points)
    if center_idx is None:
        section.warnings.append(
            "Template has no SL=0 (Point) row with H=0 - can't resolve the "
            "centreline reference.")
        return section

    center_row = template.points[center_idx]
    center_v_rel = center_row.v if center_row.v is not None else 0.0
    center_v_abs = design_elev + center_v_rel

    def to_abs(row):
        if row.v is not None and (row.sl == 0 or row.v != 0):
            return TemplatePoint(row.sl, row.h, design_elev + row.v, row.grade,
                                  row.thickness, row.description)
        return row

    left_rows = [to_abs(r) for r in reversed(template.points[:center_idx])]
    right_rows = [to_abs(r) for r in template.points[center_idx + 1:]]

    try:
        left_resolved, left_warn = _resolve_side(
            left_rows, -1, 0.0, center_v_abs, center_x, center_y, normal_x, normal_y,
            sample_fn, max_catch_distance, step, row_offset=0)
        right_resolved, right_warn = _resolve_side(
            right_rows, +1, 0.0, center_v_abs, center_x, center_y, normal_x, normal_y,
            sample_fn, max_catch_distance, step, row_offset=center_idx + 1)
    except TemplateError as e:
        section.warnings.append(str(e))
        return section

    section.warnings.extend(left_warn)
    section.warnings.extend(right_warn)

    center_sp = SectionPoint(0.0, center_x, center_y, center_v_abs,
                              "point", center_row.description, row_index=center_idx)

    ordered = list(reversed(left_resolved)) + [(center_sp, center_row.thickness)] + right_resolved

    for sp, thickness in ordered:
        section.points.append(sp)
        if thickness and thickness > 0:
            section.subgrade_points.append(
                SectionPoint(sp.offset, sp.x, sp.y, sp.z - thickness, "subgrade",
                             sp.description, row_index=sp.row_index))
        elif sp.kind == "daylight":
            section.subgrade_points.append(
                SectionPoint(sp.offset, sp.x, sp.y, sp.z, "subgrade",
                             sp.description, row_index=sp.row_index))

    return section


def generate_cross_sections(stations, template, sample_fn, max_catch_distance=30.0, step=0.5):
    """
    stations : list of (chainage, center_x, center_y, tangent_angle, design_elev)
    Returns list[CrossSection].
    """
    return [
        build_cross_section(ch, cx, cy, ang, elev, template, sample_fn,
                             max_catch_distance, step)
        for ch, cx, cy, ang, elev in stations
    ]
