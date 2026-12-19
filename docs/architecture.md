# Architecture

## Why

The starting point was a Dahua video intercom at the gate. It has a camera, a call button and a relay
that opens the gate, and it works well on its own. The rest of the site, though, runs on UniFi: cameras
in Protect, doors in Access, and one app on the phone. The goal was to make the intercom a full part of
that system:

- a press on the intercom's button rings like a UniFi doorbell: the Protect app shows the call with a
  snapshot and opens the live view;
- the video is recorded on the UniFi console with the other cameras, on the same timeline;
- the gate opens from the Protect or Access app, next to the other doors, with Access's users, schedules
  and logs;
- Protect gets person, vehicle and animal detections for it, like for its own cameras.

Protect can adopt a third-party camera over ONVIF, but only as a plain video source. Protect has no
idea that it is a doorbell, nothing rings, and Access can't open anything through it. Only UniFi's own
doorbells get the call screen and door pairing. So g6emu makes the intercom look like one: it emulates a
**G6 Entry** (UniFi's doorbell with a door-access reader) and a **UA Hub Door Mini** (the Access hub that
drives a door lock). Protect and Access then treat the pair exactly as they would treat real hardware.
g6emu translates in both directions: intercom events become UniFi messages, and Access unlocks become an
action on the intercom.

## The pieces

```mermaid
flowchart LR
    subgraph gate["At the gate"]
        vto["Dahua intercom<br/>camera · button · gate relay"]
    end

    subgraph ha["Home Assistant host"]
        dahua["Dahua integration<br/>button event · open-door button"]
        auto["Automations"]
        subgraph app["g6emu app"]
            cam["Emulated G6 Entry"]
            det["Smart detection<br/>(Keystone: motion gate, YOLOX, tracker)"]
            hub["Emulated UA Hub Door Mini"]
            ui["Status page"]
        end
    end

    subgraph console["UniFi console (UDM / UNVR / Cloud Key)"]
        protect["UniFi Protect"]
        access["UniFi Access"]
    end

    phone["Protect / Access app"]

    vto -- "RTSP main + sub stream" --> cam
    vto -- "RTSP sub stream" --> det
    det -- "detections + snapshots" --> cam
    vto -- "button press" --> dahua
    dahua --> auto
    auto -- "POST /ring" --> cam
    cam <-- "control link (wss :7442)<br/>video (FLV :7550)<br/>snapshots (HTTPS :7444)" --> protect
    hub <-- "MQTT over TLS<br/>HTTPS :12443" --> access
    hub -- "event g6emu_unlock" --> auto
    auto -- "press open-door" --> dahua
    dahua -- "open" --> vto
    protect --> phone
    access --> phone
```

| Piece | What it does |
| --- | --- |
| Emulated G6 Entry (`g6emu run`) | Answers discovery and adoption like a real G6 Entry, keeps the control link to Protect and pushes the intercom's video in the channels and codecs Protect asks for. It also uploads snapshots, sends the ring, reports smart detections and pairs with the door in Access. |
| Smart detection (`detect` extra) | Decodes a few frames a second from the sub stream. Keystone's motion gate decides when to run YOLOX, and its tracker turns the boxes into the `EventSmartDetect` messages a G6 Entry sends. |
| Emulated UA Hub Door Mini (`g6emu hub`) | Is adopted by Access and keeps the hub's MQTT link. When Access says "unlock", it fires a Home Assistant event (or calls the Dahua relay directly) and reports the lock relay like a real hub. |
| Home Assistant | Glue to the real intercom: its Dahua integration sees the button press and can open the gate, and two automations connect that to g6emu. |
| Status page | Shows the links, streams, detections and recent events. It has buttons to ring, take a device offline or reset it. |

## A ring

```mermaid
sequenceDiagram
    actor visitor as Visitor
    participant vto as Dahua intercom
    participant ha as Home Assistant
    participant cam as Emulated G6 Entry
    participant protect as Protect
    actor phone as Phone

    visitor->>vto: presses the button
    vto->>ha: button event
    ha->>cam: POST /ring (automation)
    cam->>protect: MCUEventMessage EventRingButtonPressed
    protect->>cam: GetRequest snapshot
    cam->>protect: JPEG (the latest decoded frame, at once)
    protect->>phone: "Someone is at the door" + picture
    phone->>protect: answer: live view
    protect->>cam: ChangeVideoSettings (stream to :7550)
    cam->>protect: live video
```

The snapshot comes from the frame the detector decoded moments before. Protect holds the phone
notification until the picture arrives, so serving it at once makes the notification fast.

## An unlock

```mermaid
sequenceDiagram
    actor user as User
    participant phone as Protect / Access app
    participant access as Access
    participant hub as Emulated hub
    participant ha as Home Assistant
    participant vto as Dahua intercom

    user->>phone: Unlock
    phone->>access: unlock the door
    access->>hub: MQTT /relay/unlock
    hub->>access: relay on, then off after 5 s
    hub->>ha: event g6emu_unlock
    ha->>vto: open door (automation)
    vto-->>user: gate opens
```

The camera isn't involved in the unlock: Access drives the hub directly, as it does with real hardware.
The G6 Entry's pairing with the door (`DoorAccessKeyExchange`) only tells Protect and Access that this
doorbell and this door belong together. That is what puts the unlock button under the doorbell's view
in the app.

## What it takes

- **One host on the LAN next to the console**, usually the Home Assistant machine. The camera needs TCP
  443, the hub 8080 and both UDP 10001. If another service already holds those ports, the host needs
  a second address.
- **At most one connection per camera stream.** Each RTSP URL is opened once and shared by every
  channel, the detector and snapshots, so a camera with a small connection limit (as intercoms usually
  have) sees two connections: main and sub stream.
- **CPU for video and detection.** Streams are copied when the source codec fits and re-encoded
  otherwise. The low-quality channel is scaled down to the size Protect is told about (640×360, about
  0.3 Mb/s). With detection on, YOLOX runs only while something moves.
- **No changes on the console.** Protect and Access see two ordinary devices and adopt them through the
  normal flow.

Details of every message are in [protocol-notes.md](protocol-notes.md).
