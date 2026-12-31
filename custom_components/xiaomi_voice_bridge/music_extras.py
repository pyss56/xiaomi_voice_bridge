"""Music player extras: lyrics, daily recommendations and internet radio.

Kept separate from music_player.py / playlist_player.py so the playback core
stays focused. All Subsonic calls reuse playlist_player._subsonic (same
credentials and JSON response handling).

Services:
  get_lyrics    -> structured lyric lines for the song a speaker is playing
  daily_songs   -> today's recommendation list (lxserver getDailySongs, with
                   getRandomSongs / getStarred2 fallbacks for plain Subsonic)
  list_radio    -> internet radio stations (shared + user stations)
  play_radio    -> push a radio station to a speaker through the HA relay view

HTTP view:
  /api/xiaomi_voice_bridge/radio/{station_id}.mp3
    Relays a station stream through ffmpeg (libmp3lame) so Xiaomi speakers,
    which only accept a LAN mp3 URL, can play HLS / AAC / arbitrary streams.
"""
import asyncio
import re
import shutil
import time
import urllib.parse

import voluptuous as vol

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from . import (
    _LOGGER,
    DOMAIN,
    USER_AGENT,
    _get_config,
    async_miot_credentials,
)
from . import music_player as mp
from . import playlist_player as pp

LYRIC_CACHE_TTL = 600
RADIO_CACHE_TTL = 600
DAILY_CACHE_TTL = 1800

GET_LYRICS_SCHEMA = vol.Schema({
    vol.Optional("speaker"): cv.string,
    vol.Optional("song_id"): cv.string,
    vol.Optional("title"): cv.string,
    vol.Optional("artist"): cv.string,
})

DAILY_SONGS_SCHEMA = vol.Schema({
    vol.Optional("limit", default=30): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
    vol.Optional("refresh", default=False): cv.boolean,
})

LIST_RADIO_SCHEMA = vol.Schema({
    vol.Optional("refresh", default=False): cv.boolean,
})

PLAY_RADIO_SCHEMA = vol.Schema({
    vol.Required("speaker"): cv.string,
    vol.Required("station_id"): cv.string,
    vol.Optional("name", default=""): cv.string,
})


def _store(hass):
    return hass.data.setdefault(DOMAIN, {})


def _norm(s):
    return re.sub(r"\s+", "", (s or "")).lower()


# ---------------------------------------------------------------------------
# Lyrics
# ---------------------------------------------------------------------------
def _ms_to_sec(v):
    try:
        return round(float(v) / 1000.0, 2)
    except (TypeError, ValueError):
        return None


def _parse_struct_lines(raw_lines):
    out = []
    for ln in raw_lines or []:
        if not isinstance(ln, dict):
            continue
        text = str(ln.get("value") or "").strip()
        if not text:
            continue
        st = ln.get("start")
        t = None
        if isinstance(st, (int, float)) and not isinstance(st, bool):
            t = _ms_to_sec(st)
        elif isinstance(st, str) and st.strip():
            try:
                t = _ms_to_sec(float(st.strip()))
            except ValueError:
                t = None
        out.append({"t": t, "text": text})
    return out


def _lines_from_structured(structured):
    """Pick the original lyrics from OpenSubsonic structuredLyrics and attach
    a matching translation (same timestamp) as `tr` when present."""
    entries = []
    for e in structured or []:
        if not isinstance(e, dict):
            continue
        lines = _parse_struct_lines(e.get("line"))
        if not lines:
            continue
        entries.append((str(e.get("lang") or "").lower(), lines))
    if not entries:
        return []
    orig_pair = None
    for lang, lines in entries:
        if not lang.startswith("zh"):
            orig_pair = (lang, lines)
            break
    if orig_pair is None:
        orig_pair = entries[0]
    trans_lines = []
    for lang, lines in entries:
        if (lang, lines) is orig_pair:
            continue
        if lang.startswith("zh"):
            trans_lines = lines
            break
    if not trans_lines and len(entries) > 1 and entries[1][1] is not orig_pair[1]:
        trans_lines = entries[1][1]
    orig = [dict(x) for x in orig_pair[1]]
    if trans_lines:
        tr_by_t = {}
        for x in trans_lines:
            if x["t"] is not None:
                tr_by_t[round(x["t"], 1)] = x["text"]
        for x in orig:
            if x["t"] is None:
                continue
            tr = tr_by_t.get(round(x["t"], 1))
            if tr and tr != x["text"]:
                x["tr"] = tr
    orig.sort(key=lambda x: (x["t"] is None, x["t"] or 0))
    return orig


_LRC_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_LRC_META = re.compile(r"^\s*\[(ar|ti|al|by|offset|re|ve|length|au|kana):", re.I)


def _parse_lrc(text):
    untimed, timed = [], []
    for raw in (text or "").splitlines():
        raw = raw.strip()
        if not raw or _LRC_META.match(raw):
            continue
        if re.search(r"lyrics not found", raw, re.I):
            continue
        tags = list(_LRC_TAG.finditer(raw))
        body = _LRC_TAG.sub("", raw).strip()
        if not body:
            continue
        if tags:
            for m in tags:
                minutes = int(m.group(1))
                secs = int(m.group(2))
                frac = (m.group(3) or "0").ljust(3, "0")
                t = round(minutes * 60 + secs + int(frac) / 1000.0, 2)
                timed.append({"t": t, "text": body})
        else:
            untimed.append({"t": None, "text": body})
    timed.sort(key=lambda x: x["t"] or 0)
    merged = []
    for line in timed:
        if merged and abs((merged[-1]["t"] or 0) - (line["t"] or 0)) < 0.02:
            prev = merged[-1]
            if line["text"] != prev["text"]:
                prev["tr"] = (prev.get("tr") + " / " + line["text"]) if prev.get("tr") else line["text"]
        else:
            merged.append(dict(line))
    # Drop placeholder lines produced by lxserver when nothing was found.
    out = [x for x in (untimed + merged) if x["text"] and "lyrics not found" not in x["text"].lower()]
    return out


async def _handle_get_lyrics(call: ServiceCall) -> dict:
    hass = call.hass
    cfg = _get_config(hass)
    data = call.data or {}
    speaker = str(data.get("speaker") or "").strip()
    title = str(data.get("title") or "").strip()[:200]
    artist = str(data.get("artist") or "").strip()[:200]
    empty = {"found": False, "synced": False, "lines": [], "error": ""}

    store = _store(hass)
    last = (store.get("_last_song") or {}).get(speaker) if speaker else None
    sid = ""
    if isinstance(last, dict) and last.get("id") and not last.get("radio"):
        lt = _norm(last.get("title") or "")
        st = _norm(title)
        if not st or (lt and (lt == st or lt in st or st in lt)):
            sid = str(last.get("id") or "")
    if not sid:
        prov = str(data.get("song_id") or "").strip()
        # Xiaomi audioIDs are numeric; Subsonic IDs look like "tx_xxx" / "local_uuid".
        if prov and not prov.isdigit() and "_" in prov and len(prov) <= 200:
            sid = prov

    key = (sid or "") + "|" + _norm(title) + "|" + _norm(artist)
    cache = store.setdefault("_lyrics_cache", {})
    hit = cache.get(key)
    if hit and time.time() - hit["at"] < LYRIC_CACHE_TTL:
        return hit["data"]
    if not sid and not title:
        return empty

    base = str(cfg.get("base_url") or "")
    if not base or "example.com" in base:
        return {**empty, "error": "subsonic_not_configured"}

    session = async_get_clientsession(hass)
    lines = []
    if sid:
        rsp = await pp._subsonic(session, cfg, "getLyricsBySongId", {"id": sid})
        if rsp:
            structured = (rsp.get("lyricsList") or {}).get("structuredLyrics") or []
            lines = _lines_from_structured(structured)
    if not lines and title:
        rsp = await pp._subsonic(session, cfg, "getLyrics", {"title": title, "artist": artist})
        if rsp:
            lines = _parse_lrc(((rsp.get("lyrics") or {}).get("value")) or "")
    if not lines and not sid and title:
        # Native playback (not pushed by us): search the library for an id so
        # OpenSubsonic getLyricsBySongId can still resolve lyrics.
        q = (title + " " + artist).strip()
        rsp = await pp._subsonic(session, cfg, "search3", {"query": q, "songCount": "1"})
        if rsp:
            entries = (rsp.get("searchResult3") or {}).get("song") or []
            if isinstance(entries, dict):
                entries = [entries]
            for e in entries:
                cand = str(e.get("id") or "").strip()
                if not cand:
                    continue
                r2 = await pp._subsonic(session, cfg, "getLyricsBySongId", {"id": cand})
                if r2:
                    lines = _lines_from_structured((r2.get("lyricsList") or {}).get("structuredLyrics") or [])
                if lines:
                    break

    result = {
        "found": bool(lines),
        "synced": any(x.get("t") is not None for x in lines),
        "lines": lines[:400],
        "error": "",
    }
    cache[key] = {"at": time.time(), "data": result}
    if len(cache) > 80:
        for k in list(cache.keys())[:len(cache) - 80]:
            cache.pop(k, None)
    return result


# ---------------------------------------------------------------------------
# Daily recommendations
# ---------------------------------------------------------------------------
def _song_entry(e):
    if not isinstance(e, dict):
        return None
    sid = str(e.get("id") or "").strip()
    if not sid or not re.fullmatch(r"[A-Za-z0-9_.:-]+", sid):
        return None
    try:
        dur = float(e.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0
    return {
        "id": sid,
        "title": str(e.get("title") or e.get("name") or ""),
        "artist": str(e.get("artist") or ""),
        "album": str(e.get("album") or ""),
        "duration": dur,
    }


def _extract_songs(rsp, key):
    box = rsp.get(key) or {}
    if not isinstance(box, dict):
        return []
    arr = box.get("song") or []
    if isinstance(arr, dict):
        arr = [arr]
    out = []
    for e in arr:
        s = _song_entry(e)
        if s:
            out.append(s)
    return out


async def _handle_daily_songs(call: ServiceCall) -> dict:
    hass = call.hass
    cfg = _get_config(hass)
    data = call.data or {}
    try:
        limit = max(1, min(int(data.get("limit") or 30), 50))
    except (TypeError, ValueError):
        limit = 30
    refresh = bool(data.get("refresh"))
    today = dt_util.now().date().isoformat()
    store = _store(hass)
    cache = store.get("_daily_cache")
    if isinstance(cache, dict) and not refresh and cache.get("date") == today and time.time() - cache.get("at", 0) < DAILY_CACHE_TTL:
        cached = cache.get("data") or {}
        if cached.get("songs"):
            return cached

    base = str(cfg.get("base_url") or "")
    if not base or "example.com" in base:
        return {"songs": [], "total": 0, "date": today, "source": "", "error": "subsonic_not_configured"}
    session = async_get_clientsession(hass)

    songs = []
    source = ""
    attempts = [
        ("getDailySongs", {"size": str(limit)}, "recommendedSongs", "daily"),
        ("getRandomSongs", {"size": str(limit)}, "randomSongs", "random"),
        ("getStarred2", {}, "starred2", "starred"),
    ]
    for endpoint, extra, key, label in attempts:
        rsp = await pp._subsonic(session, cfg, endpoint, extra)
        if not rsp:
            continue
        songs = _extract_songs(rsp, key)[:limit]
        if songs:
            source = label
            break
    result = {
        "songs": songs,
        "total": len(songs),
        "date": today,
        "source": source,
        "error": "" if songs else "no_recommendations",
    }
    store["_daily_cache"] = {"date": today, "at": time.time(), "data": result}
    return result


# ---------------------------------------------------------------------------
# Internet radio
# ---------------------------------------------------------------------------
def _parse_stations(rsp):
    raw = (rsp.get("internetRadioStations") or {}).get("internetRadioStation") or []
    if isinstance(raw, dict):
        raw = [raw]
    out = []
    seen = set()
    for i, s in enumerate(raw):
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "").strip()
        url = str(s.get("streamUrl") or "").strip()
        sid = str(s.get("id") or f"st{i}").strip()
        if not name or not url or not re.match(r"^https?://", url, re.I):
            continue
        if sid in seen:
            continue
        seen.add(sid)
        out.append({
            "id": sid,
            "name": name,
            "streamUrl": url,
            "homepageUrl": str(s.get("homepageUrl") or ""),
            "coverArt": str(s.get("coverArt") or ""),
        })
    return out


async def _get_radio_stations(hass, session, cfg, force=False):
    """Return (stations, error). Cached for RADIO_CACHE_TTL seconds."""
    store = _store(hass)
    hit = store.get("_radio_cache")
    if not force and isinstance(hit, dict) and time.time() - hit.get("at", 0) < RADIO_CACHE_TTL:
        return hit.get("stations") or [], ""
    rsp = await pp._subsonic(session, cfg, "getInternetRadioStations")
    if not rsp:
        if isinstance(hit, dict):
            return hit.get("stations") or [], ""
        return [], "subsonic_unavailable"
    stations = _parse_stations(rsp)
    store["_radio_cache"] = {"at": time.time(), "stations": stations}
    return stations, ""


async def _handle_list_radio(call: ServiceCall) -> dict:
    hass = call.hass
    cfg = _get_config(hass)
    base = str(cfg.get("base_url") or "")
    if not base or "example.com" in base:
        return {"stations": [], "total": 0, "error": "subsonic_not_configured"}
    session = async_get_clientsession(hass)
    stations, err = await _get_radio_stations(hass, session, cfg, bool(call.data.get("refresh")))
    out = [{"id": s["id"], "name": s["name"]} for s in stations]
    return {"stations": out, "total": len(out), "error": err}


def _radio_stream_path(station_id):
    return "/api/xiaomi_voice_bridge/radio/" + urllib.parse.quote(str(station_id), safe="") + ".mp3"


async def _handle_play_radio(call: ServiceCall) -> dict:
    hass = call.hass
    cfg = _get_config(hass)
    data = call.data or {}
    speaker = str(data.get("speaker") or "").strip()
    station_id = str(data.get("station_id") or "").strip()
    if not speaker:
        return {"ok": False, "error": "speaker_required"}
    if not station_id:
        return {"ok": False, "error": "station_id_required"}
    base = str(cfg.get("base_url") or "")
    if not base or "example.com" in base:
        return {"ok": False, "error": "subsonic_not_configured"}
    session = async_get_clientsession(hass)
    stations, err = await _get_radio_stations(hass, session, cfg)
    station = next((s for s in stations if s["id"] == station_id), None)
    if not station:
        stations, err = await _get_radio_stations(hass, session, cfg, force=True)
        station = next((s for s in stations if s["id"] == station_id), None)
    if not station:
        return {"ok": False, "error": "station_not_found"}
    cloud, device_id, _diag = await async_miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        return {"ok": False, "error": "no_miot_device"}
    # Cancel any playlist queue watcher so it never auto-advances over the radio.
    await pp.stop_queue(hass, speaker)
    name = str(station.get("name") or data.get("name") or "电台")
    ok = await mp.push_song(
        hass, session, cfg, cloud, device_id, speaker,
        {"id": station["id"], "title": name, "artist": "电台", "_radio": True},
        announce=True,
        announcement=f"即将播放电台{name}",
        takeover=True,
        stream_path=_radio_stream_path(station["id"]),
    )
    if not ok:
        ok = await mp.push_song(
            hass, session, cfg, cloud, device_id, speaker,
            {"id": station["id"], "title": name, "artist": "电台", "_radio": True},
            announce=False,
            stream_path=_radio_stream_path(station["id"]),
        )
    return {
        "ok": bool(ok),
        "id": station["id"],
        "name": name,
        "error": "" if ok else "push_failed",
    }


class XiaomiVoiceBridgeRadioView(HomeAssistantView):
    """Relay an internet radio stream through ffmpeg -> mp3 to Xiaomi speakers."""

    url = "/api/xiaomi_voice_bridge/radio/{station_id}.mp3"
    name = "api:xiaomi_voice_bridge:radio"
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def _find_station(self, station_id, session, cfg):
        stations, _err = await _get_radio_stations(self.hass, session, cfg)
        st = next((s for s in stations if s["id"] == station_id), None)
        if not st:
            stations, _err = await _get_radio_stations(self.hass, session, cfg, force=True)
            st = next((s for s in stations if s["id"] == station_id), None)
        return st

    async def get(self, request, station_id):
        hass = self.hass
        cfg = _get_config(hass)
        session = async_get_clientsession(hass)
        station = await self._find_station(station_id, session, cfg)
        if not station:
            _LOGGER.warning("xiaomi_voice_bridge radio: station %r not found", station_id)
            return web.Response(status=404, text="station not found")
        ffmpeg = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        if not shutil.which("ffmpeg") and not __import__("os").path.exists(ffmpeg):
            _LOGGER.error("xiaomi_voice_bridge radio: ffmpeg not installed in HA container")
            return web.Response(status=502, text="ffmpeg unavailable")
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-user_agent", USER_AGENT,
            "-i", station["streamUrl"],
            "-vn", "-ac", "2", "-ar", "44100",
            "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=1 << 20,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("xiaomi_voice_bridge radio: spawn ffmpeg failed: %s", err)
            return web.Response(status=502, text="ffmpeg spawn failed")

        err_lines = []

        async def _drain():
            try:
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    s = line.decode("utf-8", "replace").strip()
                    if s:
                        err_lines.append(s)
                        if len(err_lines) > 20:
                            del err_lines[0]
            except Exception:  # noqa: BLE001
                pass

        drain_task = asyncio.create_task(_drain())

        async def _kill():
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass

        try:
            first = await asyncio.wait_for(proc.stdout.read(32768), 15)
        except asyncio.TimeoutError:
            first = b""
        except Exception:  # noqa: BLE001
            first = b""
        if not first:
            await _kill()
            drain_task.cancel()
            tail = " | ".join(err_lines[-3:])
            _LOGGER.warning(
                "xiaomi_voice_bridge radio: first audio chunk failed for %r (code=%s): %s",
                station.get("name"), proc.returncode, tail[:400],
            )
            return web.Response(status=502, text="radio stream unavailable")

        out = web.StreamResponse(status=200, headers={
            "Content-Type": "audio/mpeg",
            "Cache-Control": "no-store",
        })
        try:
            await out.prepare(request)
            await out.write(first)
            while True:
                chunk = await proc.stdout.read(32768)
                if not chunk:
                    break
                await out.write(chunk)
            await out.write_eof()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("xiaomi_voice_bridge radio: relay ended: %s", err)
        finally:
            await _kill()
            drain_task.cancel()
        return out


async def async_setup(hass):
    """Register radio relay view and the extra music services."""
    hass.http.register_view(XiaomiVoiceBridgeRadioView(hass))
    if not hass.services.has_service(DOMAIN, "get_lyrics"):
        hass.services.async_register(
            DOMAIN, "get_lyrics", _handle_get_lyrics,
            schema=GET_LYRICS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "daily_songs"):
        hass.services.async_register(
            DOMAIN, "daily_songs", _handle_daily_songs,
            schema=DAILY_SONGS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "list_radio"):
        hass.services.async_register(
            DOMAIN, "list_radio", _handle_list_radio,
            schema=LIST_RADIO_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "play_radio"):
        hass.services.async_register(
            DOMAIN, "play_radio", _handle_play_radio,
            schema=PLAY_RADIO_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
