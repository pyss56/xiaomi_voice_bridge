"""电视语音投屏：把小爱口令转成 NAS 播放器后端的 DLNA 投屏/控制请求。

设计要点（1.10.0）：
- 只认「带大屏意图」的句子：含电视关键词（默认 电视/投屏/大屏）+ 播放类动词
  或明确控制词（暂停/继续/停止投屏），避免和点歌「播放 XX」抢指令；
- 实际搜索片库、选剧集/集数、SSDP 找电视、下发 SOAP 全部在后端
  `/api/voice/cast` 与 `/api/dlna/control` 完成，本模块只做口令解析 + HTTP 调用，
  从而复用同一条转码/字幕烧录/续播链路；
- 请求带上触发音箱的实体 id（``speaker``），后端据此按「音箱 → 绿联账号」绑定
  决定续播进度与回写账号；
- 后端地址 ``tv_cast_base`` 与独立鉴权 Key ``tv_cast_api_key`` 不写死在仓库里：
  优先取配置条目同名字段，其次取 HA 配置根私有文件 ``xiaomi_voice_bridge_site.json``；
  没有 ``tv_cast_base`` 时本功能整体不启用（口令照旧走点歌/LLM，不会误拦）；
  ``tv_cast_api_key`` 非空时随请求发送 ``X-API-Key``（契约 v1.1，向后兼容）；
- 每个命中口令产生 `xiaomi_voice_bridge_tv_result` 事件（ok/command/parsed/detail），
  方便自动化感知投屏结果或排障；
- 投屏成功后的确认播报由 ``tv_cast_announce`` 控制（默认开）：
  复用小爱原生 TTS 说一句「好的，正在电视上播放《XXX》」，用来盖过小爱
  自己先回的「对不起，我还在学习中」；只对 play 成功播报，不播控制句。
- 解析出的 ``kind``（movie/series/variety/documentary/anime）随请求传给后端，
  由后端在片名撞车时优先匹配对应类型/题材；旧版后端会忽略该可选字段。
- 进度口令（快进到十分钟 / 跳转到1小时20分 / 快退30秒 / 回到开头）不带片名
  也能执行：后端按设备维度缓存最近投屏记录（条目/电视/档位），重投到目标起点；
  成功后同样按 ``tv_cast_announce`` 播报新位置。
- 请求带 ``room``（由 HA 实体/设备区域解析出的音箱所在房间）：未指定 device 时，
  后端按房间定位该房间的投屏设备，多个房间/多台电视互不串台。
- 直播频道口令（契约 v1.2）：「播放 CCTV-5」「换台到湖南卫视」「看江苏卫视直播」
  仅凭强频道名特征识别为 ``action=live``，调用 ``POST /api/live/cast``；
  直播不经片库搜索、不做进度/seek，换台即重新下发频道流。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

_LOGGER = logging.getLogger(__name__)

DEFAULT_KEYWORDS = ("电视", "投屏", "大屏")
DEFAULT_TIMEOUT = 45.0

# 开头的「用电视/在客厅电视上 + 播放/看/放…」组合，匹配后剥掉，剩下片名。
_LEAD_TV_RE = re.compile(
    r"^(?:(?:请|帮我|帮忙|给我|我想|我要|麻烦)\s*)*"
    r"(?:(?:把|将)\s*)?"
    r"(?:"
    r"(?:用|在|通过|打开|开启)?\s*(?:客厅的?|卧室的?|房间的?|家里的?)?\s*"
    r"(?:电视机|电视|大屏)\s*(?:上|里|上面)?\s*(?:继续|接着)?\s*(?:播放|放|看|播|直推)?"
    r"|"
    r"(?:用|通过)?\s*(?:投屏|推送|投放)\s*"
    r"(?:(?:到|至|去|在)\s*(?:客厅的?|卧室的?|房间的?|家里的?)?\s*"
    r"(?:电视机|电视|大屏)(?:上|里|上面)?\s*)?"
    r"(?:播放|放|看)?"
    r")\s*"
)

# 片名 + 「投屏到客厅电视」「用电视看」这类后置方向/动作短语。
_TAIL_TV_RE = re.compile(
    r"\s*(?:投屏|播放|推送|投放|投|放|看)?\s*(?:到|至|去|在|用)?\s*"
    r"(?:客厅的?|卧室的?|房间的?|家里的?)?\s*(?:电视机|电视|大屏)(?:上|里|上面)?\s*(?:播放|放|看|播)?\s*$"
)

_TAIL_PUNCT_RE = re.compile(r"[，,。.!！?？吧呀啊哦呢\s]+$")
_POLITE_RE = re.compile(r"^(?:请|帮我|帮忙|帮我一下|给我|我想|我要|麻烦)\s*")

_CONTROL_WORDS = ("暂停", "停一下", "继续", "接着", "恢复",
                  "停止", "停掉", "关掉", "关闭", "退出", "结束")
_POWER_ONLY = ("打开电视", "开启电视", "关闭电视", "关掉电视", "关机", "开机",
               "电视音量", "调音量", "静音", "换台", "信号源", "输入源", "遥控器")
_PLAY_VERBS = ("播放", "看", "放", "播", "投屏", "推送", "投放", "直推", "推到", "投到")

# 「播放电影 XXX」「我想看电视剧 YYY」这类不带电视关键词、但明确说了
# 影视类型的口令也应走投屏，而不是被点歌路径拿去搜同名歌曲
# （例：播放电影欢迎来龙餐馆 → 点歌匹配到《欢迎来龙餐馆·美食篇》）。
_MEDIA_NOUNS = (
    "电影", "影片", "大片",
    "电视剧", "电视连续剧", "连续剧", "剧集",
    "美剧", "日剧", "韩剧", "国产剧", "英剧",
    "动漫", "动画片", "动画",
    "纪录片", "记录片",
    "综艺节目", "综艺", "脱口秀", "真人秀", "短片",
)
_KIND_BY_NOUN = {
    "电影": "movie", "影片": "movie", "大片": "movie",
    "电视剧": "series", "电视连续剧": "series", "连续剧": "series", "剧集": "series",
    "美剧": "series", "日剧": "series", "韩剧": "series", "国产剧": "series", "英剧": "series",
    "纪录片": "documentary", "记录片": "documentary",
    "综艺节目": "variety", "综艺": "variety", "脱口秀": "variety", "真人秀": "variety",
    "动漫": "anime", "动画片": "anime", "动画": "anime",
    "短片": "movie",
}
_MEDIA_NOUN_RE = "|".join(
    sorted((re.escape(n) for n in _MEDIA_NOUNS), key=len, reverse=True))
_MEDIA_PREFIX_RE = re.compile(
    r"^(?:(?:请|帮我|帮忙|给我|我想|我要|想看|要看|麻烦)\s*)*"
    r"(?:播放|放|看|播|找|搜|搜索|来|点播)\s*"
    r"(?:一?[部个集期档]\s*)?"
    r"(" + _MEDIA_NOUN_RE + r")\s*(.*)$"
)
_MEDIA_NOUN_RE_ONLY = re.compile(r"^(" + _MEDIA_NOUN_RE + r")\s*(.*)$")
# 影视口令里的歌名/原声类尾巴（如「电影主题曲」「电影原声」）不是投屏请求。
_MUSIC_TITLE_RE = re.compile(
    r"(?:主题曲|片尾曲|片头曲|插曲|原声带|原声|配乐|歌曲|音乐|ost|mv)$", re.I)
_MUSIC_TITLE_EXACT = {
    "主题曲", "片尾曲", "片头曲", "插曲", "原声带", "原声",
    "配乐", "歌曲", "音乐", "ost", "mv", "歌",
}

# 直播频道强特征：CCTV-x / 省卫视 / CGTN / 4K 专区 / 江苏电信特色频道。
# 只在句子确有频道名且尾部无其他节目名时接管，避免误拦点歌与片库搜索。
_LIVE_CHANNEL_RE = re.compile(
    r"(?:CCTV[-·]?\d{1,2}(?:HD|4K|SDR|HDR)?|CCTV(?:4K|16\s*4K\w*)|"
    r"CGTN(?:\s+[A-Za-z]+)?|[^\s，,。！？播看换切调打到用开给让]{2,5}卫视(?:4K|HD)?|"
    r"4K(?:SDR|HDR)?|"
    r"江苏(?:城市|国际|综艺|影视|体育|新闻|教育|少儿)|"
    r"中国天气|东方财经|法治天地|生活时尚|都市剧场|卡酷少儿|天元围棋|"
    r"睛彩[\u4e00-\u9fa5]{0,4}|梨园|武术世界|文物宝库)",
    re.I)
_LIVE_TAIL_OK_RE = re.compile(
    r"^(?:直播|频道|高清|HD|台|上|里|中|投屏|电视|播放|放|看|播|一下|吧|呀|啊|哦|呢|的|\s)*$",
    re.I)
_LIVE_ACTION_WORDS = ("播放", "看", "放", "播", "换台", "切到", "切换到", "调到",
                      "转到", "打开", "开", "投屏", "推送")


def _site_value(key) -> str:
    """部署侧私有配置（HA 配置根 xiaomi_voice_bridge_site.json）里的站点级覆盖值。"""
    try:
        from .site_config import local_config
        return str((local_config() or {}).get(key) or "").strip()
    except Exception:  # noqa: BLE001 - 私有文件缺失/损坏不该影响语音主流程
        return ""


def speaker_room(hass, speaker) -> str:
    """解析触发音箱在 HA 中的房间名（实体区域优先，其次设备区域）；取不到返回空串。"""
    sp = str(speaker or "").strip()
    if not sp or hass is None:
        return ""
    try:
        from homeassistant.helpers import area_registry as ar_mod
        from homeassistant.helpers import device_registry as dr_mod
        from homeassistant.helpers import entity_registry as er_mod

        ent_reg = er_mod.async_get(hass)
        reg = ent_reg.async_get(sp) if ent_reg else None
        area_id = getattr(reg, "area_id", None) if reg else None
        if not area_id and reg is not None and getattr(reg, "device_id", None):
            dev_reg = dr_mod.async_get(hass)
            dev = dev_reg.async_get(reg.device_id) if dev_reg else None
            area_id = getattr(dev, "area_id", None)
        if not area_id:
            return ""
        area_reg = ar_mod.async_get(hass)
        area = None
        if area_reg is not None:
            getter = getattr(area_reg, "async_get_area", None)
            if callable(getter):
                area = getter(area_id)
            if area is None:
                area = (getattr(area_reg, "areas", {}) or {}).get(area_id)
        return str(getattr(area, "name", "") or "").strip()
    except Exception as err:  # noqa: BLE001 - 旧版 HA/测试环境无注册表时静默降级
        _LOGGER.debug("tv_player speaker area resolve failed for %s: %s", sp, err)
        return ""


def base_url(cfg=None) -> str:
    """后端地址：配置条目优先，其次站点私有配置；空串 = 未配置。"""
    base = str((cfg or {}).get("tv_cast_base") or "").strip()
    if not base:
        base = _site_value("tv_cast_base")
    return base.rstrip("/")


def api_key(cfg=None) -> str:
    """投屏后端独立鉴权 Key：配置条目优先，其次站点私有配置；空串 = 后端未启用鉴权。"""
    key = str((cfg or {}).get("tv_cast_api_key") or "").strip()
    return key or _site_value("tv_cast_api_key")


def enabled(cfg) -> bool:
    """总开关开着 **且** 配了后端地址才算启用（未配置时完全不拦语音口令）。"""
    return bool((cfg or {}).get("tv_cast_enabled", True)) and bool(base_url(cfg))


def _keywords(cfg):
    raw = str((cfg or {}).get("tv_cast_keywords") or "").replace("，", ",")
    ks = tuple(k.strip() for k in raw.split(",") if k.strip())
    return ks or DEFAULT_KEYWORDS


def _has_tv_ref(cmd, kws):
    """句子是否真的在指电视设备；「电视剧/电视连续剧」里的电视是节目类型。"""
    probe = str(cmd or "")
    for word in ("电视连续剧", "电视剧"):
        probe = probe.replace(word, "")
    return any(k in probe for k in kws) or "投屏" in probe or "推送" in probe


def _leftover(cmd, kws):
    """去掉电视参考词/控制词/虚词后剩余的文本；空 = 纯控制句，有内容 = 片名。"""
    s = cmd
    for k in sorted(kws, key=len, reverse=True):
        s = s.replace(k, "")
    for w in ("暂停", "停一下", "继续", "接着", "恢复", "播放", "投屏", "推送",
              "投放", "停止", "停掉", "关掉", "关闭", "退出", "结束", "一下",
              "请", "帮我", "帮忙", "把", "将", "用", "在", "通过",
              "打开", "开启", "放", "看", "播", "上", "里", "吧"):
        s = s.replace(w, "")
    return re.sub(r"[，,。.!！?？\s]", "", s)


def _control_action(cmd, kws):
    """识别纯控制句；返回 'pause'|'resume'|'stop'|None。"""
    is_ref = _has_tv_ref(cmd, kws)
    if not is_ref:
        return None
    # 纯开关电视/音量/信号源留给家电接管或小爱原生；但「打开电视看xx」含播放词仍走投屏
    if any(p in cmd for p in _POWER_ONLY):
        if not any(v in cmd for v in ("看", "播放", "放", "播", "投屏", "推送")):
            return None
    left = _leftover(cmd, kws)
    if any(w in cmd for w in ("暂停", "停一下")):
        return "pause" if left == "" else None
    if any(w in cmd for w in ("继续", "接着", "恢复")):
        return "resume" if left == "" else None
    if any(w in cmd for w in ("停止", "停掉", "关掉", "关闭", "退出", "结束")):
        # 「关闭电视/停止电视」不抢，只接管投屏/电视播放的停止
        if left == "" and (any(w in cmd for w in ("投屏", "推送"))
                           or re.search(r"电视.*(?:播放|投屏)", cmd)):
            return "stop"
        return None
    return None


def _clean_title(title):
    s = str(title or "").strip()
    s = re.sub(r"^[《「“\"']+|[》」”\"']+$", "", s).strip()
    s = re.sub(r"^的\s*", "", s).strip()
    s = _TAIL_PUNCT_RE.sub("", s).strip()
    s = re.sub(r"^[《「“\"']+|[》」”\"']+$", "", s).strip()
    return re.sub(r"\s+", " ", s).strip()


_CN_DIGITS = {'零': 0, '〇': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
              '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
_TIME_NUM_RE = r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百]+)"


def _to_number(token):
    """把阿拉伯数字或中文小整数（1-999）转成 float；无法解析返回 None。"""
    t = str(token or "").strip()
    if not t:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        try:
            return float(t)
        except ValueError:
            return None
    total, cur, seen = 0, 0, False
    for ch in t:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
            seen = True
        elif ch == "十":
            total += (cur or 1) * 10
            cur = 0
            seen = True
        elif ch == "百":
            total += (cur or 1) * 100
            cur = 0
            seen = True
        elif ch == "零":
            cur = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return float(total + cur)


def parse_time_seconds(text):
    """解析「十分钟」「1小时20分30秒」「1:20:30」「半小时」等为秒；失败返回 None。"""
    s = re.sub(r"\s+", "", str(text or ""))
    s = s.strip("，,。.!！?？吧呀啊哦呢")
    if not s:
        return None
    m = re.fullmatch(r"(\d{1,2})[:：](\d{1,2})(?:[:：](\d{1,2}))?", s)
    if m:
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        return a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b
    work = s
    total = 0.0
    found = False
    m = re.search(r"(?P<n>" + _TIME_NUM_RE + r")个?半(?:小时|钟头)", work)
    if m:
        n = _to_number(m.group("n"))
        if n is None:
            return None
        total += n * 3600 + 1800
        found = True
        work = work[:m.start()] + work[m.end():]
    else:
        m = re.search(r"半(?:个)?(?:小时|钟头)", work)
        if m:
            total += 1800
            found = True
            work = work[:m.start()] + work[m.end():]
    m = re.search(r"(?P<n>" + _TIME_NUM_RE + r")?刻钟", work)
    if m:
        n = _to_number(m.group("n")) if m.group("n") else 1.0
        if n is None:
            return None
        total += n * 900
        found = True
        work = work[:m.start()] + work[m.end():]
    for pat, mult in (
        (r"(?P<n>" + _TIME_NUM_RE + r")个?(?:小时|钟头)", 3600.0),
        (r"(?P<n>" + _TIME_NUM_RE + r")(?:分钟|分)", 60.0),
        (r"(?P<n>" + _TIME_NUM_RE + r")(?:秒钟|秒)", 1.0),
    ):
        m = re.search(pat, work)
        if not m:
            continue
        n = _to_number(m.group("n"))
        if n is None:
            return None
        total += n * mult
        found = True
        work = work[:m.start()] + work[m.end():]
    if not found:
        return None
    if re.search(r"[0-9零〇一二两三四五六七八九十百]", work):
        return None
    return int(round(total))


_SEEK_ABS_VERBS = (
    "快进到", "快进至", "快退到", "快退至", "跳到", "跳转到", "跳至",
    "定位到", "定位至", "拖到", "拖至", "调到", "调至", "转到", "切到",
    "切换到", "回到", "直接跳到", "直接到", "前进到", "后退到", "倒退到", "到",
)
_SEEK_FWD_VERBS = ("快进", "前进")
_SEEK_BACK_VERBS = ("快退", "后退", "倒退")
_SEEK_VERBS = tuple(sorted(_SEEK_ABS_VERBS + _SEEK_FWD_VERBS + _SEEK_BACK_VERBS,
                           key=len, reverse=True))


def _parse_seek_command(cmd):
    """识别「快进到十分钟」「跳转到1小时20分」「快退30秒」「回到开头」等进度口令。"""
    text = _TAIL_PUNCT_RE.sub("", str(cmd or "").strip())
    text = re.sub(r"\s+", "", text)
    if not text:
        return None
    text = re.sub(r"^(?:请|帮我|帮忙|给我|麻烦)+", "", text)
    text = re.sub(
        r"^(?:把|将)?(?:在|用|通过|给|让)?(?:客厅的?|卧室的?|房间的?)?"
        r"(?:电视机|电视|大屏|投屏|播放器)?(?:上|里|上面|里面)?", "", text, count=1)
    if not text:
        return None
    if (re.search(r"^(?:回到|退回|跳回|跳到)?(?:最?开头|片头|起点)", text)
            or re.fullmatch(r"从头(?:开始|播放|看|来)?", text)
            or re.fullmatch(r"从(?:最?开头|片头|头)(?:开始播放|开始|播放)?", text)):
        return {"action": "seek", "position": 0}
    verb = ""
    rest = ""
    for v in _SEEK_VERBS:
        if text.startswith(v):
            verb, rest = v, text[len(v):]
            break
    if not verb:
        return None
    rest = re.sub(r"^(?:到|至|第)+", "", rest)
    rest = rest.strip("，,。.!！?？")
    if not rest:
        return None
    secs = parse_time_seconds(rest)
    if secs is None or secs > 24 * 3600:
        return None
    if verb in _SEEK_ABS_VERBS:
        return {"action": "seek", "position": int(secs)}
    delta = int(secs)
    if verb in _SEEK_BACK_VERBS:
        delta = -delta
    if delta == 0:
        return None
    return {"action": "seek", "delta": delta}


def _is_music_title(title):
    t = str(title or "").strip().lower()
    if not t:
        return False
    return t in _MUSIC_TITLE_EXACT or bool(_MUSIC_TITLE_RE.search(t))


def _split_media_noun(text):
    m = _MEDIA_NOUN_RE_ONLY.match(str(text or "").strip())
    if not m:
        return text, ""
    return m.group(2).strip(), m.group(1)


def _parse_media_command(cmd):
    """无电视关键词的显式影视口令：播放电影XXX / 我想看电视剧YYY。"""
    original = ("原画" in cmd) or ("直推" in cmd)
    work = re.sub(r"(?:原画|直推|直接播放|不转码|转码)", "", cmd).strip()
    work = _POLITE_RE.sub("", work).strip()
    m = _MEDIA_PREFIX_RE.match(work)
    if not m:
        return None
    noun, rest = m.group(1), m.group(2).strip()
    # 类型词本身是片名的一部分（如《脱口秀和Ta的朋友们》）时不要剥掉
    if rest.startswith(("和", "与", "之", "的")):
        title = _clean_title(noun + rest)
    else:
        title = _clean_title(rest)
    if not title or len(title) > 60 or _is_music_title(title):
        return None
    out = {"action": "play", "query": title, "transcode": not original}
    kind = _KIND_BY_NOUN.get(m.group(1))
    if kind:
        out["kind"] = kind
    return out


def _parse_live_command(cmd):
    """识别直播频道/换台口令：播放 CCTV-5 / 换台到湖南卫视 / 用电视看江苏卫视直播。"""
    text = _TAIL_PUNCT_RE.sub("", str(cmd or "").strip())
    text = re.sub(r"\s+", " ", text)
    if not text or not any(v in text for v in _LIVE_ACTION_WORDS):
        return None
    original = ("原画" in text) or ("直推" in text)
    work = re.sub(r"(?:原画|直推|直接播放|不转码|转码)", "", text).strip()
    work = _POLITE_RE.sub("", work).strip()
    work = re.sub(
        r"^(?:把|将)?(?:用|在|通过|打开)?(?:客厅的?|卧室的?|房间的?|家里的?)?"
        r"(?:电视机|电视|大屏|投屏)?(?:上|里|上面)?"
        r"(?:换台|切台|切换到|切到|调到|转到|播放|放|看|播|投屏|推送|打开|开)(?:到|至)?\s*",
        "", work, count=1).strip()
    m = _LIVE_CHANNEL_RE.search(work)
    if not m:
        return None
    channel = m.group(0).strip()
    tail = work[m.end():].strip()
    # 允许频道名后仅跟「直播/频道/高清/投屏到电视」等修饰词；
    # 「看湖南卫视跨年晚会」这类带其他节目名的句子不接管，避免误拦片库搜索。
    tail = _TAIL_TV_RE.subn("", tail)[0].strip()
    if tail and not _LIVE_TAIL_OK_RE.fullmatch(tail):
        return None
    return {"action": "live", "query": channel, "transcode": not original}


def parse_command(command, cfg=None):
    """解析口令 → {'action':'play'|'live','query':...,'transcode':bool} / {'action':'pause'|...} / None。"""
    cmd = re.sub(r"\s+", " ", str(command or "").strip())
    cmd = _TAIL_PUNCT_RE.sub("", cmd).strip()
    if not cmd:
        return None
    kws = _keywords(cfg)
    # 进度口令优先：可带「电视/投屏」，也可不带片名直接作用于最近一次投屏
    seek = _parse_seek_command(cmd)
    if seek:
        return seek
    # 先识别显式影视口令：「播放电视剧XXX」里的“电视”属于节目类型，不是电视设备
    media = _parse_media_command(cmd)
    if media:
        return media
    # 直播频道口令：强频道名特征（CCTV-x / xx卫视 / 换台到…），不抢片库与点歌
    live = _parse_live_command(cmd)
    if live:
        return live
    is_ref = _has_tv_ref(cmd, kws)
    if not is_ref:
        return None
    ctrl = _control_action(cmd, kws)
    if ctrl is not None:
        return {"action": ctrl}
    # 含停止/关闭类词但不是合法投屏停止句（如「停止电视播放」「关闭电视」）：
    # 整句不接管，交回家电/小爱原生，绝不能把「停止播放」当片名去投屏。
    if any(w in cmd for w in ("停止", "停掉", "关闭", "关掉", "退出", "结束")):
        return None
    if not any(v in cmd for v in _PLAY_VERBS):
        return None

    original = ("原画" in cmd) or ("直推" in cmd)
    work = re.sub(r"(?:原画|直推|直接播放|不转码|转码)", "", cmd)
    work = work.strip()
    work = _POLITE_RE.sub("", work).strip()
    work = re.sub(r"^(?:把|将)\s*", "", work).strip()
    work = _LEAD_TV_RE.sub("", work, count=1).strip()
    work = _POLITE_RE.sub("", work).strip()
    work = re.sub(r"^(?:一下|下)\s*", "", work).strip()
    work, tail_hits = _TAIL_TV_RE.subn("", work)
    work = work.strip()
    if tail_hits:
        work = re.sub(r"^(?:播放|放|看|播)(?:一下)?\s*", "", work).strip()
    # 去掉片名两侧引号/书名号与尾部语气词
    work = re.sub(r"^[《「“\"']+|[》」”\"']+$", "", work).strip()
    work = _TAIL_PUNCT_RE.sub("", work).strip()
    work = re.sub(r"\s+", " ", work)
    # 「用电视看电影XXX」：剥掉片名前的影视类型词，并记下类型提示给后端
    work, _media_noun = _split_media_noun(work)
    work = _clean_title(work)
    # 兜底：还有残留的引导词（如「在电视上播放」拆完后的空格形式）
    more = _LEAD_TV_RE.sub("", work, count=1).strip()
    if more and more != work:
        work = _clean_title(more)
    if not work or len(work) > 60 or _is_music_title(work):
        return None
    out = {"action": "play", "query": work, "transcode": not original}
    kind = _KIND_BY_NOUN.get(_media_noun)
    if kind:
        out["kind"] = kind
    return out


def is_tv_command(command, cfg=None) -> bool:
    if not enabled(cfg):
        return False
    return parse_command(command, cfg) is not None


def announce_text(data):
    """投屏成功的确认播报文案；只做纯函数，便于离线单测。"""
    data = data or {}
    display = str(data.get("display") or data.get("title") or "").strip()
    if not display:
        return ""
    if data.get("live") or display.startswith("直播 · "):
        name = display.split("·", 1)[-1].strip() or display
        return "好的，正在电视上播放直播频道 %s" % name
    if not display.startswith(("《", "「")):
        display = "《%s》" % display
    return "好的，正在电视上播放%s" % display


def _announce_enabled(cfg):
    value = (cfg or {}).get("tv_cast_announce", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def _format_position_cn(sec):
    total = max(0, int(round(float(sec or 0))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append("%d小时" % h)
    if m or (h and s):
        parts.append("%d分" % m)
    if s or not parts:
        parts.append("%d秒" % s)
    return "".join(parts)


def seek_announce_text(data, parsed=None):
    """跳转成功的确认播报文案；只做纯函数，便于离线单测。"""
    data = data or {}
    try:
        pos = int(round(float(data.get("position"))))
    except (TypeError, ValueError):
        return ""
    parsed = parsed if isinstance(parsed, dict) else {}
    delta = parsed.get("delta")
    if pos == 0 and delta is None:
        text = "好的，已回到片头"
    else:
        if delta is not None and float(delta) < 0:
            verb = "快退到"
        elif delta is not None:
            verb = "快进到"
        else:
            verb = "跳到"
        text = "好的，已%s%s" % (verb, _format_position_cn(pos))
    display = str(data.get("display") or "").strip()
    if display:
        if not display.startswith(("《", "「")):
            display = "《%s》" % display
        text += "，%s" % display
    return text


async def _announce_say(hass, cfg, speaker, text):
    """复用语音桥的 TTS 通道播报；失败只记日志，不影响投屏/跳转结果。"""
    if not speaker or not text or not hasattr(hass, "data"):
        return False
    try:
        from homeassistant.helpers.aiohttp_client import async_get_clientsession
        from . import _miot_credentials
        from . import ai_music
        cloud, device_id, _diag = _miot_credentials(hass, speaker)
        if cloud is None or not device_id:
            _LOGGER.warning("tv_player announce skipped: no speaker creds for %s", speaker)
            return False
        session = async_get_clientsession(hass)
        res = await ai_music.speak_text(hass, session, cloud, device_id, speaker, text, cfg)
        if res is None:
            _LOGGER.warning("tv_player announce failed: %r", text)
            return False
        _LOGGER.info("tv_player announce ok: %r", text)
        return True
    except Exception as err:  # noqa: BLE001 - 播报失败不能影响投屏结果
        _LOGGER.warning("tv_player announce error: %s", err)
        return False


async def _announce_cast(hass, cfg, speaker, data):
    return await _announce_say(hass, cfg, speaker, announce_text(data))


async def _post_json(session, url, payload, timeout, key=""):
    kwargs = {"headers": {"X-API-Key": key}} if key else {}
    async with session.post(url, json=payload, timeout=timeout, **kwargs) as resp:
        try:
            data = await resp.json(content_type=None)
        except Exception:
            data = {"ok": False, "error": "HTTP %s 非 JSON 响应" % resp.status}
        if not isinstance(data, dict):
            data = {"ok": False, "error": "响应格式异常"}
        return resp.status, data


def _fire_result(hass, ok, command, speaker, parsed, detail, data):
    try:
        hass.bus.async_fire("xiaomi_voice_bridge_tv_result", {
            "ok": ok,
            "command": command,
            "speaker": speaker or "",
            "parsed": parsed,
            "detail": detail,
            "response": data,
            "timestamp": time.time(),
        })
    except Exception:  # noqa: BLE001 - 事件总线异常不该影响语音监听
        pass


async def handle_command(hass, command, speaker, cfg=None):
    """若命中电视投屏/控制口令，调用后端并返回 True（调用方应停止后续分流）。"""
    if not enabled(cfg):
        return False
    parsed = parse_command(command, cfg)
    if not parsed:
        return False
    # 延迟导入：模块顶层只依赖标准库，离线单测（无 homeassistant/aiohttp）也能 import。
    from aiohttp import ClientTimeout
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    cfg = cfg or {}
    base = base_url(cfg)
    key = api_key(cfg)
    try:
        timeout = ClientTimeout(total=float(cfg.get("tv_cast_timeout_sec") or DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        timeout = ClientTimeout(total=DEFAULT_TIMEOUT)
    device = str(cfg.get("tv_device") or "").strip()
    room = speaker_room(hass, speaker)
    session = async_get_clientsession(hass)
    action = parsed.get("action")
    ok = False
    detail = ""
    data = {}
    try:
        if action == "play":
            payload = {"query": parsed["query"], "transcode": bool(parsed.get("transcode", True))}
            if parsed.get("kind"):
                payload["kind"] = parsed["kind"]
            if device:
                payload["device"] = device
            if speaker:
                payload["speaker"] = str(speaker)
            if room:
                payload["room"] = room
            _status, data = await _post_json(session, base + "/api/voice/cast", payload, timeout, key)
            ok = bool(data.get("ok"))
            detail = str(data.get("display") or data.get("title") or "")
            if ok:
                _LOGGER.info(
                    "tv_player cast ok: %r -> %s on %s (item=%s transcode=%s subtitle=%s)",
                    command, detail, (data.get("device") or {}).get("name"),
                    data.get("itemId"), data.get("transcode"), data.get("subtitle"))
                if _announce_enabled(cfg):
                    await _announce_cast(hass, cfg, speaker or str(cfg.get("speaker") or ""), data)
            else:
                detail = str(data.get("error") or data)
                _LOGGER.warning("tv_player cast failed: %r -> %s", command, detail)
        elif action == "live":
            payload = {"channelName": parsed["query"],
                       "transcode": bool(parsed.get("transcode", True))}
            if device:
                payload["device"] = device
            if speaker:
                payload["speaker"] = str(speaker)
            if room:
                payload["room"] = room
            _status, data = await _post_json(session, base + "/api/live/cast", payload, timeout, key)
            ok = bool(data.get("ok"))
            detail = str(data.get("display") or data.get("channelName") or "")
            if ok:
                _LOGGER.info(
                    "tv_player live cast ok: %r -> %s on %s (channel=%s transcode=%s)",
                    command, detail, (data.get("device") or {}).get("name"),
                    data.get("channelId"), data.get("transcode"))
                if _announce_enabled(cfg):
                    await _announce_cast(hass, cfg, speaker or str(cfg.get("speaker") or ""), data)
            else:
                detail = str(data.get("error") or data)
                _LOGGER.warning("tv_player live cast failed: %r -> %s", command, detail)
        elif action == "seek":
            payload = {"action": "seek"}
            if parsed.get("position") is not None:
                payload["position"] = parsed["position"]
            if parsed.get("delta") is not None:
                payload["delta"] = parsed["delta"]
            if device:
                payload["device"] = device
            if speaker:
                payload["speaker"] = str(speaker)
            if room:
                payload["room"] = room
            _status, data = await _post_json(session, base + "/api/dlna/control", payload, timeout, key)
            ok = bool(data.get("ok"))
            detail = (str(data.get("display") or "") if ok
                      else str(data.get("error") or data))
            if ok:
                _LOGGER.info("tv_player seek ok: %r -> pos=%s dur=%s",
                             command, data.get("position"), data.get("duration"))
                if _announce_enabled(cfg):
                    await _announce_say(
                        hass, cfg, speaker or str(cfg.get("speaker") or ""),
                        seek_announce_text(data, parsed))
            else:
                _LOGGER.warning("tv_player seek failed: %r -> %s", command, detail)
        else:
            payload = {"action": action}
            if device:
                payload["device"] = device
            if speaker:
                payload["speaker"] = str(speaker)
            if room:
                payload["room"] = room
            _status, data = await _post_json(session, base + "/api/dlna/control", payload, timeout, key)
            ok = bool(data.get("ok"))
            detail = action if ok else str(data.get("error") or data)
            if ok:
                _LOGGER.info("tv_player control ok: %r -> %s", command, action)
            else:
                _LOGGER.warning("tv_player control failed: %r -> %s", command, detail)
    except asyncio.TimeoutError:
        detail = "请求 NAS 投屏接口超时"
        _LOGGER.warning("tv_player timeout: %r", command)
    except Exception as err:  # noqa: BLE001 - 语音监听器不能被投屏失败拖垮
        detail = str(err)
        _LOGGER.error("tv_player request failed: %r -> %s", command, err)
    _fire_result(hass, ok, command, speaker, parsed, detail, data)
    return True
