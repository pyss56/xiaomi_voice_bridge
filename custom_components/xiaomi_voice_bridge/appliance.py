"""通用家电控制（1.8.0）。

音桥默认对家电语音闭嘴，交给小爱原生或 HA 自动化处理。打开总开关
``appliance_enabled`` 后，按 ``appliance_mode`` 决定：

- ``passthrough``（放行，默认）：勾选实体命中仍闭嘴——等价于一份精确的白名单，
  未勾选的家电词落回黑名单闭嘴或 LLM，不会误控。
- ``takeover``（接管）：音桥解析「实体 + 动作」直接调用 HA 服务，并尽量用 TTS
  抢占小爱。因为音桥靠轮询（约 2 秒）拿指令，小爱对开/关是即时执行的，抢在
  后面可能造成双重执行——所以这里只用幂等的 turn_on / turn_off，绝不用 toggle。

洗衣机在 HA 里没有标准实体（midea 只暴露 power / start 两个 switch），作为
勾选列表里的特殊成员：高级设置里把实体标记为「洗衣机」并选程序，接管时复用
washer.py 的 washing_data 逻辑（HA 现有集成做不到的程序选择）。

配置以 ``appliance_index``（JSON 文本）为准，每项形如：
    {"entity_id": "climate.living_room", "aliases": "客厅空调,空调",
     "kind": "generic", "program": "", "washer_device_id": ""}
由 config_flow 生成；记忆旧配置或单测里没有这个键时，本模块等同于未启用。
"""
from __future__ import annotations

import json
import logging

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"
SERVICE_APPLIANCE_CONTROL = "appliance_control"

MODE_PASSTHROUGH = "passthrough"
MODE_TAKEOVER = "takeover"
MODES = (MODE_PASSTHROUGH, MODE_TAKEOVER)

KIND_GENERIC = "generic"
KIND_WASHER = "washer"

# 动作词。顺序要紧：先长词后短词，"关闭" 要先于 "关" 命中。
_TURN_OFF_WORDS = ("关闭", "关掉", "关上", "断电", "停掉", "关")
_TURN_ON_WORDS = ("打开", "开启", "启动", "通电", "开")

APPLIANCE_CONTROL_SCHEMA = vol.Schema({
    vol.Required("entity_id"): cv.string,
    vol.Required("action"): vol.In(("turn_on", "turn_off")),
    vol.Optional("dry_run", default=False): cv.boolean,
})


def enabled(cfg):
    """总开关。默认关闭：不装/不配音桥时家电完全不受影响。"""
    return bool((cfg or {}).get("appliance_enabled", False))


def mode(cfg):
    mode_value = str((cfg or {}).get("appliance_mode") or MODE_PASSTHROUGH).lower()
    return mode_value if mode_value in MODES else MODE_PASSTHROUGH


def index(cfg):
    """解析 appliance_index（JSON 文本或列表），坏数据返回空列表。"""
    raw = (cfg or {}).get("appliance_index")
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as err:
        _LOGGER.warning("appliance_index 解析失败: %s", err)
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict) and item.get("entity_id")]


def _aliases(item):
    """语音别名：显式配置的逗号分隔词表。单字别名（如「灯」）极易误伤，过滤掉。"""
    raw = item.get("aliases") or ""
    words = [w.strip() for w in str(raw).replace("，", ",").split(",")]
    return [w for w in words if len(w) >= 2]


def parse_action(command):
    """从语音里解析开/关动作；无法判断返回 None（不接管）。"""
    cmd = (command or "").strip()
    if not cmd:
        return None
    for word in _TURN_OFF_WORDS:
        if word in cmd:
            return "turn_off"
    for word in _TURN_ON_WORDS:
        if word in cmd:
            return "turn_on"
    return None


def match(command, cfg):
    """语音命中勾选实体且有明确动作 -> 返回 {entity_id, action, item}；否则 None。"""
    if not enabled(cfg):
        return None
    cmd = (command or "").strip()
    if not cmd:
        return None
    action = parse_action(cmd)
    if not action:
        return None
    for item in index(cfg):
        for alias in _aliases(item):
            if alias in cmd:
                return {"entity_id": item["entity_id"], "action": action, "item": item,
                        "alias": alias}
    return None


def is_appliance_utterance(command, cfg):
    """命中勾选实体的语音（不要求有动作）——用于放行模式下让音桥闭嘴。"""
    if not enabled(cfg):
        return False
    cmd = (command or "").strip()
    return any(alias in cmd for item in index(cfg) for alias in _aliases(item))


async def _control_washer(hass, action, item):
    """洗衣机：程序选择走 washer.py 的 washing_data（HA 集成做不到）。"""
    if action == "turn_off":
        # midea 的 start 是布尔量；关 = 暂停当前程序。没有标准 stop 服务，
        # 直接对 power switch 下发 turn_off，避免误触发一次新的洗涤。
        eid = str(item.get("entity_id") or "")
        if eid:
            await hass.services.async_call("homeassistant", "turn_off",
                                           {"entity_id": eid}, blocking=True)
            return {"ok": True, "entity_id": eid, "action": "turn_off", "via": "washer_power"}
        return {"ok": False, "error": "no_washer_entity"}
    data = {"program": str(item.get("program") or "")}
    raw_id = str(item.get("washer_device_id") or "").strip()
    if raw_id:
        try:
            data["device_id"] = int(raw_id)
        except ValueError:
            pass
    return await hass.services.async_call(
        DOMAIN, "washer_start", data, blocking=True, return_response=True
    )


async def control(hass, hit, dry_run=False):
    """执行一个 match() 的结果。返回 dict 描述动作，异常抛出由调用方处理。"""
    eid = str(hit["entity_id"])
    action = hit["action"]
    item = hit.get("item") or {}
    if str(item.get("kind") or "") == KIND_WASHER:
        if dry_run:
            return {"ok": True, "dry_run": True, "entity_id": eid, "action": action,
                    "via": "washer", "program": str(item.get("program") or "")}
        return await _control_washer(hass, action, item)

    domain = eid.split(".", 1)[0] if "." in eid else "homeassistant"
    service = "turn_on" if action == "turn_on" else "turn_off"
    if dry_run:
        return {"ok": True, "dry_run": True, "entity_id": eid, "action": action,
                "service": f"{domain}.{service}"}
    # 幂等动作：即便小爱已经执行过一次，再下发 turn_on/off 也不会产生副作用。
    await hass.services.async_call(domain, service, {"entity_id": eid}, blocking=True)
    _LOGGER.info("appliance control: %s.%s -> %s", domain, service, eid)
    return {"ok": True, "entity_id": eid, "action": action, "service": f"{domain}.{service}"}


async def _handle_control(hass: HomeAssistant, call: ServiceCall) -> dict:
    data = dict(call.data)
    eid = str(data.get("entity_id") or "").strip()
    action = str(data.get("action") or "").strip()
    if not eid or action not in ("turn_on", "turn_off"):
        raise ValueError("entity_id 与 action（turn_on/turn_off）必填")
    # 服务直调也要过一遍白名单，避免绕过「勾选才能操作」的约束。
    allowed = {str(i.get("entity_id")) for i in index(_config(hass))}
    if eid not in allowed:
        raise ValueError(f"{eid} 不在「允许控制的家电」清单里")
    return await control(hass, {"entity_id": eid, "action": action, "item": {}},
                         dry_run=bool(data.get("dry_run")))


def _config(hass):
    from . import site_config
    return site_config.entry(hass)


async def async_setup(hass: HomeAssistant) -> None:
    """注册 appliance_control 服务（幂等）。"""
    if hass.services.has_service(DOMAIN, SERVICE_APPLIANCE_CONTROL):
        return

    async def _handle(call: ServiceCall) -> dict:
        return await _handle_control(hass, call)

    hass.services.async_register(
        DOMAIN, SERVICE_APPLIANCE_CONTROL, _handle,
        schema=APPLIANCE_CONTROL_SCHEMA, supports_response=SupportsResponse.OPTIONAL,
    )
