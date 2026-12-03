"""Music playback side of Xiaomi Voice Bridge.

Subsonic search/stream, Xiaomi real audioID lookup, TTS hints, the
player_play_music ubus call and the LAN HTTP stream view that relays
Subsonic audio to Xiaomi speakers.

Split out of __init__.py so the conversation poller / event source stays
small. Imported lazily from the parent's async_setup(), i.e. after the
parent module has finished loading, so the `from . import ...` below
cannot create a circular import.
"""
import asyncio
import hashlib
import json
import os
import random
import re
import string
import time
import urllib.parse

from aiohttp import ClientTimeout, web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import (
    _LOGGER,
    CMD_DEDUP_SEC,
    DOMAIN,
    DEFAULT_AUDIO_ID,
    MINA_BASE,
    PLAY_DEDUP_SEC,
    USER_AGENT,
    _cookies,
    _get_config,
    _match_voice_command,
    _miot_credentials,
    _save_state,
    _speaker_for_trigger,
)


def _rid():
    return "app_ios_" + "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(30))


def _lx_token(cfg):
    return hashlib.md5((cfg["password"] + cfg["salt"]).encode()).hexdigest()


def _tts_wait_seconds(text, cfg=None):
    """Estimate how long the speaker needs to finish speaking a TTS line.

    Xiaomi TTS speaks Chinese at roughly 4-5 chars/sec. The exact "playback
    finished" event is not exposed by the ubus API (songloft itself uses a
    fixed 3s delay), so we estimate from character count plus a tail margin.
    Configurable via 'tts_char_sec' (seconds per char) and 'tts_tail_sec'.
    """
    cfg = cfg or {}
    char_sec = float(cfg.get("tts_char_sec", 0.20))
    tail = float(cfg.get("tts_tail_sec", 0.4))
    n = len(re.sub(r"[\s，。！？、,.]", "", text or ""))
    return max(1.2, n * char_sec + tail)


def _lx_stream_url(song_id, cfg, raw=False, bitrate=None):
    """Build the lxserver /rest/stream URL.

    The client always declares a format and a bitrate so lxserver transcodes:
    a FLAC original (20MB+) is not playable on the speaker. raw=True exists for
    manual debugging only and is never used as an automatic fallback.
    """
    br = int(bitrate or cfg.get("stream_bitrate", 128) or 128)
    params = {
        "u": cfg["user"], "t": _lx_token(cfg), "s": cfg["salt"],
        "v": "1.16.1", "c": "ha", "id": song_id,
    }
    if not raw:
        params["format"] = "mp3"
        params["maxBitRate"] = str(br)
    return cfg["base_url"].rstrip("/") + "/stream?" + urllib.parse.urlencode(params)


def _sniff_audio_ct(data, fallback="audio/mpeg"):
    """Guess the audio MIME type from the first bytes of the stream."""
    head = (data or b"")[:12]
    if head[:4] == b"fLaC":
        return "audio/flac"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"):
        return "audio/mpeg"
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    return fallback


PRELOAD_DIR = "xiaomi_preload"
PRELOAD_KEEP_SEC = 3600
PRELOAD_MIN_BYTES = 64 * 1024
PRELOAD_MAX_BYTES = 40 * 1024 * 1024
PRELOAD_TIMEOUT_SEC = 150


def _safe_song_id(song_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(song_id or ""))[:120]


def preload_path(hass, song_id, bitrate=128):
    name = f"{_safe_song_id(song_id)}_{int(bitrate or 128)}.mp3"
    return os.path.join(hass.config.path(PRELOAD_DIR), name)


def _write_preload(path, data):
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _clean_preload(hass):
    folder = hass.config.path(PRELOAD_DIR)
    try:
        os.makedirs(folder, exist_ok=True)
        now = time.time()
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            try:
                if now - os.path.getmtime(path) > PRELOAD_KEEP_SEC:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def _looks_like_mp3(data):
    head = data[:12]
    return head[:3] == b"ID3" or head[:2] in (
        b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa",
        b"\xff\xe3", b"\xff\xe2",
    )


async def prefetch_song(hass, cfg, song):
    """Download the whole mp3 to disk so the next queue item starts instantly.

    Only the default mp3/bitrate is cached; failures fall back to the live
    stream view. The download runs in the background, never in the push path.
    """
    song_id = str(song.get("id") or "")
    if not song_id:
        return False
    bitrate = int(cfg.get("stream_bitrate", 128) or 128)
    path = preload_path(hass, song_id, bitrate)
    if os.path.isfile(path) and os.path.getsize(path) >= PRELOAD_MIN_BYTES:
        return True
    inflight = hass.data.setdefault(DOMAIN, {}).setdefault("_preload_inflight", set())
    if song_id in inflight:
        return False
    inflight.add(song_id)
    try:
        await hass.async_add_executor_job(_clean_preload, hass)
        session = async_get_clientsession(hass)
        buf = bytearray()
        async with session.get(
            _lx_stream_url(song_id, cfg),
            timeout=ClientTimeout(total=PRELOAD_TIMEOUT_SEC),
        ) as resp:
            if resp.status not in (200, 206):
                return False
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) >= PRELOAD_MAX_BYTES:
                    break
        if len(buf) < PRELOAD_MIN_BYTES or not _looks_like_mp3(bytes(buf[:12])):
            _LOGGER.info(
                "xiaomi_voice_bridge: preload skipped %s (%d bytes)", song_id, len(buf)
            )
            return False
        await hass.async_add_executor_job(_write_preload, path, bytes(buf))
        _LOGGER.info(
            "xiaomi_voice_bridge: preload ready %s (%d bytes)", song_id, len(buf)
        )
        return True
    except Exception as err:
        _LOGGER.debug("xiaomi_voice_bridge: preload %s failed: %s", song_id, err)
        return False
    finally:
        inflight.discard(song_id)


async def _post_mina(session, path, body, cloud):
    """Form-urlencoded POST to api2.mina.mi.com with Xiaomi account cookies."""
    async with session.post(
        MINA_BASE + path,
        data=body,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": await _cookies(cloud),
        },
        timeout=15,
    ) as resp:
        return await resp.text()


async def _probe_conversation_api(session, cloud, ent, device_id):
    """Compare conversation API with/without source=dialogu (diagnostic only)."""
    dev = getattr(ent, "xiaoai_device", None) or {}
    hardware = dev.get("hardware", "") if isinstance(dev, dict) else ""
    now = int(time.time() * 1000)
    results = []
    for label, url in [
        ("dialogu", f"https://userprofile.mina.mi.com/device_profile/v2/conversation?source=dialogu&hardware={hardware}&timestamp={now}&limit=3"),
        ("plain", f"https://userprofile.mina.mi.com/device_profile/v2/conversation?hardware={hardware}&timestamp={now}&limit=3"),
    ]:
        try:
            async with session.get(url, headers={
                "User-Agent": USER_AGENT,
                "Cookie": await _cookies(cloud) + f"; deviceId={device_id}",
            }, timeout=15) as r:
                txt = await r.text()
                rdt = json.loads(txt)
                if isinstance(rdt, str):
                    rdt = json.loads(rdt)
                dat = rdt.get("data") or {}
                if isinstance(dat, str):
                    dat = json.loads(dat)
                recs = dat.get("records") or []
                latest = recs[0].get("query") if recs else None
                t = recs[0].get("time") if recs else None
                results.append(f"{label}:HTTP{r.status}:n={len(recs)}:latest={latest!r}:t={t}")
        except Exception as err:
            results.append(f"{label}:ERR:{str(err)[:50]}")
    return results


async def _probe_tts_combos(session, cloud, device_id):
    """Try several TTS method/path combos; log code for each (diagnostic only)."""
    combos = [
        ("text_to_speech", "mibrain"),
        ("text_to_speech", "mediaplayer"),
        ("player_play_tts", "mediaplayer"),
        ("text_to_speech", "mibrain"),  # retry first to catch transient
    ]
    results = []
    for idx, (method, path) in enumerate(combos):
        body = urllib.parse.urlencode({
            "deviceId": device_id, "method": method, "path": path,
            "message": json.dumps({"text": f"测试{idx}"}, ensure_ascii=False),
            "requestId": _rid(),
        })
        try:
            rdt = json.loads(await _post_mina(session, "/remote/ubus", body, cloud))
            results.append(f"{method}/{path}={rdt.get('code')}:{rdt.get('message','')[:20]}")
        except Exception as err:
            results.append(f"{method}/{path}=ERR:{str(err)[:30]}")
        await asyncio.sleep(0.3)
    return results


async def _tts(session, cloud, device_id, text):
    """Speak a hint via Xiaomi TTS (songloft-equivalent, mibrain first)."""
    body = urllib.parse.urlencode({"deviceId": device_id, "method": "text_to_speech",
        "path": "mibrain", "message": json.dumps({"text": text}, ensure_ascii=False),
        "requestId": _rid()})
    try:
        rdt = json.loads(await _post_mina(session, "/remote/ubus", body, cloud))
        ok = (rdt.get("data") or {}).get("code") == 0
        if ok:
            _LOGGER.info("xiaomi_voice_bridge: tts '%s' -> ok resp=%s", text, json.dumps(rdt, ensure_ascii=False)[:200])
            return 0
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge tts mibrain failed: %s", err)
    # fallback: player_play_tts / mediaplayer
    body = urllib.parse.urlencode({"deviceId": device_id, "method": "player_play_tts",
        "path": "mediaplayer", "message": json.dumps({"text": text}, ensure_ascii=False),
        "requestId": _rid()})
    try:
        rdt = json.loads(await _post_mina(session, "/remote/ubus", body, cloud))
        _LOGGER.info("xiaomi_voice_bridge: tts(fallback) '%s' -> code=%s", text, rdt.get("code"))
        return rdt.get("code")
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge tts fallback failed: %s", err)
        return None


async def _search_audio_id(session, cloud, title, artist):
    """Search Xiaomi music for a real audioID (songloft's searchAudioId)."""
    query = f"{title}-{artist}" if artist else title
    if not query:
        return DEFAULT_AUDIO_ID
    body = urllib.parse.urlencode({
        "query": query, "queryType": "1", "offset": "0", "count": "6",
        "timestamp": str(int(time.time() * 1000)), "requestId": _rid(),
    })
    try:
        text = await _post_mina(session, "/music/search", body, cloud)
        songs = (json.loads(text).get("data") or {}).get("songList") or []
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge: /music/search failed: %s", err)
        return DEFAULT_AUDIO_ID

    if not songs:
        return DEFAULT_AUDIO_ID
    norm = lambda s: re.sub(r"\s+", "", (s or "")).lower()
    chosen = str(songs[0].get("audioID") or DEFAULT_AUDIO_ID)
    for song in songs:
        name = norm(song.get("name"))
        art = norm((song.get("artist") or {}).get("name"))
        if name == norm(title) and (not artist or artist.lower() in art):
            chosen = str(song.get("audioID") or chosen)
            break
    _LOGGER.info("xiaomi_voice_bridge: searchAudioId %r -> %s", query, chosen)
    return chosen


class XiaomiVoiceBridgeStreamView(HomeAssistantView):
    """Stream Subsonic audio through HA so Xiaomi speakers can play it.

    Xiaomi speakers reject external https URLs via ubus but accept LAN http URLs.
    This view pulls the Subsonic stream server-side and relays it live (no full
    download), with a .mp3 path and correct audio/mpeg Content-Type.
    """
    url = "/api/xiaomi_voice_bridge/stream/{song_id}.mp3"
    name = "api:xiaomi_voice_bridge:stream"
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def get(self, request, song_id):
        cfg = _get_config(self.hass)
        session = async_get_clientsession(self.hass)
        # fmt=raw -> untouched original stream (manual debugging only);
        # fmt=<kbps> -> lower-bitrate mp3 (safe fallback, still mp3).
        fmt = (request.query.get("fmt") or "").strip().lower()
        raw = fmt == "raw"
        bitrate = int(fmt) if (fmt.isdigit() and not raw) else None
        default_bitrate = int(cfg.get("stream_bitrate", 128) or 128)
        if not raw and (bitrate is None or bitrate == default_bitrate):
            cached = preload_path(self.hass, song_id, default_bitrate)
            if os.path.isfile(cached) and os.path.getsize(cached) >= PRELOAD_MIN_BYTES:
                _LOGGER.info("xiaomi_voice_bridge stream view: preloaded %s", song_id)
                return web.FileResponse(
                    cached,
                    headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store"},
                )
        upstream = _lx_stream_url(song_id, cfg, raw=raw, bitrate=bitrate)
        # Range passthrough: some speakers probe with Range; force transcode bitrate works with ranges
        headers = {}
        rng = request.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            resp = await session.get(upstream, headers=headers)
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge stream view: upstream error %s", err)
            return web.Response(status=502, text="upstream error")
        if resp.status not in (200, 206):
            _LOGGER.error("xiaomi_voice_bridge stream view: upstream HTTP %s", resp.status)
            resp.release()
            return web.Response(status=502, text="upstream status")
        ct = resp.headers.get("Content-Type", "")
        # Peek at the first chunk so the declared type matches the real payload
        # (lxserver returns application/octet-stream for untouched FLAC sources).
        first = b""
        try:
            first = await resp.content.readany()
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge stream view: upstream read error %s", err)
            resp.release()
            return web.Response(status=502, text="upstream empty")
        if not first:
            _LOGGER.error("xiaomi_voice_bridge stream view: empty upstream body for %s", song_id)
            resp.release()
            return web.Response(status=502, text="upstream empty")
        if not ct.startswith("audio/"):
            ct = _sniff_audio_ct(first, "audio/mpeg")
        out = web.StreamResponse(status=resp.status, headers={
            "Content-Type": ct,
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        })
        if "Content-Range" in resp.headers:
            out.headers["Content-Range"] = resp.headers["Content-Range"]
        try:
            await out.prepare(request)
            if first:
                await out.write(first)
            async for chunk in resp.content.iter_chunked(65536):
                await out.write(chunk)
            await out.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            resp.release()
        return out


# Stop/pause phrases handled by the ubus stop listener. Kept separate from the
# play service's exclude_keywords on purpose: a stop command should actively
# stop whatever the plugin pushed, not just be ignored.
STOP_PHRASES = (
    "停止播放", "暂停播放", "停止音乐", "暂停音乐", "停止歌曲", "暂停歌曲",
    "别播了", "不播了", "别唱了", "停一下", "别放了", "不要播放", "停播",
)


async def _ubus_play_operation(session, cloud, device_id, action):
    """Send ubus player_play_operation (same channel as player_play_music).

    songloft uses method=player_play_operation, path=mediaplayer with
    message={"action": "stop"|"pause", "media": "app_ios"}. This is what
    actually stops a third-party stream pushed by player_play_music; the
    MIOT pause action on the media_player entity does not reliably do so.
    """
    message = {"action": action, "media": "app_ios"}
    body = urllib.parse.urlencode({
        "deviceId": device_id,
        "method": "player_play_operation",
        "path": "mediaplayer",
        "message": json.dumps(message, ensure_ascii=False),
        "requestId": _rid(),
    })
    text = await _post_mina(session, "/remote/ubus", body, cloud)
    rdt = json.loads(text)
    ok = rdt.get("code") == 0 and (rdt.get("data") or {}).get("code") == 0
    _LOGGER.info("xiaomi_voice_bridge: ubus %s device=%s ok=%s resp=%s",
                 action, device_id, ok, json.dumps(rdt, ensure_ascii=False)[:200])
    return ok


async def async_handle_stop_command(hass, command, speaker):
    """Stop playback on `speaker` if `command` is a stop/pause phrase."""
    command = (command or "").strip()
    cfg = _get_config(hass)
    stop_phrases = tuple(p.strip() for p in str(cfg.get("stop_keywords") or "").split(",") if p.strip()) or STOP_PHRASES
    if not any(p in command for p in stop_phrases):
        return False
    speaker = (speaker or "").strip()
    if not speaker:
        speakers = cfg.get("speakers") or [cfg.get("speaker")]
        speaker = speakers[0] if speakers else ""
    cloud, device_id, diag = _miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        _LOGGER.warning("xiaomi_voice_bridge stop: no creds/device for %s (%s)", speaker, diag)
        return False
    session = async_get_clientsession(hass)
    try:
        await _ubus_play_operation(session, cloud, device_id, "stop")
        return True
    except Exception as err:
        _LOGGER.error("xiaomi_voice_bridge stop failed for %s: %s", speaker, err)
        return False


async def push_song(hass, session, cfg, cloud, device_id, speaker, song,
                    announce=True, announcement=None):
    """Push a single song {id,title,artist} to a speaker via ubus.

    Shared by the point-song service and the playlist queue. Returns True if
    the ubus player_play_music call succeeded (code=0 and data.code=0).
    """
    song_id = str(song.get("id") or "")
    title = song.get("title") or ""
    artist = song.get("artist") or ""
    if not song_id:
        _LOGGER.warning("xiaomi_voice_bridge push_song: empty song id")
        return False
    local_host = str(cfg.get("local_host") or "http://127.0.0.1:8123").rstrip("/")
    local_url = f"{local_host}/api/xiaomi_voice_bridge/stream/{song_id}.mp3"
    # No pre-push probe: it used to wait up to 5s x2 for the first byte, then
    # still pushed the same URL. The stream view handles empty upstreams instead.
    _LOGGER.info("xiaomi_voice_bridge: stream URL %s", local_url)

    async def _announce():
        # announce_mode: full = speak the whole line then wait; short = brief
        # "稍后" hint with tiny wait; off = no TTS at all (lowest latency).
        mode = str(cfg.get("announce_mode") or "short").lower()
        if mode not in ("off", "short", "full"):
            mode = "short"
        if mode == "off":
            return
        if mode == "short":
            text = "稍后"
            await _tts(session, cloud, device_id, text)
            wait_s = 0.6
        else:
            text = announcement or (f"即将播放{artist}的{title}" if artist else f"即将播放{title}")
            await _tts(session, cloud, device_id, text)
            wait_s = _tts_wait_seconds(text, cfg)
        _LOGGER.info("xiaomi_voice_bridge: announce_mode=%s wait %.2fs for %r", mode, wait_s, text)
        if wait_s > 0:
            await asyncio.sleep(wait_s)

    # audioID search and TTS are independent -> run concurrently to cut latency.
    if announce:
        audio_id, _ = await asyncio.gather(
            _search_audio_id(session, cloud, title, artist),
            _announce(),
        )
    else:
        audio_id = await _search_audio_id(session, cloud, title, artist)

    music = {
        "payload": {
            "audio_type": "MUSIC",
            "audio_items": [{
                "item_id": {
                    "audio_id": audio_id,
                    "cp": {"album_id": "-1", "episode_index": 0, "id": "355454500", "name": "xiaowei"},
                },
                "stream": {"url": local_url},
            }],
            "list_params": {"listId": "-1", "loadmore_offset": 0, "origin": "xiaowei", "type": "MUSIC"},
        },
        "play_behavior": "REPLACE_ALL",
    }
    message = {"startaudioid": audio_id, "music": json.dumps(music, ensure_ascii=False)}
    body = urllib.parse.urlencode({
        "deviceId": device_id,
        "method": "player_play_music",
        "path": "mediaplayer",
        "message": json.dumps(message, ensure_ascii=False),
        "requestId": _rid(),
    })
    try:
        text = await _post_mina(session, "/remote/ubus", body, cloud)
        rdt = json.loads(text)
        ok = rdt.get("code") == 0 and (rdt.get("data") or {}).get("code") == 0
        _LOGGER.info(
            "xiaomi_voice_bridge: push %r audioID=%s url=%s code=%s data.code=%s ok=%s",
            title, audio_id, local_url, rdt.get("code"), (rdt.get("data") or {}).get("code"), ok,
        )
        return ok
    except Exception as err:
        _LOGGER.error("xiaomi_voice_bridge: player_play_music failed: %s", err)
        return False


async def async_setup(hass):
    """Register the LAN stream view, the play service and the voice listener."""
    hass.http.register_view(XiaomiVoiceBridgeStreamView(hass))

    from . import playlist_player

    async def _on_voice_command(event):
        data = event.data or {}
        command = data.get("command")
        speaker = data.get("speaker")
        if not command:
            return
        # De-dup the same utterance delivered twice (poller + xiaomi_miot sensor).
        # Only the point-song service had this guard, so a doubly-delivered
        # "下一首" advanced the queue twice.
        recent_cmds = hass.data.setdefault(DOMAIN, {}).setdefault("_cmd_recent", {})
        dedup_key = f"{data.get('device_id') or speaker}|{command}"
        now_wall = time.time()
        if now_wall - float(recent_cmds.get(dedup_key) or 0) < CMD_DEDUP_SEC:
            _LOGGER.debug("xiaomi_voice_bridge: skip duplicate utterance %r", command)
            return
        recent_cmds[dedup_key] = now_wall
        if len(recent_cmds) > 200:
            cutoff = now_wall - 120
            for k, ts in list(recent_cmds.items()):
                if ts < cutoff:
                    recent_cmds.pop(k, None)
        # Stop always wins: clear any active queue and halt playback.
        stopped = await async_handle_stop_command(hass, command, speaker)
        if stopped:
            await playlist_player.stop_queue(hass, speaker or "")
            return
        # Playlist / next / previous / shuffle / favorite / pause.
        try:
            await playlist_player.handle_command(hass, command, speaker)
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge playlist command failed: %s", err)

    hass.bus.async_listen("xiaomi_voice_command", _on_voice_command)

    async def play(call: ServiceCall) -> None:
        cfg = _get_config(hass)
        trigger_entity = (call.data.get("trigger_entity") or "").strip()
        command = (call.data.get("command") or "").strip()

        # The poller fires the event AND calls this service for every utterance.
        # Playlist/control commands are handled by the event listener; skip them
        # here so we never say "正在搜索" or push a bogus single song for them.
        if command:
            from . import playlist_player
            if playlist_player.is_playlist_or_control(command, cfg):
                _LOGGER.debug("xiaomi_voice_bridge.play: skip playlist/control command %r", command)
                return

        # Keyword source: explicit keyword wins; otherwise match command against configured rules
        keyword = (call.data.get("keyword") or "").strip()
        artist_hint = (call.data.get("artist") or "").strip()
        if not keyword and not artist_hint and command:
            matched = _match_voice_command(command, cfg)
            if matched is None:
                _LOGGER.debug("xiaomi_voice_bridge: command %r did not match configured keywords", command)
                return
            keyword, artist_hint = matched
        if not keyword and not artist_hint:
            _LOGGER.warning("xiaomi_voice_bridge.play: empty keyword")
            return

        # Pick the speaker that heard the command (fallback to first configured)
        speaker = (call.data.get("speaker_override") or "").strip() or _speaker_for_trigger(hass, cfg, trigger_entity)

        # 0) Resolve Xiaomi creds + speaker device id (miot entity or config entry)
        cloud, device_id, diag = _miot_credentials(hass, speaker)
        if cloud is None or not device_id:
            _LOGGER.error(
                "xiaomi_voice_bridge: cannot resolve Xiaomi creds/device for %s "
                "(entity_found=%s creds_from=%s dev_from=%s). "
                "Check xiaomi_miot is loaded and logged in.",
                speaker, diag.get("entity"), diag.get("creds_from"), diag.get("dev_from"),
            )
            return
        _LOGGER.debug("xiaomi_voice_bridge: creds_from=%s dev_from=%s", diag.get("creds_from"), diag.get("dev_from"))

        # De-dup: the fast poller and the slow xiaomi_miot sensor automation may
        # both deliver the same utterance. Skip repeats within a short window.
        # Persisted to disk so an HA restart cannot replay an old command.
        now_wall = time.time()
        recent = hass.data.setdefault(DOMAIN, {}).setdefault("_play_recent", {})
        dedup_key = f"{device_id}|{command}"
        last_ts = recent.get(dedup_key, 0)
        if not isinstance(last_ts, (int, float)):
            last_ts = 0
        if now_wall - last_ts < PLAY_DEDUP_SEC:
            _LOGGER.debug("xiaomi_voice_bridge: skip duplicate %r from %s (%.1fs ago)",
                          command, speaker, now_wall - last_ts)
            return
        recent[dedup_key] = now_wall
        await _save_state(hass)

        # 1) Search hint TTS — interrupt Xiaoai's native playback ASAP
        session = async_get_clientsession(hass)
        tts_code = await _tts(session, cloud, device_id, "正在搜索，请稍候")
        _LOGGER.info("xiaomi_voice_bridge: probe speaker=%s xiaoai_id=%s tts_code=%s", speaker, device_id, tts_code)
        if call.data.get("probe_only"):
            combos = await _probe_tts_combos(session, cloud, device_id)
            _LOGGER.info("xiaomi_voice_bridge: probe COMBOS %s -> %s", speaker, " | ".join(combos))
            ents = hass.data.get("xiaomi_miot", {}).get("entities", {})
            pent = ents.get(speaker)
            conv = await _probe_conversation_api(session, cloud, pent, device_id)
            _LOGGER.info("xiaomi_voice_bridge: probe CONV %s -> %s", speaker, " | ".join(conv))
            return

        # 2) Subsonic search -> song id + title/artist
        query = f"{artist_hint} {keyword}" if artist_hint and keyword else (keyword or artist_hint)
        params = {
            "u": cfg["user"], "t": _lx_token(cfg), "s": cfg["salt"],
            "v": "1.16.1", "c": "ha", "query": query, "songCount": "20",
        }
        try:
            async with session.get(
                cfg["base_url"].rstrip("/") + "/search3?" + urllib.parse.urlencode(params), timeout=10
            ) as resp:
                xml = await resp.text()
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge search3 failed: %s", err)
            return
        tags = re.findall(r"<song\s+([^>]+)/>", xml)
        if not tags:
            _LOGGER.warning("xiaomi_voice_bridge: no result for %r", query)
            return
        attr = lambda a, k: (re.search(r'\b%s="([^"]*)"' % k, a) or [None, ""])[1]
        # Prefer exact artist match when the user named an artist; then title match; then local_*.
        chosen_tag = None
        if artist_hint:
            for t in tags:
                if artist_hint in attr(t, "artist") and (not keyword or keyword in attr(t, "title")):
                    chosen_tag = t
                    break
        if chosen_tag is None and keyword:
            for t in tags:
                if keyword in attr(t, "title"):
                    chosen_tag = t
                    break
        if chosen_tag is None:
            local_matches = [t for t in tags if attr(t, "id").startswith("local_")]
            chosen_tag = (local_matches or tags)[0]
        song_id = attr(chosen_tag, "id")
        title = attr(chosen_tag, "title") or keyword
        artist = attr(chosen_tag, "artist") or ""
        _LOGGER.info("xiaomi_voice_bridge: picked song id=%s title=%r artist=%r (query=%r)", song_id, title, artist, query)

        # 3+4) Push the song (audioID lookup + LAN stream + TTS + ubus), shared
        #      with playlist playback. Track it as a single-song queue so the
        #      watcher STOPS at the end instead of letting the speaker loop it.
        from . import playlist_player
        await playlist_player.stop_queue(hass, speaker)
        song = {"id": song_id, "title": title, "artist": artist}
        ok = await push_song(hass, session, cfg, cloud, device_id, speaker, song)
        if ok:
            playlist_player.start_single_queue(hass, speaker, song)

    hass.services.async_register(DOMAIN, "play", play)
