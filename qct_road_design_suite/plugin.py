# -*- coding: utf-8 -*-
import os
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QToolBar

from .qct_menu_helper import (
    get_or_create_qct_menu,
    remove_action_from_qct_menu,
)

QCT_TOOLBAR_TITLE = "QCivilTools"
QCT_TOOLBAR_OBJECT_NAME = "QCivilToolsToolBar"


def _get_or_create_qct_toolbar(iface):
    """Return the shared QCivilTools toolbar, found by object name first,
    then by window title (in case another QCT plugin created it under a
    different object name), creating it if genuinely missing. Not part of
    qct_menu_helper.py (which only documents the shared menu) - kept here
    so the helper file can stay a verbatim copy across all QCT plugins."""
    main_window = iface.mainWindow()
    for tb in main_window.findChildren(QToolBar):
        if tb.objectName() == QCT_TOOLBAR_OBJECT_NAME:
            return tb
    for tb in main_window.findChildren(QToolBar):
        if tb.windowTitle().replace("&", "") == QCT_TOOLBAR_TITLE:
            return tb
    toolbar = iface.addToolBar(QCT_TOOLBAR_TITLE)
    toolbar.setObjectName(QCT_TOOLBAR_OBJECT_NAME)
    return toolbar


class QCTRoadDesignSuitePlugin:
    """QGIS plugin entry point for QCT Road Design Suite."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.action = None
        self.dialog = None
        self._toolbar = None

    def initGui(self):
        icon = QIcon(os.path.join(self.plugin_dir, "icon.png"))
        self.action = QAction(
            icon, "Road Design Suite", self.iface.mainWindow()
        )
        self.action.triggered.connect(self.run)

        menu = get_or_create_qct_menu(self.iface)
        menu.addAction(self.action)

        # category=Vector in metadata.txt - register into the matching
        # built-in QGIS category menu too, per the QCT Structure
        # Standard §2.
        self.iface.addPluginToVectorMenu("QCivilTools", self.action)

        self._toolbar = _get_or_create_qct_toolbar(self.iface)
        self._toolbar.addAction(self.action)

    def unload(self):
        remove_action_from_qct_menu(self.iface, self.action)
        self.iface.removePluginVectorMenu("QCivilTools", self.action)
        if self._toolbar is not None:
            self._toolbar.removeAction(self.action)
        self.dialog = None

    def run(self):
        if self.dialog is None:
            from .dialog import QCTRoadDesignSuiteDialog

            self.dialog = QCTRoadDesignSuiteDialog(self.iface)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
