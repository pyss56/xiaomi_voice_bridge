"""站点配置解析（摄像头 / 洗衣机 / 爱快在场）。

配置来源优先级：
1. 同名 config entry（「摄像头」「洗衣机」「爱快在场」条目）——在 HA 界面上配置；
2. 本机 ``local_site.py``——部署侧文件，不随仓库发布（见 .gitignore）。

两者都没有时返回空配置，调用方据此跳过注册：没有对应设备就不配置、也不注册服务。

「爱快在场」是唯一有硬前提的一项：它只对接爱快（iKuai）路由器的两个接口，
没有爱快就没有任何可替代的数据源，所以条目本身既是开关也是接口声明。
"""
from __future__ import annotations

DOMAIN = "xiaomi_voice_bridge"

# 爱快在线的默认判定窗口（分钟）：与爱快集成自带的建议一致。
DEFAULT_HOME_WINDOW_MIN = 10


def _local():
    try:  # 部署侧文件，可能不存在
        from . import local_site
    except ImportError:  # pragma: no cover
        return None
    return local_site


def _entry(hass, kind):
    """取某个条目的配置（data 与 options 合并）。

    先看 hass.data 里已经 setup 过的条目；集成重载或条目尚未 setup 时
    直接查配置条目表——否则「谁先 setup」会决定读到的是配置还是空，
    device_tracker 这类在 main 条目里取的平台就会随机漏建。
    """
    holder = (getattr(hass, "data", None) or {}).get(DOMAIN) or {}
    cfg = holder.get(kind + "_config")
    if isinstance(cfg, dict) and cfg:
        return cfg
    try:
        entries = hass.config_entries.async_entries(DOMAIN)
    except Exception:  # noqa: BLE001 - 单测里可能没有 config_entries
        return cfg if isinstance(cfg, dict) else {}
    for entry in entries:
        data = getattr(entry, "data", None) or {}
        if data.get("_entry_kind", "main") != kind:
            continue
        return {**data, **(getattr(entry, "options", None) or {})}
    return cfg if isinstance(cfg, dict) else {}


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
# 格式：id | 显示名 | person_id | mac=xx; term=备注名; model=机型
#   - 第四段是「设备特征」，任意一条命中即认为是这台设备；
#   - 特征键只有 mac / term / model 三个，其它键忽略；
#   - person 段可留空（该成员只出现在面板上，不绑定 HA 的 person）。
_DEVICE_KEYS = ("mac", "term", "model")


def parse_members(text):
    """把成员文本解析成 ``PresenceManager`` 用的成员列表。"""
    members = []
    raw = str(text or "").replace("｜", "|")
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2:
            continue
        member_id, name = parts[0], parts[1]
        if not member_id:
            continue
        rest = parts[2:]
        person = ""
        # 三段写法（省略 person）时第三段就是设备特征，靠 "=" 判断。
        if rest and "=" not in rest[0]:
            person = rest[0]
            rest = rest[1:]
        devices = []
        for chunk in " ; ".join(rest).replace("；", ";").split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            key, value = key.strip().lower(), value.strip()
            if key in _DEVICE_KEYS and value:
                devices.append({key: value})
        if not devices:
            # 一条设备特征都没认出来：这行写错了，跳过而不是留个永远不在家的成员。
            continue
        members.append(
            {
                "id": member_id,
                "name": name or member_id,
                "person": person,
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
        lines.append(
            " | ".join(
                [str(m.get("id") or ""), str(m.get("name") or ""), str(m.get("person") or ""), specs]
            ).rstrip(" |")
        )
    return "\n".join(lines)


def _base(kind, attr):
    mod = _local()
    block = getattr(mod, attr, None) if mod else None
    return dict(block) if isinstance(block, dict) else {}


def cam_talk(hass):
    """摄像头对讲 + 抓拍/切片用：NVR 地址、账号、摄像头 ID 映射。"""
    cfg = _base("camera", "CAM_TALK")
    entry = _entry(hass, "camera")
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
    entry = _entry(hass, "camera")
    if not entry:
        return cfg
    return {
        "rtsp": entry.get("go2rtc_rtsp") or cfg.get("rtsp") or "rtsp://127.0.0.1:8554/{cam}",
        "ffmpeg": entry.get("ffmpeg_path") or cfg.get("ffmpeg") or "/usr/bin/ffmpeg",
        "streams": parse_map(entry.get("stream_map")) or cfg.get("streams") or {},
        "default_cam": entry.get("default_cam") or cfg.get("default_cam") or "",
    }


def washer(hass):
    """洗衣机：midealocal device_id 与默认程序 helper 实体。

    条目里的空值不覆盖本机配置，也不塞进结果——否则「有条目但没填」会被当成
    已配置，导致 washer_start 服务被无谓注册。
    """
    cfg = _base("washer", "WASHER")
    entry = _entry(hass, "washer")
    if not entry:
        return cfg
    out = dict(cfg)
    raw_id = entry.get("device_id")
    if raw_id not in (None, ""):
        try:
            out["device_id"] = int(raw_id)
        except (TypeError, ValueError):
            pass
    entity = str(entry.get("program_entity") or "").strip()
    if entity:
        out["program_entity"] = entity
    return out


def presence(hass):
    """爱快（iKuai）在场判定配置。

    返回 ``{host, token, home_window, members}``。``local_site.PRESENCE`` 在这里
    只作为「新建条目时的预填值」：本机那份配置提供成员与地址初值，但**是否启用
    由条目决定**（见 presence_enabled）——这项功能只对接爱快，加条目就等于声明
    「我有一台爱快，要开在场判定」。

    数据只可能来自爱快：``host``/``token`` 留空时由 presence.py 复用
    ``ikuai_connect`` 集成的凭据，两者都没有就直接停用，不再有硬编码兜底。
    """
    cfg = _base("presence", "PRESENCE")
    entry = _entry(hass, "presence")
    out = {
        "host": str(cfg.get("host") or "").strip(),
        "token": str(cfg.get("token") or "").strip(),
        "home_window": int(cfg.get("home_window") or DEFAULT_HOME_WINDOW_MIN * 60),
        "members": list(cfg.get("members") or []),
    }
    if not entry:
        return out
    for src, dst in (("ikuai_host", "host"), ("ikuai_token", "token")):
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
    """「爱快在场」条目存在且配了成员才启用。

    和摄像头/洗衣机不同，这一项不看 local_site 是否配了：本机那份只用来预填
    表单，真正开不开由条目决定（没条目就没有在场服务、端点和轮询）。
    """
    if not _entry(hass, "presence"):
        return False
    return bool(presence(hass).get("members"))
