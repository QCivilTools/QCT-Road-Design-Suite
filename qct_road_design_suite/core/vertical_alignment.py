# -*- coding: utf-8 -*-
"""
QCT Road Design Suite - Vertical Alignment Engine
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
    k_override: float = (
        # per-VPI K override (length per % grade change); None = use the global
        # k_crest_min/k_sag_min
        None
    )


@dataclass
class VerticalCurve:
    vpi_index: int
    grade_in: float  # %
    grade_out: float  # %
    a_value: float  # grade_out - grade_in, %
    kind: str  # 'crest' or 'sag'
    k: float
    length: float
    ok: bool
    message: str = ""


@dataclass
class DesignProfileResult:
    vpis: list = field(default_factory=list)  # list[VPI]
    curves: list = field(default_factory=list)  # list[VerticalCurve]
    chainages: list = field(default_factory=list)  # dense output stations
    elevations: list = field(default_factory=list)  # dense design elevations
    element_tags: list = field(
        default_factory=list
    )  # 'grade'/'crest'/'sag' per point
    breach_ranges: list = field(
        default_factory=list
    )  # list[(start_chainage, end_chainage)]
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

# ---------------------------------------------------------------------------
# Step 1: VPI placement. Candidate VPI chainages are the ground profile's
# OWN local extrema (sag/crest points) - the places a real profile would
# actually want a grade break - spaced at least min_vpi_spacing apart,
# rather than an arbitrary interval or however far a greedy envelope-
# following walk happens to reach. Each candidate's elevation is then set
# with an explicit priority order: SLOPE first (the resulting grade must
# respect max_grade - a hard limit; min_grade is a soft target handled
# informationally afterward, see module docstring), K second (handled
# downstream by _protect_min_k merging any VPI whose neighbours can't fit
# its required curve length, then by the curve-fitting step itself), and
# OFFSET last (checked by _check_envelope after the whole profile is
# built, not force-enforced during placement).
# ---------------------------------------------------------------------------


def _find_vpi_candidate_indices(chain, elev, min_vpi_spacing):
    """Ground-sample indices for the profile's start, end, and every
    local extremum (sag/crest) at least min_vpi_spacing apart from the
    ones already kept. Extrema are ranked by how sharply the ground
    turns there (a simple, robust curvature proxy: the change in slope
    across the point) so the MOST significant sag/crest wins when
    several fall within one min-spacing window of each other."""
    n = len(chain)
    if n < 3:
        return list(range(n))

    candidates = []
    for i in range(1, n - 1):
        ds1 = elev[i] - elev[i - 1]
        ds2 = elev[i + 1] - elev[i]
        # A sign change in slope - note this must use <=/>= (not strict
        # !=), since the true turning point can land exactly on a grid
        # sample, where one side's difference is exactly zero; excluding
        # that case would silently miss the extremum.
        is_extremum = (ds1 <= 0 and ds2 >= 0) or (ds1 >= 0 and ds2 <= 0)
        if is_extremum and (ds1 != 0 or ds2 != 0):
            sharpness = abs(ds2 - ds1)
            if sharpness > 1e-9:
                candidates.append((i, sharpness))

    candidates.sort(key=lambda t: -t[1])
    kept = [0, n - 1]
    for i, _ in candidates:
        c = chain[i]
        if all(abs(c - chain[k]) >= min_vpi_spacing for k in kept):
            kept.append(i)
    kept.sort()
    return kept


def _fit_grade_lines(
    chain, elev, min_offset, max_offset, max_grade, min_grade, min_vpi_spacing
):
    """Returns list[VPI] - the vertical PI chain, placed at the ground's
    own sag/crest points (see _find_vpi_candidate_indices) and adjusted
    for slope priority (see module-level comment above). Both max_grade
    AND min_grade are enforced here as Tier 1 (hard, non-negotiable) -
    the algorithm will move a VPI's elevation regardless of the
    resulting cut/fill to keep every segment's grade within
    [min_grade, max_grade] in magnitude, exactly like max_grade alone
    used to be enforced. (min_grade <= 0 disables the lower bound.)"""
    idx = _find_vpi_candidate_indices(chain, elev, min_vpi_spacing)

    i0 = idx[0]
    start_elev = min(
        max(elev[i0], elev[i0] + min_offset), elev[i0] + max_offset
    )
    vpis = [VPI(chain[i0], start_elev)]

    for k in range(1, len(idx)):
        i = idx[k]
        c, ground_e = chain[i], elev[i]
        c0, e0 = vpis[-1].chainage, vpis[-1].elevation
        dc = c - c0
        if dc <= 1e-9:
            # degenerate spacing - shouldn't normally occur given the min-
            # spacing filter
            continue

        # SLOPE, Tier 1 (hard, both bounds): start from the ground's own
        # elevation at this extremum (the whole reason it was chosen),
        # then pull it back toward whichever max_grade bound would
        # otherwise be exceeded, or push it away from flat if the
        # implied grade would be under min_grade. Ground elevation only
        # wins outright when it's already within [min_grade, max_grade].
        #
        # Exception: min_grade is NOT applied to the final segment (the
        # one tying into the profile's own end-of-ground point). max_grade
        # still is - that prevents an unreasonable extrapolated jump,
        # which is what "the profile ties in to ground at both ends" was
        # originally about. min_grade exists to avoid drainage-problematic
        # FLAT stretches in the MIDDLE of a profile; a gentle final
        # approach into a fixed tie-in point (matching existing pavement,
        # a level intersection, etc.) is normal and shouldn't be forced
        # away from ground just to avoid being flat right at the end.
        is_last_segment = k == len(idx) - 1
        target_e = ground_e
        implied_grade = (target_e - e0) / dc * 100.0
        if implied_grade > max_grade:
            target_e = e0 + (max_grade / 100.0) * dc
        elif implied_grade < -max_grade:
            target_e = e0 + (-max_grade / 100.0) * dc
        elif (
            not is_last_segment
            and min_grade > 0
            and abs(implied_grade) < min_grade
        ):
            sign = 1.0 if implied_grade >= 0 else -1.0
            target_e = e0 + sign * (min_grade / 100.0) * dc

        vpis.append(VPI(round(c, 4), target_e))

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
        grades = [
            _grade_pct(vpis[i], vpis[i + 1]) for i in range(len(vpis) - 1)
        ]
        seg_len = [
            vpis[i + 1].chainage - vpis[i].chainage
            for i in range(len(vpis) - 1)
        ]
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


def _interp_1d(x, xs, ys):
    """Local copy of the simple linear-interpolation helper (also exists
    in core/__init__.py) - kept local rather than imported to avoid a
    circular import, since this module is meant to stay pure Python/
    QGIS-independent and core/__init__.py imports FROM here, not the
    other way round."""
    if not xs:
        return None
    if x <= xs[0]:
        return ys[0]
    if x >= xs[-1]:
        return ys[-1]
    import bisect

    i = bisect.bisect_right(xs, x)
    x0, x1 = xs[i - 1], xs[i]
    y0, y1 = ys[i - 1], ys[i]
    if x1 == x0:
        return y0
    t = (x - x0) / (x1 - x0)
    return y0 + t * (y1 - y0)


def _apply_global_offset_shift(
    vpis, chain, elev, min_offset, max_offset, max_grade
):
    """Tier 3 (offset), the lowest priority: once slope (Tier 1) and the
    K-protection spacing merge are already locked in, this rigidly
    shifts the profile's INTERIOR VPIs up or down by a single constant
    amount to minimise the worst-case offset-envelope violation - the
    "Global Z-shift" balancing step. The first/last VPI are deliberately
    left untouched: they're the profile's ground tie-in points by
    convention (an earlier, explicit requirement), not something this
    balancing step should move.

    Shifting only the interior VPIs changes the grade of the two
    tangents touching the fixed endpoints (every other grade between two
    shifted VPIs is unchanged, since a constant shift cancels out in an
    elevation DIFFERENCE) - so the shift magnitude is clamped to whatever
    keeps BOTH of those edge grades within max_grade. Tier 1 must never
    be sacrificed to help Tier 3; if even a small shift would break an
    edge grade, the shift is reduced (down to zero if necessary) rather
    than applied in full.

    The un-clamped optimal shift for a single global constant, minimising
    the worst-case (min-max) violation, is the one that centres the
    profile's OBSERVED offset range on the ALLOWED offset range's centre
    - a standard closed-form result for this kind of 1D min-max
    balancing (no search/iteration needed)."""
    if len(vpis) < 3 or not chain:
        return vpis  # nothing interior to shift

    vpi_chain = [v.chainage for v in vpis]
    vpi_elev = [v.elevation for v in vpis]

    offsets = []
    for c, g in zip(chain, elev):
        d = _interp_1d(c, vpi_chain, vpi_elev)
        if d is not None:
            offsets.append(d - g)
    if not offsets:
        return vpis

    obs_min, obs_max = min(offsets), max(offsets)
    if obs_min >= min_offset and obs_max <= max_offset:
        return vpis  # already fully within the envelope - nothing to balance

    allowed_center = (min_offset + max_offset) / 2.0
    observed_center = (obs_min + obs_max) / 2.0
    shift = allowed_center - observed_center
    if abs(shift) < 1e-9:
        return vpis

    # Clamp to keep both edge grades within max_grade - see docstring.
    c0, e0 = vpis[0].chainage, vpis[0].elevation
    c1, e1 = vpis[1].chainage, vpis[1].elevation
    dc_first = c1 - c0
    shift_lo = -max_grade / 100.0 * dc_first - (e1 - e0)
    shift_hi = max_grade / 100.0 * dc_first - (e1 - e0)

    cN, eN = vpis[-1].chainage, vpis[-1].elevation
    cNm1, eNm1 = vpis[-2].chainage, vpis[-2].elevation
    dc_last = cN - cNm1
    shift_lo2 = (eN - eNm1) - max_grade / 100.0 * dc_last
    shift_hi2 = (eN - eNm1) + max_grade / 100.0 * dc_last

    lo = max(shift_lo, shift_lo2)
    hi = min(shift_hi, shift_hi2)
    if lo > hi:
        # no shift at all is safe without breaking an edge grade - Tier 1 wins,
        # skip balancing
        return vpis
    shift = min(max(shift, lo), hi)
    if abs(shift) < 1e-9:
        return vpis

    shifted = [vpis[0]]
    for v in vpis[1:-1]:
        shifted.append(
            VPI(v.chainage, v.elevation + shift, k_override=v.k_override)
        )
    shifted.append(vpis[-1])
    return shifted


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


def fit_curves_for_vpis(
    vpis,
    k_crest_min,
    k_crest_max,
    k_sag_min,
    k_sag_max,
    min_grade=0.0,
    sample_interval=5.0,
    chain=None,
    elev=None,
    min_offset=None,
    max_offset=None,
):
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
                    "force-corrected (minimum grade is the lowest-priority "
                    "constraint after K, VC length, VPI spacing and maximum "
                    "grade)."
                )

    curves = [None] * n
    for i in range(1, n - 1):
        g1, g2 = grades[i - 1], grades[i]
        a_val = g2 - g1
        if abs(a_val) < 0.05:
            continue  # negligible grade change, no curve needed

        kind = "crest" if a_val < 0 else "sag"
        k_min, k_max = (
            (k_crest_min, k_crest_max)
            if kind == "crest"
            else (k_sag_min, k_sag_max)
        )
        if vpis[i].k_override:
            # An explicit per-VPI choice bypasses the global K standard
            # for this VPI only, the same way a per-PI radius override
            # does on the Horizontal Alignment tab - and since it's a
            # deliberate choice, don't warn that it exceeds the standard
            # max K either (raise the cap to match rather than flag it).
            k_min = vpis[i].k_override
            k_max = max(k_max, k_min)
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
                msg = (
                    f"No room for a vertical curve at VPI {i} "
                    f"(chainage {vpis[i].chainage:.1f}) - adjacent tangent "
                    "runs are too short for this K standard. Move this IP "
                    "further from its neighbours, or delete it."
                )
                L = 0.0
            else:
                ok = False
                msg = (
                    f"Curve length shrunk to {L_fit:.1f} m, below the "
                    f"minimum-K length of {L:.1f} m (K={k_min:.0f}) for "
                    f"this {kind} curve - adjacent tangent runs are too "
                    "short. Move this IP further from its neighbours."
                )
                L = L_fit
        k_actual = (L / abs(a_val)) if a_val != 0 else 0.0

        curves[i] = VerticalCurve(
            vpi_index=i,
            grade_in=g1,
            grade_out=g2,
            a_value=a_val,
            kind=kind,
            k=k_actual,
            length=L,
            ok=ok,
            message=msg,
        )
        if not ok:
            result.warnings.append(msg)
        elif k_actual > k_max + 1e-6:
            result.warnings.append(
                f"VPI {i} ({kind}, chainage {vpis[i].chainage:.1f}): effective"
                f" K={k_actual:.0f} exceeds the max K of {k_max:.0f} - grade"
                " break is gentler than expected; curve is longer than the"
                " K-max cap."
            )

    result.curves = [c for c in curves if c is not None]

    chs, els, tags, n_overlap_clamped = _densify_design_profile(
        vpis, grades, curves, sample_interval
    )
    result.chainages = chs
    result.elevations = els
    result.element_tags = tags
    if n_overlap_clamped:
        result.warnings.append(
            f"{n_overlap_clamped} vertical curve(s) overlapped the previous "
            "curve/grade run in chainage (VPI spacing too tight for the "
            "curve lengths involved) and were clipped to avoid chainage "
            "going backward in the output - the profile is safe to use, "
            "but the curve shape right at the overlap is not what a clean "
            "design would show. Increase VPI spacing or shorten the "
            "curve(s) involved for a proper fix."
        )

    if (
        chain is not None
        and elev is not None
        and min_offset is not None
        and max_offset is not None
    ):
        _check_envelope(result, chain, elev, min_offset, max_offset)

    return result


def build_design_profile(
    chain,
    elev,
    min_offset,
    max_offset,
    max_grade,
    min_grade,
    k_crest_min,
    k_crest_max,
    k_sag_min,
    k_sag_max,
    min_vpi_spacing=20.0,
    sample_interval=5.0,
):
    """
    chain, elev : existing ground profile arrays (already covered/valid-only,
                  ascending chainage)
    max_grade   : hard limit on |grade| (%), applies both up and down
    min_grade   : soft target minimum |grade| (%); 0 disables the check.
                  Not force-enforced (see module docstring, priority 5).
    Returns DesignProfileResult.
    """
    if len(chain) < 2:
        raise ValueError(
            "Need at least 2 valid ground profile points to design against"
        )
    if max_grade <= 0:
        raise ValueError("max_grade must be > 0")

    vpis = _fit_grade_lines(
        chain,
        elev,
        min_offset,
        max_offset,
        max_grade,
        min_grade,
        min_vpi_spacing,
    )
    vpis = _protect_min_k(vpis, k_crest_min, k_sag_min)
    vpis = _apply_global_offset_shift(
        vpis, chain, elev, min_offset, max_offset, max_grade
    )

    return fit_curves_for_vpis(
        vpis,
        k_crest_min,
        k_crest_max,
        k_sag_min,
        k_sag_max,
        min_grade=min_grade,
        sample_interval=sample_interval,
        chain=chain,
        elev=elev,
        min_offset=min_offset,
        max_offset=max_offset,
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

    def add_curve(vpi, g1, g2, L, kind, clip_before=None):
        bvc_c = vpi.chainage - L / 2.0
        bvc_e = vpi.elevation - (g1 / 100.0) * (L / 2.0)
        r = (g2 - g1) / 100.0 / L if L > 0 else 0.0
        steps = max(4, int(math.ceil(L / sample_interval)))
        for k in range(1, steps + 1):
            x = L * k / steps
            c = bvc_c + x
            if clip_before is not None and c < clip_before:
                # This point falls before the cursor - the previous
                # VPI's curve/straight run already wrote points out to
                # there, so including it would make chainage go
                # backward. Skip it, keep the curve's true shape
                # (defined by its own natural BVC/elevation) for
                # everything from the cursor onward.
                continue
            e = bvc_e + (g1 / 100.0) * x + (r / 2.0) * x**2
            chs.append(c)
            els.append(e)
            tags.append(kind)
        return bvc_c, vpi.chainage + L / 2.0

    cursor_c, cursor_e = vpis[0].chainage, vpis[0].elevation
    chs.append(cursor_c)
    els.append(cursor_e)
    tags.append("grade")

    n_overlap_clamped = 0
    for i in range(1, n):
        curve = curves[i] if i < len(curves) else None
        seg_grade = grades[i - 1]

        if curve is not None and curve.length > 0:
            bvc_c = vpis[i].chainage - curve.length / 2.0
            evc_c = vpis[i].chainage + curve.length / 2.0
            clip_before = None
            if bvc_c < cursor_c:
                # This curve's own BVC lands before the cursor - the
                # previous VPI's curve (or straight run) hasn't finished
                # yet, i.e. these two vertical curves actually overlap in
                # chainage (VPI spacing too tight for the curve lengths
                # involved). Without this guard, add_grade_run() below
                # silently no-ops (its length is <= 0) and add_curve()
                # then appends points starting BEFORE the chainage
                # already written - the densified profile's chainage
                # stops being monotonically increasing, which is exactly
                # what breaks every downstream consumer that assumes
                # stations march forward along the line (the corridor
                # tab's station generation chief among them). Clip the
                # curve's own point generation to the cursor instead of
                # shifting the curve's definition - keeps the curve's
                # true mathematical shape intact and just omits the
                # portion that would overlap what's already written. The
                # K/VPI-spacing protection upstream is meant to prevent
                # the overlap happening in the first place, so this is a
                # last-resort safety net, not the primary fix.
                clip_before = cursor_c
                n_overlap_clamped += 1
            # straight run from cursor up to BVC (a no-op if bvc_c <= cursor_c)
            add_grade_run(
                cursor_c, cursor_e, bvc_c, seg_grade, skip_first=True
            )
            add_curve(
                vpis[i],
                curve.grade_in,
                curve.grade_out,
                curve.length,
                curve.kind,
                clip_before=clip_before,
            )
            cursor_c, cursor_e = evc_c, els[-1]
        else:
            add_grade_run(
                cursor_c,
                cursor_e,
                vpis[i].chainage,
                seg_grade,
                skip_first=True,
            )
            cursor_c, cursor_e = vpis[i].chainage, vpis[i].elevation

    return chs, els, tags, n_overlap_clamped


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
        breach_mask.append(
            offset < min_offset - 1e-6 or offset > max_offset + 1e-6
        )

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
            "priority constraint (K, VC length, VPI spacing, or max grade) "
            "took precedence over staying within the envelope."
        )
