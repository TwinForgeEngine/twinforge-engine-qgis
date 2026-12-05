"""Panel publish path against a local server that validates styles exactly like TwinForge Engine
(core/tfstyle.py + field inference on the uploaded GeoJSON). Covers the 0.2.3 'style could not be read' bug."""
import json, os, sys, threading
from email.parser import BytesParser
from email.policy import default as POLICY
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import pytest
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1])); sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_styles as T  # noqa: E402  (QGIS app + layer helpers)
from qgis.core import QgsApplication, QgsCategorizedSymbolRenderer, QgsMessageLog, QgsRendererCategory  # noqa: E402
from twinforge_engine_qgis.core import tfstyle  # noqa: E402
from twinforge_engine_qgis.core.client import NexusClient  # noqa: E402
from twinforge_engine_qgis.core.style_export import server_fields  # noqa: E402
GOOD = "tft_" + "S" * 43
SEEN = {"styles": [], "refuse_next": 0, "qml": []}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj, err=None):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json")
        if err: self.send_header("X-TF-Error", err)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_PUT(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        SEEN["qml"].append((self.path, json.loads(raw))); self._send(200, {"render": True})
    def do_POST(self):
        if self.path.endswith("/stream-tokens"):
            self.rfile.read(int(self.headers["Content-Length"]))
            return self._send(200, {"urls": {"mvt": "http://x/s/a/mvt", "render": "http://x/s/a/render/L1/{z}/{x}/{y}.png"}})
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        msg = BytesParser(policy=POLICY).parsebytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + raw)
        parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True) for p in msg.iter_parts()}
        style = json.loads(parts["style"]); SEEN["styles"].append(style)
        if SEEN["refuse_next"]:
            SEEN["refuse_next"] -= 1
            return self._send(422, {"detail": "test refusal"}, "style_invalid")
        try:
            st = tfstyle.normalize(style, sorted(server_fields(parts["file"])))
        except tfstyle.StyleError as e:
            return self._send(422, {"detail": str(e)}, "style_invalid")
        self._send(201, {"layer": {"id": "L1"}, "styleReduced": st["reduced"], "stream": {"urls": {"mvt": "http://x/s/a/mvt"}}})


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


class _Bar:
    def pushMessage(self, *a, **k): pass


class Iface:
    def messageBar(self): return _Bar()


DOCKS = []


def dock_for(base):
    from twinforge_engine_qgis.dock import TwinForgeDock
    d = TwinForgeDock(Iface()); d.client = NexusClient(GOOD, base, timeout=10)
    d.project.addItem("p", "P1"); d.project.setCurrentIndex(d.project.count() - 1); DOCKS.append(d)
    return d


def test_road_layer_with_empty_field_publishes_with_its_categories(base):
    lyr = T.layer("line")
    lyr.setRenderer(QgsCategorizedSymbolRenderer("highway", [QgsRendererCategory(v, T.sym_for("line", c), v)
                                                             for v, c in zip(T.ROADS, ["#E67E22", "#8E44AD", "#3498DB", "#95A5A6"])]))
    lyr.setLabelsEnabled(False)
    r = dock_for(base)._publish_one(lyr)
    st = SEEN["styles"][-1]
    assert r["layer"]["id"] == "L1" and st["renderer"] == "categorized" and len(SEEN["styles"]) == 1
    assert "ref" not in [f["name"] for f in st["popup"]["fields"]]
    path, q = SEEN["qml"][-1]
    assert path.endswith("/layers/L1/qgis-style") and "renderer-v2" in q["qml"] and 'attr="highway"' in q["qml"]
    assert q["fields"]["Road Type"] == "road_type" and r["stream"]["urls"]["render"].endswith("{y}.png")


def test_server_refusal_falls_back_to_one_colour_and_logs_why(base, monkeypatch):
    logs = []
    import twinforge_engine_qgis.dock as D

    class _Log:
        @staticmethod
        def logMessage(m, tag="", level=None): logs.append(m)
    import twinforge_engine_qgis.core.publisher as PB
    monkeypatch.setattr(D, "QgsMessageLog", _Log); monkeypatch.setattr(PB, "QgsMessageLog", _Log)
    SEEN["refuse_next"] = 1; n0 = len(SEEN["styles"])
    lyr = T.layer("line"); lyr.setRenderer(T._rule_renderer("line", [("length($geometry) > 10", "#E67E22")]))
    r = dock_for(base)._publish_one(lyr)
    assert r["layer"]["id"] == "L1" and len(SEEN["styles"]) == n0 + 2
    assert SEEN["styles"][-1]["renderer"] == "single" and SEEN["styles"][-1]["single"]["color"] == "#E67E22"
    assert any("test refusal" in m for m in logs) and any("Rule-based" in m for m in logs), logs


def test_raster_sends_its_qgis_style_and_own_min_max(base, tmp_path, monkeypatch):
    import numpy as np
    from osgeo import gdal, osr
    from qgis.core import QgsColorRampShader, QgsRasterLayer, QgsRasterShader, QgsSingleBandPseudoColorRenderer
    from qgis.PyQt.QtGui import QColor
    p = str(tmp_path / "dem.tif")
    d = gdal.GetDriverByName("GTiff").Create(p, 64, 64, 1, gdal.GDT_Int16, ["TILED=YES"])
    d.SetGeoTransform((100.9, 0.001, 0, 13.9, 0, -0.001)); s = osr.SpatialReference(); s.ImportFromEPSG(4326)
    d.SetProjection(s.ExportToWkt()); d.GetRasterBand(1).WriteArray(np.linspace(-3, 342, 64 * 64).reshape(64, 64).astype("int16")); d = None
    lyr = QgsRasterLayer(p, "N13E100", "gdal"); assert lyr.isValid()
    sh = QgsColorRampShader(-3, 342); sh.setColorRampItemList([QgsColorRampShader.ColorRampItem(-3, QColor("#08306b")),
                                                                 QgsColorRampShader.ColorRampItem(342, QColor("#5a3005"))])
    rs = QgsRasterShader(); rs.setRasterShaderFunction(sh)
    r = QgsSingleBandPseudoColorRenderer(lyr.dataProvider(), 1, rs); r.setClassificationMin(-3); r.setClassificationMax(342); lyr.setRenderer(r)
    dk = dock_for(base); got = {}
    import twinforge_engine_qgis.dock as D
    import twinforge_engine_qgis.core.cog as CG
    monkeypatch.setattr(CG, "to_cog", lambda src, dst=None, **kw: src); monkeypatch.setattr(CG, "is_cog", lambda src: True)

    def fake(pid, name, title, cog, render, feedback=None):
        got["render"] = render; return {"layer": {"id": "R1"}, "stream": {"urls": {"xyz": "http://x/s/a/xyz/R1/{z}/{x}/{y}.png"}}}
    monkeypatch.setattr(dk.client, "publish_raster", fake)
    res = dk._publish_one(lyr)
    assert got["render"]["rescale"] == "-3,342" and got["render"]["colormap_name"] == "terrain"
    assert got["render"]["legend"]["renderer"] == "graduated" and got["render"]["legend"]["ranges"][-1]["color"] == "#5A3005"
    path, q = SEEN["qml"][-1]
    assert path.endswith("/layers/R1/qgis-style") and "singlebandpseudocolor" in q["qml"] and "#08306b" in q["qml"]
    assert res["layer"]["id"] == "R1"


def test_layers_that_cannot_be_stored_say_why(base, tmp_path):
    from qgis.core import QgsRasterLayer, QgsVectorLayer
    from twinforge_engine_qgis.core.prepare import PrepError
    dk = dock_for(base)
    w = QgsRasterLayer("crs=EPSG:3857&format=image/png&layers=a&styles=&url=https://example.com/wms", "Town WMS", "wms")
    csv = tmp_path / "t.csv"; csv.write_text("a,b\n1,2\n")
    t = QgsVectorLayer(f"file://{csv}?type=csv&geomType=none", "Table", "delimitedtext")
    for lyr, code in ((w, "err_service"), (t, "err_no_geometry")):
        with pytest.raises(PrepError) as e:
            dk._publish_one(lyr)
        assert e.value.code == code
        msg = dk._err_text({"error": e.value, "title": lyr.name()})
        assert lyr.name() in msg and "\u00b7" not in msg
    assert "https://example.com/wms" in dk._err_text({"error": PrepError("err_service", "https://example.com/wms"), "title": "W"})


def _wait_task(dk, secs=60):
    import time
    t0 = time.time()
    while time.time() - t0 < secs:
        QgsApplication.processEvents()
        if not dk._task_running() and not dk.cancel_btn.isVisibleTo(dk):
            return True
        time.sleep(0.02)
    return False


def test_panel_publishes_in_background_and_ui_stays_responsive(base):
    dk = dock_for(base); dk.scopes = ["gis:read", "gis:publish"]
    said = []; dk.say = lambda m, *a, **k: said.append(m)
    dk.refresh_remote = lambda *a, **k: None
    a = T.layer("poly"); b = T.layer("line")
    dk.on_publish([a, b])
    assert dk._task_running() or said, "a task is started"
    assert dk.cancel_btn.isVisibleTo(dk) or said
    dk.on_publish([a])                       # second click while busy: refused, nothing crashes
    assert _wait_task(dk)
    assert any("2" in m for m in said), said
    assert dk.publish_btn.isEnabled()


def test_panel_cancel_never_crashes(base):
    dk = dock_for(base); dk.scopes = ["gis:read", "gis:publish"]
    said = []; dk.say = lambda m, *a, **k: said.append(m)
    dk.refresh_remote = lambda *a, **k: None
    dk.on_publish([T.layer("poly") for _ in range(4)])
    dk.on_cancel()
    assert _wait_task(dk)
    assert said and dk.publish_btn.isEnabled()
