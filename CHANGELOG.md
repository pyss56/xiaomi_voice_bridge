# Changelog

Incident notes and release history for Xiaomi Voice Bridge. The README keeps
the install/usage surface; the "why" lives here.

## 2026-12-06 — 1.1.10

Playback target is now bound to the speaker that actually heard the command.

- **"谁发起谁播放"**: removed the `speakers[0]` fallback from the play/stop
  routing. When a voice command has no originating speaker, the bridge now
  skips instead of guessing the first checked speaker, so a command spoken on
  one device can no longer start or stop playback on a different one.
- The UI "speakers" checkboxes remain a discovery/selection aid only; they are
  not a playback-routing priority.

## 2026-12-05 — 1.1.9

Stream and config hardening, driven by "playlist plays then fails" reports.

- **Stream view caches while playing**: bytes relayed to the speaker are teed
  into `xiaomi_preload/*.part` and atomically promoted only when the whole
  track arrived and the mp3 header is valid; an aborted relay drops the part
  file. Playback never waits for the cache, so the first track of a playlist
  still starts immediately, and the next track hits a ready local file.
- **Config flow**: the default `local_host` is a LAN address instead of
  `http://127.0.0.1:8123` (speakers used to pull the stream from themselves);
  pre-selected speakers are filtered against the live `media_player` list so a
  hard-coded placeholder can no longer be submitted; `stream_bitrate` is a
  numeric field (32-320), fixing `expected str` when the UI submits a string.
- **ubus calls are serialised per device** (`asyncio.Lock`, matching
  songloft's ubus queue), and only `data.code != 0` counts as failure.
- **Push falls back** to `player_play_url` when `player_play_music` is
  rejected; TTS walks `xiaomi_miot.intelligent_speaker` →
  `player_play_tts` → `mibrain/text_to_speech`, with a start margin before the
  announce wait.

## 2026-12-03 — 1.1.8

Added `xiaomi_voice_bridge.parse_time` (response-only service). It turns a
Chinese time phrase into an absolute local datetime so automations can schedule
appliances without re-implementing date parsing in Jinja:

- dates: 今天 / 今晚 / 明天 / 明早 / 后天 / 大后天 / 周X / 下周X;
- times: `6:30`, `6点半`, `18点30`, `下午3点`, `晚上8点`, `中午1点`;
- relative: `半小时后`, `2小时后`, `10分钟后`;
- refuses anything beyond 7 days (`too_far`) and explicit dates such as
  `12月5日` (`unsupported_date`) instead of guessing;
- a time that already passed *today* returns `past: true` so the caller can ask
  instead of silently rolling to tomorrow.

Pure parser (`appliance_time.py`), no HA imports, unit-testable with plain
Python.

## 2026-12-02 — latency

Symptom: after "播放歌单三石" the speaker said "稍后" and then waited roughly
10-16 seconds before audio; "下一首" took about 12-13 seconds; one track failed
with `stream view: empty upstream body`.

Root cause: `push_song` probed the mp3 stream twice (5s each) before every push,
but the probe result no longer changed the URL, so it only added latency. The
queue watcher and a near-simultaneous voice "next" could also both advance.

Changes:

- removed the pre-push probe; the URL is pushed immediately;
- preload the next queue song to `/config/xiaomi_preload/<id>_<kbps>.mp3` in the
  background, and let the stream view serve it when complete (falls back to the
  live relay on any failure);
- `_advance` ignores a second advance within 1s, covering watcher auto-advance
  racing a voice "next";
- single-song playback has no next item, so it is not preloaded.

## 2026-12-02 — empty stream body

Symptom: point-song occasionally played nothing; HA log showed
`stream view: empty upstream body` and `upstream error ... [Connection reset by peer]`.

Root cause (two independent faults):

1. The upstream handed a third-party CDN direct link over as a 302. The HA host could
   not reach that CDN hop (TLS reset), so the relay had nothing to forward.
2. lxserver sends `200` before ffmpeg produces data, so a failed transcode surfaced as
   "200 + 0 bytes". The probe treated that as usable and fell back to the original
   stream, which is normally FLAC (20MB+) and unplayable on the speaker.

Changes:

- probe timeout `1.8s -> 5.0s` (cold transcode first byte measured 0.26-1.23s);
- removed the automatic fall back to the untouched original stream;
- fallback is now a single retry with the same mp3 request (failures are usually transient);
- `?fmt=raw` is kept for manual debugging only; `?fmt=<kbps>` added for ad-hoc bitrate override;
- bitrate is never lowered as a fallback: measured TTFB rises to 7-10s below 128k.

The client always declares `format=mp3` plus `maxBitRate`, so transcoding stays a
server-side responsibility (verified: mp3/128 -> 128kbps, raw -> FLAC, same duration).

When the server side cannot serve the request, prefer letting the relay report the error
over silently degrading to a format the speaker cannot decode.
