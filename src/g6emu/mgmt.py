"""The camera's local HTTPS API on 443, through which Protect adopts it.

Paths and status codes follow a real G6 Entry (docs/protocol-notes.md); the adoption handler
follows Keystone's AI Port (`aiport.py: _http_manage`).
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import TYPE_CHECKING, Any

from aiohttp import web

from . import trace

if TYPE_CHECKING:
    from .device import Device

LOG = logging.getLogger(__name__)
COOKIE = "AIROS_SESSIONID"
SESSION_TTL_S = 3600


class MgmtApi:
    def __init__(self, device: Device) -> None:
        self.device = device
        self.sessions: dict[str, float] = {}

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self._log_request], client_max_size=64 * 1024)
        for ver in ("1.1", "1.2"):
            app.router.add_get(f"/api/{ver}/version", self.version)
            app.router.add_post(f"/api/{ver}/login", self.login)
            app.router.add_get(f"/api/{ver}/status", self.status)
            app.router.add_post(f"/api/{ver}/manage", self.manage)
        return app

    @web.middleware
    async def _log_request(self, request: web.Request, handler) -> web.StreamResponse:
        body: Any = None
        if request.can_read_body:
            raw = await request.read()
            try:
                body = await request.json()
            except ValueError:
                body = raw[:500].decode("utf-8", "replace")
        try:
            response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        LOG.info("HTTP %s %s from %s -> %d", request.method, request.path_qs, request.remote, response.status)
        trace.record("http", method=request.method, path=request.path_qs, remote=request.remote,
                     headers={k: v for k, v in request.headers.items() if k.lower() != "cookie"},
                     body=body, status=response.status)
        if isinstance(response, web.HTTPException) and response.status >= 400 and response.status != 401:
            LOG.warning("Unhandled request %s %s (see trace)", request.method, request.path)
        return response

    def _authenticated(self, request: web.Request) -> bool:
        now = time.monotonic()
        self.sessions = {sid: exp for sid, exp in self.sessions.items() if exp > now}
        sid = request.cookies.get(COOKIE)
        return bool(sid) and any(secrets.compare_digest(sid, known) for known in self.sessions)

    def _from_controller(self, request: web.Request) -> bool:
        allowed = self.device.controller
        return not allowed or request.remote == allowed

    async def version(self, request: web.Request) -> web.Response:
        return web.json_response({"version": "1.2"})

    async def login(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not isinstance(body, dict) or not self.device.identity.check_password(body.get("username"),
                                                                                 body.get("password")):
            return web.json_response({"error": "Invalid credentials"}, status=401)
        sid = secrets.token_hex(16)
        self.sessions[sid] = time.monotonic() + SESSION_TTL_S
        response = web.json_response(self.device.status())
        response.set_cookie(COOKIE, sid, httponly=True, path="/")
        return response

    async def status(self, request: web.Request) -> web.Response:
        if not self._authenticated(request):
            return web.Response(status=401)
        return web.json_response(self.device.status())

    async def manage(self, request: web.Request) -> web.Response:
        if not self._from_controller(request):
            LOG.warning("Rejected /manage from %s (controller is %s)", request.remote, self.device.controller)
            return web.json_response({"error": "Controller host not allowed"}, status=403)
        body = await request.json()
        if not isinstance(body, dict):
            return web.json_response({"error": "JSON object required"}, status=422)
        if not (self._authenticated(request)
                or self.device.identity.check_password(body.get("username"), body.get("password"))):
            LOG.warning("Rejected /manage: credentials for user %r did not match (password length %d)",
                        body.get("username"), len(str(body.get("password") or "")))
            return web.Response(status=401)
        mgmt = body.get("mgmt") if isinstance(body.get("mgmt"), dict) else body
        token, hosts = mgmt.get("token"), mgmt.get("hosts")
        if not isinstance(token, str) or not token or not isinstance(hosts, list) or not hosts:
            return web.json_response({"error": "Missing token or hosts"}, status=400)
        ident = self.device.identity
        if ident.adopted:
            # A console migration: the new console (restored from a backup) logs in with the credentials the
            # old one set, so it takes the camera over. Its certificate differs, so drop the old pin.
            LOG.info("Re-adoption by %s with the adopted credentials", request.remote)
            self.device.forget_controller_pin()
        ident.token, ident.hosts = token, [str(h) for h in hosts]
        # Protect hands over the credentials it will use from now on; adopting replaces the factory ones.
        user, password = mgmt.get("username"), mgmt.get("password")
        if isinstance(user, str) and isinstance(password, str) and user and password:
            ident.set_password(user, password)
        ident.console = {k: mgmt.get(k) for k in ("consoleId", "consoleName", "nvr", "controller") if k in mgmt}
        ident.save()
        LOG.info("Adoption request accepted; controller hosts %s", ident.hosts)
        self.device.reconnect()
        return web.json_response({"status": "ok"})
