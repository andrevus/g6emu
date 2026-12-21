"""Local control API for automations (Home Assistant `rest_command`, scripts).

    POST /ring    Authorization: Bearer <token>   -> press the doorbell
    POST /exit    Authorization: Bearer <token>   -> report a press of the door's exit button to Access
    GET  /health                                  -> {"adopted": ..., "connected": ...}

The token lives in <state-dir>/control.token (created on first start).
"""

from __future__ import annotations

import logging
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import status

if TYPE_CHECKING:
    from .avclient import AvClient
    from .device import Device

LOG = logging.getLogger(__name__)
DEFAULT_PORT = 8099


def load_token(state_dir: Path) -> str:
    path = state_dir / "control.token"
    if not path.is_file():
        path.write_text(secrets.token_urlsafe(24) + "\n")
        path.chmod(0o600)
    return path.read_text().strip()


class ControlApi:
    def __init__(self, device: Device, client: AvClient, token: str) -> None:
        self.device = device
        self.client = client
        self.token = token
        # Per-process credential for the dashboard's Ring button: embedded only in the served page and
        # required on POST /ui/ring, which additionally only answers loopback (never the LAN).
        self.ui_nonce = secrets.token_urlsafe(16)

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/ring", self.ring)
        app.router.add_post("/exit", self.exit_button)
        app.router.add_post("/ui/ring", self.ui_ring)
        app.router.add_post("/ui/power", self.ui_power)
        app.router.add_post("/ui/hub-power", self.ui_hub_power)
        app.router.add_post("/ui/reset", self.ui_reset)
        app.router.add_post("/ui/hub-reset", self.ui_hub_reset)
        app.router.add_post("/ui/hub-exit", self.ui_hub_exit)
        app.router.add_get("/health", self.health)
        app.router.add_get("/hub/events", self.hub_events)
        status.register(app, self.snapshot, self.device.status_bus, serve_page=True, ring_nonce=self.ui_nonce)
        return app

    def snapshot(self) -> dict[str, Any]:
        """Live camera state for the dashboard; never leak RTSP credentials (show only the scheme)."""
        dev, ident = self.device, self.device.identity
        src = dev.streams.source
        if src is None:
            source = None
        elif src.main == "test":
            source = {"kind": "test", "target": "built-in pattern"}
        else:
            parts = urlsplit(src.main)  # strip any user:pass; show only scheme + host:port
            host = parts.hostname or "set"
            source = {"kind": parts.scheme or "stream", "target": f"{host}:{parts.port}" if parts.port else host}
        return {
            "model": dev.profile.platform,
            "firmware": dev.semver(),
            "mac": dev.mac_colon(),
            "ip": dev.ip,
            "hostname": dev.hostname,
            "adopted": ident.adopted,
            "enabled": self.device.enabled,
            "controller": dev.controller or "",
            "hosts": list(ident.hosts),
            "link_up": self.client.link_up(),
            "uptime": dev.uptime(),
            "source": source,
            "streams_active": dev.streams.active(),
            "streams": dev.streams.active_detail(),
            "last_ring": self.client.last_ring,
            "paired_to_door": dev.paired_to_door(),
            "detection": dev.smart.status() if dev.smart is not None else None,
        }

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        return header.startswith("Bearer ") and secrets.compare_digest(header[7:].strip(), self.token)

    async def _press(self, request: web.Request) -> web.Response:
        LOG.info("Ring requested by %s", request.remote)
        if not await self.client.ring():
            return web.json_response({"error": "not connected to Protect"}, status=503)
        return web.json_response({"status": "ok"})

    async def ring(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return await self._press(request)

    async def exit_button(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        LOG.info("Exit button reported by %s", request.remote)
        return await self._proxy_to_hub("/ui/exit")

    async def ui_ring(self, request: web.Request) -> web.Response:
        """Ring from the dashboard's button: loopback-only, and gated by the page's per-process nonce.

        The token /ring above stays for LAN automations; this one never answers the LAN, so it needs no
        token in the page source. The nonce (served only in the local page) also blocks cross-site POSTs.
        """
        if not status.loopback_nonce_ok(request, self.ui_nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        return await self._press(request)

    async def ui_power(self, request: web.Request) -> web.Response:
        """Take the camera's control link up or down from the dashboard; the process keeps running."""
        if not status.loopback_nonce_ok(request, self.ui_nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        on = request.query.get("on") == "1"
        await self.client.set_enabled(on)
        LOG.info("Camera link %s from the dashboard (%s)", "enabled" if on else "disabled", request.remote)
        return web.json_response({"status": "ok", "enabled": on})

    async def ui_hub_power(self, request: web.Request) -> web.Response:
        """Take the hub's link up or down; the hub lives in the :8098 process, so proxy over loopback."""
        if not status.loopback_nonce_ok(request, self.ui_nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        on = request.query.get("on") == "1"
        return await self._proxy_to_hub(f"/ui/power?on={'1' if on else '0'}")

    async def ui_reset(self, request: web.Request) -> web.Response:
        """Factory-reset this camera from the dashboard: de-adopt, drop the link, re-advertise unadopted."""
        if not status.loopback_nonce_ok(request, self.ui_nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        LOG.info("Factory reset requested from the dashboard (%s)", request.remote)
        self.device.factory_reset()
        if self.client.link_up():
            await self.client.ws.close()
        self.device.reconnect()
        return web.json_response({"status": "ok"})

    async def ui_hub_reset(self, request: web.Request) -> web.Response:
        """Factory-reset the hub, which lives in the :8098 process: proxy the click there over loopback."""
        if not status.loopback_nonce_ok(request, self.ui_nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        return await self._proxy_to_hub("/ui/reset")

    async def ui_hub_exit(self, request: web.Request) -> web.Response:
        """Report an exit-button press from the dashboard; like /exit, but gated by the page's nonce."""
        if not status.loopback_nonce_ok(request, self.ui_nonce):
            return web.json_response({"error": "forbidden"}, status=403)
        LOG.info("Exit button reported from the dashboard (%s)", request.remote)
        return await self._proxy_to_hub("/ui/exit")

    async def _proxy_to_hub(self, path: str) -> web.Response:
        """POST a control to the hub's :8098 process over loopback, fetching its nonce first.

        The browser only ever talks to this same-origin server; it then makes the loopback call to the
        hub, reading the hub's own nonce (served only to loopback, never with CORS) so a page can never
        reach the hub's control endpoints directly.
        """
        base = f"http://127.0.0.1:{status.HUB_PORT}"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"{base}/ui/nonce") as resp:
                    if resp.status != 200:
                        return web.json_response({"error": "hub unavailable"}, status=502)
                    hub_nonce = (await resp.text()).strip()
                async with session.post(f"{base}{path}", headers={"X-UI-Nonce": hub_nonce}) as resp:
                    return web.json_response({"status": "ok" if resp.ok else "error"}, status=resp.status)
        except aiohttp.ClientError:
            return web.json_response({"error": "hub unreachable"}, status=502)

    async def hub_events(self, request: web.Request) -> web.StreamResponse:
        """Relay the hub process's SSE stream, so the page needs only this origin (and works via ingress)."""
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=3)) as session,
                session.get(f"http://127.0.0.1:{status.HUB_PORT}/events") as upstream,
            ):
                resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
                await resp.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await resp.write(chunk)
                return resp
        except (aiohttp.ClientError, ConnectionResetError):
            return web.Response(status=502, text="hub unreachable")

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({
            "adopted": self.device.identity.adopted,
            "connected": self.client.link_up(),
        })
