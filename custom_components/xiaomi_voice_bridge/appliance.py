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

配置以 ``appliance_devices``（JSON 文本，1.9.0 起）为准，**一台设备一条**：
    {"device_id":"<HA device id>", "name":"主卧洗衣机", "area":"主卧",
     "kind":"washer", "entities":["switch.x","sensor.y"],
     "aliases":"洗衣机,洗衣服",
     "config":"{\\"programs\\":[...],\\"default_program\\":\\"water_mixed_wash\\",\\"washer_device_id\\":\\"10995\\"}"}
其中 ``config`` 是 JSON 字符串（详情页高级配置框），洗衣机用它存多模式清单、
默认程序与 midea device id。运行时 ``index()`` 把每台设备展开成扁平匹配条目，
``program`` / ``washer_device_id`` 从 config 里取，供 ``_control_washer`` 复用。

1.8.x 的扁平 ``appliance_index`` 仍可读取（兼容层）：新键不存在或为空时回落，
老用户不升级配置也不失效。两者都没有时本模块等同于未启用。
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


def _load_json(raw, label):
    """解析一个 JSON 文本（或已解析对象），坏数据返回 None 并告警。"""
    if not raw:
        return None
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as err:
        _LOGGER.warning("appliance %s 解析失败: %s", label, err)
        return None


def devices(cfg):
    """解析 appliance_devices（JSON 文本或列表）：一台设备一条，坏数据当空。"""
    parsed = _load_json((cfg or {}).get("appliance_devices"), "appliance_devices")
    if not isinstance(parsed, list):
        return []
    return [d for d in parsed if isinstance(d, dict) and d.get("device_id")]


def device_config(device):
    """把设备的高级 config（JSON 字符串）解析成 dict；坏 JSON 返回空 dict。

    这是兼容层的关键：详情页的 JSON 框即使存了坏数据，也不能让运行时崩溃——
    降级成空配置（跟随机器），match/control 照常工作。
    """
    raw = (device or {}).get("config")
    if isinstance(raw, dict):
        return raw
    parsed = _load_json(raw, "device config")
    return parsed if isinstance(parsed, dict) else {}


def expand_devices(device_list):
    """把「设备为中心」条目展开成扁平匹配条目（复用既有 match/control）。

    每台设备的每个 entity 生成一条扁平 item，继承 aliases/kind，并把 config 里的
    ``default_program`` / ``washer_device_id`` 映射到 ``program`` / ``washer_device_id``。
    """
    out = []
    for dev in device_list or []:
        cfg = device_config(dev)
        aliases = dev.get("aliases") or ""
        kind = dev.get("kind") or KIND_GENERIC
        program = str(cfg.get("default_program") or "")
        wdev = str(cfg.get("washer_device_id") or "")
        for eid in (dev.get("entities") or []):
            if not eid:
                continue
            out.append({
                "entity_id": eid,
                "aliases": aliases,
                "kind": kind,
                "program": program,
                "washer_device_id": wdev,
                "device_id": str(dev.get("device_id") or ""),
            })
    return out


def index(cfg):
    """扁平匹配条目：优先新结构 appliance_devices 展开，回落老 appliance_index。

    新结构存在且能解析出至少一台设备时完全接管；否则（老用户未升级、坏数据、
    空清单）回落到 1.8.x 的 appliance_index，保持向后兼容。
    """
    dev_list = devices(cfg)
    if dev_list:
        return expand_devices(dev_list)
    parsed = _load_json((cfg or {}).get("appliance_index"), "appliance_index")
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict) and item.get("entity_id")]


def validate_config(text):
    """校验详情页 JSON 配置框。空串视为合法（空配置）；返回 (ok, 说明)。"""
    if not text or not str(text).strip():
        return True, "空配置"
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as err:
        return False, f"JSON 格式错误: {err}"
    if not isinstance(parsed, dict):
        return False, "顶层必须是 JSON 对象 {...}"
    return True, "OK"


def invert_entities(selected, all_entities):
    """详情页「反选」勾选：返回全集里未被选中的实体（保持全集顺序）。"""
    chosen = {str(e) for e in (selected or [])}
    return [str(e) for e in (all_entities or []) if str(e) not in chosen]


def group_devices(entity_infos):
    """把实体按 HA device 聚合（config_flow 侧已解析好名字/区域），纯函数。

    ``entity_infos``: [{entity_id, device_id, name, area}, ...]；device_id 为空的
    实体按 ``__domain__<domain>`` 归到「未分组」。返回按 device_id 排序的列表，
    每项 {device_id, name, area, entities:[entity_id,...]}。
    """
    groups = {}
    for info in entity_infos or []:
        eid = str((info or {}).get("entity_id") or "").strip()
        if not eid:
            continue
        did = str((info or {}).get("device_id") or "").strip()
        if not did:
            did = "__domain__" + eid.split(".", 1)[0]
        g = groups.setdefault(did, {
            "device_id": did,
            "name": str((info or {}).get("name") or did),
            "area": str((info or {}).get("area") or ""),
            "entities": [],
        })
        if eid not in g["entities"]:
            g["entities"].append(eid)
    return [groups[k] for k in sorted(groups)]


def build_devices(selected_ids, groups, existing):
    """家电主表提交：把勾选的设备打包成 appliance_devices 列表（纯函数）。

    - 勾选一台设备 → 默认纳入它下面**所有实体**（新设备）；
    - 已在 existing 里的设备保留其 entities/aliases/kind/config（用户改过的不丢）；
    - 勾选一台此前无实体的设备也照建条目，用户进详情页再挑实体。
    ``groups``: group_devices() 的结果（dict 或按 device_id 索引均可）。
    ``existing``: 旧的 appliance_devices 列表。
    """
    group_map = {str(g.get("device_id")): g for g in (groups or [])}
    old_map = {str(d.get("device_id")): d for d in (existing or []) if isinstance(d, dict)}
    out = []
    for raw in selected_ids or []:
        did = str(raw)
        grp = group_map.get(did, {})
        if did in old_map:
            entry = dict(old_map[did])
            # 名字/区域以 registry 为准刷新，实体/别名/类型/配置保留用户选择。
            if grp.get("name"):
                entry["name"] = grp["name"]
            entry["area"] = grp.get("area", entry.get("area", ""))
            entry.setdefault("entities", [])
        else:
            entry = {
                "device_id": did,
                "name": grp.get("name") or did,
                "area": grp.get("area") or "",
                "kind": KIND_GENERIC,
                "entities": list(grp.get("entities") or []),
                "aliases": "",
                "config": "",
            }
        out.append(entry)
    return out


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
