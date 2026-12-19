"""Device profiles: the model-specific part of a discovery response.

A profile holds every field that is the same for all units of one model. Per-unit fields
(MAC, IP, uptime, hostname, adoption flag, GUID) come from the Identity at send time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import tlv
from .tlv import T

# Fields filled per unit; everything else in a capture is copied verbatim.
PER_UNIT = {T.IPINFO, T.PRIMARY_ADDRESS, T.HWADDR, T.UPTIME, T.HOSTNAME, T.DEFAULT, T.GUID}
# 0x26 matched on every adopted device in one network (controller-related), so it is
# dropped: an unadopted unit must not claim a controller.
DROP = {0x26}


@dataclass
class Profile:
    name: str
    platform: str
    sysid: int
    firmware: str
    # Model-wide fields after SYSID, in wire order, as (type, value).
    extra: list[tuple[int, bytes]] = field(default_factory=list)
    verified: bool = False
    default_width: int = 1  # bytes in the DEFAULT (unadopted) flag: 1 on current firmware, 4 on G3 and older G6 firmware

    def fields(self, *, mac: bytes, ip: bytes, uptime: int, hostname: str, adopted: bool, guid: str):
        addr = mac + ip
        return [
            (T.IPINFO, addr),
            (T.PRIMARY_ADDRESS, addr),
            (T.HWADDR, mac),
            (T.UPTIME, max(0, min(uptime, 0xFFFFFFFF)).to_bytes(4, "big")),
            (T.HOSTNAME, hostname.encode()[:63]),
            (T.PLATFORM, self.platform.encode()[:63]),
            (T.DEFAULT, int(not adopted).to_bytes(self.default_width, "big")),
            (T.FW_VERSION, self.firmware.encode()[:127]),
            (T.SYSID, self.sysid.to_bytes(2, "little")),
            (T.GUID, guid.encode()),
            *self.extra,
        ]


BUILTIN = {
    # Captured from a real G5 Turret Ultra on the LAN. Use it to prove the pipeline: if Protect
    # lists this emulator as a new G5 Turret Ultra, discovery works end to end.
    "g5-turret-ultra": Profile(
        name="g5-turret-ultra",
        platform="UVC G5 Turret Ultra",
        sysid=0xA59C,
        firmware="UVC.SAV530q.v5.6.25.67.e213b15.261116.1049",
        extra=[
            (0x2B, bytes.fromhex("d37843201c2543d1b7a05b640bf2adff")),
            (0x2C, b"\x03"),
            (0x3B, b"\x00\x00\x00\x00"),
        ],
        verified=True,
    ),
    # Captured from a real G6 Entry on firmware 5.6.25, both adopted and unadopted. Firmware 5.1.219 sent a 4-byte DEFAULT
    # flag and no 0x3B; 5.6.25 sends a 1-byte flag and 0x3B = 1 (0 on G5 Turret Ultra; meaning unknown).
    "g6-entry": Profile(
        name="g6-entry",
        platform="UVC G6 Entry",
        sysid=0xA063,
        firmware="UVC.SAV539gP.v5.6.25.67.e213b15.261116.1122",
        extra=[
            (0x2B, bytes.fromhex("1a0d5bffb4314083bdece982b1e03df1")),
            (0x2C, b"\x03"),
            (0x3B, b"\x00\x00\x00\x01"),
        ],
        verified=True,
    ),
}


def from_capture(path: Path) -> Profile:
    """Build a profile from a `g6emu probe --save` file of a real, ideally unadopted, device."""
    data = json.loads(path.read_text())
    pkt = tlv.decode(bytes.fromhex(data["packet"]))
    platform = pkt.get(T.PLATFORM)
    sysid = pkt.get(T.SYSID)
    if platform is None or sysid is None:
        raise ValueError(f"{path}: capture has no platform/sysid field")
    return Profile(
        default_width=len(pkt.get(T.DEFAULT) or b"\x01"),
        name=f"capture:{path.name}",
        platform=platform.decode(),
        sysid=int.from_bytes(sysid, "little"),
        firmware=(pkt.get(T.FW_VERSION) or b"").decode(),
        extra=[
            (kind, value)
            for kind, value in pkt.fields
            if kind not in PER_UNIT | DROP | {T.PLATFORM, T.SYSID, T.FW_VERSION}
        ],
        verified=True,
    )
