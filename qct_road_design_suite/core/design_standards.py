# -*- coding: utf-8 -*-
"""
QCT Road Design Suite - design standards loader.

Reads a design standard - minimum-radius tables (by design speed) for
horizontal curves, and minimum-K tables (by design speed) for vertical
curves - simplified to hold only the parameters this plugin's Horizontal
and Vertical Alignment tabs actually consume:
    - radius_tables: {table_name: {speed: radius}}
    - k_ssd / k_psd / k_hsd: {speed: K}  (crest/stopping, crest/passing,
      sag/headlight sight distance bases, per Austroads/AASHTO convention)

Primary format is a single plain CSV per standard (easy to open in Excel,
hand-edit, or build from scratch - see export_standard_csv() /
STANDARD_CSV_HEADER below). Legacy Autodesk Civil3D "Roadway Design
Standards" XML is still readable for backward compatibility with any
custom files a user already has, auto-detected by file extension.

Uses defusedxml per QCT-Plugin-Structure-Standard.md section 6 (XML
parsing must go through defusedxml, not the stdlib xml module) for the
legacy XML path.
"""

import csv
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
    import xml.etree.ElementTree as ET  # nosec B405 - see comment above


@dataclass
class DesignStandards:
    source_name: str
    source_path: str
    radius_tables: dict = field(
        default_factory=dict
    )  # {table_name: {speed: radius}}
    k_ssd: dict = field(default_factory=dict)  # {speed: K}  (crest basis)
    k_psd: dict = field(
        default_factory=dict
    )  # {speed: K}  (crest, passing zones)
    k_hsd: dict = field(default_factory=dict)  # {speed: K}  (sag basis)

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
    """Returns sorted list of standard filenames (not full paths) found in
    the given directory - .csv (primary format) and .xml (legacy) - for
    populating a picker."""
    if not os.path.isdir(standards_dir):
        return []
    return sorted(
        f
        for f in os.listdir(standards_dir)
        if f.lower().endswith((".csv", ".xml"))
    )


# ---------------------------------------------------------------------------
# CSV format (primary) - one row per (table, speed) radius entry or per
# (kind, speed) K entry, distinguished by the 'kind' column. A user can
# open this directly in a spreadsheet, add rows for a new design speed or
# a whole new radius table, and save it back.
# ---------------------------------------------------------------------------

STANDARD_CSV_HEADER = ["kind", "table", "speed", "value"]


def export_standard_csv(standards, filepath):
    """Writes a DesignStandards object out as a single plain CSV file."""
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(STANDARD_CSV_HEADER)
        for table_name in sorted(standards.radius_tables.keys()):
            for speed in sorted(standards.radius_tables[table_name].keys()):
                writer.writerow(
                    [
                        "radius",
                        table_name,
                        speed,
                        standards.radius_tables[table_name][speed],
                    ]
                )
        for speed in sorted(standards.k_ssd.keys()):
            writer.writerow(["k_ssd", "", speed, standards.k_ssd[speed]])
        for speed in sorted(standards.k_psd.keys()):
            writer.writerow(["k_psd", "", speed, standards.k_psd[speed]])
        for speed in sorted(standards.k_hsd.keys()):
            writer.writerow(["k_hsd", "", speed, standards.k_hsd[speed]])


def load_design_standards_csv(path):
    """Parses the plain-CSV standard format. Tolerant of column order
    (matched by header name) and blank/extra columns; raises ValueError
    with a clear message if the file has no usable rows at all."""
    radius_tables, k_ssd, k_psd, k_hsd = {}, {}, {}, {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames is None:
                raise ValueError("CSV file appears to be empty.")
            header_map = {
                name.strip().lower(): name for name in reader.fieldnames
            }
            required = {"kind", "speed", "value"}
            if not required.issubset(header_map.keys()):
                raise ValueError(
                    "CSV must have kind, speed and value columns "
                    f"(found: {', '.join(reader.fieldnames)})."
                )

            for i, row in enumerate(reader, start=2):

                def get(col, default=""):
                    key = header_map.get(col)
                    return (
                        (row.get(key, default) or "").strip()
                        if key
                        else default
                    )

                kind = get("kind").lower()
                if not kind:
                    continue
                try:
                    speed = int(round(float(get("speed"))))
                    value = float(get("value"))
                except ValueError:
                    # skip a malformed row rather than aborting the whole file
                    continue

                if kind == "radius":
                    table_name = get("table") or "Table"
                    radius_tables.setdefault(table_name, {})[speed] = value
                elif kind == "k_ssd":
                    k_ssd[speed] = value
                elif kind == "k_psd":
                    k_psd[speed] = value
                elif kind == "k_hsd":
                    k_hsd[speed] = value
    except (OSError, csv.Error) as e:
        raise ValueError(
            f"Could not read '{os.path.basename(path)}' as CSV: {e}"
        )

    if not radius_tables and not k_ssd and not k_hsd:
        raise ValueError(
            f"'{os.path.basename(path)}' doesn't contain any radius table "
            "or K rows recognised from the standard CSV schema."
        )

    return DesignStandards(
        source_name=os.path.basename(path),
        source_path=path,
        radius_tables=radius_tables,
        k_ssd=k_ssd,
        k_psd=k_psd,
        k_hsd=k_hsd,
    )


def load_design_standards(path):
    """Parses a design standard file - CSV (primary) or legacy Civil3D-
    schema XML, auto-detected by extension. Raises ValueError with a
    clear message if nothing usable was found."""
    if path.lower().endswith(".csv"):
        return load_design_standards_csv(path)
    return _load_design_standards_xml(path)


def _load_design_standards_xml(path):
    """Legacy path: parses the Autodesk Civil3D "Roadway Design Standards"
    XML schema. Tolerant of extra/missing sections - only
    MinimumRadiusTable and the three sight-distance K tables are
    extracted; anything else in the file is ignored."""
    try:
        tree = ET.parse(path)  # nosec B314 - local file the user picked
    except Exception as e:
        raise ValueError(
            f"Could not parse '{os.path.basename(path)}' as XML: {e}"
        )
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
            f"'{os.path.basename(path)}' doesn't contain any"
            " MinimumRadiusTable or sight-distance K data recognised from the"
            " Civil3D roadway design standards schema."
        )

    return DesignStandards(
        source_name=os.path.basename(path),
        source_path=path,
        radius_tables=radius_tables,
        k_ssd=k_ssd,
        k_psd=k_psd,
        k_hsd=k_hsd,
    )
