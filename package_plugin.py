#!/usr/bin/env python3
"""Build an installable QGIS plugin ZIP and validate upload requirements."""
import argparse
import configparser
import re
import time
from pathlib import Path
from urllib.parse import urlparse
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
PLUGIN = ROOT / 'historical_imagery_browser'
PACKAGE = PLUGIN.name
CODE_FILES = ('__init__.py', 'plugin.py', 'widget.py', 'commands.py',
              'map_tools.py', 'processing.py', 'pb.py', 'net.py', 'geo.py',
              'keyhole.py', 'wayback.py', 'jobs.py', 'tasks.py',
              'metadata.txt', 'icon.png')
DOC_FILES = ('README.md', 'LICENSE', 'ATTRIBUTION.md', 'PUBLISHING.md')
DOC_IMAGE_FILES = ('docs/images/ahvaz-historical-imagery-1.png',
                   'docs/images/ahvaz-historical-imagery-2.png')
REQUIRED_METADATA = ('name', 'version', 'qgisMinimumVersion', 'author', 'email',
                     'description', 'about', 'homepage', 'repository', 'tracker',
                     'license')
ALLOWED_CATEGORIES = {'Raster', 'Vector', 'Database', 'Mesh', 'Web'}
MAX_ARCHIVE_BYTES = 25 * 1024 * 1024
VERSION_RE = re.compile(r'^\d+(?:\.\d+){2}$')
QGIS_VERSION_RE = re.compile(r'^\d+\.\d+$')
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def package_entries():
    entries = [(PLUGIN / name, f'{PACKAGE}/{name}') for name in CODE_FILES]
    entries += [(ROOT / name, f'{PACKAGE}/{name}') for name in DOC_FILES]
    entries += [(ROOT / name, f'{PACKAGE}/{name}') for name in DOC_IMAGE_FILES]
    return entries


def read_metadata():
    path = PLUGIN / 'metadata.txt'
    if not path.is_file():
        raise ValueError('Missing plugin file: historical_imagery_browser/metadata.txt')
    metadata = configparser.ConfigParser(interpolation=None)
    with path.open(encoding='utf-8') as stream:
        metadata.read_file(stream)
    if not metadata.has_section('general'):
        raise ValueError('metadata.txt needs a [general] section.')
    return metadata


def validate_metadata(metadata):
    errors = []
    if not metadata.has_section('general'):
        return ['metadata.txt needs a [general] section.']
    section = metadata['general']
    missing = [key for key in REQUIRED_METADATA if not section.get(key, '').strip()]
    if missing:
        return ['Missing required metadata: ' + ', '.join(missing)]
    if not VERSION_RE.fullmatch(section['version'].strip()):
        errors.append('version must use MAJOR.MINOR.PATCH notation.')
    minimum = section['qgisMinimumVersion'].strip()
    if not QGIS_VERSION_RE.fullmatch(minimum):
        errors.append('qgisMinimumVersion must use MAJOR.MINOR notation.')
    maximum = section.get('qgisMaximumVersion', '').strip()
    if maximum and (not QGIS_VERSION_RE.fullmatch(maximum)
                    or tuple(map(int, maximum.split('.'))) < tuple(map(int, minimum.split('.')))):
        errors.append('qgisMaximumVersion must be a dotted version not lower than qgisMinimumVersion.')
    if not EMAIL_RE.fullmatch(section['email'].strip()):
        errors.append('email is not a valid address.')
    for key in ('description', 'about', 'changelog'):
        if re.search(r'<[^>]+>', section.get(key, '')):
            errors.append(f'{key} must not contain HTML.')
    for key in ('homepage', 'repository', 'tracker'):
        parsed = urlparse(section[key].strip())
        if parsed.scheme != 'https' or not parsed.netloc:
            errors.append(f'{key} must be a valid https URL.')
    category = section.get('category', '').strip()
    if category and category not in ALLOWED_CATEGORIES:
        errors.append('category must be one of: ' + ', '.join(sorted(ALLOWED_CATEGORIES)) + '.')
    for key in ('experimental', 'deprecated'):
        if key in section and section[key].strip().lower() not in ('true', 'false'):
            errors.append(f'{key} must be True or False.')
    return errors


def validate_files(metadata, entries):
    errors = []
    for source, _name in entries:
        if not source.is_file():
            errors.append(f'Missing package file: {source.relative_to(ROOT)}')
    if errors:
        return errors
    names = [name for _, name in entries]
    section = metadata['general']
    icon = section.get('icon', '').strip()
    if not icon:
        errors.append('metadata.txt must set icon to a PNG or JPEG file.')
    else:
        icon_path = PLUGIN / icon
        if Path(icon).is_absolute() or '..' in Path(icon).parts or not icon_path.is_file():
            errors.append('icon must be a relative path to a file in the plugin folder.')
        else:
            header = icon_path.read_bytes()[:8]
            if not (header.startswith(b'\x89PNG\r\n\x1a\n') or header.startswith(b'\xff\xd8\xff')):
                errors.append('icon must be a PNG or JPEG image.')
            if f'{PACKAGE}/{icon}' not in names:
                errors.append('icon must be included in the package allowlist.')
    for name in DOC_IMAGE_FILES:
        header = (ROOT / name).read_bytes()[:8]
        if not (header.startswith(b'\x89PNG\r\n\x1a\n') or header.startswith(b'\xff\xd8\xff')):
            errors.append(f'{name} must be a PNG or JPEG image.')
    if f'{PACKAGE}/LICENSE' not in names:
        errors.append('The package must contain LICENSE at the plugin folder root.')
    init_text = (PLUGIN / '__init__.py').read_text(encoding='utf-8')
    match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]', init_text, re.M)
    if not match or match.group(1) != section['version'].strip():
        errors.append('__version__ in __init__.py must match metadata.txt version.')
    if len(names) != len(set(names)):
        errors.append('Duplicate archive entries.')
    if any(not name.isascii() for name in names):
        errors.append('Archive paths must use ASCII characters only.')
    if sum(source.stat().st_size for source, _name in entries) > MAX_ARCHIVE_BYTES:
        errors.append('Package content exceeds the 25 MB QGIS limit.')
    return errors


def build():
    metadata = read_metadata()
    entries = package_entries()
    errors = validate_metadata(metadata) + validate_files(metadata, entries)
    if errors:
        raise ValueError('\n'.join(errors))
    version = metadata['general']['version'].strip()
    output = ROOT / 'dist' / f'{PACKAGE}-{version}.zip'
    output.parent.mkdir(exist_ok=True)
    if output.exists():
        raise ValueError(
            f'{output.relative_to(ROOT)} already exists. Previous version ZIPs are immutable; '
            'bump the version in metadata.txt and __init__.py and build a new ZIP.')
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        for source, name in entries:
            info = ZipInfo(name, time.localtime(source.stat().st_mtime)[:6])
            info.compress_type = ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, source.read_bytes(), compresslevel=9)
    with ZipFile(output) as archive:
        names = archive.namelist()
        corrupt = archive.testzip()
    if corrupt is not None:
        output.unlink()
        raise ValueError(f'The archive failed its integrity check: {corrupt}')
    if names != [name for _, name in entries] or {name.split('/', 1)[0] for name in names} != {PACKAGE}:
        output.unlink()
        raise ValueError('The archive must contain one top-level plugin folder and only allowlisted files.')
    if f'{PACKAGE}/LICENSE' not in names or f'{PACKAGE}/metadata.txt' not in names:
        output.unlink()
        raise ValueError('The archive must contain LICENSE and metadata.txt in the plugin folder.')
    if output.stat().st_size > MAX_ARCHIVE_BYTES:
        output.unlink()
        raise ValueError('The ZIP exceeds the 25 MB QGIS limit.')
    return output, version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-publication', action='store_true',
                        help='Kept for compatibility; publication checks always run.')
    parser.parse_args()
    try:
        output, version = build()
    except ValueError as exc:
        parser.error(str(exc))
    print(f'Built {output} ({output.stat().st_size:,} bytes), version {version}')
    print('Publication checks passed: metadata, icon, LICENSE, package layout and size.')


if __name__ == '__main__':
    main()
