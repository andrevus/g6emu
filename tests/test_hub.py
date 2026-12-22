import asyncio
import json
import time
import uuid

from g6emu import pb, tlv
from g6emu.hub import DEVICE_ID, GUID_RAW, IP_ONLY, HubApi, HubProfile, MqttLink, builtin_profile, hostname_for
from g6emu.identity import Identity
from g6emu.tlv import T

TEMPLATE = [
    (T.MODEL_V2, b"UA-Hub-Door-Mini"),
    (T.PLATFORM, b"UA Hub Door Mini"),
    (T.HOSTNAME, b"UA Hub Door Mini 0004"),
    (T.UPTIME, b"\x00\x00\x00\x01"),
    (IP_ONLY, bytes([192, 0, 2, 73])),
    (T.IPINFO, bytes.fromhex("8cede1000004") + bytes([192, 0, 2, 73])),
    (T.DEFAULT, b"\x00"),
    (0x24, (8080).to_bytes(4, "big")),
    (DEVICE_ID, b"8cede1000004"),
    (0x2E, b"GA"),
    (GUID_RAW, bytes(16)),
]


def test_hub_fields_swap_every_per_unit_value():
    guid = str(uuid.uuid4())
    mac = bytes.fromhex("8cede1aabbcc")
    ip = bytes([192, 0, 2, 50])
    profile = HubProfile(platform="UA Hub Door Mini", fields_template=TEMPLATE)
    fields = dict(profile.fields(mac=mac, ip=ip, uptime=5, hostname=hostname_for("8CEDE1AABBCC"),
                                 adopted=False, guid=guid))
    assert fields[T.IPINFO] == mac + ip
    assert fields[IP_ONLY] == ip
    assert fields[DEVICE_ID] == b"8cede1aabbcc"
    assert fields[GUID_RAW] == uuid.UUID(guid).bytes
    assert fields[T.HOSTNAME] == b"UA Hub Door Mini bbcc"
    assert fields[T.DEFAULT] == b"\x01"
    assert fields[0x2E] == b"GA"
    assert b"8cede1000004" not in tlv.encode(0, list(fields.items()))


class _FakeClient:
    def __init__(self):
        self.published = []

    async def publish(self, topic, payload):
        self.published.append((topic, bytes(payload)))


def _link(tmp_path):
    ident = Identity(mac="8CEDE1AABBCC", guid=str(uuid.uuid4()))
    ident.path = tmp_path / "identity.json"
    return MqttLink(tmp_path, ident, ip="192.0.2.50", hostname="UA Hub Door Mini bbcc", fw="1.5.22", door=None)


def test_stat_is_a_device_stat_wrapped_in_payloads(tmp_path):
    link = _link(tmp_path)
    meta, payload = pb.parse_rpc_message(link.stat("d021f9000003"))
    assert meta == {}
    stat = pb.decode(payload)
    assert stat[1] == [b"8cede1aabbcc"] and stat[2] == [b"UA-Hub-Door-Mini"]


def test_publish_initial_state_sends_action_change_and_wiring(tmp_path):
    link = _link(tmp_path)
    client = _FakeClient()
    asyncio.run(link._publish_initial_state(client, "d021f9000003"))
    by_topic = {t: p for t, p in client.published}
    assert set(by_topic) == {
        "/uctrl/d021f9000003/device/8cede1aabbcc/action/change",
        "/uctrl/d021f9000003/device/8cede1aabbcc/wiring_bitmap",
    }
    _, actions = pb.parse_rpc_message(by_topic["/uctrl/d021f9000003/device/8cede1aabbcc/action/change"])
    body = pb.decode(actions)
    assert len(body[1]) == 3 and len(body[2]) == len(MqttLink.INITIAL_POWER)
    _, wiring = pb.parse_rpc_message(by_topic["/uctrl/d021f9000003/device/8cede1aabbcc/wiring_bitmap"])
    assert pb.decode(wiring) == {1: [MqttLink.WIRING_BITMAP]}


def test_config_update_acks_on_response_topic(tmp_path):
    link = _link(tmp_path)
    client = _FakeClient()
    # revision + token but no db_url, so the deferred apply takes its skip path without any network.
    body = pb.encode([(1, 42), (7, "tok-abcdef1234")])
    request = pb.rpc_message({"path": "/config/update", "requestId": "xy9zz"}, body)
    topic = "/uctrl/CTRL/device/8cede1aabbcc/rpc/CTRL/request"

    async def run():
        await link._on_message(client, topic, request)
        await asyncio.sleep(0)  # let the deferred _apply_config task run

    asyncio.run(run())

    acks = [(t, p) for t, p in client.published if t.endswith("/response")]
    assert len(acks) == 1
    response_topic, payload = acks[0]
    assert response_topic == "/uctrl/CTRL/device/8cede1aabbcc/rpc/CTRL/response"
    meta, success = pb.parse_rpc_message(payload)
    assert meta == {"path": "/config/update", "requestId": "xy9zz", "code": "0", "error": "none"}
    assert success == b"success"
    assert link.access_token == "tok-abcdef1234"
    assert (tmp_path / "access_token").read_text() == "tok-abcdef1234"


def test_rpc_reply_carries_success_code(tmp_path):
    # Without code=0 the console reads -104, never sees success, and UnlockByLocation blocks until timeout.
    link = _link(tmp_path)
    client = _FakeClient()
    request = pb.rpc_message({"path": "/relay/unlock", "requestId": "Ab3Xy"}, b"")
    topic = "/uctrl/CTRL/device/8cede1aabbcc/rpc/CTRL/request"

    asyncio.run(link._on_message(client, topic, request))

    acks = [(t, p) for t, p in client.published if t.endswith("/response")]
    assert len(acks) == 1
    meta, success = pb.parse_rpc_message(acks[0][1])
    assert meta == {"path": "/relay/unlock", "requestId": "Ab3Xy", "code": "0", "error": "none"}
    assert success == b"success"


class _Door:
    label = "test door"

    def __init__(self, opens):
        self.opens = opens

    async def open(self):
        return self.opens


def _unlock_events(tmp_path, door):
    """Send the hub a remote unlock and return the AccessEvents it publishes."""
    link = _link(tmp_path)
    link.door, link.RELAY_PULSE = door, 0
    client = _FakeClient()
    body = pb.encode([(1, "user-1"), (4, ""), (5, "bell"), (6, 1), (7, "8c3066000001"), (8, "both"), (9, "in"),
                      (10, "viewer-1")])
    asyncio.run(link._unlock(client, "CTRL", body))
    return [pb.parse_rpc_message(p) for t, p in client.published
            if t == "/uctrl/CTRL/device/8cede1aabbcc/access_event"]


def test_ports_are_a_list(tmp_path):
    # Access decodes `data` into a list type and answers its own UI with an error if it gets an object.
    link = _link(tmp_path)
    reply = HubApi(tmp_path, link.identity, link)._respond("/api/v2/ports")
    assert json.loads(reply.body) == {"code": 0, "msg": "success", "data": []}


def test_unlock_reports_an_access_event(tmp_path):
    # Access writes its activity log from this event; the relay change alone leaves no entry.
    [(meta, payload)] = _unlock_events(tmp_path, _Door(opens=True))
    event = pb.decode(payload)
    assert meta == {}
    assert event[1] == [b"8cede1aabbcc"] and event[2] == [b"8c3066000001"]
    assert event[3] == [b"user-1"] and event[4] == [b"user"]
    assert event[6] == [b""]  # required by the proto: Access can't parse the event without it
    assert event[7] == [b"REMOTE_THROUGH_UAH"] and event[10] == [0] and event[11] == [1]
    assert abs(event[15][0] - time.time()) < 60
    assert event[17] == [b"bell"] and event[22] == [b"viewer-1"]


def test_failed_door_reports_no_access_event(tmp_path):
    assert _unlock_events(tmp_path, _Door(opens=False)) == []


def test_exit_button_reports_rex_without_opening_the_door(tmp_path):
    link = _link(tmp_path)
    link.door = _Door(opens=True)
    client = _FakeClient()
    assert asyncio.run(link.exit_button()) is False  # no Access link

    link.client, link.connected, link.controller = client, True, "CTRL"
    assert asyncio.run(link.exit_button()) is True

    base = "/uctrl/CTRL/device/8cede1aabbcc/"
    assert [t.removeprefix(base) for t, _ in client.published] == ["action/change", "access_event", "action/change"]
    pressed, event, released = (pb.parse_rpc_message(p)[1] for _, p in client.published)
    off = {"input_d1_button": "off", "output_d1_lock_relay": "off", "input_d1_dps": "off"}
    assert pressed == pb.io_action_changes({**off, "input_d1_button": "on"})
    assert released == pb.io_action_changes(off)
    fields = pb.decode(event)
    assert fields[7] == [b"REX"] and fields[11] == [1] and fields[3] == [b""] and fields[6] == [b""]
    assert [e["kind"] for e in link.events] == ["exit"]


def test_applied_revision_rides_in_later_stats(tmp_path):
    link = _link(tmp_path)
    link._save_revision(42)
    assert link.report_attrs("CTRL")["revision"] == "42"
    _, payload = pb.parse_rpc_message(link.stat("CTRL"))
    assert b"revision=42" in pb.decode(payload)[4]


def test_factory_reset_forgets_adoption_for_relink(tmp_path):
    # The dashboard's reset, then power off/on, must not reconnect to Access with the old adoption.
    async def flow():
        link = _link(tmp_path)
        link._adopt = {"controller_id": "c1", "broker_address": "tls://192.0.2.1:12812"}
        link.enabled = False
        link.factory_reset()
        link.set_enabled(True)
        assert link.task is None and link._adopt == {} and not link.identity.adopted
    asyncio.run(flow())


def test_hass_event_door_posts_event_with_token():
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from g6emu.hub import HassEventDoor

    seen = {}

    async def handler(request):
        seen.update(path=request.path, auth=request.headers.get("Authorization"), body=await request.json())
        return web.json_response({"message": "Event g6emu_unlock fired."})

    async def flow():
        app = web.Application()
        app.router.add_post("/api/events/{event}", handler)
        async with TestServer(app) as server:
            door = HassEventDoor("g6emu_unlock", "tok", api=str(server.make_url("/api")))
            return await door.open()

    assert asyncio.run(flow())
    assert seen == {"path": "/api/events/g6emu_unlock", "auth": "Bearer tok", "body": {"source": "unifi_access"}}


def test_builtin_profile_is_a_hub_without_a_real_units_identity():
    profile = builtin_profile()
    assert profile.platform == "UA Hub Door Mini" and profile.firmware.startswith("DOOR_MINI.")
    fields = dict(profile.fields_template)
    assert fields[GUID_RAW] == bytes(16) and fields[IP_ONLY] == bytes([192, 0, 2, 1])


def test_broker_move_relinks_with_the_new_address(tmp_path):
    # Shape of Access's PUT /api/v2/broker after moving to another console, as captured.
    from aiohttp.test_utils import TestClient, TestServer

    async def flow():
        link = _link(tmp_path)
        link.enabled = False
        api = HubApi(tmp_path, link.identity, link)
        (tmp_path / "adopt.json").write_text(json.dumps(
            {"controller_id": "c1", "broker_address": "tls://192.0.2.1:12812", "extras": {"door_name": "D"}}))
        move = {"controller_id": "c1", "broker_address": "tls://192.0.2.2:12812", "broker_cert": "C",
                "broker_priv_key": "K", "broker_cert_ca": "CA"}
        async with TestClient(TestServer(api.app())) as client:
            resp = await client.put("/api/v2/broker", json=move)
            assert (await resp.json())["code"] == 0
        stored = api.load_adoption()
        assert stored["broker_address"] == "tls://192.0.2.2:12812" and stored["extras"] == {"door_name": "D"}
        assert link._adopt == stored
    asyncio.run(flow())
