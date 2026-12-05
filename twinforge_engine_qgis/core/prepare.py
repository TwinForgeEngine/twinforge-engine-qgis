"""Turns any QGIS layer into something TwinForge Engine stores, on the user's computer, before upload.

vector      any QgsVectorLayer (every OGR format, PostGIS, WFS, delimited text, memory, virtual, scratch): read through
            QGIS itself and written as EPSG:4326 GeoJSON, so the source format and CRS do not matter.
raster      any raster the GDAL provider opens (GeoTIFF, JPEG2000, ECW/MrSID if installed, IMG, ASC, NetCDF/HDF bands,
            VRT, PNG/JPG with a world file, paletted, multiband): Cloud Optimized GeoTIFF; CRSs without a standard code
            are warped to EPSG:4326 first.
image       everything else that draws on a map (mesh, point cloud, vector tiles, rasters from other providers): the
            layer is drawn with its own QGIS style into an RGBA GeoTIFF (EPSG:3857), then a COG.
service     WMS, WMTS, XYZ and ArcGIS layers: already a web service; added in TwinForge Map by URL."""
from __future__ import annotations

import math
import os
import tempfile

from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsCoordinateTransformContext, QgsMapLayer,
                       QgsMapRendererSequentialJob, QgsMapSettings, QgsProject, QgsRasterLayer, QgsRectangle, QgsVectorFileWriter,
                       QgsVectorLayer)

SERVICE_PROVIDERS = {"wms", "wcs", "arcgismapserver", "arcgisfeatureserver", "xyzvectortiles", "arcgisvectortileservice"}
MAX_GEOJSON = 48 * 1024 * 1024
IMAGE_MAX_PX = 4096
WEB = 20037508.342789244


class PrepError(Exception):
    """code is an i18n key; detail goes to the QGIS log only."""
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def kind(lyr: QgsMapLayer) -> str:
    t = lyr.type()
    LT = Qgis.LayerType
    if t == LT.Vector:
        return "vector"
    prov = (lyr.providerType() or "").lower()
    if prov in SERVICE_PROVIDERS or (t == LT.VectorTile and "http" in (lyr.source() or "").lower()):
        return "service"
    if t == LT.Raster and prov == "gdal":
        return "raster"
    if t in (LT.Raster, LT.Mesh, LT.PointCloud, LT.VectorTile):
        return "image"
    return "unsupported"


def service_url(lyr: QgsMapLayer) -> str:
    for part in (lyr.source() or "").split("&"):
        if part.startswith("url="):
            return part[4:]
    return lyr.source() or ""


# ------------------------------------------------------------------ vector
def vector_file(lyr: QgsVectorLayer, driver: str = "GeoJSON", feedback=None, layer_name: str = "layer") -> str:
    """Writes the layer as EPSG:4326 GeoJSON or GeoPackage; returns the path. Can run in a QgsTask on a clone of the layer."""
    if not lyr.isValid():
        raise PrepError("err_unreadable", lyr.source())
    if not lyr.isSpatial():
        raise PrepError("err_no_geometry")
    if not lyr.crs().isValid():
        raise PrepError("err_no_crs")
    ext = ".geojson" if driver == "GeoJSON" else ".gpkg"
    out = os.path.join(tempfile.mkdtemp(prefix="tf_pub_"), "layer" + ext)
    opt = QgsVectorFileWriter.SaveVectorOptions()
    opt.driverName = driver; opt.fileEncoding = "UTF-8"
    if driver == "GeoJSON":
        opt.layerOptions = ["RFC7946=YES", "COORDINATE_PRECISION=7", "WRITE_NAME=NO"]
    else:
        opt.layerName = layer_name
    opt.ct = QgsCoordinateTransform(lyr.crs(), QgsCoordinateReferenceSystem("EPSG:4326"), QgsCoordinateTransformContext())
    if feedback is not None:
        try:
            opt.feedback = feedback
        except Exception:
            pass
    res = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, out, QgsCoordinateTransformContext(), opt)
    code = res[0] if isinstance(res, tuple) else res
    if feedback is not None and feedback.isCanceled():
        raise PrepError("err_cancelled")
    if code != QgsVectorFileWriter.WriterError.NoError or not os.path.exists(out):
        raise PrepError("err_unreadable", str(res[1] if isinstance(res, tuple) and len(res) > 1 else res))
    return out


def vector_geojson(lyr: QgsVectorLayer) -> bytes:
    if not lyr.isValid():
        raise PrepError("err_unreadable", lyr.source())
    if not lyr.isSpatial():
        raise PrepError("err_no_geometry")
    out = os.path.join(tempfile.mkdtemp(prefix="tf_pub_"), "layer.geojson")
    opt = QgsVectorFileWriter.SaveVectorOptions()
    opt.driverName = "GeoJSON"; opt.fileEncoding = "UTF-8"
    opt.layerOptions = ["RFC7946=YES", "COORDINATE_PRECISION=7"]
    if not lyr.crs().isValid():
        raise PrepError("err_no_crs")
    opt.ct = QgsCoordinateTransform(lyr.crs(), QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance())
    res = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, out, QgsCoordinateTransformContext(), opt)
    code = res[0] if isinstance(res, tuple) else res
    if code != QgsVectorFileWriter.WriterError.NoError or not os.path.exists(out):
        raise PrepError("err_unreadable", str(res[1] if isinstance(res, tuple) and len(res) > 1 else res))
    if os.path.getsize(out) > MAX_GEOJSON:
        raise PrepError("err_too_big", f"{os.path.getsize(out) // (1024 * 1024)} MB as GeoJSON")
    with open(out, "rb") as fh:
        return fh.read()


# ------------------------------------------------------------------ raster (GDAL)
def _std_crs(crs: QgsCoordinateReferenceSystem) -> bool:
    a = crs.authid() or ""
    return crs.isValid() and a.split(":")[0] in ("EPSG", "ESRI", "IAU_2015", "OGC")


def gdal_source(lyr: QgsRasterLayer) -> str:
    src = lyr.source() or ""
    return src.split("|")[0] if "|" in src and not src.upper().startswith(("NETCDF:", "HDF")) else src


def overview_resampling(lyr: QgsRasterLayer) -> str:
    """Overviews built the way QGIS draws the layer when zoomed out: class rasters (paletted, exact colours) and
    QGIS's default nearest neighbour keep pixel values; bilinear / cubic zoomed-out resampling averages."""
    try:
        r = lyr.renderer()
        if r is not None and r.type() == "paletted":
            return "NEAREST"
        if r is not None and r.type() == "singlebandpseudocolor":
            fn = r.shader().rasterShaderFunction()
            if int(fn.colorRampType()) == 2:    # Exact
                return "NEAREST"
        rf = lyr.resampleFilter()
        if rf is not None and rf.zoomedOutResampler() is not None:
            return "AVERAGE"
    except Exception:
        pass
    return "NEAREST"


def raster_cog(lyr: QgsRasterLayer) -> str:
    return raster_cog_from(gdal_source(lyr), lyr.isValid(), lyr.crs().isValid(), _std_crs(lyr.crs()), lyr.crs().authid(),
                           lyr.crs().toWkt(), overview_resampling(lyr))


def raster_cog_from(src: str, valid: bool, crs_valid: bool, std: bool, authid: str, wkt: str, resampling: str = "AVERAGE",
                    callback=None) -> str:
    """Thread-safe: works on the file path and plain values captured from the layer on the main thread."""
    from osgeo import gdal
    from .cog import is_cog, to_cog
    gdal.UseExceptions()
    if not valid:
        raise PrepError("err_unreadable", src)
    if not crs_valid:
        raise PrepError("err_no_crs")
    try:
        ds = gdal.Open(src)
    except Exception as e:
        raise PrepError("err_unreadable", str(e))
    if ds is None:
        raise PrepError("err_unreadable", src)
    no_srs = not (ds.GetProjection() or ds.GetGCPProjection())   # e.g. PNG/JPG + world file: the CRS set in QGIS is used
    ds = None
    if no_srs or not std:   # custom or unnamed CRS: warp to EPSG:4326 so every renderer reads it
        work = os.path.join(tempfile.mkdtemp(prefix="tf_warp_"), "src.tif")
        try:
            gdal.Warp(work, src, format="GTiff", dstSRS="EPSG:4326" if not std else authid, srcSRS=wkt,
                      resampleAlg="near" if resampling == "NEAREST" else "bilinear",
                      creationOptions=["TILED=YES", "COMPRESS=DEFLATE", "BIGTIFF=IF_SAFER"], multithread=True)
            return to_cog(work, resampling=resampling, callback=callback)
        except Exception as e:
            raise PrepError("err_unreadable", str(e))
    try:
        if os.path.isfile(src) and is_cog(src) and resampling != "NEAREST":
            return src
        return to_cog(src, resampling=resampling, callback=callback)
    except Exception as e:
        raise PrepError("err_unreadable", str(e))


# ------------------------------------------------------------------ any other layer: drawn with its QGIS style
def _extent_3857(lyr: QgsMapLayer) -> QgsRectangle:
    ext = lyr.extent()
    if ext.isEmpty() or not math.isfinite(ext.width()):
        raise PrepError("err_no_extent")
    ct = QgsCoordinateTransform(lyr.crs(), QgsCoordinateReferenceSystem("EPSG:3857"), QgsProject.instance())
    try:
        r = ct.transformBoundingBox(ext)
    except Exception as e:
        raise PrepError("err_no_crs", str(e))
    r = QgsRectangle(max(r.xMinimum(), -WEB), max(r.yMinimum(), -WEB), min(r.xMaximum(), WEB), min(r.yMaximum(), WEB))
    if r.isEmpty():
        raise PrepError("err_no_extent")
    return r


def image_cog(lyr: QgsMapLayer, max_px: int = IMAGE_MAX_PX, min_pixel_m: float = 0.1) -> str:
    """Draw the layer with its own style (as QGIS shows it) into an RGBA GeoTIFF in EPSG:3857, then a COG."""
    from osgeo import gdal, osr
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor, QImage
    from .cog import to_cog
    gdal.UseExceptions()
    if not lyr.isValid():
        raise PrepError("err_unreadable", lyr.source())
    if not lyr.crs().isValid():
        raise PrepError("err_no_crs")
    r = _extent_3857(lyr)
    px = max(r.width(), r.height()) / max_px
    if lyr.type() == Qgis.LayerType.Raster:
        try:   # no finer than the source pixels
            sx = lyr.rasterUnitsPerPixelX()
            if sx > 0:
                k = QgsCoordinateTransform(lyr.crs(), QgsCoordinateReferenceSystem("EPSG:3857"), QgsProject.instance())
                c = lyr.extent().center(); p1 = k.transform(c); p2 = k.transform(c.x() + sx, c.y())
                px = max(px, abs(p2.x() - p1.x()))
        except Exception:
            pass
    px = max(px, min_pixel_m)
    w, h = max(1, int(math.ceil(r.width() / px))), max(1, int(math.ceil(r.height() / px)))
    r = QgsRectangle(r.xMinimum(), r.yMaximum() - h * px, r.xMinimum() + w * px, r.yMaximum())
    ms = QgsMapSettings(); ms.setLayers([lyr]); ms.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
    ms.setExtent(r); ms.setOutputSize(QSize(w, h)); ms.setOutputDpi(96); ms.setBackgroundColor(QColor(0, 0, 0, 0))
    ms.setTransformContext(QgsProject.instance().transformContext())
    try:
        ms.setFlag(Qgis.MapSettingsFlag.Antialiasing, True)
    except Exception:
        pass
    job = QgsMapRendererSequentialJob(ms); job.start(); job.waitForFinished()
    img = job.renderedImage().convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = img.constBits()
    try:
        ptr.setsize(img.sizeInBytes())
    except AttributeError:
        pass
    buf = bytes(ptr)[: h * img.bytesPerLine()]
    if buf[3::4].count(0) == len(buf[3::4]):
        raise PrepError("err_empty_image")
    out = os.path.join(tempfile.mkdtemp(prefix="tf_img_"), "layer.tif")
    ds = gdal.GetDriverByName("GTiff").Create(out, w, h, 4, gdal.GDT_Byte, ["TILED=YES", "COMPRESS=DEFLATE", "PHOTOMETRIC=RGB", "ALPHA=YES"])
    ds.SetGeoTransform((r.xMinimum(), px, 0, r.yMaximum(), 0, -px))
    s = osr.SpatialReference(); s.ImportFromEPSG(3857); ds.SetProjection(s.ExportToWkt())
    ds.WriteRaster(0, 0, w, h, buf, w, h, gdal.GDT_Byte, [1, 2, 3, 4], buf_pixel_space=4, buf_line_space=img.bytesPerLine(), buf_band_space=1)
    ds.GetRasterBand(4).SetColorInterpretation(gdal.GCI_AlphaBand)
    ds = None
    return to_cog(out)
