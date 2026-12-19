# SPDX-License-Identifier: GPL-3.0-or-later
"""Tile math, date matching, region enumeration and world-file helpers."""
import datetime
import math
from dataclasses import dataclass
from pathlib import Path

from osgeo import ogr, osr

WEB_MERCATOR_EQUATOR = 40075016.68557849
TILE_SIZE = 256
MIN_JPEG_DATE = 545
MAX_WEB_MERCATOR_LAT = 85.05


def format_iso(value):
    return f'{value.year:04d}-{value.month:02d}-{value.day:02d}'


def format_slash(value):
    return f'{value.year:04d}/{value.month:02d}/{value.day:02d}'


def format_latlon(lat, lon):
    # Matches the upstream Wgs1984 decimal-degree display used in messages.
    return f'{lat:.6f}°, {lon:.6f}°'


def parse_date_text(text):
    value = str(text).strip().replace('-', '/')
    try:
        return datetime.datetime.strptime(value, '%Y/%m/%d').date()
    except ValueError as exc:
        raise ValueError('Use YYYY-MM-DD dates, for example 2024-09-21.') from exc


def parse_dates_text(text):
    if text is None:
        raise ValueError('Use YYYY-MM-DD dates separated by commas, for example 2024-09-21.')
    dates = []
    seen = set()
    for part in str(text).split(','):
        if not part.strip():
            raise ValueError('Use YYYY-MM-DD dates separated by commas, for example 2024-09-21.')
        value = parse_date_text(part)
        if value not in seen:
            seen.add(value)
            dates.append(value)
    if not dates:
        raise ValueError('Use YYYY-MM-DD dates separated by commas, for example 2024-09-21.')
    return dates


def decode_packed_date(packed):
    return datetime.date(packed >> 9, (packed >> 5) & 0xF, packed & 0x1F)


def _srs(epsg):
    srs = osr.SpatialReference()
    if isinstance(epsg, str):
        if srs.SetFromUserInput(epsg) != 0:
            raise ValueError(f'Invalid spatial reference: {epsg}')
    else:
        if srs.ImportFromEPSG(int(epsg)) != 0:
            raise ValueError(f'Invalid EPSG code: {epsg}')
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def epsg_wkt(epsg):
    return _srs(epsg).ExportToWkt()


def transform_geometry(geometry, source_epsg, target_epsg):
    source = _srs(source_epsg)
    target = _srs(target_epsg)
    transform = osr.CoordinateTransformation(source, target)
    result = geometry.Clone()
    if result.Transform(transform) != 0:
        raise RuntimeError(f'Could not transform geometry from {source_epsg} to {target_epsg}.')
    result.AssignSpatialReference(target)
    return result


def mercator_to_lat(y):
    return math.degrees(math.atan(math.exp(y * 2 * math.pi / WEB_MERCATOR_EQUATOR))) * 2 - 90


def lat_to_mercator_y(lat):
    return math.log(math.tan(math.radians(45 + lat / 2))) * WEB_MERCATOR_EQUATOR / (2 * math.pi)


def _mod(value, modulus):
    result = value % modulus
    return result if result >= 0 else result + modulus


def _rect_wkt(west, south, east, north, clockwise=False):
    if clockwise:
        points = ((west, south), (west, north), (east, north), (east, south), (west, south))
    else:
        points = ((west, south), (east, south), (east, north), (west, north), (west, south))
    body = ', '.join(f'{float(x)!r} {float(y)!r}' for x, y in points)
    return f'POLYGON (({body}))'


@dataclass(frozen=True)
class TmTile:
    """Google Earth Time Machine tile (equirectangular rows increase north)."""
    row: int
    col: int
    level: int

    rows_increase_to_south = False
    provider = 'TM'
    epsg = 4326

    def __post_init__(self):
        if not 0 <= self.level <= 30:
            raise ValueError(f'Invalid Time Machine zoom level: {self.level}')
        size = 1 << self.level
        if not (0 <= self.row < size and 0 <= self.col < size):
            raise ValueError('Tile row/column out of range.')

    @classmethod
    def from_lonlat(cls, lat, lon, level):
        size = 1 << level
        row = min(int(math.floor((lat + 180.0) / 360.0 * size)), size - 1)
        col = min(int(math.floor((lon + 180.0) / 360.0 * size)), size - 1)
        return cls(max(0, row), max(0, col), level)

    @property
    def path(self):
        chars = ['0'] * (self.level + 1)
        row, col = self.row, self.col
        for i in range(self.level, -1, -1):
            r = row & 1
            c = col & 1
            row >>= 1
            col >>= 1
            chars[i] = chr((r << 1) | (r ^ c) | 0x30)
        return ''.join(chars)

    @property
    def sub_index(self):
        return sub_index(self.path)

    @property
    def bounds(self):
        size = 1 << self.level
        step = 360.0 / size
        west = self.col * step - 180.0
        east = (self.col + 1) * step - 180.0
        south = self.row * step - 180.0
        north = (self.row + 1) * step - 180.0
        return west, south, east, north

    @property
    def center_latlon(self):
        size = 1 << self.level
        lat = (self.row + 0.5) * 360.0 / size - 180.0
        lon = (self.col + 0.5) * 360.0 / size - 180.0
        return lat, lon

    @property
    def center_text(self):
        lat, lon = self.center_latlon
        return format_latlon(lat, lon)

    def bounds_wgs84(self):
        return self.bounds

    def polygon_wkt_wgs84(self):
        return _rect_wkt(*self.bounds)

    def perimeter_wkt_wgs84(self):
        west, south, east, north = self.bounds
        return _rect_wkt(west, south, east, north, clockwise=True)

    def geotransform(self):
        west, _south, _east, north = self.bounds
        pixel = 360.0 / (TILE_SIZE * (1 << self.level))
        return (west, pixel, 0.0, north, 0.0, -pixel)

    def pixel_origin(self):
        return self.col * TILE_SIZE, ((1 << self.level) - 1 - self.row) * TILE_SIZE

    def parent(self):
        return TmTile(self.row // 2, self.col // 2, self.level - 1)


@dataclass(frozen=True)
class EsriTile:
    """Esri World Imagery tile (Web Mercator rows increase south)."""
    row: int
    col: int
    level: int

    rows_increase_to_south = True
    provider = 'Wayback'
    epsg = 3857

    def __post_init__(self):
        if not 0 <= self.level <= 23:
            raise ValueError(f'Invalid Esri zoom level: {self.level}')
        size = 1 << self.level
        if not (0 <= self.row < size and 0 <= self.col < size):
            raise ValueError('Tile row/column out of range.')

    @classmethod
    def from_xy(cls, x, y, level):
        size = 1 << level
        half = WEB_MERCATOR_EQUATOR / 2.0
        x = max(-half, min(half, x))
        y = max(-half, min(half, y))
        col = int(math.floor((0.5 + x / WEB_MERCATOR_EQUATOR) * size))
        row = int(math.floor((0.5 - y / WEB_MERCATOR_EQUATOR) * size))
        col = max(0, min(size - 1, col))
        row = max(0, min(size - 1, row))
        return cls(row, col, level)

    @classmethod
    def from_lonlat(cls, lat, lon, level):
        if abs(lat) > MAX_WEB_MERCATOR_LAT:
            raise ValueError('Latitude is outside the Web Mercator range (-85.05 to 85.05 degrees).')
        if lon < -180:
            lon += 360
        elif lon > 180:
            lon -= 360
        if abs(lon) > 180 or abs(lat) > 90:
            raise ValueError('Invalid geographic coordinate.')
        x = lon * WEB_MERCATOR_EQUATOR / 360.0
        y = lat_to_mercator_y(lat)
        return cls.from_xy(x, y, level)

    @property
    def bounds_xy(self):
        size = 1 << self.level
        west = (self.col / size - 0.5) * WEB_MERCATOR_EQUATOR
        east = ((self.col + 1) / size - 0.5) * WEB_MERCATOR_EQUATOR
        north = (0.5 - self.row / size) * WEB_MERCATOR_EQUATOR
        south = (0.5 - (self.row + 1) / size) * WEB_MERCATOR_EQUATOR
        return west, south, east, north

    @property
    def bounds_lonlat(self):
        west, south, east, north = self.bounds_xy
        return (west * 360.0 / WEB_MERCATOR_EQUATOR,
                mercator_to_lat(south),
                east * 360.0 / WEB_MERCATOR_EQUATOR,
                mercator_to_lat(north))

    @property
    def center_latlon(self):
        size = 1 << self.level
        x = ((self.col + 0.5) / size - 0.5) * WEB_MERCATOR_EQUATOR
        y = (0.5 - (self.row + 0.5) / size) * WEB_MERCATOR_EQUATOR
        return mercator_to_lat(y), x * 360.0 / WEB_MERCATOR_EQUATOR

    @property
    def center_text(self):
        lat, lon = self.center_latlon
        return format_latlon(lat, lon)

    def bounds_wgs84(self):
        return self.bounds_lonlat

    def polygon_wkt_wgs84(self):
        return _rect_wkt(*self.bounds_lonlat)

    def polygon_wkt_source(self):
        west, south, east, north = self.bounds_xy
        return _rect_wkt(west, south, east, north)

    def perimeter_wkt_wgs84(self):
        west, south, east, north = self.bounds_lonlat
        return _rect_wkt(west, south, east, north, clockwise=True)

    def geotransform(self):
        west, _south, _east, north = self.bounds_xy
        pixel = WEB_MERCATOR_EQUATOR / (TILE_SIZE * (1 << self.level))
        return (west, pixel, 0.0, north, 0.0, -pixel)

    def pixel_origin(self):
        return self.col * TILE_SIZE, self.row * TILE_SIZE

    def parent(self):
        return EsriTile(self.row // 2, self.col // 2, self.level - 1)


def sub_index(path):
    if len(path) <= 4:
        return _root_sub_index(path)
    start = (len(path) - 1) // 4 * 4
    return _tree_sub_index(path[start:])


def _root_sub_index(path):
    value = 0
    for char in path[1:]:
        value = value * 4 + (ord(char) - 0x30 + 1)
    return value


def _tree_sub_index(path):
    return _root_sub_index(path) + (ord(path[0]) - 0x30) * 85 + 1


@dataclass(frozen=True)
class DateMatchResult:
    element: object
    desired: datetime.date
    distance_days: int

    @property
    def exact(self):
        return self.distance_days == 0

    @property
    def date(self):
        return self.element.date


_MATCH_TYPES = ('Closest', 'Exact', 'ClosestBefore', 'ClosestAfter')


def sort_by_nearest_dates(elements, desired_dates, match):
    if match not in _MATCH_TYPES:
        raise ValueError(f'Unsupported date matching mode: {match}')
    elements = list(elements)
    desired = list(desired_dates)
    combined = []
    for desired_index, target in enumerate(desired):
        results = [DateMatchResult(element, target, (element.date - target).days)
                   for element in elements]
        results.sort(key=lambda result: abs(result.distance_days))
        order = 0
        for result in results:
            if match == 'ClosestBefore' and result.distance_days > 0:
                continue
            if match == 'ClosestAfter' and result.distance_days < 0:
                continue
            combined.append((abs(result.distance_days), desired_index, order, result))
            order += 1
    combined.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    output = []
    seen = set()
    for _distance, _desired_index, _order, result in combined:
        key = id(result.element)
        if key in seen:
            continue
        seen.add(key)
        output.append(result)
    return output


def closest_match(elements, desired_dates, match):
    matches = sort_by_nearest_dates(elements, desired_dates, match)
    return matches[0] if matches else None


class Region:
    """WGS84 area of interest parsed from WKT, with source-CRS transforms."""

    def __init__(self, region_wkt):
        if not region_wkt or not str(region_wkt).strip():
            raise ValueError('Missing region geometry.')
        geometry = ogr.CreateGeometryFromWkt(str(region_wkt))
        if geometry is None or geometry.IsEmpty():
            raise ValueError('Invalid region geometry.')
        if geometry.GetGeometryType() not in (ogr.wkbPolygon, ogr.wkbMultiPolygon):
            raise ValueError('Region geometry must be a polygon or multipolygon.')
        self._geometry = geometry
        self._transformed = {}

    def geometry_wgs84(self):
        return self._geometry.Clone()

    def geometry_source(self, provider):
        if provider == 'Wayback':
            if 3857 not in self._transformed:
                self._transformed[3857] = transform_geometry(self._geometry, 4326, 3857)
            return self._transformed[3857]
        return self._geometry

    def envelope_wgs84(self):
        minx, maxx, miny, maxy = self._geometry.GetEnvelope()[:4]
        return minx, maxx, miny, maxy

    def envelope_source(self, provider):
        if provider == 'Wayback':
            geometry = self.geometry_source('Wayback')
            minx, maxx, miny, maxy = geometry.GetEnvelope()[:4]
            half = WEB_MERCATOR_EQUATOR / 2.0
            miny = max(-half, min(half, miny))
            maxy = max(-half, min(half, maxy))
            return minx, maxx, miny, maxy
        return self.envelope_wgs84()

    def rectangular_stats(self, zoom, provider):
        if not 1 <= zoom <= 23:
            raise ValueError('Zoom level must be between 1 and 23.')
        size = 1 << zoom
        minx, maxx, miny, maxy = self.envelope_source(provider)
        if provider == 'Wayback':
            lower = EsriTile.from_xy(minx, miny, zoom)
            upper = EsriTile.from_xy(maxx, maxy, zoom)
            tile_type = EsriTile
        else:
            lower = TmTile.from_lonlat(miny, minx, zoom)
            upper = TmTile.from_lonlat(maxy, maxx, zoom)
            tile_type = TmTile
        min_col = lower.col
        min_row = min(lower.row, upper.row)
        max_row = max(lower.row, upper.row)
        num_cols = _mod(upper.col - lower.col, size) + 1
        num_rows = max_row - min_row + 1
        return {
            'zoom': zoom, 'num_columns': num_cols, 'num_rows': num_rows,
            'min_row': min_row, 'max_row': max_row,
            'min_column': min_col, 'max_column': upper.col,
            'tile_count': num_cols * num_rows, 'tile_type': tile_type,
        }

    def tiles(self, zoom, provider):
        stats = self.rectangular_stats(zoom, provider)
        size = 1 << zoom
        tile_type = stats['tile_type']
        if provider == 'Wayback':
            aoi = self.geometry_source('Wayback')
        else:
            aoi = self._geometry
        output = []
        for r in range(stats['num_rows']):
            row = (stats['min_row'] + r) % size
            for c in range(stats['num_columns']):
                col = (stats['min_column'] + c) % size
                tile = tile_type(row, col, zoom)
                if provider == 'Wayback':
                    tile_geom = ogr.CreateGeometryFromWkt(tile.polygon_wkt_source())
                else:
                    tile_geom = ogr.CreateGeometryFromWkt(tile.polygon_wkt_wgs84())
                if tile_geom is not None and tile_geom.Intersects(aoi):
                    output.append(tile)
        return output


def as_multipolygon(geometry):
    if geometry is None or geometry.IsEmpty():
        return None
    geometry_type = geometry.GetGeometryType()
    if geometry_type == ogr.wkbMultiPolygon:
        return geometry.Clone()
    if geometry_type == ogr.wkbPolygon:
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        multi.AddGeometry(geometry)
        return multi
    if geometry_type == ogr.wkbGeometryCollection:
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        added = False
        for i in range(geometry.GetGeometryCount()):
            part = geometry.GetGeometryRef(i)
            part_type = part.GetGeometryType()
            if part_type == ogr.wkbPolygon:
                multi.AddGeometry(part)
                added = True
            elif part_type == ogr.wkbMultiPolygon:
                for j in range(part.GetGeometryCount()):
                    multi.AddGeometry(part.GetGeometryRef(j))
                added = True
        return multi if added else None
    return None


def union_cascaded(geometry):
    """Return a unioned multipolygon, falling back to the input on failure."""
    if geometry is None:
        return None
    source = as_multipolygon(geometry)
    if source is None:
        return None
    try:
        merged = source.UnionCascaded()
    except Exception:  # noqa: BLE001 - GEOS errors fall back to unmerged polygons
        merged = None
    if merged is None or merged.IsEmpty():
        return source
    result = as_multipolygon(merged)
    return result if result is not None else source


_WORLD_EXTENSIONS = {
    '.jpg': '.jgw', '.jpeg': '.jgw', '.tif': '.tfw', '.tiff': '.tfw',
    '.png': '.pgw', '.gif': '.gfw', '.giff': '.gfw', '.jp2': '.j2w',
}


def world_file_path(image_path):
    path = Path(image_path)
    extension = path.suffix
    if not extension:
        return Path(str(path) + '.worldfile')
    mapped = _WORLD_EXTENSIONS.get(extension.lower(), extension + 'w')
    return path.with_suffix(mapped)


def write_world_file(image_path, transform):
    """Write a GDAL-convention (pixel-center) world file."""
    gt = [float(value) for value in transform]
    lines = (
        gt[1],
        gt[4],
        gt[2],
        gt[5],
        gt[0] + gt[1] / 2.0 + gt[2] / 2.0,
        gt[3] + gt[4] / 2.0 + gt[5] / 2.0,
    )
    path = world_file_path(image_path)
    path.write_text('\n'.join(repr(value) for value in lines) + '\n', encoding='ascii')
    return path
