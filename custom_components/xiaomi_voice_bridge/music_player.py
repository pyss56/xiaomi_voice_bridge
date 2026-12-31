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
    STOP_SETTLE_SEC,
    USER_AGENT,
    _cfg_on,
    _cookies,
    _get_config,
    _match_voice_command,
    async_miot_credentials,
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
    start = float(cfg.get("tts_start_sec", 0.8))
    n = len(re.sub(r"[\s，。！？、,.]", "", text or ""))
    return max(1.6, n * char_sec + tail + start)


def _lx_stream_url(song_id, cfg, raw=False, bitrate=None):
    """Build the lxserver /rest/stream URL.

    The client declares format=mp3 and maxBitRate=320 (a cap, not an exact
    bitrate): lxserver picks the best source <= 320k and downgrades if needed,
    without invoking ffmpeg transcoding. raw=True exists for manual debugging
    only and is never used as an automatic fallback.
    """
    br = int(bitrate or cfg.get("stream_bitrate", 320) or 320)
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


def preload_path(hass, song_id, bitrate=320):
    name = f"{_safe_song_id(song_id)}_{int(bitrate or 320)}.mp3"
    return os.path.join(hass.config.path(PRELOAD_DIR), name)


def _write_preload(path, data):
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _open_part(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return open(path, "wb")


def _commit_part(part, target):
    """Atomically promote a fully relayed stream to the preload cache."""
    try:
        size = os.path.getsize(part)
        if size < PRELOAD_MIN_BYTES or size > PRELOAD_MAX_BYTES:
            os.remove(part)
            return False
        with open(part, "rb") as f:
            head = f.read(12)
        if not _looks_like_mp3(head):
            os.remove(part)
            return False
        os.replace(part, target)
        return True
    except OSError:
        return False


def _drop_part(part):
    try:
        os.remove(part)
    except OSError:
        pass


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


# lxserver 的 maxBitRate 是「上限 + 向下兼容降级」：请求 320k 会在 ≤320k 内
# 选最优可用档（有 320k 取 320k，只有 128k 降到 128k），且不会触发 ffmpeg
# 转码（isQualityOverCap 仅在实测音质 > 上限时才为真）。因此默认直接请求
# 320k 封顶，既避开 128k 请求在有 320k 源时强制转码的旧问题，也免去每首歌
# 先撞一次转码再重试的首播延迟。raw（原始 FLAC）仅留 fmt=raw 手动调试，
# 不作为自动兜底（小爱多款机型不支持 FLAC）。只缓存合法的 mp3。
PRELOAD_FALLBACKS = [(False, 320)]


async def prefetch_song(hass, cfg, song):
    """Download the whole mp3 to disk so the next queue item starts instantly.

    Tries the configured bitrate first, then the no-transcode fallbacks so a
    broken upstream transcode never leaves the next queue item empty. The
    download runs in the background, never in the push path.
    """
    song_id = str(song.get("id") or "")
    if not song_id:
        return False
    bitrate = int(cfg.get("stream_bitrate", 320) or 320)
    inflight = hass.data.setdefault(DOMAIN, {}).setdefault("_preload_inflight", set())
    if song_id in inflight:
        return False
    inflight.add(song_id)
    try:
        await hass.async_add_executor_job(_clean_preload, hass)
        session = async_get_clientsession(hass)
        for c_raw, c_br in PRELOAD_FALLBACKS:
            eff_br = c_br if c_br is not None else bitrate
            path = preload_path(hass, song_id, eff_br)
            if os.path.isfile(path) and os.path.getsize(path) >= PRELOAD_MIN_BYTES:
                return True
            buf = bytearray()
            try:
                async with session.get(
                    _lx_stream_url(song_id, cfg, raw=c_raw, bitrate=c_br),
                    timeout=ClientTimeout(total=PRELOAD_TIMEOUT_SEC),
                ) as resp:
                    if resp.status not in (200, 206):
                        continue
                    async for chunk in resp.content.iter_chunked(65536):
                        buf.extend(chunk)
                        if len(buf) >= PRELOAD_MAX_BYTES:
                            break
            except Exception as err:
                _LOGGER.debug("xiaomi_voice_bridge: preload %s failed: %s", song_id, err)
                continue
            if len(buf) < PRELOAD_MIN_BYTES or not _looks_like_mp3(bytes(buf[:12])):
                _LOGGER.info(
                    "xiaomi_voice_bridge: preload skipped %s raw=%s br=%s (%d bytes)",
                    song_id, c_raw, eff_br, len(buf),
                )
                continue
            await hass.async_add_executor_job(_write_preload, path, bytes(buf))
            _LOGGER.info(
                "xiaomi_voice_bridge: preload ready %s br=%s (%d bytes)",
                song_id, eff_br, len(buf),
            )
            return True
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


# --- ubus serialisation (songloft's ubusQueues) ---------------------------
# Every ubus call aimed at one speaker must finish before the next one starts:
# TTS, music push and pause share a single device-side player. Firing them
# concurrently (gather) let a push land while the announcement was still
# being rendered, so the two cut each other off.
_UBUS_LOCKS = {}


def _device_lock(device_id):
    lock = _UBUS_LOCKS.get(device_id)
    if lock is None:
        lock = asyncio.Lock()
        _UBUS_LOCKS[device_id] = lock
    return lock


async def _ubus(session, cloud, device_id, method, path, message):
    """Serialised ubus call. Returns the parsed response dict, or None."""
    body = urllib.parse.urlencode({
        "deviceId": device_id,
        "method": method,
        "path": path,
        "message": json.dumps(message, ensure_ascii=False),
        "requestId": _rid(),
    })
    async with _device_lock(device_id):
        try:
            text = await _post_mina(session, "/remote/ubus", body, cloud)
            return json.loads(text)
        except Exception as err:
            _LOGGER.warning(
                "xiaomi_voice_bridge: ubus %s/%s failed: %s", path, method, err
            )
            return None


def _dev_ok(rdt):
    """songloft's isDeviceResultOK: only data.code != 0 counts as a failure.

    The outer envelope is the cloud proxy's own code; the device verdict lives
    in data.code. Requiring both to be 0 used to report failures for calls the
    speaker had actually accepted.
    """
    if not isinstance(rdt, dict):
        return False
    return (rdt.get("data") or {}).get("code", 0) == 0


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


async def _tts(hass, session, cloud, device_id, speaker, text):
    """Speak a hint via Xiaomi TTS, three tiers like songloft's textToSpeech().

    1. xiaomi_miot.intelligent_speaker — the native Xiaoai speech channel, the
       equivalent of songloft's MiIO command path (we have no service token of
       our own, but the miot integration already does). This is the only tier
       that actually renders speech on X6A.
    2. mediaplayer/player_play_tts — songloft's third tier.
    3. mibrain/text_to_speech.

    Tiers 2 and 3 answer data.code=0 ("simple proxy") while staying silent on
    this firmware, so they only remain as a last resort.
    """
    if hass is not None and speaker:
        try:
            await asyncio.wait_for(
                hass.services.async_call(
                    "xiaomi_miot", "intelligent_speaker",
                    {"entity_id": speaker, "text": text,
                     "execute": False, "silent": False},
                    blocking=True,
                ),
                timeout=6,
            )
            _LOGGER.info("xiaomi_voice_bridge: tts:xiaomi_miot ok %r", text)
            return 0
        except Exception as err:
            _LOGGER.warning("xiaomi_voice_bridge: tts:xiaomi_miot failed %r: %s", text, err)
    for path, method, tag in (
        ("mediaplayer", "player_play_tts", "tts:mediaplayer"),
        ("mibrain", "text_to_speech", "tts:mibrain"),
    ):
        rdt = await _ubus(session, cloud, device_id, method, path, {"text": text})
        if _dev_ok(rdt):
            _LOGGER.info("xiaomi_voice_bridge: %s ok %r", tag, text)
            return 0
        _LOGGER.warning(
            "xiaomi_voice_bridge: %s failed %r resp=%s", tag, text,
            json.dumps(rdt, ensure_ascii=False)[:160] if rdt else None,
        )
    _LOGGER.error("xiaomi_voice_bridge: tts failed on all endpoints %r", text)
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
        default_bitrate = int(cfg.get("stream_bitrate", 320) or 320)
        # Range passthrough: some speakers probe with Range; force transcode bitrate works with ranges
        headers = {}
        rng = request.headers.get("Range")
        if rng:
            headers["Range"] = rng
        # 若客户端指定了 fmt，就只按该格式；否则按 PRELOAD_FALLBACKS（320k 封顶，
        # lxserver 向下兼容降级、不触发转码）取流，避免请求 128k 在有 320k 源时
        # 强制走 ffmpeg 转码链路。
        if raw:
            candidates = [(True, None)]
        elif bitrate is not None:
            candidates = [(False, bitrate)]
        else:
            candidates = PRELOAD_FALLBACKS
        resp = None
        first = b""
        eff_br = default_bitrate
        cache_target = None
        for c_raw, c_br in candidates:
            eff_br = c_br if c_br is not None else default_bitrate
            cached = preload_path(self.hass, song_id, eff_br)
            if not c_raw and os.path.isfile(cached) and os.path.getsize(cached) >= PRELOAD_MIN_BYTES:
                _LOGGER.info("xiaomi_voice_bridge stream view: preloaded %s br=%s", song_id, eff_br)
                return web.FileResponse(
                    cached,
                    headers={"Content-Type": "audio/mpeg", "Cache-Control": "no-store"},
                )
            upstream = _lx_stream_url(song_id, cfg, raw=c_raw, bitrate=c_br)
            try:
                r = await session.get(upstream, headers=headers)
            except Exception as err:
                _LOGGER.error("xiaomi_voice_bridge stream view: upstream error %s", err)
                continue
            if r.status not in (200, 206):
                _LOGGER.error("xiaomi_voice_bridge stream view: upstream HTTP %s", r.status)
                r.release()
                continue
            ct = r.headers.get("Content-Type", "")
            # Peek at the first chunk so the declared type matches the real payload
            # (lxserver returns application/octet-stream for untouched FLAC sources).
            try:
                chunk = await r.content.readany()
            except Exception as err:
                _LOGGER.error("xiaomi_voice_bridge stream view: upstream read error %s", err)
                r.release()
                continue
            if not chunk:
                _LOGGER.warning(
                    "xiaomi_voice_bridge stream view: empty upstream body for %s raw=%s br=%s, trying fallback",
                    song_id, c_raw, eff_br,
                )
                r.release()
                continue
            resp, first = r, chunk
            cache_target = None if c_raw else cached
            break
        if resp is None:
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
        # 边播边缓存：把已经转发给音箱的字节顺手写进预载缓存，播放速度完全不受下载进度影响，
        # 只有整首收完且 mp3 头合法才原子提交（.part -> 正式文件名），断流/中途停止则丢弃。
        tee = None
        tee_path = None
        inflight_key = None
        if cache_target and resp.status == 200 and not rng:
            inflight = self.hass.data.setdefault(DOMAIN, {}).setdefault("_tee_inflight", set())
            inflight_key = f"{song_id}_{eff_br}"
            if inflight_key not in inflight:
                inflight.add(inflight_key)
                tee_path = cache_target + ".part"
                try:
                    tee = await self.hass.async_add_executor_job(_open_part, tee_path)
                except OSError as err:
                    _LOGGER.debug("xiaomi_voice_bridge stream view: tee open failed: %s", err)
                    tee = None
                    tee_path = None
        buf = bytearray()
        committed = False
        try:
            await out.prepare(request)
            if first:
                await out.write(first)
                if tee is not None:
                    buf.extend(first)
            async for chunk in resp.content.iter_chunked(65536):
                await out.write(chunk)
                if tee is not None:
                    buf.extend(chunk)
                    if len(buf) >= 512 * 1024:
                        data = bytes(buf)
                        buf.clear()
                        await self.hass.async_add_executor_job(tee.write, data)
            await out.write_eof()
            committed = True
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            resp.release()
            # 收尾放到独立任务里：客户端断连会让本请求协程被取消，
            # 若在 finally 里继续 await，会跳过提交而留下 .part。
            if tee is not None:
                self.hass.async_create_task(
                    self._finish_tee(tee, buf, tee_path, cache_target, committed, inflight_key)
                )
            elif inflight_key:
                self.hass.data.setdefault(DOMAIN, {}).setdefault(
                    "_tee_inflight", set()
                ).discard(inflight_key)
        return out

    async def _finish_tee(self, tee, buf, part, target, committed, inflight_key):
        """Flush/close the tee file and promote it to cache (or drop it)."""
        try:
            if buf:
                data = bytes(buf)
                buf.clear()
                await self.hass.async_add_executor_job(tee.write, data)
            await self.hass.async_add_executor_job(tee.close)
            if committed:
                ok = await self.hass.async_add_executor_job(_commit_part, part, target)
                if ok:
                    _LOGGER.info(
                        "xiaomi_voice_bridge stream view: cached while playing %s", part
                    )
            else:
                await self.hass.async_add_executor_job(_drop_part, part)
        except Exception as err:  # noqa: BLE001 - cache is best effort
            _LOGGER.debug("xiaomi_voice_bridge stream view: tee finish failed: %s", err)
        finally:
            if inflight_key:
                self.hass.data.setdefault(DOMAIN, {}).setdefault(
                    "_tee_inflight", set()
                ).discard(inflight_key)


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
    rdt = await _ubus(session, cloud, device_id, "player_play_operation", "mediaplayer", message)
    ok = _dev_ok(rdt)
    _LOGGER.info("xiaomi_voice_bridge: ubus %s device=%s ok=%s resp=%s",
                 action, device_id, ok, json.dumps(rdt, ensure_ascii=False)[:200] if rdt else None)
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
        # "谁发起谁播放": stop only the speaker that heard the command. Never
        # fall back to the first checked speaker and stop an unrelated device.
        _LOGGER.info("xiaomi_voice_bridge stop %r has no originating speaker; skip", command)
        return False
    cloud, device_id, diag = await async_miot_credentials(hass, speaker)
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


async def _stop_twice(session, cloud, device_id, settle=None):
    """两次 stop + 间隔（TrackFerry takeover.go step 2）。

    单次 stop 后小爱原生歌单可能续播并顶掉随后推入的流；间隔约 600ms 再 stop
    一次，让播放器在推流前保持清空。走 _ubus 串行队列，不会与 TTS/推流并发打架。
    """
    if settle is None:
        settle = STOP_SETTLE_SEC
    try:
        await _ubus_play_operation(session, cloud, device_id, "stop")
    except Exception as err:
        _LOGGER.debug("xiaomi_voice_bridge stop#1 failed: %s", err)
    if settle > 0:
        await asyncio.sleep(settle)
    try:
        return await _ubus_play_operation(session, cloud, device_id, "stop")
    except Exception as err:
        _LOGGER.debug("xiaomi_voice_bridge stop#2 failed: %s", err)
        return False


async def push_song(hass, session, cfg, cloud, device_id, speaker, song,
                    announce=True, announcement=None, takeover=False, stream_path=None):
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
    # This URL is fetched by the SPEAKER, not by HA. A loopback address (127.0.0.1)
    # would point at the speaker itself, so the push is accepted (ubus ok) but no
    # audio ever plays. Default to a LAN sample address and warn on loopback.
    local_host = str(cfg.get("local_host") or "http://192.168.1.2:8123").rstrip("/")
    if "127.0.0.1" in local_host or "localhost" in local_host:
        _LOGGER.warning(
            "xiaomi_voice_bridge: local_host=%s is loopback; speakers cannot fetch it. "
            "Set local_host to this HA instance's LAN address (e.g. http://192.168.1.2:8123).",
            local_host,
        )
    path = stream_path or f"/api/xiaomi_voice_bridge/stream/{song_id}.mp3"
    local_url = f"{local_host}{path}"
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
            await _tts(hass, session, cloud, device_id, speaker, text)
            wait_s = 0.6
        else:
            text = announcement or (f"即将播放{artist}的{title}" if artist else f"即将播放{title}")
            await _tts(hass, session, cloud, device_id, speaker, text)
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
    # 接管加固：新一轮播放（点歌 / 新歌单首曲 / LLM 首曲）推流前二次停止，
    # 防止小爱原生歌单在单次 stop 后续播顶掉本插件的流。自动续播不重复停止。
    if takeover and _cfg_on(cfg, "double_stop_on_takeover"):
        try:
            settle = float(cfg.get("stop_settle_sec", STOP_SETTLE_SEC))
        except (TypeError, ValueError):
            settle = STOP_SETTLE_SEC
        await _stop_twice(session, cloud, device_id, max(0.0, settle))

    store = hass.data.setdefault(DOMAIN, {})
    message = {"startaudioid": audio_id, "music": json.dumps(music, ensure_ascii=False)}
    rdt = await _ubus(session, cloud, device_id, "player_play_music", "mediaplayer", message)
    ok = _dev_ok(rdt)
    _LOGGER.info(
        "xiaomi_voice_bridge: push %r audioID=%s url=%s code=%s data.code=%s ok=%s",
        title, audio_id, local_url,
        (rdt or {}).get("code"), ((rdt or {}).get("data") or {}).get("code"), ok,
    )
    def _remember():
        store.setdefault("_last_audio_id", {})[device_id] = str(audio_id)
        store.setdefault("_last_play_api", {})[device_id] = "music"
        store.setdefault("_last_song", {})[speaker] = {
            "id": song_id,
            "title": title,
            "artist": artist,
            "radio": bool(song.get("_radio")),
            "at": time.time(),
        }

    if ok:
        # 记下本次真正送出的 audio_id 与接口，供归属校验区分「我的流 / 小爱自己的播放」。
        _remember()
        return True
    # songloft's last resort: plain player_play_url, bypassing the music API
    # (no audioID, no lyrics). Some firmwares accept player_play_music with
    # code=0 but never start the stream; this path still gets audio out.
    _LOGGER.warning(
        "xiaomi_voice_bridge: player_play_music failed for %r, falling back to player_play_url", title
    )
    rdt2 = await _ubus(session, cloud, device_id, "player_play_url", "mediaplayer", {
        "url": local_url, "type": 2, "media": "app_ios",
    })
    ok2 = _dev_ok(rdt2)
    _LOGGER.info(
        "xiaomi_voice_bridge: player_play_url %r ok=%s code=%s data.code=%s",
        title, ok2, (rdt2 or {}).get("code"), ((rdt2 or {}).get("data") or {}).get("code"),
    )
    if ok2:
        # player_play_url 不带 audio_id，无法做归属校验；标记接口让 guard 自动跳过。
        store.setdefault("_last_play_api", {})[device_id] = "url"
        _remember()
    return ok2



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

        # 电视语音投屏（1.10.0）：放在停止/家电/歌单之前，避免「电视停止播放」
        # 被音箱停播吞掉。命中后独占处理（失败也只记日志），不再往下分流；
        # 请求里带上触发音箱 speaker，后端按绑定决定续播账号。
        try:
            from . import tv_player
            if await tv_player.handle_command(hass, command, speaker, _get_config(hass)):
                return
        except Exception as err:  # noqa: BLE001 - 投屏失败不该拖垮语音监听
            _LOGGER.error("xiaomi_voice_bridge tv command failed for %r: %s", command, err)

        # Stop always wins: clear any active queue and halt playback.
        stopped = await async_handle_stop_command(hass, command, speaker)
        if stopped:
            await playlist_player.stop_queue(hass, speaker or "")
            return

        # 家电接管（1.8.0）：总开关打开 + takeover 模式 + 语音命中勾选实体且有
        # 明确开/关动作 -> 音桥直接调用 HA 服务。幂等 turn_on/off，杜绝 toggle
        # 双重执行。放在停止之后，保证播放控制仍是最高优先级；执行后 return，
        # 不再走点歌/歌单逻辑。
        try:
            from . import appliance as appliance_mod
            ap_cfg = _get_config(hass)
            if (appliance_mod.enabled(ap_cfg)
                    and appliance_mod.mode(ap_cfg) == appliance_mod.MODE_TAKEOVER):
                hit = appliance_mod.match(command, ap_cfg)
                if hit:
                    result = await appliance_mod.control(hass, hit)
                    _LOGGER.info("appliance takeover: %r -> %s", command, result)
                    return
        except Exception as err:  # noqa: BLE001 - 家电失败不该拖垮点歌监听
            _LOGGER.error("appliance takeover failed for %r: %s", command, err)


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

        # Routing: control / blacklist / concrete song / LLM fallback.
        # The poller calls this service for EVERY utterance; only a concrete
        # point-song request should reach the Subsonic single-song path here.
        # Playlist/stop commands are owned by the event listener, blacklist
        # hits (家电 by HA automations, 提醒/闹钟/天气 by Xiaoai) stay quiet,
        # and everything else goes to the LLM.
        # NOTE: only classify here; the LLM branch is executed AFTER dedup
        # (below) so a duplicate utterance cannot trigger two LLM replies.
        route = "song"
        if command and not (call.data.get("keyword") or "").strip() and not (call.data.get("artist") or "").strip():
            from . import ai_music
            route = ai_music.classify_command(command, cfg)
            if route in ("control", "blacklist", "appliance", "chat", "tv"):
                # appliance（家电接管）由 xiaomi_voice_command 事件监听器执行；
                # tv（电视投屏）同样由事件监听器独占。play 服务这里只负责点歌，
                # 不能把它们当成歌去搜索。
                _LOGGER.debug("xiaomi_voice_bridge.play: skip %s command %r", route, command)
                return
            # route == "song" falls through; route == "llm" is handled post-dedup.

        # Keyword source: explicit keyword wins; otherwise match command against configured rules
        keyword = (call.data.get("keyword") or "").strip()
        artist_hint = (call.data.get("artist") or "").strip()
        if not keyword and not artist_hint and command and route != "llm":
            matched = _match_voice_command(command, cfg)
            if matched is None:
                _LOGGER.debug("xiaomi_voice_bridge: command %r did not match configured keywords", command)
                return
            keyword, artist_hint = matched
        if not keyword and not artist_hint and route != "llm":
            _LOGGER.warning("xiaomi_voice_bridge.play: empty keyword")
            return
        if route == "llm":
            # Placeholder so the shared creds/dedup setup runs; the LLM branch
            # below ignores keyword/artist_hint entirely.
            keyword = keyword or "__llm__"

        # Pick the speaker that heard the command (fallback to first configured)
        speaker = (call.data.get("speaker_override") or "").strip() or _speaker_for_trigger(hass, cfg, trigger_entity)

        # 0) Resolve Xiaomi creds + speaker device id (miot entity or config entry)
        cloud, device_id, diag = await async_miot_credentials(hass, speaker)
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

        # LLM fallback (post-dedup): the utterance was not appliance/control/
        # concrete song. The LLM decides whether it wants music at all, builds
        # a temporary song list, validates it against Subsonic and plays it.
        if route == "llm":
            from . import ai_music
            if not ai_music.llm_mood_enabled(cfg):
                _LOGGER.debug("xiaomi_voice_bridge.play: LLM mood fallback disabled by config")
                return
            _LOGGER.info("xiaomi_voice_bridge.play: LLM fallback for %r speaker=%s", command, speaker)
            await ai_music.handle_llm_music(hass, command, speaker, cfg)
            return

        # 1) Search hint TTS — interrupt Xiaoai's native playback ASAP
        session = async_get_clientsession(hass)
        tts_code = await _tts(hass, session, cloud, device_id, speaker, "正在搜索，请稍候")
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
        # 歌手名请求（"播放胡彦斌的歌曲" -> keyword="", artist="胡彦斌"）要的是这位
        # 歌手的一串歌，不是随便一首，所以多取一些结果（后面按歌手过滤去重）。
        artist_only = bool(artist_hint) and not keyword
        query = f"{artist_hint} {keyword}" if artist_hint and keyword else (keyword or artist_hint)
        params = {
            "u": cfg["user"], "t": _lx_token(cfg), "s": cfg["salt"],
            "v": "1.16.1", "c": "ha", "query": query,
            # 多取一些：歌手队列要靠它们凑整张列表，裸歌手名也要够样本判断。
            "songCount": "50",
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

        # 2b) 歌手队列：把搜索到的该歌手曲目按顺序整队列播放。
        #     以前这里也走「挑一首」的逻辑，于是「播放胡彦斌的歌曲」只播了一首，
        #     跟用户说的「歌曲」不符。现在列出全部命中，去重、排开伴奏版，
        #     用 start_playlist 起队列（首曲 + 自动续播 + 预加载）。
        #     裸歌手名（"播放胡彦斌"，没有「的歌」）也能识别：结果里若有 2+ 首
        #     记在他名下且没有同名歌曲，就当成歌手。
        tag_songs = [
            {"id": attr(t, "id"), "title": attr(t, "title"), "artist": attr(t, "artist")}
            for t in tags
        ]
        from . import ai_music
        if not artist_only and keyword and not artist_hint:
            if ai_music.looks_like_artist(keyword, tag_songs):
                _LOGGER.info(
                    "xiaomi_voice_bridge: %r looks like an artist, using artist queue", keyword
                )
                artist_hint, keyword, artist_only = keyword, "", True

        if artist_only:
            from . import playlist_player
            artist_hits = ai_music.artist_song_list(tag_songs, artist_hint)
            if artist_hits:
                _LOGGER.info(
                    "xiaomi_voice_bridge: artist queue %r -> %d songs",
                    artist_hint, len(artist_hits),
                )
                queued = await playlist_player.start_playlist(
                    hass, cfg, speaker, "", f"{artist_hint}的歌", artist_hits,
                    shuffle=("随机" in (command or "")),
                    # 歌手队列按顺序播；不继承全局 play_mode，否则设过「单曲循环」
                    # 会变成整晚只放同一首。
                    mode="sequential",
                    announcement=f"好的，为你播放{artist_hint}的歌曲",
                )
                if queued:
                    return
                _LOGGER.warning(
                    "xiaomi_voice_bridge: artist queue for %r failed to start, "
                    "falling back to a single song", artist_hint,
                )
            else:
                _LOGGER.info(
                    "xiaomi_voice_bridge: no track of %r in results, falling back", artist_hint
                )

        # An "ideal" hit = artist matches AND title is exactly the requested song.
        # Only that skips the LLM; everything else (wrong artist, 翻唱/童声/Live
        # variant, or just a substring match) is handed to the LLM for a pick so
        # we stop playing the wrong first result.
        def _ideal(t):
            # Exact title only (no substring): a variant like "晴天 (童声版)"
            # must NOT count as ideal, otherwise the LLM never gets to correct it.
            title_ok = (attr(t, "title").strip() == keyword) if keyword else True
            artist_ok = (artist_hint in attr(t, "artist")) if artist_hint else True
            return artist_ok and title_ok

        chosen_tag = next((t for t in tags if _ideal(t)), None)
        if chosen_tag is None:
            # No ideal "artist + exact title" hit. Let the LLM pick the closest
            # candidate (when enabled) instead of blindly playing result #1.
            picked = None
            try:
                from . import ai_music
                if ai_music.llm_miss_enabled(cfg):
                    candidates = [
                        {"title": attr(t, "title"), "artist": attr(t, "artist")}
                        for t in tags[:20]
                    ]
                    idx = await ai_music.pick_index_from_llm(
                        hass, cfg, command or query, candidates
                    )
                    if idx is not None:
                        chosen_tag = tags[idx]
                        picked = candidates[idx]
                        _LOGGER.info(
                            "xiaomi_voice_bridge: LLM picked candidate %d for %r -> %s - %s",
                            idx + 1, query, picked.get("title"), picked.get("artist"),
                        )
            except Exception as err:  # noqa: BLE001 - LLM is best-effort; keep old fallback
                _LOGGER.warning("xiaomi_voice_bridge: LLM pick failed, using first result: %s", err)
            if chosen_tag is None:
                # LLM disabled/failed: fall back to the old substring/first logic.
                if artist_hint:
                    chosen_tag = next(
                        (t for t in tags if artist_hint in attr(t, "artist")
                         and (not keyword or keyword in attr(t, "title"))), None
                    )
                if chosen_tag is None and keyword:
                    chosen_tag = next((t for t in tags if keyword in attr(t, "title")), None)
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
        ok = await push_song(hass, session, cfg, cloud, device_id, speaker, song, takeover=True)
        if ok:
            playlist_player.start_single_queue(hass, speaker, song)

    hass.services.async_register(DOMAIN, "play", play)