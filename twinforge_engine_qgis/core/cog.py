"""Raster -> Cloud Optimized GeoTIFF on the user's machine before upload (spec §11.2).
Prefers rio-cogeo (as specified); falls back to GDAL's COG driver, which ships with QGIS."""
from __future__ import annotations

import os
import tempfile


def to_cog(src_path: str, dst_path: str | None = None, resampling: str = "AVERAGE", extra: list[str] | None = None,
           callback=None) -> str:
    """resampling: overview resampling. NEAREST keeps class values (paletted / exact colours) unchanged at every zoom."""
    dst = dst_path or os.path.join(tempfile.mkdtemp(prefix="tf_cog_"), os.path.splitext(os.path.basename(src_path))[0] + "_cog.tif")
    resampling = (resampling or "AVERAGE").upper()
    if not extra:
        try:
            from rio_cogeo.cogeo import cog_translate
            from rio_cogeo.profiles import cog_profiles
            cog_translate(src_path, dst, cog_profiles.get("deflate"), quiet=True, overview_resampling=resampling.lower())
            return dst
        except Exception:   # not installed, or its own GDAL cannot read this format: QGIS's GDAL does it
            if os.path.exists(dst):
                os.remove(dst)
    from osgeo import gdal
    gdal.UseExceptions()
    opts = extra or ["COMPRESS=DEFLATE", "PREDICTOR=YES"]
    gdal.Translate(dst, src_path, format="COG", creationOptions=opts + ["BLOCKSIZE=512", "OVERVIEWS=" + ("IGNORE_EXISTING" if resampling == "NEAREST" else "AUTO"), f"RESAMPLING={resampling}",
                                                                        "BIGTIFF=IF_SAFER", "NUM_THREADS=ALL_CPUS"],
                   callback=callback)
    return dst


def fit_cog(path: str, max_bytes: int, resampling: str = "AVERAGE", note=lambda m: None, callback=None) -> str:
    """Keeps a COG under the upload limit: stronger lossless compression first, then fewer pixels (noted)."""
    from osgeo import gdal
    gdal.UseExceptions()
    if os.path.getsize(path) <= max_bytes:
        return path
    work = tempfile.mkdtemp(prefix="tf_fit_")
    cur = to_cog(path, os.path.join(work, "z.tif"), resampling, ["COMPRESS=ZSTD", "PREDICTOR=YES", "LEVEL=15"], callback)
    if os.path.getsize(cur) <= max_bytes:
        note("Raster compressed more strongly (lossless) to fit the upload limit.")
        return cur
    ds = gdal.Open(path); w, h = ds.RasterXSize, ds.RasterYSize; ds = None
    k = 1.0
    for i in range(5):
        k *= max(1.25, (os.path.getsize(cur) / max_bytes) ** 0.5 * 1.08)
        tmp = os.path.join(work, f"s{i}.tif")
        gdal.Translate(tmp, path, width=max(1, int(w / k)), height=max(1, int(h / k)),
                       resampleAlg="nearest" if resampling == "NEAREST" else "average",
                       creationOptions=["TILED=YES", "COMPRESS=ZSTD", "PREDICTOR=YES", "BIGTIFF=IF_SAFER"])
        cur = to_cog(tmp, os.path.join(work, f"c{i}.tif"), resampling, ["COMPRESS=ZSTD", "PREDICTOR=YES", "LEVEL=15"], callback)
        if os.path.getsize(cur) <= max_bytes:
            note(f"Raster is larger than the upload limit; published at 1/{k:.1f} of its resolution ({int(w / k)} x {int(h / k)} px).")
            return cur
    return cur


def is_cog(path: str) -> bool:
    from osgeo import gdal
    gdal.UseExceptions()
    ds = gdal.Open(path)
    return (ds.GetMetadata("IMAGE_STRUCTURE") or {}).get("LAYOUT") == "COG"
