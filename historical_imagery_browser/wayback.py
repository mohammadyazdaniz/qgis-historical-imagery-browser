# SPDX-License-Identifier: GPL-3.0-or-later
"""Esri World Imagery Wayback protocol port (from GEHistoricalImagery)."""
import datetime
import json
from dataclasses import dataclass
from urllib.parse import urlencode

from osgeo import ogr

# ElementTree only parses the provider's WMTS capabilities XML; no external DTDs.
import xml.etree.ElementTree as ET  # nosec B405

from .geo import WEB_MERCATOR_EQUATOR
from .net import form_body

WAYBACK_CAPABILITIES_URL = (
    'https://wayback.maptiles.arcgis.com/arcgis/rest/services/world_imagery/'
    'mapserver/wmts/1.0.0/wmtscapabilities.xml'
)

_WORLD_IMAGERY = '/World_Imagery'
_TILE_MARKER = '/MapServer/tile/'


def _local_name(tag):
    return tag.rsplit('}', 1)[-1]


@dataclass(eq=False)
class EsriLayer:
    title: str
    identifier: str
    format: str
    resource_url: str
    matrix_sets: tuple
    id: int
    date: datetime.date

    def metadata_url(self, level):
        scale = min(13, 23 - level)
        resource = self.resource_url
        start = resource.index('//') + 2
        end_domain = resource.index('.', start)
        domain = resource[:start] + 'metadata' + resource[end_domain:]
        end = domain.index(_WORLD_IMAGERY) + len(_WORLD_IMAGERY)
        return (domain[:end] + '_Metadata' + self.identifier.replace('WB', '').lower()
                + f'/MapServer/{scale}/query')

    def tilemap_url(self, tile):
        end = self.resource_url.index(_WORLD_IMAGERY) + len(_WORLD_IMAGERY)
        return (self.resource_url[:end]
                + f'/MapServer/tilemap/{self.id}/{tile.level}/{tile.row}/{tile.col}')

    def asset_url(self, tile):
        return (self.resource_url
                .replace('{TileMatrixSet}', self.matrix_sets[0])
                .replace('{TileMatrix}', str(tile.level))
                .replace('{TileRow}', str(tile.row))
                .replace('{TileCol}', str(tile.col)))

    def point_query_params(self, tile):
        size = 1 << tile.level
        center_x = ((tile.col + 0.5) / size - 0.5) * WEB_MERCATOR_EQUATOR
        center_y = (0.5 - (tile.row + 0.5) / size) * WEB_MERCATOR_EQUATOR
        return [
            ('where', ''),
            ('geometry', json.dumps({'x': center_x, 'y': center_y}, separators=(',', ':'))),
            ('geometryType', 'esriGeometryPoint'),
            ('inSR', json.dumps({'wkid': 3857}, separators=(',', ':'))),
            ('spatialRel', 'esriSpatialRelWithin'),
            ('outFields', 'SRC_DATE2'),
            ('returnGeometry', 'false'),
            ('f', 'json'),
        ]


@dataclass(eq=False)
class EsriDatedTile:
    tile: object
    capture_date: datetime.date
    layer: EsriLayer

    @property
    def date(self):
        return self.capture_date

    @property
    def layer_date(self):
        return self.layer.date


@dataclass(eq=False)
class DateOnLayer:
    layer: EsriLayer
    source_date: datetime.date
    object_id: int
    is_complete: bool
    query_url: str

    @property
    def date(self):
        return self.source_date


def parse_capabilities(xml_bytes):
    root = ET.fromstring(xml_bytes)  # nosec B314 - provider WMTS XML
    contents = next((child for child in root if _local_name(child.tag) == 'Contents'), None)
    if contents is None:
        raise ValueError('Wayback capabilities are missing Contents.')
    layers = []
    by_id = {}
    for element in contents:
        if _local_name(element.tag) != 'Layer':
            continue
        title = identifier = fmt = template = None
        matrix_sets = []
        for child in element:
            name = _local_name(child.tag)
            if name == 'Title':
                title = child.text or ''
            elif name == 'Identifier':
                identifier = child.text or ''
            elif name == 'Format':
                fmt = child.text or 'image/jpeg'
            elif name == 'ResourceURL':
                template = child.attrib.get('template')
            elif name == 'TileMatrixSetLink':
                for sub in child:
                    if _local_name(sub.tag) == 'TileMatrixSet' and sub.text:
                        matrix_sets.append(sub.text)
        if not title or not identifier or not template:
            raise ValueError('Wayback capabilities contain an incomplete layer.')
        try:
            start = template.index(_TILE_MARKER) + len(_TILE_MARKER)
            end = template.index('/', start)
            layer_id = int(template[start:end])
        except (ValueError, TypeError) as exc:
            raise ValueError('Wayback layer ResourceURL has no layer ID.') from exc
        try:
            marker = '(Wayback '
            start = title.index(marker) + len(marker)
            layer_date = datetime.date.fromisoformat(title[start:title.index(')', start)])
        except ValueError as exc:
            raise ValueError(f'Wayback layer title has no release date: {title}') from exc
        layer = EsriLayer(
            title=title,
            identifier=identifier,
            format=fmt or 'image/jpeg',
            resource_url=template,
            matrix_sets=tuple(matrix_sets),
            id=layer_id,
            date=layer_date,
        )
        layers.append(layer)
        by_id[layer.id] = layer
    if not layers:
        raise ValueError('Wayback capabilities contain no layers.')
    return layers, by_id


def _polygon_rings_truncated(geometry):
    rings = []

    def add_ring(ring):
        points = []
        for index in range(ring.GetPointCount()):
            x, y = ring.GetPoint_2D(index)[:2]
            points.append([int(x), int(y)])
        rings.append(points)

    def walk(geom):
        geometry_type = geom.GetGeometryType()
        if geometry_type == ogr.wkbPolygon:
            for index in range(geom.GetGeometryCount()):
                add_ring(geom.GetGeometryRef(index))
        elif geometry_type in (ogr.wkbMultiPolygon, ogr.wkbGeometryCollection):
            for index in range(geom.GetGeometryCount()):
                walk(geom.GetGeometryRef(index))

    walk(geometry)
    return rings


def _trim_to_multipolygon(intersection):
    if intersection is None:
        return None
    geometry_type = intersection.GetGeometryType()
    if geometry_type == ogr.wkbMultiPolygon:
        return intersection
    if geometry_type == ogr.wkbPolygon:
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        multi.AddGeometry(intersection)
        return multi
    if geometry_type == ogr.wkbGeometryCollection:
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        added = False
        for index in range(intersection.GetGeometryCount() - 1, -1, -1):
            part = intersection.GetGeometryRef(index)
            if part.GetGeometryType() == ogr.wkbPolygon:
                multi.AddGeometry(part)
                added = True
        return multi if added else None
    return None


class WayBack:
    def __init__(self, http, layers, by_id):
        self.http = http
        self.layers = layers
        self.by_id = by_id

    @classmethod
    def load(cls, http, max_age=6 * 3600):
        raw = http.get(WAYBACK_CAPABILITIES_URL, max_age=max_age)
        layers, by_id = parse_capabilities(raw)
        return cls(http, layers, by_id)

    def _get_json(self, url):
        try:
            raw = self.http.get(url)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError('Expected a JSON object.')
            return data
        except Exception:  # noqa: BLE001 - invalid JSON or transport failures
            try:
                self.http.delete(url)
            except Exception:  # noqa: BLE001
                pass
            return None

    def get_date(self, layer, tile):
        url = (layer.metadata_url(tile.level) + '?'
               + urlencode(layer.point_query_params(tile)))
        data = self._get_json(url)
        if data:
            try:
                features = data.get('features') or []
                if features:
                    millis = features[0]['attributes']['SRC_DATE2']
                    if millis is not None:
                        return datetime.datetime.fromtimestamp(
                            int(millis) / 1000.0, datetime.timezone.utc).date()
            except (KeyError, IndexError, TypeError, ValueError, OverflowError, OSError):
                pass
        return layer.date

    def get_dates(self, tile):
        results = []
        skip_until = None
        last_date = None
        last_layer = None
        for layer in self.layers:
            if skip_until is not None:
                if layer.id == skip_until:
                    skip_until = None
                continue
            snapshot = self._get_json(layer.tilemap_url(tile))
            target = layer
            select_value = snapshot.get('select') if snapshot else None
            if isinstance(select_value, list) and select_value:
                try:
                    skip_until = int(select_value[0])
                    target = self.by_id.get(skip_until, layer)
                except (TypeError, ValueError):
                    skip_until = None
            data_values = snapshot.get('data') if snapshot else None
            if isinstance(data_values, list) and data_values and data_values[0] == 1:
                capture_date = self.get_date(target, tile)
                if last_date is not None and last_date != capture_date:
                    results.append(EsriDatedTile(tile=tile, capture_date=last_date, layer=last_layer))
                last_date = capture_date
                last_layer = target
        if last_date is not None and last_layer is not None:
            results.append(EsriDatedTile(tile=tile, capture_date=last_date, layer=last_layer))
        return results

    def download_tile(self, layer, tile):
        return self.http.get(layer.asset_url(tile))

    def _post_json(self, url, params):
        try:
            raw = self.http.post_form(url, params)
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get('error') is not None:
                raise ValueError('Esri query error.')
            return data
        except Exception:  # noqa: BLE001 - invalid JSON or transport failures
            try:
                self.http.delete(url, form_body(params))
            except Exception:  # noqa: BLE001
                pass
            return None

    def _get_features(self, query_url, params):
        data = self._post_json(query_url, params)
        if data is None or data.get('error') is not None:
            return None
        features = data.get('features')
        if not isinstance(features, list):
            return None
        count = len(features)
        while data.get('exceededTransferLimit') is True:
            page_params = list(params) + [('resultOffset', str(count))]
            data = self._post_json(query_url, page_params)
            if data is None or data.get('error') is not None:
                return None
            more = data.get('features')
            if not isinstance(more, list):
                return None
            features.extend(more)
            count += len(more)
        return features

    def get_dates_on_layer(self, layer, aoi_3857, zoom):
        query_url = layer.metadata_url(zoom)
        rings = _polygon_rings_truncated(aoi_3857)
        params = [
            ('where', ''),
            ('geometry', json.dumps({'rings': rings}, separators=(',', ':'))),
            ('geometryType', 'esriGeometryPolygon'),
            ('inSR', '{"wkid":3857}'),
            ('spatialRel', 'esriSpatialRelIntersects'),
            ('outFields', 'OBJECTID,SRC_DATE2'),
            ('returnGeometry', 'false'),
            ('f', 'json'),
        ]
        features = self._get_features(query_url, params)
        if features is None:
            return []
        try:
            complete = len(features) == 1
            output = []
            for feature in features:
                attributes = feature.get('attributes') or {}
                millis = attributes['SRC_DATE2']
                object_id = attributes['OBJECTID']
                if millis is None or object_id is None:
                    raise ValueError('Missing date attributes.')
                source_date = datetime.datetime.fromtimestamp(
                    int(millis) / 1000.0, datetime.timezone.utc).date()
                output.append(DateOnLayer(
                    layer=layer,
                    source_date=source_date,
                    object_id=int(object_id),
                    is_complete=complete,
                    query_url=query_url,
                ))
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, OSError):
            return []
        output.sort(key=lambda item: item.source_date)
        return output

    def get_dated_region(self, date_on_layer, aoi_3857):
        params = [
            ('where', ''),
            ('objectIds', str(date_on_layer.object_id)),
            ('outFields', 'OBJECTID'),
            ('returnGeometry', 'true'),
            ('geometryPrecision', '2'),
            ('f', 'json'),
        ]
        try:
            raw = self.http.post_form(date_on_layer.query_url, params)
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get('error') is not None:
                raise ValueError('Esri query failed.')
            features = data.get('features') or []
            geometry_dict = features[0]['geometry']
            if not isinstance(geometry_dict, dict):
                raise ValueError('Esri query returned no geometry.')
            geometry = ogr.CreateGeometryFromEsriJson(json.dumps(geometry_dict))
            if geometry is None:
                raise ValueError('Invalid Esri geometry.')
            if not geometry.IsValid():
                valid = geometry.MakeValid(['MODE=STRUCTURE'])
                if valid is None or not valid.IsValid():
                    raise ValueError('Invalid Esri geometry.')
                geometry = valid
            intersection = aoi_3857.Intersection(geometry)
            trimmed = _trim_to_multipolygon(intersection)
        except Exception:  # noqa: BLE001 - delete cached bad response and continue
            try:
                self.http.delete(date_on_layer.query_url, form_body(params))
            except Exception:  # noqa: BLE001
                pass
            return None
        return trimmed
