"""摄像头实时流（multipart/x-mixed-replace MJPEG）。

背景
----
mibee-nvr 的 RTSP 是 hevc/h265，go2rtc 用 `ffmpeg:...#video=h264#raw=` 转码后
只对外提供 H264。HA 自带的 `camera_proxy_stream` 走 MJPEG 时要把 H264 逐帧解码成
JPEG，实测 10 秒只出 2 帧且内容相同 —— 画面看上去是静止的（用户反馈"点实时但时间不变"）。

go2rtc 自己的 `/api/stream.mjpeg` 也不可用，报
`codecs not matched: video:H264 => video:JPEG, video:RAW`。

方案
----
HA 容器内用 ffmpeg 从 go2rtc 的 RTSP(8554) 读 H264，转成 MJPEG，
以 stdout 管道方式喂给浏览器：HA 直接返回 multipart/x-mixed-replace 响应。

  - go2rtc RTSP → 20fps、每帧内容都不同（已实测）
  - ffmpeg h264→mjpeg -q:v 6 → 约 20fps、每帧内容都不同（已实测）
  - 浏览器原生支持 <img src="multipart">，无需任何前端库
  - 同源访问（HTTPS 反代已覆盖 /api/），不触发混合内容/跨域

每路摄像头一个按需启停的 ffmpeg 进程：有人看时才转码，没人看自动停，省 CPU。
"""
from __future__ import annotations

import asyncio
import logging

_LOGGER = logging.getLogger(__name__)

DOMAIN = "xiaomi_voice_bridge"
PATH = "/api/xiaomi_voice_bridge/cam_live"
JPEG_SOI = b"\xff\xd8"
JPEG_EOI = b"\xff\xd9"


class LiveManager:
    """按摄像头维护 ffmpeg 转码进程。

    go2rtc 地址、ffmpeg 路径与流名映射由 site_config.cam_live(hass) 提供
    （「摄像头」条目优先，其次本机 local_site.py）；全都没有时 register()
    不会挂端点。
    """

    # 客户端断开后保留转码进程的秒数。
    # 前端每 10 秒轮询重绘一次卡片 DOM，会让 <img> 重连一次；保留进程可以避免
    # 每次重连都重新拉 RTSP 起 ffmpeg（要 1~2 秒才有画面）。
    IDLE_TIMEOUT = 30

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg or {}
        self.streams = self.cfg.get("streams") or {}
        self.rtsp = self.cfg.get("rtsp") or "rtsp://127.0.0.1:8554/{cam}"
        self.ffmpeg = self.cfg.get("ffmpeg") or "/usr/bin/ffmpeg"
        self.default_cam = self.cfg.get("default_cam") or next(iter(self.streams), "cam")
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._watch: dict[str, asyncio.Task] = {}
        # 每路摄像头的当前客户端连接数；归零后才启动保活计时
        self._clients: dict[str, int] = {}

    async def acquire(self, cam: str) -> asyncio.subprocess.Process:
        """新客户端接入：登记连接并确保转码进程在跑。"""
        self._clients[cam] = self._clients.get(cam, 0) + 1
        watch = self._watch.pop(cam, None)
        if watch:
            watch.cancel()
        return await self.ensure(cam)

    def release(self, cam: str) -> None:
        """客户端断开：连接数归零时启动保活计时。"""
        n = self._clients.get(cam, 0) - 1
        self._clients[cam] = max(0, n)
        _LOGGER.info("cam live client released: %s (clients=%d)", cam, self._clients[cam])
        if n <= 0:
            self._schedule_idle_stop(cam)

    async def ensure(self, cam: str) -> asyncio.subprocess.Process:
        """确保该摄像头的 ffmpeg 转码进程在跑，返回进程对象。"""
        key = self.streams.get(cam)
        if not key:
            raise ValueError(f"unknown camera {cam}")

        # 有人在看（或刚断开还在保活期）就不重启
        proc = self._procs.get(cam)
        if proc is not None and proc.returncode is None:
            return proc

        cmd = [
            self.ffmpeg, "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp",
            "-i", self.rtsp.format(cam=key),
            "-q:v", "6",
            "-f", "mjpeg",
            "-",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._procs[cam] = proc
        _LOGGER.info("cam live started: %s (go2rtc %s)", cam, key)

        # asyncio.subprocess.Process 没有 add_done_callback（那是 subprocess.P 的），
        # 用 returncode 惰性判断进程是否已退出即可。
        return proc

    def _schedule_idle_stop(self, cam: str) -> None:
        """客户端断开后延迟停止转码。"""

        async def _idle():
            try:
                await asyncio.sleep(self.IDLE_TIMEOUT)
            except asyncio.CancelledError:
                return
            # 注意：不能直接调 self.stop()——它会 cancel 掉当前这个 _idle 任务，
            # 导致 await proc.wait() 被 CancelledError 打断，进程永远收不掉。
            await self._kill(cam)
            _LOGGER.info("cam live idle stopped: %s", cam)

        old = self._watch.pop(cam, None)
        if old:
            old.cancel()
        self._watch[cam] = asyncio.create_task(_idle())

    async def _kill(self, cam: str) -> None:
        """真正结束 ffmpeg 进程（不碰 watch 任务）。"""
        proc = self._procs.pop(cam, None)
        if proc and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            except asyncio.CancelledError:
                # 等待期间被取消：仍要确保进程被杀掉
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                raise
            _LOGGER.info("cam live stopped: %s", cam)

    async def stop(self, cam: str) -> None:
        watch = self._watch.pop(cam, None)
        if watch:
            watch.cancel()
        await self._kill(cam)

    async def stop_all(self) -> None:
        for cam in list(self._procs):
            await self.stop(cam)


async def register(hass):
    """把实时流 HTTP 端点挂到 HA 的 aiohttp app（幂等）。"""
    from . import site_config

    cfg = site_config.cam_live(hass)
    if not (cfg.get("streams") or {}):
        # 没有配置摄像头（既没有「摄像头」条目，也没有 local_site.py）：不挂端点
        _LOGGER.debug("cam_live: 未配置摄像头，跳过实时流端点")
        return
    app = hass.http.app
    holder = hass.data.setdefault(DOMAIN, {})
    if holder.get("_cam_live_route"):
        return

    manager = LiveManager(cfg)
    holder["_cam_live_manager"] = manager

    from aiohttp import web

    async def handler(request: web.Request) -> web.StreamResponse:
        cam = request.query.get("cam") or manager.default_cam
        if cam not in manager.streams:
            raise web.HTTPBadRequest(text=f"unknown camera {cam}")

        try:
            proc = await manager.acquire(cam)
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("cam live start failed for %s: %s", cam, e)
            raise web.HTTPServiceUnavailable(text=str(e)[:120])

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=--frameboundary",
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )
        await resp.prepare(request)

        if proc.stdout is None:
            return resp

        buf = b""
        try:
            while True:
                # 带超时地读：客户端断开后 transport 会关闭，这里能及时退出，
                # 否则 read() 会一直阻塞，finally 里的 release 永远不执行。
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(16384), timeout=2.0)
                except asyncio.TimeoutError:
                    if request.transport is None or request.transport.is_closing():
                        break
                    continue
                if not chunk:
                    break
                buf += chunk
                # 只转发完整 JPEG 帧（FFD8 ... FFD9），避免半张图
                while True:
                    s = buf.find(JPEG_SOI)
                    if s < 0:
                        buf = b""
                        break
                    e = buf.find(JPEG_EOI, s + 2)
                    if e < 0:
                        buf = buf[s:]
                        break
                    frame = buf[s:e + 2]
                    buf = buf[e + 2:]
                    # multipart/x-mixed-replace 必须带 boundary 分隔帧头，
                    # 否则浏览器按裸 JPEG 解析会失败（只有 Content-Type 不够）
                    head = (
                        b"--frameboundary\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                    )
                    await resp.write(head)
                    await resp.write(frame)
                    await resp.write(b"\r\n")
                if request.transport is None or request.transport.is_closing():
                    break
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            _LOGGER.debug("cam live stream closed (%s): %s", cam, e)
        finally:
            # 客户端断开（连接数归零）后启动保活计时，超时再停转码。
            # 前端每 10 秒轮询重绘一次卡片 DOM 会短暂断连，保活期避免重启 ffmpeg。
            try:
                manager.release(cam)
            except Exception:
                pass
        return resp

    app.router.add_get(PATH, handler)
    holder["_cam_live_route"] = True
    _LOGGER.info("cam live endpoint registered: %s", PATH)
