# Publish Historical Imagery Browser

Repository: https://github.com/mohammadyazdaniz/qgis-historical-imagery-browser

The repository is public and the metadata links point to it. Version **0.5.2** is
marked experimental. Uploading `dist/historical_imagery_browser-0.5.2.zip` to
[QGIS Plugins](https://plugins.qgis.org/plugins/add/) is the remaining manual step;
it needs the maintainer's plugins.qgis.org account.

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

Run this from the repository root:

```bash
python3 package_plugin.py
```

The script writes `dist/historical_imagery_browser-<version>.zip`, for example
`dist/historical_imagery_browser-0.5.2.zip`. `dist/` is gitignored. If that
versioned file already exists, the build stops without changing it. Checks always
run and stop the build if a rule fails. `--check-publication` is accepted for
compatibility. The checks cover:

- required metadata fields, version formats, HTTPS links, email format, category,
  boolean flags and absence of HTML in text fields;
- a PNG or JPEG icon that exists in the plugin folder and in the ZIP;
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
```

Code files come from `historical_imagery_browser/`; the four documentation files
come from the repository root. Bytecode, tests, imagery, caches, executables, hidden
files and release ZIPs are not packaged.

## Before uploading

1. Build the ZIP and run the checks with `python3 package_plugin.py`.
2. Install the ZIP in a fresh QGIS profile and restart. Try a small rectangle and a
   polygon for each export format, each provider and your relevant date modes.
   Use imagery only where you have permission. Check cancellation, missing dates,
   an unreachable service, world files, TIFF CRS and saved coverage.
3. Keep `experimental=True` until desktop and service testing supports a stable
   release. Offline tests do not prove current provider availability. For a stable
   release, set `experimental=False` and update `README.md`.
4. For each later release, update the version in three places:
   `historical_imagery_browser/metadata.txt` (add a changelog entry),
   `historical_imagery_browser/__init__.py` (`__version__`) and `README.md`.
   QGIS Plugins does not accept the same version number twice.
5. Commit the changes and create a GitHub release tag such as `v0.5.2`. Attach the
   matching `dist/historical_imagery_browser-0.5.2.zip` to the release. Keep the
   source code public and leave earlier release ZIPs untouched. Do not push `dist/`.

## Upload to QGIS Plugins

1. Sign in or create an account at https://plugins.qgis.org/ and confirm your email
   address.
2. Open https://plugins.qgis.org/plugins/add/.
3. Select `dist/historical_imagery_browser-0.5.2.zip` and submit the upload form.
4. Check the confirmation email. Security checks run after upload. The version is
   "Validating" until they finish. Critical findings from Bandit or detect-secrets
   block it. Flake8 and file notices are advisory.
5. When the scan passes, wait for a reviewer to approve the first version. After
   approval it is listed at
   https://plugins.qgis.org/plugins/historical_imagery_browser/ and users can install
   it from the QGIS Plugin Manager. New accounts are not fast-tracked.
6. If a version is blocked or has a mistake, fix it, increase the version number,
   build a new ZIP and upload that. Do not reuse the old version number.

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

Tests generate synthetic JPEGs, encrypted packets, WMTS capabilities and metadata
responses locally. They cover the built-in protocol engine, date matching, region
tile enumeration, availability GeoJSON, mosaic masking/warping, tile world files,
SQLite metadata, widget task flow, partial failures and cancellation. They do not
contact Google or Esri.
