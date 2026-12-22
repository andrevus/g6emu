"""Emulated UniFi Access UA Hub Door Mini: discovery and the management API UniFi Access adopts it through.

The real hub (ESP32 firmware) answers UDP 10001 like other UniFi devices, serves an HTTPS API on the port it
advertises in discovery field 0x24 (8080) behind a bearer token, and once adopted talks to Access over MQTT.
This module starts with discovery and a recording management API; the rest is learned from what Access sends.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import ssl
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

import aiomqtt
from aiohttp import ClientError, ClientSession, ClientTimeout, DigestAuthMiddleware, web

from . import pb, recorded, tlv, trace
from .identity import Identity
from .status import Broadcaster, loopback_nonce_ok
from .tlv import T

LOG = logging.getLogger(__name__)

HUB_OUI = "8CEDE1"
MGMT_PORT = 8080
# Discovery fields of a real hub that are per unit; everything else in the capture is copied verbatim.
IP_ONLY = 0x04  # IPv4, 4 bytes
MGMT_PORT_FIELD = 0x24  # u32, the management API port
DEVICE_ID = 0x21  # ASCII lowercase MAC, the id Access uses for the device
GUID_RAW = 0x2B  # the unit's GUID as 16 raw bytes


@dataclass
class HubProfile:
    platform: str
    fields_template: list[tuple[int, bytes]]

    @property
    def firmware(self) -> str:
        return next((v.decode() for k, v in self.fields_template if k == T.FW_VERSION), "")

    def fields(self, *, mac: bytes, ip: bytes, uptime: int, hostname: str, adopted: bool, guid: str):
        out = []
        for kind, value in self.fields_template:
            if kind == T.IPINFO:
                value = mac + ip
            elif kind == IP_ONLY:
                value = ip
            elif kind == T.UPTIME:
                value = max(0, min(uptime, 0xFFFFFFFF)).to_bytes(4, "big")
            elif kind == T.HOSTNAME:
                value = hostname.encode()[:63]
            elif kind == T.DEFAULT:
                value = int(not adopted).to_bytes(len(value), "big")
            elif kind == DEVICE_ID:
                value = mac.hex().encode()
            elif kind == GUID_RAW:
                value = uuid.UUID(guid).bytes
            elif kind == MGMT_PORT_FIELD:
                value = MGMT_PORT.to_bytes(4, "big")
            out.append((kind, value))
        return out


def profile_from_capture(path: Path) -> HubProfile:
    return _profile(json.loads(path.read_text()), str(path))


def builtin_profile() -> HubProfile:
    """A real UA Hub Door Mini's discovery reply, with its per-unit fields replaced by placeholders."""
    return _profile(recorded.load("ua_hub_door_mini.json"), "built-in hub profile")


def _profile(capture: dict, source: str) -> HubProfile:
    pkt = tlv.decode(bytes.fromhex(capture["packet"]))
    platform = pkt.get(T.PLATFORM)
    if platform is None:
        raise ValueError(f"{source}: capture has no platform field")
    return HubProfile(platform=platform.decode(), fields_template=list(pkt.fields))


def hub_identity(state_dir: Path) -> Identity:
    """Load or create the hub's identity, with a MAC in the hub's own OUI."""
    path = state_dir / "identity.json"
    if path.is_file():
        ident = Identity(**json.loads(path.read_text()))
        ident.path = path
        return ident
    state_dir.mkdir(parents=True, exist_ok=True)
    ident = Identity(mac=HUB_OUI + secrets.token_bytes(3).hex().upper(), guid=str(uuid.uuid4()))
    ident.path = path
    ident.save()
    return ident


def hostname_for(mac: str) -> str:
    return f"UA Hub Door Mini {mac[-4:].lower()}"


def _write_private(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(0o600)
    return path


def _mask(secret: str) -> str:
    """Show only the ends of a secret so traces/logs never carry the whole device bearer token."""
    return f"{secret[:4]}…{secret[-4:]}" if len(secret) > 8 else "****"


class HassEventDoor:
    """Fires a Home Assistant event on unlock; an HA automation decides what actually opens the door.

    Inside a Home Assistant app the Supervisor proxies the Core API at http://supervisor/core/api with the
    app's SUPERVISOR_TOKEN (the app needs `homeassistant_api: true`), so no long-lived token is configured.
    """

    label = "Home Assistant event"

    def __init__(self, event: str, token: str, api: str = "http://supervisor/core/api") -> None:
        self.url = f"{api}/events/{event}"
        self.event = event
        self.headers = {"Authorization": f"Bearer {token}"}

    async def open(self) -> bool:
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=10)) as session,
                session.post(self.url, headers=self.headers, json={"source": "unifi_access"}) as resp,
            ):
                ok = resp.status == 200
        except (OSError, TimeoutError, ClientError) as exc:
            LOG.error("Home Assistant event %s failed: %s", self.event, exc)
            trace.record("hass_event", ok=False, error=str(exc))
            return False
        LOG.info("Home Assistant event %s -> %d", self.event, resp.status)
        trace.record("hass_event", ok=ok, status=resp.status, event=self.event)
        return ok


class DahuaDoor:
    """Opens the door through the Dahua intercom's relay (HTTP API accessControl.cgi, digest auth)."""

    label = "Dahua"

    def __init__(self, host: str, username: str, password: str, channel: int = 1) -> None:
        self.url = f"http://{host}/cgi-bin/accessControl.cgi"
        self.auth = (username, password)
        self.channel = channel

    async def open(self) -> bool:
        params = {"action": "openDoor", "channel": str(self.channel), "UserID": "101", "Type": "Remote"}
        middleware = DigestAuthMiddleware(*self.auth)
        try:
            async with (
                ClientSession(middlewares=(middleware,), timeout=ClientTimeout(total=10)) as session,
                session.get(self.url, params=params) as resp,
            ):
                text = (await resp.text()).strip()
        except (OSError, TimeoutError, ClientError) as exc:
            LOG.error("Dahua openDoor failed: %s", exc)
            trace.record("dahua_open", ok=False, error=str(exc))
            return False
        ok = resp.status == 200 and text.upper().startswith("OK")
        LOG.info("Dahua openDoor -> %d %s", resp.status, text[:80])
        trace.record("dahua_open", ok=ok, status=resp.status, body=text[:200])
        return ok


class MqttLink:
    """The hub's link to Access: MQTT over TLS with the client certificate Access issued at adoption.

    Topics (/uctrl/<console>/device/<id>/...) and messages follow what Access exchanges with a real hub.
    Every device->console payload is a base.proto Message envelope { meta = 1; payloads = 2 }:
    the stat message (.../stat) and the RPC messages (everything else) are both just this
    envelope, so the inner proto always rides in field 2 (payloads). A bare inner proto starts at field 1,
    which Access misreads as a MetaData sub-message and rejects ("cannot parse invalid wire-format data").
    So .../stat carries a wrapped DeviceStat, .../action/change an IoActionChanges, .../wiring_bitmap a
    WiringStatusByBitmap, .../access_event an AccessEvent (meta empty; the topic routes these), and RPCs carry
    "path"/"requestId" meta on .../rpc/<id>/request, answered on the same topic ending in /response.
    """

    STAT_INTERVAL = 10.0
    RELAY_PULSE = 5.0  # seconds the real hub kept output_d1_lock_relay on in the Access logs

    # The state a real UA Hub Door Mini publishes right after MQTT connect, verbatim from the adoption log.
    # Access needs the action/change (it ingests the power budget) and the wiring bitmap to move the device
    # online -> connected; its OnMqttUAHWiringBitmapEvent records data=2304 as wiring_state_bitmap.
    INITIAL_ACTIONS: ClassVar = {"input_d1_button": "off", "output_d1_lock_relay": "off", "input_d1_dps": "off"}
    INITIAL_POWER = (
        ("power_d1_ma", 0), ("power_d1_mv", 0), ("power_d1_mw", 0), ("power_d1_ocp", None),
        ("power_poe_p1_mw", 0), ("power_poe_p2_mw", 0), ("power_budget_mw", 22000),
        ("power_total_used_poe_mw", 0), ("power_total_used_12v_mw", 0), ("power_free_budget_mw", 22000),
    )
    WIRING_BITMAP = 2304

    def __init__(self, state_dir: Path, identity: Identity, *, ip: str, hostname: str, fw: str,
                 door: DahuaDoor | HassEventDoor | None) -> None:
        self.state_dir = state_dir
        self.identity = identity
        self.device_id = identity.mac.lower()
        self.ip = ip
        self.hostname = hostname
        self.fw = fw
        self.door = door
        self.started = time.time()
        self.revision = self._load_revision()
        self.access_token = self._load_access_token()
        self.controller = ""
        self.connected = False
        self.enabled = True  # dashboard power switch: when off we keep the MQTT link down but stay running
        self.relay = False  # lock-relay output (the eventual HA lock/switch entity state); pulses on unlock
        self.last_rpc: dict | None = None
        self.events: deque[dict] = deque(maxlen=20)
        self.status_bus = Broadcaster()  # notified on connect/disconnect, each RPC and config/revision change
        self.client: aiomqtt.Client | None = None
        self.task: asyncio.Task | None = None
        self._adopt: dict = {}

    def _record_event(self, kind: str, detail: str = "") -> None:
        """Append to the dashboard's recent-events ring buffer (unlock, relay) and push it live."""
        self.events.append({"at": time.time(), "kind": kind, "detail": detail})
        self.status_bus.notify()

    def status_snapshot(self) -> dict[str, Any]:
        """Live hub state for the dashboard; the access token is masked and no keys are exposed."""
        now = time.time()
        last_rpc = None
        if self.last_rpc:
            last_rpc = {"path": self.last_rpc["path"], "age": round(now - self.last_rpc["at"], 1)}
        return {
            "model": "UA-Hub-Door-Mini",
            "mac": ":".join(self.device_id[i:i + 2] for i in range(0, 12, 2)),
            "ip": self.ip,
            "hostname": self.hostname,
            "adopted": self.identity.adopted,
            "enabled": self.enabled,
            "controller_id": self.controller or "",
            "mqtt_connected": self.connected,
            "relay": self.relay,
            "revision": self.revision,
            "security_check": True,
            "uptime": int(now - self.started),
            "access_token": _mask(self.access_token) if self.access_token else None,
            "last_rpc": last_rpc,
            "events": list(self.events),
        }

    def _stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            self.task = None
        self.client, self.connected = None, False

    def factory_reset(self) -> None:
        """De-adopt: stop the MQTT link, drop the console-issued files, advertise as a fresh device again."""
        self._stop()
        self.controller = ""
        self._adopt = {}  # otherwise re-enabling the link reconnects with the forgotten adoption
        self.relay = False
        self.revision, self.access_token, self.last_rpc = 0, None, None
        self.events.clear()
        for name in ("adopt.json", "broker.crt", "broker.key", "revision", "access_token", "uah.db"):
            (self.state_dir / name).unlink(missing_ok=True)
        self.identity.adopted = False
        self.identity.save()
        LOG.info("Hub factory reset: forgot the Access controller, advertising as unadopted")
        self.status_bus.notify()

    def start(self, adopt: dict) -> None:
        self.controller = adopt["controller_id"]
        self._adopt = adopt
        if self.enabled and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self._run_forever(adopt))

    def relink(self, adopt: dict) -> None:
        """Reconnect with a new broker address and certificates, keeping the adoption."""
        self._stop()
        self.start(adopt)

    def set_enabled(self, on: bool) -> None:
        """Take the MQTT link up or down from the dashboard; the process keeps running either way."""
        if on == self.enabled:
            return
        self.enabled = on
        if on:
            if self._adopt:
                self.start(self._adopt)
        else:
            self._stop()
        self.status_bus.notify()

    def _load_revision(self) -> int:
        path = self.state_dir / "revision"
        return int(path.read_text()) if path.is_file() else 0

    def _save_revision(self, revision: int) -> None:
        self.revision = revision
        (self.state_dir / "revision").write_text(str(revision))
        self.status_bus.notify()

    def _load_access_token(self) -> str | None:
        path = self.state_dir / "access_token"
        return path.read_text().strip() if path.is_file() else None

    def _save_access_token(self, token: str) -> None:
        """Persist the console-issued device bearer token (masked in logs) for the DB fetch and NaCl POST."""
        self.access_token = token
        _write_private(self.state_dir / "access_token", token)
        LOG.info("Stored device access token %s", _mask(token))

    def _tls(self, adopt: dict) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cadata=adopt["broker_cert_ca"])
        ctx.check_hostname = False  # the broker cert names the console, not the address we dial
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")  # Access's broker and CA use 1024-bit RSA keys
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT  # its certs lack an Authority Key Identifier
        cert = _write_private(self.state_dir / "broker.crt", adopt["broker_cert"])
        key = _write_private(self.state_dir / "broker.key", adopt["broker_priv_key"])
        ctx.load_cert_chain(cert, key)
        return ctx

    def topic(self, controller: str, suffix: str) -> str:
        return f"/uctrl/{controller}/device/{self.device_id}/{suffix}"

    def _controller_base(self) -> str:
        return f"https://{urlsplit(self._adopt['broker_address']).hostname}:12443"

    def _client_ssl(self) -> ssl.SSLContext:
        """TLS with our broker client cert; the console authenticates the device by that certificate."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # the controller pins our client cert; it is the credential here
        ctx.load_cert_chain(self.state_dir / "broker.crt", self.state_dir / "broker.key")
        return ctx

    async def _callbacks(self) -> None:
        """Poll the controller over HTTPS with the client cert, like the real hub right after connecting.

        A real hub calls these (https://<console>:<port>/api/v2/...) once the MQTT link is up; the console
        serves them on 12443 behind the broker client certificate. Run off the stat loop: never block it.
        The NaCl key-pair POST is deferred to _nacl_key_pair, which needs the device bearer token the
        /config/update push delivers, and is not a prerequisite for managed_connected.
        """
        base, ctx = self._controller_base(), self._client_ssl()
        headers = {"x-ident": self.device_id, "Content-Type": "application/json"}
        calls = [("GET", "/api/v2/access/simple_settings"), ("GET", f"/api/v2/device/{self.device_id}/info")]
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            for method, path in calls:
                try:
                    async with session.request(method, base + path, headers=headers, ssl=ctx) as resp:
                        status, text = resp.status, (await resp.text())[:200]
                except (OSError, TimeoutError, ClientError) as exc:
                    LOG.warning("Controller callback %s %s failed: %s", method, path, exc)
                    trace.record("hub_callback", method=method, path=path, error=str(exc))
                    continue
                LOG.info("Controller callback %s %s -> %d", method, path, status)
                trace.record("hub_callback", method=method, path=path, status=status, body=text)

    async def _nacl_key_pair(self) -> None:
        """POST the NaCl key pair with the device bearer token, after provisioning. Failure must not stall."""
        token = self.access_token
        if not token:
            return
        extras = self._adopt.get("extras") or {}
        path = f"/api/v2/device/{self.device_id}/nacl-key-pair"
        body = {"old_nacl_pub_key": extras.get("nacl_pub_key", ""), "old_nacl_priv_key": extras.get("nacl_priv_key", "")}
        headers = {"Authorization": f"Bearer {token}", "x-ident": self.device_id, "Content-Type": "application/json"}
        try:
            async with (
                ClientSession(timeout=ClientTimeout(total=10)) as session,
                session.post(self._controller_base() + path, json=body, headers=headers, ssl=self._client_ssl()) as resp,
            ):
                status, text = resp.status, (await resp.text())[:200]
        except (OSError, TimeoutError, ClientError) as exc:
            LOG.warning("NaCl key-pair POST failed: %s", exc)
            trace.record("hub_callback", method="POST", path=path, error=str(exc))
            return
        LOG.info("NaCl key-pair POST (bearer %s) -> %d", _mask(token), status)
        trace.record("hub_callback", method="POST", path=path, status=status, body=text)

    def report_attrs(self, controller: str) -> dict[str, str]:
        """The device's self-report, keyed as the firmware builds it (strings controller_id, mac, ...).

        One source of truth for both the MQTT online report (DeviceStat on .../stat) and the HTTPS
        GET /api/v2/info the console polls; Access unmarshals the latter into device_co.DeviceInformMessage.
        """
        return {
            "controller_id": controller, "alias": "none", "proto_version": "1", "adopted": "true",
            "revision": str(self.revision), "ipv4": self.ip, "ipv6": "none", "port": str(MGMT_PORT),
            "mac": self.device_id, "fw": self.fw, "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "uah_id": self.device_id, "hw_type": "GA", "uptime": str(int(time.time() - self.started)),
            "security_check": "true", "start_time": str(int(self.started)), "provision_time": "0",
            "provision_percent": "100", "db_size": "0", "device_capability": "0",
            "device_state": "connected",
        }

    def stat(self, controller: str) -> bytes:
        attrs = [f"{k}={v}" for k, v in self.report_attrs(controller).items()]
        device_stat = pb.device_stat(self.device_id, "UA-Hub-Door-Mini", self.hostname, attrs)
        return pb.rpc_message({}, device_stat)  # MQTTStatMessage: DeviceStat in payloads (field 2)

    async def _run_forever(self, adopt: dict) -> None:
        url = urlsplit(adopt["broker_address"])
        controller = adopt["controller_id"]
        delay = 2.0
        while True:
            try:
                async with aiomqtt.Client(url.hostname, url.port or 8883, identifier=self.device_id,
                                          tls_context=self._tls(adopt)) as client:
                    self.client, self.connected, delay = client, True, 2.0
                    self.status_bus.notify()
                    LOG.info("MQTT connected to %s as %s", adopt["broker_address"], self.device_id)
                    trace.record("hub_mqtt_connected", broker=adopt["broker_address"])
                    # Subscribe before the first online stat, then keep the stat timer and message loop
                    # running independently of HTTP work so the console's MQTT freshness never lapses.
                    for suffix in ("rpc/+/request",):
                        await client.subscribe(self.topic(controller, suffix))
                    await client.subscribe(f"/uctrl/{controller}/devices/data_change")
                    await self._publish_initial_state(client, controller)
                    reporter = asyncio.create_task(self._report(client, controller))
                    callbacks = asyncio.create_task(self._callbacks())
                    try:
                        async for message in client.messages:
                            await self._on_message(client, str(message.topic), bytes(message.payload or b""))
                    finally:
                        reporter.cancel()
                        callbacks.cancel()
            except aiomqtt.MqttError as exc:
                LOG.warning("MQTT link down: %s (retry in %.0f s)", exc, delay)
                trace.record("hub_mqtt_error", error=str(exc))
            self.client, self.connected = None, False
            self.status_bus.notify()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    async def _publish_initial_state(self, client: aiomqtt.Client, controller: str) -> None:
        """Report the hub's I/O, power budget and wiring once connected, like the real hub does."""
        power = [pb.power_event_info(a, status=False) if v is None else pb.power_event_info(a, value=v)
                 for a, v in self.INITIAL_POWER]
        actions = pb.io_action_changes(self.INITIAL_ACTIONS, power)
        await client.publish(self.topic(controller, "action/change"), pb.rpc_message({}, actions))
        bitmap = pb.wiring_status_bitmap(self.WIRING_BITMAP)
        await client.publish(self.topic(controller, "wiring_bitmap"), pb.rpc_message({}, bitmap))
        LOG.info("Published initial action/change and wiring_bitmap=%d", self.WIRING_BITMAP)

    async def _report(self, client: aiomqtt.Client, controller: str) -> None:
        while True:
            await client.publish(self.topic(controller, "stat"), self.stat(controller))
            await asyncio.sleep(self.STAT_INTERVAL)

    async def _on_message(self, client: aiomqtt.Client, topic: str, payload: bytes) -> None:
        if not topic.endswith("/request"):
            LOG.info("Access -> hub MQTT %s (%d bytes)", topic, len(payload))
            trace.record("hub_mqtt_in", topic=topic, len=len(payload), head=payload[:512].hex())
            return
        try:
            meta, body = pb.parse_rpc_message(payload)
        except (ValueError, IndexError) as exc:
            LOG.warning("Unparseable RPC on %s: %s", topic, exc)
            trace.record("hub_rpc_bad", topic=topic, head=payload[:512].hex())
            return
        path = meta.get("path", "")
        LOG.info("Access -> hub RPC %s (requestId %s, %d bytes)", path, meta.get("requestId"), len(body))
        self.last_rpc = {"path": path, "at": time.time()}
        self.status_bus.notify()
        response_topic = topic[: -len("request")] + "response"
        try:  # a single bad RPC must never tear down the MQTT link and its stat timer
            # Payloads can carry tokens and keys: the trace keeps only the field numbers and sizes.
            # Keys are stringified: the trace scrubber inspects dict keys and chokes on bare ints.
            try:
                shape = {str(n): [len(v) if isinstance(v, bytes) else v for v in vals]
                         for n, vals in pb.decode(body).items()}
            except (ValueError, IndexError):
                shape = {"len": len(body)}
            trace.record("hub_rpc", topic=topic, meta=meta, payload_shape=shape)
            if path == "/config/update":
                await self._handle_config_update(client, response_topic, meta, body)
                return
            await client.publish(response_topic, self._ack(meta))
            if path == "/relay/unlock":
                asyncio.create_task(self._unlock(client, topic.split("/")[2], body))
        except Exception:  # log and keep serving
            LOG.exception("Handling RPC %s failed", path)
            trace.record("hub_rpc_error", topic=topic, path=path)

    @staticmethod
    def _ack(meta: dict[str, str]) -> bytes:
        """Every hub RPC reply the console accepts carries code=0/error=none and a raw "success" payload.

        Without code=0 the console reads the default -104, never sees IsSuccess, and the caller (e.g.
        UnlockByLocation) blocks until its RPC timeout.
        """
        return pb.rpc_message({"path": meta.get("path", ""), "requestId": meta.get("requestId", ""),
                               "code": "0", "error": "none"}, b"success")

    async def _handle_config_update(self, client: aiomqtt.Client, response_topic: str,
                                    meta: dict[str, str], body: bytes) -> None:
        """ACK the /config/update push at once (this flips the UI to managed_connected), then apply the DB.

        The firmware returns acceptance before downloading: ACK with code=0/error=none and a raw "success"
        payload, retain the delivered bearer token, and fetch/apply the DB off the loop so stats keep flowing.
        """
        update = pb.update_v2(body)
        if update.access_token:
            self._save_access_token(update.access_token)
        await client.publish(response_topic, self._ack(meta))
        LOG.info("ACKed /config/update requestId %s code=0; applying revision %s",
                 meta.get("requestId"), update.revision)
        asyncio.create_task(self._apply_config(update))

    async def _apply_config(self, update: pb.UAHUpdateV2) -> None:
        """Fetch the DB with the device bearer, record the applied revision, then NaCl and a fresh stat."""
        if not update.db_url or not update.access_token:
            LOG.warning("Skip DB update: db_url or access_token missing")
            return
        try:
            data = await self._fetch_db(update.db_url, update.access_token)
        except (OSError, TimeoutError, ClientError) as exc:
            LOG.warning("Config DB fetch failed (keeping revision %d): %s", self.revision, exc)
            trace.record("hub_db_fetch", ok=False, error=str(exc))
            return
        (self.state_dir / "uah.db").write_bytes(data)
        trace.record("hub_db_fetch", ok=True, bytes=len(data), revision=update.revision)
        if update.revision is not None:
            self._save_revision(update.revision)
        LOG.info("Applied config revision %s (%d bytes DB)", update.revision, len(data))
        await self._nacl_key_pair()
        if self.client is not None:  # carry the new revision in the next stat immediately
            await self.client.publish(self.topic(self.controller, "stat"), self.stat(self.controller))

    async def _fetch_db(self, db_url: str, token: str) -> bytes:
        """GET the provisioning DB from the console with the device bearer; the route needs no client cert."""
        ctx = ssl.create_default_context(cadata=self._adopt.get("broker_cert_ca"))
        ctx.check_hostname = False  # the console server cert names the console, not the dialled address
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")  # the console CA uses 1024-bit RSA keys
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            ClientSession(timeout=ClientTimeout(total=30)) as session,
            session.get(db_url, headers=headers, ssl=ctx) as resp,
        ):
            resp.raise_for_status()
            data = await resp.read()
        LOG.info("Fetched provisioning DB from %s (bearer %s): %d bytes", urlsplit(db_url).path, _mask(token), len(data))
        return data

    async def _unlock(self, client: aiomqtt.Client, controller: str, body: bytes) -> None:
        self._record_event("unlock", self.door.label if self.door is not None else "no door configured")
        opened = True
        if self.door is not None:
            opened = await self.door.open()
        else:
            LOG.warning("Unlock requested but no door backend is configured")
        await self._publish_io(client, controller, output_d1_lock_relay="on")
        self.relay = True
        self._record_event("relay", "on")
        if opened:  # Access writes its activity-log entry from this, not from the relay change
            await self._publish_access_event(client, controller, "REMOTE_THROUGH_UAH", pb.relay_unlock(body))
        await asyncio.sleep(self.RELAY_PULSE)
        await self._publish_io(client, controller)
        self.relay = False
        self._record_event("relay", "off")

    async def exit_button(self) -> bool:
        """Report a press of the door's exit button (request to exit, REX); the door is opened elsewhere.

        "REX" is the hub firmware's authentication type for its button input. No real press has been captured,
        so the empty user is an assumption: nobody identifies themselves at the button.
        """
        client, controller = self.client, self.controller
        if client is None or not self.connected:
            return False
        self._record_event("exit", "exit button")
        await self._publish_io(client, controller, input_d1_button="on")
        await self._publish_access_event(client, controller, "REX", pb.RelayUnlock("", "", "", ""))
        await self._publish_io(client, controller)
        LOG.info("Exit button pressed -> Access")
        return True

    async def _publish_io(self, client: aiomqtt.Client, controller: str, **changes: str) -> None:
        """Report the hub's inputs and outputs: everything off, except `changes`."""
        actions = pb.io_action_changes({**self.INITIAL_ACTIONS, **changes})
        await client.publish(self.topic(controller, "action/change"), pb.rpc_message({}, actions))

    async def _publish_access_event(self, client: aiomqtt.Client, controller: str, authentication_type: str,
                                    unlock: pb.RelayUnlock) -> None:
        event = pb.access_event(self.device_id, authentication_type, unlock, int(time.time()))
        await client.publish(self.topic(controller, "access_event"), pb.rpc_message({}, event))


class HubApi:
    """Management API on 8080 (HTTPS): records every request and handles adoption."""

    def __init__(self, state_dir: Path, identity: Identity, mqtt: MqttLink) -> None:
        self.state_dir = state_dir
        self.identity = identity
        self.mqtt = mqtt

    def load_adoption(self) -> dict | None:
        path = self.state_dir / "adopt.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        return app

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = {"raw_len": len(body), "head": body[:200].hex()}
        trace.record("hub_request", method=request.method, path=request.path_qs, remote=request.remote,
                     headers=dict(request.headers), body=parsed)
        LOG.info("Access -> hub: %s %s (%d bytes) from %s", request.method, request.path_qs, len(body),
                 request.remote)
        if request.path == "/api/v2/adopt" and isinstance(parsed, dict) and "broker_address" in parsed:
            # Holds the MQTT client key, SSH password and NaCl keys: keep it only in the private state dir.
            _write_private(self.state_dir / "adopt.json", json.dumps(parsed, indent=2))
            self.identity.adopted = True
            self.identity.save()
            LOG.info("Adopted by Access controller %s; door %s", parsed.get("controller_id"),
                     (parsed.get("extras") or {}).get("door_name"))
            self.mqtt.start(parsed)
        elif (request.path == "/api/v2/broker" and isinstance(parsed, dict) and "broker_address" in parsed
              and (adopt := self.load_adoption())):
            # Access moved to another console: same adoption, new broker address and certificates.
            adopt.update(parsed)
            _write_private(self.state_dir / "adopt.json", json.dumps(adopt, indent=2))
            LOG.info("Access broker moved to %s", parsed["broker_address"])
            self.mqtt.relink(adopt)
        return self._respond(request.path)

    def _respond(self, path: str) -> web.Response:
        """Answer the console's management polls the way the firmware does: a {code,msg,data} envelope.

        Access polls GET /api/v2/info (unmarshalled into device_co.DeviceInformMessage), /wiring_state and
        /ports between reports; a bare {} has no "code" and reads as a failure, so the device never settles.
        """
        controller = self.mqtt.controller or (self.load_adoption() or {}).get("controller_id", "")
        if path == "/api/v2/info" and controller:
            data: dict = dict(self.mqtt.report_attrs(controller))
            data.update(id=self.identity.mac.lower(), model="UA-Hub-Door-Mini", name=self.mqtt.hostname,
                        connected=True, mgmt_port=MGMT_PORT)
            return self._ok(data)
        if path == "/api/v2/wiring_state":
            return self._ok({"wiring_state_bitmap": 0})
        if path == "/api/v2/ports":
            return self._ok([])  # a list: Access fails to parse an object here
        return self._ok({})

    @staticmethod
    def _ok(data: dict | list) -> web.Response:
        return web.json_response({"code": 0, "msg": "success", "data": data})


def add_ui_routes(app: web.Application, mqtt: MqttLink) -> None:
    """Wire the hub controls (power, factory reset, exit button) onto the status app, loopback/nonce-gated.

    The :8099 page can't POST here cross-origin, so its control server proxies the click over loopback
    after reading the nonce from `/ui/nonce` (served only to loopback, never with CORS). That keeps a
    local browser from forging a control while letting the same-origin dashboard drive it.
    """
    nonce = secrets.token_urlsafe(16)

    async def serve_nonce(request: web.Request) -> web.Response:
        if request.remote not in ("127.0.0.1", "::1"):
            return web.Response(status=403)
        return web.Response(text=nonce)

    async def power(request: web.Request) -> web.Response:
        if not loopback_nonce_ok(request, nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        on = request.query.get("on") == "1"
        mqtt.set_enabled(on)
        LOG.info("Hub link %s from the dashboard (%s)", "enabled" if on else "disabled", request.remote)
        return web.json_response({"status": "ok", "enabled": on})

    async def reset(request: web.Request) -> web.Response:
        if not loopback_nonce_ok(request, nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        LOG.info("Hub factory reset requested from the dashboard (%s)", request.remote)
        mqtt.factory_reset()
        return web.json_response({"status": "ok"})

    async def exit_button(request: web.Request) -> web.Response:
        if not loopback_nonce_ok(request, nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        if not await mqtt.exit_button():
            return web.json_response({"error": "not connected to Access"}, status=503)
        return web.json_response({"status": "ok"})

    app.router.add_get("/ui/nonce", serve_nonce)
    app.router.add_post("/ui/exit", exit_button)
    app.router.add_post("/ui/power", power)
    app.router.add_post("/ui/reset", reset)
