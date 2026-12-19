import asyncio
import io

import pytest

pytest.importorskip("keystone.aiport_detector")

from keystone.aiport_detector import Detection, box_norm_to_1000
from PIL import Image, ImageDraw

from g6emu.detect import FRAME_H, FRAME_W, SmartDetect

FULL_ZONE = {"1": {"coord": [0, 0, 1000, 0, 1000, 1000, 0, 1000], "objectTypes": ["person", "vehicle", "animal"]}}
SETTINGS = {"enableSmartDetect": ["person", "vehicle", "animal"], "zones": FULL_ZONE}


def frame(box=None):
    """A grey yard; `box` (normalized) draws a dark figure there."""
    img = Image.new("RGB", (FRAME_W, FRAME_H), (120, 130, 120))
    if box is not None:
        x1, y1, x2, y2 = box
        ImageDraw.Draw(img).rectangle((x1 * FRAME_W, y1 * FRAME_H, x2 * FRAME_W, y2 * FRAME_H), fill=(20, 20, 30))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


class FakeYolox:
    """Reports a person wherever the scene script says one is."""

    def __init__(self):
        self.box = None
        self.calls = 0

    async def detect(self, _jpeg):
        self.calls += 1
        if self.box is None:
            return []
        return [Detection("person", 0.85, box_norm_to_1000(self.box), self.box)]


def run_scene(boxes, settings=SETTINGS, step_ms=500):
    sent, now = [], {"t": 1_800_000_000_000}
    yolox = FakeYolox()

    async def send(fn, payload):
        sent.append((fn, payload))

    smart = SmartDetect("8CEDE1000001", lambda: settings, send, model_dir=None, detector=yolox,
                        clock=lambda: now["t"], stream_ms=lambda wall: wall - 1_799_999_000_000)

    async def flow():
        for box in boxes:
            yolox.box = box
            await smart.process(frame(box))
            now["t"] += step_ms

    asyncio.run(flow())
    return smart, yolox, [p for fn, p in sent if fn == "EventSmartDetect"]


def walk(n=12):
    return [(0.05 + 0.05 * i, 0.2, 0.15 + 0.05 * i, 0.9) for i in range(n)]


def test_person_walking_through_is_one_event_with_snapshots_and_g6_fields():
    smart, _, msgs = run_scene([None] * 4 + walk() + [None] * 20)
    edges = [m["edgeType"] for m in msgs]
    assert edges[0] == "enter" and edges[-1] == "leave" and edges.count("enter") == 1
    desc = msgs[0]["descriptors"][0]
    assert desc["objectType"] == "person" and desc["boxColor"] == "red" and desc["secondLensZones"] == []
    assert msgs[0]["clockStream"] == msgs[0]["clockWall"] - 1_799_999_000_000  # dated on the video clock
    leave = msgs[-1]
    names = [s["smartDetectSnapshot"] for s in leave["smartDetectSnapshots"]]
    assert names and all(smart.snapshot(n)[:2] == b"\xff\xd8" for n in names)  # Protect fetches these
    status = smart.status()
    assert status["in_event"] is False and status["events"][-1]["objects"] == [{"type": "person", "confidence": 85}]


def test_still_scene_never_runs_the_model():
    _, yolox, msgs = run_scene([None] * 30)
    assert msgs == [] and yolox.calls <= 1  # at most the motion gate's first look


def test_disabled_type_is_not_reported():
    _, _, msgs = run_scene([None] * 4 + walk() + [None] * 20, settings={**SETTINGS, "enableSmartDetect": ["vehicle"]})
    assert msgs == []
