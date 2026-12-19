"""Active discovery scan: ask every UniFi device on the LAN to describe itself."""

from __future__ import annotations

import socket
import time

from . import tlv
from .discovery import MCAST_GROUP, PORT

QUERY = tlv.HEADER.pack(1, 0, 0)


def scan(hosts: list[str], *, timeout: float = 4.0) -> list[tuple[str, bytes]]:
    """Return unique (ip, packet) replies to a v1 scan sent by broadcast, multicast and unicast."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.bind(("", 0))
        s.settimeout(0.25)
        for dest in ["255.255.255.255", MCAST_GROUP, *hosts]:
            try:
                s.sendto(QUERY, (dest, PORT))
            except OSError:
                pass
        replies: list[tuple[str, bytes]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, (ip, _) = s.recvfrom(4096)
            except TimeoutError:
                continue
            if data != QUERY and (ip, data) not in replies:
                replies.append((ip, data))
    return replies


def render(ip: str, packet: bytes) -> str:
    pkt = tlv.decode(packet)
    lines = [f"=== {ip}  v{pkt.version} cmd={pkt.command}  {len(packet)} B"]
    lines += [f"  {tlv.describe(kind, value)}" for kind, value in pkt.fields]
    return "\n".join(lines)
