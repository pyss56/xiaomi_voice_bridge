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

INTENTS = ("control", "state", "music", "qa", "hint")
MAX_TEXT = 500
MAX_HISTORY = 6
MAX_ITEM = 200

_SYSTEM_TMPL = """你是智能家居文字助手「AI 助手」的意图理解层。只负责理解用户这句话，不要执行任何操作、不要调用工具。
严格只输出一个 JSON 对象（不要 Markdown 代码块、不要解释），字段固定为：
{{"intent":"...","room":"","speaker":"","command":"","answer":""}}

intent 只能是以下之一：
- "control"：要求改变设备状态（打开/关闭/调温/设模式/定时/启动或取消洗衣机等）。
- "state"：询问家中设备或电器的当前状态（是否开着、哪些在运行、当前/设定温度等）。
- "music"：要求播放音乐/点歌/切歌/暂停/调音量等音箱播放类操作。点歌不需要说出具体歌名（如「放首歌」「随便放点音乐」），只要指明了音箱或房间就是 music。
- "qa"：普通问答、知识、闲聊、天气等，不需要操作设备，也不是查询家中设备状态。
- "hint"：属于 control 或 music，但缺少执行所需的目标（control 没说房间/设备；music 没说由哪台音箱/哪个房间播放）。

规则：
1. room：仅当当前句或紧邻上下文能确定时才填，只能取这些房间名之一：{rooms}；无法确定填空字符串，不要猜。
2. speaker：仅当用户点名了某台音箱时才填，只能取这些名称之一：{speakers}；无法确定留空。
3. command：intent 为 control / state / music 时，把用户这句话改写成一句简洁明确的普通话指令（补全省略的房间/设备/目标，保留数值、模式、设备名）；intent 为 qa / hint 时留空。
4. answer：intent 为 hint 时给出一句简短中文提示，说明需要补充什么；其他情况留空。
5. 至于设备状态数值不要编造，系统会另行读取；「家里有哪些电器在运行/开着」属于 state。
6. 用户只是打招呼、问天气、问知识、聊天，一律 qa。
只输出 JSON。"""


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
        return {"ok": False, "error": "llm_failed"}

    if not isinstance(msg, dict):
        return {"ok": False, "error": "llm_unavailable"}
    obj = _extract_json(msg.get("content"))
    if not obj:
        _LOGGER.warning("assistant_intent: non-JSON reply: %s", str(msg.get("content"))[:240])
        return {"ok": False, "error": "bad_json"}

    intent = str(obj.get("intent") or "").strip().lower()
    if intent not in INTENTS:
        intent = "qa" if intent not in ("control", "music", "state", "hint") else intent

    room = _clean(obj.get("room"), 40)
    if room and room not in rooms:
        room = ""
    speaker = _clean(obj.get("speaker"), 60)
    if speakers and speaker and speaker not in speakers:
        speaker = ""
    # drop hallucinated targets that are not offered
    return {
        "ok": True,
        "intent": intent,
        "room": room,
        "speaker": speaker,
        "command": _clean(obj.get("command"), 200),
        "answer": _clean(obj.get("answer"), 300),
    }
