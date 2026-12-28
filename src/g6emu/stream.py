"""Push a video source to Protect the way a UniFi camera does ("extendedFlv" over TCP).

ffmpeg turns the source (an RTSP camera, or a test pattern) into plain FLV on stdout; FlvRewriter
turns that into Protect's dialect, and StreamPusher writes it to the destination that Protect names
in ChangeVideoSettings (`tcp://<console>:7550?...`).

Protect's dialect, from Keystone's aiport_flv.py (Apache-2.0) and reolink-unifi-protect's
clock_sync.py / hevc_flv.py (MIT):
- FLV header flags byte = 7;
- every tag is followed by its usual 4-byte previous-tag size and a 16-byte trailer
  (clock rate u32, composition offset u32, decode timestamp u64 in that clock);
- onMetaData is the AMF0 object a real camera sends (streamName, channelId, streamId, ...):
  Protect files each stream as <MAC>_<channelId>;
- H.264 uses legacy FLV AVC tags, one SPS/PPS per sequence header and no SEI/AUD units;
- an onClockSync script tag every few seconds ties stream time to wall-clock time.

Each RTSP URL is opened once (a Feed) and shared: every channel, the detector and snapshots read
that one connection through their own ffmpeg, so a camera with a small connection limit is never
asked for the same stream twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DigestAuthMiddleware

from .avc import AVC_CODEC_ID, normalize_avc_sequence_header, strip_avc_aux_nalus
from .hevc import transform_video

LOG = logging.getLogger(__name__)

AUDIO, VIDEO, SCRIPT = 0x08, 0x09, 0x12
AUDIO_RATE = 16_000  # real UniFi cameras send AAC-LC 16 kHz mono, whatever withOpus says (pyunifiwire SPEC 3.4)
CLOCKRATE = {VIDEO: 90_000, AUDIO: AUDIO_RATE, SCRIPT: 1_000}
CLOCK_SYNC_INTERVAL_S = 5.0
_TRAILER = struct.Struct(">IIq")
# H.264 channels Protect may request. video1-3 come from the main (doorbell) sensor; video4 from the
# second, downward-facing package camera. mjpg1/mjpg2 are file:// snapshot sinks and never streamed.
CHANNELS = ("video1", "video2", "video3", "video4")
# A real camera's idle destinations: its on-board buffers for the main sensor and the package camera.
CAMERA_BUFFERS = {("127.0.0.1", 7448), ("127.0.0.1", 7449)}
X264 = ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-pix_fmt", "yuv420p", "-bf", "0"]
# A synthetic source (the "black"/"test" screen) is trivial to encode: use the fastest preset so a
# full-resolution package channel costs almost nothing instead of grinding x264 over blank frames.
X264_SYNTHETIC = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
                  "-pix_fmt", "yuv420p", "-bf", "0"]
# H.265 encoders: macOS has a hardware one; libx265 works anywhere but costs CPU.
HEVC_ENCODERS = {
    "hevc_videotoolbox": ["-c:v", "hevc_videotoolbox", "-realtime", "1", "-allow_sw", "1", "-b:v", "4M",
                          "-pix_fmt", "yuv420p", "-bf", "0"],
    "libx265": ["-c:v", "libx265", "-preset", "ultrafast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
                "-x265-params", "bframes=0:repeat-headers=1:log-level=error"],
}
DEFAULT_HEVC_ENCODER = "hevc_videotoolbox" if sys.platform == "darwin" else "libx265"


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


VAAPI_DEVICE = "/dev/dri/renderD128"
# Decode on the GPU through VA-API. A stream the GPU can't decode falls back to software frames, which
# vaapi_scale() uploads, so the same filter chain works either way. Cameras often send H.264 Baseline,
# which ffmpeg won't hand to the GPU unless told to (it decodes Dahua's bit for bit like the CPU does).
VAAPI_INPUT = ["-init_hw_device", f"vaapi=va:{VAAPI_DEVICE}", "-filter_hw_device", "va",
               "-hwaccel", "vaapi", "-hwaccel_device", "va", "-hwaccel_output_format", "vaapi",
               "-hwaccel_flags", "+allow_profile_mismatch"]
H264_VAAPI = ["-c:v", "h264_vaapi", "-bf", "0"]


def vaapi_scale(width: int, height: int) -> str:
    """A filter that scales on the GPU, whether the decoder handed over GPU or software frames."""
    return f"format=nv12|vaapi,hwupload,scale_vaapi=w={width}:h={height}:format=nv12"


@functools.cache
def vaapi_available() -> bool:
    """Whether this host can scale and encode H.264 on the GPU: an Intel (or AMD) GPU, its VA-API
    driver and an ffmpeg built with VA-API. Checked once by encoding one frame."""
    if not os.path.exists(VAAPI_DEVICE):
        return False
    cmd = [_ffmpeg(), "-nostdin", "-loglevel", "error", *VAAPI_INPUT[:4], "-f", "lavfi",
           "-i", "color=c=black:size=320x240", "-frames:v", "1", "-vf", vaapi_scale(160, 120),
           *H264_VAAPI, "-f", "null", "-"]
    try:
        ok = subprocess.run(cmd, check=False, capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    LOG.info("Video on the GPU (VA-API): %s", "yes" if ok else f"no, {VAAPI_DEVICE} is there but unusable")
    return ok


def _amf_key(name: str) -> bytes:
    raw = name.encode()
    return struct.pack(">H", len(raw)) + raw


def _amf_value(value: object) -> bytes:
    if isinstance(value, bool):
        return b"\x01" + bytes([value])
    if isinstance(value, int | float):
        return b"\x00" + struct.pack(">d", float(value))
    raw = str(value).encode()
    return b"\x02" + struct.pack(">H", len(raw)) + raw


def amf_object(fields: dict[str, object]) -> bytes:
    return b"\x03" + b"".join(_amf_key(k) + _amf_value(v) for k, v in fields.items()) + b"\x00\x00\x09"


def script_payload(name: str, fields: dict[str, object]) -> bytes:
    return _amf_value(name) + amf_object(fields)


@dataclass(frozen=True)
class Channel:
    """One video channel as the camera's ChangeVideoSettings describes it."""

    name: str  # video1..video4
    ordinal: int  # streamOrdinal: Protect files the stream as <MAC>_<ordinal> (onMetaData channelId)
    stream_id: int  # 1, 2, 4 for the main sensor, 16 for the package camera
    width: int
    height: int
    fps: int
    package: bool  # from the second sensor ("video1.0"); it still carries the doorbell's audio
    codec: str = "h264"  # what Protect asked for in the channel's "type": h264 or h265

    @classmethod
    def from_config(cls, name: str, cfg: dict) -> Channel:
        ordinal = int(cfg.get("streamOrdinal", CHANNELS.index(name)))
        return cls(name=name, ordinal=ordinal, stream_id=int(cfg.get("streamId", 1 << ordinal)), width=int(cfg.get("width") or 1280), height=int(cfg.get("height") or 720),
                   fps=int(cfg.get("fps") or 25), package=str(cfg.get("name", "")).startswith("video1."),
                   codec="h265" if cfg.get("type") == "h265" else "h264")


def camera_metadata(stream_name: str, channel: Channel) -> bytes:
    """onMetaData as a real camera announces it. Without channelId, Protect cannot tell the channels
    apart and keeps re-requesting all but one (reolink-unifi-protect hevc_flv.replace_metadata)."""
    return script_payload("onMetaData", {
        "audioBandwidth": 32000.0,
        "audioChannels": 1.0,
        "audioFrequency": float(AUDIO_RATE),
        "channelId": float(channel.ordinal),
        "extendedFormat": True,
        "hasAudio": True,
        "hasVideo": True,
        "streamId": float(channel.stream_id),
        "streamName": stream_name,
    })


def build_tag(tag_type: int, payload: bytes, ts_ms: int) -> bytes:
    ts = max(0, ts_ms) & 0xFFFFFFFF
    size = len(payload)
    header = bytes([tag_type, size >> 16 & 0xFF, size >> 8 & 0xFF, size & 0xFF,
                    ts >> 16 & 0xFF, ts >> 8 & 0xFF, ts & 0xFF, ts >> 24 & 0xFF, 0, 0, 0])
    rate = CLOCKRATE.get(tag_type, 1000)
    return header + payload + struct.pack(">I", 11 + size) + _TRAILER.pack(rate, 0, ts * rate // 1000)


def clock_sync_tag(stream_ms: int, wall_ms: float) -> bytes:
    payload = script_payload("onClockSync", {"streamClock": float(stream_ms), "streamClockBase": 0.0,
                                             "wallClock": float(wall_ms)})
    return build_tag(SCRIPT, payload, stream_ms)


OUT_HEADER = b"FLV\x01\x07\x00\x00\x00\x09" + b"\x00\x00\x00\x00"


class FlvRewriter:
    """Incremental FLV -> Protect extendedFlv converter (stream framing follows Keystone's AI Port)."""

    def __init__(self, stream_name: str, channel: Channel, now: Callable[[], float] = time.time) -> None:
        self.stream_name = stream_name
        self.channel = channel
        self.now = now
        self.buf = bytearray()
        self.header_done = False
        self.last_sync: float | None = None
        self.nal_length_size = 4
        self.hevc_state: dict[str, bool] = {}
        self.clock: tuple[int, float] | None = None  # latest (stream ts ms, wall ms), dates smart detections

    def _video_bodies(self, payload: bytes) -> list[bytes]:
        """Protect's framing of one ffmpeg video tag: zero, one or two tag bodies."""
        if payload and payload[0] & 0x80:  # Enhanced-RTMP HEVC -> UniFi codec id 8
            return transform_video(payload, self.hevc_state)
        # H.264: single SPS/PPS sequence headers and no SEI/AUD units, which Protect's live view chokes on.
        if len(payload) >= 2 and payload[0] == 0x17 and payload[1] == 0x00:
            if len(payload) >= 10 and payload[5] == 0x01:
                self.nal_length_size = (payload[9] & 0x03) + 1
            return [normalize_avc_sequence_header(payload)]
        cleaned = strip_avc_aux_nalus(payload, nal_length_size=self.nal_length_size)
        return [] if cleaned is None else [cleaned]

    def feed(self, data: bytes) -> bytes:
        self.buf += data
        out = bytearray()
        if not self.header_done:
            if len(self.buf) < 13:
                return b""
            if self.buf[:3] != b"FLV":
                raise ValueError("source is not FLV")
            del self.buf[:13]  # 9-byte header + PreviousTagSize0
            out += OUT_HEADER
            self.header_done = True
        while len(self.buf) >= 15:
            tag_type = self.buf[0]
            size = int.from_bytes(self.buf[1:4], "big")
            if len(self.buf) < 11 + size + 4:
                break
            ts = int.from_bytes(self.buf[4:7], "big") | self.buf[7] << 24
            payload = bytes(self.buf[11:11 + size])
            del self.buf[:11 + size + 4]
            if tag_type == SCRIPT:
                if b"onMetaData" not in payload:
                    continue
                bodies = [camera_metadata(self.stream_name, self.channel)]
            elif tag_type == VIDEO:
                bodies = self._video_bodies(payload)
                if not bodies:
                    continue
            elif tag_type == AUDIO:
                bodies = [payload]
            else:
                continue
            now = self.now()
            # Like a real camera: onMetaData first, then a clock sync ahead of the media it dates.
            if tag_type != SCRIPT and (self.last_sync is None or now - self.last_sync >= CLOCK_SYNC_INTERVAL_S):
                out += clock_sync_tag(ts, now * 1000)
                self.last_sync = now
            if tag_type == VIDEO:
                self.clock = (ts, now * 1000)
            for body in bodies:
                out += build_tag(tag_type, body, ts)
        return bytes(out)


SYNTHETIC = ("test", "black")  # ffmpeg-generated sources (no RTSP connection, no decoding of a live feed)


def _synthetic_lavfi(kind: str, width: int, height: int, fps: int, package: bool) -> tuple[str, str]:
    """lavfi (video, audio) input specs for a generated source.

    "black" is a static black frame with silent audio: encoding it is near-free, so it's the cheap
    choice for a channel we don't need real video on (e.g. the package camera). "test" is a moving
    pattern with a tone, useful to tell the two emulated cameras apart on screen.
    """
    if kind == "black":
        return (f"color=c=black:size={width}x{height}:rate={fps}",
                f"anullsrc=sample_rate={AUDIO_RATE}:channel_layout=mono")
    pattern = "smptehdbars" if package else "testsrc2"
    return f"{pattern}=size={width}x{height}:rate={fps}", f"sine=frequency=440:sample_rate={AUDIO_RATE}"


@dataclass
class Source:
    """Where the pictures come from: an RTSP URL, or a synthetic source ("test" pattern, "black" screen).

    The main sensor feeds video1-3 (`sub`, if given, feeds video2/3); `package` feeds the package
    camera (video4) and falls back to `main`.
    """

    main: str
    sub: str | None = None  # optional lower-resolution stream (e.g. Dahua subtype=1) for video2/3
    package: str | None = None  # e.g. a second Dahua channel pointing down at the doorstep
    transcode: bool = False  # re-encode to H.264 (needed when the camera sends H.265)
    hevc_encoder: str = DEFAULT_HEVC_ENCODER  # used when Protect asks a channel for H.265
    snapshot_url: str | None = None  # optional HTTP JPEG endpoint (e.g. Dahua snapshot.cgi); avoids
    # opening an extra RTSP connection per thumbnail, which the camera's connection limit can refuse
    letterbox: bool = False  # fit an RTSP feed into the channel's aspect with black bars (e.g. a 16:9
    # camera into the G6 Entry's 3:4 portrait frame); forces a re-encode on the affected channels
    vaapi: bool = False  # scale and encode the low channel, and decode detection frames, on the GPU
    feeds: Feeds = field(default_factory=lambda: Feeds(), compare=False, repr=False)  # one connection per URL

    def url_for(self, channel: Channel) -> str:
        if channel.package:
            return self.package or self.main
        return self.sub if channel.ordinal > 0 and self.sub else self.main

    def feed_for(self, channel: Channel) -> Feed | None:
        """The shared RTSP connection a channel reads, or None for a generated source."""
        url = self.url_for(channel)
        return None if url in SYNTHETIC else self.feeds.get(url)

    def input_args(self, channel: Channel) -> list[str]:
        url = self.url_for(channel)
        if url not in SYNTHETIC:
            return [*VAAPI_INPUT, *FEED_INPUT] if self._low_on_gpu(channel) else FEED_INPUT
        video, audio = _synthetic_lavfi(url, channel.width, channel.height, channel.fps, channel.package)
        return ["-re", "-f", "lavfi", "-i", video, "-f", "lavfi", "-i", audio]

    def codec_args(self, channel: Channel) -> list[str]:
        audio = ["-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "1", "-b:a", "32k"]
        if self.url_for(channel) in SYNTHETIC:  # separate generated audio track rides on input 1
            return ["-map", "0:v", "-map", "1:a", *self.video_args(channel), *audio]
        return ["-map", "0:v:0", "-map", "0:a:0?", *self.video_args(channel), *audio]

    def letterbox_vf(self, channel: Channel) -> list[str]:
        """Scale an RTSP feed to fit the channel's frame, then pad to it with black bars (keeps aspect)."""
        if not self.letterbox or self.url_for(channel) in SYNTHETIC:
            return []
        w, h = channel.width, channel.height
        return ["-vf", (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black")]

    def _is_low(self, channel: Channel) -> bool:
        return channel.ordinal == LOW_ORDINAL and not channel.package and self.url_for(channel) not in SYNTHETIC

    def _low_on_gpu(self, channel: Channel) -> bool:
        """The low channel is the one we always re-encode; the GPU takes it unless it must be padded."""
        return self.vaapi and self._is_low(channel) and channel.codec == "h264" and not self.letterbox_vf(channel)

    def video_args(self, channel: Channel) -> list[str]:
        gop = ["-g", str(2 * channel.fps)]
        if self._low_on_gpu(channel):
            return ["-vf", vaapi_scale(channel.width, channel.height), *H264_VAAPI, *LOW_BITRATE, *gop,
                    "-tag:v", str(AVC_CODEC_ID)]
        vf = self.letterbox_vf(channel)  # padding can only be applied while re-encoding, never on a copy
        synthetic = self.url_for(channel) in SYNTHETIC
        low = self._is_low(channel)
        if low and not vf:
            vf = ["-vf", f"scale={channel.width}:{channel.height}"]
        rate = LOW_BITRATE if low else []
        if channel.codec == "h265":  # a real G6 Entry encodes what Protect asks for; so must we
            return [*vf, *HEVC_ENCODERS[self.hevc_encoder], *rate, *gop]
        if self.transcode or synthetic or vf:  # a raw, generated, scaled or padded source can't be copied
            return [*vf, *(X264_SYNTHETIC if synthetic else X264), *rate, *gop, "-tag:v", str(AVC_CODEC_ID)]
        return ["-c:v", "copy", "-tag:v", str(AVC_CODEC_ID)]

    def ffmpeg_cmd(self, channel: Channel) -> list[str]:
        return [_ffmpeg(), "-nostdin", "-loglevel", "error", *self.input_args(channel),
                *self.codec_args(channel), "-f", "flv", "-flvflags", "no_duration_filesize", "-"]

    def snapshot_cmd(self, width: int, height: int, *, package: bool = False) -> list[str]:
        url = (self.package or self.main) if package else self.main
        if url in SYNTHETIC:
            video, _ = _synthetic_lavfi(url, width, height, 1, package)
            src = ["-f", "lavfi", "-i", video]
        else:
            src = FEED_INPUT
        return [_ffmpeg(), "-nostdin", "-loglevel", "error", *src, "-frames:v", "1", "-f", "mjpeg", "-q:v", "4", "-"]

    def snapshot_feed(self, *, package: bool = False) -> Feed | None:
        url = (self.package or self.main) if package else self.main
        return None if url in SYNTHETIC else self.feeds.get(url)


async def _http_snapshot(url: str) -> bytes | None:
    """Fetch a JPEG from an HTTP snapshot endpoint (digest auth when the URL carries credentials).

    Credentials ride in the URL's userinfo (runtime only, never logged); logs name only the host.
    """
    parts = urlsplit(url)
    middlewares = ()
    if parts.username:
        middlewares = (DigestAuthMiddleware(parts.username, unquote(parts.password or "")),)
        netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
        url = parts._replace(netloc=netloc).geturl()
    try:
        async with (
            ClientSession(middlewares=middlewares, timeout=ClientTimeout(total=10)) as session,
            session.get(url) as resp,
        ):
            data = await resp.read()
    except (OSError, TimeoutError, ClientError) as exc:
        LOG.warning("HTTP snapshot from %s failed: %s", parts.hostname, exc)
        return None
    if resp.status == 200 and data[:2] == b"\xff\xd8":  # JPEG start-of-image marker
        return data
    LOG.warning("HTTP snapshot from %s -> HTTP %d (%d bytes, not a JPEG)", parts.hostname, resp.status, len(data))
    return None


def parse_destination(dest: str) -> tuple[str, int] | None:
    """`tcp://host:7550?retryInterval=1&connectTimeout=5` -> (host, port).

    None for anything that is not a Protect sink, including CAMERA_BUFFERS.
    """
    parts = urlsplit(dest)
    if parts.scheme != "tcp" or not parts.hostname or not parts.port:
        return None
    if (parts.hostname, parts.port) in CAMERA_BUFFERS:
        return None
    return parts.hostname, parts.port


# A camera at its RTSP connection limit answers 503 to everything until sessions free up; retrying at once
# keeps it full, so a feed refused that way waits this long before connecting again.
SOURCE_BUSY_COOLDOWN_S = 20.0
FEED_LINGER_S = 10.0  # keep a feed's connection this long after its last reader leaves, for quick restarts
FEED_QUEUE_CHUNKS = 256  # ~16 MB per reader; one that falls this far behind is cut off and restarts
# Each consumer ffmpeg reads its feed as MPEG-TS on stdin; it can join mid-stream and starts at a keyframe.
FEED_INPUT = ["-f", "mpegts", "-probesize", "500000", "-analyzeduration", "500000", "-i", "pipe:0"]
# video3, Protect's low-quality channel: scaled to the size we report, at about a real G6 Entry's bitrate.
LOW_ORDINAL = 2
LOW_BITRATE = ["-b:v", "300k", "-maxrate", "600k", "-bufsize", "1200k"]
_CREDENTIALS = re.compile(r"(\w+://)[^/@\s]+@")


def redact(text: str) -> str:
    """Hide user:password in any URL, e.g. in ffmpeg's error output, before it reaches the log."""
    return _CREDENTIALS.sub(r"\1***@", text)


def source_busy(error: str) -> bool:
    """Whether ffmpeg failed because the camera refused the connection with a 5xx (usually 503)."""
    return "5XX Server Error" in error or "503" in error


async def stop_ffmpeg(proc: asyncio.subprocess.Process, grace_s: float = 3.0) -> None:
    """End ffmpeg gracefully, so it sends the camera an RTSP TEARDOWN and the session is freed at once.

    A killed ffmpeg leaves the session open on the camera until it times out, and a camera with a small
    connection limit then refuses new ones. Its output is drained while it exits: asyncio reports a process
    as finished only once its pipes close, and a full, unread stdout pipe would never close.
    """
    if proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.communicate(), grace_s)
    except TimeoutError:
        proc.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.communicate(), grace_s)


TS_PACKET = 188


class TsJoiner:
    """Splits an MPEG-TS byte stream into whole packets and finds where a new reader can join.

    A reader that starts mid-GOP cannot be stream-copied: ffmpeg gives up probing before the next
    keyframe ("dimensions not set"). So a new reader starts at a packet that ffmpeg's muxer marks as a
    random access point (a video keyframe, carrying SPS/PPS), preceded by the latest PAT and PMT.
    """

    def __init__(self) -> None:
        self.rest = b""
        self.pat = b""
        self.pmt = b""
        self.pmt_pid = -1
        self.video_pid = -1

    def packets(self, data: bytes) -> tuple[bytes, list[bytes]]:
        """The whole packets in what has arrived so far: as one block, and one by one."""
        data = self.rest + data
        if (start := data.find(b"\x47")) > 0:  # resync on the sync byte
            data = data[start:]
        cut = len(data) - len(data) % TS_PACKET
        self.rest = data[cut:]
        packets = [data[i:i + TS_PACKET] for i in range(0, cut, TS_PACKET)]
        for pkt in packets:
            pid = (pkt[1] & 0x1F) << 8 | pkt[2]
            if pid == 0:
                self.pat = pkt
                payload = self._payload(pkt)
                if len(payload) > 12:  # pointer field, then the section; first program's PMT PID at +10
                    section = payload[1 + payload[0]:]
                    self.pmt_pid = (section[10] & 0x1F) << 8 | section[11]
            elif pid == self.pmt_pid:
                self.pmt = pkt
                self.video_pid = self._video_pid(self._payload(pkt))
        return data[:cut], packets

    @staticmethod
    def _payload(pkt: bytes) -> bytes:
        control = pkt[3] >> 4 & 3
        start = 4 + (1 + pkt[4] if control & 2 else 0)
        return pkt[start:] if control & 1 else b""

    @staticmethod
    def _video_pid(payload: bytes) -> int:
        """The PID of the first H.264/H.265 stream in a PMT section (ffmpeg marks audio as random access too)."""
        if not payload:
            return -1
        section = payload[1 + payload[0]:]
        end = min(len(section), 3 + ((section[1] & 0x0F) << 8 | section[2])) - 4  # minus the CRC
        i = 12 + ((section[10] & 0x0F) << 8 | section[11])
        while i + 5 <= end:
            if section[i] in (0x1B, 0x24):
                return (section[i + 1] & 0x1F) << 8 | section[i + 2]
            i += 5 + ((section[i + 3] & 0x0F) << 8 | section[i + 4])
        return -1

    def keyframe(self, pkt: bytes) -> bool:
        """A video packet that ffmpeg's muxer marked as a random access point."""
        pid = (pkt[1] & 0x1F) << 8 | pkt[2]
        return pid == self.video_pid and bool(pkt[3] & 0x20 and pkt[4] > 0 and pkt[5] & 0x40)


class Feed:
    """One RTSP connection to the camera, shared by every reader of that URL.

    ffmpeg copies the video (with SPS/PPS repeated on keyframes) and turns the audio into AAC, as
    MPEG-TS on stdout. A new reader waits for the next keyframe (TsJoiner), then gets every packet.
    The connection opens with the first reader and closes FEED_LINGER_S after the last one leaves. When it
    ends, every reader gets None and restarts, which opens it again (after a cooldown if the camera said 503).
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.readers: set[asyncio.Queue[bytes | None]] = set()
        self.joining: set[asyncio.Queue[bytes | None]] = set()  # waiting for the next keyframe
        self.task: asyncio.Task[None] | None = None
        self.busy_until = 0.0

    def cmd(self) -> list[str]:
        return [_ffmpeg(), "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp", "-timeout", "10000000",
                "-i", self.url, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy",
                "-bsf:v", "dump_extra=freq=keyframe", "-c:a", "aac", "-ar", str(AUDIO_RATE), "-ac", "1",
                "-b:a", "32k", "-f", "mpegts", "-"]

    def subscribe(self) -> asyncio.Queue[bytes | None]:
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=FEED_QUEUE_CHUNKS)
        self.readers.add(queue)
        self.joining.add(queue)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name="feed")
        return queue

    def unsubscribe(self, queue: asyncio.Queue[bytes | None]) -> None:
        self.readers.discard(queue)
        self.joining.discard(queue)

    def _split(self, joiner: TsJoiner, chunk: bytes) -> tuple[bytes, dict[asyncio.Queue[bytes | None], bytes]]:
        """This chunk's whole packets, and for each reader joining in it, its part from the keyframe on."""
        data, packets = joiner.packets(chunk)
        starts: dict[asyncio.Queue[bytes | None], bytes] = {}
        if self.joining:
            for i, pkt in enumerate(packets):
                if joiner.keyframe(pkt) and joiner.pat:
                    tail = joiner.pat + joiner.pmt + b"".join(packets[i:])
                    starts = dict.fromkeys(self.joining, tail)
                    self.joining.clear()
                    break
        return data, starts

    @staticmethod
    def _end(queue: asyncio.Queue[bytes | None]) -> None:
        """Tell a reader the feed is over: after what it has queued, or at once if its queue is full."""
        try:
            queue.put_nowait(None)
        except asyncio.QueueFull:
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)

    async def _run(self) -> None:
        if (wait := self.busy_until - time.monotonic()) > 0:
            await asyncio.sleep(wait)
        proc = await asyncio.create_subprocess_exec(*self.cmd(), stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE)
        LOG.info("Feed opened: %s", redact(self.url))
        idle_since: float | None = None
        try:
            assert proc.stdout is not None
            joiner = TsJoiner()
            while chunk := await proc.stdout.read(65536):
                data, starts = self._split(joiner, chunk)
                for queue in list(self.readers):
                    part = starts.get(queue, b"" if queue in self.joining else data)
                    if not part:
                        continue
                    try:
                        queue.put_nowait(part)
                    except asyncio.QueueFull:
                        LOG.warning("Feed reader fell behind; cutting it off")
                        self.readers.discard(queue)
                        self._end(queue)
                if self.readers:
                    idle_since = None
                elif idle_since is None:
                    idle_since = time.monotonic()
                elif time.monotonic() - idle_since > FEED_LINGER_S:
                    break
            else:
                err = (await proc.stderr.read()).decode(errors="replace").strip() if proc.stderr else ""
                LOG.warning("Feed %s ended: %s", redact(self.url), redact(err[-300:]) or "stream ended")
                if source_busy(err):
                    self.busy_until = time.monotonic() + SOURCE_BUSY_COOLDOWN_S
                    LOG.warning("The camera refused the connection (busy); waiting %.0f s", SOURCE_BUSY_COOLDOWN_S)
        finally:
            for queue in self.readers:
                self._end(queue)
            self.readers.clear()
            self.joining.clear()
            await stop_ffmpeg(proc)
            LOG.info("Feed closed: %s", redact(self.url))


class Feeds:
    """The shared feeds, one per RTSP URL."""

    def __init__(self) -> None:
        self.by_url: dict[str, Feed] = {}

    def get(self, url: str) -> Feed:
        return self.by_url.setdefault(url, Feed(url))


async def _pump(queue: asyncio.Queue[bytes | None], stdin: asyncio.StreamWriter) -> None:
    """Copy a feed into one reader's ffmpeg; closing its stdin when the feed ends makes it exit."""
    try:
        while (chunk := await queue.get()) is not None:
            stdin.write(chunk)
            await stdin.drain()
    except (ConnectionError, BrokenPipeError):
        pass
    finally:
        stdin.close()


@contextlib.asynccontextmanager
async def ffmpeg_reading(cmd: list[str], feed: Feed | None) -> AsyncIterator[asyncio.subprocess.Process]:
    """Run ffmpeg with stdout/stderr piped and, given a feed, the feed on its stdin; always stop it after."""
    proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE if feed else None,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    queue = feed.subscribe() if feed else None
    pump = asyncio.create_task(_pump(queue, proc.stdin)) if feed and queue and proc.stdin else None
    try:
        yield proc
    finally:
        if feed and queue:
            feed.unsubscribe(queue)
        if pump:
            pump.cancel()
        await stop_ffmpeg(proc)


class StreamPusher:
    """One channel: ffmpeg -> FlvRewriter -> TCP, restarted until stopped."""

    def __init__(self, source: Source, channel: Channel, stream_name: str, dest: tuple[str, int]) -> None:
        self.source, self.channel, self.stream_name, self.dest = source, channel, stream_name, dest
        self.task: asyncio.Task[None] | None = None
        self.rewriter: FlvRewriter | None = None
        self.started_at = 0.0  # monotonic time of start(), to ignore Protect's rapid identical re-requests

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.started_at = time.monotonic()
            self.task = asyncio.create_task(self._run_forever(), name=f"stream-{self.channel.name}")

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _run_forever(self) -> None:
        backoff = 2.0
        while True:
            started = time.monotonic()
            try:
                await self._run_once()
            except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
                LOG.warning("%s stream failed: %s", self.channel.name, redact(str(exc)))
            if time.monotonic() - started > 60:
                backoff = 2.0
            LOG.info("%s stream restarting in %.0f s", self.channel.name, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _read_back_channel(self, reader: asyncio.StreamReader) -> None:
        """Protect sends short TLV messages back down the stream socket (meaning not yet decoded);
        keep reading them so the socket never stalls, and return when Protect closes it."""
        while data := await reader.read(4096):
            LOG.debug("%s back-channel from Protect: %s", self.channel.name, data[:64].hex())

    async def _run_once(self) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(*self.dest), 5)
        back_channel = asyncio.create_task(self._read_back_channel(reader))
        try:
            async with ffmpeg_reading(self.source.ffmpeg_cmd(self.channel), self.source.feed_for(self.channel)) as proc:
                LOG.info("%s -> %s:%d as %s", self.channel.name, *self.dest, self.stream_name)
                rewriter = self.rewriter = FlvRewriter(self.stream_name, self.channel)
                assert proc.stdout is not None
                while chunk := await proc.stdout.read(65536):
                    if out := rewriter.feed(chunk):
                        writer.write(out)
                        await writer.drain()
                    if back_channel.done():
                        raise ConnectionError("Protect closed the stream socket")
                err = (await proc.stderr.read()).decode(errors="replace").strip() if proc.stderr else ""
                raise OSError(f"ffmpeg exited ({proc.returncode}): {err[-300:]}")
        finally:
            back_channel.cancel()
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


LATEST_FRAME_MAX_AGE_S = 2.0
REREQUEST_GRACE_S = 30.0  # a repeat of the same stream request within this long after (re)starting is ignored


class StreamManager:
    """Applies ChangeVideoSettings destinations: start, restart or stop each channel's pusher."""

    def __init__(self, source: Source | None) -> None:
        self.source = source
        self.pushers: dict[str, StreamPusher] = {}
        self.latest: tuple[bytes, float] | None = None  # (JPEG, monotonic time) of the newest decoded frame

    def active(self) -> list[str]:
        """Names of channels currently being pushed to Protect."""
        return [name for name, p in self.pushers.items() if p.task is not None and not p.task.done()]

    def active_detail(self) -> list[dict[str, Any]]:
        """Per-channel view for the dashboard: what Protect asked for and whether we copy or re-encode."""
        detail = []
        for name in self.active():
            channel = self.pushers[name].channel
            detail.append({"name": name, "codec": channel.codec, "width": channel.width,
                           "height": channel.height, "fps": channel.fps, "mode": self._mode(channel)})
        return detail

    def _mode(self, channel: Channel) -> str:
        """Whether a channel is passed through from the source or re-encoded."""
        assert self.source is not None
        return "copy" if "copy" in self.source.video_args(channel) else "transcode"

    async def apply(self, video: dict) -> None:
        if self.source is None:
            return
        for name in CHANNELS:
            cfg = video.get(name)
            if not isinstance(cfg, dict) or not isinstance(cfg.get("avSerializer"), dict):
                continue
            avs = cfg["avSerializer"]
            dests = avs.get("destinations") or []
            stream_name = str((avs.get("parameters") or {}).get("streamName") or "")
            dest = parse_destination(str(dests[0])) if dests else None
            current = self.pushers.get(name)
            if dest is None or not stream_name:
                if current is not None:
                    LOG.info("%s stream stopped by Protect", name)
                    await current.stop()
                    del self.pushers[name]
                continue
            if current is not None:
                # Protect asks again for a stream we already push when it has lost track of it (e.g. after
                # its service restarts): it then waits for a NEW connection, so reconnect instead of ignoring it.
                # It also repeats the request every few seconds while a stream is still starting; restarting
                # on each of those opens connection after connection to the camera, until it refuses them.
                if (current.dest, current.stream_name) == (dest, stream_name):
                    if time.monotonic() - current.started_at < REREQUEST_GRACE_S:
                        LOG.debug("%s re-requested by Protect while starting; keeping it", name)
                        continue
                    LOG.info("%s re-requested by Protect; reconnecting", name)
                await current.stop()
            channel = Channel.from_config(name, cfg)
            LOG.info("%s requested by Protect as %s %dx%d@%dfps -> %s", name, channel.codec,
                     channel.width, channel.height, channel.fps, self._mode(channel))
            pusher = StreamPusher(self.source, channel, stream_name, dest)
            self.pushers[name] = pusher
            pusher.start()

    def stream_ms(self, wall_ms: int) -> int | None:
        """The main channel's stream clock at `wall_ms`, so Protect can place a detection on the video."""
        pusher = self.pushers.get("video1")
        clock = pusher.rewriter.clock if pusher is not None and pusher.rewriter is not None else None
        return None if clock is None else int(clock[0] + wall_ms - clock[1])

    async def snapshot(self, width: int = 1280, height: int = 720, *, package: bool = False) -> bytes | None:
        if self.source is None:
            return None
        # The HTTP snapshot endpoint is the main (RTSP) camera's; use it only for channels that resolve
        # to that source. A package camera with its own source (e.g. "black") renders via ffmpeg instead.
        url = (self.source.package or self.source.main) if package else self.source.main
        if not package and self.latest is not None and time.monotonic() - self.latest[1] < LATEST_FRAME_MAX_AGE_S:
            # A frame the detector decoded moments ago: answers at once, like a real camera. Protect asks
            # for this picture right after a ring and holds the phone notification until it arrives.
            return self.latest[0]
        if self.source.snapshot_url and url == self.source.main:  # cheap HTTP JPEG, no extra RTSP connection
            jpeg = await _http_snapshot(self.source.snapshot_url)
            if jpeg:
                return jpeg
            LOG.warning("HTTP snapshot failed; falling back to an RTSP frame grab")
        cmd = self.source.snapshot_cmd(width, height, package=package)
        async with ffmpeg_reading(cmd, self.source.snapshot_feed(package=package)) as proc:
            assert proc.stdout is not None and proc.stderr is not None
            try:
                jpeg = await asyncio.wait_for(proc.stdout.read(), 15)
            except TimeoutError:
                return None
            if not jpeg:
                err = await proc.stderr.read()
                LOG.warning("Snapshot failed: %s", redact(err.decode(errors="replace")[-300:]))
            return jpeg or None

    async def stop_all(self) -> None:
        for pusher in self.pushers.values():
            await pusher.stop()
        self.pushers.clear()
