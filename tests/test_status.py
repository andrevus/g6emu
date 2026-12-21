import asyncio
import json
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from g6emu import status
from g6emu.avclient import AvClient
from g6emu.control import ControlApi
from g6emu.device import Device
from g6emu.hub import MqttLink, add_ui_routes
from g6emu.identity import Identity, load_or_create
from g6emu.profiles import BUILTIN
from g6emu.status import Broadcaster
from g6emu.stream import Source


def _app(snapshot, bus, **kwargs):
    app = web.Application()
    status.register(app, snapshot, bus, **kwargs)
    return app


async def _data_endpoints_and_sse():
    bus = Broadcaster()
    snap = {"link_up": True, "events": []}
    # Data-only server (the hub on :8098): no dashboard page.
    async with TestClient(TestServer(_app(lambda: dict(snap), bus))) as client:
        assert (await client.get("/")).status == 404

        resp = await client.get("/status")
        assert resp.status == 200
        assert resp.headers["Access-Control-Allow-Origin"] == "*"
        assert await resp.json() == snap

        stream = await client.get("/events")
        assert stream.status == 200
        assert stream.headers["Content-Type"] == "text/event-stream"
        assert stream.headers["Access-Control-Allow-Origin"] == "*"
        first = await asyncio.wait_for(stream.content.readuntil(b"\n\n"), 5)
        assert json.loads(first[6:].strip()) == snap

        snap["link_up"] = False
        bus.notify()
        nxt = await asyncio.wait_for(stream.content.readuntil(b"\n\n"), 5)
        assert json.loads(nxt[6:].strip())["link_up"] is False
        stream.close()


def test_data_endpoints_and_sse():
    asyncio.run(_data_endpoints_and_sse())


async def _serves_single_page():
    # The dashboard page lives on one server only (the camera's), with the ring nonce baked in.
    async with TestClient(TestServer(_app(dict, Broadcaster(), serve_page=True, ring_nonce="n0nce"))) as client:
        page = await (await client.get("/")).text()
    assert "EventSource" in page and "Ring (test)" in page and "Exit request (test)" in page
    assert "n0nce" in page and "%RING_NONCE%" not in page


def test_serves_single_page():
    asyncio.run(_serves_single_page())


def _camera(tmp_path, source=None):
    ident = load_or_create(tmp_path)
    device = Device(BUILTIN["g6-entry"], ident, ip="192.0.2.10", hostname="Entry (emu)",
                    controller="192.0.2.1", state_dir=tmp_path, source=source)
    api = ControlApi(device, AvClient(device, ssl_context=None), "tok")

    async def fake_ring():
        fake_ring.calls += 1
        return True

    fake_ring.calls = 0
    api.client.ring = fake_ring
    return api


def test_camera_snapshot_shape(tmp_path):
    snap = _camera(tmp_path, source=Source("test")).snapshot()
    assert snap["model"] == "UVC G6 Entry" and snap["mac"].count(":") == 5
    assert snap["adopted"] is False and snap["link_up"] is False
    assert snap["source"] == {"kind": "test", "target": "built-in pattern"} and snap["streams_active"] == []
    assert snap["paired_to_door"] is False and snap["last_ring"] is None
    assert snap["controller"] == "192.0.2.1"


def test_camera_snapshot_masks_rtsp_credentials(tmp_path):
    # An RTSP source URL carries a password; the dashboard must show only scheme + host:port.
    snap = _camera(tmp_path, source=Source("rtsp://admin:s3cret@192.0.2.20:554/stream")).snapshot()
    assert snap["source"] == {"kind": "rtsp", "target": "192.0.2.20:554"}
    assert "s3cret" not in json.dumps(snap) and "admin" not in json.dumps(snap)


async def _ui_ring_auth(tmp_path):
    api = _camera(tmp_path)
    async with TestClient(TestServer(api.app())) as client:
        # Loopback requests still need the per-process nonce the page carries.
        assert (await client.post("/ui/ring")).status == 403
        assert (await client.post("/ui/ring", headers={"X-UI-Nonce": "wrong"})).status == 403
        assert api.client.ring.calls == 0

        ok = await client.post("/ui/ring", headers={"X-UI-Nonce": api.ui_nonce})
        assert ok.status == 200 and api.client.ring.calls == 1

        # The token /ring for LAN automations is untouched.
        assert (await client.post("/ring")).status == 401
        assert (await client.post("/ring", headers={"Authorization": "Bearer tok"})).status == 200


def test_ui_ring_requires_nonce(tmp_path):
    asyncio.run(_ui_ring_auth(tmp_path))


def test_ui_ring_rejects_non_loopback(tmp_path):
    # A LAN peer (even with a guessed nonce) is refused outright: the UI ring never answers the LAN.
    api = _camera(tmp_path)
    request = SimpleNamespace(remote="192.0.2.99", headers={"X-UI-Nonce": api.ui_nonce})
    resp = asyncio.run(api.ui_ring(request))
    assert resp.status == 403 and api.client.ring.calls == 0


async def _ui_reset_clears_adoption(tmp_path):
    api = _camera(tmp_path)
    api.device.identity.adopted = True
    api.device.identity.hosts = ["192.0.2.1:7442"]
    (tmp_path / "controller.sha256").write_text("abcd\n")
    async with TestClient(TestServer(api.app())) as client:
        assert (await client.post("/ui/reset")).status == 403
        assert (await client.post("/ui/reset", headers={"X-UI-Nonce": "wrong"})).status == 403
        assert api.device.identity.adopted is True  # still adopted after the rejected calls

        assert (await client.post("/ui/reset", headers={"X-UI-Nonce": api.ui_nonce})).status == 200
    assert api.device.identity.adopted is False and api.device.identity.hosts == []
    assert not (tmp_path / "controller.sha256").exists()
    assert api.device.wake.is_set()  # reconnect() woke the link to re-advertise unadopted


def test_camera_ui_reset_clears_adoption(tmp_path):
    asyncio.run(_ui_reset_clears_adoption(tmp_path))


def test_camera_ui_reset_rejects_non_loopback(tmp_path):
    api = _camera(tmp_path)
    api.device.identity.adopted = True
    request = SimpleNamespace(remote="192.0.2.99", headers={"X-UI-Nonce": api.ui_nonce})
    resp = asyncio.run(api.ui_reset(request))
    assert resp.status == 403 and api.device.identity.adopted is True


async def _ui_power_toggles_link(tmp_path):
    api = _camera(tmp_path)
    async with TestClient(TestServer(api.app())) as client:
        assert (await client.post("/ui/power?on=0")).status == 403  # nonce required
        assert api.device.enabled is True

        off = await client.post("/ui/power?on=0", headers={"X-UI-Nonce": api.ui_nonce})
        assert off.status == 200 and api.device.enabled is False
        assert api.snapshot()["enabled"] is False

        on = await client.post("/ui/power?on=1", headers={"X-UI-Nonce": api.ui_nonce})
        assert on.status == 200 and api.device.enabled is True
        assert api.device.wake.is_set()  # re-enabling woke run_forever to reconnect


def test_camera_ui_power_toggles_link(tmp_path):
    asyncio.run(_ui_power_toggles_link(tmp_path))


def _hub(tmp_path):
    ident = Identity(mac="8CEDE1AABBCC", guid="00000000-0000-4000-8000-00000000c0de")
    ident.path = tmp_path / "identity.json"
    return MqttLink(tmp_path, ident, ip="192.0.2.50", hostname="UA Hub Door Mini bbcc", fw="1.5.22", door=None)


def test_hub_factory_reset_drops_console_files(tmp_path):
    link = _hub(tmp_path)
    link.identity.adopted = True
    link.connected, link.access_token, link.revision, link.controller = True, "tok", 5, "CTRL"
    secrets_on_disk = ("adopt.json", "broker.crt", "broker.key", "revision", "access_token", "uah.db")
    for name in secrets_on_disk:
        (tmp_path / name).write_text("x")

    link.factory_reset()

    assert link.identity.adopted is False and link.connected is False
    assert link.revision == 0 and link.access_token is None and link.controller == ""
    assert all(not (tmp_path / name).exists() for name in secrets_on_disk)


async def _hub_reset_routes_auth(tmp_path):
    link = _hub(tmp_path)
    link.identity.adopted = True
    app = web.Application()
    add_ui_routes(app, link)
    async with TestClient(TestServer(app)) as client:
        nonce = await (await client.get("/ui/nonce")).text()
        assert nonce and (await client.post("/ui/reset")).status == 403
        assert (await client.post("/ui/reset", headers={"X-UI-Nonce": "wrong"})).status == 403
        assert link.identity.adopted is True

        assert (await client.post("/ui/reset", headers={"X-UI-Nonce": nonce})).status == 200
    assert link.identity.adopted is False


def test_hub_reset_routes_auth(tmp_path):
    asyncio.run(_hub_reset_routes_auth(tmp_path))


async def _hub_power_routes_auth(tmp_path):
    link = _hub(tmp_path)
    app = web.Application()
    add_ui_routes(app, link)
    async with TestClient(TestServer(app)) as client:
        nonce = await (await client.get("/ui/nonce")).text()
        assert (await client.post("/ui/power?on=0")).status == 403  # nonce required
        assert link.enabled is True

        off = await client.post("/ui/power?on=0", headers={"X-UI-Nonce": nonce})
        assert off.status == 200 and link.enabled is False

        on = await client.post("/ui/power?on=1", headers={"X-UI-Nonce": nonce})
        assert on.status == 200 and link.enabled is True


def test_hub_power_routes_auth(tmp_path):
    asyncio.run(_hub_power_routes_auth(tmp_path))


async def _exit_reaches_the_hub(tmp_path, monkeypatch):
    # HA posts to :8099 with the control token; the hub (:8098) only answers the loopback proxy.
    link = _hub(tmp_path / "hub")
    presses = []

    async def exit_button():
        presses.append(1)
        return link.connected

    monkeypatch.setattr(link, "exit_button", exit_button)
    hub_app = web.Application()
    add_ui_routes(hub_app, link)
    async with TestClient(TestServer(hub_app)) as hub:
        assert (await hub.post("/ui/exit")).status == 403
        monkeypatch.setattr(status, "HUB_PORT", hub.port)
        api = _camera(tmp_path / "cam")
        async with TestClient(TestServer(api.app())) as cam:
            assert (await cam.post("/exit")).status == 401 and presses == []
            auth = {"Authorization": f"Bearer {api.token}"}
            assert (await cam.post("/exit", headers=auth)).status == 503  # the hub has no Access link
            link.connected = True
            assert (await cam.post("/exit", headers=auth)).status == 200
            assert len(presses) == 2

            assert (await cam.post("/ui/hub-exit")).status == 403 and len(presses) == 2  # no nonce
            assert (await cam.post("/ui/hub-exit", headers={"X-UI-Nonce": api.ui_nonce})).status == 200
    assert len(presses) == 3


def test_exit_reaches_the_hub(tmp_path, monkeypatch):
    asyncio.run(_exit_reaches_the_hub(tmp_path, monkeypatch))


async def _camera_proxies_hub_reset(tmp_path):
    # :8099's /ui/hub-reset proxies to the hub (:8098) over loopback, fetching the hub's own nonce.
    link = _hub(tmp_path / "hub")
    (tmp_path / "hub").mkdir(parents=True, exist_ok=True)
    link.identity.adopted = True
    hub_app = web.Application()
    add_ui_routes(hub_app, link)
    hub_server = TestServer(hub_app)
    await hub_server.start_server()
    original_port = status.HUB_PORT
    status.HUB_PORT = hub_server.port
    try:
        api = _camera(tmp_path / "cam")
        async with TestClient(TestServer(api.app())) as cam:
            assert (await cam.post("/ui/hub-reset")).status == 403  # no nonce
            assert link.identity.adopted is True
            assert (await cam.post("/ui/hub-reset", headers={"X-UI-Nonce": api.ui_nonce})).status == 200
        assert link.identity.adopted is False  # the hub was reset through the proxy
    finally:
        status.HUB_PORT = original_port
        await hub_server.close()


def test_camera_proxies_hub_reset(tmp_path):
    asyncio.run(_camera_proxies_hub_reset(tmp_path))


def test_hub_snapshot_masks_token_and_tracks_events(tmp_path):
    link = _hub(tmp_path)
    token = "eyJhbGciOiJIUzI1Ni9fake0token0value0h6vg"
    link.access_token = token
    link.connected = True
    link.last_rpc = {"path": "/relay/unlock", "at": link.started}
    link._record_event("unlock", "Dahua")

    snap = link.status_snapshot()
    assert snap["model"] == "UA-Hub-Door-Mini" and snap["mac"] == "8c:ed:e1:aa:bb:cc"
    assert snap["mqtt_connected"] is True and snap["security_check"] is True
    assert snap["access_token"] == "eyJh…h6vg" and token not in json.dumps(snap)
    assert snap["last_rpc"]["path"] == "/relay/unlock" and snap["last_rpc"]["age"] >= 0
    assert snap["events"][-1]["kind"] == "unlock" and snap["events"][-1]["detail"] == "Dahua"


def test_hub_record_event_pushes(tmp_path):
    link = _hub(tmp_path)

    async def run():
        queue = link.status_bus.subscribe()
        link._record_event("unlock", "no door configured")
        return queue.qsize()

    assert asyncio.run(run()) == 1
