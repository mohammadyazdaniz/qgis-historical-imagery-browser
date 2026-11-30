# Publish Historical Imagery Browser

The prepared repository name is `mohammadyazdaniz/qgis-historical-imagery-browser`.
This is a proposed destination; creating files locally has not created or pushed a
GitHub repository. Change the three metadata URLs if you choose another name.

## License and attribution

GEHistoricalImagery is published under [GNU GPLv3](https://github.com/Mbucari/GEHistoricalImagery/blob/master/LICENSE.txt).
This QGIS plugin is licensed **GPL-3.0-or-later**, with the full license in `LICENSE`
and credits in `ATTRIBUTION.md`. Keep those files, the upstream link, and notices
with your source and release packages. If you incorporate upstream source, preserve
its copyright/license notices and identify your changes. If you redistribute a
GEHistoricalImagery binary or modified binary, meet GPLv3's corresponding-source
requirements for that exact version and its applicable dependencies. A repository
link alone is not automatically sufficient compliance for binary distribution.
This plugin package avoids that issue by invoking a separately installed CLI and
shipping only the plugin source and original icon.

The software license does not authorize imagery downloads or redistribution.
[Google Earth's terms](https://www.google.com/help/terms_maps-earth/) prohibit mass
downloading and restrict copying and redistribution. [This Esri Wayback layer's
terms](https://www.arcgis.com/home/item.html?id=ea8a39aa702a48ec8972ef969b2bf3aa) say it
is not intended for exporting tiles offline. Provider service agreements, imagery
licenses and permissions still apply to users of the plugin. An attribution line
or public endpoint does not override those terms. Publish the plugin code, license,
docs and synthetic test fixtures; do not upload your imagery cache or downloaded
images without permission. This guide explains the relevant source/license issues;
it is not a legal opinion approving every use of the download workflow.

Suggested attribution (already included in the package):

> Historical Imagery Browser is an independent QGIS interface for GEHistoricalImagery,
> developed by Mbucari and contributors. GEHistoricalImagery provides the underlying
> imagery lookup and download functionality and is licensed under GNU GPLv3.
> Upstream: https://github.com/Mbucari/GEHistoricalImagery

## Before a release

1. Set `email=` in `historical_imagery_browser/metadata.txt` to a maintainer contact
   you want associated with the public plugin. The GitHub username is already set
   as the author; you may replace it with your preferred public name.
2. Check repository/homepage/tracker links against the real repository name.
3. Install the ZIP in a fresh QGIS profile and restart. Try a small rectangle and a
   polygon for each export format, each provider and your relevant date modes.
   Use imagery only where you have the necessary permission. Check cancellation,
   missing dates, an unreachable service, world files, TIFF CRS and saved coverage.
4. Keep `experimental=True` until desktop and service testing supports a stable
   release. Offline automated tests do not establish current provider availability.
5. Bump the metadata version and changelog for future releases.

Build the installable archive from the repository root:

```bash
python3 package_plugin.py
```

It writes `dist/historical_imagery_browser.zip`. The archive has one top-level
`historical_imagery_browser/` directory and excludes bytecode, tests, imagery and
executables. To check required public metadata as well:

```bash
python3 package_plugin.py --check-publication
```

## Create and publish on GitHub

Create an **empty public repository** named `qgis-historical-imagery-browser` under
`mohammadyazdaniz` using GitHub's New repository page. Do not add another README or
license because this source tree already contains them.

Run these commands **inside this prepared repository directory**, not the parent
GEHistoricalImagery download directory:

```bash
git init -b main
git add .gitignore README.md LICENSE ATTRIBUTION.md PUBLISHING.md package_plugin.py historical_imagery_browser tests
git diff --cached --stat
git commit -m "Publish Historical Imagery Browser 0.4.1"
git remote add origin https://github.com/mohammadyazdaniz/qgis-historical-imagery-browser.git
git push -u origin main
```

Authenticate using your usual GitHub setup. The Git commands publish only this
prepared source tree. Review the staged file list before pushing. The package's
`.gitignore` excludes release ZIPs, imagery, caches and credentials.

On GitHub, create a release tagged `v0.4.1` from the commit you just pushed, mark it
as a pre-release while experimental, and upload `dist/historical_imagery_browser.zip`
as a release asset. Keep the source code visible in the repository; do not publish
only a ZIP. State QGIS compatibility, the separate GEHistoricalImagery dependency,
provider limitations and what was tested in your release notes.

## Optional: QGIS Plugin Repository

GitHub publication and QGIS plugin-directory approval are separate steps.
[QGIS's publishing guidelines](https://plugins.qgis.org/docs/publish) require
GPL-compatible licensing, documentation, an accessible source repository, working
homepage/repository/tracker links, valid metadata and clear external dependencies.
This package supplies those fields, but you must add your contact email and create
the linked repository. Review current QGIS requirements before uploading the ZIP
at https://plugins.qgis.org/ . Directory approval is not guaranteed by attribution
or by the fact that the upstream project is open source.

## Offline tests

Use Python from your QGIS installation. For a Linux Conda installation, adjust the
prefix below to your own environment; `PYTHONPATH` must include QGIS's Python folder
and this repository:

```bash
conda activate qgis3
export PYTHONPATH="$PWD:$CONDA_PREFIX/share/qgis/python${PYTHONPATH:+:$PYTHONPATH}"
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -v
```

Tests generate synthetic JPEGs locally. They check command arguments, date meaning,
map-tool geometry, polygon holes, TIFF pixels/georeferencing, coverage, canceled
conversion and errors reported by a fake CLI that exits successfully. They do not
contact Google or Esri.
