"""Offline unit tests for washer.py start timing (no HA deps).

Key regression guard: this washer reports progress=weight from power-on all the
way until wash begins (~100s after start). Waiting for "weight" to clear is
wrong and breaks every start; the bridge must send start as soon as power is
acknowledged and status is standby/idle, and must never wait a fixed 30s.

Run: python _test_washer_ready.py
"""
import asyncio
import sys
import time
import types

# ---- stub external modules ------------------------------------------------
vol = types.ModuleType("voluptuous")
vol.Schema = lambda *a, **k: (lambda v: v)
vol.Optional = lambda *a, **k: a[0] if a else "optional"
vol.All = lambda *a: (lambda v: v)
vol.Coerce = lambda t: (lambda v: v)
vol.Range = lambda **k: (lambda v: v)
sys.modules["voluptuous"] = vol

ha = types.ModuleType("homeassistant")
ha.__path__ = []
core = types.ModuleType("homeassistant.core")
class HomeAssistant: pass
class ServiceCall: pass
class SupportsResponse:
    OPTIONAL = 1
core.HomeAssistant = HomeAssistant
core.ServiceCall = ServiceCall
core.SupportsResponse = SupportsResponse
ha.core = core
sys.modules["homeassistant"] = ha
sys.modules["homeassistant.core"] = core

exc = types.ModuleType("homeassistant.exceptions")
class HomeAssistantError(Exception):
    pass
exc.HomeAssistantError = HomeAssistantError
sys.modules["homeassistant.exceptions"] = exc
ha.exceptions = exc

helpers = types.ModuleType("homeassistant.helpers")
helpers.__path__ = []
cv = types.ModuleType("homeassistant.helpers.config_validation")
cv.string = str
cv.boolean = bool
helpers.config_validation = cv
sys.modules["homeassistant.helpers"] = helpers
sys.modules["homeassistant.helpers.config_validation"] = cv

# ---- fake package so `from . import site_config` works --------------------
pkg = types.ModuleType("custom_components.xiaomi_voice_bridge")
pkg.__path__ = []
site = types.ModuleType("custom_components.xiaomi_voice_bridge.site_config")
site.washer_devices = lambda hass: [{"device_id": "123", "program": ""}]
site.washer = lambda hass: {}
pkg.site_config = site
sys.modules["custom_components"] = types.ModuleType("custom_components")
sys.modules["custom_components.xiaomi_voice_bridge"] = pkg
sys.modules["custom_components.xiaomi_voice_bridge.site_config"] = site

import importlib.util
spec = importlib.util.spec_from_file_location(
    "custom_components.xiaomi_voice_bridge.washer",
    "custom_components/xiaomi_voice_bridge/washer.py",
)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


class FrameDev:
    """Device whose attributes come from per-poll frames.

    A new frame is selected on each status poll after the first, matching the
    order attribute reads happen inside _wait_until_ready. set_attribute power
    updates the base so simple powered-on paths need only one frame.
    """

    def __init__(self, frames=None, base=None):
        self.frames = frames or [{}]
        self.idx = 0
        self._polled = False
        self.base = {
            "power": True,
            "status": "idle",
            "progress": "idle",
            "program": "water_mixed_wash",
            "temperature": "30",
            "dehydration_speed": "800",
            "water_level": "auto",
            "wash_time": 0,
            "dehydration_time": 0,
            "mode": "normal",
        }
        if base:
            self.base.update(base)
        self._attributes = dict(self.base)
        self.sent = []

    def get_attribute(self, a):
        if a == "status":
            if self._polled:
                self.idx = min(self.idx + 1, len(self.frames) - 1)
            self._polled = True
        frame = self.frames[min(self.idx, len(self.frames) - 1)]
        return frame.get(a, self.base.get(a))

    def set_attribute(self, attr, value):
        self.sent.append((attr, value))
        if attr == "power":
            self.base["power"] = value


class Call:
    def __init__(self, data):
        self.data = data


passed = 0

def check(label, cond):
    global passed
    assert cond, label
    passed += 1
    print("PASS", label)


def run(coro):
    return asyncio.run(coro)


# 1) 上电后 progress 仍为 weight、status=standby：立即就绪，不能等 weight 消失
dev = FrameDev([{"power": True, "status": "standby", "progress": "weight"}])
status, prog = run(w._wait_until_ready(dev, min_delay=0, timeout=1))
check("weight 中仍立即就绪", status == "standby" and prog == "weight")

# 2) 轮询等待开机确认：power 未上报前不返回，确认后立刻返回
dev = FrameDev([
    {"power": False, "status": "idle"},
    {"power": False, "status": "idle"},
    {"power": True, "status": "standby", "progress": "weight"},
], base={"power": False})
status, prog = run(w._wait_until_ready(dev, min_delay=0, timeout=1))
check("轮询到 power=True 即返回", status == "standby" and prog == "weight")
check("没有多余等待帧", dev.idx == 2)

# 3) 等待期间机器已被启动 -> 立刻返回 start 供上层拒绝重复下发
dev = FrameDev([{"power": True, "status": "start", "progress": "weight"}])
status, _ = run(w._wait_until_ready(dev, min_delay=0, timeout=1))
check("运行中提前返回", status == "start")

# 4) 故障状态 -> 抛错，不启动
dev = FrameDev([{"power": True, "status": "fault"}])
try:
    run(w._wait_until_ready(dev, min_delay=0, timeout=1))
    check("fault 未中止", False)
except HomeAssistantError as e:
    check("fault 被识别", "故障" in str(e))

# 5) 预约延时 -> 抛错
dev = FrameDev([{"power": True, "status": "delay"}])
try:
    run(w._wait_until_ready(dev, min_delay=0, timeout=1))
    check("delay 未中止", False)
except HomeAssistantError as e:
    check("delay 被识别", "预约" in str(e))

# 6) 一直未确认开机 -> 超时报错，不无限阻塞
dev = FrameDev([{"power": False, "status": "idle"}], base={"power": False})
try:
    run(w._wait_until_ready(dev, min_delay=0, timeout=0.05))
    check("未确认开机未超时", False)
except HomeAssistantError as e:
    check("未确认开机超时", "未确认" in str(e))

# 7) 运行/暂停中拒绝（force=False）
for st in ("start", "pause"):
    dev = FrameDev([{"progress": "wash", "status": st}])
    w._find_device = lambda hass, dev_id=None, _d=dev: _d
    try:
        run(w._handle_washer_start(object(), Call({"program": "混合洗"})))
        check(f"{st} 未拒绝", False)
    except HomeAssistantError as e:
        check(f"{st} 被拒绝", "运行" in str(e))
    check(f"{st} 未下发 start", ("start", True) not in dev.sent)

# 8) 已开机且空闲 -> 直接下发 start=True 且 overrides 生效
dev = FrameDev([{"progress": "idle", "status": "idle"}])
w._find_device = lambda hass, dev_id=None, _d=dev: _d
res = run(w._handle_washer_start(object(), Call({"program": "混合洗"})))
check("正常启动 ok", res.get("ok") and res.get("started"))
check("下发了 start=True", ("start", True) in dev.sent)
check("overrides 带 program", res.get("overrides", {}).get("program") == "water_mixed_wash")
check("未重复发 power", ("power", True) not in dev.sent)

# 9) 未开机：先 power，确认后立刻 start（power_delay=0 不应变 5s）
dev = FrameDev([{"progress": "weight", "status": "standby"}], base={"power": False})
w._find_device = lambda hass, dev_id=None, _d=dev: _d
t0 = time.monotonic()
res = run(w._handle_washer_start(object(), Call({"program": "混合洗", "power_delay": 0})))
dt = time.monotonic() - t0
check("未开机先 power", ("power", True) in dev.sent)
check("之后才 start", dev.sent.index(("power", True)) < dev.sent.index(("start", True)))
check("未开机启动 ok", res.get("started") is True)
check("power_delay=0 不等待 5s", dt < 0.5)

# 10) 开机后报故障 -> 中止并把电源关回
dev = FrameDev([{"progress": "idle", "status": "fault"}], base={"power": False, "status": "fault"})
w._find_device = lambda hass, dev_id=None, _d=dev: _d
try:
    run(w._handle_washer_start(object(), Call({"program": "混合洗", "power_delay": 0})))
    check("开机后故障未中止", False)
except HomeAssistantError as e:
    check("开机后故障被中止", "故障" in str(e))
check("故障不下发 start", ("start", True) not in dev.sent)
check("故障关回电源", dev.sent[-1] == ("power", False))

# 11) 确认开机期间被启动 -> 拒绝重复下发且不发 start
dev = FrameDev([
    {"power": False, "status": "idle"},
    {"power": True, "status": "start", "progress": "weight"},
], base={"power": False})
w._find_device = lambda hass, dev_id=None, _d=dev: _d
try:
    run(w._handle_washer_start(object(), Call({"program": "混合洗", "power_delay": 0})))
    check("被抢先启动未拒绝", False)
except HomeAssistantError as e:
    check("被抢先启动被拒绝", "未重复下发" in str(e))
check("被抢先时没发 start", ("start", True) not in dev.sent)

print(f"\nALL {passed} CHECKS PASSED")
