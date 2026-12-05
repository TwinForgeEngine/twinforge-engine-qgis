"""Publishing pipeline, split so QGIS never freezes:

prepare(layer)            main thread, fast: reads the layer's style (QML, TwinForge Style JSON inputs), clones the layer
                          and captures plain values, so the background task never touches a layer in the project.
run(client, pid, job, fb) any thread (QgsTask): writes the data, computes per-feature colours when needed, converts
                          rasters to COG, uploads with retries, stores the QGIS style. Cancel at any step via fb.

Every error that reaches the caller is a PrepError or NexusError with an i18n code; anything unexpected is logged
with its traceback and turned into PrepError("err_internal")."""
from __future__ import annotations

import json
import os
import shutil
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from qgis.core import Qgis, QgsFeedback, QgsMapLayer, QgsMessageLog, QgsRasterLayer, QgsVectorLayer

from .client import NexusClient, NexusError, safe_layer_name
from .prepare import (PrepError, image_cog, kind as layer_kind, overview_resampling, raster_cog_from, service_url, vector_file,
                      gdal_source, _std_crs)
from .qml_fix import fix_qml
from .style_export import BAKED_FIELD, baked_style, export_style, minimal_style, nearest_color, server_fields, server_name

LOG = "TwinForge Engine"
GEOJSON_DIRECT = 45 * 1024 * 1024        # larger vector layers go through the resumable GeoPackage upload
RASTER_MAX = 95 * 1024 * 1024            # one request through the CDN
MAIN_THREAD_PROVIDERS = ("memory", "virtual")


def log(msg: str, level=None) -> None:
    try:
        QgsMessageLog.logMessage(msg, LOG, level if level is not None else Qgis.MessageLevel.Info)
    except Exception:
        pass


class Feedback(QgsFeedback):
    """QgsFeedback that also reports a stage text. progress(f) with f in 0..1 for the current layer."""
    def __init__(self, on_progress: Callable[[float], None] | None = None, cancelled: Callable[[], bool] | None = None):
        super().__init__()
        self._on = on_progress
        self._cancelled = cancelled

    def isCanceled(self) -> bool:  # noqa: N802
        try:
            if self._cancelled is not None and self._cancelled():
                self.cancel()
        except Exception:
            pass
        return super().isCanceled()

    def step(self, f: float) -> None:
        if self._on:
            try:
                self._on(max(0.0, min(1.0, f)))
            except Exception:
                pass

    def check(self) -> None:
        if self.isCanceled():
            raise PrepError("err_cancelled")


@dataclass
class Job:
    title: str
    name: str
    kind: str
    layer: Any = None                      # clone (vector, image) owned by the job
    renderer: Any = None                   # renderer clone (vector)
    qml: tuple[str, dict[str, str]] | None = None
    style_kw: dict[str, Any] = field(default_factory=dict)
    raster: dict[str, Any] = field(default_factory=dict)
    data_path: str | None = None           # vector data already written on the main thread
    notes: list[str] = field(default_factory=list)
    error: Exception | None = None


def layer_qml(lyr) -> tuple[str, dict[str, str]]:
    """QML of the layer's symbology, labels, rendering and diagrams, plus QGIS field name -> TwinForge Engine column."""
    from qgis.core import QgsReadWriteContext
    from qgis.PyQt.QtXml import QDomDocument
    C = QgsMapLayer.StyleCategory
    doc = QDomDocument()
    lyr.exportNamedStyle(doc, QgsReadWriteContext(), C.Symbology | C.Labeling | C.Rendering | C.Diagrams)
    fields = lyr.fields() if hasattr(lyr, "fields") else []
    return doc.toString(), {f.name(): server_name(f.name()) for f in fields}


def raster_legend(lyr) -> dict | None:
    """TwinForge Style JSON legend for pseudocolor / paletted rasters (shown in TwinForge Map / Engine legends)."""
    try:
        r = lyr.renderer(); t = r.type()
        if t == "paletted":
            cl = [{"value": int(c.value) if float(c.value).is_integer() else float(c.value), "label": (c.label or str(c.value))[:80],
                   "color": c.color.name().upper(), "outline": c.color.name().upper()} for c in r.classes()][:64]
            return {"version": 1, "renderer": "categorized", "field": "value", "classes": cl} if cl else None
        if t == "singlebandpseudocolor":
            fn = r.shader().rasterShaderFunction(); items = fn.colorRampItemList()
            if not items:
                return None
            if int(fn.colorRampType()) == 2:   # exact
                cl = [{"value": float(i.value), "label": (i.label or f"{i.value:g}")[:80], "color": i.color.name().upper(),
                       "outline": i.color.name().upper()} for i in items][:64]
                return {"version": 1, "renderer": "categorized", "field": "value", "classes": cl}
            vals = [r.classificationMin()] + [float(i.value) for i in items]
            rg = []
            for k, i in enumerate(items[:64]):
                lo = vals[k] if k else min(float(i.value), r.classificationMin())
                hi = float(i.value)
                if hi < lo:
                    lo, hi = hi, lo
                rg.append({"min": lo, "max": hi, "label": (i.label or f"{hi:g}")[:80], "color": i.color.name().upper(), "outline": i.color.name().upper()})
            return {"version": 1, "renderer": "graduated", "field": "value", "ranges": rg}
    except Exception:
        return None
    return None


def raster_fallback(lyr) -> dict:
    """Simple colours used only when the server cannot draw the QGIS style: the layer's own min and max."""
    r = lyr.renderer()
    lo = hi = None
    try:
        if hasattr(r, "classificationMin"):
            lo, hi = r.classificationMin(), r.classificationMax()
        elif hasattr(r, "contrastEnhancement") and r.contrastEnhancement() is not None:
            ce = r.contrastEnhancement(); lo, hi = ce.minimumValue(), ce.maximumValue()
    except Exception:
        lo = hi = None
    try:
        if lo is None or hi is None or not hi > lo:
            st = lyr.dataProvider().bandStatistics(1); lo, hi = st.minimumValue, st.maximumValue
        out = {"rescale": f"{lo:g},{hi:g}"}
    except Exception:
        out = {}
    if hasattr(r, "classificationMin"):
        out["colormap_name"] = "terrain"
    return out


# ---------------------------------------------------------------------------------------------- main thread
def prepare(lyr: QgsMapLayer, extrusion_field: str | None = None) -> Job:
    """Main thread. Never raises: problems are returned in job.error."""
    title = lyr.name()
    job = Job(title=title, name=safe_layer_name(title), kind=layer_kind(lyr))
    try:
        if job.kind == "service":
            raise PrepError("err_service", service_url(lyr))
        if job.kind == "unsupported":
            raise PrepError("err_unsupported", lyr.providerType())
        if not lyr.isValid():
            raise PrepError("err_unreadable", lyr.source())
        if job.kind == "vector" and not lyr.isSpatial():
            raise PrepError("err_no_geometry")
        if not lyr.crs().isValid():
            raise PrepError("err_no_crs")
        try:
            q, f = layer_qml(lyr)
            job.qml = (fix_qml(q, lyr, job.notes.append), f)
        except Exception as e:
            job.notes.append(f"QGIS style not read ({type(e).__name__}); TwinForge Map uses the simple style.")
        if job.kind == "vector":
            if not lyr.isSpatial():
                raise PrepError("err_no_geometry")
            label, label_expr = None, False
            try:
                if lyr.labelsEnabled() and lyr.labeling() is not None and hasattr(lyr.labeling(), "settings"):
                    st = lyr.labeling().settings(); label, label_expr = st.fieldName, bool(st.isExpression)
            except Exception:
                label = None
            job.style_kw = dict(label_field=label, label_is_expression=label_expr, extrusion_field=extrusion_field or None,
                                popup_fields=[(f.name(), lyr.attributeDisplayName(i)) for i, f in enumerate(lyr.fields())][:12],
                                title_field=label, layer_opacity=float(lyr.opacity()) if hasattr(lyr, "opacity") else 1.0)
            job.renderer = lyr.renderer().clone() if lyr.renderer() is not None else None
            prov = (lyr.providerType() or "").lower()
            if prov in MAIN_THREAD_PROVIDERS or lyr.isEditable() or lyr.isModified():
                # unsaved edits and virtual layers only exist in this project: written here (they are small in practice)
                job.layer = lyr
                job.data_path = vector_file(lyr, "GeoJSON")
                job.layer = lyr.clone()
            else:
                job.layer = lyr.clone()
        elif job.kind == "raster":
            assert isinstance(lyr, QgsRasterLayer)
            job.raster = dict(src=gdal_source(lyr), valid=lyr.isValid(), crs_valid=lyr.crs().isValid(), std=_std_crs(lyr.crs()),
                              authid=lyr.crs().authid(), wkt=lyr.crs().toWkt(), resampling=overview_resampling(lyr),
                              fallback=raster_fallback(lyr) if lyr.bandCount() == 1 else {})
            leg = raster_legend(lyr)
            if leg:
                try:
                    from .tfstyle import normalize
                    normalize(leg)
                    job.raster["fallback"]["legend"] = leg
                except Exception:
                    pass
        elif job.kind == "image":
            job.layer = lyr.clone()
    except PrepError as e:
        job.error = e
    except Exception as e:  # never let a layer break the dock
        log(f"{title}: could not be prepared: {type(e).__name__}: {e}\n{traceback.format_exc()}", Qgis.MessageLevel.Warning)
        job.error = PrepError("err_internal", f"{type(e).__name__}: {e}")
    return job


# ---------------------------------------------------------------------------------------------- background
def run(client: NexusClient, pid: str, job: Job, fb: Feedback) -> dict:
    """Any thread. Returns the publish response (+ 'notes'). Raises PrepError / NexusError only."""
    if job.error is not None:
        raise job.error
    try:
        fb.check()
        if job.kind == "vector":
            res = _run_vector(client, pid, job, fb)
        elif job.kind == "raster":
            res = _run_raster(client, pid, job, fb)
        elif job.kind == "image":
            fb.step(0.05)
            cog = image_cog(job.layer)
            fb.check(); fb.step(0.5)
            log(f"{job.title}: published as an image drawn with its QGIS style")
            res = client.publish_raster(pid, job.name, job.title, cog, {}, feedback=fb)
        else:
            raise PrepError("err_unsupported", job.kind)
        fb.step(1.0)
        res["notes"] = job.notes + list(res.get("styleReduced") or [])
        return res
    except (PrepError, NexusError):
        raise
    except Exception as e:
        log(f"{job.title}: {type(e).__name__}: {e}\n{traceback.format_exc()}", Qgis.MessageLevel.Critical)
        raise PrepError("err_internal", f"{type(e).__name__}: {e}")


def _send_qml(client, lid: str, job: Job, fb) -> bool:
    if not job.qml:
        return False
    try:
        client.put_qgis_style(lid, *job.qml, feedback=fb)
        return True
    except Exception as e:  # never fails the publish itself
        log(f"{job.title}: QGIS style not stored for exact rendering ({getattr(e, 'code', '')} {getattr(e, 'message', '') or e})",
            Qgis.MessageLevel.Warning)
        return False


def _bake_into_geojson(data: bytes, colors: list[tuple[str, str, str]]) -> tuple[bytes, list[tuple[str, str, str]]] | None:
    try:
        d = json.loads(data)
        feats = d.get("features") or []
        if len(feats) != len(colors):
            return None
        from collections import Counter
        keep = [c for c, _ in Counter(c[0] for c in colors if c[0]).most_common(64)]
        if not keep:
            return None
        cols = []
        for f, c in zip(feats, colors):
            fill = c[0] if not c[0] or c[0] in keep else nearest_color(c[0], keep)
            (f.setdefault("properties", {}) or {})[BAKED_FIELD] = fill
            cols.append((fill, c[1], c[2]))
        return json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), [c for c in cols if c[0]]
    except Exception:
        return None


def _run_vector(client, pid, job: Job, fb: Feedback) -> dict:
    fb.step(0.02)
    path = job.data_path or vector_file(job.layer, "GeoJSON", feedback=fb)
    try:
        fb.check(); fb.step(0.3)
        if os.path.getsize(path) > GEOJSON_DIRECT:
            return _run_vector_gpkg(client, pid, job, fb)
        with open(path, "rb") as fh:
            data = fh.read()
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)
    style = export_style(job.renderer, available_fields=server_fields(data), **job.style_kw)
    if style.pop("_inexact", False):
        from .bake import feature_colors
        cols = feature_colors(job.layer, job.renderer, fb.isCanceled)
        baked = _bake_into_geojson(data, cols) if cols else None
        if baked:
            data, cols = baked
            style = baked_style(style, cols)
            job.notes.append(f"Per-feature colours computed by QGIS ({len(style['classes'])} colours) are sent with the data for TwinForge Engine 3D.")
        else:
            job.notes.append("Per-feature colours could not be computed; TwinForge Engine 3D uses one colour (TwinForge Map draws the QGIS style exactly).")
    fb.check(); fb.step(0.45)
    for x in style.get("reduced", []):
        log(f"{job.title}: style: {x}")
    try:
        res = client.publish_vector(pid, job.name, job.title, data, style, feedback=fb)
    except NexusError as e:
        if e.code != "style_invalid":
            raise
        log(f"{job.title}: server refused the style ({e.message}); publishing with one colour.", Qgis.MessageLevel.Warning)
        res = client.publish_vector(pid, job.name, job.title, data, minimal_style(style, f"Server refused the style: {e.message}"), feedback=fb)
    fb.step(0.9)
    if _send_qml(client, res["layer"]["id"], job, fb):
        try:
            res["stream"]["urls"] = client.stream_link(res["layer"]["id"])["urls"]
        except (NexusError, KeyError, TypeError):
            pass
    return res


def _run_vector_gpkg(client, pid, job: Job, fb: Feedback) -> dict:
    """Large layers: GeoPackage written here, uploaded in resumable 8 MB parts, imported by the server."""
    log(f"{job.title}: large layer, sent as a GeoPackage in parts")
    path = vector_file(job.layer, "GPKG", feedback=fb, layer_name=job.name)
    try:
        fb.check()
        style = export_style(job.renderer, available_fields=None, **job.style_kw)
        if style.pop("_inexact", False):
            from .bake import feature_colors
            cols = feature_colors(job.layer, job.renderer, fb.isCanceled)
            if cols and _bake_into_gpkg(path, job.name, cols):
                from collections import Counter
                keep = [c for c, _ in Counter(c[0] for c in cols if c[0]).most_common(64)]
                style = baked_style(style, [(c[0] if c[0] in keep else nearest_color(c[0], keep), c[1], c[2]) for c in cols if c[0]])
        uid = client.gpkg_upload(pid, path, progress=lambda f: fb.step(0.35 + 0.5 * f), feedback=fb)
        r = client.gpkg_import(uid, [{"source": job.name, "name": job.name, "title": job.title, "style": style}], feedback=fb)
        res = (r.get("results") or [{}])[0]
        if not res.get("ok"):
            raise NexusError(422, res.get("code") or "error", res.get("message") or "")
        fb.step(0.92)
        if _send_qml(client, res["layer"]["id"], job, fb):
            try:
                res["stream"] = {"urls": client.stream_link(res["layer"]["id"])["urls"]}
            except (NexusError, KeyError, TypeError):
                pass
        res.setdefault("stream", {"urls": {}})
        return res
    finally:
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)


def _bake_into_gpkg(path: str, layer_name: str, colors) -> bool:
    try:
        from collections import Counter
        from osgeo import ogr
        keep = [c for c, _ in Counter(c[0] for c in colors if c[0]).most_common(64)]
        ds = ogr.Open(path, 1); L = ds.GetLayerByName(layer_name)
        if L is None or L.GetFeatureCount() != len(colors):
            return False
        L.CreateField(ogr.FieldDefn(BAKED_FIELD, ogr.OFTString))
        ds.StartTransaction()
        L.ResetReading()
        for f, c in zip(L, colors):
            f.SetField(BAKED_FIELD, c[0] if not c[0] or c[0] in keep else nearest_color(c[0], keep)); L.SetFeature(f)
        ds.CommitTransaction(); ds = None
        return True
    except Exception:
        return False


def _run_raster(client, pid, job: Job, fb: Feedback) -> dict:
    from .cog import fit_cog
    R = job.raster
    fb.step(0.02)
    cb = lambda f, *_: (fb.step(0.05 + 0.35 * f), 0 if fb.isCanceled() else 1)[1]  # noqa: E731  (GDAL: return 0 to stop)
    try:
        cog = raster_cog_from(R["src"], R["valid"], R["crs_valid"], R["std"], R["authid"], R["wkt"], R["resampling"], callback=cb)
    except PrepError:
        if fb.isCanceled():
            raise PrepError("err_cancelled")
        raise
    fb.check(); fb.step(0.42)
    if os.path.getsize(cog) > RASTER_MAX:
        cog = fit_cog(cog, RASTER_MAX, R["resampling"], job.notes.append)
        if os.path.getsize(cog) > RASTER_MAX:
            raise PrepError("err_raster_too_big", f"{os.path.getsize(cog) // (1024 * 1024)} MB")
    fb.check(); fb.step(0.5)
    render = dict(R.get("fallback") or {})
    try:
        res = client.publish_raster(pid, job.name, job.title, cog, render, feedback=fb)
    except NexusError as e:
        if e.code != "render_invalid" or "legend" not in render:
            raise
        render.pop("legend")
        res = client.publish_raster(pid, job.name, job.title, cog, render, feedback=fb)
    fb.step(0.92)
    if _send_qml(client, res["layer"]["id"], job, fb):
        try:
            res["stream"]["urls"] = client.stream_link(res["layer"]["id"])["urls"]
        except (NexusError, KeyError, TypeError):
            pass
    return res


def publish_sync(client: NexusClient, pid: str, lyr, extrusion_field: str | None = None) -> dict:
    """prepare + run in the calling thread (tests, scripts)."""
    return run(client, pid, prepare(lyr, extrusion_field), Feedback())
