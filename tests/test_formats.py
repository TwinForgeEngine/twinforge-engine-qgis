"""Every layer kind and file format the panel publishes: each one becomes EPSG:4326 GeoJSON, a COG, or a styled image."""
import json, os, struct, sys, zipfile
from pathlib import Path
import pytest
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1])); sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_styles as T  # noqa: E402,F401  (QGIS app)
from osgeo import gdal, ogr, osr  # noqa: E402
from qgis.core import (QgsMeshLayer, QgsPointCloudLayer, QgsProject, QgsRasterLayer, QgsVectorLayer, QgsCoordinateReferenceSystem)  # noqa: E402
from twinforge_engine_qgis.core import prepare as P  # noqa: E402
gdal.UseExceptions(); ogr.UseExceptions()
LON, LAT = 100.52, 13.74   # Bangkok


def _src(tmp, driver, name, srs=4326, opts=None, lco=None):
    d = ogr.GetDriverByName(driver)
    if d is None:
        pytest.skip(f"no OGR driver {driver}")
    path = str(tmp / name)
    ds = d.CreateDataSource(path, options=opts or [])
    s = osr.SpatialReference(); s.ImportFromEPSG(srs); s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    L = ds.CreateLayer("roads", s, ogr.wkbLineString, options=lco or [])
    try:
        L.CreateField(ogr.FieldDefn("name", ogr.OFTString))
    except RuntimeError:
        pass   # DXF has fixed fields
    ct = osr.CoordinateTransformation(_wgs(), s)
    for i in range(3):
        f = ogr.Feature(L.GetLayerDefn())
        if L.GetLayerDefn().GetFieldIndex("name") >= 0:
            f.SetField("name", f"r{i}")
        g = ogr.CreateGeometryFromWkt(f"LINESTRING ({LON + i * 0.01} {LAT}, {LON + i * 0.01 + 0.005} {LAT + 0.005})"); g.Transform(ct)
        f.SetGeometry(g); L.CreateFeature(f)
    ds = None
    return path


def _wgs():
    s = osr.SpatialReference(); s.ImportFromEPSG(4326); s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER); return s


def _check_fc(raw, n=3):
    fc = json.loads(raw)
    assert len(fc["features"]) == n
    c = fc["features"][0]["geometry"]["coordinates"]
    while isinstance(c[0], list):
        c = c[0]
    x, y = c[:2]
    assert abs(x - LON) < 0.05 and abs(y - LAT) < 0.05, (x, y)


VEC = [("ESRI Shapefile", "a.shp", 32647, None), ("GPKG", "a.gpkg", 3857, None), ("GeoJSON", "a.geojson", 4326, None),
       ("KML", "a.kml", 4326, None), ("GML", "a.gml", 4326, None), ("FlatGeobuf", "a.fgb", 32647, None),
       ("Parquet", "a.parquet", 4326, None), ("MapInfo File", "a.tab", 32647, None), ("MapInfo File", "a.mif", 4326, ["FORMAT=MIF"]),
       ("SQLite", "a.sqlite", 4326, ["SPATIALITE=YES"]), ("DXF", "a.dxf", 4326, None), ("OpenFileGDB", "a.gdb", 32647, None),
       ("CSV", "a.csv", 4326, None)]


@pytest.mark.parametrize("driver,name,srs,opts", VEC, ids=[v[1] for v in VEC])
def test_vector_files(tmp_path, driver, name, srs, opts):
    lco = ["GEOMETRY=AS_WKT"] if driver == "CSV" else None
    path = _src(tmp_path, driver, name, srs, opts, lco)
    lyr = QgsVectorLayer(path, "roads", "ogr")
    if driver == "DXF":
        lyr.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    if driver == "CSV":
        lyr = QgsVectorLayer(f"file://{path}?type=csv&wktField=WKT&crs=EPSG:4326", "roads", "delimitedtext")
    assert lyr.isValid(), name
    assert P.kind(lyr) == "vector"
    _check_fc(P.vector_geojson(lyr))


def test_kmz_xlsx_csv_xy_memory_virtual(tmp_path):
    kml = _src(tmp_path, "KML", "doc.kml"); kmz = tmp_path / "a.kmz"
    with zipfile.ZipFile(kmz, "w") as z:
        z.write(kml, "doc.kml")
    _check_fc(P.vector_geojson(QgsVectorLayer(f"/vsizip/{kmz}/doc.kml", "k", "ogr")))
    csv = tmp_path / "pts.csv"; csv.write_text("id,lon,lat\n1,100.52,13.74\n2,100.53,13.75\n")
    pts = QgsVectorLayer(f"file://{csv}?type=csv&xField=lon&yField=lat&crs=EPSG:4326", "pts", "delimitedtext")
    assert len(json.loads(P.vector_geojson(pts))["features"]) == 2
    if ogr.GetDriverByName("XLSX"):
        ds = ogr.GetDriverByName("XLSX").CreateDataSource(str(tmp_path / "t.xlsx")); L = ds.CreateLayer("s", geom_type=ogr.wkbNone)
        for f in ("lon", "lat"):
            L.CreateField(ogr.FieldDefn(f, ogr.OFTReal))
        ft = ogr.Feature(L.GetLayerDefn()); ft.SetField("lon", 100.5); ft.SetField("lat", 13.7); L.CreateFeature(ft); ds = None
        sheet = QgsVectorLayer(str(tmp_path / "t.xlsx"), "sheet", "ogr")
        with pytest.raises(P.PrepError) as e:
            P.vector_geojson(sheet)
        assert e.value.code == "err_no_geometry"
    mem = QgsVectorLayer("Point?crs=EPSG:32647&field=a:integer", "scratch", "memory")
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY
    f = QgsFeature(mem.fields()); f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(663000, 1520000))); f.setAttributes([1])
    mem.dataProvider().addFeatures([f]); QgsProject.instance().addMapLayer(mem)
    fc = json.loads(P.vector_geojson(mem)); x, y = fc["features"][0]["geometry"]["coordinates"]
    assert 100 < x < 101 and 13 < y < 14
    virt = QgsVectorLayer(f"?query=SELECT * FROM \"{mem.id()}\"", "virt", "virtual")
    assert virt.isValid() and len(json.loads(P.vector_geojson(virt))["features"]) == 1
    QgsProject.instance().removeMapLayer(mem.id())


def _raster(path, driver="GTiff", bands=1, epsg=4326, dtype=gdal.GDT_Int16, palette=False, wkt=None, opts=None):
    mem = gdal.GetDriverByName("MEM").Create("", 64, 64, bands, dtype)
    if epsg == 32647:
        mem.SetGeoTransform((663000, 30, 0, 1522000, 0, -30))
    else:
        mem.SetGeoTransform((100.5, 0.001, 0, 13.76, 0, -0.001))
    s = osr.SpatialReference()
    if wkt:
        s.ImportFromWkt(wkt)
    else:
        s.ImportFromEPSG(epsg)
    mem.SetProjection(s.ExportToWkt())
    for b in range(bands):
        mem.GetRasterBand(b + 1).Fill(10 + 40 * b)
    if palette:
        ct = gdal.ColorTable(); ct.SetColorEntry(10, (200, 30, 30, 255)); mem.GetRasterBand(1).SetRasterColorTable(ct)
    d = gdal.GetDriverByName(driver)
    if d is None:
        pytest.skip(f"no GDAL driver {driver}")
    d.CreateCopy(str(path), mem, options=opts or [])
    return str(path)


CUSTOM = ('PROJCS["Custom TM",GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0],'
          'UNIT["degree",0.0174532925199433]],PROJECTION["Transverse_Mercator"],PARAMETER["latitude_of_origin",0],'
          'PARAMETER["central_meridian",100.3],PARAMETER["scale_factor",0.9999],PARAMETER["false_easting",500000],'
          'PARAMETER["false_northing",0],UNIT["metre",1]]')
RAS = [("dem.tif", dict()), ("dem_4979.tif", dict(epsg=4979)), ("utm.tif", dict(epsg=32647)), ("img.img", dict(driver="HFA")),
       ("dem.asc", dict(driver="AAIGrid")), ("ortho.jp2", dict(driver="JP2OpenJPEG", bands=3, dtype=gdal.GDT_Byte)),
       ("rgba.tif", dict(bands=4, dtype=gdal.GDT_Byte)), ("pal.tif", dict(dtype=gdal.GDT_Byte, palette=True)),
       ("dem.nc", dict(driver="netCDF")), ("pic.png", dict(driver="PNG", bands=3, dtype=gdal.GDT_Byte, opts=["WORLDFILE=YES"])),
       ("custom.tif", dict(wkt=CUSTOM, epsg=32647))]


@pytest.mark.parametrize("name,kw", RAS, ids=[r[0] for r in RAS])
def test_raster_files(tmp_path, name, kw):
    path = _raster(tmp_path / name, **kw)
    lyr = QgsRasterLayer(path, "r", "gdal"); assert lyr.isValid(), name
    if name.endswith(".png"):   # world file only: the CRS comes from QGIS, as when the user sets it
        lyr.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    lyr = QgsRasterLayer(path, "r", "gdal"); assert lyr.isValid(), name
    assert P.kind(lyr) == "raster"
    cog = P.raster_cog(lyr)
    ds = gdal.Open(cog)
    assert (ds.GetMetadata("IMAGE_STRUCTURE") or {}).get("LAYOUT") == "COG"
    if name in ("custom.tif", "pic.png"):
        assert osr.SpatialReference(ds.GetProjection()).GetAuthorityCode(None) == "4326"


def test_vrt_and_netcdf_subdataset(tmp_path):
    a = _raster(tmp_path / "a.tif")
    gdal.BuildVRT(str(tmp_path / "m.vrt"), [a])
    assert P.raster_cog(QgsRasterLayer(str(tmp_path / "m.vrt"), "v", "gdal"))
    if gdal.GetDriverByName("netCDF"):
        nc = _raster(tmp_path / "b.nc", driver="netCDF")
        lyr = QgsRasterLayer(f'NETCDF:"{nc}":Band1', "nc", "gdal")
        assert lyr.isValid() and P.raster_cog(lyr)


def test_services_are_routed_to_the_map():
    w = QgsRasterLayer("crs=EPSG:3857&format=image/png&layers=a&styles=&url=https://example.com/wms", "w", "wms")
    assert P.kind(w) == "service" and P.service_url(w) == "https://example.com/wms"
    x = QgsRasterLayer("type=xyz&url=https://tile.example.com/{z}/{x}/{y}.png", "x", "wms")
    assert P.kind(x) == "service"


def test_mesh_is_drawn_with_its_style(tmp_path):
    m = tmp_path / "m.2dm"
    lines = ["MESH2D"]
    k = 1
    for j in range(5):
        for i in range(5):
            lines.append(f"ND {k} {100.5 + i * 0.005} {13.7 + j * 0.005} {i * 3 + j}"); k += 1
    e = 1
    for j in range(4):
        for i in range(4):
            n = j * 5 + i + 1; lines.append(f"E4Q {e} {n} {n + 1} {n + 6} {n + 5} 1"); e += 1
    m.write_text("\n".join(lines) + "\n")
    lyr = QgsMeshLayer(str(m), "mesh", "mdal")
    if not lyr.isValid():
        pytest.skip("mdal cannot read 2dm here")
    lyr.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    s = lyr.rendererSettings(); s.setActiveScalarDatasetGroup(0); lyr.setRendererSettings(s)
    assert P.kind(lyr) == "image"
    ds = gdal.Open(P.image_cog(lyr, max_px=256))
    assert ds.RasterCount == 4 and ds.GetRasterBand(4).Checksum() != 0


def _las(path, n=400):
    """Minimal LAS 1.2, point format 0, EPSG:32647 coordinates near Bangkok (no VLR: CRS set in QGIS)."""
    pts = [(663000 + (i % 20) * 5, 1520000 + (i // 20) * 5, (i % 7) * 2) for i in range(n)]
    sc = 0.01; xs = [p[0] for p in pts]; ys = [p[1] for p in pts]; zs = [p[2] for p in pts]
    hdr = bytearray(227)
    struct.pack_into("<4sHHI2s2s8sBB32s32sHHHIIBHI5I3d3d6d", hdr, 0, b"LASF", 0, 0, 0, b"\0\0", b"\0\0", b"\0" * 8, 1, 2,
                     b"TwinForge".ljust(32, b"\0"), b"test".ljust(32, b"\0"), 1, 2026, 227, 227, 0, 0, 20, n, n, 0, 0, 0, 0,
                     sc, sc, sc, 0.0, 0.0, 0.0, max(xs), min(xs), max(ys), min(ys), max(zs), min(zs))
    body = b"".join(struct.pack("<iiiHBBbBH", int(x / sc), int(y / sc), int(z / sc), 100, 0, 2, 0, 0, 0) for x, y, z in pts)
    path.write_bytes(bytes(hdr) + body)


def test_point_cloud_is_drawn_with_its_style(tmp_path):
    import time
    from qgis.core import QgsApplication
    p = tmp_path / "pc.las"; _las(p)
    lyr = QgsPointCloudLayer(str(p), "pc", "pdal")
    if not lyr.isValid():
        pytest.skip("no PDAL point cloud provider here")
    lyr.setCrs(QgsCoordinateReferenceSystem("EPSG:32647"))
    for _ in range(100):   # QGIS indexes LAS/LAZ to COPC in the background first
        QgsApplication.processEvents()
        dp = lyr.dataProvider()
        idx = dp.index() if hasattr(dp, "index") else None   # QGIS 3.40 has no index() in Python
        if (idx is not None and idx.isValid()) or (idx is None and dp.pointCount() > 0):
            break
        time.sleep(0.1)
    assert P.kind(lyr) == "image"
    ds = gdal.Open(P.image_cog(lyr, max_px=256))
    assert ds.RasterCount == 4 and ds.GetRasterBand(4).Checksum() != 0
