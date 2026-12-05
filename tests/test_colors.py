"""0.3.0 colour fidelity: for every QA case (tests/qa_cases.py) the style sent to TwinForge Engine matches what QGIS draws.
Runs headless on QGIS 3.40 LTR and 4.x."""
import re
import xml.etree.ElementTree as ET

import pytest

from qgis.core import QgsFeatureRequest, QgsRenderContext
from qa_cases import make_cases
from twinforge_engine_qgis.core import publisher, tfstyle
from twinforge_engine_qgis.core.bake import feature_colors
from twinforge_engine_qgis.core.style_export import BAKED_FIELD, baked_style, export_style


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    return {cid: lyr for cid, lyr, _ in make_cases(str(tmp_path_factory.mktemp("qa")))}


def _style(lyr):
    return export_style(lyr.renderer(), layer_opacity=lyr.opacity())


def _qml(lyr):
    j = publisher.prepare(lyr)
    assert j.error is None, j.error
    return j, ET.fromstring(re.sub(r"^\s*(<\?xml[^>]*\?>\s*)?<!DOCTYPE[^>]*>", "", j.qml[0]))


def test_every_case_prepares_without_error(cases):
    assert len(cases) == 27
    for cid, lyr in cases.items():
        j = publisher.prepare(lyr)
        assert j.error is None, (cid, j.error)
        assert j.qml and j.qml[0].strip(), cid


def test_categorized_colours_are_exact(cases):
    lyr = cases["v02_categorized"]; st = _style(lyr)
    assert st["renderer"] == "categorized" and not st["_inexact"]
    want = {str(c.value()): c.symbol().color().name().upper() for c in lyr.renderer().categories()}
    assert {str(c["value"]): c["color"] for c in st["classes"]} == want
    tfstyle.normalize({k: v for k, v in st.items() if k not in ("_inexact", "reduced")})


@pytest.mark.parametrize("cid", ["v03_graduated_ramp", "v04_graduated_inverted", "v16_graduated_points"])
def test_graduated_ramp_colours_and_breaks_are_exact(cases, cid):
    lyr = cases[cid]; st = _style(lyr)
    assert st["renderer"] == "graduated"
    rs = lyr.renderer().ranges()
    assert [r["color"] for r in st["ranges"]] == [r.symbol().color().name().upper() for r in rs]
    assert [round(r["max"], 6) for r in st["ranges"]] == [round(r.upperValue(), 6) for r in rs]
    if cid == "v04_graduated_inverted":   # RdYlGn inverted: first class green-ish, last red-ish
        first, last = st["ranges"][0]["color"], st["ranges"][-1]["color"]
        assert int(first[3:5], 16) > int(first[1:3], 16) and int(last[1:3], 16) > int(last[3:5], 16)


@pytest.mark.parametrize("cid", ["v05_rule_expressions", "v06_data_defined_color"])
def test_expression_colours_are_baked_per_feature(cases, cid):
    lyr = cases[cid]; st = _style(lyr)
    assert st["_inexact"], "rule / data-defined colours must be baked"
    cols = feature_colors(lyr, lyr.renderer())
    assert cols and len(cols) == lyr.featureCount()
    # every baked colour is exactly what QGIS paints for that feature
    r = lyr.renderer().clone(); ctx = QgsRenderContext(); ctx.expressionContext().appendScopes([])
    from qgis.core import QgsExpressionContextUtils
    ctx.expressionContext().appendScope(QgsExpressionContextUtils.layerScope(lyr))
    r.startRender(ctx, lyr.fields())
    try:
        for (fill, _o, _l), f in zip(cols, lyr.getFeatures(QgsFeatureRequest())):
            ctx.expressionContext().setFeature(f)
            syms = r.symbolsForFeature(f, ctx)
            if not syms:
                continue
            sl = syms[0].symbolLayer(0)
            exp = sl.color().name().upper()
            prop = sl.dataDefinedProperties().property(sl.PropertyFillColor if hasattr(sl, "PropertyFillColor") else sl.Property.FillColor)
            if prop and prop.isActive():
                c, ok = prop.valueAsColor(ctx.expressionContext(), sl.color())
                exp = c.name().upper()
            assert fill == exp, (cid, f.id(), fill, exp)
    finally:
        r.stopRender(ctx)
    b = baked_style({k: v for k, v in st.items() if k != "reduced"}, cols)
    assert b["renderer"] == "categorized" and b["field"] == BAKED_FIELD and len(b["classes"]) <= 64
    tfstyle.normalize({k: v for k, v in b.items() if k not in ("_inexact", "reduced")})


def test_layer_and_symbol_opacity_are_combined(cases):
    lyr = cases["v12_layer_opacity_blend"]; st = _style(lyr)
    sym = lyr.renderer().symbol() if hasattr(lyr.renderer(), "symbol") else None
    expect = (sym.opacity() if sym else 1.0) * (sym.color().alphaF() if sym else 1.0) * lyr.opacity()
    assert abs(st["opacity"] - max(0.05, round(expect, 2))) <= 0.02, (st["opacity"], expect)


@pytest.mark.parametrize("cid", ["v10_svg_markers", "v15_custom_svg_file"])
def test_svg_files_are_embedded(cases, cid):
    j, root = _qml(cases[cid])
    names = [o.get("value") for o in root.iter("Option") if o.get("name") == "name" and o.get("value")]
    assert names and all(n.startswith("base64:") for n in names), [n[:30] for n in names]
    assert "/workspace/" not in j.qml[0] and "share/qgis/svg" not in j.qml[0]


def test_user_nodata_is_sent(cases):
    _, root = _qml(cases["r09_user_nodata"])
    nd = root.find("noData")
    assert nd is not None and nd.find("noDataList/noDataRange") is not None


def test_canvas_dependent_stretch_is_frozen(cases):
    _, root = _qml(cases["r10_cumulative_cut_canvas"])
    lim = [m.findtext("limits") for m in root.iter("minMaxOrigin")]
    assert lim and all(x == "None" for x in lim), lim
    assert all(m.findtext("extent") == "WholeRaster" for m in root.iter("minMaxOrigin"))


@pytest.mark.parametrize("cid,kind", [("r01_pseudocolor_interpolated", "graduated"), ("r02_pseudocolor_discrete", "graduated"),
                                      ("r03_pseudocolor_exact", "categorized"), ("r07_paletted", "categorized")])
def test_raster_legends_match_qgis_colours(cases, cid, kind):
    lyr = cases[cid]; leg = publisher.raster_legend(lyr)
    assert leg and leg["renderer"] == kind
    tfstyle.normalize(leg)
    r = lyr.renderer()
    want = [c.color.name().upper() for c in r.classes()] if kind == "categorized" and hasattr(r, "classes") else \
        [i.color.name().upper() for i in r.shader().rasterShaderFunction().colorRampItemList()]
    got = [c["color"] for c in leg.get("classes") or leg.get("ranges")]
    assert got == want[:64]


def test_class_rasters_keep_nearest_overviews(cases):
    from twinforge_engine_qgis.core.prepare import overview_resampling
    assert overview_resampling(cases["r07_paletted"]) == "NEAREST"
    assert overview_resampling(cases["r03_pseudocolor_exact"]) == "NEAREST"
