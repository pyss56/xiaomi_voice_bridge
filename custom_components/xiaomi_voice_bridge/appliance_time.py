"""Chinese time-expression parser for appliance schedules.

Pure stdlib and free of Home Assistant imports so it can be unit-tested with
plain Python. `parse()` takes an utterance such as "明天早上六点半开始洗衣服"
and returns an absolute local datetime; the caller (HA service / automation)
decides what to do with it.

Deliberate limits:
- only dates within the next 7 days are accepted;
- a time that already passed *today* is reported via `past=True` instead of
  silently rolling to tomorrow -- the caller asks the user to confirm;
- no seconds precision, no timezone handling (input_datetime is naive local).
"""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta

CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
    "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
WEEKDAY_CHARS = "一二三四五六日"
WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

MAX_DAYS_AHEAD = 7


def _cn_digit(text: str) -> int | None:
    return CN_DIGITS.get(text) if len(text) == 1 else None


def _cn_number(text: str) -> int | None:
    """Parse 0-99 written as digits or Chinese numerals (十/十五/二十三)."""
    text = (text or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _cn_digit(left) if left else 1
        ones = _cn_digit(right) if right else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    return _cn_digit(text)


def _normalize(text: str) -> str:
    """Lowercase, strip spaces, full-width -> ASCII, Chinese numerals -> digits.

    Numerals are only converted when they directly precede a time unit, so a
    word such as 洗衣机 or 一起 is never touched.
    """
    t = (text or "").strip().lower()
    t = t.replace("：", ":").replace("、", "").replace("，", "").replace(",", "")
    for src, dst in (
        ("０", "0"), ("１", "1"), ("２", "2"), ("３", "3"), ("４", "4"),
        ("５", "5"), ("６", "6"), ("７", "7"), ("８", "8"), ("９", "9"),
    ):
        t = t.replace(src, dst)
    t = re.sub(r"\s+", "", t)

    def _repl(match: re.Match) -> str:
        num = _cn_number(match.group(1))
        return str(num) if num is not None else match.group(1)

    return re.sub(r"([零〇一二两三四五六七八九十]{1,3})(?=[点时分个钟])", _repl, t)


def _label(dt: datetime, now: datetime) -> str:
    days = (dt.date() - now.date()).days
    if days == 0:
        day = "今天"
    elif days == 1:
        day = "明天"
    elif days == 2:
        day = "后天"
    else:
        day = "周" + WEEKDAY_CHARS[dt.weekday()] + " " + dt.strftime("%m月%d日")
    return f"{day} {dt.strftime('%H:%M')}"


def parse(text: str, now: datetime) -> dict:
    """Parse an utterance into {"ok", "datetime", "label", "past"} or an error.

    Error reasons: no_text | no_time | bad_time | too_far.
    """
    if not text or not str(text).strip():
        return {"ok": False, "reason": "no_text", "message": "没有听到内容"}

    t = _normalize(text)

    # 1) Relative offsets: 半小时后 / 2小时后 / 10分钟后
    rel = re.search(r"半\s*个?\s*(?:小时|钟头)\s*后", t)
    if rel:
        return _ok(now + timedelta(minutes=30), now)

    rel = re.search(r"(\d{1,3})\s*个?\s*(?:小时|钟头)\s*(半)?\s*后", t)
    if rel:
        minutes = int(rel.group(1)) * 60 + (30 if rel.group(2) else 0)
        return _ok(now + timedelta(minutes=minutes), now)

    rel = re.search(r"(\d{1,3})\s*分钟?\s*后", t)
    if rel:
        return _ok(now + timedelta(minutes=int(rel.group(1))), now)

    # 2) Date part
    day_offset = None
    weekday = None
    next_week = False
    if "大后天" in t:
        day_offset = 3
    elif "后天" in t:
        day_offset = 2
    elif any(k in t for k in ("明天", "明早", "明晚", "明日", "明儿")):
        day_offset = 1
    elif any(k in t for k in ("今天", "今晚", "今早", "今日")):
        day_offset = 0
    else:
        m = re.search(r"(下)?(?:周|星期|礼拜)([一二三四五六日天])", t)
        if m:
            next_week = bool(m.group(1))
            weekday = WEEKDAY_MAP[m.group(2)]

    # Explicit month/day is intentionally rejected instead of being silently
    # scheduled onto the wrong date (7-day window makes it easy to get wrong).
    if re.search(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]", t):
        return {"ok": False, "reason": "unsupported_date",
                "message": "暂时只会听今天、明天、后天和周几"}

    # 3) Clock time
    m = re.search(r"(\d{1,2})\s*[:点时]\s*(半|一刻|三刻|\d{1,2})?\s*分?", t)
    if not m:
        return {"ok": False, "reason": "no_time", "message": "没有听到具体时间"}
    hour = int(m.group(1))
    token = m.group(2)
    if token == "半":
        minute = 30
    elif token == "一刻":
        minute = 15
    elif token == "三刻":
        minute = 45
    elif token:
        minute = int(token)
    else:
        minute = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return {"ok": False, "reason": "bad_time", "message": "时间不合理"}

    # 4) Period of day -> 24h
    if "凌晨" in t:
        if hour == 12:
            hour = 0
    elif "中午" in t:
        if hour < 6:
            hour += 12
    elif any(k in t for k in ("下午", "傍晚")):
        if hour < 12:
            hour += 12
    elif any(k in t for k in ("晚上", "夜里", "今夜", "明晚", "今晚")):
        if hour == 12:  # 晚上12点 = midnight
            hour = 0
        elif hour < 12:
            hour += 12
    elif any(k in t for k in ("早上", "早晨", "上午", "明早", "今早")):
        if hour == 12:
            hour = 0

    # 5) Combine
    if day_offset is not None:
        base = now.date() + timedelta(days=day_offset)
    elif weekday is not None:
        if next_week:
            # 下周X = X of the next Monday-started week (下周五 from a Thursday
            # is +8 days, which the 7-day window then rejects on purpose).
            monday_this_week = now.date() - timedelta(days=now.weekday())
            base = monday_this_week + timedelta(days=7 + weekday)
        else:
            base = now.date() + timedelta(days=(weekday - now.weekday()) % 7)
    else:
        base = now.date()

    dt = datetime.combine(base, time(hour, minute))

    # 周X without a date word means the next occurrence, never a past day.
    if weekday is not None and dt < now:
        dt += timedelta(days=7)

    if dt > now + timedelta(days=MAX_DAYS_AHEAD):
        return {"ok": False, "reason": "too_far", "message": "只能设定 7 天内的任务"}

    return _ok(dt, now, past=dt < now)


def _ok(dt: datetime, now: datetime, past: bool = False) -> dict:
    return {
        "ok": True,
        "datetime": dt.strftime("%Y-%m-%d %H:%M:00"),
        "label": _label(dt, now),
        "past": past,
    }
