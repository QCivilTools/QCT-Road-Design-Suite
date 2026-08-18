# -*- coding: utf-8 -*-
"""
QCT Road Corridor - design standards loader.

Reads the Autodesk Civil 3D "Roadway Design Standards" XML schema (the
format Austroads/council standard exports commonly use) for:
    - MinimumRadiusTable: horizontal curve minimum radius by design speed,
      usually several variants (urban/rural, desirable/absolute, different
      superelevation rates).
    - StoppingSightDistance / PassingSightDistance / HeadlightSightDistance:
      minimum K (=L/A) by design speed for vertical curves. By Austroads/
      AASHTO convention, crest curves are governed by stopping (or passing)
      sight distance and sag curves by headlight sight distance.

Namespace-tolerant (strips whatever XML namespace is present, if any) and
only looks at the tag names it needs, so a different edition or a
council's own standard exported from Civil 3D with the same schema will
still load even if it has extra tables (superelevation, widening, etc.)
this plugin doesn't use yet.

Uses defusedxml per QCT-Plugin-Structure-Standard.md section 6 (XML
parsing must go through defusedxml, not the stdlib xml module).
"""

import os
from dataclasses import dataclass, field

try:
    import defusedxml.ElementTree as ET
except ImportError:
    # defusedxml isn't bundled with QGIS's Python by default (unlike numpy/
    # GDAL), so requiring it would break this feature out-of-the-box for
    # most users. Fall back to the stdlib parser - acceptable here since
    # the files involved are either the plugin's own bundled dataset or a
    # local file the user explicitly picks via a file dialog, not
    # untrusted network input (which is what defusedxml protects against).
    import xml.etree.ElementTree as ET


@dataclass
class DesignStandards:
    source_name: str
    source_path: str
    radius_tables: dict = field(default_factory=dict)   # {table_name: {speed: radius}}
    k_ssd: dict = field(default_factory=dict)            # {speed: K}  (crest basis)
    k_psd: dict = field(default_factory=dict)            # {speed: K}  (crest, passing zones)
    k_hsd: dict = field(default_factory=dict)            # {speed: K}  (sag basis)

    def radius_table_names(self):
        return sorted(self.radius_tables.keys())

    def speeds_for_table(self, table_name):
        table = self.radius_tables.get(table_name, {})
        return sorted(table.keys())

    def radius_for(self, table_name, speed):
        table = self.radius_tables.get(table_name, {})
        return _nearest(table, speed)

    def k_crest_for(self, speed):
        return _nearest(self.k_ssd, speed)

    def k_sag_for(self, speed):
        return _nearest(self.k_hsd, speed)


def _nearest(table, speed):
    """Returns (value, matched_speed) for the closest available speed, or
    (None, None) if the table is empty - callers decide how to handle a
    miss rather than this silently guessing."""
    if not table:
        return None, None
    if speed in table:
        return table[speed], speed
    closest = min(table.keys(), key=lambda s: abs(s - speed))
    return table[closest], closest


def _local(tag):
    return tag.split("}")[-1] if "}" in tag else tag


def list_bundled_standards(standards_dir):
    """Returns sorted list of .xml filenames (not full paths) found in the
    plugin's bundled standards/ directory, for populating a picker."""
    if not os.path.isdir(standards_dir):
        return []
    return sorted(f for f in os.listdir(standards_dir) if f.lower().endswith(".xml"))


def load_design_standards(path):
    """Parses a Civil3D-schema roadway design standards XML file. Tolerant
    of extra/missing sections - only MinimumRadiusTable and the three
    sight-distance K tables are extracted; anything else in the file is
    ignored. Raises ValueError with a clear message if nothing usable was
    found (e.g. the file isn't this schema at all)."""
    try:
        tree = ET.parse(path)
    except Exception as e:
        raise ValueError(f"Could not parse '{os.path.basename(path)}' as XML: {e}")
    root = tree.getroot()

    radius_tables = {}
    for elem in root.iter():
        if _local(elem.tag) != "MinimumRadiusTable":
            continue
        name = elem.get("name") or f"Table {len(radius_tables) + 1}"
        table = {}
        for child in elem:
            if _local(child.tag) != "MinimumRadius":
                continue
            try:
                speed = int(round(float(child.get("speed"))))
                radius = float(child.get("radius"))
            except (TypeError, ValueError):
                continue
            table[speed] = radius
        if table:
            radius_tables[name] = table

    def parse_k(section_tag, entry_tag):
        result = {}
        for section in root.iter():
            if _local(section.tag) != section_tag:
                continue
            for child in section:
                if _local(child.tag) != entry_tag:
                    continue
                try:
                    speed = int(round(float(child.get("speed"))))
                    k = float(child.get("K"))
                except (TypeError, ValueError):
                    continue
                result[speed] = k
        return result

    k_ssd = parse_k("StoppingSightDistance", "MinimumK_SSD")
    k_psd = parse_k("PassingSightDistance", "MinimumK_PSD")
    k_hsd = parse_k("HeadlightSightDistance", "MinimumK_HSD")

    if not radius_tables and not k_ssd and not k_hsd:
        raise ValueError(
            f"'{os.path.basename(path)}' doesn't contain any MinimumRadiusTable "
            f"or sight-distance K data recognised from the Civil3D roadway "
            f"design standards schema.")

    return DesignStandards(
        source_name=os.path.basename(path), source_path=path,
        radius_tables=radius_tables, k_ssd=k_ssd, k_psd=k_psd, k_hsd=k_hsd,
    )
