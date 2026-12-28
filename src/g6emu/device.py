"""The emulated device: discovery responder, local HTTPS API and control link, sharing one state."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web

from . import discovery, recorded, tls
from .avclient import AvClient
from .control import ControlApi, load_token
from .identity import Identity
from .mgmt import MgmtApi
from .profiles import Profile
from .status import Broadcaster
from .stream import SYNTHETIC, Source, StreamManager

LOG = logging.getLogger(__name__)
FIRMWARE_REBOOT_S = 20.0  # how long a firmware "update" keeps the camera offline, like a real flash + reboot
PROTOCOL_VERSION = 67  # the ".67." in UVC firmware strings, also what Keystone's AI Port sends


def _deep_merge(target: dict[str, Any], change: dict[str, Any]) -> None:
    for key, value in change.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value)
        else:
            target[key] = value


# Protect takes channel sizes from the camera's ChangeVideoSettings reply (it never sends them) and
# derives the aspect ratio from the High channel. A real G6 Entry reports portrait 3:4 frames with
# hallwayMode 1 (sensor rotated 90 degrees); a 16:9 source looks right only when reported as landscape.
# The package camera (video4, snapshots mjpg2) is reported small: the real 3264x2448 makes the console
# ingest and record a large stream that a relayed doorbell rarely has a source for.
LANDSCAPE_SIZES = {"video1": (1920, 1080), "video2": (1280, 720), "video3": (640, 360), "mjpg1": (1920, 1080),
                   "video4": (640, 480), "mjpg2": (640, 480)}


def _landscape(video: dict[str, Any]) -> None:
    """Report the main-sensor channels as unrotated 16:9 and the package camera as a small 4:3."""
    video["hallwayMode"] = 0
    for name, (width, height) in LANDSCAPE_SIZES.items():
        if isinstance(video.get(name), dict):
            video[name].update(width=width, height=height)


class Device:
    def __init__(self, profile: Profile, identity: Identity, *, ip: str, hostname: str,
                 controller: str | None, state_dir: Path, source: Source | None = None,
                 detect: dict[str, Any] | None = None) -> None:
        self.profile = profile
        self.identity = identity
        self.ip = ip
        self.hostname = hostname
        self.controller = controller
        self.state_dir = state_dir
        self.started = time.monotonic()
        self.enabled = True  # dashboard power switch: when off, drop the link AND go silent on discovery
        self.wake = asyncio.Event()
        # Config sections keyed by their Change*Settings RPC, seeded with a real G6 Entry's replies.
        self.settings: dict[str, dict[str, Any]] = {
            fn: json.loads(json.dumps(reply).replace("{MAC}", identity.mac))
            for fn, reply in recorded.REPLIES.items() if fn.startswith("Change")
        }
        _landscape(self.settings["ChangeVideoSettings"]["video"])
        self.streams = StreamManager(source)
        self.detect = detect  # {"model", "fps", "threshold"} to run smart detections, else None
        self.smart: Any = None  # detect.SmartDetect once detection runs
        self.rebooting_until = 0.0  # after a firmware "update" the link stays down until then
        self.status_bus = Broadcaster()  # notified on link up/down, ring, stream start/stop, adoption

    def uptime(self) -> int:
        return max(1, int(time.monotonic() - self.started))

    def reconnect(self) -> None:
        self.wake.set()

    def install_firmware(self, uri: str) -> str | None:
        """Take the version from Protect's update URL and report it from now on, without flashing anything.

        Protect points the camera at `/internal/update/{platform}/{product}/{type}/{version}/{mac}`; the
        emulator keeps its behaviour and only stops showing up as outdated. Returns the new firmware string.
        """
        parts = urlsplit(uri).path.split("/")
        version = parts[6] if len(parts) > 7 and parts[1:3] == ["internal", "update"] else ""
        if re.fullmatch(r"UVC\.[\w.]+", version):
            firmware = version
        elif re.fullmatch(r"\d+\.\d+\.\d+", version):
            firmware = re.sub(r"\.v\d+\.\d+\.\d+\.", f".v{version}.", self.profile.firmware, count=1)
        else:
            return None
        self.profile.firmware = self.identity.firmware = firmware  # the profile is shared with discovery
        self.identity.save()
        self.rebooting_until = time.monotonic() + FIRMWARE_REBOOT_S
        self.started = self.rebooting_until  # uptime starts again after the "reboot"
        self.status_bus.notify()
        return firmware

    def semver(self) -> str:
        match = re.search(r"\.v(\d+\.\d+\.\d+)", self.profile.firmware)
        return match.group(1) if match else self.profile.firmware

    def mac_colon(self) -> str:
        return ":".join(self.identity.mac[i:i + 2] for i in range(0, 12, 2))

    def paired_to_door(self) -> bool:
        """Whether Access has paired this camera to a door (the reader NaCl key was exchanged)."""
        return (self.state_dir / "reader_nacl.key").is_file()

    def factory_reset(self) -> None:
        """Forget the controller like Protect's factoryReset RPC, so the unit advertises as unadopted."""
        self.identity.reset()
        self.identity.save()
        self.forget_controller_pin()
        self.status_bus.notify()

    def forget_controller_pin(self) -> None:
        """Drop the pinned console certificate, so the next control link trusts the new one on first use."""
        (self.state_dir / "controller.sha256").unlink(missing_ok=True)

    def reader_nacl_pk(self) -> str:
        """Base64 Curve25519 public key the camera returns in DoorAccessKeyExchange.

        Access pairs a Protect camera to a door by storing this key; without it the pairing fails
        with "get camera nacl key fail, nacl key is empty". The private half is kept (0600) so the key
        stays stable across restarts, matching what the console already stored.
        """
        from base64 import b64encode

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        raw = serialization.Encoding.Raw, serialization.PublicFormat.Raw, serialization.PrivateFormat.Raw
        key_file = self.state_dir / "reader_nacl.key"
        if key_file.is_file():
            priv = X25519PrivateKey.from_private_bytes(key_file.read_bytes())
        else:
            priv = X25519PrivateKey.generate()
            key_file.write_bytes(priv.private_bytes(raw[0], raw[2], serialization.NoEncryption()))
            key_file.chmod(0o600)
        return b64encode(priv.public_key().public_bytes(raw[0], raw[1])).decode()

    def merge_settings(self, section: str, change: dict[str, Any]) -> dict[str, Any]:
        """Apply a ChangeXxxSettings payload to the in-memory config and return the full section."""
        _deep_merge(self.settings[section], change)
        if section == "ChangeVideoSettings":
            _landscape(self.settings[section]["video"])  # Protect may send back the stored hallwayMode
        return self.settings[section]

    def _start_detection(self, client: AvClient) -> asyncio.Task[None] | None:
        """Run Keystone's detection pipeline on the (sub) RTSP feed and report like the real camera."""
        source = self.streams.source
        plates = bool(self.detect and self.detect.get("plates"))
        # Plates need the main stream's full resolution; detection alone does with the sub stream.
        url = source and (source.main if plates else (source.sub or source.main))
        if not self.detect or not url or url in SYNTHETIC:
            return None
        from . import detect  # Keystone + its numpy / onnxruntime / pillow: only with the `detect` extra

        fps = max(self.detect["fps"], detect.PLATE_MIN_FPS) if plates else self.detect["fps"]
        self.smart = detect.SmartDetect(
            self.identity.mac, lambda: self.settings["ChangeSmartDetectSettings"], client.send,
            model_dir=self.state_dir / "models", model=self.detect["model"], threshold=self.detect["threshold"],
            clock=client.now_ms, stream_ms=self.streams.stream_ms, notify=self.status_bus.notify, plates=plates)
        self.smart.info["fps"] = fps
        LOG.info("Smart detection: Keystone %s at %.1f fps%s", self.detect["model"], fps,
                 ", reading plates" if plates else "")
        def keep_latest(jpeg: bytes) -> None:
            self.streams.latest = (jpeg, time.monotonic())

        reader = detect.FrameReader(source.feeds.get(url), fps, vaapi=source.vaapi, full=plates)
        return asyncio.create_task(detect.run(reader, self.smart, on_frame=keep_latest))

    def features(self) -> dict[str, Any]:
        """Feature flags captured from a real G6 Entry (doorbell, speaker, Access, ...)."""
        return dict(recorded.HELLO["features"])

    def hello(self) -> dict[str, Any]:
        """The real G6 Entry's hello with this unit's address, uptime and firmware."""
        uptime = self.uptime()
        host = self.identity.hosts[0] if self.identity.hosts else ""
        name, _, port = host.rpartition(":")
        return {
            **{k: v for k, v in recorded.HELLO.items() if k != "features"},
            "connectionHost": name or host,
            "connectionSecurePort": int(port) if port.isdigit() else 7442,
            "fwVersion": self.profile.firmware,
            "semver": self.semver(),
            "ip": self.ip,
            "mac": self.identity.mac,
            "name": self.hostname,
            "uptime": uptime,
            "features": self.features(),
        }

    def status(self) -> dict[str, Any]:
        """Shape of a camera's /api/1.1/status (see docs/protocol-notes.md)."""
        host = self.identity.hosts[0] if self.identity.hosts else ""
        return {
            "board": {"hwaddr": self.identity.mac, "mac": self.mac_colon(), "name": self.profile.platform,
                      "maxTimeoutFwUpdate": 150, "maxTimeoutReboot": 30},
            "controller": {"controllerName": "", "host": host, "port": 0, "uri": "",
                           "state": "CONNECTED" if self.identity.adopted else "WAITING_FOR_CONTROLLER_ADDRESS"},
            "device": {"firstTimeUse": False, "language": "en-US"},
            "features": {"ledIr": 1, "ledStatus": 1, "mic": 1, "speaker": 1, "sdmmc": 0, "wifi": 0},
            "fw": {"protocolVer": PROTOCOL_VERSION, "version": self.profile.firmware},
            "hostName": self.hostname,
            "network": {"ip": self.ip, "nic": "eth0"},
            "system": {"cpu": 0, "loadavg": 0.1, "uptime": self.uptime()},
        }

    async def run(self, *, mgmt_port: int, announce: tuple[str, int] | None, control_port: int,
                  bind: str = "0.0.0.0") -> None:
        responder = discovery.Responder(self.profile, self.identity, ip=self.ip, hostname=self.hostname,
                                        is_enabled=lambda: self.enabled)
        await discovery.serve(responder)

        cert, key = tls.ensure_certificate(self.state_dir, self.identity.mac, self.ip)
        runner = web.AppRunner(MgmtApi(self).app(), access_log=None)
        await runner.setup()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind, mgmt_port))
        except PermissionError:
            raise SystemExit(f"Binding TCP {mgmt_port} needs root on macOS: run with sudo") from None
        await web.SockSite(runner, sock, ssl_context=tls.server_context(cert, key)).start()

        LOG.info("Advertising %s (sysid 0x%04x) as %r at %s, MAC %s, adopted=%s; HTTPS on %d",
                 self.profile.platform, self.profile.sysid, self.hostname, self.ip, self.identity.mac,
                 self.identity.adopted, mgmt_port)
        if not self.controller:
            LOG.warning("No --controller given: /manage accepts adoption from any host")

        client = AvClient(self, tls.client_context(cert, key))
        link = asyncio.create_task(client.run_forever())
        detection = self._start_detection(client)
        control = web.AppRunner(ControlApi(self, client, load_token(self.state_dir)).app(), access_log=None)
        await control.setup()
        await web.TCPSite(control, "0.0.0.0", control_port).start()
        LOG.info("Control API on :%d (POST /ring with the token in %s)", control_port,
                 self.state_dir / "control.token")
        try:
            while True:
                if announce and not self.identity.adopted and self.enabled:
                    discovery.announce(responder, announce)
                await asyncio.sleep(30)
        finally:
            link.cancel()
            if detection is not None:
                detection.cancel()
            await self.streams.stop_all()
            await control.cleanup()
            await runner.cleanup()
