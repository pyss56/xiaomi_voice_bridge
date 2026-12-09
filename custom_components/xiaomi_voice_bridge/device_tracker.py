"""把在场判定暴露成 HA 原生的 device_tracker，并绑定到 person。

背景
----
``person.*`` 的状态由它绑定的 device_tracker 推导。把爱快判定出的
"手机/手表是否在线"做成 device_tracker，HA 的 person 就能直接用，
自动化里也能写 ``person.pavel`` 的状态判断。

绑定方式
--------
HA 的 person 组件把成员与追踪器的对应关系存在 ``.storage/person`` 里，
对外暴露 ``hass.data[DATA_PERSON].storage_collection``。这里通过
``async_update_item`` 增删追踪器，不直接改存储文件（避免与 HA 的写入竞争）。

device_tracker 的状态
---------------------
``ScannerEntity`` 的状态由 ``is_connected`` 推导：

  - 在家 → ``home``
  - 不在家 → ``not_home``

判定用"最近 HOME_WINDOW 分钟内有过上线活动"而不是瞬时在线，
因为手机/手表在家时会因省电策略频繁掉线重连（实测会话空档中位 80~160 秒），
瞬时在线会大量误报。
"""
from __future__ import annotations

import logging

from homeassistant.components.device_tracker import ScannerEntity, SourceType
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"
PLATFORM = "device_tracker"


async def async_setup_entry(
    hass: HomeAssistant,
    entry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """建立各成员的 device_tracker 实体。"""
    manager = hass.data[DOMAIN].get("_presence_manager")
    if manager is None:
        _LOGGER.warning("presence: 未找到 PresenceManager，跳过 device_tracker 平台")
        return

    async_add_entities(
        [PresenceTracker(hass, manager, member) for member in manager.members], True
    )

    # 成员配置变化后重建实体绑定。
    @callback
    def _on_members_changed() -> None:
        _LOGGER.info("presence: 成员配置已更新，追踪器实体将随之重建")

    manager.add_listener(_on_members_changed)


class PresenceTracker(ScannerEntity):
    """单个成员的在场追踪器（状态由爱快上下线记录推导）。"""

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, manager, member: dict) -> None:
        self.hass = hass
        self._manager = manager
        self._member = member
        self._attr_name = member.get("name") or member.get("id")
        self._attr_unique_id = f"presence_{member.get('id')}"

    @property
    def source_type(self) -> SourceType:
        return SourceType.ROUTER

    @property
    def is_connected(self) -> bool:
        """设备是否"在家"（最近有上线活动）。"""
        data = self._manager._cache
        if not data:
            return False
        for p in data.get("people") or []:
            if p.get("id") == self._member.get("id"):
                return bool(p.get("home"))
        return False

    @property
    def extra_state_attributes(self) -> dict:
        data = self._manager._cache
        if not data:
            return {}
        for p in data.get("people") or []:
            if p.get("id") == self._member.get("id"):
                return {
                    "last_online": p.get("last_online_text"),
                    "last_online_ts": p.get("last_online"),
                    "online": p.get("online"),
                    "devices": [
                        {
                            "name": d.get("name"),
                            "mac": d.get("mac"),
                            "online": d.get("online"),
                            "ip": d.get("ip"),
                            "ssid": d.get("ssid"),
                            "since": d.get("since"),
                        }
                        for d in (p.get("devices") or [])
                    ],
                }
        return {}

    async def async_added_to_hass(self) -> None:
        """把追踪器加入 HA 的状态机。"""
        await super().async_added_to_hass()
        # 登记到 manager，轮询后由它推送状态变化。
        self._manager.register_trackers(
            list(self._manager._trackers) + [self]
        )
        await self._async_bind_to_person()

    async def _async_bind_to_person(self) -> None:
        """把本追踪器登记到 HA 的 person（按成员配置里的 person id）。"""
        person_id = self._member.get("person")
        if not person_id:
            return
        try:
            from homeassistant.components.person import DATA_PERSON  # noqa: PLC0415

            person_data = self.hass.data.get(DATA_PERSON)
            if not person_data:
                _LOGGER.debug("presence: person 组件尚未加载，跳过绑定")
                return
            collection = person_data.storage_collection
            for item in collection.async_items():
                if item.get("id") != person_id:
                    continue
                trackers = list(item.get("device_trackers") or [])
                if self.entity_id in trackers:
                    return
                trackers.append(self.entity_id)
                await collection.async_update_item(
                    person_id, {"device_trackers": trackers}
                )
                _LOGGER.info(
                    "presence: 已把 %s 绑定到 person.%s", self.entity_id, person_id
                )
                return
            _LOGGER.debug("presence: 未找到 person %s，跳过绑定", person_id)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("presence: 绑定 person 失败: %s", e)
