"""Config flow for Xiaomi Voice Bridge: configure Subsonic server, speakers and voice keywords."""
import logging
import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers import area_registry as ar_mod
from homeassistant.helpers import device_registry as dr_mod
from homeassistant.helpers import entity_registry as er_mod

from . import DEFAULT_CONFIG, DOMAIN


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


def _schema(hass, current):
    speakers = current.get("speakers") or [current.get("speaker")] or [DEFAULT_CONFIG["speaker"]]
    return vol.Schema({
        vol.Required("base_url", default=current["base_url"]): str,
        vol.Required("user", default=current["user"]): str,
        vol.Required("password", default=current["password"]): selector.selector(
            {"text": {"type": "password"}}
        ),
        vol.Required("salt", default=current["salt"]): str,
        vol.Required("local_host", default=current.get("local_host", DEFAULT_CONFIG["local_host"])): str,
        vol.Required("speakers", default=speakers): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=_speaker_options(hass), multiple=True, mode="list"
            )
        ),
        vol.Optional("trigger_keywords", default=current.get("trigger_keywords", DEFAULT_CONFIG["trigger_keywords"])): str,
        vol.Optional("exclude_keywords", default=current.get("exclude_keywords", DEFAULT_CONFIG["exclude_keywords"])): str,
        vol.Optional("playlist_keywords", default=current.get("playlist_keywords", DEFAULT_CONFIG["playlist_keywords"])): str,
        vol.Optional("next_keywords", default=current.get("next_keywords", DEFAULT_CONFIG["next_keywords"])): str,
        vol.Optional("prev_keywords", default=current.get("prev_keywords", DEFAULT_CONFIG["prev_keywords"])): str,
        vol.Optional("shuffle_keywords", default=current.get("shuffle_keywords", DEFAULT_CONFIG["shuffle_keywords"])): str,
        vol.Optional("favorite_keywords", default=current.get("favorite_keywords", DEFAULT_CONFIG["favorite_keywords"])): str,
        vol.Optional("pause_keywords", default=current.get("pause_keywords", DEFAULT_CONFIG["pause_keywords"])): str,
        vol.Optional("stop_keywords", default=current.get("stop_keywords", DEFAULT_CONFIG["stop_keywords"])): str,
        vol.Optional("announce_mode", default=current.get("announce_mode", DEFAULT_CONFIG["announce_mode"])): vol.In(
            {"off": "不播报（最快）", "short": "简短播报", "full": "完整播报"}),
        vol.Optional("play_mode", default=current.get("play_mode", DEFAULT_CONFIG["play_mode"])): vol.In(
            {"sequential": "顺序播放", "repeat_one": "单曲循环", "shuffle": "随机播放"}),
        vol.Optional("poll_interval_sec", default=current.get("poll_interval_sec", DEFAULT_CONFIG["poll_interval_sec"])): vol.Coerce(float),
        vol.Optional("playlist_aliases", default=current.get("playlist_aliases", DEFAULT_CONFIG["playlist_aliases"])): str,
        vol.Optional("stream_bitrate", default=int(current.get("stream_bitrate", DEFAULT_CONFIG["stream_bitrate"]))):
            selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        {"value": "64", "label": "64 kbps"},
                        {"value": "96", "label": "96 kbps"},
                        {"value": "128", "label": "128 kbps"},
                        {"value": "192", "label": "192 kbps"},
                        {"value": "256", "label": "256 kbps"},
                        {"value": "320", "label": "320 kbps"},
                    ], mode="dropdown",
                )
            ),
        vol.Optional("tts_char_sec", default=float(current.get("tts_char_sec", DEFAULT_CONFIG["tts_char_sec"]))): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=0.5)),
        vol.Optional("tts_tail_sec", default=float(current.get("tts_tail_sec", DEFAULT_CONFIG["tts_tail_sec"]))): vol.All(vol.Coerce(float), vol.Range(min=0, max=3)),
    })


class XiaomiVoiceBridgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        if user_input is None:
            current = dict(DEFAULT_CONFIG)
            return self.async_show_form(step_id="user", data_schema=_schema(self.hass, current))
        return self.async_create_entry(title="Xiaomi Voice Bridge 语音点歌", data=user_input)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return XiaomiVoiceBridgeOptionsFlow()


class XiaomiVoiceBridgeOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is None:
            current = {**DEFAULT_CONFIG, **self.config_entry.data, **self.config_entry.options}
            return self.async_show_form(step_id="init", data_schema=_schema(self.hass, current))
        return self.async_create_entry(title="", data=user_input)
