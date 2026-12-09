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

# midealocal device_id 与默认程序 helper 都是站点私有信息，放在不随仓库发布的
# local_site.py；缺省时按「只认服务参数里的 device_id / program」工作。
try:  # pragma: no cover - deployment-side config
    from .local_site import WASHER as _WASHER_SITE
except ImportError:  # pragma: no cover
    _WASHER_SITE = None

_SITE = _WASHER_SITE or {}
DEFAULT_WASHER_DEVICE_ID = _SITE.get("device_id")
DEFAULT_PROGRAM_ENTITY = _SITE.get("program_entity") or ""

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

    device = _find_device(hass, data.get("device_id"))
    if device is None:
        raise HomeAssistantError("没有找到美的洗衣机设备（midea DB）")

    overrides = _overrides(data)

    # No explicit program -> fall back to the default-program helper (if configured).
    if "program" not in overrides and DEFAULT_PROGRAM_ENTITY:
        helper = hass.states.get(DEFAULT_PROGRAM_ENTITY)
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
    if status == "start" and not data.get("force"):
        raise HomeAssistantError("洗衣机正在运行，先停止再重新启动")

    if not device.get_attribute("power"):
        # Attribute writes must happen AFTER power-on: the machine reports its
        # own settings right after being powered, which would overwrite them.
        device.set_attribute(attr="power", value=True)
        await asyncio.sleep(float(data.get("power_delay") or 5))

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
