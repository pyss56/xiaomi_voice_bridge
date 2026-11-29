# Xiaomi Voice Bridge

Home Assistant custom integration that:

1. Polls Xiaomi XiaoAI speaker conversation records in real time (~2s) using existing `xiaomi_miot` credentials.
2. Broadcasts every voice command as a HA event `xiaomi_voice_command` (contract: `command`, `speaker`, `device_id`, `timestamp`).
3. Handles song requests via the `xiaomi_voice_bridge.play` service (Subsonic / lxserver search + Xiaomi audioID + LAN stream relay).

## Install

Copy `custom_components/xiaomi_voice_bridge/` into your HA config directory, then restart HA and add the integration from Settings -> Devices & Services.

## Event consumers

```yaml
triggers:
  - platform: event
    event_type: xiaomi_voice_command
```

`trigger.event.data.command` holds the recognized text, `trigger.event.data.speaker` the triggering speaker entity.

## Configuration

Configure Subsonic base URL / credentials / speakers / local_host (HA LAN base URL, e.g. http://127.0.0.1:8123) in the integration options UI. Real credentials stay in HA local .storage, never in this repo.
