# Historical Imagery Browser for QGIS

Draw an area in QGIS, select historical imagery dates, and export a GeoTIFF mosaic,
JPEG tiles with world files, or georeferenced TIFF tiles. Google Earth Time Machine
and Esri World Imagery Wayback are accessed through the separately installed
[GEHistoricalImagery](https://github.com/Mbucari/GEHistoricalImagery) CLI by Mbucari
and contributors.

Version **0.4.2**, experimental. QGIS **3.22–3.x**, tested locally with QGIS 3.44.14
on Linux. QGIS 4 is not currently supported. Windows/macOS require a matching
GEHistoricalImagery executable and still need platform testing.

## Install

1. Install QGIS 3.22 or newer (QGIS 3.x only) and [GEHistoricalImagery 0.7.1](https://github.com/Mbucari/GEHistoricalImagery/releases) for your operating system. Keep the executable with its supporting files.
2. After QGIS approval, install **Historical Imagery Browser** from **Plugins → Manage and Install Plugins**. To install from a ZIP instead, download `historical_imagery_browser.zip` from the GitHub release or build it with `python package_plugin.py`, then use **Install from ZIP**.
3. Enable the plugin. When replacing an older version, restart QGIS to reload all modules.
4. Open **Plugins → Historical Imagery → Historical Imagery**.
5. In **Advanced**, browse to the executable. Linux/macOS require executable permission.

No paid API key or token is collected. Internet access and service availability
are required. Software licensing and imagery permissions are separate; read
[ATTRIBUTION.md](ATTRIBUTION.md) before distributing or downloading imagery.

## Area

- **Draw rectangle:** drag on the canvas, or click two opposite corners.
- **Draw polygon:** left-click vertices; right-click or Enter finishes. Backspace removes the last vertex; Esc cancels.
- **Selected polygons:** select one or more polygon features in the active QGIS layer, then use the selected-polygons button.
- **Load boundary:** choose GeoJSON, KML, KMZ, SHP, or a single polygon layer in a GeoPackage. For multi-layer files, load the desired layer in QGIS and use selected polygons.
- **Typed bbox:** enter south, west, north, east, then click **Apply typed bounding box**.
- Current map extent remains available as an optional shortcut.

The blue outline is the area actually used. Editing coordinate fields does not
replace it until the Apply button is clicked. Polygon holes and multipart geometry
are written to KML for the CLI. Invalid/self-intersecting shapes and antimeridian
crossing areas are rejected. The boundary is stored in WGS84, so changing the map
CRS does not change the requested area.

## Imagery dates

Choose a provider and zoom (up to 21 for TM; 20 for Wayback), then find dates.
Lookup uses a point inside the selected polygon, avoiding polygon holes.
Ctrl/Shift-select multiple results or type comma-separated `YYYY-MM-DD` dates.

**Exact only** is the default: tiles without matching imagery are skipped.
The other choices allow nearest, nearest on/before, or nearest on/after dates.
These can produce imagery captured on different dates across the same export.
Multiple requested dates likewise permit a mixed-date result.

For Wayback, select **Image capture date** or **Wayback layer release date**.
A release date is not the acquisition date. The parser reads GEHI's separate
`imagery_date` and `wb_layer_date` fields. It never substitutes a capture date for
an absent release date. If a date type is missing, enter a known date manually or
change the date type. Capture-date searches may be slower.

A lookup at one point does not guarantee whole-area coverage. In **Advanced**, use
**Query availability** to save a GeoJSON of date availability and add it to QGIS.
Optional start/end dates and complete-coverage-only filtering are supported.

## Export

| Format | Result |
| --- | --- |
| One GeoTIFF | GEHI `download`, producing one `.tif` in the selected CRS |
| JPEG tiles | GEHI `dump`, keeping individual `.jpg` files and `.jgw` georeferencing |
| TIFF tiles | GEHI `dump` followed by GDAL conversion into real, georeferenced GeoTIFFs |

TIFF conversion does not increase source image resolution or undo JPEG compression.
Tile exports download full tiles intersecting the polygon, including pixels outside
it. The polygon selects tiles; do not assume a pixel-perfect mask along the boundary.
The optional saved-coverage layer describes saved tile footprints, not per-pixel
valid data. Gaps can mean missing exact-date imagery or an incomplete download.

Every tile export also produces `historical_tiles.vrt` and
`download_coverage.geojson`. The VRT references the tile files; move them together.
Both can be added automatically and zoomed to in QGIS. Coverage uses a transparent
fill. JPEG world files must stay beside the images. TIFF conversion runs as a QGIS
background task and can keep or remove intermediate JPEGs after successful conversion.

Each export records `boundary.kml`, `export.json` (settings and final status), and
`download.log`. Single-mosaic sidecars are in `<output.tif>.metadata/`.
Tile metadata recording into SQLite is enabled by default and can be switched off.
Final mosaic files are promoted from a staging file only after the output is readable;
failed/partial staging files are retained for inspection.

## Advanced options and progress

- Output EPSG CRS and GTiff creation options such as `COMPRESS=DEFLATE;PHOTOMETRIC=RGB;TILED=YES;BIGTIFF=IF_SAFER`.
- Parallel downloads (default 3; Esri capped at 10) and cache on/off.
- Optional SQLite dump metadata.
- Single-mosaic geotransform scale, X/Y offsets, and scale-before-offset ordering.
- Availability date bounds and complete-coverage filtering.

Progress uses the CLI's reported percentage where available. Otherwise the bar is
indeterminate, with a saved-file count during tile downloads. The bounding-box tile
estimate includes space outside a polygon and is not a required saved-file count.
TIFF preparation has its own progress. Cancellation retains saved files; completed
partial tile downloads are indexed so you can inspect what was saved.

The plugin detects CLI error messages even when GEHI exits with code zero. Failed
requests are marked incomplete. It does not implement automatic network retries or
resuming an existing export: each tile export creates a new directory. For recovery,
see the recorded arguments and upstream CLI documentation. A CLI completion alone
does not mean that every tile had imagery on the requested date.

## GeoTIFF save error in version 0.4.0

If downloading reaches 100% but saving fails with
`PHOTOMETRIC=YCBCR requires COMPRESS=JPEG`, update to 0.4.1 and restart QGIS.
GEHistoricalImagery defaults to JPEG/YCbCr; the earlier plugin changed compression
to DEFLATE without overriding YCbCr. The corrected default is:

```text
COMPRESS=DEFLATE;PHOTOMETRIC=RGB;TILED=YES;BIGTIFF=IF_SAFER
```

You can also enter that string in **Export → TIFF options** in 0.4.0 and retry.
Leave caching enabled to reuse cached requests where available. Version 0.4.1
explicitly sets RGB even when a user supplies older options without it, normalizes
option names, and rejects conflicting YCbCr/compression settings before downloading.
YCbCr remains available with explicit JPEG compression and pixel interleaving.
The fix is covered by a real GDAL Warp regression test that first reproduces the
failure and then checks lossless output pixels, georeferencing and CRS.

## Development and publication

See `PUBLISHING.md` for local build checks and the QGIS Plugins upload steps.
`python package_plugin.py` validates metadata, icon, license and package layout
before it writes `dist/historical_imagery_browser.zip`.
The repository contains offline QGIS integration checks in `tests/`. They cover
command options, date semantics, drawn geometry, KML holes, TIFF conversion,
georeferencing, coverage, cancellation, and zero-exit-code errors. Live provider
requests and a full interactive desktop export still require a release smoke check.

Maintainer: [mohammadyazdaniz](https://github.com/mohammadyazdaniz/).
Code and original icon: **GPL-3.0-or-later**, see [LICENSE](LICENSE).
Upstream attribution and imagery rights: [ATTRIBUTION.md](ATTRIBUTION.md).
