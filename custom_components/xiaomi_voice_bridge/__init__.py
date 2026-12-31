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

from .quiet import keyword_options as _keyword_options

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"

# Subsonic salt is client-generated and the server never stores/validates a fixed
# value (it recomputes md5(password + s) from the s sent in each request).
# So generate one per runtime; no need to persist or let the user configure it.
# A stable value within a run keeps stream URLs and token checks consistent.
_RUNTIME_SALT = secrets.token_hex(16)

# 内置「闭嘴词表」在 quiet.py：它只由代码提供，用户不能逐词编辑，只能整体开关
# （`builtin_quiet_enabled`）。放独立模块是为了让 ai_music / config_flow / 单测
# 共用同一份表与解析逻辑，不在三个地方各存一份词表然后逐渐走样。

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
    "stream_bitrate": 320,
    # ---- LLM 配置（同一个条目的 options 段：AI 助手）----
    "llm_enabled": True,            # 总开关：关掉后所有 LLM 路径都不介入
    "llm_mood_enabled": True,       # 情绪兜底："心情低落帮我放歌" -> 生成歌单
    "llm_miss_enabled": True,       # 点歌无匹配 -> LLM 从候选里挑，替代取第一个
    # 1.16.0：直连 OpenAI 兼容端点；旧版 ha_oneapi / llm_source 已由
    # _migrate_llm_endpoint 一次性迁入下面三个字段，不再软引用其他 LLM 集成。
    "llm_base_url": "",             # OpenAI 兼容地址（如 https://.../v1）
    "llm_api_key": "",              # 该端点的 API Key
    "llm_model": "",                # 留空 = 用端点默认模型
    "llm_persona_name": "",         # 大模型自称（如 小智）；留空 = 家庭音乐助手
    "llm_timeout_sec": 8.0,
    # 1.11.0：非点歌请求优先走 HA 官方对话代理（LiteLLM → one-api + AI tools）
    "llm_assist_enabled": True,
    "llm_assist_agent": "",
    "llm_assist_timeout_sec": 15.0,
    "llm_reply_max_chars": 120,
    # 1.8.3：内置闭嘴词表整体开关。开=代码里的 BUILTIN_QUIET_MARKERS 生效；
    # 关=整表失效（某台设备不认其中某个词时，用户可以整体绕开）。
    "builtin_quiet_enabled": True,
    # 只存用户**自己**加的闭嘴词；内置词不在这里（见上）。
    "llm_keyword_blacklist": "",
    "llm_keyword_whitelist": "",    # 命中则强制走大模型
    "llm_keyword_priority": "whitelist",  # whitelist | blacklist：两者同时命中时的裁决优先级
    # ---- 可选项开关（1.5.0 起：都在同一个条目里，不再一个模块一个条目）----
    # 键缺失视为「开」，兼容 1.5.0 之前的多条目配置（迁移时会把值写进来）。
    "washer_enabled": True,         # 洗衣机：midealocal 程序控制（旧版保留）
    # ---- 家电控制（1.8.0）：默认关闭，勾选实体 + 放行/接管 ----
    "appliance_enabled": False,     # 总开关：不勾选就完全不碰家电
    "appliance_mode": "passthrough",  # passthrough=放行闭嘴 | takeover=音桥接管
    "appliance_entities": [],       # 允许控制的 HA 实体 id 列表
    "appliance_index": "",          # 每实体别名/类型/程序的 JSON（config_flow 生成）
    # ---- 电视语音投屏（1.10.0）：调用 NAS 播放器后端的 /api/voice/cast、/api/dlna/control ----
    # tv_cast_base 留空：内网地址不入库，部署侧在 xiaomi_voice_bridge_site.json
    # 写一行 {"tv_cast_base": "http://<nas>:18098"} 即可启用；未配置时投屏分支不生效。
    "tv_cast_enabled": True,        # 电视投屏语音分支总开关（还需配了 tv_cast_base 才生效）
    "tv_cast_base": "",             # 播放器后端地址，如 http://<nas>:18098（可被站点私有配置覆盖）
    "tv_device": "",                # 指定投屏设备名子串；空 = 自动挑电视类设备
    "tv_cast_keywords": "电视,投屏,大屏",       # 触发大屏意图的设备词
    "tv_cast_timeout_sec": 45.0,    # 搜索 + SSDP + SOAP 总超时
    "tv_cast_announce": True,       # 投屏成功后语音确认（「好的，正在电视上播放…」）
    # ---- 接管加固（借鉴 TrackFerry，1.9.3）----
    # 与静音无关（音桥刻意不碰音量，见 quiet.py）；只做二次停止与归属校验。
    "double_stop_on_takeover": "on",  # on | off — 推流前 stop→间隔→stop，防小爱原生歌单续播
    "ownership_guard": "on",          # on | off — 检测到被抢占（外源播放）时重停重推
    "stop_settle_sec": 0.6,           # 两次 stop 之间的间隔秒数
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
# After a failed micoapi token exchange, wait this long before retrying for the
# same account — avoids hammering account.xiaomi.com every 2s poll tick.
MICO_FAIL_BACKOFF_SEC = 30

# 接管加固常量（TrackFerry: Settle 600ms, Guard 8s）。
STOP_SETTLE_SEC = 0.6
GUARD_SEC = 8.0
FOREIGN_THRESHOLD = 2       # 连续多少次「外源播放」才判定被抢占
FOREIGN_REPUSH_MAX = 2      # 守护窗口内最多重推次数
# 旧机型（如小爱音箱 HD / M01）不暴露 conversation API，需走 mibrain/nlp_result_get。
MINA_CONVERSATION_MODELS = frozenset({"M01"})


class _ConversationFetchError(Exception):
    """读取小爱对话失败（鉴权 / 网络 / 协议），与「无新口令」严格区分。"""


def _cfg_on(cfg, key, default=True):
    """读取 on/off 配置项；缺省视为默认。"""
    val = (cfg or {}).get(key)
    if val is None or val == "":
        return default
    return str(val).lower() not in ("off", "false", "0", "no")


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


def _speaker_entity(hass, speaker):
    """Return the xiaomi_miot entity object for a speaker entity_id, or None."""
    ents = hass.data.get("xiaomi_miot", {}).get("entities", {})
    ent = ents.get(speaker)
    if ent is None:
        ent = next((v for v in ents.values() if getattr(v, "entity_id", None) == speaker), None)
    return ent


def _miot_credentials(hass, speaker):
    """Resolve micoapi creds (entity only) + speaker device id.

    NOTE: never falls back to a xiaomi_miot config entry's service_token —
    that one is for sid=xiaomiio while mina/userprofile APIs require a micoapi
    token, so sending it yields HTTP 401. Account-safe fallbacks live in
    async_miot_credentials().
    Sources:
      - xiaomi_miot entity object (xiaoai_cloud / xiaoai_device)
      - speaker state attribute xiaoai_id (device id fallback)
    Returns (creds, device_id, diag); creds may be None.
    """
    diag = {}
    ent = _speaker_entity(hass, speaker)
    diag["entity"] = bool(ent)

    creds = None
    cloud = getattr(ent, "xiaoai_cloud", None) if ent else None
    if cloud is not None and getattr(cloud, "user_id", None) and getattr(cloud, "service_token", None):
        creds = _CloudCreds(cloud.user_id, cloud.service_token)
        diag["creds_from"] = "entity"
    else:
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


def _hentry_config_entry(hentry):
    """ConfigEntry behind a xiaomi_miot HassEntry (tolerates both objects)."""
    return getattr(hentry, "entry", None) or hentry


async def async_miot_credentials(hass, speaker, session=None):
    """Resolve micoapi creds for a speaker, preferring per-account sources.

    Order:
      1. entity.xiaoai_cloud (set by xiaomi_miot from the speaker's own account)
      2. the xiaomi_miot entry that owns the speaker entity:
         async_get_cloud('micoapi') — the same exchange + auth check xiaomi_miot
         itself performs (per account, triggers reauth on failure)
      3. exchange a micoapi token for that entry (startup window, before the
         entity object exists). With several xiaomi_miot entries and no entity
         we refuse instead of guessing an account.
    Always returns a micoapi service_token (never a raw xiaomiio one).
    """
    creds, device_id, diag = _miot_credentials(hass, speaker)
    if creds is not None:
        return creds, device_id, diag

    ent = _speaker_entity(hass, speaker)
    hentry = getattr(getattr(ent, "device", None), "entry", None) if ent else None
    if hentry is not None and hasattr(hentry, "async_get_cloud"):
        try:
            c = await hentry.async_get_cloud("micoapi")
        except Exception as err:  # noqa: BLE001 - fall through to token exchange
            c = None
            diag["entry_cloud_error"] = str(err)[:100]
        if c is not None and getattr(c, "service_token", None) and getattr(c, "user_id", None):
            diag["creds_from"] = "entry_micoapi"
            return _CloudCreds(c.user_id, c.service_token), device_id, diag

    if session is None:
        session = async_get_clientsession(hass)
    entry_ce = None
    if hentry is not None:
        entry_ce = _hentry_config_entry(hentry)
        if not getattr(entry_ce, "data", None):
            entry_ce = None
    else:
        ces = hass.config_entries.async_entries("xiaomi_miot") if hasattr(hass, "config_entries") else []
        if len(ces) == 1:
            entry_ce = ces[0]
        elif len(ces) > 1:
            diag["creds_error"] = "ambiguous_account (no entity, multiple xiaomi_miot entries)"
    if entry_ce is not None:
        try:
            tok = await _get_mico_token(session, hass, entry=entry_ce)
        except Exception as err:  # noqa: BLE001 - never break the poller
            tok = None
            diag["mico_exchange_error"] = str(err)[:100]
        if tok:
            d = getattr(entry_ce, "data", None) or {}
            diag["creds_from"] = "mico_exchange"
            return _CloudCreds(d.get("user_id"), tok), device_id, diag
    diag["creds_from"] = None
    return None, device_id, diag


async def _cookies(cloud):
    return (
        f"userId={cloud.user_id}; serviceToken={cloud.service_token}; "
        "channel=MI_APP_STORE"
    )


def _entry_user_id(config_entry):
    d = getattr(config_entry, "data", None) or {}
    return str(d.get("user_id") or "")


async def _exchange_mico_token(session, config_entry):
    """Exchange one xiaomi_miot entry's xiaomiio creds for a micoapi serviceToken.

    Flow: serviceLogin?sid=micoapi (passToken=xiaomiio service_token) -> location+nonce
          -> clientSign=base64(sha1('nonce=<nonce>&<ssecurity>')) -> GET location -> Set-Cookie serviceToken
    Returns the token string, or None.
    """
    d = getattr(config_entry, "data", None) or {}
    user_id, svc, ssec = d.get("user_id"), d.get("service_token"), d.get("ssecurity")
    if not (user_id and svc and ssec):
        return None
    url = "https://account.xiaomi.com/pass/serviceLogin?sid=micoapi&_json=true"
    cookie = f"passToken={svc}; userId={user_id}; deviceId=android_1; sdkVersion=3.8.6"
    try:
        async with session.get(url, headers={"User-Agent": USER_AGENT, "Cookie": cookie}, timeout=15) as r:
            raw = await r.text()
    except Exception as err:
        _LOGGER.error("xiaomi_voice_bridge mico login step1 failed: %s", err)
        return None
    body = raw[len("&&&START&&&"):] if raw.startswith("&&&START&&&") else raw
    try:
        rdt = json.loads(body)
    except Exception:
        _LOGGER.error("xiaomi_voice_bridge mico login step1 bad json")
        return None
    location = rdt.get("location")
    if not location:
        _LOGGER.error("xiaomi_voice_bridge mico login no location (code=%s)", rdt.get("code"))
        return None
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
        return None
    token = ""
    for c in sc:
        mm = re.search(r"(?:^|;\s*)serviceToken=([^;]+)", c)
        if mm:
            token = mm.group(1)
            break
    if token:
        _LOGGER.info("xiaomi_voice_bridge: micoapi token acquired (uid=%s len=%d)", user_id, len(token))
        return token
    _LOGGER.error("xiaomi_voice_bridge mico login: no serviceToken in Set-Cookie")
    return None


async def _get_mico_token(session, hass, force=False, entry=None):
    """micoapi serviceToken for a xiaomi_miot entry (11h cache, keyed by account).

    Pass `entry` (ConfigEntry or xiaomi_miot HassEntry) to target one account;
    omit it only for legacy single-account callers.
    """
    cache = hass.data.setdefault(DOMAIN, {})
    buckets = cache.setdefault("_mico_tokens", {})
    fails = cache.setdefault("_mico_fail", {})  # uid -> retry-after epoch (negative cache)
    if entry is not None:
        ce = getattr(entry, "entry", None) or entry  # accept HassEntry or ConfigEntry
        uid = _entry_user_id(ce)
        if not uid:
            return None
        cached = buckets.get(uid)
        if cached and not force and time.time() < cached[1]:
            return cached[0]
        if not force and time.time() < fails.get(uid, 0):
            return None
        tok = await _exchange_mico_token(session, ce)
        if tok:
            buckets[uid] = (tok, time.time() + 11 * 3600)
            fails.pop(uid, None)
        else:
            fails[uid] = time.time() + MICO_FAIL_BACKOFF_SEC
        return tok
    for ce in hass.config_entries.async_entries("xiaomi_miot"):
        uid = _entry_user_id(ce)
        if not uid:
            continue
        cached = buckets.get(uid)
        if cached and not force and time.time() < cached[1]:
            return cached[0]
        if not force and time.time() < fails.get(uid, 0):
            continue
        tok = await _exchange_mico_token(session, ce)
        if tok:
            buckets[uid] = (tok, time.time() + 11 * 3600)
            fails.pop(uid, None)
            return tok
        fails[uid] = time.time() + MICO_FAIL_BACKOFF_SEC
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

    Raises _ConversationFetchError on HTTP / auth / protocol failure so the poller
    never mistakes a broken token for "no new commands" (TrackFerry distinction).
    """
    now = int(time.time() * 1000)
    url = (
        "https://userprofile.mina.mi.com/device_profile/v2/conversation"
        f"?source=dialogu&hardware={hardware}&timestamp={now}&limit={CONV_LIMIT}"
    )
    try:
        async with session.get(url, headers={
            "User-Agent": USER_AGENT,
            "Cookie": await _cookies(cloud) + f"; deviceId={device_id}",
        }, timeout=15) as r:
            txt = await r.text()
            status = r.status
    except Exception as err:
        raise _ConversationFetchError(f"conversation HTTP error: {err}") from err
    if status in (401, 403):
        raise _ConversationFetchError(f"conversation auth failed (HTTP {status})")
    if status >= 400:
        raise _ConversationFetchError(f"conversation HTTP {status}")
    try:
        rdt = json.loads(txt)
        if isinstance(rdt, str):
            rdt = json.loads(rdt)
        if not isinstance(rdt, dict):
            raise ValueError("conversation root not an object")
        code = rdt.get("code")
        if code not in (None, 0, "0"):
            raise _ConversationFetchError(f"conversation API code={code} msg={rdt.get('message')}")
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
    except _ConversationFetchError:
        raise
    except Exception as err:
        raise _ConversationFetchError(f"conversation parse failed: {err}") from err


async def _fetch_conversations_mina(session, cloud, device_id):
    """读取旧机型（M01）最近口令：mibrain/nlp_result_get ubus。

    与 TrackFerry conversations_mina.go / songloft getLatestAskByUbus 一致。
    返回 {"query", "time", "requestId"}（旧→新）；失败抛 _ConversationFetchError，
    绝不伪装成空列表。
    """
    from .music_player import _post_mina, _rid
    body = urllib.parse.urlencode({
        "deviceId": device_id,
        "method": "nlp_result_get",
        "path": "mibrain",
        "message": "{}",
        "requestId": _rid(),
    })
    try:
        rdt = json.loads(await _post_mina(session, "/remote/ubus", body, cloud))
    except Exception as err:
        raise _ConversationFetchError(f"nlp_result_get failed: {err}") from err
    data = rdt.get("data") or {}
    if rdt.get("code") != 0 or data.get("code") not in (None, 0, "0"):
        raise _ConversationFetchError(
            f"nlp_result_get code={rdt.get('code')} data.code={data.get('code')}")
    info = data.get("info")
    if isinstance(info, str):
        try:
            info = json.loads(info) if info.strip() else {}
        except Exception as err:
            raise _ConversationFetchError(f"nlp_result_get bad info: {err}") from err
    if not isinstance(info, dict):
        return []
    out = []
    for item in info.get("result") or []:
        raw = item.get("nlp") if isinstance(item, dict) else None
        if isinstance(raw, str):
            raw = raw.strip()
            if raw and raw != "null":
                try:
                    nlp = json.loads(raw)
                except Exception:
                    continue  # 跳过单条脏数据，不拖垮整批
            else:
                continue
        elif isinstance(raw, dict):
            nlp = raw
        else:
            continue
        if not isinstance(nlp, dict):
            continue
        meta = nlp.get("meta") or {}
        try:
            ts = int(meta.get("timestamp"))
        except (TypeError, ValueError):
            continue
        query = ""
        for a in ((nlp.get("response") or {}).get("answer") or []):
            if not isinstance(a, dict):
                continue
            query = (a.get("question") or (a.get("intention") or {}).get("query") or "").strip()
            if query:
                break
        if ts > 0 and query:
            out.append({"query": query, "time": ts, "requestId": meta.get("request_id")})
    out.sort(key=lambda rec: rec["time"])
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
                    cloud, device_id, _diag = await async_miot_credentials(hass, speaker, session)
                    if cloud is None or not device_id:
                        # Throttled: a speaker without creds must be visible in logs,
                        # but 2s polling would otherwise flood the file.
                        tw = store.setdefault("_cred_warn", {})
                        now_m = time.time()
                        if now_m - tw.get(speaker, 0) > 60:
                            tw[speaker] = now_m
                            _LOGGER.warning(
                                "xiaomi_voice_bridge poll %s: no micoapi creds (diag=%s)",
                                speaker, _diag)
                        continue
                    ent = ents.get(speaker)
                    dev = getattr(ent, "xiaoai_device", None) or {}
                    hardware = dev.get("hardware", "") if isinstance(dev, dict) else ""
                    try:
                        if str(hardware).strip().upper() in MINA_CONVERSATION_MODELS:
                            recs = await _fetch_conversations_mina(session, cloud, device_id)
                        else:
                            recs = await _fetch_latest_conv(session, cloud, hardware, device_id)
                    except _ConversationFetchError as err:
                        # 鉴权/网络/协议失败绝不当成「无新口令」静默吞掉，
                        # 用 warning 暴露 token 过期，且保持水位不动。
                        _LOGGER.warning("xiaomi_voice_bridge poll %s conversation error: %s", speaker, err)
                        continue
                    if not recs:
                        continue
                    last = seen.get(device_id)
                    if last is None:
                        # Baseline on startup: remember the newest record, never replay history.
                        newest = recs[-1]
                        seen[device_id] = newest["time"]
                        _LOGGER.info(
                            "xiaomi_voice_bridge poll baseline: %s device=%s n=%d t=%s q=%r creds_from=%s",
                            speaker, device_id, len(recs), newest["time"], newest["query"],
                            _diag.get("creds_from"))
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
                        # 新口令意味着用户打断了上一段播报：让还在分段播报的
                        # TTS 循环立刻停掉，避免旧回复的下一段插进新对话里。
                        try:
                            from . import ai_music
                            ai_music.bump_speech_token(hass, speaker)
                        except Exception:  # noqa: BLE001 - never break the poller
                            pass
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

# 文字助手面板的 AI 意图理解：只做分类与槽位抽取，不执行任何设备操作
UNDERSTAND_INTENT_SCHEMA = vol.Schema({
    vol.Required("text"): cv.string,
    vol.Optional("history", default=[]): vol.Any(cv.string, list),
    vol.Optional("rooms", default=[]): vol.Any(cv.string, list),
    vol.Optional("speakers", default=[]): vol.Any(cv.string, list),
})

# ---- 控制台用的歌单 / 播放控制服务 ------------------------------------------
# 面板（floorplan.html）直接调这三个服务，避免在前端重复实现 Subsonic 与 ubus。
PLAY_PLAYLIST_SCHEMA = vol.Schema({
    vol.Required("speaker"): cv.string,               # media_player.*_play_control
    vol.Optional("playlist_id", default=""): cv.string,
    vol.Optional("name", default=""): cv.string,       # 没给 id 时按名字找
    vol.Optional("shuffle", default=False): cv.boolean,
    vol.Optional("mode"): vol.In(["sequential", "repeat_one", "shuffle"]),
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

# 1.12.0：搜歌与播放拆开——search_songs 只读返回多条候选，play_songs 播指定曲目
SEARCH_SONGS_SCHEMA = vol.Schema({
    vol.Required("keyword"): cv.string,
    vol.Optional("limit", default=20): vol.All(vol.Coerce(int), vol.Range(min=1, max=50)),
})

PLAY_SONGS_SCHEMA = vol.Schema({
    vol.Required("speaker"): cv.string,
    vol.Required("songs"): vol.All(cv.ensure_list, [vol.Schema({
        vol.Required("id"): cv.string,
        vol.Optional("title", default=""): cv.string,
        vol.Optional("artist", default=""): cv.string,
    })]),
    vol.Optional("name", default="搜索结果"): cv.string,
    vol.Optional("mode"): vol.In(["sequential", "repeat_one", "shuffle"]),
})


async def _handle_search_songs(call: ServiceCall) -> dict:
    """按关键词查询 Subsonic 曲库，返回多条候选；只读，不碰设备、不发 TTS。"""
    from . import playlist_player as pp

    hass = call.hass
    cfg = _get_config(hass)
    base = str(cfg.get("base_url") or "")
    if not base or "example.com" in base:
        return {"songs": [], "total": 0, "error": "subsonic_not_configured"}
    keyword = (call.data.get("keyword") or "").strip()
    if not keyword:
        return {"songs": [], "total": 0, "error": "keyword_required"}
    try:
        limit = max(1, min(int(call.data.get("limit") or 20), 50))
    except (TypeError, ValueError):
        limit = 20
    session = async_get_clientsession(hass)
    rsp = await pp._subsonic(session, cfg, "search3", {
        "query": keyword, "songCount": str(limit),
    })
    if not rsp:
        return {"songs": [], "total": 0, "error": "subsonic_unavailable"}
    entries = pp._as_list((rsp.get("searchResult3") or {}).get("song"))
    out = []
    for e in entries:
        sid = str(e.get("id") or "")
        if not sid or not re.fullmatch(r"[A-Za-z0-9_.:-]+", sid):
            continue
        try:
            dur = float(e.get("duration") or 0)
        except (TypeError, ValueError):
            dur = 0
        out.append({
            "id": sid,
            "title": str(e.get("title") or ""),
            "artist": str(e.get("artist") or ""),
            "album": str(e.get("album") or ""),
            "duration": dur,
        })
        if len(out) >= limit:
            break
    return {"songs": out, "total": len(out), "error": ""}


async def _handle_play_songs(call: ServiceCall) -> dict:
    """播放用户从搜索结果里选中的一首或多首歌（顺序按传入列表）。"""
    from . import playlist_player as pp

    hass = call.hass
    cfg = _get_config(hass)
    speaker = (call.data.get("speaker") or "").strip()
    if not speaker:
        return {"ok": False, "error": "speaker_required"}
    clean = []
    for s in call.data.get("songs") or []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "")
        if not sid or not re.fullmatch(r"[A-Za-z0-9_.:-]+", sid):
            continue
        clean.append({
            "id": sid,
            "title": str(s.get("title") or "")[:200],
            "artist": str(s.get("artist") or "")[:200],
        })
    if not clean:
        return {"ok": False, "error": "songs_required"}
    name = (call.data.get("name") or "搜索结果").strip()[:80]
    ok = await pp.start_playlist(
        hass, cfg, speaker, "", name, clean,
        mode=(call.data.get("mode") or None),
        announcement=f"即将播放{name}",
    )
    return {"ok": bool(ok), "count": len(clean), "error": "" if ok else "play_failed"}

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


async def _handle_get_queue(call: ServiceCall) -> dict:
    """返回指定音箱当前播放队列（歌单名、有序曲目、当前索引、模式），供播放页显示。"""
    from . import playlist_player as pp

    speaker = (call.data.get("speaker") or "").strip()
    if not speaker:
        return {"ok": False, "error": "speaker_required", "name": "", "songs": [],
                "pos": 0, "total": 0, "mode": "sequential"}
    return pp.queue_state(call.hass, speaker)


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
        # 面板按钮自己会走下面的 ubus 兜底，所以这里不许 queue 层再兜一次，
        # 否则一次点击可能切两首。
        if await pp.handle_command(hass, phrase, speaker, device_fallback=False):
            return {"ok": True, "via": "queue", "action": action}

    if action == "toggle":
        st = hass.states.get(speaker)
        action = "pause" if st is not None and st.state == "playing" else "play"

    session = async_get_clientsession(hass)
    cloud, device_id, diag = await async_miot_credentials(hass, speaker, session)
    if cloud is None or not device_id:
        return {"ok": False, "error": "no_miot_device", "detail": str(diag)[:160]}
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


async def _handle_understand_intent(call: ServiceCall) -> dict:
    """AI 意图理解：把用户输入解析为严格结构化意图，供面板分流；不碰设备。"""
    from . import assistant_intent

    return await assistant_intent.understand(call.hass, _get_config(call.hass), dict(call.data))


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




async def _setup_washer_services(hass) -> None:
    """注册洗衣机程序控制服务（有配置才注册）。"""
    from . import site_config

    if not site_config.washer(hass):
        return
    from . import washer

    await washer.async_setup(hass)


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
    # Lyrics / daily recommendations / internet radio relay (extra music pages)
    from . import music_extras
    await music_extras.async_setup(hass)
    # Midea E1 dishwasher status/controls (child lock is the only entity the
    # official integration exposes; power/mode/start/storage are driven through
    # the midea-local E1 object exposed by the config entry).
    from . import dishwasher
    await dishwasher.async_setup(hass)
    # Appliance scheduling helper: Chinese time phrase -> absolute datetime.
    if not hass.services.has_service(DOMAIN, "parse_time"):
        hass.services.async_register(
            DOMAIN, "parse_time", _handle_parse_time,
            schema=PARSE_TIME_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    # 文字助手面板的 AI 意图理解层（先理解再路由，规则仅作降级兜底）
    if not hass.services.has_service(DOMAIN, "understand_intent"):
        hass.services.async_register(
            DOMAIN, "understand_intent", _handle_understand_intent,
            schema=UNDERSTAND_INTENT_SCHEMA,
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
    if not hass.services.has_service(DOMAIN, "search_songs"):
        hass.services.async_register(
            DOMAIN, "search_songs", _handle_search_songs,
            schema=SEARCH_SONGS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "play_songs"):
        hass.services.async_register(
            DOMAIN, "play_songs", _handle_play_songs,
            schema=PLAY_SONGS_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, "get_queue"):
        hass.services.async_register(
            DOMAIN, "get_queue", _handle_get_queue,
            supports_response=SupportsResponse.ONLY,
        )
    # 洗衣机程序控制 / 家电控制由条目开关决定是否注册，见 _apply_modules。
    # appliance_enabled 关掉时 appliance_control 服务不注册，语音也不会接管。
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


async def _async_migrate_legacy_entries(hass, entry) -> None:
    """把 1.5.0 之前的多个条目并入唯一条目，然后删掉旧条目。

    旧版每个可选项各自一个 entry（data 里带 `_entry_kind`）。这里把它们的
    data/options 合并进保留条目的 options，并给没设过的开关补上 True——
    否则「原本有洗衣机条目」迁移完会变成关闭状态，等于悄悄停掉一个功能。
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


# 1.7.0 移除摄像头/爱快在后，用户 options 里可能残留这些键（含明文密码/令牌）。
# 一次性擦除，既减少死数据也避免敏感信息继续留在配置库里。
_RETIRED_CONFIG_KEYS = (
    "camera_enabled", "nvr_api", "nvr_user", "nvr_password", "cam_map",
    "default_cam", "go2rtc_rtsp", "stream_map", "ffmpeg_path",
    "presence_enabled", "ikuai_source", "ikuai_host", "ikuai_token",
    "home_window_min", "members",
    # 1.9.0：洗衣机节并入家电控制，旧洗衣机配置成死数据（读侧已由 appliance_devices 接管）。
    "washer_enabled", "washer_devices", "default_program", "program_entity",
    # 1.16.0：移除 extended_openai_conversation 软依赖；凭据已迁入本条目。
    "llm_mode", "llm_source",
)


def _strip_retired_config(hass, entry) -> None:
    """从 options 里删掉已移除模块的残留键（含凭据）；没有改动就不写。"""
    options = getattr(entry, "options", None) or {}
    stale = [k for k in _RETIRED_CONFIG_KEYS if k in options]
    if not stale:
        return
    cleaned = {k: v for k, v in options.items() if k not in _RETIRED_CONFIG_KEYS}
    # added_modules 里旧的 camera / presence / washer 也去掉（1.9.0 洗衣机并入
    # 家电控制），只留仍存在的 appliance。
    if "added_modules" in cleaned:
        kept = [m for m in str(cleaned["added_modules"]).split(",")
                if m.strip() in ("appliance",)]
        cleaned["added_modules"] = ",".join(kept)
    hass.config_entries.async_update_entry(entry, options=cleaned)
    hass.data.setdefault(DOMAIN, {})["config"] = {**entry.data, **cleaned}
    _LOGGER.info("xiaomi_voice_bridge: 清理已移除模块的残留配置键: %s", ", ".join(stale))


# 1.16.0：旧版 llm_mode=ha_oneapi / llm_source 借读这个集成的 config entry。
_LLM_SOURCE_DOMAIN = "extended_openai_conversation"


def _migrate_llm_endpoint(hass, entry) -> None:
    """把旧版软引用的 LLM 端点/密钥一次性迁入本条目，并清掉旧字段。

    兼容三种旧配置：
      - llm_mode=ha_oneapi + llm_source=<对方 entry_id>：只取指定条目；
      - llm_mode=ha_oneapi + llm_source=''：自动取对方第一个有凭据的条目；
      - 已经手填 llm_base_url / llm_api_key：不覆盖已有值。
    找不到对方条目时不清空已有手填值，只打警告并要求手填，迁移本身幂等。
    """
    options = dict(getattr(entry, "options", None) or {})
    if "llm_mode" not in options and "llm_source" not in options:
        return
    mode = str(options.get("llm_mode") or "").strip().lower()
    source = str(options.get("llm_source") or "").strip()
    base = str(options.get("llm_base_url") or "").strip().rstrip("/")
    key = str(options.get("llm_api_key") or "").strip()
    model = str(options.get("llm_model") or "").strip()

    if mode in ("", "ha_oneapi") and (not base or not key):
        candidates = []
        try:
            candidates = list(hass.config_entries.async_entries(_LLM_SOURCE_DOMAIN) or [])
        except Exception as err:  # noqa: BLE001 - 单测/未初始化时可能没有 config_entries
            _LOGGER.debug("xiaomi_voice_bridge: LLM source lookup failed: %s", err)
        if source:
            picked = [e for e in candidates if str(getattr(e, "entry_id", "")) == source]
            if picked:
                candidates = picked
            else:
                _LOGGER.warning(
                    "xiaomi_voice_bridge: 旧 LLM 数据源条目 %s 已不存在，改为自动选择",
                    source,
                )
        for other in candidates:
            data = dict(getattr(other, "data", None) or {})
            if not base:
                base = str(data.get("base_url") or "").strip().rstrip("/")
            if not key:
                key = str(data.get("api_key") or "").strip()
            if not model or model == "default":
                other_model = str(data.get("model") or "").strip()
                if other_model:
                    model = other_model
            if base and key:
                break
        if base and key:
            options["llm_base_url"] = base
            options["llm_api_key"] = key
            if model:
                options["llm_model"] = model
            _LOGGER.info(
                "xiaomi_voice_bridge: 已将 LLM 端点/密钥迁移到本条目（来源：%s），"
                "不再依赖 %s 集成",
                source or "自动选择", _LLM_SOURCE_DOMAIN,
            )
        else:
            _LOGGER.warning(
                "xiaomi_voice_bridge: 未从 %s 找到可迁移的 LLM 端点/密钥；"
                "请在「AI 助手」里手填 API 地址与 Key",
                _LLM_SOURCE_DOMAIN,
            )

    options.pop("llm_mode", None)
    options.pop("llm_source", None)
    hass.config_entries.async_update_entry(entry, options=options)
    store = hass.data.setdefault(DOMAIN, {})
    store["config"] = {**(getattr(entry, "data", None) or {}), **options}


async def async_setup_entry(hass: HomeAssistant, entry) -> bool:
    """Set up the single config entry.

    一个条目装下全部配置：点歌本体（必需）+ AI 助手 + 家电控制（可选）。
    1.9.0 起洗衣机并入家电控制：家电总开关关闭、或 appliance_devices 里没有
    洗衣机类型设备时，washer_start 服务不注册。
    """
    hass.data.setdefault(DOMAIN, {})
    if _entry_kind(entry) == "main":
        await _async_migrate_legacy_entries(hass, entry)
    _migrate_llm_endpoint(hass, entry)
    _strip_retired_config(hass, entry)
    hass.data[DOMAIN]["config"] = {**entry.data, **entry.options}
    hass.data[DOMAIN]["_config_entry_id"] = entry.entry_id
    if not hass.services.has_service(DOMAIN, "play"):
        await async_setup(hass, {})
    await _apply_modules(hass, initial=True)
    entry.async_on_unload(entry.add_update_listener(async_update_listener))
    return True


def _washer_ready(hass) -> bool:
    """洗衣机服务是否注册。

    1.9.0 起洗衣机并入家电控制：优先看 appliance_devices 里是否有 kind=washer
    的设备（且 config 带 washer_device_id）；回落老的 washer_enabled 开关，
    保证 1.8.x 旧配置升级后 washer_start 仍能注册。
    """
    from . import appliance, site_config

    cfg = site_config.entry(hass)
    for dev in appliance.devices(cfg):
        if str(dev.get("kind") or "") == appliance.KIND_WASHER:
            # 洗衣机设备存在即注册服务；device_id 由调用方传入或运行时兜底解析。
            return True
    # 兼容层：老洗衣机节残留配置。
    return bool(site_config.washer_enabled(hass))


def _appliance_ready(hass) -> bool:
    """家电控制启用：总开关打开 + 至少纳入了一台设备（或老结构一个实体）。"""
    from . import appliance, site_config

    if not site_config.appliance_enabled(hass):
        return False
    cfg = site_config.entry(hass)
    if appliance.devices(cfg):
        return True
    # 1.8.x 兼容：新结构为空时看老的扁平实体清单。
    return bool((cfg.get("appliance_entities") or []) or appliance.index(cfg))


async def _apply_modules(hass, initial: bool = False) -> None:
    """按当前配置补齐或撤回各可选项（幂等）。"""
    if _washer_ready(hass):
        await _setup_washer_services(hass)
    else:
        _teardown_washer_service(hass)
    # 家电控制：总开关 + 勾选实体都满足才注册服务。
    if _appliance_ready(hass):
        from . import appliance
        await appliance.async_setup(hass)
    else:
        _teardown_appliance_service(hass)


def _teardown_washer_service(hass) -> None:
    from .washer import SERVICE_WASHER_START

    if hass.services.has_service(DOMAIN, SERVICE_WASHER_START):
        hass.services.async_remove(DOMAIN, SERVICE_WASHER_START)


def _teardown_appliance_service(hass) -> None:
    from .appliance import SERVICE_APPLIANCE_CONTROL

    if hass.services.has_service(DOMAIN, SERVICE_APPLIANCE_CONTROL):
        hass.services.async_remove(DOMAIN, SERVICE_APPLIANCE_CONTROL)


async def async_unload_entry(hass: HomeAssistant, entry) -> bool:
    if hass.data.get(DOMAIN, {}).get("_config_entry_id") != entry.entry_id:
        # 旧的多条目之一：配置已并入主条目，卸载它不该撤掉主条目注册的服务。
        return True
    hass.data.get(DOMAIN, {}).pop("config", None)
    _teardown_washer_service(hass)
    _teardown_appliance_service(hass)
    return True


async def async_update_listener(hass: HomeAssistant, entry) -> None:
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["config"] = {**entry.data, **entry.options}
    await _apply_modules(hass)