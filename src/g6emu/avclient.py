"""Camera control link to Protect: wss://<console>:7442/camera/1.0/ws (ubnt_avclient protocol).

Framing, hello and paramAgreement follow Keystone's AI Port (`aiport.py: _connect_once`,
`_handle_msg`, `_dispatch_rpc`). Every message in both directions goes to the trace.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import hmac
import json
import logging
import secrets
import ssl
import time
import zlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp

from . import recorded, trace
from .tls import peer_fingerprint

if TYPE_CHECKING:
    from .device import Device

LOG = logging.getLogger(__name__)
DEFAULT_CONTROL_PORT = 7442
STABLE_LINK_S = 30.0
# RPCs that Keystone's AI Port acknowledges by echoing the payload back.
ECHO_RPCS = {
    "NetworkStatus", "StopService", "ChangeOsdSettings", "ChangeAnalyticsSettings",
    "ChangeEnhancedMotionSettings", "AudioAgentChangeTuning", "ManageRecording",
    "EnableLogging", "StopLogging", "SetTimezone", "ResetIspSettings",
}


def split_host(entry: str) -> tuple[str, int]:
    host, sep, port = entry.rpartition(":")
    if not sep or not port.isdigit():
        return entry, DEFAULT_CONTROL_PORT
    return host.strip("[]"), int(port)


class PinnedConnector(aiohttp.TCPConnector):
    """Rejects the TLS session unless the controller's leaf cert matches the pinned SHA-256."""

    def __init__(self, *, ssl_context: ssl.SSLContext, fingerprint: bytes) -> None:
        super().__init__(ssl=ssl_context)
        self.fingerprint = fingerprint

    async def _wrap_create_connection(self, *args, **kwargs):
        transport, protocol = await super()._wrap_create_connection(*args, **kwargs)
        der = transport.get_extra_info("ssl_object").getpeercert(binary_form=True)
        if not hmac.compare_digest(hashlib.sha256(der).digest(), self.fingerprint):
            transport.close()
            raise ssl.SSLError("controller certificate does not match the pinned fingerprint")
        return transport, protocol


class AvClient:
    def __init__(self, device: Device, ssl_context: ssl.SSLContext) -> None:
        self.device = device
        self.ssl = ssl_context
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.msg_id = 1
        self.clock_offset_ms = 0
        self.pending_sync: dict[int, int] = {}
        self.last_ring: float | None = None
        self.access_token: str | None = None  # from Access GetAccessKeys; the credential for Access APIs

    def now_ms(self) -> int:
        """Wall clock corrected by the time sync with Protect, as stamped on every message."""
        return int(time.time() * 1000 + self.clock_offset_ms)

    def link_up(self) -> bool:
        return self.ws is not None and not self.ws.closed

    async def set_enabled(self, on: bool) -> None:
        """Take the device online/offline from the dashboard: drop the link and go silent on discovery."""
        if on == self.device.enabled:
            return
        self.device.enabled = on
        if on:
            self.device.reconnect()  # wake run_forever so it connects again
        elif self.ws is not None and not self.ws.closed:
            await self.ws.close()  # the read loop ends; run_forever then parks on the disabled gate
        self.device.status_bus.notify()

    async def _pin(self, host: str, port: int) -> bytes:
        """Trust on first use: pin the controller's cert the first time, then enforce it."""
        pin_file = self.device.state_dir / "controller.sha256"
        if pin_file.is_file():
            return bytes.fromhex(pin_file.read_text().strip())
        fp = await peer_fingerprint(host, port, self.ssl)
        pin_file.write_text(fp.hex() + "\n")
        LOG.info("Pinned controller certificate %s:%d sha256=%s", host, port, fp.hex()[:16])
        return fp

    async def run_forever(self) -> None:
        backoff = 2.0
        while True:
            ident = self.device.identity
            if not self.device.enabled or not ident.hosts or not (ident.adopted or ident.token):
                await self.device.wake.wait()
                self.device.wake.clear()
                continue
            rebooting = self.device.rebooting_until - time.monotonic()
            if rebooting > 0:
                await asyncio.sleep(rebooting)
            started = time.monotonic()
            try:
                await self.connect_once()
                if time.monotonic() - started > STABLE_LINK_S:
                    backoff = 2.0
                else:
                    # Protect dropped us right away: back off instead of reconnecting in a tight loop.
                    LOG.warning("Control link dropped after %.1f s; retrying in %.0f s",
                                time.monotonic() - started, backoff)
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as exc:
                LOG.warning("Control link failed: %s; retrying in %.0f s", exc, backoff)
                trace.record("ws_error", error=str(exc))
            if time.monotonic() - started <= STABLE_LINK_S:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.device.wake.wait(), backoff)
                self.device.wake.clear()
                backoff = min(backoff * 2, 60.0)

    async def connect_once(self) -> None:
        dev, ident = self.device, self.device.identity
        host, port = split_host(ident.hosts[0])
        url = f"wss://{host}:{port}/camera/1.0/ws"
        if ident.token and not ident.adopted:
            url += f"?token={ident.token}"
        headers = {
            "camera-mac": ident.mac,
            "camera-model": f"0x{dev.profile.sysid:04x}",
            "camera-ip": dev.ip,
            "camera-firmware": dev.semver(),  # the real device sends "5.6.25", not the full string
            "adopted": "true" if ident.adopted else "false",
            "device-id": ident.guid,
        }
        connector = PinnedConnector(ssl_context=self.ssl, fingerprint=await self._pin(host, port))
        async with aiohttp.ClientSession(connector=connector) as session:
            ws = await session.ws_connect(url, protocols=("secure_transfer",), headers=headers, heartbeat=20)
            self.ws = ws
            dev.status_bus.notify()
            LOG.info("Control link up: %s (adopted=%s, protocol=%s)", url.split("?")[0], ident.adopted, ws.protocol)
            trace.record("ws_open", url=url.split("?")[0], headers=headers, protocol=ws.protocol)
            await self.send("ubnt_avclient_hello", dev.hello(), response_expected=True)
            sync = asyncio.create_task(self._time_sync())
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        raw = msg.data
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        data = msg.data
                        if data[:1] == b"\x78":
                            with contextlib.suppress(zlib.error):
                                data = zlib.decompress(data)
                        raw = data.decode("utf-8", "replace")
                    else:
                        continue
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        trace.record("ws_in_invalid", raw=raw[:1000])
                        continue
                    if await self.handle(parsed):
                        break
            finally:
                sync.cancel()
                self.ws = None
                dev.status_bus.notify()
                trace.record("ws_close", code=ws.close_code)
                LOG.info("Control link closed (code=%s)", ws.close_code)

    async def send(self, fn: str, payload: dict[str, Any], *, response_expected: bool = False,
                   in_response_to: int = 0) -> int:
        if self.ws is None or self.ws.closed:
            return 0
        mid, self.msg_id = self.msg_id, self.msg_id + 1
        now = datetime.fromtimestamp(self.now_ms() / 1000, tz=UTC)
        frame = {
            "from": "ubnt_avclient",
            "to": "UniFiVideo",
            "responseExpected": response_expected,
            "functionName": fn,
            "payload": payload,
            "messageId": mid,
            "inResponseTo": in_response_to,
            "timeStamp": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
        trace.record("ws_out", **frame)
        await self.ws.send_str(json.dumps(frame, separators=(",", ":")))
        return mid

    async def get_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Protect asks for a picture and gives the URI to POST it to.

        `what` is "snapshot" for the main camera and "snapshot2" for the package camera; after a smart
        detection's `leave`, "smartDetectZoneSnapshot[FullFoV]" names one of the event's pictures.
        """
        uri, what = str(payload.get("uri") or ""), str(payload.get("what") or "")
        host = urlsplit(uri).hostname or ""
        allowed = {split_host(h)[0] for h in self.device.identity.hosts}
        detection = what in ("smartDetectZoneSnapshot", "smartDetectZoneSnapshotFullFoV")
        if (what not in ("snapshot", "snapshot2") and not detection) or host not in allowed:
            LOG.info("GetRequest %s for %s not served", what, host or "?")
            return {"status": "error", "statusCode": 404}
        if detection:
            smart = self.device.smart
            jpeg = smart.snapshot(str(payload.get("filename") or "")) if smart is not None else None
        else:
            jpeg = await self.device.streams.snapshot(package=what == "snapshot2")
        if not jpeg:
            return {"status": "error", "statusCode": 404}
        form = aiohttp.FormData()
        form.add_field("payload", jpeg, filename=str(payload.get("filename") or "snapshot.jpg"),
                       content_type="image/jpeg")
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=self.ssl)) as session, \
                session.post(uri, data=form, allow_redirects=False) as resp:
            ok = 200 <= resp.status < 300
        LOG.info("Snapshot (%d bytes) upload -> HTTP %d", len(jpeg), resp.status)
        return {"status": "ok", "statusCode": 200} if ok else {"status": "error", "statusCode": resp.status}

    async def ring(self) -> bool:
        """Press the doorbell: the exact message a real G6 Entry sends."""
        if self.ws is None or self.ws.closed:
            return False
        await self.send("MCUEventMessage", {"eventType": "EventRingButtonPressed"})
        self.last_ring = time.time()
        self.device.status_bus.notify()
        LOG.info("Doorbell pressed -> Protect")
        return True

    async def _time_sync(self) -> None:
        while True:
            await asyncio.sleep(30)
            t0 = int(time.time() * 1000)
            mid = await self.send("ubnt_avclient_timeSync", {}, response_expected=True)
            if mid:
                self.pending_sync[mid] = t0

    async def handle(self, msg: dict[str, Any]) -> bool:
        """Process one message from Protect. Returns True when the link must close (factory reset)."""
        trace.record("ws_in", **msg)
        fn = str(msg.get("functionName") or "")
        payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
        in_resp = int(msg.get("inResponseTo") or 0)
        if in_resp:
            if fn == "ubnt_avclient_timeSync" and in_resp in self.pending_sync:
                t0, t3 = self.pending_sync.pop(in_resp), int(time.time() * 1000)
                t1, t2 = int(payload.get("t1") or 0), int(payload.get("t2") or 0)
                if t1 and t2:
                    self.clock_offset_ms = ((t1 - t0) + (t2 - t3)) // 2
            elif fn == "ubnt_avclient_hello":
                LOG.info("Hello acknowledged by %s %s", payload.get("controllerName", "?"),
                         payload.get("controllerVersion", "?"))
            return False

        if fn == "GetRequest":
            reply, close = await self.get_request(payload), False
        else:
            reply, close = self.dispatch(fn, payload)
            if fn == "ChangeVideoSettings":
                before = self.device.streams.active()
                await self.device.streams.apply(self.device.settings["ChangeVideoSettings"]["video"])
                if self.device.streams.active() != before:
                    self.device.status_bus.notify()
        if msg.get("responseExpected"):
            await self.send(fn, reply, in_response_to=int(msg.get("messageId") or 0))
        return close

    def dispatch(self, fn: str, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        dev, ident = self.device, self.device.identity
        if fn == "ubnt_avclient_paramAgreement":
            if not ident.adopted:
                ident.adopted, ident.token = True, None
                ident.save()
                dev.status_bus.notify()
                LOG.info("*** ADOPTED by Protect (paramAgreement) ***")
            return {"authToken": secrets.token_hex(16), "features": dev.features()}, False
        if fn == "UpdateUsernamePassword":
            user, password = payload.get("username"), payload.get("password")
            if isinstance(user, str) and isinstance(password, str) and user and password:
                ident.set_password(user, password)
                ident.save()
                LOG.info("Protect rotated the management password for %s", user)
            return {}, False
        if fn == "factoryReset":
            LOG.info("Factory reset requested by Protect; forgetting the controller")
            dev.factory_reset()
            return {}, True
        if fn == "UpdateFirmwareRequest":
            firmware = dev.install_firmware(str(payload.get("uri") or ""))
            if firmware is None:
                LOG.warning("Firmware update refused: no version in the update URL")
                return {"status": "error", "description": "unrecognised firmware URL"}, False
            LOG.info("Firmware update requested by Protect: now reporting %s (reboot in progress)", firmware)
            return {}, True  # the link drops as the camera reboots, then comes back on the new version
        if fn == "DoorAccessGetHubMac":
            return {"hub_mac": "000000000000"}, False  # what a G6 Entry without an Access hub answers
        if fn == "DoorAccessKeyExchange":
            # Access pairs the camera to a door by storing this key; an empty reply fails the pairing.
            return {"reader_nacl_pk": dev.reader_nacl_pk()}, False
        if fn == "AccessResponse" and payload.get("request_type") == "GetAccessKeys":
            token = (payload.get("data") or {}).get("access_token")
            if isinstance(token, str) and token and token != "<redacted>":
                self.access_token = token
                path = dev.state_dir / "access_token_cam"
                path.write_text(token)
                path.chmod(0o600)
                LOG.info("Stored Access API token from GetAccessKeys (%d chars)", len(token))
            return {}, False
        if fn in dev.settings:  # Change*Settings: merge, then return the whole section (an empty payload is a query)
            return dev.merge_settings(fn, payload), False
        if fn in recorded.REPLIES:
            return copy.deepcopy(recorded.REPLIES[fn]), False
        if fn in ECHO_RPCS:
            return payload, False
        if fn == "GetSystemStats":
            return {"cpu": {"averageLoad": 0.1}, "memory": {"used": 256 << 20, "total": 1 << 30},
                    "uptime": dev.uptime()}, False
        LOG.info("Unhandled RPC %s (answered with {}); payload keys: %s", fn, sorted(payload))
        return {}, False
