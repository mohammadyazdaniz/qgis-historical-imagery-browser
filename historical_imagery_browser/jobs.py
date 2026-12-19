# SPDX-License-Identifier: GPL-3.0-or-later
"""Background jobs implementing info, availability, mosaic and tile exports."""
import concurrent.futures
import datetime
import json
import os
import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

from osgeo import gdal, ogr, osr

from . import __version__
from .commands import tiff_creation_options
from .geo import (
    WEB_MERCATOR_EQUATOR, TILE_SIZE, EsriTile, Region, TmTile,
    as_multipolygon, closest_match, epsg_wkt, format_iso, format_slash,
    parse_date_text, parse_dates_text, sort_by_nearest_dates, transform_geometry,
    union_cascaded, write_world_file,
)
from .keyhole import DbRoot
from .net import HttpClient, NetworkError
from .wayback import WayBack

NO_IMAGERY_MESSAGE = 'No dated imagery available within specified constraints.'
MAX_MOSAIC_PIXELS = 150_000_000
MAX_AVAILABILITY_TILES = 100_000


class JobCancelled(Exception):
    """Raised internally when the user cancels the running job."""


class JobContext:
    """Cancellation, logging, progress, worker count and shared HTTP client."""

    def __init__(self, cancel_check=None, log=None, progress=None, workers=3,
                 cache_dir=None, fetch=None):
        self.cancel_check = cancel_check or (lambda: False)
        self.log_callback = log
        self.progress_callback = progress
        self.workers = max(1, int(workers or 1))
        self.cache_dir = cache_dir
        self.fetch = fetch
        self._http = None
        self._http_lock = threading.Lock()

    def check(self):
        try:
            cancelled = bool(self.cancel_check())
        except Exception:  # noqa: BLE001 - a broken callback must not deadlock cancellation
            cancelled = False
        if cancelled:
            raise JobCancelled('Canceled')

    def log(self, message):
        if message is None:
            return
        if self.log_callback is not None:
            self.log_callback(str(message))

    def progress(self, fraction):
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(max(0.0, min(1.0, float(fraction))))
        except Exception:  # noqa: BLE001 - progress failures are not fatal
            pass

    def http_client(self):
        with self._http_lock:
            if self._http is None:
                self._http = HttpClient(cache_dir=self.cache_dir, fetch=self.fetch)
            return self._http


def iter_parallel(ctx, items, worker):
    """Yield worker(item) results concurrently with a bounded in-flight queue."""
    items = list(items)
    total = len(items)
    if total == 0:
        return
    workers = max(1, min(ctx.workers, total))
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix='hi-job')
    pending = set()
    next_index = 0
    limit = workers * 2

    def submit_next():
        nonlocal next_index
        while next_index < total and len(pending) < limit:
            item = items[next_index]
            next_index += 1
            pending.add(executor.submit(worker, item))

    try:
        submit_next()
        while pending:
            ctx.check()
            done, _ = concurrent.futures.wait(
                pending, timeout=0.2,
                return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                pending.remove(future)
                ctx.check()
                result = future.result()
                submit_next()
                yield result
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)


def _wgs84_srs():
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _parse_options_dates(options):
    return parse_dates_text(options.get('dates', ''))


def _format_date_list(dates):
    return ', '.join(format_iso(value) for value in dates)


class InfoJob:
    """Look up imagery dates at one point (TM or Esri Wayback)."""

    def __init__(self, provider, zoom, lat, lon):
        self.provider = provider
        self.zoom = int(zoom)
        self.lat = float(lat)
        self.lon = float(lon)

    def run(self, ctx):
        ctx.check()
        if self.provider not in ('TM', 'Wayback'):
            raise ValueError(f'Unsupported provider: {self.provider}')
        if not 1 <= self.zoom <= 23:
            raise ValueError('Zoom level must be between 1 and 23.')
        if not (-90 <= self.lat <= 90 and -180 <= self.lon <= 180):
            raise ValueError('Invalid location coordinate.')
        if self.provider == 'TM':
            return self._run_tm(ctx)
        return self._run_wayback(ctx)

    def _run_tm(self, ctx):
        root = DbRoot.load(ctx.http_client())
        tile = TmTile.from_lonlat(self.lat, self.lon, self.zoom)
        node = root.get_node(tile)
        features = []
        if node is not None:
            dated = [item for item in root.dated_tiles(node, tile) if item.date.year != 1]
            dated.sort(key=lambda item: item.date, reverse=True)
            for item in dated:
                props = {
                    'provider': 'TM',
                    'zoom_level': self.zoom,
                    'row': tile.row,
                    'column': tile.col,
                    'imagery_date': format_slash(item.date),
                    'quadtree_path': tile.path,
                    'tm_epoch': item.epoch,
                }
                copyright_text = root.provider_copyright(item.provider)
                if copyright_text:
                    props['tm_provider'] = copyright_text
                features.append({
                    'type': 'Feature',
                    'geometry': {'type': 'Point', 'coordinates': [self.lon, self.lat]},
                    'properties': props,
                })
        ctx.progress(1.0)
        return {'type': 'FeatureCollection', 'features': features}

    def _run_wayback(self, ctx):
        wayback = WayBack.load(ctx.http_client())
        tile = EsriTile.from_lonlat(self.lat, self.lon, self.zoom)
        features = []
        for dated in wayback.get_dates(tile):
            layer = dated.layer
            layer_date = format_slash(layer.date)
            capture_date = format_slash(dated.capture_date)
            props = {
                'provider': 'Wayback',
                'zoom_level': self.zoom,
                'row': tile.row,
                'column': tile.col,
                'imagery_date': capture_date,
                'wayback_layer_date': layer_date,
                'layer_date': layer_date,
                'wb_layer_date': layer_date,
                'wayback_provider': layer.title,
                'layer_name': layer.title,
                'wb_layer_name': layer.title,
                'layer_id': layer.id,
                'wb_layer_id': layer.id,
            }
            features.append({
                'type': 'Feature',
                'geometry': {'type': 'Point', 'coordinates': [self.lon, self.lat]},
                'properties': props,
            })
        ctx.progress(1.0)
        return {'type': 'FeatureCollection', 'features': features}


def _availability_dates(options):
    low = (options.get('min-date') or '').strip()
    high = (options.get('max-date') or '').strip()
    min_date = parse_date_text(low) if low else datetime.date.min
    max_date = (parse_date_text(high) if high
                else datetime.date.today() + datetime.timedelta(days=1))
    if min_date > max_date:
        raise ValueError('Min date must be less than or equal to max date.')
    return min_date, max_date


def _write_availability(staging_path, provider, zoom, features):
    staging = Path(staging_path)
    if staging.exists():
        try:
            staging.unlink()
        except OSError:
            pass
    driver = ogr.GetDriverByName('GeoJSON')
    if driver is None:
        raise RuntimeError('GDAL GeoJSON driver is not available.')
    dataset = driver.CreateDataSource(str(staging))
    if dataset is None:
        raise RuntimeError(f'Could not create availability GeoJSON at {staging}.')
    srs = _wgs84_srs()
    try:
        layer = dataset.CreateLayer('GEHI_Availability', srs, ogr.wkbMultiPolygon)
        if layer is None:
            raise RuntimeError('Could not create availability layer.')
        fields = [
            ('provider', ogr.OFTString, 7),
            ('zoom_level', ogr.OFTInteger, 2),
            ('image_date', ogr.OFTDate, 0),
            ('iscomplete', ogr.OFTInteger, 1),
        ]
        if provider == 'Wayback':
            fields += [
                ('layer_name', ogr.OFTString, 0),
                ('layer_id', ogr.OFTInteger, 0),
                ('layer_date', ogr.OFTDate, 0),
            ]
        for name, field_type, width in fields:
            definition = ogr.FieldDefn(name, field_type)
            if width:
                definition.SetWidth(width)
            layer.CreateField(definition)
        layer_definition = layer.GetLayerDefn()
        for item in features:
            feature = ogr.Feature(layer_definition)
            geometry = item['geometry']
            geometry.AssignSpatialReference(srs)
            feature.SetGeometry(geometry)
            feature.SetField('provider', provider)
            feature.SetField('zoom_level', int(zoom))
            date_value = item['date']
            feature.SetField('image_date', date_value.year, date_value.month,
                             date_value.day, 0, 0, 0, 0)
            feature.SetField('iscomplete', 1 if item['is_complete'] else 0)
            if provider == 'Wayback':
                layer_info = item['layer']
                feature.SetField('layer_name', layer_info.title)
                feature.SetField('layer_id', int(layer_info.id))
                layer_date = layer_info.date
                feature.SetField('layer_date', layer_date.year, layer_date.month,
                                 layer_date.day, 0, 0, 0, 0)
            layer.CreateFeature(feature)
        dataset.FlushCache()
    finally:
        layer = None
        dataset = None


class AvailabilityJob:
    """Query dated imagery coverage and write a GeoJSON availability layer."""

    def __init__(self, options, region_wkt, staging_path):
        self.options = dict(options)
        self.region_wkt = region_wkt
        self.staging_path = Path(staging_path)

    def run(self, ctx):
        provider = self.options.get('provider')
        zoom = int(self.options.get('zoom', 1))
        if provider not in ('TM', 'Wayback'):
            raise ValueError(f'Unsupported provider: {provider}')
        if provider == 'Wayback' and zoom < 10:
            raise RuntimeError('Esri provides no data for zoom levels below 10.')
        if not 1 <= zoom <= 23:
            raise ValueError('Zoom level must be between 1 and 23.')
        min_date, max_date = _availability_dates(self.options)
        region = Region(self.region_wkt)
        if provider == 'TM':
            features = self._run_tm(ctx, region, zoom, min_date, max_date)
        else:
            features = self._run_wayback(ctx, region, zoom, min_date, max_date)
        if not features:
            ctx.log(NO_IMAGERY_MESSAGE)
            raise RuntimeError(NO_IMAGERY_MESSAGE)
        ctx.check()
        _write_availability(self.staging_path, provider, zoom, features)
        ctx.progress(1.0)
        return {'output': str(self.staging_path), 'features': len(features)}

    def _run_tm(self, ctx, region, zoom, min_date, max_date):
        region_tiles = region.tiles(zoom, 'TM')
        if not region_tiles:
            return []
        if len(region_tiles) > MAX_AVAILABILITY_TILES:
            raise ValueError(
                f'The area spans {len(region_tiles):,} tiles at zoom {zoom}. '
                'Reduce the zoom level or area for an availability query.')
        root = DbRoot.load(ctx.http_client())
        complete_only = bool(self.options.get('complete'))

        def collect(tile):
            ctx.check()
            node = root.get_node(tile)
            if node is None:
                return tile, []
            dates = []
            seen = set()
            for dated in root.dated_tiles(node, tile):
                if dated.date.year == 1:
                    continue
                if min_date <= dated.date <= max_date and dated.date not in seen:
                    seen.add(dated.date)
                    dates.append(dated.date)
            return tile, dates

        date_tiles = {}
        processed = 0
        total = len(region_tiles)
        for tile, dates in iter_parallel(ctx, region_tiles, collect):
            for value in dates:
                date_tiles.setdefault(value, {})[(tile.row, tile.col)] = tile
            processed += 1
            ctx.progress(0.85 * processed / total)
        selected = []
        for value in sorted(date_tiles, reverse=True):
            tiles = list(date_tiles[value].values())
            complete = len(tiles) == total
            if complete_only and not complete:
                continue
            selected.append((value, tiles, complete))
        if not selected:
            return []
        root.clear_cache()
        features = []
        for index, (value, tiles, complete) in enumerate(selected):
            ctx.check()
            multi = ogr.Geometry(ogr.wkbMultiPolygon)
            for tile in tiles:
                tile_geom = ogr.CreateGeometryFromWkt(tile.polygon_wkt_wgs84())
                if tile_geom is not None:
                    multi.AddGeometry(tile_geom)
            merged = union_cascaded(multi)
            if merged is None:
                continue
            features.append({
                'geometry': merged,
                'date': value,
                'is_complete': complete,
            })
            ctx.progress(0.85 + 0.14 * (index + 1) / len(selected))
        return features

    def _run_wayback(self, ctx, region, zoom, min_date, max_date):
        wayback = WayBack.load(ctx.http_client())
        aoi_3857 = region.geometry_source('Wayback')
        complete_only = bool(self.options.get('complete'))
        layers = sorted((layer for layer in wayback.layers if layer.date >= min_date),
                        key=lambda layer: layer.date)
        cancel_after = None
        selected = []
        if layers:
            for index, layer in enumerate(layers):
                ctx.check()
                if cancel_after is not None and layer.date > cancel_after:
                    ctx.progress(0.45 * (index + 1) / len(layers))
                    continue
                dates = wayback.get_dates_on_layer(layer, aoi_3857, zoom)
                in_range = [item for item in dates
                            if min_date <= item.source_date <= max_date]
                if not in_range:
                    if any(item.source_date > max_date for item in dates):
                        if cancel_after is None or layer.date < cancel_after:
                            cancel_after = layer.date
                elif not complete_only:
                    selected.extend(in_range)
                elif len(in_range) == 1 and in_range[0].is_complete:
                    selected.append(in_range[0])
                ctx.progress(0.45 * (index + 1) / len(layers))
        if not selected:
            return []

        def fetch_region(item):
            ctx.check()
            return item, wayback.get_dated_region(item, aoi_3857)

        results = []
        processed = 0
        for item, geometry in iter_parallel(ctx, selected, fetch_region):
            if geometry is not None:
                results.append((item, geometry))
            processed += 1
            ctx.progress(0.45 + 0.40 * processed / len(selected))

        groups = {}
        for item, geometry in results:
            multi = as_multipolygon(geometry)
            if multi is None:
                continue
            group = groups.setdefault(item.layer.id, {'layer': item.layer, 'dates': {}})
            entry = group['dates'].get(item.source_date)
            if entry is None:
                entry = {
                    'geometry': ogr.Geometry(ogr.wkbMultiPolygon),
                    'is_complete': item.is_complete,
                }
                group['dates'][item.source_date] = entry
            for index in range(multi.GetGeometryCount()):
                entry['geometry'].AddGeometry(multi.GetGeometryRef(index))

        ordered_layers = sorted((group['layer'] for group in groups.values()),
                                key=lambda layer: layer.date)
        features = []
        total_entries = sum(len(groups[layer.id]['dates']) for layer in ordered_layers)
        done = 0
        for layer in ordered_layers:
            group = groups[layer.id]
            for value in sorted(group['dates']):
                ctx.check()
                entry = group['dates'][value]
                merged = union_cascaded(entry['geometry'])
                if merged is None:
                    continue
                wgs84 = transform_geometry(merged, 3857, 4326)
                multi = as_multipolygon(wgs84)
                if multi is None:
                    continue
                features.append({
                    'geometry': multi,
                    'date': value,
                    'is_complete': entry['is_complete'],
                    'layer': layer,
                })
                done += 1
                if total_entries:
                    ctx.progress(0.85 + 0.14 * done / total_entries)
        return features


def jpeg_to_array(data, expected_size=TILE_SIZE):
    """Decode JPEG bytes to an HxWx3 uint8 array using GDAL /vsimem."""
    import numpy as np
    mem_path = f'/vsimem/hi-tile-{uuid4().hex}.jpg'
    dataset = None
    try:
        gdal.FileFromMemBuffer(mem_path, data)
        try:
            dataset = gdal.OpenEx(mem_path, gdal.OF_RASTER, ['JPEG'])
        except RuntimeError as exc:
            raise ValueError('Could not decode JPEG tile.') from exc
        if dataset is None:
            raise ValueError('Could not decode JPEG tile.')
        width, height = dataset.RasterXSize, dataset.RasterYSize
        if width != expected_size or height != expected_size:
            raise ValueError(f'Unexpected tile size {width}x{height}.')
        array = dataset.ReadAsArray()
        if array.ndim == 2:
            array = np.repeat(array[:, :, None], 3, axis=2)
        elif array.shape[0] == 1:
            array = np.repeat(array[0][:, :, None], 3, axis=2)
        elif array.shape[0] >= 3:
            array = np.transpose(array[:3], (1, 2, 0))
        else:
            raise ValueError('Unsupported JPEG band layout.')
        if array.dtype != np.uint8:
            array = array.astype(np.uint8)
        return np.ascontiguousarray(array)
    finally:
        dataset = None
        try:
            gdal.Unlink(mem_path)
        except RuntimeError:
            pass


def resize_tile_array(array, got_tile, target_tile):
    """Replicate a lower-zoom tile into the target tile's 256x256 footprint."""
    import numpy as np
    if got_tile.level == target_tile.level:
        return array
    dim_scale = 1 << (target_tile.level - got_tile.level)
    side = TILE_SIZE // dim_scale
    diff_x = target_tile.col - got_tile.col * dim_scale
    diff_y = target_tile.row - got_tile.row * dim_scale
    x_start = diff_x * side
    x_end = x_start + side
    y_start = diff_y * side
    y_end = y_start + side
    if not getattr(got_tile, 'rows_increase_to_south', False):
        y_start, y_end = TILE_SIZE - y_end, TILE_SIZE - y_start
    if min(x_start, y_start) < 0 or max(x_end, y_end) > TILE_SIZE:
        raise ValueError('Parent tile cannot cover the requested tile.')
    crop = array[y_start:y_end, x_start:x_end, :]
    resized = np.repeat(np.repeat(crop, dim_scale, axis=0), dim_scale, axis=1)
    return np.ascontiguousarray(resized)


def _draw_source_array_into_mosaic(image, placed, tile, array, raster_x, raster_y, width, height):
    """Composite a 256x256 source array into the mosaic at the target tile."""
    gpx_x, gpx_y = tile.pixel_origin()
    if gpx_x + TILE_SIZE < raster_x:
        gpx_x += TILE_SIZE << tile.level
    read_x = max(0, raster_x - gpx_x)
    read_y = max(0, raster_y - gpx_y)
    write_x = gpx_x + read_x - raster_x
    write_y = gpx_y + read_y - raster_y
    size_x = min(TILE_SIZE - read_x, width - write_x)
    size_y = min(TILE_SIZE - read_y, height - write_y)
    if size_x <= 0 or size_y <= 0:
        return False
    image[write_y:write_y + size_y, write_x:write_x + size_x, :] = \
        array[read_y:read_y + size_y, read_x:read_x + size_x, :]
    placed[write_y:write_y + size_y, write_x:write_x + size_x] = True
    return True


def _creation_options_for(options):
    raw = options.get('creation_options') or []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(';') if part.strip()]
    return tiff_creation_options(list(raw))


def _srs_for_epsg(epsg):
    srs = osr.SpatialReference()
    if srs.ImportFromEPSG(int(epsg)) != 0:
        raise ValueError(f'Invalid EPSG code: {epsg}.')
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _target_srs(crs_text):
    srs = osr.SpatialReference()
    if srs.SetFromUserInput(str(crs_text or 'EPSG:4326')) != 0:
        raise ValueError('Invalid output CRS.')
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def _empty_tile_result(tile, message=None, network_errors=0, got_tile=None):
    return {
        'tile': tile,
        'bytes': None,
        'tile_date': None,
        'layer_date': None,
        'got_tile': got_tile if got_tile is not None else tile,
        'message': message,
        'network_errors': network_errors,
    }


def _tm_mosaic_worker(ctx, root, tile, desired, match):
    got = tile
    node = None
    while True:
        ctx.check()
        node = root.get_node(got)
        if node is not None or tile.level - got.level >= 2 or got.level < 2:
            break
        got = got.parent()
    if node is None:
        return _empty_tile_result(
            tile, f'No imagery available for tile at {tile.center_text}', got_tile=got)
    candidates = sort_by_nearest_dates(root.dated_tiles(node, got), desired, match)
    network_errors = 0
    for result in candidates:
        ctx.check()
        dated = result.element
        if match == 'Exact' and not result.exact:
            return _empty_tile_result(
                tile,
                f'Exact date match not found for tile at {tile.center_text}. '
                f'Closest layer date found: {format_iso(dated.date)}',
                network_errors, got)
        try:
            raw = root.get_asset(dated)
        except NetworkError:
            network_errors += 1
            continue
        message = None
        if got.level != tile.level:
            if dated.date == datetime.date.min:
                message = (f'Substituting level {got.level} default imagery of unknown date '
                           f'for tile at {tile.center_text}')
            else:
                message = (f'Substituting level {got.level} imagery from '
                           f'{format_iso(dated.date)} for tile at {tile.center_text}')
        elif not result.exact:
            if dated.date == datetime.date.min:
                message = f'Substituting default imagery of unknown date for tile at {tile.center_text}'
            else:
                message = (f'Substituting imagery from {format_iso(dated.date)} '
                           f'for tile at {tile.center_text}')
        return {
            'tile': tile,
            'bytes': raw,
            'tile_date': dated.date,
            'layer_date': None,
            'got_tile': got,
            'message': message,
            'network_errors': network_errors,
        }
    return _empty_tile_result(
        tile, f'No imagery available for tile at {tile.center_text}', network_errors, got)


def _esri_mosaic_capture_worker(ctx, wayback, tile, desired, match):
    got = tile
    dmr = None
    while True:
        ctx.check()
        dmr = closest_match(wayback.get_dates(got), desired, match)
        if dmr is not None or tile.level - got.level >= 2 or got.level < 2:
            break
        got = got.parent()
    if dmr is None:
        return _empty_tile_result(
            tile, f'No imagery available for tile at {tile.center_text}', got_tile=got)
    dated = dmr.element
    if match == 'Exact' and not dmr.exact:
        return _empty_tile_result(
            tile,
            f'Could not find an exact date match for tile at {tile.center_text} '
            f'Closest tile date found: {format_iso(dated.capture_date)}',
            0, got)
    try:
        raw = wayback.download_tile(dated.layer, dated.tile)
    except NetworkError:
        return _empty_tile_result(
            tile, f'No imagery available for tile at {tile.center_text}', 1, got)
    if got.level != tile.level:
        message = (f'Substituting level {got.level} imagery from '
                   f'{format_iso(dated.capture_date)} for tile at {tile.center_text}')
    elif not dmr.exact:
        message = (f'Substituting imagery from {format_iso(dated.capture_date)} '
                   f'for tile at {tile.center_text}')
    else:
        message = None
    return {
        'tile': tile,
        'bytes': raw,
        'tile_date': dated.capture_date,
        'layer_date': dated.layer.date,
        'got_tile': got,
        'message': message,
        'network_errors': 0,
    }


def _esri_mosaic_layer_worker(ctx, wayback, tile, layer):
    got = tile
    network_errors = 0
    while tile.level - got.level < 2 and got.level >= 2:
        ctx.check()
        try:
            raw = wayback.download_tile(layer, got)
        except NetworkError:
            network_errors += 1
            got = got.parent()
            continue
        message = None
        if got.level != tile.level:
            message = (f'Substituting level {got.level} imagery from {layer.title} '
                       f'for tile at {tile.center_text}')
        return {
            'tile': tile,
            'bytes': raw,
            'tile_date': datetime.date.min,
            'layer_date': layer.date,
            'got_tile': got,
            'message': message,
            'network_errors': network_errors,
        }
    return _empty_tile_result(
        tile, f'No imagery available for tile at {tile.center_text}', network_errors, got)


class MosaicJob:
    """Download tiles and assemble a warped GeoTIFF mosaic."""

    def __init__(self, options, region_wkt, staging_path):
        self.options = dict(options)
        self.region_wkt = region_wkt
        self.staging_path = Path(staging_path)

    def _select_layer(self, wayback, desired, match):
        matches = sort_by_nearest_dates(wayback.layers, desired, match)
        if not matches:
            raise RuntimeError('No layers found')
        selected = matches[0]
        if match == 'Exact' and not selected.exact:
            raise RuntimeError(
                'Exact layer date match not found. Closest layer date found: '
                + format_iso(selected.element.date))
        return selected.element

    def run(self, ctx):
        import numpy as np
        options = self.options
        provider = options.get('provider')
        if provider not in ('TM', 'Wayback'):
            raise ValueError(f'Unsupported provider: {provider}')
        zoom = int(options.get('zoom', 1))
        if not 1 <= zoom <= 23:
            raise ValueError('Zoom level must be between 1 and 23.')
        desired = _parse_options_dates(options)
        match = options.get('date_match', 'Closest')
        if match not in ('Closest', 'Exact', 'ClosestBefore', 'ClosestAfter'):
            raise ValueError(f'Unsupported date matching mode: {match}')
        target_crs = options.get('crs', 'EPSG:4326')
        _target_srs(target_crs)
        region = Region(self.region_wkt)
        tiles = region.tiles(zoom, provider)
        if not tiles:
            raise RuntimeError('No imagery tiles intersect the selected area at this zoom level.')
        source_epsg = 4326 if provider == 'TM' else 3857
        equator = 360.0 if provider == 'TM' else WEB_MERCATOR_EQUATOR
        minx, maxx, miny, maxy = region.envelope_source(provider)
        global_pixels = TILE_SIZE * (1 << zoom)
        pixel_left = (0.5 + minx / equator) * global_pixels
        pixel_right = (0.5 + maxx / equator) * global_pixels
        pixel_top = (0.5 - maxy / equator) * global_pixels
        pixel_bottom = (0.5 - miny / equator) * global_pixels
        raster_x = int(round(pixel_left))
        raster_y = int(round(pixel_top))
        width = int(round(pixel_right - pixel_left))
        height = int(round(pixel_bottom - pixel_top))
        if width < 0:
            width += global_pixels
        if width <= 0 or height <= 0:
            raise ValueError('The selected area is too small at this zoom level to form a mosaic.')
        if width * height > MAX_MOSAIC_PIXELS:
            raise ValueError(
                f'The mosaic would be {width:,} x {height:,} pixels, which is too large '
                'to build in memory. Reduce the zoom level or selected area, or export tiles.')
        transform = (minx, equator / global_pixels, 0.0, maxy, 0.0, -equator / global_pixels)

        http = ctx.http_client()
        is_wayback = provider == 'Wayback'
        if is_wayback:
            wayback = WayBack.load(http)
            selected_layer = None
            if options.get('layer_dates'):
                selected_layer = self._select_layer(wayback, desired, match)
                ctx.log(f'Using Wayback layer {selected_layer.title}')
                worker = lambda tile: _esri_mosaic_layer_worker(
                    ctx, wayback, tile, selected_layer)
            else:
                worker = lambda tile: _esri_mosaic_capture_worker(
                    ctx, wayback, tile, desired, match)
        else:
            root = DbRoot.load(http)
            worker = lambda tile: _tm_mosaic_worker(ctx, root, tile, desired, match)

        image = np.zeros((height, width, 3), dtype=np.uint8)
        placed = np.zeros((height, width), dtype=bool)
        downloaded = 0
        placed_count = 0
        network_errors = 0
        total = len(tiles)
        processed = 0
        for result in iter_parallel(ctx, tiles, worker):
            processed += 1
            if result.get('message'):
                ctx.log(result['message'])
            network_errors += int(result.get('network_errors', 0))
            raw = result.get('bytes')
            if raw is not None:
                downloaded += 1
                tile = result['tile']
                array = jpeg_to_array(raw)
                got = result.get('got_tile') or tile
                if got.level != tile.level:
                    array = resize_tile_array(array, got, tile)
                if _draw_source_array_into_mosaic(
                        image, placed, tile, array, raster_x, raster_y, width, height):
                    placed_count += 1
            ctx.progress(0.90 * processed / total)
        ctx.check()
        ctx.log(f'{downloaded} of {total} tiles downloaded.')
        if downloaded == 0:
            raise RuntimeError('No imagery tiles were downloaded for the selected area and dates.')
        if placed_count == 0:
            raise RuntimeError('None of the downloaded tiles overlap the output mosaic.')
        ctx.check()

        source_wkt = epsg_wkt(source_epsg)
        memory_driver = gdal.GetDriverByName('MEM')
        memory = memory_driver.Create('', width, height, 3, gdal.GDT_Byte)
        if memory is None:
            raise RuntimeError('Could not allocate the mosaic raster in memory.')
        try:
            memory.SetGeoTransform(transform)
            memory.SetProjection(source_wkt)
            for band in range(3):
                memory.GetRasterBand(band + 1).WriteArray(image[:, :, band])

            # Rasterize the AOI in the provider's source CRS on the same pixel grid.
            aoi_geometry = region.geometry_source(provider).Clone()
            vector_driver = ogr.GetDriverByName('MEM') or ogr.GetDriverByName('Memory')
            vector_source = vector_driver.CreateDataSource('')
            vector_srs = _srs_for_epsg(source_epsg)
            vector_layer = vector_source.CreateLayer('aoi', vector_srs, ogr.wkbMultiPolygon)
            if aoi_geometry.GetGeometryType() == ogr.wkbPolygon:
                multi_aoi = ogr.Geometry(ogr.wkbMultiPolygon)
                multi_aoi.AddGeometry(aoi_geometry)
                aoi_geometry = multi_aoi
            aoi_geometry.AssignSpatialReference(vector_srs)
            aoi_feature = ogr.Feature(vector_layer.GetLayerDefn())
            aoi_feature.SetGeometry(aoi_geometry)
            vector_layer.CreateFeature(aoi_feature)
            aoi_feature = None
            aoi_raster = memory_driver.Create('', width, height, 1, gdal.GDT_Byte)
            if aoi_raster is None:
                raise RuntimeError('Could not allocate the area mask in memory.')
            aoi_raster.SetGeoTransform(transform)
            aoi_raster.SetProjection(source_wkt)
            aoi_raster.GetRasterBand(1).Fill(0)
            try:
                gdal.RasterizeLayer(aoi_raster, [1], vector_layer, burn_values=[255])
            except RuntimeError as exc:
                raise RuntimeError(f'Could not rasterize the selected area: {exc}') from exc
            aoi_array = aoi_raster.GetRasterBand(1).ReadAsArray()
            mask_array = np.where(placed & (aoi_array != 0), 255, 0).astype(np.uint8)
            aoi_raster = None
            vector_layer = None
            vector_source = None
            try:
                memory.GetRasterBand(1).CreateMaskBand(gdal.GMF_PER_DATASET)
                memory.GetRasterBand(1).GetMaskBand().WriteArray(mask_array)
            except RuntimeError as exc:
                raise RuntimeError(f'Could not create the mosaic mask: {exc}') from exc
            del image, placed, mask_array, aoi_array

            ctx.check()
            ctx.progress(0.95)
            staging = self.staging_path
            staging.parent.mkdir(parents=True, exist_ok=True)
            creation = _creation_options_for(options)
            try:
                warped = gdal.Warp(
                    str(staging), memory, format='GTiff', dstSRS=target_crs,
                    resampleAlg='cubic', outputType=gdal.GDT_Byte,
                    creationOptions=creation, multithread=True,
                    warpOptions=['OPTIMIZE_SIZE=TRUE', f'NUM_THREADS={ctx.workers}'])
            except RuntimeError as exc:
                raise RuntimeError(f'GDAL could not create the GeoTIFF mosaic: {exc}') from exc
            if warped is None:
                message = gdal.GetLastErrorMsg() or 'unknown GDAL error'
                raise RuntimeError(f'GDAL could not create the GeoTIFF mosaic: {message}')
            transform_out = list(warped.GetGeoTransform())
            scale = float(options.get('scale', 1.0))
            offset_x = float(options.get('offset_x', 0.0))
            offset_y = float(options.get('offset_y', 0.0))
            if options.get('scale_first'):
                transform_out = [value * scale for value in transform_out]
            transform_out[0] += offset_x
            transform_out[3] += offset_y
            if not options.get('scale_first'):
                transform_out = [value * scale for value in transform_out]
            warped.SetGeoTransform(tuple(transform_out))
            warped.FlushCache()
            warped = None
            write_world_file(staging, transform_out)
        finally:
            memory = None
        ctx.progress(1.0)
        return {
            'output': str(self.staging_path),
            'downloaded': downloaded,
            'placed': placed_count,
            'tiles': total,
            'network_errors': network_errors,
        }


class _TileDumpDatabase:
    def __init__(self, path, provider, zoom, output_directory, region_wkt, command_line):
        self.connection = sqlite3.connect(str(path))
        self.connection.execute('PRAGMA foreign_keys=ON')
        self.connection.executescript(
            'CREATE TABLE IF NOT EXISTS dump_operations ('
            'dump_operation_id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'provider TEXT, zoom_level INTEGER, output_directory TEXT, '
            'command_line TEXT, region_wkt TEXT);'
            'CREATE TABLE IF NOT EXISTS dumped_tiles ('
            'dumped_tile_id INTEGER PRIMARY KEY AUTOINCREMENT, '
            'dump_operation_id INTEGER REFERENCES dump_operations(dump_operation_id) '
            'ON DELETE CASCADE, row INTEGER, column INTEGER, date TEXT, '
            'saved_file TEXT, tile_perimeter_wkt TEXT);'
            'CREATE INDEX IF NOT EXISTS IX_dumped_tiles_dump_operation_id '
            'ON dumped_tiles (dump_operation_id);'
        )
        cursor = self.connection.execute(
            'INSERT INTO dump_operations '
            '(provider, zoom_level, output_directory, command_line, region_wkt) '
            'VALUES (?, ?, ?, ?, ?)',
            (provider, int(zoom), output_directory, command_line, region_wkt))
        self.operation_id = cursor.lastrowid
        self.connection.commit()
        self._pending = 0

    def add_tile(self, row, column, date_text, saved_file, perimeter_wkt):
        self.connection.execute(
            'INSERT INTO dumped_tiles '
            '(dump_operation_id, row, column, date, saved_file, tile_perimeter_wkt) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            (self.operation_id, int(row), int(column), date_text, saved_file, perimeter_wkt))
        self._pending += 1
        if self._pending >= 25:
            self.connection.commit()
            self._pending = 0

    def close(self):
        try:
            self.connection.commit()
        finally:
            self.connection.close()


def _tm_dump_worker(ctx, root, tile, desired, match):
    ctx.check()
    node = root.get_node(tile)
    if node is None:
        return _empty_tile_result(tile, f'No imagery available for tile at {tile.center_text}')
    candidates = sort_by_nearest_dates(root.dated_tiles(node, tile), desired, match)
    network_errors = 0
    for result in candidates:
        ctx.check()
        dated = result.element
        if match == 'Exact' and not result.exact:
            return _empty_tile_result(
                tile,
                f'Exact date match not found for tile at {tile.center_text}. '
                f'Closest tile date found: {format_iso(dated.date)}',
                network_errors)
        try:
            raw = root.get_asset(dated)
        except NetworkError:
            network_errors += 1
            continue
        message = None if result.exact else (
            f'Substituting imagery from {format_iso(dated.date)} for tile at {tile.center_text}')
        return {
            'tile': tile,
            'bytes': raw,
            'tile_date': dated.date,
            'layer_date': None,
            'got_tile': tile,
            'message': message,
            'network_errors': network_errors,
        }
    return _empty_tile_result(
        tile, f'No imagery available for tile at {tile.center_text}', network_errors)


def _esri_dump_capture_worker(ctx, wayback, tile, desired, match):
    ctx.check()
    dmr = closest_match(wayback.get_dates(tile), desired, match)
    if dmr is None:
        return _empty_tile_result(tile, f'No imagery available for tile at {tile.center_text}')
    dated = dmr.element
    if match == 'Exact' and not dmr.exact:
        return _empty_tile_result(
            tile,
            f'Could not find an exact date match for tile at {tile.center_text} '
            f'Closest tile date found: {format_iso(dated.capture_date)}')
    try:
        raw = wayback.download_tile(dated.layer, dated.tile)
    except NetworkError:
        return _empty_tile_result(
            tile, f'No imagery available for tile at {tile.center_text}', 1)
    message = None if dmr.exact else (
        f'Substituting imagery from {format_iso(dated.capture_date)} '
        f'for tile at {tile.center_text}')
    return {
        'tile': tile,
        'bytes': raw,
        'tile_date': dated.capture_date,
        'layer_date': dated.layer.date,
        'got_tile': tile,
        'message': message,
        'network_errors': 0,
    }


def _esri_dump_layer_worker(ctx, wayback, tile, layer):
    ctx.check()
    try:
        raw = wayback.download_tile(layer, tile)
    except NetworkError:
        return _empty_tile_result(
            tile, f'No imagery available for tile at {tile.center_text}', 1)
    tile_date = wayback.get_date(layer, tile)
    return {
        'tile': tile,
        'bytes': raw,
        'tile_date': tile_date,
        'layer_date': layer.date,
        'got_tile': tile,
        'message': None,
        'network_errors': 0,
    }


class TilesJob:
    """Dump JPEG tiles with world files, optional warping and SQLite metadata."""

    def __init__(self, options, region_wkt):
        self.options = dict(options)
        self.region_wkt = region_wkt

    def _select_layer(self, wayback, desired, match):
        matches = sort_by_nearest_dates(wayback.layers, desired, match)
        if not matches:
            raise RuntimeError('No layers found')
        selected = matches[0]
        if match == 'Exact' and not selected.exact:
            raise RuntimeError(
                'Exact layer date match not found. Closest layer date found: '
                + format_iso(selected.element.date))
        return selected.element

    def run(self, ctx):
        options = self.options
        provider = options.get('provider')
        if provider not in ('TM', 'Wayback'):
            raise ValueError(f'Unsupported provider: {provider}')
        zoom = int(options.get('zoom', 1))
        if not 1 <= zoom <= 23:
            raise ValueError('Zoom level must be between 1 and 23.')
        desired = _parse_options_dates(options)
        match = options.get('date_match', 'Closest')
        if match not in ('Closest', 'Exact', 'ClosestBefore', 'ClosestAfter'):
            raise ValueError(f'Unsupported date matching mode: {match}')
        source_value = options.get('source')
        if not source_value:
            raise ValueError('Missing tile output directory.')
        source = Path(source_value)
        source.mkdir(parents=True, exist_ok=True)
        target_crs_text = options.get('crs', 'EPSG:4326')
        target_srs = _target_srs(target_crs_text)
        source_epsg = 4326 if provider == 'TM' else 3857
        source_srs = _srs_for_epsg(source_epsg)
        needs_warp = target_srs.IsSame(source_srs) == 0
        region = Region(self.region_wkt)
        tiles = region.tiles(zoom, provider)
        if not tiles:
            raise RuntimeError('No imagery tiles intersect the selected area at this zoom level.')

        database = None
        if options.get('dump_db'):
            command_line = (f'historical_imagery_browser {__version__} {provider} '
                            f'zoom={zoom} format={options.get("format", "jpeg_tiles")}')
            database = _TileDumpDatabase(
                options['dump_db'], provider, zoom, str(source_value),
                self.region_wkt, command_line)
        total = len(tiles)
        downloaded = 0
        saved = 0
        network_errors = 0
        processed = 0
        try:
            http = ctx.http_client()
            if provider == 'Wayback':
                wayback = WayBack.load(http)
                if options.get('layer_dates'):
                    selected_layer = self._select_layer(wayback, desired, match)
                    ctx.log(f'Using Wayback layer {selected_layer.title}')
                    worker = lambda tile: _esri_dump_layer_worker(
                        ctx, wayback, tile, selected_layer)
                else:
                    worker = lambda tile: _esri_dump_capture_worker(
                        ctx, wayback, tile, desired, match)
            else:
                root = DbRoot.load(http)
                worker = lambda tile: _tm_dump_worker(ctx, root, tile, desired, match)

            for result in iter_parallel(ctx, tiles, worker):
                processed += 1
                if result.get('message'):
                    ctx.log(result['message'])
                network_errors += int(result.get('network_errors', 0))
                raw = result.get('bytes')
                if raw is not None:
                    downloaded += 1
                    tile = result['tile']
                    tile_date = result.get('tile_date') or datetime.date.min
                    layer_date = result.get('layer_date')
                    if layer_date is not None:
                        filename = (f'z={zoom}-col={tile.col}-row={tile.row}-'
                                    f'{format_iso(tile_date)}-layer={format_iso(layer_date)}.jpg')
                    else:
                        filename = (f'z={zoom}-col={tile.col}-row={tile.row}-'
                                    f'{format_iso(tile_date)}.jpg')
                    path = source / filename
                    try:
                        if needs_warp:
                            _warp_tile_to_jpeg(raw, tile, source_epsg, target_crs_text, path)
                        else:
                            path.write_bytes(raw)
                            write_world_file(path, tile.geotransform())
                    except Exception as exc:  # noqa: BLE001 - keep exporting other tiles
                        ctx.log(f'Failed to save tile at {tile.center_text}: {exc}')
                    else:
                        saved += 1
                        if database is not None:
                            date_field = layer_date if layer_date is not None else tile_date
                            database.add_tile(
                                tile.row, tile.col, format_iso(date_field),
                                filename, tile.perimeter_wkt_wgs84())
                ctx.progress(0.98 * processed / total)
            ctx.check()
            ctx.log(f'{saved} of {total} tiles saved.')
        finally:
            if database is not None:
                database.close()
        ctx.progress(1.0)
        return {
            'tiles': total,
            'downloaded': downloaded,
            'saved': saved,
            'network_errors': network_errors,
            'source': str(source),
        }


def _warp_tile_to_jpeg(raw, tile, source_epsg, target_crs, target_path):
    import numpy as np
    array = jpeg_to_array(raw)
    memory = gdal.GetDriverByName('MEM').Create('', TILE_SIZE, TILE_SIZE, 3, gdal.GDT_Byte)
    if memory is None:
        raise RuntimeError('Could not create temporary tile dataset.')
    temp = target_path.with_name(f'.hi-{uuid4().hex}.part.jpg')
    try:
        memory.SetGeoTransform(tile.geotransform())
        memory.SetProjection(epsg_wkt(source_epsg))
        for band in range(3):
            memory.GetRasterBand(band + 1).WriteArray(array[:, :, band])
        try:
            warped = gdal.Warp(
                str(temp), memory, format='JPEG', dstSRS=target_crs,
                resampleAlg='cubic', outputType=gdal.GDT_Byte,
                creationOptions=['QUALITY=75', 'WRITE_EXIF_METADATA=NO'])
        except RuntimeError as exc:
            raise RuntimeError(f'GDAL warp failed: {exc}') from exc
        if warped is None:
            raise RuntimeError('GDAL warp failed: ' + (gdal.GetLastErrorMsg() or 'unknown GDAL error'))
        transform = list(warped.GetGeoTransform())
        warped.FlushCache()
        warped = None
        os.replace(temp, target_path)
        write_world_file(target_path, transform)
    finally:
        memory = None
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass
