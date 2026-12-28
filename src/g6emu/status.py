"""Shared live-status dashboard: a Server-Sent-Events feed and one self-contained HTML page.

Both emulated devices (the Protect camera on :8099 and the Access hub on :8098) run separate
aiohttp servers, so one combined page opens an `EventSource` to each process's `/events` and renders
both panels live. Pushes are event-driven, not timer-driven: each process owns a `Broadcaster` it
notifies whenever its state actually changes, and the SSE handler then sends a fresh snapshot.

The dashboard HTML is served on one server only (the camera's, :8099), so there is a single URL; its
destructive buttons (Ring, Factory reset) POST same-origin to that server, which is loopback- and
nonce-gated (see `loopback_nonce_ok`). `register(app, snapshot, bus)` adds the data routes; each
process supplies only its own zero-arg `snapshot()` (a JSON-serialisable dict) and its `Broadcaster`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from collections.abc import Callable
from typing import Any

from aiohttp import web

LOG = logging.getLogger(__name__)

# The hub's plain-HTTP status port; the camera's control API (8099) serves the page and relays it.
HUB_PORT = 8098
HEARTBEAT_S = 15.0  # a comment line this often keeps the connection (and any proxy) from idling out
CORS = {"Access-Control-Allow-Origin": "*"}
LOOPBACK = ("127.0.0.1", "::1")
# Extra clients allowed to use the dashboard's buttons, e.g. Home Assistant's ingress proxy (172.30.32.2).
UI_CLIENTS = LOOPBACK + tuple(filter(None, os.environ.get("G6EMU_UI_CLIENTS", "").split(",")))


def loopback_nonce_ok(request: web.Request, nonce: str) -> bool:
    """Gate a destructive UI endpoint: the caller must be loopback (or a G6EMU_UI_CLIENTS proxy) and carry
    the page's per-process nonce.

    Loopback-only keeps it off the LAN; the nonce (served only inside the local page, never with CORS)
    blocks a drive-by site from forging the request through the browser.
    """
    got = request.headers.get("X-UI-Nonce", "")
    return request.remote in UI_CLIENTS and secrets.compare_digest(got, nonce)


def register(app: web.Application, snapshot: Callable[[], dict[str, Any]], bus: Broadcaster,
             *, serve_page: bool = False, ring_nonce: str = "") -> None:
    """Add the status data routes, and (only when `serve_page`) the dashboard HTML, to an application.

    `GET /status` (one-shot JSON) and `GET /events` (SSE) are always added, both CORS-open so the
    single page can read them cross-origin. The dashboard itself lives on one server only (the camera's
    on :8099); `ring_nonce` is baked into that copy so its buttons can call the UI.
    """

    async def status(_request: web.Request) -> web.Response:
        return web.json_response(snapshot(), headers=CORS)

    async def index(_request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML.replace("%RING_NONCE%", ring_nonce), content_type="text/html")

    async def events(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream",
                                           "Cache-Control": "no-cache", "Connection": "keep-alive", **CORS})
        await resp.prepare(request)
        queue = bus.subscribe()
        try:
            await _send(resp, snapshot())
            while True:
                try:
                    await asyncio.wait_for(queue.get(), HEARTBEAT_S)
                    await _send(resp, snapshot())
                except TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            bus.unsubscribe(queue)
        return resp

    app.router.add_get("/status", status)
    app.router.add_get("/events", events)
    if serve_page:
        app.router.add_get("/", index)


async def _send(resp: web.StreamResponse, data: dict[str, Any]) -> None:
    await resp.write(b"data: " + json.dumps(data).encode() + b"\n\n")


class Broadcaster:
    """A minimal fan-out: state-changing code calls `notify()`, each open SSE stream then re-snapshots."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[None]] = set()

    def subscribe(self) -> asyncio.Queue[None]:
        queue: asyncio.Queue[None] = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[None]) -> None:
        self._subscribers.discard(queue)

    def notify(self) -> None:
        """Wake every open stream; a signal, not a payload, so each sends the latest snapshot."""
        for queue in self._subscribers:
            if queue.empty():
                queue.put_nowait(None)


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>g6emu status</title>
<style>
  :root {
    --radius: 0.5rem;
    --mark-key: #3d8fff;
    --background: oklch(0.985 0 0);
    --surface: oklch(0.975 0 0);
    --foreground: oklch(0.205 0 0);
    --card: oklch(1 0 0);
    --muted: oklch(0.967 0 0);
    --muted-foreground: oklch(0.52 0 0);
    --border: oklch(0.925 0 0);
    --border-strong: oklch(0.87 0 0);
    --info: oklch(0.53 0.21 259); --info-soft: oklch(0.53 0.21 259 / 0.1);
    --success: oklch(0.52 0.14 150); --success-soft: oklch(0.52 0.14 150 / 0.1);
    --warning: oklch(0.55 0.13 65); --warning-soft: oklch(0.72 0.16 70 / 0.16);
    --danger: oklch(0.55 0.2 25); --danger-soft: oklch(0.6 0.2 25 / 0.1);
    --font-sans: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    --font-mono: ui-monospace, Menlo, "SF Mono", Consolas, monospace;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--background); color: var(--foreground);
    font: 400 14px/1.5 var(--font-sans); -webkit-font-smoothing: antialiased; text-rendering: optimizeLegibility;
  }
  .tabular { font-variant-numeric: tabular-nums; }
  .muted { color: var(--muted-foreground); }
  header {
    position: sticky; top: 0; z-index: 10; border-bottom: 1px solid var(--border);
    background: color-mix(in oklch, var(--background) 80%, transparent); backdrop-filter: blur(8px);
  }
  .bar { max-width: 1120px; margin: 0 auto; height: 56px; display: flex; align-items: center; gap: 10px; padding: 0 20px; }
  .mark { width: 24px; height: 24px; flex: none; }
  .title { font-size: 15px; font-weight: 600; letter-spacing: -0.02em; }
  .vbadge { font: 11px var(--font-mono); color: var(--muted-foreground); background: var(--muted); border-radius: 999px; padding: 2px 8px; }
  .conn { margin-left: auto; display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--muted-foreground); }
  .live-dot { position: relative; width: 7px; height: 7px; flex: none; }
  .live-dot i { position: absolute; inset: 0; border-radius: 50%; background: var(--muted-foreground); }
  .conn.ok .live-dot i { background: var(--success); }
  .conn.warn .live-dot i { background: var(--warning); }
  .conn.ok .live-dot i.ping { animation: ping 2s cubic-bezier(0,0,0.2,1) infinite; }
  @keyframes ping { 75%, 100% { transform: scale(2.6); opacity: 0; } }
  .updated { font-variant-numeric: tabular-nums; }

  main { max-width: 1120px; margin: 0 auto; padding: 24px 20px; display: flex; flex-direction: column; gap: 20px; }
  .device { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 20px 22px; }
  .dhead { display: flex; align-items: flex-start; gap: 16px; }
  .dhead .actions { margin-left: auto; display: flex; gap: 8px; flex: none; }
  .eyebrow { font-size: 12px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; color: var(--muted-foreground); }
  .eyebrow .type { color: var(--info); }
  .headline { display: flex; align-items: center; gap: 10px; margin-top: 6px; font-size: 24px; font-weight: 700; letter-spacing: -0.02em; }
  .headline.error { color: var(--danger); }
  .glyph { width: 11px; height: 11px; border-radius: 50%; flex: none; background: var(--muted-foreground); }
  .glyph.ok { background: var(--success); } .glyph.error { background: var(--danger); } .glyph.warn { background: var(--warning); }
  .subtitle { margin-top: 6px; font-size: 13px; color: var(--muted-foreground); }

  .action {
    font: 500 12px var(--font-sans); height: 30px; padding: 0 12px; cursor: pointer; color: var(--foreground);
    background: var(--card); border: 1px solid var(--border); border-radius: 8px; transition: background .12s, border-color .12s, color .12s;
  }
  .action:hover { background: var(--muted); border-color: var(--border-strong); }
  .action:disabled { opacity: 0.5; cursor: default; }
  .action.text { background: transparent; border-color: transparent; color: var(--muted-foreground); }
  .action.danger { color: var(--danger); }
  .action.danger:hover { background: var(--danger-soft); border-color: var(--danger-soft); }
  .action.done { color: var(--success); border-color: var(--success); background: var(--success-soft); }
  .action.fail { color: var(--danger); border-color: var(--danger); background: var(--danger-soft); }

  .switch {
    display: inline-flex; align-items: center; gap: 7px; height: 30px; padding: 0 10px 0 8px; cursor: pointer;
    background: var(--card); border: 1px solid var(--border); border-radius: 8px; color: var(--muted-foreground);
    font: 500 12px var(--font-sans); transition: border-color .12s, background .12s, color .12s;
  }
  .switch:hover { border-color: var(--border-strong); }
  .switch:disabled { opacity: 0.5; cursor: default; }
  .switch .sw-ico { font-size: 13px; line-height: 1; opacity: 0.7; }
  .switch .sw-track { position: relative; width: 34px; height: 18px; flex: none; border-radius: 999px; background: var(--border-strong); transition: background .15s; }
  .switch .sw-knob { position: absolute; top: 2px; left: 2px; width: 14px; height: 14px; border-radius: 50%; background: #fff; box-shadow: 0 1px 2px rgba(0,0,0,0.25); transition: transform .15s; }
  .switch[data-on="1"] { color: var(--foreground); }
  .switch[data-on="1"] .sw-ico { opacity: 1; color: var(--success); }
  .switch[data-on="1"] .sw-track { background: var(--success); }
  .switch[data-on="1"] .sw-knob { transform: translateX(16px); }
  .switch .sw-label { min-width: 20px; text-align: left; }

  .chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
  .chip {
    display: inline-flex; align-items: center; gap: 8px; height: 28px; padding: 0 10px; cursor: pointer;
    border: 1px solid var(--border); border-radius: 8px; background: var(--card); font: 12px var(--font-sans);
    color: var(--muted-foreground); transition: border-color .12s;
  }
  .chip:hover { border-color: var(--border-strong); }
  .chip .chip-v { font-family: var(--font-mono); color: var(--foreground); }
  .chip .chip-copy { font-size: 12px; color: var(--muted-foreground); opacity: 0.55; }
  .chip.copied .chip-copy { color: var(--success); opacity: 1; }

  .tiles { margin-top: 18px; display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
  .tile { border: 1px solid var(--border); border-radius: 10px; padding: 14px; background: var(--surface); overflow: hidden; min-width: 0; }
  .tile-label { font-size: 11px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; color: var(--muted-foreground); }
  .tile-v { display: flex; align-items: baseline; flex-wrap: wrap; gap: 5px; margin-top: 8px; min-width: 0; }
  .tile-num { font-size: 26px; font-weight: 700; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; min-width: 0; overflow-wrap: anywhere; }
  .tile-id { font-family: var(--font-mono); font-size: 14px; font-weight: 600; line-height: 1.3; min-width: 0; word-break: break-all; }
  .tile-state { display: inline-flex; align-items: center; gap: 8px; font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
  .tile-state .glyph { width: 10px; height: 10px; }
  .tile-unit { font-size: 13px; color: var(--muted-foreground); }
  .tile-sub { margin-top: 5px; font-size: 12px; color: var(--muted-foreground); word-break: break-word; }
  .stream-list { padding: 12px 14px; display: flex; flex-wrap: wrap; gap: 8px; }
  .stream-row { display: inline-flex; align-items: center; gap: 8px; padding: 5px 10px; border: 1px solid var(--border); border-radius: 8px; background: var(--card); font-size: 12px; }
  .stream-name { font-family: var(--font-mono); font-weight: 600; color: var(--foreground); }
  .stream-meta { color: var(--muted-foreground); font-variant-numeric: tabular-nums; }
  .stream-mode { flex: none; font-size: 11px; font-weight: 600; padding: 1px 7px; border-radius: 999px; }
  .stream-mode.copy { color: var(--success); background: var(--success-soft); }
  .stream-mode.transcode { color: var(--warning); background: var(--warning-soft); }

  .events-frame { margin-top: 18px; border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
  .ev-head { display: flex; align-items: center; gap: 8px; padding: 10px 14px; border-bottom: 1px solid var(--border); }
  .ev-title { font-weight: 600; font-size: 13px; }
  .ev-count { font: 11px var(--font-mono); color: var(--muted-foreground); background: var(--muted); border-radius: 999px; padding: 1px 7px; }
  .ev-filters { margin-left: auto; display: flex; gap: 6px; flex-wrap: wrap; }
  .ev-filter { font: 11px var(--font-sans); padding: 3px 9px; border-radius: 999px; border: 1px solid var(--border); background: var(--card); color: var(--muted-foreground); cursor: pointer; }
  .ev-filter.active { color: var(--info); border-color: var(--info-soft); background: var(--info-soft); }
  .ev-list { margin: 0; padding: 0; list-style: none; }
  .ev-row { display: flex; align-items: baseline; gap: 12px; padding: 9px 14px; border-bottom: 1px solid color-mix(in oklch, var(--border) 55%, transparent); }
  .ev-row:last-child { border-bottom: 0; }
  .ev-type { flex: none; width: 104px; font-weight: 600; font-size: 12px; }
  .ev-unlock, .ev-exit, .ev-ring { color: var(--info); }
  .ev-configupdate { color: var(--warning); }
  .ev-dbfetch { color: var(--success); }
  .ev-relay { color: var(--muted-foreground); }
  .ev-detail { flex: 1; font-size: 13px; }
  .ev-time { flex: none; text-align: right; display: flex; flex-direction: column; line-height: 1.3; }
  .ev-abs { font: 12px var(--font-mono); }
  .ev-rel { font-size: 11px; color: var(--muted-foreground); }
  .ev-empty { padding: 16px 14px; color: var(--muted-foreground); font-size: 13px; }
</style>
</head>
<body>
<header>
  <div class="bar">
    <svg class="mark" viewBox="0 0 24 24" aria-hidden="true">
      <rect width="24" height="24" rx="6" fill="var(--foreground)"/>
      <g transform="translate(0 0.2)">
        <path d="M4 18.6L4 15.2A8 8 0 0 1 8.37 8.07L10.18 11.64A4 4 0 0 0 8 15.2L8 18.6Z" fill="var(--background)"/>
        <path d="M9.53 7.59A8 8 0 0 1 14.47 7.59L13.24 11.4A4 4 0 0 0 10.76 11.4Z" fill="var(--mark-key)"/>
        <path d="M15.63 8.07A8 8 0 0 1 20 15.2L20 18.6L16 18.6L16 15.2A4 4 0 0 0 13.82 11.64Z" fill="var(--background)"/>
      </g>
    </svg>
    <span class="title">g6emu</span>
    <span class="vbadge">emulator</span>
    <span class="conn warn">
      <span class="live-dot"><i class="ping"></i><i></i></span>
      <span id="conn-label">Connecting</span>
      <span class="updated muted" id="updated"></span>
    </span>
  </div>
</header>
<main>
  <section class="device" id="camera">
    <div class="dhead"><div class="dmeta"></div>
      <div class="actions">
        <button class="switch" data-power="camera" data-on="1" title="Toggle this device online/offline in UniFi without stopping the emulator">
          <span class="sw-ico">⏻</span><span class="sw-track"><span class="sw-knob"></span></span><span class="sw-label">On</span></button>
        <button class="action" data-ring title="Fire a test doorbell press">Ring (test)</button>
        <button class="action text danger" data-reset="camera" title="De-adopt so you can re-add it in UniFi">Factory reset</button>
      </div></div>
    <div class="dbody"></div>
  </section>
  <section class="device" id="hub">
    <div class="dhead"><div class="dmeta"></div>
      <div class="actions">
        <button class="switch" data-power="hub" data-on="1" title="Toggle this device online/offline in UniFi without stopping the emulator">
          <span class="sw-ico">⏻</span><span class="sw-track"><span class="sw-knob"></span></span><span class="sw-label">On</span></button>
        <button class="action" data-exit title="Report an exit-button press to Access. It doesn't open the door">Exit request (test)</button>
        <button class="action text danger" data-reset="hub" title="De-adopt so you can re-add it in UniFi">Factory reset</button>
      </div></div>
    <div class="dbody"></div>
  </section>
</main>
<script>
const NONCE = "%RING_NONCE%";
// Relative URLs, so the page also works behind a path-prefixing proxy (Home Assistant ingress);
// this server relays the hub's stream from its own process.
const SIDES = [["camera", "events"], ["hub", "hub/events"]];
const last = {};    // most recent snapshot per side
const stamp = {};   // Date.now() of the last push per side, for the "updated <rel>" line
let evFilter = "all";

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
}
function dot() { return document.createTextNode(" \\u00b7 "); }

function duration(s) {
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600),
        m = Math.floor(s % 3600 / 60), sec = s % 60;
  const parts = [d && d + "d", (d || h) && h + "h", (d || h || m) && m + "m", sec + "s"].filter(Boolean);
  return parts.slice(0, 2).join(" ");
}
function ago(epoch) {
  if (!epoch) return "never";
  const s = Date.now() / 1000 - epoch;
  return s < 2 ? "now" : duration(s) + " ago";
}

function statusOf(side, data) {
  if (!data) return { tone: "error", text: "Offline" };
  if (data.enabled === false) return { tone: "warn", text: "Disabled" };
  if (!data.adopted) return { tone: "error", text: "Not adopted" };
  if (side === "camera") {
    if (!data.link_up) return { tone: "error", text: "Offline" };
    return data.streams_active.length ? { tone: "ok", text: "Streaming" } : { tone: "ok", text: "Online" };
  }
  return data.mqtt_connected ? { tone: "ok", text: "Connected" } : { tone: "error", text: "Disconnected" };
}

function metaLine(side, data) {
  if (!data) return "process not reachable";
  const rel = "updated " + (stamp[side] ? ago(stamp[side] / 1000) : "now");
  if (side === "camera") {
    if (!data.adopted) return ["Unadopted", "fw " + data.firmware, rel].join(" \\u00b7 ");
    return ["Adopted by " + (data.controller || "console"), "fw " + data.firmware, rel].join(" \\u00b7 ");
  }
  if (!data.adopted) return ["Unadopted", rel].join(" \\u00b7 ");
  return ["Controller " + (data.controller_id || "?"), "rev " + data.revision, rel].join(" \\u00b7 ");
}

function renderMeta(side, data) {
  const m = document.createDocumentFragment();
  const eye = el("div", "eyebrow");
  eye.append(el("span", null, side === "camera" ? "G6 Entry" : "UA Hub Door Mini"), dot(),
             el("span", "type", side === "camera" ? "Protect" : "Access"));
  const st = statusOf(side, data);
  const h = el("div", "headline" + (st.tone === "error" ? " error" : ""));
  h.append(el("span", "glyph " + st.tone), el("span", null, st.text));
  m.append(eye, h, el("div", "subtitle", metaLine(side, data)));
  return m;
}

function copyChip(labelText, value) {
  const b = el("button", "chip");
  b.type = "button";
  const icon = el("span", "chip-copy", "\\u29c9");
  b.append(el("span", null, labelText), el("span", "chip-v", value || "\\u2014"), icon);
  if (value) b.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(value);
      b.classList.add("copied"); icon.textContent = "\\u2713";
      setTimeout(() => { b.classList.remove("copied"); icon.textContent = "\\u29c9"; }, 1200);
    } catch (_e) { /* clipboard needs a secure context */ }
  });
  return b;
}

function tile(labelText, value, unit, sub, mono) {
  const t = el("div", "tile");
  const v = el("div", "tile-v");
  v.append(el("span", mono ? "tile-id" : "tile-num", value));
  if (unit) v.append(el("span", "tile-unit", unit));
  t.append(el("div", "tile-label", labelText), v, el("div", "tile-sub", sub));
  return t;
}

function streamsSection(streams) {
  const frame = el("section", "events-frame");
  const head = el("div", "ev-head");
  head.append(el("span", "ev-title", "Streams"), el("span", "ev-count", String(streams.length)));
  frame.append(head);
  if (!streams.length) { frame.append(el("div", "ev-empty", "no active streams")); return frame; }
  const list = el("div", "stream-list");
  streams.forEach(s => {
    const row = el("div", "stream-row");
    row.append(el("span", "stream-name", s.name),
               el("span", "stream-meta", s.codec + " " + s.width + "\\u00d7" + s.height),
               el("span", "stream-mode " + s.mode, s.mode));
    list.append(row);
  });
  frame.append(list);
  return frame;
}

function detectionSection(det) {
  const frame = el("section", "events-frame");
  const head = el("div", "ev-head");
  head.append(el("span", "ev-title", "Detection"),
              el("span", "ev-count", det ? "Keystone " + det.model : "off"));
  frame.append(head);
  if (!det) { frame.append(el("div", "ev-empty", "smart detection is off (--detect)")); return frame; }
  const stale = det.frame_age_ms === null || det.frame_age_ms > 10000;
  const tiles = el("div", "tiles");
  tiles.append(
    tile("Now", det.in_event ? (det.visible.join(", ") || "ending") : "clear", "",
         det.in_event ? "event in progress" : "nothing in view"),
    tile("Inference", String(det.inference_ms), "ms", det.fps + " fps target" + (det.provider ? " · " + det.provider : "")),
    tile("Frames", String(det.frames), "", stale ? "no frames from the feed" : det.inferences + " with motion"
         + (det.plates == null ? "" : " · " + det.plates + " plates read")),
  );
  frame.append(tiles);
  if (!det.events.length) { frame.append(el("div", "ev-empty", "no detections yet")); return frame; }
  const list = el("ul", "ev-list");
  det.events.slice().reverse().forEach(e => {
    const row = el("li", "ev-row");
    const kinds = [...new Set(e.objects.map(o => o.type))];
    row.append(el("span", "ev-type", kinds.join(", ") || "?"));
    row.append(el("span", "ev-detail", e.objects.map(o => o.type + " " + o.confidence + "%").join(", ") +
                                        " \u00b7 " + Math.max(1, Math.round((e.end - e.start) / 1000)) + " s"));
    const t = el("div", "ev-time");
    t.append(el("span", "ev-abs tabular", new Date(e.start).toLocaleTimeString()), el("span", "ev-rel", ago(e.start / 1000)));
    row.append(t);
    list.append(row);
  });
  frame.append(list);
  return frame;
}

function cameraTiles(d) {
  const src = d.source;
  return [
    tile("Source", src ? src.kind : "\\u2014", "", src ? src.target : "no source", true),
    tile("Last ring", d.last_ring ? duration(Date.now() / 1000 - d.last_ring) : "\\u2014",
         d.last_ring ? "ago" : "", d.last_ring ? new Date(d.last_ring * 1000).toLocaleTimeString() : "never"),
    tile("Paired", d.paired_to_door ? "Yes" : "No", "", "door reader key"),
    tile("Uptime", duration(d.uptime), "", "since start"),
  ];
}

function relayTile(on) {
  const t = el("div", "tile");
  const v = el("div", "tile-v");
  const s = el("span", "tile-state");
  s.append(el("span", "glyph " + (on ? "ok" : "")), el("span", null, on ? "On" : "Off"));
  v.append(s);
  t.append(el("div", "tile-label", "Relay"), v, el("div", "tile-sub", "lock-relay output"));
  return t;
}

function hubTiles(d) {
  return [
    relayTile(d.relay),
    tile("Revision", String(d.revision), "", "applied config", true),
    tile("Last RPC", d.last_rpc ? d.last_rpc.age + "s" : "\\u2014", d.last_rpc ? "ago" : "",
         d.last_rpc ? d.last_rpc.path : "no RPC yet"),
    tile("Uptime", duration(d.uptime), "", "since start"),
    tile("Events", String(d.events.length), "", "recent"),
  ];
}

const EV_FILTERS = ["all", "unlock", "exit", "relay"];

function eventsFrame(side, events) {
  const frame = el("section", "events-frame");
  const head = el("div", "ev-head");
  head.append(el("span", "ev-title", "Events"), el("span", "ev-count", String(events.length)));
  const filters = el("div", "ev-filters");
  EV_FILTERS.forEach(f => {
    const chip = el("button", "ev-filter" + (evFilter === f ? " active" : ""), f === "all" ? "All" : f);
    chip.type = "button";
    chip.addEventListener("click", () => { evFilter = f; render(side, last[side]); });
    filters.append(chip);
  });
  head.append(filters);
  frame.append(head);

  const shown = events.filter(e => evFilter === "all" || e.kind === evFilter);
  if (!shown.length) { frame.append(el("div", "ev-empty", "no matching events")); return frame; }
  const list = el("ul", "ev-list");
  shown.slice().reverse().forEach(e => {
    const row = el("li", "ev-row");
    row.append(el("span", "ev-type ev-" + e.kind.replace(/[^a-z]/g, ""), e.kind));
    row.append(el("span", "ev-detail", e.detail || ""));
    const t = el("div", "ev-time");
    t.append(el("span", "ev-abs tabular", new Date(e.at * 1000).toLocaleTimeString()), el("span", "ev-rel", ago(e.at)));
    row.append(t);
    list.append(row);
  });
  frame.append(list);
  return frame;
}

function render(side, data) {
  const panel = document.getElementById(side);
  panel.querySelector(".dmeta").replaceChildren(renderMeta(side, data));
  const power = panel.querySelector("[data-power]");
  if (power) {
    power.disabled = !data;                       // can't toggle a process we can't reach
    if (data) {
      const on = data.enabled !== false;
      power.dataset.on = on ? "1" : "0";          // CSS slides the knob and tints the track
      power.querySelector(".sw-label").textContent = on ? "On" : "Off";
    }
  }
  const body = panel.querySelector(".dbody");
  body.replaceChildren();
  if (!data) return;
  const chips = el("div", "chips");
  chips.append(copyChip("MAC", data.mac), copyChip("IP", data.ip),
               copyChip("Controller", side === "camera" ? data.controller : data.controller_id));
  const tiles = el("div", "tiles");
  (side === "camera" ? cameraTiles(data) : hubTiles(data)).forEach(t => tiles.append(t));
  body.append(chips, tiles);
  if (side === "camera") body.append(streamsSection(data.streams || []), detectionSection(data.detection));
  if ("events" in data) body.append(eventsFrame(side, data.events));
}

function conn() {
  const live = Object.values(last).some(Boolean);
  const c = document.querySelector(".conn");
  c.classList.toggle("ok", live);
  c.classList.toggle("warn", !live);
  document.getElementById("conn-label").textContent = live ? "Live" : "Reconnecting";
}
function touch() { document.getElementById("updated").textContent = new Date().toLocaleTimeString(); }

SIDES.forEach(([side, url]) => {
  const source = new EventSource(url);
  source.onmessage = (e) => { last[side] = JSON.parse(e.data); stamp[side] = Date.now(); render(side, last[side]); conn(); touch(); };
  source.onerror = () => { last[side] = null; render(side, null); conn(); };  // EventSource retries on its own
});

// Destructive buttons POST same-origin to this page's own server (the camera control API on :8099).
// The per-process nonce is the credential; the hub reset is proxied by :8099 to the hub over loopback.
// Results show up live via the normal SSE push (adopted/connected flip immediately).
async function trigger(btn, url) {
  btn.disabled = true;
  const original = btn.textContent;
  try {
    const resp = await fetch(url, { method: "POST", headers: { "X-UI-Nonce": NONCE } });
    btn.classList.add(resp.ok ? "done" : "fail");
    btn.textContent = resp.ok ? "Done \\u2713" : "Failed (" + resp.status + ")";
  } catch (_e) {
    btn.classList.add("fail");
    btn.textContent = "Failed";
  }
  setTimeout(() => { btn.classList.remove("done", "fail"); btn.textContent = original; btn.disabled = false; }, 2000);
}

// The power switch toggles between the live state and its opposite; render() owns the label, so here we
// only fire the request and briefly block the button. The SSE push that follows re-enables and relabels it.
document.querySelectorAll("[data-power]").forEach(btn => btn.addEventListener("click", async () => {
  const turnOn = btn.dataset.on !== "1";  // label is "Enable" (off now) -> turn on; else turn off
  const url = (btn.dataset.power === "camera" ? "ui/power" : "ui/hub-power") + "?on=" + (turnOn ? "1" : "0");
  btn.disabled = true;
  try { await fetch(url, { method: "POST", headers: { "X-UI-Nonce": NONCE } }); } catch (_e) { /* SSE recovers */ }
  btn.disabled = false;
}));

document.querySelector("[data-ring]").addEventListener("click", (e) => trigger(e.currentTarget, "ui/ring"));
document.querySelector("[data-exit]").addEventListener("click", (e) => trigger(e.currentTarget, "ui/hub-exit"));
document.querySelectorAll("[data-reset]").forEach(btn => btn.addEventListener("click", () => {
  const device = btn.dataset.reset === "camera" ? "the camera (UVC G6 Entry)" : "the Access hub";
  if (confirm("Remove " + device + " from UniFi adoption? You will re-add it in UniFi afterwards.")) {
    trigger(btn, btn.dataset.reset === "camera" ? "ui/reset" : "ui/hub-reset");
  }
}));

// Re-render from the cached snapshots so relative times ("3m ago") stay fresh between pushes.
setInterval(() => { for (const side in last) if (last[side]) render(side, last[side]); }, 5000);
</script>
</body>
</html>
"""
