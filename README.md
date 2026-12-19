# g6emu

Unofficial emulator of a UniFi Protect **G6 Entry** doorbell and a UniFi Access **UA Hub Door Mini**.
It turns an RTSP intercom (tested with a Dahua VTO) into a doorbell that:
- Protect adopts, records and rings;
- Access can unlock.

Not affiliated with, endorsed by, or sponsored by Ubiquiti. It contains no vendor firmware. The device
behaviour was reverse-engineered from a real G6 Entry and a real hub on the author's own network, and
the recorded replies have network and personal data removed. Use it only on equipment you own.

Why it exists, and how the pieces fit together, with diagrams of a ring and an unlock:
[docs/architecture.md](docs/architecture.md).

![The status page: the emulated G6 Entry streaming to Protect with smart detections, and the hub connected to Access](docs/status-page.png)

## What works

| Feature | Notes |
| --- | --- |
| Discovery and adoption | Protect shows "New Device Detected: G6 Entry" and adopts it like a real camera |
| Live view and recording | Main, medium and low-quality streams from the RTSP source, in H.264 or H.265 as Protect requests. Optional portrait letterbox |
| Package camera | The second lens (`video4`), from another RTSP stream, a test pattern or black frames |
| Doorbell ring | `g6emu ring`, an HTTP call or a Home Assistant automation sends the same message a real G6 Entry sends |
| Snapshots | Served from the latest decoded frame, so ring notifications arrive quickly |
| Smart detections | Person, vehicle and animal events with snapshots, using [Keystone](https://github.com/seeARMS/keystone)'s motion gate, YOLOX detector and tracker (optional `detect` extra) |
| Firmware updates | Clicking "Update" in Protect stores the new version. The emulator reports it after a simulated reboot |
| Door unlock | The emulated UA Hub Door Mini pairs with the camera in Access. An unlock fires a Home Assistant event or opens a Dahua door relay |
| Status page | A live dashboard of the connection, streams, detections and recent events |

## Quick start

```bash
uv sync --extra detect          # drop --extra detect if you don't want smart detections (needs Python 3.12+)
uv run g6emu probe              # list UniFi devices that answer on the LAN
uv run g6emu run --controller 192.0.2.1 \
    --source "rtsp://user:pass@192.0.2.20:554/cam/realmonitor?channel=1&subtype=0" \
    --detect yolox_s
```

Adopt "G6 Entry" in Protect, then press the doorbell with `uv run g6emu ring`.

The identity (a Ubiquiti-OUI MAC and a GUID) and the control token live in `state/`. To appear as a
brand-new device, delete `state/identity.json`.

Run `uv run g6emu <command> --help` to see every option. Settings that may hold credentials can also come
from the environment, so they stay out of shell history:

| Variable | Meaning |
| --- | --- |
| `G6EMU_SOURCE`, `G6EMU_SOURCE_SUB` | RTSP URLs of the main and sub stream |
| `G6EMU_SNAPSHOT_URL` | HTTP snapshot URL of the source camera (optional) |
| `G6EMU_PACKAGE_SOURCE` | RTSP URL, `test` or `black` for the package camera |
| `G6EMU_DETECT`, `G6EMU_DETECT_FPS` | Smart detection model, and frames analysed per second |
| `G6EMU_LETTERBOX` | Fit a 16:9 feed into the camera's portrait frame |
| `G6EMU_BIND` | Address for port 443, when another service already holds it |
| `G6EMU_HASS_EVENT` | Hub: Home Assistant event to fire on an Access unlock |
| `DAHUA_HOST`, `DAHUA_USER`, `DAHUA_PASSWORD` | Hub: open a Dahua door relay on an Access unlock instead |

### The door hub

```bash
uv run g6emu hub --controller 192.0.2.1
```

1. Adopt the "UA Hub Door Mini" in Access.
2. Add a door.
3. Pair the G6 Entry with it.

Unlocks from Access or the Protect app then reach the hub. `--capture` replays another hub model saved
with `g6emu capture`.

## Home Assistant

g6emu installs like any other Home Assistant app (add-on). This button adds the repository and opens
the app in your Home Assistant:

[![Open the G6 Entry emulator in Home Assistant](https://my.home-assistant.io/badges/supervisor_app.svg)](https://my.home-assistant.io/redirect/supervisor_app/?app=759482e6_g6emu&repository_url=https%3A%2F%2Fgithub.com%2Fandrevus%2Fg6emu)

Or by hand:

1. Go to **Settings → Apps → App store**. Open the **⋮** menu, choose **Repositories** and add
   `https://github.com/andrevus/g6emu`.
2. Install **G6 Entry emulator**.
3. Set `ip`, `controller` and `source` in its options, and start it.

The app runs the camera and the hub together and puts the status page in the sidebar. The full guide,
with every option, automations and a local development setup, is in [ha-app/DOCS.md](ha-app/DOCS.md).

## Capturing a real device

`g6emu capture` saves a real device's discovery reply, and `g6emu run --capture` advertises with its
model fields. Files in `captures/` are git-ignored because they hold a real device's MAC. Protocol
findings are in [docs/protocol-notes.md](docs/protocol-notes.md).

## Development

```bash
uv run ruff check src tests && uv run pytest -q
```

To release, set the same version in `pyproject.toml` and `ha-app/config.yaml` (a test checks they match),
then push a `v<version>` tag. The Release workflow builds the app image and pushes it to
`ghcr.io/andrevus/g6emu-amd64`. Home Assistant then offers the update.

## Acknowledgements

g6emu would not exist without [Keystone](https://github.com/seeARMS/keystone) by Colin Armstrong. Keystone
showed that a self-hosted service can pass for real UniFi hardware, and parts of its code (discovery,
H.264 framing for Protect) are adapted here. Its AI Port pipeline also powers the smart detections.
Thank you!

Thanks also to [reolink-unifi-protect](https://github.com/thecrazymonkey/reolink-unifi-protect) and
[pyunifiwire](https://github.com/rjmotion/pyunifiwire) for their notes on Protect's stream format.

## Licence

Apache-2.0. Some files are adapted from [Keystone](https://github.com/seeARMS/keystone) (Apache-2.0)
and [reolink-unifi-protect](https://github.com/thecrazymonkey/reolink-unifi-protect) (MIT): see
[NOTICE](NOTICE). Smart detection also uses Keystone as a library, installed by the optional `detect`
extra.
