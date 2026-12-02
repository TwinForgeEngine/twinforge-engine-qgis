"""Dock widget "TwinForge Engine": token -> project -> publish QGIS layers, or add TwinForge Engine layers to QGIS."""
from __future__ import annotations

import os
import tempfile
import webbrowser
from urllib.parse import quote

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCoordinateTransformContext,
                       QgsMapLayer, QgsMessageLog, QgsProject, QgsRasterLayer, QgsTask, QgsVectorFileWriter, QgsVectorLayer)
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import (QApplication, QCheckBox, QComboBox, QDockWidget, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                                 QListWidget, QListWidgetItem, QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from . import keystore
from .core.client import DEFAULT_BASE, NexusClient, NexusError, safe_layer_name
from .core.cog import is_cog, to_cog
from .core.prepare import PrepError, image_cog, kind as layer_kind, raster_cog, service_url, vector_geojson
from .core.style_export import export_style, minimal_style, server_fields, server_name
from .i18n import tr

PRIMARY = ("QPushButton{background:#2BB59A;color:#04201A;border:0;border-radius:6px;padding:7px 12px;font-weight:600}"
           "QPushButton:disabled{background:#7FBFB1}")
SECONDARY = "QPushButton{background:transparent;border:1px solid #6E8F88;border-radius:6px;padding:6px 10px}"
SOON = "color:#6B7C78"
HEAD = "font-weight:600;margin-top:6px"
LOG = "TwinForge Engine"
FEATURE_LIMIT = 5000   # server cap of the signed features endpoint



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
    if lo is None or hi is None or not hi > lo:
        st = lyr.dataProvider().bandStatistics(1); lo, hi = st.minimumValue, st.maximumValue
    out = {"rescale": f"{lo:g},{hi:g}"}
    if hasattr(r, "classificationMin"):
        out["colormap_name"] = "terrain"
    return out

class TwinForgeDock(QDockWidget):
    def __init__(self, iface):
        super().__init__("TwinForge Engine")
        self.iface = iface
        self.client: NexusClient | None = None
        self.scopes: list[str] = []
        self.last_urls: dict | None = None
        self.last_layer_id: str | None = None
        self.last_error = None
        self._dirty: set[str] = set()
        self.setObjectName("TwinForgeEngineDock")
        w = QWidget(); v = QVBoxLayout(w)

        # 1) connect with a tft_ access token
        self.base = QLineEdit(DEFAULT_BASE)
        self.key = QLineEdit(); self.key.setEchoMode(QLineEdit.EchoMode.Password); self.key.setPlaceholderText(tr("key_ph"))
        self.connect_btn = QPushButton(tr("connect")); self.connect_btn.setStyleSheet(PRIMARY)
        self.forget_btn = QPushButton(tr("forget")); self.forget_btn.setStyleSheet(SECONDARY)
        self.status = QLabel(tr("not_connected")); self.status.setWordWrap(True)
        f = QFormLayout(); f.addRow(tr("server"), self.base); f.addRow(tr("key"), self.key); v.addLayout(f)
        h = QHBoxLayout(); h.addWidget(self.connect_btn); h.addWidget(self.forget_btn); v.addLayout(h)
        v.addWidget(self.status)

        # 2) project + optional Engine scene
        self.project = QComboBox(); self.scene = QLineEdit(); self.scene.setPlaceholderText(tr("scene_ph"))
        f2 = QFormLayout(); f2.addRow(tr("project"), self.project); f2.addRow(tr("scene"), self.scene); v.addLayout(f2)

        # 3) publish QGIS layers
        lbl = QLabel(tr("pick")); lbl.setStyleSheet(HEAD); v.addWidget(lbl)
        self.layers = QListWidget(); self.layers.setMinimumHeight(110); v.addWidget(self.layers)
        self.extrude = QComboBox(); self.extrude.addItem(tr("no_extrude"), "")
        f3 = QFormLayout(); f3.addRow(tr("extrude"), self.extrude); v.addLayout(f3)
        self.publish_btn = QPushButton(tr("publish")); self.publish_btn.setStyleSheet(PRIMARY)
        self.progress = QProgressBar(); self.progress.setVisible(False)
        self.gpkg_btn = QPushButton(tr("gpkg_btn")); self.gpkg_btn.setStyleSheet(SECONDARY)
        v.addWidget(self.publish_btn); v.addWidget(self.gpkg_btn); v.addWidget(self.progress)

        # 4) result
        self.url = QLineEdit(); self.url.setReadOnly(True); self.url.setPlaceholderText(tr("url_ph"))
        self.copy_btn = QPushButton(tr("copy")); self.copy_btn.setStyleSheet(SECONDARY)
        self.open_btn = QPushButton(tr("open_engine")); self.open_btn.setStyleSheet(SECONDARY)
        self.map_btn = QPushButton(tr("open_map")); self.map_btn.setStyleSheet(SECONDARY)
        v.addWidget(self.url); v.addWidget(self.copy_btn)
        h2 = QHBoxLayout(); h2.addWidget(self.open_btn); h2.addWidget(self.map_btn); v.addLayout(h2)
        self.autosync = QCheckBox(tr("autosync_short")); self.autosync.setToolTip(tr("autosync")); v.addWidget(self.autosync)

        # 5) layers already in TwinForge Engine -> QGIS (gis:read)
        lbl2 = QLabel(tr("remote")); lbl2.setStyleSheet(HEAD); v.addWidget(lbl2)
        self.remote = QListWidget(); self.remote.setMinimumHeight(90); v.addWidget(self.remote)
        h3 = QHBoxLayout()
        self.refresh_btn = QPushButton(tr("refresh")); self.refresh_btn.setStyleSheet(SECONDARY)
        self.add_btn = QPushButton(tr("add_qgis")); self.add_btn.setStyleSheet(SECONDARY)
        h3.addWidget(self.refresh_btn); h3.addWidget(self.add_btn); v.addLayout(h3)

        note = QLabel(tr("note")); note.setWordWrap(True); note.setStyleSheet(SOON); v.addWidget(note)
        v.addStretch(1)
        for le in (self.base, self.key, self.scene, self.url):
            le.setMinimumWidth(80)
        for cb in (self.project, self.extrude):
            cb.setMinimumContentsLength(8); cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        sc = QScrollArea(); sc.setWidgetResizable(True); sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff); sc.setWidget(w)
        self.setWidget(sc)

        self.connect_btn.clicked.connect(self.on_connect)
        self.forget_btn.clicked.connect(self.on_forget)
        self.publish_btn.clicked.connect(lambda: self.on_publish())
        self.gpkg_btn.clicked.connect(lambda: self.on_publish_gpkg())
        self.copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.url.text()))
        self.open_btn.clicked.connect(self.on_open)
        self.map_btn.clicked.connect(self.on_open_map)
        self.refresh_btn.clicked.connect(self.refresh_remote)
        self.add_btn.clicked.connect(self.on_add_remote)
        self.project.currentIndexChanged.connect(lambda *_: self.refresh_remote())
        self.layers.itemSelectionChanged.connect(self._fill_fields)
        QgsProject.instance().layersAdded.connect(lambda *_: self.refresh_layers())
        QgsProject.instance().layersRemoved.connect(lambda *_: self.refresh_layers())
        self.timer = QTimer(self); self.timer.setInterval(60_000); self.timer.timeout.connect(self._sync_tick); self.timer.start()
        self.refresh_layers()
        saved = keystore.load_key()
        if saved:
            self.key.setText(saved)

    # -------------------------------------------------------------- helpers
    def say(self, text: str, level=Qgis.MessageLevel.Info):
        self.status.setText(text)
        self.iface.messageBar().pushMessage("TwinForge Engine", text, level=level, duration=6)

    def can_publish(self) -> bool:
        return "gis:publish" in self.scopes

    def refresh_layers(self):
        self.layers.clear()
        for lyr in QgsProject.instance().mapLayers().values():
            if layer_kind(lyr) == "unsupported":
                continue
            if lyr.customProperty("twinforge/remote"):
                continue   # layers added from TwinForge Engine are not published back
            it = QListWidgetItem(lyr.name()); it.setData(Qt.ItemDataRole.UserRole, lyr.id())
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable); it.setCheckState(Qt.CheckState.Unchecked)
            self.layers.addItem(it)
            if isinstance(lyr, QgsVectorLayer):
                try:
                    lyr.afterCommitChanges.connect(lambda lid=lyr.id(): self._dirty.add(lid))
                except TypeError:
                    pass

    def _fill_fields(self):
        self.extrude.clear(); self.extrude.addItem(tr("no_extrude"), "")
        items = self.layers.selectedItems()
        if not items:
            return
        lyr = QgsProject.instance().mapLayer(items[0].data(Qt.ItemDataRole.UserRole))
        if isinstance(lyr, QgsVectorLayer):
            for fld in lyr.fields():
                if fld.isNumeric():
                    self.extrude.addItem(fld.name(), fld.name())

    def _base(self) -> str:
        return (self.base.text().strip() or DEFAULT_BASE).rstrip("/")

    # -------------------------------------------------------------- connect
    def on_connect(self):
        try:
            self.client = NexusClient(self.key.text().strip(), self._base())
            me = self.client.me()                       # needs gis:read
            self.scopes = list(me.get("scopes", []))
            keystore.save_key(self.key.text().strip())
            self.project.blockSignals(True); self.project.clear()
            projects = self.client.projects()
            writable = [p for p in projects if p.get("role") in ("owner", "editor")]
            made = None
            if self.can_publish() and not writable:
                made = self.client.personal_project()   # first use: the account gets its own project
                projects = self.client.projects()
            show = [p for p in projects if p.get("role") in ("owner", "editor")] if self.can_publish() else projects
            for p in show:
                self.project.addItem(p["name"], p["id"])
            self.project.blockSignals(False)
            self.publish_btn.setEnabled(self.can_publish())
            msg = tr("connected", name=me.get("name", ""))
            if made:
                msg += "\n" + tr("personal", name=made.get("name", ""))
            if not self.can_publish():
                msg += "\n" + tr("read_only")
            self.say(msg)
            self.refresh_remote()
        except NexusError as e:
            self.client = None; self.scopes = []
            self.project.blockSignals(False)
            self.say(e.text, Qgis.MessageLevel.Warning)

    def on_forget(self):
        keystore.forget_key(); self.key.clear(); self.client = None; self.scopes = []
        self.project.clear(); self.remote.clear()
        self.say(tr("forgot"))

    # -------------------------------------------------------------- publish
    def _checked(self):
        out = []
        for i in range(self.layers.count()):
            it = self.layers.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                lyr = QgsProject.instance().mapLayer(it.data(Qt.ItemDataRole.UserRole))
                if lyr:
                    out.append(lyr)
        return out

    def _export_vector(self, lyr: QgsVectorLayer) -> bytes:
        return vector_geojson(lyr)

    def _publish_one(self, lyr) -> dict:
        assert self.client is not None
        pid = self.project.currentData()
        name = safe_layer_name(lyr.name())
        if isinstance(lyr, QgsVectorLayer):
            data = self._export_vector(lyr)
            avail = server_fields(data)
            label, label_expr = None, False
            try:
                if lyr.labelsEnabled() and lyr.labeling() is not None and hasattr(lyr.labeling(), "settings"):
                    st = lyr.labeling().settings(); label, label_expr = st.fieldName, bool(st.isExpression)
            except Exception:
                label = None
            style = export_style(lyr.renderer(), label_field=label, label_is_expression=label_expr,
                                 extrusion_field=self.extrude.currentData() or None,
                                 popup_fields=[(f.name(), lyr.attributeDisplayName(i)) for i, f in enumerate(lyr.fields())][:12],
                                 title_field=label, available_fields=avail)
            for x in style.get("reduced", []):
                QgsMessageLog.logMessage(f"{lyr.name()}: style: {x}", LOG, Qgis.MessageLevel.Info)
            try:
                qf = self.layer_qml(lyr)
            except Exception:
                qf = None
            try:
                res = self.client.publish_vector(pid, name, lyr.name(), data, style)
            except NexusError as e:
                if e.code != "style_invalid":
                    raise
                QgsMessageLog.logMessage(f"{lyr.name()}: server refused the style ({e.message}); publishing with one colour.",
                                         LOG, Qgis.MessageLevel.Warning)
                res = self.client.publish_vector(pid, name, lyr.name(), data,
                                                 minimal_style(style, f"Server refused the style: {e.message}"))
            if self._send_qml(self.client, res["layer"]["id"], qf, lyr.name()):
                try:
                    res["stream"]["urls"] = self.client.stream_link(res["layer"]["id"])["urls"]
                except NexusError:
                    pass
            return res
        k = layer_kind(lyr)
        if k == "service":
            raise PrepError("err_service", service_url(lyr))
        if k == "image":   # mesh, point cloud, vector tiles, other raster providers: drawn with their QGIS style
            cog = image_cog(lyr)
            QgsMessageLog.logMessage(f"{lyr.name()}: published as an image drawn with its QGIS style", LOG, Qgis.MessageLevel.Info)
            return self.client.publish_raster(pid, name, lyr.name(), cog, {})
        if k != "raster":
            raise PrepError("err_unsupported", lyr.providerType())
        cog = raster_cog(lyr)
        render = {}
        if lyr.bandCount() == 1:
            render = raster_fallback(lyr)
        try:
            qf = self.layer_qml(lyr)
        except Exception:
            qf = None
        res = self.client.publish_raster(pid, name, lyr.name(), cog, render)
        if self._send_qml(self.client, res["layer"]["id"], qf, lyr.name()):
            try:
                res["stream"]["urls"] = self.client.stream_link(res["layer"]["id"])["urls"]
            except (NexusError, KeyError, TypeError):
                pass
        return res

    @staticmethod
    def layer_qml(lyr) -> tuple[str, dict[str, str]]:
        """QML of the layer's symbology and labels, plus QGIS field name -> TwinForge Engine column name."""
        from qgis.core import QgsMapLayer, QgsReadWriteContext
        from qgis.PyQt.QtXml import QDomDocument
        C = QgsMapLayer.StyleCategory
        cats = C.Symbology | C.Labeling | C.Rendering | C.Diagrams
        doc = QDomDocument()
        lyr.exportNamedStyle(doc, QgsReadWriteContext(), cats)
        fields = lyr.fields() if hasattr(lyr, "fields") else []
        return doc.toString(), {f.name(): server_name(f.name()) for f in fields}

    def _send_qml(self, client, lid: str, qml_fields, title: str) -> bool:
        if not qml_fields:
            return False
        try:
            client.put_qgis_style(lid, *qml_fields)
            return True
        except Exception as e:  # never fails the publish itself
            QgsMessageLog.logMessage(f"{title}: QGIS style not stored for exact rendering ({getattr(e, 'code', '')} {getattr(e, 'message', '') or e})",
                                     LOG, Qgis.MessageLevel.Warning)
            return False

    # -------------------------------------------------------------- GeoPackage file, all layers, chunked upload
    def gpkg_plan(self, path: str, taken=()) -> list[dict]:
        """Layers with geometry in the file, each with its own QGIS style (the one stored in the GeoPackage, if any)."""
        from qgis.core import QgsProviderRegistry
        plan, used = [], set(taken)
        self._gpkg_qml = {}
        try:
            subs = QgsProviderRegistry.instance().querySublayers(path)
            vec = getattr(getattr(Qgis, "LayerType", None), "Vector", 0)
            names = [d.name() for d in subs if d.type() == vec or int(d.type()) == 0]
        except Exception:
            names = []
        if not names:
            names = [os.path.splitext(os.path.basename(path))[0]]
        for n in names[:30]:
            lyr = QgsVectorLayer(f"{path}|layername={n}", n, "ogr")
            if not lyr.isValid() or not lyr.isSpatial():
                continue
            try:
                lab = lyr.labeling().settings() if lyr.labelsEnabled() and lyr.labeling() is not None and hasattr(lyr.labeling(), "settings") else None
            except Exception:
                lab = None
            style = export_style(lyr.renderer(), label_field=lab.fieldName if lab else None, label_is_expression=bool(lab and lab.isExpression),
                                 popup_fields=[(f.name(), lyr.attributeDisplayName(i)) for i, f in enumerate(lyr.fields())][:12],
                                 title_field=lab.fieldName if lab else None)
            for x in style.get("reduced", []):
                QgsMessageLog.logMessage(f"{n}: style: {x}", LOG, Qgis.MessageLevel.Info)
            name = safe_layer_name(n)
            base, k = name[:36], 2
            while name in used:
                name = f"{base}_{k}"; k += 1
            used.add(name)
            try:
                self._gpkg_qml[name] = self.layer_qml(lyr)
            except Exception:
                pass
            plan.append({"source": n, "name": name, "title": n, "style": style})
        return plan

    def on_publish_gpkg(self, path: str | None = None):
        if not self.client or self.project.currentData() is None or not self.can_publish():
            return self.say(tr("need_connect") if self.can_publish() or not self.client else tr("read_only"), Qgis.MessageLevel.Warning)
        if path is None:
            from qgis.PyQt.QtWidgets import QFileDialog
            path, _ = QFileDialog.getOpenFileName(self, tr("gpkg_pick"), "", "GeoPackage (*.gpkg)")
            if not path:
                return
        try:
            taken = {L.get("name") for L in self.client.layers(self.project.currentData())}
        except NexusError:
            taken = set()
        plan = self.gpkg_plan(path, taken)
        if not plan:
            return self.say(tr("gpkg_none"), Qgis.MessageLevel.Warning)
        pid = self.project.currentData(); client = self.client; qml = dict(self._gpkg_qml)
        self.publish_btn.setEnabled(False); self.gpkg_btn.setEnabled(False); self.progress.setVisible(True); self.progress.setRange(0, 100)

        def run(task):
            uid = client.gpkg_upload(pid, path, progress=lambda f: task.setProgress(90 * f), cancelled=task.isCanceled)
            res = client.gpkg_import(uid, plan, progress=lambda f: task.setProgress(90 + 10 * f))
            for r in res["results"]:
                if r.get("ok"):
                    self._send_qml(client, r["layer"]["id"], qml.get(r.get("name")), r.get("source") or "")
            return res

        def done(exc, res=None):
            self.publish_btn.setEnabled(True); self.gpkg_btn.setEnabled(True); self.progress.setVisible(False)
            self.last_error = exc
            if exc:
                QgsMessageLog.logMessage(f"GeoPackage publish failed: {getattr(exc, 'code', '')} {getattr(exc, 'message', '') or exc}", LOG, Qgis.MessageLevel.Warning)
                return self.say(exc.text if isinstance(exc, NexusError) else tr("fail"), Qgis.MessageLevel.Warning)
            ok = [r for r in res["results"] if r.get("ok")]
            for r in res["results"]:
                if not r.get("ok"):
                    QgsMessageLog.logMessage(f"{r.get('source')}: not published ({r.get('code')}: {r.get('message')})", LOG, Qgis.MessageLevel.Warning)
                for x in r.get("styleReduced") or []:
                    QgsMessageLog.logMessage(f"{r.get('source')}: style: {x}", LOG, Qgis.MessageLevel.Info)
            if ok:
                self.last_layer_id = ok[-1]["layer"]["id"]; self.last_urls = ok[-1]["stream"]["urls"]
                self.url.setText(self.last_urls.get("mvt") or self.last_urls.get("xyz") or "")
            msg = tr("gpkg_done", n=len(ok), m=len(res["results"]), file=os.path.basename(path))
            if len(ok) < len(res["results"]):
                msg += "\n" + tr("gpkg_failed", n=len(res["results"]) - len(ok))
            self.say(msg, Qgis.MessageLevel.Info if ok else Qgis.MessageLevel.Warning)
            self.refresh_remote()

        task = QgsTask.fromFunction(tr("gpkg_task"), run, on_finished=done)
        self._gpkg_task = task
        QgsApplication.taskManager().addTask(task)

    def on_publish(self, layers=None):
        if not self.client or self.project.currentData() is None or not self.can_publish():
            return self.say(tr("need_connect") if self.can_publish() or not self.client else tr("read_only"), Qgis.MessageLevel.Warning)
        todo = layers or self._checked()
        if not todo:
            return self.say(tr("need_layer"), Qgis.MessageLevel.Warning)
        self.publish_btn.setEnabled(False); self.progress.setVisible(True); self.progress.setRange(0, 100)

        def run(task):
            res = []
            for i, lyr in enumerate(todo):
                try:
                    res.append(self._publish_one(lyr))
                except (PrepError, NexusError) as e:   # one layer never stops the others
                    res.append({"error": e, "title": lyr.name()})
                task.setProgress(100 * (i + 1) / len(todo))
            return res

        def done(exc, res=None):
            self.publish_btn.setEnabled(True); self.progress.setVisible(False)
            self.last_error = exc
            if exc:
                QgsMessageLog.logMessage(f"publish failed: {type(exc).__name__}: {getattr(exc, 'code', '')} {getattr(exc, 'message', '') or exc}", LOG, Qgis.MessageLevel.Warning)
                return self.say(exc.text if isinstance(exc, NexusError) else tr("fail"), Qgis.MessageLevel.Warning)
            bad = [r for r in res if "error" in r]
            for r in bad:
                e = r["error"]
                QgsMessageLog.logMessage(f"{r['title']}: not published ({getattr(e, 'code', '')} {getattr(e, 'detail', '') or getattr(e, 'message', '')})",
                                         LOG, Qgis.MessageLevel.Warning)
            res = [r for r in res if "error" not in r]
            if not res:
                return self.say(self._err_text(bad[0]), Qgis.MessageLevel.Warning)
            last = res[-1]
            self.last_layer_id = last["layer"]["id"]
            self.last_urls = last["stream"]["urls"]
            self.url.setText(self.last_urls.get("mvt") or self.last_urls.get("xyz") or "")
            reduced = [x for r in res for x in (r.get("styleReduced") or [])]
            if self.scene.text().strip():
                for r in res:
                    self.client.bind(r["layer"]["id"], self.scene.text().strip())
            msg = tr("published", n=len(res))
            if bad:
                msg += "\n" + tr("some_failed", n=len(bad)) + " " + self._err_text(bad[0])
            if reduced:
                msg += "\n" + tr("reduced", n=len(reduced))
            self.say(msg)
            self.refresh_remote()

        task = QgsTask.fromFunction(tr("publish_task"), run, on_finished=done)
        QgsApplication.taskManager().addTask(task)
        self._task = task

    @staticmethod
    def _err_text(r: dict) -> str:
        e = r["error"]
        if isinstance(e, PrepError):
            return tr(e.code, name=r["title"], url=e.detail if e.code == "err_service" else "")
        return f"{r['title']}: {e.text}"

    def on_open(self):
        if not (self.client and self.last_layer_id and self.scene.text().strip()):
            return self.say(tr("need_scene"), Qgis.MessageLevel.Warning)
        r = self.client.bind(self.last_layer_id, self.scene.text().strip())
        webbrowser.open(r["openInEngine"])

    def on_open_map(self):
        webbrowser.open(self._base() + "/map-app/")

    # -------------------------------------------------------------- TwinForge Engine -> QGIS
    def refresh_remote(self):
        self.remote.clear()
        pid = self.project.currentData()
        if not (self.client and pid):
            return
        try:
            ls = self.client.layers(pid)
        except NexusError as e:
            return self.say(e.text, Qgis.MessageLevel.Warning)
        if not ls:
            it = QListWidgetItem(tr("no_remote")); it.setFlags(Qt.ItemFlag.NoItemFlags); self.remote.addItem(it); return
        for L in ls:
            kind = "Raster" if L.get("kind") == "raster" else (L.get("geometryType") or "Vector")
            it = QListWidgetItem(f"{L.get('title') or L['name']}  ({kind})")
            it.setData(Qt.ItemDataRole.UserRole, L)
            self.remote.addItem(it)

    def remote_layer(self, info: dict):
        """Build a QGIS layer for one TwinForge Engine layer from fresh signed links (valid about 1 hour)."""
        assert self.client is not None
        urls = self.client.stream_link(info["id"])["urls"]
        name = info.get("title") or info["name"]
        if info.get("kind") == "raster":
            uri = f"type=xyz&url={quote(urls['xyz'], safe=':/{}')}&zmin=0&zmax=20"
            lyr = QgsRasterLayer(uri, name, "wms")
        elif (info.get("featureCount") or 0) <= FEATURE_LIMIT and urls.get("features"):
            lyr = QgsVectorLayer(f"{urls['features']}?limit={FEATURE_LIMIT}", name, "ogr")
        else:
            from qgis.core import QgsVectorTileLayer
            lyr = QgsVectorTileLayer(f"type=xyz&url={quote(urls['mvt'], safe=':/{}')}&zmin=0&zmax=14", name)
        lyr.setCustomProperty("twinforge/remote", info["id"])
        return lyr

    def on_add_remote(self):
        items = self.remote.selectedItems()
        if not (self.client and items and items[0].data(Qt.ItemDataRole.UserRole)):
            return self.say(tr("need_connect"), Qgis.MessageLevel.Warning)
        info = items[0].data(Qt.ItemDataRole.UserRole)
        try:
            lyr = self.remote_layer(info)
        except NexusError as e:
            return self.say(e.text, Qgis.MessageLevel.Warning)
        if not lyr.isValid():
            return self.say(tr("add_failed"), Qgis.MessageLevel.Warning)
        QgsProject.instance().addMapLayer(lyr)
        self.say(tr("added", name=lyr.name()))

    # -------------------------------------------------------------- auto sync
    def _sync_tick(self):
        if not (self.autosync.isChecked() and self.client and self._dirty):
            return
        layers = [QgsProject.instance().mapLayer(i) for i in list(self._dirty)]
        self._dirty.clear()
        self.on_publish([l for l in layers if l])

    def shutdown(self):
        self.timer.stop()
