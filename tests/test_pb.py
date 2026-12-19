from g6emu import pb


def test_rpc_message_round_trip():
    payload = pb.io_action_changes({"output_d1_lock_relay": "on"})
    meta, body = pb.parse_rpc_message(pb.rpc_message({"path": "/relay/unlock", "requestId": "r1"}, payload))
    assert meta == {"path": "/relay/unlock", "requestId": "r1"}
    action = pb.decode(pb.decode(body)[1][0])
    assert action == {1: [b"output_d1_lock_relay"], 2: [b"on"]}


def test_device_stat_fields():
    fields = pb.decode(pb.device_stat("8cede1aabbcc", "UA-Hub-Door-Mini", "Hub", ["a=1", "b=2"]))
    assert fields[1] == [b"8cede1aabbcc"] and fields[4] == [b"a=1", b"b=2"]


def test_stat_rides_in_payloads_not_field_one():
    # Access parses every device->console message as base.proto Message { meta=1; payloads=2 }, so a
    # DeviceStat (which starts at field 1) must ride wrapped in payloads (field 2), never bare.
    inner = pb.device_stat("8cede1aabbcc", "UA-Hub-Door-Mini", "Hub", ["a=1"])
    envelope = pb.decode(pb.rpc_message({}, inner))
    assert 1 not in envelope  # no meta
    assert envelope[2] == [inner]


def test_io_action_changes_carries_actions_and_power_event():
    power = (pb.power_event_info("power_budget_mw", value=22000), pb.power_event_info("power_d1_ocp", status=False))
    body = pb.decode(pb.io_action_changes({"output_d1_lock_relay": "off"}, power))
    assert pb.decode(body[1][0]) == {1: [b"output_d1_lock_relay"], 2: [b"off"]}
    budget, ocp = (pb.decode(p) for p in body[2])
    assert budget == {1: [b"power_budget_mw"], 3: [22000]}
    assert ocp == {1: [b"power_d1_ocp"], 2: [0]}


def test_wiring_status_bitmap():
    assert pb.decode(pb.wiring_status_bitmap(2304)) == {1: [2304]}


def test_update_revision_reads_large_int64():
    assert pb.update_v2_revision(pb.encode([(1, 1797253891877046758), (6, "https://x/db")])) == 1797253891877046758


def test_update_v2_decodes_revision_db_url_and_token():
    body = pb.encode([(1, 1797253891877046758),
                      (6, "https://192.0.2.1:12443/device/provision/full_42.db"), (7, "tok-secret")])
    update = pb.update_v2(body)
    assert update.revision == 1797253891877046758
    assert update.db_url == "https://192.0.2.1:12443/device/provision/full_42.db"
    assert update.access_token == "tok-secret"


def test_success_ack_envelope_carries_meta_and_raw_success_payload():
    # The /config/update ACK is a base.Message with four meta keys and the raw bytes "success" in payloads,
    # not a nested protobuf; code="0" is what Access's IsSuccess requires to flip to managed_connected.
    meta, payload = pb.parse_rpc_message(
        pb.rpc_message({"path": "/config/update", "requestId": "ab12x", "code": "0", "error": "none"}, b"success"))
    assert meta == {"path": "/config/update", "requestId": "ab12x", "code": "0", "error": "none"}
    assert payload == b"success"
