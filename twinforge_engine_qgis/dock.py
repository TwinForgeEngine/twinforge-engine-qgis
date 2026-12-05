"""Dock widget "TwinForge Engine": token -> project -> publish QGIS layers, or add TwinForge Engine layers to QGIS."""
from __future__ import annotations

import os
import tempfile
import traceback
import webbrowser
from urllib.parse import quote

from qgis.core import (Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCoordinateTransformContext,
                       QgsMapLayer, QgsMessageLog, QgsProject, QgsRasterLayer, QgsTask, QgsVectorLayer)
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import (QApplication, QCheckBox, QComboBox, QDockWidget, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                                 QListWidget, QListWidgetItem, QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from . import keystore
from .core.client import DEFAULT_BASE, NexusClient, NexusError, safe_layer_name
from .core import publisher
from .core.prepare import PrepError, kind as layer_kind
from .core.qml_fix import fix_qml
from .core.style_export import export_style
from .i18n import tr

PRIMARY = ("QPushButton{background:#2BB59A;color:#04201A;border:0;border-radius:6px;padding:7px 12px;font-weight:600}"
           "QPushButton:disabled{background:#7FBFB1}")
SECONDARY = "QPushButton{background:transparent;border:1px solid #6E8F88;border-radius:6px;padding:6px 10px}"
SOON = "color:#6B7C78"
HEAD = "font-weight:600;margin-top:6px"
LOG = "TwinForge Engine"
FEATURE_LIMIT = 5000   # server cap of the signed features endpoint



raster_fallback = publisher.raster_fallback


def _safe(fn, dock):
    """Qt slot wrapper: an unexpected error is logged with its traceback and shown as one line, never as a Python error dialog."""
    def wrapped(*a):
        try:
            return fn(*a)
        except NexusError as e:
            try:
                dock.say(e.text, Qgis.MessageLevel.Warning)
            except Exception:
                pass
        except Exception as e:
            QgsMessageLog.logMessage(f"{type(e).__name__}: {e}\n{traceback.format_exc()}", LOG, Qgis.MessageLevel.Critical)
            try:
                dock.say(tr("fail"), Qgis.MessageLevel.Warning)
            except Exception:
                pass
    return wrapped


class PublishTask(QgsTask):
    """Publishes prepared layers in the background. One layer never stops the others; nothing here raises."""

    def __init__(self, desc, client, pid, jobs, scene, on_done):
        super().__init__(desc, QgsTask.Flag.CanCancel)
        self.client, self.pid, self.jobs, self.scene, self.on_done = client, pid, jobs, scene, on_done
        self.results: list[dict] = []
        self.exc: Exception | None = None

    def run(self):  # worker thread
        try:
            n = max(1, len(self.jobs))
            for i, job in enumerate(self.jobs):
                if self.isCanceled():
                    self.results.append({"error": PrepError("err_cancelled"), "title": job.title}); continue
                fb = publisher.Feedback(lambda f, i=i: self.setProgress(100.0 * (i + f) / n), self.isCanceled)
                try:
                    r = publisher.run(self.client, self.pid, job, fb)
                    if self.scene:
                        try:
                            self.client.bind(r["layer"]["id"], self.scene)
                        except NexusError as e:
                            r.setdefault("notes", []).append(f"Not added to scene {self.scene}: {e.code}")
                    self.results.append(r)
                except (PrepError, NexusError) as e:
                    if isinstance(e, NexusError) and e.code == "cancelled":
                        e = PrepError("err_cancelled")
                    self.results.append({"error": e, "title": job.title})
                finally:
                    job.layer = None; job.renderer = None     # clones are freed in this thread
            return True
        except Exception as e:  # pragma: no cover - last resort
            self.exc = e
            QgsMessageLog.logMessage(f"publish task: {type(e).__name__}: {e}\n{traceback.format_exc()}", LOG, Qgis.MessageLevel.Critical)
            return False

    def finished(self, ok):  # main thread
        try:
            self.on_done(self)
        except Exception as e:
            QgsMessageLog.logMessage(f"publish finished: {type(e).__name__}: {e}", LOG, Qgis.MessageLevel.Critical)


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
        self.cancel_btn = QPushButton(tr("cancel")); self.cancel_btn.setStyleSheet(SECONDARY); self.cancel_btn.setVisible(False)
        v.addWidget(self.publish_btn); v.addWidget(self.gpkg_btn); v.addWidget(self.progress); v.addWidget(self.cancel_btn)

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

        self.connect_btn.clicked.connect(_safe(self.on_connect, self))
        self.forget_btn.clicked.connect(_safe(self.on_forget, self))
        self.publish_btn.clicked.connect(_safe(lambda: self.on_publish(), self))
        self.gpkg_btn.clicked.connect(_safe(lambda: self.on_publish_gpkg(), self))
        self.cancel_btn.clicked.connect(_safe(self.on_cancel, self))
        self.copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.url.text()))
        self.open_btn.clicked.connect(_safe(self.on_open, self))
        self.map_btn.clicked.connect(_safe(self.on_open_map, self))
        self.refresh_btn.clicked.connect(_safe(self.refresh_remote, self))
        self.add_btn.clicked.connect(_safe(self.on_add_remote, self))
        self.project.currentIndexChanged.connect(_safe(lambda *_: self.refresh_remote(), self))
        self.layers.itemSelectionChanged.connect(_safe(self._fill_fields, self))
        QgsProject.instance().layersAdded.connect(_safe(lambda *_: self.refresh_layers(), self))
        QgsProject.instance().layersRemoved.connect(_safe(lambda *_: self.refresh_layers(), self))
        self.timer = QTimer(self); self.timer.setInterval(60_000); self.timer.timeout.connect(_safe(self._sync_tick, self)); self.timer.start()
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

    def _publish_one(self, lyr) -> dict:
        """Synchronous publish of one layer (scripts and tests); the panel uses PublishTask."""
        assert self.client is not None
        return publisher.run(self.client, self.project.currentData(), publisher.prepare(lyr, self.extrude.currentData() or None),
                             publisher.Feedback())

    @staticmethod
    def layer_qml(lyr) -> tuple[str, dict[str, str]]:
        """QML of the layer's symbology and labels, plus QGIS field name -> TwinForge Engine column name."""
        return publisher.layer_qml(lyr)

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
                q, fm = self.layer_qml(lyr)
                self._gpkg_qml[name] = (fix_qml(q, lyr, lambda m, n=n: QgsMessageLog.logMessage(f"{n}: style: {m}", LOG, Qgis.MessageLevel.Info)), fm)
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
        if self._task_running():
            return self.say(tr("busy"), Qgis.MessageLevel.Warning)
        plan = self.gpkg_plan(path, taken)
        if not plan:
            return self.say(tr("gpkg_none"), Qgis.MessageLevel.Warning)
        pid = self.project.currentData(); client = self.client; qml = dict(self._gpkg_qml)
        self._busy(True)

        def run(task):
            uid = client.gpkg_upload(pid, path, progress=lambda f: task.setProgress(90 * f), cancelled=task.isCanceled)
            res = client.gpkg_import(uid, plan, progress=lambda f: task.setProgress(90 + 10 * f))
            for r in res["results"]:
                if r.get("ok"):
                    self._send_qml(client, r["layer"]["id"], qml.get(r.get("name")), r.get("source") or "")
            return res

        def done(exc, res=None):
            self._busy(False)
            self.last_error = exc
            if isinstance(exc, NexusError) and exc.code == "cancelled":
                return self.say(tr("cancelled"), Qgis.MessageLevel.Warning)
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

        task = QgsTask.fromFunction(tr("gpkg_task"), run, on_finished=_safe(done, self))
        self._gpkg_task = task
        QgsApplication.taskManager().addTask(task)
        task.progressChanged.connect(lambda v: self.progress.setValue(int(v)))

    def on_publish(self, layers=None):
        if not self.client or self.project.currentData() is None or not self.can_publish():
            return self.say(tr("need_connect") if self.can_publish() or not self.client else tr("read_only"), Qgis.MessageLevel.Warning)
        if self._task_running():
            return self.say(tr("busy"), Qgis.MessageLevel.Warning)
        todo = layers or self._checked()
        if not todo:
            return self.say(tr("need_layer"), Qgis.MessageLevel.Warning)
        # main thread, fast: styles read and layers cloned, so the background task never touches the project
        extr = self.extrude.currentData() or None
        jobs = [publisher.prepare(lyr, extr) for lyr in todo]
        self._busy(True)
        task = PublishTask(tr("publish_task"), self.client, self.project.currentData(), jobs, self.scene.text().strip(), self._published)
        self._task = task
        QgsApplication.taskManager().addTask(task)
        task.progressChanged.connect(lambda v: self.progress.setValue(int(v)))

    def _task_running(self) -> bool:
        for t in (getattr(self, "_task", None), getattr(self, "_gpkg_task", None)):
            try:
                if t is not None and t.status() in (QgsTask.TaskStatus.Queued, QgsTask.TaskStatus.Running, QgsTask.TaskStatus.OnHold):
                    return True
            except RuntimeError:   # task object already deleted by QGIS
                pass
        return False

    def _busy(self, on: bool):
        self.publish_btn.setEnabled(not on and self.can_publish()); self.gpkg_btn.setEnabled(not on)
        self.progress.setVisible(on); self.progress.setRange(0, 100); self.progress.setValue(0)
        self.cancel_btn.setVisible(on)

    def on_cancel(self):
        for t in (getattr(self, "_task", None), getattr(self, "_gpkg_task", None)):
            try:
                if t is not None:
                    t.cancel()
            except RuntimeError:
                pass
        self.say(tr("cancelling"))

    def _published(self, task: "PublishTask"):
        """Main thread, after the task. Never raises."""
        try:
            self._busy(False)
            self.last_error = task.exc
            if task.exc is not None:
                QgsMessageLog.logMessage(f"publish failed: {type(task.exc).__name__}: {task.exc}", LOG, Qgis.MessageLevel.Warning)
                return self.say(tr("fail"), Qgis.MessageLevel.Warning)
            res = task.results
            bad = [r for r in res if "error" in r]
            cancelled = [r for r in bad if getattr(r["error"], "code", "") in ("err_cancelled", "cancelled")]
            for r in bad:
                e = r["error"]
                QgsMessageLog.logMessage(f"{r['title']}: not published ({getattr(e, 'code', '')} {getattr(e, 'detail', '') or getattr(e, 'message', '')})",
                                         LOG, Qgis.MessageLevel.Warning)
            ok = [r for r in res if "error" not in r]
            for r in ok:
                for x in r.get("notes") or []:
                    QgsMessageLog.logMessage(f"{r.get('layer', {}).get('title') or r.get('layer', {}).get('name', '')}: style: {x}", LOG, Qgis.MessageLevel.Info)
            if not ok:
                if cancelled and len(cancelled) == len(bad):
                    return self.say(tr("cancelled"), Qgis.MessageLevel.Warning)
                return self.say(self._err_text(bad[0]), Qgis.MessageLevel.Warning)
            last = ok[-1]
            self.last_layer_id = last["layer"]["id"]
            self.last_urls = (last.get("stream") or {}).get("urls") or {}
            self.url.setText(self.last_urls.get("mvt") or self.last_urls.get("xyz") or "")
            msg = tr("published", n=len(ok))
            if bad:
                msg += "\n" + tr("some_failed", n=len(bad)) + " " + self._err_text(bad[0])
            notes = sum(len(r.get("notes") or []) for r in ok)
            if notes:
                msg += "\n" + tr("reduced", n=notes)
            self.say(msg)
            self.refresh_remote()
        except Exception as e:
            QgsMessageLog.logMessage(f"after publish: {type(e).__name__}: {e}\n{traceback.format_exc()}", LOG, Qgis.MessageLevel.Critical)
            self.say(tr("fail"), Qgis.MessageLevel.Warning)

    @staticmethod
    def _err_text(r: dict) -> str:
        e = r["error"]
        if isinstance(e, PrepError):
            return tr(e.code, name=r["title"], url=e.detail if e.code == "err_service" else "")
        if isinstance(e, NexusError):
            return f"{r['title']}: {e.text}"
        return f"{r['title']}: {tr('fail')}"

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
        if not (self.autosync.isChecked() and self.client and self._dirty) or self._task_running():
            return
        layers = [QgsProject.instance().mapLayer(i) for i in list(self._dirty)]
        self._dirty.clear()
        self.on_publish([l for l in layers if l])

    def shutdown(self):
        self.timer.stop()
        for t in (getattr(self, "_task", None), getattr(self, "_gpkg_task", None)):
            try:
                if t is not None:
                    t.cancel()
            except RuntimeError:
                pass
