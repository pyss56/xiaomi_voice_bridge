"""Xiaomi Voice Bridge: play lxserver songs on Xiaomi speaker with real audioID + lyrics mode.

Equivalent to songloft's player_play_music path:
  1. Search lxserver (Subsonic) for the song, download 128k MP3 to HA www (/local/)
  2. Use Xiaomi account cookies from xiaomi_miot cloud to search Xiaomi music for a real audioID
  3. Send player_play_music with audio_type=MUSIC (lyrics mode) and the /local/ stream URL
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import string
import time
import urllib.parse

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from aiohttp import web

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"
DEFAULT_CONFIG = {
    "base_url": "https://music.example.com/rest",
    "user": "your_user",
    "password": "your_password",
    "salt": "your_salt",
    "speaker": "media_player.xiaomi_speaker_play_control",
    "speakers": ["media_player.xiaomi_speaker_play_control"],
    "local_host": "http://127.0.0.1:8123",
    "trigger_keywords": "播放,放,来一首,点歌",
    "exclude_keywords": "暂停,停止,关闭,空调",
    "tts_char_sec": 0.20,
    "tts_tail_sec": 0.4,
    "stream_bitrate": 128,
}
WWW_DIR = "/config/www/xiaomi"
DEFAULT_AUDIO_ID = "1732418460076477549"
MINA_BASE = "https://api2.mina.mi.com"
USER_AGENT = "MICO/AndroidApp/@SHIP.TO.2A2FE0D7@/2.4.40"
POLL_INTERVAL_SEC = 2
PLAY_DEDUP_SEC = 90


STORAGE_KEY = "lx_voice_state"
STORAGE_VERSION = 1


def _state_store(hass):
    return Store(hass, STORAGE_VERSION, STORAGE_KEY)


async def _load_state(hass):
    """Load persisted de-dup / seen state once per HA run."""
    store = hass.data[DOMAIN]
    if store.get("_state_loaded"):
        return
    store["_state_loaded"] = True
    data = None
    try:
        data = await _state_store(hass).async_load()
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge: load state failed: %s", err)
    data = data or {}
    store.setdefault("_conv_seen", data.get("conv_seen", {}))
    store.setdefault("_play_recent", data.get("play_recent", {}))
    # prune stale play_recent entries (older than the dedup window)
    cutoff = time.time() - PLAY_DEDUP_SEC * 2
    recent = store["_play_recent"]
    for k in [k for k, v in recent.items() if not isinstance(v, (int, float)) or v < cutoff]:
        recent.pop(k, None)


async def _save_state(hass):
    """Persist de-dup / seen state so a restart won't replay old commands."""
    store = hass.data[DOMAIN]
    try:
        await _state_store(hass).async_save({
            "conv_seen": store.get("_conv_seen", {}),
            "play_recent": store.get("_play_recent", {}),
        })
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge: save state failed: %s", err)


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


def _lx_stream_url(song_id, cfg):
    bitrate = int(cfg.get("stream_bitrate", 128) or 128)
    return cfg["base_url"].rstrip("/") + "/stream?" + urllib.parse.urlencode({
        "u": cfg["user"], "t": _lx_token(cfg), "s": cfg["salt"],
        "v": "1.16.1", "c": "ha", "id": song_id,
        "format": "mp3", "maxBitRate": str(bitrate),
    })


class _CloudCreds:
    def __init__(self, user_id, service_token):
        self.user_id = str(user_id)
        self.service_token = str(service_token)


def _miot_credentials(hass, speaker):
    """Resolve Xiaomi account creds + speaker device id.

    Sources, in order:
      - xiaomi_miot entity object (xiaoai_cloud / xiaoai_device)
      - xiaomi_miot config entry (service_token / user_id) — works even before entities load
      - speaker state attribute xiaoai_id (device id fallback)
    Returns (creds, device_id, diag) or (None, None, diag).
    """
    diag = {}
    ents = hass.data.get("xiaomi_miot", {}).get("entities", {})
    ent = ents.get(speaker) or next(
        (v for v in ents.values() if getattr(v, "entity_id", None) == speaker), None
    )
    diag["entity"] = bool(ent)

    creds = None
    cloud = getattr(ent, "xiaoai_cloud", None) if ent else None
    if cloud is not None and getattr(cloud, "user_id", None) and getattr(cloud, "service_token", None):
        creds = _CloudCreds(cloud.user_id, cloud.service_token)
        diag["creds_from"] = "entity"
    else:
        # Config-entry fallback (independent of entity objects / load order)
        for entry in hass.config_entries.async_entries("xiaomi_miot") if hasattr(hass, "config_entries") else []:
            data = entry.data or {}
            if data.get("service_token") and data.get("user_id"):
                creds = _CloudCreds(data["user_id"], data["service_token"])
                diag["creds_from"] = "config_entry"
                break
    if creds is None:
        diag["creds_from"] = None

    device_id = None
    if ent:
        device_id = getattr(ent, "xiaoai_id", None)
        if not device_id:
            dev = getattr(ent, "xiaoai_device", None) or {}
            if isinstance(dev, dict):
                device_id = dev.get("deviceID")
        diag["dev_from"] = "entity" if device_id else None
    if not device_id:
        st = hass.states.get(speaker)
        device_id = (st.attributes.get("xiaoai_id") if st else None)
        if device_id:
            diag["dev_from"] = "state_attr"
    return creds, device_id, diag


async def _cookies(cloud):
    return (
        f"userId={cloud.user_id}; serviceToken={cloud.service_token}; "
        "channel=MI_APP_STORE"
    )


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


async def _get_mico_token(session, hass, force=False):
    """Exchange xiaomiio creds for a micoapi serviceToken (12h cache in hass.data).

    Independent of songloft: uses creds already in xiaomi_miot config entry.
    Flow: serviceLogin?sid=micoapi (passToken=xiaomiio service_token) -> location+nonce
          -> clientSign=base64(sha1('nonce=<nonce>&<ssecurity>')) -> GET location -> Set-Cookie serviceToken
    """
    cache = hass.data.setdefault(DOMAIN, {})
    cached = cache.get("_mico_token")
    if cached and not force and time.time() < cached[1]:
        return cached[0]
    for entry in hass.config_entries.async_entries("xiaomi_miot"):
        d = entry.data or {}
        user_id, svc, ssec = d.get("user_id"), d.get("service_token"), d.get("ssecurity")
        if not (user_id and svc and ssec):
            continue
        url = "https://account.xiaomi.com/pass/serviceLogin?sid=micoapi&_json=true"
        cookie = f"passToken={svc}; userId={user_id}; deviceId=android_1; sdkVersion=3.8.6"
        try:
            async with session.get(url, headers={"User-Agent": USER_AGENT, "Cookie": cookie}, timeout=15) as r:
                raw = await r.text()
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge mico login step1 failed: %s", err)
            continue
        body = raw[len("&&&START&&&"):] if raw.startswith("&&&START&&&") else raw
        try:
            rdt = json.loads(body)
        except Exception:
            _LOGGER.error("xiaomi_voice_bridge mico login step1 bad json")
            continue
        location = rdt.get("location")
        if not location:
            _LOGGER.error("xiaomi_voice_bridge mico login no location (code=%s)", rdt.get("code"))
            continue
        m = re.search(r'nonce["\']?\s*[:=]\s*["\']?([^"\'&,\s}]+)', raw) or re.search(r'\bnonce=([^&"\s]+)', raw)
        nonce = m.group(1) if m else rdt.get("nonce", "")
        _LOGGER.debug("xiaomi_voice_bridge mico step1: nonce_found=%s rdt_nonce=%s raw_has_nonce=%s rdt_keys=%s",
                      bool(m), bool(rdt.get("nonce")), "nonce" in raw, sorted(rdt.keys()))
        sign = base64.b64encode(hashlib.sha1(f"nonce={nonce}&{ssec}".encode()).digest()).decode()
        sep = "&" if "?" in location else "?"
        sts = f"{location}{sep}_userIdNeedEncrypt=true&clientSign={urllib.parse.quote(sign)}"
        _LOGGER.debug("xiaomi_voice_bridge mico step3: nonce_found=%s loc_host=%s ssec_len=%d",
                      bool(nonce), urllib.parse.urlparse(location).netloc, len(ssec))
        try:
            async with session.get(sts, headers={"User-Agent": USER_AGENT}, timeout=15) as r2:
                sc = r2.headers.getall("Set-Cookie", [])
                _LOGGER.debug("xiaomi_voice_bridge mico step3: HTTP%s cookie_names=%s body_head=%s",
                              r2.status, [c.split("=")[0] for c in sc], (await r2.text())[:80])
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge mico login step3 failed: %s", err)
            continue
        token = ""
        for c in sc:
            mm = re.search(r"(?:^|;\s*)serviceToken=([^;]+)", c)
            if mm:
                token = mm.group(1)
                break
        if token:
            cache["_mico_token"] = (token, time.time() + 11 * 3600)
            _LOGGER.info("xiaomi_voice_bridge: micoapi token acquired (len=%d)", len(token))
            return token
        _LOGGER.error("xiaomi_voice_bridge mico login: no serviceToken in Set-Cookie")
    return None


async def _fetch_conversation(session, hass, cloud, ent, device_id):
    """Pull latest Xiaomi voice command via micoapi token (real-time, ~2s)."""
    dev = getattr(ent, "xiaoai_device", None) or {}
    hardware = dev.get("hardware", "") if isinstance(dev, dict) else ""
    token = await _get_mico_token(session, hass)
    if not token:
        return None
    url = (f"https://userprofile.mina.mi.com/device_profile/v2/conversation"
           f"?source=dialogu&hardware={hardware}&timestamp={int(time.time()*1000)}&limit=2")
    try:
        async with session.get(url, headers={
            "User-Agent": USER_AGENT,
            "Cookie": f"userId={cloud.user_id}; serviceToken={token}; deviceId={device_id}",
        }, timeout=10) as r:
            txt = await r.text()
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge conversation fetch failed: %s", err)
        return None
    try:
        rdt = json.loads(txt)
        if isinstance(rdt, str):
            rdt = json.loads(rdt)
        dat = rdt.get("data") or {}
        if isinstance(dat, str):
            dat = json.loads(dat)
        recs = dat.get("records") or []
        return recs[0] if recs else None
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge conversation parse failed: %s", err)
        return None


async def _probe_mico_exchange(session, hass):
    """Try exchanging xiaomiio service_token as passToken for micoapi token (diagnostic)."""
    result = []
    for entry in hass.config_entries.async_entries("xiaomi_miot"):
        d = entry.data or {}
        user_id = d.get("user_id")
        svc = d.get("service_token")
        if not user_id or not svc:
            result.append("no creds")
            continue
        url = f"https://account.xiaomi.com/pass/serviceLogin?sid=micoapi&_json=true"
        cookie = f"passToken={svc}; userId={user_id}; deviceId=android_1; sdkVersion=3.8.6"
        try:
            async with session.get(url, headers={"User-Agent": USER_AGENT, "Cookie": cookie}, timeout=15) as r:
                txt = await r.text()
                # strip Xiaoimi wrap
                body = txt
                if txt.startswith("&&&START&&&"):
                    body = txt[len("&&&START&&&"):]
                rdt = json.loads(body)
                code = rdt.get("code")
                keys = sorted(rdt.keys())
                has_loc = bool(rdt.get("location"))
                has_ssec = bool(rdt.get("ssecurity"))
                result.append(f"HTTP{r.status} code={code} keys={keys} has_location={has_loc} has_ssecurity={has_ssec}")
        except Exception as err:
            result.append(f"ERR:{str(err)[:60]}")
    return result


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


async def _fetch_latest_conv(session, cloud, hardware, device_id):
    """Fetch the most recent Xiaoai conversation record via xiaomiio creds (fast path)."""
    now = int(time.time() * 1000)
    url = (
        "https://userprofile.mina.mi.com/device_profile/v2/conversation"
        f"?source=dialogu&hardware={hardware}&timestamp={now}&limit=2"
    )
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
    if not recs:
        return None
    top = recs[0]
    return {"query": top.get("query"), "time": top.get("time")}


async def _conversation_poller(hass):
    """Poll the Xiaoai conversation API directly (~2s) to avoid xiaomi_miot sensor lag."""
    session = async_get_clientsession(hass)
    store = hass.data.setdefault(DOMAIN, {})
    seen = store.setdefault("_conv_seen", {})  # device_id -> last processed record time (ms)
    while True:
        await asyncio.sleep(POLL_INTERVAL_SEC)
        try:
            ents = hass.data.get("xiaomi_miot", {}).get("entities", {})
            # Auto-discover every playable Xiaomi speaker that has a conversation
            # sensor, independent of the configured "speakers" list. This is what
            # makes "whoever triggered it plays it" work for all speakers.
            speakers = set()
            for eid in ents:
                if eid.startswith("media_player.") and eid.endswith("_play_control"):
                    base = eid[len("media_player."):-len("_play_control")]
                    if hass.states.get("sensor." + base + "_conversation"):
                        speakers.add(eid)
            for speaker in speakers:
                if not speaker:
                    continue
                try:
                    cloud, device_id, _diag = _miot_credentials(hass, speaker)
                    if cloud is None or not device_id:
                        continue
                    ent = ents.get(speaker)
                    dev = getattr(ent, "xiaoai_device", None) or {}
                    hardware = dev.get("hardware", "") if isinstance(dev, dict) else ""
                    rec = await _fetch_latest_conv(session, cloud, hardware, device_id)
                    if not rec:
                        continue
                    t = rec.get("time")
                    q = (rec.get("query") or "").strip()
                    if not t or not q:
                        continue
                    last = seen.get(device_id)
                    if last is None:
                        seen[device_id] = t  # baseline on startup: don't replay old commands
                        _LOGGER.info("xiaomi_voice_bridge poll baseline: %s device=%s t=%s q=%r",
                                     speaker, device_id, t, q)
                        await _save_state(hass)
                        continue
                    try:
                        if int(t) <= int(last):
                            continue
                    except (ValueError, TypeError):
                        continue
                    seen[device_id] = t
                    await _save_state(hass)
                    m = re.match(r"media_player\.(xiaomi_.+)_play_control$", speaker)
                    trigger = ("sensor." + m.group(1) + "_conversation") if m else ""
                    _LOGGER.info("xiaomi_voice_bridge poll: new cmd %r from %s (t=%s)", q, speaker, t)
                    # Publish every utterance as a shared event so other automations
                    # (A/C, lights, ...) can consume the same real-time source.
                    # Contract: command / speaker / device_id / timestamp.
                    hass.bus.async_fire("xiaomi_voice_command", {
                        "command": q,
                        "speaker": speaker,
                        "device_id": device_id,
                        "timestamp": t,
                    })
                    # Keep point-song handling local to this plugin.
                    await hass.services.async_call(
                        DOMAIN, "play",
                        {"command": q, "trigger_entity": trigger, "speaker_override": speaker},
                        blocking=False,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    _LOGGER.debug("xiaomi_voice_bridge poll %s: %s", speaker, err)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("xiaomi_voice_bridge poller error: %s", err)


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
        upstream = _lx_stream_url(song_id, cfg)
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
        out = web.StreamResponse(status=resp.status, headers={
            "Content-Type": ct if ct.startswith("audio/") else "audio/mpeg",
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        })
        if "Content-Range" in resp.headers:
            out.headers["Content-Range"] = resp.headers["Content-Range"]
        try:
            await out.prepare(request)
            async for chunk in resp.content.iter_chunked(65536):
                await out.write(chunk)
            await out.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            resp.release()
        return out


def _get_config(hass):
    """Merge stored config-entry settings over defaults."""
    cfg = dict(DEFAULT_CONFIG)
    entry_cfg = hass.data.get(DOMAIN, {}).get("config")
    if isinstance(entry_cfg, dict):
        cfg.update({k: v for k, v in entry_cfg.items() if k in DEFAULT_CONFIG and v not in (None, "")})
    return cfg


def _as_list(value):
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value if x]
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    return []


def _match_voice_command(text, cfg):
    """Return (keyword, artist_hint) if text matches configured rules, else None.

    Handles: "播放周杰伦的晴天" -> ("晴天", "周杰伦"), "播放晴天" -> ("晴天", ""),
    "来一首周杰伦的歌" -> ("", "周杰伦") (artist-only: search by artist).
    """
    text = (text or "").strip()
    if not text:
        return None
    exclude = _as_list(cfg.get("exclude_keywords"))
    if any(k in text for k in exclude):
        return None
    triggers = _as_list(cfg.get("trigger_keywords"))
    if not any(k in text for k in triggers):
        return None
    keyword = text
    for prefix in ["播放音乐", "播放歌曲", "播放", "放一首", "放", "来一首", "来首", "点歌"]:
        if keyword.startswith(prefix):
            keyword = keyword[len(prefix):]
            break
    if "来一首" in keyword:
        keyword = keyword.split("来一首")[-1]
    if "点歌" in keyword:
        keyword = keyword.split("点歌")[-1]
    keyword = keyword.strip(" ，,。")
    # "周杰伦的晴天" -> artist=周杰伦, song=晴天; "周杰伦的歌" -> artist=周杰伦, song=""
    artist = ""
    m = re.match(r"^(.+?)的(.+)$", keyword)
    if m:
        artist, keyword = m.group(1).strip(), m.group(2).strip()
        if keyword in ("歌", "歌曲", "音乐"):
            keyword = ""
    if not keyword and not artist:
        return None
    return keyword, artist


def _speaker_for_trigger(hass, cfg, trigger_entity):
    """Map a conversation sensor entity to its configured play_control speaker."""
    speakers = _as_list(cfg.get("speakers")) or [cfg.get("speaker")]
    if not trigger_entity:
        return speakers[0] if speakers else cfg.get("speaker")
    # sensor.xiaomi_<model>_<did>_conversation -> media_player.xiaomi_<model>_<did>_play_control
    m = re.match(r"sensor\.(xiaomi_.+)_conversation$", trigger_entity)
    if m:
        candidate = "media_player." + m.group(1) + "_play_control"
        if candidate in speakers:
            return candidate
    return speakers[0] if speakers else cfg.get("speaker")


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    session = async_get_clientsession(hass)
    hass.data.setdefault(DOMAIN, {})
    await _load_state(hass)
    hass.http.register_view(XiaomiVoiceBridgeStreamView(hass))

    async def play(call: ServiceCall) -> None:
        cfg = _get_config(hass)
        trigger_entity = (call.data.get("trigger_entity") or "").strip()
        command = (call.data.get("command") or "").strip()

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

        # 3) Stream Subsonic audio through HA's LAN HTTP view (.mp3 path) — no full download.
        #    Xiaomi speakers reject external https URLs but accept a LAN http URL.
        audio_id = await _search_audio_id(session, cloud, title, artist)
        local_host = str(cfg.get("local_host") or "http://127.0.0.1:8123").rstrip("/")
        local_url = f"{local_host}/api/xiaomi_voice_bridge/stream/{song_id}.mp3"
        _LOGGER.info("xiaomi_voice_bridge: stream URL %s", local_url)

        # 4) Play announcement TTS, then wait for it to finish before music starts.
        #    Xiaomi ubus has no reliable "speech done" event, so estimate from text length.
        announcement = f"即将播放{artist}的{title}" if artist else f"即将播放{title}"
        await _tts(session, cloud, device_id, announcement)
        wait_s = _tts_wait_seconds(announcement, cfg)
        _LOGGER.info("xiaomi_voice_bridge: wait %.2fs for TTS %r (%d chars)", wait_s, announcement, len(announcement))
        await asyncio.sleep(wait_s)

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
        message = {
            "startaudioid": audio_id,
            "music": json.dumps(music, ensure_ascii=False),
        }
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
            _LOGGER.info(
                "xiaomi_voice_bridge: play %r audioID=%s url=%s code=%s data.code=%s",
                keyword, audio_id, local_url, rdt.get("code"), (rdt.get("data") or {}).get("code"),
            )
        except Exception as err:
            _LOGGER.error("xiaomi_voice_bridge: player_play_music failed: %s", err)

    hass.services.async_register(DOMAIN, "play", play)
    # Start the lightweight conversation poller once per HA run.
    # Use a background task so HA's bootstrap does not wait on this long-lived loop.
    if not hass.data[DOMAIN].get("_poll_task"):
        try:
            hass.data[DOMAIN]["_poll_task"] = hass.async_create_background_task(
                _conversation_poller(hass), "xiaomi_voice_bridge_conversation_poller"
            )
        except AttributeError:
            hass.data[DOMAIN]["_poll_task"] = hass.async_create_task(_conversation_poller(hass))
    return True


async def async_setup_entry(hass: HomeAssistant, entry) -> bool:
    """Set up from a config entry (frontend config flow)."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["config"] = {**entry.data, **entry.options}
    if not hass.services.has_service(DOMAIN, "play"):
        await async_setup(hass, {})
    entry.async_on_unload(entry.add_update_listener(async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry) -> bool:
    hass.data.get(DOMAIN, {}).pop("config", None)
    return True


async def async_update_listener(hass: HomeAssistant, entry) -> None:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["config"] = {**entry.data, **entry.options}
