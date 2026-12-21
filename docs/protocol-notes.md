# Protocol notes: real G6 Entry, unadopted

Observed on 2026-12-13 from a factory-default G6 Entry (firmware `UVC.SAV539gP.v5.1.219.67.9dcd664.251223.1439`)
with read-only requests.

## Discovery (UDP 10001)

| Field | Value |
| --- | --- |
| `0x0C` platform / `0x0B` hostname | `UVC G6 Entry` (hostname defaults to the platform name) |
| `0x10` sysid | `0xa063` (little-endian on the wire: `63 a0`) |
| `0x17` default flag | 4 bytes, `00000001` when unadopted (G5 cameras send 1 byte) |
| `0x20` guid | ASCII UUID, per unit |
| `0x2B` | 16 bytes, model-wide (`1a0d5bff…`) |
| `0x2C` | `03` (same on every UniFi camera seen, G3 to G6) |
| `0x2F` primary address | not sent by real cameras (g6emu still sends it, as Keystone does for Protect 7.4+) |

## After adoption and upgrade to 5.6.25

Firmware `UVC.SAV539gP.v5.6.25.67.e213b15.261116.1122`. Hostname becomes the name set in Protect
(`G6 Entry`). The `0x17` flag shrinks to 1 byte (`00` adopted, `01` after removal from Protect), and two fields appear:
`0x26` (16 bytes, identical on every device adopted by the same console, so it identifies the controller
and g6emu drops it) and `0x3B` = `00000001` (G5 Turret Ultra sends `00000000`; meaning unknown).

Re-captured after removal from Protect (factory reset, still 5.6.25): identical to the `g6-entry` profile.
`0x3B` stays `00000001` while unadopted, `0x26` is gone, and the hostname reverts to `UVC G6 Entry`.
Ports, TLS certificate and local API responses are unchanged from 5.1.219.

## Open ports

`22` (SSH), `80` (redirects to HTTPS), `443` (lighttpd). Nothing else among 554, 7442, 7447, 8080, 8443.

## TLS

Self-signed certificate, the same on every unit rather than per-MAC:
`CN=camera.ubnt.dev, O=Ubiquiti Networks Inc., OU=devint, C=TW`, valid 2000-01-01 to 2099-12-07.
The device clock reads 2000-01-01 until it gets NTP.

## Local HTTPS API (`/api/1.1`, web UI "UniFi Protect", AngularJS)

| Method | Path | Unauthenticated result / purpose |
| --- | --- | --- |
| GET | `/api/1.1/version` | `200 {"version":"1.2"}` |
| POST | `/api/1.1/login` | JSON credentials, sets a session cookie; GET returns 500 |
| POST | `/api/1.1/logout` | |
| GET | `/api/1.1/status` (also `/api/1.2/status`) | `401`; when logged in returns board/controller/device/features/fw/network/system |
| GET, PUT | `/api/1.1/settings` | full camera config (analytics, av, controller, device, isp, net, nvr, osd, ...) |
| GET | `/api/1.2/manage` | `401` without a session (adoption endpoint, as in Keystone's AI Port) |
| POST | `/api/1.1/check`, `/api/1.1/firmware` | firmware validate / upload (multipart `fwfile`) |
| GET | `/api/1.1/reboot`, `/upgrade`, `/reset`, `/syslog`, `/support`, `/ap`, `/reset_image` | maintenance |
| GET | `/api/info`, `/api/1.x/info` | `500` (not implemented on cameras) |

Status response shape (from the UI's bundled mock, an older UVC Micro, so values are illustrative):

```json
{
  "board": {"hwaddr": "…", "mac": "…", "maxTimeoutFwUpdate": 150, "maxTimeoutReboot": 30, "name": "…"},
  "controller": {"controllerName": "", "host": "", "port": 0, "state": "WAITING_FOR_CONTROLLER_ADDRESS", "uri": ""},
  "device": {"firstTimeUse": false, "language": "en-US"},
  "features": {"ledIr": 1, "ledStatus": 1, "mic": 1, "speaker": 1, "sdmmc": 1, "wifi": 1},
  "fw": {"protocolVer": 48, "version": "…"},
  "hostName": "…",
  "network": {"ip": "…", "mask": "…", "gw": "…", "dns": "…", "nic": "…"},
  "system": {"cpu": 0, "loadavg": 0.5, "uptime": 1567}
}
```

The UI's settings mock shows camera streams serialized as `extendedFlv` to `tcp://127.0.0.1:7448`
(streams `s0`/`s1`/`s2`). That matters for the later video stage.

## Next: adoption

Protect adopts a camera over HTTPS on 443. It logs in (factory credentials) and posts the controller
address and token to `/api/1.2/manage`. Then the camera opens `wss://<console>:7442/camera/1.0/ws` and sends
`ubnt_avclient_hello`. Keystone's AI Port (`aiport.py`: `create_mgmt_app`, `_http_manage`,
`_connect_once`) implements the same flow and is the reference for stage 2.

## Adoption, as observed against Protect 7.4.114 (g6emu)

1. Protect `POST /api/1.2/manage` straight away (no prior `/login`), authenticating as `ui`/`ui` in the
   body. `mgmt` carries `hosts` (every console interface, `ip:7442`), `token`, `protocol: "wss"`,
   `mode: 0`, `nvr`, `controller: "Protect"`, `consoleId`, `consoleName`, and the `username`/`password`
   the device must accept from now on. `consoleId` equals the `0x26` discovery field of adopted devices.
   A `401` here surfaces in Protect as "API request to camera failed POST api/1.2/manage … 401".
2. Device opens `wss://<host>:7442/camera/1.0/ws?token=…` and sends `ubnt_avclient_hello`; Protect answers
   with `controllerName`, `controllerUuid` (= consoleId), `controllerVersion`, `protocolVersion: 67`.
3. Protect sends `ubnt_avclient_paramAgreement` (`enableStatusCodes: true`, `useHeartbeats: false`); the
   reply carries `authToken` and `features`. The device is adopted from here on.
4. Protect then calls `StopService {service: ssh}`, `NetworkStatus {}`, `ChangeVideoSettings {}` and
   `ChangeIspSettings {}`. Empty payloads ask for the current config. **Answering `{}` makes Protect close
   the link (code 1000) within a second**; a full video/audio/ISP block keeps it up.
5. Provisioning follows: `UpdateUsernamePassword`, `ChangeDeviceSettings` (timezone, name, analyticsMode),
   `ChangeOsdSettings`, `ChangeSoundLedSettings`, `ChangeTalkbackSettings`, `ChangeVideoSettings` (per channel),
   `ChangeSmartMotionSettings`, `ChangeClarityZones`, `ChangeAudioEventsSettings`, `AudioAgentChangeTuning`,
   `DisableLogging`, `SmartMotionTest`, `UpdateFaceDBRequest {uri}`, and `ubnt_avclient_timeSync` replies.

G6 Entry–specific RPCs seen (the entry screen and door features):

- `ChangeInterfaceSettings`: screen layout: `heading`, `subHeading`, `layout`, `callMethod` (`swipe`),
  `showTime`, `showWeather`, `showLogo`, `logoPath`, `bgPath`, `autoScanQrCode`, `timeFormat`, `temperatureUnit`.
- `ChangeBrightnessSettings`: `brightness`, `autoBrightness`.
- `ChangeSoundLedSettings`: besides LED/speaker, `ringVolume`, `welcomeType`, `language`,
  `allowThirdPartyNfcCards`, `screenOffTimeout`, `doorEntryMethod`, `showUnlockSchedule`, `doorId`, `doorName`.
- `ChangeTalkbackSettings`: two-way audio. AAC, mono, 22050 Hz, `typeIn: "serverudp"`, bound on UDP `7004`.
- `SendWeatherUpdate`: `iconCode`, `location`, `temperature`, `temperatureUnit`.

Next stage hooks:

- `GetRequest {what: "snapshot", uri: "https://<console>:7444/internal/camera-upload/<id>", quality, timeoutMs}`:
  Protect wants a JPEG uploaded to that URI (thumbnail/preview).
- `ChangeVideoSettings` with `video.videoN.avSerializer.destinations`: where to push each FLV stream.

## Real G6 Entry talking to Protect (2026-12-13)

Observed from a real G6 Entry adopted by Protect on our own network.

### The doorbell ring

Pressing the button sends, camera to Protect, on the normal control link:

```json
{"functionName": "MCUEventMessage", "payload": {"eventType": "EventRingButtonPressed"}}
```

Protect reacts at once with a `GetRequest {what: "snapshot"}`, a `ChangeVideoSettings` that points `video2`
(with Opus audio, `withOpus: true, opusSampleRate: 24000`) at `tcp://<connectionHost>:7550`, and the
camera asks for its Access configuration (`EventAccess {fn: GetAccessSettings | GetAccessKeys}`).
So, unlike generic cameras (which need Protect's `events/access/action` API, per reolink-unifi-protect),
an entry device rings Protect natively.

### Other findings

- Upgrade headers are `Camera-MAC`, `Camera-IP`, `Camera-Model: 0xa063`, `Camera-Firmware: 5.6.25` (semver only,
  not the full firmware string), `Device-ID`, `Adopted`.
- Real hello: `adoptionCode: ""`, `hwrev: 3`, `name: "UVC G6 Entry"`, `semver: "5.6.25"`; no `features` of its own
  beyond the full set, which it also sends as `EventFeatureFlagsUpdated` (`doorbell: true`, `speaker`, `mic`,
  `callManager`, `doorAccessConfig`, `packageCamera`, `audioCodecs: [aac, opus]`,
  `downScaleResolutions: [[2560,1920],[1408,1056]]`, the full `smartDetect` list, ...). Stored, without
  addresses, in `src/g6emu/data/g6_entry_hello.json`.
- Media goes to the host the camera believes is the console (`connectionHost`): snapshots to
  `https://<host>:7444/internal/camera-upload/<id>` and streams to `tcp://<host>:7550`.
- On a ring, Protect asks for a snapshot straight to the console on port 6666 (`https://<console>:6666/internal/camera-upload/...`),
  not via `connectionHost`.
- Pairing with an Access door over the network: Protect sends `DoorAccessKeyExchange` (hub id, hub NaCl public key and the
  Access keys); the camera answers `{"reader_nacl_pk": "<its NaCl public key>"}`, then Protect sends `ChangeAccessSettings`.
- With the camera paired that way (plugged into an ordinary PoE switch, not the hub), a ring reaches the Protect
  mobile app and the door can be unlocked from it (under the lock overview). Nothing about the unlock crosses the
  camera's control link: Access drives the hub directly.
- After a remote unlock the real hub also publishes an `AccessEvent` (uah.proto) to `/uctrl/<console>/device/<id>/access_event`:
  the `UserId` from `/relay/unlock`, `authentication_type: REMOTE_THROUGH_UAH`, `success: true`. Access writes the
  "Access Granted (Remote)" activity entry from it; the relay change on `action/change` alone logs nothing.
- The hub's exit-button input is `input_d1_button`, and its firmware has the `authentication_type` `REX`, which Access logs
  as "Access Granted (REX)". No press of a real hub's button was captured, so the empty `user_id` we send is an assumption.
- Camera-to-Protect events seen: `EventStreamChanged`, `EventFeatureFlagsUpdated`, `EventTeleportState`,
  `EventPoorNetwork`, `EventIspSceneStatus`, `EventIspSettingsChanged`, `EventAccessSettingsChanged`,
  `EventSDCardUnmounted`, `EventTransferRequestStatus`, `EventAccess`, `MCUEventMessage`.
- Protect-to-camera extras: `DoorAccessGetHubMac` (reply `{hub_mac: "000000000000"}` without an Access hub),
  `ChangeOverlaySettings`, `CustomSoundsOperation`, `PutRequest`, `AccessResponse`. The camera answers some
  changes with `DeferChangeVideoSettings`.
- **Protect sends an entry device the console's UniFi Access secrets** (NFC, Bluetooth, QR and wallet keys) in
  `AccessResponse`. The trace masks them; never commit raw traces.
