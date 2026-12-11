"""Config flow for Xiaomi Voice Bridge: configure Subsonic server, speakers and voice keywords."""
import hashlib
import json
import logging
import urllib.parse
import voluptuous as vol

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers import area_registry as ar_mod
from homeassistant.helpers import device_registry as dr_mod
from homeassistant.helpers import entity_registry as er_mod

from . import DEFAULT_CONFIG, DOMAIN, _RUNTIME_SALT, _keyword_options


def _speaker_options(hass):
    """Build dropdown options for Xiaomi speakers that support the lyrics playback path.

    Only xiaomi_miot media_player entities with a matching conversation sensor are usable;
    xiaomi_home entities look similar but cannot play via the ubus lyrics path.
    Label includes area name (device grouping) so users can tell them apart.
    """
    options = []
    area_names, device_areas = {}, {}
    ar = dr = er = None
    try:
        ar = ar_mod.async_get(hass)
        dr = dr_mod.async_get(hass)
        er = er_mod.async_get(hass)
        area_names = {aid: area.name for aid, area in ar.areas.items()}
        device_areas = {did: dev.area_id for did, dev in dr.devices.items()}
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge: registry access failed: %s", err)

    # A speaker is usable if it has a matching *_conversation sensor (created by xiaomi_miot).
    # xiaomi_home entities look similar but have no conversation sensor, so are excluded.
    candidates = []
    if er:
        for reg in er.entities.values():
            eid = reg.entity_id
            if eid.startswith("media_player.") and eid.endswith("_play_control"):
                candidates.append(eid)
    if not candidates:
        candidates = [e for e in hass.data.get("xiaomi_miot", {}).get("entities", {})
                      if e.startswith("media_player.") and e.endswith("_play_control")]
    _LOGGER.debug("xiaomi_voice_bridge speaker candidates: %s", candidates)
    for eid in sorted(set(candidates)):
        base = eid[len("media_player."):-len("_play_control")]
        conv = "sensor." + base + "_conversation"
        has_conv = bool(hass.states.get(conv)) or bool(er and er.async_get(conv))
        if not has_conv:
            _LOGGER.debug("xiaomi_voice_bridge: skip %s (no conversation sensor %s)", eid, conv)
            continue
        label = eid
        try:
            reg = er.async_get(eid) if er else None
            if reg and reg.device_id and dr:
                dev = dr.devices.get(reg.device_id)
                area = area_names.get(device_areas.get(reg.device_id))
                who = (dev.name if dev else None) or reg.original_name or base
                label = who + (" · " + area if area else "")
        except Exception as err:
            _LOGGER.debug("xiaomi_voice_bridge: label resolve failed for %s: %s", eid, err)
        options.append({"value": eid, "label": label})
    _LOGGER.debug("xiaomi_voice_bridge speaker options: %s", options)
    if not options:
        options = [{"value": DEFAULT_CONFIG["speaker"], "label": DEFAULT_CONFIG["speaker"]}]
    return options


async def _playlist_options(hass, current):
    """Build dropdown options from Subsonic 'my playlists' (public=false)."""
    options = [{"value": "", "label": "不指定（默认 我喜爱/star）"}]
    base = (current.get("base_url") or "").strip()
    if not (base and current.get("user") and current.get("password") is not None):
        return options
    try:
        t = hashlib.md5((current["password"] + _RUNTIME_SALT).encode()).hexdigest()
        params = {"u": current["user"], "t": t, "s": _RUNTIME_SALT, "v": "1.16.1", "c": "ha", "f": "json"}
        url = base.rstrip("/") + "/getPlaylists?" + urllib.parse.urlencode(params)
        session = async_get_clientsession(hass)
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            rsp = (await resp.json()).get("subsonic-response") or {}
        plays = (rsp.get("playlists") or {}).get("playlist") or []
        if isinstance(plays, dict):
            plays = [plays]
        for p in plays:
            if p.get("public"):
                continue  # only "my playlists"; shared/leaderboards excluded
            pid = p.get("id")
            name = p.get("name") or pid
            if pid:
                options.append({"value": str(pid), "label": f"{name} ({p.get('songCount', 0)} 首)"})
    except Exception as err:
        _LOGGER.warning("xiaomi_voice_bridge config_flow: getPlaylists failed: %s", err)
    return options


def _as_bitrate(value):
    """Normalize a stored bitrate to int (old configs may hold the string "128")."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(DEFAULT_CONFIG["stream_bitrate"])


def _source_field(hass, domain, field, current):
    """「数据源」下拉：空值 = 自动，其余是对方集成条目的 entry_id。

    凭据（端点/密钥、路由地址/令牌）仍只存在对方集成里，这里只选跟随谁，
    避免同一份配置在插件里再存一遍。
    """
    from . import site_config

    options = site_config.source_options(hass, domain)
    values = {o["value"] for o in options}
    selected = str((current or {}).get(field) or "")
    if selected not in values:
        # 选定的条目已被删除：回显「自动」，免得表单打开就是个不存在的值。
        selected = ""

    # 注意：这里只能用「裸」selector 作为校验器。外面再套 vol.All(_clean, ...)
    # 会让前端拿不到 schema —— HA 要把 schema 序列化成文本框/下拉描述，
    # 遇到裸函数会抛 ValueError: unable to serialize schema（条目点进去直接 500）。
    # 代价：如果表单打开期间条目恰好被删，提交会报 "not a valid option"；
    # 重新打开表单就是「自动」，比整页打不开好。
    return {
        vol.Optional(field, default=selected): selector.SelectSelector(
            selector.SelectSelectorConfig(options=options, mode="dropdown")
        )
    }


def _llm_schema(current, hass):
    """Schema for the AI assistant section of the options flow."""
    cur = {**DEFAULT_CONFIG, **(current or {})}
    # 用原始存储（未并默认值）解析关键词，旧字段才能正确迁移、内置词表才会预填。
    kw = _keyword_options(current)
    cur.update(kw)
    mode = str(cur.get("llm_mode") or "ha_oneapi")
    if mode not in ("ha_oneapi", "custom"):
        mode = "ha_oneapi"
    return vol.Schema({
        vol.Optional("llm_enabled", default=bool(cur["llm_enabled"])): bool,
        vol.Optional("llm_mood_enabled", default=bool(cur["llm_mood_enabled"])): bool,
        vol.Optional("llm_miss_enabled", default=bool(cur["llm_miss_enabled"])): bool,
        # 两种模式：ha_oneapi=复用 HA 的 AI 助手；custom=自建 OpenAI 兼容端点。
        vol.Optional("llm_mode", default=mode): selector.SelectSelector(
            selector.SelectSelectorConfig(options=[
                selector.SelectOptionDict(value="ha_oneapi", label="跟随 HA 的 AI 助手（推荐）"),
                selector.SelectOptionDict(value="custom", label="自建端点（手填地址与 Key）"),
            ], mode="dropdown")
        ),
        **_source_field(hass, "extended_openai_conversation", "llm_source", cur),
        vol.Optional("llm_base_url", default=cur.get("llm_base_url", "")): str,
        vol.Optional("llm_api_key", default=cur.get("llm_api_key", "")): selector.selector(
            {"text": {"type": "password"}}
        ),
        vol.Optional("llm_model", default=cur.get("llm_model", "")): str,
        vol.Optional("llm_persona_name", default=cur.get("llm_persona_name", "")): str,
        vol.Optional("llm_timeout_sec", default=float(cur["llm_timeout_sec"])):
            vol.All(vol.Coerce(float), vol.Range(min=1, max=60)),
        vol.Optional("llm_keyword_whitelist", default=cur["llm_keyword_whitelist"]): str,
        # 命中黑名单 = 桥接闭嘴（家电交给 HA、闲聊交给小爱）；默认预填内置词表。
        vol.Optional("llm_keyword_blacklist", default=cur["llm_keyword_blacklist"]): str,
        # 两表同时命中时的裁决：默认白名单优先（走大模型）。
        vol.Optional("llm_keyword_priority", default=cur["llm_keyword_priority"]):
            selector.SelectSelector(
                selector.SelectSelectorConfig(options=[
                    selector.SelectOptionDict(value="whitelist", label="白名单优先（命中大模型词即走大模型）"),
                    selector.SelectOptionDict(value="blacklist", label="黑名单优先（命中闭嘴词即不答）"),
                ], mode="dropdown")
            ),
    })


def _entry_kind(entry):
    return (entry.data or {}).get("_entry_kind", "main")


def _camera_schema(current):
    """Schema for the optional '摄像头' entry (NVR + go2rtc)."""
    cur = current or {}
    return vol.Schema({
        vol.Optional("camera_enabled", default=bool(cur.get("camera_enabled", True))): bool,
        vol.Optional("nvr_api", default=cur.get("nvr_api", "http://127.0.0.1:9090")): str,
        vol.Optional("nvr_user", default=cur.get("nvr_user", "")): str,
        vol.Optional("nvr_password", default=cur.get("nvr_password", "")): selector.selector(
            {"text": {"type": "password"}}
        ),
        vol.Optional("cam_map", default=cur.get("cam_map", "")): selector.selector(
            {"text": {"multiline": True}}
        ),
        vol.Optional("default_cam", default=cur.get("default_cam", "")): str,
        vol.Optional("go2rtc_rtsp", default=cur.get("go2rtc_rtsp", "rtsp://127.0.0.1:8554/{cam}")): str,
        vol.Optional("stream_map", default=cur.get("stream_map", "")): selector.selector(
            {"text": {"multiline": True}}
        ),
        vol.Optional("ffmpeg_path", default=cur.get("ffmpeg_path", "/usr/bin/ffmpeg")): str,
    })


def _washer_device_options(hass):
    """「洗衣机设备」下拉：从 midea 集成动态枚举 DB 机型，多选。

    value 是 midealocal device_id 字符串，label 用条目标题，重名时带上 id。
    不手填 id——装了几台就列几台，转型升级后默认全选第一台。
    """
    from . import site_config

    devices = site_config.washer_devices(hass) or []
    options = []
    for d in devices:
        did = str(d.get("device_id") or "").strip()
        if not did:
            continue
        name = str(d.get("name") or f"洗衣机 {did}")
        label = name if did not in name else f"{name}（{did}）"
        options.append({"value": did, "label": label})
    if not options:
        options = [{"value": "", "label": "（未在 midea 集成里发现洗衣机）"}]
    return options


def _washer_program_options():
    """「默认程序」下拉：从 washer.py 的规范清单生成，避免各处抄写。"""
    from .washer import PROGRAM_CHOICES

    options = [{"value": "", "label": "跟随机器（沿用面板上次设置）"}]
    for key, name in PROGRAM_CHOICES.items():
        options.append({"value": key, "label": name})
    return options


def _washer_schema(hass, current):
    """洗衣机配置：设备多选 + 每台设备的默认程序下拉 + 总开关。

    每台设备的默认程序字段名是 ``program__<device_id>``（双下划线分隔），
    保存时打包成 ``washer_devices`` JSON 存进 options，界面上每台一行两个
    控件：勾哪几台 + 各自默认程序。
    """
    from . import site_config

    cur = current or {}
    devices = site_config.washer_devices(hass) or []
    device_opts = _washer_device_options(hass)
    valid = {o["value"] for o in device_opts}
    selected = {str(d.get("device_id")) for d in devices} & valid

    schema = {
        vol.Optional("washer_enabled", default=bool(cur.get("washer_enabled", True))): bool,
        vol.Optional("washer_devices", default=sorted(selected)): selector.SelectSelector(
            selector.SelectSelectorConfig(options=device_opts, multiple=True, mode="list")
        ),
    }
    # 每台被选中的设备给一个程序下拉（避免显示没勾的设备的字段）。
    program_opts = _washer_program_options()
    for did in sorted(selected):
        key = f"program__{did}"
        cur_prog = ""
        for d in devices:
            if str(d.get("device_id")) == did:
                cur_prog = str(d.get("program") or "")
                break
        # 兼容老 helper：清单里没存程序时，回显 program_entity 当前值对应的程序名。
        if not cur_prog:
            site = site_config.washer(hass) or {}
            entity = site.get("program_entity") or ""
            if entity and (helper := hass.states.get(entity)):
                state = (helper.state or "").strip()
                if state and state.lower() not in ("跟随机器", "跟随", "unknown", "unavailable", ""):
                    from .washer import PROGRAM_ALIASES
                    cur_prog = PROGRAM_ALIASES.get(state, "")
        valid_progs = {o["value"] for o in program_opts}
        if cur_prog not in valid_progs:
            cur_prog = ""
        schema[vol.Optional(key, default=cur_prog)] = selector.SelectSelector(
            selector.SelectSelectorConfig(options=program_opts, mode="dropdown")
        )
    return vol.Schema(schema)


def _presence_schema(current, hass):
    """Schema for the optional '爱快在场' entry."""
    cur = current or {}
    try:
        minutes = float(cur.get("home_window_min") or 10)
    except (TypeError, ValueError):
        minutes = 10.0
    return vol.Schema({
        vol.Optional("presence_enabled", default=bool(cur.get("presence_enabled", True))): bool,
        **_source_field(hass, "ikuai_connect", "ikuai_source", cur),
        vol.Optional("ikuai_host", default=str(cur.get("ikuai_host") or "")): str,
        vol.Optional("ikuai_token", default=str(cur.get("ikuai_token") or "")): selector.selector(
            {"text": {"type": "password"}}
        ),
        vol.Optional("home_window_min", default=minutes):
            vol.All(vol.Coerce(float), vol.Range(min=1, max=120)),
        vol.Optional("members", default=str(cur.get("members") or "")): selector.selector(
            {"text": {"multiline": True}}
        ),
    })


def _camera_defaults(hass):
    """新建「摄像头」条目时，用本机 local_site.py 的值预填（存在时才填）。"""
    try:
        from . import site_config

        talk = site_config.cam_talk(hass) or {}
        live = site_config.cam_live(hass) or {}
    except Exception:  # noqa: BLE001 - 预填失败就用空表单
        return {}
    auth = tuple(talk.get("nvr_auth") or ())
    return {
        "nvr_api": talk.get("nvr_api") or "http://127.0.0.1:9090",
        "nvr_user": auth[0] if len(auth) >= 2 else "",
        "nvr_password": auth[1] if len(auth) >= 2 else "",
        "cam_map": site_config.dump_map(talk.get("cam_ids")),
        "default_cam": talk.get("default_cam") or "",
        "go2rtc_rtsp": live.get("rtsp") or "rtsp://127.0.0.1:8554/{cam}",
        "stream_map": site_config.dump_map(live.get("streams")),
        "ffmpeg_path": live.get("ffmpeg") or "/usr/bin/ffmpeg",
    }


def _washer_defaults(hass):
    """保留函数以兼容可能的外部调用；新 schema 直接从 site_config 读实际值。"""
    try:
        from . import site_config

        site = site_config.washer(hass) or {}
    except Exception:  # noqa: BLE001
        return {}
    return {
        "device_id": str(site.get("device_id") or ""),
        "program_entity": site.get("program_entity") or "",
    }


def _presence_defaults(hass):
    """新建「爱快在场」条目时的预填值。

    装了 ``ikuai_connect`` 就默认跟随它（地址/令牌不再复制一份），
    没装才用本机 ``local_site.PRESENCE`` 里的地址与令牌兜底。
    """
    out = {
        "ikuai_source": "",
        "ikuai_host": "",
        "ikuai_token": "",
        "home_window_min": 10.0,
        "members": "",
    }
    try:
        from . import site_config

        site = site_config.presence(hass) or {}
        out["members"] = site_config.dump_members(site.get("members"))
        out["home_window_min"] = round(float(site.get("home_window") or 600) / 60, 1)
        if not site_config.source_entries(hass, "ikuai_connect"):
            out["ikuai_host"] = site.get("host") or ""
            out["ikuai_token"] = site.get("token") or ""
    except Exception:  # noqa: BLE001 - 预填失败就用空表单
        pass
    return out


def _schema(hass, current, playlist_options=None):
    speaker_opts = _speaker_options(hass)
    valid_values = {o["value"] for o in speaker_opts}
    # Only pre-select speakers that are actually discoverable in this HA instance.
    # A fresh install starts from DEFAULT_CONFIG, whose speaker value is a placeholder
    # entity that does not exist; pre-selecting it makes the form fail validation on
    # submit ("entity not in options"). Filter it out so the user must pick real
    # speakers, and drop stale IDs left over from old configs.
    configured = current.get("speakers")
    if not configured:
        single = current.get("speaker")
        configured = [single] if single else []
    seen = set()
    speakers = []
    for sid in configured:
        if sid in valid_values and sid not in seen:
            seen.add(sid)
            speakers.append(sid)
    if playlist_options is None:
        playlist_options = [{"value": "", "label": "不指定（默认 我喜爱/star）"}]
    fav_target = str(current.get("favorite_playlist_id") or "")
    return vol.Schema({
        vol.Required("base_url", default=current["base_url"]): str,
        vol.Required("user", default=current["user"]): str,
        vol.Required("password", default=current["password"]): selector.selector(
            {"text": {"type": "password"}}
        ),
        vol.Required("local_host", default=current.get("local_host", DEFAULT_CONFIG["local_host"])): str,
        vol.Required("speakers", default=speakers): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=speaker_opts, multiple=True, mode="list"
            )
        ),
        vol.Optional("trigger_keywords", default=current.get("trigger_keywords", DEFAULT_CONFIG["trigger_keywords"])): str,
        vol.Optional("exclude_keywords", default=current.get("exclude_keywords", DEFAULT_CONFIG["exclude_keywords"])): str,
        vol.Optional("playlist_keywords", default=current.get("playlist_keywords", DEFAULT_CONFIG["playlist_keywords"])): str,
        vol.Optional("next_keywords", default=current.get("next_keywords", DEFAULT_CONFIG["next_keywords"])): str,
        vol.Optional("prev_keywords", default=current.get("prev_keywords", DEFAULT_CONFIG["prev_keywords"])): str,
        vol.Optional("shuffle_keywords", default=current.get("shuffle_keywords", DEFAULT_CONFIG["shuffle_keywords"])): str,
        vol.Optional("favorite_keywords", default=current.get("favorite_keywords", DEFAULT_CONFIG["favorite_keywords"])): str,
        vol.Optional("favorite_playlist_id", default=fav_target): selector.SelectSelector(
            selector.SelectSelectorConfig(options=playlist_options, mode="dropdown")
        ),
        vol.Optional("pause_keywords", default=current.get("pause_keywords", DEFAULT_CONFIG["pause_keywords"])): str,
        vol.Optional("stop_keywords", default=current.get("stop_keywords", DEFAULT_CONFIG["stop_keywords"])): str,
        vol.Optional("announce_mode", default=current.get("announce_mode", DEFAULT_CONFIG["announce_mode"])):
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        {"value": "off", "label": "不播报（最快）"},
                        {"value": "short", "label": "简短播报"},
                        {"value": "full", "label": "完整播报"},
                    ], mode="dropdown",
                )
            ),
        vol.Optional("play_mode", default=current.get("play_mode", DEFAULT_CONFIG["play_mode"])):
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        {"value": "sequential", "label": "顺序播放"},
                        {"value": "repeat_one", "label": "单曲循环"},
                        {"value": "shuffle", "label": "随机播放"},
                    ], mode="dropdown",
                )
            ),
        vol.Optional("poll_interval_sec", default=current.get("poll_interval_sec", DEFAULT_CONFIG["poll_interval_sec"])): vol.Coerce(float),
        vol.Optional("playlist_aliases", default=current.get("playlist_aliases", DEFAULT_CONFIG["playlist_aliases"])): str,
        # Bitrate is a plain number in kbps end to end (config, URL params, Subsonic).
        # It used to be a SelectSelector whose options were strings while the default
        # was an int: submitting the untouched default made HA raise "expected str".
        # Coerce keeps it numeric whichever way the frontend sends it.
        vol.Optional("stream_bitrate", default=_as_bitrate(current.get("stream_bitrate", DEFAULT_CONFIG["stream_bitrate"]))):
            vol.All(vol.Coerce(int), vol.Range(min=32, max=320)),
        vol.Optional("tts_char_sec", default=float(current.get("tts_char_sec", DEFAULT_CONFIG["tts_char_sec"]))): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=0.5)),
        vol.Optional("tts_tail_sec", default=float(current.get("tts_tail_sec", DEFAULT_CONFIG["tts_tail_sec"]))): vol.All(vol.Coerce(float), vol.Range(min=0, max=3)),
    })


# 选项分节：一个条目装下所有可选项，不再一个模块一个条目。
# 顺序即菜单顺序；键同时用于 options.step.<step> 的文案。
SECTION_STEPS = ("main", "llm", "camera", "washer", "presence")
# 这三个不是通用功能：默认不在菜单里露面，用户通过「添加功能」勾选后才显示。
# 只控制菜单可见性，不改变 *_enabled 的功能开关（服务/端点照常按开关注册）。
ADDABLE_MODULES = ("camera", "washer", "presence")
MODULE_LABELS = {
    "camera": "摄像头（NVR 对讲 / 实时流 / 抓拍）",
    "washer": "洗衣机（程序控制）",
    "presence": "爱快在场（路由器终端判定）",
}
# 删除模块时从 options 里清掉的键。清空后该模块回到「从未添加」的初始态：
# 运行时由 DEFAULT_CONFIG / site_config / local_site.py 的兜底值接管。
MODULE_CONFIG_KEYS = {
    "camera": (
        "camera_enabled", "nvr_api", "nvr_user", "nvr_password", "cam_map",
        "default_cam", "go2rtc_rtsp", "stream_map", "ffmpeg_path",
    ),
    "washer": ("washer_enabled", "washer_devices"),
    "presence": (
        "presence_enabled", "ikuai_source", "ikuai_host", "ikuai_token",
        "home_window_min", "members",
    ),
}
# 删除时必须把开关显式写成 False：site_config._switched_on 把「键不存在」
# 当作开启（兼容 1.5.0 前的配置），只 pop 掉开关会让功能在菜单消失后继续跑。
MODULE_SWITCH_KEYS = {
    "camera": "camera_enabled",
    "washer": "washer_enabled",
    "presence": "presence_enabled",
}


def _added_modules(stored):
    """Parse the modules the user added via the menu (comma-separated)."""
    return [m for m in ADDABLE_MODULES if m in [x.strip() for x in str((stored or {}).get("added_modules") or "").split(",")]]


def _clear_module_config(data, module):
    """清空模块配置并显式关闭开关（删除=停用+清空）。"""
    out = dict(data or {})
    for key in MODULE_CONFIG_KEYS.get(module, ()):
        out.pop(key, None)
    if module == "washer":
        # 每台设备的默认程序是动态键 program__<device_id>，一并清掉。
        for key in [k for k in out if k.startswith("program__")]:
            out.pop(key, None)
    # 关键：显式写 False，不能只删键（删键会被 _switched_on 当作开启）。
    if switch := MODULE_SWITCH_KEYS.get(module):
        out[switch] = False
    return out


class XiaomiVoiceBridgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """单实例：一个条目，可选项都在「配置」里按节编辑。

    以前每加一个可选项就是「添加集成」再来一次，菜单里列出还没加的模块；
    模块本身没有独立设备，条目买到的只有「能单独删」，却要付出一域多卡片、
    私有 `_entry_kind` 标记和按 kind 分派 options flow 的代价。现在统一成
    一个条目 + 一组开关（*_enabled），1.5.0 之前的多条目由 __init__ 迁移。
    """

    VERSION = 1

    async def async_step_user(self, user_input=None):
        """Single-instance integration: create the entry, or explain why not."""
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return await self.async_step_main(user_input)

    async def async_step_main(self, user_input=None):
        """Main settings: Subsonic server, speakers and voice keywords."""
        if user_input is None:
            current = dict(DEFAULT_CONFIG)
            pl_opts = await _playlist_options(self.hass, current)
            return self.async_show_form(step_id="main", data_schema=_schema(self.hass, current, pl_opts))
        return self.async_create_entry(title="音桥", data=dict(user_input))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return XiaomiVoiceBridgeOptionsFlow()


class XiaomiVoiceBridgeOptionsFlow(config_entries.OptionsFlow):
    """Options = a menu of sections: 点歌 / LLM / 摄像头 / 洗衣机 / 爱快在场。"""

    async def async_step_init(self, user_input=None):
        # 主配置 + AI 助手始终可见；可选模块只在用户「添加」后出现。
        # 「删除功能」只在至少添加过一个模块后才有意义，平时不占菜单。
        added = _added_modules(self._stored())
        steps = ["main", "llm"] + added + ["add_module"]
        if added:
            steps.append("remove_module")
        return self.async_show_menu(step_id="init", menu_options=steps)

    async def async_step_add_module(self, user_input=None):
        """Add optional modules to the options menu (visibility only)."""
        if user_input is None:
            current = _added_modules(self._stored())
            opts = [
                selector.SelectOptionDict(value=m, label=MODULE_LABELS[m])
                for m in ADDABLE_MODULES
            ]
            return self.async_show_form(
                step_id="add_module",
                data_schema=vol.Schema({
                    vol.Optional("added_modules", default=current): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=opts, multiple=True, mode="list")
                    ),
                }),
            )
        # 只更新 visible 列表；功能开关与其它节的配置一律不动。
        chosen = [m for m in ADDABLE_MODULES if m in (user_input.get("added_modules") or [])]
        data = {**self.config_entry.options, "added_modules": ",".join(chosen)}
        return self.async_create_entry(title="", data=data)

    async def async_step_remove_module(self, user_input=None):
        """Remove optional modules from the menu and clear their config."""
        added = _added_modules(self._stored())
        if user_input is None:
            opts = [selector.SelectOptionDict(value=m, label=MODULE_LABELS[m]) for m in added]
            return self.async_show_form(
                step_id="remove_module",
                data_schema=vol.Schema({
                    vol.Optional("removed_modules", default=[]): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=opts, multiple=True, mode="list")
                    ),
                }),
            )
        removed = [m for m in ADDABLE_MODULES if m in (user_input.get("removed_modules") or [])]
        data = dict(self.config_entry.options)
        for module in removed:
            data = _clear_module_config(data, module)
        # 从可见列表摘掉被删的模块；从没添加的选项不会被列出来，自然也不会被删。
        data["added_modules"] = ",".join(m for m in added if m not in removed)
        return self.async_create_entry(title="", data=data)

    def _stored(self):
        return {**self.config_entry.data, **self.config_entry.options}

    async def _save(self, user_input):
        # 只覆盖本节的字段：整份 options 提交会把别的节清空。
        return self.async_create_entry(title="", data={**self.config_entry.options, **user_input})

    async def async_step_main(self, user_input=None):
        if user_input is None:
            current = {**DEFAULT_CONFIG, **self._stored()}
            pl_opts = await _playlist_options(self.hass, current)
            return self.async_show_form(step_id="main", data_schema=_schema(self.hass, current, pl_opts))
        return await self._save(user_input)

    async def async_step_llm(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="llm", data_schema=_llm_schema(self._stored(), self.hass)
            )
        return await self._save(user_input)

    async def async_step_camera(self, user_input=None):
        if user_input is None:
            # 预填运行时实际生效的值（含 local_site.py 的兜底），不是只看条目。
            current = {**_camera_defaults(self.hass), **self._stored()}
            return self.async_show_form(step_id="camera", data_schema=_camera_schema(current))
        return await self._save(user_input)

    async def async_step_washer(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="washer", data_schema=_washer_schema(self.hass, self._stored())
            )
        # 把「设备多选 + 每台程序下拉」的提交打包成一个 washer_devices JSON，
        # 并清掉散落的 program__* 字段，避免 options 越存越乱。
        data = dict(user_input)
        selected = list(data.pop("washer_devices", []) or [])
        devices = []
        for did in selected:
            devices.append({
                "device_id": str(did),
                "program": str(data.pop(f"program__{did}", "") or ""),
            })
        # 清掉其余没被选中的 program__* 键。
        for key in list(data):
            if key.startswith("program__"):
                data.pop(key, None)
        data["washer_devices"] = json.dumps(devices, ensure_ascii=False)
        return await self._save(data)

    async def async_step_presence(self, user_input=None):
        if user_input is None:
            current = {**_presence_defaults(self.hass), **self._stored()}
            return self.async_show_form(step_id="presence", data_schema=_presence_schema(current, self.hass))
        return await self._save(user_input)
