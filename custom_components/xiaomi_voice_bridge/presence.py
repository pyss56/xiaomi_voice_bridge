"""家庭在场判定：基于爱快（iKuai）的终端在线快照 + 上下线记录。

背景
----
HA 原有的 ``person.*`` 依赖手机 App 的 GPS 定位，室内漂移严重且刷新慢，
不能可靠回答"人是否在家"。而爱快路由器天生知道每台终端的上/下线时刻。

爱快的两个接口
--------------
1. ``/api/v4.0/monitoring/clients-online``  —— 当前在线终端快照。
2. ``/api/v4.0/log/terminal-presence``      —— 终端上下线记录（历史流水）。

第 2 个接口的每条记录含四个关键字段，实测自洽：

  - ``date_time``   文本上线时刻，如 ``"2026-12-08 05:54:18"``
  - ``timestamp``   上线时刻的 Unix 秒
  - ``online_time`` 本次在线持续秒数
  - ``logout_time`` 下线时刻的 Unix 秒；``timestamp + online_time == logout_time``

关键判据：手机与手表的行为是"上线 → 掉线 → 再上线"的循环
-----------------------------------------------------------
实测（作者家里三台设备，两台手机 + 一块儿童手表）：

  - 单次会话时长中位数约 3 分钟，两次会话之间的空档中位数 1~3 分钟；
  - 一天里最长的一次空档可达 4~10 小时（人出门了，或者设备整晚不动）。

也就是说，家里的手机每隔一两分钟就会掉线一次又重连（省电策略），
所以**瞬时在线快照会频繁误报"离线"**。真正的判据是
"最近 HOME_WINDOW 分钟内是否有过上线活动"。

于是本模块区分两个状态：

``online``
    此刻是否真的连着路由器。判据是"出现在在线快照里"，
    或"上下线记录中最新一条的下线时刻贴近当下"（爱快对仍在线的会话
    会持续刷新 ``logout_time``）。

``home``（人在家）
    最近 ``HOME_WINDOW``（默认 10 分钟，与爱快集成自己的建议一致）内
    是否有上线活动。这是"人是否在家"的最终判据，能容忍手机的秒级掉线。

成员与设备的对应关系
--------------------
爱快侧的 MAC 与 HA 里的实体不同源，所以这里用一组"特征"去认设备：

  - ``mac``      精确 MAC
  - ``term``     爱快里的备注名（comment / termname），如"手机（小明）"
  - ``model``    机型名（client_model），如"某品牌手表"

绑定关系全部由「爱快在场」条目配置，一条一行：

  ``<person 或自定义名> = mac=..; term=..; model=..``

左边写 ``person.zhangsan`` 的 ``zhangsan`` 就自动绑定该 person 并沿用它的友好名；
写一个没有对应 person 实体的名字（如"奶奶"）就是普通成员，左边即显示名。
本模块不内置任何人或设备（``local_site.py`` 的 ``PRESENCE`` 只用于预填表单），
也可以用 ``xiaomi_voice_bridge.set_presence_devices`` 服务临时调整
（重启后回到条目配置）。

凭据与启用条件
--------------
本模块只对接爱快，没有替代数据源：

  - 地址/令牌优先取「爱快在场」条目，留空则复用 ``ikuai_connect`` 集成；
  - 两者都没有、或一个成员都没配时，整项功能不注册（见 ``__init__`` 的
    ``_setup_presence``），不会再回落到任何硬编码地址或令牌。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"
PATH = "/api/xiaomi_voice_bridge/presence"

CLIENTS_PATH = "/api/v4.0/monitoring/clients-online?limit=500"
PRESENCE_PATH = "/api/v4.0/log/terminal-presence?limit=500&order=desc&order_by=id"

# 人在家判定窗口（秒）：此窗口内有过上线活动即算在家。
# 取 10 分钟与爱快集成自带的建议一致，可容忍手机的省电掉线。
# 实际值可由「爱快在场」条目的 home_window_min 覆盖。
HOME_WINDOW = 600

# 瞬时在线判定窗口（秒）：在线快照之外，用上下线记录兜底。
# 设备在线时爱快会持续刷新最新记录的 logout_time，容忍一点记录写入延迟。
ONLINE_WINDOW = 90

# 记录缓存时间（秒）：控制台每 10 秒轮询一次，30 秒缓存足够且不压路由器。
CACHE_TTL = 30

# 后台轮询周期（秒）：爱快服务端对在线快照有 15 秒缓存，30 秒足够及时。
POLL_INTERVAL = 30

# 成员列表由「爱快在场」条目提供，模块本身不内置任何人或设备：
# 没条目 / 没成员时整项功能不启用，见 __init__._setup_presence。
DEFAULT_MEMBERS: list = []

SERVICE_SET_DEVICES = "set_presence_devices"
SERVICE_GET_PRESENCE = "get_presence"
ATTR_MEMBERS = "members"

SET_DEVICES_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MEMBERS): vol.All(
            cv.ensure_list,
            [
                vol.Schema(
                    {
                        vol.Required("id"): cv.string,
                        vol.Required("name"): cv.string,
                        vol.Optional("person"): cv.string,
                        vol.Required("devices"): vol.All(
                            cv.ensure_list,
                            [
                                vol.Schema(
                                    {
                                        vol.Optional("mac"): cv.string,
                                        vol.Optional("term"): cv.string,
                                        vol.Optional("model"): cv.string,
                                    }
                                )
                            ],
                        ),
                    }
                )
            ],
        )
    }
)


def _norm_mac(mac) -> str:
    """统一 MAC 写法：小写、冒号分隔。"""
    return str(mac or "").strip().lower().replace("-", ":").replace(".", ":")


def _match_device(rec: dict, spec: dict) -> bool:
    """判断一条终端记录是否命中某个设备特征。"""
    if spec.get("mac"):
        if _norm_mac(spec["mac"]) == _norm_mac(rec.get("mac")):
            return True
    if spec.get("term"):
        term = str(spec["term"])
        # 爱快的 comment 与 termname 常是同一个值的两处存储，任一命中即可。
        for key in ("comment", "termname"):
            val = str(rec.get(key) or "")
            if val and (val == term or term in val):
                return True
    if spec.get("model"):
        model = str(spec["model"])
        val = str(rec.get("client_model") or "")
        if val and (val == model or model in val):
            return True
    return False


def _describe(rec: dict) -> str:
    """给设备起一个人类可读的名字。"""
    for key in ("termname", "comment", "client_model"):
        val = str(rec.get(key) or "").strip()
        if val:
            return val
    return str(rec.get("mac") or "?")


def _fmt_ago(ts: int, now: float) -> str:
    """把 Unix 秒格式化成"多久之前"。"""
    if not ts:
        return "无记录"
    delta = int(now - ts)
    if delta < 0:
        delta = 0
    if delta < 60:
        return f"{delta} 秒前"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8)))
    except (OverflowError, OSError, ValueError):
        return "未知"
    return dt.strftime("%m-%d %H:%M")


class PresenceManager:
    """拉取爱快终端数据并算出每个成员是否在家。"""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._cache: dict | None = None
        self._cache_at = 0.0
        self._lock = asyncio.Lock()
        self._members = list(DEFAULT_MEMBERS)
        self._home_window = HOME_WINDOW
        # 成员变化时需要重新绑定 person 的 device_tracker
        self._listeners: list = []
        # device_tracker 实体列表，用于在轮询后推送状态变化
        self._trackers: list = []
        # 没凭据时只提示一次，避免每 30 秒刷一条警告
        self._no_credential_logged = False

    # ---------- 实体通知 ----------

    def register_trackers(self, trackers: list) -> None:
        """登记 device_tracker 实体，轮询后向它们推送状态。"""
        self._trackers = list(trackers)

    async def async_notify(self) -> None:
        """把最新判定结果推给所有 device_tracker 实体。"""
        for tracker in list(self._trackers):
            try:
                tracker.async_write_ha_state()
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("presence: 推送实体状态失败: %s", e)

    # ---------- 配置 ----------

    def set_members(self, members: list) -> None:
        """替换成员/设备配置并让缓存失效。"""
        self._members = members
        self._cache = None
        self._cache_at = 0.0
        for cb in list(self._listeners):
            try:
                cb()
            except Exception as e:  # noqa: BLE001
                _LOGGER.debug("presence: 成员变更回调失败: %s", e)

    def reload_config(self) -> bool:
        """从「爱快在场」条目重新读成员与判定窗口。

        返回是否仍需运行：条目没了、或一个成员都没配时返回 False，
        调用方据此停掉轮询（本机 local_site 只提供预填值，不负责启用）。
        """
        from . import site_config

        if not site_config.presence_enabled(self.hass):
            if self._members:
                self.set_members([])
            return False
        cfg = site_config.presence(self.hass)
        self._home_window = int(cfg.get("home_window") or HOME_WINDOW)
        members = self._resolve_members(cfg.get("members") or [])
        if members != self._members:
            self.set_members(members)
        return True

    def _resolve_members(self, members: list) -> list:
        """把配置里的成员补全成运行期形态。

        配置里一行只写「person 或自定义名 = 设备特征」，显示名与绑定关系在这里定：
        该 person 实体存在就绑上去（显示名取它的友好名），不存在就当普通成员，
        名字直接用左边那串。这样「奶奶」这种没有 person 实体的成员也能用。
        """
        out = []
        for member in members:
            person = str(member.get("person") or "").strip()
            name = str(member.get("name") or "").strip()
            state = self.hass.states.get(f"person.{person}") if person else None
            if state is not None:
                name = name or state.name
            else:
                # person 不存在：不绑定，名字回落到配置里写的那串
                person, name = "", name or str(member.get("id") or "").strip()
            out.append({**member, "person": person, "name": name})
        return out

    def add_listener(self, callback) -> None:
        """注册成员变更回调（用于重新绑定 person）。"""
        if callback not in self._listeners:
            self._listeners.append(callback)

    @property
    def members(self) -> list:
        return self._members

    def _get_ikuai_credentials(self) -> tuple[str, str]:
        """爱快的地址与令牌。

        优先「爱快在场」条目里显式填的，留空则复用 ``ikuai_connect`` 集成——
        同一台路由器的令牌没必要维护两份。都没有就返回空，由调用方停用。
        """
        from . import site_config

        cfg = site_config.presence(self.hass)
        host = str(cfg.get("host") or "").strip()
        token = str(cfg.get("token") or "").strip()
        if host and token:
            return host.rstrip("/"), token
        try:
            for entry in self.hass.config_entries.async_entries("ikuai_connect"):
                data = getattr(entry, "data", None) or {}
                e_host = str(data.get("host") or "").strip()
                e_token = str(data.get("token") or "").strip()
                if e_host and e_token:
                    return e_host.rstrip("/"), e_token
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("presence: 读取 ikuai_connect 配置失败: %s", e)
        return "", ""

    # ---------- 拉取爱快数据 ----------

    async def _fetch(self, path: str) -> list[dict]:
        """取爱快接口的数据数组。失败返回空列表。"""
        host, token = self._get_ikuai_credentials()
        if not (host and token):
            if not self._no_credential_logged:
                self._no_credential_logged = True
                _LOGGER.warning(
                    "presence: 没有可用的爱快地址/令牌（「爱快在场」条目未填、"
                    "也没装 ikuai_connect 集成），在场判定暂停"
                )
            return []
        self._no_credential_logged = False
        url = f"{host}{path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(url, headers=headers, ssl=False, timeout=20) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}")
                raw = await resp.text()
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("presence: 拉取爱快 %s 失败: %s", path, e)
            return []

        # 爱快偶尔返回非法 JSON：把 "data":timeout 换成空数组。
        raw = raw.replace('"data":timeout', '"data":[]')
        try:
            payload = json.loads(raw, strict=False)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("presence: 解析爱快 %s 返回失败: %s", path, e)
            return []

        results = payload.get("results") or {}
        data = results.get("data") or []
        if not isinstance(data, list):
            return []
        return data

    # ---------- 判定 ----------

    async def async_get_presence(self, force: bool = False) -> dict:
        """返回在场判定结果（带短缓存）。"""
        now = time.time()
        if not force and self._cache is not None and now - self._cache_at < CACHE_TTL:
            return self._cache

        async with self._lock:
            # 双重检查：等锁期间可能已由别的协程刷新过。
            if not force and self._cache is not None and time.time() - self._cache_at < CACHE_TTL:
                return self._cache

            clients, logs = await asyncio.gather(
                self._fetch(CLIENTS_PATH),
                self._fetch(PRESENCE_PATH),
            )

            # 当前在线的 MAC 集合。
            online_macs: set[str] = set()
            for c in clients:
                mac = _norm_mac(c.get("mac"))
                if mac and mac != "00:00:00:00:00:00":
                    online_macs.add(mac)

            # 每台设备的上下线记录汇总：最近一次上线时刻 + 最新一条记录。
            per_mac: dict[str, dict] = {}
            for rec in logs:
                mac = _norm_mac(rec.get("mac"))
                if not mac:
                    continue
                ts = int(rec.get("timestamp") or 0)
                logout = int(rec.get("logout_time") or 0)
                info = per_mac.get(mac)
                if info is None:
                    per_mac[mac] = {"last_online": ts, "latest": rec, "logout": logout}
                else:
                    if ts > info["last_online"]:
                        info["last_online"] = ts
                    # 记录按 id 倒序返回，首次见到即最新；但按时间戳再兜一次。
                    if logout > info["logout"]:
                        info["logout"] = logout
                        info["latest"] = rec

            people = []
            anyone_home = False
            for member in self._members:
                specs = member.get("devices") or []
                matched = []
                seen: set[str] = set()

                # 一台设备可能同时命中该成员的多条特征（例如既按备注名又按 MAC 匹配），
                # 所以按设备去重，避免同一台设备重复出现。
                for mac, info in per_mac.items():
                    rec = info["latest"]
                    if not any(_match_device(rec, s) for s in specs):
                        continue
                    if mac in seen:
                        continue
                    seen.add(mac)

                    last_online = info["last_online"]
                    in_snapshot = mac in online_macs
                    # 设备在线时爱快会持续刷新最新记录的 logout_time，贴近当下即在线。
                    log_says_online = bool(info["logout"]) and (now - info["logout"]) <= ONLINE_WINDOW
                    online = in_snapshot or log_says_online
                    # 人在家：最近 home_window 内有过上线活动。
                    recent = bool(last_online) and (now - last_online) <= self._home_window
                    home = online or recent

                    matched.append(
                        {
                            "name": _describe(rec),
                            "mac": rec.get("mac"),
                            "online": online,
                            "home": home,
                            "ip": rec.get("ip_addr") or "",
                            "ssid": rec.get("ssid") or "",
                            "since": rec.get("date_time") or "",
                            "since_ts": last_online,
                            "online_seconds": int(rec.get("online_time") or 0),
                            "logout_at": info["logout"],
                        }
                    )

                is_home = any(d["home"] for d in matched)
                if is_home:
                    anyone_home = True

                # 最近一次上线时刻（取所有设备里最晚的）。
                last_online = max([d["since_ts"] for d in matched] or [0])

                people.append(
                    {
                        "id": member.get("id"),
                        "name": member.get("name"),
                        "person": member.get("person") or "",
                        "home": is_home,
                        "online": any(d["online"] for d in matched),
                        "last_online": last_online,
                        "last_online_text": _fmt_ago(last_online, now),
                        "devices": matched,
                    }
                )

            result = {
                "anyone_home": anyone_home,
                "home_window": self._home_window,
                "updated": now,
                "people": people,
            }
            self._cache = result
            self._cache_at = time.time()
            return result


def get_manager(hass: HomeAssistant) -> PresenceManager:
    """取（必要时创建）本实例的 PresenceManager。"""
    return hass.data.setdefault(DOMAIN, {}).setdefault(
        "_presence_manager", PresenceManager(hass)
    )


async def async_presence_poller(hass: HomeAssistant) -> None:
    """后台轮询爱快上下线记录，并把结果推给 device_tracker 实体。

    周期取 30 秒：爱快服务端对在线快照有 15 秒缓存，
    而控制台也是 30 秒拉一次，足够及时又不给路由器添压力。

    每轮先重读配置：条目被清空（成员全删）时自动退出，不用等 HA 重启。
    """
    manager = get_manager(hass)
    while True:
        try:
            if not manager.reload_config():
                _LOGGER.info("presence: 没配置成员，在场轮询停止")
                hass.data[DOMAIN].pop("_presence_task", None)
                return
            await manager.async_get_presence()
            await manager.async_notify()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("presence: 轮询异常: %s", e)
        await asyncio.sleep(POLL_INTERVAL)


async def async_setup_services(hass: HomeAssistant) -> None:
    """注册 presence 相关服务（仅在配置了在场判定时调用）。"""
    manager = get_manager(hass)

    if not hass.services.has_service(DOMAIN, SERVICE_SET_DEVICES):

        async def _handle_set_devices(call: ServiceCall) -> ServiceResponse:
            members = call.data[ATTR_MEMBERS]
            manager.set_members(members)
            _LOGGER.info("presence: 成员已临时更新，共 %d 人（重启后回到条目配置）", len(members))
            return {"count": len(members)}

        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_DEVICES,
            _handle_set_devices,
            schema=SET_DEVICES_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_GET_PRESENCE):

        async def _handle_get_presence(call: ServiceCall) -> ServiceResponse:
            return await manager.async_get_presence(
                force=bool(call.data.get("force", False))
            )

        hass.services.async_register(
            DOMAIN,
            SERVICE_GET_PRESENCE,
            _handle_get_presence,
            schema=vol.Schema({vol.Optional("force", default=False): cv.boolean}),
            supports_response=SupportsResponse.ONLY,
        )


async def async_unsetup(hass: HomeAssistant) -> None:
    """条目被删除 / 配置被清空：撤掉服务，端点与轮询随之停用。

    HTTP 路由无法从 aiohttp 上安全摘除，改为在 handler 里判断配置：
    没有配置时返回 404，效果等同于没挂这个端点。
    """
    for service in (SERVICE_SET_DEVICES, SERVICE_GET_PRESENCE):
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
    manager = hass.data.get(DOMAIN, {}).get("_presence_manager")
    if manager is not None:
        manager.set_members([])
    _LOGGER.info("presence: 配置已移除，在场判定停用")


async def register(hass: HomeAssistant) -> None:
    """把在场状态 HTTP 端点挂到 HA 的 aiohttp app（幂等）。"""
    app = hass.http.app
    holder = hass.data.setdefault(DOMAIN, {})
    if holder.get("_presence_route"):
        return

    manager = get_manager(hass)

    from aiohttp import web

    async def handler(request: web.Request) -> web.Response:
        from . import site_config

        if not site_config.presence_enabled(hass):
            return web.json_response({"error": "presence_not_configured"}, status=404)
        force = request.query.get("force") == "1"
        data = await manager.async_get_presence(force=force)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    app.router.add_get(PATH, handler)
    holder["_presence_route"] = True
    _LOGGER.info("presence endpoint registered: %s", PATH)
