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

from . import DEFAULT_CONFIG, DOMAIN, _RUNTIME_SALT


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
    """Schema for the independent 'AI 音乐助手' config entry."""
    cur = {**DEFAULT_CONFIG, **(current or {})}
    return vol.Schema({
        vol.Optional("llm_enabled", default=bool(cur["llm_enabled"])): bool,
        vol.Optional("llm_mood_enabled", default=bool(cur["llm_mood_enabled"])): bool,
        vol.Optional("llm_miss_enabled", default=bool(cur["llm_miss_enabled"])): bool,
        **_source_field(hass, "extended_openai_conversation", "llm_source", cur),
        vol.Optional("llm_base_url", default=cur.get("llm_base_url", "")): str,
        vol.Optional("llm_api_key", default=cur.get("llm_api_key", "")): selector.selector(
            {"text": {"type": "password"}}
        ),
        vol.Optional("llm_model", default=cur.get("llm_model", "default")): str,
        vol.Optional("llm_timeout_sec", default=float(cur["llm_timeout_sec"])):
            vol.All(vol.Coerce(float), vol.Range(min=1, max=60)),
        vol.Optional("llm_appliance_keywords", default=cur.get("llm_appliance_keywords", "")): str,
    })


def _entry_kind(entry):
    return (entry.data or {}).get("_entry_kind", "main")


def _camera_schema(current):
    """Schema for the optional '摄像头' entry (NVR + go2rtc)."""
    cur = current or {}
    return vol.Schema({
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


def _washer_schema(current):
    """Schema for the optional '洗衣机' entry."""
    cur = current or {}
    return vol.Schema({
        vol.Optional("device_id", default=str(cur.get("device_id") or "")): str,
        vol.Optional("program_entity", default=cur.get("program_entity", "")): str,
    })


def _presence_schema(current, hass):
    """Schema for the optional '爱快在场' entry."""
    cur = current or {}
    try:
        minutes = float(cur.get("home_window_min") or 10)
    except (TypeError, ValueError):
        minutes = 10.0
    return vol.Schema({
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


class XiaomiVoiceBridgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def _kinds(self):
        return {_entry_kind(e) for e in self._async_current_entries()}

    async def async_step_user(self, user_input=None):
        """Entry point: main entry first, then a menu of the optional ones."""
        kinds = self._kinds()
        if "main" not in kinds:
            return await self.async_step_main(user_input)
        options = [k for k in ("llm", "camera", "washer", "presence") if k not in kinds]
        if not options:
            return self.async_abort(reason="already_configured")
        return self.async_show_menu(step_id="user", menu_options=options)

    async def async_step_main(self, user_input=None):
        """Main entry: Subsonic server, speakers and voice keywords."""
        if "main" in self._kinds():
            return self.async_abort(reason="already_configured")
        if user_input is None:
            current = dict(DEFAULT_CONFIG)
            pl_opts = await _playlist_options(self.hass, current)
            return self.async_show_form(step_id="main", data_schema=_schema(self.hass, current, pl_opts))
        data = {**user_input, "_entry_kind": "main"}
        return self.async_create_entry(title="Xiaomi Voice Bridge 语音点歌", data=data)

    async def async_step_llm(self, user_input=None):
        """Independent LLM entry: switches + endpoint for the AI music assistant."""
        if "llm" in self._kinds():
            return self.async_abort(reason="already_configured")
        if user_input is None:
            return self.async_show_form(step_id="llm", data_schema=_llm_schema(DEFAULT_CONFIG, self.hass))
        data = {**user_input, "_entry_kind": "llm"}
        return self.async_create_entry(title="Xiaomi Voice Bridge · AI 音乐助手", data=data)

    async def async_step_camera(self, user_input=None):
        """Optional camera entry: NVR + go2rtc. 没有摄像头就不用添加这个条目。"""
        if "camera" in self._kinds():
            return self.async_abort(reason="already_configured")
        if user_input is None:
            return self.async_show_form(
                step_id="camera", data_schema=_camera_schema(_camera_defaults(self.hass))
            )
        data = {**user_input, "_entry_kind": "camera"}
        return self.async_create_entry(title="Xiaomi Voice Bridge · 摄像头", data=data)

    async def async_step_washer(self, user_input=None):
        """Optional washer entry: midealocal device id + default-program helper."""
        if "washer" in self._kinds():
            return self.async_abort(reason="already_configured")
        if user_input is None:
            return self.async_show_form(
                step_id="washer", data_schema=_washer_schema(_washer_defaults(self.hass))
            )
        data = {**user_input, "_entry_kind": "washer"}
        return self.async_create_entry(title="Xiaomi Voice Bridge · 洗衣机", data=data)

    async def async_step_presence(self, user_input=None):
        """Optional iKuai presence entry: router credentials + member/device map.

        没有爱快路由器就不要加这个条目：这项功能只读爱快的终端上下线接口，
        没有替代数据源；不加条目时在场相关的服务、端点、轮询一概不注册。
        """
        if "presence" in self._kinds():
            return self.async_abort(reason="already_configured")
        if user_input is None:
            return self.async_show_form(
                step_id="presence", data_schema=_presence_schema(_presence_defaults(self.hass), self.hass)
            )
        data = {**user_input, "_entry_kind": "presence"}
        return self.async_create_entry(title="Xiaomi Voice Bridge · 爱快在场", data=data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return XiaomiVoiceBridgeOptionsFlow()


class XiaomiVoiceBridgeOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        """Route options to the right form based on which entry was opened."""
        kind = _entry_kind(self.config_entry)
        if kind == "llm":
            return await self.async_step_llm(user_input)
        if kind == "camera":
            return await self.async_step_camera(user_input)
        if kind == "washer":
            return await self.async_step_washer(user_input)
        if kind == "presence":
            return await self.async_step_presence(user_input)
        return await self.async_step_main(user_input)

    async def async_step_main(self, user_input=None):
        if user_input is None:
            current = {**DEFAULT_CONFIG, **self.config_entry.data, **self.config_entry.options}
            pl_opts = await _playlist_options(self.hass, current)
            return self.async_show_form(step_id="main", data_schema=_schema(self.hass, current, pl_opts))
        return self.async_create_entry(title="", data=user_input)

    async def async_step_llm(self, user_input=None):
        if user_input is None:
            current = {**DEFAULT_CONFIG, **self.config_entry.data, **self.config_entry.options}
            return self.async_show_form(step_id="llm", data_schema=_llm_schema(current, self.hass))
        return self.async_create_entry(title="", data=user_input)

    async def async_step_camera(self, user_input=None):
        if user_input is None:
            current = {**self.config_entry.data, **self.config_entry.options}
            return self.async_show_form(step_id="camera", data_schema=_camera_schema(current))
        return self.async_create_entry(title="", data=user_input)

    async def async_step_washer(self, user_input=None):
        if user_input is None:
            current = {**self.config_entry.data, **self.config_entry.options}
            return self.async_show_form(step_id="washer", data_schema=_washer_schema(current))
        return self.async_create_entry(title="", data=user_input)

    async def async_step_presence(self, user_input=None):
        if user_input is None:
            current = {**self.config_entry.data, **self.config_entry.options}
            return self.async_show_form(step_id="presence", data_schema=_presence_schema(current, self.hass))
        return self.async_create_entry(title="", data=user_input)
