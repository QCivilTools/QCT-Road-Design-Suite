# -*- coding: utf-8 -*-
"""
QCT Road Corridor - Vertical Alignment Engine
------------------------------------------------
Fits a "design profile" (straight grade lines joined by parabolic vertical
curves) to an existing ground profile, following the same priority order
Civil3D's own profile optimizer documents (highest to lowest):

    1. K value             - never violated; VPIs are merged away rather
                              than letting a curve fall below minimum K.
    2. Vertical curve length - follows directly from K (L = K * |A|).
    3. VPI spacing          - min_vpi_spacing floor; merging only ever
                              increases spacing, so this stays satisfied.
    4. Maximum grade        - hard clamp, never exceeded (absolute value -
                              applies symmetrically to up and down grades).
    5. Minimum grade        - soft target (absolute value); flagged with a
                              warning where not met, not force-enforced,
                              since forcing it would fight priorities 1-4.
    6. Number of VPIs       - minimised naturally by the funnel's longest-
                              tangent search, and sacrificed first whenever
                              protecting K (1) requires it.
    7. Offset from EG       - the cut/fill envelope; drives the initial
                              funnel fit but is the first thing allowed to
                              be exceeded when a higher priority needs room
                              (flagged via breach_ranges, not force-fixed).
    8. Cut/fill balance     - not computed (would need corridor/earthworks
                              volumes, out of scope here); lowest priority.

Grade-line fitting uses a "funnel" (string-line) algorithm: from the current
VPI, extend the tangent as far as possible while a feasible slope range
(intersected across every ground sample seen so far, and clamped to
+/-max_grade) still exists. When the funnel closes, a VPI is placed and a
new tangent begins - the same idea used for pipeline/conveyor sight-line
profile fitting. A follow-up pass then merges away any VPI whose vertical
curve can't reach minimum K within the adjacent tangent runs, so K is
genuinely never compromised.

Pure Python/numpy-free (only math), independently unit-testable.
"""

import math
from dataclasses import dataclass, field


@dataclass
class VPI:
    chainage: float
    elevation: float


@dataclass
class VerticalCurve:
    vpi_index: int
    grade_in: float          # %
    grade_out: float         # %
    a_value: float           # grade_out - grade_in, %
    kind: str                # 'crest' or 'sag'
    k: float
    length: float
    ok: bool
    message: str = ""


@dataclass
class DesignProfileResult:
    vpis: list = field(default_factory=list)          # list[VPI]
    curves: list = field(default_factory=list)         # list[VerticalCurve]
    chainages: list = field(default_factory=list)       # dense output stations
    elevations: list = field(default_factory=list)      # dense design elevations
    element_tags: list = field(default_factory=list)    # 'grade'/'crest'/'sag' per point
    breach_ranges: list = field(default_factory=list)    # list[(start_chainage, end_chainage)]
    warnings: list = field(default_factory=list)


def _interp(x, xs, ys):
    """Pure-Python linear interpolation (this module stays numpy-free)."""
    import bisect
    n = len(xs)
    if n == 0:
        return None
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    i = bisect.bisect_right(xs, x)
    x0, x1 = xs[i - 1], xs[i]
    y0, y1 = ys[i - 1], ys[i]
    if x1 == x0:
        return y0
    t = (x - x0) / (x1 - x0)
    return y0 + t * (y1 - y0)


# ---------------------------------------------------------------------------
# Step 1: funnel/string-line grade fitting within the offset envelope,
# hard-clamped to +/-max_grade (a simple symmetric interval - unlike
# min_grade, which would need a disjoint-interval search, so it's handled
# as a soft, informational check afterward instead - see module docstring).
# ---------------------------------------------------------------------------

def _fit_grade_lines(chain, elev, min_offset, max_offset, max_grade, min_vpi_spacing):
    """Returns list[VPI] - the vertical PI chain fitted inside the envelope."""
    import bisect
    n = len(chain)
    start_elev = min(max(elev[0], elev[0] + min_offset), elev[0] + max_offset)
    vpis = [VPI(chain[0], start_elev)]
    idx_ptr = 1  # next ground sample index not yet consumed

    while idx_ptr <= n - 1 and vpis[-1].chainage < chain[-1] - 1e-9:
        c0 = vpis[-1].chainage
        e0 = vpis[-1].elevation
        lo_slope, hi_slope = -math.inf, math.inf
        last_c_used = None

        i = idx_ptr
        while i < n:
            c, e = chain[i], elev[i]
            dc = c - c0
            if dc <= 1e-9:
                i += 1
                continue
            s_lo = ((e + min_offset) - e0) / dc * 100.0
            s_hi = ((e + max_offset) - e0) / dc * 100.0
            new_lo = max(lo_slope, s_lo)
            new_hi = min(hi_slope, s_hi)
            new_lo_c = max(new_lo, -max_grade)
            new_hi_c = min(new_hi, max_grade)
            if new_lo_c > new_hi_c:
                break
            lo_slope, hi_slope = new_lo, new_hi
            last_c_used = c
            i += 1

        s_lo_final = max(lo_slope, -max_grade)
        s_hi_final = min(hi_slope, max_grade)
        if s_lo_final > s_hi_final:
            # Immediate infeasibility (e.g. ground drops/rises faster than
            # max_grade allows right from this VPI) - clamp to whichever
            # max_grade bound is closer; the envelope-check pass will flag
            # the resulting offset breach (offset is the lowest priority).
            chosen = -max_grade if lo_slope < -max_grade else max_grade
        else:
            chosen = (s_lo_final + s_hi_final) / 2.0

        c_end = last_c_used if last_c_used is not None else chain[min(idx_ptr, n - 1)]
        if c_end - c0 < min_vpi_spacing:
            c_end = min(chain[-1], c0 + min_vpi_spacing)

        e_end = e0 + chosen / 100.0 * (c_end - c0)
        vpis.append(VPI(round(c_end, 4), e_end))

        # Advance strictly past every ground sample now behind the new VPI,
        # guaranteeing forward progress regardless of how c_end was derived.
        new_ptr = bisect.bisect_right(chain, c_end, idx_ptr)
        idx_ptr = max(new_ptr, idx_ptr + 1)

    # Ensure the last VPI lands exactly at the last ground station
    if vpis[-1].chainage < chain[-1] - 1e-6:
        if len(vpis) >= 2:
            last_grade = (vpis[-1].elevation - vpis[-2].elevation) / \
                         max(1e-6, vpis[-1].chainage - vpis[-2].chainage)
        else:
            last_grade = 0.0
        e_final = vpis[-1].elevation + last_grade * (chain[-1] - vpis[-1].chainage)
        vpis.append(VPI(chain[-1], e_final))

    return vpis


def _grade_pct(v_a, v_b):
    dc = v_b.chainage - v_a.chainage
    if dc <= 0:
        return 0.0
    return (v_b.elevation - v_a.elevation) / dc * 100.0


# ---------------------------------------------------------------------------
# Step 1b: protect minimum K (priority 1) by merging away any VPI whose
# curve can't reach minimum-K length within its adjacent tangent runs -
# sacrifices VPI count (priority 6) rather than K, per the priority order.
# ---------------------------------------------------------------------------

def _protect_min_k(vpis, k_crest_min, k_sag_min):
    vpis = list(vpis)
    k_crest_min = max(0.1, k_crest_min)
    k_sag_min = max(0.1, k_sag_min)

    changed = True
    while changed and len(vpis) > 2:
        changed = False
        grades = [_grade_pct(vpis[i], vpis[i + 1]) for i in range(len(vpis) - 1)]
        seg_len = [vpis[i + 1].chainage - vpis[i].chainage for i in range(len(vpis) - 1)]
        for i in range(1, len(vpis) - 1):
            a = grades[i] - grades[i - 1]
            if abs(a) < 0.05:
                continue
            k_min = k_crest_min if a < 0 else k_sag_min
            L_req = k_min * abs(a)
            if L_req / 2.0 > seg_len[i - 1] or L_req / 2.0 > seg_len[i]:
                del vpis[i]
                changed = True
                break  # restart the scan - indices shifted
    return vpis


# ---------------------------------------------------------------------------
# Step 2: parabolic vertical curves at each interior VPI
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Step 2: parabolic vertical curves for a given, fixed VPI list. Reused by
# both the automatic build_design_profile() (after the funnel + K-protect
# merge) and by manual VPI editing (move/add/delete a VPI, then re-fit
# curves for the edited list WITHOUT re-running the funnel or K-protect
# merge - a manual edit is the designer overriding VPI count on purpose,
# so it should not be silently undone; if K can't be met, that's flagged
# via the curve's ok=False/message instead).
# ---------------------------------------------------------------------------

def fit_curves_for_vpis(vpis, k_crest_min, k_crest_max, k_sag_min, k_sag_max,
                         min_grade=0.0, sample_interval=5.0,
                         chain=None, elev=None, min_offset=None, max_offset=None):
    """
    vpis : list[VPI], already-chosen chainage/elevation pairs, ascending
           chainage, at least 2 entries.
    chain, elev, min_offset, max_offset : optional - if all four are given,
           the offset-envelope compliance check runs and populates
           result.breach_ranges/warnings; omit to skip it (e.g. if you
           don't have the ground arrays handy).
    Returns DesignProfileResult.
    """
    if len(vpis) < 2:
        raise ValueError("Need at least 2 VPIs to fit curves")

    result = DesignProfileResult()
    result.vpis = list(vpis)
    n = len(vpis)

    grades = [_grade_pct(vpis[i], vpis[i + 1]) for i in range(n - 1)]
    seg_len = [vpis[i + 1].chainage - vpis[i].chainage for i in range(n - 1)]
    if any(s <= 0 for s in seg_len):
        raise ValueError("VPIs must be in strictly ascending chainage order")

    if min_grade > 0:
        for i, g in enumerate(grades):
            if abs(g) < min_grade - 1e-6:
                result.warnings.append(
                    f"Tangent run {i} (chainage {vpis[i].chainage:.1f}-"
                    f"{vpis[i + 1].chainage:.1f}) has grade {g:.2f}%, flatter "
                    f"than the minimum grade target of {min_grade:.2f}% - not "
                    f"force-corrected (minimum grade is the lowest-priority "
                    f"constraint after K, VC length, VPI spacing and maximum "
                    f"grade).")

    curves = [None] * n
    for i in range(1, n - 1):
        g1, g2 = grades[i - 1], grades[i]
        a_val = g2 - g1
        if abs(a_val) < 0.05:
            continue  # negligible grade change, no curve needed

        kind = "crest" if a_val < 0 else "sag"
        k_min, k_max = (k_crest_min, k_crest_max) if kind == "crest" else (k_sag_min, k_sag_max)
        k_min = max(0.1, k_min)

        L = k_min * abs(a_val)
        avail_before = seg_len[i - 1]
        avail_after = seg_len[i]
        ok = True
        msg = ""
        if L / 2.0 > avail_before or L / 2.0 > avail_after:
            L_fit = 2.0 * min(avail_before, avail_after)
            if L_fit <= 0:
                ok = False
                msg = (f"No room for a vertical curve at VPI {i} "
                       f"(chainage {vpis[i].chainage:.1f}) - adjacent tangent "
                       f"runs are too short for this K standard. Move this IP "
                       f"further from its neighbours, or delete it.")
                L = 0.0
            else:
                ok = False
                msg = (f"Curve length shrunk to {L_fit:.1f} m, below the "
                       f"minimum-K length of {L:.1f} m (K={k_min:.0f}) for "
                       f"this {kind} curve - adjacent tangent runs are too "
                       f"short. Move this IP further from its neighbours.")
                L = L_fit
        k_actual = (L / abs(a_val)) if a_val != 0 else 0.0

        curves[i] = VerticalCurve(
            vpi_index=i, grade_in=g1, grade_out=g2, a_value=a_val,
            kind=kind, k=k_actual, length=L, ok=ok, message=msg,
        )
        if not ok:
            result.warnings.append(msg)
        elif k_actual > k_max + 1e-6:
            result.warnings.append(
                f"VPI {i} ({kind}, chainage {vpis[i].chainage:.1f}): effective "
                f"K={k_actual:.0f} exceeds the max K of {k_max:.0f} - grade "
                f"break is gentler than expected; curve is longer than the "
                f"K-max cap.")

    result.curves = [c for c in curves if c is not None]

    chs, els, tags = _densify_design_profile(vpis, grades, curves, sample_interval)
    result.chainages = chs
    result.elevations = els
    result.element_tags = tags

    if chain is not None and elev is not None and min_offset is not None and max_offset is not None:
        _check_envelope(result, chain, elev, min_offset, max_offset)

    return result


def build_design_profile(chain, elev, min_offset, max_offset, max_grade, min_grade,
                          k_crest_min, k_crest_max, k_sag_min, k_sag_max,
                          min_vpi_spacing=20.0, sample_interval=5.0):
    """
    chain, elev : existing ground profile arrays (already covered/valid-only,
                  ascending chainage)
    max_grade   : hard limit on |grade| (%), applies both up and down
    min_grade   : soft target minimum |grade| (%); 0 disables the check.
                  Not force-enforced (see module docstring, priority 5).
    Returns DesignProfileResult.
    """
    if len(chain) < 2:
        raise ValueError("Need at least 2 valid ground profile points to design against")
    if max_grade <= 0:
        raise ValueError("max_grade must be > 0")

    vpis = _fit_grade_lines(chain, elev, min_offset, max_offset, max_grade, min_vpi_spacing)
    vpis = _protect_min_k(vpis, k_crest_min, k_sag_min)

    return fit_curves_for_vpis(
        vpis, k_crest_min, k_crest_max, k_sag_min, k_sag_max,
        min_grade=min_grade, sample_interval=sample_interval,
        chain=chain, elev=elev, min_offset=min_offset, max_offset=max_offset,
    )


def _densify_design_profile(vpis, grades, curves, sample_interval):
    n = len(vpis)
    chs, els, tags = [], [], []

    def add_grade_run(c_start, e_start, c_end, grade_pct, skip_first=False):
        length = c_end - c_start
        if length <= 0:
            return
        steps = max(1, int(math.ceil(length / sample_interval)))
        start_k = 1 if skip_first else 0
        for k in range(start_k, steps + 1):
            c = c_start + length * k / steps
            e = e_start + grade_pct / 100.0 * (c - c_start)
            chs.append(c)
            els.append(e)
            tags.append("grade")

    def add_curve(vpi, g1, g2, L, kind):
        bvc_c = vpi.chainage - L / 2.0
        bvc_e = vpi.elevation - (g1 / 100.0) * (L / 2.0)
        r = (g2 - g1) / 100.0 / L if L > 0 else 0.0
        steps = max(4, int(math.ceil(L / sample_interval)))
        for k in range(1, steps + 1):
            x = L * k / steps
            c = bvc_c + x
            e = bvc_e + (g1 / 100.0) * x + (r / 2.0) * x ** 2
            chs.append(c)
            els.append(e)
            tags.append(kind)
        return bvc_c, vpi.chainage + L / 2.0

    cursor_c, cursor_e = vpis[0].chainage, vpis[0].elevation
    chs.append(cursor_c)
    els.append(cursor_e)
    tags.append("grade")

    for i in range(1, n):
        curve = curves[i] if i < len(curves) else None
        seg_grade = grades[i - 1]

        if curve is not None and curve.length > 0:
            bvc_c = vpis[i].chainage - curve.length / 2.0
            evc_c = vpis[i].chainage + curve.length / 2.0
            # straight run from cursor up to BVC
            add_grade_run(cursor_c, cursor_e, bvc_c, seg_grade, skip_first=True)
            add_curve(vpis[i], curve.grade_in, curve.grade_out, curve.length, curve.kind)
            cursor_c, cursor_e = evc_c, els[-1]
        else:
            add_grade_run(cursor_c, cursor_e, vpis[i].chainage, seg_grade, skip_first=True)
            cursor_c, cursor_e = vpis[i].chainage, vpis[i].elevation

    return chs, els, tags


def _check_envelope(result, chain, elev, min_offset, max_offset):
    """Sample the built design profile back onto the ground stations and flag
    any point where it strays outside [ground+min_offset, ground+max_offset]
    - vertical curves aren't guaranteed to respect the envelope even when the
    straight grade lines that feed them do. Records both a summary warning
    and the actual breached chainage ranges (result.breach_ranges) so the UI
    can mark exactly which sections are out of spec. Offset is the lowest
    priority (7), so a breach here is expected/acceptable when it was
    necessary to protect K, VC length, VPI spacing or maximum grade."""
    if not result.chainages:
        return
    chs, els = result.chainages, result.elevations

    breach_mask = []
    for c, d_e in zip(chs, els):
        g = _interp(c, chain, elev)
        offset = d_e - g
        breach_mask.append(offset < min_offset - 1e-6 or offset > max_offset + 1e-6)

    ranges = []
    start = None
    for c, b in zip(chs, breach_mask):
        if b and start is None:
            start = c
        elif not b and start is not None:
            ranges.append((start, c))
            start = None
    if start is not None:
        ranges.append((start, chs[-1]))
    result.breach_ranges = ranges

    if ranges:
        total = sum(b - a for a, b in ranges)
        result.warnings.append(
            f"Design profile exceeds the offset envelope over {total:.1f} m "
            f"total, in {len(ranges)} section(s) - typically where a higher-"
            f"priority constraint (K, VC length, VPI spacing, or max grade) "
            f"took precedence over staying within the envelope.")
