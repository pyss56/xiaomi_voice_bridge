"""摄像头对讲 WebSocket 代理。

浏览器（https://ha.l.pyss.cn，安全上下文）拿到麦克风后，把 8kHz PCM 帧
通过同源的 /api/xiaomi_voice_bridge/cam_talk WebSocket 发进来；本模块把它
转发到 mibee-nvr 的 /api/ws/camera/<id>/audio-upstream（localhost:9090）。

这样避免浏览器直接连 http://<NVR_LAN_IP>:9090 的跨域/混合内容问题，也不需要
改反代配置——HA 自身的 /api/* 已经随 HTTPS 域名一起代理。
"""
from __future__ import annotations

import asyncio
import base64
import logging

from aiohttp import web, WSMsgType, ClientSession, ClientConnectorError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)
DOMAIN = "xiaomi_voice_bridge"   # 与 __init__.py 保持一致，避免循环导入

NVR_WS = "http://127.0.0.1:9090/api/ws/camera/{cam}/audio-upstream"
NVR_AUTH = ("admin", "REDACTED")
CAM_IDS = {
    "cam1": "cam-REDACTED-1",
    "cam2": "cam-REDACTED-2",
    "cam3": "cam-REDACTED-3",
}
PATH = "/api/xiaomi_voice_bridge/cam_talk"


async def register(hass):
    """把 WS 代理挂到 HA 的 aiohttp app（幂等）。
    幂等标记放在 hass.data 里，不去改 aiohttp 路由对象的属性
    （aiohttp 的 Resource/RouteDef 用 __slots__，赋值会抛 can't set attribute）。"""
    app = hass.http.app
    holder = hass.data.setdefault(DOMAIN, {})
    if holder.get("_cam_talk_route"):
        return

    async def handler(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=25, autoping=True)
        await ws.prepare(request)
        cam = request.query.get("cam", "cam1")
        cam_id = CAM_IDS.get(cam, CAM_IDS["cam1"])

        session: ClientSession = async_get_clientsession(hass)
        auth = base64.b64encode(("{}:{}".format(*NVR_AUTH)).encode()).decode()
        upstream = None
        try:
            upstream = await session.ws_connect(
                NVR_WS.format(cam=cam_id),
                headers={"Authorization": "Basic " + auth},
                heartbeat=25,
            )
            await ws.send_str(json_ok(cam))
        except Exception as e:
            _LOGGER.warning("cam_talk upstream connect failed: %s", e)
            await ws.send_str(json_err("upstream_failed:" + str(e)[:60]))
            await ws.close()
            return ws

        async def pump_browser():
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    if upstream and not upstream.closed:
                        await upstream.send_bytes(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    # 浏览器可发 "stop" 主动结束
                    if msg.data == "stop":
                        break
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break

        async def pump_upstream():
            try:
                async for msg in upstream:
                    if msg.type == WSMsgType.BINARY and msg.data:
                        # 摄像头回传的音频（如有）：透传给浏览器播放
                        if not ws.closed:
                            await ws.send_bytes(msg.data)
            except Exception:
                pass

        tasks = [
            asyncio.create_task(pump_browser()),
            asyncio.create_task(pump_upstream()),
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            try:
                await upstream.close()
            except Exception:
                pass
            try:
                await ws.close()
            except Exception:
                pass
        return ws

    app.router.add_get(PATH, handler)
    holder["_cam_talk_route"] = True


def json_ok(cam):
    import json
    return json.dumps({"ok": True, "cam": cam})


def json_err(msg):
    import json
    return json.dumps({"ok": False, "error": msg})
