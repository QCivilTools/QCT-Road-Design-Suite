# -*- coding: utf-8 -*-
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.core import QgsWkbTypes, QgsPointXY
from qgis.gui import QgsMapTool, QgsRubberBand

from .core.qgis_compat import resolve_enum

# See core/qgis_compat.py's docstring: QgsWkbTypes.GeometryType was only
# added as a nested class in QGIS 3.30, after this plugin's 3.28 floor, so
# this resolves whichever form is actually present rather than assuming one.
_LINE_GEOMETRY = resolve_enum(
    (QgsWkbTypes, "GeometryType", "LineGeometry"),
    (QgsWkbTypes, "LineGeometry"),
)


class CaptureLineTool(QgsMapTool):
    """Simple, crash-safe click-to-digitize tool: left-click adds a vertex
    (drawn live with a QgsRubberBand), right-click or Enter finishes,
    Escape cancels. Deliberately NOT based on QgsMapToolCapture /
    QgsMapToolAdvancedDigitizing - that base class requires a real
    QgsAdvancedDigitizingDockWidget and passing None to it is a known way
    to crash QGIS at the C++ level (no Python traceback, the app just
    disappears) rather than raise a catchable Python exception."""

    def __init__(self, canvas, on_finished):
        super().__init__(canvas)
        self._on_finished = on_finished
        self._points = []
        self._done = False
        self._rubber_band = QgsRubberBand(canvas, _LINE_GEOMETRY)
        self._rubber_band.setColor(QColor(255, 0, 0))
        self._rubber_band.setWidth(2)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasPressEvent(self, e):
        pt = QgsPointXY(self.toMapCoordinates(e.pos()))
        if e.button() == Qt.MouseButton.LeftButton:
            self._points.append(pt)
            self._rubber_band.addPoint(pt, True)
        elif e.button() == Qt.MouseButton.RightButton:
            self._finish()

    def keyPressEvent(self, e):
        if e.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._finish()
        elif e.key() == Qt.Key.Key_Escape:
            self._finish(cancelled=True)

    def _finish(self, cancelled=False):
        if self._done:
            return
        self._done = True
        pts = [] if cancelled else list(self._points)
        self._rubber_band.reset(_LINE_GEOMETRY)
        self._on_finished(pts)

    def deactivate(self):
        # Covers the case where the user switches to a different canvas
        # tool mid-digitising (toolbar click, Esc handled elsewhere, etc.)
        # - make sure the dialog still gets restored exactly once.
        if not self._done:
            self._done = True
            self._rubber_band.reset(_LINE_GEOMETRY)
            self._on_finished([])
        super().deactivate()
