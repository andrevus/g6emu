"""Ubiquiti discovery v1 packet format: a 4-byte header followed by type-length-value fields."""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass
from enum import IntEnum

HEADER = struct.Struct(">BBH")  # version, command, payload length
FIELD = struct.Struct(">BH")  # type, value length


class T(IntEnum):
    HWADDR = 0x01
    IPINFO = 0x02  # MAC (6 B) + IPv4 (4 B)
    FW_VERSION = 0x03
    UPTIME = 0x0A  # seconds, big-endian u32
    HOSTNAME = 0x0B
    PLATFORM = 0x0C  # display model, e.g. "UVC G5 Turret Ultra"
    ESSID = 0x0D
    WMODE = 0x0E
    SYSID = 0x10  # little-endian u16, e.g. 0xa59c
    MODEL = 0x14
    MODEL_V2 = 0x15
    FW_V2 = 0x16
    DEFAULT = 0x17  # 1 = factory default / unadopted
    GUID = 0x20  # ASCII UUID
    PRIMARY_ADDRESS = 0x2F  # MAC + IPv4, required by Protect 7.4+


TEXT_FIELDS = {T.FW_VERSION, T.HOSTNAME, T.PLATFORM, T.ESSID, T.MODEL, T.MODEL_V2, T.FW_V2, T.GUID}


@dataclass(frozen=True)
class Packet:
    version: int
    command: int
    fields: list[tuple[int, bytes]]

    def get(self, kind: int) -> bytes | None:
        return next((value for t, value in self.fields if t == kind), None)


def encode(command: int, fields: list[tuple[int, bytes]], *, version: int = 1) -> bytes:
    payload = b"".join(FIELD.pack(kind, len(value)) + value for kind, value in fields)
    return HEADER.pack(version, command, len(payload)) + payload


def decode(packet: bytes) -> Packet:
    if len(packet) < HEADER.size:
        raise ValueError("packet shorter than header")
    version, command, length = HEADER.unpack_from(packet)
    end = min(len(packet), HEADER.size + length)
    fields: list[tuple[int, bytes]] = []
    pos = HEADER.size
    while pos + FIELD.size <= end:
        kind, size = FIELD.unpack_from(packet, pos)
        pos += FIELD.size
        fields.append((kind, packet[pos:pos + size]))
        pos += size
    return Packet(version, command, fields)


def mac_bytes(mac: str) -> bytes:
    cleaned = mac.replace(":", "").replace("-", "").strip()
    if len(cleaned) != 12:
        raise ValueError(f"invalid MAC: {mac!r}")
    return bytes.fromhex(cleaned)


def describe(kind: int, value: bytes) -> str:
    """Human-readable rendering of one field, for probe output."""
    try:
        name = T(kind).name.lower()
    except ValueError:
        name = "?"
    if kind in TEXT_FIELDS:
        text = value.decode("utf-8", "replace")
    elif kind in (T.IPINFO, T.PRIMARY_ADDRESS) and len(value) == 10:
        text = f"{value[:6].hex(':')} {ipaddress.IPv4Address(value[6:])}"
    elif kind == T.HWADDR and len(value) == 6:
        text = value.hex(":")
    elif kind == T.UPTIME and len(value) == 4:
        text = f"{int.from_bytes(value, 'big')} s"
    elif kind == T.SYSID and len(value) == 2:
        text = f"0x{int.from_bytes(value, 'little'):04x}"
    else:
        text = value.hex()
    return f"0x{kind:02X} {name:16} {text}"
