# QCT Road Design Suite

Part of the [QCivilTools](https://github.com/QCivilTools) QGIS plugin suite.

**Repository:** https://github.com/QCivilTools/QCT-Road-Design-Suite

> **Status: still under active development.** Behaviour, schemas, and
> UI may change between commits until this reaches a tagged release -
> pin a specific commit/tag if you need stability. Issues and feature
> requests: use the tracker above.

## Install
- QGIS 3.28 or later, including QGIS 4.x (Qt6) - one build for both.
- Download the latest `QCT-Road-Design-Suite-<version>.zip` from this
  repository, then in QGIS: **Plugins > Manage and Install Plugins >
  Install from ZIP**. It registers under the **QCivilTools** menu.
- The plugin folder is `qct_road_design_suite`. Builds before 1.0.1
  installed under a versioned folder name - uninstall that one first.
- Versioning: `A.B.0` is an approved release, `A.B.C` with C above 0 is a
  test build.

## Project tab
- Existing surface: pick a DEM/DSM raster layer.
- Road alignment: an existing line layer, an existing corridor polygon
  (centerline extracted via raster skeletonisation), or draw a rough
  alignment directly on the canvas.
- Design standard: 10 bundled standards files to pick from (Austroads
  2009/2010/2016/2021 min-radius tables, desirable and absolute; AASHTO/
  Civil3D metric standards 2001/2004/2011/2018; TRANSIT NZ Highway Design
  Manual minimum radii) - each with min-radius tables and min-K tables
  (stopping/passing/headlight sight distance) by design speed. A custom
  standards file (same Civil3D roadway design standards XML schema) can be
  loaded to override the bundled set.

## Horizontal Alignment tab
Generates a tangent-circular-curve alignment from the rough input line,
honouring a minimum curve radius and minimum tangent (section) length.
An interactive plan-view chart shows the fitted alignment against the
rough input line, with chainage tick marks at a configurable interval.
PIs are directly editable on the chart: drag to move, double-click to
add, right-click to delete (start/end protected), with one-level undo -
every edit recomputes via fit_curves_for_pis() (the exact PI positions
given, no RDP re-extraction) rather than silently re-deriving PIs from
scratch. An optional offset envelope (min/max, both sides) flags in red
any section where the fit had to stray outside a corridor around the
rough line to meet the minimum radius - informational, not a hard
constraint. Output is a stationed line layer, a PI/curve feasibility
summary table (any PI that can't meet the constraints is flagged rather
than silently violated), and an Alignment Report table (chainage
start/end, length, bearing in/out, radius and turn direction per
tangent/curve element).

## Vertical Alignment tab
- Samples the existing surface along any alignment line into a
  longitudinal profile (gap-aware: breaks across sections with no
  surface coverage instead of bridging over them).
- Interactive chart: hover for live chainage/elevation/gradient, with a
  chainage/elevation/grade band (values rotated 90 deg for compactness)
  aligned directly under the graph.
- Design profile: fits straight grade lines joined by parabolic vertical
  curves to the existing ground, following the same priority order
  Civil3D's own profile optimizer documents - K value, then vertical
  curve length, VPI spacing, maximum grade, minimum grade, number of
  VPIs, offset from existing ground, and (not implemented) cut/fill
  balance. K is genuinely never violated: VPIs are merged away rather
  than letting a curve fall below minimum K. Max grade is an absolute
  hard limit (applies both up and down); min grade is an absolute soft
  target, flagged but not force-corrected. Sections where the design
  exceeds the offset envelope are marked in red on the chart and band -
  expected/acceptable, since offset is the lowest-priority constraint
  other than cut/fill balance. The chart also annotates PVI chainage/RL,
  grade % per tangent, VC length/A.D./K per curve, and high/low point
  markers.
- Export the design line as a 3D GeoPackage or DXF, and the profile
  table (ground + design chainage/elevation/grade/cut-fill) to Excel -
  the workbook includes the profile chart as an image on its own sheet.
- Interactive editing: drag an IP to move it, double-click the design
  line to add a new IP, right-click an IP to delete it (the alignment's
  start/end IPs are protected). Every edit recomputes vertical curves
  immediately against the edited IPs as given - infeasible curves are
  flagged directly on the chart (red box, or a red X where no curve
  fits at all) rather than silently auto-corrected or merged away. One
  level of undo is available.

## Requirements
- numpy, matplotlib, scikit-image (for polygon centerline extraction)
- defusedxml (for design standard XML loading)
- openpyxl (for the Excel export)
- **triangle** (Delaunay triangulation for the Corridor tab's TIN/design
  surface - required for those two outputs specifically; everything else
  in the plugin works without it)

All should be installable via the OSGeo4W Shell:
`python -m pip install matplotlib scikit-image openpyxl defusedxml triangle`

## Corridor tab
- Inputs: a 3D design profile line layer (use "Add design line to map
  (3D)" on the Vertical Alignment tab to create one), a target surface
  raster, a station frequency, and an editable cross-section template.
- Template rows resolve as a dependency chain radiating outward from a
  required SL=0, H=0 centreline row - not independent absolute points.
  H = Horizontal offset, V = Vertical offset. SL: 0=Point (H,V required,
  fixed coordinate; Grade ignored), 1=Slope - ONE fixed direction from
  Grade's sign (>0 = fixed UP 1:Grade, <0 = fixed DOWN 1:|Grade| -
  always the designer's choice), 2=Auto-Slope - BIDIRECTIONAL, direction
  auto-detected per station by comparing the starting point to the
  target surface (above it -> down, below -> up; Grade's sign not used,
  only its magnitude). For both Slope and Auto-Slope: H,V blank/0 ->
  project until the target surface is crossed; H and/or V > 0 -> stop at
  whichever of {H, V, target surface} is reached first - the surface is
  always an active stopping condition, never only a fallback. Thickness
  must be 0 for Auto-Slope. Thickness > 0 on any row adds a subgrade
  point below it; every daylight/surface-catch point is also added to
  the subgrade set regardless of thickness, so the subgrade surface ties
  into the existing ground at the daylight edges. Import/export the
  template as CSV. A quick-scratch preview resolves the same chain live
  as you edit the table (exact for H/V-limited Slope/Auto-Slope rows;
  rows needing a real target surface sketch an illustrative dashed
  preview - Auto-Slope as a genuinely bidirectional pair, since its
  direction is unknown without real ground).
- Output: two separate 3D line layers, "Cross Sections - Top" and
  "Cross Sections - Subgrade" (only created if any row has Thickness or
  is a daylight point), one polyline per station each. The real per-
  station chart (viewer + PDF) shows both lines alongside existing ground.
- "Export road string lines": one continuous 3D line PER TEMPLATE ROW
  (e.g. "pavement edge left") running the length of the corridor,
  matched across stations by template row index, instead of per-station
  cross-sections - useful for design-string style deliverables.
- Outputs: a design TIN (PolygonZ triangle-face layer) and a rasterized
  design surface (GeoTIFF) - both built from a Delaunay triangulation
  (via the `triangle` package - see Requirements above) over every
  cross-section point, keeping only the triangles that connect the same
  or adjacent stations and dropping the rest as Delaunay-hull artifacts.
  Delaunay triangulation is mathematically guaranteed to be planar (no
  two triangles can ever overlap) for any input point set, so this can't
  produce overlapping geometry no matter how tight a horizontal curve
  is - not a better heuristic, not a heuristic at all. Matching subgrade
  TIN/surface exports are available wherever the template has Thickness
  or daylight/wall points.
- Cross-section profiles: an interactive multi-up grid viewer (1/2/4/8
  sections per page, with page navigation and a jump-to-station picker)
  plus a matching multi-up PDF export.
- Chart scale: both the longitudinal profile and the cross-section grid
  have independent H/V scale (1:N) controls with a lock-to-manual
  checkbox; unchecked (default) auto-fits the viewport. When locked, the
  chart always fills the viewport (not letterboxed) rather than holding
  to a pixel-exact scale - the A3 scale annotation on the profile chart
  is what gives the exact print scale when that's actually needed.

## Help tab
An in-app overview of the workflow across all tabs, tips, and links back
to this repository - the same content is compiled fresh from
`metadata.txt`'s version at runtime, so it can't drift out of sync with
what's actually installed.

## Log tab
A running, timestamped record of every generation, export, warning, and
error raised during the session (every message that would otherwise only
flash briefly in the QGIS message bar), with buttons to clear it or save
it to a text file - useful for after-the-fact debugging or for attaching
to a bug report.

## About tab
A short introduction to the QCivilTools suite and an up-to-date list of
QCT tools, with the installed and latest version of each. From here you
can install or update other QCT tools straight from their QCivilTools
pages on GitHub. It always asks first, downloads over HTTPS from GitHub
only, checks the download and keeps the replaced copy as a backup.
Released versions only, unless you tick **Include test versions**. It
never installs Python packages.

## License
GPL-3.0-or-later - see LICENSE.
