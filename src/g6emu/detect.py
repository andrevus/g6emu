"""Smart detections for the emulated camera, reported as a G6 Entry would.

A real G6 Entry detects on the device and tells Protect only what it saw: `EventSmartDetect` messages
(`enter`, `moving` updates, a `leave` naming the best snapshots, which Protect then fetches with a
`GetRequest`). Protect draws the boxes itself from each descriptor's `coord`.

The detection itself is Keystone's AI Port pipeline used as a library (Apache-2.0, installed by the
`detect` extra): its motion gate decides when to run YOLOX, and its tracker confirms objects, keeps
parked cars from re-triggering and builds the EventSmartDetect payloads. Here we only feed it frames
and Protect's settings for this camera, and send what it returns.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from .stream import FEED_INPUT, Feed, _ffmpeg, ffmpeg_reading, redact

LOG = logging.getLogger(__name__)

FRAME_W, FRAME_H = 960, 540  # analysis and snapshot size; the emulator reports a 16:9 main sensor
TRACKED_TYPES = {"person", "vehicle", "animal"}
# Fields a real G6 Entry puts on every descriptor that Keystone's AI Port payloads leave out.
G6_DESCRIPTOR_DEFAULTS = {"boxColor": "red", "secondLensZones": [], "tag": ""}


class SmartDetect:
    """Keystone's motion gate + YOLOX + tracker, driven with this camera's frames and Protect settings."""

    def __init__(self, device_id: str, settings: Callable[[], dict[str, Any]],
                 send: Callable[[str, dict], Awaitable[Any]], *, model_dir: Path, model: str = "yolox_s",
                 threshold: float = 0.45, clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 stream_ms: Callable[[int], int | None] = lambda _wall: None,
                 notify: Callable[[], None] = lambda: None, detector: Any = None) -> None:
        from keystone.aiport_detector import MotionGate, SmartDetectTracker, SnapshotRingBuffer, YoloxDetector
        from keystone.config import AccelerationConfig

        self.settings = settings  # Protect's ChangeSmartDetectSettings section for this camera, live
        self.send = send
        self.clock = clock
        self.stream_ms = stream_ms  # the video's own clock, so Protect places boxes on the recording
        self.notify = notify  # wakes the status page on enter / leave
        self.started_ms = clock()
        if detector is None:
            # OpenVINO on an Intel GPU when the image and host have one, else CPU; the cache spares a GPU
            # recompile on every start.
            accel = AccelerationConfig(openvino_cache_dir=str(model_dir / "ov_cache"))
            detector = YoloxDetector(model_dir=model_dir, variant=model, confidence_threshold=threshold,
                                     acceleration=accel)
        self.detector = detector
        self.gate = MotionGate()
        self.snapshots = SnapshotRingBuffer()
        self.tracker = SmartDetectTracker(device_id=device_id, snapshots=self.snapshots,
                                          frame_aspect=FRAME_W / FRAME_H)
        self._settings_seen = ""
        self.info: dict[str, Any] = {"model": model}
        self.frames = self.inferences = 0
        self.last_frame_ms = 0
        self.inference_ms = 0.0  # moving average
        self.visible: list[str] = []
        self.event_start_ms: int | None = None
        self.history: list[dict[str, Any]] = []  # finished events, newest last (status page)

    def _apply_settings(self) -> None:
        """Mirror what Keystone's AI Port does with ChangeSmartDetectSettings: types and zones."""
        from keystone.aiport_detector import parse_protect_zones

        s = self.settings()
        key = json.dumps([s.get("enableSmartDetect"), s.get("zones"), s.get("excludeZones")], sort_keys=True)
        if key == self._settings_seen:
            return
        self._settings_seen = key
        self.tracker.allowed_types = {str(t) for t in s.get("enableSmartDetect") or []} & TRACKED_TYPES
        if isinstance(s.get("zones"), dict):
            self.tracker.zones = parse_protect_zones(s["zones"])
        if isinstance(s.get("excludeZones"), dict):
            self.tracker.exclude_zones = parse_protect_zones(s["excludeZones"])

    async def process(self, jpeg: bytes) -> None:
        """Feed one frame: detect only on motion (or while something is tracked), then send the events."""
        self._apply_settings()
        wall = self.clock()
        stream = self.stream_ms(wall)
        stream = stream if stream is not None else wall - self.started_ms
        self.frames += 1
        self.last_frame_ms = wall
        motion = self.gate.has_motion(jpeg)
        infer = motion or self.tracker.needs_inference
        if not (infer or self.tracker.active):
            return  # an idle scene: no model run and nothing to close
        detections = []
        if infer:
            started = time.perf_counter()
            detections = await self.detector.detect(jpeg)
            ms = (time.perf_counter() - started) * 1000
            self.inferences += 1
            self.inference_ms = ms if self.inferences == 1 else 0.9 * self.inference_ms + 0.1 * ms
        events = self.tracker.update(detections, jpeg, wall_ms=wall, stream_ms=stream,
                                     box_motion_fn=self.gate.box_has_motion,
                                     box_foreground_fn=self.gate.box_has_foreground)
        for event in events:
            for desc in event.get("descriptors") or []:
                for key, value in G6_DESCRIPTOR_DEFAULTS.items():
                    desc.setdefault(key, value)
            await self.send("EventSmartDetect", event)
            self._note(event)

    def _note(self, event: dict[str, Any]) -> None:
        edge = event.get("edgeType")
        if edge == "leave":
            # Keystone's snapshot entries carry no confidence; the leave descriptors do.
            confidence = {d.get("trackerID"): d.get("confidenceLevel") for d in event.get("descriptors") or []}
            objects = [{"type": s.get("smartDetectSnapshotType"), "confidence": confidence.get(s.get("trackerID"))}
                       for s in event.get("smartDetectSnapshots") or []]
            start = self.event_start_ms or event["clockWall"]
            self.history = [*self.history[-19:], {"start": start, "end": event["clockWall"], "objects": objects}]
            LOG.info("Smart detect: event over (%s)", ", ".join(sorted({str(o["type"]) for o in objects})))
            self.visible, self.event_start_ms = [], None
            self.notify()
            return
        self.visible = sorted({d["objectType"] for d in event.get("descriptors") or []})
        if edge == "enter":
            self.event_start_ms = event["clockWall"]
            LOG.info("Smart detect: %s entered", ", ".join(self.visible))
            self.notify()

    def snapshot(self, name: str) -> bytes | None:
        return self.snapshots.get(name)

    def status(self) -> dict[str, Any]:
        """For the status page: what runs, how busy it is, what is in view now, and the last events."""
        return {
            **self.info,
            "frames": self.frames,
            "inferences": self.inferences,
            "frame_age_ms": self.clock() - self.last_frame_ms if self.last_frame_ms else None,
            "inference_ms": round(self.inference_ms, 1),
            "provider": getattr(self.detector, "active_provider", ""),  # e.g. OpenVINOExecutionProvider(GPU)
            "in_event": self.event_start_ms is not None,
            "visible": self.visible,
            "events": self.history,
        }


class FrameReader:
    """Decodes a few JPEG frames a second from the camera's shared feed with ffmpeg, restarting on failure."""

    def __init__(self, feed: Feed, fps: float) -> None:
        self.feed, self.fps = feed, fps

    def cmd(self) -> list[str]:
        return [_ffmpeg(), "-nostdin", "-loglevel", "error", *FEED_INPUT, "-an",
                "-vf", f"fps={self.fps},scale={FRAME_W}:{FRAME_H}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]

    async def frames(self) -> AsyncIterator[bytes]:
        from PIL import Image

        size = FRAME_W * FRAME_H * 3
        backoff = 2.0
        while True:
            started = time.monotonic()
            async with ffmpeg_reading(self.cmd(), self.feed) as proc:
                assert proc.stdout is not None
                try:
                    while True:
                        raw = await proc.stdout.readexactly(size)
                        buf = io.BytesIO()
                        Image.frombytes("RGB", (FRAME_W, FRAME_H), raw).save(buf, "JPEG", quality=85)
                        yield buf.getvalue()
                except asyncio.IncompleteReadError:
                    err = (await proc.stderr.read()).decode(errors="replace").strip() if proc.stderr else ""
                    LOG.warning("Detection frame reader stopped: %s", redact(err[-200:]) or "stream ended")
            backoff = 2.0 if time.monotonic() - started > 60 else min(backoff * 2, 30.0)
            await asyncio.sleep(backoff)


async def run(reader: FrameReader, smart: SmartDetect, on_frame: Callable[[bytes], None] = lambda _f: None) -> None:
    """Process the newest frame only: if detection falls behind, stale frames are skipped."""
    latest: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)

    async def pump() -> None:
        async for frame in reader.frames():
            on_frame(frame)  # e.g. instant snapshots for Protect
            if latest.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    latest.get_nowait()
            latest.put_nowait(frame)

    feeder = asyncio.create_task(pump())
    try:
        while True:
            await smart.process(await latest.get())
    finally:
        feeder.cancel()
