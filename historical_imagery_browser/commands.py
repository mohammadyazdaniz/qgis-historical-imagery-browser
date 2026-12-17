# SPDX-License-Identifier: GPL-3.0-or-later
"""GEHistoricalImagery 0.7.1 command construction (no shell execution)."""
import datetime
import json
import math
import re
# ElementTree only builds KML text; it never parses XML.
import xml.etree.ElementTree as ET  # nosec B405

DEFAULT_TIFF_OPTIONS = 'COMPRESS=DEFLATE;PHOTOMETRIC=RGB;TILED=YES;BIGTIFF=IF_SAFER'


def dates_from_text(text):
    dates = []
    for value in text.split(','):
        value = value.strip().replace('-', '/')
        try:
            date = datetime.datetime.strptime(value, '%Y/%m/%d').date()
        except ValueError:
            raise ValueError('Use YYYY-MM-DD dates separated by commas, for example 2024-09-21.')
        dates.append(date.strftime('%Y/%m/%d'))
    return list(dict.fromkeys(dates))


def parse_dates(text, layer_dates=False):
    data = json.loads(text)
    properties = [feature.get('properties', {}) for feature in data.get('features', [])]
    for level in data.get('level_infos', []):
        properties.extend(level.get('tile_infos', []))
    dates = {}
    for prop in properties:
        if layer_dates:
            # Do not silently interpret an acquisition date as a release date.
            value = prop.get('wayback_layer_date') or prop.get('layer_date') or prop.get('wb_layer_date')
        else:
            value = prop.get('imagery_date')
        if value:
            date = dates_from_text(str(value)[:10])[0]
            source = prop.get('tm_provider') or prop.get('wayback_provider') or prop.get('provider', '')
            dates[date] = str(source)
    return sorted(dates.items(), reverse=True)


def write_kml(path, polygons):
    """polygons = list of polygons, each a list of closed lon/lat rings."""
    ns = 'http://www.opengis.net/kml/2.2'
    ET.register_namespace('', ns)
    def tag(name):
        return '{%s}%s' % (ns, name)
    root = ET.Element(tag('kml'))
    document = ET.SubElement(root, tag('Document'))
    placemark = ET.SubElement(document, tag('Placemark'))
    ET.SubElement(placemark, tag('name')).text = 'Historical Imagery download area'
    multi = ET.SubElement(placemark, tag('MultiGeometry'))
    for rings in polygons:
        polygon = ET.SubElement(multi, tag('Polygon'))
        for index, ring in enumerate(rings):
            boundary = ET.SubElement(polygon, tag('outerBoundaryIs' if index == 0 else 'innerBoundaryIs'))
            linear = ET.SubElement(boundary, tag('LinearRing'))
            ET.SubElement(linear, tag('coordinates')).text = ' '.join(f'{x:.12f},{y:.12f},0' for x, y in ring)
    ET.ElementTree(root).write(str(path), encoding='utf-8', xml_declaration=True)


def estimate_tiles(bounds, zoom, provider):
    south, west, north, east = bounds
    n = 1 << zoom
    def x(lon):
        return max(0, min(n - 1, int((lon + 180) / 360 * n)))
    def y(lat):
        if provider == 'TM':
            return max(0, min(n - 1, int((lat + 180) / 360 * n)))
        lat = max(-85.05112878, min(85.05112878, lat))
        return max(0, min(n - 1, int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)))
    return (abs(x(east) - x(west)) + 1) * (abs(y(north) - y(south)) + 1)


def build_command(options, region, output, mode='export', location=None):
    provider = options['provider']
    args = ['info' if mode == 'info' else 'availability' if mode == 'availability' else
            'download' if options['format'] == 'mosaic' else 'dump']
    args += [f'--provider={provider}', f"--zoom={options['zoom']}"]
    if mode == 'info':
        args += [f'--location={location[0]:.10f},{location[1]:.10f}', '-o', '-', '-q']
    else:
        args += [f'--region-file={region}', f'--output={output}', f"--parallel={options['parallel']}"]
    if not options.get('cache', True):
        args.append('--no-cache')
    if mode == 'info':
        return args
    if mode == 'availability':
        if options.get('complete'):
            args.append('--complete')
        for flag in ('min-date', 'max-date'):
            if options.get(flag):
                args.append(f"--{flag}={dates_from_text(options[flag])[0]}")
        return args
    args += [f"--date={','.join(dates_from_text(options['dates']))}",
             f"--date-match={options['date_match']}", f"--target-sr={options['crs']}"]
    if provider == 'Wayback' and options.get('layer_dates'):
        args.append('--layer-date')
    if options['format'] == 'mosaic':
        args.append('--of=GTiff')
        for option in tiff_creation_options(options['creation_options']):
            args.append(f'--co={option}')
        args += [f"--scale={options['scale']}", f"--offset-x={options['offset_x']}",
                 f"--offset-y={options['offset_y']}"]
        if options.get('scale_first'):
            args.append('--scale-first')
    else:
        args += ['--format=z={Z}-col={C}-row={R}-{D}' + ('-layer={LD}' if provider == 'Wayback' else '') + '.jpg', '--world']
        if options.get('dump_db'):
            args.append(f"--dump-db={options['dump_db']}")
    return args


def creation_options(text):
    return tiff_creation_options([part.strip() for part in text.split(';') if part.strip()])


def tiff_creation_options(options):
    """Override GEHI's JPEG/YCbCr defaults and validate the color/compression pair."""
    values = {}
    for option in options:
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*\s*=[^\r\n=]+', option):
            raise ValueError('TIFF creation options must be NAME=VALUE entries separated by semicolons.')
        key, value = (part.strip() for part in option.split('=', 1))
        key = key.upper()
        if not value or key in values:
            raise ValueError(f'Provide one nonempty value for TIFF option {key}.')
        # GEHI merges these into a case-sensitive dictionary of uppercase defaults.
        values[key] = value.upper() if key in ('COMPRESS', 'PHOTOMETRIC', 'INTERLEAVE') else value
    values.setdefault('COMPRESS', 'DEFLATE')
    values.setdefault('PHOTOMETRIC', 'RGB')
    if values['PHOTOMETRIC'] == 'YCBCR':
        if values['COMPRESS'] != 'JPEG':
            raise ValueError('PHOTOMETRIC=YCBCR requires COMPRESS=JPEG. Use PHOTOMETRIC=RGB with DEFLATE or LZW.')
        if values.get('INTERLEAVE', 'PIXEL') != 'PIXEL':
            raise ValueError('PHOTOMETRIC=YCBCR requires INTERLEAVE=PIXEL.')
    return [f'{key}={value}' for key, value in values.items()]
