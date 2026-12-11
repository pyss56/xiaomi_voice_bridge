"""站点配置解析（摄像头 / 洗衣机 / 爱快在场）。

配置来源优先级：
1. 那唯一一个 config entry 的 ``data`` + ``options``（在 HA 界面上配置）；
2. HA 配置目录根的 ``xiaomi_voice_bridge_site.json``——部署侧私有配置，
   不随仓库发布（见 .gitignore）。

1.5.0 起不再一个模块一个条目：所有可选项都是同一个条目里的字段，由显式的
``*_enabled`` 开关决定开不开（键不存在时视为开，兼容 1.5.0 之前的配置）。
两者都没有时返回空配置，调用方据此跳过注册：没有对应设备就不配置、也不注册
服务。

「爱快在场」是唯一有硬前提的一项：它只对接爱快（iKuai）路由器的两个接口，
没有爱快就没有任何可替代的数据源，所以它的开关同时也是「我有这台路由器」的声明。
"""
from __future__ import annotations

import json
import logging

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"

# 爱快在线的默认判定窗口（分钟）：与爱快集成自带的建议一致。
DEFAULT_HOME_WINDOW_MIN = 10


_LOCAL_MODULE = None


def _local():
    """部署侧私有配置（HA 配置目录根下的 ``xiaomi_voice_bridge_site.json``）。

    配置是纯数据，用 JSON 存（不再是可执行的 ``local_site.py``）：NVR 地址与
    摄像头 ID、go2rtc 流名、洗衣机 device_id、爱快成员表都在这一个文件里。
    放在配置目录根而非组件目录：Marketplace / HACS 更新集成时会**整体替换组件
    目录**，放在里面的私有文件会被删掉（表现为摄像头/洗衣机/在场集体"未配置"）；
    配置目录根不受更新影响。
    """
    global _LOCAL_MODULE
    if _LOCAL_MODULE is not None:
        return _LOCAL_MODULE
    import os
    import json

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


def _entry(hass):
    """取那唯一一个条目的配置（data 与 options 合并）。

    先看 hass.data 里已经 setup 过的条目；集成重载或条目尚未 setup 时
    直接查配置条目表——否则「谁先 setup」会决定读到的是配置还是空，
    device_tracker 这类在 setup 里取的平台就会随机漏建。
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
# 凭据类配置不重复维护：条目里只记「跟随哪个条目」（存对方的 entry_id），真实
# 地址/令牌仍只存在对方集成里（ikuai_connect、extended_openai_conversation）。
# 空值 = 自动，取该集成的第一个条目——与旧行为一致，只是现在界面上看得见、
# 也能显式指定。两处都不硬依赖：对方的集成没装时，自己填一份也能用。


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


def parse_map(text):
    """把 ``a=1`` 每行一条的文本解析成字典。

    也接受分号/逗号分隔，方便在界面上写成一行。
    """
    out = {}
    raw = str(text or "").replace("；", ";").replace("，", ",")
    for chunk in raw.replace(";", "\n").replace(",", "\n").splitlines():
        line = chunk.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key and value:
            out[key] = value
    return out


def dump_map(mapping):
    """把字典还原成 ``a=1`` 每行一条的文本，供配置界面回显。"""
    return "\n".join(f"{k}={v}" for k, v in (mapping or {}).items())


# ---- 在场成员：一行一人 ------------------------------------------------------
# 格式：<person 或自定义名> = mac=xx; term=备注名; model=机型
#   - 左边是 HA 的 person 实体名（person.zhangsan 就写 zhangsan）。存在该 person 时
#     自动绑定并把它的友好名当显示名；不存在就当普通成员，左边即显示名。
#   - 右边是「设备特征」，任意一条命中即认为是这台设备；
#   - 特征键只有 mac / term / model 三个，其它键忽略。
_DEVICE_KEYS = ("mac", "term", "model")


def parse_members(text):
    """把成员文本解析成 ``PresenceManager`` 用的成员列表。

    解析只做语法层面的活：``person`` 先按左边原样填，是否真的存在由
    PresenceManager 在运行期用 ``hass.states`` 判定（纯函数便于单测）。
    """
    members = []
    raw = str(text or "")
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, spec = line.partition("=")
        key = key.strip()
        if not key:
            continue
        devices = []
        for chunk in spec.replace("；", ";").split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            name, value = chunk.split("=", 1)
            name, value = name.strip().lower(), value.strip()
            if name in _DEVICE_KEYS and value:
                devices.append({name: value})
        if not devices:
            # 一条设备特征都没认出来：这行写错了，跳过而不是留个永远不在家的成员。
            continue
        members.append(
            {
                "id": key,
                "name": "",
                "person": key,
                "devices": devices,
            }
        )
    return members


def dump_members(members):
    """把成员列表还原成一行一人的文本，供配置界面回显。"""
    lines = []
    for m in members or []:
        specs = "; ".join(
            f"{k}={v}" for d in (m.get("devices") or []) for k, v in d.items() if v
        )
        if not specs:
            continue
        key = str(m.get("person") or m.get("name") or m.get("id") or "").strip()
        if not key:
            continue
        lines.append(f"{key} = {specs}")
    return "\n".join(lines)


def _base(kind, attr):
    mod = _local()
    block = mod.get(attr) if mod else None
    return dict(block) if isinstance(block, dict) else {}


def cam_talk(hass):
    """摄像头对讲 + 抓拍/切片用：NVR 地址、账号、摄像头 ID 映射。"""
    cfg = _base("camera", "CAM_TALK")
    entry = _entry(hass)
    if not _switched_on(entry, "camera_enabled"):
        return {}
    if not entry:
        return cfg
    api = (entry.get("nvr_api") or cfg.get("nvr_api") or "http://127.0.0.1:9090").rstrip("/")
    user = entry.get("nvr_user")
    password = entry.get("nvr_password") or ""
    auth = (user, password) if user else tuple(cfg.get("nvr_auth") or ())
    return {
        "nvr_api": api,
        "nvr_ws": api + "/api/ws/camera/{cam}/audio-upstream",
        "nvr_auth": auth,
        "cam_ids": parse_map(entry.get("cam_map")) or cfg.get("cam_ids") or {},
        "default_cam": entry.get("default_cam") or cfg.get("default_cam") or "",
    }


def cam_live(hass):
    """实时 MJPEG 流用：go2rtc RTSP 地址、ffmpeg 路径、流名映射。"""
    cfg = _base("camera", "CAM_LIVE")
    entry = _entry(hass)
    if not _switched_on(entry, "camera_enabled"):
        return {}
    if not entry:
        return cfg
    return {
        "rtsp": entry.get("go2rtc_rtsp") or cfg.get("rtsp") or "rtsp://127.0.0.1:8554/{cam}",
        "ffmpeg": entry.get("ffmpeg_path") or cfg.get("ffmpeg") or "/usr/bin/ffmpeg",
        "streams": parse_map(entry.get("stream_map")) or cfg.get("streams") or {},
        "default_cam": entry.get("default_cam") or cfg.get("default_cam") or "",
    }


def cam_ptz(hass):
    """摄像头云台（四方向）配置：每台相机对应的小米云 RPC 目标。

    JSON 键 ``CAM_PTZ.cams``::

        {"keting": {"did": "1057420914",
                    "entity": "switch.chuangmi_046c04_b2b5_switch_status",
                    "supported": true|false}, ...}

    ``did`` 是小米云设备 id，拼成 ``/home/rpc/<did>`` 下发 miio 指令；
    ``entity`` 是该设备在 xiaomi_miot 里的任意实体，只用来定位云账号。
    ``supported=false`` 的机型（实测 046c04 不回 ACK）前端不显示方向盘。
    """
    cfg = _base("camera", "CAM_PTZ")
    entry = _entry(hass)
    if not _switched_on(entry, "camera_enabled"):
        return {}
    cams = cfg.get("cams") if isinstance(cfg.get("cams"), dict) else {}
    out = {}
    for key, item in cams.items():
        if not isinstance(item, dict):
            continue
        did, ent = str(item.get("did") or ""), str(item.get("entity") or "")
        if not (did and ent):
            continue
        out[key] = {
            "did": did,
            "entity": ent,
            "supported": bool(item.get("supported", True)),
        }
    return out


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


def presence(hass):
    """爱快（iKuai）在场判定配置。

    返回 ``{host, token, home_window, members}``。``local_site.PRESENCE`` 在这里
    只作为「新建时的预填值」：本机那份配置提供成员与地址初值，但**是否启用
    由开关决定**（见 presence_enabled）——这项功能只对接爱快，打开开关就等于
    声明「我有一台爱快，要开在场判定」。

    数据只可能来自爱快：``host``/``token`` 留空时由 presence.py 复用
    ``ikuai_connect`` 集成的凭据（``source`` 指定跟哪个条目，空 = 自动），
    两者都没有就直接停用，不再有硬编码兜底。

    注意「多人」不是「多个模块」：一台路由器下面挂多少个成员都是 ``members``
    这个列表里的一行，仍然是一份配置、一个开关。
    """
    cfg = _base("presence", "PRESENCE")
    entry = _entry(hass)
    if not _switched_on(entry, "presence_enabled"):
        return {
            "host": "",
            "token": "",
            "source": "",
            "home_window": DEFAULT_HOME_WINDOW_MIN * 60,
            "members": [],
        }
    out = {
        "host": str(cfg.get("host") or "").strip(),
        "token": str(cfg.get("token") or "").strip(),
        "source": str(cfg.get("source") or "").strip(),
        "home_window": int(cfg.get("home_window") or DEFAULT_HOME_WINDOW_MIN * 60),
        "members": list(cfg.get("members") or []),
    }
    if not entry:
        return out
    for src, dst in (("ikuai_host", "host"), ("ikuai_token", "token"), ("ikuai_source", "source")):
        value = str(entry.get(src) or "").strip()
        if value:
            out[dst] = value
    try:
        minutes = float(entry.get("home_window_min") or 0)
    except (TypeError, ValueError):
        minutes = 0
    if minutes > 0:
        out["home_window"] = int(minutes * 60)
    members = parse_members(entry.get("members"))
    if members:
        out["members"] = members
    return out


def presence_enabled(hass):
    """「爱快在场」开关打开且配了成员才启用。

    和摄像头/洗衣机不同，这一项不看 local_site 是否配了：本机那份只用来预填
    表单，真正开不开由开关决定（关掉后在场服务、端点和轮询全部撤掉）。
    """
    entry = _entry(hass)
    if not _switched_on(entry, "presence_enabled"):
        return False
    if not entry:
        return False
    return bool(presence(hass).get("members"))


def camera_enabled(hass):
    """摄像头开关打开、且 NVR 地址/账号/一路摄像头都齐了才算启用。"""
    if not _switched_on(_entry(hass), "camera_enabled"):
        return False
    cfg = cam_talk(hass)
    return bool(cfg.get("nvr_ws") and cfg.get("nvr_auth") and cfg.get("cam_ids"))


def washer_enabled(hass):
    """洗衣机开关打开、且填了 midealocal device_id 才算启用。"""
    if not _switched_on(_entry(hass), "washer_enabled"):
        return False
    return bool(washer(hass).get("device_id"))
