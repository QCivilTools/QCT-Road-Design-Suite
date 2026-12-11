# -*- coding: utf-8 -*-
import os
import bisect
import math
import traceback

import numpy as np

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QDialog,
    QTabWidget,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QGroupBox,
    QRadioButton,
    QButtonGroup,
    QLabel,
    QPushButton,
    QDoubleSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
    QMessageBox,
    QDialogButtonBox,
    QComboBox,
    QFileDialog,
    QTextEdit,
    QSplitter,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
)
from qgis.core import (
    Qgis,
    QgsProject,
    QgsWkbTypes,
    QgsGeometry,
    QgsPointXY,
    QgsVectorLayer,
    QgsFeature,
    QgsField,
)
from qgis.gui import QgsMapLayerComboBox
from qgis.core import QgsMapLayerProxyModel

from .maptool import CaptureLineTool
from .core.geometry_alignment import build_alignment
from . import core as qctcore
from .core.qgis_compat import field_type, resolve_enum

# See core/qgis_compat.py's docstring for why these specific QGIS-core
# enums (as opposed to the Qt widget enums above, which have long had a
# stable scoped form) are resolved at import time rather than hard-coded
# to one nested path.
_MSG_INFO = resolve_enum((Qgis, "MessageLevel", "Info"), (Qgis, "Info"))
_MSG_SUCCESS = resolve_enum(
    (Qgis, "MessageLevel", "Success"), (Qgis, "Success")
)
_MSG_WARNING = resolve_enum(
    (Qgis, "MessageLevel", "Warning"), (Qgis, "Warning")
)
_MSG_CRITICAL = resolve_enum(
    (Qgis, "MessageLevel", "Critical"), (Qgis, "Critical")
)
_LINE_GEOMETRY = resolve_enum(
    (QgsWkbTypes, "GeometryType", "LineGeometry"),
    (QgsWkbTypes, "LineGeometry"),
)
_LAYER_FILTER_LINE = resolve_enum(
    (QgsMapLayerProxyModel, "Filter", "LineLayer"),
    (QgsMapLayerProxyModel, "LineLayer"),
)
_LAYER_FILTER_POLYGON = resolve_enum(
    (QgsMapLayerProxyModel, "Filter", "PolygonLayer"),
    (QgsMapLayerProxyModel, "PolygonLayer"),
)
_LAYER_FILTER_RASTER = resolve_enum(
    (QgsMapLayerProxyModel, "Filter", "RasterLayer"),
    (QgsMapLayerProxyModel, "RasterLayer"),
)


HELP_HTML = """
<h2>QCT Road Design Suite</h2>
<p><b>Version __VERSION__</b> &mdash; still under active development;
behaviour may change between versions.</p>
<p>A QGIS plugin for civil road design: horizontal alignment, vertical
alignment / design profile, and full corridor cross-section modelling
(templates, TIN/surface, subgrade, road strings) - all working from an
existing terrain surface.</p>

<h3>Workflow</h3>
<ol>
<li><b>Project</b> &mdash; load the existing ground surface and a rough
alignment (existing line layer, corridor polygon centreline, or draw on
screen), and pick a design standard (radius/K tables by design speed) if
you want the Apply-from-standard buttons on the Horizontal/Vertical
tabs.</li>
<li><b>Horizontal Alignment</b> &mdash; auto-fits tangents and circular
curves to the rough line (minimum radius, minimum tangent length). Edit
PIs directly on the plan-view chart: drag to move, double-click to add,
right-click to delete. An optional offset envelope flags where the fit
strayed from the rough line. The Alignment Report table gives chainage,
bearing, and radius per element.</li>
<li><b>Vertical Alignment</b> &mdash; samples the existing surface along
the chosen alignment, then fits a design profile (grade lines joined by
parabolic vertical curves) to K / grade / offset constraints. Edit VPIs
directly on the profile chart the same way as Horizontal. Export the
design line (GeoPackage/DXF) or the profile table (Excel, with the chart
embedded).</li>
<li><b>Corridor</b> &mdash; define a cross-section template (a row-by-row
chain of Point / Slope / Auto-Slope rules &mdash; see the in-tab help
text for the exact schema) and generate cross-sections along the design
profile. Outputs: cross-section line layers (top surface + subgrade), a
design TIN and rasterized surface (plus subgrade equivalents), road
string lines, and printable cross-section sheets (PDF).</li>
</ol>

<h3>Tips</h3>
<ul>
<li>The <b>Log</b> tab keeps a running, timestamped record of every
generation, export, warning, and error in this session &mdash; useful
once a message-bar toast has already faded.</li>
<li>The <b>About</b> tab introduces the QCivilTools suite and lists
all its tools with the version you have and the newest one. Click
<b>Install</b> or <b>Update</b> to get a tool straight from GitHub (an
internet connection is needed); the copy it replaces is kept in the
<i>qct_plugin_backups</i> folder. An update of this tool takes effect
after restarting QGIS.</li>
<li>Interactive charts (Horizontal / Vertical / Corridor) all follow the
same pattern: drag to move a point, double-click to add one, right-click
to delete, one-level undo.</li>
</ul>

<h3>Links</h3>
<p>Source, issue tracker, and releases:<br>
<a href="https://github.com/QCivilTools/QCT-Road-Design-Suite">
github.com/QCivilTools/QCT-Road-Design-Suite</a></p>
<p>Author: Dat Vu &lt;datmast@gmail.com&gt;</p>

<p style="color:gray; font-size:11px;">Part of the QCivilTools suite.</p>
"""


class QCTRoadDesignSuiteDialog(QDialog):

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.plugin_dir = os.path.dirname(__file__)
        # layer name -> (tree group, index, visible) for outputs whose old
        # layer was removed before its file was rewritten
        self._replace_slots = {}
        self.setWindowTitle("QCT Road Design Suite")
        # Ensure a normal resizable window (minimize/maximize/drag-resize) -
        # some window managers hide these affordances on QDialog by default.
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowSystemMenuHint
        )
        self.setSizeGripEnabled(True)
        self.setMinimumSize(1000, 650)
        self.resize(1400, 820)

        self.rough_points = []  # list[QgsPointXY], the active rough alignment
        self.drawn_points = []
        self._capture_tool = None
        self._prev_map_tool = None
        self._alignment_result = None
        self._align_frozen_params = None
        self._last_alignment_layer = None

        self.standards = None
        self.standards_error = None
        self._standard_combos = []
        self._standard_labels = []
        self._load_bundled_standards()

        self._build_ui()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        self.tabs.addTab(self._build_project_tab(), "Project")
        self.tabs.addTab(self._build_alignment_tab(), "Horizontal Alignment")
        self.tabs.addTab(self._build_vertical_tab(), "Vertical Alignment")
        self.tabs.addTab(self._build_corridor_tab(), "Corridor")
        self.tabs.addTab(self._build_help_tab(), "Help")
        self.tabs.addTab(self._build_log_tab(), "Log")
        self.about_tab = self._build_about_tab()
        self.tabs.addTab(self.about_tab, "About")
        self.tabs.currentChanged.connect(self._on_tab_changed)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.close)
        btns.button(QDialogButtonBox.StandardButton.Close).clicked.connect(
            self.close
        )
        layout.addWidget(btns)

        # Only now do all three tabs' widgets exist - safe to populate the
        # standard-source combos on the H/V tabs and the source label here.
        self._refresh_standard_widgets()

    def _build_standard_source_group(self):
        """Builds a 'Design standard source' group (file picker + custom
        load/reset/build). Called once per tab that needs it (Horizontal,
        Vertical) - each gets its own widgets, kept in sync with each
        other since they all back onto the same single active
        self.standards object, via self._standard_combos/_standard_labels."""
        std_box = QGroupBox("Design standard source")
        std_v = QVBoxLayout(std_box)

        lbl = QLabel()
        std_v.addWidget(lbl)
        self._standard_labels.append(lbl)

        bundled_row = QHBoxLayout()
        bundled_row.addWidget(QLabel("Standard:"))
        combo = QComboBox()
        self._populate_standard_combo(combo)
        combo.currentTextChanged.connect(self._on_bundled_standard_changed)
        bundled_row.addWidget(combo, 1)
        std_v.addLayout(bundled_row)
        self._standard_combos.append(combo)

        std_row = QHBoxLayout()
        btn_load = QPushButton("Load custom standard file...")
        btn_load.clicked.connect(self._load_custom_standard)
        std_row.addWidget(btn_load)
        btn_reset = QPushButton("Reset to bundled selection")
        btn_reset.clicked.connect(self._reset_builtin_standard)
        std_row.addWidget(btn_reset)
        std_v.addLayout(std_row)

        btn_build = QPushButton("Build/edit custom standard...")
        btn_build.setToolTip(
            "Enter your own radius and K tables directly and save them as "
            "a CSV in this plugin's standards_user folder - it'll show up "
            "in the picker above (under 'Your standards') every time you "
            "use this plugin from now on, not just this project."
        )
        btn_build.clicked.connect(self._open_standard_builder)
        std_v.addWidget(btn_build)

        return std_box

    def _populate_standard_combo(self, combo):
        combo.blockSignals(True)
        combo.clear()
        if self._bundled_standard_files:
            combo.addItem("--- Bundled ---")
            combo.model().item(combo.count() - 1).setEnabled(False)
            combo.addItems(self._bundled_standard_files)
        if self._user_standard_files:
            combo.addItem("--- Your standards ---")
            combo.model().item(combo.count() - 1).setEnabled(False)
            combo.addItems(self._user_standard_files)
        if self._default_standard_file:
            combo.setCurrentText(self._default_standard_file)
        combo.blockSignals(False)

    def _repopulate_standard_combos(self):
        for combo in self._standard_combos:
            self._populate_standard_combo(combo)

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

        self._log(message, level=_MSG_CRITICAL)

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
        text_edit.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(text_edit)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        btns.accepted.connect(dlg.accept)
        layout.addWidget(btns)

        dlg.exec()

    def _log(self, message, level=None):
        """Single choke point for user-facing notifications: pushes to the
        QGIS message bar (as before) AND appends a timestamped line to the
        Log tab, so the session's activity stays reviewable after the
        message bar toast has faded."""
        if level is None:
            level = _MSG_INFO
        self.iface.messageBar().pushMessage(
            "QCT Road Design Suite", message, level=level, duration=6
        )

        if getattr(self, "log_text", None) is not None:
            from qgis.PyQt.QtCore import QDateTime

            level_names = {
                _MSG_INFO: "INFO",
                _MSG_SUCCESS: "OK",
                _MSG_WARNING: "WARN",
                _MSG_CRITICAL: "ERROR",
            }
            level_name = level_names.get(level, "INFO")
            timestamp = QDateTime.currentDateTime().toString("HH:mm:ss")
            self.log_text.append(f"[{timestamp}] {level_name}: {message}")

    def _read_plugin_version(self):
        try:
            with open(
                os.path.join(self.plugin_dir, "metadata.txt"), encoding="utf-8"
            ) as f:
                for line in f:
                    if line.startswith("version="):
                        return line.strip().split("=", 1)[1]
        except OSError:
            return "unknown"
        return "unknown"

    def _get_or_create_qct_group(self):
        """Returns (creating if needed) a QgsLayerTreeGroup named after the
        project name, so the many layers this plugin can generate (H
        alignment, V design line, cross-sections top/subgrade, road
        strings, TIN/subgrade TIN, surfaces...) stay organized together
        in the Layers panel instead of scattering at the tree root."""
        root = QgsProject.instance().layerTreeRoot()
        group_name = f"QCT - {self._get_project_name()}"
        group = root.findGroup(group_name)
        if group is None:
            group = root.insertGroup(0, group_name)
        return group

    def _add_layer_to_group(self, layer):
        """Adds `layer` to this plugin's group. If the group already holds
        a layer with the same name (an earlier run of the same design
        output), that layer is replaced in place: same position in the
        Layers panel, same visibility, and for vector layers the same
        style - instead of piling up duplicate layers on every redesign."""
        group = self._get_or_create_qct_group()
        name = layer.name()
        parent, index, visible, old_layer = group, 0, True, None
        old_nodes = [
            n for n in group.findLayers()
            if n.layer() is not None and n.layer().name() == name
        ]
        if old_nodes:
            node = old_nodes[0]
            parent = node.parent() or group
            index = parent.children().index(node)
            visible = node.itemVisibilityChecked()
            old_layer = node.layer()
        else:
            slot = self._replace_slots.pop(name, None)
            if slot is not None:
                parent, index, visible = slot

        if old_layer is not None:
            self._copy_vector_style(old_layer, layer)
        old_ids = {n.layer().id() for n in old_nodes}
        # Layer pickers that had the old layer selected as an input (e.g.
        # the horizontal alignment on the Vertical/Corridor tabs) follow it
        # to the new layer instead of falling back to another one.
        pickers = []
        if old_ids and hasattr(self, "findChildren"):
            pickers = [
                c for c in self.findChildren(QgsMapLayerComboBox)
                if c.currentLayer() is not None
                and c.currentLayer().id() in old_ids
            ]
        QgsProject.instance().removeMapLayers(list(old_ids))
        QgsProject.instance().addMapLayer(layer, False)
        for combo in pickers:
            combo.setLayer(layer)
        new_node = parent.insertLayer(index, layer)
        if new_node is not None:
            new_node.setItemVisibilityChecked(visible)
        if old_nodes:
            self._log(f"Replaced existing layer '{name}' with the new "
                      f"design output.")
        return layer

    @staticmethod
    def _copy_vector_style(old_layer, new_layer):
        """Carries a vector layer's style over to its replacement. Rasters
        are left on their default style on purpose: a copied min/max
        stretch would still describe the OLD surface's elevation range."""
        from qgis.core import QgsMapLayerStyle, QgsVectorLayer
        if not (isinstance(old_layer, QgsVectorLayer)
                and isinstance(new_layer, QgsVectorLayer)):
            return
        if old_layer.geometryType() != new_layer.geometryType():
            return
        style = QgsMapLayerStyle()
        style.readFromLayer(old_layer)
        style.writeToLayer(new_layer)

    def _release_layers_for_file(self, filepath):
        """Removes any loaded layer reading `filepath` before it is
        overwritten (on Windows GDAL cannot rewrite a GeoTIFF that QGIS
        still has open), remembering its place so the regenerated layer
        goes back into the same spot."""
        target = os.path.normcase(os.path.abspath(filepath))
        group = self._get_or_create_qct_group()
        project = QgsProject.instance()
        to_remove = []
        for lyr in project.mapLayers().values():
            src = lyr.source().split("|")[0]
            if not src or os.path.normcase(os.path.abspath(src)) != target:
                continue
            node = project.layerTreeRoot().findLayer(lyr.id())
            if node is not None and node.parent() is not None:
                parent = node.parent()
                in_group = parent is group or (
                    group.findLayer(lyr.id()) is not None)
                if in_group:
                    self._replace_slots[lyr.name()] = (
                        parent, parent.children().index(node),
                        node.itemVisibilityChecked())
            to_remove.append(lyr.id())
        if to_remove:
            project.removeMapLayers(to_remove)

    def _save_qgis_project(self):
        folder = self._get_working_folder()
        if not folder:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Set a working folder on this tab first.",
            )
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not create working folder: {e}",
            )
            return

        project_part = self._safe_filename_part(self._get_project_name())
        filepath = os.path.join(folder, f"{project_part}.qgz")
        project = QgsProject.instance()
        project.setTitle(self._get_project_name())
        try:
            ok = project.write(filepath)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not save the QGIS project: {e}",
            )
            return
        if not ok:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not save the QGIS project to {filepath}.",
            )
            return
        self._log(f"QGIS project saved to {filepath}", level=_MSG_SUCCESS)

    def _build_project_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        from qgis.PyQt.QtWidgets import QCheckBox, QLineEdit

        folder_box = QGroupBox("Working folder")
        folder_form = QFormLayout(folder_box)

        folder_row = QHBoxLayout()
        self.working_folder_edit = QLineEdit()
        self.working_folder_edit.setPlaceholderText(
            "Where auto-saved GeoPackages and reports (PDF/Excel) are written"
        )
        default_folder = QgsProject.instance().homePath()
        if default_folder:
            self.working_folder_edit.setText(default_folder)
        folder_row.addWidget(self.working_folder_edit, 1)
        btn_browse_folder = QPushButton("Browse...")
        btn_browse_folder.clicked.connect(self._browse_working_folder)
        folder_row.addWidget(btn_browse_folder)
        folder_form.addRow("Folder:", folder_row)

        self.project_name_edit = QLineEdit()
        self.project_name_edit.setPlaceholderText(
            "Used in output filenames and report headers"
        )
        self.project_name_edit.setText(
            QgsProject.instance().baseName() or "QCT_Project"
        )
        folder_form.addRow("Project name:", self.project_name_edit)

        self.chk_autosave_gpkg = QCheckBox(
            "Auto-save generated outputs to GeoPackage in the working folder"
        )
        self.chk_autosave_gpkg.setChecked(True)
        self.chk_autosave_gpkg.setToolTip(
            "When on and a working folder is set, every generated layer "
            "(horizontal alignment, design profile, cross sections, ...) "
            "is written to a GeoPackage in the working folder in addition "
            "to being added to the map. When off, or with no working "
            "folder set, outputs are still added to the map as before - "
            "just not auto-saved to disk."
        )
        folder_form.addRow(self.chk_autosave_gpkg)

        v.addWidget(folder_box)

        # --- Report title block (designer/company/project metadata) ---
        title_box = QGroupBox("Report title block")
        title_form = QFormLayout(title_box)

        self.report_designer_edit = QLineEdit()
        self.report_designer_edit.setPlaceholderText(
            "Designer / engineer name"
        )
        title_form.addRow("Designer:", self.report_designer_edit)

        self.report_company_edit = QLineEdit()
        self.report_company_edit.setPlaceholderText("Company / organisation")
        title_form.addRow("Company:", self.report_company_edit)

        self.report_client_edit = QLineEdit()
        self.report_client_edit.setPlaceholderText("Client (optional)")
        title_form.addRow("Client:", self.report_client_edit)

        v.addWidget(title_box)

        # --- Save as a real QGIS project ---
        qgis_box = QGroupBox("QGIS project")
        qgis_v = QVBoxLayout(qgis_box)
        qgis_v.addWidget(
            QLabel(
                "Saves the current QGIS project (all layers this plugin has "
                "added, plus anything else already in your map) to a .qgz "
                "file in the working folder - so reopening that file later "
                "brings back the full multi-layer project, not just loose "
                "GeoPackages."
            )
        )
        btn_save_project = QPushButton("Save as QGIS project (.qgz)")
        btn_save_project.clicked.connect(self._save_qgis_project)
        qgis_v.addWidget(btn_save_project)
        v.addWidget(qgis_box)

        help_lbl = QLabel(
            "Set these once per project. The working folder and project "
            "name are used for auto-saved GeoPackages and for the "
            "PDF/Excel report exports on the other tabs - nothing here "
            "is required to generate results, only to save/report them "
            "automatically."
        )
        help_lbl.setWordWrap(True)
        help_lbl.setStyleSheet("color: gray; font-size: 11px;")
        v.addWidget(help_lbl)

        v.addStretch(1)
        return w

    def _browse_working_folder(self):
        start_dir = (
            self.working_folder_edit.text().strip()
            or QgsProject.instance().homePath()
            or ""
        )
        folder = QFileDialog.getExistingDirectory(
            self, "Select working folder", start_dir
        )
        if folder:
            self.working_folder_edit.setText(folder)

    def _get_working_folder(self):
        """Returns the configured working folder path, or None if not set
        (auto-save/report features should degrade gracefully, not error,
        when this is None - only explicit "save as" actions should prompt)."""
        folder = getattr(self, "working_folder_edit", None)
        text = folder.text().strip() if folder is not None else ""
        return text or None

    def _get_project_name(self):
        edit = getattr(self, "project_name_edit", None)
        text = edit.text().strip() if edit is not None else ""
        return text or "QCT_Project"

    @staticmethod
    def _safe_filename_part(text):
        return (
            "".join(
                c if c.isalnum() or c in "-_ " else "_" for c in text
            ).strip()
            or "output"
        )

    def _auto_save_gpkg(self, layer, base_name):
        """If a working folder is set and auto-save is enabled, writes
        `layer` to <working_folder>/<project_name>_<base_name>.gpkg
        (overwritten each time). Silently does nothing (not an error) if
        no working folder is configured or auto-save is switched off -
        the caller's own addMapLayer() already happened either way."""
        if (
            not getattr(self, "chk_autosave_gpkg", None)
            or not self.chk_autosave_gpkg.isChecked()
        ):
            return None
        folder = self._get_working_folder()
        if not folder:
            return None
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as e:
            self._log(
                f"Could not create working folder '{folder}': {e}",
                level=_MSG_WARNING,
            )
            return None

        project_part = self._safe_filename_part(self._get_project_name())
        filepath = os.path.join(folder, f"{project_part}_{base_name}.gpkg")
        try:
            from qgis.core import QgsVectorFileWriter

            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = "GPKG"
            options.layerName = base_name
            result = QgsVectorFileWriter.writeAsVectorFormatV3(
                layer,
                filepath,
                QgsProject.instance().transformContext(),
                options,
            )
            error_code = result[0] if isinstance(result, tuple) else result
            if error_code != QgsVectorFileWriter.WriterError.NoError:
                detail = (
                    result[1]
                    if isinstance(result, tuple) and len(result) > 1
                    else str(error_code)
                )
                self._log(
                    f"Auto-save to GeoPackage failed for {base_name}:"
                    f" {detail}",
                    level=_MSG_WARNING,
                )
                return None
        except Exception as e:
            self._log(
                f"Auto-save to GeoPackage failed for {base_name}: {e}",
                level=_MSG_WARNING,
            )
            return None

        self._log(f"Auto-saved to {filepath}", level=_MSG_SUCCESS)
        return filepath

    def _build_help_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(
            HELP_HTML.replace("__VERSION__", self._read_plugin_version())
        )
        v.addWidget(browser)
        return w

    # ------------------------------------------------------------ About tab

    def _build_about_tab(self):
        """About: a short introduction to QCivilTools and the current list
        of QCivilTools tools, each with its installed and newest version and
        an Install / Update button."""
        import html as _html
        from qgis.PyQt.QtWidgets import (
            QAbstractItemView,
            QCheckBox,
            QHeaderView,
        )

        from .core import qct_suite

        self._suite = qct_suite
        self._suite_rows = []
        self._suite_busy = False
        self._suite_checked = False
        own = qct_suite.read_installed(qct_suite.OWN_FOLDER) or {}
        author = _html.escape(own.get("author", ""))
        email = _html.escape(own.get("email", ""))
        tool_name = _html.escape(own.get("name", "QCT Road Design Suite"))

        w = QWidget()
        v = QVBoxLayout(w)

        intro = QLabel(
            f"<b>QCivilTools (QCT)</b> is a free, open-source suite of QGIS "
            f"plugins for civil and hydraulic engineering design: roads, "
            f"surfaces, drainage and flood modelling, survey data and CAD "
            f"exchange. Each tool adds itself to the <b>QCivilTools</b> menu."
            f"<br>Made by <b>{author}</b>, based on everyday civil design "
            f"work. Contact: <a href='mailto:{email}'>{email}</a> &middot; "
            f"Source code and issues: <a href='https://github.com/"
            f"QCivilTools'>github.com/QCivilTools</a><br>"
            f"This tool: <b>{tool_name}</b> "
            f"{_html.escape(self._read_plugin_version())}. Licence: "
            f"GPL-3.0-or-later."
        )
        intro.setWordWrap(True)
        intro.setOpenExternalLinks(True)
        intro.setTextFormat(Qt.TextFormat.RichText)
        v.addWidget(intro)

        columns = ["Tool", "What it does", "Installed", "Latest", "Status", ""]
        self.suite_table = QTableWidget(0, len(columns))
        self.suite_table.setHorizontalHeaderLabels(columns)
        self.suite_table.verticalHeader().hide()
        self.suite_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.suite_table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.suite_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.suite_table.horizontalHeader()
        for column in range(len(columns)):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.suite_table.itemSelectionChanged.connect(self._suite_show_notes)

        self.suite_notes = QTextBrowser()
        self.suite_notes.setMaximumHeight(110)
        self.suite_notes.setPlaceholderText(
            "Select a tool to see what changed in its newest version.")

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.suite_table)
        splitter.addWidget(self.suite_notes)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        v.addWidget(splitter, 1)

        bar = QHBoxLayout()
        self.btn_suite_check = QPushButton("Check for updates")
        self.btn_suite_check.setAutoDefault(False)
        self.btn_suite_check.clicked.connect(
            lambda _checked=False: self._suite_check())
        bar.addWidget(self.btn_suite_check)
        self.btn_suite_update_all = QPushButton("Update all")
        self.btn_suite_update_all.setAutoDefault(False)
        self.btn_suite_update_all.setEnabled(False)
        self.btn_suite_update_all.clicked.connect(
            lambda _checked=False: self._suite_update_all())
        bar.addWidget(self.btn_suite_update_all)
        self.chk_suite_tests = QCheckBox("Include test versions")
        self.chk_suite_tests.setToolTip(
            "Also offer test versions: newer, but still being checked. "
            "Your choice is remembered for all QCivilTools tools.")
        self.chk_suite_tests.setChecked(qct_suite.include_tests())
        self.chk_suite_tests.toggled.connect(qct_suite.set_include_tests)
        self.chk_suite_tests.toggled.connect(self._suite_compare_all)
        bar.addWidget(self.chk_suite_tests)
        bar.addStretch(1)
        self.lbl_suite_status = QLabel(
            "Click Check for updates to see the newest versions.")
        bar.addWidget(self.lbl_suite_status)
        v.addLayout(bar)

        note = QLabel(
            "Install and Update download the tool from its QCivilTools page "
            "on GitHub, check it, and swap it in; the copy it replaces is "
            "kept in the qct_plugin_backups folder next to your QGIS plugins "
            "folder. Updating this tool (or the Plugin Manager) takes effect "
            "after restarting QGIS.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        v.addWidget(note)
        return w

    def _on_tab_changed(self, index):
        """Check for updates the first time the About tab is opened."""
        if (getattr(self, "about_tab", None) is not None
                and self.tabs.widget(index) is self.about_tab
                and not self._suite_checked):
            self._suite_check()

    def _suite_set_busy(self, busy, text=""):
        from qgis.PyQt.QtWidgets import QApplication

        self._suite_busy = busy
        self.btn_suite_check.setEnabled(not busy)
        self.btn_suite_update_all.setEnabled(
            not busy and any(r["action"] == "Update"
                             for r in self._suite_rows))
        self.suite_table.setEnabled(not busy)
        if text:
            self.lbl_suite_status.setText(text)
        if busy:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        else:
            QApplication.restoreOverrideCursor()
        QApplication.processEvents()

    def _suite_check(self):
        if self._suite_busy:
            return
        from qgis.PyQt.QtWidgets import QApplication

        suite = self._suite
        self._suite_checked = True
        self._suite_set_busy(True, "Reading the QCivilTools list...")
        try:
            entries, warning = suite.suite_list()
            if warning:
                self._log(f"Could not read the current QCivilTools list from "
                          f"GitHub ({warning}); showing the list that came "
                          f"with this tool.", level=_MSG_WARNING)
            feed = {}
            try:
                feed = suite.load_feed()
            except suite.SuiteError as e:
                self._log(f"Could not read the QCivilTools versions list: {e} "
                          f"Versions may be out of date.", level=_MSG_WARNING)
            rows = []
            for k, entry in enumerate(entries, 1):
                self.lbl_suite_status.setText(
                    f"Checking {entry['name']} ({k}/{len(entries)})...")
                QApplication.processEvents()
                rows.append(suite.check_plugin(entry, feed))
            self._suite_rows = rows
            self._suite_compare_all()
            updates = sum(r["action"] == "Update" for r in rows)
            for name, folder, by in suite.find_duplicates(rows):
                what = ("is also installed" if name == by
                        else f"is replaced by {by} but is still installed")
                self._log(f"{name} {what} in the folder '{folder}'. "
                          f"Uninstall that copy in Plugins > Manage and "
                          f"Install Plugins.", level=_MSG_WARNING)
            status = (f"{len(rows)} tools, {updates} update(s) available."
                      if rows else "No tools found.")
        finally:
            self._suite_set_busy(False)
        self.lbl_suite_status.setText(status)

    def _suite_compare_all(self, *_args):
        include_tests = self.chk_suite_tests.isChecked()
        for row in self._suite_rows:
            self._suite.compare(row, include_tests=include_tests)
        self._suite_fill_table()

    def _suite_fill_table(self):
        suite = self._suite
        table = self.suite_table
        selected = table.currentRow()
        table.setRowCount(0)
        table.setRowCount(len(self._suite_rows))
        for index, row in enumerate(self._suite_rows):
            latest = suite.version_text(row["latest"])
            if latest and row["build"]["test"]:
                latest += " (test)"
            values = [row["name"], row["entry"].get("purpose", ""),
                      suite.version_text(row["installed"]) or "-",
                      latest or "-", row["status"]]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if row["action"] == "Update":
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                table.setItem(index, column, item)
            if row["action"]:
                button = QPushButton(row["action"])
                button.setAutoDefault(False)
                button.clicked.connect(
                    lambda _checked=False, r=row: self._suite_install([r]))
                table.setCellWidget(index, 5, button)
        table.resizeRowsToContents()
        if 0 <= selected < len(self._suite_rows):
            table.selectRow(selected)
        self.btn_suite_update_all.setEnabled(
            not self._suite_busy
            and any(r["action"] == "Update" for r in self._suite_rows))
        self._suite_show_notes()

    def _suite_show_notes(self):
        index = self.suite_table.currentRow()
        if not 0 <= index < len(self._suite_rows):
            self.suite_notes.clear()
            return
        row = self._suite_rows[index]
        link = (f"https://github.com/{row['entry']['owner']}/"
                f"{row['entry']['repo']}")
        text = row["notes"] or "No change notes."
        self.suite_notes.setPlainText(f"{row['name']} - {link}\n\n{text}")

    def _suite_update_all(self):
        # This tool and the Plugin Manager go last: they need a restart.
        rows = [r for r in self._suite_rows if r["action"] == "Update"]
        self._suite_install(sorted(
            rows, key=lambda r: self._suite.needs_restart(r["folder"])))

    def _suite_install(self, rows):
        if self._suite_busy or not rows:
            return
        suite = self._suite
        lines = []
        for r in rows:
            verb = "Install" if r["installed"] is None else r["action"]
            test = " (test version)" if r["build"]["test"] else ""
            lines.append(f"{verb} {r['name']} "
                         f"{suite.version_text(r['latest'])}{test}")
            if r["installed"] and r["entry"].get("update_note"):
                lines.append(f"    {r['entry']['update_note']}")
            if suite.needs_restart(r["folder"]):
                lines.append("    Takes effect after restarting QGIS.")
        answer = QMessageBox.question(
            self, "QCivilTools", "\n".join(lines) + "\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._suite_set_busy(True)
        try:
            for r in rows:
                self.lbl_suite_status.setText(f"Installing {r['name']}...")
                from qgis.PyQt.QtWidgets import QApplication

                QApplication.processEvents()
                try:
                    message = suite.install(r)
                    self._log(f"{r['name']}: {message}", level=_MSG_SUCCESS)
                except suite.SuiteError as e:
                    self._log(f"{r['name']}: {e}", level=_MSG_CRITICAL)
        finally:
            self._suite_set_busy(False)
        self._suite_compare_all()
        self.lbl_suite_status.setText("Done - see the Log tab for details.")

    def _build_log_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)

        header_row = QHBoxLayout()
        header_row.addWidget(
            QLabel(
                "Session log - every generation, export, warning, and error "
                "shown in this window, newest at the bottom."
            )
        )
        header_row.addStretch(1)
        btn_clear = QPushButton("Clear log")
        btn_clear.clicked.connect(lambda: self.log_text.clear())
        header_row.addWidget(btn_clear)
        btn_save = QPushButton("Save log to file...")
        btn_save.clicked.connect(self._save_log_to_file)
        header_row.addWidget(btn_save)
        v.addLayout(header_row)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        self.log_text.setStyleSheet("font-family: monospace; font-size: 11px;")
        v.addWidget(self.log_text)

        self._log(
            f"QCT Road Design Suite v{self._read_plugin_version()} session"
            " started."
        )
        return w

    def _save_log_to_file(self):
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Save log", "", "Text files (*.txt)"
        )
        if not filepath:
            return
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(self.log_text.toPlainText())
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Could not save log: {e}"
            )
            return
        self._log(f"Log saved to {filepath}", level=_MSG_SUCCESS)

    # ------------------------------------------------------------------
    # Design standard (Austroads/AASHTO/TRANSIT min radius / min K tables
    # by design speed - multiple bundled files, or a custom one)
    # ------------------------------------------------------------------
    def _load_bundled_standards(self, filename=None):
        from .core.design_standards import (
            load_design_standards,
            list_bundled_standards,
        )

        bundled_dir = os.path.join(self.plugin_dir, "standards")
        user_dir = os.path.join(self.plugin_dir, "standards_user")

        bundled_files = list_bundled_standards(bundled_dir)
        user_files = list_bundled_standards(user_dir)
        # Track which directory each filename actually lives in, so a
        # filename picked from the combo (bundled or user-saved) resolves
        # to the right full path - and expose the two lists separately so
        # the picker can visually group "built-in" from "your own".
        self._standard_file_dirs = {f: bundled_dir for f in bundled_files}
        self._standard_file_dirs.update({f: user_dir for f in user_files})
        self._bundled_standard_files = bundled_files
        self._user_standard_files = user_files

        self._default_standard_file = (
            "Austroads_Min_Radius_Tables_ANZ_2021.csv"
            if "Austroads_Min_Radius_Tables_ANZ_2021.csv" in bundled_files
            else (
                bundled_files[0]
                if bundled_files
                else (user_files[0] if user_files else None)
            )
        )

        target = filename or self._default_standard_file
        if target is None:
            self.standards = None
            self.standards_error = "No standards files found."
            return
        try:
            source_dir = self._standard_file_dirs.get(target, bundled_dir)
            self.standards = load_design_standards(
                os.path.join(source_dir, target)
            )
            self.standards_error = None
        except Exception as e:
            self.standards = None
            self.standards_error = str(e)

    def _on_bundled_standard_changed(self, filename):
        if not filename:
            return
        self._load_bundled_standards(filename)
        self._sync_standard_combos(filename)
        self._refresh_standard_widgets()

    def _sync_standard_combos(self, text_or_none):
        """Keeps the Horizontal and Vertical tabs' standard-file pickers
        showing the same active selection, whichever one was just changed."""
        for combo in self._standard_combos:
            combo.blockSignals(True)
            if text_or_none:
                combo.setCurrentText(text_or_none)
            else:
                combo.setCurrentIndex(-1)
            combo.blockSignals(False)

    def _refresh_standard_widgets(self):
        if self.standards is None:
            msg = "No design standard loaded" + (
                f" ({self.standards_error})" if self.standards_error else ""
            )
            for lbl in self._standard_labels:
                lbl.setText(msg)
            self.h_std_table_combo.clear()
            self.h_std_speed_combo.clear()
            self.v_std_speed_combo.clear()
            self.btn_apply_radius.setEnabled(False)
            self.btn_apply_k.setEnabled(False)
            return

        for lbl in self._standard_labels:
            lbl.setText(f"Loaded: {self.standards.source_name}")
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

        v_speeds = sorted(
            set(self.standards.k_ssd) | set(self.standards.k_hsd)
        )
        current_v_speed = self.v_std_speed_combo.currentText()
        self.v_std_speed_combo.clear()
        self.v_std_speed_combo.addItems([str(s) for s in v_speeds])
        if (
            current_v_speed
            and self.v_std_speed_combo.findText(current_v_speed) != -1
        ):
            self.v_std_speed_combo.setCurrentText(current_v_speed)

    def _on_h_standard_table_changed(self):
        if self.standards is None:
            return
        table = self.h_std_table_combo.currentText()
        current_speed = self.h_std_speed_combo.currentText()
        self.h_std_speed_combo.clear()
        speeds = self.standards.speeds_for_table(table)
        self.h_std_speed_combo.addItems([str(s) for s in speeds])
        if (
            current_speed
            and self.h_std_speed_combo.findText(current_speed) != -1
        ):
            self.h_std_speed_combo.setCurrentText(current_speed)

    def _apply_radius_from_standard(self):
        if self.standards is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "No design standard loaded."
            )
            return
        table = self.h_std_table_combo.currentText()
        speed_text = self.h_std_speed_combo.currentText()
        if not table or not speed_text:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Select a radius table and design speed first.",
            )
            return
        speed = int(speed_text)

        radius, r_speed = self.standards.radius_for(table, speed)
        if radius is None:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "This table has no radius values at all.",
            )
            return

        old = self.spin_min_radius.value()
        self.spin_min_radius.setValue(radius)

        note = (
            f" (nearest available speed: {r_speed} km/h)"
            if r_speed != speed
            else ""
        )
        self._log(
            f"Minimum curve radius set to {radius:.0f} m (was {old:.0f} m)"
            f" from '{table}' @ {speed} km/h{note}.",
            level=_MSG_SUCCESS,
        )

    def _apply_k_from_standard(self):
        if self.standards is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "No design standard loaded."
            )
            return
        speed_text = self.v_std_speed_combo.currentText()
        if not speed_text:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Select a design speed first."
            )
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
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "No K values available for this speed in the loaded standard.",
            )
            return

        self._log(
            f"Applied @ {speed} km/h: " + "; ".join(applied),
            level=_MSG_SUCCESS,
        )

    def _load_custom_standard(self):
        filepath, _ = QFileDialog.getOpenFileName(
            self,
            "Load design standard",
            "",
            "CSV files (*.csv);;Legacy Civil3D XML (*.xml)",
        )
        if not filepath:
            return
        try:
            from .core.design_standards import load_design_standards

            new_standards = load_design_standards(filepath)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not load this standard file:\n{e}",
            )
            return
        self.standards = new_standards
        self.standards_error = None
        self._sync_standard_combos(None)
        self._refresh_standard_widgets()
        self._log(
            f"Loaded custom design standard: {new_standards.source_name}",
            level=_MSG_SUCCESS,
        )

    def _reset_builtin_standard(self):
        default = self._default_standard_file
        self._load_bundled_standards(default)
        self._sync_standard_combos(default)
        self._refresh_standard_widgets()
        if self.standards is not None:
            self._log(
                f"Reset to the bundled {default} standard.", level=_MSG_SUCCESS
            )
        else:
            QMessageBox.critical(
                self,
                "QCT Road Design Suite",
                f"Could not load the bundled standard: {self.standards_error}",
            )

    def _open_standard_builder(self):
        from qgis.PyQt.QtWidgets import QLineEdit

        dlg = QDialog(self)
        dlg.setWindowTitle("Build / edit custom standard")
        dlg.resize(720, 560)
        layout = QVBoxLayout(dlg)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Standard name:"))
        name_edit = QLineEdit()
        name_edit.setPlaceholderText("e.g. MyCouncil_2026")
        name_row.addWidget(name_edit, 1)
        layout.addLayout(name_row)

        layout.addWidget(
            QLabel("Radius table rows (Table name, Speed km/h, Radius m):")
        )
        radius_table = QTableWidget(0, 3)
        radius_table.setHorizontalHeaderLabels(
            ["Table", "Speed (km/h)", "Radius (m)"]
        )
        layout.addWidget(radius_table)
        radius_btn_row = QHBoxLayout()
        btn_add_radius = QPushButton("Add row")
        btn_add_radius.clicked.connect(
            lambda: radius_table.insertRow(radius_table.rowCount())
        )
        radius_btn_row.addWidget(btn_add_radius)
        btn_del_radius = QPushButton("Remove selected row")
        btn_del_radius.clicked.connect(
            lambda: (
                radius_table.removeRow(radius_table.currentRow())
                if radius_table.currentRow() >= 0
                else None
            )
        )
        radius_btn_row.addWidget(btn_del_radius)
        layout.addLayout(radius_btn_row)

        layout.addWidget(
            QLabel(
                "K value rows (Kind: k_ssd=stopping/crest,"
                " k_psd=passing/crest, k_hsd=headlight/sag; Speed km/h; K):"
            )
        )
        k_table = QTableWidget(0, 3)
        k_table.setHorizontalHeaderLabels(["Kind", "Speed (km/h)", "K"])
        layout.addWidget(k_table)
        k_btn_row = QHBoxLayout()
        btn_add_k = QPushButton("Add row")
        btn_add_k.clicked.connect(
            lambda: k_table.insertRow(k_table.rowCount())
        )
        k_btn_row.addWidget(btn_add_k)
        btn_del_k = QPushButton("Remove selected row")
        btn_del_k.clicked.connect(
            lambda: (
                k_table.removeRow(k_table.currentRow())
                if k_table.currentRow() >= 0
                else None
            )
        )
        k_btn_row.addWidget(btn_del_k)
        layout.addLayout(k_btn_row)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        layout.addWidget(btns)
        btns.rejected.connect(dlg.reject)

        def do_save():
            name = name_edit.text().strip()
            if not name:
                QMessageBox.warning(
                    dlg,
                    "QCT Road Design Suite",
                    "Enter a standard name first.",
                )
                return

            from .core.design_standards import (
                DesignStandards,
                export_standard_csv,
            )

            radius_tables = {}
            for r in range(radius_table.rowCount()):

                def cell(row, col, tbl=radius_table):
                    item = tbl.item(row, col)
                    return item.text().strip() if item is not None else ""

                table_name, speed_text, radius_text = (
                    cell(r, 0),
                    cell(r, 1),
                    cell(r, 2),
                )
                if not (table_name and speed_text and radius_text):
                    continue
                try:
                    speed = int(round(float(speed_text)))
                    radius = float(radius_text)
                except ValueError:
                    QMessageBox.warning(
                        dlg,
                        "QCT Road Design Suite",
                        f"Radius row {r + 1}: Speed and Radius must be"
                        " numbers.",
                    )
                    return
                radius_tables.setdefault(table_name, {})[speed] = radius

            k_ssd, k_psd, k_hsd = {}, {}, {}
            for r in range(k_table.rowCount()):

                def cell(row, col, tbl=k_table):
                    item = tbl.item(row, col)
                    return item.text().strip() if item is not None else ""

                kind, speed_text, k_text = (
                    cell(r, 0).lower(),
                    cell(r, 1),
                    cell(r, 2),
                )
                if not (kind and speed_text and k_text):
                    continue
                if kind not in ("k_ssd", "k_psd", "k_hsd"):
                    QMessageBox.warning(
                        dlg,
                        "QCT Road Design Suite",
                        f"K row {r + 1}: Kind must be k_ssd, k_psd or k_hsd.",
                    )
                    return
                try:
                    speed = int(round(float(speed_text)))
                    k = float(k_text)
                except ValueError:
                    QMessageBox.warning(
                        dlg,
                        "QCT Road Design Suite",
                        f"K row {r + 1}: Speed and K must be numbers.",
                    )
                    return
                {"k_ssd": k_ssd, "k_psd": k_psd, "k_hsd": k_hsd}[kind][
                    speed
                ] = k

            if not radius_tables and not k_ssd and not k_hsd:
                QMessageBox.warning(
                    dlg,
                    "QCT Road Design Suite",
                    "Enter at least one radius or K row before saving.",
                )
                return

            user_dir = os.path.join(self.plugin_dir, "standards_user")
            try:
                os.makedirs(user_dir, exist_ok=True)
            except Exception as e:
                self._show_error(
                    "QCT Road Design Suite",
                    f"Could not create standards_user folder: {e}",
                )
                return

            safe_name = self._safe_filename_part(name)
            filepath = os.path.join(user_dir, f"{safe_name}.csv")
            standards_obj = DesignStandards(
                source_name=f"{safe_name}.csv",
                source_path=filepath,
                radius_tables=radius_tables,
                k_ssd=k_ssd,
                k_psd=k_psd,
                k_hsd=k_hsd,
            )
            try:
                export_standard_csv(standards_obj, filepath)
            except Exception as e:
                self._show_error(
                    "QCT Road Design Suite",
                    f"Could not save the standard: {e}",
                )
                return

            self._load_bundled_standards(f"{safe_name}.csv")
            self._repopulate_standard_combos()
            self._sync_standard_combos(f"{safe_name}.csv")
            self._refresh_standard_widgets()
            self._log(
                f"Saved custom standard '{safe_name}.csv' - it'll be available"
                " every time you use this plugin from now on.",
                level=_MSG_SUCCESS,
            )
            dlg.accept()

        btns.accepted.connect(do_save)
        dlg.exec()

    def _update_source_enabled(self):
        """Enables only the controls matching the currently-selected rough
        alignment source (existing line / existing polygon / draw on
        screen), so the two inactive input methods are visibly disabled
        rather than just ignored."""
        self.line_combo.setEnabled(self.rb_line.isChecked())
        self.poly_combo.setEnabled(self.rb_polygon.isChecked())
        self.poly_pixel_size.setEnabled(self.rb_polygon.isChecked())
        self.btn_draw.setEnabled(self.rb_draw.isChecked())

    def _build_alignment_tab(self):
        from qgis.PyQt.QtWidgets import QCheckBox

        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        # ---- Left: controls ----
        controls = QWidget()
        v = QVBoxLayout(controls)

        # --- Road alignment source (moved here from the old Setting tab -
        # everything needed to run Horizontal Alignment lives in this one
        # tab now) ---
        align_box = QGroupBox("Road alignment")
        align_v = QVBoxLayout(align_box)

        self.src_group = QButtonGroup(self)
        self.rb_line = QRadioButton("Existing line layer")
        self.rb_polygon = QRadioButton(
            "Existing polygon layer (extract centerline)"
        )
        self.rb_draw = QRadioButton("Draw on screen")
        self.rb_line.setChecked(True)
        for i, rb in enumerate([self.rb_line, self.rb_polygon, self.rb_draw]):
            self.src_group.addButton(rb, i)
            align_v.addWidget(rb)

        line_row = QHBoxLayout()
        self.line_combo = QgsMapLayerComboBox()
        self.line_combo.setFilters(_LAYER_FILTER_LINE)
        line_row.addWidget(self.line_combo)
        align_v.addLayout(line_row)

        poly_row = QHBoxLayout()
        self.poly_combo = QgsMapLayerComboBox()
        self.poly_combo.setFilters(_LAYER_FILTER_POLYGON)
        poly_row.addWidget(self.poly_combo)
        poly_row.addWidget(QLabel("Raster resolution (m):"))
        self.poly_pixel_size = QDoubleSpinBox()
        self.poly_pixel_size.setRange(0.05, 50.0)
        self.poly_pixel_size.setValue(1.0)
        self.poly_pixel_size.setDecimals(2)
        poly_row.addWidget(self.poly_pixel_size)
        align_v.addLayout(poly_row)

        draw_row = QHBoxLayout()
        self.btn_draw = QPushButton("Start drawing on canvas")
        self.btn_draw.clicked.connect(self._start_drawing)
        draw_row.addWidget(self.btn_draw)
        self.lbl_draw_status = QLabel("No line drawn yet")
        draw_row.addWidget(self.lbl_draw_status)
        align_v.addLayout(draw_row)

        v.addWidget(align_box)

        for rb in (self.rb_line, self.rb_polygon, self.rb_draw):
            rb.toggled.connect(self._update_source_enabled)
        self._update_source_enabled()

        v.addWidget(self._build_standard_source_group())

        # --- Design standard (radius by design speed) ---
        std_box = QGroupBox("From design standard")
        std_form = QFormLayout(std_box)

        self.h_std_table_combo = QComboBox()
        self.h_std_table_combo.currentTextChanged.connect(
            self._on_h_standard_table_changed
        )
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
        self.spin_sample.setRange(0.1, 100.0)
        self.spin_sample.setDecimals(2)
        self.spin_sample.setSingleStep(0.1)
        self.spin_sample.setValue(1.0)
        self.spin_sample.setSuffix(" m")
        # Not shown as its own control - it's the density of the OUTPUT
        # line's vertices (and the offset-envelope check's resolution),
        # not a design input; 5m is a sensible fixed default nobody
        # actually needs to tune, so keep the underlying widget (all the
        # existing .spin_sample.value() call sites stay unchanged) but
        # don't clutter the form with a control for it.

        v.addWidget(form_box)

        # --- Offset envelope (informational - flags, doesn't force-fit) ---
        offset_box = QGroupBox("Offset envelope (both sides, informational)")
        offset_form = QFormLayout(offset_box)

        self.chk_check_offset = QCheckBox(
            "Flag sections outside this envelope"
        )
        self.chk_check_offset.setToolTip(
            "The fitted alignment isn't force-constrained to this corridor - "
            "a curve may still need to bulge out to meet the minimum radius. "
            "This just flags (in red) where it does, against the rough input "
            "line as the reference."
        )
        offset_form.addRow(self.chk_check_offset)

        self.spin_min_offset_h = QDoubleSpinBox()
        self.spin_min_offset_h.setRange(-1000.0, 0.0)
        self.spin_min_offset_h.setValue(-10.0)
        self.spin_min_offset_h.setSuffix(" m")
        offset_form.addRow("Min offset (left, -):", self.spin_min_offset_h)

        self.spin_max_offset_h = QDoubleSpinBox()
        self.spin_max_offset_h.setRange(0.0, 1000.0)
        self.spin_max_offset_h.setValue(10.0)
        self.spin_max_offset_h.setSuffix(" m")
        offset_form.addRow("Max offset (right, +):", self.spin_max_offset_h)

        v.addWidget(offset_box)

        self.btn_run = QPushButton("Auto-create horizontal alignment")
        self.btn_run.clicked.connect(self._run_alignment)
        v.addWidget(self.btn_run)

        self.btn_load_alignment = QPushButton("Load alignment for editing...")
        self.btn_load_alignment.setToolTip(
            "Load an alignment back into this editable chart, so you can "
            "fix, edit, or report on an existing design, not only make a "
            "new one. Accepts either a JSON sidecar (auto-saved next to "
            "its GeoPackage) for an EXACT reload of the original PIs and "
            "radii, or a plain .gpkg/.shp line file, which fits curves "
            "to it fresh from the parameters above (an approximate "
            "reload - a plain line has no per-PI radius data)."
        )
        self.btn_load_alignment.clicked.connect(
            self._load_alignment_for_editing
        )
        v.addWidget(self.btn_load_alignment)

        self.btn_reverse_align = QPushButton("Reverse direction")
        self.btn_reverse_align.setToolTip(
            "Flips the alignment end-for-end - chainage 0 becomes the "
            "current end, and vice versa. For when a rough line ended up "
            "digitised (or an existing alignment ended up loaded) "
            "running the wrong way."
        )
        self.btn_reverse_align.clicked.connect(self._reverse_align_direction)
        v.addWidget(self.btn_reverse_align)

        edit_row = QHBoxLayout()
        self.btn_undo_align_edit = QPushButton("Undo last edit")
        self.btn_undo_align_edit.clicked.connect(self._undo_align_edit)
        self.btn_undo_align_edit.setEnabled(False)
        edit_row.addWidget(self.btn_undo_align_edit)

        self.btn_update_align_layer = QPushButton(
            "Update map layer from edits"
        )
        self.btn_update_align_layer.clicked.connect(
            self._update_alignment_layer
        )
        self.btn_update_align_layer.setEnabled(False)
        edit_row.addWidget(self.btn_update_align_layer)
        v.addLayout(edit_row)

        from qgis.PyQt.QtWidgets import QCheckBox

        self.chk_align_edit_mode = QCheckBox(
            "Edit alignment on chart (drag / add / delete PIs)"
        )
        self.chk_align_edit_mode.setToolTip(
            "Off by default so panning/zooming to inspect the alignment "
            "can't accidentally move a PI. Turn on to drag, add "
            "(double-click), or delete (right-click) PIs directly on the "
            "chart; double-click a PI either way to edit its radius."
        )
        v.addWidget(self.chk_align_edit_mode)

        edit_help = QLabel(
            "Chart controls: drag anywhere to pan, scroll to zoom (scale "
            "only, doesn't move the view). With 'Edit alignment' on: drag "
            "a PI to move it, double-click the alignment to add one, "
            "right-click a PI to delete it (the start/end PI is "
            "protected). Double-click a PI to edit its radius, on or off."
        )
        edit_help.setWordWrap(True)
        edit_help.setStyleSheet("color: gray; font-size: 10px;")
        v.addWidget(edit_help)

        v.addWidget(QLabel("PI / curve summary:"))
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            [
                "PI Chainage",
                "Deflection (deg)",
                "Radius (m)",
                "Tangent len (m)",
                "Status",
            ]
        )
        self.table.itemChanged.connect(self._on_pi_table_item_changed)
        v.addWidget(self.table)
        radius_edit_help = QLabel(
            "Double-click Radius to set that PI's own curve radius "
            "(overrides the minimum curve radius above, for that PI only)."
        )
        radius_edit_help.setWordWrap(True)
        radius_edit_help.setStyleSheet("color: gray; font-size: 10px;")
        v.addWidget(radius_edit_help)

        v.addWidget(QLabel("Alignment report (chainage / bearing / radius):"))
        self.align_report_table = QTableWidget(0, 7)
        self.align_report_table.setHorizontalHeaderLabels(
            [
                "Type",
                "CH start",
                "CH end",
                "Length (m)",
                "Bearing start",
                "Bearing end",
                "Radius (m) / Dir",
            ]
        )
        v.addWidget(self.align_report_table)

        v.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(controls)
        scroll.setMinimumWidth(300)
        splitter.addWidget(scroll)

        # ---- Right: interactive plan-view chart ----
        chart_widget = QWidget()
        chart_v = QVBoxLayout(chart_widget)
        chart_v.setContentsMargins(4, 4, 4, 4)

        tick_row = QHBoxLayout()
        tick_row.addWidget(QLabel("Chainage tick interval:"))
        self.spin_align_tick_interval = QDoubleSpinBox()
        self.spin_align_tick_interval.setRange(1.0, 10000.0)
        self.spin_align_tick_interval.setValue(100.0)
        self.spin_align_tick_interval.setSuffix(" m")
        self.spin_align_tick_interval.valueChanged.connect(
            lambda _: self._redraw_alignment_chart()
        )
        tick_row.addWidget(self.spin_align_tick_interval)
        tick_row.addStretch(1)
        chart_v.addLayout(tick_row)

        self._align_canvas = None
        self._align_figure = None
        self._align_ax = None
        self._align_pis = []
        self._rough_points_cache = []
        self._align_drag_index = None
        self._align_pis_undo = None
        self._align_cursor_artists = []
        self._align_view_initialized = False
        self._align_pan_start = None
        try:
            from matplotlib.figure import Figure

            try:
                from matplotlib.backends.backend_qtagg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            except ImportError:
                from matplotlib.backends.backend_qt5agg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            self._align_figure = Figure(figsize=(8, 7))
            self._align_canvas = FigureCanvas(self._align_figure)
            self._align_canvas.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
            )
            self._align_canvas.setMinimumSize(300, 250)
            self._align_ax = self._align_figure.add_subplot(111)
            chart_v.addWidget(self._align_canvas, 1)

            self.align_cursor_label = QLabel(
                "Move the cursor over the chart to read chainage - scroll to"
                " zoom (centred, doesn't pan), 'Reset view' below to fit the"
                " whole alignment again"
            )
            self.align_cursor_label.setStyleSheet("font-family: monospace;")
            chart_v.addWidget(self.align_cursor_label)

            btn_reset_align_view = QPushButton(
                "Reset view (fit whole alignment)"
            )
            btn_reset_align_view.clicked.connect(self._reset_align_view)
            chart_v.addWidget(btn_reset_align_view)

            self._align_canvas.mpl_connect(
                "motion_notify_event", self._on_align_hover
            )
            self._align_canvas.mpl_connect(
                "button_press_event", self._on_align_press
            )
            self._align_canvas.mpl_connect(
                "button_release_event", self._on_align_release
            )
            self._align_canvas.mpl_connect(
                "scroll_event", self._on_align_scroll
            )
        except ImportError:
            chart_v.addWidget(
                QLabel(
                    "matplotlib is not available - the plan-view chart can't"
                    " be drawn, but alignment generation still works."
                )
            )

        splitter.addWidget(chart_widget)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([340, 900])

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
            "finish, Esc to cancel"
        )
        self.showMinimized()

    def _on_line_drawn(self, points):
        # Defensive: if this ever fires without _start_drawing having run
        # (shouldn't happen, but a stale/missing reference here would
        # otherwise raise AttributeError and abort silently rather than
        # just leaving the canvas on its default tool).
        prev_tool = getattr(self, "_prev_map_tool", None)
        self.canvas.setMapTool(prev_tool)
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if not points:
            self.lbl_draw_status.setText(
                "Drawing cancelled - no line captured"
            )
            return
        if len(points) < 2:
            self.lbl_draw_status.setText(
                "Only 1 point was clicked - need at least 2, try again"
            )
            return
        self.drawn_points = points
        self.lbl_draw_status.setText(f"Captured {len(points)} vertices")
        self._save_drawn_line_layer(points)

    def _save_drawn_line_layer(self, points):
        """Saves the manually-drawn rough alignment as an actual layer -
        added to the map (and auto-saved to GeoPackage if a working
        folder is set), the same as every other output this plugin
        produces, rather than only living in memory until 'Auto-create
        horizontal alignment' consumes it."""
        try:
            crs = QgsProject.instance().crs()
            layer = QgsVectorLayer(
                f"LineString?crs={crs.authid()}",
                "QCT Drawn Rough Alignment",
                "memory",
            )
            prov = layer.dataProvider()
            feat = QgsFeature(layer.fields())
            feat.setGeometry(QgsGeometry.fromPolylineXY(list(points)))
            prov.addFeature(feat)
            layer.updateExtents()
            self._add_layer_to_group(layer)
            self._auto_save_gpkg(layer, "horizontal_drawn_rough_alignment")
        except Exception as e:
            self._log(
                f"Could not save the drawn line as a layer: {e}",
                level=_MSG_WARNING,
            )

    # ------------------------------------------------------------------
    # Rough alignment collection
    # ------------------------------------------------------------------
    def _collect_rough_points(self):
        """Returns list[(x, y)] in project CRS from the active source."""
        if self.rb_line.isChecked():
            layer = self.line_combo.currentLayer()
            if layer is None:
                raise ValueError(
                    "Select an existing line layer for the road alignment."
                )
            feats = list(layer.getFeatures())
            if not feats:
                raise ValueError("The selected line layer has no features.")
            # Use the same chainage-aware multi-feature merge as everywhere
            # else in the plugin, not just the first feature's geometry -
            # a QCT-generated Horizontal Alignment layer has one feature
            # PER ELEMENT (tangent/curve), so reading only feats[0] would
            # silently capture just the first short segment and drop the
            # rest of the alignment.
            geom = qctcore.alignment_layer_to_single_geometry(layer, feats)
            pts = self._geometry_to_points(geom)
            return self._to_project_crs(pts, layer)

        elif self.rb_polygon.isChecked():
            layer = self.poly_combo.currentLayer()
            if layer is None:
                raise ValueError(
                    "Select an existing polygon layer for the road corridor."
                )
            feats = list(layer.getFeatures())
            if not feats:
                raise ValueError("The selected polygon layer has no features.")
            geom = feats[0].geometry()
            geom_pts = self._to_project_crs(
                self._geometry_to_points(geom), layer
            )
            return self._extract_centerline_from_polygon(
                geom_pts, self.poly_pixel_size.value()
            )

        else:  # draw on screen
            if not self.drawn_points:
                raise ValueError(
                    "Draw a rough alignment on the canvas first "
                    "('Start drawing on canvas' in the Setting tab)."
                )
            return [(p.x(), p.y()) for p in self.drawn_points]

    @staticmethod
    def _geometry_to_points(geom):
        if geom.isMultipart():
            if geom.type() == _LINE_GEOMETRY:
                parts = geom.asMultiPolyline()
                pts = parts[0] if parts else []
            else:
                parts = geom.asMultiPolygon()
                pts = parts[0][0] if parts else []
        else:
            if geom.type() == _LINE_GEOMETRY:
                pts = geom.asPolyline()
            else:
                pts = geom.asPolygon()[0]
        return pts

    def _to_project_crs(self, pts, layer):
        from qgis.core import QgsCoordinateTransform

        project_crs = QgsProject.instance().crs()
        if layer.crs() != project_crs:
            xform = QgsCoordinateTransform(
                layer.crs(), project_crs, QgsProject.instance()
            )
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
            raise ValueError(
                "Polygon extent is too large for the chosen raster "
                "resolution - increase 'Raster resolution (m)'."
            )

        # Rasterise ring via matplotlib.path point-in-polygon test on a grid
        # (dependency-free relative to GDAL, keeps this module self-contained)
        from matplotlib.path import Path as MplPath

        gx = minx + (np.arange(width) + 0.5) * pixel_size
        gy = maxy - (np.arange(height) + 0.5) * pixel_size
        gxx, gyy = np.meshgrid(gx, gy)
        poly_path = MplPath(ring_points)
        mask = poly_path.contains_points(
            np.column_stack([gxx.ravel(), gyy.ravel()])
        ).reshape(height, width)

        return polygon_mask_to_centerline(mask, pixel_size, minx, maxy)

    # ------------------------------------------------------------------
    # Run horizontal alignment
    # ------------------------------------------------------------------
    def _run_alignment(self):
        self._align_view_initialized = (
            False  # a fresh alignment should auto-fit, not keep the old zoom
        )
        try:
            rough = self._collect_rough_points()
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Design Suite", str(e))
            return
        except ImportError as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Missing dependency: {e}\nCenterline extraction needs numpy "
                "and matplotlib available in the QGIS Python environment.",
            )
            return

        if len(rough) < 2:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Rough alignment needs at least 2 points.",
            )
            return

        check_offset = self.chk_check_offset.isChecked()
        try:
            result = build_alignment(
                rough,
                min_radius=self.spin_min_radius.value(),
                min_section=self.spin_min_section.value(),
                transition_length=0.0,
                sample_interval=self.spin_sample.value(),
                min_offset=(
                    self.spin_min_offset_h.value() if check_offset else None
                ),
                max_offset=(
                    self.spin_max_offset_h.value() if check_offset else None
                ),
            )
        except (
            Exception
        ) as e:  # geometry engine raises plain ValueError/RuntimeError
            self._show_error(
                "QCT Road Design Suite", f"Alignment generation failed: {e}"
            )
            return

        self._alignment_result = result
        self._rough_points_cache = rough
        self._align_frozen_params = {
            "min_radius": self.spin_min_radius.value(),
            "min_section": self.spin_min_section.value(),
        }
        self._align_pis = (
            result.pis
        )  # same list object fit_curves_for_pis will keep mutating
        self._align_pis_undo = None
        self.btn_undo_align_edit.setEnabled(False)
        self.btn_update_align_layer.setEnabled(True)
        self._populate_table(result)
        self._populate_align_report_table(result)
        self._add_output_layer(result)
        self._redraw_alignment_chart()

        if result.warnings:
            self._log(
                f"Alignment generated with {len(result.warnings)} warning(s) -"
                " see the table for PIs that could not meet the constraints.",
                level=_MSG_WARNING,
            )
        else:
            self._log(
                "Horizontal alignment generated successfully.",
                level=_MSG_SUCCESS,
            )

    def _populate_table(self, result):
        self._suppress_pi_table_edit = True
        self.table.setRowCount(len(result.curves))
        for row, c in enumerate(result.curves):
            status = "OK" if c.ok else c.message
            chainage_text = (
                f"{result.pi_chainages[c.pi_index]:.2f}"
                if c.pi_index < len(result.pi_chainages)
                else str(c.pi_index)
            )
            values = [
                chainage_text,
                f"{c.deflection_deg:.2f}",
                f"{c.radius:.1f}",
                f"{c.tangent_length:.1f}",
                status,
            ]
            for col, val in enumerate(values):
                item = QTableWidgetItem(val)
                if not c.ok:
                    item.setBackground(Qt.GlobalColor.yellow)
                if col == 2:
                    # Only Radius is user-editable - it's the one column
                    # that's actually an input, not a computed result.
                    item.setData(Qt.ItemDataRole.UserRole, c.pi_index)
                else:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, col, item)
        self.table.resizeColumnsToContents()
        self._suppress_pi_table_edit = False

    def _on_pi_table_item_changed(self, item):
        if (
            getattr(self, "_suppress_pi_table_edit", False)
            or item.column() != 2
        ):
            return
        pi_index = item.data(Qt.ItemDataRole.UserRole)
        if (
            pi_index is None
            or not self._align_pis
            or pi_index >= len(self._align_pis)
        ):
            return
        text = item.text().strip()
        try:
            new_radius = float(text) if text else None
        except ValueError:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Radius must be a number."
            )
            self._populate_table(self._alignment_result)
            return
        if new_radius is not None and new_radius <= 0:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Radius must be positive."
            )
            self._populate_table(self._alignment_result)
            return

        from .core.geometry_alignment import PI

        old_pi = self._align_pis[pi_index]
        self._push_align_undo()
        self._align_pis[pi_index] = PI(
            old_pi.x, old_pi.y, old_pi.chainage, new_radius
        )
        self._recompute_alignment_from_pis()
        self._log(
            f"PI {pi_index}: radius set to "
            f"{new_radius if new_radius is not None else 'global minimum'}.",
            level=_MSG_SUCCESS,
        )

    def _populate_align_report_table(self, result):
        from .core.geometry_alignment import build_alignment_report

        report = build_alignment_report(result)
        self.align_report_table.setRowCount(len(report))
        for row, e in enumerate(report):
            radius_dir = (
                f"{e['radius']:.1f} {e['direction']}"
                if e["radius"] is not None
                else ""
            )
            values = [
                e["element_type"],
                f"{e['chainage_start']:.2f}",
                f"{e['chainage_end']:.2f}",
                f"{e['length']:.2f}",
                f"{e['bearing_start_deg']:.2f}",
                f"{e['bearing_end_deg']:.2f}",
                radius_dir,
            ]
            for col, val in enumerate(values):
                self.align_report_table.setItem(
                    row, col, QTableWidgetItem(val)
                )
        self.align_report_table.resizeColumnsToContents()

    def _add_output_layer(self, result):
        crs = QgsProject.instance().crs()
        layer = qctcore.build_horizontal_layer(result, crs)
        self._add_layer_to_group(layer)
        self._last_alignment_layer = layer
        self._auto_save_gpkg(layer, "horizontal_alignment")
        self._auto_save_alignment_pis(result)
        # Keep the Vertical Alignment tab's picker pointed at the layer we
        # just built, without forcing the user to reselect it.
        if hasattr(self, "vert_align_combo"):
            self.vert_align_combo.setLayer(layer)

    def _auto_save_alignment_pis(self, result):
        """Saves the exact PI list (+ the fit parameters used) as a small
        JSON sidecar next to the auto-saved GeoPackage. This is what makes
        an alignment re-loadable for editing later - the output line
        geometry alone doesn't carry enough information to reconstruct
        the same PIs, and re-running the auto-fit algorithm on that line
        would give an APPROXIMATION, not the original alignment, which
        isn't good enough when the point is to fix/edit/report on the
        real thing rather than a fresh design."""
        if (
            not getattr(self, "chk_autosave_gpkg", None)
            or not self.chk_autosave_gpkg.isChecked()
        ):
            return None
        folder = self._get_working_folder()
        if not folder:
            return None
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception:
            return None

        import json

        project_part = self._safe_filename_part(self._get_project_name())
        filepath = os.path.join(
            folder, f"{project_part}_horizontal_alignment_pis.json"
        )
        data = {
            "format": "qct_horizontal_alignment_v1",
            "project_name": self._get_project_name(),
            "min_radius": self.spin_min_radius.value(),
            "min_section": self.spin_min_section.value(),
            "sample_interval": self.spin_sample.value(),
            "pis": [
                {"x": p.x, "y": p.y, "radius": p.radius} for p in result.pis
            ],
        }
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            self._log(
                f"Could not save the alignment PI file: {e}",
                level=_MSG_WARNING,
            )
            return None
        return filepath

    def _reverse_align_direction(self):
        if not self._align_pis:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Generate or load an alignment first.",
            )
            return
        self._push_align_undo()
        from .core.geometry_alignment import PI

        self._align_pis = [
            PI(p.x, p.y, radius=p.radius) for p in reversed(self._align_pis)
        ]
        # extent is the same but direction flipped - re-fit is clearer
        self._align_view_initialized = False
        self._recompute_alignment_from_pis()
        self._log(
            "Alignment direction reversed - chainage 0 is now at the other"
            " end.",
            level=_MSG_SUCCESS,
        )

    def _load_alignment_for_editing(self):
        start_dir = self._get_working_folder() or ""
        filepath, _ = QFileDialog.getOpenFileName(
            self,
            "Load alignment for editing",
            start_dir,
            "All supported (*.json *.gpkg *.shp);;"
            "QCT alignment JSON, exact reload (*.json);;"
            "GeoPackage (*.gpkg);;Shapefile (*.shp)",
        )
        if not filepath:
            return
        ext = filepath.rsplit(".", 1)[-1].lower() if "." in filepath else ""
        if ext == "json":
            self._load_alignment_from_json(filepath)
        elif ext in ("gpkg", "shp"):
            self._load_alignment_from_vector_file(filepath)
        else:
            self._show_error(
                "QCT Road Design Suite",
                f"Unrecognised file type '.{ext}' - expected .json, .gpkg, or"
                " .shp.",
            )

    def _load_alignment_from_json(self, filepath):
        import json

        try:
            with open(filepath, encoding="utf-8") as f:
                data = json.load(f)
            if data.get("format") != "qct_horizontal_alignment_v1":
                raise ValueError(
                    "Not a QCT horizontal alignment file (unrecognised"
                    " format)."
                )
            pi_data = data.get("pis", [])
            if len(pi_data) < 2:
                raise ValueError("File has fewer than 2 PIs.")
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Could not load alignment: {e}"
            )
            return

        from .core.geometry_alignment import PI

        pis = [PI(p["x"], p["y"], radius=p.get("radius")) for p in pi_data]

        if "min_radius" in data:
            self.spin_min_radius.setValue(data["min_radius"])
        if "min_section" in data:
            self.spin_min_section.setValue(data["min_section"])
        if "sample_interval" in data:
            self.spin_sample.setValue(data["sample_interval"])
        self._align_frozen_params = {
            "min_radius": data.get("min_radius", self.spin_min_radius.value()),
            "min_section": data.get(
                "min_section", self.spin_min_section.value()
            ),
        }

        self._align_view_initialized = (
            False  # loaded alignment should auto-fit, not keep the old zoom
        )
        self._align_pis = pis
        self._align_pis_undo = None
        self.btn_undo_align_edit.setEnabled(False)
        self._recompute_alignment_from_pis()
        self._log(
            f"Loaded alignment for editing from {filepath} ({len(pis)} PIs,"
            " exact reload) - drag/add/delete PIs as needed, same as a"
            " freshly-generated one.",
            level=_MSG_SUCCESS,
        )

    def _load_alignment_from_vector_file(self, filepath):
        """Loads a rough alignment for editing from a .gpkg/.shp LINE
        file on disk (not one of this plugin's own JSON sidecars) - e.g.
        a previously-exported QCT Horizontal Alignment layer, or any
        other line source. Fits curves to it fresh from the current
        Horizontal alignment parameters (same as Auto-create), giving an
        immediately-viewable, editable starting point. This is
        necessarily an APPROXIMATE reload - a plain line has no per-PI
        radius data the way a JSON sidecar does - so PIs are re-derived
        by simplifying the line's own geometry."""
        layer = QgsVectorLayer(filepath, "QCT temp alignment source", "ogr")
        if not layer.isValid():
            self._show_error(
                "QCT Road Design Suite",
                f"Could not open '{filepath}' as a vector layer.",
            )
            return
        feats = list(layer.getFeatures())
        if not feats:
            self._show_error(
                "QCT Road Design Suite", "The selected file has no features."
            )
            return

        try:
            geom = qctcore.alignment_layer_to_single_geometry(layer, feats)
            pts = self._geometry_to_points(geom)
            rough = self._to_project_crs(pts, layer)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not read the alignment geometry: {e}",
            )
            return
        if len(rough) < 2:
            self._show_error(
                "QCT Road Design Suite",
                "The alignment geometry has fewer than 2 points.",
            )
            return

        from .core.geometry_alignment import build_alignment

        check_offset = self.chk_check_offset.isChecked()
        try:
            result = build_alignment(
                rough,
                min_radius=self.spin_min_radius.value(),
                min_section=self.spin_min_section.value(),
                transition_length=0.0,
                sample_interval=self.spin_sample.value(),
                min_offset=(
                    self.spin_min_offset_h.value() if check_offset else None
                ),
                max_offset=(
                    self.spin_max_offset_h.value() if check_offset else None
                ),
            )
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not fit curves to this alignment: {e}",
            )
            return

        self._align_view_initialized = False
        self._alignment_result = result
        self._rough_points_cache = rough
        self._align_frozen_params = {
            "min_radius": self.spin_min_radius.value(),
            "min_section": self.spin_min_section.value(),
        }
        self._align_pis = result.pis
        self._align_pis_undo = None
        self.btn_undo_align_edit.setEnabled(False)
        self.btn_update_align_layer.setEnabled(True)
        self._populate_table(result)
        self._populate_align_report_table(result)
        self._redraw_alignment_chart()
        self._log(
            f"Loaded alignment for editing from {filepath} ({len(result.pis)}"
            " PIs, re-fit from the line's own geometry - not an exact reload,"
            " since a plain line has no per-PI radius data; use a JSON"
            " sidecar for that).",
            level=_MSG_SUCCESS,
        )

    def _update_alignment_layer(self):
        if self._alignment_result is None:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Generate a horizontal alignment first.",
            )
            return
        self._add_output_layer(self._alignment_result)
        self._log(
            "Map layer updated from the current edits.", level=_MSG_SUCCESS
        )

    # ------------------------------------------------------------------
    # Interactive PI editing: drag to move, double-click to add,
    # right-click to delete. Recomputes via fit_curves_for_pis() (NOT the
    # full RDP auto-extraction) after every edit, so manual PI placement
    # is respected as-is.
    # ------------------------------------------------------------------
    def _align_pi_pixel_pos(self, pi):
        return self._align_ax.transData.transform((pi.x, pi.y))

    def _find_nearest_align_pi(self, event, tolerance_px=10):
        if not self._align_pis or event.x is None or event.y is None:
            return None
        best_idx, best_dist = None, tolerance_px + 1
        for i, pi in enumerate(self._align_pis):
            px, py = self._align_pi_pixel_pos(pi)
            d = math.hypot(px - event.x, py - event.y)
            if d < best_dist:
                best_dist, best_idx = d, i
        return best_idx if best_dist <= tolerance_px else None

    def _on_align_press(self, event):
        if self._align_ax is None or event.inaxes != self._align_ax:
            return
        edit_on = self.chk_align_edit_mode.isChecked()
        idx = self._find_nearest_align_pi(event) if self._align_pis else None
        if event.button == 1:
            if edit_on and idx is not None:
                if event.dblclick:
                    self._edit_pi_radius(idx)
                else:
                    self._push_align_undo()
                    self._align_drag_index = idx
            elif (
                edit_on
                and event.dblclick
                and event.xdata is not None
                and event.ydata is not None
            ):
                self._insert_align_pi_at(event.xdata, event.ydata)
            elif idx is not None and event.dblclick:
                # Radius editing works even with 'Edit alignment' off -
                # it's not a move/add/delete, just changing a value.
                self._edit_pi_radius(idx)
            elif event.xdata is not None and event.ydata is not None:
                # Not editing this click - pan instead. Available
                # regardless of edit mode (dragging a PI, when edit mode
                # is on, already took the branch above and never reaches
                # here).
                self._align_pan_start = {
                    "x_pixel": event.x,
                    "y_pixel": event.y,
                    "xlim": self._align_ax.get_xlim(),
                    "ylim": self._align_ax.get_ylim(),
                }
        elif event.button == 3:
            if edit_on and idx is not None:
                self._delete_align_pi(idx)

    def _edit_pi_radius(self, pi_index):
        """Double-clicking a PI on the chart edits its radius directly,
        the same override the PI table's Radius column supports - just
        without needing to find that PI's row in the table first."""
        from qgis.PyQt.QtWidgets import QInputDialog

        current = self._align_pis[pi_index].radius
        current_text = f"{current:.2f}" if current is not None else ""
        text, ok = QInputDialog.getText(
            self,
            "QCT Road Design Suite",
            f"Radius for PI {pi_index} (m) - blank to use the minimum "
            "curve radius above:",
            text=current_text,
        )
        if not ok:
            return
        text = text.strip()
        try:
            new_radius = float(text) if text else None
        except ValueError:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Radius must be a number."
            )
            return
        if new_radius is not None and new_radius <= 0:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Radius must be positive."
            )
            return

        from .core.geometry_alignment import PI

        old_pi = self._align_pis[pi_index]
        self._push_align_undo()
        self._align_pis[pi_index] = PI(
            old_pi.x, old_pi.y, old_pi.chainage, new_radius
        )
        self._recompute_alignment_from_pis()
        self._log(
            f"PI {pi_index}: radius set to "
            f"{new_radius if new_radius is not None else 'global minimum'}.",
            level=_MSG_SUCCESS,
        )

    def _on_align_release(self, event):
        if self._align_drag_index is not None:
            self._align_drag_index = None
            self._recompute_alignment_from_pis()
        self._align_pan_start = None

    def _on_align_scroll(self, event):
        """Scroll to zoom, centred on the current view centre - deliberately
        NOT centred on the cursor position and with no pan tool available
        at all, so zooming only ever changes scale, never XY position."""
        if self._align_ax is None or event.inaxes != self._align_ax:
            return
        ax = self._align_ax
        xlim, ylim = ax.get_xlim(), ax.get_ylim()
        cx = (xlim[0] + xlim[1]) / 2.0
        cy = (ylim[0] + ylim[1]) / 2.0
        factor = 0.85 if event.button == "up" else (1.0 / 0.85)
        half_w = (xlim[1] - xlim[0]) / 2.0 * factor
        half_h = (ylim[1] - ylim[0]) / 2.0 * factor
        ax.set_xlim(cx - half_w, cx + half_w)
        ax.set_ylim(cy - half_h, cy + half_h)
        self._align_view_initialized = True
        self._align_canvas.draw_idle()

    def _reset_align_view(self):
        self._align_view_initialized = False
        self._redraw_alignment_chart()

    def _on_align_hover(self, event):
        if self._align_ax is None:
            return
        if self._align_drag_index is not None:
            self._drag_align_pi_live(event)
            return
        pan = getattr(self, "_align_pan_start", None)
        if pan is not None:
            if event.x is not None and event.y is not None:
                ax = self._align_ax
                bbox = ax.get_window_extent()
                xlim0, ylim0 = pan["xlim"], pan["ylim"]
                if bbox.width > 0 and bbox.height > 0:
                    dx_pixel = event.x - pan["x_pixel"]
                    dy_pixel = event.y - pan["y_pixel"]
                    dx_data = dx_pixel * (xlim0[1] - xlim0[0]) / bbox.width
                    dy_data = dy_pixel * (ylim0[1] - ylim0[0]) / bbox.height
                    ax.set_xlim(xlim0[0] - dx_data, xlim0[1] - dx_data)
                    ax.set_ylim(ylim0[0] - dy_data, ylim0[1] - dy_data)
                    self._align_view_initialized = True
                    self._align_canvas.draw_idle()
            return
        for artist in self._align_cursor_artists:
            artist.remove()
        self._align_cursor_artists = []
        if (
            event.inaxes != self._align_ax
            or event.xdata is None
            or self._alignment_result is None
            or not self._alignment_result.polyline
        ):
            self.align_cursor_label.setText(
                "Move the cursor over the chart to read chainage"
            )
            self._align_canvas.draw_idle()
            return

        poly = self._alignment_result.polyline
        stations = self._alignment_result.stations
        # Project onto each SEGMENT (not just snap to the nearest sample
        # vertex) and interpolate chainage along it - vertex-snapping was
        # both coarse (resolution limited to the sample interval) and,
        # worse, wrong specifically around tight curves: two points on
        # different parts of a tight loop can be close in plan while far
        # apart in chainage, and snapping to the nearest vertex could pick
        # the wrong part of the curve entirely.
        best_pt, best_chainage, best_d = poly[0], stations[0], None
        for i in range(len(poly) - 1):
            ax_, ay_ = poly[i]
            bx_, by_ = poly[i + 1]
            dx, dy = bx_ - ax_, by_ - ay_
            seg_len2 = dx * dx + dy * dy
            if seg_len2 == 0:
                continue
            t = (
                (event.xdata - ax_) * dx + (event.ydata - ay_) * dy
            ) / seg_len2
            t = max(0.0, min(1.0, t))
            px, py = ax_ + t * dx, ay_ + t * dy
            d = (px - event.xdata) ** 2 + (py - event.ydata) ** 2
            if best_d is None or d < best_d:
                best_d = d
                best_pt = (px, py)
                best_chainage = stations[i] + t * (
                    stations[i + 1] - stations[i]
                )
        x, y = best_pt
        self._align_cursor_artists.append(
            self._align_ax.plot(
                [x], [y], "o", color="crimson", markersize=6, zorder=6
            )[0]
        )
        self.align_cursor_label.setText(
            f"Nearest chainage: {best_chainage:8.1f} m"
        )
        self._align_canvas.draw_idle()

    def _drag_align_pi_live(self, event):
        if (
            event.inaxes != self._align_ax
            or event.xdata is None
            or event.ydata is None
        ):
            return
        from .core.geometry_alignment import PI

        idx = self._align_drag_index
        old_pi = self._align_pis[idx]
        # Preserve any per-PI radius override across the move - a plain
        # PI(x, y) here would silently reset it to the global default.
        self._align_pis[idx] = PI(
            event.xdata, event.ydata, old_pi.chainage, old_pi.radius
        )
        self._recompute_alignment_from_pis(idle=True)

    def _insert_align_pi_at(self, x, y):
        if len(self._align_pis) < 2:
            return
        best_seg, best_d = 0, None
        for i in range(len(self._align_pis) - 1):
            a, b = self._align_pis[i], self._align_pis[i + 1]
            dx, dy = b.x - a.x, b.y - a.y
            seg_len2 = dx * dx + dy * dy
            if seg_len2 == 0:
                continue
            t = min(
                max(((x - a.x) * dx + (y - a.y) * dy) / seg_len2, 0.0), 1.0
            )
            px, py = a.x + t * dx, a.y + t * dy
            d = (x - px) ** 2 + (y - py) ** 2
            if best_d is None or d < best_d:
                best_d, best_seg = d, i

        from .core.geometry_alignment import PI

        self._push_align_undo()
        self._align_pis.insert(best_seg + 1, PI(x, y))
        self._recompute_alignment_from_pis()
        self._log("Added a PI.", level=_MSG_INFO)

    def _delete_align_pi(self, idx):
        if idx == 0 or idx == len(self._align_pis) - 1:
            self._log(
                "Can't delete the first/last PI - it's the alignment's"
                " start/end.",
                level=_MSG_WARNING,
            )
            return
        self._push_align_undo()
        self._align_pis.pop(idx)
        self._recompute_alignment_from_pis()
        self._log("Deleted a PI.", level=_MSG_INFO)

    def _push_align_undo(self):
        from .core.geometry_alignment import PI

        self._align_pis_undo = [PI(p.x, p.y) for p in self._align_pis]
        self.btn_undo_align_edit.setEnabled(True)

    def _undo_align_edit(self):
        if self._align_pis_undo is None:
            QMessageBox.information(
                self, "QCT Road Design Suite", "Nothing to undo."
            )
            return
        self._align_pis = self._align_pis_undo
        self._align_pis_undo = None
        self.btn_undo_align_edit.setEnabled(False)
        self._recompute_alignment_from_pis()

    def _recompute_alignment_from_pis(self, idle=False):
        from .core.geometry_alignment import (
            fit_curves_for_pis,
            check_offset_envelope,
        )

        # Use the min_radius/min_section that were active when this
        # alignment was CREATED (Auto-create or Load for editing), not
        # whatever the spinboxes currently show - otherwise moving a PI
        # after later changing those fields (e.g. while preparing a
        # DIFFERENT alignment) would silently reshape every PI without an
        # explicit radius override, with no indication that's why the
        # alignment just changed shape.
        frozen = getattr(self, "_align_frozen_params", None)
        min_radius = (
            frozen["min_radius"] if frozen else self.spin_min_radius.value()
        )
        min_section = (
            frozen["min_section"] if frozen else self.spin_min_section.value()
        )
        try:
            result = fit_curves_for_pis(
                self._align_pis,
                min_radius=min_radius,
                min_section=min_section,
                transition_length=0.0,
                sample_interval=self.spin_sample.value(),
            )
        except Exception:
            return

        if not idle:
            # These are all O(n) or worse (the offset-envelope check is
            # O(polyline points x rough-line points)) - skip them during a
            # live drag (idle=True, fired on every mouse-move event) and
            # only do them once, when the drag actually finishes. Doing
            # this work on every intermediate drag frame is what made the
            # UI freeze on a long or densely-digitised rough alignment.
            if self.chk_check_offset.isChecked() and self._rough_points_cache:
                check_offset_envelope(
                    result,
                    self._rough_points_cache,
                    self.spin_min_offset_h.value(),
                    self.spin_max_offset_h.value(),
                    self.spin_sample.value(),
                )
            self._populate_table(result)
            self._populate_align_report_table(result)

        self._alignment_result = result
        self._align_pis = result.pis
        self.btn_update_align_layer.setEnabled(True)
        self._redraw_alignment_chart(idle=idle)

    def _redraw_alignment_chart(self, idle=False):
        if self._align_ax is None or self._alignment_result is None:
            return
        ax = self._align_ax
        # Preserve whatever the user has scrolled/zoomed to across a
        # redraw - ax.clear() would otherwise silently reset the view to
        # autoscale every single time the chart updates (every edit,
        # every drag). Only the very first draw, or an explicit "Reset
        # view", should auto-fit.
        prev_xlim = ax.get_xlim() if self._align_view_initialized else None
        prev_ylim = ax.get_ylim() if self._align_view_initialized else None
        ax.clear()
        result = self._alignment_result

        if self._rough_points_cache:
            rxs = [p[0] for p in self._rough_points_cache]
            rys = [p[1] for p in self._rough_points_cache]
            ax.plot(
                rxs,
                rys,
                color="gray",
                linewidth=1.0,
                linestyle="--",
                label="Rough input",
                zorder=2,
            )

        if result.polyline:
            pxs = [p[0] for p in result.polyline]
            pys = [p[1] for p in result.polyline]
            ax.plot(
                pxs,
                pys,
                color="crimson",
                linewidth=1.8,
                label="Alignment",
                zorder=4,
            )

        if not idle:
            # Breach-range shading and chainage ticks are also O(n) scans
            # over the polyline - same reasoning as above, skip during a
            # live drag, draw once the drag settles.
            if self.chk_check_offset.isChecked() and self._rough_points_cache:
                self._draw_offset_envelope(ax)
            for start, end in result.breach_ranges:
                band = [
                    (x, y)
                    for (x, y), st in zip(result.polyline, result.stations)
                    if start - 1e-6 <= st <= end + 1e-6
                ]
                if len(band) >= 2:
                    bx = [p[0] for p in band]
                    by = [p[1] for p in band]
                    ax.plot(
                        bx,
                        by,
                        color="red",
                        linewidth=6,
                        alpha=0.3,
                        zorder=3,
                        solid_capstyle="round",
                    )
            if result.breach_ranges:
                ax.plot(
                    [],
                    [],
                    color="red",
                    alpha=0.4,
                    linewidth=8,
                    label="Outside offset envelope",
                )

        for pi in result.pis:
            ax.plot(
                pi.x,
                pi.y,
                "o",
                color="navy",
                markersize=5,
                markerfacecolor="white",
                zorder=5,
            )

        ax.set_xlabel("Easting (m)")
        ax.set_ylabel("Northing (m)")
        ax.set_title("Horizontal alignment (plan view)")
        ax.set_aspect("equal", adjustable="datalim")
        ax.grid(True, linewidth=0.3, alpha=0.5)

        if prev_xlim is not None and prev_ylim is not None:
            ax.set_xlim(prev_xlim)
            ax.set_ylim(prev_ylim)
        self._align_view_initialized = True

        if not idle:
            # Ticks and curve labels are sized relative to the CURRENT
            # view extent (now restored above), not the alignment's total
            # length - a fixed fraction of total length looks fine
            # zoomed out but becomes absurdly oversized once the user
            # zooms into a short section, which is what made the ticks
            # look broken while zoomed in.
            self._draw_chainage_ticks(ax, result)
            self._draw_curve_labels(ax, result)

        ax.legend(fontsize=8, loc="upper right", framealpha=0.85)

        self._align_cursor_artists = []
        if idle:
            self._align_canvas.draw_idle()
        else:
            self._align_figure.tight_layout()
            self._align_canvas.draw()

    def _draw_offset_envelope(self, ax):
        """Draws the actual +/-offset boundary lines alongside the rough
        input line (not just red highlighting where the fit breaches
        them), so the allowed corridor is visible even where the
        alignment stays safely inside it. A simple per-segment
        perpendicular offset - not a proper polygon-offset algorithm, so
        it can show minor gaps/overlaps right at sharp bends in the rough
        line, but that's a cosmetic wrinkle, fine for this purpose."""
        pts = self._rough_points_cache
        if len(pts) < 2:
            return
        min_off = self.spin_min_offset_h.value()
        max_off = self.spin_max_offset_h.value()

        def offset_line(offset):
            out = []
            for i in range(len(pts)):
                if i == 0:
                    dx, dy = pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]
                elif i == len(pts) - 1:
                    dx, dy = pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]
                else:
                    dx, dy = (
                        pts[i + 1][0] - pts[i - 1][0],
                        pts[i + 1][1] - pts[i - 1][1],
                    )
                length = math.hypot(dx, dy)
                if length == 0:
                    out.append(pts[i])
                    continue
                nx, ny = -dy / length, dx / length  # left-hand perpendicular
                out.append((pts[i][0] - nx * offset, pts[i][1] - ny * offset))
            return out

        left = offset_line(min_off)
        right = offset_line(max_off)
        ax.plot(
            [p[0] for p in left],
            [p[1] for p in left],
            color="orange",
            linewidth=0.8,
            linestyle=":",
            zorder=2,
            label=f"Envelope ({min_off:.0f}/{max_off:.0f} m)",
        )
        ax.plot(
            [p[0] for p in right],
            [p[1] for p in right],
            color="orange",
            linewidth=0.8,
            linestyle=":",
            zorder=2,
        )

    def _draw_curve_labels(self, ax, result):
        """Labels every PI that has a curve (R = radius, A = arc/curve
        length, the shorthand used on typical horizontal-geometry strip
        diagrams) - including ones the fit couldn't actually achieve, so
        a problem PI is visible on the chart itself, not only in the
        table. PIs with negligible deflection (no curve needed, a
        straight run through) have nothing to label - there's no R/A
        for a straight line."""
        for c in result.curves:
            if c is None:
                continue
            pi = result.pis[c.pi_index]
            if c.ok:
                label = f"R {c.radius:.1f}\nA {c.curve_length:.1f}"
                color = "#1565C0"
            else:
                # Deliberately just R/A in red, no failure detail here -
                # the message can run to a full sentence, and a long
                # text annotation was pushing matplotlib's layout/
                # autoscale around, making the PLOT ITSELF appear to
                # shift position whenever a PI's curve failed. The full
                # message is still in the PI table's Status column and
                # in result.warnings.
                label = f"R {c.radius:.1f}\nA {c.curve_length:.1f}"
                color = "#C62828"
            ax.annotate(
                label,
                xy=(pi.x, pi.y),
                xytext=(6, 6),
                textcoords="offset points",
                fontsize=6.5,
                color=color,
                bbox=dict(
                    boxstyle="round,pad=0.15",
                    fc="white",
                    ec=color,
                    alpha=0.85,
                    linewidth=0.5,
                ),
                zorder=7,
            )

    def _draw_chainage_ticks(self, ax, result):
        interval = self.spin_align_tick_interval.value()
        if interval <= 0 or not result.polyline or len(result.polyline) < 2:
            return
        total = result.stations[-1]
        n = int(total // interval)
        # Sized relative to the CURRENT view extent, not the alignment's
        # total length - fixes ticks looking absurdly oversized once the
        # user zooms into a short section (a fixed fraction of total
        # length only looks right at the fully-zoomed-out view).
        xlim, ylim = ax.get_xlim(), ax.get_ylim()
        view_span = max(xlim[1] - xlim[0], ylim[1] - ylim[0])
        tick_len = max(view_span * 0.015, total * 0.0005)

        # Ticks are placed at a fixed CHAINAGE interval, but on a tight
        # curve (or when the view shows a lot of the alignment at once)
        # consecutive ticks can land very close together in SCREEN space
        # even though they're far apart in chainage, crowding the labels
        # into an unreadable overlapping mess. Skip drawing a tick (mark
        # and label together) whenever it would land too close, in
        # pixels, to the last one actually drawn - measured in display
        # space via transData so it adapts to the current zoom level.
        min_pixel_gap = 28.0
        last_disp = None
        stations = result.stations
        poly = result.polyline
        for k in range(n + 1):
            ch = k * interval
            # Interpolate the exact point at this chainage along its
            # polyline segment. Snapping to the nearest vertex put ticks in
            # the wrong place on tangents, which are a single straight
            # segment with no vertices in between (e.g. ch 20 drawn at the
            # tangent end, 30.9 m along).
            j = bisect.bisect_right(stations, ch)
            j = min(max(j, 1), len(stations) - 1)
            seg_len = stations[j] - stations[j - 1]
            f = (ch - stations[j - 1]) / seg_len if seg_len > 0 else 0.0
            f = min(max(f, 0.0), 1.0)
            (x0, y0), (x1, y1) = poly[j - 1], poly[j]
            x = x0 + f * (x1 - x0)
            y = y0 + f * (y1 - y0)
            disp_x, disp_y = ax.transData.transform((x, y))
            if last_disp is not None:
                pixel_dist = math.hypot(
                    disp_x - last_disp[0], disp_y - last_disp[1]
                )
                if pixel_dist < min_pixel_gap:
                    continue
            last_disp = (disp_x, disp_y)

            dx, dy = x1 - x0, y1 - y0
            length = math.hypot(dx, dy)
            if length == 0:
                continue
            nx, ny = -dy / length, dx / length  # perpendicular unit vector
            ax.plot(
                [x - nx * tick_len / 2, x + nx * tick_len / 2],
                [y - ny * tick_len / 2, y + ny * tick_len / 2],
                color="dimgray",
                linewidth=0.8,
                zorder=6,
            )
            ax.text(
                x + nx * tick_len,
                y + ny * tick_len,
                f"{ch:.0f}",
                fontsize=6,
                color="dimgray",
                ha="center",
                va="center",
                zorder=6,
            )

    def _build_vertical_tab(self):
        w = QWidget()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(0, 0, 0, 0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        # ---- Left: all controls, compact, in a scroll area ----
        controls = QWidget()
        v = QVBoxLayout(controls)

        # --- Existing surface + design standard source (moved here from
        # the old Setting tab - everything needed to run Vertical
        # Alignment lives in this one tab now) ---
        surf_box = QGroupBox("Existing surface")
        surf_form = QFormLayout(surf_box)
        surf_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        self.surface_combo = QgsMapLayerComboBox()
        self.surface_combo.setFilters(_LAYER_FILTER_RASTER)
        surf_form.addRow("Surface (DEM/DSM raster):", self.surface_combo)
        v.addWidget(surf_box)

        v.addWidget(self._build_standard_source_group())

        form_box = QGroupBox("Profile settings")
        form = QFormLayout(form_box)
        form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.vert_align_combo = QgsMapLayerComboBox()
        self.vert_align_combo.setFilters(_LAYER_FILTER_LINE)
        form.addRow("Alignment:", self.vert_align_combo)

        from qgis.PyQt.QtWidgets import QCheckBox as _QCheckBox

        self.chk_reverse_vert_align = _QCheckBox("Reverse alignment direction")
        self.chk_reverse_vert_align.setToolTip(
            "Samples the alignment starting from its other end, so "
            "chainage 0 is at what's currently the last vertex - for "
            "when the selected line runs the wrong way for this profile."
        )
        form.addRow(self.chk_reverse_vert_align)

        self.spin_vert_interval = QDoubleSpinBox()
        self.spin_vert_interval.setRange(0.1, 500.0)
        self.spin_vert_interval.setDecimals(2)
        self.spin_vert_interval.setSingleStep(0.1)
        self.spin_vert_interval.setValue(1.0)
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
            "custom value or pick a preset."
        )
        band_row.addWidget(self.table_interval_combo)
        band_row.addWidget(QLabel("m"))
        band_row.addStretch(1)
        form.addRow(band_row)

        v.addWidget(form_box)

        # --- Chart scale (H and V adjusted separately) ---
        from qgis.PyQt.QtWidgets import QCheckBox

        scale_box = QGroupBox("Chart scale")
        scale_form = QFormLayout(scale_box)
        scale_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.chk_lock_profile_scale = QCheckBox(
            "Lock to manual H/V scale (unchecked = auto-fit)"
        )
        self.chk_lock_profile_scale.stateChanged.connect(
            lambda _: self._redraw_chart()
        )
        scale_form.addRow(self.chk_lock_profile_scale)

        self.spin_profile_h_scale = QDoubleSpinBox()
        self.spin_profile_h_scale.setRange(1.0, 200000.0)
        self.spin_profile_h_scale.setValue(500.0)
        self.spin_profile_h_scale.setDecimals(0)
        self.spin_profile_h_scale.valueChanged.connect(
            lambda _: self._redraw_chart()
        )
        scale_form.addRow("H scale  1 :", self.spin_profile_h_scale)

        self.spin_profile_v_scale = QDoubleSpinBox()
        self.spin_profile_v_scale.setRange(1.0, 200000.0)
        self.spin_profile_v_scale.setValue(50.0)
        self.spin_profile_v_scale.setDecimals(0)
        self.spin_profile_v_scale.valueChanged.connect(
            lambda _: self._redraw_chart()
        )
        scale_form.addRow("V scale  1 :", self.spin_profile_v_scale)

        v.addWidget(scale_box)

        self.btn_profile = QPushButton(
            "Generate profile from existing surface"
        )
        self.btn_profile.clicked.connect(self._generate_profile)
        v.addWidget(self.btn_profile)

        # --- Design profile parameters ---
        design_box = QGroupBox("Design profile")
        design_form = QFormLayout(design_box)
        design_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.spin_min_offset = QDoubleSpinBox()
        self.spin_min_offset.setRange(-100.0, 0.0)
        self.spin_min_offset.setValue(-2.0)
        self.spin_min_offset.setSuffix(" m")
        self.spin_min_offset.setToolTip(
            "Maximum allowed cut below existing ground (negative)."
        )
        design_form.addRow(
            "Min vertical offset (cut limit):", self.spin_min_offset
        )

        self.spin_max_offset = QDoubleSpinBox()
        self.spin_max_offset.setRange(0.0, 100.0)
        self.spin_max_offset.setValue(2.0)
        self.spin_max_offset.setSuffix(" m")
        self.spin_max_offset.setToolTip(
            "Maximum allowed fill above existing ground."
        )
        design_form.addRow(
            "Max vertical offset (fill limit):", self.spin_max_offset
        )

        self.spin_min_slope = QDoubleSpinBox()
        self.spin_min_slope.setRange(0.0, 30.0)
        self.spin_min_slope.setValue(0.5)
        self.spin_min_slope.setSuffix(" %")
        self.spin_min_slope.setToolTip(
            "Soft target minimum |grade| (applies both up and down). Flagged "
            "with a warning where not met, but not force-corrected - this is "
            "the lowest-priority grade constraint (below K, VC length, VPI "
            "spacing and max grade). Set to 0 to disable."
        )
        design_form.addRow(
            "Min grade (absolute, soft target):", self.spin_min_slope
        )

        self.spin_max_slope = QDoubleSpinBox()
        self.spin_max_slope.setRange(0.1, 30.0)
        self.spin_max_slope.setValue(22.2)
        self.spin_max_slope.setSuffix(" %")
        self.spin_max_slope.setToolTip(
            "Hard limit on |grade| - never exceeded, applies both up and down."
        )
        design_form.addRow(
            "Max grade (absolute, hard limit):", self.spin_max_slope
        )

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
        design_form.addRow(
            "From design standard, speed (km/h):", self.v_std_speed_combo
        )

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

        from qgis.PyQt.QtWidgets import QCheckBox

        self.chk_design_edit_mode = QCheckBox(
            "Edit profile on chart (drag / add / delete IPs)"
        )
        self.chk_design_edit_mode.setToolTip(
            "Off by default so panning/zooming to inspect the profile "
            "can't accidentally move an IP. Turn on to drag, add "
            "(double-click), or delete (right-click) IPs directly on the "
            "chart; double-click an IP to edit its K value, on or off."
        )
        v.addWidget(self.chk_design_edit_mode)

        self.chk_show_offset_breach = QCheckBox(
            "Show 'exceeds offset limit' shading"
        )
        self.chk_show_offset_breach.setChecked(True)
        v.addWidget(self.chk_show_offset_breach)
        self.chk_show_offset_breach.stateChanged.connect(
            lambda _: self._redraw_chart() if self._design_result else None
        )

        chart_help_label = QLabel(
            "Chart controls: drag anywhere to pan, scroll to zoom (scale "
            "only, doesn't move the view). With 'Edit profile' on: drag a "
            "point to move it, double-click the design line to add one, "
            "right-click a point to delete it. Double-click a point to "
            "edit its K value, on or off."
        )
        chart_help_label.setWordWrap(True)
        chart_help_label.setStyleSheet("color: gray; font-size: 10px;")
        v.addWidget(chart_help_label)

        # --- Export ---
        export_box = QGroupBox("Export")
        export_v = QVBoxLayout(export_box)
        self.btn_export_gpkg = QPushButton("Design line -> GeoPackage (3D)")
        self.btn_export_gpkg.clicked.connect(
            lambda: self._export_design_line("GPKG")
        )
        self.btn_export_gpkg.setEnabled(False)
        export_v.addWidget(self.btn_export_gpkg)

        self.btn_export_dxf = QPushButton("Design line -> DXF")
        self.btn_export_dxf.clicked.connect(
            lambda: self._export_design_line("DXF")
        )
        self.btn_export_dxf.setEnabled(False)
        export_v.addWidget(self.btn_export_dxf)

        self.btn_export_excel = QPushButton("Profile table -> Excel")
        self.btn_export_excel.clicked.connect(self._export_profile_table_excel)
        self.btn_export_excel.setEnabled(False)
        export_v.addWidget(self.btn_export_excel)

        self.btn_add_design_layer = QPushButton("Add design line to map (3D)")
        self.btn_add_design_layer.setToolTip(
            "Adds the design line as a 3D layer in the project - pick it as "
            "the 'Design profile layer' input on the Corridor tab."
        )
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
        self._profile_segments = (
            []
        )  # list[list[(chainage, elev)]] - contiguous covered runs
        self._profile_geom = (
            None  # project-CRS geometry used to sample the profile
        )
        self._design_result = None
        self._design_vpis = (
            []
        )  # list[VPI] - live-editable copy backing the chart
        # K/grade params captured at profile creation, not re-read live during
        # edits
        self._design_frozen_params = None
        self._design_ground_chain = None
        self._design_ground_elev = None
        self._design_vpis_undo = None  # one-level undo snapshot
        self._drag_vpi_index = None
        self._profile_pan_start = None
        self._profile_view_initialized = False
        self._cursor_artists = []
        self._cursor_cid = None
        try:
            from matplotlib.figure import Figure

            try:
                from matplotlib.backends.backend_qtagg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            except ImportError:
                from matplotlib.backends.backend_qt5agg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )

            self._profile_figure = Figure(figsize=(9, 6))
            self._profile_canvas = FigureCanvas(self._profile_figure)
            # Let the chart shrink/grow with the window instead of forcing
            # a fixed pixel size from the Figure's inch dimensions - that
            # fixed size was fighting the splitter and could overlap/clip
            # the left-hand controls when the dialog wasn't wide enough.
            self._profile_canvas.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
            )
            self._profile_canvas.setMinimumSize(300, 250)
            gs = self._profile_figure.add_gridspec(
                2, 1, height_ratios=[4, 1.6], hspace=0.05
            )
            self._profile_ax = self._profile_figure.add_subplot(gs[0])
            self._band_ax = self._profile_figure.add_subplot(
                gs[1], sharex=self._profile_ax
            )
            self._profile_ax.set_ylabel("Elevation (m)")
            self._profile_ax.set_title(
                "Longitudinal profile - existing surface"
            )
            self._profile_ax.tick_params(labelbottom=False)
            chart_v.addWidget(self._profile_canvas, 1)

            self.cursor_label = QLabel(
                "Move the cursor over the chart to read chainage / elevation /"
                " gradient - drag to pan, scroll to zoom (scale only)"
            )
            self.cursor_label.setWordWrap(True)
            self.cursor_label.setStyleSheet("font-family: monospace;")
            chart_v.addWidget(self.cursor_label)

            btn_reset_profile_view = QPushButton(
                "Reset view (fit whole profile)"
            )
            btn_reset_profile_view.clicked.connect(self._reset_profile_view)
            chart_v.addWidget(btn_reset_profile_view)

            self._cursor_cid = self._profile_canvas.mpl_connect(
                "motion_notify_event", self._on_profile_hover
            )
            self._press_cid = self._profile_canvas.mpl_connect(
                "button_press_event", self._on_profile_press
            )
            self._release_cid = self._profile_canvas.mpl_connect(
                "button_release_event", self._on_profile_release
            )
            self._profile_canvas.mpl_connect(
                "scroll_event", self._on_profile_scroll
            )
        except ImportError:
            self.btn_profile.setEnabled(False)
            fallback_label = QLabel(
                "matplotlib is not available in this QGIS Python environment -"
                " the profile chart can't be drawn. Install matplotlib for"
                " QGIS's Python (OSGeo4W Shell: python -m pip install"
                " matplotlib) to enable this tab."
            )
            fallback_label.setWordWrap(True)
            chart_v.addWidget(fallback_label)

        splitter.addWidget(chart_widget)
        # Controls get a small but NON-ZERO share of extra space when the
        # window is resized larger, instead of being frozen at whatever
        # width the splitter happened to be at - the chart still gets
        # most of any extra room, but the controls panel (and everything
        # inside it) isn't stuck permanently narrow.
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 4)
        splitter.setSizes([300, 900])

        self.table_interval_combo.currentTextChanged.connect(
            self._on_band_interval_changed
        )

        return w

    # ------------------------------------------------------------------
    # Profile generation (gap-aware: breaks/skips wherever the surface has
    # no data, rather than bridging straight across the gap)
    # ------------------------------------------------------------------
    def _generate_profile(self):
        self._profile_view_initialized = (
            False  # a fresh ground profile should auto-fit
        )
        align_layer = self.vert_align_combo.currentLayer()
        surface_layer = self.surface_combo.currentLayer()
        if align_layer is None:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Select an alignment line layer to profile.",
            )
            return
        if surface_layer is None:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Select an existing surface (Setting tab) "
                "to sample elevations from.",
            )
            return

        feats = list(align_layer.getFeatures())
        if not feats:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "The selected alignment layer has no features.",
            )
            return

        try:
            geom = qctcore.alignment_layer_to_single_geometry(
                align_layer, feats
            )
            geom = qctcore.geometry_to_project_crs(geom, align_layer)
            if self.chk_reverse_vert_align.isChecked():
                # Reuses the exact same asPolyline()/fromPolylineXY()
                # pair already proven to work elsewhere in this pipeline,
                # rather than reaching for a different QgsGeometry method
                # that might not exist on every QGIS version.
                pts = (
                    geom.asMultiPolyline()[0]
                    if geom.isMultipart()
                    else geom.asPolyline()
                )
                geom = QgsGeometry.fromPolylineXY(list(reversed(pts)))
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not read the alignment geometry: {e}",
            )
            return

        try:
            segments, n_missing, n_total = (
                qctcore.sample_surface_along_geometry(
                    geom, surface_layer, self.spin_vert_interval.value()
                )
            )
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Design Suite", str(e))
            return

        if not segments:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "No valid elevation samples found - the alignment may not "
                "overlap the selected surface, or the surface has nodata "
                "along its full length.",
            )
            return

        if n_missing:
            self._log(
                f"{n_missing} of {n_total} sample points had no surface "
                f"data and were excluded ({len(segments)} covered section"
                f"{'s' if len(segments) != 1 else ''} plotted).",
                level=_MSG_WARNING,
            )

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
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Generate the existing-surface profile first.",
            )
            return

        # Design against the longest covered run; a genuinely gapped
        # alignment would need separate designs per run, which isn't
        # supported yet - flagged clearly rather than silently guessed.
        segments = sorted(self._profile_segments, key=len, reverse=True)
        chain = [c for c, e in segments[0]]
        elev = [e for c, e in segments[0]]
        if len(segments) > 1:
            self._log(
                f"Alignment has {len(segments)} separate covered sections - "
                "the design profile was fitted to the longest one only "
                f"({chain[0]:.0f}-{chain[-1]:.0f} m).",
                level=_MSG_WARNING,
            )

        min_offset = self.spin_min_offset.value()
        max_offset = self.spin_max_offset.value()
        if min_offset > 0 or max_offset < 0 or min_offset > max_offset:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Min vertical offset must be <= 0, max vertical offset must "
                "be >= 0, and min must not exceed max.",
            )
            return
        if self.spin_min_slope.value() > self.spin_max_slope.value():
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Min grade must not exceed max grade.",
            )
            return

        from .core.vertical_alignment import build_design_profile

        try:
            result = build_design_profile(
                chain,
                elev,
                min_offset=min_offset,
                max_offset=max_offset,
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
            self._show_error(
                "QCT Road Design Suite",
                f"Design profile generation failed: {e}",
            )
            return

        self._design_result = result
        self._design_vpis = list(result.vpis)
        self._design_ground_chain = chain
        self._design_ground_elev = elev
        self._design_vpis_undo = None
        self._design_frozen_params = {
            "k_crest_min": self.spin_k_crest_min.value(),
            "k_crest_max": self.spin_k_crest_max.value(),
            "k_sag_min": self.spin_k_sag_min.value(),
            "k_sag_max": self.spin_k_sag_max.value(),
            "min_grade": self.spin_min_slope.value(),
        }
        self.btn_export_gpkg.setEnabled(True)
        self.btn_export_dxf.setEnabled(True)
        self.btn_add_design_layer.setEnabled(True)
        self.btn_undo_edit.setEnabled(False)
        self._redraw_chart()

        if result.breach_ranges:
            self._log(
                "Design profile marked in red where it exceeds the offset"
                f" envelope ({len(result.breach_ranges)} section(s)) - see"
                " chart.",
                level=_MSG_WARNING,
            )
        elif result.warnings:
            self._log(
                f"Design profile created with {len(result.warnings)}"
                " warning(s) - see message log.",
                level=_MSG_WARNING,
            )
        else:
            self._log("Design profile created.", level=_MSG_SUCCESS)

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def _export_design_line(self, driver_name):
        if self._design_result is None or self._profile_geom is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Create a design profile first."
            )
            return

        if driver_name == "GPKG":
            filepath, _ = QFileDialog.getSaveFileName(
                self,
                "Export design line as GeoPackage",
                "",
                "GeoPackage (*.gpkg)",
            )
        else:
            filepath, _ = QFileDialog.getSaveFileName(
                self, "Export design line as DXF", "", "AutoCAD DXF (*.dxf)"
            )
        if not filepath:
            return

        try:
            geom3d = qctcore.build_design_3d_geometry(
                self._design_result, self._profile_geom
            )
            crs = QgsProject.instance().crs()
            qctcore.export_line_geometry(
                geom3d, crs, filepath, driver_name, layer_name="design_line"
            )
        except Exception as e:
            self._show_error("QCT Road Design Suite", f"Export failed: {e}")
            return

        self._log(f"Design line exported to {filepath}", level=_MSG_SUCCESS)

    def _add_design_line_to_map(self):
        if self._design_result is None or self._profile_geom is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Create a design profile first."
            )
            return
        try:
            geom3d = qctcore.build_design_3d_geometry(
                self._design_result, self._profile_geom
            )
            crs = QgsProject.instance().crs()
            layer = QgsVectorLayer(
                f"LineStringZ?crs={crs.authid()}",
                "QCT Design Profile (3D)",
                "memory",
            )
            prov = layer.dataProvider()
            prov.addAttributes([QgsField("name", field_type("string"))])
            layer.updateFields()
            feat = QgsFeature(layer.fields())
            feat.setGeometry(geom3d)
            feat.setAttributes(["design profile"])
            prov.addFeature(feat)
            layer.updateExtents()
            self._add_layer_to_group(layer)
            self._auto_save_gpkg(layer, "vertical_design_line")
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Could not add the design line: {e}"
            )
            return

        self._log(
            "Design line added to the map as 'QCT Design Profile (3D)' - "
            "pick it as the Corridor tab's design profile layer.",
            level=_MSG_SUCCESS,
        )

    def _export_profile_table_excel(self):
        if not self._profile_segments:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "Generate the existing-surface profile first.",
            )
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export profile table", "", "Excel Workbook (*.xlsx)"
        )
        if not filepath:
            return

        design = self._design_result
        headers = ["Chainage (m)", "Ground elevation (m)", "Ground grade (%)"]
        if design is not None and design.chainages:
            headers += [
                "Design elevation (m)",
                "Design grade (%)",
                "Cut(-)/Fill(+) (m)",
            ]

        rows = self._collect_band_rows()

        chart_image_path = None
        tmp_dir = None
        if self._profile_figure is not None:
            try:
                import tempfile

                tmp_dir = tempfile.mkdtemp(prefix="qct_road_corridor_")
                chart_image_path = os.path.join(tmp_dir, "profile_chart.png")
                self._profile_figure.savefig(
                    chart_image_path, dpi=150, bbox_inches="tight"
                )
            except Exception:
                chart_image_path = None  # chart embedding is best-effort

        try:
            qctcore.export_profile_table_excel(
                rows, headers, filepath, chart_image_path=chart_image_path
            )
        except ImportError as e:
            QMessageBox.critical(self, "QCT Road Design Suite", str(e))
            return
        except Exception as e:
            self._show_error("QCT Road Design Suite", f"Export failed: {e}")
            return
        finally:
            if chart_image_path and os.path.isfile(chart_image_path):
                try:
                    os.remove(chart_image_path)
                    os.rmdir(tmp_dir)
                except OSError:
                    pass

        self._log(f"Profile table exported to {filepath}", level=_MSG_SUCCESS)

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
        # Preserve whatever the user has scrolled/zoomed/panned to across
        # a redraw, same reasoning as the Horizontal Alignment tab's
        # plan-view chart - only the very first draw, or an explicit
        # "Reset view", should auto-fit.
        prev_xlim = ax.get_xlim() if self._profile_view_initialized else None
        prev_ylim = ax.get_ylim() if self._profile_view_initialized else None
        ax.clear()
        ax.tick_params(labelbottom=False)

        all_elev = [e for seg in self._profile_segments for c, e in seg]
        for seg in self._profile_segments:
            chs = [c for c, e in seg]
            els = [e for c, e in seg]
            ax.plot(chs, els, color="#8B4513", linewidth=1.5)
            floor = min(all_elev) - max(
                1.0, (max(all_elev) - min(all_elev)) * 0.1
            )
            ax.fill_between(chs, els, floor, color="navajowhite", alpha=0.4)

        design = self._design_result
        if design is not None and design.chainages:
            ax.plot(
                design.chainages,
                design.elevations,
                color="crimson",
                linewidth=1.8,
                label="Design profile",
            )
            show_breach = (
                getattr(self, "chk_show_offset_breach", None) is None
                or self.chk_show_offset_breach.isChecked()
            )
            if show_breach:
                for start, end in design.breach_ranges:
                    ax.axvspan(start, end, color="red", alpha=0.15)
                if design.breach_ranges:
                    ax.plot(
                        [],
                        [],
                        color="red",
                        alpha=0.4,
                        linewidth=8,
                        label="Exceeds offset limit",
                    )
            ax.legend(loc="upper right", fontsize=8, framealpha=0.85)

            elev_span = max(all_elev + design.elevations) - min(
                all_elev + design.elevations
            )
            self._annotate_design_profile(ax, design, elev_span)

        ax.set_ylabel("Elevation (m)")
        ax.set_title(
            f"Longitudinal profile - {getattr(self, '_align_name', '')}"
        )
        ax.grid(True, linewidth=0.3, alpha=0.6)

        all_chain = [c for seg in self._profile_segments for c, e in seg]
        chainage_span = max(all_chain) - min(all_chain) if all_chain else 1.0
        full_elev_span = (
            max(all_elev + design.elevations)
            - min(all_elev + design.elevations)
            if design is not None and design.chainages
            else max(all_elev) - min(all_elev)
        )
        h_scale, v_scale, ve = self._compute_a3_scale(
            chainage_span, full_elev_span
        )
        ax.text(
            0.995,
            1.03,
            f"A3   Scale H 1:{h_scale:.0f}   V 1:{v_scale:.0f}   "
            f"(V.E. {ve:.1f}x)",
            transform=ax.transAxes,
            fontsize=7,
            ha="right",
            va="bottom",
            color="dimgray",
        )

        if (
            getattr(self, "chk_lock_profile_scale", None) is not None
            and self.chk_lock_profile_scale.isChecked()
        ):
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

        if prev_xlim is not None and prev_ylim is not None:
            ax.set_xlim(prev_xlim)
            ax.set_ylim(prev_ylim)
        self._profile_view_initialized = True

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
        profile_h_frac = 4.0 / (
            4.0 + 1.6
        )  # matches the gridspec height_ratios
        usable_profile_h_mm = usable_h_mm * profile_h_frac

        nice_scales = [
            50,
            100,
            200,
            250,
            500,
            750,
            1000,
            1250,
            1500,
            2000,
            2500,
            5000,
            7500,
            10000,
            20000,
            25000,
            50000,
        ]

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
            ax.plot(
                vpi.chainage,
                vpi.elevation,
                "o",
                color="navy",
                markersize=4,
                markerfacecolor="white",
                zorder=5,
            )
            label_y = vpi.elevation + offset
            ax.plot(
                [vpi.chainage, vpi.chainage],
                [vpi.elevation, label_y],
                color="navy",
                linewidth=0.6,
                zorder=4,
            )
            ax.text(
                vpi.chainage,
                label_y,
                f"CH {vpi.chainage:.2f}  RL {vpi.elevation:.2f}",
                rotation=90,
                fontsize=6,
                color="navy",
                ha="left",
                va="bottom",
            )

        # --- Grade % label on each straight tangent run (between curves) ---
        for i in range(len(design.vpis) - 1):
            v0, v1 = design.vpis[i], design.vpis[i + 1]
            run = v1.chainage - v0.chainage
            if run <= 0:
                continue
            grade = (v1.elevation - v0.elevation) / run * 100.0
            start_x = v0.chainage + (
                curve_by_vpi[i].length / 2.0 if i in curve_by_vpi else 0.0
            )
            end_x = v1.chainage - (
                curve_by_vpi[i + 1].length / 2.0
                if (i + 1) in curve_by_vpi
                else 0.0
            )
            mid_x = (
                (start_x + end_x) / 2.0
                if end_x > start_x
                else (v0.chainage + v1.chainage) / 2.0
            )
            mid_x = min(max(mid_x, design.chainages[0]), design.chainages[-1])
            mid_y = float(
                np.interp(mid_x, design.chainages, design.elevations)
            )
            ax.text(
                mid_x,
                mid_y + offset * 0.35,
                f"{grade:.1f}%",
                fontsize=7,
                color="dimgray",
                ha="center",
                va="bottom",
            )

        # --- VC / A.D. / K label and high-low point marker per curve ---
        for c in design.curves:
            vpi = design.vpis[c.vpi_index]

            if c.length <= 0:
                # Completely infeasible - no curve at all fits here (e.g.
                # after a manual edit squeezed this IP too close to its
                # neighbours). Flag it plainly rather than drawing nothing.
                ax.plot(
                    vpi.chainage,
                    vpi.elevation,
                    "X",
                    color="crimson",
                    markersize=10,
                    zorder=7,
                )
                ax.text(
                    vpi.chainage,
                    vpi.elevation - offset * 1.2,
                    "No curve fits\nhere - move IP",
                    fontsize=6,
                    color="crimson",
                    ha="center",
                    va="top",
                    bbox=dict(
                        boxstyle="round,pad=0.2",
                        fc="mistyrose",
                        ec="crimson",
                        lw=0.6,
                    ),
                )
                continue

            label = f"VC {c.length:.2f}\nA.D. {c.a_value:.1f}%\nK={c.k:.3f}"
            label_y = vpi.elevation - offset * 1.6
            box_fc, box_ec, text_color = (
                ("white", "gray", "black")
                if c.ok
                else ("mistyrose", "crimson", "crimson")
            )
            ax.text(
                vpi.chainage,
                label_y,
                label,
                fontsize=6,
                color=text_color,
                ha="center",
                va="top",
                bbox=dict(
                    boxstyle="round,pad=0.2", fc=box_fc, ec=box_ec, lw=0.5
                ),
            )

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
                    turn_elev = float(
                        np.interp(
                            turn_chain, design.chainages, design.elevations
                        )
                    )
                    ax.plot(
                        turn_chain,
                        turn_elev,
                        "^",
                        color="#FFB300",
                        markersize=9,
                        markeredgecolor="#8A5A00",
                        zorder=6,
                    )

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

            if (
                design is not None
                and design.chainages
                and design.chainages[0] - 1e-6
                <= st
                <= design.chainages[-1] + 1e-6
            ):
                d_elev = float(
                    np.interp(st, design.chainages, design.elevations)
                )
                d_grade = self._local_grade(
                    st, design.chainages, design.elevations
                )
                row += [
                    round(d_elev, 3),
                    round(d_grade, 2),
                    round(d_elev - g_elev, 3),
                ]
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
        return (
            (np.interp(hi, xs, ys) - np.interp(lo, xs, ys)) / (hi - lo) * 100.0
        )

    def _get_h_elements_for_band(self):
        """Returns element dicts (chainage_start/chainage_end/
        element_type/length/radius) for the band's Horizontal geometry
        row. Prefers the current session's in-memory Horizontal Alignment
        result (exact, via build_alignment_report), but falls back to
        reading directly from the currently-selected alignment layer's
        own attributes/geometry when that's not available - e.g. the H
        alignment was generated in an earlier session, or the Vertical
        tab is being used on its own against a pre-existing layer. Without
        this fallback, the row only ever showed up when both tabs
        happened to be used together in the same sitting."""
        h_result = getattr(self, "_alignment_result", None)
        if h_result is not None and h_result.polyline:
            from .core.geometry_alignment import build_alignment_report

            try:
                return build_alignment_report(h_result)
            except Exception as e:  # noqa: BLE001 - fall back to the layer
                self._log(
                    f"Horizontal geometry row: in-memory alignment report "
                    f"failed ({e}); reading it from the layer instead.",
                    level=_MSG_WARNING,
                )

        combo = getattr(self, "vert_align_combo", None)
        layer = combo.currentLayer() if combo else None
        if layer is None:
            return []
        fields = layer.fields()
        if (
            fields.indexOf("chainage_start") == -1
            or fields.indexOf("element") == -1
        ):
            return (
                []
            )  # not a QCT-style segmented alignment layer - nothing to derive

        elements = []
        for f in layer.getFeatures():
            try:
                ch_start = float(f["chainage_start"])
                ch_end = float(f["chainage_end"])
                tag = f["element"]
            except (TypeError, ValueError, KeyError):
                continue
            radius = None
            if tag == "circular":
                geom = f.geometry()
                pts = (
                    geom.asMultiPolyline()[0]
                    if geom.isMultipart()
                    else geom.asPolyline()
                )
                if len(pts) >= 3:
                    radius = self._circumradius(
                        pts[0], pts[len(pts) // 2], pts[-1]
                    )
            elements.append(
                {
                    "element_type": (
                        "Curve" if tag == "circular" else "Tangent"
                    ),
                    "chainage_start": ch_start,
                    "chainage_end": ch_end,
                    "length": ch_end - ch_start,
                    "radius": radius,
                }
            )
        elements.sort(key=lambda e: e["chainage_start"])
        return elements

    @staticmethod
    def _circumradius(p1, p2, p3):
        """Radius of the circle through 3 points - used to recover a
        curve's radius from geometry alone when only the layer's own
        chainage/element attributes are available (the fallback path in
        _get_h_elements_for_band), not the plugin's own in-memory result."""
        ax, ay = p1.x(), p1.y()
        bx, by = p2.x(), p2.y()
        cx, cy = p3.x(), p3.y()
        a = math.hypot(bx - cx, by - cy)
        b = math.hypot(ax - cx, ay - cy)
        c = math.hypot(ax - bx, ay - by)
        area2 = abs(ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
        if area2 == 0:
            return None
        return (a * b * c) / (2 * area2)

    def _draw_band(self):
        band = self._band_ax
        band.clear()
        band.set_xlabel("Chainage (m)")

        design = self._design_result
        h_elements = self._get_h_elements_for_band()

        row_labels = ["Ground elev (m)", "Grade (%)"]
        if design is not None and design.chainages:
            row_labels += [
                "Design elev (m)",
                "Design grade (%)",
                "Cut(-)/Fill(+) (m)",
            ]
        if h_elements:
            row_labels += ["Horizontal Geometry"]
        n_rows = len(row_labels)

        band.set_ylim(n_rows, 0)
        band.set_yticks([r + 0.5 for r in range(n_rows)])
        band.set_yticklabels(row_labels, fontsize=7)
        for r in range(n_rows + 1):
            band.axhline(r, color="gray", linewidth=0.5)

        show_breach = (
            getattr(self, "chk_show_offset_breach", None) is None
            or self.chk_show_offset_breach.isChecked()
        )
        if design is not None and show_breach:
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
            band.text(
                st,
                0.5,
                f"{g_elev:.2f}",
                ha="center",
                va="center",
                fontsize=6,
                rotation=90,
                transform=trans,
            )

            grade = self._local_grade(st, seg_chain, seg_elev)
            band.text(
                st,
                1.5,
                f"{grade:.2f}",
                ha="center",
                va="center",
                fontsize=6,
                rotation=90,
                transform=trans,
            )

            if (
                design_chain is not None
                and design_chain[0] - 1e-6 <= st <= design_chain[-1] + 1e-6
            ):
                d_elev = float(np.interp(st, design_chain, design_elev))
                d_grade = self._local_grade(st, design_chain, design_elev)
                cutfill = d_elev - g_elev
                band.text(
                    st,
                    2.5,
                    f"{d_elev:.2f}",
                    ha="center",
                    va="center",
                    fontsize=6,
                    rotation=90,
                    transform=trans,
                )
                band.text(
                    st,
                    3.5,
                    f"{d_grade:.2f}",
                    ha="center",
                    va="center",
                    fontsize=6,
                    rotation=90,
                    transform=trans,
                )
                band.text(
                    st,
                    4.5,
                    f"{cutfill:+.2f}",
                    ha="center",
                    va="center",
                    fontsize=6,
                    rotation=90,
                    transform=trans,
                )

        if h_elements:
            h_row = n_rows - 1
            for i, e in enumerate(h_elements):
                start, end = e["chainage_start"], e["chainage_end"]
                mid = (start + end) / 2.0
                # A vertical divider at each element boundary (skip the
                # very first, it coincides with the row's own edge) - the
                # same look as the reference strip diagram's segment ticks.
                if i > 0:
                    band.axvline(
                        start,
                        ymin=(n_rows - h_row - 1) / n_rows,
                        ymax=(n_rows - h_row) / n_rows,
                        color="gray",
                        linewidth=0.4,
                    )
                if e["element_type"] == "Curve" and e["radius"] is not None:
                    label = f"R {e['radius']:.1f}\nA {e['length']:.1f}"
                else:
                    label = f"{e['length']:.1f}m"
                band.text(
                    mid,
                    h_row + 0.5,
                    label,
                    ha="center",
                    va="center",
                    fontsize=5.5,
                    transform=trans,
                )

        all_stations = sorted({s for s, _ in stations})
        band.set_xticks(all_stations)
        band.set_xticklabels(
            [f"{s:.0f}" for s in all_stations], rotation=90, fontsize=6
        )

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

        pan = getattr(self, "_profile_pan_start", None)
        if pan is not None:
            if event.x is not None and event.y is not None:
                ax = self._profile_ax
                bbox = ax.get_window_extent()
                xlim0, ylim0 = pan["xlim"], pan["ylim"]
                if bbox.width > 0 and bbox.height > 0:
                    dx_pixel = event.x - pan["x_pixel"]
                    dy_pixel = event.y - pan["y_pixel"]
                    dx_data = dx_pixel * (xlim0[1] - xlim0[0]) / bbox.width
                    dy_data = dy_pixel * (ylim0[1] - ylim0[0]) / bbox.height
                    ax.set_xlim(xlim0[0] - dx_data, xlim0[1] - dx_data)
                    ax.set_ylim(ylim0[0] - dy_data, ylim0[1] - dy_data)
                    self._profile_view_initialized = True
                    self._profile_canvas.draw_idle()
            return

        for artist in self._cursor_artists:
            artist.remove()
        self._cursor_artists = []

        if (
            event.inaxes not in (self._profile_ax, self._band_ax)
            or event.xdata is None
        ):
            self.cursor_label.setText(
                "Move the cursor over the chart to read chainage / elevation /"
                " gradient"
            )
            self._profile_canvas.draw_idle()
            return

        x = event.xdata
        seg = self._find_segment(x)
        if seg is None:
            self.cursor_label.setText(
                f"Chainage: {x:8.1f} m    (no surface coverage here)"
            )
            self._profile_canvas.draw_idle()
            return

        chain = [c for c, e in seg]
        elev = [e for c, e in seg]
        x = min(max(x, chain[0]), chain[-1])
        y = float(np.interp(x, chain, elev))
        gradient = self._local_grade(x, chain, elev)

        self._cursor_artists.append(
            self._profile_ax.axvline(
                x, color="royalblue", linewidth=0.8, linestyle="--"
            )
        )
        self._cursor_artists.append(
            self._profile_ax.plot(
                [x], [y], "o", color="crimson", markersize=6
            )[0]
        )

        text = (
            f"Chainage: {x:8.1f} m    Elevation: {y:7.2f} m    Gradient:"
            f" {gradient:6.2f} %"
        )

        design = self._design_result
        if (
            design is not None
            and design.chainages
            and design.chainages[0] - 1e-6 <= x <= design.chainages[-1] + 1e-6
        ):
            d_elev = float(np.interp(x, design.chainages, design.elevations))
            d_grade = self._local_grade(x, design.chainages, design.elevations)
            cutfill = d_elev - y
            in_breach = any(
                a - 1e-6 <= x <= b + 1e-6 for a, b in design.breach_ranges
            )
            flag = "  [OUT OF LIMIT]" if in_breach else ""
            text += (
                f"    Design: {d_elev:7.2f} m ({d_grade:.2f}%)    "
                f"Cut(-)/Fill(+): {cutfill:+.2f} m{flag}"
            )
            self._cursor_artists.append(
                self._profile_ax.plot(
                    [x], [d_elev], "o", color="navy", markersize=5
                )[0]
            )

        self.cursor_label.setText(text)
        self._profile_canvas.draw_idle()

    # ------------------------------------------------------------------
    # Interactive VPI editing: drag to move, double-click to add,
    # right-click to delete. Recomputes curves (via fit_curves_for_vpis,
    # NOT the full auto-fit) after every edit, so the designer's explicit
    # choices are respected rather than silently re-optimised away.
    # ------------------------------------------------------------------
    def _vpi_pixel_pos(self, vpi):
        return self._profile_ax.transData.transform(
            (vpi.chainage, vpi.elevation)
        )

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

        have_vpis = self._design_result is not None and self._design_vpis
        edit_on = have_vpis and self.chk_design_edit_mode.isChecked()
        idx = self._find_nearest_vpi(event) if have_vpis else None
        if event.button == 1:
            if edit_on and idx is not None:
                if event.dblclick:
                    self._edit_vpi_k(idx)
                else:
                    self._push_undo_snapshot()
                    self._drag_vpi_index = idx
            elif (
                edit_on
                and event.dblclick
                and event.xdata is not None
                and event.ydata is not None
            ):
                self._insert_vpi_at(event.xdata, event.ydata)
            elif idx is not None and event.dblclick:
                # K editing works even with 'Edit profile' off - it's a
                # value change, not a move/add/delete.
                self._edit_vpi_k(idx)
            elif event.xdata is not None and event.ydata is not None:
                self._profile_pan_start = {
                    "x_pixel": event.x,
                    "y_pixel": event.y,
                    "xlim": self._profile_ax.get_xlim(),
                    "ylim": self._profile_ax.get_ylim(),
                }
        elif event.button == 3:
            if edit_on and idx is not None:
                self._delete_vpi(idx)

    def _edit_vpi_k(self, vpi_index):
        """Double-clicking an IP on the chart edits its K value directly,
        the K-standard equivalent of the Horizontal Alignment tab's
        per-PI radius override."""
        if vpi_index == 0 or vpi_index == len(self._design_vpis) - 1:
            self._log(
                "The first/last IP is the profile's start/end tie-in - it has"
                " no curve.",
                level=_MSG_WARNING,
            )
            return
        from qgis.PyQt.QtWidgets import QInputDialog

        current = self._design_vpis[vpi_index].k_override
        current_text = f"{current:.2f}" if current is not None else ""
        text, ok = QInputDialog.getText(
            self,
            "QCT Road Design Suite",
            f"K value for IP {vpi_index} - blank to use the crest/sag K "
            "standard above:",
            text=current_text,
        )
        if not ok:
            return
        text = text.strip()
        try:
            new_k = float(text) if text else None
        except ValueError:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "K must be a number."
            )
            return
        if new_k is not None and new_k <= 0:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "K must be positive."
            )
            return

        from .core.vertical_alignment import VPI

        old_vpi = self._design_vpis[vpi_index]
        self._push_undo_snapshot()
        self._design_vpis[vpi_index] = VPI(
            old_vpi.chainage, old_vpi.elevation, k_override=new_k
        )
        self._recompute_design_from_vpis()
        self._log(
            f"IP {vpi_index}: K set to "
            f"{new_k if new_k is not None else 'the crest/sag standard'}.",
            level=_MSG_SUCCESS,
        )

    def _on_profile_release(self, event):
        if self._drag_vpi_index is not None:
            self._drag_vpi_index = None
            self._recompute_design_from_vpis()
        self._profile_pan_start = None

    def _on_profile_scroll(self, event):
        """Scroll to zoom, centred on the current view centre - mirrors
        the Horizontal Alignment tab's chart: scale only, never pans."""
        if self._profile_ax is None or event.inaxes != self._profile_ax:
            return
        ax = self._profile_ax
        xlim, ylim = ax.get_xlim(), ax.get_ylim()
        cx = (xlim[0] + xlim[1]) / 2.0
        cy = (ylim[0] + ylim[1]) / 2.0
        factor = 0.85 if event.button == "up" else (1.0 / 0.85)
        half_w = (xlim[1] - xlim[0]) / 2.0 * factor
        half_h = (ylim[1] - ylim[0]) / 2.0 * factor
        ax.set_xlim(cx - half_w, cx + half_w)
        ax.set_ylim(cy - half_h, cy + half_h)
        self._profile_view_initialized = True
        self._profile_canvas.draw_idle()

    def _reset_profile_view(self):
        self._profile_view_initialized = False
        self._redraw_chart()

    def _drag_vpi_live(self, event):
        if (
            event.inaxes != self._profile_ax
            or event.xdata is None
            or event.ydata is None
        ):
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

        old = vpis[idx]
        vpis[idx] = VPI(x, y, k_override=old.k_override)
        self._recompute_design_from_vpis(idle=True)

    def _insert_vpi_at(self, x, y):
        vpis = self._design_vpis
        if x <= vpis[0].chainage + 1.0 or x >= vpis[-1].chainage - 1.0:
            return  # too close to the alignment's own start/end
        for i in range(len(vpis) - 1):
            if vpis[i].chainage < x < vpis[i + 1].chainage:
                if (
                    x - vpis[i].chainage < 1.0
                    or vpis[i + 1].chainage - x < 1.0
                ):
                    return  # too close to a neighbouring IP - ignore
                self._push_undo_snapshot()
                from .core.vertical_alignment import VPI

                vpis.insert(i + 1, VPI(x, y))
                self._recompute_design_from_vpis()
                self._log(f"Added IP at chainage {x:.1f} m.", level=_MSG_INFO)
                return

    def _delete_vpi(self, idx):
        if idx == 0 or idx == len(self._design_vpis) - 1:
            self._log(
                "Can't delete the first/last IP - it's the alignment's"
                " start/end.",
                level=_MSG_WARNING,
            )
            return
        self._push_undo_snapshot()
        removed = self._design_vpis.pop(idx)
        self._recompute_design_from_vpis()
        self._log(
            f"Deleted IP at chainage {removed.chainage:.1f} m.",
            level=_MSG_INFO,
        )

    def _push_undo_snapshot(self):
        from .core.vertical_alignment import VPI

        self._design_vpis_undo = [
            VPI(v.chainage, v.elevation, k_override=v.k_override)
            for v in self._design_vpis
        ]
        self.btn_undo_edit.setEnabled(True)

    def _undo_last_vpi_edit(self):
        if self._design_vpis_undo is None:
            QMessageBox.information(
                self, "QCT Road Design Suite", "Nothing to undo."
            )
            return
        self._design_vpis = self._design_vpis_undo
        self._design_vpis_undo = None
        self.btn_undo_edit.setEnabled(False)
        self._recompute_design_from_vpis()

    def _recompute_design_from_vpis(self, idle=False):
        from .core.vertical_alignment import fit_curves_for_vpis

        # Use the K/grade/spacing parameters that were active when this
        # profile was CREATED, not whatever the spinboxes currently show -
        # same reasoning as the Horizontal Alignment tab's frozen params:
        # otherwise dragging an IP after later changing those fields
        # (e.g. while preparing a different profile) would silently
        # reshape every IP without an explicit K override, with no
        # indication that's why the profile just changed shape.
        frozen = getattr(self, "_design_frozen_params", None)
        if frozen:
            k_crest_min, k_crest_max = (
                frozen["k_crest_min"],
                frozen["k_crest_max"],
            )
            k_sag_min, k_sag_max = frozen["k_sag_min"], frozen["k_sag_max"]
            min_grade = frozen["min_grade"]
        else:
            k_crest_min, k_crest_max = (
                self.spin_k_crest_min.value(),
                self.spin_k_crest_max.value(),
            )
            k_sag_min, k_sag_max = (
                self.spin_k_sag_min.value(),
                self.spin_k_sag_max.value(),
            )
            min_grade = self.spin_min_slope.value()
        try:
            result = fit_curves_for_vpis(
                self._design_vpis,
                k_crest_min=k_crest_min,
                k_crest_max=k_crest_max,
                k_sag_min=k_sag_min,
                k_sag_max=k_sag_max,
                min_grade=min_grade,
                sample_interval=self.spin_vert_interval.value(),
                chain=self._design_ground_chain,
                elev=self._design_ground_elev,
                min_offset=self.spin_min_offset.value(),
                max_offset=self.spin_max_offset.value(),
            )
        except ValueError:
            # e.g. a drag briefly crossed a neighbour - ignore, next move
            # recovers
            return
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

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        # ---- Left: controls, scrollable ----
        controls = QWidget()
        v = QVBoxLayout(controls)

        form_box = QGroupBox("Corridor inputs")
        form = QFormLayout(form_box)

        self.corridor_design_combo = QgsMapLayerComboBox()
        self.corridor_design_combo.setFilters(_LAYER_FILTER_LINE)
        form.addRow("Design profile layer (3D):", self.corridor_design_combo)

        self.corridor_surface_combo = QgsMapLayerComboBox()
        self.corridor_surface_combo.setFilters(_LAYER_FILTER_RASTER)
        form.addRow("Target surface:", self.corridor_surface_combo)

        self.spin_corridor_frequency = QDoubleSpinBox()
        self.spin_corridor_frequency.setRange(0.1, 1000.0)
        self.spin_corridor_frequency.setDecimals(2)
        self.spin_corridor_frequency.setValue(20.0)
        self.spin_corridor_frequency.setSuffix(" m")
        form.addRow("Frequency:", self.spin_corridor_frequency)

        self.spin_corridor_max_catch = QDoubleSpinBox()
        self.spin_corridor_max_catch.setRange(1.0, 500.0)
        self.spin_corridor_max_catch.setValue(30.0)
        self.spin_corridor_max_catch.setSuffix(" m")
        self.spin_corridor_max_catch.setToolTip(
            "Maximum search distance for a cut/fill slope to catch the "
            "target surface, before giving up and flagging a warning."
        )
        form.addRow("Max catch search distance:", self.spin_corridor_max_catch)

        self.corridor_search_fail_combo = QComboBox()
        self.corridor_search_fail_combo.addItems(
            [
                "Leave a gap (warn)",
                "Wall to surface (keep slope, add vertical face)",
                "Direct tie-in to surface (abandon slope for last stretch)",
            ]
        )
        self.corridor_search_fail_combo.setToolTip(
            "What to do when a Slope/Auto-Slope row never reaches the "
            "target surface within the max catch distance above. "
            "'Wall' keeps the design grade out to that distance, then "
            "closes with a vertical face down/up to the actual surface - "
            "like a retaining wall. 'Direct tie-in' abandons the design "
            "grade for the last stretch and connects straight to the "
            "surface at that distance instead."
        )
        form.addRow(
            "If daylight search fails:", self.corridor_search_fail_combo
        )

        v.addWidget(form_box)

        # --- Chart scale (H and V adjusted separately) ---
        from qgis.PyQt.QtWidgets import QCheckBox

        cs_scale_box = QGroupBox("Cross-section chart scale")
        cs_scale_form = QFormLayout(cs_scale_box)

        self.chk_lock_cs_scale = QCheckBox(
            "Lock to manual H/V scale (unchecked = auto-fit)"
        )
        self.chk_lock_cs_scale.stateChanged.connect(
            lambda _: self._redraw_corridor_grid()
        )
        cs_scale_form.addRow(self.chk_lock_cs_scale)

        self.spin_cs_h_scale = QDoubleSpinBox()
        self.spin_cs_h_scale.setRange(1.0, 5000.0)
        self.spin_cs_h_scale.setValue(100.0)
        self.spin_cs_h_scale.setDecimals(0)
        self.spin_cs_h_scale.valueChanged.connect(
            lambda _: self._redraw_corridor_grid()
        )
        cs_scale_form.addRow("H scale  1 :", self.spin_cs_h_scale)

        self.spin_cs_v_scale = QDoubleSpinBox()
        self.spin_cs_v_scale.setRange(1.0, 5000.0)
        self.spin_cs_v_scale.setValue(50.0)
        self.spin_cs_v_scale.setDecimals(0)
        self.spin_cs_v_scale.valueChanged.connect(
            lambda _: self._redraw_corridor_grid()
        )
        cs_scale_form.addRow("V scale  1 :", self.spin_cs_v_scale)

        v.addWidget(cs_scale_box)

        # --- Cross-section template ---
        template_box = QGroupBox(
            "Cross-section template - resolved outward from one SL=0, "
            "H=0 centreline row. H (Horizontal offset) and V (Vertical "
            "offset) here are relative to that centreline (+R/-L, TOP "
            "surface)."
        )
        template_v = QVBoxLayout(template_box)

        self.corridor_template_table = QTableWidget(0, 6)
        self.corridor_template_table.setHorizontalHeaderLabels(
            ["H", "V", "Grade (1:N)", "SL", "Thickness", "Description"]
        )
        self.corridor_template_table.itemChanged.connect(
            self._on_template_changed
        )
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
            "before/after it resolve outward as the left/right side."
        )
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
                from matplotlib.backends.backend_qtagg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            except ImportError:
                from matplotlib.backends.backend_qt5agg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            self._scratch_figure = Figure(figsize=(4, 2.2))
            self._scratch_canvas = FigureCanvas(self._scratch_figure)
            self._scratch_canvas.setMinimumHeight(160)
            self._scratch_ax = self._scratch_figure.add_subplot(111)
            template_v.addWidget(self._scratch_canvas)
        except ImportError:
            pass

        v.addWidget(template_box)

        self.btn_generate_corridor = QPushButton("Generate cross sections")
        self.btn_generate_corridor.clicked.connect(
            self._generate_corridor_sections
        )
        v.addWidget(self.btn_generate_corridor)

        self.corridor_status_label = QLabel("")
        self.corridor_status_label.setWordWrap(True)
        v.addWidget(self.corridor_status_label)

        self.btn_show_corridor_warnings = QPushButton(
            "View generation warnings..."
        )
        self.btn_show_corridor_warnings.setToolTip(
            "Lists exactly which station/row failed to resolve and why - "
            "the same detail that ends up as gaps in the TIN/surface, "
            "shown per-warning instead of just a count."
        )
        self.btn_show_corridor_warnings.clicked.connect(
            self._show_corridor_warnings
        )
        self.btn_show_corridor_warnings.setEnabled(False)
        v.addWidget(self.btn_show_corridor_warnings)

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
            "A triangle is dropped where neighbouring cross-sections are "
            "further apart than this - stops the TIN bridging a gap between "
            "stations. Long edges along a cross-section (e.g. a long "
            "daylight batter) are never limited by this."
        )
        surface_form.addRow("Max triangle edge:", self.spin_tin_max_edge)

        self.spin_surface_pixel_size = QDoubleSpinBox()
        self.spin_surface_pixel_size.setRange(0.05, 50.0)
        self.spin_surface_pixel_size.setValue(1.0)
        self.spin_surface_pixel_size.setSuffix(" m")
        surface_form.addRow(
            "Surface raster pixel size:", self.spin_surface_pixel_size
        )

        self.btn_build_tin = QPushButton("Build TIN layer")
        self.btn_build_tin.clicked.connect(self._build_corridor_tin)
        self.btn_build_tin.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_tin)

        self.btn_build_surface = QPushButton("Build design surface (raster)")
        self.btn_build_surface.clicked.connect(self._build_corridor_surface)
        self.btn_build_surface.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_surface)

        self.btn_build_tin_and_surface = QPushButton(
            "Build TIN + surface together (guaranteed consistent)"
        )
        self.btn_build_tin_and_surface.setToolTip(
            "Builds both from a single shared triangulation, so they're "
            "always the exact same triangle set - unlike building them "
            "with the two buttons above one after another, where "
            "regenerating cross-sections in between would leave them "
            "silently out of sync."
        )
        self.btn_build_tin_and_surface.clicked.connect(
            self._build_corridor_tin_and_surface
        )
        self.btn_build_tin_and_surface.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_tin_and_surface)

        self.btn_build_subgrade_tin = QPushButton("Build subgrade TIN layer")
        self.btn_build_subgrade_tin.setToolTip(
            "Needs template rows with Thickness > 0."
        )
        self.btn_build_subgrade_tin.clicked.connect(
            lambda: self._build_corridor_tin(subgrade=True)
        )
        self.btn_build_subgrade_tin.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_subgrade_tin)

        self.btn_build_subgrade_surface = QPushButton(
            "Build subgrade surface (raster)"
        )
        self.btn_build_subgrade_surface.setToolTip(
            "Needs template rows with Thickness > 0."
        )
        self.btn_build_subgrade_surface.clicked.connect(
            lambda: self._build_corridor_surface(subgrade=True)
        )
        self.btn_build_subgrade_surface.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_subgrade_surface)

        self.btn_build_subgrade_tin_and_surface = QPushButton(
            "Build subgrade TIN + surface together (guaranteed consistent)"
        )
        self.btn_build_subgrade_tin_and_surface.setToolTip(
            "Needs template rows with Thickness > 0."
        )
        self.btn_build_subgrade_tin_and_surface.clicked.connect(
            lambda: self._build_corridor_tin_and_surface(subgrade=True)
        )
        self.btn_build_subgrade_tin_and_surface.setEnabled(False)
        surface_box_v.addWidget(self.btn_build_subgrade_tin_and_surface)

        v.addWidget(surface_box)

        # --- Cross-section profile export ---
        export_box = QGroupBox("Cross-section profiles")
        export_v = QVBoxLayout(export_box)
        self.btn_export_section_pdf = QPushButton(
            "Export all cross-section profiles (PDF)"
        )
        self.btn_export_section_pdf.clicked.connect(
            self._export_cross_section_pdf
        )
        self.btn_export_section_pdf.setEnabled(False)
        export_v.addWidget(self.btn_export_section_pdf)

        self.btn_export_road_strings = QPushButton("Export road string lines")
        self.btn_export_road_strings.setToolTip(
            "One continuous 3D line per template row (e.g. 'pavement edge "
            "left') running the length of the corridor, instead of per-"
            "station cross-sections."
        )
        self.btn_export_road_strings.clicked.connect(self._export_road_strings)
        self.btn_export_road_strings.setEnabled(False)
        export_v.addWidget(self.btn_export_road_strings)

        v.addWidget(export_box)

        v.addStretch(1)

        self._populate_default_template()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(controls)
        scroll.setMinimumWidth(240)
        # No maximum width - the divider must stay freely draggable in
        # both directions. Initial split (below) is heavily biased toward
        # the chart; dragging the handle can still widen the panel any
        # time more room is needed for the template table.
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
        self.corridor_per_view_combo.currentTextChanged.connect(
            self._on_corridor_per_view_changed
        )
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
        self.corridor_station_combo.currentIndexChanged.connect(
            self._on_corridor_station_jump
        )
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
                from matplotlib.backends.backend_qtagg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            except ImportError:
                from matplotlib.backends.backend_qt5agg import (
                    FigureCanvasQTAgg as FigureCanvas,
                )
            self._corridor_figure = Figure(figsize=(9, 6))
            self._corridor_canvas = FigureCanvas(self._corridor_figure)
            self._corridor_canvas.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
            )
            self._corridor_canvas.setMinimumSize(300, 250)
            chart_v.addWidget(self._corridor_canvas, 1)
        except ImportError:
            chart_v.addWidget(
                QLabel(
                    "matplotlib is not available - cross-section profile"
                    " charts can't be drawn, but layer/TIN/surface generation"
                    " still works."
                )
            )

        splitter.addWidget(chart_widget)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([260, 1400])

        return w

    def _populate_default_template(self):
        # A realistic example demonstrating all three row types: SL=2
        # auto-slope daylight at both edges, SL=0 fixed points for the
        # pavement/shoulder/centreline. Edit the rows or import your own
        # CSV to match your real design.
        # (h, v, grade, sl, thickness, description)
        rows = [
            (
                None,
                None,
                2.0,
                2,
                0.0,
                "Daylight L (fixed down 1:2 to surface)",
            ),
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
            self.corridor_template_table.setItem(
                i, 0, QTableWidgetItem(h_text)
            )
            self.corridor_template_table.setItem(
                i, 1, QTableWidgetItem(v_text)
            )
            self.corridor_template_table.setItem(
                i, 2, QTableWidgetItem(grade_text)
            )
            self.corridor_template_table.setItem(
                i, 3, QTableWidgetItem(str(int(sl)))
            )
            self.corridor_template_table.setItem(
                i, 4, QTableWidgetItem(str(thickness))
            )
            self.corridor_template_table.setItem(
                i, 5, QTableWidgetItem(str(desc))
            )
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

            h_text, v_text, grade_text = (
                cell(0).strip(),
                cell(1).strip(),
                cell(2).strip(),
            )
            sl_text = cell(3, "0").strip()
            if not h_text and not v_text and not grade_text and not sl_text:
                continue

            def parse_or_none(text, label):
                if text == "":
                    return None
                try:
                    return float(text)
                except ValueError:
                    raise ValueError(
                        f"Row {r + 1}: {label} must be a number, or blank."
                    )

            h = parse_or_none(h_text, "H")
            v = parse_or_none(v_text, "V")
            grade = parse_or_none(grade_text, "Grade")

            try:
                sl = int(float(sl_text or 0))
            except ValueError:
                raise ValueError(
                    f"Row {r + 1}: Slope_Type (SL) must be 0, 1 or 2."
                )
            if sl not in (0, 1, 2):
                raise ValueError(
                    f"Row {r + 1}: Slope_Type (SL) must be 0, 1 or 2, got"
                    f" {sl}."
                )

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
        points = [
            TemplatePoint(
                sl=sl,
                h=h,
                v=v,
                grade=grade,
                thickness=thickness,
                description=description,
            )
            for h, v, grade, sl, thickness, description in rows
        ]
        return CrossSectionTemplate(points=points)

    def _import_template_csv(self):
        filepath, _ = QFileDialog.getOpenFileName(
            self, "Import cross-section template", "", "CSV files (*.csv)"
        )
        if not filepath:
            return
        try:
            rows = qctcore.import_template_csv(filepath)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Could not import template CSV: {e}"
            )
            return
        self._set_template_rows(rows)
        self._log(
            f"Imported {len(rows)} template rows from {filepath}",
            level=_MSG_SUCCESS,
        )

    def _export_template_csv(self):
        try:
            rows = self._read_template_rows()
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Design Suite", str(e))
            return
        if not rows:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Template is empty."
            )
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export cross-section template", "", "CSV files (*.csv)"
        )
        if not filepath:
            return
        try:
            qctcore.export_template_csv(rows, filepath)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Could not export template CSV: {e}"
            )
            return
        self._log(f"Template exported to {filepath}", level=_MSG_SUCCESS)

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

            points = [
                TemplatePoint(
                    sl=sl,
                    h=h,
                    v=v,
                    grade=grade,
                    thickness=thickness,
                    description=desc,
                )
                for h, v, grade, sl, thickness, desc in rows
            ]
            center_idx = None
            for i, p in enumerate(points):
                if p.sl == 0 and (p.h is None or abs(p.h) < 1e-9):
                    center_idx = i
                    break

            if center_idx is None:
                ax.text(
                    0.5,
                    0.5,
                    "Add an SL=0 row with H=0\n(centreline reference)",
                    transform=ax.transAxes,
                    ha="center",
                    va="center",
                    fontsize=8,
                    color="crimson",
                )
            else:
                center_row = points[center_idx]
                center_v = center_row.v if center_row.v is not None else 0.0
                left_rows = list(reversed(points[:center_idx]))
                right_rows = points[center_idx + 1:]

                left_pts, left_extra = self._scratch_resolve_side(
                    left_rows, -1, 0.0, center_v
                )
                right_pts, right_extra = self._scratch_resolve_side(
                    right_rows, +1, 0.0, center_v
                )
                chain = (
                    list(reversed(left_pts))
                    + [(0.0, center_v, "point", center_row.thickness)]
                    + right_pts
                )

                hs = [c[0] for c in chain]
                vs = [c[1] for c in chain]
                for i in range(len(chain) - 1):
                    is_illustrative = chain[i][2].startswith(
                        "illustrative"
                    ) or chain[i + 1][2].startswith("illustrative")
                    style = ":" if is_illustrative else "-"
                    ax.plot(
                        hs[i: i + 2],
                        vs[i: i + 2],
                        color="crimson",
                        linewidth=1.6,
                        linestyle=style,
                    )
                ax.plot(hs, vs, "o", color="crimson", markersize=3, zorder=4)

                # Auto-Slope rows: the SECOND (alternate direction) branch,
                # not part of the main chain, drawn as its own dashed line.
                for h0, v0, h1, v1 in left_extra + right_extra:
                    ax.plot(
                        [h0, h1],
                        [v0, v1],
                        color="#1565C0",
                        linewidth=1.1,
                        linestyle=(0, (2, 2)),
                        alpha=0.7,
                        zorder=3,
                    )

                subgrade_hs, subgrade_vs = [], []
                for h, v, kind, thickness in chain:
                    if kind.startswith("illustrative"):
                        ax.plot(
                            h, v, "o", color="#1565C0", markersize=4, zorder=5
                        )
                    if thickness and thickness > 0:
                        ax.plot(
                            [h, h],
                            [v, v - thickness],
                            color="#8B4513",
                            linewidth=0.8,
                            linestyle=":",
                            alpha=0.7,
                        )
                        subgrade_hs.append(h)
                        subgrade_vs.append(v - thickness)
                if len(subgrade_hs) >= 2:
                    ax.plot(
                        subgrade_hs,
                        subgrade_vs,
                        color="#8B4513",
                        linewidth=1.4,
                        marker="s",
                        markersize=3,
                        label="Subgrade",
                        zorder=4,
                    )

                ax.axvline(0, color="gray", linewidth=0.5, linestyle=":")
                if subgrade_hs:
                    ax.legend(fontsize=6, loc="upper right", framealpha=0.85)

        ax.set_xlabel("Horizontal offset (m)", fontsize=7)
        ax.set_ylabel("Vertical offset (m)", fontsize=7)
        ax.set_title(
            "Template scratch (dotted = illustrative, needs real surface)",
            fontsize=7,
        )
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
                    # invalid template - real engine will report this clearly
                    break
                n = abs(row.grade)
                rise = (
                    1.0 / n if row.grade > 0 else -1.0 / n
                )  # >0 = UP, <0 = DOWN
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
                    # else: sign mismatch - V limit dropped (as in the engine)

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

    def _show_corridor_warnings(self):
        """Lists every per-station generation warning (chainage + the
        exact reason a row didn't resolve), sorted by chainage - the
        detail behind gaps in the TIN/surface, which otherwise only shows
        up as a bare count. Distinguishing a genuine failure (e.g. no
        surface catch within the search distance) from the daylight
        boundary legitimately stepping in/out with changing terrain is
        the whole point of seeing the actual messages."""
        if not self._corridor_sections:
            QMessageBox.information(
                self, "QCT Road Design Suite", "Generate cross sections first."
            )
            return
        rows = []
        for sec in self._corridor_sections:
            for w in sec.warnings:
                rows.append((sec.chainage, w))
        if not rows:
            QMessageBox.information(
                self,
                "QCT Road Design Suite",
                "No warnings from the last generation.",
            )
            return
        rows.sort(key=lambda r: r[0])

        dlg = QDialog(self)
        dlg.setWindowTitle(
            "QCT Road Design Suite - Cross-section generation warnings"
        )
        dlg.resize(760, 440)
        layout = QVBoxLayout(dlg)

        summary = QLabel(
            f"{len(rows)} warning(s) across {len({r[0] for r in rows})}"
            " station(s). "
            f"Each one is a row (template point) that didn't resolve at that "
            f"chainage - the corresponding gap in the TIN/surface is a"
            f" direct, "
            f"correct consequence of the point being missing there, not a "
            f'triangulation bug. "No surface catch found" means the daylight '
            f"search ran out of distance before crossing the target surface - "
            f"increase the max catch distance, or the ground genuinely"
            f" doesn't "
            f"support this template there."
        )
        summary.setWordWrap(True)
        layout.addWidget(summary)

        text_edit = QTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        text_edit.setStyleSheet("font-family: monospace; font-size: 11px;")
        text_edit.setPlainText(
            "\n".join(f"CH {ch:8.2f}   {msg}" for ch, msg in rows)
        )
        layout.addWidget(text_edit)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        btns.accepted.connect(dlg.accept)
        layout.addWidget(btns)
        dlg.exec()

    def _generate_corridor_sections(self):
        design_layer = self.corridor_design_combo.currentLayer()
        surface_layer = self.corridor_surface_combo.currentLayer()
        if design_layer is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Select a design profile layer."
            )
            return
        if surface_layer is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Select a target surface."
            )
            return

        try:
            template = self._read_template()
        except ValueError as e:
            QMessageBox.warning(self, "QCT Road Design Suite", str(e))
            return

        feats = list(design_layer.getFeatures())
        if not feats:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "The design profile layer has no features.",
            )
            return

        try:
            geom = qctcore.alignment_layer_to_single_geometry(
                design_layer, feats
            )
            geom = qctcore.geometry_to_project_crs(geom, design_layer)
            chainages, elevations = (
                qctcore.extract_chainage_elevation_from_3d_line(geom)
            )
            if len(chainages) < 2:
                raise ValueError(
                    "This layer's geometry doesn't have usable Z values - it "
                    "needs to be a 3D line, e.g. one added via 'Add design "
                    "line to map (3D)' on the Vertical Alignment tab."
                )
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not read the design profile layer: {e}",
            )
            return

        stations = qctcore.stations_from_design(
            geom, chainages, elevations, self.spin_corridor_frequency.value()
        )
        if not stations:
            QMessageBox.warning(
                self,
                "QCT Road Design Suite",
                "No stations could be generated - check the "
                "frequency and the layer's length.",
            )
            return

        sampler = qctcore.make_raster_sampler(surface_layer)

        from .core.corridor import generate_cross_sections

        fail_mode_map = {0: "gap", 1: "wall", 2: "direct_tie"}
        on_search_fail = fail_mode_map.get(
            self.corridor_search_fail_combo.currentIndex(), "gap"
        )
        try:
            sections = generate_cross_sections(
                stations,
                template,
                sampler,
                max_catch_distance=self.spin_corridor_max_catch.value(),
                on_search_fail=on_search_fail,
            )
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Cross-section generation failed: {e}",
            )
            return

        try:
            top_layer = qctcore.build_top_cross_section_layer(
                sections, QgsProject.instance().crs()
            )
            self._add_layer_to_group(top_layer)
            self._auto_save_gpkg(top_layer, "corridor_cross_sections_top")
            if any(s.subgrade_points for s in sections):
                subgrade_layer = qctcore.build_subgrade_cross_section_layer(
                    sections, QgsProject.instance().crs()
                )
                self._add_layer_to_group(subgrade_layer)
                self._auto_save_gpkg(
                    subgrade_layer, "corridor_cross_sections_subgrade"
                )
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite",
                f"Could not build the cross-section layer: {e}",
            )
            return

        self._corridor_sections = sections
        self._corridor_sampler = sampler
        self._corridor_template = template
        self.btn_build_tin.setEnabled(True)
        self.btn_build_surface.setEnabled(True)
        self.btn_build_tin_and_surface.setEnabled(True)
        has_subgrade = any(s.subgrade_points for s in sections)
        self.btn_build_subgrade_tin.setEnabled(has_subgrade)
        self.btn_build_subgrade_surface.setEnabled(has_subgrade)
        self.btn_build_subgrade_tin_and_surface.setEnabled(has_subgrade)
        self.btn_export_section_pdf.setEnabled(True)
        self.btn_export_road_strings.setEnabled(True)

        self.corridor_station_combo.blockSignals(True)
        self.corridor_station_combo.clear()
        self.corridor_station_combo.addItems(
            [f"{s.chainage:.1f}" for s in sections]
        )
        self.corridor_station_combo.blockSignals(False)
        self._corridor_page_index = 0
        self._redraw_corridor_grid()

        n_warn = sum(1 for s in sections for _ in s.warnings)
        self.corridor_status_label.setText(
            f"Generated {len(sections)} cross sections, {n_warn} warning(s) "
            "(see the 'warnings' attribute on the output layer for sections "
            "that didn't fully catch the target surface)."
        )
        self.btn_show_corridor_warnings.setEnabled(n_warn > 0)
        self._log(
            f"Generated {len(sections)} cross sections"
            + (f" with {n_warn} warning(s)." if n_warn else "."),
            level=_MSG_WARNING if n_warn else _MSG_SUCCESS,
        )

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
        self._corridor_page_index = max(
            0, min(self._corridor_page_index, n_pages - 1)
        )
        start = self._corridor_page_index * n
        subset = self._corridor_sections[start: start + n]

        self._corridor_figure.clear()
        axes = self._corridor_figure.subplots(rows, cols, squeeze=False)
        self._corridor_axes = [ax for row in axes for ax in row]

        for i, ax in enumerate(self._corridor_axes):
            if i < len(subset):
                self._draw_cross_section_chart_on_ax(
                    ax, subset[i], show_legend=(i == 0)
                )
            else:
                ax.axis("off")

        self._corridor_figure.tight_layout()
        self._corridor_canvas.draw()
        self.corridor_page_label.setText(
            f"Page {self._corridor_page_index + 1} / {n_pages}  (stations"
            f" {start + 1}-{start + len(subset)} of"
            f" {len(self._corridor_sections)})"
        )

    def _draw_cross_section_chart_on_ax(self, ax, section, show_legend=True):
        ax.clear()

        offsets = [p.offset for p in section.points]
        elevs = [p.z for p in section.points]
        ax.plot(
            offsets,
            elevs,
            color="crimson",
            linewidth=1.6,
            marker="o",
            markersize=3,
            label="Design template",
            zorder=4,
        )

        if len(section.subgrade_points) >= 2:
            sub_offsets = [p.offset for p in section.subgrade_points]
            sub_elevs = [p.z for p in section.subgrade_points]
            ax.plot(
                sub_offsets,
                sub_elevs,
                color="#8B4513",
                linewidth=1.3,
                marker="s",
                markersize=3,
                linestyle="--",
                label="Subgrade",
                zorder=3.5,
            )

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
                ax.plot(
                    gxs,
                    gzs,
                    color="#8B4513",
                    linewidth=1.1,
                    label="Existing ground",
                    zorder=3,
                )

        for p in section.points:
            if p.kind == "daylight":
                ax.plot(
                    p.offset,
                    p.z,
                    "o",
                    color="#E07B00",
                    markersize=5,
                    zorder=5,
                    label="Daylight (surface catch)",
                )
            elif p.kind == "wall":
                ax.plot(
                    p.offset,
                    p.z,
                    "s",
                    color="#9C27B0",
                    markersize=5,
                    zorder=5,
                    label="Wall closure",
                )

        ax.axvline(0, color="gray", linewidth=0.6, linestyle=":")
        ax.set_xlabel("Horizontal offset (m)", fontsize=8)
        ax.set_ylabel("Vertical offset (m)", fontsize=8)
        ax.set_title(
            f"CH {section.chainage:.2f}"
            + (
                f"  [{len(section.warnings)} warn]" if section.warnings else ""
            ),
            fontsize=9,
        )
        ax.grid(True, linewidth=0.3, alpha=0.5)
        ax.tick_params(labelsize=7)

        if (
            getattr(self, "chk_lock_cs_scale", None) is not None
            and self.chk_lock_cs_scale.isChecked()
        ):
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
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Generate cross sections first."
            )
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self, "Export cross-section profiles", "", "PDF (*.pdf)"
        )
        if not filepath:
            return
        try:
            from matplotlib.backends.backend_pdf import PdfPages
            from matplotlib.figure import Figure
        except ImportError:
            QMessageBox.critical(
                self,
                "QCT Road Design Suite",
                "matplotlib is not available - can't export a PDF.",
            )
            return

        n = self._per_view()
        rows, cols = self._corridor_grid_dims(n)
        try:
            with PdfPages(filepath) as pdf:
                for start in range(0, len(self._corridor_sections), n):
                    subset = self._corridor_sections[start: start + n]
                    fig = Figure(figsize=(11.69, 8.27))  # A4 landscape
                    axes = fig.subplots(rows, cols, squeeze=False)
                    flat_axes = [ax for row in axes for ax in row]
                    for i, ax in enumerate(flat_axes):
                        if i < len(subset):
                            self._draw_cross_section_chart_on_ax(
                                ax, subset[i], show_legend=(i == 0)
                            )
                        else:
                            ax.axis("off")
                    fig.tight_layout()
                    pdf.savefig(fig)
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"PDF export failed: {e}"
            )
            return

        self._log(
            f"Exported {len(self._corridor_sections)} cross-section profiles"
            f" to {filepath}",
            level=_MSG_SUCCESS,
        )

    def _export_road_strings(self):
        if not self._corridor_sections or self._corridor_template is None:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Generate cross sections first."
            )
            return
        try:
            layer = qctcore.build_road_string_layer(
                self._corridor_sections,
                self._corridor_template,
                QgsProject.instance().crs(),
            )
            self._add_layer_to_group(layer)
            self._auto_save_gpkg(layer, "corridor_road_strings")
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Road string export failed: {e}"
            )
            return

        self._log("Road string lines added to the map.", level=_MSG_SUCCESS)

    def _build_corridor_tin(self, subgrade=False):
        if not self._corridor_sections:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Generate cross sections first."
            )
            return
        try:
            xy, z, simplices, tri_warnings = qctcore.triangulate_sections(
                self._corridor_sections,
                use_subgrade=subgrade,
                max_edge_length=self.spin_tin_max_edge.value(),
            )
            layer_name = (
                "QCT Corridor Subgrade TIN" if subgrade else "QCT Corridor TIN"
            )
            layer = qctcore.build_tin_layer(
                xy,
                z,
                simplices,
                QgsProject.instance().crs(),
                max_edge_length=None,
                layer_name=layer_name,
            )
            self._add_layer_to_group(layer)
            self._auto_save_gpkg(
                layer, "corridor_subgrade_tin" if subgrade else "corridor_tin"
            )
        except ImportError as e:
            self._show_error(
                "QCT Road Design Suite", str(e), include_traceback=False
            )
            return
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"TIN generation failed: {e}"
            )
            return

        for w in tri_warnings:
            self._log(w, level=_MSG_WARNING)
        self._log(
            f"{'Subgrade' if subgrade else 'Design'} TIN added to the map.",
            level=_MSG_SUCCESS,
        )

    def _build_corridor_surface(self, subgrade=False):
        if not self._corridor_sections:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Generate cross sections first."
            )
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self,
            (
                "Save subgrade surface raster"
                if subgrade
                else "Save design surface raster"
            ),
            "",
            "GeoTIFF (*.tif)",
        )
        if not filepath:
            return
        try:
            xy, z, simplices, tri_warnings = qctcore.triangulate_sections(
                self._corridor_sections,
                use_subgrade=subgrade,
                max_edge_length=self.spin_tin_max_edge.value(),
            )
            self._release_layers_for_file(filepath)
            qctcore.build_design_surface_raster(
                xy,
                z,
                simplices,
                self.spin_surface_pixel_size.value(),
                filepath,
                QgsProject.instance().crs(),
                max_edge_length=None,  # already applied when triangulating
            )
        except ImportError as e:
            self._show_error(
                "QCT Road Design Suite", str(e), include_traceback=False
            )
            return
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"Surface generation failed: {e}"
            )
            return

        try:
            from qgis.core import QgsRasterLayer

            layer_name = (
                "QCT Subgrade Surface" if subgrade else "QCT Design Surface"
            )
            raster_layer = QgsRasterLayer(filepath, layer_name)
            self._add_layer_to_group(raster_layer)
        except Exception as e:  # noqa: BLE001 - the file itself was written
            self._log(
                f"Surface raster was saved but could not be added to the "
                f"map ({e}) - add {filepath} manually.",
                level=_MSG_WARNING,
            )

        for w in tri_warnings:
            self._log(w, level=_MSG_WARNING)
        self._log(
            f"{'Subgrade' if subgrade else 'Design'} surface saved to"
            f" {filepath}",
            level=_MSG_SUCCESS,
        )

    def _build_corridor_tin_and_surface(self, subgrade=False):
        """Builds the TIN layer AND the rasterized surface from a single
        shared triangulation call, so the two outputs are guaranteed to be
        the exact same triangle set - unlike using the two separate
        buttons one after another, where regenerating cross-sections in
        between would leave the TIN you're looking at silently stale
        relative to a freshly-built surface (or vice versa)."""
        if not self._corridor_sections:
            QMessageBox.warning(
                self, "QCT Road Design Suite", "Generate cross sections first."
            )
            return
        filepath, _ = QFileDialog.getSaveFileName(
            self,
            (
                "Save subgrade surface raster"
                if subgrade
                else "Save design surface raster"
            ),
            "",
            "GeoTIFF (*.tif)",
        )
        if not filepath:
            return

        try:
            xy, z, simplices, tri_warnings = qctcore.triangulate_sections(
                self._corridor_sections,
                use_subgrade=subgrade,
                max_edge_length=self.spin_tin_max_edge.value(),
            )

            tin_layer_name = (
                "QCT Corridor Subgrade TIN" if subgrade else "QCT Corridor TIN"
            )
            tin_layer = qctcore.build_tin_layer(
                xy,
                z,
                simplices,
                QgsProject.instance().crs(),
                max_edge_length=None,
                layer_name=tin_layer_name,
            )
            self._add_layer_to_group(tin_layer)
            self._auto_save_gpkg(
                tin_layer,
                "corridor_subgrade_tin" if subgrade else "corridor_tin",
            )

            self._release_layers_for_file(filepath)
            qctcore.build_design_surface_raster(
                xy,
                z,
                simplices,
                self.spin_surface_pixel_size.value(),
                filepath,
                QgsProject.instance().crs(),
                max_edge_length=None,  # already applied when triangulating
            )
        except ImportError as e:
            self._show_error(
                "QCT Road Design Suite", str(e), include_traceback=False
            )
            return
        except Exception as e:
            self._show_error(
                "QCT Road Design Suite", f"TIN/surface generation failed: {e}"
            )
            return

        try:
            from qgis.core import QgsRasterLayer

            raster_layer_name = (
                "QCT Subgrade Surface" if subgrade else "QCT Design Surface"
            )
            raster_layer = QgsRasterLayer(filepath, raster_layer_name)
            self._add_layer_to_group(raster_layer)
        except Exception as e:  # noqa: BLE001 - the file itself was written
            self._log(
                f"Surface raster was saved but could not be added to the "
                f"map ({e}) - add {filepath} manually.",
                level=_MSG_WARNING,
            )

        for w in tri_warnings:
            self._log(w, level=_MSG_WARNING)
        self._log(
            f"{'Subgrade' if subgrade else 'Design'} TIN + surface built"
            " together from the same triangulation (guaranteed consistent)"
            f" and saved to {filepath}.",
            level=_MSG_SUCCESS,
        )
