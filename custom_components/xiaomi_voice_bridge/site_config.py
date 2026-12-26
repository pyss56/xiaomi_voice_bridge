"""站点配置解析（洗衣机）。

配置来源优先级：
1. 那唯一一个 config entry 的 ``data`` + ``options``（在 HA 界面上配置）；
2. HA 配置目录根的 ``xiaomi_voice_bridge_site.json``——部署侧私有配置，
   不随仓库发布（见 .gitignore）。

1.5.0 起不再一个模块一个条目：所有可选项都是同一个条目里的字段，由显式的
``*_enabled`` 开关决定开不开（键不存在时视为开，兼容 1.5.0 之前的配置）。
两者都没有时返回空配置，调用方据此跳过注册：没有洗衣机就不注册 washer_start。

1.7.0 起摄像头与爱快在场两个可选项已移除：音桥只做「语音点歌 + AI 助手 + 洗衣机」。
旧的 camera_* / presence_* / nvr_* / ikuai_* 键只是留在 options 里的死数据，
不再被读取，也不会注册任何服务或端点。
"""
from __future__ import annotations

import json
import logging

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"


_LOCAL_MODULE = None


def _local():
    """部署侧私有配置（HA 配置目录根下的 ``xiaomi_voice_bridge_site.json``）。

    配置是纯数据，用 JSON 存（不再是可执行的 ``local_site.py``）：目前只有
    洗衣机 device_id / 默认程序这一块还会用到它。放在配置目录根而非组件目录：
    Marketplace / HACS 更新集成时会**整体替换组件目录**，放在里面的私有文件
    会被删掉；配置目录根不受更新影响。
    """
    global _LOCAL_MODULE
    if _LOCAL_MODULE is not None:
        return _LOCAL_MODULE
    import os

    # .../custom_components/xiaomi_voice_bridge/site_config.py -> HA 配置目录
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(root, "xiaomi_voice_bridge_site.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
        if not isinstance(data, dict):
            raise ValueError("top level must be an object")
    except Exception as err:  # noqa: BLE001 - 私有文件坏了不该拖垮集成
        _LOGGER.warning("site_config: 读取 %s 失败: %s", path, err)
        return None
    _LOCAL_MODULE = data
    return _LOCAL_MODULE


def local_config():
    """部署侧私有配置（``xiaomi_voice_bridge_site.json``）的只读副本；缺失或损坏时返回 {}。

    1.10.0 起电视语音投屏的 ``tv_cast_base`` 也放在这里：公网仓库不写内网地址，
    站点在 HA 配置根补一行 ``{"tv_cast_base": "http://<nas>:18098"}`` 即可启用。
    """
    return _local() or {}


def _entry(hass):
    """取那唯一一个条目的配置（data 与 options 合并）。

    先看 hass.data 里已经 setup 过的条目；集成重载或条目尚未 setup 时
    直接查配置条目表——否则「谁先 setup」会决定读到的是配置还是空。
    """
    holder = (getattr(hass, "data", None) or {}).get(DOMAIN) or {}
    cfg = holder.get("config")
    if isinstance(cfg, dict) and cfg:
        return cfg
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except Exception:  # noqa: BLE001 - 单测里可能没有 config_entries
        return cfg if isinstance(cfg, dict) else {}
    for entry in entries:
        data = getattr(entry, "data", None) or {}
        if data.get("_entry_kind", "main") != "main":
            continue
        return {**data, **(getattr(entry, "options", None) or {})}
    return cfg if isinstance(cfg, dict) else {}


def _switched_on(cfg, key):
    """可选项开关：键不存在视为开（1.5.0 之前的配置没有这个键）。"""
    value = (cfg or {}).get(key)
    if value is None:
        return True
    return bool(value)


# ---- 外部数据源（软引用） ----------------------------------------------------
# 凭据类配置不重复维护：LLM 跟随 extended_openai_conversation 时，条目里只记
# 「跟随哪个条目」（存对方的 entry_id），真实端点/密钥仍只存在对方集成里。


def source_entries(hass, domain):
    """列出某个集成已配置的条目，供「数据源」下拉与解析使用。"""
    try:
        entries = hass.config_entries.async_entries(domain)
    except Exception as err:  # noqa: BLE001 - 单测/未初始化时可能没有 config_entries
        _LOGGER.debug("%s: 读取 %s 的条目失败: %s", DOMAIN, domain, err)
        return []
    return list(entries or [])


def source_options(hass, domain, auto_label="自动（第一个）"):
    """「数据源」下拉的选项：空值表示自动，其余是对方条目的 entry_id。"""
    options = [{"value": "", "label": auto_label}]
    for entry in source_entries(hass, domain):
        entry_id = str(getattr(entry, "entry_id", "") or "")
        if not entry_id:
            continue
        options.append({"value": entry_id, "label": str(getattr(entry, "title", "") or entry_id)})
    return options


def source_candidates(hass, domain, wanted=""):
    """按「数据源」选择返回候选条目（调用方按顺序取第一个可用的）。

    - 未选（空值）：返回该集成的全部条目，保持「自动取第一个可用」的旧语义；
    - 选定：只返回那一个。既然人明确指了某个条目，就不该悄悄换成别的；
    - 选定的条目已被删除：退回自动并告警一次——否则用户只会看到功能突然停摆。
    """
    entries = source_entries(hass, domain)
    wanted = str(wanted or "").strip()
    if not wanted:
        return entries
    for entry in entries:
        if str(getattr(entry, "entry_id", "")) == wanted:
            return [entry]
    _LOGGER.warning(
        "%s: 选定的数据源条目已不存在（%s 里找不到 %s），改为自动选择",
        DOMAIN,
        domain,
        wanted,
    )
    return entries


def _base(kind, attr):
    mod = _local()
    block = mod.get(attr) if mod else None
    return dict(block) if isinstance(block, dict) else {}


def washer_devices(hass):
    """洗衣机设备清单（支持多台）：从 midea 集成里枚举 DB 机型洗衣机。

    返回一个列表，每项 ``{device_id, name, program}``：
      - ``device_id``：midealocal 的整数设备 id（下拉的 value）；
      - ``name``：条目标题，供界面显示；
      - ``program``：该设备单独配的默认程序（中文名或 key，空 = 跟随机器）。

    设备从 ``midea`` 条目动态发现（有 ``_build_washing_data`` 的即 DB 机型），
    不需要手填 id；选了哪些、每台默认程序是什么，都存进音桥条目的 options。
    老的 ``device_id`` / ``program_entity`` 单设备字段仍然认，作为没有清单时的
    平滑迁移来源——升级后第一次进「洗衣机」配置页保存一次即可转正。
    """
    entry = _entry(hass)
    if not _switched_on(entry, "washer_enabled"):
        return []

    # 1) 新格式：options 里的设备清单（JSON 文本，形如
    #    [{"device_id":"1099512602335","program":"标准洗"}, ...]）。
    selected = []
    if entry:
        raw = entry.get("washer_devices")
        if raw:
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(parsed, list):
                    for item in parsed:
                        if not isinstance(item, dict):
                            continue
                        did = str(item.get("device_id") or "").strip()
                        if did:
                            selected.append({
                                "device_id": did,
                                "program": str(item.get("program") or "").strip(),
                            })
            except (TypeError, ValueError) as err:
                _LOGGER.warning("washer_devices: 解析设备清单失败: %s", err)

    # 2) 可用设备池：从 midea 条目动态发现。
    pool = {}
    try:
        entries = hass.config_entries.async_entries("midea")
    except Exception:  # noqa: BLE001 - 单测/未初始化时可能没有 config_entries
        entries = []
    for mentry in entries or []:
        device = getattr(mentry, "runtime_data", None)
        if device is None or not hasattr(device, "_build_washing_data"):
            continue
        did = getattr(device, "device_id", None)
        if did is None:
            continue
        pool[str(did)] = str(getattr(mentry, "title", "") or f"洗衣机 {did}")

    out = []
    if selected:
        for item in selected:
            did = item["device_id"]
            out.append({
                "device_id": did,
                "name": pool.get(did, item.get("name") or f"洗衣机 {did}"),
                "program": item["program"],
            })
        return out

    # 3) 迁移兜底：没有清单时，用老的单设备字段 / local_site.py 的值。
    cfg = _base("washer", "WASHER")
    legacy_id = str(cfg.get("device_id") or "")
    if entry:
        legacy_id = str(entry.get("device_id") or legacy_id)
    if legacy_id and legacy_id not in ("None", ""):
        return [{
            "device_id": legacy_id,
            "name": pool.get(legacy_id, f"洗衣机 {legacy_id}"),
            "program": str((entry or {}).get("default_program") or ""),
        }]
    # 连老字段都没有：给发现到的第一台，保证界面能选中、服务能注册。
    if pool:
        did = next(iter(pool))
        return [{"device_id": did, "name": pool[did], "program": ""}]
    return []


def entry(hass):
    """公开给 appliance 等模块读取那唯一条目的合并配置（data + options）。"""
    return _entry(hass)


def appliance_enabled(hass):
    """家电控制总开关（1.8.0 起，默认关闭：不勾选就不碰家电）。"""
    return bool(_entry(hass).get("appliance_enabled", False))


def washer(hass):
    """洗衣机主设备（向后兼容）：返回第一台设备的 device_id 与默认程序。

    老代码只认 ``device_id`` / ``program_entity`` 两个键；这里从新的设备清单
    里取第一台填进去，保证升级后旧的调用方（含 local_site 依赖）照常工作。
    """
    cfg = _base("washer", "WASHER")
    entry = _entry(hass)
    if not _switched_on(entry, "washer_enabled"):
        return {}
    out = dict(cfg)
    devices = washer_devices(hass)
    if devices:
        raw_id = devices[0].get("device_id")
        try:
            out["device_id"] = int(raw_id)
        except (TypeError, ValueError):
            pass
        out["default_program"] = devices[0].get("program") or ""
    entity = str((entry or {}).get("program_entity") or "").strip()
    if entity:
        out["program_entity"] = entity
    return out


def washer_enabled(hass):
    """洗衣机开关打开、且填了 midealocal device_id 才算启用。"""
    if not _switched_on(_entry(hass), "washer_enabled"):
        return False
    return bool(washer(hass).get("device_id"))
