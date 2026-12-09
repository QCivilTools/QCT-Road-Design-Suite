# -*- coding: utf-8 -*-
"""
QCT Road Design Suite - QGIS 3/4 (Qt5/Qt6) enum compatibility shim.

Most PyQt widget enums (Qt.*, QMessageBox.*, QDialogButtonBox.*, etc.) have
long had a fully-scoped nested form (e.g. Qt.ItemDataRole.UserRole) that
works unchanged on both PyQt5 and PyQt6 - those call sites are simply
rewritten to the scoped form throughout this plugin (via the official
QGIS pyqt5_to_pyqt6.py migration script) and need no runtime help.

A separate, smaller set of QGIS-CORE enums (not Qt's own) have been
migrating into the central `Qgis` namespace across several QGIS 3.x
releases, independently of the Qt5->Qt6 switch - e.g. QgsWkbTypes'
GeometryType nested class was only added in QGIS 3.30, and some of its
members/classes keep moving (QgsRaster.IdentifyFormat's constructor
argument became Qgis.RasterIdentifyFormat by QGIS 4.2 per the pyqgis
docs). This plugin's qgisMinimumVersion is 3.28 - older than when some of
these nested forms even existed - so hard-coding any ONE nested path for
these specific enums risks breaking either the 3.28 floor or a future 4.x
release, and that can't be verified against a live QGIS of every version
from inside this environment.

resolve_enum() tries a list of candidate attribute paths, in order, and
returns the first one that actually exists at runtime - so these specific
values degrade gracefully across QGIS versions instead of assuming one
fixed internal layout. Written once here and reused everywhere this
applies, rather than repeating the try/except at every call site.
"""


def resolve_enum(*candidates):
    """Each candidate is (root_object, 'attr1', 'attr2', ...) - a dotted
    attribute chain starting from some already-imported object (a class
    or module). Returns the value of the first chain that resolves
    without an AttributeError. Raises AttributeError, naming every
    candidate tried, if none of them resolve - so a genuine incompatibility
    fails loudly at plugin load time rather than silently doing the wrong
    thing."""
    tried = []
    for root, *attrs in candidates:
        cur = root
        path = getattr(root, "__name__", repr(root))
        ok = True
        for a in attrs:
            path += f".{a}"
            try:
                cur = getattr(cur, a)
            except AttributeError:
                ok = False
                break
        if ok:
            return cur
        tried.append(path)
    raise AttributeError(
        "qgis_compat.resolve_enum: none of these resolved on this QGIS build: "
        + ", ".join(tried)
    )


# QgsField type, resolved per QCT-Plugin-Structure-Standard.md section 8.3:
# QGIS 3.38+ (all of QGIS 4) wants a QMetaType.Type, QGIS 3.36 and older
# only accept a QVariant.Type, and the QGIS version number can't be used to
# tell which - so probe QgsField's own constructor once and cache it.
_FIELD_TYPES = {}
_FIELD_TYPE_NAMES = {
    "string": ("QString", "String"),
    "int": ("Int", "Int"),
    "double": ("Double", "Double"),
}


def field_type(kind):
    """kind: 'string', 'int' or 'double'. Returns the value to pass as
    QgsField's type argument on this QGIS build."""
    if kind in _FIELD_TYPES:
        return _FIELD_TYPES[kind]
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QVariant
    meta_name, variant_name = _FIELD_TYPE_NAMES[kind]
    try:
        from qgis.PyQt.QtCore import QMetaType
        value = getattr(QMetaType.Type, meta_name)
        QgsField("__qct_probe__", value)
    except (TypeError, ImportError, AttributeError):
        value = getattr(QVariant, variant_name)
    _FIELD_TYPES[kind] = value
    return value
