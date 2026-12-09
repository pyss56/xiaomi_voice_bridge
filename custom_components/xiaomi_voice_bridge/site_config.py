"""站点配置解析（摄像头 / 洗衣机）。

配置来源优先级：
1. 同名 config entry（「摄像头」「洗衣机」条目）——在 HA 界面上配置，存在 .storage；
2. 本机 ``local_site.py``——部署侧文件，不随仓库发布（见 .gitignore）。

两者都没有时返回空配置，调用方据此跳过注册：没有对应设备就不配置、也不注册服务。
"""
from __future__ import annotations

DOMAIN = "xiaomi_voice_bridge"


def _local():
    try:  # 部署侧文件，可能不存在
        from . import local_site
    except ImportError:  # pragma: no cover
        return None
    return local_site


def _entry(hass, kind):
    """取某个条目的配置（data 与 options 合并）。"""
    holder = (getattr(hass, "data", None) or {}).get(DOMAIN) or {}
    cfg = holder.get(kind + "_config")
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
