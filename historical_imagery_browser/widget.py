# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from qgis.PyQt.QtCore import QProcess, QSettings, Qt, QTimer
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog,
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)
from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsFillSymbol, QgsGeometry, QgsProject, QgsRasterLayer, QgsRectangle,
    QgsVectorLayer, QgsWkbTypes,
)
from qgis.gui import QgsProjectionSelectionWidget, QgsRubberBand

from . import __version__
from .commands import DEFAULT_TIFF_OPTIONS, build_command, creation_options, dates_from_text, estimate_tiles, parse_dates, write_kml
from .map_tools import AreaMapTool
from .processing import PrepareTilesTask

SETTINGS_KEY = 'HistoricalImageryBrowser/gehiPath'


class ImageryDock(QWidget):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.process = None
        self.task = None
        self.job = None
        self.geometry = None  # Stored in EPSG:4326, independently of canvas CRS.
        self.draw_tool = None
        self.previous_tool = None
        self.last_info = None
        self.closing = False
        self.temp = TemporaryDirectory(prefix='historical-imagery-')
        self.band = QgsRubberBand(iface.mapCanvas(), QgsWkbTypes.PolygonGeometry)
        self.band.setColor(QColor(28, 140, 230, 45))
        self.band.setStrokeColor(QColor(28, 140, 230))
        self.band.setWidth(2)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self._update_saved_count)
        self._build_ui()
        self.iface.mapCanvas().destinationCrsChanged.connect(self._show_area)
        self._default_tool_path()

    def _page(self, title):
        content = QWidget()
        layout = QVBoxLayout(content)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, title)
        return layout

    def _button(self, layout, text, callback):
        button = QPushButton(text)
        button.clicked.connect(callback)
        layout.addWidget(button)
        return button

    def _build_ui(self):
        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)
        area = self._page('Area')
        self.area_label = QLabel('Draw an area or load a polygon boundary to begin.')
        self.area_label.setWordWrap(True)
        area.addWidget(self.area_label)
        row = QHBoxLayout()
        self._button(row, 'Draw rectangle', lambda: self._start_drawing(True))
        self._button(row, 'Draw polygon', lambda: self._start_drawing(False))
        area.addLayout(row)
        help_text = QLabel('Rectangle: drag or click two corners. Polygon: click vertices, then right-click or press Enter. Esc cancels; Backspace removes a vertex.')
        help_text.setWordWrap(True)
        area.addWidget(help_text)
        self._button(area, 'Use selected polygons from active layer', self._selected_polygons)
        self._button(area, 'Load GeoJSON / KML / polygon file…', self._load_boundary)
        self._button(area, 'Use current map extent', self._use_canvas_extent)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.south, self.west = QLineEdit('52.3448'), QLineEdit('4.9167')
        self.north, self.east = QLineEdit('52.3456'), QLineEdit('4.9177')
        for label, field in zip(('South (lat)', 'West (lon)', 'North (lat)', 'East (lon)'),
                                (self.south, self.west, self.north, self.east)):
            form.addRow(label, field)
        area.addLayout(form)
        self._button(area, 'Apply typed bounding box', self._apply_bbox)
        self._button(area, 'Clear area', self._clear_area)
        area.addStretch()

        imagery = self._page('Imagery')
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.provider = QComboBox()
        self.provider.addItem('Google Earth Time Machine', 'TM')
        self.provider.addItem('Esri World Imagery Wayback', 'Wayback')
        form.addRow('Provider', self.provider)
        self.zoom = QSpinBox()
        self.zoom.setRange(1, 21)
        self.zoom.setValue(20)
        form.addRow('Zoom', self.zoom)
        self.date_kind = QComboBox()
        self.date_kind.addItem('Image capture date', False)
        self.date_kind.addItem('Wayback layer release date', True)
        form.addRow('Date meaning', self.date_kind)
        imagery.addLayout(form)
        self.source_note = QLabel()
        self.source_note.setWordWrap(True)
        imagery.addWidget(self.source_note)
        self._button(imagery, 'Find dates inside selected area', self._find_dates)
        self.date_list = QListWidget()
        self.date_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.date_list.setMinimumHeight(120)
        self.date_list.itemSelectionChanged.connect(self._choose_dates)
        imagery.addWidget(self.date_list)
        self.dates = QLineEdit('2024-09-21')
        self.dates.setPlaceholderText('YYYY-MM-DD, YYYY-MM-DD …')
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form.addRow('Requested dates', self.dates)
        self.match = QComboBox()
        for label, value in [('Exact only (skip unavailable)', 'Exact'), ('Nearest available', 'Closest'),
                             ('Nearest on/before date', 'ClosestBefore'), ('Nearest on/after date', 'ClosestAfter')]:
            self.match.addItem(label, value)
        form.addRow('Date matching', self.match)
        imagery.addLayout(form)
        note = QLabel('Lookup samples one point inside the area. It does not guarantee coverage of the whole polygon. Use Advanced → Query availability for coverage by date.')
        note.setWordWrap(True)
        imagery.addWidget(note)
        imagery.addStretch()

        export = self._page('Export')
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.export_format = QComboBox()
        self.export_format.addItem('One GeoTIFF mosaic (.tif)', 'mosaic')
        self.export_format.addItem('JPEG tiles + world files (.jpg + .jgw)', 'jpeg_tiles')
        self.export_format.addItem('GeoTIFF tiles (.tif)', 'tiff_tiles')
        form.addRow('Format', self.export_format)
        self.crs = QgsProjectionSelectionWidget()
        self.crs.setCrs(QgsCoordinateReferenceSystem('EPSG:4326'))
        form.addRow('Output CRS', self.crs)
        self.co = QLineEdit(DEFAULT_TIFF_OPTIONS)
        self.co.setToolTip('GDAL GTiff options, separated by semicolons. Use PHOTOMETRIC=RGB with DEFLATE/LZW; YCBCR requires JPEG compression.')
        self.co.setCursorPosition(0)
        form.addRow('TIFF options', self.co)
        export.addLayout(form)
        self.keep_jpegs = QCheckBox('Keep source JPEGs after TIFF conversion')
        export.addWidget(self.keep_jpegs)
        self.add_map = QCheckBox('Add output imagery to QGIS')
        self.add_map.setChecked(True)
        export.addWidget(self.add_map)
        self.add_coverage = QCheckBox('Add saved tile coverage to QGIS')
        self.add_coverage.setChecked(True)
        export.addWidget(self.add_coverage)
        note = QLabel('Tile exports retain complete intersecting tiles. TIFF conversion preserves georeferencing but cannot add detail to the JPEG source. Tile exports also create a VRT mosaic and a coverage GeoJSON. Keep the VRT beside its tiles.')
        note.setWordWrap(True)
        export.addWidget(note)
        export.addStretch()

        advanced = self._page('Advanced')
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.tool_path = QLineEdit()
        self.tool_path.setPlaceholderText('GEHistoricalImagery executable (installed separately)')
        form.addRow('Executable', self.tool_path)
        advanced.addLayout(form)
        self._button(advanced, 'Browse executable…', self._browse_tool)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.parallel = QSpinBox()
        self.parallel.setRange(1, 64)
        self.parallel.setValue(3)
        form.addRow('Parallel downloads', self.parallel)
        self.cache = QCheckBox('Use GEHistoricalImagery cache')
        self.cache.setChecked(True)
        form.addRow(self.cache)
        self.db = QCheckBox('Save tile metadata to SQLite')
        self.db.setChecked(True)
        form.addRow(self.db)
        self.scale = self._number(0.000001, 1000000, 1)
        self.offset_x = self._number(-1e9, 1e9, 0)
        self.offset_y = self._number(-1e9, 1e9, 0)
        form.addRow('Mosaic transform scale', self.scale)
        form.addRow('Mosaic X offset', self.offset_x)
        form.addRow('Mosaic Y offset', self.offset_y)
        self.scale_first = QCheckBox('Scale before offsets (mosaic)')
        form.addRow(self.scale_first)
        self.minimum_date, self.maximum_date = QLineEdit(), QLineEdit()
        self.minimum_date.setPlaceholderText('Optional YYYY-MM-DD')
        self.maximum_date.setPlaceholderText('Optional YYYY-MM-DD')
        form.addRow('Availability from', self.minimum_date)
        form.addRow('Availability through', self.maximum_date)
        self.complete = QCheckBox('Only dates with complete coverage')
        form.addRow(self.complete)
        advanced.addLayout(form)
        self._button(advanced, 'Query availability and add coverage…', self._availability)
        advanced.addStretch()

        about = self._page('About')
        description = QLabel(f'Historical Imagery Browser {__version__} (experimental)\n\nIndependent QGIS 3 interface for GEHistoricalImagery by Mbucari and contributors. Install GEHistoricalImagery 0.7.1 separately. No API key is collected. Requests send the selected area to the chosen imagery provider.\n\nPlugin code: GPL-3.0-or-later, without warranty. Imagery rights and provider terms apply separately from the software license. Preserve provider attribution and obtain any permissions required for downloading or redistributing imagery.\n\nSee README.md, LICENSE, ATTRIBUTION.md and PUBLISHING.md in the source package.')
        description.setWordWrap(True)
        about.addWidget(description)
        link = QLabel('<a href="https://github.com/Mbucari/GEHistoricalImagery">GEHistoricalImagery upstream repository</a>')
        link.setOpenExternalLinks(True)
        about.addWidget(link)
        about.addStretch()

        row = QHBoxLayout()
        self.download_button = self._button(row, 'Export imagery…', self._export)
        self.cancel_button = self._button(row, 'Cancel', self._cancel)
        self.cancel_button.setEnabled(False)
        root.addLayout(row)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        root.addWidget(self.progress)
        self.status = QLabel('Choose or draw an area. No API key is collected.')
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1500)
        self.log.setMaximumHeight(110)
        root.addWidget(self.log)
        self.provider.currentIndexChanged.connect(self._provider_changed)
        self.date_kind.currentIndexChanged.connect(self._refresh_dates)
        self.zoom.valueChanged.connect(self._invalidate_dates)
        self.export_format.currentIndexChanged.connect(self._format_changed)
        self._provider_changed()
        self._format_changed()

    def _number(self, low, high, value):
        widget = QDoubleSpinBox()
        widget.setDecimals(6)
        widget.setRange(low, high)
        widget.setValue(value)
        return widget

    def _provider_changed(self):
        wayback = self.provider.currentData() == 'Wayback'
        self.zoom.setMaximum(20 if wayback else 21)
        self.parallel.setMaximum(10 if wayback else 64)
        self.date_kind.setEnabled(wayback)
        if not wayback:
            self.date_kind.setCurrentIndex(0)
        self._invalidate_dates()
        self.source_note.setText('Wayback capture dates and layer release dates are different. Choose the meaning of your requested dates. If release dates are absent from lookup metadata, enter a known release date manually.' if wayback else 'Exact matching skips locations without imagery on the requested date.')

    def _invalidate_dates(self, *_args):
        self.last_info = None
        self.date_list.clear()

    def _format_changed(self):
        kind = self.export_format.currentData()
        self.co.setEnabled(kind != 'jpeg_tiles')
        self.keep_jpegs.setEnabled(kind == 'tiff_tiles')
        self.add_coverage.setEnabled(kind != 'mosaic')
        self.db.setEnabled(kind != 'mosaic')
        for widget in (self.scale, self.offset_x, self.offset_y, self.scale_first):
            widget.setEnabled(kind == 'mosaic')

    def _default_tool_path(self):
        for path in (QSettings().value(SETTINGS_KEY, ''), str(Path(__file__).resolve().parent.parent / 'GEHistoricalImagery'), shutil.which('GEHistoricalImagery'), shutil.which('GEHistoricalImagery.exe')):
            if path and Path(path).is_file():
                self.tool_path.setText(path)
                break

    def _browse_tool(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Select GEHistoricalImagery executable', self.tool_path.text())
        if path:
            self.tool_path.setText(path)
            QSettings().setValue(SETTINGS_KEY, path)

    def _error(self, exc):
        self.status.setText(str(exc))
        QMessageBox.warning(self, 'Historical Imagery', str(exc))

    def _start_drawing(self, rectangle):
        self._stop_drawing()
        canvas = self.iface.mapCanvas()
        self.previous_tool = canvas.mapTool()
        self.draw_crs = canvas.mapSettings().destinationCrs()
        self.draw_tool = AreaMapTool(canvas, rectangle)
        self.draw_tool.geometryReady.connect(self._drawn)
        self.draw_tool.canceled.connect(self._stop_drawing)
        canvas.setMapTool(self.draw_tool)
        canvas.setFocus()
        self.status.setText('Draw on the map. Esc cancels.')

    def _stop_drawing(self):
        if self.draw_tool:
            canvas = self.iface.mapCanvas()
            if canvas.mapTool() == self.draw_tool:
                canvas.unsetMapTool(self.draw_tool)
                if self.previous_tool:
                    canvas.setMapTool(self.previous_tool)
            self.draw_tool.dispose()
            self.draw_tool.deleteLater()
            self.draw_tool = None

    def _drawn(self, geometry):
        crs = self.draw_crs
        self._stop_drawing()
        self._set_area(geometry, crs)

    def _set_area(self, geometry, crs):
        try:
            geometry = QgsGeometry(geometry)
            geometry.convertToStraightSegment()
            if geometry.type() != QgsWkbTypes.PolygonGeometry or geometry.isEmpty() or not geometry.isGeosValid():
                raise ValueError('Use a valid polygon with at least three vertices and no self-intersections.')
            geometry.transform(QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance()))
            bounds = geometry.boundingBox()
            if not (-180 <= bounds.xMinimum() < bounds.xMaximum() <= 180 and -90 <= bounds.yMinimum() < bounds.yMaximum() <= 90) or bounds.width() > 180:
                raise ValueError('Use an area inside WGS84 bounds that does not cross the antimeridian.')
            self.geometry = geometry
            for field, value in zip((self.south, self.west, self.north, self.east), (bounds.yMinimum(), bounds.xMinimum(), bounds.yMaximum(), bounds.xMaximum())):
                field.setText(f'{value:.8f}')
            self.area_label.setText(f'Area ready: {geometry.constGet().nCoordinates():,} vertices. Blue outline shows the selected area.')
            self._invalidate_dates()
            self._show_area()
            self.status.setText('Area selected. Choose imagery dates and an export format.')
        except Exception as exc:
            self._error(exc)

    def _show_area(self):
        self.band.reset(QgsWkbTypes.PolygonGeometry)
        if self.geometry is not None:
            geometry = QgsGeometry(self.geometry)
            geometry.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem('EPSG:4326'), self.iface.mapCanvas().mapSettings().destinationCrs(), QgsProject.instance()))
            self.band.setToGeometry(geometry, None)

    def _clear_area(self):
        self._stop_drawing()
        self.geometry = None
        self.band.reset(QgsWkbTypes.PolygonGeometry)
        self.area_label.setText('No area selected.')
        self._invalidate_dates()

    def _apply_bbox(self):
        try:
            south, west, north, east = [float(w.text()) for w in (self.south, self.west, self.north, self.east)]
            if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
                raise ValueError('Enter valid south < north and west < east coordinates.')
            self._set_area(QgsGeometry.fromRect(QgsRectangle(west, south, east, north)), QgsCoordinateReferenceSystem('EPSG:4326'))
        except ValueError as exc:
            self._error(exc)

    def _use_canvas_extent(self):
        self._set_area(QgsGeometry.fromRect(self.iface.mapCanvas().extent()), self.iface.mapCanvas().mapSettings().destinationCrs())

    def _selected_polygons(self):
        layer = self.iface.activeLayer()
        if not isinstance(layer, QgsVectorLayer) or layer.geometryType() != QgsWkbTypes.PolygonGeometry or not layer.selectedFeatureCount():
            self._error('Select one or more polygon features in the active vector layer first.')
            return
        self._set_area(QgsGeometry.unaryUnion([f.geometry() for f in layer.getSelectedFeatures()]), layer.crs())

    def _load_boundary(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Open polygon boundary', '', 'Polygon files (*.geojson *.json *.kml *.kmz *.gpkg *.shp);;All files (*)')
        if path:
            layer = QgsVectorLayer(path, 'Boundary', 'ogr')
            if not layer.isValid() or layer.geometryType() != QgsWkbTypes.PolygonGeometry or not layer.crs().isValid():
                self._error('Could not open a polygon layer with a valid CRS. For a multi-layer GeoPackage, load it in QGIS and use selected polygons.')
                return
            self._set_area(QgsGeometry.unaryUnion([f.geometry() for f in layer.getFeatures()]), layer.crs())

    def _region(self, path):
        if self.geometry is None:
            raise ValueError('Draw an area, load a polygon, or apply a bounding box first.')
        geometry = self.geometry
        polygons = geometry.asMultiPolygon() if geometry.isMultipart() else [geometry.asPolygon()]
        write_kml(path, [[[(p.x(), p.y()) for p in ring] for ring in polygon] for polygon in polygons])
        return path

    def _options(self):
        crs = self.crs.crs()
        if not crs.isValid() or not crs.authid().startswith('EPSG:'):
            raise ValueError('Select a CRS with an EPSG code.')
        return {'provider': self.provider.currentData(), 'zoom': self.zoom.value(),
                'dates': self.dates.text(), 'date_match': self.match.currentData(),
                'layer_dates': self.date_kind.currentData(), 'format': self.export_format.currentData(),
                'crs': crs.authid(), 'parallel': self.parallel.value(), 'cache': self.cache.isChecked(),
                'creation_options': creation_options(self.co.text()), 'keep_jpegs': self.keep_jpegs.isChecked(),
                'scale': self.scale.value(), 'offset_x': self.offset_x.value(), 'offset_y': self.offset_y.value(),
                'scale_first': self.scale_first.isChecked(), 'add_map': self.add_map.isChecked(),
                'add_coverage': self.add_coverage.isChecked(), 'complete': self.complete.isChecked(),
                'min-date': self.minimum_date.text().strip(), 'max-date': self.maximum_date.text().strip()}

    def _find_dates(self):
        try:
            if self.geometry is None:
                raise ValueError('Select an area first.')
            point = self.geometry.pointOnSurface().asPoint()
            options = self._options()
            self._start({'mode': 'info', 'options': options}, build_command(options, None, None, 'info', (point.y(), point.x())))
        except Exception as exc:
            self._error(exc)

    def _refresh_dates(self):
        self.date_list.clear()
        if self.last_info is None:
            return
        try:
            dates = parse_dates(self.last_info, self.provider.currentData() == 'Wayback' and self.date_kind.currentData())
            for date, source in dates:
                item = QListWidgetItem(f"{date.replace('/', '-')}  {source}")
                item.setData(Qt.UserRole, date.replace('/', '-'))
                self.date_list.addItem(item)
            self.status.setText(f'{len(dates)} dates returned at the sampled point.' if dates else 'No dates of this type returned. Try capture dates or enter a known date manually.')
            return True
        except Exception as exc:
            self._error(f'Could not parse date metadata: {exc}')
            return False

    def _choose_dates(self):
        items = self.date_list.selectedItems()
        if items:
            self.dates.setText(', '.join(item.data(Qt.UserRole) for item in items))

    def _availability(self):
        try:
            if self.geometry is None:
                raise ValueError('Select an area first.')
            options = self._options()
            low, high = options['min-date'], options['max-date']
            if low and high and dates_from_text(low)[0] > dates_from_text(high)[0]:
                raise ValueError('Availability start date must precede its end date.')
            output, _ = QFileDialog.getSaveFileName(self, 'Save imagery availability', str(Path.home() / 'imagery_availability.geojson'), 'GeoJSON (*.geojson)')
            if not output:
                return
            region = self._region(Path(self.temp.name) / 'availability.kml')
            staged = Path(output).with_name(f'.availability-{uuid4().hex}.part.geojson')
            self._start({'mode': 'availability', 'output': output, 'cli_output': staged, 'options': options}, build_command(options, region, staged, 'availability'))
        except Exception as exc:
            self._error(exc)

    def _export(self):
        try:
            options = self._options()
            dates_from_text(options['dates'])
            if self.geometry is None:
                raise ValueError('Select an area first.')
            executable = self._executable()
            if options['format'] == 'mosaic':
                output, _ = QFileDialog.getSaveFileName(self, 'Save GeoTIFF', str(Path.home() / 'historical_imagery.tif'), 'GeoTIFF (*.tif)')
                if not output:
                    return
                output = Path(output)
                folder = Path(str(output) + '.metadata')
                folder.mkdir(exist_ok=True)
                source = None
            else:
                parent = QFileDialog.getExistingDirectory(self, 'Choose parent folder for a new tile export', str(Path.home()))
                if not parent:
                    return
                name = f"{options['provider']}_{dates_from_text(options['dates'])[0].replace('/', '-')}_{options['format']}"
                folder = Path(parent) / name
                suffix = 2
                while folder.exists():
                    folder = Path(parent) / f'{name}_{suffix}'
                    suffix += 1
                folder.mkdir()
                source = folder / '_source_jpeg' if options['format'] == 'tiff_tiles' else folder
                source.mkdir(exist_ok=True)
                output = source
                if self.db.isChecked():
                    options['dump_db'] = str(folder / 'tile_metadata.sqlite')
            region = self._region(folder / 'boundary.kml')
            cli_output = folder / f'imagery-{uuid4().hex}.part.tif' if options['format'] == 'mosaic' else output
            args = build_command(options, region, cli_output)
            bounds = self.geometry.boundingBox()
            estimate = estimate_tiles((bounds.yMinimum(), bounds.xMinimum(), bounds.yMaximum(), bounds.xMaximum()), options['zoom'], options['provider'])
            manifest = {'plugin_version': __version__, 'executable': executable, 'arguments': args, 'options': options,
                        'tile_bbox_estimate': estimate, 'status': 'started', 'upstream': 'https://github.com/Mbucari/GEHistoricalImagery'}
            (folder / 'export.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
            job = {'mode': 'export', 'options': options, 'folder': folder, 'source': source,
                   'output': output, 'cli_output': cli_output, 'estimate': estimate, 'manifest': manifest}
            self._start(job, args)
        except Exception as exc:
            self._error(exc)

    def _executable(self):
        value = self.tool_path.text().strip()
        path = Path(value).expanduser()
        if not value or not path.is_file() or (os.name != 'nt' and not os.access(path, os.X_OK)):
            raise ValueError('Select an executable GEHistoricalImagery program in Advanced.')
        QSettings().setValue(SETTINGS_KEY, str(path))
        return str(path.resolve())

    def _busy(self, value):
        self.tabs.setEnabled(not value)
        self.download_button.setEnabled(not value)
        self.cancel_button.setEnabled(value)

    def _start(self, job, args):
        if self.process or self.task:
            return
        executable = self._executable()
        self._stop_drawing()
        self.job = job
        self.canceled = False
        self.cli_error = False
        self.stdout = ''
        self.scan_tail = ''
        self.log.clear()
        self.log.appendPlainText('GEHistoricalImagery ' + ' '.join(args))
        self.log_file = None
        if job.get('folder'):
            self.log_file = (job['folder'] / 'download.log').open('w', encoding='utf-8')
        process = QProcess(self)
        self.process = process
        process.setWorkingDirectory(str(Path(executable).parent))
        process.readyReadStandardOutput.connect(lambda: self._read(False))
        process.readyReadStandardError.connect(lambda: self._read(True))
        process.finished.connect(self._finished)
        process.errorOccurred.connect(self._process_error)
        self._busy(True)
        self.progress.setRange(0, 0)
        self.progress.setFormat('%p%')
        self.status.setText('Working…')
        self.timer.start()
        process.start(executable, args)

    def _read(self, stderr):
        if self.process is None:
            return
        raw = self.process.readAllStandardError() if stderr else self.process.readAllStandardOutput()
        text = bytes(raw).decode('utf-8', errors='replace')
        if not text:
            return
        if self.log_file:
            self.log_file.write(text)
            self.log_file.flush()
        if not stderr and self.job['mode'] == 'info':
            self.stdout += text
        else:
            clean = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', text).replace('\r', '\n')
            self.log.appendPlainText(clean[-8000:].strip())
            percentages = re.findall(r'(\d+(?:\.\d+)?)%', clean)
            if percentages:
                self.progress.setRange(0, 100)
                self.progress.setValue(min(99, int(float(percentages[-1]))))
        self.scan_tail = (self.scan_tail + text)[-12000:]
        if re.search(r'An error occurred|System\.[\w.]*Exception:|Unhandled exception', self.scan_tail, re.I):
            self.cli_error = True

    def _update_saved_count(self):
        if self.job and self.job.get('source') and self.process:
            count = sum(1 for _ in self.job['source'].glob('*.jpg'))
            self.status.setText(f"Saved {count:,} JPEG tiles; bounding-box estimate {self.job['estimate']:,}. Exact-date gaps may reduce the saved count.")

    def _process_error(self, error):
        if self.process and error == QProcess.FailedToStart:
            self.log.appendPlainText(self.process.errorString())
            self._finished(-1, QProcess.CrashExit)

    def _finished(self, code, exit_status):
        try:
            self._handle_finished(code, exit_status)
        except Exception as exc:
            self.timer.stop()
            self.status.setText(f'Could not finalize export: {exc}. Saved files were retained.')
            if self.job and self.job.get('manifest'):
                self._record('incomplete')
            self._idle(False)

    def _handle_finished(self, code, exit_status):
        if self.process is None:
            return
        self._read(False)
        self._read(True)
        process = self.process
        self.process = None
        process.deleteLater()
        self.timer.stop()
        if self.log_file:
            self.log_file.close()
            self.log_file = None
        failed = self.canceled or self.cli_error or code != 0 or exit_status != QProcess.NormalExit
        self.job['failed'] = failed
        if self.closing:
            if self.job.get('manifest'):
                self._record('incomplete')
            return
        mode = self.job['mode']
        if mode == 'info':
            if not failed:
                self.last_info = self.stdout
                failed = not self._refresh_dates()
            else:
                self.status.setText('Date lookup failed or canceled. See the log.')
            self._idle(not failed)
        elif mode == 'availability':
            staged = self.job['cli_output']
            valid = not failed and staged.is_file() and QgsVectorLayer(str(staged), 'Availability', 'ogr').isValid()
            if valid:
                staged.replace(self.job['output'])
            if valid and self._add_vector(self.job['output'], 'Imagery availability'):
                self.status.setText('Added availability coverage. Inspect date attributes in the layer.')
                self._idle(True)
            else:
                self.status.setText('Availability query failed, was canceled, or returned no readable coverage. See the log.')
                self._idle(False)
        elif self.job['options']['format'] == 'mosaic':
            staged = self.job['cli_output']
            layer = QgsRasterLayer(str(staged), Path(self.job['output']).stem, 'gdal')
            success = not failed and layer.isValid()
            if success:
                layer = None
                staged.replace(self.job['output'])
                layer = QgsRasterLayer(str(self.job['output']), Path(self.job['output']).stem, 'gdal')
            if success and self.job['options']['add_map']:
                self._add_layer(layer)
            self.status.setText(f"GeoTIFF saved: {self.job['output']}" if success else 'Export failed or canceled; any partial file is retained. See download.log.')
            self._record('complete' if success else 'incomplete')
            self._idle(success)
        else:
            # Preserve and expose partial coverage even after network failures/cancellation.
            if not any(self.job['source'].glob('*.jpg')):
                self.status.setText('No tiles saved. Check date availability and download.log.')
                self._record('incomplete' if failed else 'no_tiles')
                self._idle(False)
                return
            task = PrepareTilesTask(self.job['folder'], self.job['source'], self.job['options'])
            self.task = task
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.status.setText('Preparing saved tiles, coverage and display mosaic…')
            task.progressChanged.connect(lambda value: self.progress.setValue(int(value)))
            task.taskCompleted.connect(lambda: self._prepared(True))
            task.taskTerminated.connect(lambda: self._prepared(False))
            QgsApplication.taskManager().addTask(task)

    def _prepared(self, success):
        task = self.task
        self.task = None
        if success:
            if self.job['options']['add_map']:
                layer = QgsRasterLayer(str(task.vrt_path), self.job['folder'].name, 'gdal')
                if layer.isValid():
                    self._add_layer(layer)
            if self.job['options']['add_coverage']:
                self._add_vector(str(task.coverage_path), 'Saved imagery tile coverage', True)
            state = 'Partial export' if self.job['failed'] or self.canceled else 'Export finished'
            self.status.setText(f"{state}: {task.count:,} tiles. Files: {self.job['folder']}")
        else:
            self.status.setText(f"Preparation stopped: {task.error or 'canceled'}. Saved files remain in {self.job['folder']}")
        complete = success and not self.job['failed'] and not self.canceled
        self._record('complete' if complete else 'incomplete')
        self._idle(complete)

    def _record(self, state):
        self.job['manifest']['status'] = state
        try:
            (self.job['folder'] / 'export.json').write_text(json.dumps(self.job['manifest'], indent=2), encoding='utf-8')
        except OSError as exc:
            self.log.appendPlainText(f'Could not update export.json: {exc}')

    def _add_layer(self, layer):
        QgsProject.instance().addMapLayer(layer)
        extent = QgsCoordinateTransform(layer.crs(), self.iface.mapCanvas().mapSettings().destinationCrs(), QgsProject.instance()).transformBoundingBox(layer.extent())
        self.iface.mapCanvas().setExtent(extent)
        self.iface.mapCanvas().refresh()

    def _add_vector(self, path, title, coverage=False):
        layer = QgsVectorLayer(str(path), title, 'ogr')
        if not layer.isValid():
            return False
        if coverage and layer.geometryType() == QgsWkbTypes.PolygonGeometry:
            layer.renderer().setSymbol(QgsFillSymbol.createSimple({'color': '25,170,120,60', 'outline_style': 'no'}))
        self._add_layer(layer)
        return True

    def _idle(self, success):
        self._busy(False)
        self.progress.setRange(0, 100)
        if success:
            self.progress.setValue(100)
        self.progress.setFormat('%p%' if success else 'Stopped / incomplete')

    def _cancel(self):
        self.canceled = True
        if self.task:
            self.task.cancel()
        if self.process:
            process = self.process
            process.terminate()
            QTimer.singleShot(2500, lambda: process.kill() if self.process is process else None)
        self.status.setText('Stopping; saved files will be retained…')

    def shutdown(self):
        self.closing = True
        self.timer.stop()
        self._stop_drawing()
        if self.process:
            self.process.kill()
            self.process.waitForFinished(1500)
        if self.task:
            self.task.cancel()
            try:
                self.task.taskCompleted.disconnect()
                self.task.taskTerminated.disconnect()
                self.task.progressChanged.disconnect()
            except TypeError:
                pass
        if getattr(self, 'log_file', None):
            self.log_file.close()
        self.iface.mapCanvas().destinationCrsChanged.disconnect(self._show_area)
        self.iface.mapCanvas().scene().removeItem(self.band)
        self.temp.cleanup()
