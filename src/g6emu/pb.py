"""Minimal protobuf wire codec for the few UniFi Access messages the hub exchanges over MQTT.

Field numbers come from the descriptors embedded in UniFi Access (base.proto, devices.proto, uah.proto);
see docs/protocol-notes.md. Only the field kinds those messages use are supported: varints and
length-delimited fields (strings, bytes, nested messages).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass


def _varint(value: int) -> bytes:
    value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return result, pos


def encode(fields: list[tuple[int, int | str | bytes]]) -> bytes:
    """Encode (field number, value) pairs: ints as varints, str/bytes as length-delimited."""
    out = bytearray()
    for number, value in fields:
        if isinstance(value, bool | int):
            out += _varint(number << 3) + _varint(int(value))
        else:
            raw = value.encode() if isinstance(value, str) else value
            out += _varint(number << 3 | 2) + _varint(len(raw)) + raw
    return bytes(out)


def decode(data: bytes) -> dict[int, list[int | bytes]]:
    """Decode into {field number: [values]}; length-delimited values stay bytes."""
    fields: dict[int, list[int | bytes]] = defaultdict(list)
    pos = 0
    while pos < len(data):
        key, pos = _read_varint(data, pos)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _read_varint(data, pos)
            fields[number].append(value)
        elif wire == 2:
            length, pos = _read_varint(data, pos)
            fields[number].append(data[pos:pos + length])
            pos += length
        elif wire == 1:
            fields[number].append(data[pos:pos + 8])
            pos += 8
        elif wire == 5:
            fields[number].append(data[pos:pos + 4])
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
    return dict(fields)


def _string(fields: dict[int, list[int | bytes]], number: int) -> str | None:
    values = fields.get(number)
    return bytes(values[0]).decode() if values else None  # type: ignore[arg-type]


# base.proto: Message { repeated MetaData meta = 1; bytes payloads = 2; }  MetaData { key = 1; value = 2; }
def rpc_message(meta: dict[str, str], payload: bytes = b"") -> bytes:
    fields: list[tuple[int, int | str | bytes]] = [(1, encode([(1, k), (2, v)])) for k, v in meta.items()]
    if payload:
        fields.append((2, payload))
    return encode(fields)


def parse_rpc_message(data: bytes) -> tuple[dict[str, str], bytes]:
    fields = decode(data)
    meta = {}
    for item in fields.get(1, []):
        kv = decode(item)  # type: ignore[arg-type]
        meta[bytes(kv.get(1, [b""])[0]).decode()] = bytes(kv.get(2, [b""])[0]).decode()
    payload = fields.get(2, [b""])[0]
    return meta, payload  # type: ignore[return-value]


# devices.proto: DeviceStat { id = 1; model = 2; name = 3; repeated attrs = 4; }
def device_stat(device_id: str, model: str, name: str, attrs: list[str]) -> bytes:
    return encode([(1, device_id), (2, model), (3, name), *((4, a) for a in attrs)])


# uah.proto: IoActionChanges { repeated IoActionChange actions = 1; repeated PowerEventInfo power_event = 2; }
#            IoActionChange { action = 1; value = 2; }
def io_action_changes(actions: dict[str, str], power_event: tuple[bytes, ...] = ()) -> bytes:
    fields: list[tuple[int, int | str | bytes]] = [(1, encode([(1, k), (2, v)])) for k, v in actions.items()]
    fields += [(2, pe) for pe in power_event]
    return encode(fields)


# uah.proto: PowerEventInfo { action = 1; optional bool status = 2; optional int32 value = 3; }
def power_event_info(action: str, *, status: bool | None = None, value: int | None = None) -> bytes:
    fields: list[tuple[int, int | str | bytes]] = [(1, action)]
    if status is not None:
        fields.append((2, status))
    if value is not None:
        fields.append((3, value))
    return encode(fields)


# uah.proto: RelayUnlock { string UserId = 1; ...; string source = 5; ...; string access_device_id = 7; ...;
#            string viewer_id = 10; ... }
@dataclass
class RelayUnlock:
    user_id: str
    source: str
    access_device_id: str
    viewer_id: str


def relay_unlock(data: bytes) -> RelayUnlock:
    """Decode who asked for an unlock and from where; absent fields are empty."""
    fields = decode(data)
    return RelayUnlock(*(_string(fields, number) or "" for number in (1, 5, 7, 10)))


# uah.proto: AccessEvent { device_id = 1; access_device_id = 2; user_id = 3; user_type = 4; ...;
#            required location_id = 6; authentication_type = 7; ...; int32 reason_code = 10;
#            required success = 11; ...; int64 timestamp = 15; ...; source = 17; ...; viewer_id = 22; ... }
def access_event(device_id: str, authentication_type: str, unlock: RelayUnlock, timestamp: int) -> bytes:
    """The AccessEvent a UA Hub Door Mini reports when it lets someone through; Access logs the entry from it."""
    return encode([
        (1, device_id), (2, unlock.access_device_id), (3, unlock.user_id), (4, "user"),
        (6, ""),  # location_id is a required field, which the real hub leaves empty here
        (7, authentication_type), (10, 0), (11, True), (15, timestamp),
        (17, unlock.source), (22, unlock.viewer_id),
    ])


# uah.proto: WiringStatusByBitmap { uint64 data = 1; }
def wiring_status_bitmap(data: int) -> bytes:
    return encode([(1, data)])


# uah.proto: UAHUpdateV2 { int64 revision = 1; ...; string db_url = 6; string access_token = 7; ... }
@dataclass
class UAHUpdateV2:
    revision: int | None
    db_url: str | None
    access_token: str | None


def update_v2(data: bytes) -> UAHUpdateV2:
    """Decode the fields the hub needs from a /config/update push: target revision and the DB download."""
    fields = decode(data)
    revision = fields.get(1)
    return UAHUpdateV2(int(revision[0]) if revision else None, _string(fields, 6), _string(fields, 7))  # type: ignore[arg-type]


def update_v2_revision(data: bytes) -> int | None:
    return update_v2(data).revision
