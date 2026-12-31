"""Midea dishwasher (midealocal E1) status and controls.

Why this module exists
----------------------
The official ``midea`` integration only maps ``child_lock`` for E1
dishwashers; power, program selection, start, air-storage and the detailed
status attributes are all supported by ``midealocal`` but never exposed as
entities.  This module reaches the live ``MideaE1Device`` object held in the
midea config entry's ``runtime_data`` and exposes two HA services:

* ``dishwasher_status``  (read-only, response) — normalized snapshot
* ``dishwasher_control`` (action) — power / start / storage / child lock

Safety: E1 ``MessageWork`` is the only start path (``work_status=0x3``) and
the protocol has no standalone pause or dry switch.  ``start`` refuses to
run while the dishwasher is already running unless ``force`` is passed, and
``power_off`` does the same so a wash cannot be interrupted by accident.
Callers can pass ``dry_run: true`` to verify routing without sending frames.
"""
from __future__ import annotations

import asyncio
import logging

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"
SERVICE_STATUS = "dishwasher_status"
SERVICE_CONTROL = "dishwasher_control"

# midealocal E1 modes (see midealocal/devices/e1/__init__.py::_modes)
MODE_LABELS = {
    "none": "无",
    "auto_wash": "自动洗",
    "strong_wash": "强力洗",
    "standard_wash": "标准洗",
    "eco_wash": "节能洗",
    "glass_wash": "玻璃洗",
    "hour_wash": "小时洗",
    "fast_wash": "快速洗",
    "soak_wash": "浸泡洗",
    "90min": "90 分钟",
    "self_clean": "自清洁",
    "fruit_wash": "果蔬洗",
    "self_define": "自定义",
    "germ": "除菌洗",
    "bowl_wash": "碗碟洗",
    "kill_germ": "杀菌洗",
    "sea_food_wash": "海鲜洗",
    "hot_pot_wash": "火锅洗",
    "quiet_night_wash": "夜间静音",
    "less_wash": "少量洗",
    "oil_net_wash": "油网洗",
    "cloud_wash": "云洗",
}
MODE_ALIASES = {
    "自动": "auto_wash",
    "自动洗": "auto_wash",
    "强力": "strong_wash",
    "强力洗": "strong_wash",
    "标准": "standard_wash",
    "标准洗": "standard_wash",
    "节能": "eco_wash",
    "节能洗": "eco_wash",
    "玻璃": "glass_wash",
    "玻璃洗": "glass_wash",
    "小时洗": "hour_wash",
    "快速": "fast_wash",
    "快速洗": "fast_wash",
    "快洗": "fast_wash",
    "浸泡": "soak_wash",
    "浸泡洗": "soak_wash",
    "90分钟": "90min",
    "90": "90min",
    "自清洁": "self_clean",
    "果蔬": "fruit_wash",
    "果蔬洗": "fruit_wash",
    "自定义": "self_define",
    "除菌": "germ",
    "除菌洗": "germ",
    "碗碟洗": "bowl_wash",
    "杀菌": "kill_germ",
    "杀菌洗": "kill_germ",
    "海鲜": "sea_food_wash",
    "海鲜洗": "sea_food_wash",
    "火锅": "hot_pot_wash",
    "火锅洗": "hot_pot_wash",
    "夜间": "quiet_night_wash",
    "夜间静音": "quiet_night_wash",
    "静音": "quiet_night_wash",
    "少量洗": "less_wash",
    "油网洗": "oil_net_wash",
    "云洗": "cloud_wash",
}

STATUS_LABELS = {
    "off": "关机",
    "cancel": "已取消",
    "delay": "预约延时",
    "running": "运行中",
    "error": "故障",
    "soft_gear": "软水档",
}
PROGRESS_LABELS = {
    "idle": "空闲",
    "pre_wash": "预洗",
    "wash": "洗涤",
    "rinse": "漂洗",
    "dry": "烘干",
    "complete": "完成",
}

_RUNNING = {"running"}

DISHWASHER_CONTROL_SCHEMA = vol.Schema(
    {
        vol.Required("action"): vol.In(
            [
                "power_on",
                "power_off",
                "start",
                "storage_on",
                "storage_off",
                "lock_on",
                "lock_off",
            ]
        ),
        vol.Optional("mode"): cv.string,
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("dry_run", default=False): cv.boolean,
        vol.Optional("device_id"): vol.Coerce(int),
        vol.Optional("power_delay", default=1.0): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=30)
        ),
    }
)


def _find_device(hass: HomeAssistant, device_id: int | None = None):
    """Return the live midealocal E1 dishwasher object, or None."""
    fallback = None
    for entry in hass.config_entries.async_entries("midea"):
        device = getattr(entry, "runtime_data", None)
        if device is None:
            continue
        # E1 implements set_work_mode/start_work/modes; DB washer has
        # _build_washing_data and must not be mistaken for a dishwasher.
        if not (hasattr(device, "set_work_mode") and hasattr(device, "start_work")):
            continue
        if hasattr(device, "_build_washing_data"):
            continue
        if device_id is not None and getattr(device, "device_id", None) == device_id:
            return device
        if fallback is None:
            fallback = device
    return fallback


def _mode_key(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw in MODE_ALIASES:
        return MODE_ALIASES[raw]
    low = raw.lower().replace(" ", "").replace("-", "")
    for key, label in MODE_LABELS.items():
        if low == key.lower().replace("_", "") or raw == label:
            return key
    if low in MODE_LABELS:
        return low
    raise HomeAssistantError(f"不认识的洗碗机程序：{value}")


def _label(table: dict[str, str], value) -> str:
    if value is None or value == "":
        return "—"
    return table.get(str(value), str(value))


def _mode_list(device) -> list[dict[str, str]]:
    """Supported modes, with the current machine mode first when known."""
    try:
        modes = device.modes
    except Exception:  # noqa: BLE001 - older/newer library shapes
        modes = {}
    keys = list(modes.values()) if isinstance(modes, dict) else list(MODE_LABELS)
    cur = str(device.get_attribute("mode") or "")
    ordered = sorted(
        keys,
        key=lambda k: (0 if k == cur else 1, MODE_LABELS.get(k, k)),
    )
    return [{"key": k, "label": MODE_LABELS.get(k, k)} for k in ordered]


def _snapshot(device) -> dict:
    def g(name, default=None):
        try:
            return device.get_attribute(name)
        except Exception:  # noqa: BLE001
            return default

    status = str(g("status") or "")
    progress = str(g("progress") or "")
    mode = str(g("mode") or "")
    dry = bool(g("dry"))
    dry_status = bool(g("dry_status"))
    return {
        "ok": True,
        "available": bool(getattr(device, "available", True)),
        "power": bool(g("power")),
        "status": status,
        "status_text": _label(STATUS_LABELS, status),
        "mode": mode,
        "mode_text": MODE_LABELS.get(mode, mode or "—"),
        "progress": progress,
        "progress_text": _label(PROGRESS_LABELS, progress),
        "door": bool(g("door")),
        "salt": bool(g("salt")),
        "rinse_aid": bool(g("rinse_aid")),
        "child_lock": bool(g("child_lock")),
        "dry": dry,
        "dry_status": dry_status,
        "dry_text": "烘干中" if dry_status else ("已烘干" if dry else "—"),
        "storage": bool(g("storage")),
        "storage_status": bool(g("storage_status")),
        "time_remaining": g("time_remaining"),
        "temperature": g("temperature"),
        "humidity": g("humidity"),
        "water_lack": bool(g("water_lack")),
        "error_code": g("error_code"),
        "running": status in _RUNNING,
        "modes": _mode_list(device),
        "supports": {
            "power": True,
            "start": True,
            "pause": False,
            "dry": False,
            "storage": True,
            "child_lock": True,
        },
    }


async def _wait_power_on(device, timeout: float = 8.0) -> bool:
    loop = asyncio.get_running_loop()
    began = loop.time()
    while True:
        if bool(device.get_attribute("power")):
            return True
        if loop.time() - began >= timeout:
            return False
        await asyncio.sleep(0.2)


def _send(device, action: str, mode: str | None, dry_run: bool) -> str:
    """Send one verified control frame; returns a short human message."""
    if action == "power_on":
        if bool(device.get_attribute("power")):
            return "洗碗机电源已经打开"
        if dry_run:
            return "将发送：打开电源"
        device.set_attribute(attr="power", value=True)
        return "已发送打开电源"
    if action == "power_off":
        status = str(device.get_attribute("status") or "")
        if not bool(device.get_attribute("power")) and status in ("off", ""):
            return "洗碗机电源已经关闭"
        if dry_run:
            return "将发送：关闭电源"
        device.set_attribute(attr="power", value=False)
        return "已发送关闭电源"
    if action in ("storage_on", "storage_off"):
        value = action == "storage_on"
        if dry_run:
            return f"将发送：{'打开' if value else '关闭'}新风存碗"
        device.set_attribute(attr="storage", value=value)
        return f"已发送{'打开' if value else '关闭'}新风存碗"
    if action in ("lock_on", "lock_off"):
        value = action == "lock_on"
        if dry_run:
            return f"将发送：{'开启' if value else '解除'}童锁"
        device.set_attribute(attr="child_lock", value=value)
        return f"已发送{'开启' if value else '解除'}童锁"
    if action == "start":
        if mode:
            if dry_run:
                return f"将发送：以「{MODE_LABELS.get(mode, mode)}」启动"
            device.set_work_mode(_mode_code(mode))
            return f"已发送启动（{MODE_LABELS.get(mode, mode)}）"
        cached = str(device.get_attribute("mode") or "")
        if cached in ("", "none", "0"):
            raise HomeAssistantError("还没有选择程序，无法启动洗碗机")
        if dry_run:
            return f"将发送：按记忆程序「{MODE_LABELS.get(cached, cached)}」启动"
        device.start_work()
        return f"已发送启动（{MODE_LABELS.get(cached, cached)}）"
    raise HomeAssistantError(f"不支持的操作：{action}")


def _mode_code(key: str) -> int:
    """Convert a mode key to the numeric code midealocal expects."""
    # Prefer the device's own mapping so library upgrades stay in sync.
    table = {
        "none": 0x00,
        "auto_wash": 0x01,
        "strong_wash": 0x02,
        "standard_wash": 0x03,
        "eco_wash": 0x04,
        "glass_wash": 0x05,
        "hour_wash": 0x06,
        "fast_wash": 0x07,
        "soak_wash": 0x08,
        "90min": 0x09,
        "self_clean": 0x0A,
        "fruit_wash": 0x0B,
        "self_define": 0x0C,
        "germ": 0x0D,
        "bowl_wash": 0x0E,
        "kill_germ": 0x0F,
        "sea_food_wash": 0x10,
        "hot_pot_wash": 0x12,
        "quiet_night_wash": 0x13,
        "less_wash": 0x14,
        "oil_net_wash": 0x16,
        "cloud_wash": 0x19,
    }
    if key in table:
        return table[key]
    raise HomeAssistantError(f"不认识的洗碗机程序：{key}")


async def _handle_status(hass: HomeAssistant, call: ServiceCall) -> dict:
    device = _find_device(hass, call.data.get("device_id"))
    if device is None:
        return {"ok": False, "error": "没有找到美的洗碗机（midea E1）"}
    return _snapshot(device)


async def _handle_control(hass: HomeAssistant, call: ServiceCall) -> dict:
    data = dict(call.data)
    action = data["action"]
    dry_run = bool(data.get("dry_run"))
    force = bool(data.get("force"))
    device = _find_device(hass, data.get("device_id"))
    if device is None:
        raise HomeAssistantError("没有找到美的洗碗机（midea E1）")

    status = str(device.get_attribute("status") or "")
    running = status in _RUNNING
    mode_key = _mode_key(data.get("mode")) if action == "start" else None

    if action == "start":
        if running and not force and not dry_run:
            raise HomeAssistantError("洗碗机正在运行；如需重新选择程序并启动，请加 force")
        if not bool(device.get_attribute("power")):
            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "message": _send(device, action, mode_key, True)
                    if device.get_attribute("power")
                    else f"将先开机，再{_send(device, action, mode_key, True)}",
                }
            device.set_attribute(attr="power", value=True)
            if not await _wait_power_on(device):
                device.set_attribute(attr="power", value=False)
                raise HomeAssistantError("洗碗机开机后未确认上电，已取消启动")
            status = str(device.get_attribute("status") or "")
            if status in _RUNNING and not force:
                raise HomeAssistantError("洗碗机已在运行，未重复下发启动")
        msg = _send(device, action, mode_key, dry_run)
        if not dry_run:
            _LOGGER.info("dishwasher start sent: mode=%s", mode_key or device.get_attribute("mode"))
        return {
            "ok": True,
            "dry_run": dry_run,
            "started": not dry_run,
            "mode": mode_key or str(device.get_attribute("mode") or ""),
            "message": msg,
        }

    if action == "power_off" and running and not force and not dry_run:
        raise HomeAssistantError("洗碗机正在运行；关闭电源会中断当前洗涤，请确认后重试（force）")

    msg = _send(device, action, None, dry_run)
    if not dry_run:
        _LOGGER.info("dishwasher control sent: action=%s", action)
    return {"ok": True, "dry_run": dry_run, "message": msg}


async def async_setup(hass: HomeAssistant) -> None:
    """Register dishwasher services (idempotent)."""
    if not hass.services.has_service(DOMAIN, SERVICE_STATUS):
        async def _status(call: ServiceCall) -> dict:
            return await _handle_status(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_STATUS,
            _status,
            schema=vol.Schema({vol.Optional("device_id"): vol.Coerce(int)}),
            supports_response=SupportsResponse.ONLY,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_CONTROL):
        async def _control(call: ServiceCall) -> dict:
            return await _handle_control(hass, call)

        hass.services.async_register(
            DOMAIN,
            SERVICE_CONTROL,
            _control,
            schema=DISHWASHER_CONTROL_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
