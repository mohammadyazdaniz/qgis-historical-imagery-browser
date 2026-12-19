# SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal protobuf wire-format decoder (no generated code, no dependencies).

Only the wire types used by the Google Keyhole dbRoot and quadtree packets are
decoded: varints, fixed-width values, length-delimited fields and groups.
"""


class ProtoError(ValueError):
    """Raised when a protobuf message is malformed or truncated."""


def read_varint(data, pos):
    result = 0
    shift = 0
    length = len(data)
    while True:
        if pos >= length:
            raise ProtoError('Truncated varint.')
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift >= 70:
            raise ProtoError('Varint is too long.')


def _skip_value(data, pos, wire_type, field_number=None, depth=0):
    """Return the position after a value of the given wire type."""
    length = len(data)
    if wire_type == 0:
        _, pos = read_varint(data, pos)
        return pos
    if wire_type == 1:
        if pos + 8 > length:
            raise ProtoError('Truncated fixed64 value.')
        return pos + 8
    if wire_type == 2:
        size, pos = read_varint(data, pos)
        if pos + size > length:
            raise ProtoError('Truncated length-delimited field.')
        return pos + size
    if wire_type == 3:
        if depth > 64:
            raise ProtoError('Protobuf groups are nested too deeply.')
        while True:
            key, pos = read_varint(data, pos)
            sub_field, sub_wire = key >> 3, key & 7
            if sub_wire == 4:
                if sub_field != field_number:
                    raise ProtoError('Mismatched end-group field.')
                return pos
            if sub_field == 0:
                raise ProtoError('Invalid field number 0.')
            pos = _skip_value(data, pos, sub_wire, sub_field, depth + 1)
    if wire_type == 5:
        if pos + 4 > length:
            raise ProtoError('Truncated fixed32 value.')
        return pos + 4
    if wire_type == 4:
        raise ProtoError('Unexpected end-group marker.')
    raise ProtoError(f'Unsupported wire type {wire_type}.')


def parse_fields(data):
    """Decode a protobuf message into {field_number: [value, ...]}.

    Varints become ints, length-delimited/fixed values become bytes and groups
    become nested dicts produced by parse_fields().
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ProtoError('Protobuf message must be bytes.')
    data = bytes(data)
    fields = {}
    pos = 0
    length = len(data)
    while pos < length:
        key, pos = read_varint(data, pos)
        field_number, wire_type = key >> 3, key & 7
        if field_number == 0:
            raise ProtoError('Invalid field number 0.')
        if wire_type == 0:
            value, pos = read_varint(data, pos)
        elif wire_type == 1:
            if pos + 8 > length:
                raise ProtoError('Truncated fixed64 value.')
            value = data[pos:pos + 8]
            pos += 8
        elif wire_type == 2:
            size, pos = read_varint(data, pos)
            if pos + size > length:
                raise ProtoError('Truncated length-delimited field.')
            value = data[pos:pos + size]
            pos += size
        elif wire_type == 3:
            value, pos = _parse_group(data, pos, field_number)
        elif wire_type == 5:
            if pos + 4 > length:
                raise ProtoError('Truncated fixed32 value.')
            value = data[pos:pos + 4]
            pos += 4
        elif wire_type == 4:
            raise ProtoError('Unexpected end-group marker.')
        else:
            raise ProtoError(f'Unsupported wire type {wire_type}.')
        fields.setdefault(field_number, []).append(value)
    return fields


def _parse_group(data, pos, field_number):
    """Parse a group body starting at pos (just after the start-group key).

    Returns (nested_fields, position_after_end_group).
    """
    fields = {}
    length = len(data)
    while True:
        if pos >= length:
            raise ProtoError('Unterminated group.')
        key, pos = read_varint(data, pos)
        number, wire_type = key >> 3, key & 7
        if wire_type == 4:
            if number != field_number:
                raise ProtoError('Mismatched end-group field.')
            return fields, pos
        if number == 0:
            raise ProtoError('Invalid field number 0.')
        if wire_type == 0:
            value, pos = read_varint(data, pos)
        elif wire_type == 1:
            if pos + 8 > length:
                raise ProtoError('Truncated fixed64 value.')
            value = data[pos:pos + 8]
            pos += 8
        elif wire_type == 2:
            size, pos = read_varint(data, pos)
            if pos + size > length:
                raise ProtoError('Truncated length-delimited field.')
            value = data[pos:pos + size]
            pos += size
        elif wire_type == 3:
            value, pos = _parse_group(data, pos, number)
        elif wire_type == 5:
            if pos + 4 > length:
                raise ProtoError('Truncated fixed32 value.')
            value = data[pos:pos + 4]
            pos += 4
        else:
            raise ProtoError(f'Unsupported wire type {wire_type}.')
        fields.setdefault(number, []).append(value)


def first_int(fields, field_number, default=0):
    values = fields.get(field_number)
    if values and isinstance(values[0], int):
        return values[0]
    return default


def first_bytes(fields, field_number, default=b''):
    values = fields.get(field_number)
    if values and isinstance(values[0], (bytes, bytearray)):
        return bytes(values[0])
    return default


def repeated_bytes(fields, field_number):
    return [bytes(value) for value in fields.get(field_number, [])
            if isinstance(value, (bytes, bytearray))]


def repeated_groups(fields, field_number):
    return [value for value in fields.get(field_number, []) if isinstance(value, dict)]
