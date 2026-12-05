"""Test layers for every common QGIS style, used by test_colors.py (style JSON / QML checks) and the live colour QA.

make_cases(folder) writes the data (GeoPackage + GeoTIFFs around Bangkok) and returns [(case_id, layer, note)],
each layer already styled. Runs on QGIS 3.34+ (Qt5) and QGIS 4.x (Qt6)."""
from __future__ import annotations

import math
import os
import random

from osgeo import gdal, ogr, osr
from qgis.core import (QgsCategorizedSymbolRenderer, QgsColorRampShader, QgsContrastEnhancement, QgsExpression, QgsFillSymbol,
                       QgsGradientColorRamp, QgsGraduatedSymbolRenderer, QgsHeatmapRenderer, QgsHillshadeRenderer,
                       QgsInvertedPolygonRenderer, QgsLineSymbol, QgsMarkerSymbol, QgsMultiBandColorRenderer, QgsPalettedRasterRenderer,
                       QgsPalLayerSettings, QgsPointClusterRenderer, QgsPointDisplacementRenderer, QgsProperty, QgsRasterLayer,
                       QgsRasterShader, QgsRendererCategory, QgsRendererRange, QgsRuleBasedRenderer, QgsSingleBandGrayRenderer,
                       QgsSingleBandPseudoColorRenderer, QgsSingleSymbolRenderer, QgsStyle, QgsSvgMarkerSymbolLayer, QgsSymbolLayer,
                       QgsTextFormat, QgsVectorLayer, QgsVectorLayerSimpleLabeling, QgsRasterMinMaxOrigin, QgsBrightnessContrastFilter,
                       QgsHueSaturationFilter, QgsProject, QgsSymbolLayerUtils)
from qgis.PyQt.QtGui import QColor, QPainter

gdal.UseExceptions(); ogr.UseExceptions()
X0, Y0 = 100.45, 13.65          # Bangkok, 0.2 x 0.2 degrees
SPAN = 0.2
CLS = ["A", "B", "C", "D", "E", "F"]


def _wgs():
    s = osr.SpatialReference(); s.ImportFromEPSG(4326); s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER); return s


def write_vectors(folder: str) -> str:
    path = os.path.join(folder, "qa.gpkg")
    if os.path.exists(path):
        os.remove(path)
    rnd = random.Random(7)
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    # polygons: 8 x 8 grid
    L = ds.CreateLayer("polys", _wgs(), ogr.wkbPolygon)
    for n, t in (("cls", ogr.OFTString), ("val", ogr.OFTReal), ("ival", ogr.OFTInteger), ("Name TH", ogr.OFTString)):
        L.CreateField(ogr.FieldDefn(n, t))
    d = SPAN / 8
    for i in range(8):
        for j in range(8):
            f = ogr.Feature(L.GetLayerDefn())
            x, y = X0 + i * d, Y0 + j * d
            f.SetField("cls", CLS[(i + 2 * j) % 6]); f.SetField("val", round((i * 8 + j) * 100 / 63, 3)); f.SetField("ival", (i + j) % 5)
            f.SetField("Name TH", f"แปลง {i}-{j}")
            g = ogr.CreateGeometryFromWkt(f"POLYGON(({x + d * .05} {y + d * .05},{x + d * .95} {y + d * .05},{x + d * .95} {y + d * .95},"
                                          f"{x + d * .05} {y + d * .95},{x + d * .05} {y + d * .05}))")
            f.SetGeometry(g); L.CreateFeature(f)
    # lines
    L = ds.CreateLayer("lines", _wgs(), ogr.wkbLineString)
    for n, t in (("kind", ogr.OFTString), ("lanes", ogr.OFTInteger), ("speed", ogr.OFTReal)):
        L.CreateField(ogr.FieldDefn(n, t))
    for k in range(24):
        f = ogr.Feature(L.GetLayerDefn())
        f.SetField("kind", ["primary", "secondary", "residential", "service"][k % 4]); f.SetField("lanes", 1 + k % 4); f.SetField("speed", 20.0 + 5 * k)
        y = Y0 + 0.01 + k * SPAN / 25
        f.SetGeometry(ogr.CreateGeometryFromWkt(f"LINESTRING({X0 + 0.01} {y},{X0 + SPAN / 2} {y + 0.012},{X0 + SPAN - 0.01} {y})"))
        L.CreateFeature(f)
    # points (clustered around 5 centres)
    L = ds.CreateLayer("points", _wgs(), ogr.wkbPoint)
    for n, t in (("cls", ogr.OFTString), ("val", ogr.OFTReal), ("weight", ogr.OFTReal)):
        L.CreateField(ogr.FieldDefn(n, t))
    centres = [(X0 + SPAN * a, Y0 + SPAN * b) for a, b in ((.25, .25), (.7, .3), (.5, .55), (.2, .8), (.8, .8))]
    for k in range(400):
        cx, cy = centres[k % 5]
        f = ogr.Feature(L.GetLayerDefn())
        f.SetField("cls", CLS[k % 6]); f.SetField("val", rnd.uniform(0, 100)); f.SetField("weight", rnd.uniform(0.2, 3))
        f.SetGeometry(ogr.CreateGeometryFromWkt(f"POINT({cx + rnd.gauss(0, 0.012)} {cy + rnd.gauss(0, 0.012)})"))
        L.CreateFeature(f)
    ds = None
    return path


def write_rasters(folder: str) -> dict:
    """dem (Float32, nodata -9999 in one corner), classes (Byte 1..6), rgb (3 x Byte, values 30..180), gray (UInt16)."""
    n = 400
    px = SPAN / n
    gt = (X0, px, 0, Y0 + SPAN, 0, -px)
    out = {}
    drv = gdal.GetDriverByName("GTiff")

    def mk(name, bands, dtype, fn, nodata=None):
        p = os.path.join(folder, name)
        ds = drv.Create(p, n, n, bands, dtype, ["COMPRESS=DEFLATE", "TILED=YES"])
        ds.SetGeoTransform(gt); ds.SetProjection(_wgs().ExportToWkt())
        import array
        for b in range(1, bands + 1):
            vals = [fn(b, i, j) for j in range(n) for i in range(n)]
            typ = {gdal.GDT_Float32: "f", gdal.GDT_Byte: "B", gdal.GDT_UInt16: "H"}[dtype]
            ds.GetRasterBand(b).WriteRaster(0, 0, n, n, array.array(typ, vals).tobytes())
            if nodata is not None:
                ds.GetRasterBand(b).SetNoDataValue(nodata)
        ds = None
        out[name.split(".")[0]] = p

    def dem(b, i, j):
        if i < 60 and j < 60:
            return -9999.0
        x, y = i / n, j / n
        return 250 * math.exp(-((x - .35) ** 2 + (y - .4) ** 2) / .03) + 180 * math.exp(-((x - .75) ** 2 + (y - .7) ** 2) / .02) + 20 * x + 5
    mk("dem.tif", 1, gdal.GDT_Float32, dem, -9999.0)
    mk("classes.tif", 1, gdal.GDT_Byte, lambda b, i, j: 1 + ((i // 40) + (j // 50)) % 6, 0)
    mk("rgb.tif", 3, gdal.GDT_Byte, lambda b, i, j: int(30 + 150 * ((i if b == 1 else j if b == 2 else (i + j) / 2) / n)))
    mk("gray.tif", 1, gdal.GDT_UInt16, lambda b, i, j: int(1000 + 3000 * (i / n) * (j / n)))
    return out


def _ramp(name: str, inverted: bool = False):
    r = QgsStyle.defaultStyle().colorRamp(name)
    if r is None:
        r = QgsGradientColorRamp(QColor("#440154"), QColor("#FDE725"))
    if inverted:
        r.invert()
    return r


def _vec(path, name, title):
    lyr = QgsVectorLayer(f"{path}|layername={name}", title, "ogr")
    assert lyr.isValid(), (path, name)
    return lyr


def _shader(lo, hi, items, mode):
    sh = QgsColorRampShader(lo, hi)
    sh.setColorRampType(mode)
    sh.setColorRampItemList([QgsColorRampShader.ColorRampItem(v, QColor(c), lbl) for v, c, lbl in items])
    rs = QgsRasterShader(); rs.setRasterShaderFunction(sh)
    return rs


def make_cases(folder: str, only: set[str] | None = None) -> list[tuple[str, object, str]]:
    os.makedirs(folder, exist_ok=True)
    g = write_vectors(folder)
    R = write_rasters(folder)
    cases: list[tuple[str, object, str]] = []

    def add(cid, lyr, note):
        if only is None or cid in only:
            lyr.setName(cid)
            cases.append((cid, lyr, note))

    # ---------------- vector
    L = _vec(g, "polys", "v01")
    s = QgsFillSymbol.createSimple({"color": "228,87,46,150", "outline_color": "27,153,139", "outline_width": "0.8"}); s.setOpacity(0.8)
    L.setRenderer(QgsSingleSymbolRenderer(s)); add("v01_single_fill", L, "single fill, fill alpha 150, symbol opacity 0.8, stroke 0.8 mm")

    L = _vec(g, "polys", "v02")
    cols = ["#1F77B4", "#FF7F0E", "#2CA02C", "#D62728", "#9467BD", "#8C564B"]
    cats = [QgsRendererCategory(c, QgsFillSymbol.createSimple({"color": cols[k], "outline_color": "#202020", "outline_width": "0.3"}), c)
            for k, c in enumerate(CLS)]
    L.setRenderer(QgsCategorizedSymbolRenderer("cls", cats)); add("v02_categorized", L, "categorized on text field")

    L = _vec(g, "polys", "v03")
    r = QgsGraduatedSymbolRenderer("val"); r.setSourceSymbol(QgsFillSymbol.createSimple({"outline_color": "#333333"}))
    r.setSourceColorRamp(_ramp("Viridis")); r.updateClasses(L, QgsGraduatedSymbolRenderer.Mode.EqualInterval if hasattr(QgsGraduatedSymbolRenderer, "Mode") else 0, 7)
    r.updateColorRamp(_ramp("Viridis"))
    L.setRenderer(r); add("v03_graduated_ramp", L, "graduated 7 classes, Viridis")

    L = _vec(g, "polys", "v04")
    r = QgsGraduatedSymbolRenderer("val"); r.setSourceSymbol(QgsFillSymbol.createSimple({"outline_style": "no"}))
    r.updateClasses(L, QgsGraduatedSymbolRenderer.Mode.Quantile if hasattr(QgsGraduatedSymbolRenderer, "Mode") else 1, 5)
    r.updateColorRamp(_ramp("RdYlGn", inverted=True))
    L.setRenderer(r); add("v04_graduated_inverted", L, "graduated quantile 5, RdYlGn inverted, no outline")

    L = _vec(g, "polys", "v05")
    root = QgsRuleBasedRenderer.Rule(None)
    for flt, col, lbl in (("\"val\" > 66 AND \"cls\" IN ('A','B','C')", "#B2182B", "high ABC"),
                          ("\"val\" > 66", "#EF8A62", "high other"),
                          ("\"val\" BETWEEN 33 AND 66", "#FDDBC7", "middle"),
                          ("ELSE", "#67A9CF", "low")):
        ru = QgsRuleBasedRenderer.Rule(QgsFillSymbol.createSimple({"color": col, "outline_color": "#444444"}), 0, 0,
                                       "" if flt == "ELSE" else flt, lbl)
        if flt == "ELSE":
            ru.setIsElse(True)
        root.appendChild(ru)
    L.setRenderer(QgsRuleBasedRenderer(root)); add("v05_rule_expressions", L, "rule-based with AND / IN / BETWEEN and ELSE")

    L = _vec(g, "polys", "v06")
    s = QgsFillSymbol.createSimple({"color": "#cccccc", "outline_color": "#000000"})
    s.symbolLayer(0).setDataDefinedProperty(QgsSymbolLayer.Property.FillColor if hasattr(QgsSymbolLayer.Property, "FillColor") else QgsSymbolLayer.PropertyFillColor,
                                            QgsProperty.fromExpression("ramp_color('Spectral', scale_linear(\"val\", 0, 100, 0, 1))"))
    L.setRenderer(QgsSingleSymbolRenderer(s)); add("v06_data_defined_color", L, "fill colour from an expression (ramp_color)")

    L = _vec(g, "points", "v07")
    h = QgsHeatmapRenderer(); h.setRadius(12); h.setColorRamp(_ramp("Magma")); h.setWeightExpression("weight")
    L.setRenderer(h); add("v07_heatmap", L, "heatmap radius 12 mm, Magma, weight field")

    L = _vec(g, "points", "v08")
    cl = QgsPointClusterRenderer(); cl.setTolerance(8)
    cl.setClusterSymbol(QgsMarkerSymbol.createSimple({"color": "#E15759", "size": "6", "outline_color": "#ffffff"}))
    cl.setEmbeddedRenderer(QgsSingleSymbolRenderer(QgsMarkerSymbol.createSimple({"color": "#4E79A7", "size": "2.5"})))
    L.setRenderer(cl); add("v08_point_cluster", L, "point cluster, 8 mm")

    L = _vec(g, "points", "v09")
    dp = QgsPointDisplacementRenderer(); dp.setTolerance(3)
    dp.setEmbeddedRenderer(QgsCategorizedSymbolRenderer("cls", [QgsRendererCategory(c, QgsMarkerSymbol.createSimple({"color": cols[k], "size": "2.2"}), c)
                                                                for k, c in enumerate(CLS)]))
    L.setRenderer(dp); add("v09_point_displacement", L, "point displacement around categorized points")

    L = _vec(g, "points", "v10")
    cats = []
    for k, c in enumerate(CLS):
        sym = QgsMarkerSymbol()
        nm = "symbol/blue-marker.svg" if k % 2 else "gpsicons/camera.svg"   # full path, as the QGIS SVG picker stores it
        svg = QgsSvgMarkerSymbolLayer(QgsSymbolLayerUtils.svgSymbolNameToPath(nm, QgsProject.instance().pathResolver()) or nm, 5 + k, 0)
        svg.setFillColor(QColor(cols[k])); svg.setStrokeColor(QColor("#111111"))
        sym.changeSymbolLayer(0, svg)
        cats.append(QgsRendererCategory(c, sym, c))
    L.setRenderer(QgsCategorizedSymbolRenderer("cls", cats)); add("v10_svg_markers", L, "categorized SVG markers (QGIS built-in SVGs), size 5..10 mm")

    L = _vec(g, "lines", "v11")
    cats = [QgsRendererCategory(k, QgsLineSymbol.createSimple({"line_color": c, "line_width": str(w)}), k)
            for k, c, w in (("primary", "#D7191C", 1.6), ("secondary", "#FDAE61", 1.0), ("residential", "#2B83BA", 0.6), ("service", "#7B7B7B", 0.3))]
    L.setRenderer(QgsCategorizedSymbolRenderer("kind", cats)); add("v11_lines_categorized_width", L, "line colour + width per class")

    L = _vec(g, "polys", "v12")
    L.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "#3366CC", "outline_color": "#001133", "outline_width": "0.5"})))
    L.setOpacity(0.5)
    try:
        L.setBlendMode(QPainter.CompositionMode.CompositionMode_Multiply)
    except AttributeError:
        L.setBlendMode(QPainter.CompositionMode_Multiply)
    add("v12_layer_opacity_blend", L, "layer opacity 50 %, blend multiply")

    L = _vec(g, "polys", "v13")
    L.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "#F1E8B8", "outline_color": "#8C6D1F"})))
    pal = QgsPalLayerSettings(); pal.fieldName = "Name TH"; pal.enabled = True
    tf = QgsTextFormat(); tf.setSize(9); tf.setColor(QColor("#5A1E00")); pal.setFormat(tf)
    L.setLabeling(QgsVectorLayerSimpleLabeling(pal)); L.setLabelsEnabled(True)
    add("v13_labels_thai", L, "labels from a Thai text field")

    L = _vec(g, "polys", "v14")
    inv = QgsInvertedPolygonRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "0,0,0,120", "outline_style": "no"})))
    L.setRenderer(inv); add("v14_inverted_polygon", L, "inverted polygons (mask)")

    L = _vec(g, "points", "v15")
    svgp = os.path.join(folder, "my_marker.svg")
    with open(svgp, "w") as fh:
        fh.write('<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 20 20">'
                 '<path d="M10 1 L19 19 L1 19 Z" fill="#7A0177" stroke="#000000" stroke-width="1"/></svg>')
    sym = QgsMarkerSymbol(); sym.changeSymbolLayer(0, QgsSvgMarkerSymbolLayer(svgp, 6, 0))
    L.setRenderer(QgsSingleSymbolRenderer(sym)); add("v15_custom_svg_file", L, "SVG marker from a file on the user's disk")

    L = _vec(g, "points", "v16")
    r = QgsGraduatedSymbolRenderer("val"); r.setSourceSymbol(QgsMarkerSymbol.createSimple({"outline_color": "#ffffff", "size": "3"}))
    r.updateClasses(L, QgsGraduatedSymbolRenderer.Mode.EqualInterval if hasattr(QgsGraduatedSymbolRenderer, "Mode") else 0, 5)
    r.updateColorRamp(_ramp("Blues")); r.setSymbolSizes(1.5, 5)
    try:
        r.setGraduatedMethod(QgsGraduatedSymbolRenderer.GraduatedMethod.Size if hasattr(QgsGraduatedSymbolRenderer, "GraduatedMethod") else 1)
    except Exception:
        pass
    r.updateColorRamp(_ramp("Blues"))
    L.setRenderer(r); add("v16_graduated_points", L, "graduated point colour + size")

    # ---------------- raster
    def rl(key, cid):
        lyr = QgsRasterLayer(R[key], cid, "gdal"); assert lyr.isValid(), R[key]; return lyr

    CR = QgsColorRampShader.Type if hasattr(QgsColorRampShader, "Type") else QgsColorRampShader
    items = [(5, "#08306B", "5"), (40, "#2171B5", "40"), (80, "#1A9850", "80"), (140, "#91CF60", "140"), (200, "#D9C38A", "200"), (270, "#A6611A", "270")]
    L = rl("dem", "r01")
    r = QgsSingleBandPseudoColorRenderer(L.dataProvider(), 1, _shader(5, 270, items, CR.Interpolated)); r.setClassificationMin(5); r.setClassificationMax(270)
    L.setRenderer(r); add("r01_pseudocolor_interpolated", L, "DEM pseudocolor interpolated, nodata corner")

    L = rl("dem", "r02")
    r = QgsSingleBandPseudoColorRenderer(L.dataProvider(), 1, _shader(5, 270, items, CR.Discrete)); r.setClassificationMin(5); r.setClassificationMax(270)
    L.setRenderer(r); add("r02_pseudocolor_discrete", L, "DEM pseudocolor discrete")

    L = rl("classes", "r03")
    ex = [(k, c, f"class {k}") for k, c in zip(range(1, 7), ["#E41A1C", "#377EB8", "#4DAF4A", "#984EA3", "#FF7F00", "#FFFF33"])]
    r = QgsSingleBandPseudoColorRenderer(L.dataProvider(), 1, _shader(1, 6, ex, CR.Exact)); r.setClassificationMin(1); r.setClassificationMax(6)
    L.setRenderer(r); add("r03_pseudocolor_exact", L, "classes pseudocolor exact")

    L = rl("dem", "r04")
    sh = QgsColorRampShader(5, 270); sh.setSourceColorRamp(_ramp("Spectral", inverted=True)); sh.setColorRampType(CR.Interpolated)
    sh.classifyColorRamp(9, -1, L.extent(), L.dataProvider())
    rs = QgsRasterShader(); rs.setRasterShaderFunction(sh)
    r = QgsSingleBandPseudoColorRenderer(L.dataProvider(), 1, rs); r.setClassificationMin(5); r.setClassificationMax(270)
    L.setRenderer(r); add("r04_pseudocolor_ramp_inverted", L, "Spectral inverted ramp, 9 classes")

    L = rl("gray", "r05")
    r = QgsSingleBandGrayRenderer(L.dataProvider(), 1)
    ce = QgsContrastEnhancement(L.dataProvider().dataType(1)); ce.setMinimumValue(1500); ce.setMaximumValue(3500)
    ce.setContrastEnhancementAlgorithm(QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum)
    r.setContrastEnhancement(ce); L.setRenderer(r); add("r05_gray_stretch", L, "single band gray, stretch 1500..3500")

    L = rl("rgb", "r06")
    r = QgsMultiBandColorRenderer(L.dataProvider(), 1, 2, 3)
    for b, setter in ((1, r.setRedContrastEnhancement), (2, r.setGreenContrastEnhancement), (3, r.setBlueContrastEnhancement)):
        ce = QgsContrastEnhancement(L.dataProvider().dataType(b)); ce.setMinimumValue(40); ce.setMaximumValue(170)
        ce.setContrastEnhancementAlgorithm(QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum); setter(ce)
    L.setRenderer(r); add("r06_multiband_rgb_stretch", L, "RGB with stretch 40..170 per band")

    L = rl("classes", "r07")
    pc = [QgsPalettedRasterRenderer.Class(k, QColor(c), f"class {k}") for k, c in zip(range(1, 7), ["#66C2A5", "#FC8D62", "#8DA0CB", "#E78AC3", "#A6D854", "#FFD92F"])]
    L.setRenderer(QgsPalettedRasterRenderer(L.dataProvider(), 1, pc)); add("r07_paletted", L, "paletted / unique values")

    L = rl("dem", "r08")
    hs = QgsHillshadeRenderer(L.dataProvider(), 1, 315, 45); hs.setZFactor(0.00002); hs.setMultiDirectional(False)
    L.setRenderer(hs); add("r08_hillshade", L, "hillshade 315/45")

    L = rl("dem", "r09")
    r = QgsSingleBandPseudoColorRenderer(L.dataProvider(), 1, _shader(5, 270, items, CR.Interpolated)); r.setClassificationMin(5); r.setClassificationMax(270)
    L.setRenderer(r)
    from qgis.core import QgsRasterRange
    L.dataProvider().setUserNoDataValue(1, [QgsRasterRange(0, 40)])
    add("r09_user_nodata", L, "user no-data range 0..40 set in QGIS (not in the file)")

    L = rl("dem", "r10")
    r = QgsSingleBandPseudoColorRenderer(L.dataProvider(), 1, _shader(5, 270, items, CR.Interpolated))
    mo = r.minMaxOrigin(); mo.setLimits(QgsRasterMinMaxOrigin.Limits.CumulativeCut); mo.setCumulativeCutLower(0.02); mo.setCumulativeCutUpper(0.98)
    mo.setExtent(QgsRasterMinMaxOrigin.Extent.UpdatedCanvas); r.setMinMaxOrigin(mo)
    L.setRenderer(r)
    st = L.dataProvider().cumulativeCut(1, 0.02, 0.98)
    r.setClassificationMin(st[0]); r.setClassificationMax(st[1]); r.shader().rasterShaderFunction().setMinimumValue(st[0])
    add("r10_cumulative_cut_canvas", L, "min/max from cumulative cut on the current canvas (updates per view)")

    L = rl("rgb", "r11")
    L.setRenderer(QgsMultiBandColorRenderer(L.dataProvider(), 1, 2, 3))
    L.renderer().setOpacity(0.6)
    bc = L.brightnessFilter(); bc.setBrightness(30); bc.setContrast(20)
    hsf = L.hueSaturationFilter(); hsf.setSaturation(-50)
    add("r11_opacity_brightness_saturation", L, "raster opacity 60 %, brightness +30, contrast +20, saturation -50")
    return cases
