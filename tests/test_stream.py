import asyncio
import shutil
import struct
import time

import pytest

from g6emu.stream import (
    AUDIO,
    CHANNELS,
    OUT_HEADER,
    SCRIPT,
    VIDEO,
    Channel,
    FlvRewriter,
    Source,
    StreamManager,
    build_tag,
    parse_destination,
)


def plain_flv(tags):
    out = b"FLV\x01\x05\x00\x00\x00\x09" + b"\x00\x00\x00\x00"
    for tag_type, payload, ts in tags:
        size = len(payload)
        out += bytes([tag_type, size >> 16, size >> 8 & 0xFF, size & 0xFF, ts >> 16 & 0xFF, ts >> 8 & 0xFF,
                      ts & 0xFF, ts >> 24, 0, 0, 0]) + payload + struct.pack(">I", 11 + size)
    return out


def parse_out(data):
    assert data.startswith(OUT_HEADER)
    pos, tags = len(OUT_HEADER), []
    while pos < len(data):
        tag_type, size = data[pos], int.from_bytes(data[pos + 1:pos + 4], "big")
        if pos + 31 + size > len(data):  # a tag cut off by the end of a capture
            break
        payload = data[pos + 11:pos + 11 + size]
        prev = struct.unpack(">I", data[pos + 11 + size:pos + 15 + size])[0]
        rate, _cts, dts = struct.unpack(">IIq", data[pos + 15 + size:pos + 31 + size])
        tags.append((tag_type, payload, prev, rate, dts))
        pos += 31 + size
    return tags


def test_rewriter_converts_to_protect_dialect():
    meta = b"\x02\x00\x0aonMetaData\x08\x00\x00\x00\x01\x00\x0astreamName\x02\x00\x03old\x00\x00\x09"
    sei, idr = b"\x00\x00\x00\x02\x06\x05", b"\x00\x00\x00\x02\x65\x88"
    src = plain_flv([(SCRIPT, meta, 0), (VIDEO, b"\x17\x01\x00\x00\x00" + sei + idr, 40),
                     (AUDIO, b"\xaf\x01aud", 40)])
    channel = Channel("video4", ordinal=4, stream_id=16, width=3264, height=2448, fps=3, package=True)
    rw = FlvRewriter("s3cretName", channel, now=lambda: 1000.0)
    out = b"".join(rw.feed(src[i:i + 7]) for i in range(0, len(src), 7))  # arbitrary chunking
    tags = parse_out(out)
    kinds = [t[0] for t in tags]
    assert kinds == [SCRIPT, SCRIPT, VIDEO, AUDIO]  # metadata, clock sync, video, audio
    assert b"onClockSync" in tags[1][1]
    meta = tags[0][1]
    assert b"streamName\x02\x00\x0as3cretName" in meta and b"old" not in meta
    assert b"channelId\x00" + struct.pack(">d", 4.0) in meta and b"streamId\x00" + struct.pack(">d", 16.0) in meta
    _, payload, prev, rate, dts = tags[2]
    assert payload == b"\x17\x01\x00\x00\x00" + idr  # SEI stripped
    assert prev == 11 + len(payload) and rate == 90000 and dts == 40 * 90
    assert tags[3][3:] == (16000, 40 * 16)


def test_package_camera_channel():
    cfg = {"name": "video1.0", "streamOrdinal": 4, "streamId": 16, "width": 3264, "height": 2448, "fps": 3}
    channel = Channel.from_config("video4", cfg)
    assert channel.package and channel.ordinal == 4 and "video4" in CHANNELS
    source = Source("rtsp://192.0.2.10/main", sub="rtsp://192.0.2.10/sub", package="rtsp://192.0.2.10/pkg")
    assert source.url_for(channel) == "rtsp://192.0.2.10/pkg"
    assert source.url_for(Channel.from_config("video3", {"streamOrdinal": 2})) == "rtsp://192.0.2.10/sub"
    assert Source("rtsp://192.0.2.10/main").url_for(channel) == "rtsp://192.0.2.10/main"
    assert source.snapshot_feed(package=True).url == "rtsp://192.0.2.10/pkg"


def test_black_package_source_is_generated_not_transcoded():
    # Our target config: main camera = Dahua RTSP, package camera = a generated black screen, so the
    # package channel never opens a second RTSP connection nor decodes a live feed.
    channel = Channel.from_config("video4", {"name": "video1.0", "streamOrdinal": 4, "width": 1920, "height": 1080, "fps": 3})
    assert channel.package
    source = Source("rtsp://192.0.2.10/main", package="black")
    cmd = source.ffmpeg_cmd(channel)
    assert "color=c=black:size=1920x1080:rate=3" in cmd and "-re" in cmd  # generated, no RTSP input
    assert "rtsp://192.0.2.10/main" not in cmd  # the Dahua feed is not touched for the package camera
    assert "copy" not in source.video_args(channel)  # a raw source must be encoded
    snap = source.snapshot_cmd(640, 480, package=True)
    assert "color=c=black:size=640x480:rate=1" in snap and "rtsp" not in " ".join(snap)
    # The main camera still streams from Dahua and is encoded to whatever Protect asked for.
    main_ch = Channel.from_config("video1", {"streamOrdinal": 0, "width": 1920, "height": 1080, "fps": 30})
    assert source.feed_for(main_ch).url == "rtsp://192.0.2.10/main" and "pipe:0" in source.ffmpeg_cmd(main_ch)


def test_letterbox_pads_rtsp_into_portrait_frame():
    # A 16:9 Dahua feed fit into the G6 Entry's 3:4 portrait frame: scale to fit, pad with black bars.
    main = Channel.from_config("video1", {"streamOrdinal": 0, "width": 1920, "height": 2560, "fps": 30, "type": "h265"})
    source = Source("rtsp://192.0.2.10/main", package="black", letterbox=True)
    vf = source.letterbox_vf(main)
    assert vf and "scale=1920:2560:force_original_aspect_ratio=decrease" in vf[1] and "pad=1920:2560" in vf[1]
    assert "-vf" in source.video_args(main)  # the pad rides on the (already-present) HEVC re-encode
    # A generated source already matches the frame, so it is never letterboxed.
    pkg = Channel.from_config("video4", {"name": "video1.0", "streamOrdinal": 4, "width": 3264, "height": 2448, "fps": 3})
    assert source.letterbox_vf(pkg) == [] and "-vf" not in source.video_args(pkg)
    # Without the flag, an H.264 channel still copies (no forced encode).
    assert "copy" in Source("rtsp://192.0.2.10/main").video_args(
        Channel.from_config("video1", {"streamOrdinal": 0, "width": 1920, "height": 2560, "fps": 30}))


def test_build_tag_trailer():
    tag = build_tag(VIDEO, b"x", 1000)
    assert len(tag) == 11 + 1 + 4 + 16 and struct.unpack(">IIq", tag[-16:]) == (90000, 0, 90000)


def test_parse_destination():
    assert parse_destination("tcp://192.0.2.1:7550?retryInterval=1&connectTimeout=5") == ("192.0.2.1", 7550)
    assert parse_destination("file:///dev/null") is None
    assert parse_destination("tcp://127.0.0.1:7448") is None
    assert parse_destination("tcp://127.0.0.1:7449") is None


async def _push_test_pattern(codec="h264"):
    received = bytearray()
    got_enough = asyncio.Event()

    async def protect(reader, writer):
        while chunk := await reader.read(65536):
            received.extend(chunk)
            if len(received) > 20000:
                got_enough.set()
                break
        writer.close()

    server = await asyncio.start_server(protect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    manager = StreamManager(Source("test"))
    video = {"video1": {"width": 320, "height": 240, "type": codec, "avSerializer": {
        "destinations": [f"tcp://127.0.0.1:{port}?retryInterval=1"], "parameters": {"streamName": "abc"}}}}
    await manager.apply(video)
    try:
        await asyncio.wait_for(got_enough.wait(), 20)
    finally:
        await manager.stop_all()
        server.close()
    assert bytes(received).startswith(OUT_HEADER)
    assert b"onMetaData" in received and b"onClockSync" in received and b"abc" in received
    tags = parse_out(bytes(received))
    video_first_bytes = {body[0] for kind, body, *_ in tags if kind == VIDEO}
    # H.264: legacy AVC tags (0x17/0x27); H.265: UniFi codec id 8 config (0x68) and frames (0x18/0x28)
    assert video_first_bytes <= ({0x17, 0x27} if codec == "h264" else {0x68, 0x18, 0x28})
    if codec == "h265":
        assert 0x68 in video_first_bytes
        return
    jpeg = await manager.snapshot(160, 120)
    assert jpeg and jpeg[:2] == b"\xff\xd8"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("codec", ["h264", "h265"])
def test_test_pattern_reaches_a_fake_protect(codec):
    asyncio.run(_push_test_pattern(codec))


def test_snapshot_serves_a_fresh_decoded_frame_without_ffmpeg(monkeypatch):
    import asyncio

    from g6emu.stream import Source, StreamManager

    manager = StreamManager(Source(main="rtsp://192.0.2.10/main"))
    manager.latest = (b"\xff\xd8fresh", time.monotonic())

    async def no_ffmpeg(*_a, **_k):
        raise AssertionError("must not open the RTSP feed for a fresh frame")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_ffmpeg)
    assert asyncio.run(manager.snapshot()) == b"\xff\xd8fresh"


def test_repeated_stream_request_reconnects(monkeypatch):
    """Protect re-sends the same avSerializer when it lost the stream; it waits for a new connection."""
    from g6emu import stream as stream_mod

    started, stopped = [], []

    class FakePusher:
        def __init__(self, source, channel, stream_name, dest):
            self.dest, self.stream_name = dest, stream_name

        def start(self):
            self.started_at = time.monotonic()
            started.append(self.stream_name)

        async def stop(self):
            stopped.append(self.stream_name)

    monkeypatch.setattr(stream_mod, "StreamPusher", FakePusher)
    manager = StreamManager(Source("rtsp://192.0.2.10/main"))
    video = {"video1": {"width": 1920, "height": 1080, "type": "h264", "avSerializer": {
        "destinations": ["tcp://192.0.2.1:7550?retryInterval=1"], "parameters": {"streamName": "abc"}}}}

    async def scenario():
        await manager.apply(video)
        await manager.apply(video)  # Protect repeating itself while the stream starts: keep it
        assert started == ["abc"] and stopped == []
        manager.pushers["video1"].started_at = time.monotonic() - stream_mod.REREQUEST_GRACE_S - 1
        await manager.apply(video)  # later, it has really lost the stream: reconnect

    asyncio.run(scenario())
    assert started == ["abc", "abc"] and stopped == ["abc"]


def test_ffmpeg_errors_never_log_the_camera_password():
    from g6emu.stream import redact

    err = "Error opening input file rtsp://admin:s3cret@192.0.2.20:554/cam/realmonitor?channel=1&subtype=0."
    assert "s3cret" not in redact(err) and "rtsp://***@192.0.2.20:554/cam" in redact(err)


class _Pipe:
    """A pipe that hands out the given chunks one read at a time, then EOF."""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def read(self, _n=-1):
        return self.chunks.pop(0) if self.chunks else b""


class _FakeFfmpeg:
    """A feed ffmpeg: writes the given chunks to stdout, then exits with the given stderr."""

    def __init__(self, chunks, err=b""):
        self.stdout, self.stderr = _Pipe(chunks), _Pipe([err])
        self.returncode = 0

    def terminate(self):
        pass

    kill = terminate

    async def communicate(self):
        return b"", b""


def _fake_spawn(monkeypatch, procs):
    spawned = []

    async def spawn(*cmd, **_kw):
        spawned.append(cmd)
        return procs.pop(0)()  # built here, inside the running loop

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return spawned


def _ts(pid: int, payload: bytes = b"", *, keyframe: bool = False, start: bool = False) -> bytes:
    """One 188-byte MPEG-TS packet; a keyframe carries the random-access flag in its adaptation field."""
    head = bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 0xFF])
    if keyframe:
        body = bytes([7, 0x40]) + b"\xff" * 6 + payload
        return head + bytes([0x30]) + body.ljust(184, b"\xff")
    return head + bytes([0x10]) + payload.ljust(184, b"\xff")


# PAT: program 1 -> PMT on PID 0x1000; PMT: H.264 on 0x100, AAC (ADTS) on 0x101. CRCs are not checked.
PAT = _ts(0, bytes([0, 0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0x00]) + b"\0" * 4, start=True)
PMT = _ts(0x1000, bytes([0, 0x02, 0xB0, 23, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0,
                         0x1B, 0xE1, 0x00, 0xF0, 0, 0x0F, 0xE1, 0x01, 0xF0, 0]) + b"\0" * 4, start=True)
AUDIO_KEY = _ts(0x101, keyframe=True, start=True)  # ffmpeg flags audio as random access too
TS_VIDEO = _ts(0x100, b"p-frame", start=True)
VIDEO_KEY = _ts(0x100, b"keyframe", keyframe=True, start=True)


def test_feed_opens_one_connection_and_readers_join_at_a_video_keyframe(monkeypatch):
    from g6emu.stream import Feed

    chunks = [PAT + PMT + TS_VIDEO + AUDIO_KEY, VIDEO_KEY[:100], VIDEO_KEY[100:] + TS_VIDEO]
    spawned = _fake_spawn(monkeypatch, [lambda: _FakeFfmpeg(chunks)])

    async def scenario():
        feed = Feed("rtsp://192.0.2.10/sub")
        a, b = feed.subscribe(), feed.subscribe()
        await feed.task
        return [a.get_nowait() for _ in range(a.qsize())], [b.get_nowait() for _ in range(b.qsize())]

    got_a, got_b = asyncio.run(scenario())
    assert len(spawned) == 1 and "rtsp://192.0.2.10/sub" in spawned[0]
    # Nothing before the video keyframe (not even the audio "keyframe"); then PAT+PMT, the keyframe, the rest.
    assert got_a == got_b == [PAT + PMT + VIDEO_KEY + TS_VIDEO, None]


def test_a_busy_camera_makes_the_feed_wait(monkeypatch):
    """A 503 from the camera delays the next connection, so readers stop hammering it."""
    from g6emu import stream as stream_mod
    from g6emu.stream import Feed

    _fake_spawn(monkeypatch, [lambda: _FakeFfmpeg([], err=b"method OPTIONS failed: 503 Service Unavailable")])

    async def scenario():
        feed = Feed("rtsp://192.0.2.10/main")
        queue = feed.subscribe()
        await feed.task
        return feed, queue.get_nowait()

    feed, end = asyncio.run(scenario())
    assert end is None and feed.busy_until > time.monotonic() + stream_mod.SOURCE_BUSY_COOLDOWN_S - 5


def test_a_reader_that_falls_behind_is_cut_off(monkeypatch):
    from g6emu import stream as stream_mod
    from g6emu.stream import Feed

    monkeypatch.setattr(stream_mod, "FEED_QUEUE_CHUNKS", 2)
    _fake_spawn(monkeypatch, [lambda: _FakeFfmpeg([PAT + PMT + VIDEO_KEY, TS_VIDEO, TS_VIDEO])])

    async def scenario():
        feed = Feed("rtsp://192.0.2.10/main")
        queue = feed.subscribe()
        await feed.task
        return [queue.get_nowait() for _ in range(queue.qsize())]

    assert asyncio.run(scenario()) == [None]  # dropped when its queue overflowed, told to restart


def test_low_channel_is_scaled_to_the_reported_size():
    """Protect expects video3 at the size we report (640x360, ~0.3 Mb/s), not the camera's 720p sub stream."""
    source = Source("rtsp://192.0.2.10/main", sub="rtsp://192.0.2.10/sub")
    low = Channel.from_config("video3", {"streamOrdinal": 2, "width": 640, "height": 360, "fps": 30})
    medium = Channel.from_config("video2", {"streamOrdinal": 1, "width": 1280, "height": 720, "fps": 30})
    args = source.video_args(low)
    assert "scale=640:360" in args and "300k" in args and "copy" not in args
    assert "copy" in source.video_args(medium)
    assert source.feed_for(low) is source.feed_for(medium)  # both read the one sub-stream connection


def test_stop_ffmpeg_returns_even_when_the_process_floods_stdout_and_ignores_sigterm():
    """A stuck stop would block the control link, which awaits stream changes."""
    import sys

    from g6emu.stream import stop_ffmpeg

    script = "import signal,sys\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nwhile True: sys.stdout.write('x'*65536)"

    async def scenario():
        proc = await asyncio.create_subprocess_exec(sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        await proc.stdout.read(10)
        await asyncio.sleep(0.3)  # let the pipe fill up
        await asyncio.wait_for(stop_ffmpeg(proc, grace_s=0.5), 5)
        assert proc.returncode is not None

    asyncio.run(scenario())


def test_low_channel_scales_and_encodes_on_the_gpu_when_the_host_has_va_api():
    source = Source("rtsp://192.0.2.10/main", sub="rtsp://192.0.2.10/sub", vaapi=True)
    low = Channel.from_config("video3", {"streamOrdinal": 2, "width": 640, "height": 360, "fps": 30})
    medium = Channel.from_config("video2", {"streamOrdinal": 1, "width": 1280, "height": 720, "fps": 30})
    cmd = source.ffmpeg_cmd(low)
    assert "-hwaccel" in cmd and "h264_vaapi" in cmd and "300k" in cmd
    assert any("scale_vaapi=w=640:h=360" in arg for arg in cmd)
    assert "-hwaccel" not in source.ffmpeg_cmd(medium) and "copy" in source.video_args(medium)  # copies stay copies


def test_a_padded_low_channel_stays_on_the_cpu():
    source = Source("rtsp://192.0.2.10/main", vaapi=True, letterbox=True)
    low = Channel.from_config("video3", {"streamOrdinal": 2, "width": 480, "height": 640, "fps": 30})
    cmd = source.ffmpeg_cmd(low)
    assert "-hwaccel" not in cmd and "libx264" in cmd


def test_no_render_node_means_no_va_api(monkeypatch):
    from g6emu import stream

    stream.vaapi_available.cache_clear()
    monkeypatch.setattr(stream.os.path, "exists", lambda _path: False)
    try:
        assert stream.vaapi_available() is False
    finally:
        stream.vaapi_available.cache_clear()
