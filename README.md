# Xiaomi Voice Bridge

Home Assistant custom integration that:

1. Polls Xiaomi XiaoAI speaker conversation records in real time (~2s) using existing `xiaomi_miot` credentials.
2. Broadcasts every voice command as a HA event `xiaomi_voice_command` (contract: `command`, `speaker`, `device_id`, `timestamp`).
3. Handles song requests via the `xiaomi_voice_bridge.play` service (Subsonic / lxserver search + Xiaomi audioID + LAN stream relay).

## Layout

- `__init__.py` — conversation poller, de-dup state, `xiaomi_voice_command` event, config lifecycle, `parse_time` service.
- `music_player.py` — `xiaomi_voice_bridge.play` service, TTS / audioID lookup, the LAN MP3 stream view, ubus stop, and voice-command dispatch.
- `playlist_player.py` — Subsonic playlist discovery, per-speaker queue, ubus playback-status polling with auto-advance, and playlist voice controls.
- `appliance_time.py` — pure Chinese time-phrase parser used by `parse_time` (stdlib only, unit-testable).

## Voice commands

- `播放<歌名>` / `点歌<歌名>` — single-song playback.
- `播放歌单<名称>` / `随机播放歌单<名称>` — play a playlist (my playlists and shared/leaderboard playlists are searched by name; "random" shuffles the queue).
- `下一首` / `上一首` — skip within the active queue.
- `暂停` — pause (queue watcher won't advance while paused).
- `停止播放` — stop and clear the queue.
- `收藏` — star the current song into "我喜爱" (Subsonic `star`).
- Auto-advance uses `player_get_play_status` (`play_song_detail.position/duration`) rather than a fixed timer, so a pause or manual stop never triggers the next song.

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

## Release

Marketplace installs are version based: a new commit alone does not show up as an update, a
GitHub **Release whose tag equals `manifest.json`'s `version`** does.

`.github/workflows/release.yml` creates that release automatically when `main` is pushed with
a version that has no release yet, and warns when `custom_components/**` changed without a
version bump.

Preferred way to publish, from the repository root:

```sh
node scripts/release.mjs                    # 1.1.3 -> 1.1.4, commit, push, wait for the release
node scripts/release.mjs --minor            # 1.2.0
node scripts/release.mjs --set 2.0.0 --notes "describe the change"
node scripts/release.mjs --dry-run          # checks only
```

The script verifies the release really exists (draft or pre-release counts as failure) before
it reports success. Optionally `--ha` refreshes the Home Assistant Marketplace entry and
prints the resulting version state; `--ha --install` also installs it (restart HA afterwards).
`--ha` needs `HA_URL` plus `HA_TOKEN` or `HA_TOKEN_FILE`, and no address or token is stored
in this repository.

## Event consumers

```yaml
triggers:
  - platform: event
    event_type: xiaomi_voice_command
```

`trigger.event.data.command` holds the recognized text, `trigger.event.data.speaker` the triggering speaker entity.

## Configuration

Configure Subsonic base URL / credentials / speakers / local_host (HA LAN base URL, e.g. http://127.0.0.1:8123) in the integration options UI. Real credentials stay in HA local .storage, never in this repo.

## Services

- `xiaomi_voice_bridge.play` — music dispatch used by the poller internally.
- `xiaomi_voice_bridge.parse_time` — response-only, side-effect free: parse a
  Chinese time phrase into an absolute local datetime.

```yaml
- action: xiaomi_voice_bridge.parse_time
  data:
    text: "明天早上六点半"
  response_variable: parsed
# parsed: {ok: true, datetime: "2026-12-04 06:30:00", label: "明天 06:30", past: false}
```

Dates: 今天 / 今晚 / 明天 / 明早 / 后天 / 大后天 / 周X / 下周X. Times: `6:30`,
`6点半`, `18点30`, `下午3点`, `晚上8点`, `中午1点`. Relative: `半小时后`,
`2小时后`, `10分钟后`.

Failures return `{"ok": false, "reason": ...}` with `no_time`, `too_far`
(longer than 7 days) or `unsupported_date` (e.g. `12月5日`). A time that already
passed today returns `past: true` rather than silently rolling to tomorrow.

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## Acknowledgements

- The overall architecture and voice-command dispatch flow draws heavy inspiration from [songloft-org/songloft](https://github.com/songloft-org/songloft). Many thanks to the project for demonstrating how to bridge Xiaomi speaker events and HA automations cleanly.

