# -*- coding: utf-8 -*-
"""QCT Road Design Suite plugin loader."""

import sys


def _evict_stale_modules():
    """Evict all previously-imported submodules of this plugin from
    sys.modules so a reinstall/upgrade is picked up without requiring a
    full QGIS restart (see QCT-Plugin-Structure-Standard.md section 3).
    Uses the __name__ prefix rather than a fixed 'qct_<toolname>' string
    since this plugin's submodules (plugin, dialog, core, core.*) are
    accessed via relative imports and are keyed in sys.modules under this
    package's actual (possibly hyphenated) install folder name."""
    prefix = __name__ + "."
    for mod_name in [m for m in sys.modules if m.startswith(prefix)]:
        del sys.modules[mod_name]


def classFactory(iface):
    _evict_stale_modules()
    from .plugin import QCTRoadDesignSuitePlugin

    return QCTRoadDesignSuitePlugin(iface)
