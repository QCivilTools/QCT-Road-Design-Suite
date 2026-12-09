# -*- coding: utf-8 -*-
"""
QCT Road Design Suite - core business logic (QCT-Plugin-Structure-Standard.md
§6 'core.py conventions': no PyQt widget imports, UI-agnostic, functions
take plain data in / return plain data or QGIS core objects out.

Packaged as core/__init__.py rather than a top-level core.py so the
dependency-free geometry engines (core/geometry_alignment.py,
core/vertical_alignment.py, core/centerline.py - see §1, "any reusable
geometry/math engine ... goes in core/geometry_<name>.py") can live
alongside it as a proper subpackage without a core.py-vs-core/ naming
collision. Importing `from .core import <name>` reads the same as the
standard's `core.py` convention.
"""

import os
import math

from qgis.core import (
    QgsProject,
    QgsGeometry,
    QgsPointXY,
    QgsPoint,
    QgsVectorLayer,
    QgsFeature,
    QgsField,
    QgsRaster,
    QgsCoordinateTransform,
    QgsVectorFileWriter,
    QgsWkbTypes,
    QgsPolygon,
    QgsLineString,
    Qgis,
)

from .qgis_compat import field_type, resolve_enum

# A handful of QGIS-core (not Qt) enums have been migrating into the
# central Qgis namespace across several QGIS 3.x releases, independently
# of the Qt5->Qt6 (QGIS 4) switch - see qgis_compat.py's docstring for why
# these specifically need a resolved-at-import-time fallback chain rather
# than one hard-coded nested path.
_IDENTIFY_FORMAT_VALUE = resolve_enum(
    (QgsRaster, "IdentifyFormat", "IdentifyFormatValue"),
    (QgsRaster, "IdentifyFormatValue"),
    (Qgis, "RasterIdentifyFormat", "Value"),
)
_WKB_LINESTRING = resolve_enum(
    (QgsWkbTypes, "Type", "LineString"),
    (QgsWkbTypes, "LineString"),
    (Qgis, "WkbType", "LineString"),
)
_WKB_LINESTRING_25D = resolve_enum(
    (QgsWkbTypes, "Type", "LineString25D"),
    (QgsWkbTypes, "LineString25D"),
    (Qgis, "WkbType", "LineString25D"),
)
_VECTOR_FILE_WRITER_NO_ERROR = resolve_enum(
    (QgsVectorFileWriter, "WriterError", "NoError"),
    (QgsVectorFileWriter, "NoError"),
)


# ---------------------------------------------------------------------------
# Alignment layer -> single ordered geometry
# ---------------------------------------------------------------------------


def alignment_layer_to_single_geometry(align_layer, feats):
    """Merge a possibly multi-feature alignment layer (e.g. this plugin's
    own tangent/circular-segmented output) into one ordered line, using
    the chainage_start attribute to order segments when present."""
    idx = align_layer.fields().indexOf("chainage_start")
    if idx != -1 and len(feats) > 1:
        feats = sorted(feats, key=lambda f: f["chainage_start"])
        pts = []
        for f in feats:
            g = f.geometry()
            seg = g.asMultiPolyline()[0] if g.isMultipart() else g.asPolyline()
            if pts and seg and pts[-1] == seg[0]:
                pts.extend(seg[1:])
            else:
                pts.extend(seg)
        return QgsGeometry.fromPolylineXY(pts)

    geom = feats[0].geometry()
    if geom.isMultipart():
        geom = QgsGeometry.fromPolylineXY(geom.asMultiPolyline()[0])
    return geom


def geometry_to_project_crs(geom, layer):
    project_crs = QgsProject.instance().crs()
    if layer.crs() != project_crs:
        xform = QgsCoordinateTransform(
            layer.crs(), project_crs, QgsProject.instance()
        )
        geom = QgsGeometry(geom)
        geom.transform(xform)
    return geom


# ---------------------------------------------------------------------------
# Surface sampling (gap-aware: returns contiguous covered runs, does not
# bridge across nodata / off-surface-extent sections)
# ---------------------------------------------------------------------------


def sample_surface_along_geometry(geom, surface_layer, interval):
    """Returns list[list[(chainage, elevation)]] - one list per contiguous
    covered run. geom must already be in the project CRS."""
    length = geom.length()
    if length <= 0:
        raise ValueError("The alignment geometry has zero length.")

    n_steps = max(1, int(math.ceil(length / interval)))
    chainages = [min(i * interval, length) for i in range(n_steps + 1)]

    provider = surface_layer.dataProvider()
    raster_crs = surface_layer.crs()
    project_crs = QgsProject.instance().crs()
    xform = None
    if raster_crs != project_crs:
        xform = QgsCoordinateTransform(
            project_crs, raster_crs, QgsProject.instance()
        )

    segments = []
    current = []
    n_missing = 0
    for ch in chainages:
        pt = geom.interpolate(ch).asPoint()
        sample_pt = xform.transform(pt) if xform is not None else pt
        ident = provider.identify(sample_pt, _IDENTIFY_FORMAT_VALUE)
        val = None
        if ident.isValid():
            val = ident.results().get(1)
        if val is None:
            n_missing += 1
            if len(current) >= 2:
                segments.append(current)
            current = []
            continue
        current.append((ch, val))
    if len(current) >= 2:
        segments.append(current)

    return segments, n_missing, len(chainages)


# ---------------------------------------------------------------------------
# Horizontal alignment output layer
# ---------------------------------------------------------------------------


def build_horizontal_layer(result, crs):
    """result: geometry_alignment.AlignmentResult. Returns a memory
    QgsVectorLayer segmented by element type with chainage attributes.

    NOTE: circular elements are stored as a densified polyline (many
    short straight chords), not a true QgsCircularString arc. An earlier
    version of this function used true circular-arc geometry for exact
    curve precision, but reading that geometry back (generating a
    Vertical profile from this layer, or reusing it as an "Existing line
    layer" rough-alignment input) repeatedly broke in ways that weren't
    fully catchable without a live QGIS environment to test against -
    once as a silent asPolyline()/asMultiPolyline() failure on curved
    WKB types, then again as a straight AttributeError when the assumed
    fix (QgsGeometry.segmentize()) turned out not to exist on this QGIS
    version's API either. Reverted deliberately in favour of reliability:
    a densified polyline at the existing sample_interval is visually and
    functionally exact for essentially any real civil engineering use,
    and this whole class of read-back bug simply can't occur for a plain
    LineString."""
    layer = QgsVectorLayer(
        f"LineString?crs={crs.authid()}", "QCT Horizontal Alignment", "memory"
    )
    prov = layer.dataProvider()
    prov.addAttributes(
        [
            QgsField("element", field_type("string")),
            QgsField("chainage_start", field_type("double")),
            QgsField("chainage_end", field_type("double")),
        ]
    )
    layer.updateFields()

    pts, stations, tags = result.polyline, result.stations, result.element_tags
    feats = []
    i = 0
    while i < len(pts) - 1:
        j = i
        tag = tags[i + 1] if i + 1 < len(tags) else tags[i]
        while j < len(pts) - 1 and tags[j + 1] == tag:
            j += 1
        seg_pts = [QgsPointXY(x, y) for x, y in pts[i: j + 1]]
        if len(seg_pts) >= 2:
            f = QgsFeature(layer.fields())
            f.setGeometry(QgsGeometry.fromPolylineXY(seg_pts))
            f.setAttributes([tag, stations[i], stations[j]])
            feats.append(f)
        i = j if j > i else i + 1

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


# ---------------------------------------------------------------------------
# Design profile -> 3D line geometry (X, Y from the sampled alignment
# geometry, Z from the design profile elevation at each chainage)
# ---------------------------------------------------------------------------


def build_design_3d_geometry(design_result, base_geom):
    """base_geom: the same (project-CRS) alignment geometry used to sample
    the existing surface for this profile. Returns a QgsGeometry LineStringZ.
    """
    pts = []
    for c, z in zip(design_result.chainages, design_result.elevations):
        c_clamped = min(max(c, 0.0), base_geom.length())
        xy = base_geom.interpolate(c_clamped).asPoint()
        pts.append(QgsPoint(xy.x(), xy.y(), z))
    return QgsGeometry.fromPolyline(pts)


# ---------------------------------------------------------------------------
# Export: design line as GeoPackage (3D) or DXF, and profile table as Excel
# ---------------------------------------------------------------------------


def export_line_geometry(
    geometry, crs, filepath, driver_name, layer_name="design_line"
):
    """Writes a single-feature line layer (3D-aware) to disk via OGR through
    QgsVectorFileWriter. driver_name: 'GPKG' or 'DXF'."""
    from qgis.core import QgsFields

    fields = QgsFields()

    is_z = QgsWkbTypes.hasZ(geometry.wkbType())
    wkb_type = _WKB_LINESTRING_25D if is_z else _WKB_LINESTRING

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = driver_name
    options.fileEncoding = "UTF-8"
    options.layerName = layer_name

    writer = QgsVectorFileWriter.create(
        filepath,
        fields,
        wkb_type,
        crs,
        QgsProject.instance().transformContext(),
        options,
    )
    if writer is None or writer.hasError() != _VECTOR_FILE_WRITER_NO_ERROR:
        err = (
            writer.errorMessage()
            if writer is not None
            else "writer could not be created"
        )
        raise RuntimeError(f"Could not create {driver_name} file: {err}")

    feat = QgsFeature(fields)
    feat.setGeometry(geometry)
    ok = writer.addFeature(feat)
    del writer
    if not ok:
        raise RuntimeError(
            f"Failed to write the design line feature to {filepath}"
        )


def export_profile_table_excel(rows, headers, filepath, chart_image_path=None):
    """rows: list[list[str/float]], headers: list[str]. Writes an .xlsx via
    openpyxl. Raises ImportError with a clear message if openpyxl isn't
    available in the QGIS Python environment, so the caller can show a
    friendly dialog rather than a raw traceback.

    chart_image_path: optional path to a PNG already rendered by the caller
    (e.g. a temp file from the profile chart's matplotlib figure); if given,
    it's embedded on its own "Profile Chart" sheet, added first so it's the
    sheet the workbook opens on."""
    try:
        import openpyxl
        from openpyxl.styles import Font
    except ImportError as e:
        raise ImportError(
            "openpyxl is not installed in this QGIS Python environment. "
            "Install it via the OSGeo4W Shell: python -m pip install openpyxl"
        ) from e

    wb = openpyxl.Workbook()

    if chart_image_path and os.path.isfile(chart_image_path):
        try:
            from openpyxl.drawing.image import Image as XLImage

            chart_ws = wb.active
            chart_ws.title = "Profile Chart"
            img = XLImage(chart_image_path)
            chart_ws.add_image(img, "A1")
            ws = wb.create_sheet("Profile Table")
        except Exception:
            # Image embedding is a nice-to-have - fall back to a table-only
            # workbook rather than failing the whole export over it.
            ws = wb.active
            ws.title = "Profile"
    else:
        ws = wb.active
        ws.title = "Profile"

    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append(row)
    for col_cells in ws.columns:
        width = (
            max(
                len(str(c.value)) if c.value is not None else 0
                for c in col_cells
            )
            + 2
        )
        ws.column_dimensions[col_cells[0].column_letter].width = width

    wb.save(filepath)


# ---------------------------------------------------------------------------
# Corridor cross-sections: QGIS-facing wrapper around core/corridor.py
# ---------------------------------------------------------------------------


def make_raster_sampler(surface_layer):
    """Returns sample_fn(x, y) -> float|None reading surface_layer at
    (x, y) given in the PROJECT crs, transforming to the raster's own crs
    first if they differ. Matches the same identify() approach used for
    the longitudinal profile sampling."""
    provider = surface_layer.dataProvider()
    raster_crs = surface_layer.crs()
    project_crs = QgsProject.instance().crs()
    xform = None
    if raster_crs != project_crs:
        xform = QgsCoordinateTransform(
            project_crs, raster_crs, QgsProject.instance()
        )

    def sample_fn(x, y):
        pt = QgsPointXY(x, y)
        if xform is not None:
            pt = xform.transform(pt)
        ident = provider.identify(pt, _IDENTIFY_FORMAT_VALUE)
        if not ident.isValid():
            return None
        return ident.results().get(1)

    return sample_fn


def stations_from_design(
    design_geom, design_chainages, design_elevations, frequency
):
    """Builds the (chainage, x, y, tangent_angle, design_elev, local_radius)
    tuples generate_cross_sections() needs, from a project-CRS design-line
    geometry plus its parallel chainage/elevation arrays (e.g. a
    DesignProfileResult's own chainages/elevations, or any other station-
    elevation series sampled along the same geometry).

    local_radius: signed radius of curvature of the ALIGNMENT at this
    station (positive = curving left/CCW as chainage increases, negative
    = curving right/CW, None = effectively straight), estimated from the
    tangent-angle change between the neighbouring stations - i.e. the
    exact quantity that determines whether two ADJACENT cross-sections
    can fold over each other on a tight curve, which is what
    core.corridor uses it for (capping how far a row can extend on the
    inside of the curve so that can't happen)."""
    length = design_geom.length()
    if length <= 0:
        return []
    n_steps = max(1, int(math.ceil(length / frequency)))

    # Build the geometry's own vertex list ONCE, with cumulative 2D
    # distance - gives an EXACT segment-based tangent direction per
    # station instead of a small-epsilon symmetric finite difference.
    # The epsilon approach could straddle two different straight facets
    # of a densified curve inconsistently (especially right at a PI or
    # curve boundary, or on a tight curve where the facets are short
    # relative to the epsilon), producing a tangent angle that doesn't
    # match the true local direction there - which then throws off every
    # cross-section built from it, including chainages well past the
    # actual problem point. Using the literal segment the station falls
    # on removes that ambiguity entirely.
    verts = []
    cum = 0.0
    prev_xy = None
    for v in design_geom.vertices():
        x, y = v.x(), v.y()
        if prev_xy is not None:
            cum += math.hypot(x - prev_xy[0], y - prev_xy[1])
        verts.append((cum, x, y))
        prev_xy = (x, y)

    def tangent_at(ch):
        """Direction of the exact vertex segment containing chainage ch."""
        if len(verts) < 2:
            return 0.0
        # Find the last vertex with cumulative distance <= ch (linear scan
        # is fine here - called once per station, and vertex counts are
        # modest even for a long, densely-sampled alignment).
        k = 0
        for i in range(len(verts) - 1):
            if verts[i][0] <= ch:
                k = i
            else:
                break
        d0, x0, y0 = verts[k]
        d1, x1, y1 = verts[min(k + 1, len(verts) - 1)]
        if d1 - d0 < 1e-9:
            # Degenerate (near-duplicate) vertices - fall back to the next
            # non-degenerate segment forward, or hold the previous angle.
            for j in range(k + 1, len(verts) - 1):
                if verts[j + 1][0] - verts[j][0] > 1e-9:
                    d0, x0, y0 = verts[j]
                    d1, x1, y1 = verts[j + 1]
                    break
        return math.atan2(y1 - y0, x1 - x0)

    raw = []
    for i in range(n_steps + 1):
        ch = min(i * frequency, length)
        pt = design_geom.interpolate(ch).asPoint()
        angle = tangent_at(ch)
        elev = _interp_1d(ch, design_chainages, design_elevations)
        if elev is None:
            continue
        raw.append((ch, pt.x(), pt.y(), angle, elev))

    stations = []
    n = len(raw)
    for i, (ch, x, y, angle, elev) in enumerate(raw):
        i_prev, i_next = max(0, i - 1), min(n - 1, i + 1)
        ch_prev, ang_prev = raw[i_prev][0], raw[i_prev][3]
        ch_next, ang_next = raw[i_next][0], raw[i_next][3]
        ds = ch_next - ch_prev
        local_radius = None
        if ds > 1e-6:
            dtheta = ang_next - ang_prev
            while dtheta > math.pi:
                dtheta -= 2 * math.pi
            while dtheta < -math.pi:
                dtheta += 2 * math.pi
            curvature = dtheta / ds
            if abs(curvature) > 1e-9:
                local_radius = 1.0 / curvature
        stations.append((ch, x, y, angle, elev, local_radius))
    return stations


def _interp_1d(x, xs, ys):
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


def extract_chainage_elevation_from_3d_line(geom):
    """Iterates a line geometry's own Z-aware vertices (via geom.vertices(),
    NOT asPolyline()/asMultiPolyline() which silently drop Z) and returns
    parallel (chainages, elevations) arrays, chainage = cumulative 2D
    distance along the vertices. Works for any 3D line layer, not just
    ones this plugin created - e.g. an externally-supplied design line."""
    chainages, elevations = [], []
    cum = 0.0
    prev_xy = None
    for v in geom.vertices():
        if not v.is3D():
            continue
        x, y, z = v.x(), v.y(), v.z()
        if prev_xy is not None:
            cum += math.hypot(x - prev_xy[0], y - prev_xy[1])
        chainages.append(cum)
        elevations.append(z)
        prev_xy = (x, y)
    return chainages, elevations


def build_top_cross_section_layer(sections, crs):
    """sections: list[corridor.CrossSection]. Returns a memory line layer,
    one polyline per station, for the TOP surface only (left catch ->
    template points -> right catch)."""
    layer = QgsVectorLayer(
        f"LineStringZ?crs={crs.authid()}",
        "QCT Corridor Cross Sections - Top",
        "memory",
    )
    prov = layer.dataProvider()
    prov.addAttributes(
        [
            QgsField("chainage", field_type("double")),
            QgsField("n_points", field_type("int")),
            QgsField("warnings", field_type("string")),
        ]
    )
    layer.updateFields()

    feats = []
    for sec in sections:
        if len(sec.points) < 2:
            continue
        pts = [QgsPoint(p.x, p.y, p.z) for p in sec.points]
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPolyline(pts))
        f.setAttributes(
            [sec.chainage, len(sec.points), "; ".join(sec.warnings)]
        )
        feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


def build_subgrade_cross_section_layer(sections, crs):
    """sections: list[corridor.CrossSection]. Returns a memory line layer,
    one polyline per station, for the SUBGRADE line only (layer-bottom
    points wherever Thickness > 0, plus the daylight tie-in points)."""
    layer = QgsVectorLayer(
        f"LineStringZ?crs={crs.authid()}",
        "QCT Corridor Cross Sections - Subgrade",
        "memory",
    )
    prov = layer.dataProvider()
    prov.addAttributes(
        [
            QgsField("chainage", field_type("double")),
            QgsField("n_points", field_type("int")),
        ]
    )
    layer.updateFields()

    feats = []
    for sec in sections:
        if len(sec.subgrade_points) < 2:
            continue
        pts = [QgsPoint(p.x, p.y, p.z) for p in sec.subgrade_points]
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPolyline(pts))
        f.setAttributes([sec.chainage, len(sec.subgrade_points)])
        feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


def build_road_string_layer(sections, template, crs):
    """Returns a memory LineStringZ layer with one polyline PER TEMPLATE
    ROW, running the length of the corridor (e.g. "pavement edge left" as
    a single continuous string), rather than per-station cross-sections.
    Matches points across stations by row_index - the same template row
    always identifies the same physical feature. Rows that failed to
    resolve at some stations (daylighting warnings, etc.) simply have
    gaps in their string, split into separate features rather than
    bridged across the gap.

    Uses the same repaired (fold-trimmed) copy of the sections as the TIN,
    so the strings always follow the TIN's boundary regardless of which
    button was pressed first."""
    sections = prepare_sections_for_surface(sections, use_subgrade=False)[0]
    layer = QgsVectorLayer(
        f"LineStringZ?crs={crs.authid()}", "QCT Road Strings", "memory"
    )
    prov = layer.dataProvider()
    prov.addAttributes(
        [
            QgsField("row_index", field_type("int")),
            QgsField("description", field_type("string")),
        ]
    )
    layer.updateFields()

    n_rows = len(template.points)
    feats = []
    for row_idx in range(n_rows):
        description = template.points[row_idx].description
        run = []
        for sec in sections:
            pt = next((p for p in sec.points if p.row_index == row_idx), None)
            if pt is None:
                if len(run) >= 2:
                    f = QgsFeature(layer.fields())
                    f.setGeometry(
                        QgsGeometry.fromPolyline(
                            [QgsPoint(p.x, p.y, p.z) for p in run]
                        )
                    )
                    f.setAttributes([row_idx, description])
                    feats.append(f)
                run = []
            else:
                run.append(pt)
        if len(run) >= 2:
            f = QgsFeature(layer.fields())
            f.setGeometry(
                QgsGeometry.fromPolyline(
                    [QgsPoint(p.x, p.y, p.z) for p in run]
                )
            )
            f.setAttributes([row_idx, description])
            feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


# ---------------------------------------------------------------------------
# Design TIN + rasterized surface - built from a LOCAL, per-adjacent-
# station-pair Delaunay triangulation (see triangulate_sections() below
# for the full rationale), NOT a single global Delaunay over the whole
# point cloud and NOT structured row-to-row lofting. A constrained
# Delaunay approach (string lines as breaklines, matching how tools like
# Civil3D build a corridor TIN) was investigated and rejected: it hung
# indefinitely on a tight-curve test case (verified past a 60-second
# timeout) because the corridor's own boundary polygon can become self-
# intersecting on a genuinely tight curve, which the underlying PSLG
# triangulation algorithm doesn't tolerate. The current approach trades
# some coverage on very tight curves (a triangle that would overlap
# something else is dropped rather than precisely clipped) for
# unconditional stability - it cannot hang or crash regardless of how
# extreme the input geometry is, which was judged the more important
# property after that finding.
# ---------------------------------------------------------------------------


def _row_priority(row_index, n_rows):
    """Rows closer to the template's centre (assumed to be the
    centreline, given the template's left-edge...centreline...right-edge
    row ordering) get higher priority; the outermost rows (typically
    daylight) get the lowest. Two rows equidistant from centre (e.g. a
    template's symmetric left/right daylight edges) get the SAME
    priority level, by design - see _trim_cross_row_intersections."""
    center = (n_rows - 1) / 2.0
    return -abs(row_index - center)


def _rail_crossings(xy_a, xy_b):
    """All (i, j) where segment i of polyline A properly crosses segment j
    of polyline B - same strict test as seg_intersect_t in
    _trim_cross_row_intersections (parameters strictly inside 1e-9..1-1e-9,
    parallel within 1e-12 ignored), but candidate pairs come from a grid,
    so cost grows with the number of segments rather than its square
    (matters once station spacing goes below 1 m)."""
    import numpy as np
    if len(xy_a) < 2 or len(xy_b) < 2:
        return []
    A = np.asarray(xy_a, dtype=float)
    B = np.asarray(xy_b, dtype=float)
    a0, a1 = A[:-1], A[1:]
    b0, b1 = B[:-1], B[1:]
    lens = np.concatenate((np.hypot(*(a1 - a0).T), np.hypot(*(b1 - b0).T)))
    cell = max(float(np.median(lens)) * 4.0, 1e-6)
    grid = {}
    blo = np.minimum(b0, b1)
    bhi = np.maximum(b0, b1)
    for j in range(len(b0)):
        for gi in range(int(blo[j, 0] // cell), int(bhi[j, 0] // cell) + 1):
            for gj in range(int(blo[j, 1] // cell),
                            int(bhi[j, 1] // cell) + 1):
                grid.setdefault((gi, gj), []).append(j)
    alo = np.minimum(a0, a1)
    ahi = np.maximum(a0, a1)
    pi, pj = [], []
    for i in range(len(a0)):
        js = set()
        for gi in range(int(alo[i, 0] // cell), int(ahi[i, 0] // cell) + 1):
            for gj in range(int(alo[i, 1] // cell),
                            int(ahi[i, 1] // cell) + 1):
                js.update(grid.get((gi, gj), ()))
        pi.extend([i] * len(js))
        pj.extend(js)
    if not pi:
        return []
    pi = np.array(pi)
    pj = np.array(pj)
    x1, y1 = a0[pi, 0], a0[pi, 1]
    x2, y2 = a1[pi, 0], a1[pi, 1]
    x3, y3 = b0[pj, 0], b0[pj, 1]
    x4, y4 = b1[pj, 0], b1[pj, 1]
    d = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
    ok = np.abs(d) >= 1e-12
    d = np.where(ok, d, 1.0)
    t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / d
    u = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / d
    hit = ok & (t > 1e-9) & (t < 1 - 1e-9) & (u > 1e-9) & (u < 1 - 1e-9)
    return sorted(zip(pi[hit].tolist(), pj[hit].tolist()))


def _trim_cross_row_intersections(sections, use_subgrade):
    """Where two DIFFERENT rows' own rails cross each other in plan
    (e.g. the left daylight boundary sweeping all the way across to
    where the centreline or the pavement edge is, on an extremely tight
    curve - not one row folding over itself, which
    _trim_daylight_self_intersections already handles separately and
    runs before this), resolves the conflict by priority order: Centre
    line highest, decreasing with distance to either side, daylight
    lowest (see _row_priority). The lower-priority row's points inside
    the overlap are removed; the higher-priority row is untouched. Two
    rows at the SAME priority level (e.g. left and right daylight both
    reaching across to the far side) split the contested span instead of
    one arbitrarily winning: each keeps roughly its own half.

    Same safety-cap principle as the self-intersection trim: if
    resolving a single pair would remove more than MAX_REMOVE_FRACTION
    of either row's own points, that pair's conflict is left unresolved
    (falls back to the existing triangle-level overlap safety net for
    it) rather than applying an oversized removal."""

    rails = (
        {}
    )
    # row_index -> list[(station_index, SectionPoint)] - EVERY row, not just
    # daylight
    for si, sec in enumerate(sections):
        pts = sec.subgrade_points if use_subgrade else sec.points
        for p in pts:
            if p.row_index is None:
                continue
            rails.setdefault(p.row_index, []).append((si, p))

    if len(rails) < 2:
        return sections, 0

    n_rows = max(rails.keys()) + 1
    row_ids = sorted(rails.keys())

    MAX_REMOVE_FRACTION = 0.35
    to_remove = set()
    n_conflicts = 0

    for a_pos in range(len(row_ids)):
        for b_pos in range(a_pos + 1, len(row_ids)):
            row_a, row_b = row_ids[a_pos], row_ids[b_pos]
            entries_a, entries_b = rails[row_a], rails[row_b]
            if len(entries_a) < 2 or len(entries_b) < 2:
                continue
            xy_a = [(p.x, p.y) for _, p in entries_a]
            xy_b = [(p.x, p.y) for _, p in entries_b]

            hits = _rail_crossings(xy_a, xy_b)
            if len(hits) < 2:
                # need an entry AND an exit crossing to define a bounded
                # overlap
                continue

            i_vals = sorted(i for i, _ in hits)
            j_vals = sorted(j for _, j in hits)
            a_lo, a_hi = i_vals[0], i_vals[-1]
            b_lo, b_hi = j_vals[0], j_vals[-1]
            a_contested = list(range(a_lo + 1, a_hi + 1))
            b_contested = list(range(b_lo + 1, b_hi + 1))
            if not a_contested and not b_contested:
                continue

            pa, pb = _row_priority(row_a, n_rows), _row_priority(row_b, n_rows)
            row_to_remove = set()
            if abs(pa - pb) < 1e-9:
                # Same priority level - split rather than let one win outright.
                for k in a_contested[len(a_contested) // 2:]:
                    row_to_remove.add((row_a, entries_a[k][0]))
                for k in b_contested[: len(b_contested) // 2]:
                    row_to_remove.add((row_b, entries_b[k][0]))
            elif pa > pb:
                for k in b_contested:
                    row_to_remove.add((row_b, entries_b[k][0]))
            else:
                for k in a_contested:
                    row_to_remove.add((row_a, entries_a[k][0]))

            count_a = sum(1 for (r, _) in row_to_remove if r == row_a)
            count_b = sum(1 for (r, _) in row_to_remove if r == row_b)
            if (
                count_a and count_a / len(entries_a) > MAX_REMOVE_FRACTION
            ) or (count_b and count_b / len(entries_b) > MAX_REMOVE_FRACTION):
                # safety cap tripped for this pair - leave both untouched
                continue

            to_remove |= row_to_remove
            n_conflicts += 1

    if not to_remove:
        return sections, 0

    for si, sec in enumerate(sections):
        pts_list = sec.subgrade_points if use_subgrade else sec.points
        new_pts = [p for p in pts_list if (p.row_index, si) not in to_remove]
        if use_subgrade:
            sec.subgrade_points = new_pts
        else:
            sec.points = new_pts
    return sections, n_conflicts


def _trim_daylight_self_intersections(sections, use_subgrade):
    """Where a single row's own rail (its sequence of points across
    stations - the "string line") crosses itself in plan, this clips
    the fold at the exact intersection point rather than deleting it
    outright: the point just before the fold is moved to sit exactly at
    the crossing (keeping ITS OWN interpolated elevation there), the
    point just after the fold is likewise moved to the SAME (X,Y) with
    ITS OWN elevation there, and everything strictly between them (the
    true interior of the loop) is removed. The two clip points
    deliberately keep their own, independently-interpolated Z - two
    different batters/reaches meeting at one (X,Y) genuinely can be at
    different elevations, and inventing an averaged value there would
    misrepresent both.

    REVERTED from true virtual-cross-section insertion (a prior version
    of this function) after inspecting real project data and finding a
    serious bug that approach introduced: inserting a new "sparse"
    section containing only the ONE row's clipped point caused EVERY
    OTHER row - including the centreline, which this function never
    even touches directly - to be treated as having a genuine gap at
    that same station index, because the triangulation (and the road-
    string export) both assume "row X has no point at this station"
    means a real gap for that row, not "this station only exists for a
    different row entirely". Confirmed directly against an uploaded
    project's exported road-string layer: the centreline string was
    broken into 3 fragments at the exact same two locations as every
    other row, ~1m apart each time - a station-label precision
    improvement is not worth reintroducing gaps for rows that were never
    actually part of the fold. Repositioning an existing station's point
    does leave that station's chainage label slightly imprecise at the
    fold (the trade-off going back to accepting), but it does not break
    any OTHER row's continuity, which the insertion approach did.

    This matters versus simply deleting every point in the fold and
    letting the two surviving neighbours connect directly: that leaves
    an artificial straight bridge cutting across empty space between
    wherever the fold happened to start and end, which is visibly wrong
    (a spurious spike/sliver in the string line) rather than the string
    line cleanly stopping at the true boundary.

    This is deliberately different from (and runs before) the overlap-
    safety-net in triangulate_sections(), which only ever decides
    whether to keep or discard a whole TRIANGLE after the fact: clipping
    the source points themselves means the cross-sections either side of
    a fold stay fully intact (bridged normally to their own true
    neighbours), stopping exactly at the real boundary, rather than
    losing a whole cross-section-to-cross-section bridge (or gaining a
    spurious diagonal one) because part of it happened to fold.

    Applied per row_index, and only to rows that can actually vary
    station to station (daylight/slope/wall) - a fixed template row
    (SL=0) has no search-driven reach to fold, so its rail is trimmed by
    definition already.

    Safety cap: if clipping would remove more than MAX_REMOVE_FRACTION
    of a single row's points (counting only the interior points deleted
    outright, not the two boundary points that get repositioned), that
    row's trim is skipped entirely and its points are left untouched
    (falling back to the existing triangle-level overlap safety net for
    that row, as if this function didn't run for it). A genuine fold on
    a tight curve is a small, local loop - a handful of points, not a
    large share of a whole row - so an attempted removal that large is
    treated as a sign of an undiscovered edge case in this detection
    rather than a real fold. This bounds the worst case structurally:
    whatever the root cause of an earlier report of this removing far
    more than intended turns out to be, this cap makes that outcome
    impossible by construction, not just unlikely - capped independently
    per row, so one row tripping the cap never affects any other row."""

    def area2(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def seg_intersect_t(p1, p2, p3, p4):
        x1, y1 = p1
        x2, y2 = p2
        x3, y3 = p3
        x4, y4 = p4
        d = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
        if abs(d) < 1e-12:
            return None
        t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / d
        u = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / d
        if 1e-9 < t < 1 - 1e-9 and 1e-9 < u < 1 - 1e-9:
            return t, u
        return None

    def find_self_intersecting_span(rail_xy):
        n = len(rail_xy)
        for i in range(n - 1):
            for j in range(i + 2, n - 1):
                if i == 0 and j == n - 2:
                    continue
                hit = seg_intersect_t(
                    rail_xy[i], rail_xy[i + 1], rail_xy[j], rail_xy[j + 1]
                )
                if hit is not None:
                    return i, j, hit
        return None

    # Build each row's rail: (station_index, point_object) in station
    # order, daylight/slope/wall points only.
    rails = {}  # row_index -> list[(station_index, SectionPoint)]
    for si, sec in enumerate(sections):
        pts = sec.subgrade_points if use_subgrade else sec.points
        for p in pts:
            if p.row_index is None or p.kind not in (
                "daylight",
                "slope",
                "wall",
            ):
                continue
            rails.setdefault(p.row_index, []).append((si, p))

    to_remove = (
        set()
    )
    # (row_index, station_index) pairs - interior of a fold, deleted outright
    to_clip = (
        {}
    )
    # (row_index, station_index) -> (x, y, z) - boundary points, repositioned
    n_trimmed_spans = 0
    MAX_REMOVE_FRACTION = 0.35  # safety cap - see docstring
    for row_index, entries in rails.items():
        if len(entries) < 3:
            continue
        working = list(
            range(len(entries))
        )  # positions into entries still live
        row_to_remove = set()
        row_to_clip = {}
        row_spans = 0
        seen_clip_xy = (
            []
        )  # guards against re-detecting the same pinch point forever
        guard = 0
        while guard < 200:
            guard += 1
            sub_xy = [(entries[k][1].x, entries[k][1].y) for k in working]
            found = find_self_intersecting_span(sub_xy)
            if found is None:
                break
            i, j, (t, u) = found
            si_before, p_before_end = entries[working[i]]
            si_after_start, p_after_start = entries[working[i + 1]]
            si_before_end, p_before_seg_end = entries[working[j]]
            si_after, p_after = entries[working[j + 1]]
            # Recompute the exact crossing point/elevations from the two
            # crossing segments (i, i+1) and (j, j+1) in ORIGINAL (row,
            # not sub_xy-local) point terms, matching seg_intersect_t's
            # t/u against those same two segments.
            p1 = (p_before_end.x, p_before_end.y, p_before_end.z)
            p2 = (p_after_start.x, p_after_start.y, p_after_start.z)
            p3 = (p_before_seg_end.x, p_before_seg_end.y, p_before_seg_end.z)
            p4 = (p_after.x, p_after.y, p_after.z)
            ix = p1[0] + t * (p2[0] - p1[0])
            iy = p1[1] + t * (p2[1] - p1[1])
            z_before = p1[2] + t * (p2[2] - p1[2])
            z_after = p3[2] + u * (p4[2] - p3[2])
            # Once a fold is clipped, its two boundary points sit at (or
            # extremely near) the same (X,Y) - a "pinch" that a later
            # rescan can spuriously re-detect as ANOTHER crossing between
            # the segments touching that pinch (they share close-to-the-
            # same endpoint, which isn't a genuine additional fold, just
            # an artifact of having just resolved this one). Without this
            # check that re-detection repeats forever, since resolving it
            # doesn't change the geometry at all - only bounded by the
            # guard limit below rather than actually converging. If this
            # crossing's own location matches one already resolved in
            # this row, stop searching for more in this row instead of
            # reapplying the same clip pointlessly.
            if any(
                math.hypot(ix - sx, iy - sy) < 1e-6 for sx, sy in seen_clip_xy
            ):
                break
            seen_clip_xy.append((ix, iy))
            # Clip the two boundary points (the ones just before/after
            # the fold) to sit exactly at the crossing, each keeping its
            # own interpolated elevation there.
            row_to_clip[(row_index, si_after_start)] = (ix, iy, z_before)
            row_to_clip[(row_index, si_before_end)] = (ix, iy, z_after)
            # Delete every point strictly between those two boundary
            # points - the true interior of the loop.
            for k in working[i + 2: j]:
                si_mid, _ = entries[k]
                row_to_remove.add((row_index, si_mid))
            working = (
                working[: i + 1]
                + [working[i + 1]]
                + [working[j]]
                + working[j + 1:]
            )
            row_spans += 1

        if (
            row_to_remove
            and len(row_to_remove) / len(entries) > MAX_REMOVE_FRACTION
        ):
            continue  # safety cap tripped - leave this row untouched
        to_remove |= row_to_remove
        to_clip.update(row_to_clip)
        n_trimmed_spans += row_spans

    if not to_remove and not to_clip:
        return sections, 0

    for si, sec in enumerate(sections):
        pts_list = sec.subgrade_points if use_subgrade else sec.points
        new_pts = []
        for p in pts_list:
            key = (p.row_index, si)
            if key in to_remove:
                continue
            if key in to_clip:
                cx, cy, cz = to_clip[key]
                p.x, p.y, p.z = cx, cy, cz
            new_pts.append(p)
        if use_subgrade:
            sec.subgrade_points = new_pts
        else:
            sec.points = new_pts
    return sections, n_trimmed_spans


def _clip_crossing_sections(sections, use_subgrade):
    """Where a cross-section's batter crosses an earlier section's batter
    in plan (the inside of a curve whose radius is smaller than the batter
    reach - typically deep fill or cut), both sections are stopped at the
    crossing point instead of running on past each other.

    On a tight curve every inside batter then ends at the same apex - a
    conical fill/cut around the curve centre, which is the real graded
    shape - rather than a dense fan of crossing sections that the TIN can
    only resolve as needles and slivers. Only batter segments (the outer
    point being daylight/slope/wall) are clipped; fixed template rows are
    never touched. The row whose segment was cut is moved onto the
    crossing point (so the daylight string still runs through it) and any
    rows beyond it are dropped at that station. Both sections get the mean
    of their two elevations at the crossing so the surface stays
    single-valued.

    Returns the number of clipped section pairs."""
    batter = ("daylight", "slope", "wall")

    def pts_of(sec):
        return sec.subgrade_points if use_subgrade else sec.points

    def side_chain(sec, sign):
        """Points on one side of the centreline, ordered outward."""
        side = [p for p in pts_of(sec)
                if p.row_index is not None and p.offset * sign > 0]
        side.sort(key=lambda p: abs(p.offset))
        return side

    def first_crossing(cur, cur_o, prev, prev_o):
        """First crossing walking outward along cur: (k, t, m, u) for cur
        segment k and prev segment m, or None."""
        cxy = [cur_o] + [(p.x, p.y) for p in cur]
        pxy = [prev_o] + [(p.x, p.y) for p in prev]
        for k in range(len(cxy) - 1):
            if cur[k].kind not in batter:
                continue
            x1, y1 = cxy[k]
            x2, y2 = cxy[k + 1]
            best = None
            for m in range(len(pxy) - 1):
                if prev[m].kind not in batter:
                    continue
                x3, y3 = pxy[m]
                x4, y4 = pxy[m + 1]
                d = (x2 - x1) * (y4 - y3) - (y2 - y1) * (x4 - x3)
                if abs(d) < 1e-12:
                    continue
                t = ((x3 - x1) * (y4 - y3) - (y3 - y1) * (x4 - x3)) / d
                u = ((x3 - x1) * (y2 - y1) - (y3 - y1) * (x2 - x1)) / d
                if 1e-9 < t < 1 - 1e-9 and 1e-9 < u < 1 - 1e-9:
                    if best is None or t < best[1]:
                        best = (k, t, m, u)
            if best is not None:
                return best
        return None

    def cut(sec, chain, seg, frac, x, y):
        """Moves chain[seg] onto (x, y) - z interpolated along the cut
        segment - and drops every point beyond it. Returns that point."""
        p = chain[seg]
        z0 = chain[seg - 1].z if seg > 0 else p.z
        p.z = z0 + frac * (p.z - z0)
        p.x, p.y = x, y
        drop = {id(q) for q in chain[seg + 1:]}
        if drop:
            kept = [q for q in pts_of(sec) if id(q) not in drop]
            if use_subgrade:
                sec.subgrade_points = kept
            else:
                sec.points = kept
        return p

    def batter_segments(sec, sign):
        chain = side_chain(sec, sign)
        o = (sec.center_x, sec.center_y)
        xy = [o] + [(p.x, p.y) for p in chain]
        return [(xy[k], xy[k + 1]) for k in range(len(chain))
                if chain[k].kind in batter]

    lens = [math.hypot(b[0] - a[0], b[1] - a[1])
            for sec in sections[:200] for sg in (-1.0, 1.0)
            for a, b in batter_segments(sec, sg)]
    cell = max(sorted(lens)[len(lens) // 2] if lens else 10.0, 1.0)

    def cells(a, b):
        for gi in range(int(min(a[0], b[0]) // cell),
                        int(max(a[0], b[0]) // cell) + 1):
            for gj in range(int(min(a[1], b[1]) // cell),
                            int(max(a[1], b[1]) // cell) + 1):
                yield (gi, gj)

    # Batters converging on one apex cross within millimetres to a few
    # centimetres of each other; treating crossings within 5 cm as the same
    # point gives one clean apex instead of a cluster of hairline slivers.
    SNAP = 0.05
    snapped = {}

    def snap(x, y):
        kx, ky = round(x / SNAP), round(y / SNAP)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                hit = snapped.get((kx + dx, ky + dy))
                if hit is not None and math.hypot(
                        hit[0] - x, hit[1] - y) <= SNAP:
                    return hit
        snapped[(kx, ky)] = (x, y)
        return x, y

    n_clipped = 0
    for sign in (-1.0, 1.0):
        grid = {}
        for i, cur_sec in enumerate(sections):
            cur = side_chain(cur_sec, sign)
            co = (cur_sec.center_x, cur_sec.center_y)
            if cur:
                # earlier sections whose batter is near this one's batter
                near = set()
                for a, b in batter_segments(cur_sec, sign):
                    for c in cells(a, b):
                        near.update(grid.get(c, ()))
                best = None
                for j in sorted(near):
                    prev_sec = sections[j]
                    prev = side_chain(prev_sec, sign)
                    if not prev:
                        continue
                    po = (prev_sec.center_x, prev_sec.center_y)
                    hit = first_crossing(cur, co, prev, po)
                    if hit is not None and (
                            best is None or hit[:2] < best[1][:2]):
                        best = (j, hit, prev, po)
                if best is not None:
                    j, (k, t, m, u), prev, po = best
                    cxy = [co] + [(p.x, p.y) for p in cur]
                    x = cxy[k][0] + t * (cxy[k + 1][0] - cxy[k][0])
                    y = cxy[k][1] + t * (cxy[k + 1][1] - cxy[k][1])
                    x, y = snap(x, y)
                    a_pt = cut(cur_sec, cur, k, t, x, y)
                    b_pt = cut(sections[j], prev, m, u, x, y)
                    a_pt.z = b_pt.z = 0.5 * (a_pt.z + b_pt.z)
                    n_clipped += 1
            for a, b in batter_segments(cur_sec, sign):
                for c in cells(a, b):
                    grid.setdefault(c, []).append(i)
    return n_clipped


def prepare_sections_for_surface(sections, use_subgrade=False):
    """Returns (repaired deep copy of sections, n_fold_trims,
    n_cross_row_trims, n_crossing_sections_clipped).
    The single place the string-line repair is applied, used by both the
    TIN/surface and the road-string export so all three always match and
    the caller's original sections are never modified."""
    import copy

    work = copy.deepcopy(list(sections))
    n_clipped = _clip_crossing_sections(work, use_subgrade)
    work, n_trimmed_spans = _trim_daylight_self_intersections(
        work, use_subgrade
    )
    work, n_cross_conflicts = _trim_cross_row_intersections(work, use_subgrade)
    return work, n_trimmed_spans, n_cross_conflicts, n_clipped


def triangulate_sections(sections, use_subgrade=False, max_edge_length=None):
    """Builds the design TIN/surface's triangulation from the actual
    cross-section points, using a LOCAL, per-adjacent-station-pair
    Delaunay triangulation (via the 'triangle' library): for each pair
    of consecutive stations, triangulate ONLY those two cross-sections'
    points together, then keep the triangles that actually bridge
    between them (at least one vertex from each side).

    This is deliberately local rather than one single Delaunay call over
    every point in the whole corridor. A single global triangulation
    picks whichever points are geometrically nearest in the WHOLE point
    cloud, which - on real terrain with cross-section widths that vary a
    lot station to station (a narrow reach at one station, a much wider
    one at the next because the ground behaves differently) - can
    legitimately connect a station's points to a geometrically-nearer
    but chainage-DISTANT station instead of its true immediate neighbour.
    Filtering by station adjacency afterward then drops that connection
    as an "artifact", but the station whose points got stolen is left
    under- or un-triangulated, showing up as gaps and spiky, sparse mesh
    running through much of the corridor - a "correct" (non-overlapping)
    but badly INCOMPLETE result. Triangulating each station pair in its
    own isolated local point set removes the possibility of that
    happening at all: there are no other stations' points present to
    steal the connection, so every pair of adjacent cross-sections is
    guaranteed its own triangulated bridge. Delaunay triangulation is
    still mathematically guaranteed to be planar (no two triangles can
    ever overlap) for any input point set, so each local bridge is still
    overlap-free by construction - and because each bridge only spans
    two stations' worth of points, two bridges from different, non-
    overlapping station pairs essentially never fold into each other
    either (the earlier local radius-of-curvature cap on inside-of-curve
    daylight reach, still applied upstream in core.corridor, is what
    keeps that true on a genuinely tight curve).

    use_subgrade=True triangulates sec.subgrade_points (layer-bottom +
    daylight/wall tie-in points) instead of the top surface.

    max_edge_length: if given, drops any triangle whose shorter edge
    between the two stations exceeds this (see _bridging_gap - a long
    daylight batter is legitimately long and must not count). Mainly
    useful when a template row is missing at one of the two stations in a
    pair and its neighbours end up unusually far apart."""
    try:
        import numpy as np
    except ImportError as e:
        raise ImportError(
            "numpy is not installed in this QGIS Python environment."
        ) from e
    try:
        import triangle as tr
    except ImportError as e:
        raise ImportError(
            "The 'triangle' package (Delaunay triangulation) is not "
            "installed in this QGIS Python environment. Install it via "
            "the OSGeo4W Shell: python -m pip install triangle "
            "--break-system-packages"
        ) from e

    # Clips any daylight/slope/wall row that folds over its own earlier
    # self, exactly at the fold's intersection point (each side keeping
    # its own elevation there - see the function's docstring) rather
    # than deleting the fold outright, which left an artificial straight
    # bridge across the gap (a visible spike/sliver in the string line -
    # a real user report, fixed by switching from deletion to clipping).
    # RE-ENABLED with a hard per-row safety cap after an earlier, separate
    # report of this removing far more than intended on a real project,
    # which couldn't be reproduced against several deliberately extreme
    # synthetic tests (tight hairpin, near-full loop, 200-station multi-
    # curve S-shape) - the root cause was never confirmed, so the cap
    # (see _trim_daylight_self_intersections' docstring) exists
    # specifically to bound the worst case structurally regardless of
    # whether some other undiscovered edge case is still lurking: an
    # excessive removal on any one row falls back to leaving that row
    # untouched rather than applying it, making a repeat of that report
    # impossible
    # by construction, not just unlikely.
    # Work on a COPY: the trims below edit point positions in place, and
    # self._corridor_sections is reused by the TIN button, the surface
    # button and the road-string export. Trimming the shared list meant a
    # second call re-trimmed already-trimmed sections, so the surface (or
    # the strings) could come out different from the TIN built just before.
    original_sections = sections
    sections, n_trimmed_spans, n_cross_conflicts, n_clipped = (
        prepare_sections_for_surface(sections, use_subgrade)
    )

    all_pts = []
    is_first_order = (
        []
    )  # parallel to all_pts - True for fixed/SL=0 template rows,
    # False for anything search-derived (daylight/slope/wall)
    per_station_indices = (
        []
    )  # list[list[int]] - global point indices per station
    for si, sec in enumerate(sections):
        pts = sec.subgrade_points if use_subgrade else sec.points
        indices = []
        for p in pts:
            if p.row_index is None:
                continue
            indices.append(len(all_pts))
            all_pts.append((p.x, p.y, p.z))
            is_first_order.append(p.kind == "point")
        per_station_indices.append(indices)

    if len(all_pts) < 3:
        kind = "subgrade" if use_subgrade else "cross-section"
        raise ValueError(
            f"Not enough {kind} points to build a TIN (need at least 3)."
        )

    xy_all = [(x, y) for x, y, z in all_pts]

    # Local per-station-pair triangulation (above) fixes the "orphaned
    # station" failure mode, but says nothing about two DIFFERENT station
    # pairs' bridges overlapping each other - on a tight curve, stations
    # that are many indices apart can still land close together in plan.
    # The local radius-of-curvature cap upstream (core.corridor) is the
    # primary defence against that, but it's a heuristic safety margin
    # (a fixed fraction of the local radius, itself estimated from a
    # 3-station finite difference that can lose accuracy on a genuinely
    # extreme turn - e.g. a near-180-degree turnaround within a couple of
    # stations), not a mathematical guarantee for every possible input -
    # so this stays as a real, final safety net.
    #
    # Checking every candidate against every previously-accepted triangle
    # (true global correctness) is what a "chainage-order window" doesn't
    # give: two bridges from far-apart station pairs can still land close
    # together in PLAN even when they're nowhere near each other in the
    # station-order list, e.g. at a tight loop/turnaround where the
    # alignment doubles back near its own earlier self. A window can only
    # ever catch that by luck. A plain full O(n^2) check is correct but
    # too slow for a large corridor's triangle count, so this uses a
    # uniform spatial grid instead: each accepted triangle is registered
    # in the grid cells its bounding box touches, and a new candidate is
    # only checked against triangles sharing one of ITS cells - global
    # reach (any two triangles that are actually close in space will
    # share a cell, regardless of list order) at a cost close to a local
    # check (a candidate is only compared against genuinely nearby
    # triangles, not the whole mesh).
    xy_min = (min(p[0] for p in xy_all), min(p[1] for p in xy_all))
    xy_max = (max(p[0] for p in xy_all), max(p[1] for p in xy_all))
    extent = max(
        float(xy_max[0] - xy_min[0]), float(xy_max[1] - xy_min[1]), 1e-6
    )
    # Aim for roughly one triangle per cell on average.
    cell_size = max(extent / max(1.0, math.sqrt(len(xy_all))), 1e-6)

    grid = {}

    def cells_for_bbox(idx3):
        pts = [xy_all[k] for k in idx3]
        bx0 = min(p[0] for p in pts)
        bx1 = max(p[0] for p in pts)
        by0 = min(p[1] for p in pts)
        by1 = max(p[1] for p in pts)
        cx0, cx1 = int(bx0 // cell_size), int(bx1 // cell_size)
        cy0, cy1 = int(by0 // cell_size), int(by1 // cell_size)
        return [
            (cx, cy)
            for cx in range(cx0, cx1 + 1)
            for cy in range(cy0, cy1 + 1)
        ]

    def register_triangle(idx3):
        for cell in cells_for_bbox(idx3):
            grid.setdefault(cell, []).append(idx3)

    XY = np.array(xy_all, dtype=float)

    def overlaps_any_nearby(idx3):
        """Returns a registered triangle that idx3 overlaps (an edge
        crossing, or a vertex strictly inside the other), else None.
        Tested against all nearby triangles at once with numpy."""
        others = set()
        own_pair = pair_of.get(idx3, -1)
        for cell in cells_for_bbox(idx3):
            for other in grid.get(cell, ()):
                # one station pair's own triangulation is planar, so two of
                # its triangles can never overlap
                if pair_of.get(other) != own_pair:
                    others.add(other)
        if not others:
            return None
        others = list(others)
        OT = np.array(others, dtype=np.int64)            # (m, 3)
        T = np.array(idx3, dtype=np.int64)              # (3,)
        PO = XY[OT]                                      # (m, 3, 2)
        PT = XY[T]                                      # (3, 2)
        bx0 = PT[:, 0].min()
        bx1 = PT[:, 0].max()
        by0 = PT[:, 1].min()
        by1 = PT[:, 1].max()
        near = ~((PO[:, :, 0].min(1) > bx1) | (PO[:, :, 0].max(1) < bx0)
                 | (PO[:, :, 1].min(1) > by1) | (PO[:, :, 1].max(1) < by0))
        same = (OT[:, :, None] == T[None, None, :])      # (m, 3, 3)
        identical = same.any(2).all(1)
        cand = near & ~identical
        if not cand.any():
            return None
        OT, PO, same = OT[cand], PO[cand], same[cand]
        hit = np.zeros(len(OT), dtype=bool)

        def orient(a, b, c):
            return ((b[..., 0] - a[..., 0]) * (c[..., 1] - a[..., 1])
                    - (b[..., 1] - a[..., 1]) * (c[..., 0] - a[..., 0]))

        for ia, ja in ((0, 1), (1, 2), (2, 0)):
            p1, p2 = PT[ia], PT[ja]
            for ib, jb in ((0, 1), (1, 2), (2, 0)):
                p3, p4 = PO[:, ib], PO[:, jb]
                share = (same[:, ib, ia] | same[:, ib, ja]
                         | same[:, jb, ia] | same[:, jb, ja])
                d1, d2 = orient(p3, p4, p1), orient(p3, p4, p2)
                d3, d4 = orient(p1, p2, p3), orient(p1, p2, p4)
                cr = (((d1 > 0) != (d2 > 0)) & (d1 != 0) & (d2 != 0)
                      & ((d3 > 0) != (d4 > 0)) & (d3 != 0) & (d4 != 0))
                hit |= cr & ~share
        # a vertex of T strictly inside OT
        for k in range(3):
            p = np.broadcast_to(PT[k], (len(OT), 2))
            e1 = orient(PO[:, 0], PO[:, 1], p)
            e2 = orient(PO[:, 1], PO[:, 2], p)
            e3 = orient(PO[:, 2], PO[:, 0], p)
            inside = ((e1 > 0) & (e2 > 0) & (e3 > 0)) | (
                (e1 < 0) & (e2 < 0) & (e3 < 0))
            hit |= inside & ~same[:, :, k].any(1)
        # a vertex of OT strictly inside T
        for k in range(3):
            p = PO[:, k]
            e1 = orient(np.broadcast_to(PT[0], p.shape),
                        np.broadcast_to(PT[1], p.shape), p)
            e2 = orient(np.broadcast_to(PT[1], p.shape),
                        np.broadcast_to(PT[2], p.shape), p)
            e3 = orient(np.broadcast_to(PT[2], p.shape),
                        np.broadcast_to(PT[0], p.shape), p)
            inside = ((e1 > 0) & (e2 > 0) & (e3 > 0)) | (
                (e1 < 0) & (e2 < 0) & (e3 < 0))
            hit |= inside & ~same[:, k, :].any(1)
        if hit.any():
            return tuple(int(v) for v in OT[np.argmax(hit)])
        return None

    n_skipped_edge = 0
    n_skipped_overlap = 0
    pair_of = {}  # candidate -> station pair it was triangulated in
    n_empty_pairs = 0

    # Collect every candidate triangle first (still one local Delaunay call
    # per station pair, still filtered for max_edge_length and degenerate
    # same-station slivers), WITHOUT deciding yet whether to keep it - that
    # decision needs to happen in PRIORITY order, not station order.
    first_order_candidates = []
    daylight_candidates = []
    for si in range(len(sections) - 1):
        idx0 = per_station_indices[si]
        idx1 = per_station_indices[si + 1]
        if not idx0 or not idx1:
            n_empty_pairs += 1
            continue  # one side has no resolved points at all - a genuine gap
        local_indices = idx0 + idx1
        if len(local_indices) < 3:
            continue
        local_xy = np.array([xy_all[i] for i in local_indices])
        try:
            result = tr.triangulate({"vertices": local_xy})
        except (RuntimeError, ValueError):
            continue  # degenerate pair (e.g. all points collinear)
        tris_local = result.get("triangles")
        if tris_local is None or len(tris_local) == 0:
            continue

        idx0_set = set(
            range(len(idx0))
        )  # local positions 0..len(idx0)-1 belong to station si
        for t in tris_local:
            global_t = tuple(local_indices[k] for k in t)
            from_si = sum(1 for k in t if k in idx0_set)
            if from_si == 0 or from_si == 3:
                # All three vertices from the same station - a degenerate
                # sliver along that cross-section's own shape, not a real
                # bridge between the two stations. Skip it.
                continue
            if max_edge_length is not None and _bridging_gap(
                    [all_pts[k] for k in global_t],
                    [k in idx0_set for k in t]) > max_edge_length:
                n_skipped_edge += 1
                continue
            pair_of[global_t] = si
            if all(is_first_order[k] for k in global_t):
                first_order_candidates.append(global_t)
            else:
                daylight_candidates.append(global_t)

    # Every candidate is kept and the overlapping ones are re-triangulated
    # together into one mesh (see _conform_mesh), instead of
    # dropping whichever overlapping triangle came second. Dropping left
    # holes in the grading at tight curves and kinks where neighbouring
    # cross-sections cross each other. Priority order is unchanged: fixed
    # template rows first, then daylight/slope - the higher-priority
    # surface sets the elevation wherever two overlap in plan.
    candidates = first_order_candidates + daylight_candidates
    if not candidates:
        raise ValueError(
            "No triangles could be built - check that consecutive "
            "stations share resolved points and that max_edge_length "
            "isn't excluding everything."
        )
    # Greedy priority pass (fixed template rows first, then daylight/
    # slope): a triangle that overlaps nothing accepted so far is accepted.
    # Then _conform_mesh fills every hole the rejected triangles (and the
    # string-line repair) would otherwise leave, so the grading is fully
    # covered at tight curves and kinks where cross-sections cross.
    accepted, rejected = [], []
    for global_t in candidates:
        if overlaps_any_nearby(global_t) is None:
            register_triangle(global_t)
            accepted.append(global_t)
        else:
            rejected.append(global_t)
    n_skipped_overlap = len(rejected)

    warnings = []
    n_new_vertices = 0
    orig_pts, orig_cands = _pair_candidates(
        original_sections, use_subgrade, max_edge_length, tr, np)
    try:
        xy, z, simplices, n_new_vertices = _conform_mesh(
            all_pts, accepted, rejected, orig_pts, orig_cands,
            _corridor_outline(sections, use_subgrade), tr, np)
    except ValueError as e:
        # Safety net: never fail the whole TIN over the hole filling -
        # fall back to the accepted (non-overlapping) triangles only.
        xy = np.array([(p[0], p[1]) for p in all_pts])
        z = np.array([p[2] for p in all_pts])
        simplices = np.array(accepted, dtype=np.int64)
        warnings.append(
            f"Could not fill the overlapping area ({e}); {len(rejected)} "
            f"overlapping triangle(s) were dropped instead, which can leave "
            f"gaps at tight curves.")
        n_skipped_overlap = 0
    if n_clipped:
        warnings.append(
            f"{n_clipped} pair(s) of neighbouring cross-sections had batters"
            " crossing each other (the inside of a curve tighter than the"
            " batter reach) - both were stopped where they cross, so the"
            " inside batters meet at one point instead of overlapping.")
    if n_trimmed_spans:
        warnings.append(
            f"{n_trimmed_spans} daylight/subgrade string(s) were trimmed where"
            " they folded over their own earlier self on a tight curve - only"
            " the folding portion was removed, the cross-sections either side"
            " of it stay fully bridged to their true neighbours."
        )
    if n_cross_conflicts:
        warnings.append(
            f"{n_cross_conflicts} pair(s) of different template rows crossed"
            " each other on a tight curve (e.g. a daylight boundary reaching"
            " across to the centreline or the far side) - resolved by"
            " priority (centreline highest, daylight lowest; equal-priority"
            " rows split the overlap evenly), removing only the"
            " lower-priority side's points in the contested area."
        )
    if n_empty_pairs:
        warnings.append(
            f"{n_empty_pairs} station-to-station gap(s) where one side had no "
            "resolved cross-section points at all - see the cross-section "
            "generation warnings for why."
        )
    if n_skipped_overlap:
        warnings.append(
            f"{n_skipped_overlap} triangle(s) overlapped another part of the"
            " mesh (a tight curve or kink where neighbouring cross-sections"
            " cross, or grading next to a trimmed string line). The area was"
            f" re-triangulated ({n_new_vertices} point(s) added) so the"
            " grading stays fully covered up to the repaired string lines;"
            " where two surfaces overlap in plan the fixed template rows set"
            " the elevation, then daylight/slope."
        )
    if n_skipped_edge:
        warnings.append(
            f"{n_skipped_edge} candidate triangle(s) joined neighbouring "
            f"cross-sections more than {max_edge_length:g} m apart (Max "
            "triangle edge) and were left out; where another triangle "
            "covers the same area (e.g. batters converging on the inside "
            "of a curve) nothing is lost."
        )
    return xy, z, simplices, warnings


def _bridging_gap(P, side):
    """How far apart the two stations are at triangle P: the SHORTER of
    its two edges that join the stations (side[i] says which station
    corner i is on). Edges along one cross-section, and the long diagonal
    of a thin strip between two long daylight batters, are legitimately
    long - judging by the longest edge dropped whole batters from the TIN."""
    gaps = [math.hypot(P[i][0] - P[j][0], P[i][1] - P[j][1])
            for i, j in ((0, 1), (1, 2), (2, 0)) if side[i] != side[j]]
    return min(gaps) if gaps else 0.0


def _pair_candidates(sections, use_subgrade, max_edge_length, tr, np):
    """Candidate triangles for every adjacent station pair (local Delaunay,
    same rules as triangulate_sections), in priority order: fixed template
    rows first, then daylight/slope. Returns (all_pts, candidates)."""
    all_pts, first_order, per_station = [], [], []
    for sec in sections:
        idx = []
        for p in (sec.subgrade_points if use_subgrade else sec.points):
            if p.row_index is None:
                continue
            idx.append(len(all_pts))
            all_pts.append((p.x, p.y, p.z))
            first_order.append(p.kind == "point")
        per_station.append(idx)
    fo, dl = [], []
    for si in range(len(sections) - 1):
        i0, i1 = per_station[si], per_station[si + 1]
        if not i0 or not i1 or len(i0) + len(i1) < 3:
            continue
        loc = i0 + i1
        try:
            res = tr.triangulate(
                {"vertices": np.array([all_pts[k][:2] for k in loc])}
            )
        except (RuntimeError, ValueError):
            continue  # degenerate pair (e.g. all points collinear)
        for t in res.get("triangles", []):
            g = tuple(loc[k] for k in t)
            n0 = sum(1 for k in t if k < len(i0))
            if n0 == 0 or n0 == 3:
                continue
            if max_edge_length is not None and _bridging_gap(
                    [all_pts[k] for k in g],
                    [k < len(i0) for k in t]) > max_edge_length:
                continue
            (fo if all(first_order[k] for k in g) else dl).append(g)
    return all_pts, fo + dl


def _corridor_outline(sections, use_subgrade):
    """Outer boundary ring of the repaired corridor: the outermost LEFT
    string line (lowest template row) along every station that has it, then
    the outermost RIGHT string line back again. A station where that row was
    trimmed away is simply skipped, so the ring follows the repaired string
    line across the trim instead of stepping in to the next row."""
    pts_by_sec = [
        [
            p
            for p in (sec.subgrade_points if use_subgrade else sec.points)
            if p.row_index is not None
        ]
        for sec in sections
    ]
    rows = [p.row_index for pts in pts_by_sec for p in pts]
    if not rows:
        return []
    lo_row, hi_row = min(rows), max(rows)
    left = [
        (p.x, p.y) for pts in pts_by_sec for p in pts if p.row_index == lo_row
    ]
    right = [
        (p.x, p.y) for pts in pts_by_sec for p in pts if p.row_index == hi_row
    ]
    return left + right[::-1]


def _point_in_ring(x, y, ring):
    """Nonzero-winding point-in-polygon test. On a very tight corner the
    repaired outline can loop over itself; a point enclosed twice by that
    loop is still inside the corridor (an even-odd test would call it
    outside). `ring` may be a list of (x, y) or a prepared (n, 2) array."""
    import numpy as np
    R = ring if isinstance(ring, np.ndarray) else np.asarray(ring, float)
    x0, y0 = R[:, 0], R[:, 1]
    x1, y1 = np.roll(x0, -1), np.roll(y0, -1)
    side = (x1 - x0) * (y - y0) - (x - x0) * (y1 - y0)
    up = (y0 <= y) & (y1 > y) & (side > 0)
    down = (y0 > y) & (y1 <= y) & (side < 0)
    return int(up.sum()) - int(down.sum()) != 0


def _split_pass(V, seg_list, tol, cell, add_vertex, ox, oy, np):
    """One pass: finds every T-junction and crossing between segments
    and returns {segment index: [(t, vertex id), ...]}. Candidate pairs
    come from a grid and are tested with numpy in bulk; only the few
    real hits are handled one by one."""
    nseg = len(seg_list)
    if nseg < 2:
        return {}
    P = np.array(V, dtype=float)
    S = np.array(seg_list, dtype=np.int64)
    A, B = P[S[:, 0]], P[S[:, 1]]
    lo = np.minimum(A, B)
    hi = np.maximum(A, B)
    c0 = np.floor(lo / cell).astype(np.int64)
    c1 = np.floor(hi / cell).astype(np.int64)
    cells_list, segs_list = [], []
    for si in range(nseg):
        xs = np.arange(c0[si, 0], c1[si, 0] + 1)
        ys = np.arange(c0[si, 1], c1[si, 1] + 1)
        gx, gy = np.meshgrid(xs, ys)
        k = gx.ravel() * 1000003 + gy.ravel()
        cells_list.append(k)
        segs_list.append(np.full(k.size, si, dtype=np.int64))
    ck = np.concatenate(cells_list)
    cs = np.concatenate(segs_list)
    order = np.argsort(ck, kind="stable")
    ck, cs = ck[order], cs[order]
    bounds = np.flatnonzero(np.diff(ck)) + 1
    starts = np.concatenate(([0], bounds))
    ends = np.concatenate((bounds, [ck.size]))
    pi_parts, pj_parts = [], []
    for a0, a1 in zip(starts, ends):
        g = a1 - a0
        if g < 2:
            continue
        iu, ju = np.triu_indices(g, 1)
        pi_parts.append(cs[a0 + iu])
        pj_parts.append(cs[a0 + ju])
    if not pi_parts:
        return {}
    pi = np.concatenate(pi_parts)
    pj = np.concatenate(pj_parts)
    lo_ij = np.minimum(pi, pj)
    hi_ij = np.maximum(pi, pj)
    key = np.unique(lo_ij * nseg + hi_ij)
    pi, pj = key // nseg, key % nseg
    # bounding boxes must touch (with tolerance)
    keep = ((lo[pi, 0] <= hi[pj, 0] + tol) & (lo[pj, 0] <= hi[pi, 0] + tol)
            & (lo[pi, 1] <= hi[pj, 1] + tol)
            & (lo[pj, 1] <= hi[pi, 1] + tol))
    pi, pj = pi[keep], pj[keep]
    if pi.size == 0:
        return {}
    a, b = S[pi, 0], S[pi, 1]
    c, d = S[pj, 0], S[pj, 1]

    splits = {}

    def on_seg(vid, u, w, seg_idx):
        """Vectorised endpoint-on-segment test; records hits."""
        pv, pu, pw = P[vid], P[u], P[w]
        e = pw - pu
        L2 = (e * e).sum(axis=1)
        ok = (vid != u) & (vid != w) & (L2 > tol * tol)
        with np.errstate(divide="ignore", invalid="ignore"):
            t = ((pv - pu) * e).sum(axis=1) / np.where(L2 > 0, L2, 1.0)
        proj = pu + t[:, None] * e
        dist = np.hypot(proj[:, 0] - pv[:, 0], proj[:, 1] - pv[:, 1])
        hit = ok & (t > 0.0) & (t < 1.0) & (dist <= tol)
        for k in np.flatnonzero(hit):
            splits.setdefault(int(seg_idx[k]), []).append(
                (float(t[k]), int(vid[k])))

    on_seg(c, a, b, pi)
    on_seg(d, a, b, pi)
    on_seg(a, c, d, pj)
    on_seg(b, c, d, pj)

    shared = (a == c) | (a == d) | (b == c) | (b == d)
    p, p2, q, q2 = P[a], P[b], P[c], P[d]
    r = p2 - p
    sv = q2 - q
    rxs = r[:, 0] * sv[:, 1] - r[:, 1] * sv[:, 0]
    rr = (r * r).sum(axis=1)
    ss = (sv * sv).sum(axis=1)
    qp = q - p
    nonpar = np.abs(rxs) >= 1e-12 * np.sqrt(rr * ss)
    valid = (~shared) & nonpar & (rr > tol * tol) & (ss > tol * tol)
    with np.errstate(divide="ignore", invalid="ignore"):
        den = np.where(valid, rxs, 1.0)
        t = (qp[:, 0] * sv[:, 1] - qp[:, 1] * sv[:, 0]) / den
        u2 = (qp[:, 0] * r[:, 1] - qp[:, 1] * r[:, 0]) / den
    cross_hit = valid & (t > 0.0) & (t < 1.0) & (u2 > 0.0) & (u2 < 1.0)
    for k in np.flatnonzero(cross_hit):
        ix = p[k, 0] + t[k] * r[k, 0]
        iy = p[k, 1] + t[k] * r[k, 1]
        vid = add_vertex(ix + ox, iy + oy)
        # the crossing may snap onto an existing endpoint: then only
        # the OTHER segment needs splitting there
        if vid not in (int(a[k]), int(b[k])):
            splits.setdefault(int(pi[k]), []).append((float(t[k]), vid))
        if vid not in (int(c[k]), int(d[k])):
            splits.setdefault(int(pj[k]), []).append((float(u2[k]), vid))
    return splits


def _split_until_planar(V, seg_list, tol, cell, add_vertex, ox, oy, np):
    """Repeats _split_pass until no segment crosses or touches another
    mid-way (each split can create a new touch with a third segment)."""
    for _ in range(12):
        splits = _split_pass(V, seg_list, tol, cell, add_vertex, ox, oy, np)
        if not splits:
            return seg_list
        new = set()
        for si, (u, w) in enumerate(seg_list):
            chain = [u] + [v for t, v in sorted(splits.get(si, []))] + [w]
            for s0, s1 in zip(chain, chain[1:]):
                if s0 != s1:
                    new.add((min(s0, s1), max(s0, s1)))
        seg_list = sorted(new)
    raise ValueError("Edge planarisation did not converge.")


def _add_fill_constraints(V, seg_list, pieces, find_vertex, tol, cell):
    """Greedily adds `pieces` ((x, y), (x, y)) as constraints wherever both
    ends are mesh vertices and the piece neither crosses nor runs through
    anything already constrained."""
    segs = set(seg_list)
    sgrid = {}

    def cells(u, w):
        (x0, y0), (x1, y1) = V[u], V[w]
        for i in range(int(min(x0, x1) // cell), int(max(x0, x1) // cell) + 1):
            for j in range(int(min(y0, y1) // cell),
                           int(max(y0, y1) // cell) + 1):
                yield (i, j)

    vgrid = {}
    for vi, (x, y) in enumerate(V):
        vgrid.setdefault((int(x // cell), int(y // cell)), []).append(vi)
    for seg in segs:
        for c in cells(*seg):
            sgrid.setdefault(c, []).append(seg)

    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    def blocked(u, w):
        pu, pw = V[u], V[w]
        L = math.hypot(pw[0] - pu[0], pw[1] - pu[1])
        if L <= tol:
            return True
        seen = set()
        for c in cells(u, w):
            for a, b in sgrid.get(c, ()):
                if (a, b) in seen or {a, b} & {u, w}:
                    continue
                seen.add((a, b))
                pa, pb = V[a], V[b]
                d1, d2 = orient(pa, pb, pu), orient(pa, pb, pw)
                d3, d4 = orient(pu, pw, pa), orient(pu, pw, pb)
                if ((d1 > 0) != (d2 > 0) and (d3 > 0) != (d4 > 0)):
                    return True
                # nearly touching / collinear overlap
                if min(abs(d3), abs(d4)) / L <= tol:
                    t = ((pa[0] - pu[0]) * (pw[0] - pu[0])
                         + (pa[1] - pu[1]) * (pw[1] - pu[1])) / (L * L)
                    t2 = ((pb[0] - pu[0]) * (pw[0] - pu[0])
                          + (pb[1] - pu[1]) * (pw[1] - pu[1])) / (L * L)
                    if (0 < t < 1 and abs(d3) / L <= tol) or (
                            0 < t2 < 1 and abs(d4) / L <= tol):
                        return True
            for k in vgrid.get(c, ()):
                if k in (u, w):
                    continue
                pk = V[k]
                t = ((pk[0] - pu[0]) * (pw[0] - pu[0])
                     + (pk[1] - pu[1]) * (pw[1] - pu[1])) / (L * L)
                if 0 < t < 1 and abs(orient(pu, pw, pk)) / L <= tol:
                    return True
        return False

    skipped = []
    for p, q in pieces:
        u, w = find_vertex(*p), find_vertex(*q)
        if u is None or w is None or u == w:
            continue
        seg = (min(u, w), max(u, w))
        if seg in segs:
            continue
        if blocked(u, w):
            skipped.append(seg)
            continue
        segs.add(seg)
        for c in cells(*seg):
            sgrid.setdefault(c, []).append(seg)
    return sorted(segs), skipped


def _split_at_free_vertices(V, seg_list, tol, cell):
    """Splits any constraint edge that has a vertex lying on it (within
    tol) which is not one of its ends - e.g. where a clipped fill edge
    meets an accepted edge - so the triangulation stays conforming."""
    sgrid = {}
    for si, (u, w) in enumerate(seg_list):
        (x0, y0), (x1, y1) = V[u], V[w]
        for i in range(int(min(x0, x1) // cell),
                       int(max(x0, x1) // cell) + 1):
            for j in range(int(min(y0, y1) // cell),
                           int(max(y0, y1) // cell) + 1):
                sgrid.setdefault((i, j), []).append(si)
    splits = {}
    for k, (px, py) in enumerate(V):
        for si in sgrid.get((int(px // cell), int(py // cell)), ()):
            u, w = seg_list[si]
            if k in (u, w):
                continue
            (ux, uy), (wx, wy) = V[u], V[w]
            ex, ey = wx - ux, wy - uy
            L2 = ex * ex + ey * ey
            if L2 <= tol * tol:
                continue
            t = ((px - ux) * ex + (py - uy) * ey) / L2
            if 0.0 < t < 1.0 and math.hypot(
                    ux + t * ex - px, uy + t * ey - py) <= tol:
                splits.setdefault(si, set()).add((t, k))
    if not splits:
        return seg_list
    out = set()
    for si, (u, w) in enumerate(seg_list):
        chain = [u] + [k for _, k in sorted(splits.get(si, ()))] + [w]
        for a, b in zip(chain, chain[1:]):
            if a != b:
                out.add((min(a, b), max(a, b)))
    return sorted(out)


def _conform_mesh(all_pts, accepted, rejected, orig_pts, orig_cands,
                  outline, tr, np):
    """Builds the final gap-free, overlap-free TIN.

    accepted: triangles (indices into all_pts) that overlap nothing, in
        priority order - kept exactly; their edges become constraints.
    rejected: triangles that overlapped an accepted one (tight curve or a
        kink where neighbouring cross-sections cross).
    orig_pts/orig_cands: triangles from the sections BEFORE the string-line
        repair, which still cover grading next to a trimmed string.
    outline: the repaired corridor outline (outermost string lines).

    Points of rejected/original triangles are added only where they fall
    outside the accepted mesh (i.e. in a hole), the outline is added as a
    constraint where it doesn't cut an accepted triangle, and one
    constrained triangulation fills the rest. A face is kept if it lies in
    an accepted triangle, or inside the outline AND on some candidate
    triangle (so genuine gaps - e.g. a failed daylight search - stay gaps).
    Each vertex takes its elevation from the first triangle that contains
    it in the order accepted -> rejected -> original, so where surfaces
    overlap in plan the higher-priority one wins and the TIN stays single-
    valued. Cost stays close to linear in the number of points, unlike
    splitting every crossing edge pair, which grows with the square of the
    number of crossing triangles on a dense fan.

    Returns (xy, z, simplices, n_added_points)."""
    if not accepted:
        raise ValueError("No triangles could be built.")
    used = sorted({k for t in accepted for k in t})
    xs = [all_pts[k][0] for k in used]
    ys = [all_pts[k][1] for k in used]
    ox, oy = min(xs), min(ys)
    span = max(max(xs) - ox, max(ys) - oy, 1.0)
    # points closer than 1 mm are the same point (survey precision);
    # tighter than that only produces hairline slivers
    tol = max(1e-6 * span, 1e-3)

    V = []
    vkey = {}

    def add_vertex(x, y):
        key = (round((x - ox) / tol), round((y - oy) / tol))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                hit = vkey.get((key[0] + dx, key[1] + dy))
                if hit is not None:
                    hx, hy = V[hit]
                    if math.hypot(hx - (x - ox), hy - (y - oy)) <= tol:
                        return hit
        vkey[key] = len(V)
        V.append((x - ox, y - oy))
        return len(V) - 1

    def find_vertex(x, y):
        key = (round((x - ox) / tol), round((y - oy) / tol))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                hit = vkey.get((key[0] + dx, key[1] + dy))
                if hit is not None and math.hypot(
                        V[hit][0] - (x - ox), V[hit][1] - (y - oy)) <= tol:
                    return hit
        return None

    acc_v = []
    for t in accepted:
        tv = tuple(add_vertex(all_pts[k][0], all_pts[k][1]) for k in t)
        if len(set(tv)) == 3:
            acc_v.append(tv)
    n_acc_vertices = len(V)

    # --- triangle containers in priority order (local coords + z) ---
    tri_groups = [
        [[(all_pts[k][0] - ox, all_pts[k][1] - oy, all_pts[k][2]) for k in t]
         for t in accepted],
        [[(all_pts[k][0] - ox, all_pts[k][1] - oy, all_pts[k][2]) for k in t]
         for t in rejected],
        [[(orig_pts[k][0] - ox, orig_pts[k][1] - oy, orig_pts[k][2])
          for k in t] for t in orig_cands],
    ]
    # grid cell ~ a typical triangle's bounding box, so a long, thin
    # cross-section triangle lands in a handful of cells (not thousands)
    sizes = sorted(
        max(max(p[0] for p in P) - min(p[0] for p in P),
            max(p[1] for p in P) - min(p[1] for p in P))
        for P in tri_groups[0])
    cell = max(sizes[len(sizes) // 2] if sizes else 1.0, tol * 10)
    flat = []          # (priority rank, triangle)
    cgrid = {}
    for rank, group in enumerate(tri_groups):
        for P in group:
            idx = len(flat)
            flat.append((rank, P))
            tx = [p[0] for p in P]
            ty = [p[1] for p in P]
            for i in range(int(min(tx) // cell), int(max(tx) // cell) + 1):
                for j in range(int(min(ty) // cell),
                               int(max(ty) // cell) + 1):
                    cgrid.setdefault((i, j), []).append(idx)

    def bary(P, x, y):
        (x0, y0, _), (x1, y1, _), (x2, y2, _) = P
        den = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(den) < 1e-14:
            return None
        w0 = ((y1 - y2) * (x - x2) + (x2 - x1) * (y - y2)) / den
        w1 = ((y2 - y0) * (x - x2) + (x0 - x2) * (y - y2)) / den
        return w0, w1, 1.0 - w0 - w1

    def first_container(x, y, eps, max_rank=2):
        best = None
        for idx in cgrid.get((int(x // cell), int(y // cell)), ()):
            rank, P = flat[idx]
            if rank > max_rank:
                continue
            if best is not None and idx >= best[0]:
                continue
            w = bary(P, x, y)
            if w is not None and min(w) >= -eps:
                best = (idx, w)
        return best

    # --- extra points: only where they fill a hole in the accepted mesh ---
    extra = [(all_pts[k][0], all_pts[k][1]) for t in rejected for k in t]
    extra += [(p[0], p[1]) for p in orig_pts]
    n_added = 0
    for x, y in extra:
        if find_vertex(x, y) is not None:
            continue
        # strictly inside an accepted triangle -> already covered
        if first_container(x - ox, y - oy, -1e-9, max_rank=0) is not None:
            continue
        add_vertex(x, y)
        n_added += 1
    ring_ids = [add_vertex(x, y) for x, y in outline]

    # --- constraints: accepted edges + outline edges that cut nothing ---
    segs = set()
    for a, b, c in acc_v:
        for u, w in ((a, b), (b, c), (c, a)):
            segs.add((min(u, w), max(u, w)))
    acc_segs = sorted(segs)
    ring_segs = set()
    for u, w in zip(ring_ids, ring_ids[1:] + ring_ids[:1]):
        if u != w:
            ring_segs.add((min(u, w), max(u, w)))
    ring_segs -= segs
    # Candidate fill edges: edges of rejected triangles, and of original
    # (pre-repair) triangles that reach a point outside the accepted mesh.
    fill_edges = set()

    def ekey(p, q):
        return (p, q) if p <= q else (q, p)

    for t in rejected:
        P = [(all_pts[k][0], all_pts[k][1]) for k in t]
        fill_edges |= {ekey(P[0], P[1]), ekey(P[1], P[2]), ekey(P[2], P[0])}
    for t in orig_cands:
        P = [(orig_pts[k][0], orig_pts[k][1]) for k in t]
        ids = [find_vertex(x, y) for x, y in P]
        if any(i is None or i >= n_acc_vertices for i in ids):
            fill_edges |= {ekey(P[0], P[1]), ekey(P[1], P[2]),
                           ekey(P[2], P[0])}
    # Clip each fill edge where it crosses accepted edges and keep only the
    # pieces that run through a hole (midpoint not inside an accepted
    # triangle). Pieces get their own end vertices; those sitting on an
    # accepted edge split it below, so the mesh stays conforming.
    A = np.array([[V[u][0], V[u][1], V[w][0], V[w][1]]
                  for u, w in acc_segs]) if acc_segs else np.zeros((0, 4))
    agrid = {}
    for i in range(len(A)):
        x0, y0, x1, y1 = A[i]
        for gi in range(int(min(x0, x1) // cell),
                        int(max(x0, x1) // cell) + 1):
            for gj in range(int(min(y0, y1) // cell),
                            int(max(y0, y1) // cell) + 1):
                agrid.setdefault((gi, gj), []).append(i)
    hole_pieces = []
    for (p, q) in sorted(fill_edges):
        px, py, qx, qy = p[0] - ox, p[1] - oy, q[0] - ox, q[1] - oy
        idx = set()
        for gi in range(int(min(px, qx) // cell),
                        int(max(px, qx) // cell) + 1):
            for gj in range(int(min(py, qy) // cell),
                            int(max(py, qy) // cell) + 1):
                idx.update(agrid.get((gi, gj), ()))
        ts = [0.0, 1.0]
        if idx:
            S = A[sorted(idx)]
            rx, ry = qx - px, qy - py
            sx, sy = S[:, 2] - S[:, 0], S[:, 3] - S[:, 1]
            den = rx * sy - ry * sx
            ok = np.abs(den) > 1e-12
            den = np.where(ok, den, 1.0)
            ax_, ay_ = S[:, 0] - px, S[:, 1] - py
            t = (ax_ * sy - ay_ * sx) / den
            u = (ax_ * ry - ay_ * rx) / den
            hit = ok & (t > 1e-9) & (t < 1 - 1e-9) & (u >= -1e-9) & (
                u <= 1 + 1e-9)
            ts += [float(v) for v in t[hit]]
        ts = sorted(set(ts))
        for t0, t1 in zip(ts, ts[1:]):
            if (t1 - t0) * math.hypot(qx - px, qy - py) <= 10 * tol:
                continue
            tm = 0.5 * (t0 + t1)
            mx, my = px + tm * (qx - px), py + tm * (qy - py)
            if first_container(mx, my, -1e-9, max_rank=0) is not None:
                continue  # this piece lies inside the accepted mesh
            hole_pieces.append(
                ((px + t0 * (qx - px) + ox, py + t0 * (qy - py) + oy),
                 (px + t1 * (qx - px) + ox, py + t1 * (qy - py) + oy)))
    for a_, b_ in hole_pieces:
        add_vertex(*a_)
        add_vertex(*b_)
    keep_ring = []
    if ring_segs:
        # An outline edge that properly crosses an accepted edge would cut
        # an accepted triangle, so it is left out (the classification below
        # still uses the outline). The probe below records crossings as
        # vertex -1 without adding anything.
        test = sorted(ring_segs)
        splits = _split_pass(V, acc_segs + test, tol, cell,
                             lambda x, y: -1, ox, oy, np)
        n_acc = len(acc_segs)
        keep_ring = [
            seg for i, seg in enumerate(test)
            if not any(v == -1 for _, v in splits.get(n_acc + i, []))
        ]
    seg_list = _split_until_planar(V, acc_segs + keep_ring, tol, cell,
                                   add_vertex, ox, oy, np)

    # Edges of the rejected / original triangles that reach into a hole
    # become constraints too, greedily in priority order, skipping any that
    # would cross (or pass through a vertex of) a constraint already
    # chosen. Hole faces then follow the real grading edges instead of
    # straddling into areas with no grading (e.g. the open middle of a
    # hairpin); no crossing pair is ever split, so the cost stays linear.
    seg_list = _split_at_free_vertices(V, seg_list, tol, cell)
    seg_list, skipped = _add_fill_constraints(
        V, seg_list, hole_pieces, find_vertex, tol, cell)
    # Pieces skipped above cross another constraint - typically where the
    # original daylight folded over itself. Splitting those few at their
    # crossings lets the faces there follow the grading edge exactly. The
    # cap keeps a very dense fan (tiny station spacing) from blowing up;
    # beyond it the unsplit result is still valid, just coarser there.
    if skipped and len(skipped) <= 120:
        try:
            seg_list = _split_until_planar(V, seg_list + skipped, tol, cell,
                                           add_vertex, ox, oy, np)
        except ValueError:
            pass  # keep the greedy (unsplit) constraint set
    seg_list = _split_at_free_vertices(V, seg_list, tol, cell)

    verts = np.array(V, dtype=float)
    try:
        # 'c' keeps the whole convex hull: without it the library removes
        # every triangle reachable from outside without crossing a
        # constraint, which would eat the very holes being filled here.
        # Faces are filtered below instead.
        result = tr.triangulate(
            {"vertices": verts,
             "segments": np.array(seg_list, dtype=np.int32)}, "pcQ")
    except RuntimeError as e:
        raise ValueError(f"Constrained triangulation failed: {e}") from e
    out_t = result.get("triangles")
    if out_t is None or len(out_t) == 0:
        raise ValueError("Constrained triangulation produced no triangles.")
    if len(result["vertices"]) != len(verts):
        raise ValueError("Triangulation added unexpected points.")

    zv = np.zeros(len(verts))
    has_z = np.zeros(len(verts), dtype=bool)
    for vi in range(len(verts)):
        hit = first_container(verts[vi][0], verts[vi][1], 1e-7)
        if hit is None:
            continue
        P = flat[hit[0]][1]
        w = hit[1]
        zv[vi] = w[0] * P[0][2] + w[1] * P[1][2] + w[2] * P[2][2]
        has_z[vi] = True

    ring_arr = np.asarray(outline, dtype=float)
    keep = []
    for t in out_t:
        a, b, c = int(t[0]), int(t[1]), int(t[2])
        if not (has_z[a] and has_z[b] and has_z[c]):
            continue
        gx = (verts[a][0] + verts[b][0] + verts[c][0]) / 3.0
        gy = (verts[a][1] + verts[b][1] + verts[c][1]) / 3.0
        area2 = abs((verts[b][0] - verts[a][0]) * (verts[c][1] - verts[a][1])
                    - (verts[b][1] - verts[a][1])
                    * (verts[c][0] - verts[a][0]))
        if area2 <= 1e-12 * max(1.0, span * span):
            continue  # flat face along a straight (collinear) outer edge
        hit = first_container(gx, gy, 1e-9)
        if hit is None:
            continue  # not on any grading (outside, or a genuine gap)
        if flat[hit[0]][0] != 0 and not _point_in_ring(
                gx + ox, gy + oy, ring_arr):
            continue  # beyond the repaired string lines
        keep.append((a, b, c))
    if not keep:
        raise ValueError("No faces kept after triangulation.")
    xy_out = verts + np.array([ox, oy])
    return xy_out, zv, np.array(keep, dtype=np.int64), len(V) - n_acc_vertices


def _kept_triangle_edges(p0, p1, p2):
    return [
        math.hypot(p0[0] - p1[0], p0[1] - p1[1]),
        math.hypot(p1[0] - p2[0], p1[1] - p2[1]),
        math.hypot(p2[0] - p0[0], p2[1] - p0[1]),
    ]


def build_tin_layer(
    xy, z, simplices, crs, max_edge_length=None, layer_name="QCT Corridor TIN"
):
    """Returns a memory PolygonZ layer, one triangle face per feature.
    max_edge_length: if given, triangles with any edge longer than this
    are skipped - Delaunay triangulates the full convex hull, which
    includes long spurious triangles bridging across gaps between
    separate stations that shouldn't be part of the surface. Pass
    roughly station_frequency * 1.5 as a sane default."""
    layer = QgsVectorLayer(
        f"PolygonZ?crs={crs.authid()}", layer_name, "memory"
    )
    prov = layer.dataProvider()
    prov.addAttributes(
        [QgsField("tri_id", field_type("int")),
         QgsField("mean_z", field_type("double"))]
    )
    layer.updateFields()

    feats = []
    for i, tri in enumerate(simplices):
        p0, p1, p2 = xy[tri[0]], xy[tri[1]], xy[tri[2]]
        if (
            max_edge_length is not None
            and max(_kept_triangle_edges(p0, p1, p2)) > max_edge_length
        ):
            continue

        z0, z1, z2 = z[tri[0]], z[tri[1]], z[tri[2]]
        ring = QgsLineString(
            [
                QgsPoint(p0[0], p0[1], z0),
                QgsPoint(p1[0], p1[1], z1),
                QgsPoint(p2[0], p2[1], z2),
                QgsPoint(p0[0], p0[1], z0),
            ]
        )
        poly = QgsPolygon()
        poly.setExteriorRing(ring)
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry(poly))
        f.setAttributes([i, float((z0 + z1 + z2) / 3.0)])
        feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


def build_design_surface_raster(
    xy, z, simplices, pixel_size, output_path, crs, max_edge_length=None
):
    """Rasterizes the same triangulation used for the TIN layer into a
    GeoTIFF (DEFLATE + tiled, per QCT convention), using per-triangle
    barycentric interpolation so the raster and the TIN faces agree
    exactly. Cells outside every (kept) triangle are left nodata."""
    try:
        import numpy as np
    except ImportError as e:
        raise ImportError(
            "numpy is not installed in this QGIS Python environment."
        ) from e
    try:
        from osgeo import gdal, osr
    except ImportError as e:
        raise ImportError(
            "GDAL Python bindings are not available in this QGIS Python "
            "environment (unexpected - QGIS itself depends on GDAL)."
        ) from e

    minx, miny = xy[:, 0].min(), xy[:, 1].min()
    maxx, maxy = xy[:, 0].max(), xy[:, 1].max()
    width = max(2, int(math.ceil((maxx - minx) / pixel_size)))
    height = max(2, int(math.ceil((maxy - miny) / pixel_size)))
    if width * height > 30_000_000:
        raise ValueError(
            "Design surface extent is too large for this pixel "
            "size - increase the pixel size."
        )

    nodata = -9999.0
    zz = np.full((height, width), nodata, dtype=np.float32)

    for tri in simplices:
        p0, p1, p2 = xy[tri[0]], xy[tri[1]], xy[tri[2]]
        if (
            max_edge_length is not None
            and max(_kept_triangle_edges(p0, p1, p2)) > max_edge_length
        ):
            continue
        z0, z1, z2 = z[tri[0]], z[tri[1]], z[tri[2]]

        tminx, tmaxx = min(p0[0], p1[0], p2[0]), max(p0[0], p1[0], p2[0])
        tminy, tmaxy = min(p0[1], p1[1], p2[1]), max(p0[1], p1[1], p2[1])
        c0 = max(0, int((tminx - minx) / pixel_size) - 1)
        c1 = min(width, int(math.ceil((tmaxx - minx) / pixel_size)) + 1)
        r0 = max(0, int((maxy - tmaxy) / pixel_size) - 1)
        r1 = min(height, int(math.ceil((maxy - tminy) / pixel_size)) + 1)
        if c1 <= c0 or r1 <= r0:
            continue

        denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (
            p0[1] - p2[1]
        )
        if abs(denom) < 1e-9:
            continue

        cols = np.arange(c0, c1)
        rows = np.arange(r0, r1)
        gx = minx + (cols + 0.5) * pixel_size
        gy = maxy - (rows + 0.5) * pixel_size
        gxx, gyy = np.meshgrid(gx, gy)

        w0 = (
            (p1[1] - p2[1]) * (gxx - p2[0]) + (p2[0] - p1[0]) * (gyy - p2[1])
        ) / denom
        w1 = (
            (p2[1] - p0[1]) * (gxx - p2[0]) + (p0[0] - p2[0]) * (gyy - p2[1])
        ) / denom
        w2 = 1.0 - w0 - w1
        eps = -1e-6
        inside = (w0 >= eps) & (w1 >= eps) & (w2 >= eps)
        if not inside.any():
            continue
        tri_z = w0 * z0 + w1 * z1 + w2 * z2
        sub = zz[r0:r1, c0:c1]
        sub[inside] = tri_z[inside].astype(np.float32)
        zz[r0:r1, c0:c1] = sub

    driver = gdal.GetDriverByName("GTiff")
    ds = driver.Create(
        output_path,
        width,
        height,
        1,
        gdal.GDT_Float32,
        options=["COMPRESS=DEFLATE", "TILED=YES"],
    )
    ds.SetGeoTransform((minx, pixel_size, 0, maxy, 0, -pixel_size))
    srs = osr.SpatialReference()
    srs.ImportFromWkt(crs.toWkt())
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(nodata)
    band.WriteArray(zz)
    band.FlushCache()
    ds = None


# ---------------------------------------------------------------------------
# Cross-section template CSV import/export
# ---------------------------------------------------------------------------

_TEMPLATE_CSV_HEADER = [
    "H",
    "V",
    "Grade",
    "Slope_Type",
    "Thickness",
    "Description",
]


def _num_or_none(text):
    text = (text or "").strip()
    if text == "":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def export_template_csv(template_points, filepath):
    """template_points: list of (h, v, grade, sl, thickness, description)
    tuples, e.g. straight from the dialog's table widget. Any of h, v,
    grade being None (per the SL=0/1/2 schema - e.g. H/V ignored for
    SL=2, Grade ignored for SL=0) writes as an empty cell, distinct from
    an explicit 0."""
    import csv

    with open(filepath, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(_TEMPLATE_CSV_HEADER)
        for h, v, grade, sl, thickness, description in template_points:
            row = ["" if x is None else x for x in (h, v, grade)]
            writer.writerow([*row, sl, thickness, description])


def import_template_csv(filepath):
    """Returns list of (h, v, grade, sl, thickness, description) tuples.
    Tolerant of column order (matched by header name, case-insensitive)
    and missing optional columns; raises ValueError with a clear message
    if the file has no H/V columns at all or SL doesn't parse. H, V and
    Grade: blank cell -> None (per the schema - which fields are actually
    required depends on SL and is validated by the cross-section engine
    itself, not here, since a blank H is perfectly valid for SL=1/2)."""
    import csv

    rows = []
    with open(filepath, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError("CSV file appears to be empty.")
        header_map = {name.strip().lower(): name for name in reader.fieldnames}
        if "h" not in header_map or "v" not in header_map:
            raise ValueError(
                "CSV must have H and V columns (found:"
                f" {', '.join(reader.fieldnames)})."
            )

        for i, row in enumerate(reader, start=2):

            def get(col, default=""):
                key = header_map.get(col)
                return row.get(key, default) if key else default

            h = _num_or_none(get("h"))
            v = _num_or_none(get("v"))
            grade = _num_or_none(get("grade"))

            try:
                sl = int(float(get("slope_type") or 0))
            except (TypeError, ValueError):
                raise ValueError(
                    f"Row {i}: Slope_Type (SL) must be 0, 1 or 2."
                )
            if sl not in (0, 1, 2):
                raise ValueError(
                    f"Row {i}: Slope_Type (SL) must be 0, 1 or 2, got {sl}."
                )

            try:
                thickness = float(get("thickness") or 0.0)
            except (TypeError, ValueError):
                thickness = 0.0
            description = get("description") or ""

            rows.append((h, v, grade, sl, thickness, description))

    if len(rows) < 2:
        raise ValueError("Template needs at least 2 points.")
    return rows
