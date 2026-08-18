# -*- coding: utf-8 -*-
"""
QCT Road Corridor - Horizontal Alignment Engine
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
    chainage: float = 0.0          # station along the rough alignment (informational)


@dataclass
class CurveElement:
    """One horizontal curve at a PI, fully resolved."""
    pi_index: int
    deflection_deg: float          # signed deflection angle (+ left / - right, per convention below)
    radius: float
    transition_length: float
    tangent_length: float          # total tangent distance (Ts) from PI to TS/ST
    curve_length: float            # total arc length incl. both spirals
    ok: bool                       # False if constraints could not be met
    message: str = ""


@dataclass
class AlignmentResult:
    pis: list = field(default_factory=list)          # list[PI]
    curves: list = field(default_factory=list)        # list[CurveElement] (len = len(pis)-2, may contain None)
    polyline: list = field(default_factory=list)       # list[(x, y)] stationed output geometry
    stations: list = field(default_factory=list)       # list[float] chainage for each polyline vertex
    element_tags: list = field(default_factory=list)   # list[str] 'tangent'/'spiral_in'/'circular'/'spiral_out'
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
        left = _rdp(points[:index + 1], tolerance)
        right = _rdp(points[index:], tolerance)
        return left[:-1] + right
    else:
        return [points[0], points[-1]]


def _merge_close_vertices(points, min_spacing):
    """Drop intermediate PI candidates that sit closer together than min_spacing,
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
            math.hypot(rough_points[i + 1][0] - rough_points[i][0],
                       rough_points[i + 1][1] - rough_points[i][1])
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
        # Transitions alone would overlap - signal infeasible, caller handles it
        return None

    p = (L ** 2) / (24.0 * R) - (L ** 4) / (2688.0 * R ** 3)
    X = L - (L ** 3) / (40.0 * R ** 2)

    Ts = (R + p) * math.tan(delta / 2.0) + X - R * math.sin(theta_s)
    Lc = R * (delta - 2.0 * theta_s)   # circular (SC-CS) arc length
    L_total = 2.0 * L + Lc
    return dict(p=p, x=X, y=(L ** 2) / (6.0 * R), theta_s=theta_s, Ts=Ts, Lc=Lc, L_total=L_total)


# ---------------------------------------------------------------------------
# Step 3: build full alignment from PIs
# ---------------------------------------------------------------------------

def build_alignment(rough_points, min_radius, min_section, transition_length=0.0,
                     tolerance=None, sample_interval=5.0):
    """
    Main entry point.

    rough_points      : list[(x, y)] input rough alignment, start to end
    min_radius        : minimum circular curve radius (m)
    min_section       : minimum straight tangent run between curves (m)
    transition_length : clothoid transition length applied at each curve (m); 0 = none
    tolerance         : RDP tolerance override (m); None = auto
    sample_interval   : station spacing (m) used to densify output geometry

    Returns AlignmentResult.
    """
    result = AlignmentResult()

    pis = extract_pis(rough_points, min_section, tolerance=tolerance)
    result.pis = pis

    if len(pis) < 3:
        # Nothing to curve - straight line only
        result.polyline = [(p.x, p.y) for p in pis]
        result.stations = _chainages(result.polyline)
        result.element_tags = ["tangent"] * len(result.polyline)
        result.warnings.append("Input reduced to a single straight tangent - "
                                "no PIs with a deflection were found.")
        return result

    n = len(pis)
    curves = [None] * n  # indexed by PI index, None at index 0 and n-1

    # Available straight distance on each side of every PI, before subtracting
    # tangent lengths of neighbouring curves. Computed once for chainage
    # bookkeeping; contested at build time below.
    seg_len = [math.hypot(pis[i + 1].x - pis[i].x, pis[i + 1].y - pis[i].y)
               for i in range(n - 1)]

    for i in range(1, n - 1):
        deflection = _signed_deflection((pis[i - 1].x, pis[i - 1].y),
                                         (pis[i].x, pis[i].y),
                                         (pis[i + 1].x, pis[i + 1].y))
        if abs(math.degrees(deflection)) < 0.5:
            # Effectively straight-through, no curve needed
            continue

        radius = min_radius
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
        while (Ts > avail_before or Ts > avail_after) and L > 0.01 and attempts2 < 25:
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
            msg = (f"Even a plain circular curve (R={radius:.0f} m, no transition) "
                   f"needs a {Ts:.1f} m tangent, more than the straight run "
                   f"available under min_section={min_section:.1f} m here. "
                   f"Increase min_radius's spacing on this PI, reduce min_section, "
                   f"or move the rough alignment's vertices further apart.")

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
                f"PI {i}: transition length reduced to {L:.1f} m "
                f"(from requested {transition_length:.1f} m) to fit min_section "
                f"and/or curve geometry.")

    result.curves = [c for c in curves if c is not None]

    # ---- Step 4: build the stationed output geometry ----
    poly, stations, tags = _densify_alignment(pis, curves, sample_interval)
    result.polyline = poly
    result.stations = stations
    result.element_tags = tags
    return result


def _chainages(points):
    ch = [0.0]
    for i in range(1, len(points)):
        ch.append(ch[-1] + math.hypot(points[i][0] - points[i - 1][0],
                                       points[i][1] - points[i - 1][1]))
    return ch


def _densify_alignment(pis, curves, sample_interval):
    """
    Walks the PI chain and emits a densified vertex list representing the
    real tangent/spiral/circular geometry, tagged per element, with running
    chainage. Curves flagged not-ok fall back to a straight PI-to-PI segment
    (kept driveable so the user still gets an output to inspect and fix).
    """
    n = len(pis)
    poly, stations, tags = [], [], []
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
        p_prev = (pis[i - 1].x, pis[i - 1].y) if i == 1 else poly[-1]
        p_pi = (pis[i].x, pis[i].y)
        p_next_pi = (pis[i + 1].x, pis[i + 1].y)

        if curve is None or not curve.ok:
            # straight through this PI (or infeasible curve -> straight fallback)
            emit(p_pi, "tangent")
            continue

        deflection = _signed_deflection((pis[i - 1].x, pis[i - 1].y), p_pi, p_next_pi)
        sign = 1.0 if deflection >= 0 else -1.0

        back_az = math.atan2(p_pi[1] - pis[i - 1].y, p_pi[0] - pis[i - 1].x)
        fwd_az = math.atan2(p_next_pi[1] - p_pi[1], p_next_pi[0] - p_pi[0])

        Ts = curve.tangent_length
        R = curve.radius
        L = curve.transition_length

        # TS (start of curve) / ST (end of curve) points along the tangents
        ts_pt = (p_pi[0] - Ts * math.cos(back_az), p_pi[1] - Ts * math.sin(back_az))
        st_pt = (p_pi[0] + Ts * math.cos(fwd_az), p_pi[1] + Ts * math.sin(fwd_az))

        emit(ts_pt, "tangent")

        # Sample spiral-in, circular, spiral-out by walking arc length and
        # local deflection using standard clothoid parametrisation.
        n_steps = max(4, int(math.ceil(curve.curve_length / sample_interval)))
        theta_s = (L / (2.0 * R)) if L > 0 else 0.0

        for k in range(1, n_steps + 1):
            s = curve.curve_length * k / n_steps
            if L > 0 and s <= L:
                # on entry spiral: local heading = s^2 / (2*R*L)
                theta = (s ** 2) / (2.0 * R * L)
                x_l = s - (s ** 5) / (40.0 * R ** 2 * L ** 2)
                y_l = (s ** 3) / (6.0 * R * L)
                tag = "spiral_in"
            elif L > 0 and s >= curve.curve_length - L:
                # Exit spiral, mirrored from the entry-spiral formula, measured
                # as arc distance ss BACKWARD from ST: ss=0 at ST itself
                # (must map to local (0,0) so it lands exactly on st_pt), and
                # ss=L at the CS/SC junction with the circular arc.
                ss = curve.curve_length - s
                x_l = ss - (ss ** 5) / (40.0 * R ** 2 * L ** 2)
                y_l = (ss ** 3) / (6.0 * R * L)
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
                # mirror: measured from ST backwards along reversed exit tangent
                gx = st_pt[0] - local[0] * math.cos(fwd_az) + local[1] * math.sin(fwd_az)
                gy = st_pt[1] - local[0] * math.sin(fwd_az) - local[1] * math.cos(fwd_az)
            else:
                gx = ts_pt[0] + local[0] * math.cos(back_az) - local[1] * math.sin(back_az)
                gy = ts_pt[1] + local[0] * math.sin(back_az) + local[1] * math.cos(back_az)

            emit((gx, gy), tag)

    emit((pis[-1].x, pis[-1].y), "tangent")
    return poly, stations, tags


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
        heading += random.uniform(-0.5, 0.5)
        x += 40 * math.cos(heading)
        y += 40 * math.sin(heading)
        rough.append((x, y))

    res = build_alignment(rough, min_radius=80.0, min_section=30.0,
                           transition_length=25.0, sample_interval=5.0)
    print(f"PIs: {len(res.pis)}   Curves attempted: {len(res.curves)}   "
          f"Warnings: {len(res.warnings)}")
    for w in res.warnings:
        print("  WARN:", w)
    print(f"Output vertices: {len(res.polyline)}   "
          f"Total length: {res.stations[-1]:.1f} m")
