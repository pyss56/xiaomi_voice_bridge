"""Playlist playback for Xiaomi Voice Bridge.

Subsonic playlist discovery + per-speaker queue state machine with
ubus playback-status based auto-advance. Voice control commands
(play playlist, next, previous, shuffle, favorite, pause) are routed
here from music_player's xiaomi_voice_command listener.

Imported lazily from music_player (which is itself loaded lazily from
__init__.py), so `from .music_player import ...` cannot cycle.
"""
import asyncio
import json
import random
import re
import time
import urllib.parse

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import _LOGGER, DOMAIN, _get_config, _miot_credentials, _save_state
from .music_player import (
    _post_mina,
    _rid,
    _tts,
    _tts_wait_seconds,
    _ubus_play_operation,
    push_song,
)

# Voice phrases
PLAYLIST_PREFIXES = (
    "播放我的歌单", "放我的歌单", "播放歌单", "放歌单", "来一首歌单",
    "唱歌单", "播放列表", "我的歌单",
)
FAVORITE_PHRASES = ("收藏", "加入我喜爱", "加到我喜爱", "我喜欢", "点个赞", "收藏这首歌")
NEXT_PHRASES = ("下一首", "下首歌", "切歌", "下一曲", "下一首歌")
PREV_PHRASES = ("上一首", "上首歌", "上一曲", "上一首歌")
SHUFFLE_PHRASES = ("随机播放", "随机", " shuffle")
PAUSE_PHRASES = ("暂停", "先停", "暂停播放")


def is_playlist_or_control(command):
    """True if a voice command belongs to playlist/control, not single-song play.

    Used by the play service to avoid double handling: the poller fires the
    event (which routes here) AND calls the play service for every utterance.
    """
    c = (command or "").strip()
    if not c:
        return False
    if any(p in c for p in PLAYLIST_PREFIXES):
        return True
    if any(p in c for p in FAVORITE_PHRASES + NEXT_PHRASES + PREV_PHRASES + PAUSE_PHRASES):
        return True
    if "随机" in c and "播放" in c:
        return True
    return False

# Queue state lives in hass.data[DOMAIN]["_queues"]: speaker -> dict
QUEUE_KEY = "_queues"
STATUS_POLL_SEC = 2
# A song is considered finished when ubus position reaches duration - TAIL_SEC,
# or when position wraps back to ~0 (the speaker looping the single stream).
TAIL_SEC = 3.0


def _subsonic_params(cfg, extra):
    from .music_player import _lx_token
    p = {
        "u": cfg["user"], "t": _lx_token(cfg), "s": cfg["salt"],
        "v": "1.16.1", "c": "ha", "f": "json",
    }
    p.update(extra)
    return p


async def _subsonic(session, cfg, endpoint, extra=None):
    """GET a Subsonic endpoint; return the subsonic-response dict or None."""
    url = cfg["base_url"].rstrip("/") + "/" + endpoint + "?" + urllib.parse.urlencode(
        _subsonic_params(cfg, extra or {})
    )
    try:
        async with session.get(url, timeout=15) as resp:
            text = await resp.text()
        data = json.loads(text)
        rsp = data.get("subsonic-response") or {}
        if rsp.get("status") != "ok":
            _LOGGER.warning("xiaomi_voice_bridge subsonic %s status=%s msg=%s",
                            endpoint, rsp.get("status"), rsp.get("message"))
            return None
        return rsp
    except Exception as err:
        _LOGGER.error("xiaomi_voice_bridge subsonic %s failed: %s", endpoint, err)
        return None


def _as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


async def find_playlist(session, cfg, spoken_name):
    """Find a playlist by spoken name across my playlists and all playlists.

    Returns (playlist_id, canonical_name, is_public) or None. Server has no
    name search, so we fetch all and match locally: exact first, then
    contains; my playlists (public=false) win over shared ones.
    """
    rsp = await _subsonic(session, cfg, "getPlaylists")
    if not rsp:
        return None
    plays = _as_list((rsp.get("playlists") or {}).get("playlist"))
    if not plays:
        return None
    name = (spoken_name or "").strip()
    exact, partial = [], []
    for p in plays:
        pname = (p.get("name") or "").strip()
        if not pname:
            continue
        if pname == name:
            exact.append(p)
        elif name and name in pname:
            partial.append(p)
    exact.sort(key=lambda p: bool(p.get("public")))
    partial.sort(key=lambda p: bool(p.get("public")))
    chosen = (exact or partial)[0] if (exact or partial) else None
    if not chosen and name:
        # Fuzzy fallback for ASR homophones (e.g. 三十 -> 三石). Only accept a
        # unique same-length candidate to avoid matching an unrelated playlist.
        fuzzy = [p for p in plays
                 if len(p.get("name") or "") == len(name)
                 and sum(a == b for a, b in zip((p.get("name") or ""), name)) >= len(name) - 1]
        if len(fuzzy) == 1:
            chosen = fuzzy[0]
            _LOGGER.info("xiaomi_voice_bridge playlist fuzzy %r -> %r", name, chosen.get("name"))
    if not chosen:
        _LOGGER.info("xiaomi_voice_bridge playlist %r not found among %d playlists", name, len(plays))
        return None
    _LOGGER.info("xiaomi_voice_bridge playlist %r -> id=%s name=%r public=%s",
                 name, chosen.get("id"), chosen.get("name"), chosen.get("public"))
    return chosen.get("id"), chosen.get("name"), bool(chosen.get("public"))


async def playlist_songs(session, cfg, playlist_id):
    """Return [{id,title,artist,duration}] for a playlist, in order."""
    rsp = await _subsonic(session, cfg, "getPlaylist", {"id": playlist_id})
    if not rsp:
        return []
    entries = _as_list((rsp.get("playlist") or {}).get("entry"))
    songs = []
    for e in entries:
        sid = e.get("id")
        if not sid:
            continue
        try:
            dur = float(e.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        songs.append({
            "id": str(sid),
            "title": e.get("title") or e.get("name") or "",
            "artist": e.get("artist") or "",
            "duration": dur,
        })
    return songs


async def star_song(session, cfg, song_id):
    """Add a song to 'love' (my favorites) via Subsonic star."""
    rsp = await _subsonic(session, cfg, "star", {"id": song_id})
    return rsp is not None


async def add_to_playlist(session, cfg, playlist_id, song_id):
    """Add a song to an existing playlist via updatePlaylist?songIdToAdd."""
    rsp = await _subsonic(session, cfg, "updatePlaylist", {
        "playlistId": playlist_id, "songIdToAdd": song_id,
    })
    return rsp is not None


def _queues(hass):
    return hass.data.setdefault(DOMAIN, {}).setdefault(QUEUE_KEY, {})


def _current_song(queue):
    order = queue.get("order") or []
    idx = queue.get("pos", 0)
    if not order or idx < 0 or idx >= len(order):
        return None
    return queue["songs"][order[idx]]


async def _ubus_play_status(session, cloud, device_id):
    """Poll player_get_play_status; return {status, position, duration} in seconds."""
    body = urllib.parse.urlencode({
        "deviceId": device_id,
        "method": "player_get_play_status",
        "path": "mediaplayer",
        "message": json.dumps({}, ensure_ascii=False),
        "requestId": _rid(),
    })
    text = await _post_mina(session, "/remote/ubus", body, cloud)
    rdt = json.loads(text)
    if rdt.get("code") != 0:
        return None
    raw = ((rdt.get("data") or {}).get("info") or "")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return None
    if not isinstance(raw, dict):
        return None
    detail = raw.get("play_song_detail") or {}
    try:
        status = int(raw.get("status", -1))
    except (TypeError, ValueError):
        status = -1
    try:
        position = float(detail.get("position", 0)) / 1000.0
    except (TypeError, ValueError):
        position = 0.0
    try:
        duration = float(detail.get("duration", 0)) / 1000.0
    except (TypeError, ValueError):
        duration = 0.0
    return {"status": status, "position": position, "duration": duration}


async def _advance(hass, speaker, direction):
    """Move queue position by direction (+1/-1) and push that song."""
    queue = _queues(hass).get(speaker)
    if not queue or not queue.get("order"):
        return False
    order = queue["order"]
    new_pos = queue.get("pos", 0) + direction
    if new_pos < 0:
        new_pos = len(order) - 1
    elif new_pos >= len(order):
        if queue.get("repeat"):
            new_pos = 0
        else:
            _LOGGER.info("xiaomi_voice_bridge playlist %s: end of queue -> stop", speaker)
            cloud, device_id, _diag = _miot_credentials(hass, speaker)
            if cloud and device_id:
                try:
                    await _ubus_play_operation(async_get_clientsession(hass), cloud, device_id, "stop")
                except Exception as err:
                    _LOGGER.debug("xiaomi_voice_bridge end stop failed: %s", err)
            await stop_queue(hass, speaker)
            return False
    queue["pos"] = new_pos
    queue["generation"] = queue.get("generation", 0) + 1
    song = _current_song(queue)
    if not song:
        return False
    cfg = _get_config(hass)
    cloud, device_id, _diag = _miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        return False
    session = async_get_clientsession(hass)
    ok = await push_song(hass, session, cfg, cloud, device_id, speaker, song, announce=False)
    if ok:
        _start_watcher(hass, speaker)
    return ok


async def _watch_queue(hass, speaker, generation):
    """Poll ubus playback status; auto-advance when the current song finishes."""
    try:
        while True:
            await asyncio.sleep(STATUS_POLL_SEC)
            queue = _queues(hass).get(speaker)
            if not queue or queue.get("generation") != generation or queue.get("paused"):
                return
            cloud, device_id, _diag = _miot_credentials(hass, speaker)
            if cloud is None or not device_id:
                continue
            session = async_get_clientsession(hass)
            try:
                st = await _ubus_play_status(session, cloud, device_id)
            except Exception as err:
                _LOGGER.debug("xiaomi_voice_bridge playlist status %s: %s", speaker, err)
                continue
            if not st:
                continue
            song = _current_song(queue)
            expected = (song or {}).get("duration", 0)
            dur = st.get("duration") or expected
            pos = st.get("position", 0)
            status = st.get("status", -1)
            last_pos = queue.get("_last_pos", 0.0)
            queue["_last_pos"] = pos
            _LOGGER.debug("xiaomi_voice_bridge playlist watch %s gen=%s status=%s pos=%.1f dur=%.1f last=%.1f",
                          speaker, generation, status, pos, dur, last_pos)
            # Song finished when: position near end, OR position wrapped back
            # to ~0 (speaker looped the stream), OR status idle with duration.
            wrapped = last_pos > 10 and pos < last_pos - 10
            finished = (dur > 0 and pos >= dur - TAIL_SEC) or wrapped or (
                status in (0, 3) and dur == 0 and expected > 0 and pos == 0)
            if finished:
                _LOGGER.info("xiaomi_voice_bridge playlist %s song finished (pos=%.1f dur=%.1f wrapped=%s)",
                             speaker, pos, dur, wrapped)
                if queue.get("single"):
                    # Single song: stop instead of replaying.
                    try:
                        await _ubus_play_operation(session, cloud, device_id, "stop")
                    except Exception as err:
                        _LOGGER.debug("xiaomi_voice_bridge single stop failed: %s", err)
                    await stop_queue(hass, speaker)
                else:
                    await _advance(hass, speaker, +1)
                return
    except asyncio.CancelledError:
        return
    except Exception as err:
        _LOGGER.error("xiaomi_voice_bridge playlist watcher %s: %s", speaker, err)


def _start_watcher(hass, speaker):
    queue = _queues(hass).get(speaker)
    if not queue:
        return
    task = queue.get("task")
    if task and not task.done():
        task.cancel()
    generation = queue.get("generation", 0)
    try:
        queue["task"] = hass.async_create_background_task(
            _watch_queue(hass, speaker, generation), "xiaomi_voice_bridge_playlist_watch"
        )
    except AttributeError:
        queue["task"] = hass.async_create_task(_watch_queue(hass, speaker, generation))


def start_single_queue(hass, speaker, song):
    """Track a single song so the watcher stops it when finished (no replay)."""
    await_stop = _queues(hass).get(speaker)
    if await_stop and await_stop.get("task") and not await_stop["task"].done():
        await_stop["task"].cancel()
    queue = {
        "songs": [song], "order": [0], "pos": 0,
        "single": True, "shuffle": False, "repeat": False,
        "playlist_name": "", "paused": False, "generation": 1,
        "started_at": time.time(), "_last_pos": 0.0,
    }
    _queues(hass)[speaker] = queue
    _start_watcher(hass, speaker)
    _LOGGER.info("xiaomi_voice_bridge: single queue started for %s song=%r", speaker, song.get("title"))


async def stop_queue(hass, speaker):
    """Stop and clear the playlist queue for a speaker."""
    queue = _queues(hass).pop(speaker, None)
    if not queue:
        return False
    task = queue.get("task")
    if task and not task.done():
        task.cancel()
    queue["generation"] = queue.get("generation", 0) + 1
    _LOGGER.info("xiaomi_voice_bridge playlist %s: queue stopped/cleared", speaker)
    return True


async def start_playlist(hass, cfg, speaker, playlist_id, name, songs, shuffle=False):
    """Build a queue and play its first song."""
    if not songs:
        _LOGGER.warning("xiaomi_voice_bridge playlist %r has no songs", name)
        return False
    await stop_queue(hass, speaker)
    order = list(range(len(songs)))
    if shuffle:
        random.shuffle(order)
    queue = {
        "songs": songs,
        "order": order,
        "pos": 0,
        "shuffle": shuffle,
        "repeat": False,
        "playlist_id": playlist_id,
        "playlist_name": name,
        "paused": False,
        "generation": 1,
        "started_at": time.time(),
    }
    _queues(hass)[speaker] = queue
    cloud, device_id, _diag = _miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        _LOGGER.error("xiaomi_voice_bridge playlist: no creds for %s", speaker)
        await stop_queue(hass, speaker)
        return False
    session = async_get_clientsession(hass)
    ok = await push_song(hass, session, cfg, cloud, device_id, speaker, songs[order[0]], announce=True,
                         announcement=f"即将播放歌单{name}")
    if ok:
        _start_watcher(hass, speaker)
    return ok


async def handle_command(hass, command, speaker):
    """Route a voice command to playlist control. Return True if handled."""
    command = (command or "").strip()
    if not command:
        return False
    cfg = _get_config(hass)
    speaker = (speaker or "").strip()
    if not speaker:
        speakers = cfg.get("speakers") or [cfg.get("speaker")]
        speaker = speakers[0] if speakers else ""

    # Favorite: add the currently playing song to love (or named playlist)
    if any(p in command for p in FAVORITE_PHRASES):
        queue = _queues(hass).get(speaker)
        song = _current_song(queue) if queue else None
        if not song:
            _LOGGER.info("xiaomi_voice_bridge favorite: no current song for %s", speaker)
            return False
        session = async_get_clientsession(hass)
        ok = await star_song(session, cfg, song["id"])
        _LOGGER.info("xiaomi_voice_bridge favorite %r song=%s ok=%s", speaker, song["id"], ok)
        return ok

    # Next / previous
    if any(p in command for p in NEXT_PHRASES):
        return await _advance(hass, speaker, +1)
    if any(p in command for p in PREV_PHRASES):
        return await _advance(hass, speaker, -1)

    # Pause: pause ubus, mark queue paused so watcher won't advance
    if any(p in command for p in PAUSE_PHRASES):
        queue = _queues(hass).get(speaker)
        if not queue:
            return False
        cloud, device_id, _diag = _miot_credentials(hass, speaker)
        if cloud is None or not device_id:
            return False
        session = async_get_clientsession(hass)
        ok = await _ubus_play_operation(session, cloud, device_id, "pause")
        queue["paused"] = True
        _LOGGER.info("xiaomi_voice_bridge playlist %s paused ok=%s", speaker, ok)
        return ok

    # Shuffle toggle for an active queue
    if any(p in command for p in SHUFFLE_PHRASES) and not any(p in command for p in PLAYLIST_PREFIXES):
        queue = _queues(hass).get(speaker)
        if not queue:
            return False
        queue["shuffle"] = not queue.get("shuffle", False)
        if queue["shuffle"]:
            current = _current_song(queue)
            rest = [i for i in queue["songs"] if i is not current]
            random.shuffle(rest)
            queue["order"] = ([queue["songs"].index(current)] if current else []) + [queue["songs"].index(i) for i in rest]
            queue["pos"] = 0
        _LOGGER.info("xiaomi_voice_bridge playlist %s shuffle=%s", speaker, queue["shuffle"])
        return True

    # Play playlist: "播放歌单 <name>" / "播放列表 <name>" / "随机播放歌单 <name>"
    name = None
    for prefix in PLAYLIST_PREFIXES:
        if command.startswith(prefix):
            name = command[len(prefix):].strip(" ，,。的")
            break
    if name is None:
        return False
    if not name:
        _LOGGER.info("xiaomi_voice_bridge: playlist command without name")
        return False
    session = async_get_clientsession(hass)
    found = await find_playlist(session, cfg, name)
    if not found:
        return False
    playlist_id, canonical, _public = found
    songs = await playlist_songs(session, cfg, playlist_id)
    shuffle = any(p in command for p in SHUFFLE_PHRASES)
    return await start_playlist(hass, cfg, speaker, playlist_id, canonical, songs, shuffle=shuffle)
