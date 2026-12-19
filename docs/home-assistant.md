# Ringing the emulated G6 Entry

The emulator exposes a small control API (default port `8099`):

| Method | Path | Auth | Result |
| --- | --- | --- | --- |
| `POST` | `/ring` | `Authorization: Bearer <token>` | Sends Protect `MCUEventMessage {eventType: EventRingButtonPressed}`, exactly what a real G6 Entry sends. `200` on success, `503` when not connected to Protect. |
| `GET` | `/health` | none | `{"adopted": bool, "connected": bool}` |

The token is created on first start in `state/control.token`.

## From a terminal

```bash
uv run g6emu ring                                   # reads the token from state/
curl -X POST -H "Authorization: Bearer $(cat state/control.token)" http://127.0.0.1:8099/ring
```

## From Home Assistant

Put the token in `secrets.yaml`, so the Authorization header stays out of the main configuration:

```yaml
# secrets.yaml
g6emu_ring_auth: "Bearer <contents of state/control.token>"
```

```yaml
# configuration.yaml
rest_command:
  g6emu_ring:
    url: "http://<emulator host>:8099/ring"
    method: post
    headers:
      Authorization: !secret g6emu_ring_auth
    timeout: 5
```

Automation: press the emulated doorbell when the Dahua doorbell button fires. Replace the trigger
with your Dahua entity, for example a `binary_sensor` that turns `on` on a press, or an `event` entity:

```yaml
automation:
  - alias: "Dahua doorbell rings UniFi Protect (G6 Entry emulator)"
    mode: single
    max_exceeded: silent
    trigger:
      - platform: state
        entity_id: binary_sensor.<dahua_doorbell_button>
        to: "on"
    action:
      - service: rest_command.g6emu_ring
      - delay: "00:00:05"   # debounce: one ring per press
```

Home Assistant must reach the emulator host on TCP `8099`. On macOS, allow incoming connections for
Python if the firewall asks.
