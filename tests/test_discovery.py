import json

from g6emu import tlv
from g6emu.discovery import Responder, parse_query
from g6emu.identity import UBIQUITI_OUIS, load_or_create
from g6emu.profiles import BUILTIN, from_capture
from g6emu.tlv import T

MAC = "74ACB9000001"
IDENT_GUID = "00000000-0000-4000-8000-000000000001"


def make_responder(profile="g5-turret-ultra", adopted=False, is_enabled=None):
    from g6emu.identity import Identity

    ident = Identity(mac=MAC, guid=IDENT_GUID, adopted=adopted)
    return Responder(BUILTIN[profile], ident, ip="192.0.2.10", hostname="Test Entry", is_enabled=is_enabled)


def test_parse_query():
    mac = bytes.fromhex(MAC)
    assert parse_query(b"\x01\x00\x00\x00", mac) == 0
    assert parse_query(b"\x01\x04\x00\x06" + mac, mac) == 4
    assert parse_query(b"\x01\x04\x00\x06" + b"\x00" * 6, mac) is None
    assert parse_query(b"\x02\x00\x00\x00", mac) is None
    assert parse_query(b"\x01\x00\x00\x05", mac) is None


def test_response_fields():
    pkt = tlv.decode(make_responder().build(0))
    assert (pkt.version, pkt.command) == (1, 0)
    assert pkt.get(T.HWADDR) == bytes.fromhex(MAC)
    assert pkt.get(T.IPINFO) == bytes.fromhex(MAC) + bytes([192, 0, 2, 10])
    assert pkt.get(T.PRIMARY_ADDRESS) == pkt.get(T.IPINFO)
    assert pkt.get(T.PLATFORM) == b"UVC G5 Turret Ultra"
    assert pkt.get(T.SYSID) == b"\x9c\xa5"  # 0xa59c, little-endian like real cameras
    assert pkt.get(T.DEFAULT) == b"\x01"
    assert pkt.get(T.HOSTNAME) == b"Test Entry"
    assert pkt.get(0x2C) == b"\x03"


def test_adopted_flag():
    assert tlv.decode(make_responder(adopted=True).build(0)).get(T.DEFAULT) == b"\x00"


def test_powered_off_responder_stays_silent():
    # The dashboard power switch off -> a discovery scan gets no reply, so the device drops off the console.
    enabled = {"on": True}
    responder = make_responder(is_enabled=lambda: enabled["on"])
    sent = []
    responder.transport = type("T", (), {"sendto": lambda _s, data, addr: sent.append(data),
                                         })()
    scan = b"\x01\x00\x00\x00"
    responder.datagram_received(scan, ("192.0.2.1", 10001))
    assert len(sent) == 1  # enabled: answers
    enabled["on"] = False
    responder.datagram_received(scan, ("192.0.2.1", 10001))
    assert len(sent) == 1  # disabled: silent


def test_from_capture_keeps_model_fields_and_drops_unit_fields(tmp_path):
    real = tlv.encode(0, [
        (T.IPINFO, bytes(10)), (T.HWADDR, bytes(6)), (T.UPTIME, bytes(4)), (T.HOSTNAME, b"Door"),
        (T.PLATFORM, b"UVC G6 Entry"), (T.DEFAULT, b"\x01"), (T.FW_VERSION, b"UVC.X.v1"),
        (T.SYSID, b"\x34\x12"), (T.GUID, b"g"), (0x26, b"ctrl"), (0x2C, b"\x03"), (0x3B, b"\x00"),
    ])
    path = tmp_path / "cap.json"
    path.write_text(json.dumps({"host": "192.0.2.5", "packet": real.hex()}))
    profile = from_capture(path)
    assert (profile.platform, profile.sysid, profile.firmware) == ("UVC G6 Entry", 0x1234, "UVC.X.v1")
    assert profile.extra == [(0x2C, b"\x03"), (0x3B, b"\x00")]
    assert profile.default_width == 1


def test_g6_entry_matches_real_device_shape():
    pkt = tlv.decode(make_responder("g6-entry").build(0))
    assert pkt.get(T.PLATFORM) == b"UVC G6 Entry"
    assert pkt.get(T.SYSID) == b"\x63\xa0"
    assert pkt.get(T.DEFAULT) == b"\x01"
    assert pkt.get(0x3B) == b"\x00\x00\x00\x01"


def test_identity_is_persistent_with_ubiquiti_oui(tmp_path):
    first = load_or_create(tmp_path)
    assert first.mac[:6] in UBIQUITI_OUIS and len(first.mac) == 12
    assert load_or_create(tmp_path) == first


def test_reply_uses_the_raw_socket_with_the_advertised_source(monkeypatch):
    # On Linux the reply carries IP_PKTINFO so it leaves from the advertised (maybe secondary) address.
    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    responder = make_responder()
    calls = []
    responder.transport = object()
    responder.sock = type("S", (), {"sendmsg": lambda _s, bufs, anc, flags, addr: calls.append((bufs, anc, addr))})()
    responder.send(b"pkt", ("192.0.2.1", 10001))
    (bufs, anc, addr), = calls
    assert bufs == [b"pkt"] and addr == ("192.0.2.1", 10001) and anc[0][2][4:8] == responder.ip
