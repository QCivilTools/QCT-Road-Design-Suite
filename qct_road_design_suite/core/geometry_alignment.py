# -*- coding: utf-8 -*-
"""
QCT Road Design Suite - Horizontal Alignment Engine
-------------------------------------------------
Pure-Python/numpy geometry engine that converts a rough input line
(hand-drawn, digitised, or extracted from a corridor polygon centerline)
into a proper civil-engineering horizontal alignment:

    tangent -> [spiral in] -> circular curve -> [spiral out] -> tangent -> ...

Design constraints enforced:
    * min_radius          : no circular curve radius may be smaller than this
    * min_section         : minimum straight (tangent) run length between
                             successive curves (measured PI-to-tangent-point,
                             not PI-to-PI)
    * transition_length   : symmetric clothoid (Euler spiral) length applied
                             at entry and exit of every curve. Use 0 for pure
                             circular curves (no transitions).

No QGIS bindings are imported here on purpose - this module is unit
testable with plain Python and is imported by the plugin dialog.
"""

import math
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class PI:
    """Point of Intersection."""

    x: float
    y: float
    chainage: float = 0.0  # station along the rough alignment (informational)
    radius: float = (
        # per-PI radius override (m); None = use the fit's min_radius default
        None
    )


@dataclass
class CurveElement:
    """One horizontal curve at a PI, fully resolved."""

    pi_index: int
    # signed deflection angle (+ left / - right, per convention below)
    deflection_deg: float
    radius: float
    transition_length: float
    tangent_length: float  # total tangent distance (Ts) from PI to TS/ST
    curve_length: float  # total arc length incl. both spirals
    ok: bool  # False if constraints could not be met
    message: str = ""


@dataclass
class AlignmentResult:
    pis: list = field(default_factory=list)  # list[PI]
    curves: list = field(
        default_factory=list
    )  # list[CurveElement] (len = len(pis)-2, may contain None)
    polyline: list = field(
        default_factory=list
    )  # list[(x, y)] stationed output geometry
    stations: list = field(
        default_factory=list
    )  # list[float] chainage for each polyline vertex
    element_tags: list = field(
        default_factory=list
    )  # list[str] 'tangent'/'spiral_in'/'circular'/'spiral_out'
    pi_chainages: list = field(
        default_factory=list
    )
    # list[float] chainage AT each PI (TS chainage + tangent length for a
    # curved PI) - NOT its ordinal index
    breach_ranges: list = field(
        default_factory=list
    )  # list[(chainage_start, chainage_end)] outside the offset envelope
    warnings: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# Step 1: simplify rough input line to PI candidates
# ---------------------------------------------------------------------------


def _perp_distance(pt, a, b):
    """Perpendicular distance of pt to line a-b."""
    (x, y), (ax, ay), (bx, by) = pt, a, b
    dx, dy = bx - ax, by - ay
    seg_len2 = dx * dx + dy * dy
    if seg_len2 == 0:
        return math.hypot(x - ax, y - ay)
    t = ((x - ax) * dx + (y - ay) * dy) / seg_len2
    t = max(0.0, min(1.0, t))
    px, py = ax + t * dx, ay + t * dy
    return math.hypot(x - px, y - py)


def _rdp(points, tolerance):
    """Ramer-Douglas-Peucker simplification. points: list[(x,y)]"""
    if len(points) < 3:
        return points[:]
    dmax, index = 0.0, 0
    for i in range(1, len(points) - 1):
        d = _perp_distance(points[i], points[0], points[-1])
        if d > dmax:
            dmax, index = d, i
    if dmax > tolerance:
        left = _rdp(points[: index + 1], tolerance)
        right = _rdp(points[index:], tolerance)
        return left[:-1] + right
    else:
        return [points[0], points[-1]]


def _merge_close_vertices(points, min_spacing):
    """Drop intermediate PI candidates that sit closer together than
    min_spacing,
    keeping the first and last points fixed."""
    if len(points) < 3:
        return points[:]
    out = [points[0]]
    for p in points[1:-1]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) >= min_spacing:
            out.append(p)
    out.append(points[-1])
    return out


def extract_pis(rough_points, min_section, tolerance=None, max_iter=8):
    """
    Reduce a dense rough polyline to a set of PIs suitable for a civil
    alignment via Ramer-Douglas-Peucker simplification.

    IMPORTANT: this does NOT drop or relocate a genuine bend vertex just
    because it sits closer than min_section to its neighbour. Doing so used
    to silently move the alignment's kink away from where the user actually
    drew/digitised it. min_section is enforced later, as a feasibility check
    on the resulting curve's tangent length (see build_alignment) - if a
    curve can't fit, that PI is flagged with a warning instead of being
    silently relocated.

    rough_points : list[(x, y)] ordered from start to end
    min_section  : kept for API compatibility / potential future use; not
                   used to filter PIs (see note above)
    tolerance    : RDP tolerance in metres. Auto-estimated if None.
    """
    if len(rough_points) < 2:
        raise ValueError("Need at least 2 points to build an alignment")

    if tolerance is None:
        # Auto tolerance: small fraction of total length, just enough to
        # smooth out digitising/mouse jitter without erasing real bends.
        total_len = sum(
            math.hypot(
                rough_points[i + 1][0] - rough_points[i][0],
                rough_points[i + 1][1] - rough_points[i][1],
            )
            for i in range(len(rough_points) - 1)
        )
        tolerance = max(0.25, total_len * 0.002)

    pis = _rdp(rough_points, tolerance)

    # Only drop true near-duplicate points (e.g. accidental double-click),
    # never a genuine bend - hence the tiny fixed threshold rather than
    # min_section.
    pis = _merge_close_vertices(pis, min_spacing=0.05)

    return [PI(x, y) for x, y in pis]


# ---------------------------------------------------------------------------
# Step 2: spiral-curve-spiral geometry at a single PI
# ---------------------------------------------------------------------------


def _signed_deflection(p_prev, p_pi, p_next):
    """Signed deflection angle in radians between the incoming and outgoing
    tangents at a PI. Positive = curve to the left, negative = right."""
    v1 = (p_pi[0] - p_prev[0], p_pi[1] - p_prev[1])
    v2 = (p_next[0] - p_pi[0], p_next[1] - p_pi[1])
    a1 = math.atan2(v1[1], v1[0])
    a2 = math.atan2(v2[1], v2[0])
    d = a2 - a1
    # normalise to [-pi, pi]
    while d > math.pi:
        d -= 2 * math.pi
    while d < -math.pi:
        d += 2 * math.pi
    return d


def _spiral_curve_spiral(radius, transition_length, deflection):
    """
    Standard symmetric clothoid-circular-clothoid geometry.
    Returns dict with: p (shift), x, y (spiral end offsets), theta_s (spiral
    angle), Ts (total tangent length from PI to TS/ST), Lc (circular arc
    length between SC and CS), L_total (full curve length incl. spirals).

    Series approximations (sufficient for preliminary/detailed design,
    consistent with AASHTO / Austroads practice):
        theta_s = L / (2R)                       [radians]
        p       = L^2 / (24R) - L^4 / (2688 R^3)
        X       = L - L^3 / (40 R^2)
        Y       = L^2 / (6R) - L^4 / (336 R^3)
    """
    R = radius
    L = transition_length
    delta = abs(deflection)

    if L <= 0:
        # Pure circular curve, no transitions
        Ts = R * math.tan(delta / 2.0)
        Lc = R * delta
        return dict(p=0.0, x=0.0, y=0.0, theta_s=0.0, Ts=Ts, Lc=Lc, L_total=Lc)

    theta_s = L / (2.0 * R)
    if theta_s * 2 > delta:
        # Transitions alone would overlap - signal infeasible to caller
        return None

    p = (L**2) / (24.0 * R) - (L**4) / (2688.0 * R**3)
    X = L - (L**3) / (40.0 * R**2)

    Ts = (R + p) * math.tan(delta / 2.0) + X - R * math.sin(theta_s)
    Lc = R * (delta - 2.0 * theta_s)  # circular (SC-CS) arc length
    L_total = 2.0 * L + Lc
    return dict(
        p=p,
        x=X,
        y=(L**2) / (6.0 * R),
        theta_s=theta_s,
        Ts=Ts,
        Lc=Lc,
        L_total=L_total,
    )


# ---------------------------------------------------------------------------
# Step 3: build full alignment from an explicit PI list
# ---------------------------------------------------------------------------


def fit_curves_for_pis(
    pis, min_radius, min_section, transition_length=0.0, sample_interval=5.0
):
    """
    Fits curves to an EXPLICIT list[PI] and densifies the output geometry -
    does NOT run extract_pis()/RDP simplification. This is the function
    interactive editing (move/add/delete a PI) recomputes through: the
    designer's exact PI positions are respected as given, rather than
    being re-derived from the rough input line.

    Returns AlignmentResult (pis/curves/polyline/stations/element_tags/
    warnings populated; breach_ranges left empty - that's filled in by
    build_alignment()'s offset-envelope check against the original rough
    line, which isn't meaningful here since there's no "rough line" once
    editing has diverged from it).
    """
    result = AlignmentResult()
    result.pis = pis

    if len(pis) < 3:
        result.polyline = [(p.x, p.y) for p in pis]
        result.stations = _chainages(result.polyline)
        result.element_tags = ["tangent"] * len(result.polyline)
        result.pi_chainages = list(result.stations)
        result.warnings.append(
            "Input reduced to a single straight tangent - "
            "no PIs with a deflection were found."
        )
        return result

    n = len(pis)
    curves = [None] * n  # indexed by PI index, None at index 0 and n-1

    seg_len = [
        math.hypot(pis[i + 1].x - pis[i].x, pis[i + 1].y - pis[i].y)
        for i in range(n - 1)
    ]

    for i in range(1, n - 1):
        deflection = _signed_deflection(
            (pis[i - 1].x, pis[i - 1].y),
            (pis[i].x, pis[i].y),
            (pis[i + 1].x, pis[i + 1].y),
        )
        if abs(math.degrees(deflection)) < 0.5:
            # Effectively straight-through, no curve needed
            continue

        radius = pis[i].radius if pis[i].radius else min_radius
        L = transition_length
        geom = _spiral_curve_spiral(radius, L, deflection)

        # If spirals overlap the circular arc (curve too sharp for the given
        # transition length), shrink the transition length until it fits,
        # but never increase radius below the user's min_radius requirement.
        # A pure circular curve (L=0) is always geometrically valid for any
        # deflection > 0, so this loop is guaranteed to reach a usable geom.
        attempts = 0
        while geom is None and L > 0.01 and attempts < 25:
            L *= 0.8
            geom = _spiral_curve_spiral(radius, L, deflection)
            attempts += 1
        if geom is None:
            L = 0.0
            geom = _spiral_curve_spiral(radius, 0.0, deflection)

        avail_before = seg_len[i - 1] - min_section
        avail_after = seg_len[i] - min_section

        Ts = geom["Ts"]
        L_total = geom["L_total"]

        # If the requested transition length pushes the tangent point past
        # the available straight run, shrink the transition further (never
        # the radius) down to a plain circular curve before giving up -
        # a working circular curve beats no curve at all.
        attempts2 = 0
        while (
            (Ts > avail_before or Ts > avail_after)
            and L > 0.01
            and attempts2 < 25
        ):
            L *= 0.7
            g2 = _spiral_curve_spiral(radius, L, deflection)
            if g2 is None:
                L = 0.0
                g2 = _spiral_curve_spiral(radius, 0.0, deflection)
                geom = g2
                Ts, L_total = geom["Ts"], geom["L_total"]
                break
            geom = g2
            Ts, L_total = geom["Ts"], geom["L_total"]
            attempts2 += 1

        ok = True
        msg = ""
        if Ts > avail_before or Ts > avail_after:
            ok = False
            msg = (
                f"Even a plain circular curve (R={radius:.0f} m, no"
                f" transition) needs a {Ts:.1f} m tangent, more than the"
                f" straight run available under min_section={min_section:.1f}"
                " m here. Increase min_radius's spacing on this PI, reduce"
                " min_section, or move the rough alignment's vertices further"
                " apart."
            )

        curves[i] = CurveElement(
            pi_index=i,
            deflection_deg=math.degrees(deflection),
            radius=radius,
            transition_length=L,
            tangent_length=Ts,
            curve_length=L_total,
            ok=ok,
            message=msg,
        )
        if not ok:
            result.warnings.append(f"PI {i}: {msg}")
        elif L < transition_length - 0.01:
            result.warnings.append(
                f"PI {i}: transition length reduced to {L:.1f} m (from"
                f" requested {transition_length:.1f} m) to fit min_section"
                " and/or curve geometry."
            )

    result.curves = [c for c in curves if c is not None]

    poly, stations, tags, pi_chainages = _densify_alignment(
        pis, curves, sample_interval
    )
    result.polyline = poly
    result.stations = stations
    result.element_tags = tags
    result.pi_chainages = pi_chainages
    return result


def _signed_offset_to_polyline(pt, rough_points):
    """Signed perpendicular distance from pt to the nearest point on the
    rough polyline: positive = right of travel direction, negative = left
    (matches the +R/-L convention used elsewhere in this suite)."""
    best_dist = None
    best_signed = 0.0
    for i in range(len(rough_points) - 1):
        ax, ay = rough_points[i]
        bx, by = rough_points[i + 1]
        dx, dy = bx - ax, by - ay
        seg_len2 = dx * dx + dy * dy
        if seg_len2 == 0:
            continue
        t = ((pt[0] - ax) * dx + (pt[1] - ay) * dy) / seg_len2
        t = max(0.0, min(1.0, t))
        px, py = ax + t * dx, ay + t * dy
        dist = math.hypot(pt[0] - px, pt[1] - py)
        if best_dist is None or dist < best_dist:
            # cross product of segment direction and (pt - proj point) gives
            # signed offset: positive = right of travel direction
            cross = dx * (pt[1] - py) - dy * (pt[0] - px)
            seg_len = math.sqrt(seg_len2)
            best_dist = dist
            best_signed = (
                -cross / seg_len
            )  # sign flip so +right/-left, screen Y-down neutral
    return best_signed if best_dist is not None else 0.0


def _is_outside_envelope(signed_offset, min_offset, max_offset):
    return (
        signed_offset < min_offset - 1e-6 or signed_offset > max_offset + 1e-6
    )


def _check_offset_envelope(
    result, rough_points, min_offset, max_offset, sample_interval
):
    """Samples the built alignment polyline and flags any stretch whose
    signed perpendicular offset from the original rough input line falls
    outside [min_offset, max_offset]. Populates result.breach_ranges and
    appends a summary warning - purely informational (the horizontal
    engine does not re-fit to respect this envelope, it only reports)."""
    if not result.polyline or len(rough_points) < 2:
        return

    breach_mask = [
        _is_outside_envelope(
            _signed_offset_to_polyline(pt, rough_points),
            min_offset,
            max_offset,
        )
        for pt in result.polyline
    ]

    ranges = []
    start = None
    for st, breached in zip(result.stations, breach_mask):
        if breached and start is None:
            start = st
        elif not breached and start is not None:
            ranges.append((start, st))
            start = None
    if start is not None:
        ranges.append((start, result.stations[-1]))
    result.breach_ranges = ranges

    if ranges:
        total = sum(b - a for a, b in ranges)
        result.warnings.append(
            f"Alignment strays outside the +/-offset envelope over {total:.1f}"
            f" m total, in {len(ranges)} section(s) - typically at a curve"
            " that had to bulge away from the rough line to meet the minimum"
            " radius."
        )


def check_offset_envelope(
    result, rough_points, min_offset, max_offset, sample_interval=5.0
):
    """Public entry point for _check_offset_envelope() - used directly by
    the dialog after an interactive PI edit (which recomputes via
    fit_curves_for_pis(), bypassing build_alignment()'s own call to this)."""
    _check_offset_envelope(
        result, rough_points, min_offset, max_offset, sample_interval
    )


def build_alignment(
    rough_points,
    min_radius,
    min_section,
    transition_length=0.0,
    tolerance=None,
    sample_interval=5.0,
    min_offset=None,
    max_offset=None,
):
    """
    Main entry point for the initial auto-fit (extract PIs from the rough
    line via RDP, then fit curves). For recomputing after interactive PI
    edits, call fit_curves_for_pis() directly with the edited PI list
    instead - that skips RDP re-extraction entirely.

    rough_points      : list[(x, y)] input rough alignment, start to end
    min_radius        : minimum circular curve radius (m)
    min_section       : minimum straight tangent run between curves (m)
    transition_length : clothoid transition length applied at each curve
                        (m); 0 = none
    tolerance         : RDP tolerance override (m); None = auto
    sample_interval   : station spacing (m) used to densify output geometry
    min_offset/max_offset : optional signed lateral envelope (m, +R/-L)
                             around the rough input line - informational
                             only (see _check_offset_envelope); None disables.

    Returns AlignmentResult.
    """
    pis = extract_pis(rough_points, min_section, tolerance=tolerance)
    result = fit_curves_for_pis(
        pis, min_radius, min_section, transition_length, sample_interval
    )

    if min_offset is not None and max_offset is not None:
        _check_offset_envelope(
            result, rough_points, min_offset, max_offset, sample_interval
        )

    return result


def _chainages(points):
    ch = [0.0]
    for i in range(1, len(points)):
        ch.append(
            ch[-1]
            + math.hypot(
                points[i][0] - points[i - 1][0],
                points[i][1] - points[i - 1][1],
            )
        )
    return ch


def _densify_alignment(pis, curves, sample_interval):
    """
    Walks the PI chain and emits a densified vertex list representing the
    real tangent/spiral/circular geometry, tagged per element, with running
    chainage. Curves flagged not-ok fall back to a straight PI-to-PI segment
    (kept driveable so the user still gets an output to inspect and fix).

    Also returns pi_chainages: the chainage of each PI itself, standard
    survey convention (TS chainage + tangent length for a curved PI, which
    by construction equals ST chainage - tangent length too) - NOT the
    same thing as a PI's ordinal index in the list.
    """
    n = len(pis)
    poly, stations, tags = [], [], []
    pi_chainages = [0.0] * n
    chainage = 0.0

    def emit(pt, tag):
        nonlocal chainage
        if poly:
            chainage += math.hypot(pt[0] - poly[-1][0], pt[1] - poly[-1][1])
        poly.append(pt)
        stations.append(chainage)
        tags.append(tag)

    # Start point
    emit((pis[0].x, pis[0].y), "tangent")

    for i in range(1, n - 1):
        curve = curves[i]
        p_pi = (pis[i].x, pis[i].y)
        p_next_pi = (pis[i + 1].x, pis[i + 1].y)

        if curve is None or not curve.ok:
            # straight through this PI (infeasible curve -> straight fallback)
            emit(p_pi, "tangent")
            pi_chainages[i] = chainage
            continue

        deflection = _signed_deflection(
            (pis[i - 1].x, pis[i - 1].y), p_pi, p_next_pi
        )
        sign = 1.0 if deflection >= 0 else -1.0

        back_az = math.atan2(p_pi[1] - pis[i - 1].y, p_pi[0] - pis[i - 1].x)
        fwd_az = math.atan2(p_next_pi[1] - p_pi[1], p_next_pi[0] - p_pi[0])

        Ts = curve.tangent_length
        R = curve.radius
        L = curve.transition_length

        # TS (start of curve) / ST (end of curve) points along the tangents
        ts_pt = (
            p_pi[0] - Ts * math.cos(back_az),
            p_pi[1] - Ts * math.sin(back_az),
        )
        st_pt = (
            p_pi[0] + Ts * math.cos(fwd_az),
            p_pi[1] + Ts * math.sin(fwd_az),
        )

        emit(ts_pt, "tangent")
        pi_chainages[i] = (
            chainage + Ts
        )  # TS chainage + tangent length = PI chainage

        # Sample spiral-in, circular, spiral-out by walking arc length and
        # local deflection using standard clothoid parametrisation.
        n_steps = max(4, int(math.ceil(curve.curve_length / sample_interval)))
        theta_s = (L / (2.0 * R)) if L > 0 else 0.0

        for k in range(1, n_steps + 1):
            s = curve.curve_length * k / n_steps
            if L > 0 and s <= L:
                # on entry spiral: local heading = s^2 / (2*R*L)
                theta = (s**2) / (2.0 * R * L)
                x_l = s - (s**5) / (40.0 * R**2 * L**2)
                y_l = (s**3) / (6.0 * R * L)
                tag = "spiral_in"
            elif L > 0 and s >= curve.curve_length - L:
                # Exit spiral, mirrored from the entry-spiral formula, measured
                # as arc distance ss BACKWARD from ST: ss=0 at ST itself
                # (must map to local (0,0) so it lands exactly on st_pt), and
                # ss=L at the CS/SC junction with the circular arc.
                ss = curve.curve_length - s
                x_l = ss - (ss**5) / (40.0 * R**2 * L**2)
                y_l = (ss**3) / (6.0 * R * L)
                tag = "spiral_out"
            else:
                # on circular arc
                s_c = s - L
                theta = theta_s + s_c / R
                x_l = R * math.sin(theta)
                y_l = R * (1 - math.cos(theta))
                tag = "circular"

            local = (x_l, sign * y_l)

            if tag == "spiral_out":
                # mirror: measured from ST back along reversed exit tangent
                gx = (
                    st_pt[0]
                    - local[0] * math.cos(fwd_az)
                    + local[1] * math.sin(fwd_az)
                )
                gy = (
                    st_pt[1]
                    - local[0] * math.sin(fwd_az)
                    - local[1] * math.cos(fwd_az)
                )
            else:
                gx = (
                    ts_pt[0]
                    + local[0] * math.cos(back_az)
                    - local[1] * math.sin(back_az)
                )
                gy = (
                    ts_pt[1]
                    + local[0] * math.sin(back_az)
                    + local[1] * math.cos(back_az)
                )

            emit((gx, gy), tag)

    emit((pis[-1].x, pis[-1].y), "tangent")
    pi_chainages[-1] = chainage
    return poly, stations, tags, pi_chainages


def _bearing_deg(p_from, p_to):
    """Surveying bearing (0-360 deg, clockwise from North = +Y) from
    p_from to p_to - not the math convention (counterclockwise from +X)."""
    dx = p_to[0] - p_from[0]
    dy = p_to[1] - p_from[1]
    return math.degrees(math.atan2(dx, dy)) % 360.0


def build_alignment_report(result):
    """Builds a per-element report (Tangent/Curve rows) with chainage
    start/end, length, bearing in/out, radius and turn direction (curves
    only) - the kind of station-by-station table a surveyor or
    construction crew would use, distinct from the PI/curve summary table
    (which is about design feasibility, not the finished geometry)."""
    poly, stations, tags = (
        result.polyline,
        result.stations,
        result.element_tags,
    )
    if len(poly) < 2:
        return []

    ok_curves = iter(c for c in result.curves if c.ok)

    def family(tag):
        # spiral_in/circular/spiral_out all belong to the SAME curve
        # element (one CurveElement) - only 'tangent' is its own family.
        # Transitions aren't exposed in the UI (always 0) but the engine
        # still supports them, so this must group correctly either way.
        return "tangent" if tag == "tangent" else "curve"

    elements = []
    i = 0
    while i < len(poly) - 1:
        j = i
        fam = family(tags[i + 1] if i + 1 < len(tags) else tags[i])
        while j < len(poly) - 1 and family(tags[j + 1]) == fam:
            j += 1
        if j <= i:
            i += 1
            continue

        chainage_start = stations[i]
        chainage_end = stations[j]
        bearing_start = _bearing_deg(poly[i], poly[i + 1])
        bearing_end = _bearing_deg(poly[j - 1], poly[j])

        radius, direction = None, ""
        element_type = "Tangent"
        if fam == "curve":
            element_type = "Curve"
            c = next(ok_curves, None)
            if c is not None:
                radius = c.radius
                direction = "Left" if c.deflection_deg >= 0 else "Right"

        elements.append(
            dict(
                element_type=element_type,
                chainage_start=round(chainage_start, 3),
                chainage_end=round(chainage_end, 3),
                length=round(chainage_end - chainage_start, 3),
                bearing_start_deg=round(bearing_start, 4),
                bearing_end_deg=round(bearing_end, 4),
                radius=(round(radius, 2) if radius is not None else None),
                direction=direction,
            )
        )
        i = j
    return elements


# ---------------------------------------------------------------------------
# Self-test (run directly: python geometry_alignment.py)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import random

    random.seed(1)
    rough = [(0, 0)]
    x, y = 0, 0
    heading = 0.0
    for _ in range(25):
        heading += random.uniform(-0.5, 0.5)  # nosec B311 - test data
        x += 40 * math.cos(heading)
        y += 40 * math.sin(heading)
        rough.append((x, y))

    res = build_alignment(
        rough,
        min_radius=80.0,
        min_section=30.0,
        transition_length=25.0,
        sample_interval=5.0,
    )
    print(
        f"PIs: {len(res.pis)}   Curves attempted: {len(res.curves)}   "
        f"Warnings: {len(res.warnings)}"
    )
    for w in res.warnings:
        print("  WARN:", w)
    print(
        f"Output vertices: {len(res.polyline)}   "
        f"Total length: {res.stations[-1]:.1f} m"
    )
