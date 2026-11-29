# Xiaomi Voice Bridge

Home Assistant custom integration that:

1. Polls Xiaomi XiaoAI speaker conversation records in real time (~2s) using existing `xiaomi_miot` credentials.
2. Broadcasts every voice command as a HA event `xiaomi_voice_command` (contract: `command`, `speaker`, `device_id`, `timestamp`).
3. Handles song requests via the `xiaomi_voice_bridge.play` service (Subsonic / lxserver search + Xiaomi audioID + LAN stream relay).

## Layout

- `__init__.py` — conversation poller, de-dup state, `xiaomi_voice_command` event, config lifecycle.
- `music_player.py` — `xiaomi_voice_bridge.play` service, TTS / audioID lookup and the LAN MP3 stream view.

## Install

Copy `custom_components/xiaomi_voice_bridge/` into your HA config directory, then restart HA and add the integration from Settings -> Devices & Services.

## Deploy from GitHub

Publishing = commit + push here. Deploying = pull from GitHub on the HA host:

```sh
git clone --depth 1 https://github.com/pyss56/xiaomi_voice_bridge.git <cache-dir>   # first time
git -C <cache-dir> fetch --depth 1 origin main && git -C <cache-dir> reset --hard origin/main  # updates
cp -f <cache-dir>/custom_components/xiaomi_voice_bridge/* <HA_CONFIG>/custom_components/xiaomi_voice_bridge/
cp -f <cache-dir>/custom_components/xiaomi_voice_bridge/translations/* <HA_CONFIG>/custom_components/xiaomi_voice_bridge/translations/
rm -rf <HA_CONFIG>/custom_components/xiaomi_voice_bridge/__pycache__
# restart HA
```

Real credentials always stay in HA local `.storage`, never in this repo.

## Event consumers

```yaml
triggers:
  - platform: event
    event_type: xiaomi_voice_command
```

`trigger.event.data.command` holds the recognized text, `trigger.event.data.speaker` the triggering speaker entity.

## Configuration

Configure Subsonic base URL / credentials / speakers / local_host (HA LAN base URL, e.g. http://127.0.0.1:8123) in the integration options UI. Real credentials stay in HA local .storage, never in this repo.
