# SPDX-License-Identifier: GPL-3.0-or-later
"""Google Earth Time Machine / Keyhole protocol port (from GEHistoricalImagery)."""
import datetime
import struct
import threading
import zlib
from dataclasses import dataclass, field

from . import pb
from .geo import MIN_JPEG_DATE, decode_packed_date, sub_index

DBROOT_URL = 'https://khmdb.google.com/dbRoot.v5?db=tm&hl=en&gl=us&output=proto'
PACKET_URL = 'https://khmdb.google.com/flatfile?db=tm&qp-{path}-q.{epoch}'
ASSET_URL_PROVIDER = 'https://khmdb.google.com/flatfile?db=tm&f1-{path}-i.{epoch}-{packed:x}'
ASSET_URL_NO_PROVIDER = 'https://kh.google.com/flatfile?f1-{path}-i.{epoch}'

MAGIC_LE = 0x7468DEAD
MAGIC_SWAPPED = 0xADDE6874


def xor_stream(key, data):
    """Weak XOR stream obfuscation used by upstream (DbRoot.Encode).

    This is not cryptography; it only reproduces the provider's wire format.
    """
    if not key:
        raise ValueError('Missing dbRoot encryption data.')
    output = bytearray(data)
    offset = 16
    key_length = len(key)
    for index in range(len(output)):
        if offset >= key_length:
            raise ValueError('dbRoot encryption data is too short.')
        output[index] ^= key[offset]
        offset += 1
        if (offset & 7) == 0:
            offset += 16
        if offset >= key_length:
            offset = (offset + 8) % 24
    return bytes(output)


def decompress_buffer(data):
    if len(data) < 8:
        raise ValueError('Failed to determine packet size.')
    magic = struct.unpack('<I', data[:4])[0]
    if magic == MAGIC_LE:
        size = struct.unpack('<I', data[4:8])[0]
    elif magic == MAGIC_SWAPPED:
        size = struct.unpack('>I', data[4:8])[0]
    else:
        raise ValueError('Failed to determine packet size.')
    try:
        output = zlib.decompress(data[8:])
    except zlib.error as exc:
        raise ValueError('Could not decompress provider data.') from exc
    if size and len(output) != size:
        raise ValueError('Decompressed packet size does not match its header.')
    return output


@dataclass(frozen=True)
class DatedEntry:
    packed: int
    epoch: int
    provider: int


@dataclass
class TmLayer:
    layer_type: int = 0
    epoch: int = 0
    provider: int = 0
    dates_present: bool = False
    dated: list = field(default_factory=list)
    shared_date: int = 0


@dataclass
class TmNode:
    flags: int = 0
    cache_epoch: int = 0
    layers: list = field(default_factory=list)
    channel: int = 0

    def dated_tiles(self, tile):
        imagery = next((layer for layer in self.layers if layer.layer_type == 0), None)
        history = next((layer for layer in self.layers if layer.layer_type == 3), None)
        if history is None or not history.dates_present:
            if imagery is None:
                return []
            return [TmDatedTile(
                tile=tile,
                date=datetime.date.min,
                epoch=imagery.epoch,
                provider=0,
                packed=None,
                asset_url=ASSET_URL_NO_PROVIDER.format(path=tile.path, epoch=imagery.epoch),
            )]
        dated_tiles = []
        for entry in history.dated:
            if entry.packed <= MIN_JPEG_DATE:
                continue
            date = decode_packed_date(entry.packed)
            if entry.provider != 0:
                dated_tiles.append(TmDatedTile(
                    tile=tile,
                    date=date,
                    epoch=entry.epoch,
                    provider=entry.provider,
                    packed=entry.packed,
                    asset_url=ASSET_URL_PROVIDER.format(
                        path=tile.path, epoch=entry.epoch, packed=entry.packed),
                ))
            elif imagery is not None:
                dated_tiles.append(TmDatedTile(
                    tile=tile,
                    date=date,
                    epoch=imagery.epoch,
                    provider=0,
                    packed=entry.packed,
                    asset_url=ASSET_URL_NO_PROVIDER.format(path=tile.path, epoch=imagery.epoch),
                ))
        return dated_tiles


@dataclass(frozen=True)
class TmDatedTile:
    tile: object
    date: datetime.date
    epoch: int
    provider: int
    packed: object
    asset_url: str


def parse_layer(data):
    fields = pb.parse_fields(data)
    layer_type = pb.first_int(fields, 1, 0)
    epoch = pb.first_int(fields, 2, 0)
    provider = pb.first_int(fields, 3, 0)
    dates_raw = pb.first_bytes(fields, 4, None)
    dated = []
    shared_date = 0
    if dates_raw is not None:
        date_fields = pb.parse_fields(dates_raw)
        shared_date = pb.first_int(date_fields, 2, 0)
        for entry_bytes in pb.repeated_bytes(date_fields, 1):
            entry = pb.parse_fields(entry_bytes)
            dated.append(DatedEntry(
                packed=pb.first_int(entry, 1, 0),
                epoch=pb.first_int(entry, 2, 0),
                provider=pb.first_int(entry, 3, 0),
            ))
    return TmLayer(layer_type=layer_type, epoch=epoch, provider=provider,
                   dates_present=dates_raw is not None, dated=dated,
                   shared_date=shared_date)


def parse_node(data):
    fields = pb.parse_fields(data)
    return TmNode(
        flags=pb.first_int(fields, 1, 0),
        cache_epoch=pb.first_int(fields, 2, 0),
        layers=[parse_layer(raw) for raw in pb.repeated_bytes(fields, 3)],
        channel=pb.first_int(fields, 4, 0),
    )


def parse_packet(data):
    fields = pb.parse_fields(data)
    packet_epoch = pb.first_int(fields, 1, 0)
    nodes = {}
    for group in pb.repeated_groups(fields, 2):
        index = pb.first_int(group, 3, None)
        node_raw = pb.first_bytes(group, 4, None)
        if index is not None and node_raw is not None:
            nodes[index] = parse_node(node_raw)
    return packet_epoch, nodes


class DbRoot:
    """Decrypted Time Machine dbRoot plus thread-safe quadtree packet access."""

    def __init__(self, http, quadtree_version, providers, key):
        self.http = http
        self.quadtree_version = quadtree_version
        self.providers = providers
        self.key = key
        self._packets = {}
        self._inflight = {}
        self._lock = threading.Lock()

    @classmethod
    def load(cls, http, max_age=6 * 3600):
        raw = http.get(DBROOT_URL, max_age=max_age)
        encrypted = pb.parse_fields(raw)
        key = pb.first_bytes(encrypted, 2, b'')
        payload = pb.first_bytes(encrypted, 3, b'')
        if not key or not payload:
            raise ValueError('Invalid dbRoot response.')
        plain = decompress_buffer(xor_stream(key, payload))
        dbroot = pb.parse_fields(plain)
        version_raw = pb.first_bytes(dbroot, 13, b'')
        if not version_raw:
            raise ValueError('dbRoot is missing its database version.')
        version = pb.parse_fields(version_raw)
        quadtree_version = pb.first_int(version, 1, 0)
        providers = {}
        for provider_raw in pb.repeated_bytes(dbroot, 3):
            provider = pb.parse_fields(provider_raw)
            provider_id = pb.first_int(provider, 1, 0)
            copyright_raw = pb.first_bytes(provider, 2, b'')
            copyright_text = ''
            if copyright_raw:
                copyright_message = pb.parse_fields(copyright_raw)
                copyright_text = pb.first_bytes(copyright_message, 2, b'').decode('utf-8', 'replace')
            providers[provider_id] = copyright_text
        return cls(http, quadtree_version, providers, key)

    def provider_copyright(self, provider_id):
        return self.providers.get(provider_id, '')

    def clear_cache(self):
        with self._lock:
            self._packets.clear()
            self._inflight.clear()

    def _fetch_packet(self, path, epoch):
        url = PACKET_URL.format(path=path, epoch=epoch)
        raw = self.http.get(url)
        plain = decompress_buffer(xor_stream(self.key, raw))
        return parse_packet(plain)[1]

    def _get_packet(self, path, epoch):
        key = (path, epoch)
        with self._lock:
            cached = self._packets.get(key)
            if cached is not None:
                return cached
            lock = self._inflight.setdefault(key, threading.Lock())
        with lock:
            with self._lock:
                cached = self._packets.get(key)
                if cached is not None:
                    return cached
            packet = self._fetch_packet(path, epoch)
            with self._lock:
                self._packets[key] = packet
                self._inflight.pop(key, None)
            return packet

    def get_node(self, tile):
        path = tile.path
        packet = self._get_packet('0', self.quadtree_version)
        end = 4
        while end < len(path):
            prefix = path[:end]
            child = packet.get(sub_index(prefix))
            if child is None or child.cache_epoch == 0:
                return None
            packet = self._get_packet(prefix, child.cache_epoch)
            end += 4
        return packet.get(tile.sub_index)

    def dated_tiles(self, node, tile):
        return node.dated_tiles(tile)

    def get_asset(self, dated_tile):
        raw = self.http.get(dated_tile.asset_url)
        return xor_stream(self.key, raw)
