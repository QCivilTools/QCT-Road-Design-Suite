# -*- coding: utf-8 -*-
import os
import math
import traceback

import numpy as np

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QDialog, QTabWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QGroupBox,
    QRadioButton, QButtonGroup, QLabel, QPushButton, QDoubleSpinBox,
    QTableWidget, QTableWidgetItem, QWidget, QMessageBox, QDialogButtonBox,
    QComboBox, QFileDialog, QTextEdit, QSplitter, QScrollArea, QSizePolicy,
)
from qgis.core import (
    Qgis, QgsProject, QgsWkbTypes, QgsGeometry, QgsPointXY,
    QgsVectorLayer, QgsFeature, QgsField,
)
from qgis.gui import QgsMapLayerComboBox
from qgis.core import QgsMapLayerProxyModel
from qgis.PyQt.QtCore import QVariant

from .maptool import CaptureLineTool
from .core.geometry_alignment import build_alignment
from . import core as qctcore


class QCTRoadCorridorDialog(QDialog):

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.plugin_dir = os.path.dirname(__file__)
        self.setWindowTitle("QCT Road Corridor")
        # Ensure a normal resizable window (minimize/maximize/drag-resize) -
        # some window managers hide these affordances on QDialog by default.
        self.setWindowFlags(self.windowFlags() | Qt.WindowMinimizeButtonHint |
                             Qt.WindowMaximizeButtonHint | Qt.WindowSystemMenuHint)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(1000, 650)
        self.resize(1400, 820)

        self.rough_points = []          # list[QgsPointXY], the active rough alignment
        self.drawn_points = []
        self._capture_tool = None
        self._prev_map_tool = None
        self._alignment_result = None
        self._last_alignment_layer = None

        self.standards = None
        self.standards_error = None
        self._load_bundled_standards()

        self._build_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        self.tabs.addTab(self._build_setting_tab(), "Setting")
        self.tabs.addTab(self._build_alignment_tab(), "Horizontal Alignment")
        self.tabs.addTab(self._build_vertical_tab(), "Vertical Alignment")
        self.tabs.addTab(self._build_corridor_tab(), "Corridor")

        btns = QDialogButtonBox(QDialogButtonBox.Close)
        btns.rejected.connect(self.close)
        btns.button(QDialogButtonBox.Close).clicked.connect(self.close)
        layout.addWidget(btns)

        # Only now do all three tabs' widgets exist - safe to populate the
        # standard-source combos on the H/V tabs and the source label here.
        self._refresh_standard_widgets()

    def _build_setting_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        # --- Existing surface ---
        surf_box = QGroupBox("Existing surface")
        surf_form = QFormLayout(surf_box)
        self.surface_combo = QgsMapLayerComboBox()
        self.surface_combo.setFilters(QgsMapLayerProxyModel.RasterLayer)
        surf_form.addRow("Surface (DEM/DSM raster):", self.surface_combo)
        v.addWidget(surf_box)

        # --- Road alignment source ---
        align_box = QGroupBox("Road alignment")
        align_v = QVBoxLayout(align_box)

        self.src_group = QButtonGroup(self)
        self.rb_line = QRadioButton("Existing line layer")
        self.rb_polygon = QRadioButton("Existing polygon layer (extract centerline)")
        self.rb_draw = QRadioButton("Draw on screen")
        self.rb_line.setChecked(True)
        for i, rb in enumerate([self.rb_line, self.rb_polygon, self.rb_draw]):
            self.src_group.addButton(rb, i)
            align_v.addWidget(rb)

        # existing line layer row
        line_row = QHBoxLayout()
        self.line_combo = QgsMapLayerComboBox()
        self.line_combo.setFilters(QgsMapLayerProxyModel.LineLayer)
        line_row.addWidget(self.line_combo)
        align_v.addLayout(line_row)

        # existing polygon layer row + pixel size for centerline extraction
        poly_row = QHBoxLayout()
        self.poly_combo = QgsMapLayerComboBox()
        self.poly_combo.setFilters(QgsMapLayerProxyModel.PolygonLayer)
        poly_row.addWidget(self.poly_combo)
        poly_row.addWidget(QLabel("Raster resolution (m):"))
        self.poly_pixel_size = QDoubleSpinBox()
        self.poly_pixel_size.setRange(0.05, 50.0)
        self.poly_pixel_size.setValue(1.0)
        self.poly_pixel_size.setDecimals(2)
        poly_row.addWidget(self.poly_pixel_size)
        align_v.addLayout(poly_row)

        # draw-on-screen row
        draw_row = QHBoxLayout()
        self.btn_draw = QPushButton("Start drawing on canvas")
        self.btn_draw.clicked.connect(self._start_drawing)
        draw_row.addWidget(self.btn_draw)
        self.lbl_draw_status = QLabel("No line drawn yet")
        draw_row.addWidget(self.lbl_draw_status)
        align_v.addLayout(draw_row)

        v.addWidget(align_box)

        # --- Design standard source (which table/speed to apply lives on
        # the Horizontal and Vertical Alignment tabs, next to the fields
        # it actually changes) ---
        std_box = QGroupBox("Design standard source")
        std_v = QVBoxLayout(std_box)

        self.lbl_standard_source = QLabel()
        std_v.addWidget(self.lbl_standard_source)

        bundled_row = QHBoxLayout()
        bundled_row.addWidget(QLabel("Bundled standard:"))
        self.bundled_standard_combo = QComboBox()
        self.bundled_standard_combo.addItems(self._bundled_standard_files)
        if self._default_standard_file in self._bundled_standard_files:
            self.bundled_standard_combo.setCurrentText(self._default_standard_file)
        self.bundled_standard_combo.currentTextChanged.connect(self._on_bundled_standard_changed)
        bundled_row.addWidget(self.bundled_standard_combo, 1)
        std_v.addLayout(bundled_row)

        std_row = QHBoxLayout()
        self.btn_load_custom_standard = QPushButton("Load custom standard file...")
        self.btn_load_custom_standard.clicked.connect(self._load_custom_standard)
        std_row.addWidget(self.btn_load_custom_standard)
        self.btn_reset_standard = QPushButton("Reset to bundled selection")
        self.btn_reset_standard.clicked.connect(self._reset_builtin_standard)
        std_row.addWidget(self.btn_reset_standard)
        std_v.addLayout(std_row)

        v.addWidget(std_box)

        v.addStretch(1)

        for rb in (self.rb_line, self.rb_polygon, self.rb_draw):
            rb.toggled.connect(self._update_source_enabled)
        self._update_source_enabled()

        return w

    def _update_source_enabled(self):
        self.line_combo.setEnabled(self.rb_line.isChecked())
        self.poly_combo.setEnabled(self.rb_polygon.isChecked())
        self.poly_pixel_size.setEnabled(self.rb_polygon.isChecked())
        self.btn_draw.setEnabled(self.rb_draw.isChecked())

    # ------------------------------------------------------------------
    # Scrollable error window - long messages (tracebacks, XML parse
    # errors) truncate or get cramped in a normal QMessageBox; this gives
    # a resizable, selectable/copyable text area instead.
    # ------------------------------------------------------------------
    def _show_error(self, title, message, include_traceback=True):
        """Shows message in a scrollable dialog. When called from inside an
        except block, include_traceback=True also appends the full
        traceback of the exception currently being handled, so it can be
        copy-pasted for debugging rather than only appearing in the QGIS
        log panel."""
        text = message
        if include_traceback:
            tb = traceback.format_exc()
            if tb and tb.strip() != "NoneType: None":
                text += "\n\n" + tb

        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        dlg.resize(700, 420)
        layout = QVBoxLayout(dlg)

        summary = QLabel(message)
        summary.setWordWrap(True)
        layout.addWidget(summary)

        text_edit = QTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setPlainText(text)
        text_edit.setLineWrapMode(QTextEdit.NoWrap)
        layout.addWidget(text_edit)

        btns = QDialogButtonBox(QDialogButtonBox.Ok)
        btns.accepted.connect(dlg.accept)
        layout.addWidget(btns)

        dlg.exec_()

    # ------------------------------------------------------------------
    # Design standard (Austroads/AASHTO/TRANSIT min radius / min K tables
    # by design speed - multiple bundled files, or a custom one)
    # ------------------------------------------------------------------
    def _load_bundled_standards(self, filename=None):
        from .core.design_standards import load_design_standards, list_bundled_standards
        standards_dir = os.path.join(self.plugin_dir, "standards")
        self._bundled_standard_files = list_bundled_standards(standards_dir)
        self._default_standard_file = (
            "Austroads_Min_Radius_Tables_ANZ_2021.xml"
            if "Austroads_Min_Radius_Tables_ANZ_2021.xml" in self._bundled_standard_files
            else (self._bundled_standard_files[0] if self._bundled_standard_files else None))

        target = filename or self._default_standard_file
        if target is None:
            self.standards = None
            self.standards_error = "No bundled standards files found."
            return
        try:
            self.standards = load_design_standards(os.path.join(standards_dir, target))
            self.standards_error = None
        except Exception as e:
            self.standards = None
            self.standards_error = str(e)

    def _on_bundled_standard_changed(self, filename):
        if not filename:
            return
        self._load_bundled_standards(filename)
        self._refresh_standard_widgets()

    def _refresh_standard_widgets(self):
        if self.standards is None:
            self.lbl_standard_source.setText(
                "No design standard loaded"
                + (f" ({self.standards_error})" if self.standards_error else ""))
            self.h_std_table_combo.clear()
            self.h_std_speed_combo.clear()
            self.v_std_speed_combo.clear()
            self.btn_apply_radius.setEnabled(False)
            self.btn_apply_k.setEnabled(False)
            return

        self.lbl_standard_source.setText(f"Loaded: {self.standards.source_name}")
        self.btn_apply_radius.setEnabled(True)
        self.btn_apply_k.setEnabled(True)

        current = self.h_std_table_combo.currentText()
        self.h_std_table_combo.blockSignals(True)
        self.h_std_table_combo.clear()
        self.h_std_table_combo.addItems(self.standards.radius_table_names())
        if current and self.h_std_table_combo.findText(current) != -1:
            self.h_std_table_combo.setCurrentText(current)
        self.h_std_table_combo.blockSignals(False)
        self._on_h_standard_table_changed()

        v_speeds = sorted(set(self.standards.k_ssd) | set(self.standards.k_hsd))
        current_v_speed = self.v_std_speed_combo.currentText()
        self.v_std_speed_combo.clear()
        self.v_std_speed_combo.addItems([str(s) for s in v_speeds])
        if current_v_speed and self.v_std_speed_combo.findText(current_v_speed) != -1:
            self.v_std_speed_combo.setCurrentText(current_v_speed)

    def _on_h_standard_table_changed(self):
        if self.standards is None:
            return
        table = self.h_std_table_combo.currentText()
        current_speed = self.h_std_speed_combo.currentText()
        self.h_std_speed_combo.clear()
        speeds = self.standards.speeds_for_table(table)
        self.h_std_speed_combo.addItems([str(s) for s in speeds])
        if current_speed and self.h_std_speed_combo.findText(current_speed) != -1:
            self.h_std_speed_combo.setCurrentText(current_speed)

    def _apply_radius_from_standard(self):
        if self.standards is None:
            QMessageBox.warning(self, "QCT Road Corridor", "No design standard loaded.")
            return
        table = self.h_std_table_combo.currentText()
        speed_text = self.h_std_speed_combo.currentText()
        if not table or not speed_text:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Select a radius table and design speed first.")
            return
        speed = int(speed_text)

        radius, r_speed = self.standards.radius_for(table, speed)
        if radius is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "This table has no radius values at all.")
            return

        old = self.spin_min_radius.value()
        self.spin_min_radius.setValue(radius)

        note = f" (nearest available speed: {r_speed} km/h)" if r_speed != speed else ""
        self.iface.messageBar().pushMessage(
            "QCT Road Corridor",
            f"Minimum curve radius set to {radius:.0f} m (was {old:.0f} m) from "
            f"'{table}' @ {speed} km/h{note}.",
            level=Qgis.Success, duration=6)

    def _apply_k_from_standard(self):
        if self.standards is None:
            QMessageBox.warning(self, "QCT Road Corridor", "No design standard loaded.")
            return
        speed_text = self.v_std_speed_combo.currentText()
        if not speed_text:
            QMessageBox.warning(self, "QCT Road Corridor", "Select a design speed first.")
            return
        speed = int(speed_text)

        applied = []
        k_crest, kc_speed = self.standards.k_crest_for(speed)
        if k_crest is not None:
            self.spin_k_crest_min.setValue(k_crest)
            # No max-K standard is given per speed in the source table; default
            # to a generous multiple so gentler (longer/flatter) curves aren't
            # flagged, while still catching curves far outside the standard.
            self.spin_k_crest_max.setValue(max(k_crest * 2.0, k_crest + 10.0))
            note = f" (nearest: {kc_speed} km/h)" if kc_speed != speed else ""
            applied.append(f"K crest min={k_crest:.0f}{note}")

        k_sag, ks_speed = self.standards.k_sag_for(speed)
        if k_sag is not None:
            self.spin_k_sag_min.setValue(k_sag)
            self.spin_k_sag_max.setValue(max(k_sag * 2.0, k_sag + 10.0))
            note = f" (nearest: {ks_speed} km/h)" if ks_speed != speed else ""
            applied.append(f"K sag min={k_sag:.0f}{note}")

        if not applied:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "No K values available for this speed in the "
                                 "loaded standard.")
            return

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Applied @ {speed} km/h: " + "; ".join(applied),
            level=Qgis.Success, duration=6)

    def _load_custom_standard(self):
        filepath, _ = QFileDialog.getOpenFileName(
            self, "Load design standard XML", "", "XML files (*.xml)")
        if not filepath:
            return
        try:
            from .core.design_standards import load_design_standards
            new_standards = load_design_standards(filepath)
        except Exception as e:
            self._show_error("QCT Road Corridor",
                              f"Could not load this standard file:\n{e}")
            return
        self.standards = new_standards
        self.standards_error = None
        self.bundled_standard_combo.blockSignals(True)
        self.bundled_standard_combo.setCurrentIndex(-1)
        self.bundled_standard_combo.blockSignals(False)
        self._refresh_standard_widgets()
        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Loaded custom design standard: {new_standards.source_name}",
            level=Qgis.Success, duration=6)

    def _reset_builtin_standard(self):
        default = self._default_standard_file
        self._load_bundled_standards(default)
        self.bundled_standard_combo.blockSignals(True)
        if default:
            self.bundled_standard_combo.setCurrentText(default)
        self.bundled_standard_combo.blockSignals(False)
        self._refresh_standard_widgets()
        if self.standards is not None:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor", f"Reset to the bundled {default} standard.",
                level=Qgis.Success, duration=5)
        else:
            QMessageBox.critical(self, "QCT Road Corridor",
                                  f"Could not load the bundled standard: {self.standards_error}")

    def _build_alignment_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        # --- Design standard (radius by design speed) ---
        std_box = QGroupBox("From design standard")
        std_form = QFormLayout(std_box)

        self.h_std_table_combo = QComboBox()
        self.h_std_table_combo.currentTextChanged.connect(self._on_h_standard_table_changed)
        std_form.addRow("Radius table:", self.h_std_table_combo)

        self.h_std_speed_combo = QComboBox()
        std_form.addRow("Design speed (km/h):", self.h_std_speed_combo)

        self.btn_apply_radius = QPushButton("Apply radius from standard")
        self.btn_apply_radius.clicked.connect(self._apply_radius_from_standard)
        self.btn_apply_radius.setEnabled(False)
        std_form.addRow(self.btn_apply_radius)

        v.addWidget(std_box)

        form_box = QGroupBox("Horizontal alignment parameters")
        form = QFormLayout(form_box)

        self.spin_min_radius = QDoubleSpinBox()
        self.spin_min_radius.setRange(1.0, 100000.0)
        self.spin_min_radius.setValue(100.0)
        self.spin_min_radius.setSuffix(" m")
        form.addRow("Minimum curve radius:", self.spin_min_radius)

        self.spin_min_section = QDoubleSpinBox()
        self.spin_min_section.setRange(0.0, 100000.0)
        self.spin_min_section.setValue(30.0)
        self.spin_min_section.setSuffix(" m")
        form.addRow("Minimum section (tangent) length:", self.spin_min_section)

        self.spin_sample = QDoubleSpinBox()
        self.spin_sample.setRange(0.5, 100.0)
        self.spin_sample.setValue(5.0)
        self.spin_sample.setSuffix(" m")
        form.addRow("Output sampling interval:", self.spin_sample)

        v.addWidget(form_box)

        self.btn_run = QPushButton("Auto-create horizontal alignment")
        self.btn_run.clicked.connect(self._run_alignment)
        v.addWidget(self.btn_run)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["PI", "Deflection (deg)", "Radius (m)", "Tangent len (m)", "Status"])
        v.addWidget(self.table)

        return w

    # ------------------------------------------------------------------
    # Draw-on-screen capture
    # ------------------------------------------------------------------
    def _start_drawing(self):
        self._prev_map_tool = self.canvas.mapTool()
        self._capture_tool = CaptureLineTool(self.canvas, self._on_line_drawn)
        self.canvas.setMapTool(self._capture_tool)
        self.lbl_draw_status.setText(
            "Digitising: left-click to add points, right-click or Enter to "
            "finish, Esc to cancel")
        self.showMinimized()

    def _on_line_drawn(self, points):
        self.canvas.setMapTool(self._prev_map_tool)
        self.showNormal()
        self.raise_()
        if not points:
            self.lbl_draw_status.setText("Drawing cancelled - no line captured")
            return
        if len(points) < 2:
            self.lbl_draw_status.setText(
                "Only 1 point was clicked - need at least 2, try again")
            return
        self.drawn_points = points
        self.lbl_draw_status.setText(f"Captured {len(points)} vertices")

    # ------------------------------------------------------------------
    # Rough alignment collection
    # ------------------------------------------------------------------
    def _collect_rough_points(self):
        """Returns list[(x, y)] in project CRS from whichever source is active."""
        if self.rb_line.isChecked():
            layer = self.line_combo.currentLayer()
            if layer is None:
                raise ValueError("Select an existing line layer for the road alignment.")
            feats = list(layer.getFeatures())
            if not feats:
                raise ValueError("The selected line layer has no features.")
            geom = feats[0].geometry()
            pts = self._geometry_to_points(geom)
            return self._to_project_crs(pts, layer)

        elif self.rb_polygon.isChecked():
            layer = self.poly_combo.currentLayer()
            if layer is None:
                raise ValueError("Select an existing polygon layer for the road corridor.")
            feats = list(layer.getFeatures())
            if not feats:
                raise ValueError("The selected polygon layer has no features.")
            geom = feats[0].geometry()
            geom_pts = self._to_project_crs(self._geometry_to_points(geom), layer)
            return self._extract_centerline_from_polygon(geom_pts,
                                                           self.poly_pixel_size.value())

        else:  # draw on screen
            if not self.drawn_points:
                raise ValueError("Draw a rough alignment on the canvas first "
                                  "('Start drawing on canvas' in the Setting tab).")
            return [(p.x(), p.y()) for p in self.drawn_points]

    @staticmethod
    def _geometry_to_points(geom):
        if geom.isMultipart():
            if geom.type() == QgsWkbTypes.LineGeometry:
                parts = geom.asMultiPolyline()
                pts = parts[0] if parts else []
            else:
                parts = geom.asMultiPolygon()
                pts = parts[0][0] if parts else []
        else:
            if geom.type() == QgsWkbTypes.LineGeometry:
                pts = geom.asPolyline()
            else:
                pts = geom.asPolygon()[0]
        return pts

    def _to_project_crs(self, pts, layer):
        from qgis.core import QgsCoordinateTransform
        project_crs = QgsProject.instance().crs()
        if layer.crs() != project_crs:
            xform = QgsCoordinateTransform(layer.crs(), project_crs, QgsProject.instance())
            pts = [xform.transform(QgsPointXY(p.x(), p.y())) for p in pts]
        return [(p.x(), p.y()) for p in pts]

    def _extract_centerline_from_polygon(self, ring_points, pixel_size):
        from .core.centerline import polygon_mask_to_centerline

        xs = [p[0] for p in ring_points]
        ys = [p[1] for p in ring_points]
        minx, maxx = min(xs), max(xs)
        miny, maxy = min(ys), max(ys)
        width = max(2, int(math.ceil((maxx - minx) / pixel_size)) + 2)
        height = max(2, int(math.ceil((maxy - miny) / pixel_size)) + 2)

        if width * height > 20_000_000:
            raise ValueError("Polygon extent is too large for the chosen raster "
                              "resolution - increase 'Raster resolution (m)'.")

        # Rasterise ring via matplotlib.path point-in-polygon test on a grid
        # (dependency-free relative to GDAL, keeps this module self-contained)
        from matplotlib.path import Path as MplPath
        gx = minx + (np.arange(width) + 0.5) * pixel_size
        gy = maxy - (np.arange(height) + 0.5) * pixel_size
        gxx, gyy = np.meshgrid(gx, gy)
        poly_path = MplPath(ring_points)
        mask = poly_path.contains_points(
            np.column_stack([gxx.ravel(), gyy.ravel()])).reshape(height, width)

        return polygon_mask_to_centerline(mask, pixel_size, minx, maxy)

    # ------------------------------------------------------------------
    # Run horizontal alignment
    # ------------------------------------------------------------------
    def _run_alignment(self):
        try:
            rough = self._collect_rough_points()
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Corridor", str(e))
            return
        except ImportError as e:
            self._show_error(
                "QCT Road Corridor",
                f"Missing dependency: {e}\nCenterline extraction needs numpy "
                f"and matplotlib available in the QGIS Python environment.")
            return

        if len(rough) < 2:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Rough alignment needs at least 2 points.")
            return

        try:
            result = build_alignment(
                rough,
                min_radius=self.spin_min_radius.value(),
                min_section=self.spin_min_section.value(),
                transition_length=0.0,
                sample_interval=self.spin_sample.value(),
            )
        except Exception as e:  # geometry engine raises plain ValueError/RuntimeError
            self._show_error("QCT Road Corridor", f"Alignment generation failed: {e}")
            return

        self._alignment_result = result
        self._populate_table(result)
        self._add_output_layer(result)

        if result.warnings:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor",
                f"Alignment generated with {len(result.warnings)} warning(s) - "
                f"see the table for PIs that could not meet the constraints.",
                level=Qgis.Warning, duration=8)
        else:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor", "Horizontal alignment generated successfully.",
                level=Qgis.Success, duration=5)

    def _populate_table(self, result):
        self.table.setRowCount(len(result.curves))
        for row, c in enumerate(result.curves):
            status = "OK" if c.ok else c.message
            values = [str(c.pi_index), f"{c.deflection_deg:.2f}",
                      f"{c.radius:.1f}", f"{c.tangent_length:.1f}", status]
            for col, val in enumerate(values):
                item = QTableWidgetItem(val)
                if not c.ok:
                    item.setBackground(Qt.yellow)
                self.table.setItem(row, col, item)
        self.table.resizeColumnsToContents()

    def _add_output_layer(self, result):
        crs = QgsProject.instance().crs()
        layer = qctcore.build_horizontal_layer(result, crs)
        QgsProject.instance().addMapLayer(layer)
        self._last_alignment_layer = layer
        # Keep the Vertical Alignment tab's picker pointed at the layer we
        # just built, without forcing the user to reselect it.
        if hasattr(self, "vert_align_combo"):
            self.vert_align_combo.setLayer(layer)
    def _build_vertical_tab(self):
        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Horizontal)
        outer.addWidget(splitter)

        # ---- Left: all controls, compact, in a scroll area ----
        controls = QWidget()
        v = QVBoxLayout(controls)

        form_box = QGroupBox("Profile settings")
        form = QFormLayout(form_box)

        self.vert_align_combo = QgsMapLayerComboBox()
        self.vert_align_combo.setFilters(QgsMapLayerProxyModel.LineLayer)
        form.addRow("Alignment:", self.vert_align_combo)

        self.spin_vert_interval = QDoubleSpinBox()
        self.spin_vert_interval.setRange(0.5, 500.0)
        self.spin_vert_interval.setValue(5.0)
        self.spin_vert_interval.setSuffix(" m")
        form.addRow("Sample interval:", self.spin_vert_interval)

        band_row = QHBoxLayout()
        band_row.addWidget(QLabel("Band chainage interval:"))
        self.table_interval_combo = QComboBox()
        self.table_interval_combo.setEditable(True)
        self.table_interval_combo.addItems(["5", "10", "20", "25", "50"])
        self.table_interval_combo.setCurrentText("10")
        self.table_interval_combo.setToolTip(
            "Station spacing (m) for the chainage/elevation/grade band "
            "under the chart, and for the exported profile table. Type a "
            "custom value or pick a preset.")
        band_row.addWidget(self.table_interval_combo)
        band_row.addWidget(QLabel("m"))
        band_row.addStretch(1)
        form.addRow(band_row)

        v.addWidget(form_box)

        # --- Chart scale (H and V adjusted separately) ---
        from qgis.PyQt.QtWidgets import QCheckBox
        scale_box = QGroupBox("Chart scale")
        scale_form = QFormLayout(scale_box)

        self.chk_lock_profile_scale = QCheckBox("Lock to manual H/V scale (unchecked = auto-fit)")
        self.chk_lock_profile_scale.stateChanged.connect(lambda _: self._redraw_chart())
        scale_form.addRow(self.chk_lock_profile_scale)

        self.spin_profile_h_scale = QDoubleSpinBox()
        self.spin_profile_h_scale.setRange(1.0, 200000.0)
        self.spin_profile_h_scale.setValue(500.0)
        self.spin_profile_h_scale.setDecimals(0)
        self.spin_profile_h_scale.valueChanged.connect(lambda _: self._redraw_chart())
        scale_form.addRow("H scale  1 :", self.spin_profile_h_scale)

        self.spin_profile_v_scale = QDoubleSpinBox()
        self.spin_profile_v_scale.setRange(1.0, 200000.0)
        self.spin_profile_v_scale.setValue(50.0)
        self.spin_profile_v_scale.setDecimals(0)
        self.spin_profile_v_scale.valueChanged.connect(lambda _: self._redraw_chart())
        scale_form.addRow("V scale  1 :", self.spin_profile_v_scale)

        v.addWidget(scale_box)

        self.btn_profile = QPushButton("Generate profile from existing surface")
        self.btn_profile.clicked.connect(self._generate_profile)
        v.addWidget(self.btn_profile)

        # --- Design profile parameters ---
        design_box = QGroupBox("Design profile")
        design_form = QFormLayout(design_box)

        self.spin_min_offset = QDoubleSpinBox()
        self.spin_min_offset.setRange(-100.0, 0.0)
        self.spin_min_offset.setValue(-2.0)
        self.spin_min_offset.setSuffix(" m")
        self.spin_min_offset.setToolTip("Maximum allowed cut below existing ground (negative).")
        design_form.addRow("Min vertical offset (cut limit):", self.spin_min_offset)

        self.spin_max_offset = QDoubleSpinBox()
        self.spin_max_offset.setRange(0.0, 100.0)
        self.spin_max_offset.setValue(2.0)
        self.spin_max_offset.setSuffix(" m")
        self.spin_max_offset.setToolTip("Maximum allowed fill above existing ground.")
        design_form.addRow("Max vertical offset (fill limit):", self.spin_max_offset)

        self.spin_min_slope = QDoubleSpinBox()
        self.spin_min_slope.setRange(0.0, 30.0)
        self.spin_min_slope.setValue(0.5)
        self.spin_min_slope.setSuffix(" %")
        self.spin_min_slope.setToolTip(
            "Soft target minimum |grade| (applies both up and down). Flagged "
            "with a warning where not met, but not force-corrected - this is "
            "the lowest-priority grade constraint (below K, VC length, VPI "
            "spacing and max grade). Set to 0 to disable.")
        design_form.addRow("Min grade (absolute, soft target):", self.spin_min_slope)

        self.spin_max_slope = QDoubleSpinBox()
        self.spin_max_slope.setRange(0.1, 30.0)
        self.spin_max_slope.setValue(8.0)
        self.spin_max_slope.setSuffix(" %")
        self.spin_max_slope.setToolTip(
            "Hard limit on |grade| - never exceeded, applies both up and down.")
        design_form.addRow("Max grade (absolute, hard limit):", self.spin_max_slope)

        self.spin_k_crest_min = QDoubleSpinBox()
        self.spin_k_crest_min.setRange(0.1, 2000.0)
        self.spin_k_crest_min.setValue(20.0)
        design_form.addRow("Min K (crest):", self.spin_k_crest_min)

        self.spin_k_crest_max = QDoubleSpinBox()
        self.spin_k_crest_max.setRange(0.1, 2000.0)
        self.spin_k_crest_max.setValue(60.0)
        design_form.addRow("Max K (crest):", self.spin_k_crest_max)

        self.spin_k_sag_min = QDoubleSpinBox()
        self.spin_k_sag_min.setRange(0.1, 2000.0)
        self.spin_k_sag_min.setValue(15.0)
        design_form.addRow("Min K (sag):", self.spin_k_sag_min)

        self.spin_k_sag_max = QDoubleSpinBox()
        self.spin_k_sag_max.setRange(0.1, 2000.0)
        self.spin_k_sag_max.setValue(50.0)
        design_form.addRow("Max K (sag):", self.spin_k_sag_max)

        self.v_std_speed_combo = QComboBox()
        design_form.addRow("From design standard, speed (km/h):", self.v_std_speed_combo)

        self.btn_apply_k = QPushButton("Apply K crest/sag from standard")
        self.btn_apply_k.clicked.connect(self._apply_k_from_standard)
        self.btn_apply_k.setEnabled(False)
        design_form.addRow(self.btn_apply_k)

        self.spin_min_vpi_spacing = QDoubleSpinBox()
        self.spin_min_vpi_spacing.setRange(1.0, 2000.0)
        self.spin_min_vpi_spacing.setValue(30.0)
        self.spin_min_vpi_spacing.setSuffix(" m")
        design_form.addRow("Min VPI spacing:", self.spin_min_vpi_spacing)

        v.addWidget(design_box)

        self.btn_design_profile = QPushButton("Create design profile")
        self.btn_design_profile.clicked.connect(self._create_design_profile)
        self.btn_design_profile.setEnabled(False)
        v.addWidget(self.btn_design_profile)

        self.btn_undo_edit = QPushButton("Undo last edit")
        self.btn_undo_edit.clicked.connect(self._undo_last_vpi_edit)
        self.btn_undo_edit.setEnabled(False)
        v.addWidget(self.btn_undo_edit)

        v.addWidget(QLabel(
            "On the chart: drag a point to move it, double-click the design "
            "line to add a point, right-click a point to delete it."))

        # --- Export ---
        export_box = QGroupBox("Export")
        export_v = QVBoxLayout(export_box)
        self.btn_export_gpkg = QPushButton("Design line -> GeoPackage (3D)")
        self.btn_export_gpkg.clicked.connect(lambda: self._export_design_line("GPKG"))
        self.btn_export_gpkg.setEnabled(False)
        export_v.addWidget(self.btn_export_gpkg)

        self.btn_export_dxf = QPushButton("Design line -> DXF")
        self.btn_export_dxf.clicked.connect(lambda: self._export_design_line("DXF"))
        self.btn_export_dxf.setEnabled(False)
        export_v.addWidget(self.btn_export_dxf)

        self.btn_export_excel = QPushButton("Profile table -> Excel")
        self.btn_export_excel.clicked.connect(self._export_profile_table_excel)
        self.btn_export_excel.setEnabled(False)
        export_v.addWidget(self.btn_export_excel)

        self.btn_add_design_layer = QPushButton("Add design line to map (3D)")
        self.btn_add_design_layer.setToolTip(
            "Adds the design line as a 3D layer in the project - pick it as "
            "the 'Design profile layer' input on the Corridor tab.")
        self.btn_add_design_layer.clicked.connect(self._add_design_line_to_map)
        self.btn_add_design_layer.setEnabled(False)
        export_v.addWidget(self.btn_add_design_layer)

        v.addWidget(export_box)
        v.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(controls)
        scroll.setMinimumWidth(220)
        # No maximum width - the splitter handle should freely resize this
        # panel rather than being capped.
        splitter.addWidget(scroll)

        # ---- Right: chart, given the majority of the space ----
        chart_widget = QWidget()
        chart_v = QVBoxLayout(chart_widget)
        chart_v.setContentsMargins(4, 4, 4, 4)

        self._profile_canvas = None
        self._profile_ax = None
        self._profile_figure = None
        self._band_ax = None
        self._profile_segments = []   # list[list[(chainage, elev)]] - contiguous covered runs
        self._profile_geom = None     # project-CRS geometry used to sample the profile
        self._design_result = None
        self._design_vpis = []          # list[VPI] - live-editable copy backing the chart
        self._design_ground_chain = None
        self._design_ground_elev = None
        self._design_vpis_undo = None   # one-level undo snapshot
        self._drag_vpi_index = None
        self._cursor_artists = []
        self._cursor_cid = None
        try:
            from matplotlib.figure import Figure
            try:
                from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
            except ImportError:
                from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas

            self._profile_figure = Figure(figsize=(9, 6))
            self._profile_canvas = FigureCanvas(self._profile_figure)
            # Let the chart shrink/grow with the window instead of forcing
            # a fixed pixel size from the Figure's inch dimensions - that
            # fixed size was fighting the splitter and could overlap/clip
            # the left-hand controls when the dialog wasn't wide enough.
            self._profile_canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self._profile_canvas.setMinimumSize(300, 250)
            gs = self._profile_figure.add_gridspec(2, 1, height_ratios=[4, 1.6], hspace=0.05)
            self._profile_ax = self._profile_figure.add_subplot(gs[0])
            self._band_ax = self._profile_figure.add_subplot(gs[1], sharex=self._profile_ax)
            self._profile_ax.set_ylabel("Elevation (m)")
            self._profile_ax.set_title("Longitudinal profile - existing surface")
            self._profile_ax.tick_params(labelbottom=False)
            chart_v.addWidget(self._profile_canvas, 1)

            self.cursor_label = QLabel(
                "Move the cursor over the chart to read chainage / elevation / gradient")
            self.cursor_label.setStyleSheet("font-family: monospace;")
            chart_v.addWidget(self.cursor_label)

            self._cursor_cid = self._profile_canvas.mpl_connect(
                "motion_notify_event", self._on_profile_hover)
            self._press_cid = self._profile_canvas.mpl_connect(
                "button_press_event", self._on_profile_press)
            self._release_cid = self._profile_canvas.mpl_connect(
                "button_release_event", self._on_profile_release)
        except ImportError:
            self.btn_profile.setEnabled(False)
            chart_v.addWidget(QLabel(
                "matplotlib is not available in this QGIS Python environment - "
                "the profile chart can't be drawn. Install matplotlib for QGIS's "
                "Python (OSGeo4W Shell: python -m pip install matplotlib) to "
                "enable this tab."))

        splitter.addWidget(chart_widget)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([300, 900])

        self.table_interval_combo.currentTextChanged.connect(self._on_band_interval_changed)

        return w

    # ------------------------------------------------------------------
    # Profile generation (gap-aware: breaks/skips wherever the surface has
    # no data, rather than bridging straight across the gap)
    # ------------------------------------------------------------------
    def _generate_profile(self):
        align_layer = self.vert_align_combo.currentLayer()
        surface_layer = self.surface_combo.currentLayer()
        if align_layer is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Select an alignment line layer to profile.")
            return
        if surface_layer is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Select an existing surface (Setting tab) "
                                 "to sample elevations from.")
            return

        feats = list(align_layer.getFeatures())
        if not feats:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "The selected alignment layer has no features.")
            return

        try:
            geom = qctcore.alignment_layer_to_single_geometry(align_layer, feats)
            geom = qctcore.geometry_to_project_crs(geom, align_layer)
        except Exception as e:
            self._show_error("QCT Road Corridor",
                              f"Could not read the alignment geometry: {e}")
            return

        try:
            segments, n_missing, n_total = qctcore.sample_surface_along_geometry(
                geom, surface_layer, self.spin_vert_interval.value())
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Corridor", str(e))
            return

        if not segments:
            QMessageBox.warning(
                self, "QCT Road Corridor",
                "No valid elevation samples found - the alignment may not "
                "overlap the selected surface, or the surface has nodata "
                "along its full length.")
            return

        if n_missing:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor",
                f"{n_missing} of {n_total} sample points had no surface "
                f"data and were excluded ({len(segments)} covered section"
                f"{'s' if len(segments) != 1 else ''} plotted).",
                level=Qgis.Warning, duration=6)

        self._profile_geom = geom
        self._design_result = None
        self.btn_design_profile.setEnabled(True)
        self.btn_export_gpkg.setEnabled(False)
        self.btn_export_dxf.setEnabled(False)
        self.btn_add_design_layer.setEnabled(False)
        self.btn_export_excel.setEnabled(True)
        self._plot_profile(segments, align_layer.name())

    # ------------------------------------------------------------------
    # Design profile
    # ------------------------------------------------------------------
    def _create_design_profile(self):
        if not self._profile_segments:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Generate the existing-surface profile first.")
            return

        # Design against the longest covered run; a genuinely gapped
        # alignment would need separate designs per run, which isn't
        # supported yet - flagged clearly rather than silently guessed.
        segments = sorted(self._profile_segments, key=len, reverse=True)
        chain = [c for c, e in segments[0]]
        elev = [e for c, e in segments[0]]
        if len(segments) > 1:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor",
                f"Alignment has {len(segments)} separate covered sections - "
                f"the design profile was fitted to the longest one only "
                f"({chain[0]:.0f}-{chain[-1]:.0f} m).",
                level=Qgis.Warning, duration=8)

        min_offset = self.spin_min_offset.value()
        max_offset = self.spin_max_offset.value()
        if min_offset > 0 or max_offset < 0 or min_offset > max_offset:
            QMessageBox.warning(
                self, "QCT Road Corridor",
                "Min vertical offset must be <= 0, max vertical offset must "
                "be >= 0, and min must not exceed max.")
            return
        if self.spin_min_slope.value() > self.spin_max_slope.value():
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Min grade must not exceed max grade.")
            return

        from .core.vertical_alignment import build_design_profile
        try:
            result = build_design_profile(
                chain, elev,
                min_offset=min_offset, max_offset=max_offset,
                max_grade=self.spin_max_slope.value(),
                min_grade=self.spin_min_slope.value(),
                k_crest_min=self.spin_k_crest_min.value(),
                k_crest_max=self.spin_k_crest_max.value(),
                k_sag_min=self.spin_k_sag_min.value(),
                k_sag_max=self.spin_k_sag_max.value(),
                min_vpi_spacing=self.spin_min_vpi_spacing.value(),
                sample_interval=self.spin_vert_interval.value(),
            )
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Design profile generation failed: {e}")
            return

        self._design_result = result
        self._design_vpis = list(result.vpis)
        self._design_ground_chain = chain
        self._design_ground_elev = elev
        self._design_vpis_undo = None
        self.btn_export_gpkg.setEnabled(True)
        self.btn_export_dxf.setEnabled(True)
        self.btn_add_design_layer.setEnabled(True)
        self.btn_undo_edit.setEnabled(False)
        self._redraw_chart()

        if result.breach_ranges:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor",
                f"Design profile marked in red where it exceeds the offset "
                f"envelope ({len(result.breach_ranges)} section(s)) - see chart.",
                level=Qgis.Warning, duration=8)
        elif result.warnings:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor",
                f"Design profile created with {len(result.warnings)} warning(s) "
                f"- see message log.", level=Qgis.Warning, duration=8)
        else:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor", "Design profile created.",
                level=Qgis.Success, duration=5)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def _export_design_line(self, driver_name):
        if self._design_result is None or self._profile_geom is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Create a design profile first.")
            return

        if driver_name == "GPKG":
            filepath, _ = QFileDialog.getSaveFileName(
                self, "Export design line as GeoPackage", "", "GeoPackage (*.gpkg)")
        else:
            filepath, _ = QFileDialog.getSaveFileName(
                self, "Export design line as DXF", "", "AutoCAD DXF (*.dxf)")
        if not filepath:
            return

        try:
            geom3d = qctcore.build_design_3d_geometry(self._design_result, self._profile_geom)
            crs = QgsProject.instance().crs()
            qctcore.export_line_geometry(geom3d, crs, filepath, driver_name,
                                          layer_name="design_line")
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Export failed: {e}")
            return

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Design line exported to {filepath}",
            level=Qgis.Success, duration=6)

    def _add_design_line_to_map(self):
        if self._design_result is None or self._profile_geom is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Create a design profile first.")
            return
        try:
            geom3d = qctcore.build_design_3d_geometry(self._design_result, self._profile_geom)
            crs = QgsProject.instance().crs()
            layer = QgsVectorLayer(f"LineStringZ?crs={crs.authid()}",
                                    "QCT Design Profile (3D)", "memory")
            prov = layer.dataProvider()
            prov.addAttributes([QgsField("name", QVariant.String)])
            layer.updateFields()
            feat = QgsFeature(layer.fields())
            feat.setGeometry(geom3d)
            feat.setAttributes(["design profile"])
            prov.addFeature(feat)
            layer.updateExtents()
            QgsProject.instance().addMapLayer(layer)
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Could not add the design line: {e}")
            return

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor",
            "Design line added to the map as 'QCT Design Profile (3D)' - "
            "pick it as the Corridor tab's design profile layer.",
            level=Qgis.Success, duration=6)

    def _export_profile_table_excel(self):
        if not self._profile_segments:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Generate the existing-surface profile first.")
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export profile table", "", "Excel Workbook (*.xlsx)")
        if not filepath:
            return

        design = self._design_result
        headers = ["Chainage (m)", "Ground elevation (m)", "Ground grade (%)"]
        if design is not None and design.chainages:
            headers += ["Design elevation (m)", "Design grade (%)", "Cut(-)/Fill(+) (m)"]

        rows = self._collect_band_rows()

        chart_image_path = None
        tmp_dir = None
        if self._profile_figure is not None:
            try:
                import tempfile
                tmp_dir = tempfile.mkdtemp(prefix="qct_road_corridor_")
                chart_image_path = os.path.join(tmp_dir, "profile_chart.png")
                self._profile_figure.savefig(chart_image_path, dpi=150,
                                              bbox_inches="tight")
            except Exception:
                chart_image_path = None  # chart embedding is best-effort

        try:
            qctcore.export_profile_table_excel(rows, headers, filepath,
                                                chart_image_path=chart_image_path)
        except ImportError as e:
            QMessageBox.critical(self, "QCT Road Corridor", str(e))
            return
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Export failed: {e}")
            return
        finally:
            if chart_image_path and os.path.isfile(chart_image_path):
                try:
                    os.remove(chart_image_path)
                    os.rmdir(tmp_dir)
                except OSError:
                    pass

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Profile table exported to {filepath}",
            level=Qgis.Success, duration=6)
    # ------------------------------------------------------------------
    # Chart drawing: profile (top) + aligned chainage/elevation/grade band
    # (bottom), sharing the x-axis so every column lines up with the graph.
    # Sections where the design profile breaches the offset envelope are
    # shaded red on both the chart and the band.
    # ------------------------------------------------------------------
    def _plot_profile(self, segments, align_name):
        if self._profile_ax is None:
            return
        self._profile_segments = segments
        self._align_name = align_name
        self._redraw_chart()

    def _redraw_chart(self, idle=False):
        if self._profile_ax is None or not self._profile_segments:
            return
        ax = self._profile_ax
        ax.clear()
        ax.tick_params(labelbottom=False)

        all_elev = [e for seg in self._profile_segments for c, e in seg]
        for seg in self._profile_segments:
            chs = [c for c, e in seg]
            els = [e for c, e in seg]
            ax.plot(chs, els, color="#8B4513", linewidth=1.5)
            floor = min(all_elev) - max(1.0, (max(all_elev) - min(all_elev)) * 0.1)
            ax.fill_between(chs, els, floor, color="navajowhite", alpha=0.4)

        design = self._design_result
        if design is not None and design.chainages:
            ax.plot(design.chainages, design.elevations, color="crimson",
                     linewidth=1.8, label="Design profile")
            for start, end in design.breach_ranges:
                ax.axvspan(start, end, color="red", alpha=0.15)
            if design.breach_ranges:
                ax.plot([], [], color="red", alpha=0.4, linewidth=8,
                        label="Exceeds offset limit")
            ax.legend(loc="upper right", fontsize=8, framealpha=0.85)

            elev_span = max(all_elev + design.elevations) - min(all_elev + design.elevations)
            self._annotate_design_profile(ax, design, elev_span)

        ax.set_ylabel("Elevation (m)")
        ax.set_title(f"Longitudinal profile - {getattr(self, '_align_name', '')}")
        ax.grid(True, linewidth=0.3, alpha=0.6)

        all_chain = [c for seg in self._profile_segments for c, e in seg]
        chainage_span = max(all_chain) - min(all_chain) if all_chain else 1.0
        full_elev_span = (max(all_elev + design.elevations) - min(all_elev + design.elevations)
                           if design is not None and design.chainages
                           else max(all_elev) - min(all_elev))
        h_scale, v_scale, ve = self._compute_a3_scale(chainage_span, full_elev_span)
        ax.text(0.995, 1.03, f"A3   Scale H 1:{h_scale:.0f}   V 1:{v_scale:.0f}   "
                              f"(V.E. {ve:.1f}x)",
                transform=ax.transAxes, fontsize=7, ha="right", va="bottom", color="dimgray")

        if getattr(self, "chk_lock_profile_scale", None) is not None and \
           self.chk_lock_profile_scale.isChecked():
            manual_h = max(1.0, self.spin_profile_h_scale.value())
            manual_v = max(1.0, self.spin_profile_v_scale.value())
            # adjustable='datalim' stretches the visible data range to fill
            # the axes box at the requested ratio, instead of 'box' which
            # shrinks the box itself and can letterbox/leave blank margins -
            # the chart always fills the viewport, at the cost of not being
            # a pixel-exact print scale (that's what the A3 scale text above
            # is for, when an exact scale is actually needed).
            ax.set_aspect(manual_h / manual_v, adjustable="datalim")
        else:
            ax.set_aspect("auto")
            ax.relim()
            ax.autoscale_view()

        self._draw_band()

        self._cursor_artists = []
        if idle:
            # Skip tight_layout() while actively dragging - it's the
            # expensive part and causes a visible layout jump on every
            # mouse-move; only do the full relayout once the drag ends.
            self._profile_canvas.draw_idle()
        else:
            self._profile_figure.tight_layout()
            self._profile_canvas.draw()

    def _compute_a3_scale(self, chainage_span, elev_span):
        """Picks the smallest standard engineering plan scale (1:100, 1:200,
        1:500, ...) that fits the profile's chainage/elevation extent onto
        an A3 landscape sheet, after allowing for margins and the fact the
        profile axis only occupies part of the figure's height (the band
        takes the rest). Returns (h_scale, v_scale, vertical_exaggeration)."""
        page_w_mm, page_h_mm, margin_mm = 420.0, 297.0, 15.0
        usable_w_mm = page_w_mm - 2 * margin_mm
        usable_h_mm = page_h_mm - 2 * margin_mm
        profile_h_frac = 4.0 / (4.0 + 1.6)  # matches the gridspec height_ratios
        usable_profile_h_mm = usable_h_mm * profile_h_frac

        nice_scales = [50, 100, 200, 250, 500, 750, 1000, 1250, 1500, 2000,
                       2500, 5000, 7500, 10000, 20000, 25000, 50000]

        def nice(raw):
            for s in nice_scales:
                if s >= raw:
                    return s
            return nice_scales[-1]

        h_raw = (max(chainage_span, 1e-6) * 1000.0) / usable_w_mm
        v_raw = (max(elev_span, 1e-6) * 1000.0) / usable_profile_h_mm
        h_scale = nice(h_raw)
        v_scale = nice(v_raw)
        return h_scale, v_scale, h_scale / v_scale

    def _annotate_design_profile(self, ax, design, elev_span):
        """Adds PVI chainage/RL callouts, per-tangent grade% labels, VC/A.D./K
        labels per curve, and high/low-point markers - inspired by the
        typical Civil3D long-section sheet layout (PVI circles + rotated
        CH/RL labels, grade% on each straight run, VC/K text under each
        curve, triangle markers at genuine crest/sag turning points)."""
        offset = max(0.3, elev_span * 0.07)
        curve_by_vpi = {c.vpi_index: c for c in design.curves if c.length > 0}

        # --- PVI markers + CH/RL labels ---
        for vpi in design.vpis:
            ax.plot(vpi.chainage, vpi.elevation, "o", color="navy",
                     markersize=4, markerfacecolor="white", zorder=5)
            label_y = vpi.elevation + offset
            ax.plot([vpi.chainage, vpi.chainage], [vpi.elevation, label_y],
                     color="navy", linewidth=0.6, zorder=4)
            ax.text(vpi.chainage, label_y, f"CH {vpi.chainage:.2f}  RL {vpi.elevation:.2f}",
                     rotation=90, fontsize=6, color="navy", ha="left", va="bottom")

        # --- Grade % label on each straight tangent run (between curves) ---
        for i in range(len(design.vpis) - 1):
            v0, v1 = design.vpis[i], design.vpis[i + 1]
            run = v1.chainage - v0.chainage
            if run <= 0:
                continue
            grade = (v1.elevation - v0.elevation) / run * 100.0
            start_x = v0.chainage + (curve_by_vpi[i].length / 2.0 if i in curve_by_vpi else 0.0)
            end_x = v1.chainage - (curve_by_vpi[i + 1].length / 2.0
                                    if (i + 1) in curve_by_vpi else 0.0)
            mid_x = (start_x + end_x) / 2.0 if end_x > start_x else (v0.chainage + v1.chainage) / 2.0
            mid_x = min(max(mid_x, design.chainages[0]), design.chainages[-1])
            mid_y = float(np.interp(mid_x, design.chainages, design.elevations))
            ax.text(mid_x, mid_y + offset * 0.35, f"{grade:.1f}%", fontsize=7,
                     color="dimgray", ha="center", va="bottom")

        # --- VC / A.D. / K label and high-low point marker per curve ---
        for c in design.curves:
            vpi = design.vpis[c.vpi_index]

            if c.length <= 0:
                # Completely infeasible - no curve at all fits here (e.g.
                # after a manual edit squeezed this IP too close to its
                # neighbours). Flag it plainly rather than drawing nothing.
                ax.plot(vpi.chainage, vpi.elevation, "X", color="crimson",
                         markersize=10, zorder=7)
                ax.text(vpi.chainage, vpi.elevation - offset * 1.2,
                         "No curve fits\nhere - move IP", fontsize=6, color="crimson",
                         ha="center", va="top",
                         bbox=dict(boxstyle="round,pad=0.2", fc="mistyrose",
                                   ec="crimson", lw=0.6))
                continue

            label = f"VC {c.length:.2f}\nA.D. {c.a_value:.1f}%\nK={c.k:.3f}"
            label_y = vpi.elevation - offset * 1.6
            box_fc, box_ec, text_color = ("white", "gray", "black") if c.ok \
                else ("mistyrose", "crimson", "crimson")
            ax.text(vpi.chainage, label_y, label, fontsize=6, color=text_color,
                     ha="center", va="top",
                     bbox=dict(boxstyle="round,pad=0.2", fc=box_fc, ec=box_ec, lw=0.5))

            if abs(c.a_value) > 1e-6:
                x_turn = -c.grade_in * c.length / c.a_value
                # Small margin excludes degenerate cases where the turning
                # point falls essentially exactly on BVC/EVC (e.g. an exit
                # grade of ~0%) - that's the curve's end, not a genuine
                # interior crest/sag apex worth marking.
                margin = min(0.5, c.length * 0.02)
                if margin < x_turn < c.length - margin:
                    bvc_chain = vpi.chainage - c.length / 2.0
                    turn_chain = bvc_chain + x_turn
                    turn_elev = float(np.interp(turn_chain, design.chainages, design.elevations))
                    ax.plot(turn_chain, turn_elev, "^", color="#FFB300", markersize=9,
                             markeredgecolor="#8A5A00", zorder=6)

    def _band_interval(self):
        try:
            interval = float(self.table_interval_combo.currentText())
            if interval <= 0:
                raise ValueError
            return interval
        except ValueError:
            return 10.0

    def _band_stations(self):
        """Stations at the chosen interval, per covered segment, always
        including each segment's exact end - the shared basis for both the
        on-chart band and the exported table."""
        interval = self._band_interval()
        stations = []
        for seg in self._profile_segments:
            c0, c1 = seg[0][0], seg[-1][0]
            s = math.ceil(c0 / interval) * interval
            seg_stations = []
            while s <= c1 + 1e-6:
                seg_stations.append(round(s, 3))
                s += interval
            if not seg_stations or abs(seg_stations[-1] - c1) > 1e-6:
                seg_stations.append(round(c1, 3))
            for st in seg_stations:
                stations.append((st, seg))
        return stations

    def _collect_band_rows(self):
        """Builds the plain data rows for the Excel export - same stations
        and values as the on-chart band, so the two always agree."""
        design = self._design_result
        rows = []
        for st, seg in self._band_stations():
            seg_chain = [c for c, e in seg]
            seg_elev = [e for c, e in seg]
            g_elev = float(np.interp(st, seg_chain, seg_elev))
            g_grade = self._local_grade(st, seg_chain, seg_elev)
            row = [st, round(g_elev, 3), round(g_grade, 2)]

            if design is not None and design.chainages and \
               design.chainages[0] - 1e-6 <= st <= design.chainages[-1] + 1e-6:
                d_elev = float(np.interp(st, design.chainages, design.elevations))
                d_grade = self._local_grade(st, design.chainages, design.elevations)
                row += [round(d_elev, 3), round(d_grade, 2), round(d_elev - g_elev, 3)]
            elif design is not None and design.chainages:
                row += ["", "", ""]

            rows.append(row)
        return rows

    @staticmethod
    def _local_grade(x, xs, ys):
        span = xs[-1] - xs[0]
        dx = max(0.5, span * 0.01) if span > 0 else 0.5
        lo = max(xs[0], x - dx)
        hi = min(xs[-1], x + dx)
        if hi <= lo:
            return 0.0
        return (np.interp(hi, xs, ys) - np.interp(lo, xs, ys)) / (hi - lo) * 100.0

    def _draw_band(self):
        band = self._band_ax
        band.clear()
        band.set_xlabel("Chainage (m)")

        design = self._design_result
        row_labels = ["Ground elev (m)", "Grade (%)"]
        if design is not None and design.chainages:
            row_labels += ["Design elev (m)", "Design grade (%)", "Cut(-)/Fill(+) (m)"]
        n_rows = len(row_labels)

        band.set_ylim(n_rows, 0)
        band.set_yticks([r + 0.5 for r in range(n_rows)])
        band.set_yticklabels(row_labels, fontsize=7)
        for r in range(n_rows + 1):
            band.axhline(r, color="gray", linewidth=0.5)

        if design is not None:
            for start, end in design.breach_ranges:
                band.axvspan(start, end, color="red", alpha=0.12)

        from matplotlib.transforms import blended_transform_factory
        trans = blended_transform_factory(band.transData, band.transData)

        stations = self._band_stations()
        design_chain = design.chainages if design is not None else None
        design_elev = design.elevations if design is not None else None

        for st, seg in stations:
            seg_chain = [c for c, e in seg]
            seg_elev = [e for c, e in seg]
            g_elev = float(np.interp(st, seg_chain, seg_elev))
            band.text(st, 0.5, f"{g_elev:.2f}", ha="center", va="center",
                      fontsize=6, rotation=90, transform=trans)

            grade = self._local_grade(st, seg_chain, seg_elev)
            band.text(st, 1.5, f"{grade:.2f}", ha="center", va="center",
                      fontsize=6, rotation=90, transform=trans)

            if design_chain is not None and \
               design_chain[0] - 1e-6 <= st <= design_chain[-1] + 1e-6:
                d_elev = float(np.interp(st, design_chain, design_elev))
                d_grade = self._local_grade(st, design_chain, design_elev)
                cutfill = d_elev - g_elev
                band.text(st, 2.5, f"{d_elev:.2f}", ha="center", va="center",
                          fontsize=6, rotation=90, transform=trans)
                band.text(st, 3.5, f"{d_grade:.2f}", ha="center", va="center",
                          fontsize=6, rotation=90, transform=trans)
                band.text(st, 4.5, f"{cutfill:+.2f}", ha="center", va="center",
                          fontsize=6, rotation=90, transform=trans)

        all_stations = sorted({s for s, _ in stations})
        band.set_xticks(all_stations)
        band.set_xticklabels([f"{s:.0f}" for s in all_stations], rotation=90, fontsize=6)

    def _on_band_interval_changed(self):
        if self._profile_segments:
            self._draw_band()
            self._profile_canvas.draw_idle()

    # ------------------------------------------------------------------
    # Hover readout
    # ------------------------------------------------------------------
    def _find_segment(self, x):
        for seg in self._profile_segments:
            if seg[0][0] - 1e-6 <= x <= seg[-1][0] + 1e-6:
                return seg
        return None

    def _on_profile_hover(self, event):
        if self._profile_ax is None or not self._profile_segments:
            return

        if self._drag_vpi_index is not None:
            self._drag_vpi_live(event)
            return

        for artist in self._cursor_artists:
            artist.remove()
        self._cursor_artists = []

        if event.inaxes not in (self._profile_ax, self._band_ax) or event.xdata is None:
            self.cursor_label.setText(
                "Move the cursor over the chart to read chainage / elevation / gradient")
            self._profile_canvas.draw_idle()
            return

        x = event.xdata
        seg = self._find_segment(x)
        if seg is None:
            self.cursor_label.setText(
                f"Chainage: {x:8.1f} m    (no surface coverage here)")
            self._profile_canvas.draw_idle()
            return

        chain = [c for c, e in seg]
        elev = [e for c, e in seg]
        x = min(max(x, chain[0]), chain[-1])
        y = float(np.interp(x, chain, elev))
        gradient = self._local_grade(x, chain, elev)

        self._cursor_artists.append(
            self._profile_ax.axvline(x, color="royalblue", linewidth=0.8, linestyle="--"))
        self._cursor_artists.append(
            self._profile_ax.plot([x], [y], "o", color="crimson", markersize=6)[0])

        text = f"Chainage: {x:8.1f} m    Elevation: {y:7.2f} m    Gradient: {gradient:6.2f} %"

        design = self._design_result
        if design is not None and design.chainages and \
           design.chainages[0] - 1e-6 <= x <= design.chainages[-1] + 1e-6:
            d_elev = float(np.interp(x, design.chainages, design.elevations))
            d_grade = self._local_grade(x, design.chainages, design.elevations)
            cutfill = d_elev - y
            in_breach = any(a - 1e-6 <= x <= b + 1e-6 for a, b in design.breach_ranges)
            flag = "  [OUT OF LIMIT]" if in_breach else ""
            text += (f"    Design: {d_elev:7.2f} m ({d_grade:.2f}%)    "
                     f"Cut(-)/Fill(+): {cutfill:+.2f} m{flag}")
            self._cursor_artists.append(
                self._profile_ax.plot([x], [d_elev], "o", color="navy", markersize=5)[0])

        self.cursor_label.setText(text)
        self._profile_canvas.draw_idle()

    # ------------------------------------------------------------------
    # Interactive VPI editing: drag to move, double-click to add,
    # right-click to delete. Recomputes curves (via fit_curves_for_vpis,
    # NOT the full auto-fit) after every edit, so the designer's explicit
    # choices are respected rather than silently re-optimised away.
    # ------------------------------------------------------------------
    def _vpi_pixel_pos(self, vpi):
        return self._profile_ax.transData.transform((vpi.chainage, vpi.elevation))

    def _find_nearest_vpi(self, event, tolerance_px=10):
        if not self._design_vpis or event.x is None or event.y is None:
            return None
        best_idx, best_dist = None, tolerance_px + 1
        for i, vpi in enumerate(self._design_vpis):
            px, py = self._vpi_pixel_pos(vpi)
            d = math.hypot(px - event.x, py - event.y)
            if d < best_dist:
                best_dist, best_idx = d, i
        return best_idx if best_dist <= tolerance_px else None

    def _on_profile_press(self, event):
        if self._profile_ax is None or event.inaxes != self._profile_ax:
            return
        if self._design_result is None or not self._design_vpis:
            return

        idx = self._find_nearest_vpi(event)
        if event.button == 1:
            if idx is not None:
                self._push_undo_snapshot()
                self._drag_vpi_index = idx
            elif event.dblclick and event.xdata is not None and event.ydata is not None:
                self._insert_vpi_at(event.xdata, event.ydata)
        elif event.button == 3:
            if idx is not None:
                self._delete_vpi(idx)

    def _on_profile_release(self, event):
        if self._drag_vpi_index is not None:
            self._drag_vpi_index = None
            self._recompute_design_from_vpis()

    def _drag_vpi_live(self, event):
        if event.inaxes != self._profile_ax or event.xdata is None or event.ydata is None:
            return
        idx = self._drag_vpi_index
        vpis = self._design_vpis
        x, y = event.xdata, event.ydata

        if 0 < idx < len(vpis) - 1:
            lo = vpis[idx - 1].chainage + 0.5
            hi = vpis[idx + 1].chainage - 0.5
            x = min(max(x, lo), hi) if hi > lo else vpis[idx].chainage
        else:
            # Endpoints stay pinned to the alignment's start/end chainage -
            # only their elevation is draggable.
            x = vpis[idx].chainage

        from .core.vertical_alignment import VPI
        vpis[idx] = VPI(x, y)
        self._recompute_design_from_vpis(idle=True)

    def _insert_vpi_at(self, x, y):
        vpis = self._design_vpis
        if x <= vpis[0].chainage + 1.0 or x >= vpis[-1].chainage - 1.0:
            return  # too close to the alignment's own start/end
        for i in range(len(vpis) - 1):
            if vpis[i].chainage < x < vpis[i + 1].chainage:
                if x - vpis[i].chainage < 1.0 or vpis[i + 1].chainage - x < 1.0:
                    return  # too close to a neighbouring IP - ignore
                self._push_undo_snapshot()
                from .core.vertical_alignment import VPI
                vpis.insert(i + 1, VPI(x, y))
                self._recompute_design_from_vpis()
                self.iface.messageBar().pushMessage(
                    "QCT Road Corridor", f"Added IP at chainage {x:.1f} m.",
                    level=Qgis.Info, duration=4)
                return

    def _delete_vpi(self, idx):
        if idx == 0 or idx == len(self._design_vpis) - 1:
            self.iface.messageBar().pushMessage(
                "QCT Road Corridor",
                "Can't delete the first/last IP - it's the alignment's start/end.",
                level=Qgis.Warning, duration=4)
            return
        self._push_undo_snapshot()
        removed = self._design_vpis.pop(idx)
        self._recompute_design_from_vpis()
        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Deleted IP at chainage {removed.chainage:.1f} m.",
            level=Qgis.Info, duration=4)

    def _push_undo_snapshot(self):
        from .core.vertical_alignment import VPI
        self._design_vpis_undo = [VPI(v.chainage, v.elevation) for v in self._design_vpis]
        self.btn_undo_edit.setEnabled(True)

    def _undo_last_vpi_edit(self):
        if self._design_vpis_undo is None:
            QMessageBox.information(self, "QCT Road Corridor", "Nothing to undo.")
            return
        self._design_vpis = self._design_vpis_undo
        self._design_vpis_undo = None
        self.btn_undo_edit.setEnabled(False)
        self._recompute_design_from_vpis()

    def _recompute_design_from_vpis(self, idle=False):
        from .core.vertical_alignment import fit_curves_for_vpis
        try:
            result = fit_curves_for_vpis(
                self._design_vpis,
                k_crest_min=self.spin_k_crest_min.value(),
                k_crest_max=self.spin_k_crest_max.value(),
                k_sag_min=self.spin_k_sag_min.value(),
                k_sag_max=self.spin_k_sag_max.value(),
                min_grade=self.spin_min_slope.value(),
                sample_interval=self.spin_vert_interval.value(),
                chain=self._design_ground_chain, elev=self._design_ground_elev,
                min_offset=self.spin_min_offset.value(),
                max_offset=self.spin_max_offset.value(),
            )
        except ValueError:
            return  # e.g. a drag briefly crossed a neighbour - ignore, next move recovers
        self._design_result = result
        self._redraw_chart(idle=idle)

    # ------------------------------------------------------------------
    # Corridor tab: cross-section template applied at stations along a
    # design profile layer, daylighted (cut or fill, whichever the target
    # surface calls for) against a target surface.
    # ------------------------------------------------------------------
    def _build_corridor_tab(self):
        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Horizontal)
        outer.addWidget(splitter)

        # ---- Left: controls, scrollable ----
        controls = QWidget()
        v = QVBoxLayout(controls)

        form_box = QGroupBox("Corridor inputs")
        form = QFormLayout(form_box)

        self.corridor_design_combo = QgsMapLayerComboBox()
        self.corridor_design_combo.setFilters(QgsMapLayerProxyModel.LineLayer)
        form.addRow("Design profile layer (3D):", self.corridor_design_combo)

        self.corridor_surface_combo = QgsMapLayerComboBox()
        self.corridor_surface_combo.setFilters(QgsMapLayerProxyModel.RasterLayer)
        form.addRow("Target surface:", self.corridor_surface_combo)

        self.spin_corridor_frequency = QDoubleSpinBox()
        self.spin_corridor_frequency.setRange(1.0, 1000.0)
        self.spin_corridor_frequency.setValue(20.0)
        self.spin_corridor_frequency.setSuffix(" m")
        form.addRow("Frequency:", self.spin_corridor_frequency)

        self.spin_corridor_max_catch = QDoubleSpinBox()
        self.spin_corridor_max_catch.setRange(1.0, 500.0)
        self.spin_corridor_max_catch.setValue(30.0)
        self.spin_corridor_max_catch.setSuffix(" m")
        self.spin_corridor_max_catch.setToolTip(
            "Maximum search distance for a cut/fill slope to catch the "
            "target surface, before giving up and flagging a warning.")
        form.addRow("Max catch search distance:", self.spin_corridor_max_catch)

        v.addWidget(form_box)

        # --- Chart scale (H and V adjusted separately) ---
        from qgis.PyQt.QtWidgets import QCheckBox
        cs_scale_box = QGroupBox("Cross-section chart scale")
        cs_scale_form = QFormLayout(cs_scale_box)

        self.chk_lock_cs_scale = QCheckBox("Lock to manual H/V scale (unchecked = auto-fit)")
        self.chk_lock_cs_scale.stateChanged.connect(lambda _: self._redraw_corridor_grid())
        cs_scale_form.addRow(self.chk_lock_cs_scale)

        self.spin_cs_h_scale = QDoubleSpinBox()
        self.spin_cs_h_scale.setRange(1.0, 5000.0)
        self.spin_cs_h_scale.setValue(100.0)
        self.spin_cs_h_scale.setDecimals(0)
        self.spin_cs_h_scale.valueChanged.connect(lambda _: self._redraw_corridor_grid())
        cs_scale_form.addRow("H scale  1 :", self.spin_cs_h_scale)

        self.spin_cs_v_scale = QDoubleSpinBox()
        self.spin_cs_v_scale.setRange(1.0, 5000.0)
        self.spin_cs_v_scale.setValue(50.0)
        self.spin_cs_v_scale.setDecimals(0)
        self.spin_cs_v_scale.valueChanged.connect(lambda _: self._redraw_corridor_grid())
        cs_scale_form.addRow("V scale  1 :", self.spin_cs_v_scale)

        v.addWidget(cs_scale_box)

        # --- Cross-section template ---
        template_box = QGroupBox(
            "Cross-section template - resolved outward from one SL=0, "
            "H=0 centreline row. H (Horizontal offset) and V (Vertical "
            "offset) here are relative to that centreline (+R/-L, TOP "
            "surface).")
        template_v = QVBoxLayout(template_box)

        self.corridor_template_table = QTableWidget(0, 6)
        self.corridor_template_table.setHorizontalHeaderLabels(
            ["H", "V", "Grade (1:N)", "SL", "Thickness", "Description"])
        self.corridor_template_table.itemChanged.connect(self._on_template_changed)
        template_v.addWidget(self.corridor_template_table)

        template_help = QLabel(
            "H = Horizontal offset, V = Vertical offset. SL: 0=Point "
            "(H,V required, fixed coordinate; Grade ignored), 1=Slope - "
            "ONE fixed direction from Grade's sign, 2=Auto-Slope - "
            "BIDIRECTIONAL, direction auto-detected per station by "
            "comparing the starting point to the target surface (above "
            "it -> down, below -> up). For both Slope and Auto-Slope: "
            "H,V blank/0 -> project until the target surface is crossed; "
            "H and/or V > 0 -> stop at whichever of {H, V, target "
            "surface} is reached first (the surface is always active, "
            "not only when H/V are both blank). Thickness must be 0 for "
            "Auto-Slope. Grade sign (Slope only): >0 fixed UP 1:N, <0 "
            "fixed DOWN 1:|N| - always the designer's choice. Requires "
            "exactly one SL=0 row with H=0 (the centreline); rows "
            "before/after it resolve outward as the left/right side.")
        template_help.setWordWrap(True)
        template_help.setStyleSheet("color: gray; font-size: 10px;")
        template_v.addWidget(template_help)

        template_btn_row = QHBoxLayout()
        btn_add_row = QPushButton("Add row")
        btn_add_row.clicked.connect(self._add_template_row)
        template_btn_row.addWidget(btn_add_row)
        btn_remove_row = QPushButton("Remove selected row")
        btn_remove_row.clicked.connect(self._remove_template_row)
        template_btn_row.addWidget(btn_remove_row)
        template_v.addLayout(template_btn_row)

        csv_row = QHBoxLayout()
        btn_import_csv = QPushButton("Import CSV")
        btn_import_csv.clicked.connect(self._import_template_csv)
        csv_row.addWidget(btn_import_csv)
        btn_export_csv = QPushButton("Export CSV")
        btn_export_csv.clicked.connect(self._export_template_csv)
        csv_row.addWidget(btn_export_csv)
        template_v.addLayout(csv_row)

        # --- Quick scratch preview: the template shape alone, no target
        # surface or daylighting needed - updates live as the table is edited.
        self._scratch_canvas = None
        self._scratch_ax = None
        try:
            from matplotlib.figure import Figure
            try:
                from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
            except ImportError:
                from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
            self._scratch_figure = Figure(figsize=(4, 2.2))
            self._scratch_canvas = FigureCanvas(self._scratch_figure)
            self._scratch_canvas.setMinimumHeight(160)
            self._scratch_ax = self._scratch_figure.add_subplot(111)
            template_v.addWidget(self._scratch_canvas)
        except ImportError:
            pass

        v.addWidget(template_box)

        self.btn_generate_corridor = QPushButton("Generate cross sections")
        self.btn_generate_corridor.clicked.connect(self._generate_corridor_sections)
        v.addWidget(self.btn_generate_corridor)

        self.corridor_status_label = QLabel("")
        self.corridor_status_label.setWordWrap(True)
        v.addWidget(self.corridor_status_label)

        # --- TIN + design surface ---
        surface_box = QGroupBox("Design TIN + surface")
        surface_box_v = QVBoxLayout(surface_box)

        surface_form = QFormLayout()
        surface_box_v.addLayout(surface_form)

        self.spin_tin_max_edge = QDoubleSpinBox()
        self.spin_tin_max_edge.setRange(1.0, 2000.0)
        self.spin_tin_max_edge.setValue(30.0)
        self.spin_tin_max_edge.setSuffix(" m")
        self.spin_tin_max_edge.setToolTip(
            "Triangles with any edge longer than this are dropped - stops "
            "Delaunay from bridging across gaps between separate stations. "
            "A little more than the station frequency is usually right.")
        surface_form.addRow("Max triangle edge:", self.spin_tin_max_edge)

        self.spin_surface_pixel_size = QDoubleSpinBox()
        self.spin_surface_pixel_size.setRange(0.05, 50.0)
        self.spin_surface_pixel_size.setValue(1.0)
        self.spin_surface_pixel_size.setSuffix(" m")
        surface_form.addRow("Surface raster pixel size:", self.spin_surface_pixel_size)

        self.btn_build_tin = QPushButton("Build TIN layer")
        self.btn_build_tin.clicked.connect(self._build_corridor_tin)
        self.btn_build_tin.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_tin)

        self.btn_build_surface = QPushButton("Build design surface (raster)")
        self.btn_build_surface.clicked.connect(self._build_corridor_surface)
        self.btn_build_surface.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_surface)

        self.btn_build_subgrade_tin = QPushButton("Build subgrade TIN layer")
        self.btn_build_subgrade_tin.setToolTip(
            "Needs template rows with Thickness > 0.")
        self.btn_build_subgrade_tin.clicked.connect(
            lambda: self._build_corridor_tin(subgrade=True))
        self.btn_build_subgrade_tin.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_subgrade_tin)

        self.btn_build_subgrade_surface = QPushButton("Build subgrade surface (raster)")
        self.btn_build_subgrade_surface.setToolTip(
            "Needs template rows with Thickness > 0.")
        self.btn_build_subgrade_surface.clicked.connect(
            lambda: self._build_corridor_surface(subgrade=True))
        self.btn_build_subgrade_surface.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_subgrade_surface)

        v.addWidget(surface_box)


        # --- Cross-section profile export ---
        export_box = QGroupBox("Cross-section profiles")
        export_v = QVBoxLayout(export_box)
        self.btn_export_section_pdf = QPushButton("Export all cross-section profiles (PDF)")
        self.btn_export_section_pdf.clicked.connect(self._export_cross_section_pdf)
        self.btn_export_section_pdf.setEnabled(False)
        export_v.addWidget(self.btn_export_section_pdf)

        self.btn_export_road_strings = QPushButton("Export road string lines")
        self.btn_export_road_strings.setToolTip(
            "One continuous 3D line per template row (e.g. 'pavement edge "
            "left') running the length of the corridor, instead of per-"
            "station cross-sections.")
        self.btn_export_road_strings.clicked.connect(self._export_road_strings)
        self.btn_export_road_strings.setEnabled(False)
        export_v.addWidget(self.btn_export_road_strings)

        v.addWidget(export_box)

        v.addStretch(1)

        self._populate_default_template()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(controls)
        scroll.setMinimumWidth(220)
        # No maximum width - see the Vertical Alignment tab's splitter for why.
        splitter.addWidget(scroll)

        # ---- Right: cross-section profile viewer ----
        chart_widget = QWidget()
        chart_v = QVBoxLayout(chart_widget)
        chart_v.setContentsMargins(4, 4, 4, 4)

        picker_row = QHBoxLayout()
        picker_row.addWidget(QLabel("Sections per view:"))
        self.corridor_per_view_combo = QComboBox()
        self.corridor_per_view_combo.addItems(["1", "2", "4", "8"])
        self.corridor_per_view_combo.setCurrentText("4")
        self.corridor_per_view_combo.currentTextChanged.connect(self._on_corridor_per_view_changed)
        picker_row.addWidget(self.corridor_per_view_combo)

        self.btn_corridor_prev_page = QPushButton("< Prev")
        self.btn_corridor_prev_page.clicked.connect(self._corridor_prev_page)
        picker_row.addWidget(self.btn_corridor_prev_page)

        self.corridor_page_label = QLabel("")
        picker_row.addWidget(self.corridor_page_label)

        self.btn_corridor_next_page = QPushButton("Next >")
        self.btn_corridor_next_page.clicked.connect(self._corridor_next_page)
        picker_row.addWidget(self.btn_corridor_next_page)

        picker_row.addStretch(1)
        picker_row.addWidget(QLabel("Jump to station:"))
        self.corridor_station_combo = QComboBox()
        self.corridor_station_combo.currentIndexChanged.connect(self._on_corridor_station_jump)
        picker_row.addWidget(self.corridor_station_combo)
        chart_v.addLayout(picker_row)

        self._corridor_canvas = None
        self._corridor_figure = None
        self._corridor_axes = []
        self._corridor_sections = []
        self._corridor_sampler = None
        self._corridor_template = None
        self._corridor_page_index = 0
        try:
            from matplotlib.figure import Figure
            try:
                from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
            except ImportError:
                from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
            self._corridor_figure = Figure(figsize=(9, 6))
            self._corridor_canvas = FigureCanvas(self._corridor_figure)
            self._corridor_canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
            self._corridor_canvas.setMinimumSize(300, 250)
            chart_v.addWidget(self._corridor_canvas, 1)
        except ImportError:
            chart_v.addWidget(QLabel(
                "matplotlib is not available - cross-section profile charts "
                "can't be drawn, but layer/TIN/surface generation still works."))

        splitter.addWidget(chart_widget)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([320, 900])

        return w

    def _populate_default_template(self):
        # A realistic example demonstrating all three row types: SL=2
        # auto-slope daylight at both edges, SL=0 fixed points for the
        # pavement/shoulder/centreline. Edit the rows or import your own
        # CSV to match your real design.
        # (h, v, grade, sl, thickness, description)
        rows = [
            (None, None, 2.0, 2, 0.0, "Daylight L (fixed down 1:2 to surface)"),
            (-4.0, -0.34, None, 0, 0.15, "Pavement edge L"),
            (-3.0, -0.09, None, 0, 0.0, "Shoulder L"),
            (0.0, 0.0, None, 0, 0.20, "Centreline"),
            (3.0, -0.09, None, 0, 0.0, "Shoulder R"),
            (4.0, -0.34, None, 0, 0.15, "Pavement edge R"),
            (None, None, -2.0, 2, 0.0, "Daylight R (fixed up 1:2 to surface)"),
        ]
        self._set_template_rows(rows)

    def _set_template_rows(self, rows):
        self.corridor_template_table.blockSignals(True)
        self.corridor_template_table.setRowCount(len(rows))
        for i, (h, v, grade, sl, thickness, desc) in enumerate(rows):
            h_text = "" if h is None else str(h)
            v_text = "" if v is None else str(v)
            grade_text = "" if grade is None else str(grade)
            self.corridor_template_table.setItem(i, 0, QTableWidgetItem(h_text))
            self.corridor_template_table.setItem(i, 1, QTableWidgetItem(v_text))
            self.corridor_template_table.setItem(i, 2, QTableWidgetItem(grade_text))
            self.corridor_template_table.setItem(i, 3, QTableWidgetItem(str(int(sl))))
            self.corridor_template_table.setItem(i, 4, QTableWidgetItem(str(thickness)))
            self.corridor_template_table.setItem(i, 5, QTableWidgetItem(str(desc)))
        self.corridor_template_table.blockSignals(False)
        self._update_scratch_preview()

    def _add_template_row(self):
        r = self.corridor_template_table.rowCount()
        self.corridor_template_table.insertRow(r)
        defaults = ["0", "0", "", "0", "0", ""]
        for c, val in enumerate(defaults):
            self.corridor_template_table.setItem(r, c, QTableWidgetItem(val))

    def _remove_template_row(self):
        r = self.corridor_template_table.currentRow()
        if r >= 0:
            self.corridor_template_table.removeRow(r)
        self._update_scratch_preview()

    def _on_template_changed(self, item):
        # Reinforce "SL=2 ignores H and V" in the UI itself, not just in
        # computation - clear those cells so it's visually obvious they
        # don't apply, the moment a row is set to Auto-Slope.
        if item is not None and item.column() == 3:
            row = item.row()
            try:
                sl = int(float(item.text() or 0))
            except ValueError:
                sl = None
            if sl == 2:
                self.corridor_template_table.blockSignals(True)
                for col in (0, 1):
                    cell = self.corridor_template_table.item(row, col)
                    if cell is not None and cell.text().strip() != "":
                        cell.setText("")
                self.corridor_template_table.blockSignals(False)
        self._update_scratch_preview()

    def _read_template_rows(self):
        """Returns list of (h, v, grade, sl, thickness, description) read
        straight from the table widget, for both engine use and CSV
        export. H, V and Grade: a blank cell -> None throughout - which
        fields are actually required depends on SL (0=Point needs H and
        V; 1=Slope needs Grade, H/V optional limits; 2=Auto-Slope needs
        only Grade) and is validated by the cross-section engine itself,
        not here."""
        rows = []
        for r in range(self.corridor_template_table.rowCount()):
            def cell(c, default=""):
                item = self.corridor_template_table.item(r, c)
                return item.text() if item is not None else default

            h_text, v_text, grade_text = cell(0).strip(), cell(1).strip(), cell(2).strip()
            sl_text = cell(3, "0").strip()
            if not h_text and not v_text and not grade_text and not sl_text:
                continue

            def parse_or_none(text, label):
                if text == "":
                    return None
                try:
                    return float(text)
                except ValueError:
                    raise ValueError(f"Row {r + 1}: {label} must be a number, or blank.")

            h = parse_or_none(h_text, "H")
            v = parse_or_none(v_text, "V")
            grade = parse_or_none(grade_text, "Grade")

            try:
                sl = int(float(sl_text or 0))
            except ValueError:
                raise ValueError(f"Row {r + 1}: Slope_Type (SL) must be 0, 1 or 2.")
            if sl not in (0, 1, 2):
                raise ValueError(f"Row {r + 1}: Slope_Type (SL) must be 0, 1 or 2, got {sl}.")

            try:
                thickness = float(cell(4, "0") or 0.0)
            except ValueError:
                thickness = 0.0
            description = cell(5, "")
            rows.append((h, v, grade, sl, thickness, description))
        return rows

    def _read_template(self):
        from .core.corridor import TemplatePoint, CrossSectionTemplate
        rows = self._read_template_rows()
        if len(rows) < 2:
            raise ValueError("The template needs at least 2 rows.")
        points = [TemplatePoint(sl=sl, h=h, v=v, grade=grade, thickness=thickness,
                                 description=description)
                  for h, v, grade, sl, thickness, description in rows]
        return CrossSectionTemplate(points=points)

    def _import_template_csv(self):
        filepath, _ = QFileDialog.getOpenFileName(
            self, "Import cross-section template", "", "CSV files (*.csv)")
        if not filepath:
            return
        try:
            rows = qctcore.import_template_csv(filepath)
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Could not import template CSV: {e}")
            return
        self._set_template_rows(rows)
        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Imported {len(rows)} template rows from {filepath}",
            level=Qgis.Success, duration=5)

    def _export_template_csv(self):
        try:
            rows = self._read_template_rows()
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Corridor", str(e))
            return
        if not rows:
            QMessageBox.warning(self, "QCT Road Corridor", "Template is empty.")
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export cross-section template", "", "CSV files (*.csv)")
        if not filepath:
            return
        try:
            qctcore.export_template_csv(rows, filepath)
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Could not export template CSV: {e}")
            return
        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", f"Template exported to {filepath}",
            level=Qgis.Success, duration=5)

    def _update_scratch_preview(self):
        """Quick scratch of the template alone - resolves the same
        SL=0/1/2 dependency chain the real engine uses, radiating outward
        from the centreline. H/V-limited Slope rows resolve exactly (no
        ground data needed for those). Auto-Slope rows always need a
        target surface to auto-detect their direction, and unlimited
        Slope rows need one to find a catch - neither is available here,
        so both are sketched as illustrative dashed segments: Auto-Slope
        as a genuinely bidirectional pair (direction is unknown, not just
        unspecified), Slope as a single line along its fixed Grade sign."""
        if self._scratch_ax is None:
            return
        try:
            rows = self._read_template_rows()
        except ValueError:
            return
        ax = self._scratch_ax
        ax.clear()

        if len(rows) >= 2:
            from .core.corridor import TemplatePoint
            points = [TemplatePoint(sl=sl, h=h, v=v, grade=grade, thickness=thickness,
                                     description=desc)
                      for h, v, grade, sl, thickness, desc in rows]
            center_idx = None
            for i, p in enumerate(points):
                if p.sl == 0 and (p.h is None or abs(p.h) < 1e-9):
                    center_idx = i
                    break

            if center_idx is None:
                ax.text(0.5, 0.5, "Add an SL=0 row with H=0\n(centreline reference)",
                         transform=ax.transAxes, ha="center", va="center",
                         fontsize=8, color="crimson")
            else:
                center_row = points[center_idx]
                center_v = center_row.v if center_row.v is not None else 0.0
                left_rows = list(reversed(points[:center_idx]))
                right_rows = points[center_idx + 1:]

                left_pts, left_extra = self._scratch_resolve_side(left_rows, -1, 0.0, center_v)
                right_pts, right_extra = self._scratch_resolve_side(right_rows, +1, 0.0, center_v)
                chain = (list(reversed(left_pts))
                         + [(0.0, center_v, "point", center_row.thickness)]
                         + right_pts)

                hs = [c[0] for c in chain]
                vs = [c[1] for c in chain]
                for i in range(len(chain) - 1):
                    is_illustrative = (chain[i][2].startswith("illustrative")
                                       or chain[i + 1][2].startswith("illustrative"))
                    style = ":" if is_illustrative else "-"
                    ax.plot(hs[i:i + 2], vs[i:i + 2], color="crimson", linewidth=1.6,
                             linestyle=style)
                ax.plot(hs, vs, "o", color="crimson", markersize=3, zorder=4)

                # Auto-Slope rows: the SECOND (alternate direction) branch,
                # not part of the main chain, drawn as its own dashed line.
                for h0, v0, h1, v1 in left_extra + right_extra:
                    ax.plot([h0, h1], [v0, v1], color="#1565C0", linewidth=1.1,
                             linestyle=(0, (2, 2)), alpha=0.7, zorder=3)

                subgrade_hs, subgrade_vs = [], []
                for h, v, kind, thickness in chain:
                    if kind.startswith("illustrative"):
                        ax.plot(h, v, "o", color="#1565C0", markersize=4, zorder=5)
                    if thickness and thickness > 0:
                        ax.plot([h, h], [v, v - thickness], color="#8B4513",
                                 linewidth=0.8, linestyle=":", alpha=0.7)
                        subgrade_hs.append(h)
                        subgrade_vs.append(v - thickness)
                if len(subgrade_hs) >= 2:
                    ax.plot(subgrade_hs, subgrade_vs, color="#8B4513", linewidth=1.4,
                             marker="s", markersize=3, label="Subgrade", zorder=4)

                ax.axvline(0, color="gray", linewidth=0.5, linestyle=":")
                if subgrade_hs:
                    ax.legend(fontsize=6, loc="best")

        ax.set_xlabel("Horizontal offset (m)", fontsize=7)
        ax.set_ylabel("Vertical offset (m)", fontsize=7)
        ax.set_title("Template scratch (dotted = illustrative, needs real surface)", fontsize=7)
        ax.tick_params(labelsize=6)
        ax.grid(True, linewidth=0.3, alpha=0.5)
        self._scratch_figure.tight_layout()
        self._scratch_canvas.draw()

    @staticmethod
    def _scratch_resolve_side(rows, direction, start_h, start_v):
        """Mirrors core.corridor's H/V-limit-or-surface math exactly (that
        part needs no ground data, so it's fully accurate here too).
        Falls back to an illustrative preview wherever the real engine
        would need to search a target surface: Slope (SL=1, neither H nor
        V given) draws one line along its fixed Grade sign; Auto-Slope
        (SL=2) always draws a genuinely bidirectional pair (returned
        separately in extra_segments) since its direction is auto-detected
        from ground that isn't available here - using the exact H/V-
        derived distance when given, or a fixed preview length when
        blank. Continues the main chain along one arbitrary branch (down)
        purely so any further rows still have somewhere to project from."""
        preview_len = 5.0
        pts = []
        extra_segments = []
        cursor_h, cursor_v = start_h, start_v

        for i, row in enumerate(rows):
            if row.sl == 0:
                if row.h is None or row.v is None:
                    break
                pt_h, pt_v, kind = row.h, row.v, "point"

            elif row.sl == 1:
                if row.grade is None or row.grade == 0:
                    break  # invalid template - real engine will report this clearly
                n = abs(row.grade)
                rise = 1.0 / n if row.grade > 0 else -1.0 / n  # >0 = UP, <0 = DOWN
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
                    # else: sign mismatch - drop the V limit, same as the real engine

                candidates = [d for d in (dh_for_h, dh_for_v) if d is not None]
                if candidates:
                    dh = min(candidates)
                    pt_h = cursor_h + direction * dh
                    pt_v = cursor_v + rise * dh
                    kind = "point"
                else:
                    pt_h = cursor_h + direction * preview_len
                    pt_v = cursor_v + rise * preview_len
                    kind = "illustrative"

            elif row.sl == 2:
                if row.grade is None or row.grade == 0:
                    break
                n = abs(row.grade)
                have_h = row.h is not None and row.h != 0
                have_v = row.v is not None and row.v != 0

                if have_h and not have_v:
                    dh = abs(row.h - cursor_h)
                elif have_v and not have_h:
                    dh = abs(row.v - cursor_v) * n
                elif have_h and have_v:
                    dh = min(abs(row.h - cursor_h), abs(row.v - cursor_v) * n)
                else:
                    dh = preview_len

                end_h = cursor_h + direction * dh
                v_down = cursor_v - dh / n
                v_up = cursor_v + dh / n
                extra_segments.append((cursor_h, cursor_v, end_h, v_up))
                pt_h, pt_v, kind = end_h, v_down, "illustrative"
            else:
                break

            pts.append((pt_h, pt_v, kind, row.thickness))
            cursor_h, cursor_v = pt_h, pt_v

        return pts, extra_segments

    def _generate_corridor_sections(self):
        design_layer = self.corridor_design_combo.currentLayer()
        surface_layer = self.corridor_surface_combo.currentLayer()
        if design_layer is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Select a design profile layer.")
            return
        if surface_layer is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Select a target surface.")
            return

        try:
            template = self._read_template()
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Corridor", str(e))
            return

        feats = list(design_layer.getFeatures())
        if not feats:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "The design profile layer has no features.")
            return

        try:
            geom = qctcore.alignment_layer_to_single_geometry(design_layer, feats)
            geom = qctcore.geometry_to_project_crs(geom, design_layer)
            chainages, elevations = qctcore.extract_chainage_elevation_from_3d_line(geom)
            if len(chainages) < 2:
                raise ValueError(
                    "This layer's geometry doesn't have usable Z values - it "
                    "needs to be a 3D line, e.g. one added via 'Add design "
                    "line to map (3D)' on the Vertical Alignment tab.")
        except Exception as e:
            self._show_error("QCT Road Corridor",
                              f"Could not read the design profile layer: {e}")
            return

        stations = qctcore.stations_from_design(
            geom, chainages, elevations, self.spin_corridor_frequency.value())
        if not stations:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "No stations could be generated - check the "
                                 "frequency and the layer's length.")
            return

        sampler = qctcore.make_raster_sampler(surface_layer)

        from .core.corridor import generate_cross_sections
        try:
            sections = generate_cross_sections(
                stations, template, sampler,
                max_catch_distance=self.spin_corridor_max_catch.value())
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Cross-section generation failed: {e}")
            return

        try:
            top_layer = qctcore.build_top_cross_section_layer(sections, QgsProject.instance().crs())
            QgsProject.instance().addMapLayer(top_layer)
            if any(s.subgrade_points for s in sections):
                subgrade_layer = qctcore.build_subgrade_cross_section_layer(
                    sections, QgsProject.instance().crs())
                QgsProject.instance().addMapLayer(subgrade_layer)
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Could not build the cross-section layer: {e}")
            return

        self._corridor_sections = sections
        self._corridor_sampler = sampler
        self._corridor_template = template
        self.btn_build_tin.setEnabled(True)
        self.btn_build_surface.setEnabled(True)
        has_subgrade = any(s.subgrade_points for s in sections)
        self.btn_build_subgrade_tin.setEnabled(has_subgrade)
        self.btn_build_subgrade_surface.setEnabled(has_subgrade)
        self.btn_export_section_pdf.setEnabled(True)
        self.btn_export_road_strings.setEnabled(True)

        self.corridor_station_combo.blockSignals(True)
        self.corridor_station_combo.clear()
        self.corridor_station_combo.addItems([f"{s.chainage:.1f}" for s in sections])
        self.corridor_station_combo.blockSignals(False)
        self._corridor_page_index = 0
        self._redraw_corridor_grid()

        n_warn = sum(1 for s in sections for _ in s.warnings)
        self.corridor_status_label.setText(
            f"Generated {len(sections)} cross sections, {n_warn} warning(s) "
            f"(see the 'warnings' attribute on the output layer for sections "
            f"that didn't fully catch the target surface).")
        self.iface.messageBar().pushMessage(
            "QCT Road Corridor",
            f"Generated {len(sections)} cross sections"
            + (f" with {n_warn} warning(s)." if n_warn else "."),
            level=Qgis.Warning if n_warn else Qgis.Success, duration=6)

    @staticmethod
    def _corridor_grid_dims(n):
        return {1: (1, 1), 2: (1, 2), 4: (2, 2), 8: (2, 4)}.get(n, (1, n))

    def _per_view(self):
        try:
            return int(self.corridor_per_view_combo.currentText())
        except ValueError:
            return 4

    def _on_corridor_per_view_changed(self, _text):
        self._corridor_page_index = 0
        self._redraw_corridor_grid()

    def _corridor_prev_page(self):
        if self._corridor_page_index > 0:
            self._corridor_page_index -= 1
            self._redraw_corridor_grid()

    def _corridor_next_page(self):
        n = self._per_view()
        n_pages = max(1, math.ceil(len(self._corridor_sections) / n))
        if self._corridor_page_index < n_pages - 1:
            self._corridor_page_index += 1
            self._redraw_corridor_grid()

    def _on_corridor_station_jump(self, index):
        if index < 0 or index >= len(self._corridor_sections):
            return
        n = self._per_view()
        self._corridor_page_index = index // n
        self._redraw_corridor_grid()

    def _redraw_corridor_grid(self):
        if not self._corridor_sections or self._corridor_figure is None:
            return
        n = self._per_view()
        rows, cols = self._corridor_grid_dims(n)
        n_pages = max(1, math.ceil(len(self._corridor_sections) / n))
        self._corridor_page_index = max(0, min(self._corridor_page_index, n_pages - 1))
        start = self._corridor_page_index * n
        subset = self._corridor_sections[start:start + n]

        self._corridor_figure.clear()
        axes = self._corridor_figure.subplots(rows, cols, squeeze=False)
        self._corridor_axes = [ax for row in axes for ax in row]

        for i, ax in enumerate(self._corridor_axes):
            if i < len(subset):
                self._draw_cross_section_chart_on_ax(ax, subset[i], show_legend=(i == 0))
            else:
                ax.axis("off")

        self._corridor_figure.tight_layout()
        self._corridor_canvas.draw()
        self.corridor_page_label.setText(
            f"Page {self._corridor_page_index + 1} / {n_pages}  "
            f"(stations {start + 1}-{start + len(subset)} of {len(self._corridor_sections)})")

    def _draw_cross_section_chart_on_ax(self, ax, section, show_legend=True):
        ax.clear()

        offsets = [p.offset for p in section.points]
        elevs = [p.z for p in section.points]
        ax.plot(offsets, elevs, color="crimson", linewidth=1.6, marker="o",
                 markersize=3, label="Design template", zorder=4)

        if len(section.subgrade_points) >= 2:
            sub_offsets = [p.offset for p in section.subgrade_points]
            sub_elevs = [p.z for p in section.subgrade_points]
            ax.plot(sub_offsets, sub_elevs, color="#8B4513", linewidth=1.3,
                     marker="s", markersize=3, linestyle="--",
                     label="Subgrade", zorder=3.5)

        # Resample the target surface finely across the full section width
        # for a continuous ground line, not just the two catch points.
        if self._corridor_sampler is not None and offsets:
            lo, hi = min(offsets), max(offsets)
            n = max(10, int((hi - lo) / 0.5))
            normal_x = math.sin(section.tangent_angle)
            normal_y = -math.cos(section.tangent_angle)
            gxs, gzs = [], []
            for i in range(n + 1):
                off = lo + (hi - lo) * i / n
                x = section.center_x + normal_x * off
                y = section.center_y + normal_y * off
                g = self._corridor_sampler(x, y)
                if g is not None:
                    gxs.append(off)
                    gzs.append(g)
            if gxs:
                ax.plot(gxs, gzs, color="#8B4513", linewidth=1.1,
                         label="Existing ground", zorder=3)

        for p in section.points:
            if p.kind == "daylight":
                ax.plot(p.offset, p.z, "o", color="#E07B00", markersize=5, zorder=5,
                         label="Daylight (surface catch)")

        ax.axvline(0, color="gray", linewidth=0.6, linestyle=":")
        ax.set_xlabel("Horizontal offset (m)", fontsize=8)
        ax.set_ylabel("Vertical offset (m)", fontsize=8)
        ax.set_title(f"CH {section.chainage:.2f}"
                      + (f"  [{len(section.warnings)} warn]" if section.warnings else ""),
                      fontsize=9)
        ax.grid(True, linewidth=0.3, alpha=0.5)
        ax.tick_params(labelsize=7)

        if getattr(self, "chk_lock_cs_scale", None) is not None and self.chk_lock_cs_scale.isChecked():
            manual_h = max(1.0, self.spin_cs_h_scale.value())
            manual_v = max(1.0, self.spin_cs_v_scale.value())
            # See the profile chart's identical comment: 'datalim' keeps the
            # chart filling the viewport rather than letterboxing.
            ax.set_aspect(manual_h / manual_v, adjustable="datalim")
        else:
            ax.set_aspect("auto")
            ax.relim()
            ax.autoscale_view()

        if show_legend:
            handles, labels = ax.get_legend_handles_labels()
            seen, h2, l2 = set(), [], []
            for h, l in zip(handles, labels):
                if l not in seen:
                    seen.add(l)
                    h2.append(h)
                    l2.append(l)
            ax.legend(h2, l2, fontsize=6, loc="upper right", framealpha=0.85)

    def _export_cross_section_pdf(self):
        if not self._corridor_sections:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Generate cross sections first.")
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export cross-section profiles", "", "PDF (*.pdf)")
        if not filepath:
            return
        try:
            from matplotlib.backends.backend_pdf import PdfPages
            from matplotlib.figure import Figure
        except ImportError:
            QMessageBox.critical(self, "QCT Road Corridor",
                                  "matplotlib is not available - can't export a PDF.")
            return

        n = self._per_view()
        rows, cols = self._corridor_grid_dims(n)
        try:
            with PdfPages(filepath) as pdf:
                for start in range(0, len(self._corridor_sections), n):
                    subset = self._corridor_sections[start:start + n]
                    fig = Figure(figsize=(11.69, 8.27))  # A4 landscape
                    axes = fig.subplots(rows, cols, squeeze=False)
                    flat_axes = [ax for row in axes for ax in row]
                    for i, ax in enumerate(flat_axes):
                        if i < len(subset):
                            self._draw_cross_section_chart_on_ax(ax, subset[i], show_legend=(i == 0))
                        else:
                            ax.axis("off")
                    fig.tight_layout()
                    pdf.savefig(fig)
        except Exception as e:
            self._show_error("QCT Road Corridor", f"PDF export failed: {e}")
            return

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor",
            f"Exported {len(self._corridor_sections)} cross-section profiles to {filepath}",
            level=Qgis.Success, duration=6)

    def _export_road_strings(self):
        if not self._corridor_sections or self._corridor_template is None:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Generate cross sections first.")
            return
        try:
            layer = qctcore.build_road_string_layer(
                self._corridor_sections, self._corridor_template, QgsProject.instance().crs())
            QgsProject.instance().addMapLayer(layer)
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Road string export failed: {e}")
            return

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor", "Road string lines added to the map.",
            level=Qgis.Success, duration=6)

    def _build_corridor_tin(self, subgrade=False):
        if not self._corridor_sections:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Generate cross sections first.")
            return
        try:
            xy, z, simplices = qctcore.triangulate_sections(
                self._corridor_sections, use_subgrade=subgrade)
            layer_name = "QCT Corridor Subgrade TIN" if subgrade else "QCT Corridor TIN"
            layer = qctcore.build_tin_layer(
                xy, z, simplices, QgsProject.instance().crs(),
                max_edge_length=self.spin_tin_max_edge.value(), layer_name=layer_name)
            QgsProject.instance().addMapLayer(layer)
        except ImportError as e:
            self._show_error("QCT Road Corridor", str(e), include_traceback=False)
            return
        except Exception as e:
            self._show_error("QCT Road Corridor", f"TIN generation failed: {e}")
            return

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor",
            f"{'Subgrade' if subgrade else 'Design'} TIN added to the map.",
            level=Qgis.Success, duration=6)

    def _build_corridor_surface(self, subgrade=False):
        if not self._corridor_sections:
            QMessageBox.warning(self, "QCT Road Corridor",
                                 "Generate cross sections first.")
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Save subgrade surface raster" if subgrade else "Save design surface raster",
            "", "GeoTIFF (*.tif)")
        if not filepath:
            return
        try:
            xy, z, simplices = qctcore.triangulate_sections(
                self._corridor_sections, use_subgrade=subgrade)
            qctcore.build_design_surface_raster(
                xy, z, simplices, self.spin_surface_pixel_size.value(), filepath,
                QgsProject.instance().crs(),
                max_edge_length=self.spin_tin_max_edge.value())
        except ImportError as e:
            self._show_error("QCT Road Corridor", str(e), include_traceback=False)
            return
        except Exception as e:
            self._show_error("QCT Road Corridor", f"Surface generation failed: {e}")
            return

        try:
            from qgis.core import QgsRasterLayer
            layer_name = "QCT Subgrade Surface" if subgrade else "QCT Design Surface"
            raster_layer = QgsRasterLayer(filepath, layer_name)
            QgsProject.instance().addMapLayer(raster_layer)
        except Exception:
            pass  # file was written successfully either way

        self.iface.messageBar().pushMessage(
            "QCT Road Corridor",
            f"{'Subgrade' if subgrade else 'Design'} surface saved to {filepath}",
            level=Qgis.Success, duration=6)
