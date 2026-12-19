"""UDP 10001 discovery responder (adapted from Keystone's discovery.py, Apache-2.0)."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import struct
import sys
import time
from collections.abc import Callable

from . import tlv
from .identity import Identity
from .profiles import Profile

LOG = logging.getLogger(__name__)

PORT = 10001
MCAST_GROUP = "233.89.188.1"
IP_PKTINFO = getattr(socket, "IP_PKTINFO", 8)  # Linux value; Python exposes it only on some builds


def parse_query(wire: bytes, mac: bytes) -> int | None:
    """Return the command to answer (0 = scan, 4 = query for our MAC), or None to ignore."""
    if not 4 <= len(wire) <= 64:
        return None
    version, command, length = tlv.HEADER.unpack_from(wire)
    if version != 1 or len(wire) != 4 + length:
        return None
    if command == 0 and length == 0:
        return 0
    if command == 4 and wire[4:] == mac:
        return 4
    return None


def detect_ip(towards: str) -> str:
    """Local IPv4 address used to reach ``towards`` (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((towards, PORT))
        return s.getsockname()[0]


class Responder(asyncio.DatagramProtocol):
    def __init__(self, profile: Profile, identity: Identity, *, ip: str, hostname: str,
                 is_enabled: Callable[[], bool] | None = None) -> None:
        self.profile = profile
        self.identity = identity
        self.ip = ipaddress.IPv4Address(ip).packed
        self.hostname = hostname
        self.mac = tlv.mac_bytes(identity.mac)
        self.started = time.monotonic()
        self.transport: asyncio.DatagramTransport | None = None
        self.askers: set[str] = set()  # controllers ask every few seconds; each is logged once
        self.sock: socket.socket | None = None  # set by serve(); replies go out with an explicit source IP
        self.is_enabled = is_enabled  # when it returns False, stay silent so the console sees us offline

    def build(self, command: int) -> bytes:
        return tlv.encode(
            command,
            self.profile.fields(
                mac=self.mac,
                ip=self.ip,
                uptime=int(time.monotonic() - self.started),
                hostname=self.hostname,
                adopted=self.identity.adopted,
                guid=self.identity.guid,
            ),
        )

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        command = parse_query(data, self.mac)
        if command is None or self.transport is None:
            return
        if self.is_enabled is not None and not self.is_enabled():
            return  # powered off from the dashboard: don't answer, so the device drops off the console
        if addr[0] not in self.askers:
            self.askers.add(addr[0])
            LOG.info("Discovery query (cmd=%d) from %s -> answering as %s", command, addr[0], self.profile.platform)
        self.send(self.build(command), addr)

    def send(self, packet: bytes, addr: tuple[str, int]) -> None:
        """Reply from the advertised address: on a host with a secondary IP (e.g. a Home Assistant host also
        running Keystone) the kernel would otherwise pick the primary one, and the console ignores the reply."""
        assert self.transport is not None
        sock = self.sock  # the raw socket: asyncio's TransportSocket wrapper has no sendmsg()
        if sys.platform == "linux" and sock is not None:
            pktinfo = struct.pack("@I4s4s", 0, self.ip, bytes(4))  # in_pktinfo: ifindex, spec_dst, addr
            sock.sendmsg([packet], [(socket.IPPROTO_IP, IP_PKTINFO, pktinfo)], 0, addr)
        else:
            self.transport.sendto(packet, addr)


async def serve(responder: Responder, *, bind: str = "0.0.0.0", port: int = PORT) -> asyncio.DatagramTransport:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind((bind, port))
    for iface in (socket.inet_ntoa(responder.ip), "0.0.0.0"):
        try:
            mreq = socket.inet_aton(MCAST_GROUP) + socket.inet_aton(iface)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            break
        except OSError as exc:
            LOG.debug("Multicast join via %s failed: %s", iface, exc)
    sock.setblocking(False)
    responder.sock = sock
    transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(lambda: responder, sock=sock)
    return transport


def announce(responder: Responder, dest: tuple[str, int]) -> None:
    """Send one unsolicited response, e.g. to Protect's own UDP port across VLANs."""
    responder.send(responder.build(0), dest)
