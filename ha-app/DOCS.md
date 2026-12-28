# G6 Entry emulator

This app emulates a UniFi Protect G6 Entry doorbell and a UniFi Access UA Hub Door Mini, side by side.
It feeds them from your intercom's RTSP stream. It also puts a status page in the sidebar and fires a
Home Assistant event when Access unlocks the door.

Unofficial; not affiliated with Ubiquiti. Source and protocol notes: https://github.com/andrevus/g6emu

## Requirements

- Home Assistant OS or Supervised, on an amd64 machine.
- The ports below must be free on the address the app uses (the `ip` option).

  | Port | Used for |
  | --- | --- |
  | TCP 443 | The camera's API, which the console dials |
  | TCP 8080 | The hub's management API |
  | TCP 8099 | The status page and the ring and exit API |
  | UDP 10001 | Discovery |

  If another app already holds 443 or 8080 on the host's address, give the host a second LAN address
  and use that one.
- An RTSP stream of the intercom or camera.

## Installation

1. Go to **Settings → Apps → App store**. Open the **⋮** menu, choose **Repositories** and add
   `https://github.com/andrevus/g6emu`.
2. Open **G6 Entry emulator** in the store and click **Install**. It downloads a ready-made image.
3. On the **Configuration** tab, set the options. At minimum, set `ip`, `controller` and `source`.
4. Start the app.
5. Adopt **G6 Entry** in Protect and **UA Hub Door Mini** in Access.
6. In Access, add a door to the hub and pair the G6 Entry with it.

## Options

| Option | Value |
| --- | --- |
| `ip` | The Home Assistant host's LAN address that the emulator answers on |
| `controller` | The address of the UniFi console that runs Protect and Access |
| `source` | RTSP URL of the main stream |
| `source_sub` | RTSP URL of the sub stream (optional; used for detection and the low-quality channel) |
| `snapshot_url` | HTTP snapshot URL of the source (optional) |
| `package_source` | RTSP URL, `test` or `black` for the package camera (default `black`) |
| `unlock_event` | Event fired on an Access unlock (default `g6emu_unlock`) |
| `detect` | `off`, `yolox_tiny`, `yolox_s`, `yolox_m` or `yolox_l` (smart detections) |
| `detect_fps` | Frames analysed per second (default 2) |
| `plates` | Also read license plates on moving vehicles (default off; needs `detect`) |

The URL options are stored as passwords, so the credentials in them are not shown. With `detect` on,
the first start downloads the detection model.

On a host with an Intel GPU, detection runs on it through OpenVINO, otherwise on the CPU. The status
page shows which one under **Inference**. Video work moves to the GPU too (VA-API): the low-quality
channel is scaled and encoded there, and detection frames are decoded there.

With `plates` on, Protect gets the plate on the vehicle's detection, like from a camera with license
plate recognition. Turn on **License plate** in the camera's smart detections in Protect. Plates are
read from the main stream at 1080p, and detection runs at 5 frames a second at least: a plate is often
legible for only a second. The first start downloads the plate models (about 40 MB).

## Automations

### Ringing

You can ring from the **Ring** button on the status page. Home Assistant can also ring through the ring
API, for example when your intercom's button is pressed. The token is in `/data/state/control.token`
inside the app's container. The `rest_command` and the automation are in
[docs/home-assistant.md](https://github.com/andrevus/g6emu/blob/main/docs/home-assistant.md).

### Unlocking

To open the real door when Access unlocks, use an automation like this:

```yaml
automation:
  - alias: "Access unlock opens the door"
    trigger:
      - platform: event
        event_type: g6emu_unlock
    action:
      - service: button.press
        target:
          entity_id: button.<your_door_open_button>
```

### Exit button

Does Home Assistant see your door's exit button? Then the hub can report each press to Access, which logs it as a
request to exit (REX). Send `POST /exit` to port 8099 with the same token as for ringing. The app only reports the
press; it doesn't open the door. **Exit request (test)** on the status page does the same. The example is in
[docs/home-assistant.md](https://github.com/andrevus/g6emu/blob/main/docs/home-assistant.md).

## Updating

When a new version is released, the store shows **Update**.

Don't uninstall and reinstall the app to update it. Uninstalling deletes the app's data, which holds the
emulated devices' identities. After a reinstall, Protect and Access see brand-new devices that you must
adopt and pair again.

## Development: running a local copy

To try changes before a release, use the local apps folder instead of the repository:

1. Run `./scripts/build-ha-app.sh --local`. It assembles the app from the working tree in `dist/ha-app`,
   without the released image, so the Supervisor builds it on the host.
2. Copy `dist/ha-app/` to `/addons/g6emu` on the Home Assistant host.
3. In the App store's **⋮** menu, choose **Check for updates**, and install the app from **Local apps**.
4. After each change, run the script again, copy the folder, and click **Rebuild**.
