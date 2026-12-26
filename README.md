# Historical Imagery Browser for QGIS

Draw an area in QGIS, select historical imagery dates, and export a GeoTIFF mosaic,
JPEG tiles with world files, or georeferenced GeoTIFF tiles. Google Earth Time
Machine and Esri World Imagery Wayback are accessed directly by the plugin through a
built-in Python port of the protocol logic from
[GEHistoricalImagery](https://github.com/Mbucari/GEHistoricalImagery) by Mbucari and
contributors. No separate executable, pip packages, or API key are required.

Published on [QGIS Plugins](https://plugins.qgis.org/plugins/historical_imagery_browser/)
as version **0.5.5**, experimental. Supports QGIS **3.22–4.99**, covering both
QGIS 3 (Qt5) and QGIS 4 (Qt6); tested with QGIS 3.44.7 and QGIS 4.4.0 on Windows.
See [PUBLISHING.md](PUBLISHING.md) for the release and QGIS 4 testing checklist. Only QGIS's
bundled Python, PyQt, GDAL bindings (`osgeo`) and NumPy are used.

## Install

1. Install QGIS 3.22 or newer, including QGIS 4.x.
2. In QGIS open **Plugins → Manage and Install Plugins**, enable **Show experimental plugins** if needed, search for **Historical Imagery Browser**, and install it. The published listing is at https://plugins.qgis.org/plugins/historical_imagery_browser/.
3. To install from a ZIP instead, download the packaged `historical_imagery_browser-<version>.zip` asset from the matching [GitHub release](https://github.com/mohammadyazdaniz/qgis-historical-imagery-browser/releases) or build it with `python package_plugin.py`, then use **Install from ZIP**. Do not use GitHub's auto-generated "Source code" ZIP; its folder layout is not installable by QGIS.
4. Enable the plugin. When replacing an older version, restart QGIS to reload all modules.
5. Open **Plugins → Historical Imagery → Historical Imagery**.

No paid API key or token is collected. Internet access and service availability
are required. Software licensing and imagery permissions are separate; read
[ATTRIBUTION.md](ATTRIBUTION.md) before distributing or downloading imagery.

## Screenshots

Example historical imagery export over Ahvaz, Iran, with the saved GeoTIFF layer in
QGIS and the plugin reporting a completed 54-tile download.

![Historical imagery export over Ahvaz, Iran with the saved GeoTIFF layer and completed export in the plugin panel](docs/images/ahvaz-historical-imagery-1.png)

![Second view of the Ahvaz historical imagery export and saved layer](docs/images/ahvaz-historical-imagery-2.png)

Provider imagery shown in these screenshots remains subject to the provider's terms
and credits; see [ATTRIBUTION.md](ATTRIBUTION.md).

## Area

- **Draw rectangle:** drag on the canvas, or click two opposite corners.
- **Draw polygon:** left-click vertices; right-click or Enter finishes. Backspace removes the last vertex; Esc cancels.
- **Selected polygons:** select one or more polygon features in the active QGIS layer, then use the selected-polygons button.
- **Load boundary:** choose GeoJSON, KML, KMZ, SHP, or a single polygon layer in a GeoPackage. For multi-layer files, load the desired layer in QGIS and use selected polygons.
- **Typed bbox:** enter south, west, north, east, then click **Apply typed bounding box**.
- Current map extent remains available as an optional shortcut.

The blue outline is the area actually used. Editing coordinate fields does not
replace it until the Apply button is clicked. Polygon holes and multipart geometry
are supported. Invalid/self-intersecting shapes and antimeridian crossing areas are
rejected. The boundary is stored in WGS84, so changing the map CRS does not change
the requested area.

## Imagery dates

Choose a provider and zoom (up to 21 for TM; 20 for Wayback), then find dates.
Lookup uses a point inside the selected polygon, avoiding polygon holes.
Ctrl/Shift-select multiple results or type comma-separated `YYYY-MM-DD` dates.

**Exact only** is the default: tiles without matching imagery are skipped.
The other choices allow nearest, nearest on/before, or nearest on/after dates.
These can produce imagery captured on different dates across the same export.
Multiple requested dates likewise permit a mixed-date result.

For Wayback, select **Image capture date** or **Wayback layer release date**.
A release date is not the acquisition date. Capture-date lookups may be slower.

A lookup at one point does not guarantee whole-area coverage. In **Advanced**, use
**Query availability** to save a GeoJSON of date availability and add it to QGIS.
Optional start/end dates and complete-coverage-only filtering are supported.
Availability output is WGS84 GeoJSON with `provider`, `zoom_level`, `image_date`,
`iscomplete`, and (for Wayback) `layer_name`, `layer_id` and `layer_date`.

## Export

| Format | Result |
| --- | --- |
| One GeoTIFF | A warped GeoTIFF mosaic in the selected CRS |
| JPEG tiles | Individual `.jpg` files with `.jgw` world files in the selected CRS |
| TIFF tiles | JPEG tiles followed by GDAL conversion into real, georeferenced GeoTIFFs |

The mosaic is assembled in the provider's source CRS (WGS84 for TM, Web Mercator
for Wayback), masked to the selected polygon, and then warped with GDAL to the
output CRS. TIFF conversion does not increase source image resolution or undo JPEG
compression. Tile exports download full tiles intersecting the polygon, including
pixels outside it. The polygon selects tiles; do not assume a pixel-perfect mask
along the boundary. The optional saved-coverage layer describes saved tile
footprints, not per-pixel valid data. Gaps can mean missing exact-date imagery or
an incomplete download.

Every tile export also produces `historical_tiles.vrt` and
`download_coverage.geojson`. The VRT references the tile files; move them together.
Both can be added automatically and zoomed to in QGIS. Coverage uses a transparent
fill. JPEG world files must stay beside the images. TIFF conversion runs as a QGIS
background task and can keep or remove intermediate JPEGs after successful conversion.

Each export records `export.json` (settings, built-in engine marker and final
status) and `download.log`. Single-mosaic sidecars are in
`<output.tif>.metadata/`. Tile metadata recording into SQLite is enabled by default
and can be switched off. Final mosaic files and their world files are promoted from
staging files only after the output is readable; failed/partial staging files are
retained for inspection.

## Advanced options and progress

- Output EPSG CRS and GTiff creation options such as `COMPRESS=DEFLATE;PHOTOMETRIC=RGB;TILED=YES;BIGTIFF=IF_SAFER`.
- Parallel downloads (default 3; Esri capped at 10) and cache on/off. When enabled, responses and tiles are cached under the QGIS profile directory in `historical_imagery_browser/cache`.
- Optional SQLite tile metadata (`tile_metadata.sqlite` with `dump_operations` and `dumped_tiles`).
- Single-mosaic geotransform scale, X/Y offsets, and scale-before-offset ordering.
- Availability date bounds and complete-coverage filtering.

Progress is reported per processed tile and during TIFF preparation, with a saved-file
count during tile downloads. The bounding-box tile estimate includes space outside a
polygon and is not a required saved-file count. Cancellation retains saved files;
completed partial tile downloads are indexed so you can inspect what was saved.

Failed or incomplete network requests are logged and marked as partial/incomplete.
The plugin does not implement automatic resuming of an existing export: each tile
export creates a new directory.

## Protocol and security note

The built-in engine reimplements the wire protocol of GEHistoricalImagery 0.7.1
(dbRoot, quadtree packets, TM assets, Esri WMTS capabilities, tile maps, metadata
queries and availability queries). As in the upstream project, provider responses
use a weak XOR stream obfuscation (a repeating offset pattern derived from
`encryption_data`) for dbRoot, packets and assets; this is protocol compatibility,
not real cryptography or authentication. The plugin stores cache files named with
SHA-256 hashes of request method, URL and body; no credentials or secrets are
stored. The ported protocol code remains under GPL-3.0-or-later and credits
GEHistoricalImagery in [ATTRIBUTION.md](ATTRIBUTION.md).

## Development and publication

See [PUBLISHING.md](PUBLISHING.md) for the release workflow, future version
uploads, security checks and offline test commands. `python package_plugin.py`
validates metadata, icon, license and package layout before writing a new
versioned ZIP such as `dist/historical_imagery_browser-<version>.zip`. Each
version gets its own ZIP; an existing versioned ZIP is never overwritten.
The repository contains offline QGIS integration checks in `tests/`. They cover
protobuf/packet parsing, synthetic TM and Wayback responses, date matching, region
tile enumeration, availability GeoJSON, mosaic masking/warping, tile world files,
SQLite metadata, widget task flow, partial failures and cancellation. Live provider
requests and a full interactive desktop export still require a manual desktop smoke
check.

Maintainer: [mohammadyazdaniz](https://github.com/mohammadyazdaniz/).
Code, protocol port and original icon: **GPL-3.0-or-later**, see [LICENSE](LICENSE).
Upstream attribution and imagery rights: [ATTRIBUTION.md](ATTRIBUTION.md).
