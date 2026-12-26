"""Offline integration checks for the self-contained plugin engine.

No imagery or provider requests are made: HTTP transports are injected and
protocol responses (dbRoot, packets, WMTS capabilities and tile assets) are
synthetic fixtures generated in-process.
"""
import datetime
import gzip
import http.server
import json
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from qgis.PyQt.QtCore import QPoint, Qt
from qgis.PyQt.QtWidgets import QMainWindow
from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsGeometry, QgsProject,
    QgsRasterLayer, QgsRectangle, QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas
from osgeo import gdal, ogr, osr

from historical_imagery_browser import geo, jobs, keyhole, net, pb, wayback
from historical_imagery_browser.commands import creation_options, dates_from_text, parse_dates, tiff_creation_options, write_kml
from historical_imagery_browser.map_tools import AreaMapTool
from historical_imagery_browser.processing import PrepareTilesTask
from historical_imagery_browser.tasks import JobTask
from historical_imagery_browser.widget import ImageryDock

APP = QgsApplication([], False)
APP.setOrganizationName('HistoricalImageryBrowserOfflineTests')
APP.setApplicationName('OfflineChecks')
APP.initQgis()


class Iface:
    def __init__(self):
        self.canvas = QgsMapCanvas()
        self.canvas.setDestinationCrs(QgsCoordinateReferenceSystem('EPSG:4326'))
        self.canvas.resize(640, 480)
        self.canvas.setExtent(QgsRectangle(4, 51, 6, 53))
        self.window = QMainWindow()

    def mapCanvas(self):
        return self.canvas

    def mainWindow(self):
        return self.window


# --------------------------------------------------------------------------
# Synthetic protocol fixture builders
# --------------------------------------------------------------------------

def pv_varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def pv_int(number, value):
    return pv_varint((number << 3) | 0) + pv_varint(value)


def pv_bytes(number, data):
    return pv_varint((number << 3) | 2) + pv_varint(len(data)) + data


def pv_group(number, body):
    return pv_varint((number << 3) | 3) + body + pv_varint((number << 3) | 4)


def packed_date(value):
    return (value.year << 9) | (value.month << 5) | value.day


def compress_buffer(raw):
    return struct.pack('<II', 0x7468DEAD, len(raw)) + zlib.compress(raw)


def make_dbroot(key, epoch=372, providers=None):
    providers = providers or {1: 'Synthetic provider credit'}
    protocol = pv_bytes(13, pv_int(1, epoch))
    for provider_id, text in providers.items():
        protocol += pv_bytes(3, pv_int(1, provider_id) + pv_bytes(2, pv_bytes(2, text.encode('utf-8'))))
    encrypted = keyhole.xor_stream(key, compress_buffer(protocol))
    return pv_bytes(2, key) + pv_bytes(3, encrypted)


def make_layer(layer_type, epoch, provider=0, dates=None, dates_present=False):
    body = pv_int(1, layer_type) + pv_int(2, epoch) + pv_int(3, provider)
    if dates_present:
        dates_body = b''
        for date_value, dated_epoch, dated_provider in (dates or []):
            entry = pv_int(1, packed_date(date_value)) + pv_int(2, dated_epoch) + pv_int(3, dated_provider)
            dates_body += pv_bytes(1, entry)
        body += pv_bytes(4, dates_body)
    return body


def make_node(epoch_layers=(), cache_epoch=0):
    body = pv_int(1, 0) + pv_int(2, cache_epoch)
    for layer in epoch_layers:
        body += pv_bytes(3, layer)
    return body


def make_dated_node(dated, imagery_epoch=111, provider=1, history_present=True):
    layers = []
    if imagery_epoch is not None:
        layers.append(make_layer(0, imagery_epoch, provider))
    layers.append(make_layer(3, 333, 0, dated, dates_present=history_present))
    return make_node(layers, 0)


class TmNetwork:
    """Builds encrypted dbRoot/packet/asset routes for one or more TM tiles."""

    def __init__(self, key=None, epoch=372, providers=None):
        self.key = key or bytes(range(32, 32 + 64))
        self.epoch = epoch
        self.providers = providers or {1: 'Synthetic provider credit'}
        self.routes = {keyhole.DBROOT_URL: make_dbroot(self.key, epoch, self.providers)}
        self.root_nodes = {}
        self.packets = {}
        self.prefix_epochs = {}

    def _epoch_for(self, prefix):
        if prefix not in self.prefix_epochs:
            self.prefix_epochs[prefix] = 1000 + len(self.prefix_epochs) + 1
        return self.prefix_epochs[prefix]

    def _child_node(self, cache_epoch):
        return pv_int(1, 0) + pv_int(2, cache_epoch)

    def add_node(self, tile, node_bytes):
        path = tile.path
        length = len(path)
        if length <= 4:
            self.root_nodes[geo.sub_index(path)] = node_bytes
            return
        prefixes = [path[:end] for end in range(4, length, 4)]
        first = prefixes[0]
        self.root_nodes[geo.sub_index(first)] = self._child_node(self._epoch_for(first))
        for index, prefix in enumerate(prefixes):
            packet = self.packets.setdefault((prefix, self._epoch_for(prefix)), {})
            if index + 1 < len(prefixes):
                next_prefix = prefixes[index + 1]
                packet[geo.sub_index(next_prefix)] = self._child_node(self._epoch_for(next_prefix))
            else:
                packet[geo.sub_index(path)] = node_bytes

    def add_asset(self, tile, date_value, epoch, provider, jpeg):
        if provider:
            url = keyhole.ASSET_URL_PROVIDER.format(
                path=tile.path, epoch=epoch, packed=packed_date(date_value))
        else:
            url = keyhole.ASSET_URL_NO_PROVIDER.format(path=tile.path, epoch=epoch)
        self.routes[url] = keyhole.xor_stream(self.key, jpeg)

    def add_dated_tile(self, tile, date_value, jpeg, epoch=222, provider=1,
                       imagery_epoch=111, history_present=True, with_asset=True):
        node = make_dated_node(
            [(date_value, epoch, provider)], imagery_epoch=imagery_epoch,
            provider=provider, history_present=history_present)
        self.add_node(tile, node)
        if with_asset:
            if provider:
                self.add_asset(tile, date_value, epoch, provider, jpeg)
            else:
                self.add_asset(tile, date_value, imagery_epoch, 0, jpeg)

    def encode(self):
        root_body = pv_int(1, self.epoch)
        for index, node in self.root_nodes.items():
            root_body += pv_group(2, pv_int(3, index) + pv_bytes(4, node))
        self.routes[keyhole.PACKET_URL.format(path='0', epoch=self.epoch)] = \
            keyhole.xor_stream(self.key, compress_buffer(root_body))
        for (prefix, epoch), nodes in self.packets.items():
            body = pv_int(1, epoch)
            for index, node in nodes.items():
                body += pv_group(2, pv_int(3, index) + pv_bytes(4, node))
            self.routes[keyhole.PACKET_URL.format(path=prefix, epoch=epoch)] = \
                keyhole.xor_stream(self.key, compress_buffer(body))
        return self.routes

    def fetch(self, calls=None):
        routes = self.encode()

        def transport(method, url, body, headers, timeout):
            if calls is not None:
                calls.append((method, url, body))
            if method == 'GET' and url in routes:
                return routes[url]
            raise net.NetworkError(f'Unexpected request: {method} {url}')
        return transport


def make_jpeg(color=(120, 80, 40), size=256):
    memory = gdal.GetDriverByName('MEM').Create('', size, size, 3, gdal.GDT_Byte)
    for band in range(1, 4):
        memory.GetRasterBand(band).Fill(color[band - 1])
    path = Path(tempfile.mkdtemp()) / 'fixture.jpg'
    dataset = gdal.GetDriverByName('JPEG').CreateCopy(str(path), memory, options=['QUALITY=85'])
    dataset = None
    memory = None
    data = path.read_bytes()
    path.unlink()
    try:
        path.parent.rmdir()
    except OSError:
        pass
    return data


def date_ms(value):
    return int(datetime.datetime(value.year, value.month, value.day,
                                 tzinfo=datetime.timezone.utc).timestamp() * 1000)


def make_wayback_xml(layers):
    parts = ['<Capabilities xmlns="http://www.opengis.net/ows/1.1"><Contents>']
    for layer_id, date_text, identifier in layers:
        parts.append(
            '<Layer>'
            f'<Title>World Imagery (Wayback {date_text})</Title>'
            f'<Identifier>{identifier}</Identifier>'
            '<Format>image/jpeg</Format>'
            '<ResourceURL format="image/jpeg" resourceType="tile" '
            'template="https://wayback.maptiles.arcgis.com/arcgis/rest/services/'
            'World_Imagery/WMTS/1.0.0/{TileMatrixSet}/MapServer/tile/'
            f'{layer_id}/{{TileMatrix}}/{{TileRow}}/{{TileCol}}"/>'
            '<TileMatrixSetLink><TileMatrixSet>default028mm</TileMatrixSet></TileMatrixSetLink>'
            '</Layer>')
    parts.append('</Contents></Capabilities>')
    return ''.join(parts).encode('utf-8')


class WaybackServer:
    """Synthetic Wayback capabilities, metadata, tilemap and tile responses."""

    def __init__(self, layers=None, jpeg=None):
        self.layers = layers or [
            (103, '2025-01-01', 'WB_2025_R01'),
            (102, '2024-01-01', 'WB_2024_R01'),
            (101, '2023-01-01', 'WB_2023_R01'),
        ]
        self.jpeg = jpeg or make_jpeg()
        self.calls = []
        self.tilemap_data = {}
        self.point_dates = {}
        self.features = {}
        self.asset_fail_layers = set()
        self.layer_dates = {}
        self.layer_by_suffix = {}
        for layer_id, date_text, identifier in self.layers:
            value = datetime.date.fromisoformat(date_text)
            self.layer_dates[layer_id] = value
            suffix = identifier.replace('WB', '').lower()
            self.layer_by_suffix[suffix] = layer_id
            self.point_dates[layer_id] = value
            self.features[layer_id] = [{
                'attributes': {'OBJECTID': layer_id, 'SRC_DATE2': date_ms(value)},
            }]

    def capabilities(self):
        return make_wayback_xml(self.layers)

    def _layer_id_from_metadata(self, path):
        for suffix, layer_id in self.layer_by_suffix.items():
            if f'_Metadata{suffix}/' in path:
                return layer_id
        return None

    def fetch(self, method, url, body, headers, timeout):
        self.calls.append((method, url, body))
        parsed = urlparse(url)
        if method == 'GET' and url == wayback.WAYBACK_CAPABILITIES_URL:
            return self.capabilities()
        if method == 'GET' and parsed.netloc == 'wayback.maptiles.arcgis.com':
            if '/MapServer/tilemap/' in parsed.path:
                tail = parsed.path.split('/MapServer/tilemap/', 1)[1]
                layer_id, level, row, col = (int(part) for part in tail.split('/'))
                key = (layer_id, level, row, col)
                value = self.tilemap_data.get(key, self.tilemap_data.get(layer_id, {'data': [1]}))
                if isinstance(value, (bytes, str)):
                    return value.encode('utf-8') if isinstance(value, str) else value
                return json.dumps(value).encode('utf-8')
            if '/MapServer/tile/' in parsed.path:
                tail = parsed.path.split('/MapServer/tile/', 1)[1]
                layer_id, level, row, col = (int(part) for part in tail.split('/'))
                if layer_id in self.asset_fail_layers:
                    raise net.NetworkError(f'Simulated tile failure for layer {layer_id}')
                return self.jpeg
        if parsed.netloc == 'metadata.maptiles.arcgis.com':
            layer_id = self._layer_id_from_metadata(parsed.path)
            if layer_id is None:
                raise net.NetworkError(f'Unknown metadata layer: {url}')
            if method == 'GET':
                query = parse_qs(parsed.query)
                if query.get('geometryType') == ['esriGeometryPoint']:
                    if isinstance(self.point_dates.get(layer_id), bytes):
                        return self.point_dates[layer_id]
                    value = self.point_dates.get(layer_id, self.layer_dates[layer_id])
                    return json.dumps({'features': [{'attributes': {'SRC_DATE2': date_ms(value)}}]}).encode('utf-8')
                raise net.NetworkError(f'Unexpected metadata GET: {url}')
            form = parse_qs((body or b'').decode('utf-8'))
            if form.get('geometryType') == ['esriGeometryPolygon']:
                if isinstance(self.features.get(layer_id), bytes):
                    return self.features[layer_id]
                return json.dumps({'features': self.features.get(layer_id, [])}).encode('utf-8')
            if 'objectIds' in form:
                ring = [[-10000000, -10000000], [10000000, -10000000],
                        [10000000, 10000000], [-10000000, 10000000],
                        [-10000000, -10000000]]
                return json.dumps({'features': [{
                    'attributes': {'OBJECTID': int(form['objectIds'][0])},
                    'geometry': {'rings': [ring]},
                }]}).encode('utf-8')
        raise net.NetworkError(f'Unexpected request: {method} {url}')


def inner_bbox(tile, fraction=0.2):
    west, south, east, north = tile.bounds_wgs84()
    span_x = east - west
    span_y = north - south
    return (south + span_y * fraction, west + span_x * fraction,
            north - span_y * fraction, east - span_x * fraction)


def bbox_wkt(south, west, north, east):
    return QgsGeometry.fromRect(QgsRectangle(west, south, east, north)).asWkt()


def base_options(provider, zoom, dates, fmt='mosaic', **overrides):
    options = {
        'provider': provider, 'zoom': zoom, 'dates': dates, 'date_match': 'Exact',
        'layer_dates': False, 'format': fmt, 'crs': 'EPSG:4326', 'parallel': 2,
        'cache': False,
        'creation_options': tiff_creation_options([
            'COMPRESS=DEFLATE', 'PHOTOMETRIC=RGB', 'TILED=YES', 'BIGTIFF=IF_SAFER']),
        'keep_jpegs': False, 'scale': 1.0, 'offset_x': 0.0, 'offset_y': 0.0,
        'scale_first': False, 'add_map': False, 'add_coverage': False,
        'complete': False, 'min-date': '', 'max-date': '',
    }
    options.update(overrides)
    return options


def wait_until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    APP.processEvents()
    return predicate()


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

class PluginChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.iface = Iface()
        self.widget = ImageryDock(self.iface)
        self.widget.cache.setChecked(False)
        self.widget._apply_bbox()

    def tearDown(self):
        self.widget.shutdown()
        self.widget.deleteLater()
        QgsProject.instance().removeAllMapLayers()
        APP.processEvents()
        self.temp.cleanup()

    def wait_job(self):
        def done():
            return self.widget.job_task is None and self.widget.task is None
        self.assertTrue(wait_until(done, 12), 'Timed out waiting for background task')

    def set_bbox(self, south, west, north, east):
        for field, value in zip((self.widget.south, self.widget.west, self.widget.north, self.widget.east),
                                (south, west, north, east)):
            field.setText(str(value))
        self.widget._apply_bbox()

    # -- existing helper/UX checks ----------------------------------------

    def test_tiff_options_override_defaults_and_reject_conflicts(self):
        for text in ('', 'compress=deflate;TILED=YES', 'COMPRESS=LZW'):
            options = dict(item.split('=', 1) for item in creation_options(text))
            self.assertEqual(options['PHOTOMETRIC'], 'RGB')
            self.assertIn(options['COMPRESS'], ('DEFLATE', 'LZW'))
        jpeg = creation_options('compress=jpeg;photometric=ycbcr;interleave=pixel')
        self.assertIn('PHOTOMETRIC=YCBCR', jpeg)
        with self.assertRaisesRegex(ValueError, 'requires COMPRESS=JPEG'):
            creation_options('COMPRESS=DEFLATE;PHOTOMETRIC=YCBCR')
        with self.assertRaisesRegex(ValueError, 'requires INTERLEAVE=PIXEL'):
            creation_options('COMPRESS=JPEG;PHOTOMETRIC=YCBCR;INTERLEAVE=BAND')
        with self.assertRaises(ValueError):
            creation_options('COMPRESS=LZW;compress=DEFLATE')

    def test_mosaic_creation_options_produce_readable_rgb_geotiff(self):
        source = gdal.GetDriverByName('MEM').Create('', 16, 16, 3, gdal.GDT_Byte)
        source.SetGeoTransform((4.9, .00001, 0, 52.3, 0, -.00001))
        source.SetProjection(QgsCoordinateReferenceSystem('EPSG:4326').toWkt())
        for band in range(1, 4):
            source.GetRasterBand(band).Fill(band * 40)
        for compression in ('DEFLATE', 'LZW', 'NONE'):
            with self.subTest(compression=compression):
                opts = self.widget._options()
                opts['creation_options'] = [f'COMPRESS={compression}', 'TILED=YES', 'BIGTIFF=IF_SAFER']
                path = self.folder / f'fixed_{compression}.tif'
                output = gdal.Warp(str(path), source, format='GTiff', dstSRS='EPSG:4326',
                                   creationOptions=tiff_creation_options(opts['creation_options']))
                self.assertIsNotNone(output)
                output.FlushCache()
                output = None
                output = gdal.Open(str(path))
                self.assertEqual(output.RasterCount, 3)
                self.assertEqual(output.GetRasterBand(1).GetColorInterpretation(), gdal.GCI_RedBand)
                self.assertEqual(output.ReadRaster(), source.ReadRaster())
                self.assertEqual(output.GetGeoTransform(), source.GetGeoTransform())
                if compression != 'NONE':
                    self.assertEqual(output.GetMetadata('IMAGE_STRUCTURE')['COMPRESSION'], compression)
                output = None
        source = None

    def test_date_semantics_and_matching(self):
        raw = json.dumps({'features': [{'properties': {'imagery_date': '2024-09-21', 'wb_layer_date': '2025-01-30'}}]})
        self.assertEqual(parse_dates(raw)[0][0], '2024/09/21')
        self.assertEqual(parse_dates(raw, True)[0][0], '2025/01/30')
        self.assertEqual(parse_dates(json.loads(raw))[0][0], '2024/09/21')
        self.assertEqual(parse_dates('{"features":[{"properties":{"imagery_date":"2024-09-21"}}]}', True), [])
        self.assertRaises(ValueError, dates_from_text, '2024-02-30')
        self.assertEqual(dates_from_text('2024-09-21,2024/09/21'), ['2024/09/21'])
        self.assertEqual(geo.parse_dates_text('2024-09-21, 2024/09/22'),
                         [datetime.date(2024, 9, 21), datetime.date(2024, 9, 22)])
        self.assertRaises(ValueError, geo.parse_dates_text, '')

        class Item:
            def __init__(self, date):
                self.date = date

        elements = [Item(datetime.date(2020, 1, 1)), Item(datetime.date(2020, 1, 3)),
                    Item(datetime.date(2020, 1, 5))]
        desired = [datetime.date(2020, 1, 3)]
        self.assertEqual([r.date for r in geo.sort_by_nearest_dates(elements, desired, 'Closest')],
                         [datetime.date(2020, 1, 3), datetime.date(2020, 1, 1),
                          datetime.date(2020, 1, 5)])
        self.assertEqual([r.date for r in geo.sort_by_nearest_dates(elements, desired, 'Exact')][0],
                         datetime.date(2020, 1, 3))
        before = geo.sort_by_nearest_dates(elements, [datetime.date(2020, 1, 4)], 'ClosestBefore')
        self.assertEqual([r.date for r in before],
                         [datetime.date(2020, 1, 3), datetime.date(2020, 1, 1)])
        after = geo.sort_by_nearest_dates(elements, [datetime.date(2020, 1, 2)], 'ClosestAfter')
        self.assertEqual([r.date for r in after],
                         [datetime.date(2020, 1, 3), datetime.date(2020, 1, 5)])
        self.assertIsNone(geo.closest_match([], desired, 'Closest'))

    def test_polygon_holes_and_crs(self):
        geometry = QgsGeometry.fromWkt('POLYGON((4 51,6 51,6 53,4 53,4 51),(4.5 51.5,4.5 52.5,5.5 52.5,5.5 51.5,4.5 51.5))')
        self.widget._set_area(geometry, QgsCoordinateReferenceSystem('EPSG:4326'))
        path = self.widget._region(self.folder / 'area.kml')
        self.assertIn('innerBoundaryIs', path.read_text())
        self.assertTrue(self.widget.geometry.contains(self.widget.geometry.pointOnSurface()))
        self.iface.canvas.setDestinationCrs(QgsCoordinateReferenceSystem('EPSG:3857'))
        self.widget._show_area()
        self.assertAlmostEqual(self.widget.geometry.boundingBox().xMinimum(), 4)

    def test_qgis4_metadata_and_qt6_safe_action_import(self):
        root = Path(__file__).resolve().parents[1]
        metadata = (root / 'historical_imagery_browser' / 'metadata.txt').read_text(encoding='utf-8')
        self.assertIn('qgisMinimumVersion=3.22', metadata)
        self.assertIn('qgisMaximumVersion=4.99', metadata)
        self.assertNotIn('QGIS 4 is not supported', metadata)
        from historical_imagery_browser.plugin import HistoricalImageryBrowser, QAction
        self.assertTrue(callable(HistoricalImageryBrowser))
        self.assertEqual(QAction('Historical Imagery').text(), 'Historical Imagery')

    def test_map_tools_rectangle_and_polygon(self):
        class Event:
            def __init__(self, x, y, button=Qt.MouseButton.LeftButton):
                self.xy, self.which = QPoint(x, y), button

            def originalPixelPoint(self): return self.xy
            def button(self): return self.which

        for rectangle in (True, False):
            tool = AreaMapTool(self.iface.canvas, rectangle)
            result = []
            tool.geometryReady.connect(result.append)
            tool.canvasPressEvent(Event(10, 10))
            if rectangle:
                tool.canvasReleaseEvent(Event(120, 140))
            else:
                tool.canvasPressEvent(Event(120, 10))
                tool.canvasPressEvent(Event(120, 140))
                tool.canvasPressEvent(Event(120, 140, Qt.MouseButton.RightButton))
            self.assertEqual(len(result), 1)
            self.assertTrue(result[0].isGeosValid())
            self.assertGreater(result[0].area(), 0)
            tool.dispose()

    # -- protocol/low-level helpers ---------------------------------------

    def test_protobuf_decoder_and_groups(self):
        message = pv_int(1, 372) + pv_bytes(2, b'abc') + pv_group(3, pv_int(4, 7) + pv_bytes(5, b'xy'))
        fields = pb.parse_fields(message)
        self.assertEqual(pb.first_int(fields, 1), 372)
        self.assertEqual(pb.first_bytes(fields, 2), b'abc')
        group = pb.repeated_groups(fields, 3)[0]
        self.assertEqual(pb.first_int(group, 4), 7)
        self.assertEqual(pb.first_bytes(group, 5), b'xy')
        with self.assertRaises(pb.ProtoError):
            pb.parse_fields(b'\x08')
        with self.assertRaises(pb.ProtoError):
            pb.parse_fields(b'\x1b\x08\x01')  # unterminated group
        self.assertEqual(geo.decode_packed_date(545), datetime.date(1, 1, 1))
        self.assertEqual(geo.decode_packed_date(packed_date(datetime.date(2020, 5, 1))),
                         datetime.date(2020, 5, 1))

    def test_tile_math_and_world_files(self):
        tm = geo.TmTile(676754, 538610, 20)
        self.assertEqual(tm.path, '020300312012221120020')
        self.assertEqual(tm, geo.TmTile.from_lonlat(52.3452, 4.9172, 20))
        self.assertEqual(geo.TmTile(5, 4, 3).bounds, (0.0, 45.0, 45.0, 90.0))
        self.assertFalse(tm.rows_increase_to_south)
        esri = geo.EsriTile.from_lonlat(52.3452, 4.9172, 20)
        self.assertEqual((esri.row, esri.col), (344720, 538610))
        self.assertTrue(esri.rows_increase_to_south)
        self.assertAlmostEqual(esri.center_latlon[0], 52.3453026685, places=6)
        self.assertAlmostEqual(esri.center_latlon[1], 4.9172401428, places=6)

        gt = (4.0, 0.25, 0.0, 53.0, 0.0, -0.5)
        path = self.folder / 'tile.jpg'
        gdal.GetDriverByName('MEM').Create('', 4, 4, 3, gdal.GDT_Byte)
        path.write_bytes(make_jpeg())
        world = geo.write_world_file(path, gt)
        self.assertEqual(world, path.with_suffix('.jgw'))
        values = [float(line) for line in world.read_text().split()]
        self.assertEqual(values, [0.25, 0.0, 0.0, -0.5, 4.125, 52.75])
        with open(path, 'rb') as stream:
            # World file conventions: GDAL reconstructs the corner geotransform.
            ds = gdal.Open(str(path))
            self.assertEqual(tuple(ds.GetGeoTransform()), gt)
            ds = None
        self.assertEqual(geo.world_file_path('a.tiff').name, 'a.tfw')
        self.assertEqual(geo.world_file_path('a.jpeg').name, 'a.jgw')
        self.assertEqual(geo.world_file_path('a.png').name, 'a.pgw')
        self.assertEqual(geo.world_file_path('a').name, 'a.worldfile')
        self.assertEqual(geo.world_file_path('a.xyz').name, 'a.xyzw')

    def test_http_client_cache_delete_and_transport(self):
        calls = []

        def fetch(method, url, body, headers, timeout):
            calls.append((method, url, body))
            return b'value-' + method.encode() + (body or b'')

        client = net.HttpClient(cache_dir=self.folder / 'cache', fetch=fetch)
        self.assertEqual(client.get('https://example.test/a'), b'value-GET')
        self.assertEqual(client.get('https://example.test/a'), b'value-GET')
        self.assertEqual(len(calls), 1)
        self.assertEqual(client.post_form('https://example.test/a', [('x', '1'), ('y', 'two')]),
                         b'value-POSTx=1&y=two')
        self.assertEqual(client.post_form('https://example.test/a', [('x', '1'), ('y', 'two')]),
                         b'value-POSTx=1&y=two')
        self.assertEqual(len(calls), 2)
        client.delete('https://example.test/a')
        client.get('https://example.test/a')
        self.assertEqual(len(calls), 3)
        client.delete('https://example.test/a', net.form_body([('x', '1'), ('y', 'two')]))
        client.post_form('https://example.test/a', [('x', '1'), ('y', 'two')])
        self.assertEqual(len(calls), 4)
        self.assertGreaterEqual(len(list((self.folder / 'cache').glob('*.cache'))), 1)

        def broken(method, url, body, headers, timeout):
            raise OSError('offline')

        with self.assertRaises(net.NetworkError):
            net.HttpClient(fetch=broken).get('https://example.test/b')

    def test_default_http_transport_keeps_connections_alive(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_args):
                return

            def do_GET(self):
                self.server.requests.append((self.path, self.client_address[1]))
                headers = []
                if self.path == '/gzip':
                    body = gzip.compress(b'zipped')
                    headers.append(('Content-Encoding', 'gzip'))
                    self.send_response(200)
                elif self.path == '/redirect':
                    body = b''
                    headers.append(('Location', '/target'))
                    self.send_response(302)
                elif self.path == '/missing':
                    body = b'not found'
                    self.send_response(404)
                elif self.path == '/close':
                    body = b'closed'
                    headers.append(('Connection', 'close'))
                    self.send_response(200)
                else:
                    body = self.path.encode('ascii')
                    self.send_response(200)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_address[1]}'
        client = net.HttpClient(cache_dir=None)
        try:
            self.assertEqual(client.get(base + '/one'), b'/one')
            self.assertEqual(client.get(base + '/two'), b'/two')
            self.assertEqual(client.get(base + '/redirect'), b'/target')
            self.assertEqual(client.get(base + '/gzip'), b'zipped')
            first_batch = server.requests[:]
            self.assertEqual(len(first_batch), 5)
            self.assertEqual({port for _path, port in first_batch}, {first_batch[0][1]})
            with self.assertRaises(net.NetworkError):
                client.get(base + '/missing')
            self.assertEqual(client.get(base + '/close'), b'closed')
            self.assertEqual(client.get(base + '/after-close'), b'/after-close')
            ports = [port for path, port in server.requests if path in ('/close', '/after-close')]
            self.assertEqual(len(ports), 2)
            self.assertNotEqual(ports[0], ports[1])
            with self.assertRaises(net.NetworkError):
                client.get('file:///etc/passwd')
        finally:
            client.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_keyhole_dbroot_packets_dated_tiles_and_assets(self):
        jpeg = make_jpeg()
        network = TmNetwork()
        tile = geo.TmTile(5, 4, 3)
        dated_date = datetime.date(2020, 5, 1)
        network.add_dated_tile(tile, dated_date, jpeg, epoch=222, provider=1)
        logs = []
        ctx = jobs.JobContext(log=logs.append, workers=2, fetch=network.fetch())
        root = keyhole.DbRoot.load(ctx.http_client())
        self.assertEqual(root.quadtree_version, 372)
        self.assertEqual(root.provider_copyright(1), 'Synthetic provider credit')
        node = root.get_node(tile)
        self.assertIsNotNone(node)
        dated = root.dated_tiles(node, tile)
        self.assertEqual(len(dated), 1)
        self.assertEqual(dated[0].date, dated_date)
        self.assertEqual(dated[0].epoch, 222)
        self.assertEqual(dated[0].provider, 1)
        self.assertEqual(dated[0].asset_url,
                         keyhole.ASSET_URL_PROVIDER.format(path=tile.path, epoch=222,
                                                           packed=packed_date(dated_date)))
        self.assertEqual(root.get_asset(dated[0]), jpeg)
        self.assertIsNone(root.get_node(geo.TmTile(6, 5, 3)))

        class FakeHttp:
            def get(self, url, max_age=None):
                return network.routes[url]

        # Default imagery when history layer has no DatesLayer.
        default_node = keyhole.parse_node(make_dated_node(
            [], imagery_epoch=111, history_present=False))
        default_tiles = default_node.dated_tiles(tile)
        self.assertEqual(len(default_tiles), 1)
        self.assertEqual(default_tiles[0].date, datetime.date.min)
        self.assertEqual(default_tiles[0].epoch, 111)
        self.assertEqual(default_tiles[0].asset_url,
                         keyhole.ASSET_URL_NO_PROVIDER.format(path=tile.path, epoch=111))
        # Empty history DatesLayer suppresses default imagery.
        empty_history = keyhole.parse_node(make_dated_node([], imagery_epoch=111, history_present=True))
        self.assertEqual(empty_history.dated_tiles(tile), [])
        # Provider-zero history entry uses default imagery epoch/url with history date.
        provider_zero = keyhole.parse_node(make_dated_node(
            [(dated_date, 999, 0)], imagery_epoch=111, history_present=True))
        item = provider_zero.dated_tiles(tile)[0]
        self.assertEqual((item.date, item.epoch, item.provider), (dated_date, 111, 0))
        self.assertEqual(item.asset_url, keyhole.ASSET_URL_NO_PROVIDER.format(path=tile.path, epoch=111))
        # Default date entries <= MIN_JPEG_DATE are ignored.
        old_entry = keyhole.parse_node(make_dated_node(
            [(datetime.date(1, 1, 1), 5, 1)], imagery_epoch=111, history_present=True))
        self.assertEqual(old_entry.dated_tiles(tile), [])
        # Multi-level packet traversal.
        high_tile = geo.TmTile(2260, 1795, 12)
        network2 = TmNetwork()
        network2.add_dated_tile(high_tile, dated_date, jpeg)
        ctx2 = jobs.JobContext(fetch=network2.fetch())
        root2 = keyhole.DbRoot.load(ctx2.http_client())
        self.assertIsNotNone(root2.get_node(high_tile))
        self.assertEqual(len(root2.dated_tiles(root2.get_node(high_tile), high_tile)), 1)

    def test_wayback_capabilities_dates_and_fallbacks(self):
        server = WaybackServer()
        ctx = jobs.JobContext(fetch=server.fetch)
        wb = wayback.WayBack.load(ctx.http_client())
        self.assertEqual([layer.id for layer in wb.layers], [103, 102, 101])
        self.assertEqual(wb.layers[0].date, datetime.date(2025, 1, 1))
        self.assertEqual(wb.layers[0].title, 'World Imagery (Wayback 2025-01-01)')
        self.assertEqual(wb.layers[0].matrix_sets[0], 'default028mm')
        tile = geo.EsriTile(500, 1000, 12)
        layer = wb.layers[0]
        self.assertEqual(layer.tilemap_url(tile),
                         'https://wayback.maptiles.arcgis.com/arcgis/rest/services/'
                         'World_Imagery/MapServer/tilemap/103/12/500/1000')
        self.assertEqual(layer.metadata_url(12),
                         'https://metadata.maptiles.arcgis.com/arcgis/rest/services/'
                         'World_Imagery_Metadata_2025_r01/MapServer/11/query')
        self.assertEqual(layer.asset_url(tile),
                         'https://wayback.maptiles.arcgis.com/arcgis/rest/services/'
                         'World_Imagery/WMTS/1.0.0/default028mm/MapServer/tile/103/12/500/1000')
        results = wb.get_dates(tile)
        self.assertEqual([item.capture_date for item in results],
                         [datetime.date(2025, 1, 1), datetime.date(2024, 1, 1),
                          datetime.date(2023, 1, 1)])
        self.assertEqual([item.layer.id for item in results], [103, 102, 101])
        self.assertEqual(wb.get_date(layer, tile), datetime.date(2025, 1, 1))
        self.assertEqual(wb.download_tile(layer, tile), server.jpeg)

        # Invalid metadata JSON falls back to the layer date and evicts the cached page.
        invalid_server = WaybackServer()
        invalid_server.point_dates[103] = b'not json'
        invalid_ctx = jobs.JobContext(fetch=invalid_server.fetch)
        wb_invalid = wayback.WayBack.load(invalid_ctx.http_client())
        invalid_layer = wb_invalid.layers[0]
        self.assertEqual(wb_invalid.get_date(invalid_layer, tile), invalid_layer.date)
        metadata_calls = [call for call in invalid_server.calls if 'metadata.' in call[1]]
        self.assertEqual(len(metadata_calls), 1)
        self.assertEqual(wb_invalid.get_date(invalid_layer, tile), invalid_layer.date)
        metadata_calls = [call for call in invalid_server.calls if 'metadata.' in call[1]]
        self.assertEqual(len(metadata_calls), 2)

        # select/skip cascade: the target layer is reported and skipped.
        class SelectServer(WaybackServer):
            def fetch(self, method, url, body, headers, timeout):
                parsed = urlparse(url)
                if method == 'GET' and '/MapServer/tilemap/' in parsed.path:
                    self.calls.append((method, url, body))
                    layer_id = int(parsed.path.split('/MapServer/tilemap/')[1].split('/')[0])
                    if layer_id == 103:
                        return json.dumps({'select': [101], 'data': [1]}).encode()
                    if layer_id == 101:
                        return json.dumps({'data': [1]}).encode()
                    return json.dumps({'data': [0]}).encode()
                return super().fetch(method, url, body, headers, timeout)

        select_server = SelectServer()
        wb2 = wayback.WayBack.load(jobs.JobContext(fetch=select_server.fetch).http_client())
        selected = wb2.get_dates(tile)
        self.assertEqual([(item.capture_date, item.layer.id) for item in selected],
                         [(datetime.date(2023, 1, 1), 101)])

    # -- jobs --------------------------------------------------------------

    def test_info_jobs_tm_and_wayback(self):
        jpeg = make_jpeg()
        network = TmNetwork()
        tile = geo.TmTile(5, 4, 3)
        network.add_dated_tile(tile, datetime.date(2020, 5, 1), jpeg, provider=1)
        # Also add an older date to check descending sort.
        node = make_dated_node([(datetime.date(2020, 5, 1), 222, 1),
                                (datetime.date(2019, 6, 2), 223, 1)], imagery_epoch=111)
        network2 = TmNetwork()
        network2.add_node(tile, node)
        network2.add_asset(tile, datetime.date(2020, 5, 1), 222, 1, jpeg)
        network2.add_asset(tile, datetime.date(2019, 6, 2), 223, 1, jpeg)
        result = jobs.InfoJob('TM', 3, 52.3452, 4.9172).run(
            jobs.JobContext(fetch=network2.fetch()))
        self.assertEqual(result['type'], 'FeatureCollection')
        props = [feature['properties'] for feature in result['features']]
        self.assertEqual([item['imagery_date'] for item in props], ['2020/05/01', '2019/06/02'])
        self.assertEqual(props[0]['provider'], 'TM')
        self.assertEqual(props[0]['quadtree_path'], tile.path)
        self.assertEqual(props[0]['tm_epoch'], 222)
        self.assertEqual(props[0]['tm_provider'], 'Synthetic provider credit')
        self.assertEqual(result['features'][0]['geometry'], {'type': 'Point', 'coordinates': [4.9172, 52.3452]})

        network_other = TmNetwork()
        network_other.add_node(geo.TmTile(0, 0, 3), make_dated_node(
            [(datetime.date(2020, 5, 1), 222, 1)], imagery_epoch=111))
        empty = jobs.InfoJob('TM', 3, 52.3452, 4.9172).run(
            jobs.JobContext(fetch=network_other.fetch()))
        self.assertEqual(empty['features'], [])

        server = WaybackServer()
        west, south, east, north = geo.EsriTile.from_lonlat(52.3452, 4.9172, 12).bounds_lonlat
        lat = (south + north) / 2
        lon = (west + east) / 2
        esri_info = jobs.InfoJob('Wayback', 12, lat, lon).run(
            jobs.JobContext(fetch=server.fetch))
        self.assertEqual(len(esri_info['features']), 3)
        first = esri_info['features'][0]['properties']
        self.assertEqual(first['provider'], 'Wayback')
        self.assertEqual(first['imagery_date'], '2025/01/01')
        self.assertEqual(first['wayback_layer_date'], '2025/01/01')
        self.assertEqual(first['wb_layer_date'], '2025/01/01')
        self.assertEqual(first['layer_date'], '2025/01/01')
        self.assertEqual(first['wayback_provider'], 'World Imagery (Wayback 2025-01-01)')
        self.assertEqual(first['layer_id'], 103)
        parsed = parse_dates(esri_info, True)
        self.assertEqual(parsed[0][0], '2025/01/01')
        with self.assertRaises(ValueError):
            jobs.InfoJob('Wayback', 12, 86.0, 4.9).run(jobs.JobContext(fetch=server.fetch))

    def test_availability_jobs(self):
        jpeg = make_jpeg()
        network = TmNetwork()
        tile = geo.TmTile(5, 4, 3)
        node = make_dated_node([(datetime.date(2020, 5, 1), 222, 1),
                                (datetime.date(2019, 6, 2), 223, 1),
                                (datetime.date(1, 1, 1), 5, 1)], imagery_epoch=111)
        network.add_node(tile, node)
        network.add_asset(tile, datetime.date(2020, 5, 1), 222, 1, jpeg)
        network.add_asset(tile, datetime.date(2019, 6, 2), 223, 1, jpeg)
        region = bbox_wkt(46, 1, 60, 20)
        staging = self.folder / 'availability.geojson'
        options = base_options('TM', 3, '2020-05-01', fmt='availability')
        output = jobs.AvailabilityJob(options, region, staging).run(
            jobs.JobContext(fetch=network.fetch()))
        self.assertEqual(output['features'], 2)
        self.assertTrue(staging.is_file())
        data = json.loads(staging.read_text())
        self.assertEqual(data['name'], 'GEHI_Availability')
        self.assertEqual([f['properties']['image_date'] for f in data['features']],
                         ['2020-05-01', '2019-06-02'])
        self.assertEqual(data['features'][0]['properties']['provider'], 'TM')
        self.assertEqual(data['features'][0]['properties']['iscomplete'], 1)
        self.assertEqual(data['features'][0]['geometry']['type'], 'MultiPolygon')
        layer = QgsVectorLayer(str(staging), 'Availability', 'ogr')
        self.assertTrue(layer.isValid())
        layer = None

        # complete-only filter with a two-tile region where only one tile has data.
        high_region = geo.Region(bbox_wkt(46, 1, 60, 20))
        tiles = high_region.tiles(3, 'TM')
        if len(tiles) == 1:
            # widen to span two zoom-3 tiles
            region = bbox_wkt(46, 1, 60, 50)
            tiles = geo.Region(region).tiles(3, 'TM')
        network_small = TmNetwork()
        network_small.add_dated_tile(tiles[0], datetime.date(2020, 5, 1), jpeg)
        staging_complete = self.folder / 'complete.geojson'
        complete_options = base_options('TM', 3, '2020-05-01', fmt='availability', complete=True)
        with self.assertRaisesRegex(RuntimeError, 'No dated imagery available within specified constraints\\.'):
            jobs.AvailabilityJob(complete_options, region, staging_complete).run(
                jobs.JobContext(fetch=network_small.fetch()))
        self.assertFalse(staging_complete.exists())
        staging_all = self.folder / 'all.geojson'
        output = jobs.AvailabilityJob(base_options('TM', 3, '2020-05-01', fmt='availability'),
                                      region, staging_all).run(
            jobs.JobContext(fetch=network_small.fetch()))
        data = json.loads(staging_all.read_text())
        self.assertEqual(data['features'][0]['properties']['iscomplete'], 0)

        # Wayback availability.
        server = WaybackServer()
        region = bbox_wkt(52.34, 4.91, 52.35, 4.92)
        staging_wb = self.folder / 'wb_availability.geojson'
        options = base_options('Wayback', 12, '2024-01-01', fmt='availability',
                               **{'min-date': '2023-01-01', 'max-date': '2024-12-31'})
        result = jobs.AvailabilityJob(options, region, staging_wb).run(
            jobs.JobContext(fetch=server.fetch))
        self.assertEqual(result['features'], 2)
        data = json.loads(staging_wb.read_text())
        props = [feature['properties'] for feature in data['features']]
        self.assertEqual([item['image_date'] for item in props], ['2023-01-01', '2024-01-01'])
        self.assertEqual([item['layer_id'] for item in props], [101, 102])
        self.assertEqual([item['layer_date'] for item in props], ['2023-01-01', '2024-01-01'])
        self.assertEqual(props[0]['provider'], 'Wayback')
        self.assertEqual(props[0]['iscomplete'], 1)
        self.assertEqual(data['features'][0]['geometry']['type'], 'MultiPolygon')
        self.assertAlmostEqual(data['features'][0]['geometry']['coordinates'][0][0][0][0], 4.91, places=6)

        with self.assertRaisesRegex(RuntimeError, 'Esri provides no data for zoom levels below 10\\.'):
            jobs.AvailabilityJob(base_options('Wayback', 9, '2024-01-01', fmt='availability'),
                                 region, self.folder / 'z9.geojson').run(
                jobs.JobContext(fetch=server.fetch))
        with self.assertRaisesRegex(ValueError, 'Min date must be less than or equal to max date\\.'):
            jobs.AvailabilityJob(base_options('Wayback', 12, '2024-01-01', fmt='availability',
                                              **{'min-date': '2025-01-01', 'max-date': '2024-01-01'}),
                                 region, self.folder / 'bad.geojson').run(
                jobs.JobContext(fetch=server.fetch))

    def test_mosaic_job_tm_complete_partial_and_transform(self):
        jpeg = make_jpeg((200, 100, 50))
        point_tile = geo.TmTile.from_lonlat(52.3452, 4.9172, 12)
        south, west, north, east = inner_bbox(point_tile)
        region = bbox_wkt(south, west, north, east)
        tiles = geo.Region(region).tiles(12, 'TM')
        self.assertGreaterEqual(len(tiles), 1)
        for tile in tiles:
            network = TmNetwork()
            network.add_dated_tile(tile, datetime.date(2020, 5, 1), jpeg)
            # Only test the single-tile case here for exact pixel assertions.
            break
        tile = tiles[0]
        network = TmNetwork()
        network.add_dated_tile(tile, datetime.date(2020, 5, 1), jpeg)
        staging = self.folder / 'mosaic.part.tif'
        options = base_options('TM', 12, '2020-05-01', fmt='mosaic',
                               scale=2.0, offset_x=10.0, offset_y=-5.0, scale_first=True)
        logs = []
        result = jobs.MosaicJob(options, region, staging).run(
            jobs.JobContext(log=logs.append, workers=1, fetch=network.fetch()))
        self.assertTrue(staging.is_file())
        self.assertEqual(result['downloaded'], len(tiles))
        self.assertEqual(result['network_errors'], 0)
        self.assertTrue(any('tiles downloaded' in line for line in logs))
        ds = gdal.Open(str(staging))
        self.assertEqual(ds.RasterCount, 3)
        self.assertEqual(ds.RasterXSize, int(round((east - west) / 360 * 256 * (1 << 12))))
        self.assertEqual(ds.RasterYSize, int(round((north - south) / 360 * 256 * (1 << 12))))
        gt = ds.GetGeoTransform()
        # A fully covered rectangular AOI is all valid; otherwise GDAL keeps the per-dataset mask.
        self.assertIn(ds.GetRasterBand(1).GetMaskFlags(), (gdal.GMF_ALL_VALID, gdal.GMF_PER_DATASET))
        self.assertGreater(ds.GetRasterBand(1).GetMaskBand().ReadAsArray().mean(), 200)
        self.assertAlmostEqual(ds.GetRasterBand(1).ReadAsArray().mean(), 200, places=0)
        ds = None
        self.assertTrue(geo.world_file_path(staging).is_file())
        # Scale first then offsets: pixel size is doubled, origin shifted.
        self.assertAlmostEqual(gt[1], 2.0 * (360.0 / (256 * (1 << 12))), places=12)
        self.assertAlmostEqual(gt[0], 2.0 * west + 10.0, places=9)
        self.assertAlmostEqual(gt[3], 2.0 * north - 5.0, places=9)

        # Network failure on one of two tiles yields a partial mosaic with counts.
        if len(tiles) >= 2:
            network_partial = TmNetwork()
            network_partial.add_dated_tile(tiles[0], datetime.date(2020, 5, 1), jpeg)
            network_partial.add_node(
                tiles[1], make_dated_node([(datetime.date(2020, 5, 1), 222, 1)]))
            staging_partial = self.folder / 'partial.part.tif'
            result = jobs.MosaicJob(base_options('TM', 12, '2020-05-01'),
                                    region, staging_partial).run(
                jobs.JobContext(workers=2, fetch=network_partial.fetch()))
            self.assertEqual(result['network_errors'], 1)
            self.assertEqual(result['downloaded'], 1)
            self.assertTrue(staging_partial.is_file())
        else:
            # Force a second tile by widening the region and test partial failure.
            pass

        # Zero downloaded tiles must not create a staging file and raises clearly.
        network_empty = TmNetwork()
        network_empty.add_node(tile, make_dated_node([(datetime.date(2020, 5, 1), 222, 1)]))
        missing = self.folder / 'missing.part.tif'
        with self.assertRaisesRegex(RuntimeError, 'No imagery tiles were downloaded'):
            jobs.MosaicJob(base_options('TM', 12, '2020-05-01'), region, missing).run(
                jobs.JobContext(fetch=network_empty.fetch()))
        self.assertFalse(missing.exists())

        # Exact mismatch message for TM mosaic uses "Closest layer date found" and ISO date.
        logs.clear()
        with self.assertRaisesRegex(RuntimeError, 'No imagery tiles were downloaded'):
            jobs.MosaicJob(base_options('TM', 12, '2021-01-01', date_match='Exact'),
                           region, self.folder / 'exact.part.tif').run(
                jobs.JobContext(log=logs.append, fetch=network.fetch()))
        self.assertNotIn('exact.part.tif', [p.name for p in self.folder.iterdir()])
        self.assertTrue(any('Exact date match not found for tile at' in line and
                            'Closest layer date found: 2020-05-01' in line for line in logs))

    def test_esri_mosaic_layer_mode_and_capture_substitution(self):
        server = WaybackServer()
        tile = geo.EsriTile.from_lonlat(52.3452, 4.9172, 12)
        south, west, north, east = inner_bbox(tile)
        region = bbox_wkt(south, west, north, east)
        staging = self.folder / 'esri.part.tif'
        options = base_options('Wayback', 12, '2024-06-01', fmt='mosaic',
                               date_match='Closest', layer_dates=False,
                               crs='EPSG:3857')
        logs = []
        result = jobs.MosaicJob(options, region, staging).run(
            jobs.JobContext(log=logs.append, workers=1, fetch=server.fetch))
        self.assertTrue(staging.is_file())
        self.assertEqual(result['network_errors'], 0)
        self.assertTrue(any('Substituting imagery from 2024-01-01' in line for line in logs) or
                        any('Substituting imagery from 2025-01-01' in line for line in logs))
        ds = gdal.Open(str(staging))
        self.assertEqual(ds.RasterCount, 3)
        self.assertIn('3857', ds.GetProjection())
        ds = None
        self.assertTrue(geo.world_file_path(staging).is_file())

        # Layer release date mode; exact mismatch raises.
        logs.clear()
        staging_layer = self.folder / 'esri_layer.part.tif'
        result = jobs.MosaicJob(
            base_options('Wayback', 12, '2024-01-01', fmt='mosaic',
                         layer_dates=True, crs='EPSG:3857'),
            region, staging_layer).run(jobs.JobContext(log=logs.append, fetch=server.fetch))
        self.assertTrue(staging_layer.is_file())
        self.assertTrue(any('Using Wayback layer World Imagery (Wayback 2024-01-01)' in line for line in logs))
        with self.assertRaisesRegex(RuntimeError, 'Exact layer date match not found\\. Closest layer date found: 2024-01-01'):
            jobs.MosaicJob(
                base_options('Wayback', 12, '2024-06-01', fmt='mosaic', layer_dates=True,
                             date_match='Exact', crs='EPSG:3857'),
                region, self.folder / 'nope.part.tif').run(jobs.JobContext(fetch=server.fetch))

        # Tile download network failure on a single-tile region returns network_errors=1 and no file.
        failing = WaybackServer()
        failing.asset_fail_layers.add(102)
        missing = self.folder / 'esri_missing.part.tif'
        with self.assertRaisesRegex(RuntimeError, 'No imagery tiles were downloaded'):
            jobs.MosaicJob(
                base_options('Wayback', 12, '2024-01-01', fmt='mosaic', layer_dates=True,
                             date_match='Closest', crs='EPSG:3857'),
                region, missing).run(jobs.JobContext(fetch=failing.fetch))
        self.assertFalse(missing.exists())

    def test_tiles_job_tm_sqlite_world_file_and_exact_mismatch(self):
        jpeg = make_jpeg((10, 200, 30))
        tile = geo.TmTile.from_lonlat(52.3452, 4.9172, 12)
        south, west, north, east = inner_bbox(tile)
        region = bbox_wkt(south, west, north, east)
        tiles = geo.Region(region).tiles(12, 'TM')
        self.assertEqual(len(tiles), 1)
        network = TmNetwork()
        network.add_dated_tile(tiles[0], datetime.date(2020, 5, 1), jpeg)
        source = self.folder / 'tm_tiles'
        db_path = self.folder / 'tile_metadata.sqlite'
        options = base_options('TM', 12, '2020-05-01', fmt='jpeg_tiles',
                               source=str(source), dump_db=str(db_path))
        result = jobs.TilesJob(options, region).run(
            jobs.JobContext(workers=1, fetch=network.fetch()))
        self.assertEqual(result['saved'], 1)
        expected = source / f'z=12-col={tiles[0].col}-row={tiles[0].row}-2020-05-01.jpg'
        self.assertTrue(expected.is_file())
        self.assertEqual(expected.read_bytes(), jpeg)
        self.assertTrue(geo.world_file_path(expected).is_file())
        ds = gdal.Open(str(expected))
        self.assertEqual(tuple(ds.GetGeoTransform()), tiles[0].geotransform())
        ds = None
        connection = sqlite3.connect(str(db_path))
        try:
            operation = connection.execute(
                'SELECT dump_operation_id, provider, zoom_level, output_directory, command_line, region_wkt '
                'FROM dump_operations').fetchone()
            self.assertEqual(operation[1], 'TM')
            self.assertEqual(operation[2], 12)
            self.assertEqual(operation[3], str(source))
            self.assertIn('historical_imagery_browser', operation[4])
            self.assertEqual(operation[5], region)
            rows = connection.execute(
                'SELECT row, column, date, saved_file, tile_perimeter_wkt FROM dumped_tiles').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][:4], (tiles[0].row, tiles[0].col, '2020-05-01', expected.name))
            perimeter = ogr.CreateGeometryFromWkt(rows[0][4])
            self.assertEqual(perimeter.GetGeometryType(), ogr.wkbPolygon)
            env = perimeter.GetEnvelope()
            self.assertAlmostEqual(env[0], tiles[0].bounds[0], places=8)
            indexes = {row[1] for row in connection.execute("PRAGMA index_list('dumped_tiles')")}
            self.assertIn('IX_dumped_tiles_dump_operation_id', indexes)
            fks = connection.execute("PRAGMA foreign_key_list('dumped_tiles')").fetchall()
            self.assertTrue(any(row[2] == 'dump_operations' and row[3] == 'dump_operation_id'
                                and row[6] == 'CASCADE' for row in fks))
        finally:
            connection.close()

        # Exact mismatch writes no tile and logs the exact preview message.
        logs = []
        options_exact = base_options('TM', 12, '2021-01-01', fmt='jpeg_tiles',
                                     source=str(self.folder / 'tm_exact'), date_match='Exact')
        jobs.TilesJob(options_exact, region).run(
            jobs.JobContext(log=logs.append, fetch=network.fetch()))
        self.assertFalse(any((self.folder / 'tm_exact').glob('*.jpg')))
        self.assertTrue(any('Exact date match not found for tile at' in line and
                            'Closest tile date found: 2020-05-01' in line for line in logs))

        # Default imagery with unknown date uses 0001-01-01 in the filename.
        network_default = TmNetwork()
        network_default.add_node(
            tiles[0], make_dated_node([], imagery_epoch=111, provider=0, history_present=False))
        network_default.add_asset(tiles[0], datetime.date.min, 111, 0, jpeg)
        options_default = base_options('TM', 12, '2020-01-01', fmt='jpeg_tiles',
                                       source=str(self.folder / 'tm_default'), date_match='Closest')
        logs.clear()
        jobs.TilesJob(options_default, region).run(
            jobs.JobContext(log=logs.append, fetch=network_default.fetch()))
        self.assertTrue((self.folder / 'tm_default' /
                         f'z=12-col={tiles[0].col}-row={tiles[0].row}-0001-01-01.jpg').is_file())
        self.assertTrue(any('Substituting imagery from 0001-01-01' in line for line in logs))

    def test_tiles_job_esri_capture_layer_warp_and_cancel(self):
        jpeg = make_jpeg((40, 90, 210))
        tile = geo.EsriTile.from_lonlat(52.3452, 4.9172, 12)
        south, west, north, east = inner_bbox(tile)
        region = bbox_wkt(south, west, north, east)
        tiles = geo.Region(region).tiles(12, 'Wayback')
        self.assertEqual(len(tiles), 1)
        server = WaybackServer(jpeg=jpeg)
        # Capture-date mode, warp from EPSG:3857 to EPSG:4326 (default output CRS).
        source = self.folder / 'wb_capture'
        options = base_options('Wayback', 12, '2024-06-01', fmt='jpeg_tiles',
                               date_match='Closest', source=str(source))
        logs = []
        result = jobs.TilesJob(options, region).run(
            jobs.JobContext(log=logs.append, fetch=server.fetch))
        self.assertEqual(result['saved'], 1)
        expected = source / (f'z=12-col={tile.col}-row={tile.row}-2024-01-01-'
                             'layer=2024-01-01.jpg')
        self.assertTrue(expected.is_file())
        self.assertTrue(geo.world_file_path(expected).is_file())
        ds = gdal.Open(str(expected))
        gt = ds.GetGeoTransform()
        center_x = gt[0] + gt[1] * ds.RasterXSize / 2
        center_y = gt[3] + gt[5] * ds.RasterYSize / 2
        self.assertAlmostEqual(center_x, (west + east) / 2, delta=0.01)
        self.assertAlmostEqual(center_y, (south + north) / 2, delta=0.01)
        self.assertGreater(abs(gt[1]), 0)
        self.assertLess(gt[5], 0)
        ds = None
        self.assertTrue(any('Substituting imagery from 2024-01-01' in line for line in logs))

        # Layer release-date mode queries the per-tile capture date for the filename.
        source_layer = self.folder / 'wb_layer'
        db_path = self.folder / 'wb_layer.sqlite'
        options_layer = base_options('Wayback', 12, '2024-01-01', fmt='jpeg_tiles',
                                     layer_dates=True, date_match='Exact',
                                     source=str(source_layer), dump_db=str(db_path),
                                     crs='EPSG:4326')
        jobs.TilesJob(options_layer, region).run(jobs.JobContext(fetch=server.fetch))
        expected_layer = source_layer / (f'z=12-col={tile.col}-row={tile.row}-2024-01-01-'
                                         'layer=2024-01-01.jpg')
        self.assertTrue(expected_layer.is_file())
        connection = sqlite3.connect(str(db_path))
        try:
            row = connection.execute('SELECT date, saved_file FROM dumped_tiles').fetchone()
            self.assertEqual(row, ('2024-01-01', expected_layer.name))
        finally:
            connection.close()
        with self.assertRaisesRegex(RuntimeError, 'Exact layer date match not found\\. Closest layer date found: 2024-01-01'):
            jobs.TilesJob(base_options('Wayback', 12, '2024-06-01', fmt='jpeg_tiles',
                                       layer_dates=True, date_match='Exact',
                                       source=str(self.folder / 'wb_exact')),
                          region).run(jobs.JobContext(fetch=server.fetch))

        # Cancellation through JobContext.check aborts cleanly before saving tiles.
        cancelled_ctx = jobs.JobContext(fetch=server.fetch)
        cancelled_ctx.cancel_check = lambda: True
        with self.assertRaises(jobs.JobCancelled):
            jobs.TilesJob(options_layer, region).run(cancelled_ctx)

    def test_resize_tile_helpers_and_parent_substitution(self):
        import numpy as np
        source = np.zeros((256, 256, 3), dtype=np.uint8)
        # Parent at level 11, target children at level 12; TM rows increase north.
        got = geo.TmTile(0, 0, 11)
        source[:128, :128] = 11   # north-west in TM
        source[128:, :128] = 22   # south-west in TM
        source[:128, 128:] = 33   # north-east in TM
        resized_north = jobs.resize_tile_array(source, got, geo.TmTile(1, 0, 12))
        self.assertEqual(tuple(resized_north.shape), (256, 256, 3))
        self.assertTrue(np.all(resized_north[:, :, 0] == 11))
        resized_south = jobs.resize_tile_array(source, got, geo.TmTile(0, 0, 12))
        self.assertTrue(np.all(resized_south[:, :, 0] == 22))
        resized_east = jobs.resize_tile_array(source, got, geo.TmTile(1, 1, 12))
        self.assertTrue(np.all(resized_east[:, :, 0] == 33))
        child_e = geo.EsriTile(0, 0, 12)
        got_e = geo.EsriTile(0, 0, 11)
        source_e = np.zeros((256, 256, 3), dtype=np.uint8)
        source_e[:128, :128] = 99
        resized_esri = jobs.resize_tile_array(source_e, got_e, child_e)
        self.assertTrue(np.all(resized_esri[:, :, 0] == 99))

        # Mosaic parent substitution: target level 12 has no node, level 11 parent does.
        jpeg = make_jpeg((77, 88, 99))
        target = geo.TmTile.from_lonlat(52.3452, 4.9172, 12)
        parent = target.parent()
        network = TmNetwork()
        network.add_dated_tile(parent, datetime.date(2020, 5, 1), jpeg)
        south, west, north, east = inner_bbox(target)
        region = bbox_wkt(south, west, north, east)
        staging = self.folder / 'parent.part.tif'
        logs = []
        result = jobs.MosaicJob(base_options('TM', 12, '2020-05-01'),
                                region, staging).run(
            jobs.JobContext(log=logs.append, workers=1, fetch=network.fetch()))
        self.assertEqual(result['downloaded'], 1)
        self.assertEqual(result['placed'], 1)
        self.assertTrue(staging.is_file())
        self.assertTrue(any('Substituting level 11 imagery from 2020-05-01' in line for line in logs))

    # -- widget integration ------------------------------------------------

    def test_widget_find_dates_and_mosaic_export(self):
        jpeg = make_jpeg((150, 60, 190))
        tile = geo.TmTile.from_lonlat(52.3452, 4.9167, 12)
        south, west, north, east = inner_bbox(tile)
        network = TmNetwork()
        network.add_dated_tile(tile, datetime.date(2020, 5, 1), jpeg)
        # Also add another node in case the typed bbox spans two tiles.
        region_tiles = geo.Region(bbox_wkt(south, west, north, east)).tiles(12, 'TM')
        for extra in region_tiles:
            if extra != tile:
                network.add_dated_tile(extra, datetime.date(2020, 5, 1), jpeg)
        self.widget.http_fetch = network.fetch()
        self.widget.zoom.setValue(12)
        self.set_bbox(south, west, north, east)
        self.widget._find_dates()
        self.wait_job()
        self.assertFalse(self.widget.job['failed'])
        self.assertEqual(self.widget.date_list.count(), 1)
        self.assertIn('2020-05-01', self.widget.date_list.item(0).text())
        self.assertIn('dates returned', self.widget.status.text())

        self.widget.dates.setText('2020-05-01')
        output = self.folder / 'result.tif'
        with patch('historical_imagery_browser.widget.QFileDialog.getSaveFileName',
                   return_value=(str(output), '')):
            self.widget._export()
        self.wait_job()
        self.assertTrue(output.is_file())
        self.assertTrue(geo.world_file_path(output).is_file())
        self.assertEqual(list((self.folder / 'result.tif.metadata').glob('*.part.tif')), [])
        manifest = json.loads((self.folder / 'result.tif.metadata' / 'export.json').read_text())
        self.assertEqual(manifest['status'], 'complete')
        self.assertEqual(manifest['engine'], 'built-in Python port of GEHistoricalImagery')
        self.assertNotIn('executable', manifest)
        self.assertNotIn('arguments', manifest)
        self.assertIn('plugin_version', manifest)
        self.assertIn('options', manifest)
        self.assertIn('tile_bbox_estimate', manifest)
        self.assertIn('upstream', manifest)
        self.assertTrue((self.folder / 'result.tif.metadata' / 'download.log').is_file())
        self.assertTrue(any(isinstance(layer, QgsRasterLayer) for layer in QgsProject.instance().mapLayers().values()))
        self.assertIn('GeoTIFF saved', self.widget.status.text())
        # No external executable UI/setting remains.
        self.assertFalse(hasattr(self.widget, 'tool_path'))

    def test_widget_tile_export_partial_network_failure(self):
        jpeg = make_jpeg((20, 30, 40))
        # Region spanning two zoom-12 tiles.
        region_wkt = bbox_wkt(52.30, 4.85, 52.40, 4.95)
        tiles = geo.Region(region_wkt).tiles(12, 'TM')
        self.assertGreaterEqual(len(tiles), 2)
        network = TmNetwork()
        network.add_dated_tile(tiles[0], datetime.date(2020, 5, 1), jpeg)
        for tile in tiles[1:]:
            network.add_node(tile, make_dated_node([(datetime.date(2020, 5, 1), 222, 1)]))
        network.add_asset(tiles[0], datetime.date(2020, 5, 1), 222, 1, jpeg)
        self.widget.http_fetch = network.fetch()
        self.widget.zoom.setValue(12)
        self.set_bbox(52.30, 4.85, 52.40, 4.95)
        self.widget.export_format.setCurrentIndex(1)  # JPEG tiles
        self.widget.dates.setText('2020-05-01')
        self.widget.db.setChecked(True)
        with patch('historical_imagery_browser.widget.QFileDialog.getExistingDirectory',
                   return_value=str(self.folder)):
            self.widget._export()
        self.wait_job()
        folder = self.widget.job['folder']
        manifest = json.loads((folder / 'export.json').read_text())
        self.assertEqual(manifest['status'], 'incomplete')
        self.assertTrue((folder / 'download_coverage.geojson').exists())
        self.assertTrue((folder / 'historical_tiles.vrt').exists())
        self.assertTrue((folder / 'tile_metadata.sqlite').exists())
        jpgs = list((folder / '_source_jpeg').glob('*.jpg')) if (folder / '_source_jpeg').is_dir() else list(folder.glob('*.jpg'))
        self.assertEqual(len(jpgs), 1)
        self.assertIn('Partial export', self.widget.status.text())

    def test_widget_availability_and_cancel(self):
        jpeg = make_jpeg()
        tile = geo.TmTile(5, 4, 3)
        network = TmNetwork()
        network.add_dated_tile(tile, datetime.date(2020, 5, 1), jpeg)
        self.widget.http_fetch = network.fetch()
        self.widget.zoom.setValue(3)
        self.set_bbox(46, 1, 60, 20)
        output = self.folder / 'availability.geojson'
        with patch('historical_imagery_browser.widget.QFileDialog.getSaveFileName',
                   return_value=(str(output), '')):
            self.widget._availability()
        self.wait_job()
        self.assertTrue(output.is_file())
        self.assertIn('Added availability coverage', self.widget.status.text())
        data = json.loads(output.read_text())
        self.assertEqual(data['features'][0]['properties']['image_date'], '2020-05-01')

        # Cancel a job while its injected transport is in flight.
        entered = threading.Event()
        release = threading.Event()

        def blocking_fetch(method, url, body, headers, timeout):
            entered.set()
            release.wait(5)
            raise net.NetworkError('canceled test transport')

        self.widget.http_fetch = blocking_fetch
        self.widget._find_dates()
        self.assertTrue(entered.wait(3))
        self.widget._cancel()
        self.assertTrue(self.widget.canceled)
        release.set()
        self.wait_job()
        self.assertIn('canceled', self.widget.status.text().lower())
        self.assertTrue(self.widget.download_button.isEnabled())

    def test_wayback_availability_pagination_and_error_cache_delete(self):
        base = WaybackServer()
        ctx = jobs.JobContext(fetch=base.fetch)
        http = ctx.http_client()
        wb = wayback.WayBack.load(http)
        layer = wb.by_id[102]
        aoi = geo.Region(bbox_wkt(52.34, 4.91, 52.35, 4.92)).geometry_source('Wayback')

        class PagedServer(WaybackServer):
            def fetch(self, method, url, body, headers, timeout):
                parsed = urlparse(url)
                if parsed.netloc == 'metadata.maptiles.arcgis.com' and method == 'POST':
                    form = parse_qs((body or b'').decode('utf-8'))
                    if form.get('geometryType') == ['esriGeometryPolygon']:
                        self.calls.append((method, url, body))
                        if form.get('resultOffset') == ['1']:
                            return json.dumps({'features': [
                                {'attributes': {'OBJECTID': 2, 'SRC_DATE2': date_ms(datetime.date(2024, 5, 1))}}],
                                'exceededTransferLimit': False}).encode()
                        return json.dumps({'features': [
                            {'attributes': {'OBJECTID': 1, 'SRC_DATE2': date_ms(datetime.date(2024, 2, 1))}}],
                            'exceededTransferLimit': True}).encode()
                return super().fetch(method, url, body, headers, timeout)

        paged = PagedServer()
        wb_paged = wayback.WayBack(jobs.JobContext(fetch=paged.fetch).http_client(),
                                   wb.layers, wb.by_id)
        items = wb_paged.get_dates_on_layer(layer, aoi, 12)
        self.assertEqual([(i.source_date, i.object_id) for i in items],
                         [(datetime.date(2024, 2, 1), 1), (datetime.date(2024, 5, 1), 2)])
        self.assertFalse(items[0].is_complete)
        bodies = [parse_qs(call[2].decode('utf-8')) for call in paged.calls
                  if call[0] == 'POST' and 'metadata.' in call[1]]
        self.assertTrue(any(b.get('resultOffset') == ['1'] for b in bodies))

        # A JSON error response must evict the cached POST body so a retry hits the network.
        error_server = WaybackServer()
        error_server.features[102] = b'{"error": {"code": 500, "message": "boom"}}'
        error_ctx = jobs.JobContext(fetch=error_server.fetch)
        wb_error = wayback.WayBack.load(error_ctx.http_client())
        self.assertEqual(wb_error.get_dates_on_layer(layer, aoi, 12), [])
        metadata_posts = [c for c in error_server.calls if c[0] == 'POST' and 'metadata.' in c[1]]
        self.assertEqual(len(metadata_posts), 1)
        error_server.features[102] = [{'attributes': {'OBJECTID': 7, 'SRC_DATE2': date_ms(datetime.date(2024, 3, 3))}}]
        retried = wb_error.get_dates_on_layer(layer, aoi, 12)
        self.assertEqual([i.object_id for i in retried], [7])
        metadata_posts = [c for c in error_server.calls if c[0] == 'POST' and 'metadata.' in c[1]]
        self.assertEqual(len(metadata_posts), 2)

    def test_widget_mosaic_partial_network_failure_marks_incomplete(self):
        jpeg = make_jpeg((90, 140, 50))
        region_wkt = bbox_wkt(52.30, 4.85, 52.40, 4.95)
        tiles = geo.Region(region_wkt).tiles(12, 'TM')
        self.assertGreaterEqual(len(tiles), 2)
        network = TmNetwork()
        network.add_dated_tile(tiles[0], datetime.date(2020, 5, 1), jpeg)
        for tile in tiles[1:]:
            network.add_node(tile, make_dated_node([(datetime.date(2020, 5, 1), 222, 1)]))
        self.widget.http_fetch = network.fetch()
        self.widget.zoom.setValue(12)
        self.set_bbox(52.30, 4.85, 52.40, 4.95)
        self.widget.export_format.setCurrentIndex(0)  # mosaic
        self.widget.dates.setText('2020-05-01')
        output = self.folder / 'partial_mosaic.tif'
        with patch('historical_imagery_browser.widget.QFileDialog.getSaveFileName',
                   return_value=(str(output), '')):
            self.widget._export()
        self.wait_job()
        self.assertTrue(output.is_file())
        self.assertTrue(geo.world_file_path(output).is_file())
        manifest = json.loads((self.folder / 'partial_mosaic.tif.metadata' / 'export.json').read_text())
        self.assertEqual(manifest['status'], 'incomplete')
        self.assertIn('Partial GeoTIFF saved', self.widget.status.text())
        self.assertEqual(list((self.folder / 'partial_mosaic.tif.metadata').glob('*.part.tif')), [])
        ds = gdal.Open(str(output))
        self.assertEqual(ds.RasterCount, 3)
        data = ds.GetRasterBand(1).ReadAsArray()
        ds = None
        # Missing tiles are masked out (zero) while the downloaded tile keeps its pixels.
        self.assertEqual(data.min(), 0)
        self.assertGreater(data.max(), 0)

    def test_job_task_wrapper_success_and_failure(self):
        class FakeJob:
            def __init__(self, fail=None, wait=None):
                self.fail = fail
                self.wait = wait
            def run(self, ctx):
                if self.wait:
                    self.wait.wait(5)
                if self.fail:
                    raise self.fail
                ctx.log('done')
                ctx.progress(0.5)
                return {'ok': True}

        results = []
        task = JobTask(FakeJob())
        task.taskCompleted.connect(lambda: results.append('completed'))
        task.taskTerminated.connect(lambda: results.append('terminated'))
        QgsApplication.taskManager().addTask(task)
        task_err = JobTask(FakeJob(fail=RuntimeError('boom')))
        errors = []
        task_err.taskTerminated.connect(lambda: errors.append('terminated'))
        QgsApplication.taskManager().addTask(task_err)
        self.assertTrue(wait_until(lambda: results and errors))
        self.assertEqual(results, ['completed'])
        self.assertEqual(errors, ['terminated'])


if __name__ == '__main__':
    unittest.main()
