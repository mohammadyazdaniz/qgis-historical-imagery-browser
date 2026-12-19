# SPDX-License-Identifier: GPL-3.0-or-later
"""Background raster conversion, coverage index, and virtual mosaic."""
import json
from pathlib import Path

from qgis.core import QgsTask
from .commands import tiff_creation_options


class PrepareTilesTask(QgsTask):
    def __init__(self, folder, source_folder, options):
        super().__init__('Prepare imagery tiles and coverage', QgsTask.Flag.CanCancel)
        self.folder = Path(folder)
        self.source_folder = Path(source_folder)
        self.options = dict(options)
        self.error = ''
        self.count = 0
        self.coverage_path = self.folder / 'download_coverage.geojson'
        self.vrt_path = self.folder / 'historical_tiles.vrt'

    def run(self):
        try:
            from osgeo import gdal, osr
            creation_options = (tiff_creation_options(self.options['creation_options'])
                                if self.options['format'] == 'tiff_tiles' else [])
            sources = sorted(self.source_folder.glob('*.jpg'))
            if not sources:
                raise ValueError('No JPEG tiles were saved. Check the log and date availability.')
            src_srs = osr.SpatialReference()
            if src_srs.SetFromUserInput(self.options['crs']) != 0:
                raise ValueError('Invalid output CRS.')
            dst_srs = osr.SpatialReference()
            dst_srs.ImportFromEPSG(4326)
            src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            transform = osr.CoordinateTransformation(src_srs, dst_srs)
            files = []
            temporary_coverage = self.coverage_path.with_suffix('.geojson.tmp')
            with temporary_coverage.open('w', encoding='utf-8') as stream:
                stream.write('{"type":"FeatureCollection","name":"Saved tile footprints","features":[')
                for index, path in enumerate(sources):
                    if self.isCanceled():
                        return False
                    ds = gdal.Open(str(path))
                    if ds is None:
                        raise ValueError(f'Cannot open downloaded tile: {path.name}')
                    gt = ds.GetGeoTransform(can_return_null=True)
                    if gt is None:
                        raise ValueError(f'Missing world file for {path.name}. Keep the JPEG and its .jgw together.')
                    output = path
                    if self.options['format'] == 'tiff_tiles':
                        output = self.folder / (path.stem + '.tif')
                        partial = output.with_suffix('.part.tif')
                        converted = gdal.Translate(
                            str(partial), ds, format='GTiff',
                            outputSRS=self.options['crs'], creationOptions=creation_options)
                        if converted is None:
                            raise ValueError(f'TIFF conversion failed for {path.name}')
                        converted.FlushCache()
                        converted = None
                        partial.replace(output)
                    corners = []
                    for x, y in ((0, 0), (ds.RasterXSize, 0), (ds.RasterXSize, ds.RasterYSize), (0, ds.RasterYSize), (0, 0)):
                        px, py = gdal.ApplyGeoTransform(gt, x, y)
                        lon, lat, _ = transform.TransformPoint(px, py)
                        corners.append([lon, lat])
                    ds = None
                    feature = {'type': 'Feature', 'properties': {'file': output.name, 'provider': self.options['provider']},
                               'geometry': {'type': 'Polygon', 'coordinates': [corners]}}
                    if index:
                        stream.write(',')
                    json.dump(feature, stream)
                    files.append(str(output))
                    self.count = len(files)
                    self.setProgress(95 * (index + 1) / len(sources))
                stream.write(']}')
            temporary_coverage.replace(self.coverage_path)
            if self.isCanceled():
                return False
            vrt = gdal.BuildVRT(
                str(self.vrt_path), files,
                options=gdal.BuildVRTOptions(outputSRS=self.options['crs']))
            if vrt is None:
                raise ValueError('Could not build the display mosaic. Individual tiles and coverage remain available.')
            vrt.FlushCache()
            vrt = None
            if self.options['format'] == 'tiff_tiles' and not self.options.get('keep_jpegs'):
                # Only remove this job's intermediate JPEGs after all TIFFs and the VRT exist.
                for path in sources:
                    for generated in (path, path.with_suffix('.jgw'), Path(str(path) + '.aux.xml')):
                        if generated.exists():
                            generated.unlink()
            self.setProgress(100)
            return True
        except Exception as exc:
            self.error = str(exc)
            return False
