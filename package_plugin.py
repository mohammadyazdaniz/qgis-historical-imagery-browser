#!/usr/bin/env python3
"""Build an installable QGIS ZIP from a strict source-file allowlist."""
import argparse
import configparser
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent
PLUGIN = ROOT / 'historical_imagery_browser'
FILES = ('__init__.py', 'plugin.py', 'widget.py', 'commands.py', 'map_tools.py',
         'processing.py', 'metadata.txt', 'icon.svg', 'README.md', 'LICENSE',
         'ATTRIBUTION.md', 'PUBLISHING.md')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-publication', action='store_true')
    args = parser.parse_args()
    metadata = configparser.ConfigParser()
    metadata.read(PLUGIN / 'metadata.txt')
    if args.check_publication:
        required = ('name', 'version', 'qgisMinimumVersion', 'author', 'email',
                    'description', 'about', 'homepage', 'repository', 'tracker', 'license')
        missing = [key for key in required if not metadata.get('general', key, fallback='').strip()]
        if missing:
            parser.error('Complete public metadata first: ' + ', '.join(missing))
    for name in FILES:
        if not (PLUGIN / name).is_file():
            parser.error('Missing plugin file: ' + name)
    output = ROOT / 'dist' / 'historical_imagery_browser.zip'
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        for name in FILES:
            archive.write(PLUGIN / name, 'historical_imagery_browser/' + name)
    print(f'Built {output} ({output.stat().st_size:,} bytes), version {metadata["general"]["version"]}')


if __name__ == '__main__':
    main()
