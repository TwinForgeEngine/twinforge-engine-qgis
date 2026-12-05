"""Per-feature colours computed by QGIS itself, for styles TwinForge Style JSON cannot express as classes
(rule-based expressions, colours from expressions / fields, classes on expressions, more than 64 classes).
The colours travel with the data in one column (_tf_color), so TwinForge Engine 3D and every MapLibre fallback show
the same colour per feature as QGIS. TwinForge Map draws the original style with QGIS Server either way."""
from __future__ import annotations

from typing import Any, Callable

MAX_FEATURES = 300_000


def _hex(c: Any) -> str | None:
    try:
        if c is None or not c.isValid():
            return None
        return str(c.name()).upper()
    except Exception:
        return None


def _symbol_rgb(sym: Any, ctx: Any) -> tuple[str | None, str | None]:
    """Fill (or line) and stroke colour of a symbol for the feature in ctx, data-defined colours evaluated."""
    from qgis.core import QgsSymbolLayer
    P = QgsSymbolLayer.Property
    fill = stroke = None
    try:
        n = sym.symbolLayerCount()
    except Exception:
        return None, None
    ec = ctx.expressionContext()
    for i in range(n):
        sl = sym.symbolLayer(i)
        if sl is None or not sl.enabled():
            continue
        props = sl.dataDefinedProperties()
        base_f = sl.fillColor() if hasattr(sl, "fillColor") and sl.fillColor().isValid() else sl.color()
        base_s = sl.strokeColor() if hasattr(sl, "strokeColor") else None
        f, s = base_f, base_s
        try:
            if props.isActive(P.FillColor):
                f, _ok = props.valueAsColor(P.FillColor, ec, base_f)
            if props.isActive(P.StrokeColor):
                s, _ok = props.valueAsColor(P.StrokeColor, ec, base_s if base_s is not None else base_f)
                if sym.type() == 1:          # line symbol: the stroke colour is the line colour
                    f = s
        except Exception:
            pass
        sub = sl.subSymbol() if hasattr(sl, "subSymbol") else None
        if sub is not None and _hex(f) is None:
            f, s2 = _symbol_rgb(sub, ctx)
            return f, s2
        fill = fill or _hex(f)
        stroke = stroke or _hex(s)
        if fill:
            break
    return fill, stroke


def feature_colors(lyr: Any, renderer: Any, cancelled: Callable[[], bool] = lambda: False) -> list[tuple[str, str, str]] | None:
    """[(fill, stroke, label)] for every feature in layer order, or None when it cannot be done."""
    from qgis.core import (QgsExpressionContext, QgsExpressionContextUtils, QgsFeatureRequest, QgsRenderContext)
    try:
        if lyr.featureCount() > MAX_FEATURES:
            return None
        r = renderer.clone()
        ctx = QgsRenderContext()
        ec = QgsExpressionContext()
        ec.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(lyr))
        ctx.setExpressionContext(ec)
        ctx.setRendererScale(0)
        r.startRender(ctx, lyr.fields())
        labels = {}
        try:
            for s in r.legendSymbolItems():
                if s.symbol() is not None:
                    labels.setdefault(_hex(s.symbol().color()) or "", s.label())
        except Exception:
            pass
        out = []
        try:
            for i, f in enumerate(lyr.getFeatures(QgsFeatureRequest())):
                if i % 2000 == 0 and cancelled():
                    return None
                ctx.expressionContext().setFeature(f)
                syms = []
                try:
                    syms = r.symbolsForFeature(f, ctx) or r.originalSymbolsForFeature(f, ctx)
                except Exception:
                    syms = []
                fill = stroke = None
                for sym in syms:
                    fill, stroke = _symbol_rgb(sym, ctx)
                    if fill:
                        break
                if not fill:
                    out.append(("", "", ""))        # not drawn in QGIS (no matching rule): kept transparent later
                    continue
                out.append((fill, stroke or fill, labels.get(fill, "")))
        finally:
            r.stopRender(ctx)
        return out
    except Exception:
        return None
