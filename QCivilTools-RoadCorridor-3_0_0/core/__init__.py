# -*- coding: utf-8 -*-
"""
QCT Road Corridor - core business logic (QCT-Plugin-Structure-Standard.md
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
    QgsProject, QgsGeometry, QgsPointXY, QgsPoint, QgsVectorLayer,
    QgsFeature, QgsField, QgsRaster, QgsCoordinateTransform,
    QgsVectorFileWriter, QgsWkbTypes, QgsPolygon, QgsLineString,
    QgsRasterLayer,
)
from qgis.PyQt.QtCore import QVariant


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
        xform = QgsCoordinateTransform(layer.crs(), project_crs, QgsProject.instance())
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
        xform = QgsCoordinateTransform(project_crs, raster_crs, QgsProject.instance())

    segments = []
    current = []
    n_missing = 0
    for ch in chainages:
        pt = geom.interpolate(ch).asPoint()
        sample_pt = xform.transform(pt) if xform is not None else pt
        ident = provider.identify(sample_pt, QgsRaster.IdentifyFormatValue)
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
    QgsVectorLayer segmented by element type with chainage attributes."""
    layer = QgsVectorLayer(f"LineString?crs={crs.authid()}",
                            "QCT Horizontal Alignment", "memory")
    prov = layer.dataProvider()
    prov.addAttributes([
        QgsField("element", QVariant.String),
        QgsField("chainage_start", QVariant.Double),
        QgsField("chainage_end", QVariant.Double),
    ])
    layer.updateFields()

    pts, stations, tags = result.polyline, result.stations, result.element_tags
    feats = []
    i = 0
    while i < len(pts) - 1:
        j = i
        tag = tags[i + 1] if i + 1 < len(tags) else tags[i]
        while j < len(pts) - 1 and tags[j + 1] == tag:
            j += 1
        seg_pts = [QgsPointXY(x, y) for x, y in pts[i:j + 1]]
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
    the existing surface for this profile. Returns a QgsGeometry LineStringZ."""
    pts = []
    for c, z in zip(design_result.chainages, design_result.elevations):
        c_clamped = min(max(c, 0.0), base_geom.length())
        xy = base_geom.interpolate(c_clamped).asPoint()
        pts.append(QgsPoint(xy.x(), xy.y(), z))
    return QgsGeometry.fromPolyline(pts)


# ---------------------------------------------------------------------------
# Export: design line as GeoPackage (3D) or DXF, and profile table as Excel
# ---------------------------------------------------------------------------

def export_line_geometry(geometry, crs, filepath, driver_name, layer_name="design_line"):
    """Writes a single-feature line layer (3D-aware) to disk via OGR through
    QgsVectorFileWriter. driver_name: 'GPKG' or 'DXF'."""
    from qgis.core import QgsFields
    fields = QgsFields()

    is_z = QgsWkbTypes.hasZ(geometry.wkbType())
    wkb_type = QgsWkbTypes.LineString25D if is_z else QgsWkbTypes.LineString

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = driver_name
    options.fileEncoding = "UTF-8"
    options.layerName = layer_name

    writer = QgsVectorFileWriter.create(
        filepath, fields, wkb_type, crs,
        QgsProject.instance().transformContext(), options,
    )
    if writer is None or writer.hasError() != QgsVectorFileWriter.NoError:
        err = writer.errorMessage() if writer is not None else "writer could not be created"
        raise RuntimeError(f"Could not create {driver_name} file: {err}")

    feat = QgsFeature(fields)
    feat.setGeometry(geometry)
    ok = writer.addFeature(feat)
    del writer
    if not ok:
        raise RuntimeError(f"Failed to write the design line feature to {filepath}")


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
        width = max(len(str(c.value)) if c.value is not None else 0 for c in col_cells) + 2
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
        xform = QgsCoordinateTransform(project_crs, raster_crs, QgsProject.instance())

    def sample_fn(x, y):
        pt = QgsPointXY(x, y)
        if xform is not None:
            pt = xform.transform(pt)
        ident = provider.identify(pt, QgsRaster.IdentifyFormatValue)
        if not ident.isValid():
            return None
        return ident.results().get(1)

    return sample_fn


def stations_from_design(design_geom, design_chainages, design_elevations, frequency):
    """Builds the (chainage, x, y, tangent_angle, design_elev) tuples
    generate_cross_sections() needs, from a project-CRS design-line
    geometry plus its parallel chainage/elevation arrays (e.g. a
    DesignProfileResult's own chainages/elevations, or any other station-
    elevation series sampled along the same geometry)."""
    length = design_geom.length()
    if length <= 0:
        return []
    n_steps = max(1, int(math.ceil(length / frequency)))
    stations = []
    eps = max(0.5, length * 0.001)
    for i in range(n_steps + 1):
        ch = min(i * frequency, length)
        pt = design_geom.interpolate(ch).asPoint()
        ch_back = max(0.0, ch - eps)
        ch_fwd = min(length, ch + eps)
        pt_back = design_geom.interpolate(ch_back).asPoint()
        pt_fwd = design_geom.interpolate(ch_fwd).asPoint()
        angle = math.atan2(pt_fwd.y() - pt_back.y(), pt_fwd.x() - pt_back.x())
        elev = _interp_1d(ch, design_chainages, design_elevations)
        if elev is None:
            continue
        stations.append((ch, pt.x(), pt.y(), angle, elev))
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
    layer = QgsVectorLayer(f"LineStringZ?crs={crs.authid()}",
                            "QCT Corridor Cross Sections - Top", "memory")
    prov = layer.dataProvider()
    prov.addAttributes([
        QgsField("chainage", QVariant.Double),
        QgsField("n_points", QVariant.Int),
        QgsField("warnings", QVariant.String),
    ])
    layer.updateFields()

    feats = []
    for sec in sections:
        if len(sec.points) < 2:
            continue
        pts = [QgsPoint(p.x, p.y, p.z) for p in sec.points]
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPolyline(pts))
        f.setAttributes([sec.chainage, len(sec.points), "; ".join(sec.warnings)])
        feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


def build_subgrade_cross_section_layer(sections, crs):
    """sections: list[corridor.CrossSection]. Returns a memory line layer,
    one polyline per station, for the SUBGRADE line only (layer-bottom
    points wherever Thickness > 0, plus the daylight tie-in points)."""
    layer = QgsVectorLayer(f"LineStringZ?crs={crs.authid()}",
                            "QCT Corridor Cross Sections - Subgrade", "memory")
    prov = layer.dataProvider()
    prov.addAttributes([
        QgsField("chainage", QVariant.Double),
        QgsField("n_points", QVariant.Int),
    ])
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
    bridged across the gap."""
    layer = QgsVectorLayer(f"LineStringZ?crs={crs.authid()}",
                            "QCT Road Strings", "memory")
    prov = layer.dataProvider()
    prov.addAttributes([
        QgsField("row_index", QVariant.Int),
        QgsField("description", QVariant.String),
    ])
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
                    f.setGeometry(QgsGeometry.fromPolyline(
                        [QgsPoint(p.x, p.y, p.z) for p in run]))
                    f.setAttributes([row_idx, description])
                    feats.append(f)
                run = []
            else:
                run.append(pt)
        if len(run) >= 2:
            f = QgsFeature(layer.fields())
            f.setGeometry(QgsGeometry.fromPolyline([QgsPoint(p.x, p.y, p.z) for p in run]))
            f.setAttributes([row_idx, description])
            feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


# ---------------------------------------------------------------------------
# Design TIN + rasterized surface - built from a STRUCTURED (lofted)
# triangulation between consecutive stations, matched by template row
# index, NOT a blind 2D Delaunay over the whole point cloud. This
# guarantees the result's boundary is exactly the corridor's real
# boundary (the first/last station's cross-section plus the two daylight
# edges) rather than whatever the convex hull of scattered points happens
# to be, which can bridge across horizontal curves or extend past the
# actual corridor extent.
# ---------------------------------------------------------------------------

def triangulate_sections(sections, use_subgrade=False, max_edge_length=None):
    """Returns (xy, z, simplices) - a structured mesh lofted between every
    pair of adjacent stations, matching points by their template row
    index. Shared basis for build_tin_layer() and
    build_design_surface_raster().

    use_subgrade=True triangulates sec.subgrade_points (layer-bottom +
    daylight tie-in points) instead of the top surface.

    max_edge_length: if given, a quad (two triangles) is skipped when any
    of its edges exceeds this - guards against stations with a missing
    row (a gap) being bridged by an artificially long triangle."""
    try:
        import numpy as np
    except ImportError as e:
        raise ImportError("numpy is not installed in this QGIS Python environment.") from e

    all_pts = []
    pt_index = {}  # (station_i, row_index) -> index into all_pts
    per_station = []
    for si, sec in enumerate(sections):
        pts = sec.subgrade_points if use_subgrade else sec.points
        d = {}
        for p in pts:
            if p.row_index is None:
                continue
            pt_index[(si, p.row_index)] = len(all_pts)
            all_pts.append((p.x, p.y, p.z))
            d[p.row_index] = True
        per_station.append(d)

    if len(all_pts) < 3:
        kind = "subgrade" if use_subgrade else "cross-section"
        raise ValueError(f"Not enough {kind} points to build a TIN (need at least 3).")

    def edge_len(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])

    triangles = []
    for si in range(len(per_station) - 1):
        rows0, rows1 = per_station[si], per_station[si + 1]
        common_rows = sorted(set(rows0) & set(rows1))
        for a, b in zip(common_rows, common_rows[1:]):
            i00 = pt_index.get((si, a))
            i01 = pt_index.get((si, b))
            i10 = pt_index.get((si + 1, a))
            i11 = pt_index.get((si + 1, b))
            if None in (i00, i01, i10, i11):
                continue
            p00, p01, p10, p11 = (all_pts[i00], all_pts[i01],
                                   all_pts[i10], all_pts[i11])
            if max_edge_length is not None:
                edges = [edge_len(p00, p01), edge_len(p00, p10),
                         edge_len(p01, p11), edge_len(p10, p11),
                         edge_len(p00, p11)]
                if max(edges) > max_edge_length:
                    continue
            triangles.append((i00, i01, i11))
            triangles.append((i00, i11, i10))

    if not triangles:
        raise ValueError(
            "No triangles could be built - check that consecutive stations "
            "share matching template rows (row_index) and that "
            "max_edge_length isn't excluding everything.")

    xy = np.array([(x, y) for x, y, z in all_pts])
    z = np.array([zz for x, y, zz in all_pts])
    simplices = np.array(triangles)
    return xy, z, simplices


def _kept_triangle_edges(p0, p1, p2):
    return [
        math.hypot(p0[0] - p1[0], p0[1] - p1[1]),
        math.hypot(p1[0] - p2[0], p1[1] - p2[1]),
        math.hypot(p2[0] - p0[0], p2[1] - p0[1]),
    ]


def build_tin_layer(xy, z, simplices, crs, max_edge_length=None, layer_name="QCT Corridor TIN"):
    """Returns a memory PolygonZ layer, one triangle face per feature.
    max_edge_length: if given, triangles with any edge longer than this
    are skipped - Delaunay triangulates the full convex hull, which
    includes long spurious triangles bridging across gaps between
    separate stations that shouldn't be part of the surface. Pass
    roughly station_frequency * 1.5 as a sane default."""
    layer = QgsVectorLayer(f"PolygonZ?crs={crs.authid()}", layer_name, "memory")
    prov = layer.dataProvider()
    prov.addAttributes([QgsField("tri_id", QVariant.Int), QgsField("mean_z", QVariant.Double)])
    layer.updateFields()

    feats = []
    for i, tri in enumerate(simplices):
        p0, p1, p2 = xy[tri[0]], xy[tri[1]], xy[tri[2]]
        if max_edge_length is not None and max(_kept_triangle_edges(p0, p1, p2)) > max_edge_length:
            continue

        z0, z1, z2 = z[tri[0]], z[tri[1]], z[tri[2]]
        ring = QgsLineString([
            QgsPoint(p0[0], p0[1], z0), QgsPoint(p1[0], p1[1], z1),
            QgsPoint(p2[0], p2[1], z2), QgsPoint(p0[0], p0[1], z0),
        ])
        poly = QgsPolygon()
        poly.setExteriorRing(ring)
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry(poly))
        f.setAttributes([i, float((z0 + z1 + z2) / 3.0)])
        feats.append(f)

    prov.addFeatures(feats)
    layer.updateExtents()
    return layer


def build_design_surface_raster(xy, z, simplices, pixel_size, output_path, crs,
                                 max_edge_length=None):
    """Rasterizes the same triangulation used for the TIN layer into a
    GeoTIFF (DEFLATE + tiled, per QCT convention), using per-triangle
    barycentric interpolation so the raster and the TIN faces agree
    exactly. Cells outside every (kept) triangle are left nodata."""
    try:
        import numpy as np
    except ImportError as e:
        raise ImportError("numpy is not installed in this QGIS Python environment.") from e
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
        raise ValueError("Design surface extent is too large for this pixel "
                          "size - increase the pixel size.")

    nodata = -9999.0
    zz = np.full((height, width), nodata, dtype=np.float32)

    for tri in simplices:
        p0, p1, p2 = xy[tri[0]], xy[tri[1]], xy[tri[2]]
        if max_edge_length is not None and max(_kept_triangle_edges(p0, p1, p2)) > max_edge_length:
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

        denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1])
        if abs(denom) < 1e-9:
            continue

        cols = np.arange(c0, c1)
        rows = np.arange(r0, r1)
        gx = minx + (cols + 0.5) * pixel_size
        gy = maxy - (rows + 0.5) * pixel_size
        gxx, gyy = np.meshgrid(gx, gy)

        w0 = ((p1[1] - p2[1]) * (gxx - p2[0]) + (p2[0] - p1[0]) * (gyy - p2[1])) / denom
        w1 = ((p2[1] - p0[1]) * (gxx - p2[0]) + (p0[0] - p2[0]) * (gyy - p2[1])) / denom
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
    ds = driver.Create(output_path, width, height, 1, gdal.GDT_Float32,
                        options=["COMPRESS=DEFLATE", "TILED=YES"])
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

_TEMPLATE_CSV_HEADER = ["H", "V", "Grade", "Slope_Type", "Thickness", "Description"]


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
                f"CSV must have H and V columns (found: {', '.join(reader.fieldnames)}).")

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
                raise ValueError(f"Row {i}: Slope_Type (SL) must be 0, 1 or 2.")
            if sl not in (0, 1, 2):
                raise ValueError(f"Row {i}: Slope_Type (SL) must be 0, 1 or 2, got {sl}.")

            try:
                thickness = float(get("thickness") or 0.0)
            except (TypeError, ValueError):
                thickness = 0.0
            description = get("description") or ""

            rows.append((h, v, grade, sl, thickness, description))

    if len(rows) < 2:
        raise ValueError("Template needs at least 2 points.")
    return rows
