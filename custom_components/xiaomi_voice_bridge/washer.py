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
PROGRAM_ALIASES = {
    "标准洗": "standard",
    "标准": "standard",
    "快洗30": "fast_wash_30",
    "快洗": "fast_wash",
    "混合洗": "water_mixed_wash",
    "日常洗": "water_mixed_wash",
    "混合": "water_mixed_wash",
    "棉麻": "cotton",
    "棉织物": "cotton",
    "羊毛": "wool",
    "大件": "big",
    "床品": "big",
    "羽绒服": "down_jacket",
    "除螨": "remove_mite_wash",
    "空气洗": "air_wash",
    "单脱水": "single_dehytration",
    "漂洗脱水": "rinsing_dehydration",
    "夜间洗": "night_fresh_wash",
    "丝绸": "silk",
    "牛仔": "jean",
    "运动服": "sport_clothes",
    "婴儿": "baby_clothes",
    "强力": "intelligent",
    "桶自洁": "self_wash_5",
}
_PROGRAM_KEYS = set(PROGRAM_ALIASES.values())

# 规范程序清单：key -> 中文名。这是「下拉里有哪些程序」的单一来源，
# config_flow 直接读它生成选项，避免 YAML/自动化/界面各抄一份。
PROGRAM_CHOICES = {
    "standard": "标准洗",
    "fast_wash": "快洗",
    "fast_wash_30": "快洗30",
    "water_mixed_wash": "混合洗",
    "cotton": "棉麻",
    "wool": "羊毛",
    "big": "大件",
    "down_jacket": "羽绒服",
    "remove_mite_wash": "除螨",
    "air_wash": "空气洗",
    "single_dehytration": "单脱水",
    "rinsing_dehydration": "漂洗脱水",
    "night_fresh_wash": "夜间洗",
    "silk": "丝绸",
    "jean": "牛仔",
    "sport_clothes": "运动服",
    "baby_clothes": "婴儿",
    "intelligent": "强力",
    "self_wash_5": "桶自洁",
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
        vol.Optional("power_delay", default=5): vol.All(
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


# 机器刚上电/刚被唤醒时会先「称重」（progress=weight）。这段时间里下发的
# start 帧虽然带 program，机器却不采纳，会沿用面板里记忆的程序，于是"桥说
# 混合洗、机器跑棉麻 / 跑超长时间"。人在面板上操作之所以正常，是因为人是等
# 称重结束（滚筒转几下、显示重量）之后才按启动。所以桥必须等称重结束。
_WEIGHING_PROGRESS = {"weight"}
# 称重可能持续数十秒到一两分钟（05:50 实测 30s 时仍为 weight，旧值 30s 超时后
# 仍强行下发 start，机器沿用旧程序跑成「标准洗」）。给足等待时间；若超时仍未
# 离开称重，宁可中止并提示，也不在称重期间下发 start（否则 program 会被丢弃）。
READY_TIMEOUT = 120.0
# 机器处于这些状态说明已经在洗（或暂停在洗），不能再下发 start。
_RUNNING_STATUS = {"start", "pause"}


async def _wait_until_ready(
    device, min_delay: float, timeout: float | None = None
) -> str:
    """Wait until the machine stops weighing, then allow a program to land.

    Returns the last observed ``progress`` (for logging). Bails out early if
    the machine starts running on its own, so the caller can re-check status
    instead of blindly sending start on top of an active cycle.
    """
    if timeout is None:
        timeout = READY_TIMEOUT
    loop = asyncio.get_running_loop()
    began = loop.time()
    if min_delay > 0:
        await asyncio.sleep(min_delay)
    last = ""
    while loop.time() - began < timeout:
        last = str(device.get_attribute("progress") or "")
        status = str(device.get_attribute("status") or "")
        if status in _RUNNING_STATUS:
            return last
        if last not in _WEIGHING_PROGRESS and status in ("standby", "idle"):
            return last
        await asyncio.sleep(0.5)
    return last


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

    raw_delay = data.get("power_delay", 5)
    delay = float(5 if raw_delay is None else raw_delay)
    powered_on_here = False
    if not device.get_attribute("power"):
        # Attribute writes must happen AFTER power-on: the machine reports its
        # own settings right after being powered, which would overwrite them.
        device.set_attribute(attr="power", value=True)
        powered_on_here = True
        # 开机只是第一步；真正能落地程序要等称重结束（见 _wait_until_ready）。
        _LOGGER.info(
            "washer powered on, waiting for weighing to settle (min %.1fs)", delay
        )
        ready_progress = await _wait_until_ready(device, min_delay=delay)
    else:
        # 已经开机，但可能是刚被别的指令唤醒、正在称重，同样要等。
        ready_progress = await _wait_until_ready(
            device, min_delay=min(delay, 2.0)
        )
    _LOGGER.info(
        "washer ready: progress=%s status=%s", ready_progress,
        device.get_attribute("status"),
    )

    # 等待期间可能被别的自动化/面板启动，再查一次，避免叠加成一轮超长洗涤。
    status = str(device.get_attribute("status") or "")
    if status in _RUNNING_STATUS and not data.get("force"):
        raise HomeAssistantError(
            "洗衣机已在运行（等待称重期间被启动），未重复下发"
        )
    # 超时后仍处于称重阶段：此时下发 start 会被机器丢弃 program（沿用机器记忆的
    # 旧程序，如标准洗）。宁可中止也不启动错误程序；若刚才由本服务开机则关电。
    if (ready_progress in _WEIGHING_PROGRESS or status not in ("standby", "idle")) and not data.get("force"):
        if powered_on_here:
            try:
                device.set_attribute(attr="power", value=False)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("washer abort power-off failed: %s", err)
        _LOGGER.warning(
            "washer not ready after %.0fs: progress=%s status=%s; abort start to avoid wrong program",
            READY_TIMEOUT, ready_progress, status,
        )
        raise HomeAssistantError(
            "洗衣机仍在称重/未就绪（progress=%s），已取消启动以免程序被机器忽略，请稍后重试"
            % (ready_progress or "unknown")
        )

    # No await between these two lines: the start message snapshots the
    # attributes synchronously, and a status push could otherwise land in
    # between and restore the machine's old values.
    device._attributes.update(overrides)  # noqa: SLF001
    device.set_attribute(attr="start", value=True)

    _LOGGER.info(
        "washer started: program=%s overrides=%s (status before start=%s)",
        overrides.get("program"), overrides, status,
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
