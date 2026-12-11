"""Xiaomi Voice Bridge: shared voice command event source + config lifecycle.

Polls the Xiaoai conversation API, de-duplicates utterances and publishes each
one as the `xiaomi_voice_command` HA event (consumed by A/C, lights, ...).
Point-song playback / TTS / the LAN stream view live in music_player.py.
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from datetime import datetime

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

# 可选模块：摄像头 / 在场判定。两者都随集成发布，但对手工裁掉或升级不完整的
# 部署保持容错——导入失败时相关服务、端点、轮询自动跳过，其余功能不受影响。
# 在场判定只对接爱快（iKuai），是否启用由「爱快在场」条目决定。
try:  # pragma: no cover - depends on the deployment, not the plugin
    from . import cam_intercom, cam_live
except ImportError:  # noqa: BLE001 - optional local extension
    cam_intercom = cam_live = None
try:  # pragma: no cover - optional module
    from . import presence
except ImportError:  # noqa: BLE001 - optional local extension
    presence = None

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"

# Subsonic salt is client-generated and the server never stores/validates a fixed
# value (it recomputes md5(password + s) from the s sent in each request).
# So generate one per runtime; no need to persist or let the user configure it.
# A stable value within a run keeps stream URLs and token checks consistent.
_RUNTIME_SALT = secrets.token_hex(16)

# 1.6.0 起：家电词 + 小爱原生会答的闲聊词合并成一份「关键词黑名单」内置默认值。
# 表单里预填这份词表；用户保存过就以用户填的为准（含清空）。
# 注意与 ai_music 的分类顺序配合：黑名单判定在点歌之后，避免《闹钟》这类歌名被误吞。
BUILTIN_LLM_BLACKLIST = (
    "空调,制冷,制热,送风,除湿,风速,温度,暖气,冷气,"
    "洗衣,洗衣服,洗衣机,烘干,甩干,窗帘,灯,风扇,电扇,"
    "加湿,净化,插座,门锁,扫地,拖地,热水器,冰箱,电视,机顶盒,开灯,关灯,"
    "提醒,闹钟,叫我起床,叫我,计时,倒计时,定时,"
    "几点,现在时间,今天几号,星期几,日期,天气,气温,"
    "下雨,限号,新闻,笑话,讲个故事,翻译,算一下,计算,"
    "股票,汇率,日程,会议,备忘"
)

DEFAULT_CONFIG = {
    "base_url": "https://music.example.com/rest",
    "user": "your_user",
    "password": "your_password",
    "speaker": "media_player.xiaomi_speaker_play_control",
    "speakers": ["media_player.xiaomi_speaker_play_control"],
    "local_host": "http://192.168.1.2:8123",
    "trigger_keywords": "播放,放,来一首,点歌",
    "exclude_keywords": "暂停,停止,关闭,空调",
    "playlist_keywords": "播放我的歌单,放我的歌单,播放歌单,放歌单,我的歌单,播放列表,播放榜单,榜单",
    "next_keywords": "下一首,下首歌,下一曲,切歌",
    "prev_keywords": "上一首,上首歌,上一曲",
    "shuffle_keywords": "随机播放,随机",
    "favorite_keywords": "收藏,加入我喜爱,我喜欢",
    "pause_keywords": "暂停,先停",
    "stop_keywords": "停止播放,暂停播放,停止音乐,别播了,停一下,停播",
    "announce_mode": "short",
    "play_mode": "sequential",  # sequential | repeat_one | shuffle
    "poll_interval_sec": 1.0,
    "playlist_aliases": "",  # e.g. 走快跑=抖快榜,三十=三石
    "favorite_playlist_id": "",  # empty = star (我喜爱); else Subsonic playlist id
    "tts_char_sec": 0.20,
    "tts_tail_sec": 0.4,
    "stream_bitrate": 128,
    # ---- LLM 配置（同一个条目的 options 段：AI 助手）----
    "llm_enabled": True,            # 总开关：关掉后所有 LLM 路径都不介入
    "llm_mood_enabled": True,       # 情绪兜底："心情低落帮我放歌" -> 生成歌单
    "llm_miss_enabled": True,       # 点歌无匹配 -> LLM 从候选里挑，替代取第一个
    "llm_mode": "ha_oneapi",        # ha_oneapi=复用 HA 的 one-api；custom=自建端点
    "llm_base_url": "",             # custom 模式下手填；ha_oneapi 模式下忽略
    "llm_api_key": "",              # 留空则复用 HA 的 key
    "llm_source": "",               # 跟随哪个 extended_openai_conversation 条目（空 = 自动第一个）
    "llm_model": "",                # 自建模式下手填；留空 = 用端点默认模型
    "llm_persona_name": "",         # 大模型自称（如 小智）；留空 = 家庭音乐助手
    "llm_timeout_sec": 8.0,
    "llm_keyword_blacklist": BUILTIN_LLM_BLACKLIST,  # 命中则桥接闭嘴（家电/闲聊合并），默认内置词表
    "llm_keyword_whitelist": "",    # 命中则强制走大模型
    "llm_keyword_priority": "whitelist",  # whitelist | blacklist：两者同时命中时的裁决优先级
    # ---- 可选项开关（1.5.0 起：都在同一个条目里，不再一个模块一个条目）----
    # 键缺失视为「开」，兼容 1.5.0 之前的多条目配置（迁移时会把值写进来）。
    "camera_enabled": True,         # 摄像头：NVR 对讲 / 实时流 / 抓拍
    "washer_enabled": True,         # 洗衣机：midealocal 程序控制
    "presence_enabled": True,       # 爱快在场：路由器终端上下线判定
}
WWW_DIR = "/config/www/xiaomi"
DEFAULT_AUDIO_ID = "1732418460076477549"
MINA_BASE = "https://api2.mina.mi.com"
USER_AGENT = "MICO/AndroidApp/@SHIP.TO.2A2FE0D7@/2.4.40"
POLL_INTERVAL_SEC = 2
# How many recent conversation records to pull per poll. Must comfortably cover
# everything said between two polls, otherwise commands get skipped entirely.
CONV_LIMIT = 8
PLAY_DEDUP_SEC = 90
# Utterances older than this are treated as backlog (spoken while HA was down or
# restarting) and skipped: replaying them fires a burst of TTS pushes and queue
# resets minutes after the fact.
CONV_MAX_AGE_SEC = 20
# Same utterance arriving twice within this window (poller + xiaomi_miot sensor,
# or a duplicated cloud record) is handled once. Kept short so "下一首" said twice
# on purpose still works; per-queue debounce covers the rapid-fire case.
CMD_DEDUP_SEC = 2.0


STORAGE_KEY = "xiaomi_voice_bridge_state"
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


async def _fetch_latest_conv(session, cloud, hardware, device_id):
    """Fetch the most recent Xiaoai conversation records via xiaomiio creds (fast path).

    Returns a list of {"query", "time", "requestId"} sorted oldest -> newest, so a
    caller can consume every record it has not seen yet instead of only the newest
    one. The API returns records newest first; `timestamp` is an upper bound, so
    passing the current time plus a generous `limit` is the only way to get them.
    """
    now = int(time.time() * 1000)
    url = (
        "https://userprofile.mina.mi.com/device_profile/v2/conversation"
        f"?source=dialogu&hardware={hardware}&timestamp={now}&limit={CONV_LIMIT}"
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
    out = []
    for top in recs:
        rec_time = top.get("time")
        query = (top.get("query") or "").strip()
        if not rec_time or not query:
            continue
        out.append({"query": query, "time": rec_time, "requestId": top.get("requestId")})
    out.sort(key=lambda rec: int(rec["time"]))
    return out


async def _conversation_poller(hass):
    """Poll the Xiaoai conversation API directly (~2s) to avoid xiaomi_miot sensor lag."""
    session = async_get_clientsession(hass)
    store = hass.data.setdefault(DOMAIN, {})
    seen = store.setdefault("_conv_seen", {})  # device_id -> last processed record time (ms)
    while True:
        cfg = _get_config(hass)
        try:
            interval = max(0.5, float(cfg.get("poll_interval_sec", POLL_INTERVAL_SEC)))
        except (TypeError, ValueError):
            interval = POLL_INTERVAL_SEC
        await asyncio.sleep(interval)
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
                    recs = await _fetch_latest_conv(session, cloud, hardware, device_id)
                    if not recs:
                        continue
                    last = seen.get(device_id)
                    if last is None:
                        # Baseline on startup: remember the newest record, never replay history.
                        newest = recs[-1]
                        seen[device_id] = newest["time"]
                        _LOGGER.info(
                            "xiaomi_voice_bridge poll baseline: %s device=%s n=%d t=%s q=%r",
                            speaker, device_id, len(recs), newest["time"], newest["query"])
                        await _save_state(hass)
                        continue
                    m = re.match(r"media_player\.(xiaomi_.+)_play_control$", speaker)
                    trigger = ("sensor." + m.group(1) + "_conversation") if m else ""
                    # Consume oldest -> newest so nothing between two polls is skipped.
                    for rec in recs:
                        t = rec["time"]
                        q = rec["query"]
                        try:
                            if int(t) <= int(last):
                                continue
                        except (ValueError, TypeError):
                            continue
                        # Backlog guard: a record older than CONV_MAX_AGE_SEC was
                        # spoken while HA was down/restarting. Advance the cursor
                        # past it without executing, otherwise a restart replays
                        # every utterance in one burst.
                        try:
                            age_ms = int(time.time() * 1000) - int(t)
                        except (ValueError, TypeError):
                            age_ms = 0
                        if age_ms > CONV_MAX_AGE_SEC * 1000:
                            last = t
                            seen[device_id] = t
                            await _save_state(hass)
                            _LOGGER.info(
                                "xiaomi_voice_bridge poll: skip stale cmd %r (%ds old, HA was not listening)",
                                q, age_ms // 1000,
                            )
                            continue
                        last = t
                        seen[device_id] = t
                        await _save_state(hass)
                        _LOGGER.info("xiaomi_voice_bridge poll: new cmd %r from %s (t=%s req=%s)",
                                     q, speaker, t, rec.get("requestId"))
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


def _keyword_options(stored):
    """Resolve the three LLM keyword options, folding in 1.5.x keys.

    1.6.0 merges 额外家电词 + 闲聊词 into ``llm_keyword_blacklist`` and renames
    ``llm_force_keywords`` to ``llm_keyword_whitelist``. Fold old values in only
    when the new key was never saved; an explicit value (including an empty
    string = 用户清空) always wins. Both `_get_config` (runtime) and the config
    flow (form defaults) call this so the two views can never disagree.
    """
    stored = stored or {}
    out = {
        "llm_keyword_blacklist": str(stored.get("llm_keyword_blacklist", BUILTIN_LLM_BLACKLIST)),
        "llm_keyword_whitelist": str(stored.get("llm_keyword_whitelist", "")),
        "llm_keyword_priority": str(stored.get("llm_keyword_priority", "whitelist")),
    }
    if "llm_keyword_blacklist" not in stored:
        legacy = _as_list(stored.get("llm_appliance_keywords")) + _as_list(stored.get("llm_chat_keywords"))
        if legacy:
            out["llm_keyword_blacklist"] = ",".join(
                dict.fromkeys(_as_list(BUILTIN_LLM_BLACKLIST) + legacy)
            )
    if "llm_keyword_whitelist" not in stored:
        legacy_w = str(stored.get("llm_force_keywords") or "")
        if legacy_w:
            out["llm_keyword_whitelist"] = legacy_w
    return out


def _get_config(hass):
    """Merge the single entry's data+options over the defaults.

    1.5.0 起只有一个条目，LLM 与其它可选项都在同一份配置里；这里仍然按
    DEFAULT_CONFIG 白名单过滤，避免把 `_entry_kind` 之类内部键混进运行时配置。
    """
    cfg = dict(DEFAULT_CONFIG)
    store = hass.data.get(DOMAIN, {})
    entry_cfg = store.get("config")
    if isinstance(entry_cfg, dict):
        cfg.update({k: v for k, v in entry_cfg.items() if k in DEFAULT_CONFIG and v not in (None, "")})
    # 1.5.0 之前 LLM 在独立条目里；迁移没跑完时也别丢掉它。
    llm_cfg = store.get("llm_config")
    if isinstance(llm_cfg, dict):
        cfg.update({k: v for k, v in llm_cfg.items()
                    if k in DEFAULT_CONFIG and k.startswith("llm_") and v not in (None, "")})
    # 1.6.0：从原始存储（含旧键）解析关键词字段，显式空值不被上面的过滤吞掉。
    kw_stored = dict(entry_cfg or {})
    if isinstance(llm_cfg, dict):
        kw_stored.update({k: v for k, v in llm_cfg.items() if k.startswith("llm_")})
    cfg.update(_keyword_options(kw_stored))
    # salt is generated at runtime, never read from stored config (old entries
    # may still hold an obsolete "your_salt" value — deliberately ignored).
    cfg["salt"] = _RUNTIME_SALT
    return cfg


PARSE_TIME_SCHEMA = vol.Schema({
    vol.Required("text"): cv.string,
    vol.Optional("now"): cv.string,
})

# ---- 控制台用的歌单 / 播放控制服务 ------------------------------------------
# 面板（floorplan.html）直接调这三个服务，避免在前端重复实现 Subsonic 与 ubus。
PLAY_PLAYLIST_SCHEMA = vol.Schema({
    vol.Required("speaker"): cv.string,               # media_player.*_play_control
    vol.Optional("playlist_id", default=""): cv.string,
    vol.Optional("name", default=""): cv.string,       # 没给 id 时按名字找
    vol.Optional("shuffle", default=False): cv.boolean,
})

LIST_PLAYLIST_SONGS_SCHEMA = vol.Schema({
    vol.Required("playlist_id"): cv.string,
    vol.Optional("limit", default=200): vol.Coerce(int),
})

MEDIA_CONTROL_SCHEMA = vol.Schema({
    vol.Required("speaker"): cv.string,
    vol.Required("action"): vol.In(
        ["play", "pause", "toggle", "stop", "next", "previous"]
    ),
})

# ---- 摄像头云台（四方向微调） ------------------------------------------------
# 这些小米摄像机不响应局域网 MiIO(54321)，但小米云的 /home/rpc/<did> 能原样
# 下发 miio 指令（set_motor）。借 xiaomi_miot 的云账号签名调用，省去自己维护
# 登录态与签名。一次调用 = 相机内部一个固定步长，没有角度参数。
PTZ_DIRECTIONS = {"left": 1, "right": 2, "up": 3, "down": 4}
CAM_PTZ_SCHEMA = vol.Schema({
    vol.Required("cam"): cv.string,                    # keting / shinei / loudao
    vol.Required("direction"): vol.In(list(PTZ_DIRECTIONS)),
    vol.Optional("steps", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=8)),
})


async def _handle_list_playlists(call: ServiceCall) -> dict:
    hass = call.hass
    """返回 Subsonic 歌单列表（id / 名称 / 曲目数），供面板下拉选择。"""
    from . import playlist_player as pp

    cfg = _get_config(hass)
    base = str(cfg.get("base_url") or "")
    if not base or "example.com" in base:
        return {"playlists": [], "error": "subsonic_not_configured"}
    session = async_get_clientsession(hass)
    plays = await pp._get_playlists_cached(hass, session, cfg)
    out = []
    for p in plays or []:
        try:
            out.append({
                "id": str(p.get("id")),
                "name": str(p.get("name") or "").strip(),
                "songs": int(p.get("songCount") or 0),
                "public": bool(p.get("public")),
            })
        except (TypeError, ValueError):
            continue
    # 自己的歌单放前面，其它（共享/榜单）按名字排
    out.sort(key=lambda x: (not x["public"], x["songs"] == 0, x["name"]))
    return {"playlists": out}


async def _handle_list_playlist_songs(call: ServiceCall) -> dict:
    hass = call.hass
    """返回某个歌单里的曲目清单（标题 / 艺人 / 时长），供面板展开查看。"""
    from . import playlist_player as pp

    cfg = _get_config(hass)
    pid = (call.data.get("playlist_id") or "").strip()
    if not pid:
        return {"songs": [], "total": 0, "error": "playlist_id_required"}
    try:
        limit = int(call.data.get("limit") or 200)
    except (TypeError, ValueError):
        limit = 200
    limit = max(1, min(limit, 500))
    session = async_get_clientsession(hass)
    songs = await pp.playlist_songs(session, cfg, pid)
    total = len(songs or [])
    out = [
        {
            "title": s.get("title") or "",
            "artist": s.get("artist") or "",
            "duration": s.get("duration") or 0,
        }
        for s in (songs or [])[:limit]
    ]
    return {"songs": out, "total": total, "error": ""}


async def _handle_play_playlist(call: ServiceCall) -> dict:
    hass = call.hass
    """在指定音箱上播放某个歌单（等价于语音「播放歌单 XXX」）。"""
    from . import playlist_player as pp

    cfg = _get_config(hass)
    speaker = (call.data.get("speaker") or "").strip()
    pid = (call.data.get("playlist_id") or "").strip()
    name = (call.data.get("name") or "").strip()
    if not speaker:
        return {"ok": False, "error": "speaker_required"}
    session = async_get_clientsession(hass)
    if not pid:
        found = await pp.find_playlist(hass, session, cfg, name) if name else None
        if not found:
            return {"ok": False, "error": "playlist_not_found", "name": name}
        pid, canonical, _public = found
        name = name or canonical
    songs = await pp.playlist_songs(session, cfg, pid)
    if not songs:
        return {"ok": False, "error": "playlist_empty", "name": name}
    ok = await pp.start_playlist(
        hass, cfg, speaker, pid, name, songs,
        shuffle=bool(call.data.get("shuffle")),
        mode=(call.data.get("mode") or None),
    )
    return {"ok": bool(ok), "name": name, "count": len(songs)}


async def _handle_media_control(call: ServiceCall) -> dict:
    hass = call.hass
    """上一首 / 下一首 / 播放暂停 / 停止。

    优先走歌单队列（能换到队列里的下一首）；没有队列时退回设备 ubus 的
    播放操作，这样直接在小爱 App 里放歌也能切歌。
    """
    from . import music_player as mp
    from . import playlist_player as pp

    speaker = (call.data.get("speaker") or "").strip()
    action = call.data.get("action")
    if not speaker:
        return {"ok": False, "error": "speaker_required"}

    if action in ("next", "previous"):
        phrase = "下一首" if action == "next" else "上一首"
        if await pp.handle_command(hass, phrase, speaker):
            return {"ok": True, "via": "queue", "action": action}

    if action == "toggle":
        st = hass.states.get(speaker)
        action = "pause" if st is not None and st.state == "playing" else "play"

    cloud, device_id, diag = mp._miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        return {"ok": False, "error": "no_miot_device", "detail": str(diag)[:120]}
    session = async_get_clientsession(hass)
    # 不同固件接受的 action 名不一样，按可能性依次试，首个成功即可
    tries = {
        "next": ("next", "play_next"),
        "previous": ("previous", "prev", "play_previous"),
    }.get(action, (action,))
    for act in tries:
        try:
            if await mp._ubus_play_operation(session, cloud, device_id, act):
                return {"ok": True, "via": "ubus:" + act, "action": action}
        except Exception as err:  # noqa: BLE001 - 只记录，继续试下一个名字
            _LOGGER.debug("media_control %s %s failed: %s", speaker, act, err)
    return {"ok": False, "error": "device_rejected", "action": action}


async def _handle_parse_time(call: ServiceCall) -> dict:
    """Parse a Chinese time phrase into an absolute local datetime.

    Pure parsing only: this service never touches devices or helpers, so an
    automation can validate the result before writing anything. `now` is for
    tests; production calls leave it out and get HA's local time.
    """
    from .appliance_time import parse

    now = None
    raw_now = call.data.get("now")
    if raw_now:
        try:
            now = datetime.fromisoformat(raw_now.replace(" ", "T"))
        except ValueError:
            now = None
    now = (now or dt_util.now()).replace(tzinfo=None)
    return parse(call.data["text"], now)


def _as_list(value):
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value if x]
    if isinstance(value, str):
        return [x.strip() for x in re.split(r"[,，、;；]", value) if x.strip()]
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
    """Resolve the speaker that ORIGINATED the utterance ("谁发起谁播放").

    The only valid playback target is the play_control entity paired with the
    conversation sensor that fired. The UI "speakers" checkboxes are NOT a
    routing priority — they only decide which entities config_flow offers and
    are consumed by the poller's auto-discovery. Never fall back to the first
    checked speaker: that would play on a different device than the one that
    actually heard the command.
    """
    # sensor.xiaomi_<model>_<did>_conversation -> media_player.xiaomi_<model>_<did>_play_control
    m = re.match(r"sensor\.(xiaomi_.+)_conversation$", trigger_entity or "")
    if m:
        return "media_player." + m.group(1) + "_play_control"
    # No trigger entity => no originating speaker. Returning "" makes the play
    # service skip rather than guessing a device from the checked list.
    return ""


# ---------------------------------------------------------------------------
# 控制台摄像头：事件快照列表 + 按需生成视频切片
# 快照由 HA 自动化写入 /config/www/snaps/<YYYYMMDDHHMMSS>_<micro>.jpg；
# 录像由 mibee-nvr 每小时合并为 h265 mp4，浏览器不能直接播，所以按需截取
# 事件前后若干秒、转码成 h264 落到 /config/www/clips/ 再给前端播放。
# ---------------------------------------------------------------------------
_WWW = "/config/www"
_SNAP_DIR = _WWW + "/snaps"
_CLIP_DIR = _WWW + "/clips"
# NVR 地址/账号与摄像头 ID 由「摄像头」条目（或本机 local_site.py）提供，
# 见 site_config.cam_talk(hass)；未配置时相关服务不注册。


def _snap_stamp(name: str) -> str:
    """从快照文件名取出 14 位时间戳。

    兼容两种命名：
      20261207190449_018135.jpg          （老格式，楼道）
      keting_20261207190449_018135.jpg   （带 cam 前缀，客厅/室内）
    """
    base = str(name).split("/")[-1].split("?")[0]
    m = re.search(r"(\d{14})_\d{6}", base)
    return m.group(1) if m else ""


# 快照文件名：<可选 cam 前缀_>14位时间戳_6位微秒.jpg
# 无前缀的老文件归属楼道（loudao），向下兼容。
_SNAP_RE = re.compile(r"^(?:(loudao|keting|shinei)_)?(\d{14}_\d{6})\.jpg$")


async def _handle_cam_ptz(call: ServiceCall) -> dict:
    """摄像头云台四方向微调（走小米云 RPC，不依赖本地 MiIO）。

    实测：这三台相机在局域网不响应 MiIO 54321（hello 无应答），但小米云的
    ``/home/rpc/<did>`` 能原样下发 ``{"method":"set_motor","params":{"operation":N}}``，
    返回里带 ``angle``/``elevation``（0-100 相对位置）。046c04（C200 云台版SE+）
    对该指令回 "user ack timeout"，配置里标 supported=false，前端不显示方向盘。
    """
    from . import site_config

    cams = site_config.cam_ptz(call.hass)
    cam = str(call.data.get("cam") or "").strip()
    direction = str(call.data.get("direction") or "").strip().lower()
    cfg = cams.get(cam) or {}
    if not cfg:
        return {"ok": False, "error": "not_configured", "cam": cam}
    if not cfg.get("supported"):
        return {"ok": False, "error": "unsupported_model", "cam": cam}
    if not call.hass.services.has_service("xiaomi_miot", "request_xiaomi_api"):
        return {"ok": False, "error": "xiaomi_miot_missing"}
    steps = int(call.data.get("steps", 1) or 1)
    last: dict = {}
    try:
        for _ in range(steps):
            resp = await call.hass.services.async_call(
                "xiaomi_miot",
                "request_xiaomi_api",
                {
                    "entity_id": cfg["entity"],
                    "api": "/home/rpc/" + cfg["did"],
                    "data": {
                        "method": "set_motor",
                        "params": {"operation": PTZ_DIRECTIONS[direction]},
                    },
                },
                blocking=True,
                return_response=True,
            )
            last = resp if isinstance(resp, dict) else {}
            # async_call 直接返回服务处理函数的 response；有些版本/包装层
            # 会再套一层 service_response，两种都认。
            if isinstance(last.get("service_response"), dict):
                last = last["service_response"]
            err = last.get("error")
            if isinstance(err, dict) and err:
                return {
                    "ok": False,
                    "error": "device_error",
                    "detail": str(err.get("message") or err)[:80],
                    "cam": cam,
                }
    except Exception as err:  # noqa: BLE001 - 前端要拿到原因而不是 500
        return {"ok": False, "error": "call_failed", "detail": str(err)[:120]}
    pos = last.get("params") or {}
    return {
        "ok": True,
        "cam": cam,
        "direction": direction,
        "angle": pos.get("angle"),
        "elevation": pos.get("elevation"),
    }


async def _handle_list_camera_snaps(call: ServiceCall) -> dict:
    """列出最近的摄像头事件快照。返回 [{name, stamp, time, cam, url}, ...]。"""
    import os
    limit = min(int(call.data.get("limit", 24)), 60)
    want_cam = (call.data.get("cam") or "").strip()
    try:
        names = await call.hass.async_add_executor_job(os.listdir, _SNAP_DIR)
    except Exception as e:
        return {"ok": False, "error": "listdir_failed", "detail": str(e)[:120], "snaps": []}
    matched = []
    for n in names:
        m = _SNAP_RE.match(n)
        if m:
            cam = m.group(1) or "loudao"  # 无前缀 = 楼道
            if want_cam and cam != want_cam:
                continue
            matched.append((n, cam))
    # 按文件名里的时间戳倒序（新格式前缀会打乱纯字符串序，统一用 stamp 排）
    matched.sort(key=lambda x: _snap_stamp(x[0]), reverse=True)
    out = []
    for n, cam in matched[:limit]:
        stamp = _snap_stamp(n)
        # 文件名即本地时间：20261207190449 -> 2026-12-07 19:04:49
        try:
            t = datetime.strptime(stamp, "%Y%m%d%H%M%S").strftime("%m-%d %H:%M")
        except Exception:
            t = stamp
        out.append({
            "name": n,
            "stamp": stamp,
            "time": t,
            "cam": cam,
            "url": "/local/snaps/" + n,
        })
    return {"ok": True, "snaps": out}


async def _handle_make_camera_clip(call: ServiceCall) -> dict:
    """按快照时间戳截取一段事件视频（h264/mp4），返回可直接 <video> 播放的 URL。

    优先复用已生成的切片；否则在 mibee-nvr 的小时录像里定位该时间点，
    用 ffmpeg -ss 截取前后 6 秒并转成 h264。整个过程在 executor 里跑，
    不阻塞 HA 事件循环。
    """
    import os
    import subprocess

    snap = str(call.data.get("snap") or "")
    stamp = _snap_stamp(snap)
    if not stamp:
        return {"ok": False, "error": "bad_snap"}
    from . import site_config

    site = site_config.cam_talk(call.hass)
    nvr_api = site.get("nvr_api") or ""
    nvr_auth = tuple(site.get("nvr_auth") or ())
    cam_ids = site.get("cam_ids") or {}
    cam = (call.data.get("cam") or site.get("default_cam") or "cam").strip()
    if not (nvr_api and nvr_auth and cam_ids.get(cam)):
        return {"ok": False, "error": "nvr_not_configured"}  # 未配置摄像头条目 / local_site.py
    seconds = max(4, min(int(call.data.get("seconds", 12)), 40))

    os.makedirs(_CLIP_DIR, exist_ok=True)
    out_name = "clip_%s_%s.mp4" % (cam, stamp)
    out_path = os.path.join(_CLIP_DIR, out_name)
    if os.path.exists(out_path) and os.path.getsize(out_path) > 1024:
        return {"ok": True, "url": "/local/clips/" + out_name, "cached": True}

    from datetime import timedelta, timezone
    import urllib.request
    import base64

    def _api(path: str) -> str:
        tok = base64.b64encode(("%s:%s" % nvr_auth).encode()).decode()
        req = urllib.request.Request(nvr_api + path, headers={"Authorization": "Basic " + tok})
        return urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")

    def _find_and_clip():
        """在 mibee-nvr 的小时录像里定位事件时间点，下载该录像并用 ffmpeg 截取转码。"""
        try:
            local = datetime.strptime(stamp, "%Y%m%d%H%M%S")
        except Exception:
            return None, "bad_stamp"
        # 快照时间戳是本地时间（UTC+8），NVR API 用 UTC
        utc = local.replace(tzinfo=timezone(timedelta(hours=8))).astimezone(timezone.utc)
        q = utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        cid = cam_ids.get(cam) or ""
        # 查该时刻所在的录像（API 返回覆盖时间段的小时录像）
        try:
            data = json.loads(_api("/api/recordings?limit=8&camera_id=" + cid +
                                   "&start=" + q + "&end=" + q))
        except Exception as e:
            return None, "api_failed:" + str(e)[:80]
        recs = data.get("recordings", [])
        if not recs:
            # 放宽：查当天，再按时间挑最近的一条
            try:
                day0 = utc.strftime("%Y-%m-%dT00:00:00Z")
                day1 = utc.strftime("%Y-%m-%dT23:59:59Z")
                data = json.loads(_api("/api/recordings?limit=60&camera_id=" + cid +
                                       "&start=" + day0 + "&end=" + day1))
                recs = data.get("recordings", [])
            except Exception:
                recs = []
        if not recs:
            return None, "no_recording"

        def _parse(ts):
            try:
                return datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except Exception:
                return None

        # 选覆盖该时刻的录像；否则取开始时间最接近的
        def _score(r):
            s = _parse(r.get("started_at") or "")
            e = _parse(r.get("ended_at") or "")
            if s and e and s <= utc <= e:
                return 0
            return abs((s - utc).total_seconds()) if s else 1e12

        rec = min(recs, key=_score)
        start = _parse(rec.get("started_at") or "")
        if not start:
            return None, "bad_recording_time"
        offset = max(0, int((utc - start).total_seconds()) - seconds // 2)
        rid = rec["id"]

        # 下载录像到临时文件（HA 容器与 NVR 同网段，127.0.0.1:9090 可达）
        tmp = out_path + ".src.mp4"
        tok = base64.b64encode(("%s:%s" % nvr_auth).encode()).decode()
        req = urllib.request.Request(nvr_api + "/api/recordings/" + str(rid) + "/download",
                                     headers={"Authorization": "Basic " + tok})
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as f:
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                f.write(chunk)

        # 截取并转码为 h264（NVR 录像是 h265，浏览器不能直接播）
        cmd = [
            "/usr/bin/ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", str(offset), "-i", tmp, "-t", str(seconds),
            "-vf", "scale='min(640,iw)':-2",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
            "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart", out_path,
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=120)
            err = r.stderr.decode("utf-8", "replace")[-200:] if r.returncode != 0 else None
        except Exception as e:
            err = str(e)[:200]
        try:
            os.remove(tmp)
        except Exception:
            pass
        return (None if not err else None), err or "done"

    result, info = await call.hass.async_add_executor_job(_find_and_clip)
    if result is None and info != "done":
        return {"ok": False, "error": info, "stamp": stamp, "cam": cam}
    if not os.path.exists(out_path) or os.path.getsize(out_path) < 1024:
        return {"ok": False, "error": "clip_empty", "detail": str(info)[:120]}
    return {"ok": True, "url": "/local/clips/" + out_name, "cached": False, "stamp": stamp}


def _camera_ready(hass) -> bool:
    """摄像头是否启用：开关打开 + NVR 地址 + 账号 + 至少一路摄像头。"""
    from . import site_config

    return bool(site_config.camera_enabled(hass))


async def _setup_camera_services(hass) -> None:
    """注册摄像头快照 / 切片服务（有配置才注册，幂等）。"""
    if not _camera_ready(hass):
        return
    if not hass.services.has_service(DOMAIN, "list_camera_snaps"):
        hass.services.async_register(
            DOMAIN, "list_camera_snaps", _handle_list_camera_snaps,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "make_camera_clip"):
        hass.services.async_register(
            DOMAIN, "make_camera_clip", _handle_make_camera_clip,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "cam_ptz"):
        hass.services.async_register(
            DOMAIN, "cam_ptz", _handle_cam_ptz,
            schema=CAM_PTZ_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )


async def _setup_camera_endpoints(hass) -> None:
    """挂对讲 WS 代理与实时流端点（模块内部再按配置自检）。"""
    for mod, label in ((cam_intercom, "cam intercom proxy"), (cam_live, "cam live endpoint")):
        if mod is None:
            continue
        try:
            await mod.register(hass)
        except Exception as e:  # noqa: BLE001 - one endpoint failing must not break setup
            _LOGGER.warning("%s register failed: %s", label, e)


async def _setup_washer_services(hass) -> None:
    """注册洗衣机程序控制服务（有配置才注册）。"""
    from . import site_config

    if not site_config.washer(hass):
        return
    from . import washer

    await washer.async_setup(hass)


# ---- 爱快（iKuai）在场判定 -------------------------------------------------
# 只对接爱快路由器的终端上下线接口，没有替代数据源；因此和摄像头/洗衣机一样
# 由条目决定是否启用：没条目（也没 local_site.PRESENCE）就什么都不注册。


def _presence_ready(hass) -> bool:
    """在场判定是否已配置（有成员才算）。"""
    if presence is None:
        return False
    try:
        from . import site_config

        return site_config.presence_enabled(hass)
    except Exception:  # noqa: BLE001
        return False


async def _setup_presence(hass) -> None:
    """按当前配置注册在场服务、挂端点、起轮询（幂等）。"""
    if not _presence_ready(hass):
        return
    await presence.async_setup_services(hass)
    manager = presence.get_manager(hass)
    manager.reload_config()
    if hass.is_running:
        try:
            await presence.register(hass)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("presence endpoint register failed: %s", e)
    if not hass.data[DOMAIN].get("_presence_task"):
        hass.data[DOMAIN]["_presence_task"] = hass.async_create_background_task(
            presence.async_presence_poller(hass), "xiaomi_voice_bridge_presence_poller"
        )


async def _unload_presence(hass) -> None:
    """条目删除 / 配置清空：停轮询、撤服务。"""
    task = hass.data.get(DOMAIN, {}).pop("_presence_task", None)
    if task is not None:
        try:
            task.cancel()
        except Exception:  # noqa: BLE001
            pass
    if presence is not None:
        await presence.async_unsetup(hass)


async def _forward_presence_trackers(hass) -> None:
    """把 device_tracker 平台挂到主条目上（只在已配置且未挂过时）。"""
    if not (_presence_ready(hass) and _has_local_platform("device_tracker")):
        return
    if hass.data[DOMAIN].get("_trackers_entry"):
        return
    entries = hass.config_entries.async_entries(DOMAIN)
    entry = entries[0] if entries else None
    if entry is None:
        return
    await hass.config_entries.async_forward_entry_setups(entry, ["device_tracker"])
    hass.data[DOMAIN]["_trackers_entry"] = entry.entry_id


async def _reload_presence_trackers(hass) -> None:
    """成员变了以后重建追踪器实体（否则要等 HA 重启才生效）。"""
    entry_id = hass.data.get(DOMAIN, {}).pop("_trackers_entry", None)
    entry = hass.config_entries.async_get_entry(entry_id) if entry_id else None
    if entry is not None:
        try:
            await hass.config_entries.async_forward_entry_unload(entry, "device_tracker")
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("presence: 卸载 device_tracker 平台失败: %s", e)
    await _forward_presence_trackers(hass)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})
    # Services first, before any I/O: automations/scripts are validated against the
    # service registry during the same startup. If we await the state store (or any
    # network work) before registering, a restart can raise "unknown action
    # xiaomi_voice_bridge.washer_start" repair issues for otherwise valid automations.
    #
    # Music playback (service + LAN stream view) lives in a separate module.
    # Import lazily: by now this module is fully initialized, so music_player's
    # `from . import ...` cannot create a circular import.
    from . import music_player
    await music_player.async_setup(hass)
    # Appliance scheduling helper: Chinese time phrase -> absolute datetime.
    if not hass.services.has_service(DOMAIN, "parse_time"):
        hass.services.async_register(
            DOMAIN, "parse_time", _handle_parse_time,
            schema=PARSE_TIME_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    # 控制台（floorplan.html）直接调用的歌单/播放控制服务
    if not hass.services.has_service(DOMAIN, "list_playlists"):
        hass.services.async_register(
            DOMAIN, "list_playlists", _handle_list_playlists,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "list_playlist_songs"):
        hass.services.async_register(
            DOMAIN, "list_playlist_songs", _handle_list_playlist_songs,
            schema=LIST_PLAYLIST_SONGS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "play_playlist"):
        hass.services.async_register(
            DOMAIN, "play_playlist", _handle_play_playlist,
            schema=PLAY_PLAYLIST_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, "media_control"):
        hass.services.async_register(
            DOMAIN, "media_control", _handle_media_control,
            schema=MEDIA_CONTROL_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    # 摄像头事件快照 / 视频切片、洗衣机程序控制、爱快在场判定：都由「摄像头」
    # 「洗衣机」「爱快在场」条目（或本机 local_site.py）决定是否注册，
    # 见 async_setup_entry。
    # 爱快在场：配置好了就注册服务；端点等 HA HTTP 起来后再挂（下面是 STARTED 钩子）
    await _setup_presence(hass)
    # 摄像头对讲 WS 代理 / 实时流 HTTP 端点：等 HA HTTP 起来后再挂路由
    # （同源自 /api/*，HTTPS 复用反代）
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    if not hass.data[DOMAIN].get("_cam_talk_hook"):
        hass.data[DOMAIN]["_cam_talk_hook"] = True

        async def _register_cam_talk(_event):
            await _setup_camera_endpoints(hass)
            # 在场端点同样等 HTTP 就绪；配置没启用的不挂（handler 里也会再判一次）
            await _setup_presence(hass)

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _register_cam_talk)
    # Only now touch the persistent store (file I/O) — services are already visible.
    await _load_state(hass)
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


def _entry_kind(entry):
    """Which logical config does this UI entry carry? Defaults to the main one."""
    return (entry.data or {}).get("_entry_kind", "main")


def _has_local_platform(name):
    """该平台模块是否存在（device_tracker 随集成发布，缺失时跳过 forward）。"""
    base = os.path.dirname(__file__)
    return os.path.isfile(os.path.join(base, name + ".py")) or os.path.isfile(
        os.path.join(base, name, "__init__.py")
    )


async def _async_migrate_legacy_entries(hass, entry) -> None:
    """把 1.5.0 之前的多个条目并入唯一条目，然后删掉旧条目。

    旧版每个可选项各自一个 entry（data 里带 `_entry_kind`）。这里把它们的
    data/options 合并进保留条目的 options，并给没设过的开关补上 True——
    否则「原本有摄像头条目」迁移完会变成关闭状态，等于悄悄停掉一个功能。
    """
    legacy = [
        other for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    if not legacy:
        return
    merged = {**entry.data, **entry.options}
    for other in legacy:
        kind = _entry_kind(other)
        data = {k: v for k, v in {**other.data, **other.options}.items() if k != "_entry_kind"}
        merged.update(data)
        if kind != "main":
            merged.setdefault(kind + "_enabled", True)
        _LOGGER.info("xiaomi_voice_bridge: 合并旧条目「%s」(%s)", other.title, kind)
    hass.config_entries.async_update_entry(entry, options=merged)
    hass.data.setdefault(DOMAIN, {})["config"] = {**entry.data, **merged}
    for other in legacy:
        hass.async_create_task(hass.config_entries.async_remove(other.entry_id))


async def async_setup_entry(hass: HomeAssistant, entry) -> bool:
    """Set up the single config entry.

    一个条目装下全部配置：点歌本体（必需）+ AI 助手、摄像头、洗衣机、
    爱快在场（可选，各有 `*_enabled` 开关）。关掉开关等于没配过：对应的服务
    与 HTTP 端点都不注册（摄像头/洗衣机还接受本机 local_site.py 作为等价来源；
    爱快在场只认开关）。device_tracker 平台只在在场判定启用后 forward 一次。
    """
    hass.data.setdefault(DOMAIN, {})
    if _entry_kind(entry) == "main":
        await _async_migrate_legacy_entries(hass, entry)
    hass.data[DOMAIN]["config"] = {**entry.data, **entry.options}
    hass.data[DOMAIN]["_config_entry_id"] = entry.entry_id
    if not hass.services.has_service(DOMAIN, "play"):
        await async_setup(hass, {})
    await _apply_modules(hass, initial=True)
    entry.async_on_unload(entry.add_update_listener(async_update_listener))
    return True


def _washer_ready(hass) -> bool:
    """洗衣机是否启用：开关打开 + 填了 midealocal device_id。"""
    from . import site_config

    return bool(site_config.washer_enabled(hass))


async def _apply_modules(hass, initial: bool = False) -> None:
    """按当前配置补齐或撤回各可选项（幂等）。"""
    # 摄像头：服务 + 对讲/实时流端点（端点自带配置自检，关掉后返回 404）
    if _camera_ready(hass):
        await _setup_camera_services(hass)
        if initial and hass.is_running:
            # 运行中改配置：HTTP 已就绪，立刻挂端点（启动路径走 STARTED 钩子）
            await _setup_camera_endpoints(hass)
    else:
        _teardown_camera_services(hass)
    # 洗衣机
    if _washer_ready(hass):
        await _setup_washer_services(hass)
    else:
        _teardown_washer_service(hass)
    # 爱快在场：开关既是能力开关，也是「我有这台路由器」的声明
    if _presence_ready(hass):
        await _setup_presence(hass)
        await _forward_presence_trackers(hass)
    else:
        await _unload_presence(hass)
        await _reload_presence_trackers(hass)


def _teardown_camera_services(hass) -> None:
    for service in ("list_camera_snaps", "make_camera_clip", "cam_ptz"):
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)


def _teardown_washer_service(hass) -> None:
    from .washer import SERVICE_WASHER_START

    if hass.services.has_service(DOMAIN, SERVICE_WASHER_START):
        hass.services.async_remove(DOMAIN, SERVICE_WASHER_START)


async def async_unload_entry(hass: HomeAssistant, entry) -> bool:
    if hass.data.get(DOMAIN, {}).get("_config_entry_id") != entry.entry_id:
        # 旧的多条目之一：配置已并入主条目，卸载它不该撤掉主条目注册的服务。
        return True
    hass.data.get(DOMAIN, {}).pop("config", None)
    _teardown_camera_services(hass)
    _teardown_washer_service(hass)
    await _unload_presence(hass)
    entry_id = hass.data.get(DOMAIN, {}).pop("_trackers_entry", None)
    if entry_id:
        try:
            await hass.config_entries.async_forward_entry_unload(entry, "device_tracker")
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("presence: 卸载 device_tracker 平台失败: %s", e)
    return True


async def async_update_listener(hass: HomeAssistant, entry) -> None:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["config"] = {**entry.data, **entry.options}
    if _camera_ready(hass) and hass.is_running:
        await _setup_camera_endpoints(hass)
    await _apply_modules(hass)
