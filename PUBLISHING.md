# Publish Historical Imagery Browser

QGIS Plugins listing: https://plugins.qgis.org/plugins/historical_imagery_browser/
Plugin ID: 7579

Repository: https://github.com/mohammadyazdaniz/qgis-historical-imagery-browser

Historical Imagery Browser is published on QGIS Plugins. The current release is
**0.5.5**, marked experimental, for QGIS 3.22–4.99 (QGIS 3/Qt5 and QGIS 4/Qt6).
Its GitHub release is
https://github.com/mohammadyazdaniz/qgis-historical-imagery-browser/releases/tag/v0.5.5
with the packaged asset `historical_imagery_browser-0.5.5.zip`.

Experimental plugins may require **Show experimental plugins** to be enabled in the
QGIS Plugin Manager before users can find them. Update the current-release notes
in this section when a new version is published.

## QGIS 4 (Qt6) compatibility

QGIS 4 uses Qt6. Keep one plugin package compatible with both QGIS 3 and QGIS 4:

- Keep `qgisMinimumVersion=3.22` and set `qgisMaximumVersion=4.99`. Do not add
  `supportsQt6`; it is ignored/removed in QGIS 4. A maximum of `3.99` hides the
  plugin from QGIS 4.
- Import `QAction` from `qgis.PyQt.QtGui` on Qt6, with a `QtWidgets` fallback for
  Qt5 (see `historical_imagery_browser/plugin.py`).
- Keep Qt enums scoped, and use `QgsMapMouseEvent.originalPixelPoint()` instead of
  `QMouseEvent.pos()`, which is not exposed in PyQt6 (see `map_tools.py`).
- Keep the supported-version statements in `metadata.txt`, `README.md`, the About
  tab and this guide in sync with what has actually been tested.

Before publishing a QGIS 4-compatible build, run the offline tests with QGIS 3 and
QGIS 4 Python wrappers, then smoke-test the ZIP in a clean QGIS 4 profile: confirm
the plugin loads without an import error, open the dock, draw both a rectangle and
a polygon, run one date lookup, and verify one export and the saved layer.

Every version is published as its own immutable ZIP. Never rebuild, rename or
replace a ZIP that was already uploaded or attached to a release; make the fix in a
new version, bump the version numbers and build a new ZIP instead.

## License and attribution

GEHistoricalImagery is published under [GNU GPLv3](https://github.com/Mbucari/GEHistoricalImagery/blob/master/LICENSE.txt).
This QGIS plugin is licensed **GPL-3.0-or-later**, with the full license in `LICENSE`
and credits in `ATTRIBUTION.md`. Keep those files, the upstream link, and notices
with your source and release packages. The built-in Python modules are a port of
upstream protocol logic; preserve upstream copyright/license notices and identify
your changes. Keep the complete plugin source publicly available to meet
GPL-3.0-or-later corresponding-source requirements.

The plugin package ships only plugin source, docs and the original icon. It contains
no upstream executable or provider imagery.

The software license does not authorize imagery downloads or redistribution.
[Google Earth's terms](https://www.google.com/help/terms_maps-earth/) prohibit mass
downloading and restrict copying and redistribution. [This Esri Wayback layer's
terms](https://www.arcgis.com/home/item.html?id=ea8a39aa702a48ec8972ef969b2bf3aa) say it
is not intended for exporting tiles offline. Provider service agreements, imagery
licenses and permissions still apply to plugin users. Do not upload imagery caches
or downloaded images to this repository. This guide is not a legal opinion.

Suggested attribution (already included in the package):

> Historical Imagery Browser is an independent QGIS plugin with a built-in Python
> port of GEHistoricalImagery protocol logic, developed by Mbucari and contributors.
> GEHistoricalImagery is licensed under GNU GPLv3.
> Upstream: https://github.com/Mbucari/GEHistoricalImagery

## Build the upload ZIP

Run this from the repository root (the packaging script uses only the Python 3
standard library):

```bash
python3 package_plugin.py
```

On Windows, use `python package_plugin.py` if Python is on `PATH`, or QGIS's
interpreter with its full path.

The script writes `dist/historical_imagery_browser-<version>.zip`, for example
`dist/historical_imagery_browser-0.5.5.zip`. `dist/` is gitignored. If that
versioned file already exists, the build stops without changing it. Checks always
run and stop the build if a rule fails. `--check-publication` is accepted for
compatibility. The checks cover:

- required metadata fields, version formats, HTTPS links, email format, category,
  boolean flags and absence of HTML in text fields;
- a PNG or JPEG icon that exists in the plugin folder and in the ZIP;
- PNG or JPEG documentation screenshots in `docs/images/` included in the package;
- `LICENSE` at the plugin folder root;
- matching versions in `metadata.txt` and `__init__.py`;
- one ASCII top-level folder named `historical_imagery_browser`, containing only
  allowlisted files, with a valid ZIP and a size below 25 MB.

The archive contains only:

```text
historical_imagery_browser/
  __init__.py, plugin.py, widget.py, commands.py, map_tools.py, processing.py
  pb.py, net.py, geo.py, keyhole.py, wayback.py, jobs.py, tasks.py
  metadata.txt, icon.png
  README.md, LICENSE, ATTRIBUTION.md, PUBLISHING.md
  docs/images/ahvaz-historical-imagery-1.png
  docs/images/ahvaz-historical-imagery-2.png
```

Code files come from `historical_imagery_browser/`; the documentation files and
`docs/images/` screenshots come from the repository root. Bytecode, tests, imagery,
caches, executables, hidden files and release ZIPs are not packaged.

## Before publishing a new version

1. Bump the version and add a changelog entry before building. Keep the version
   identical in `historical_imagery_browser/metadata.txt`,
   `historical_imagery_browser/__init__.py` (`__version__`) and `README.md`.
   QGIS Plugins does not accept the same version number twice. The build refuses
   to overwrite an existing versioned ZIP.
2. Build the ZIP and run the checks with `python3 package_plugin.py` (on Windows use
   the appropriate Python command).
3. Install the ZIP in a fresh QGIS profile and restart. For a QGIS 4-compatible
   build, test in both QGIS 3 and QGIS 4 profiles. Try a small rectangle and a
   polygon for each export format, each provider and your relevant date modes.
   Use imagery only where you have permission. Check cancellation, missing dates,
   an unreachable service, world files, TIFF CRS and saved coverage.
4. Keep `experimental=True` until desktop and service testing supports a stable
   release. Offline tests do not prove current provider availability. For a stable
   release, set `experimental=False` in `metadata.txt`, update `README.md` and
   update the current-release notes in this file. That status change requires a
   new version and upload; an existing release cannot be edited.
5. Commit the changes and create a GitHub release tag such as `v0.5.5`. Attach the
   matching `dist/historical_imagery_browser-0.5.5.zip` (use the actual new version)
   to the release. Keep the source code public and leave earlier release ZIPs
   untouched. Do not push `dist/`.
6. Publish the ZIP to QGIS Plugins as described below. Once the new version is
   publicly listed, update the current-release notes at the top of this file.

## Upload a new version to QGIS Plugins

The plugin is already published at
https://plugins.qgis.org/plugins/historical_imagery_browser/. For each new version:

1. Sign in at https://plugins.qgis.org/ and open https://plugins.qgis.org/plugins/add/.
2. Select `dist/historical_imagery_browser-<version>.zip` and submit the upload form.
3. Check the confirmation email. Security checks run after upload; the version is
   "Validating" until they finish. Critical findings from Bandit or detect-secrets
   block it. Flake8 and file notices are advisory.
4. Once validation and any required review finish, the version is listed at
   https://plugins.qgis.org/plugins/historical_imagery_browser/ and users can install
   it from the QGIS Plugin Manager. Experimental versions may require **Show
   experimental plugins** to be enabled. Uploads may wait for QGIS Plugins review
   before appearing.
5. If a version is blocked or has a mistake, fix it, increase the version number,
   build a new ZIP and upload that. Do not reuse the old version number or modify a
   ZIP that was already uploaded.

## Plugin page screenshots

The usage screenshots are stored at:

- `docs/images/ahvaz-historical-imagery-1.png`
- `docs/images/ahvaz-historical-imagery-2.png`

They are referenced from `README.md` and included in new release packages. To show
them on QGIS Plugins, sign in with the maintainer account, open the plugin page or
account management page, and upload both images in the same order. The screenshots
show an example historical imagery export over Ahvaz, Iran; use only provider
imagery you are permitted to share. Changing listing screenshots does not require a
new plugin ZIP.

Reference pages:

- Requirements: https://plugins.qgis.org/docs/publish
- Approval process: https://plugins.qgis.org/docs/approval
- Security scanning: https://plugins.qgis.org/docs/security-scanning

To run the same security tools locally on an extracted copy of the ZIP:

```bash
pip install bandit detect-secrets flake8
bandit -r historical_imagery_browser/
detect-secrets scan historical_imagery_browser/
flake8 historical_imagery_browser/
```

## Offline tests

Use Python from your QGIS installation. For a Linux Conda installation, adjust the
prefix to your own environment; `PYTHONPATH` must include QGIS's Python folder and
this repository:

```bash
conda activate qgis3
export PYTHONPATH="$PWD:$CONDA_PREFIX/share/qgis/python${PYTHONPATH:+:$PYTHONPATH}"
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -v
```

On Windows with the standard QGIS installer, run the test script with QGIS's
Python wrapper (adjust the QGIS version/path if needed):

```powershell
& "C:\Program Files\QGIS 3.44.7\bin\python-qgis.bat" tests\test_plugin.py
& "C:\Program Files\QGIS 4.4.0\bin\python-qgis.bat" tests\test_plugin.py
```

Tests generate synthetic JPEGs, encrypted packets, WMTS capabilities and metadata
responses locally. They cover the built-in protocol engine, date matching, region
tile enumeration, availability GeoJSON, mosaic masking/warping, tile world files,
SQLite metadata, widget task flow, partial failures and cancellation. They do not
contact Google or Esri.
