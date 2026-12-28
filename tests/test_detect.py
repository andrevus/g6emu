import asyncio
import io

import pytest

pytest.importorskip("keystone.aiport_detector")

from keystone.aiport_detector import Detection, box_norm_to_1000
from keystone.lpr import PlateDetection
from PIL import Image, ImageDraw

from g6emu.detect import FRAME_H, FRAME_W, FULL_H, FULL_W, FrameReader, SmartDetect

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
    """Reports an object (a person by default) wherever the scene script says one is."""

    def __init__(self, kind="person"):
        self.box = None
        self.calls = 0
        self.kind = kind

    async def detect(self, _jpeg):
        self.calls += 1
        if self.box is None:
            return []
        return [Detection(self.kind, 0.85, box_norm_to_1000(self.box), self.box)]


class FakePlates:
    """Reads one plate on the first vehicle it is shown."""

    plate_formats = ()

    def __init__(self, text="AB12345"):
        self.text = text
        self.calls = 0

    async def detect_plates_in_frame(self, _jpeg, regions, *, timestamp_ms, vehicle_tracker_ids):
        self.calls += 1
        box = regions[0]
        return [PlateDetection(self.text, 0.95, 0.8, box, box_norm_to_1000(box), candidates=[(self.text, 0.95)],
                               timestamp_ms=timestamp_ms, vehicle_tracker_id=vehicle_tracker_ids[0])]


def run_scene(boxes, settings=SETTINGS, step_ms=500, kind="person", plates=None):
    sent, now = [], {"t": 1_800_000_000_000}
    yolox = FakeYolox(kind)
    full = Image.new("RGB", (FULL_W, FULL_H)) if plates else None

    async def send(fn, payload):
        sent.append((fn, payload))

    smart = SmartDetect("8CEDE1000001", lambda: settings, send, model_dir=None, detector=yolox,
                        clock=lambda: now["t"], stream_ms=lambda wall: wall - 1_799_999_000_000,
                        plates=plates is not None, plate_reader=plates)

    async def flow():
        for box in boxes:
            yolox.box = box
            await smart.process(frame(box), full)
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


@pytest.mark.parametrize("vaapi", [False, True])
def test_frame_reader_scales_to_the_analysis_size(vaapi):
    cmd = FrameReader(None, 2.0, vaapi=vaapi).cmd()
    vf = cmd[cmd.index("-vf") + 1]
    assert vf.startswith("fps=2.0,") and cmd[-4:] == ["rawvideo", "-pix_fmt", "rgb24", "-"]
    assert (f"scale_vaapi=w={FRAME_W}:h={FRAME_H}" in vf and "hwdownload" in vf) == vaapi
    assert ("-hwaccel" in cmd) == vaapi


PLATE_SETTINGS = {"enableSmartDetect": ["vehicle", "licensePlate"], "zones": FULL_ZONE}


def drive(n=12):
    return [(0.05 + 0.05 * i, 0.4, 0.3 + 0.05 * i, 0.8) for i in range(n)]


def test_a_plate_read_on_a_moving_vehicle_names_its_detection():
    reader = FakePlates()
    smart, _, msgs = run_scene([None] * 4 + drive() + [None] * 20, settings=PLATE_SETTINGS, kind="vehicle",
                               plates=reader)
    leave = msgs[-1]
    assert leave["edgeType"] == "leave" and reader.calls >= 1 and smart.status()["plates"] == 1
    assert leave["descriptors"][0]["name"] == "AB12345"
    assert leave["smartDetectSnapshots"][0]["smartDetectSnapshotName"] == "AB12345"  # Protect's licensePlate


def test_no_plate_reading_unless_protect_asks_for_plates():
    reader = FakePlates()
    smart, _, msgs = run_scene([None] * 4 + drive() + [None] * 20, settings={**PLATE_SETTINGS,
                               "enableSmartDetect": ["vehicle"]}, kind="vehicle", plates=reader)
    assert msgs and reader.calls == 0 and smart.status()["plates"] == 0


def test_frame_reader_for_plates_reads_1080p():
    cmd = FrameReader(None, 5.0, vaapi=True, full=True).cmd()
    assert f"scale_vaapi=w={FULL_W}:h={FULL_H}" in cmd[cmd.index("-vf") + 1]


def test_run_loads_the_plate_models_at_start():
    from g6emu import detect

    class Reader:
        async def frames(self):
            await asyncio.sleep(3600)
            yield

    class Plates(FakePlates):
        prepared = False

        async def prepare(self):
            Plates.prepared = True

    smart = SmartDetect("8CEDE1000001", lambda: PLATE_SETTINGS, lambda *_: None, model_dir=None,
                        detector=FakeYolox(), plates=True, plate_reader=Plates())

    async def scenario():
        task = asyncio.create_task(detect.run(Reader(), smart))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(scenario())
    assert Plates.prepared
