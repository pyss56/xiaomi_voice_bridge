"""Midea washer: choose a washing program, then start it.

Why this module exists
----------------------
The official ``midea`` integration only exposes two switches for DB (washer /
washer-dryer) appliances: ``power`` and ``start``. There is no program select,
no temperature number, and ``midealocal`` rejects non-boolean writes.

But ``MessageStart`` does not send a bare "press start" command: it carries a
13-byte ``washing_data`` block, and ``_build_washing_data()`` fills it from the
device object's *cached attributes* at the exact moment ``start`` is set:

    [0]=mode [1]=program [2]=water_level [4]=temperature [5]=spin
    [6]=wash_time [7]=dehydration_time [8]=detergent [9]=softener

so pre-loading those attributes (no await in between) is enough to launch a
specific program. No fork, no monkeypatch, no library change.

Voice contract: an explicit program wins; otherwise the helper
``input_select.washer_default_program`` decides; if that is set to "跟随机器"
the cached settings are left untouched and the machine keeps whatever the panel
last used.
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
SERVICE_WASHER_START = "washer_start"

# midealocal device_id 与默认程序 helper 属于站点私有信息，由
# site_config.washer(hass) 提供（「洗衣机」条目优先，其次本机 local_site.py）。
# 两者都没有时 async_setup 不注册服务。

# Helper states that mean "do not override anything".
_FOLLOW_MACHINE = {"跟随机器", "跟随", "follow", "", "unknown", "unavailable", "none"}

# Spoken Chinese -> midealocal program key (see midealocal/devices/db/_program).
# 2026-12-31 按面板逐模式实测（决策文档 §26）：这台机器的 16 个程序与
# midealocal 枚举的对应关系和直觉不一致（如 棉麻=new_water_cotton、
# 衬衫=fast_wash_60、桶自洁=ssp），勿凭枚举名猜。
PROGRAM_ALIASES = {
    "混合洗": "water_mixed_wash",
    "混合": "water_mixed_wash",
    "日常洗": "water_mixed_wash",
    "棉麻": "new_water_cotton",
    "棉织物": "new_water_cotton",
    "衬衫": "fast_wash_60",
    "婴儿服": "water_cotton",
    "婴儿": "water_cotton",
    "智能洗": "water_intelligent",
    "智能": "water_intelligent",
    "浸泡洗": "water_steep",
    "浸泡": "water_steep",
    "节能": "water_eco",
    "桶自洁": "ssp",
    "筒自洁": "ssp",
    "单脱水": "single_dehytration",
    "漂洗脱水": "rinsing_dehydration",
    "漂洗+脱水": "rinsing_dehydration",
    "漂洗和脱水": "rinsing_dehydration",
    "漂脱": "rinsing_dehydration",
    "活性酶": "enzyme",
    "酵素": "enzyme",
    "大件": "big",
    "床品": "big",
    "羊毛": "wool",
    "羽绒服": "down_jacket",
    "速洗30分": "fast_wash_30",
    "速洗30": "fast_wash_30",
    "快洗30分": "fast_wash_30",
    "快洗30": "fast_wash_30",
    "快洗15分": "fast_wash",
    "速洗15分": "fast_wash",
    "快洗15": "fast_wash",
    "速洗15": "fast_wash",
    "快洗": "fast_wash",
}
_PROGRAM_KEYS = set(PROGRAM_ALIASES.values())

# 规范程序清单：key -> 中文名（面板显示名）。config_flow 直接读它生成选项，
# 避免 YAML/自动化/界面各抄一份。
PROGRAM_CHOICES = {
    "water_mixed_wash": "混合洗",
    "new_water_cotton": "棉麻",
    "fast_wash_60": "衬衫",
    "water_cotton": "婴儿服",
    "water_intelligent": "智能洗",
    "water_steep": "浸泡洗",
    "water_eco": "节能",
    "ssp": "桶自洁",
    "single_dehytration": "单脱水",
    "rinsing_dehydration": "漂洗+脱水",
    "enzyme": "活性酶",
    "big": "大件",
    "wool": "羊毛",
    "down_jacket": "羽绒服",
    "fast_wash_30": "速洗30分",
    "fast_wash": "快洗15分",
}

_TEMPERATURES = {"0", "20", "30", "40", "60", "70", "95", "default"}
_SPINS = {"0", "400", "600", "800", "1000", "1200", "1400", "1600", "default"}
_WATER_LEVELS = {"low", "mid", "high", "auto", "default"}

WASHER_START_SCHEMA = vol.Schema(
    {
        vol.Optional("program"): cv.string,
        vol.Optional("temperature"): cv.string,
        vol.Optional("spin"): cv.string,
        vol.Optional("water_level"): cv.string,
        vol.Optional("dry_run", default=False): cv.boolean,
        vol.Optional("force", default=False): cv.boolean,
        vol.Optional("power_delay", default=1.0): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=60)
        ),
        vol.Optional("device_id"): vol.Coerce(int),
    }
)


def _find_device(hass: HomeAssistant, device_id: int | None = None):
    """Return the midealocal washer object (DB model), or None.

    DB devices are the only ones implementing ``_build_washing_data``; use that
    as the type probe instead of importing midealocal's DeviceType enum, which
    would break whenever the library is upgraded.
    """
    fallback = None
    for entry in hass.config_entries.async_entries("midea"):
        device = getattr(entry, "runtime_data", None)
        if device is None or not hasattr(device, "_build_washing_data"):
            continue
        if device_id is not None and getattr(device, "device_id", None) == device_id:
            return device
        if fallback is None:
            fallback = device
    return fallback


def _program_key(value: str | None) -> str | None:
    """Map a spoken Chinese program name or a raw key to a midealocal key."""
    raw = (value or "").strip()
    if not raw:
        return None
    if raw in PROGRAM_ALIASES:
        return PROGRAM_ALIASES[raw]
    low = raw.lower().replace(" ", "_")
    if low in _PROGRAM_KEYS:
        return low
    raise HomeAssistantError(f"不认识的洗衣程序：{value}")


def _normalize(raw: str | None, allowed: set[str], numeric_alias: dict[str, str],
               name: str) -> str | None:
    """Normalize a user value ("30℃" / "800转" / "自动") to a protocol value."""
    if not raw:
        return None
    v = raw.strip().replace("℃", "").replace("°C", "").replace("度", "")
    v = v.replace("转/分", "").replace("转", "").replace(" ", "")
    if v in numeric_alias:
        return numeric_alias[v]
    if v in allowed:
        return v
    raise HomeAssistantError(f"{name}不支持：{raw}")


def _overrides(data: dict) -> dict:
    """Build the attribute overrides for this call (empty = keep machine's)."""
    out: dict[str, str] = {}
    program = _program_key(data.get("program"))
    if program:
        out["program"] = program
    temp = _normalize(
        data.get("temperature"), _TEMPERATURES,
        {"冷水": "0", "常温": "0", "默认": "default", "自动": "default"}, "水温",
    )
    if temp:
        out["temperature"] = temp
    spin = _normalize(
        data.get("spin"), _SPINS,
        {"不脱水": "0", "默认": "default", "自动": "default"}, "脱水转速",
    )
    if spin:
        out["dehydration_speed"] = spin
    level = _normalize(
        data.get("water_level"), _WATER_LEVELS,
        {"低": "low", "中": "mid", "高": "high", "自动": "auto", "默认": "default"},
        "水位",
    )
    if level:
        out["water_level"] = level
    return out


# 关于「称重」：这台机器的 progress 在上电后立刻变成 weight，并且会一直保持
# 到进水/洗涤开始（start 后约 100 秒才变成 wash）。它并不是一个「称重结束再
# 按启动」的前置阶段。历史成功记录（12-21 ~ 12-30 共 20+ 次）都是开机后
# 1~5 秒内下发 start（此时 progress 仍是 weight）并被机器接受；相反 12-31
# 05:50 旧代码等 30 秒超时后才下发，机器已经临近待机超时，start 被丢弃并沿用
# 记忆里的标准洗。所以这里只等机器确认上电（轮询 power/status），立即下发
# start，绝不能等 progress 离开 weight。称重本身由机器控制；若衣物超重或门
# 未关，机器会拒绝启动/报故障（status=fault），协议里没有称重数值或超重字段。
READY_TIMEOUT = 8.0
READY_POLL_INTERVAL = 0.2
# 机器处于这些状态说明已经在洗（或暂停在洗），不能再下发 start。
_RUNNING_STATUS = {"start", "pause"}


async def _wait_until_ready(
    device, min_delay: float, timeout: float | None = None
) -> tuple[str, str]:
    """Wait for power-on acknowledgement, then return (status, progress).

    Polls the attributes pushed by midealocal instead of sleeping a fixed
    time. Returns as soon as the machine is powered and idle/standby, or as
    soon as it is already running (caller decides how to handle). Raises on
    fault state or when the machine never acknowledges power-on.
    """
    if timeout is None:
        timeout = READY_TIMEOUT
    loop = asyncio.get_running_loop()
    began = loop.time()
    if min_delay > 0:
        await asyncio.sleep(min_delay)
    last_status = ""
    last_progress = ""
    while True:
        last_status = str(device.get_attribute("status") or "")
        last_progress = str(device.get_attribute("progress") or "")
        powered = bool(device.get_attribute("power"))
        if last_status == "fault":
            raise HomeAssistantError(
                "洗衣机报故障（衣物超重/偏载、门未关等都可能触发），请处理后重试"
            )
        if last_status in _RUNNING_STATUS:
            return last_status, last_progress
        if powered and last_status == "delay":
            raise HomeAssistantError("洗衣机处于预约延时状态，请先取消预约再启动")
        if powered and last_status in ("standby", "idle"):
            return last_status, last_progress
        if loop.time() - began >= timeout:
            raise HomeAssistantError(
                "洗衣机开机后 %.0fs 内未确认就绪（status=%s），已取消启动"
                % (timeout, last_status or "unknown")
            )
        await asyncio.sleep(READY_POLL_INTERVAL)


def _build_payload(device, overrides: dict) -> bytes:
    """Build the washing_data bytes for these overrides without touching state."""
    snapshot = dict(device._attributes)  # noqa: SLF001 - read-only probe
    try:
        device._attributes.update(overrides)  # noqa: SLF001
        return bytes(device._build_washing_data())
    finally:
        device._attributes.clear()  # noqa: SLF001
        device._attributes.update(snapshot)  # noqa: SLF001


async def _handle_washer_start(hass: HomeAssistant, call: ServiceCall) -> dict:
    data = dict(call.data)
    from . import site_config

    devices = site_config.washer_devices(hass) or []
    wanted_id = data.get("device_id")

    # 没指定 device_id 时用清单里的第一台；指定了自己不在清单里也允许直连，
    # 保证老的自动化（只传 device_id）和临时调用不会被配置挡住。
    if wanted_id is None and devices:
        try:
            wanted_id = int(devices[0]["device_id"])
        except (TypeError, ValueError, KeyError):
            wanted_id = None
    device = _find_device(hass, wanted_id)
    if device is None:
        raise HomeAssistantError("没有找到美的洗衣机设备（midea DB）")

    # 找到这台设备在清单里的那一项，取它单独配的默认程序。
    dev_cfg = {}
    real_id = getattr(device, "device_id", None)
    for item in devices:
        if str(item.get("device_id")) in (str(wanted_id), str(real_id)):
            dev_cfg = item
            break

    overrides = _overrides(data)

    # 没显式传程序时，按优先级兜底：该设备配置的默认程序 -> 老 helper 实体。
    if "program" not in overrides:
        configured = str(dev_cfg.get("program") or "").strip()
        if configured and configured.lower() not in _FOLLOW_MACHINE:
            overrides["program"] = _program_key(configured)
        else:
            site = site_config.washer(hass) or {}
            program_entity = site.get("program_entity") or ""
            if program_entity:
                helper = hass.states.get(program_entity)
                state = (helper.state if helper else "").strip()
                if state and state.lower() not in _FOLLOW_MACHINE:
                    overrides["program"] = _program_key(state)

    if data.get("dry_run"):
        payload = _build_payload(device, overrides)
        _LOGGER.info(
            "washer dry_run: program=%s overrides=%s washing_data=%s",
            overrides.get("program"), overrides, payload.hex(" "),
        )
        return {
            "ok": True,
            "dry_run": True,
            "program": overrides.get("program"),
            "overrides": overrides,
            "washing_data": payload.hex(" "),
            "bytes": list(payload),
        }

    status = str(device.get_attribute("status") or "")
    if status in _RUNNING_STATUS and not data.get("force"):
        raise HomeAssistantError("洗衣机正在运行或暂停中，先停止再重新启动")

    raw_delay = data.get("power_delay", 1.0)
    delay = float(1.0 if raw_delay is None else raw_delay)
    powered_on_here = False
    if not device.get_attribute("power"):
        # Attribute writes must happen AFTER power-on: the machine reports its
        # own settings right after being powered, which would overwrite them.
        device.set_attribute(attr="power", value=True)
        powered_on_here = True
        _LOGGER.info(
            "washer power on sent, waiting for ack (min %.1fs)", delay
        )
        wait_delay = delay
    else:
        wait_delay = 0.0
    try:
        status, ready_progress = await _wait_until_ready(device, min_delay=wait_delay)
    except HomeAssistantError:
        if powered_on_here:
            try:
                device.set_attribute(attr="power", value=False)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("washer abort power-off failed: %s", err)
        raise
    _LOGGER.info(
        "washer ready: status=%s progress=%s", status, ready_progress,
    )

    # 等待开机确认期间可能被别的自动化/面板启动，再查一次，避免叠加洗涤。
    if status in _RUNNING_STATUS and not data.get("force"):
        raise HomeAssistantError(
            "洗衣机已在运行（等待开机确认期间被启动），未重复下发"
        )

    # No await between these two lines: the start message snapshots the
    # attributes synchronously, and a status push could otherwise land in
    # between and restore the machine's old values.
    device._attributes.update(overrides)  # noqa: SLF001
    device.set_attribute(attr="start", value=True)

    _LOGGER.info(
        "washer started: program=%s overrides=%s (status before start=%s, progress=%s)",
        overrides.get("program"), overrides, status, ready_progress,
    )
    return {
        "ok": True,
        "started": True,
        "program": overrides.get("program"),
        "overrides": overrides,
    }


async def async_setup(hass: HomeAssistant) -> None:
    """Register the washer_start service (idempotent)."""
    if hass.services.has_service(DOMAIN, SERVICE_WASHER_START):
        return

    async def _handle(call: ServiceCall) -> dict:
        return await _handle_washer_start(hass, call)

    hass.services.async_register(
        DOMAIN,
        SERVICE_WASHER_START,
        _handle,
        schema=WASHER_START_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
