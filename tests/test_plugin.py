"""Offline integration checks; no imagery or external service requests."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from qgis.PyQt.QtCore import QPoint, Qt, QProcess
from qgis.PyQt.QtWidgets import QMainWindow
from qgis.core import QgsApplication, QgsCoordinateReferenceSystem, QgsGeometry, QgsProject, QgsRectangle
from qgis.gui import QgsMapCanvas
from osgeo import gdal, osr
from historical_imagery_browser.commands import build_command, creation_options, dates_from_text, parse_dates, write_kml
from historical_imagery_browser.map_tools import AreaMapTool
from historical_imagery_browser.processing import PrepareTilesTask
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
    def mapCanvas(self): return self.canvas
    def mainWindow(self): return self.window

class Event:
    def __init__(self, x, y, button=Qt.LeftButton): self.xy, self.which = QPoint(x, y), button
    def pos(self): return self.xy
    def button(self): return self.which

class PluginChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.iface = Iface()
        self.widget = ImageryDock(self.iface)
        self.widget._apply_bbox()

    def tearDown(self):
        self.widget.shutdown()
        self.widget.deleteLater()
        QgsProject.instance().removeAllMapLayers()
        APP.processEvents()
        self.temp.cleanup()

    def wait_process(self):
        deadline = time.monotonic() + 5
        while self.widget.process is not None and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(.01)
        self.assertIsNone(self.widget.process)

    def fake(self, body):
        path = self.folder / 'fake-gehi'
        path.write_text('#!/usr/bin/python3\n' + body)
        path.chmod(0o755)
        self.widget.tool_path.setText(str(path))
        if os.name == 'nt':
            class PythonProcess(QProcess):
                def start(self, executable, args):
                    super().start(sys.executable, [executable] + args)
            process_patch = patch('historical_imagery_browser.widget.QProcess', PythonProcess)
            process_patch.start()
            self.addCleanup(process_patch.stop)

    def test_export_arguments(self):
        opts = self.widget._options()
        for kind in ('mosaic', 'jpeg_tiles', 'tiff_tiles'):
            opts['format'] = kind
            opts['provider'] = 'Wayback'
            opts['layer_dates'] = True
            args = build_command(opts, '/tmp/area with space.kml', '/tmp/result')
            self.assertIn('--date-match=Exact', args)
            self.assertIn('--layer-date', args)
            self.assertIn('--region-file=/tmp/area with space.kml', args)
            if kind == 'mosaic':
                self.assertEqual(args[0], 'download')
                self.assertIn('--of=GTiff', args)
                self.assertIn('--co=COMPRESS=DEFLATE', args)
            else:
                self.assertEqual(args[0], 'dump')
                self.assertIn('--world', args)
                self.assertTrue(next(a for a in args if a.startswith('--format=')).endswith('.jpg'))
        opts['provider'] = 'TM'
        self.assertNotIn('--layer-date', build_command(opts, '/tmp/a.kml', '/tmp/out'))

    def test_tiff_options_override_gehi_defaults_and_reject_conflicts(self):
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

    def test_deflate_mosaic_warp_overrides_upstream_ycbcr(self):
        # GEHI 0.7.1 RasterOptions.GTiff_Jpeg supplies these before user --co values.
        defaults = {'COMPRESS': 'JPEG', 'JPEG_QUALITY': '75',
                    'PHOTOMETRIC': 'YCBCR', 'TILED': 'TRUE'}
        source = gdal.GetDriverByName('MEM').Create('', 16, 16, 3, gdal.GDT_Byte)
        source.SetGeoTransform((4.9, .00001, 0, 52.3, 0, -.00001))
        source.SetProjection(QgsCoordinateReferenceSystem('EPSG:4326').toWkt())
        for band in range(1, 4):
            source.GetRasterBand(band).Fill(band * 40)
        old = dict(defaults, COMPRESS='DEFLATE')
        gdal.PushErrorHandler('CPLQuietErrorHandler')
        try:
            try:
                broken = gdal.Warp(str(self.folder / 'broken.tif'), source,
                    format='GTiff', dstSRS='EPSG:4326',
                    creationOptions=[f'{key}={value}' for key, value in old.items()])
            except RuntimeError:
                broken = None
            self.assertIsNone(broken)
            self.assertIn('PHOTOMETRIC=YCBCR requires COMPRESS=JPEG', gdal.GetLastErrorMsg())
        finally:
            gdal.PopErrorHandler()
            gdal.ErrorReset()
        for compression in ('DEFLATE', 'LZW', 'NONE'):
            with self.subTest(compression=compression):
                opts = self.widget._options()
                # Also cover callers that still provide the old options without RGB.
                opts['creation_options'] = [f'COMPRESS={compression}', 'TILED=YES', 'BIGTIFF=IF_SAFER']
                args = build_command(opts, self.folder / 'area.kml', self.folder / 'result.tif')
                merged = dict(defaults)
                merged.update(argument[5:].split('=', 1) for argument in args if argument.startswith('--co='))
                self.assertEqual(merged['PHOTOMETRIC'], 'RGB')
                path = self.folder / f'fixed_{compression}.tif'
                output = gdal.Warp(str(path), source, format='GTiff', dstSRS='EPSG:4326',
                    creationOptions=[f'{key}={value}' for key, value in merged.items()])
                self.assertIsNotNone(output)
                output.FlushCache()
                output = None
                output = gdal.Open(str(path))
                self.assertEqual(output.RasterCount, 3)
                self.assertEqual(output.GetRasterBand(1).GetColorInterpretation(), gdal.GCI_RedBand)
                self.assertEqual(output.ReadRaster(), source.ReadRaster())
                self.assertEqual(output.GetGeoTransform(), source.GetGeoTransform())
                self.assertTrue(osr.SpatialReference(output.GetProjection()).IsSame(osr.SpatialReference(source.GetProjection())))
                if compression != 'NONE':
                    self.assertEqual(output.GetMetadata('IMAGE_STRUCTURE')['COMPRESSION'], compression)
                output = None
        source = None

    def test_date_semantics_and_invalid_dates(self):
        raw = json.dumps({'features': [{'properties': {'imagery_date': '2024-09-21', 'wb_layer_date': '2025-01-30'}}]})
        self.assertEqual(parse_dates(raw)[0][0], '2024/09/21')
        self.assertEqual(parse_dates(raw, True)[0][0], '2025/01/30')
        self.assertEqual(parse_dates('{"features":[{"properties":{"imagery_date":"2024-09-21"}}]}', True), [])
        self.assertRaises(ValueError, dates_from_text, '2024-02-30')
        self.assertEqual(dates_from_text('2024-09-21,2024/09/21'), ['2024/09/21'])

    def test_polygon_holes_and_crs(self):
        geometry = QgsGeometry.fromWkt('POLYGON((4 51,6 51,6 53,4 53,4 51),(4.5 51.5,4.5 52.5,5.5 52.5,5.5 51.5,4.5 51.5))')
        self.widget._set_area(geometry, QgsCoordinateReferenceSystem('EPSG:4326'))
        path = self.widget._region(self.folder / 'area.kml')
        self.assertIn('innerBoundaryIs', path.read_text())
        self.assertTrue(self.widget.geometry.contains(self.widget.geometry.pointOnSurface()))
        self.iface.canvas.setDestinationCrs(QgsCoordinateReferenceSystem('EPSG:3857'))
        self.widget._show_area()
        self.assertAlmostEqual(self.widget.geometry.boundingBox().xMinimum(), 4)

    def test_map_tools_rectangle_and_polygon(self):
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
                tool.canvasPressEvent(Event(120, 140, Qt.RightButton))
            self.assertEqual(len(result), 1)
            self.assertTrue(result[0].isGeosValid())
            self.assertGreater(result[0].area(), 0)
            tool.dispose()

    def make_jpeg(self):
        source = self.folder / '_source_jpeg'
        source.mkdir()
        memory = gdal.GetDriverByName('MEM').Create('', 16, 16, 3, gdal.GDT_Byte)
        memory.SetGeoTransform((500000, 2, 0, 6800000, 0, -2))
        for i in range(1, 4): memory.GetRasterBand(i).Fill(30 * i)
        path = source / 'z=20-col=1-row=2-2024-09-21.jpg'
        ds = gdal.GetDriverByName('JPEG').CreateCopy(str(path), memory, options=['WORLDFILE=YES'])
        ds = None
        memory = None
        return source, path

    def test_tiff_conversion_coverage_and_vrt(self):
        source, jpeg = self.make_jpeg()
        opts = self.widget._options()
        opts.update(format='tiff_tiles', crs='EPSG:3857', keep_jpegs=False)
        task = PrepareTilesTask(self.folder, source, opts)
        self.assertTrue(task.run(), task.error)
        tiff = self.folder / (jpeg.stem + '.tif')
        ds = gdal.Open(str(tiff))
        self.assertEqual(ds.GetDriver().ShortName, 'GTiff')
        self.assertEqual(ds.RasterXSize, 16)
        self.assertEqual(ds.GetGeoTransform(), (500000, 2, 0, 6800000, 0, -2))
        self.assertIn('3857', ds.GetProjection())
        self.assertIsNotNone(ds.ReadRaster())
        ds = None
        features = json.loads(task.coverage_path.read_text())['features']
        lon, lat = features[0]['geometry']['coordinates'][0][0]
        self.assertTrue(4 < lon < 5 and 51 < lat < 53)
        self.assertFalse(jpeg.exists())
        self.assertIsNotNone(gdal.Open(str(task.vrt_path)))

    def test_canceled_conversion_keeps_sources(self):
        source, jpeg = self.make_jpeg()
        opts = self.widget._options()
        opts['format'] = 'tiff_tiles'
        task = PrepareTilesTask(self.folder, source, opts)
        task.cancel()
        self.assertFalse(task.run())
        self.assertTrue(jpeg.exists())

    def test_process_error_even_with_zero_exit_code(self):
        self.fake('print("An error occurred: System.IO.IOException: network failure")\n')
        self.widget._start({'mode': 'info', 'options': self.widget._options()}, ['info'])
        self.wait_process()
        self.assertTrue(self.widget.job['failed'])
        self.assertTrue(self.widget.download_button.isEnabled())

    def test_mosaic_export_promotes_readable_staging_file(self):
        source = self.folder / 'fixture.tif'
        memory = gdal.GetDriverByName('MEM').Create('', 16, 16, 3, gdal.GDT_Byte)
        memory.SetGeoTransform((4.9, .00001, 0, 52.3, 0, -.00001))
        memory.SetProjection(QgsCoordinateReferenceSystem('EPSG:4326').toWkt())
        fixture = gdal.GetDriverByName('GTiff').CreateCopy(str(source), memory)
        fixture = memory = None
        self.fake('import sys, shutil\noutput = next(x.split("=",1)[1] for x in sys.argv if x.startswith("--output="))\nshutil.copyfile(' + repr(str(source)) + ', output)\nprint("Export: 100%")\n')
        output = self.folder / 'result.tif'
        with patch('historical_imagery_browser.widget.QFileDialog.getSaveFileName', return_value=(str(output), '')):
            self.widget._export()
        self.wait_process()
        self.assertIsNotNone(gdal.Open(str(output)))
        self.assertFalse(self.widget.job['cli_output'].exists())
        manifest = json.loads((self.widget.job['folder'] / 'export.json').read_text())
        self.assertEqual(manifest['status'], 'complete')

    def test_partial_tile_export_gets_coverage_and_incomplete_status(self):
        source, _ = self.make_jpeg()
        self.fake('import sys, shutil, pathlib\noutput = pathlib.Path(next(x.split("=",1)[1] for x in sys.argv if x.startswith("--output=")))\nfor p in pathlib.Path(' + repr(str(source)) + ').iterdir(): shutil.copyfile(p, output/p.name)\nprint("An error occurred: System.IO.IOException: interrupted connection")\n')
        self.widget.export_format.setCurrentIndex(1)
        self.widget.crs.setCrs(QgsCoordinateReferenceSystem('EPSG:3857'))
        with patch('historical_imagery_browser.widget.QFileDialog.getExistingDirectory', return_value=str(self.folder)):
            self.widget._export()
        self.wait_process()
        deadline = time.monotonic() + 5
        while self.widget.task is not None and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(.01)
        self.assertIsNone(self.widget.task)
        manifest = json.loads((self.widget.job['folder'] / 'export.json').read_text())
        self.assertEqual(manifest['status'], 'incomplete')
        self.assertTrue((self.widget.job['folder'] / 'download_coverage.geojson').exists())
        self.assertIn('Partial export', self.widget.status.text())

    def test_shutdown_stops_process(self):
        self.fake('import time\ntime.sleep(60)\n')
        self.widget._start({'mode': 'info', 'options': self.widget._options()}, ['info'])
        self.widget.process.waitForStarted(1500)
        self.widget.closing = True
        self.widget.process.kill()
        self.widget.process.waitForFinished(1500)
        self.assertIsNone(self.widget.process)
        self.assertIsNone(self.widget.task)

    def test_process_date_lookup(self):
        data = {'features': [{'properties': {'imagery_date': '2024-09-21', 'tm_provider': 'Synthetic fixture'}}]}
        self.fake('print(' + repr(json.dumps(data)) + ')\n')
        self.widget._start({'mode': 'info', 'options': self.widget._options()}, ['info'])
        self.wait_process()
        self.assertFalse(self.widget.job['failed'])
        self.assertEqual(self.widget.date_list.count(), 1)

if __name__ == '__main__': unittest.main()
