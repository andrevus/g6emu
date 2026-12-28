"""Smart detections for the emulated camera, reported as a G6 Entry would.

A real G6 Entry detects on the device and tells Protect only what it saw: `EventSmartDetect` messages
(`enter`, `moving` updates, a `leave` naming the best snapshots, which Protect then fetches with a
`GetRequest`). Protect draws the boxes itself from each descriptor's `coord`.

The detection itself is Keystone's AI Port pipeline used as a library (Apache-2.0, installed by the
`detect` extra): its motion gate decides when to run YOLOX, and its tracker confirms objects, keeps
parked cars from re-triggering and builds the EventSmartDetect payloads. Here we only feed it frames
and Protect's settings for this camera, and send what it returns.

License plates are read the way Keystone's AI Port reads them: its plate detector and OCR look inside
each moving vehicle's box on a full-resolution frame, a vote per vehicle settles the text, and the
tracker puts it on the vehicle's descriptors and snapshots.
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
from typing import Any, NamedTuple

from .stream import FEED_INPUT, VAAPI_INPUT, Feed, _ffmpeg, ffmpeg_reading, redact, vaapi_scale

LOG = logging.getLogger(__name__)

FRAME_W, FRAME_H = 960, 540  # analysis and snapshot size; the emulator reports a 16:9 main sensor
FULL_W, FULL_H = 2 * FRAME_W, 2 * FRAME_H  # plate frames: the main stream at 1080p
TRACKED_TYPES = {"person", "vehicle", "animal"}
# A plate is legible for about a second while a car turns past a gate camera: 2 fps gives the reader one
# or two tries, 5 fps four or five.
PLATE_MIN_FPS = 5.0
# Tries per vehicle: about the 30 s the AI Port's 20 tries, 1.5 s apart, cover. A car often waits at the
# gate for seconds before it turns and shows its plate.
PLATE_MAX_ATTEMPTS = int(30 * PLATE_MIN_FPS)
# Keystone's larger plate detector. Though trained on US plates, it found a Polish plate at the gate half
# a second sooner and read it on 6 frames instead of 4; on the GPU the extra time does not matter.
PLATE_DETECTOR = "yolox_s"
# Fields a real G6 Entry puts on every descriptor that Keystone's AI Port payloads leave out.
G6_DESCRIPTOR_DEFAULTS = {"boxColor": "red", "secondLensZones": [], "tag": ""}


class SmartDetect:
    """Keystone's motion gate + YOLOX + tracker, driven with this camera's frames and Protect settings."""

    def __init__(self, device_id: str, settings: Callable[[], dict[str, Any]],
                 send: Callable[[str, dict], Awaitable[Any]], *, model_dir: Path, model: str = "yolox_s",
                 threshold: float = 0.45, clock: Callable[[], int] = lambda: int(time.time() * 1000),
                 stream_ms: Callable[[int], int | None] = lambda _wall: None,
                 notify: Callable[[], None] = lambda: None, detector: Any = None, plates: bool = False,
                 plate_reader: Any = None) -> None:
        from keystone.aiport_detector import MotionGate, SmartDetectTracker, SnapshotRingBuffer, YoloxDetector
        from keystone.config import AccelerationConfig, LprConfig
        from keystone.lpr import LicensePlateRecognizer

        self.settings = settings  # Protect's ChangeSmartDetectSettings section for this camera, live
        self.send = send
        self.clock = clock
        self.stream_ms = stream_ms  # the video's own clock, so Protect places boxes on the recording
        self.notify = notify  # wakes the status page on enter / leave
        self.started_ms = clock()
        # OpenVINO on an Intel GPU when the image and host have one, else CPU; the cache spares a GPU
        # recompile on every start. (Tests inject their models and pass no model_dir.)
        accel = AccelerationConfig(openvino_cache_dir=str(model_dir / "ov_cache")) if model_dir else None
        if detector is None:
            detector = YoloxDetector(model_dir=model_dir, variant=model, confidence_threshold=threshold,
                                     acceleration=accel)
        if plates and plate_reader is None:  # downloads its two small models on first use
            plate_reader = LicensePlateRecognizer(
                LprConfig(enabled=True, detector=PLATE_DETECTOR, model_dir=str(model_dir / "lpr")), acceleration=accel)
        self.detector = detector
        self.plate_reader = plate_reader if plates else None
        self.plate_votes: dict[int, Any] = {}  # vehicle tracker id -> keystone.lpr.PlateVoteTracker
        self.plates_read = 0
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
        enabled = {str(t) for t in s.get("enableSmartDetect") or []}
        self.tracker.allowed_types = enabled & TRACKED_TYPES
        if self.plate_reader is not None and "licensePlate" in enabled:
            self.tracker.allowed_types |= {"licensePlate", "vehicle"}  # plates are read off tracked vehicles
        if isinstance(s.get("zones"), dict):
            self.tracker.zones = parse_protect_zones(s["zones"])
        if isinstance(s.get("excludeZones"), dict):
            self.tracker.exclude_zones = parse_protect_zones(s["excludeZones"])

    async def process(self, jpeg: bytes, full: Any = None) -> None:
        """Feed one frame: detect only on motion (or while something is tracked), then send the events.

        `full` is the same frame at 1080p (a PIL image) when plates are read."""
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
        if full is not None and self.plate_reader is not None:
            await self._read_plates(full, wall)

    async def _read_plates(self, full: Any, wall: int) -> None:
        """Read plates on the moving vehicles seen in this frame that have no settled plate yet.

        Unlike the AI Port (every 1.5 s) this reads on every frame: a plate is legible only briefly."""
        from keystone.lpr import LPR_LOCK_CONFIDENCE, PlateVoteTracker

        candidates = self.tracker.lpr_candidates(wall, lock_conf=LPR_LOCK_CONFIDENCE,
                                                 max_attempts=PLATE_MAX_ATTEMPTS)
        active = {tid for tid, _ in candidates}
        for tid in [tid for tid in self.plate_votes if tid not in active]:
            del self.plate_votes[tid]
        if not candidates:
            return
        for tid, _box in candidates:
            self.tracker.note_lpr_attempt(tid)
        buf = io.BytesIO()
        full.save(buf, "JPEG", quality=90)
        try:
            plates = await self.plate_reader.detect_plates_in_frame(
                buf.getvalue(), [box for _, box in candidates], timestamp_ms=wall,
                vehicle_tracker_ids=[tid for tid, _ in candidates])
        except Exception as exc:  # noqa: BLE001 - a broken model or frame must not stop detection
            LOG.debug("Plate reading failed: %s", exc)
            return
        for plate in plates:
            if plate.vehicle_tracker_id is None:
                continue
            voter = self.plate_votes.setdefault(
                plate.vehicle_tracker_id, PlateVoteTracker(formats=self.plate_reader.plate_formats))
            voter.add(plate)
            chosen = voter.consensus() or plate
            if self.tracker.set_plate(plate.vehicle_tracker_id, chosen.text, chosen.confidence, chosen.candidates):
                self.plates_read += 1
                LOG.info("Smart detect: plate read on a vehicle (confidence %.2f)", chosen.confidence)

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
            "plates": self.plates_read if self.plate_reader is not None else None,
            "in_event": self.event_start_ms is not None,
            "visible": self.visible,
            "events": self.history,
        }


class Frame(NamedTuple):
    jpeg: bytes  # FRAME_W x FRAME_H, for detection and snapshots
    full: Any = None  # the same frame at FULL_W x FULL_H (a PIL image), for plates


class FrameReader:
    """Decodes a few frames a second from the camera's shared feed with ffmpeg, restarting on failure.

    With `full`, frames come at 1080p for the plate reader and are halved for detection."""

    def __init__(self, feed: Feed, fps: float, *, vaapi: bool = False, full: bool = False) -> None:
        self.feed, self.fps, self.vaapi, self.full = feed, fps, vaapi, full
        self.size = (FULL_W, FULL_H) if full else (FRAME_W, FRAME_H)

    def cmd(self) -> list[str]:
        w, h = self.size
        if self.vaapi:  # decode and scale on the GPU; only the scaled frame comes back to the CPU
            src = [*VAAPI_INPUT, *FEED_INPUT]
            vf = f"fps={self.fps},{vaapi_scale(w, h)},hwdownload,format=nv12"
        else:
            src, vf = FEED_INPUT, f"fps={self.fps},scale={w}:{h}"
        return [_ffmpeg(), "-nostdin", "-loglevel", "error", *src, "-an",
                "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]

    async def frames(self) -> AsyncIterator[Frame]:
        from PIL import Image

        size = self.size[0] * self.size[1] * 3
        backoff = 2.0
        while True:
            started = time.monotonic()
            async with ffmpeg_reading(self.cmd(), self.feed) as proc:
                assert proc.stdout is not None
                try:
                    while True:
                        img = Image.frombytes("RGB", self.size, await proc.stdout.readexactly(size))
                        buf = io.BytesIO()
                        (img.reduce(2) if self.full else img).save(buf, "JPEG", quality=85)
                        yield Frame(buf.getvalue(), img if self.full else None)
                except asyncio.IncompleteReadError:
                    err = (await proc.stderr.read()).decode(errors="replace").strip() if proc.stderr else ""
                    LOG.warning("Detection frame reader stopped: %s", redact(err[-200:]) or "stream ended")
            backoff = 2.0 if time.monotonic() - started > 60 else min(backoff * 2, 30.0)
            await asyncio.sleep(backoff)


async def run(reader: FrameReader, smart: SmartDetect, on_frame: Callable[[bytes], None] = lambda _f: None) -> None:
    """Process the newest frame only: if detection falls behind, stale frames are skipped."""
    latest: asyncio.Queue[Frame] = asyncio.Queue(maxsize=1)

    async def pump() -> None:
        async for frame in reader.frames():
            on_frame(frame.jpeg)  # e.g. instant snapshots for Protect
            if latest.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    latest.get_nowait()
            latest.put_nowait(frame)

    feeder = asyncio.create_task(pump())
    # Load the plate models now, not on the first car: a download and GPU compile outlast the second
    # its plate is legible.
    warmup = asyncio.create_task(smart.plate_reader.prepare()) if smart.plate_reader is not None else None
    try:
        while True:
            frame = await latest.get()
            await smart.process(frame.jpeg, frame.full)
    finally:
        feeder.cancel()
        if warmup is not None:
            warmup.cancel()
