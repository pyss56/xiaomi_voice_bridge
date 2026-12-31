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

from . import (
    _LOGGER,
    DOMAIN,
    DEFAULT_AUDIO_ID,
    FOREIGN_REPUSH_MAX,
    FOREIGN_THRESHOLD,
    GUARD_SEC,
    STOP_SETTLE_SEC,
    _cfg_on,
    _get_config,
    async_miot_credentials,
    _save_state,
)
from .music_player import (
    _post_mina,
    _rid,
    _stop_twice,
    _tts,
    _tts_wait_seconds,
    _ubus_play_operation,
    prefetch_song,
    push_song,
)

# Voice phrases (defaults; overridable in the integration options UI)
DEF_PLAYLIST_PREFIXES = (
    "播放我的歌单", "放我的歌单", "播放歌单", "放歌单", "我的歌单", "播放列表",
    "播放榜单", "榜单",  # leaderboards are playlists too (榜单·抖快榜 etc.)
)
DEF_FAVORITE_PHRASES = ("收藏", "加入我喜爱", "我喜欢")
# "下一首歌"/"换首歌" 这类整句也收进来；"换一首周杰伦的歌" 不是连续子串，
# 不会被误判成切歌。
DEF_NEXT_PHRASES = ("下一首", "下首歌", "下一曲", "切歌", "换首歌", "换一首歌")
DEF_PREV_PHRASES = ("上一首", "上首歌", "上一曲")
DEF_SHUFFLE_PHRASES = ("随机播放", "随机")
DEF_PAUSE_PHRASES = ("暂停", "先停")
DEF_STOP_PHRASES = ("停止播放", "停止音乐", "别播了", "停一下", "停播")


def _phrases(cfg, key, default):
    """Read a comma-separated phrase list from config, fall back to default."""
    raw = (cfg or {}).get(key)
    if raw is None or raw == "":
        return default
    return tuple(p.strip() for p in str(raw).split(",") if p.strip()) or default


def is_playlist_or_control(command, cfg=None):
    """True if a voice command belongs to playlist/control, not single-song play.

    Used by the play service to avoid double handling: the poller fires the
    event (which routes here) AND calls the play service for every utterance.
    """
    c = (command or "").strip()
    if not c:
        return False
    pl = _phrases(cfg, "playlist_keywords", DEF_PLAYLIST_PREFIXES) + ("播放榜单", "榜单")
    fav = _phrases(cfg, "favorite_keywords", DEF_FAVORITE_PHRASES)
    nxt = _phrases(cfg, "next_keywords", DEF_NEXT_PHRASES)
    prv = _phrases(cfg, "prev_keywords", DEF_PREV_PHRASES)
    shf = _phrases(cfg, "shuffle_keywords", DEF_SHUFFLE_PHRASES)
    pau = _phrases(cfg, "pause_keywords", DEF_PAUSE_PHRASES)
    stp = _phrases(cfg, "stop_keywords", DEF_STOP_PHRASES)
    if any(p in c for p in pl):
        return True
    if any(p in c for p in fav + nxt + prv + pau + stp):
        return True
    if any(p in c for p in shf):
        return True
    return False

# Queue state lives in hass.data[DOMAIN]["_queues"]: speaker -> dict
QUEUE_KEY = "_queues"
STATUS_POLL_SEC = 2
# The watcher's auto-advance and a near-simultaneous voice "next" both call
# _advance. Ignore the second one so a finished song cannot push two tracks.
ADVANCE_DEBOUNCE_SEC = 1.0
# Diagnostics throttle: the watcher polls every STATUS_POLL_SEC, so logging every
# tick floods home-assistant.log. Log immediately on a status change, otherwise
# at most once per WATCH_LOG_SEC.
WATCH_LOG_SEC = 30.0
# A song is considered finished when ubus position reaches duration - TAIL_SEC,
# or when position wraps back to ~0 (the speaker looping the single stream).
TAIL_SEC = 3.0
# Never conclude "finished" before this fraction of the expected duration has
# elapsed (or MIN_PLAY_SEC, whichever is smaller). Guards against a bogus idle
# status right after playback starts causing an immediate skip.
MIN_PLAY_RATIO = 0.5
MIN_PLAY_SEC = 20.0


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


PLAYLIST_CACHE_KEY = "_playlist_cache"
PLAYLIST_CACHE_TTL = 300  # seconds


async def _get_playlists_cached(hass, session, cfg):
    """Fetch getPlaylists, cached in hass.data for TTL seconds (avoids repeat RTT)."""
    import time as _time
    cache = hass.data.setdefault(DOMAIN, {})
    hit = cache.get(PLAYLIST_CACHE_KEY)
    if hit and _time.time() - hit[0] < PLAYLIST_CACHE_TTL:
        return hit[1]
    rsp = await _subsonic(session, cfg, "getPlaylists")
    if rsp:
        plays = _as_list((rsp.get("playlists") or {}).get("playlist"))
        cache[PLAYLIST_CACHE_KEY] = (_time.time(), plays)
        return plays
    return None


def _alias_map(cfg):
    """Parse 'playlist_aliases': '别名=歌单名,别名2=歌单名2' -> {别名: 歌单名}."""
    out = {}
    raw = (cfg or {}).get("playlist_aliases") or ""
    for item in str(raw).split(","):
        if "=" in item:
            alias, target = item.split("=", 1)
            alias, target = alias.strip(), target.strip()
            if alias and target:
                out[alias] = target
    return out


async def find_playlist(hass, session, cfg, spoken_name):
    """Find a playlist by spoken name across my playlists and all playlists.

    Returns (playlist_id, canonical_name, is_public) or None. Aliases from the
    UI (e.g. 走快跑=抖快榜) are checked first, then exact/contains, then fuzzy.
    """
    plays = await _get_playlists_cached(hass, session, cfg)
    if not plays:
        return None
    name = (spoken_name or "").strip()
    # Normalize away separators (榜单·抖快榜 -> 榜单抖快榜) so ASR text without
    # the middle dot still matches. Keep original names for scoring/display.
    def norm(s):
        return re.sub(r"[\s·・.．\-—_、,，:：]", "", s or "").lower()
    # Alias first: a UI-configured alias maps directly to a target playlist name.
    aliases = _alias_map(cfg)
    if name in aliases:
        name = aliases[name]
        _LOGGER.info("xiaomi_voice_bridge playlist alias -> %r", name)
    nname = norm(name)
    exact, partial = [], []
    for p in plays:
        pname = (p.get("name") or "").strip()
        if not pname:
            continue
        npname = norm(pname)
        if npname == nname:
            exact.append(p)
        elif nname and (nname in npname or npname in nname):
            partial.append(p)
    exact.sort(key=lambda p: (bool(p.get("public")), len(p.get("name") or "")))
    # Prefer the tightest (shortest) name so "榜单抖快榜" doesn't pick a longer
    # "榜单·抖快榜排行榜" over the exact one.
    partial.sort(key=lambda p: (bool(p.get("public")), abs(len(norm(p.get("name"))) - len(nname))))
    chosen = (exact or partial)[0] if (exact or partial) else None
    if not chosen and name and len(nname) >= 2:
        # Fuzzy fallback for ASR errors (三十->三石, 抖快榜->走快跑). Score each
        # candidate by the best character-overlap against any same-length
        # substring of its normalized name. Accept only a UNIQUE top scorer
        # meeting a threshold, to avoid matching an unrelated playlist.
        def lcs(a, b):
            prev = [0] * (len(b) + 1)
            for ca in a:
                cur = [0]
                for j, cb in enumerate(b):
                    cur.append(prev[j] + 1 if ca == cb else max(prev[j + 1], cur[j]))
                prev = cur
            return prev[-1]
        scored = []
        for p in plays:
            npname = norm(p.get("name") or "")
            if not npname:
                continue
            best = 0
            for k in range(max(1, len(nname) - 1), min(len(npname), len(nname) + 1) + 1):
                for i in range(0, len(npname) - k + 1):
                    best = max(best, lcs(nname, npname[i:i + k]))
            scored.append((best, p))
        scored.sort(key=lambda t: t[0], reverse=True)
        if scored and scored[0][0] >= 1:
            top = scored[0][0]
            winners = [p for s, p in scored if s == top]
            if len(winners) == 1:
                chosen = winners[0]
                _LOGGER.info("xiaomi_voice_bridge playlist fuzzy %r -> %r (score=%d)",
                             name, chosen.get("name"), top)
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


def queue_state(hass, speaker):
    """Expose the active queue for a speaker to the UI (read-only).

    Returns a plain dict with the songs in play order and the current index,
    or {"songs": [], ...} when there is no queue. Never raises.
    """
    speaker = (speaker or "").strip()
    queue = _queues(hass).get(speaker) if speaker else None
    if not queue or not queue.get("order"):
        return {"ok": True, "name": "", "mode": "sequential", "pos": 0,
                "total": 0, "songs": []}
    order = queue["order"]
    songs = queue.get("songs") or []
    out = []
    for i in order:
        s = songs[i] if 0 <= i < len(songs) else {}
        out.append({
            "id": str(s.get("id") or ""),
            "title": str(s.get("title") or ""),
            "artist": str(s.get("artist") or ""),
            "duration": s.get("duration", 0),
        })
    pos = int(queue.get("pos", 0))
    cur = out[pos] if 0 <= pos < len(out) else {}
    seen_dur = queue.get("_seen_dur")
    return {
        "ok": True,
        "name": str(queue.get("playlist_name") or ""),
        "mode": str(queue.get("mode") or "sequential"),
        "pos": pos,
        "total": len(out),
        "songs": out,
        # 2 秒级 ubus 实时进度/状态，供播放页绕过米家云 ~30s 轮询滞后
        "position": float(queue.get("_last_pos") or 0),
        "duration": float(seen_dur or cur.get("duration") or 0),
        "status": int(queue.get("_last_status")) if queue.get("_last_status") is not None else -1,
    }


def _next_song(queue):
    order = queue.get("order") or []
    if not order:
        return None
    idx = queue.get("pos", 0) + 1
    if idx >= len(order):
        if not queue.get("repeat"):
            return None
        idx = 0
    if idx < 0 or idx >= len(order):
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
    audio_id = detail.get("audio_id")
    if audio_id is not None:
        audio_id = str(audio_id)
    return {"status": status, "position": position, "duration": duration,
            "audio_id": audio_id}


def _start_preload(hass, speaker):
    """Cache the next queue item in the background so a skip starts instantly."""
    queue = _queues(hass).get(speaker)
    if not queue:
        return
    song = _next_song(queue)
    if not song:
        return
    task = queue.get("_preload_task")
    if task and not task.done():
        task.cancel()
    generation = queue.get("generation", 0)

    async def _run():
        if _queues(hass).get(speaker) is not queue:
            return
        if queue.get("generation") != generation:
            return
        await prefetch_song(hass, _get_config(hass), song)

    try:
        queue["_preload_task"] = hass.async_create_background_task(
            _run(), "xiaomi_voice_bridge_preload"
        )
    except AttributeError:
        queue["_preload_task"] = hass.async_create_task(_run())


async def _advance(hass, speaker, direction, from_voice=False):
    """Move queue position by direction (+1/-1) and push that song.

    Returns a status string, not a bool, because the caller needs to tell
    "nothing to do" apart from "already handled":
      ok        - moved and pushed
      debounced - the auto-advance just did it (< ADVANCE_DEBOUNCE_SEC ago)
      end       - past the last song and repeat is off
      none      - no queue for this speaker
      fail      - push kept failing; playback is stuck

    ``from_voice`` matters at the end of the queue: an auto-advance must stop
    there (the list is over), but a **voice** "next" should not kill the music
    -- the caller falls back to the speaker's own next (`_device_skip`).
    """
    queue = _queues(hass).get(speaker)
    if not queue or not queue.get("order"):
        return "none"
    now = time.time()
    if now - queue.get("_last_advance_ts", 0.0) < ADVANCE_DEBOUNCE_SEC:
        _LOGGER.info(
            "xiaomi_voice_bridge playlist %s: duplicate advance ignored", speaker
        )
        return "debounced"
    queue["_last_advance_ts"] = now
    order = queue["order"]
    new_pos = queue.get("pos", 0) + direction
    if new_pos < 0:
        new_pos = len(order) - 1
    elif new_pos >= len(order):
        if queue.get("repeat"):
            new_pos = 0
        elif from_voice:
            # 语音点「下一首」时队列已到底：不停止播放，交给设备自己切歌。
            _LOGGER.info(
                "xiaomi_voice_bridge playlist %s: voice next at end of queue -> device skip",
                speaker,
            )
            return "end"
        else:
            _LOGGER.info("xiaomi_voice_bridge playlist %s: end of queue -> stop", speaker)
            cloud, device_id, _diag = await async_miot_credentials(hass, speaker)
            if cloud and device_id:
                try:
                    await _ubus_play_operation(async_get_clientsession(hass), cloud, device_id, "stop")
                except Exception as err:
                    _LOGGER.debug("xiaomi_voice_bridge end stop failed: %s", err)
            await stop_queue(hass, speaker)
            return "end"
    queue["pos"] = new_pos
    queue["generation"] = queue.get("generation", 0) + 1
    queue["started_at"] = time.time()
    queue["_last_pos"] = 0.0
    queue.pop("_seen_dur", None)
    queue["_foreign_streak"] = 0
    queue["_repush_count"] = 0
    song = _current_song(queue)
    if not song:
        return "none"
    cfg = _get_config(hass)
    cloud, device_id, _diag = await async_miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        return "fail"
    session = async_get_clientsession(hass)
    ok = await push_song(hass, session, cfg, cloud, device_id, speaker, song, announce=False)
    if not ok:
        # A failed push used to stall the queue silently (no watcher is started,
        # so nothing ever retries). Retry once, then skip forward so playback
        # keeps moving instead of appearing dead.
        _LOGGER.warning(
            "xiaomi_voice_bridge playlist %s: push failed for %r, retrying once",
            speaker, song.get("title"),
        )
        await asyncio.sleep(1.0)
        ok = await push_song(hass, session, cfg, cloud, device_id, speaker, song, announce=False)
    if ok:
        queue["_skip_count"] = 0
        _start_watcher(hass, speaker)
        _start_preload(hass, speaker)
        return "ok"
    skipped = int(queue.get("_skip_count", 0)) + 1
    queue["_skip_count"] = skipped
    if skipped <= 3 and len(order) > 1:
        _LOGGER.warning(
            "xiaomi_voice_bridge playlist %s: skipping %r after %d failed push(es)",
            speaker, song.get("title"), skipped,
        )
        queue["_last_advance_ts"] = 0.0
        return await _advance(hass, speaker, direction, from_voice=from_voice)
    queue["_skip_count"] = 0
    _LOGGER.error("xiaomi_voice_bridge playlist %s: push keeps failing, stopping", speaker)
    return "fail"


async def _device_skip(hass, speaker, direction):
    """Fall back to the speaker's OWN next/previous (no bridge queue).

    Used when a voice "next" arrives with no queue, or when the queue is
    already at its end: the user asked for different music, so let Xiaoai
    continue its own list instead of doing nothing / stopping playback.
    """
    cloud, device_id, diag = await async_miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        _LOGGER.info("xiaomi_voice_bridge device skip: no creds for %s (%s)", speaker, diag)
        return False
    session = async_get_clientsession(hass)
    tries = ("next", "play_next") if direction > 0 else ("previous", "prev", "play_previous")
    for act in tries:
        try:
            if await _ubus_play_operation(session, cloud, device_id, act):
                _LOGGER.info("xiaomi_voice_bridge device skip %s via %s", speaker, act)
                return True
        except Exception as err:  # noqa: BLE001 - 固件差异，继续试下一个名字
            _LOGGER.debug("xiaomi_voice_bridge device skip %s %s failed: %s", speaker, act, err)
    return False


def _foreign_playback(st, hass, device_id, cfg):
    """判定音箱正在播放「不是我们推的」内容（TrackFerry watch.go foreign）。

    仅当本轮经 player_play_music 推送（其 audio_id 会回显在 play_song_detail）、
    播放器报告播放中、且回显的 audio_id 非空又与本次送出的值不同时成立。
    player_play_url 不带 audio_id，标记接口后由 guard 自动跳过。
    """
    if not _cfg_on(cfg, "ownership_guard"):
        return False
    store = hass.data.get(DOMAIN, {})
    if store.get("_last_play_api", {}).get(device_id) != "music":
        return False
    sent = store.get("_last_audio_id", {}).get(device_id) or DEFAULT_AUDIO_ID
    echo = st.get("audio_id")
    return st.get("status") == 1 and bool(echo) and str(echo) != str(sent)


async def _watch_queue(hass, speaker, generation):
    """Poll ubus playback status; auto-advance when the current song finishes."""
    try:
        while True:
            await asyncio.sleep(STATUS_POLL_SEC)
            queue = _queues(hass).get(speaker)
            if not queue or queue.get("generation") != generation or queue.get("paused"):
                return
            cloud, device_id, _diag = await async_miot_credentials(hass, speaker)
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
            # Queue songs built from a search result (artist queue, LLM list)
            # carry no duration metadata, so `expected` used to be 0 and the
            # "status idle + no duration" branch below could never fire -> the
            # watcher polled forever and the queue appeared stuck.
            # Remember the duration the speaker reported for this song and use it
            # as the expected length from then on.
            if st.get("duration"):
                queue["_seen_dur"] = st["duration"]
            expected = (song or {}).get("duration", 0) or queue.get("_seen_dur", 0)
            dur = st.get("duration") or expected
            pos = st.get("position", 0)
            status = st.get("status", -1)
            last_pos = queue.get("_last_pos", 0.0)
            queue["_last_pos"] = pos
            prev_status = queue.get("_last_status")
            queue["_last_status"] = status
            log_ts = time.time()
            if status != prev_status or log_ts - queue.get("_last_log_ts", 0.0) >= WATCH_LOG_SEC:
                queue["_last_log_ts"] = log_ts
                _LOGGER.debug("xiaomi_voice_bridge playlist watch %s gen=%s status=%s pos=%.1f dur=%.1f last=%.1f",
                              speaker, generation, status, pos, dur, last_pos)
            # Song finished when: position near end, OR position wrapped back
            # to ~0 (speaker looped the stream), OR status idle with duration.
            wrapped = last_pos > 10 and pos < last_pos - 10
            elapsed = time.time() - queue.get("started_at", time.time())
            min_play = min(expected * MIN_PLAY_RATIO, MIN_PLAY_SEC) if expected > 0 else MIN_PLAY_SEC
            guarded = elapsed >= min_play  # don't trust an idle status right after start

            # 归属校验（TrackFerry watch.go）：起播守护窗口内，若小爱或别的来源
            # 抢走播放器，连续 FOREIGN_THRESHOLD 次判定为外源后二次停止并重推本曲。
            cfg = _get_config(hass)
            foreign = _foreign_playback(st, hass, device_id, cfg)
            if foreign and elapsed < GUARD_SEC:
                queue["_foreign_streak"] = queue.get("_foreign_streak", 0) + 1
                repush = queue.get("_repush_count", 0)
                if (queue["_foreign_streak"] >= FOREIGN_THRESHOLD
                        and repush < FOREIGN_REPUSH_MAX and song):
                    queue["_repush_count"] = repush + 1
                    queue["_foreign_streak"] = 0
                    store = hass.data.setdefault(DOMAIN, {})
                    _LOGGER.info(
                        "xiaomi_voice_bridge playlist %s foreign playback detected "
                        "(echo=%s sent=%s), re-pushing #%d",
                        speaker, st.get("audio_id"),
                        store.get("_last_audio_id", {}).get(device_id), repush + 1,
                    )
                    try:
                        settle = float(cfg.get("stop_settle_sec", STOP_SETTLE_SEC))
                    except (TypeError, ValueError):
                        settle = STOP_SETTLE_SEC
                    await _stop_twice(session, cloud, device_id, max(0.0, settle))
                    ok = await push_song(hass, session, cfg, cloud, device_id, speaker,
                                         song, announce=False)
                    queue["started_at"] = time.time()
                    queue["_last_pos"] = 0.0
                    queue.pop("_seen_dur", None)
                    if ok:
                        _start_watcher(hass, speaker)
                    return
            else:
                queue["_foreign_streak"] = 0

            finished = guarded and (
                (dur > 0 and pos >= dur - TAIL_SEC) or wrapped or (
                    status in (0, 3) and dur == 0 and pos == 0
                    and (expected > 0 or last_pos > 0)))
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
                elif queue.get("repeat"):
                    # repeat_one: replay the same song.
                    queue["generation"] = queue.get("generation", 0) + 1
                    queue["started_at"] = time.time()
                    queue["_last_pos"] = 0.0
                    queue["_foreign_streak"] = 0
                    queue["_repush_count"] = 0
                    ok = await push_song(hass, session, _get_config(hass), cloud, device_id, speaker, song, announce=False)
                    if ok:
                        _start_watcher(hass, speaker)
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
    preload_task = queue.get("_preload_task")
    if preload_task and not preload_task.done():
        preload_task.cancel()
    queue["generation"] = queue.get("generation", 0) + 1
    _LOGGER.info("xiaomi_voice_bridge playlist %s: queue stopped/cleared", speaker)
    return True


async def start_playlist(hass, cfg, speaker, playlist_id, name, songs, shuffle=False, mode=None,
                         announcement=None):
    """Build a queue and play its first song.

    play mode priority: an explicit "随机" in the voice command (shuffle=True)
    > a per-call ``mode`` from the panel > the integration's configured
    ``play_mode`` > sequential. Accepted modes: sequential | repeat_one | shuffle.

    ``announcement`` overrides the default "即将播放歌单<name>" TTS line -- the
    artist queue ("播放胡彦斌的歌曲") needs a sentence that reads naturally.
    """
    if not songs:
        _LOGGER.warning("xiaomi_voice_bridge playlist %r has no songs", name)
        return False
    await stop_queue(hass, speaker)
    # Per-call mode (from the panel) overrides the configured default; keep the
    # old behaviour when mode is not supplied so voice flow is unchanged.
    chosen = mode if mode is not None else cfg.get("play_mode")
    chosen = str(chosen or "sequential").lower()
    mode = chosen if chosen in ("sequential", "repeat_one", "shuffle") else "sequential"
    if shuffle:
        mode = "shuffle"  # voice "随机" overrides
    order = list(range(len(songs)))
    if mode == "shuffle":
        random.shuffle(order)
    queue = {
        "songs": songs,
        "order": order,
        "pos": 0,
        "shuffle": mode == "shuffle",
        "repeat": mode == "repeat_one",
        "mode": mode,
        "playlist_id": playlist_id,
        "playlist_name": name,
        "paused": False,
        "generation": 1,
        "started_at": time.time(),
        "_last_pos": 0.0,
    }
    _queues(hass)[speaker] = queue
    cloud, device_id, _diag = await async_miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        _LOGGER.error("xiaomi_voice_bridge playlist: no creds for %s", speaker)
        await stop_queue(hass, speaker)
        return False
    session = async_get_clientsession(hass)
    say = announcement or f"即将播放歌单{name}"
    queue["_foreign_streak"] = 0
    queue["_repush_count"] = 0
    ok = await push_song(hass, session, cfg, cloud, device_id, speaker, songs[order[0]], announce=True,
                         announcement=say, takeover=True)
    if not ok:
        _LOGGER.warning(
            "xiaomi_voice_bridge playlist %s: first push failed, retrying once", speaker
        )
        await asyncio.sleep(1.0)
        ok = await push_song(hass, session, cfg, cloud, device_id, speaker, songs[order[0]],
                             announce=True, announcement=say)
    if ok:
        _start_watcher(hass, speaker)
        _start_preload(hass, speaker)
    return ok


def start_resolved_queue(hass, speaker, songs, name=""):
    """Start a queue from already-resolved songs WITHOUT pushing any song.

    Used by the LLM fallback: it pushes the first song itself (with the LLM's
    feedback as the announcement) and then registers the queue so the watcher
    auto-advances and preload works. `songs` must be non-empty.
    """
    if not songs:
        return False
    await_stop = _queues(hass).get(speaker)
    if await_stop and await_stop.get("task") and not await_stop["task"].done():
        await_stop["task"].cancel()
    queue = {
        "songs": list(songs),
        "order": list(range(len(songs))),
        "pos": 0,
        "shuffle": False,
        "repeat": False,
        "mode": "sequential",
        "playlist_id": "",
        "playlist_name": name,
        "paused": False,
        "generation": 1,
        "started_at": time.time(),
        "_last_pos": 0.0,
    }
    _queues(hass)[speaker] = queue
    _start_watcher(hass, speaker)
    _start_preload(hass, speaker)
    _LOGGER.info("xiaomi_voice_bridge ai_music: queue started for %s n=%d", speaker, len(songs))
    return True


def extend_queue(hass, speaker, songs):
    """Append resolved songs to an active queue so playback continues."""
    if not songs:
        return False
    queue = _queues(hass).get(speaker)
    if not queue:
        return False
    start = len(queue["songs"])
    queue["songs"].extend(songs)
    if start == 0:
        queue["order"] = list(range(len(queue["songs"])))
    else:
        queue["order"].extend(range(start, len(queue["songs"])))
    _LOGGER.info("xiaomi_voice_bridge ai_music: queue %s extended +%d -> %d",
                 speaker, len(songs), len(queue["songs"]))
    return True


async def handle_command(hass, command, speaker, device_fallback=True):
    """Route a voice command to playlist control. Return True if handled.

    ``device_fallback``: when a next/previous cannot be served from the bridge
    queue (no queue, or already at the end), ask the speaker itself to skip.
    Callers that already do their own ubus fallback (the `media_control`
    service) pass False so a skip is never issued twice.
    """
    command = (command or "").strip()
    if not command:
        return False
    cfg = _get_config(hass)
    speaker = (speaker or "").strip()
    if not speaker:
        # "谁发起谁播放": never guess a device from the checked-speakers list.
        # The shared xiaomi_voice_command event always carries the originating
        # speaker; if it is missing there is no target to act on.
        _LOGGER.info("xiaomi_voice_bridge command %r has no originating speaker; skip", command)
        return False
    pl = _phrases(cfg, "playlist_keywords", DEF_PLAYLIST_PREFIXES) + ("播放榜单", "榜单")
    fav = _phrases(cfg, "favorite_keywords", DEF_FAVORITE_PHRASES)
    nxt = _phrases(cfg, "next_keywords", DEF_NEXT_PHRASES)
    prv = _phrases(cfg, "prev_keywords", DEF_PREV_PHRASES)
    shf = _phrases(cfg, "shuffle_keywords", DEF_SHUFFLE_PHRASES)
    pau = _phrases(cfg, "pause_keywords", DEF_PAUSE_PHRASES)

    # Favorite: add the currently playing song to love (or named playlist)
    if any(p in command for p in fav):
        queue = _queues(hass).get(speaker)
        song = _current_song(queue) if queue else None
        if not song:
            _LOGGER.info("xiaomi_voice_bridge favorite: no current song for %s", speaker)
            return False
        session = async_get_clientsession(hass)
        target = str(cfg.get("favorite_playlist_id") or "").strip()
        if target:
            ok = await add_to_playlist(session, cfg, target, song["id"])
            _LOGGER.info("xiaomi_voice_bridge favorite song=%s -> playlist %s ok=%s", song["id"], target, ok)
        else:
            ok = await star_song(session, cfg, song["id"])
            _LOGGER.info("xiaomi_voice_bridge favorite song=%s -> 我喜爱(star) ok=%s", song["id"], ok)
        if ok:
            hass.data.setdefault(DOMAIN, {}).pop(PLAYLIST_CACHE_KEY, None)
        return ok

    # Next / previous. A queue hit is the good case; otherwise (no queue at all,
    # e.g. after the single song ended and cleared it, or at the end of a list)
    # let the speaker skip its own track. Doing nothing here was the bug behind
    # "下一首没反应，卡在当前这首".
    if any(p in command for p in nxt):
        status = await _advance(hass, speaker, +1, from_voice=True)
        if status in ("ok", "debounced"):
            return True
        _LOGGER.info(
            "xiaomi_voice_bridge next %r: queue=%s -> device skip", command, status
        )
        if not device_fallback:
            return False
        if status in ("end", "fail"):
            # 队列已交还给音箱自己播，我们的 watcher 必须退场：否则它会把
            # 音箱新放的歌当成「队列里那首放完了」，再触发一次 advance/stop。
            await stop_queue(hass, speaker)
        return await _device_skip(hass, speaker, +1)
    if any(p in command for p in prv):
        status = await _advance(hass, speaker, -1, from_voice=True)
        if status in ("ok", "debounced"):
            return True
        _LOGGER.info(
            "xiaomi_voice_bridge previous %r: queue=%s -> device skip", command, status
        )
        if not device_fallback:
            return False
        if status in ("end", "fail"):
            await stop_queue(hass, speaker)
        return await _device_skip(hass, speaker, -1)

    # Pause: pause ubus, mark queue paused so watcher won't advance
    if any(p in command for p in pau):
        queue = _queues(hass).get(speaker)
        if not queue:
            return False
        cloud, device_id, _diag = await async_miot_credentials(hass, speaker)
        if cloud is None or not device_id:
            return False
        session = async_get_clientsession(hass)
        ok = await _ubus_play_operation(session, cloud, device_id, "pause")
        queue["paused"] = True
        _LOGGER.info("xiaomi_voice_bridge playlist %s paused ok=%s", speaker, ok)
        return ok

    # Shuffle toggle for an active queue
    if any(p in command for p in shf) and not any(p in command for p in pl):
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
    # Try longer prefixes first so "播放我的歌单" wins over "我的歌单"/"播放".
    name = None
    for prefix in sorted(pl, key=len, reverse=True):
        if command.startswith(prefix):
            name = command[len(prefix):].strip(" ，,。的")
            break
    if name is None:
        return False
    if not name:
        _LOGGER.info("xiaomi_voice_bridge: playlist command without name")
        return False
    session = async_get_clientsession(hass)
    found = await find_playlist(hass, session, cfg, name)
    if not found:
        return False
    playlist_id, canonical, _public = found
    songs = await playlist_songs(session, cfg, playlist_id)
    shuffle = any(p in command for p in shf)
    return await start_playlist(hass, cfg, speaker, playlist_id, canonical, songs, shuffle=shuffle)