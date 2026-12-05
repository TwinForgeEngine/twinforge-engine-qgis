# TwinForge Engine for QGIS

Publish QGIS layers to TwinForge Engine and add TwinForge Engine layers to QGIS.

Guide and download: https://twinforgeengine.online/qgis-plugin/

## What it does
- Connects with a `tft_` access token from your TwinForge Engine account (Account, API keys).
  `gis:read` lists and adds layers; `gis:publish` also lets you publish.
- On the first connection with `gis:publish`, creates your own project (My layers).
- Publishes vector layers as GeoJSON (EPSG:4326) with classes, colours, legend, labels and pop-up fields,
  and rasters as Cloud Optimized GeoTIFF (converted on your computer).
- Sends each layer's QGIS style too, so TwinForge Engine draws it with QGIS Server exactly as in QGIS: single symbol,
  categorized, graduated, rule-based, data-defined colours, heatmap, cluster, displacement, inverted polygons, SVG and image
  markers (embedded in the style), labels, opacity and blending; rasters with pseudocolor, gray, multiband, paletted and
  hillshade renderers, their min/max, no-data and opacity. For the 3D scene, colours QGIS computes per feature (rules,
  expressions, more than 64 classes) are stored with the data.
- Publishing runs in the background (progress and Cancel); uploads are streamed, retried and, for big layers, sent in parts.
- Published layers can be added in TwinForge Map, in TwinForge Engine scenes and in TwinForge Canvas.
- Adds layers that are already in TwinForge Engine back into QGIS through signed links (about 1 hour).
- Interface in English, Thai and Japanese (follows the QGIS language).

## Privacy
The token is kept in the QGIS authentication database (protected by the QGIS master password).
It is never written to project files or plain settings. Requests go through the QGIS network manager.

## Requirements
QGIS 3.34 or newer, including QGIS 4 (Qt6). No extra Python packages; GDAL from QGIS is used for COG conversion.

## License
GPL-2.0-or-later. See LICENSE.

## Development
- `./build_zip.sh` builds `dist-plugin/twinforge_engine_qgis-<version>.zip` and its `.sha256` (the same zip is used for Install from ZIP and the QGIS plugin repository).
- `QT_QPA_PLATFORM=offscreen python3 -m pytest tests` runs the tests with the QGIS Python bindings (QGIS 3.34 or newer). The live tests are skipped unless `TF_LIVE_TOKENS` points to a file with test tokens.
- `python tools/qt6_check.py twinforge_engine_qgis` (with PyQt6 installed) checks that every Qt import and enum used resolves under Qt6.
