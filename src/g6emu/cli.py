"""g6emu command line: `probe` the LAN, or `run` the emulated device."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import discovery, probe, tlv, trace
from .device import Device
from .identity import load_or_create
from .profiles import BUILTIN, Profile, from_capture
from .stream import DEFAULT_HEVC_ENCODER, HEVC_ENCODERS, Source, vaapi_available

LOG = logging.getLogger("g6emu")


def cmd_probe(args: argparse.Namespace) -> int:
    replies = probe.scan(args.hosts, timeout=args.timeout)
    for ip, packet in replies:
        if not args.hosts or ip in args.hosts:
            print(probe.render(ip, packet), end="\n\n")
    if args.save:
        if len(args.hosts) != 1:
            sys.exit("--save needs exactly one host")
        match = [p for ip, p in replies if ip == args.hosts[0] and tlv.decode(p).version == 1]
        if not match:
            sys.exit(f"no v1 reply from {args.hosts[0]}")
        Path(args.save).write_text(json.dumps({"host": args.hosts[0], "packet": match[0].hex()}, indent=2) + "\n")
        print(f"Saved {args.save}")
    return 0 if replies else 1


def cmd_capture(args: argparse.Namespace) -> int:
    """Scan until a device whose platform contains ``--match`` answers, then save its reply."""
    needle = args.match.lower()
    deadline = time.monotonic() + args.wait
    while True:
        for ip, packet in probe.scan([], timeout=3.0):
            pkt = tlv.decode(packet)
            platform = (pkt.get(tlv.T.PLATFORM) or b"").decode("utf-8", "replace")
            if pkt.version == 1 and needle in platform.lower():
                print(probe.render(ip, packet))
                Path(args.save).write_text(json.dumps({"host": ip, "packet": packet.hex()}, indent=2) + "\n")
                print(f"\nSaved {args.save}")
                return 0
        if time.monotonic() > deadline:
            print(f"No device matching {args.match!r} within {args.wait:.0f} s", file=sys.stderr)
            return 1
        time.sleep(args.interval)


def load_profile(args: argparse.Namespace) -> Profile:
    profile = from_capture(Path(args.capture)) if args.capture else BUILTIN[args.profile]
    if args.sysid:
        profile.sysid = int(args.sysid, 16)
    if args.firmware:
        profile.firmware = args.firmware
    if not profile.verified and not args.sysid:
        LOG.warning("Profile %s is NOT verified (sysid 0x%04x is a placeholder); pass --sysid or --capture",
                    profile.name, profile.sysid)
    return profile


async def run(args: argparse.Namespace) -> None:
    profile = load_profile(args)
    identity = load_or_create(Path(args.state_dir))
    if identity.firmware and not args.firmware:
        profile.firmware = identity.firmware  # what Protect last "installed"
    ip = args.ip or discovery.detect_ip(args.controller or "192.0.2.1")
    responder = discovery.Responder(profile, identity, ip=ip, hostname=args.hostname or profile.platform)
    if args.dry_run:
        print(probe.render(ip, responder.build(0)))
        return
    state_dir = Path(args.state_dir)
    trace.open_trace(state_dir / "trace.jsonl")
    source = (Source(args.source, args.source_sub, args.package_source, args.transcode, args.hevc_encoder,
                     snapshot_url=args.snapshot_url, letterbox=args.letterbox, vaapi=vaapi_available())
              if args.source else None)
    if source is None:
        LOG.warning("No --source: Protect will get no video (use --source test for a test pattern)")
    detect = ({"model": args.detect, "fps": args.detect_fps, "threshold": args.detect_threshold,
               "plates": args.plates} if args.detect != "off" else None)
    device = Device(profile, identity, ip=ip, hostname=responder.hostname, controller=args.controller,
                    state_dir=state_dir, source=source, detect=detect)
    announce = None
    if args.announce:
        host, _, port = args.announce.rpartition(":")
        announce = (host, int(port))
    await device.run(mgmt_port=args.mgmt_port, announce=announce, control_port=args.control_port, bind=args.bind)


async def hub(args: argparse.Namespace) -> None:
    from aiohttp import web

    from . import hub as uah
    from . import status, tls

    state_dir = Path(args.state_dir)
    identity = uah.hub_identity(state_dir)
    trace.open_trace(state_dir / "trace.jsonl")
    if not (args.ip or args.controller):
        sys.exit("pass --controller <console IP> (or --ip) so the hub can pick its advertised interface")
    ip = args.ip or discovery.detect_ip(args.controller)
    hostname = uah.hostname_for(identity.mac)
    profile = uah.profile_from_capture(Path(args.capture)) if args.capture else uah.builtin_profile()
    door: uah.DahuaDoor | uah.HassEventDoor | None = None
    if event := os.environ.get("G6EMU_HASS_EVENT"):
        door = uah.HassEventDoor(event, os.environ["SUPERVISOR_TOKEN"])
    elif host := os.environ.get("DAHUA_HOST"):
        door = uah.DahuaDoor(host, os.environ.get("DAHUA_USER", "admin"), os.environ["DAHUA_PASSWORD"])
    mqtt = uah.MqttLink(state_dir, identity, ip=ip, hostname=hostname, fw=profile.firmware, door=door)
    responder = discovery.Responder(profile, identity, ip=ip, hostname=hostname,  # type: ignore[arg-type]
                                    is_enabled=lambda: mqtt.enabled)
    await discovery.serve(responder)
    api = uah.HubApi(state_dir, identity, mqtt)
    if adoption := api.load_adoption():
        mqtt.start(adoption)
    runner = web.AppRunner(api.app(), access_log=None)
    await runner.setup()
    cert, key = tls.ensure_certificate(state_dir, identity.mac, ip)
    await web.TCPSite(runner, args.bind, uah.MGMT_PORT, ssl_context=tls.server_context(cert, key)).start()
    status_app = web.Application()
    status.register(status_app, mqtt.status_snapshot, mqtt.status_bus)
    uah.add_ui_routes(status_app, mqtt)
    status_runner = web.AppRunner(status_app, access_log=None)
    await status_runner.setup()
    await web.TCPSite(status_runner, "0.0.0.0", args.status_port).start()
    LOG.info("Advertising %s at %s, MAC %s, adopted=%s; management API on :%d, status dashboard on :%d",
             hostname, ip, identity.mac, identity.adopted, uah.MGMT_PORT, args.status_port)
    await asyncio.Event().wait()


async def ring(args: argparse.Namespace) -> None:
    import aiohttp

    from .control import load_token

    headers = {"Authorization": f"Bearer {load_token(Path(args.state_dir))}"}
    async with aiohttp.ClientSession() as session, session.post(f"{args.url}/ring", headers=headers) as resp:
        print(resp.status, await resp.text())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="g6emu")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("probe", help="scan the LAN for UniFi devices and print their discovery fields")
    p.add_argument("hosts", nargs="*", help="also query these IPs directly (and show only them)")
    p.add_argument("--timeout", type=float, default=4.0)
    p.add_argument("--save", metavar="FILE", help="save the raw reply of the single given host as a capture")

    c = sub.add_parser("capture", help="wait until a matching device appears on the LAN and save its reply")
    c.add_argument("--match", default="Entry", help="substring of the platform name (default: Entry)")
    c.add_argument("--save", default="captures/g6-entry.json", metavar="FILE")
    c.add_argument("--wait", type=float, default=1800, help="give up after this many seconds")
    c.add_argument("--interval", type=float, default=5)

    r = sub.add_parser("run", help="advertise the emulated device on UDP 10001")
    r.add_argument("--profile", choices=sorted(BUILTIN), default="g6-entry")
    r.add_argument("--capture", metavar="FILE", help="use model fields from a `probe --save` capture")
    r.add_argument("--sysid", help="override sysid, hex (e.g. a5f5)")
    r.add_argument("--firmware", help="override firmware version string")
    r.add_argument("--hostname", help="device name shown in Protect (default: platform name)")
    r.add_argument("--ip", help="IPv4 to advertise (default: auto-detected)")
    r.add_argument("--controller", help="Protect console IP: picks the advertised interface and is the only "
                   "host allowed to adopt")
    r.add_argument("--announce", metavar="HOST:PORT", help="also push a discovery packet every 30 s")
    r.add_argument("--state-dir", default="state", help="identity, certificate and trace.jsonl live here")
    r.add_argument("--mgmt-port", type=int, default=443, help="local HTTPS API port (Protect always uses 443)")
    r.add_argument("--source", default=os.environ.get("G6EMU_SOURCE"), help='video source: an RTSP URL, "test" for a test pattern, or "black" for a '
                   "black screen. Prefer the G6EMU_SOURCE environment variable for URLs with passwords")
    r.add_argument("--source-sub", default=os.environ.get("G6EMU_SOURCE_SUB"), help="optional lower-resolution RTSP URL for video2/video3 (G6EMU_SOURCE_SUB)")
    r.add_argument("--snapshot-url", default=os.environ.get("G6EMU_SNAPSHOT_URL"),
                   help="optional HTTP JPEG snapshot endpoint for thumbnails (e.g. a Dahua "
                   "http://user:pass@host/cgi-bin/snapshot.cgi?channel=1); avoids an extra RTSP "
                   "connection per thumbnail. Prefer G6EMU_SNAPSHOT_URL for URLs with passwords")
    r.add_argument("--package-source", default=os.environ.get("G6EMU_PACKAGE_SOURCE"),
                   help='source for the downward package camera, video4: an RTSP URL, "test", or "black" '
                   "to avoid a second live transcode (G6EMU_PACKAGE_SOURCE); defaults to --source")
    r.add_argument("--hevc-encoder", choices=sorted(HEVC_ENCODERS), default=DEFAULT_HEVC_ENCODER,
                   help="encoder for channels Protect requests as H.265 (default: %(default)s)")
    r.add_argument("--transcode", action="store_true", help="re-encode to H.264 (for H.265 cameras)")
    r.add_argument("--letterbox", action="store_true", default=bool(os.environ.get("G6EMU_LETTERBOX")),
                   help="fit a 16:9 RTSP feed into the camera's portrait frame with black bars "
                   "(G6EMU_LETTERBOX); forces a re-encode on the affected channels")
    r.add_argument("--control-port", type=int, default=8099, help="local API for automations (POST /ring)")
    r.add_argument("--bind", default=os.environ.get("G6EMU_BIND", "0.0.0.0"),
                   help="address for the HTTPS port 443 the console dials (default: all; set it when another service already holds the port on this host, e.g. a Home Assistant host running Keystone)")
    r.add_argument("--detect", choices=("off", "yolox_tiny", "yolox_s", "yolox_m", "yolox_l"),
                   default=os.environ.get("G6EMU_DETECT", "off"),
                   help="report person/vehicle/animal smart detections with Keystone's AI Port pipeline "
                   "(motion gate, YOLOX, tracker) run on the RTSP feed; needs the `detect` extra (G6EMU_DETECT)")
    r.add_argument("--detect-fps", type=float, default=float(os.environ.get("G6EMU_DETECT_FPS", "2")),
                   help="frames analyzed per second (default 2)")
    r.add_argument("--detect-threshold", type=float, default=0.45, help="minimum YOLOX score (Keystone's default)")
    r.add_argument("--plates", action="store_true", default=os.environ.get("G6EMU_PLATES") == "1",
                   help="also read license plates on moving vehicles, from the main stream at 1080p and at "
                   "least 5 fps; needs --detect (G6EMU_PLATES=1)")
    r.add_argument("--dry-run", action="store_true", help="print the packet that would be sent and exit")

    h = sub.add_parser("hub", help="emulate a UniFi Access UA Hub Door Mini (discovery + recording API)")
    h.add_argument("--capture", help="`capture --save` of a real hub (default: the built-in UA Hub Door Mini)")
    h.add_argument("--state-dir", default="state-hub")
    h.add_argument("--ip", help="IPv4 to advertise (default: auto-detected)")
    h.add_argument("--controller", help="console IP, to pick the advertised interface (or pass --ip)")
    h.add_argument("--status-port", type=int, default=8098, help="plain-HTTP live status dashboard (default: 8098)")
    h.add_argument("--bind", default=os.environ.get("G6EMU_BIND", "0.0.0.0"),
                   help="address for the management API on 8080 the console dials (default: all; set it when another service already holds the port on this host, e.g. a Home Assistant host running Keystone)")

    g = sub.add_parser("ring", help="press the emulated doorbell through the running emulator's control API")
    g.add_argument("--url", default="http://127.0.0.1:8099")
    g.add_argument("--state-dir", default="state")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "probe":
        return cmd_probe(args)
    if args.command == "capture":
        return cmd_capture(args)
    command = {"run": run, "ring": ring, "hub": hub}[args.command]
    try:
        asyncio.run(command(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
