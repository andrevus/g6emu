import asyncio

from aiohttp.test_utils import TestClient, TestServer

from g6emu.avclient import AvClient, split_host
from g6emu.device import Device
from g6emu.identity import load_or_create
from g6emu.mgmt import MgmtApi
from g6emu.profiles import BUILTIN

CONTROLLER = "127.0.0.1"


def make_device(tmp_path, controller=CONTROLLER):
    ident = load_or_create(tmp_path)
    return Device(BUILTIN["g6-entry"], ident, ip="192.0.2.10", hostname="Entry (emu)",
                  controller=controller, state_dir=tmp_path)


async def _adopt_flow(tmp_path):
    device = make_device(tmp_path)
    async with TestClient(TestServer(MgmtApi(device).app())) as client:
        assert (await client.get("/api/1.1/version")).status == 200
        assert (await client.get("/api/1.1/status")).status == 401
        assert (await client.post("/api/1.1/login", json={"username": "ubnt", "password": "x"})).status == 401

        resp = await client.post("/api/1.1/login", json={"username": "ubnt", "password": "ubnt"})
        assert resp.status == 200
        assert (await resp.json())["board"]["name"] == "UVC G6 Entry"
        assert (await client.get("/api/1.2/status")).status == 200

        resp = await client.post("/api/1.2/manage", json={"mgmt": {"token": "t0k", "hosts": ["192.0.2.1:7442"]}})
        assert resp.status == 200
    assert device.identity.token == "t0k" and device.identity.hosts == ["192.0.2.1:7442"]
    assert device.wake.is_set()
    assert load_or_create(tmp_path).token == "t0k"  # persisted


def test_adoption_over_https(tmp_path):
    asyncio.run(_adopt_flow(tmp_path))


async def _manage_from_stranger(tmp_path):
    device = make_device(tmp_path, controller="192.0.2.1")
    async with TestClient(TestServer(MgmtApi(device).app())) as client:
        resp = await client.post("/api/1.2/manage",
                                 json={"username": "ubnt", "password": "ubnt",
                                       "mgmt": {"token": "t", "hosts": ["192.0.2.1:7442"]}})
        assert resp.status == 403
    assert device.identity.token is None


async def _manage_like_protect(tmp_path):
    """Shape of Protect 7.x's request, as captured: no prior login, ui/ui, new credentials in mgmt."""
    device = make_device(tmp_path)
    body = {"username": "ui", "password": "ui",
            "mgmt": {"username": "ui", "password": "n3w", "hosts": ["192.0.2.1:7442", "198.51.100.1:7442"],
                     "token": "t0k", "protocol": "wss", "mode": 0, "nvr": "UDM-PRO", "controller": "Protect",
                     "consoleId": "00000000-0000-4000-8000-00000000c0de", "consoleName": "Console"}}
    async with TestClient(TestServer(MgmtApi(device).app())) as client:
        assert (await client.post("/api/1.2/manage", json=body)).status == 200
    ident = device.identity
    assert ident.hosts[0] == "192.0.2.1:7442" and ident.console["consoleName"] == "Console"
    assert ident.check_password("ui", "n3w") and not ident.check_password("ui", "ui")


def test_manage_like_protect(tmp_path):
    asyncio.run(_manage_like_protect(tmp_path))


def test_manage_only_from_controller(tmp_path):
    asyncio.run(_manage_from_stranger(tmp_path))


def test_param_agreement_adopts_and_password_rotation(tmp_path):
    device = make_device(tmp_path)
    device.identity.token = "t"
    client = AvClient(device, ssl_context=None)

    reply, close = client.dispatch("ubnt_avclient_paramAgreement", {})
    assert not close and "authToken" in reply and "features" in reply
    assert device.identity.adopted and device.identity.token is None
    assert not device.identity.check_password("ubnt", "ubnt")  # factory creds die on adoption

    client.dispatch("UpdateUsernamePassword", {"username": "ubnt", "password": "s3cret"})
    assert device.identity.check_password("ubnt", "s3cret")
    assert not device.identity.check_password("ubnt", "wrong")

    _, close = client.dispatch("factoryReset", {})
    assert close and not device.identity.adopted and device.identity.credential is None
    assert device.identity.check_password("ubnt", "ubnt")


def test_door_access_key_exchange_returns_reader_pk(tmp_path):
    # Access pairs the camera to a door by storing this key; an empty reply fails the pairing.
    from base64 import b64decode

    client = AvClient(make_device(tmp_path), ssl_context=None)
    reply, close = client.dispatch("DoorAccessKeyExchange", {"hub_id": "8cede1000004"})
    assert not close
    assert len(b64decode(reply["reader_nacl_pk"])) == 32  # 32-byte Curve25519 public key
    # The key is stable across calls (persisted private half).
    again, _ = client.dispatch("DoorAccessKeyExchange", {})
    assert again["reader_nacl_pk"] == reply["reader_nacl_pk"]


def test_split_host():
    assert split_host("192.0.2.1:7442") == ("192.0.2.1", 7442)
    assert split_host("192.0.2.1") == ("192.0.2.1", 7442)
    assert split_host("[2001:db8::1]:7442") == ("2001:db8::1", 7442)


def test_settings_queries_return_full_config(tmp_path):
    device = make_device(tmp_path)
    client = AvClient(device, ssl_context=None)
    video, _ = client.dispatch("ChangeVideoSettings", {})
    assert {"video1", "video2", "video3", "video4"} <= set(video["video"]) and "cfgver" in video
    assert video["video"]["video1"]["avSerializer"]["parameters"]["streamName"] == f"{device.identity.mac}_0"
    changed, _ = client.dispatch("ChangeVideoSettings", {"video": {"video2": {"fps": 15}}})
    assert changed["video"]["video2"]["fps"] == 15 and changed["video"]["video2"]["width"] == 1280
    isp, _ = client.dispatch("ChangeIspSettings", {"brightness": 70})
    assert isp["brightness"] == 70 and isp["irLedMode"] == "auto"
    assert client.dispatch("NetworkStatus", {})[0] == {}


def test_hello_matches_real_device(tmp_path):
    device = make_device(tmp_path)
    hello = device.hello()
    assert hello["model"] == "UVC G6 Entry" and hello["hwrev"] == 3 and hello["semver"] == "5.6.25"
    assert hello["features"]["doorbell"] is True and hello["mac"] == device.identity.mac


async def _ring(tmp_path):
    from g6emu.control import ControlApi

    device = make_device(tmp_path)
    client = AvClient(device, ssl_context=None)
    sent = []

    async def fake_ring():
        sent.append(1)
        return True

    client.ring = fake_ring
    async with TestClient(TestServer(ControlApi(device, client, "s3cret").app())) as http:
        assert (await http.post("/ring")).status == 401
        assert (await http.post("/ring", headers={"Authorization": "Bearer nope"})).status == 401
        assert (await http.post("/ring", headers={"Authorization": "Bearer s3cret"})).status == 200
        assert (await (await http.get("/health")).json()) == {"adopted": False, "connected": False}
    assert sent == [1]


def test_ring_endpoint_requires_token(tmp_path):
    asyncio.run(_ring(tmp_path))


def test_recorded_replies_answer_empty_queries(tmp_path):
    client = AvClient(make_device(tmp_path), ssl_context=None)
    assert client.dispatch("GetAccessSettings", {})[0]["applePassMode"] == 1
    talkback = client.dispatch("ChangeTalkbackSettings", {})[0]
    assert talkback["bindPort"] == 7004
    assert client.dispatch("ChangeTalkbackSettings", {"quality": 50})[0] == {**talkback, "quality": 50}



def test_video_settings_report_landscape(tmp_path):
    # Protect sizes channels (and the aspect ratio) from this reply; hallwayMode it sends back must not stick.
    device = make_device(tmp_path)
    video = device.merge_settings("ChangeVideoSettings", {"video": {"hallwayMode": 1, "video1": {"fps": 25}}})["video"]
    assert video["hallwayMode"] == 0
    assert (video["video1"]["width"], video["video1"]["height"], video["video1"]["fps"]) == (1920, 1080, 25)
    assert (video["video3"]["width"], video["video3"]["height"]) == (640, 360)
    assert (video["video4"]["width"], video["video4"]["height"]) == (640, 480)  # package camera kept small


def test_firmware_update_is_reported_after_reboot(tmp_path):
    import dataclasses
    import time

    from g6emu.identity import load_or_create as reload_identity

    profile = dataclasses.replace(BUILTIN["g6-entry"])  # the update mutates the shared profile
    device = Device(profile, load_or_create(tmp_path), ip="192.0.2.10", hostname="Entry (emu)",
                    controller=CONTROLLER, state_dir=tmp_path)
    client = AvClient(device, ssl_context=None)
    uri = f"https://192.0.2.1:7444/internal/update/sav539gp/uvc/firmware/5.6.31/{device.identity.mac}?token=x"

    reply, close = client.dispatch("UpdateFirmwareRequest", {"uri": uri, "timeoutMs": 30000})
    assert close and reply == {}  # the link drops: the camera "reboots"
    assert device.semver() == "5.6.31" and profile.firmware.startswith("UVC.SAV539gP.v5.6.31.")
    assert device.rebooting_until > time.monotonic()
    device.factory_reset()
    assert reload_identity(tmp_path).firmware == profile.firmware  # kept across restarts and resets

    reply, close = client.dispatch("UpdateFirmwareRequest", {"uri": "https://192.0.2.1/elsewhere.bin"})
    assert not close and reply["status"] == "error" and device.semver() == "5.6.31"


async def _migrate_to_new_console(tmp_path):
    """A console restored from a backup re-manages an adopted camera with the credentials it set."""
    device = make_device(tmp_path)
    ident = device.identity
    ident.adopted, ident.hosts = True, ["192.0.2.1:7442"]
    ident.set_password("ui", "s3cret")
    (tmp_path / "controller.sha256").write_text("00" * 32 + "\n")
    mgmt = {"token": "t1", "hosts": ["192.0.2.2:7442"]}
    async with TestClient(TestServer(MgmtApi(device).app())) as client:
        stale = {"username": "ui", "password": "ui", "mgmt": mgmt}
        assert (await client.post("/api/1.2/manage", json=stale)).status == 401
        assert (tmp_path / "controller.sha256").is_file()
        body = {"username": "ui", "password": "s3cret", "mgmt": mgmt}
        assert (await client.post("/api/1.2/manage", json=body)).status == 200
    assert ident.hosts == ["192.0.2.2:7442"] and ident.token == "t1"
    assert not (tmp_path / "controller.sha256").exists()


def test_migration_re_adopts_with_the_adopted_credentials(tmp_path):
    asyncio.run(_migrate_to_new_console(tmp_path))
