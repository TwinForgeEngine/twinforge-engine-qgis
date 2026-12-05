"""Makes a layer's QML draw on TwinForge Engine's QGIS Server exactly as on the user's computer.

- SVG and image files used by symbols, fills, label backgrounds and markers (QGIS's own or from the user's disk) are
  embedded in the style as base64, because the server never sees files on the user's computer.
- Raster min / max that QGIS recalculates for the current view (cumulative cut, mean +/- st. dev., "updated canvas")
  are frozen to the values the user sees now, so every map tile uses the same stretch.
- No-data values set in QGIS (Layer Properties > Transparency), which are not part of a normal style, are added.

Never raises: whatever cannot be fixed is left as it is and noted."""
from __future__ import annotations

import base64
import os
import re
import xml.etree.ElementTree as ET
from typing import Callable

IMG_EXT = (".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
MAX_FILE = 600 * 1024           # one embedded file
MAX_QML = 1900 * 1024           # the server takes up to 2 MB
PATH_KEYS = {"name", "svgFile", "imageFile", "shapeSVGFile", "svgFillPath", "file", "path", "svg_file", "image_file"}
_DOCTYPE = re.compile(r"^\s*(<\?xml[^>]*\?>\s*)?(<!DOCTYPE[^>\[]*>)?", re.S)
_MIME = {".svg": None, ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}


def _resolve(value: str) -> str | None:
    """A file path on this computer for an SVG / image reference, or None (already embedded, a URL, or not found)."""
    v = (value or "").strip()
    if not v or v.startswith(("base64:", "http://", "https://", "data:")) or not v.lower().endswith(IMG_EXT):
        return None
    if v.startswith("file://"):
        v = v[7:]
    if os.path.isabs(v) and os.path.isfile(v):
        return v
    try:   # a QGIS SVG name such as "gpsicons/star.svg", or a path relative to the project
        from qgis.core import QgsPathResolver, QgsProject, QgsSymbolLayerUtils
        p = QgsSymbolLayerUtils.svgSymbolNameToPath(v, QgsProject.instance().pathResolver() if QgsProject.instance() else QgsPathResolver())
        if p and os.path.isfile(p):
            return p
        p = QgsProject.instance().pathResolver().readPath(v)
        if p and os.path.isfile(p):
            return p
    except Exception:
        pass
    return None


def _embed(path: str) -> str | None:
    try:
        if os.path.getsize(path) > MAX_FILE:
            return None
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    return "base64:" + base64.b64encode(data).decode("ascii")


def embed_files(root: ET.Element, note: Callable[[str], None]) -> int:
    done: dict[str, str | None] = {}
    n = 0
    for el in root.iter():
        targets = []
        if el.tag == "Option" and el.get("name") in PATH_KEYS and el.get("value"):
            targets.append(("attr", "value"))
        elif el.tag == "prop" and (el.get("k") or el.get("name")) in PATH_KEYS and el.get("v"):
            targets.append(("attr", "v"))
        for k in list(el.attrib):
            if k in PATH_KEYS and el.tag not in ("Option", "prop") and el.get(k):
                targets.append(("attr", k))
        for _, k in targets:
            val = el.get(k)
            p = _resolve(val)
            if not p:
                continue
            if p not in done:
                done[p] = _embed(p)
                if done[p] is None:
                    note(f"{os.path.basename(p)} is larger than {MAX_FILE // 1024} KB and is not sent; TwinForge Engine shows a default marker for it.")
            if done[p]:
                el.set(k, done[p]); n += 1
    return n


def freeze_raster_minmax(root: ET.Element) -> int:
    """minMaxOrigin limits -> None (use the stored values), extent -> whole raster."""
    n = 0
    for mo in root.iter("minMaxOrigin"):
        lim = mo.find("limits"); ext = mo.find("extent")
        if lim is not None and (lim.text or "") not in ("None", ""):
            lim.text = "None"; n += 1
        if ext is not None and (ext.text or "") != "WholeRaster":
            ext.text = "WholeRaster"
    return n


def raster_nodata_element(lyr) -> ET.Element | None:
    """<noData> as QgsRasterLayer writes it, when the user set no-data values in QGIS or switched off the file's own."""
    try:
        dp = lyr.dataProvider()
        el = ET.Element("noData"); used = False
        for b in range(1, lyr.bandCount() + 1):
            rngs = list(dp.userNoDataValues(b) or [])
            use_src = bool(dp.useSourceNoDataValue(b))
            nl = ET.SubElement(el, "noDataList", {"bandNo": str(b), "useSrcNoData": "1" if use_src else "0"})
            for r in rngs:
                ET.SubElement(nl, "noDataRange", {"min": repr(float(r.min())), "max": repr(float(r.max()))})
            if rngs or (not use_src and dp.sourceHasNoDataValue(b)):
                used = True
        return el if used else None
    except Exception:
        return None


def fix_qml(qml: str, lyr=None, note: Callable[[str], None] = lambda m: None) -> str:
    """Returns the QML to upload. Falls back to the original text if anything goes wrong."""
    try:
        m = _DOCTYPE.match(qml)
        head = (m.group(0) if m else "").strip()
        body = qml[m.end():] if m else qml
        root = ET.fromstring(body)
        embedded = embed_files(root, note)
        is_raster = root.find("pipe") is not None
        froze = freeze_raster_minmax(root) if is_raster else 0
        if is_raster and lyr is not None:
            nd = raster_nodata_element(lyr)
            if nd is not None:
                old = root.find("noData")
                if old is not None:
                    root.remove(old)
                root.append(nd)
        out = (head + "\n" if head else "") + ET.tostring(root, encoding="unicode")
        if len(out.encode("utf-8")) > MAX_QML:
            note("The style with its embedded SVG / image files is larger than 2 MB; the files are not embedded.")
            return qml
        if froze:
            note("Raster min / max are fixed to the values shown in QGIS now, so every map tile uses the same stretch.")
        if embedded:
            note(f"{embedded} SVG / image reference(s) embedded in the style.")
        return out
    except Exception as e:  # pragma: no cover - defensive
        note(f"Style file could not be prepared ({type(e).__name__}); sent as it is.")
        return qml
