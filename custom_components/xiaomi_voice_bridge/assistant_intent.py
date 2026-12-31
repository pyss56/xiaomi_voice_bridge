"""AI intent understanding for the text assistant panel.

The panel sends every user utterance here *before* deciding what to do. One
chat-model call classifies it into a strict intent and extracts slots
(room / speaker / normalized command). Execution itself stays deterministic:
the panel routes by the returned intent, validates every target against its
own whitelist, and HA automations / the voice bridge do the actual work. The
model never receives tools and never touches devices.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

_LOGGER = logging.getLogger(__name__)

INTENTS = ("control", "state", "music", "qa", "hint", "device_info")
MAX_TEXT = 500
MAX_HISTORY = 6
MAX_ITEM = 200

# 设备信息类问句的兜底识别：LLM 不可用时仍可直接查设备/实体注册表回答型号等
_INFO_RE = re.compile(
    r"(型号|牌子|品牌|制造商|生产商|厂商|参数|规格|固件|硬件版本|软件版本|什么设备|哪款|哪个型号|什么版本)"
)
# 计划/待执行任务查询：统一由助手读 HA 原生 sensor.planned_appliances 作答，
# 不交给通用问答引擎猜；排除「取消/添加/修改计划」这类写操作。
_PLAN_QUERY_RE = re.compile(
    r"(计划中的|待执行|待办|家电计划|洗衣计划|已排|排了.*计划|有哪些计划|查看计划|检查计划|计划列表|计划概览)"
)
_PLAN_WRITE_RE = re.compile(r"(取消|删除|清空|添加|新增|排一条|改为|修改|设定|重排)")
_FILLER_RE = re.compile(r"(请问|请|帮我|我想知道|想知道|一下|家里|我家|这个|那个|这台|那台|的|了|呢|吗|啊|呀|是|什么|啥|哪个|哪款|哪家)")

_SYSTEM_TMPL = """你是智能家居文字助手「AI 助手」的意图理解层。只负责理解用户这句话，不要执行任何操作、不要调用工具。
严格只输出一个 JSON 对象（不要 Markdown 代码块、不要解释），字段固定为：
{{"intent":"...","room":"","speaker":"","device":"","command":"","answer":""}}

intent 只能是以下之一：
- "control"：要求改变设备状态（打开/关闭/调温/设模式/定时/启动或取消洗衣机等）。
- "state"：询问家中设备或电器的当前状态（是否开着、哪些在运行、当前/设定温度等），以及查询已排定的计划/待执行的家电任务（如「帮我检查计划中的执行任务」「有哪些待执行的计划」「计划概览」）。这类计划查询由系统读取 HA 计划传感器作答，不是普通问答。
- "device_info"：询问家中某个设备的型号、品牌/厂商、规格参数、固件版本、是哪款设备等静态信息（如「楼上客厅插座是什么型号」「洗衣机什么牌子」）。这不是查询运行状态，也不是控制。
- "music"：要求播放音乐/点歌/切歌/暂停/调音量等音箱播放类操作。点歌不需要说出具体歌名（如「放首歌」「随便放点音乐」），只要指明了音箱或房间就是 music。
- "qa"：普通问答、知识、闲聊、天气等，不需要操作设备，也不是查询家中设备状态或设备型号。
- "hint"：属于 control 或 music，但缺少执行所需的目标（control 没说房间/设备；music 没说由哪台音箱/哪个房间播放）。

规则：
1. room：仅当当前句或紧邻上下文能确定时才填，只能取这些房间名之一：{rooms}；无法确定填空字符串，不要猜。
2. speaker：仅当用户点名了某台音箱时才填，只能取这些名称之一：{speakers}；无法确定留空。
3. device：intent 为 device_info 时，填用户提到的设备名称/类型（尽量保留原词，如「楼上客厅插座」「空调」「洗衣机」）；其他情况留空。
4. command：intent 为 control / state / music 时，把用户这句话改写成一句简洁明确的普通话指令（补全省略的房间/设备/目标，保留数值、模式、设备名）；intent 为 qa / hint / device_info 时留空。
5. answer：intent 为 hint 时给出一句简短中文提示，说明需要补充什么；其他情况留空（device_info 的答案由系统查设备注册表生成，不要编造）。
6. 设备状态数值、型号参数不要编造，系统会另行读取；「家里有哪些电器在运行/开着」属于 state。
7. 用户只是打招呼、问天气、问知识、聊天，一律 qa。
只输出 JSON。"""


def _norm_text(value):
    """归一化用于名称匹配：去空白/标点/括号并转小写。"""
    s = str(value or "").lower()
    s = re.sub(r"[（(【\[].*?[）)】\]]", "", s)
    return re.sub(r"[\s\-_—·,，。.、；;：:？?！!\"'“”‘’/\\]+", "", s)


def _strip_area(name, area):
    s = re.sub(r"[（(].*?[）)]", "", str(name or "")).strip()
    if area:
        s = s.replace(area, "").strip()
    return s or str(name or "").strip()


def _clean_sw(value):
    return re.sub(r"\s+", " ", re.sub(r"[^\x20-\x7e]", "", str(value or ""))).strip()


def _lookup_device_info(hass, text, room="", device=""):
    """按用户原句在 HA 设备/区域注册表中查找匹配设备，返回型号等静态信息。

    只读注册表，不操作设备；匹配不到返回 None，由调用方降级。
    """
    try:
        from homeassistant.helpers import area_registry as ar
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        dev_reg = dr.async_get(hass)
        ent_reg = er.async_get(hass)
        area_reg = ar.async_get(hass)
        areas = {a.id: a.name for a in area_reg.async_list_areas()}

        q = _norm_text(text)
        # 去掉口语虚词再比一次，让「客厅的灯」能匹配「客厅灯」
        q_simple = _FILLER_RE.sub("", q)
        room_norm = _norm_text(room)
        dev_norm = _norm_text(device)
        if not q:
            return None
        area_norms = {_norm_text(a) for a in areas.values() if a}

        scored = []
        for dev in dev_reg.devices.values():
            if getattr(dev, "disabled_by", None):
                continue
            area = areas.get(dev.area_id, "")
            area_norm = _norm_text(area)
            user_name = str(dev.name_by_user or "").strip()
            raw_name = str(dev.name or "").strip()
            base = _strip_area(user_name or raw_name, area)
            un, rn, bn = _norm_text(user_name), _norm_text(raw_name), _norm_text(base)
            names = {user_name, raw_name, base}
            if area and base:
                names.add(area + base)
            # 实体完整友好名也作为名称线索（不要截取前缀，否则「客厅 xx」会退化成只匹配房间名）
            try:
                for ent in er.async_entries_for_device(ent_reg, dev.id):
                    st = hass.states.get(ent.entity_id)
                    fn = st.attributes.get("friendly_name") if st else None
                    if fn:
                        names.add(fn)
            except Exception:  # noqa: BLE001 - 实体缺失不影响注册表信息
                pass

            best = 0
            for nm in names:
                nn = _norm_text(nm)
                # 单字类型词（如「灯」）太泛，仅靠区域+类型组合（如「客厅灯」）命中
                if len(nn) < 2 or nn in area_norms:
                    continue
                if nn not in q and nn not in q_simple:
                    continue
                # 名称越长越具体：完整设备名明显压过「空调」「插座」这类泛称
                sc = 20 * len(nn) + 20
                if user_name and nn == un:
                    sc += 30
                if raw_name and nn == rn:
                    sc += 5
                if base and nn == bn and len(nn) <= 3:
                    sc -= 15
                if sc > best:
                    best = sc
            # 只有名称本身命中后，设备槽位与房间才作为加权；不能仅凭房间/单字类型命中
            if best > 0:
                if dev_norm and len(bn) >= 2 and (dev_norm in bn or bn in dev_norm):
                    best += 4
                if room_norm and area_norm and (room_norm in area_norm or area_norm in room_norm):
                    best += 5
                scored.append((best, dev, area))

        if not scored:
            return None
        top = max(s[0] for s in scored)
        # 仅保留与最高分同档的设备，避免「楼上客厅插座」同时列出所有插座
        picked = [s for s in scored if s[0] >= top - 4]

        # 同一实体被多个集成重复接入时按（区域、型号）合并，只答一次
        merged = {}
        order = []
        for _, dev, area in picked:
            key = (dev.area_id or "", (dev.model or "").strip().lower())
            if key not in merged:
                merged[key] = {
                    "name": dev.name_by_user or _display_name(dev, area),
                    "area": area,
                    "model": str(dev.model or "").strip(),
                    "manufacturer": [],
                    "sw_version": [],
                }
                order.append(key)
            item = merged[key]
            manuf = str(dev.manufacturer or "").strip()
            if manuf and manuf not in item["manufacturer"]:
                item["manufacturer"].append(manuf)
            sw = _clean_sw(dev.sw_version)
            if sw and sw not in item["sw_version"]:
                item["sw_version"].append(sw)

        matches = []
        parts = []
        total = len(order)
        for key in order[:6]:
            item = merged[key]
            name = item["name"] or "未命名设备"
            label = name if (not item["area"] or item["area"] in name) else f"{item['area']}{name}"
            model = item["model"] or "未登记型号"
            extras = []
            if item["manufacturer"]:
                extras.append("品牌：" + " / ".join(item["manufacturer"]))
            if item["sw_version"]:
                extras.append("固件：" + " / ".join(item["sw_version"]))
            seg = f"「{label}」型号：{model}" + ("（" + "，".join(extras) + "）" if extras else "")
            parts.append(seg)
            matches.append({
                "name": name,
                "area": item["area"],
                "model": item["model"],
                "manufacturer": " / ".join(item["manufacturer"]),
                "sw_version": " / ".join(item["sw_version"]),
            })
        for key in order[6:]:
            item = merged[key]
            matches.append({
                "name": item["name"] or "未命名设备",
                "area": item["area"],
                "model": item["model"],
                "manufacturer": " / ".join(item["manufacturer"]),
                "sw_version": " / ".join(item["sw_version"]),
            })

        if total == 1:
            answer = parts[0] + "。"
        else:
            answer = f"找到 {total} 个相关设备：" + "；".join(parts)
            if total > len(parts):
                answer += f" 等（仅列出前 {len(parts)} 个，可补充房间或设备名缩小范围）"
            answer += "。"
        return {"answer": answer[:500], "matches": matches}
    except Exception as err:  # noqa: BLE001 - 注册表不可用时降级
        _LOGGER.warning("assistant_intent: device lookup failed: %s", err)
        return None


def _display_name(dev, area):
    raw = re.sub(r"[（(].*?[）)]", "", str(dev.name or "")).strip()
    if area and raw:
        return raw if area in raw else area + raw
    return raw or str(dev.name or "").strip()


def _as_list(value):
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str):
        return [x.strip() for x in re.split(r"[,，、;；\n]", value) if x.strip()]
    return []


def _clean(value, limit=MAX_TEXT):
    return str(value or "").strip()[:limit]


def _history_block(history):
    items = history if isinstance(history, (list, tuple)) else ([history] if history else [])
    lines = []
    for item in items[-MAX_HISTORY:]:
        s = _clean(item, MAX_ITEM)
        if s:
            lines.append(s)
    if not lines:
        return ""
    return "最近的对话（仅用于理解指代关系，不要复述）：\n" + "\n".join(lines) + "\n\n"


def _extract_json(text):
    raw = str(text or "").strip()
    if not raw:
        return None
    # tolerate ```json fences or stray prose around the object
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S | re.I)
    if fence:
        raw = fence.group(1)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(raw[start:end + 1])
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


async def understand(hass, cfg, data):
    """Classify one utterance. Returns a plain dict, never raises."""
    text = _clean(data.get("text"))
    if not text:
        return {"ok": False, "error": "empty_text"}

    rooms = _as_list(data.get("rooms")) or ["主卧", "客厅", "次卧", "书房", "楼上", "玄关", "全屋"]
    speakers = _as_list(data.get("speakers")) or []
    system = _SYSTEM_TMPL.format(
        rooms=" / ".join(rooms),
        speakers=" / ".join(speakers) if speakers else "（当前没有可点名音箱）",
    )
    user = _history_block(data.get("history")) + "用户这句话：" + text

    try:
        from . import ai_music

        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        msg = await ai_music._llm_request(hass, cfg, messages, temperature=0.0)
        if not isinstance(msg, dict):
            # one short retry absorbs transient upstream 429 bursts
            await asyncio.sleep(0.8)
            msg = await ai_music._llm_request(hass, cfg, messages, temperature=0.0)
    except Exception as err:  # noqa: BLE001 - callers fall back to keyword rules
        _LOGGER.warning("assistant_intent: LLM call failed: %s", err)
        return _fallback_local(hass, text)

    if not isinstance(msg, dict):
        return _fallback_local(hass, text)
    obj = _extract_json(msg.get("content"))
    if not obj:
        _LOGGER.warning("assistant_intent: non-JSON reply: %s", str(msg.get("content"))[:240])
        return _fallback_local(hass, text)

    intent = str(obj.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        intent = "qa" if intent not in ("control", "music", "state", "hint") else intent

    # 计划查询确定性兜底：模型误判成 qa 时也归到 state，由面板读同一份计划传感器作答
    if intent == "qa" and _PLAN_QUERY_RE.search(text) and not _PLAN_WRITE_RE.search(text):
        intent = "state"
        command = command or text

    room = _clean(obj.get("room"), 40)
    if room and room not in rooms:
        room = ""
    speaker = _clean(obj.get("speaker"), 60)
    if speakers and speaker and speaker not in speakers:
        speaker = ""
    device = _clean(obj.get("device"), 60)
    command = _clean(obj.get("command"), 200)
    answer = _clean(obj.get("answer"), 300)

    # 设备型号/参数类问题：由注册表确定性查询作答，模型只负责分类，不编造型号
    if intent == "device_info":
        info = _lookup_device_info(hass, text, room, device)
        if info:
            return {
                "ok": True,
                "intent": "device_info",
                "room": room,
                "speaker": speaker,
                "device": device,
                "command": "",
                "answer": str(info.get("answer") or "")[:500],
                "matches": info.get("matches") or [],
            }
        return {
            "ok": True,
            "intent": "device_info",
            "room": room,
            "speaker": speaker,
            "device": device,
            "command": "",
            "answer": "没有找到与「" + text[:60] + "」匹配的设备，请确认房间或设备名称。",
        }

    # drop hallucinated targets that are not offered
    return {
        "ok": True,
        "intent": intent,
        "room": room,
        "speaker": speaker,
        "device": device,
        "command": command,
        "answer": answer,
    }


def _fallback_local(hass, text):
    """LLM 不可用时的确定性兜底：型号/品牌查注册表，计划查询交面板读计划传感器。"""
    if _INFO_RE.search(text or ""):
        info = _lookup_device_info(hass, text)
        if info:
            return {
                "ok": True,
                "intent": "device_info",
                "room": "",
                "speaker": "",
                "device": "",
                "command": "",
                "answer": str(info.get("answer") or "")[:500],
                "matches": info.get("matches") or [],
            }
    if _PLAN_QUERY_RE.search(text or "") and not _PLAN_WRITE_RE.search(text or ""):
        return {
            "ok": True,
            "intent": "state",
            "room": "",
            "speaker": "",
            "device": "计划",
            "command": text,
            "answer": "",
        }
    return {"ok": False, "error": "llm_failed"}
