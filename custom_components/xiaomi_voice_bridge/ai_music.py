"""LLM-backed intent fallback for Xiaomi voice commands.

Routing contract (see classify_command): every utterance the poller sees is
classified into one of five buckets. Only the last one reaches the LLM:

  control   - stop / playlist / next / previous / shuffle / favorite / pause
              (already handled by the xiaomi_voice_command event listener)
  song      - a concrete point-song request (歌名 or 歌手 present)
  blacklist - 空调 / 灯 / 提醒 / 闹钟 / 天气 ... bridge stays quiet; whatever
              said it (HA automation or Xiaoai itself) answers it, not us
  llm       - everything else, e.g. "心情有点低落，帮我放歌"

Two comma-separated keyword lists steer the middle buckets:

  llm_keyword_whitelist - a hit forces the llm bucket (checked before song),
                          replacing 1.5.x ``llm_force_keywords``.
  llm_keyword_blacklist - the user's extra quiet words (checked after song so
                          a song titled 《闹钟》 still plays), replacing 1.5.x
                          ``llm_appliance_keywords`` + ``llm_chat_keywords``.

The bulk of the quiet words live in a code-owned table (家电 / 闲聊 / 小爱原生
指令 such as 音量 / 静音) controlled by the single ``builtin_quiet_enabled``
switch — 1.8.3 moved it out of the editable field so a saved config can no
longer freeze an old copy of the table.

If both lists hit the same utterance, ``llm_keyword_priority`` decides
(``whitelist`` default -> llm, ``blacklist`` -> quiet). Playback control always
wins, so neither keyword list can hijack stop / next / playlist.

For the llm bucket this module:
  1. asks the one-api chat endpoint (the same backend as the HA conversation
     agent, called directly so its broken media_play_announcement action is
     bypassed) for {"reply", "songs":[{title,artist}]};
  1b. offers a web_search tool: the model may request a Bing query; the bridge
     scrapes Bing (ensearch=1) and feeds results back. If the search fails,
     it speaks a fixed "查不到" reply with no songs (never fabricates);
     knowledge questions (讲什么/剧情/新闻…) never trigger playback even if
     the model fills songs;
  2. validates every suggested song against Subsonic search3 and drops the
     ones that are not in the library;
  3. pushes the FIRST valid song immediately (so playback starts without
     waiting for the whole playlist to be resolved), then resolves the rest
     in the background and appends them to the in-memory queue.

No Subsonic playlist is created: the queue is temporary, as requested.
"""
import asyncio
from html import unescape
import json
import re
import time
import urllib.parse

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import (
    _LOGGER,
    DOMAIN,
    _as_list,
    _get_config,
    _match_voice_command,
    _miot_credentials,
)
from .quiet import BUILTIN_QUIET_WORDS, builtin_quiet_on
from .music_player import _tts, push_song

SYSTEM_PROMPT = (
    "你是家庭语音助手，既能陪用户聊天、回答常识问题，也能帮用户点歌放歌。\n"
    "用户问影视剧情、新闻、人物、百科等事实性问题时，简短如实回答；"
    "不确定时用 web_search 工具查，查不到就直说不知道，绝不编造。\n"
    "只输出一个 JSON 对象，不要代码块标记，不要任何解释文字。\n"
    "格式：{\"reply\":\"一句口语化的中文回应(60字内)\","
    "\"songs\":[{\"title\":\"歌名\",\"artist\":\"歌手\"}]}\n"
    "要求：只有用户明确想听歌/点歌/让你推荐歌曲时，songs 才给 1-5 首真实存在的中文歌曲，"
    "歌名与歌手必须尽量准确；用户问知识、剧情、新闻或其他非听歌问题时，"
    "songs 必须是空数组 []。\n"
    "重要：你没有任何控制设备或执行操作的能力——不能调音量、开关灯/空调、"
    "设闹钟/提醒、查询天气或执行任何其他操作。用户提出这类请求时，reply 必须"
    "明确说明「这个我暂时做不到」之类的能力边界，绝不能说「好的」「已经帮你…」"
    "等表示操作已执行的确认；只有真正点歌/听歌时才用「好的，这就为你播放」。"
)

# ---- Web search tool (Bing HTML scrape) -----------------------------------
# The gateway model (agnes-3.0-flash) has no built-in browsing and its knowledge
# cut off before 2026 films, but it DOES emit function calls when given a tool
# definition. So the bridge runs the search itself: model asks web_search ->
# Bing HTML scrape -> results fed back as a tool message -> model writes reply.
WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "联网搜索实时或不确定的信息（影视剧情、新闻、人物、百科等）。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
            },
            "required": ["query"],
        },
    },
}
WEB_SEARCH_HINT = (
    "遇到你不确定、或涉及影视/新闻/人物/事实的问题，先调用 web_search 工具查询再回答；"
    "只依据查到的结果回答，查不到就说没查到，不要凭记忆编造。"
)
SEARCH_TIMEOUT_SEC = 6.0
MAX_SEARCH_ROUNDS = 2
MAX_SEARCH_QUERIES = 2
SEARCH_FAIL_REPLY = "抱歉，我这边暂时查不到相关资料，等会儿再问我吧。"

# cn.bing.com without ensearch=1 returned degraded "dictionary" results for
# "沈腾 欢迎来龙餐馆 剧情" (all ten hits were about the character 沈); forcing
# ensearch=1 gave the actual film results — but it is still flaky from this
# host (occasionally a JS shell or unrelated hits), so 360 runs first and
# Bing is the fallback. Baidu returns a captcha page from this IP.
_BING_URL = "https://cn.bing.com/search"
_SO_URL = "https://www.so.com/s"
_SEARCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}
SEARCH_ANSWER_HINT = (
    "下面附有刚刚联网搜索到的结果。请只依据这些结果，用一两句口语化的话回答用户；"
    "结果里没有明确提到的就直接说暂时查不到，不要编造；"
    "这条回答不要推荐歌曲，songs 必须是空数组 []。"
)

# 大模型接手后爱编造「好的，音量已调低」「已帮你设好闹钟」这类确认，而桥其实
# 没做任何设备操作。TTS 把它念出来就等于替模型撒谎。这里做确定性兜底：LLM 路径
# 唯一的真实动作是「从曲库放一首歌」，没放出来就把这类确认换成能力边界话术。
# 只匹配「确认/进行 + 动作动词」的组合，避免误伤「抱抱你」「我是小智」这类
# 正常的无动作回答，也避免误伤真的在放歌时的「好的，这就为你播放」。
CAPABILITY_REPLY = "抱歉，这个我暂时做不到。我只能帮你点歌放歌，其他事你可以直接对小爱说。"

_FAKE_CONFIRM_LEAD = r"(好的|好嘞|收到|没问题|已(经)?|正在|这就|马上|立即|立刻|稍后|帮你|帮您|为您)"
_FAKE_CONFIRM_ACTION = (
    r"(调|开|关|设|提醒|定时|查询|查一下|订|播放|设置|静音|打开|关闭|"
    r"记(下|住)?|写|执行|处理|搞定|完成)"
)
_FAKE_CONFIRM_RE = re.compile(
    _FAKE_CONFIRM_LEAD + r"[^。！？\n]{0,16}?" + _FAKE_CONFIRM_ACTION
)


def is_fake_confirmation(reply):
    """纯函数：这句 LLM 回复是不是「假装执行了某个操作」的确认。"""
    text = re.sub(r"\s+", " ", str(reply or "")).strip()
    if not text:
        return False
    return bool(_FAKE_CONFIRM_RE.search(text))


def guard_llm_reply(reply, did_act):
    """纯函数：没有真实动作时，禁止把模型的假确认念出去。

    did_act=True（真的从曲库放出歌了）时原样返回——「好的这就播放」是真实确认。
    否则若 reply 是假确认（或为空），换成明确的能力边界话术。
    """
    text = re.sub(r"\s+", " ", str(reply or "")).strip()
    if did_act:
        return text
    if not text or is_fake_confirmation(text):
        return CAPABILITY_REPLY
    return text

# Prompt for the "点歌无匹配" path: pick one of the concrete search hits.
PICK_SYSTEM_PROMPT = (
    "你是音乐点歌助手。用户点了一首歌，曲库搜索给出若干候选，但没有精确命中。\n"
    "请从中选出最贴合用户意图的一首（歌名、歌手都要考虑）。\n"
    "只输出该候选在列表中的序号（从 1 开始的整数），不要任何其他文字。"
)

# 拟人名：配置了就把"你是家庭音乐助手"换成"你叫「小智」"，让回复以第一人称自称。
# 空 = 保持原来的泛化角色（家庭音乐助手）。
_PERSONA_LEAD = "你是家庭语音助手，既能陪用户聊天、回答常识问题，也能帮用户点歌放歌。\n"


def persona_name(cfg):
    """Configured assistant name (``llm_persona_name``), sanitized; '' if unset."""
    name = str((cfg or {}).get("llm_persona_name") or "").strip()
    name = re.sub(r"[\s\r\n\t]", "", name)[:24]
    return name


def system_prompt(cfg):
    """SYSTEM_PROMPT with an optional self-name injected."""
    name = persona_name(cfg)
    if not name:
        return SYSTEM_PROMPT
    body = SYSTEM_PROMPT[len(_PERSONA_LEAD):] if SYSTEM_PROMPT.startswith(_PERSONA_LEAD) else SYSTEM_PROMPT
    return (
        f"你叫「{name}」，是这家的语音助手。别人问你是谁，就回答是「{name}」。\n"
        f"所有回复用第一人称，需要提自己时说「{name}」，不要说自己是助手、AI 或模型。\n"
        + body
    )


def llm_enabled(cfg):
    """Master switch: off disables every LLM path (mood + miss)."""
    return bool((cfg or {}).get("llm_enabled", True))


def llm_mood_enabled(cfg):
    """Switch for the '心情低落帮我放歌' -> generated playlist path."""
    return llm_enabled(cfg) and bool((cfg or {}).get("llm_mood_enabled", True))


def llm_miss_enabled(cfg):
    """Switch for '点歌无匹配 -> LLM picks from search hits' path."""
    return llm_enabled(cfg) and bool((cfg or {}).get("llm_miss_enabled", True))

# 出现这些词且没有具体歌名 -> 不是点歌，交给 LLM
VAGUE_MUSIC_MARKERS = (
    "放歌", "听歌", "来点音乐", "来首歌", "来一首歌", "随便", "心情", "低落",
    "开心", "高兴", "难过", "伤心", "烦躁", "烦", "累", "无聊", "放松",
    "推荐", "来点", "想听", "来几首", "放点", "有什么歌", "什么歌", "好听的",
    "适合", "陪我", "解闷", "提神", "治愈", "伤感", "励志", "欢快", "舒缓",
    "安静", "来一首", "来首", "点歌",
)
# 家电命令词 / 小爱自己就会答的闲聊词 / 小爱原生指令（音量等）只有一处定义：
# quiet.py 的 BUILTIN_QUIET_WORDS。以前这里还各留一份 APPLIANCE_MARKERS /
# CHAT_MARKERS 当兜底，同一张表三处并存，改一处忘两处。
# 为什么要闭嘴：以前"九点整提醒我"落到 llm，音乐 LLM 回"好的，我会在九点准时
# 提醒您"（并不真的建提醒），小爱原生也答一次 -> 用户听到两遍。音量更糟：LLM
# 回"音量已调低"却什么都没调，编造确认比不答更误导。
# 注意顺序：先判断"明确点歌"，再看闭嘴表，避免《闹钟》《时间都去哪儿了》被误吞。

# 泛化歌名，不构成明确点歌
GENERIC_TITLES = ("歌", "歌曲", "音乐", "首歌", "一首歌", "点歌", "歌单", "榜单")

# 用户表达"舒缓/放松/治愈/睡前"等情绪时，钢琴版/纯音乐反而最贴合，
# 必须保留甚至优先，绝不能无脑降权剔除。"原唱"是正面词，不当作改编版。
CALM_MOOD_MARKERS = (
    "舒缓", "放松", "治愈", "安静", "静心", "宁静", "平静", "温柔", "空灵",
    "伤感", "难过", "低落", "伤心", "孤单", "孤独", "睡前", "睡眠", "助眠",
    "解压", "轻音乐", "钢琴", "冥想", "催眠", "安眠", "哄睡", "慢歌",
)
# 舒缓场景下这些编曲/版本更贴合心情 -> 加权（而不是剔除）
CALM_VERSION_MARKERS = (
    "钢琴", "纯音乐", "伴奏", "轻音乐", "吉他", "小提琴", "大提琴", "竖琴",
    "八音盒", "铃声", "助眠", "睡眠", "解压", "静心", "治愈", "慢版",
)
# 仅在"明确点歌"时轻微降权改编版，让原唱胜出
DERIVED_VERSION_MARKERS = (
    "翻唱", "cover", "live", "dj", "remix", "女声版", "男声版", "现场版",
)


def _norm(value):
    return re.sub(r"[\s·・.．\-—_、,，:：()（）\[\]【】]", "", str(value or "")).lower()


def classify_command(command, cfg):
    """Classify an utterance. Returns 'tv' | 'control' | 'song' | 'blacklist' | 'llm'.

    Pure function: no I/O, safe to unit-test. 'tv' (1.10.0) is a TV-cast/control
    utterance owned by the event listener (tv_player). 'control' also covers stop
    phrases, which the event listener owns. The whitelist forces 'llm' before
    the song check; the blacklist keeps the bridge quiet after it. When both
    hit, ``llm_keyword_priority`` decides.

    1.8.3: the quiet side has two parts — ``builtin_quiet_enabled`` gates the
    code-owned table (家电 / 闲聊 / 小爱原生指令 like 音量), and
    ``llm_keyword_blacklist`` holds only the user's extra words. Turning the
    switch off disables the whole built-in table at once; it is deliberately
    not word-editable, so a device that rejects one phrase can be worked around
    without a code change.
    """
    cmd = (command or "").strip()
    if not cmd:
        return "none"
    cfg = cfg or {}

    # 0) 电视语音投屏（1.10.0）：明确的大屏播放/控制口令由事件监听器独占处理，
    #    避免「用电视看 XX」「停止投屏」被当成歌名或 LLM 闲聊。
    from . import tv_player
    if tv_player.is_tv_command(cmd, cfg):
        return "tv"

    # 1) 播放控制 / 停止 -- 事件监听器已经处理，黑白名单都不能劫持
    from . import playlist_player
    from .music_player import STOP_PHRASES
    stop_words = tuple(
        p.strip() for p in str(cfg.get("stop_keywords") or "").split(",") if p.strip()
    ) or STOP_PHRASES
    if playlist_player.is_playlist_or_control(cmd, cfg) or any(w in cmd for w in stop_words):
        return "control"

    # 2) 解析用户两张表 + 内置表总开关。内置表（家电/闲聊/小爱原生指令）不在
    #    用户字段里，由 builtin_quiet_enabled 整体开关（1.8.3）——可编辑字段只
    #    存用户自己加的额外词，所以老配置里那份内置快照不会再冻结行为。
    if "llm_keyword_whitelist" in cfg:
        white_words = _as_list(cfg.get("llm_keyword_whitelist"))
    else:
        white_words = _as_list(cfg.get("llm_force_keywords"))
    if "llm_keyword_blacklist" in cfg:
        black_words = _as_list(cfg.get("llm_keyword_blacklist"))
    else:
        black_words = _as_list(cfg.get("llm_appliance_keywords")) + _as_list(cfg.get("llm_chat_keywords"))
    builtin_on = builtin_quiet_on(cfg)
    white_hit = any(w in cmd for w in white_words)
    user_hit = any(w in cmd for w in black_words)
    # 内置表命中：音量/静音这类小爱原生指令也在这里，桥接没有对应能力，
    # 抢过来只会编一句「已调好」，所以整表闭嘴。
    builtin_hit = builtin_on and any(w in cmd for w in BUILTIN_QUIET_WORDS)
    black_hit = user_hit or builtin_hit

    # 3) 两表同时命中 -- 按用户配置的优先级裁决，低优先级不再处理。
    if white_hit and black_hit:
        return "llm" if str(cfg.get("llm_keyword_priority") or "whitelist") != "blacklist" else "blacklist"

    # 4) 仅白名单命中 -- 强制走大模型（点歌之前，替代 1.5.x force）
    if white_hit:
        return "llm"

    # 5) 家电接管（1.8.0）：勾选实体命中且有明确开/关动作 -> appliance 路由，
    #    由事件监听器执行 HA 服务。要求「明确动作」才接管，像《天气预报》《闹钟》
    #    这类歌名不会被误控；放在点歌之前是因为「打开空调」本就不是点歌。
    from . import appliance as appliance_mod
    if (appliance_mod.enabled(cfg)
            and appliance_mod.mode(cfg) == appliance_mod.MODE_TAKEOVER
            and appliance_mod.match(cmd, cfg)):
        return "appliance"

    # 6) 明确点歌 -- 放在黑名单之前，避免《闹钟》《时间都去哪儿了》被误吞
    matched = _match_voice_command(cmd, cfg)
    if matched and _is_concrete_song(matched):
        return "song"

    # 7) 命中闭嘴词 -- 内置表（家电/闲聊/小爱原生指令，整体开关）或用户自己加的
    #    额外词。桥接一句话都不说，交给 HA 自动化或小爱自己答。
    if black_hit:
        return "blacklist"

    # 8) 家电放行模式：命中勾选实体（无需动作）也闭嘴，交给 HA / 小爱。
    #    放在黑名单和点歌之后，确保《空调》这类歌名仍能点。
    if (appliance_mod.enabled(cfg)
            and appliance_mod.mode(cfg) == appliance_mod.MODE_PASSTHROUGH
            and appliance_mod.is_appliance_utterance(cmd, cfg)):
        return "blacklist"

    # 9) 其余走 LLM
    return "llm"


def _is_concrete_song(matched):
    """True when (keyword, artist) from _match_voice_command names a real song."""
    keyword, artist = matched
    keyword = (keyword or "").strip()
    artist = (artist or "").strip()
    # "来一首周杰伦的歌" -> ("", "周杰伦"): artist-only 也算点歌
    if not keyword and artist:
        return True
    if not keyword:
        return False
    if re.search(r"[，。！？、；：,!?;:]", keyword):
        return False
    if keyword in GENERIC_TITLES:
        return False
    if any(m in keyword for m in VAGUE_MUSIC_MARKERS):
        return False
    if len(re.sub(r"\s", "", keyword)) > 12:
        return False
    return True


def parse_song_json(content):
    """Parse the LLM reply into {'reply': str, 'songs': [{title,artist}]}.

    Tolerant of ```json fences and chatty prefixes. Pure function.
    """
    text = (content or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        text = text[start:end + 1]
    try:
        obj = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    reply = re.sub(r"\s+", " ", str(obj.get("reply") or "")).strip()[:80]
    raw_songs = obj.get("songs")
    if not isinstance(raw_songs, list):
        raw_songs = []
    songs = []
    for item in raw_songs[:8]:
        if not isinstance(item, dict):
            continue
        title = re.sub(r"\s+", " ", str(item.get("title") or item.get("song") or "")).strip()[:40]
        artist = re.sub(r"\s+", " ", str(item.get("artist") or item.get("singer") or "")).strip()[:40]
        if title:
            songs.append({"title": title, "artist": artist})
    return {"reply": reply, "songs": songs}


def wants_calm(command):
    """True when the utterance asks for calm/soothing music.

    In that mood a piano / instrumental version is often the best fit, so it
    must never be dropped as a "derived" version. Pure function.
    """
    cmd = str(command or "").lower()
    return any(m in cmd for m in CALM_MOOD_MARKERS)


def score_song(song, title, artist, prefer_calm=False):
    """Score a Subsonic search hit against the requested title/artist.

    A title overlap is mandatory: artist-only matches are never enough, since
    search3 returns other songs by the same artist when the exact title is
    absent.

    Version handling is intent-aware:
      * prefer_calm (舒缓/治愈/睡前/低落...): piano/instrumental versions are
        REWARDED, never dropped -- they are exactly what fits the mood.
      * otherwise (a concrete point-song): cover/live/dj versions are slightly
        penalised so the original wins; piano versions stay neutral.
    "原唱" is never penalised -- it is a positive marker, not a cover.
    """
    st, sa = _norm(song.get("title")), _norm(song.get("artist"))
    qt, qa = _norm(title), _norm(artist)
    # Title gate: require exact, containment, or a substantial common prefix.
    if st == qt and qt:
        title_score = 10
    elif qt and st and (qt in st or st in qt):
        title_score = 6
    elif qt and st and len(qt) >= 3 and (st[:3] == qt[:3] or st[-3:] == qt[-3:]):
        title_score = 4
    else:
        return 0  # wrong title -> reject regardless of artist
    score = title_score
    if qa:
        if sa == qa:
            score += 8
        elif sa and (qa in sa or sa in qa):
            score += 4
        else:
            score -= 2  # right title, wrong artist
    low = (str(song.get("title") or "") + " " + str(song.get("artist") or "")).lower()
    if prefer_calm:
        if any(m in low for m in CALM_VERSION_MARKERS):
            score += 4  # 钢琴/纯音乐更贴合舒缓场景，加权保留
    else:
        if any(m in low for m in DERIVED_VERSION_MARKERS):
            score -= 2  # 明确点歌时才轻微降权改编版
    return score


def pick_song(song_list, title, artist, prefer_calm=False):
    """Return the best matching Subsonic song dict, or None."""
    scored = [(score_song(s, title, artist, prefer_calm), s) for s in song_list]
    scored = [pair for pair in scored if pair[0] >= 6]
    if not scored:
        return None
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best = scored[0][1]
    duration = best.get("duration") or 0
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "id": str(best.get("id") or ""),
        "title": best.get("title") or title,
        "artist": best.get("artist") or artist,
        "duration": duration,
    }


ARTIST_QUEUE_LIMIT = 30
# 伴奏 / 纯音乐 / 混音版不是「这位歌手的歌」的主体，排到队尾而不是混在前面。
_ARTIST_NOISE_MARKERS = ("伴奏", "纯音乐", "karaoke", "instrumental", "remix", "dj版")


def artist_song_list(songs, artist, limit=ARTIST_QUEUE_LIMIT):
    """Build an ordered playlist for an artist-only request.

    "播放胡彦斌的歌曲" must NOT collapse into a single track: search3 already
    returns the artist's tracks in relevance order, so keep every hit whose
    artist really is that singer, drop duplicate titles (the same song in
    several versions), push accompaniment/instrumental versions to the end,
    and cap the queue.

    Returns [] when nothing matches -- the caller then falls back to the
    single-song path so a misspelled name still plays something.
    """
    q = _norm(artist)
    if not q:
        return []
    picked, seen, noise = [], set(), []
    for song in songs or []:
        sid = str(song.get("id") or "").strip()
        title = str(song.get("title") or "").strip()
        singer = str(song.get("artist") or "").strip()
        if not sid or not title:
            continue
        sa = _norm(singer)
        if not (sa == q or q in sa):
            continue
        # 同名不同版本（「红颜」/「红颜 (Live)」/「红颜【伴奏】」）算同一首，
        # 只留搜索结果里靠前的那一版，避免整张列表被同一首歌的版本塞满。
        base = re.sub(r"[（(【\[].*?[)）】\]]", "", title)
        key = _norm(base) or _norm(title)
        if not key or key in seen:
            continue
        seen.add(key)
        item = {"id": sid, "title": title, "artist": singer or artist}
        low = (title + " " + singer).lower()
        if any(m in low for m in _ARTIST_NOISE_MARKERS):
            noise.append(item)
        else:
            picked.append(item)
    picked.extend(noise)
    return picked[:limit]


def looks_like_artist(query, songs):
    """True when a bare query is a singer name rather than a song title.

    "播放胡彦斌" (without 「的歌」) lands in the point-song path with
    keyword=胡彦斌, artist="". If the search results credit 2+ tracks to that
    exact name and none of them is titled that way, the user means the artist,
    so the caller switches to the artist queue.
    """
    q = _norm(query)
    if not q:
        return False
    credited = 0
    for song in songs or []:
        if _norm(song.get("title")) == q:
            return False  # 有同名歌曲 -> 是歌名，不是歌手
        if _norm(song.get("artist")) == q:
            credited += 1
    return credited >= 2


_LLM_MISSING_WARNED = False


def _llm_settings(hass, cfg):
    """LLM 端点/密钥/模型，按 ``llm_mode`` 两种模式取：

    - ``ha_oneapi``（默认）：借读 HA 的 ``extended_openai_conversation``（one-api）
      条目，凭据不复制，只在使用时读。``llm_source`` 选跟随哪个条目（空=自动第一个）。
    - ``custom``：只用条目里手填的 ``llm_base_url`` / ``llm_api_key`` / ``llm_model``，
      完全不碰 HA 的 one-api——用于自建/第三方 OpenAI 兼容端点。
    """
    from . import site_config

    cfg = cfg or {}
    mode = str(cfg.get("llm_mode") or "ha_oneapi").strip().lower()
    if mode == "custom":
        base = str(cfg.get("llm_base_url") or "").strip().rstrip("/")
        key = str(cfg.get("llm_api_key") or "").strip()
        model = str(cfg.get("llm_model") or "default").strip() or "default"
        return base, key, model

    # ha_oneapi：完全从 HA 的 extended_openai_conversation 借读，忽略手填字段。
    base = key = ""
    model = "default"
    try:
        for entry in site_config.source_candidates(
            hass, "extended_openai_conversation", cfg.get("llm_source")
        ):
            data = dict(getattr(entry, "data", None) or {})
            if not base:
                base = str(data.get("base_url") or "").strip().rstrip("/")
            if not key:
                key = str(data.get("api_key") or "").strip()
            entry_model = str(data.get("model") or "").strip()
            if entry_model and model == "default":
                model = entry_model
            if base and key:
                break
    except Exception as err:  # noqa: BLE001 - config entry lookup is best effort
        _LOGGER.debug("xiaomi_voice_bridge ai_music: config entry lookup failed: %s", err)
    return base, key, model


async def _llm_request(hass, cfg, messages, temperature=0.4, tools=None):
    """POST one chat completion. Returns the first choice's message dict, or None."""
    global _LLM_MISSING_WARNED

    base, key, model = _llm_settings(hass, cfg)
    if not base or not key:
        if not _LLM_MISSING_WARNED:
            _LLM_MISSING_WARNED = True
            _LOGGER.warning(
                "xiaomi_voice_bridge ai_music: LLM 端点/密钥缺失——当前模式 %s；"
                "ha_oneapi 需 HA 的 extended_openai_conversation 配好端点/密钥，"
                "custom 需在「AI 助手」里手填 API 地址与 Key。LLM 功能暂不介入",
                str((cfg or {}).get("llm_mode") or "ha_oneapi"),
            )
        return None
    timeout = 8.0
    try:
        timeout = float((cfg or {}).get("llm_timeout_sec") or 8.0)
    except (TypeError, ValueError):
        pass
    url = base + "/chat/completions"
    payload = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    session = async_get_clientsession(hass)
    try:
        async with session.post(
            url,
            json=payload,
            headers={"Authorization": "Bearer " + key},
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                _LOGGER.warning("xiaomi_voice_bridge ai_music: LLM HTTP %s", resp.status)
                return None
            data = await resp.json()
        return (data.get("choices") or [{}])[0].get("message")
    except Exception as err:  # noqa: BLE001 - LLM is a best-effort fallback
        _LOGGER.warning("xiaomi_voice_bridge ai_music: LLM call failed: %s", err)
        return None


async def _llm_chat(hass, cfg, system, user, temperature=0.4):
    """One-shot chat completion. Returns raw content string or None."""
    msg = await _llm_request(
        hass,
        cfg,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=temperature,
    )
    if not isinstance(msg, dict):
        return None
    return msg.get("content")


def _collapse_html(fragment):
    text = re.sub(r"<[^>]+>", "", fragment or "")
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_bing_results(html_text, limit=5):
    """Pure: extract [{title, snippet}] from Bing SERP HTML."""
    out = []
    blocks = re.findall(
        r'<li[^>]+class="[^"]*\bb_algo\b[^"]*"[^>]*>(.*?)</li>',
        html_text or "",
        re.S | re.I,
    )
    for block in blocks:
        tm = re.search(r"<h2[^>]*>.*?<a[^>]*>(.*?)</a>", block, re.S | re.I)
        title = _collapse_html(tm.group(1)) if tm else ""
        sm = re.search(r"<p[^>]*>(.*?)</p>", block, re.S | re.I)
        snippet = _collapse_html(sm.group(1)) if sm else ""
        if not snippet:
            sm2 = re.search(
                r'class="[^"]*b_caption[^"]*"[^>]*>(.*?)</(?:div|p)>', block, re.S | re.I
            )
            snippet = _collapse_html(sm2.group(1)) if sm2 else ""
        if title or snippet:
            out.append({"title": title[:120], "snippet": snippet[:320]})
        if len(out) >= int(limit or 5):
            break
    return out


async def _bing_search(session, query, limit=5):
    """Bing HTML scrape (best effort, one retry). Returns [] on any failure.

    ensearch=1 avoids the CN degraded page (dictionary results); Bing also
    intermittently serves a JS shell without b_algo blocks, hence the retry.
    """
    query = str(query or "").strip()
    if not query:
        return []
    params = {
        "q": query,
        "ensearch": "1",
        "setlang": "zh-Hans",
        "mkt": "zh-CN",
        "count": str(int(limit or 5) + 3),
    }
    url = _BING_URL + "?" + urllib.parse.urlencode(params)
    for attempt in range(2):
        try:
            async with session.get(
                url, headers=_SEARCH_HEADERS, timeout=SEARCH_TIMEOUT_SEC
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning(
                        "xiaomi_voice_bridge ai_music: bing HTTP %s (try %d)",
                        resp.status,
                        attempt + 1,
                    )
                    continue
                text = await resp.text()
        except Exception as err:  # noqa: BLE001 - search is best effort
            _LOGGER.warning(
                "xiaomi_voice_bridge ai_music: bing search failed (try %d): %s",
                attempt + 1,
                err,
            )
            continue
        results = parse_bing_results(text, limit)
        if results:
            return results
    return []


def parse_so_results(html_text, limit=5):
    """Pure: extract [{title, snippet}] from 360 (so.com) SERP HTML."""
    out = []
    blocks = re.findall(
        r'<li[^>]+class="[^"]*\bres-list\b[^"]*"[^>]*>(.*?)</li>',
        html_text or "",
        re.S | re.I,
    )
    for block in blocks:
        tm = re.search(r"<h3[^>]*>.*?<a[^>]*>(.*?)</a>", block, re.S | re.I)
        title = _collapse_html(tm.group(1)) if tm else ""
        if not title:
            continue  # first res-list block is a <style> blob with no title
        sm = re.search(
            r'<p[^>]*class="[^"]*res-desc[^"]*"[^>]*>(.*?)</p>', block, re.S | re.I
        )
        snippet = ""
        if sm:
            inner = re.search(
                r"<span[^>]*data-result-summary[^>]*>(.*?)</span>",
                sm.group(1),
                re.S | re.I,
            )
            snippet = _collapse_html(inner.group(1) if inner else sm.group(1))
        if not snippet:
            rich = re.search(
                r'<div[^>]*class="[^"]*res-rich[^"]*"[^>]*>(.*?)</div>',
                block,
                re.S | re.I,
            )
            if rich:
                snippet = _collapse_html(rich.group(1))
        if not snippet:
            rest = re.sub(r"<h3[^>]*>.*?</h3>", " ", block, flags=re.S | re.I)
            snippet = _collapse_html(rest)[:200]
        out.append({"title": title[:120], "snippet": snippet[:320]})
        if len(out) >= int(limit or 5):
            break
    return out


async def _so_search(session, query, limit=5):
    """360 (so.com) SERP scrape. Returns [] on failure."""
    query = str(query or "").strip()
    if not query:
        return []
    url = _SO_URL + "?" + urllib.parse.urlencode({"q": query, "rn": str(int(limit or 5) + 2)})
    for attempt in range(2):
        try:
            async with session.get(
                url, headers=_SEARCH_HEADERS, timeout=SEARCH_TIMEOUT_SEC
            ) as resp:
                if resp.status != 200:
                    _LOGGER.warning(
                        "xiaomi_voice_bridge ai_music: so.com HTTP %s (try %d)",
                        resp.status,
                        attempt + 1,
                    )
                    continue
                text = await resp.text()
        except Exception as err:  # noqa: BLE001 - search is best effort
            _LOGGER.warning(
                "xiaomi_voice_bridge ai_music: so.com search failed (try %d): %s",
                attempt + 1,
                err,
            )
            continue
        results = parse_so_results(text, limit)
        if results:
            return results
    return []


async def web_search(session, query, limit=5):
    """Search with 360 first, Bing ensearch as fallback. Returns [] if both fail."""
    results = await _so_search(session, query, limit)
    if results:
        return results
    return await _bing_search(session, query, limit)


def format_search_results(query, results):
    """Pure: tool message body fed back to the LLM."""
    lines = [f"搜索关键词：{query}", "搜索结果："]
    if not results:
        lines.append("（无结果）")
    for i, item in enumerate(results or [], 1):
        title = str(item.get("title") or "").strip()
        snippet = str(item.get("snippet") or "").strip()
        lines.append(f"{i}. {title}：{snippet}")
    return "\n".join(lines)[:2400]


def _fallback_plain_reply(content):
    """Pure: accept a short plain-text answer when the model skipped JSON."""
    text = re.sub(r"\s+", " ", str(content or "")).strip().strip('"')
    if not text or "{" in text or len(text) > 80:
        return None
    return {"reply": text, "songs": []}


def build_search_query(command):
    """Pure: search query from the spoken command (strip wake name/trailing punctuation)."""
    q = str(command or "").strip()
    q = re.sub(r"^(?:小智|小爱|小志|小艺|小度)[，,、\s]*", "", q)
    q = re.sub(r"[？?。！!，,\s]+$", "", q)
    return q[:80]


async def _answer_with_search(hass, command, cfg):
    """Deterministic path for knowledge questions: search first, then grounded LLM reply.

    The gateway model often ignores the web_search tool and answers from stale
    memory, so for knowledge questions the bridge runs the search itself and
    puts the results in the system message. Search failure degrades to a fixed
    "查不到" reply with no songs.
    """
    session = async_get_clientsession(hass)
    query = build_search_query(command)
    results = await web_search(session, query)
    if not results:
        _LOGGER.warning(
            "xiaomi_voice_bridge ai_music: web search failed for %r, degrade to no-answer",
            str(command or "")[:40],
        )
        return {"reply": SEARCH_FAIL_REPLY, "songs": [], "search_failed": True}
    system = (
        system_prompt(cfg)
        + "\n\n"
        + SEARCH_ANSWER_HINT
        + "\n\n【联网搜索结果】\n"
        + format_search_results(query, results)
    )
    content = await _llm_chat(hass, cfg, system, command, temperature=0.3)
    parsed = parse_song_json(content)
    if parsed is None:
        parsed = _fallback_plain_reply(content)
    if parsed is None:
        return None
    parsed["songs"] = []
    return parsed


async def _ask_llm(hass, command, cfg):
    """Ask the LLM. Knowledge questions search first; others may use the tool loop.

    Returns {'reply', 'songs', 'search_failed'?} or None. When the web search
    fails it degrades to a fixed "查不到" reply with no songs, so a knowledge
    question can never leak into playback.
    """
    if is_knowledge_question(command):
        return await _answer_with_search(hass, command, cfg)
    session = async_get_clientsession(hass)
    system = system_prompt(cfg) + "\n" + WEB_SEARCH_HINT
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": command},
    ]
    msg = await _llm_request(
        hass, cfg, messages, temperature=0.4, tools=[WEB_SEARCH_TOOL]
    )
    if not isinstance(msg, dict):
        return None

    for _round in range(MAX_SEARCH_ROUNDS):
        calls = msg.get("tool_calls") or []
        if not calls:
            break
        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": calls,
            }
        )
        used = False
        for call in calls[:MAX_SEARCH_QUERIES]:
            fn = (call or {}).get("function") or {}
            name = str(fn.get("name") or "")
            call_id = str((call or {}).get("id") or "")
            if name != "web_search":
                messages.append(
                    {"role": "tool", "tool_call_id": call_id, "content": "unknown tool"}
                )
                continue
            raw_args = fn.get("arguments")
            query = ""
            try:
                parsed = (
                    json.loads(raw_args)
                    if isinstance(raw_args, str)
                    else (raw_args or {})
                )
                query = str((parsed or {}).get("query") or "").strip()
            except Exception:  # noqa: BLE001 - tolerate malformed args
                query = str(raw_args or "").strip()
            if not query:
                query = str(command or "").strip()
            results = await web_search(session, query)
            if results:
                used = True
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": format_search_results(query, results),
                }
            )
        if not used:
            _LOGGER.warning(
                "xiaomi_voice_bridge ai_music: web search failed for %r, degrade to no-answer",
                str(command or "")[:40],
            )
            return {"reply": SEARCH_FAIL_REPLY, "songs": [], "search_failed": True}
        msg = await _llm_request(hass, cfg, messages, temperature=0.3, tools=None)
        if not isinstance(msg, dict):
            return None

    content = msg.get("content")
    parsed = parse_song_json(content)
    if parsed is None:
        parsed = _fallback_plain_reply(content)
    return parsed


# 知识问句判定：问「讲什么/剧情/主演/新闻…」且没有点歌意图词时，即使模型
# 误把 songs 填满，也绝不推歌（实测 flash 模型把影视问题当点歌放过儿歌）。
_KNOWLEDGE_QUESTION_MARKERS = (
    "什么", "为什么", "为何", "怎么", "怎样", "如何", "哪个", "哪里", "哪儿",
    "哪些", "谁", "多少", "多久", "多大", "几", "是不是", "能不能", "有没有",
    "可不可以", "吗", "讲", "剧情", "故事", "主演", "导演", "演员", "上映",
    "介绍", "意思", "区别", "原理", "原因", "历史", "新闻", "百科",
)
_MUSIC_INTENT_MARKERS = (
    "播放", "放一首", "放首", "放点", "放歌", "来一首", "来首", "来点", "来几首",
    "点歌", "听歌", "听一首", "听点", "歌曲", "什么歌", "哪些歌", "什么音乐",
    "歌单", "专辑", "歌手", "乐队", "音乐", "唱歌", "唱一首", "推荐歌",
    "推荐点歌", "推荐几首", "推荐首", "随便放",
)


def is_knowledge_question(command):
    """Pure: is this a knowledge question rather than a play/listen request?"""
    cmd = str(command or "")
    if not cmd:
        return False
    if any(m in cmd for m in _MUSIC_INTENT_MARKERS):
        return False
    return any(m in cmd for m in _KNOWLEDGE_QUESTION_MARKERS)


def parse_pick_index(content, count):
    """Parse a 1-based candidate index from LLM text. Returns 0-based int or None.

    Pure function, tolerant of '3' / '第3首' / '候选3' / ```3``` / '3. xxx'.
    """
    if count <= 0:
        return None
    text = str(content or "").strip()
    if not text:
        return None
    # Drop numbers preceded by a minus sign so "-1" is not read as "1".
    text = re.sub(r"-\s*\d+", " ", text)
    nums = re.findall(r"\d+", text)
    for raw in nums:
        idx = int(raw) - 1
        if 0 <= idx < count:
            return idx
    return None


async def pick_index_from_llm(hass, cfg, user_request, candidates):
    """Ask the LLM to pick the best candidate. Returns a 0-based index or None.

    candidates: list of {'title','artist'} dicts, max 20. Pure I/O wrapper.
    """
    lines = []
    for i, c in enumerate(candidates[:20], 1):
        title = str(c.get("title") or "").strip()
        artist = str(c.get("artist") or "").strip()
        lines.append(f"{i}. {title}" + (f" - {artist}" if artist else ""))
    user = f"用户想听：{user_request}\n候选歌曲：\n" + "\n".join(lines) + "\n只输出序号："
    content = await _llm_chat(hass, cfg, PICK_SYSTEM_PROMPT, user, temperature=0.2)
    return parse_pick_index(content, len(candidates[:20]))


async def _resolve_song(session, cfg, title, artist, prefer_calm=False):
    """Validate one LLM suggestion via Subsonic search3; return a playable song."""
    from .playlist_player import _subsonic
    query = (f"{artist} {title}" if artist else title).strip()
    rsp = await _subsonic(session, cfg, "search3", {
        "query": query,
        "songCount": "10",
    })
    if not rsp:
        return None
    results = (rsp.get("searchResult3") or {}).get("song") or []
    if isinstance(results, dict):
        results = [results]
    if not results:
        return None
    picked = pick_song(results, title, artist, prefer_calm)
    if picked and picked["id"]:
        return picked
    return None


async def handle_llm_music(hass, command, speaker, cfg):
    """Handle one utterance through the LLM fallback. Returns True if handled."""
    speaker = (speaker or "").strip()
    if not speaker:
        return False
    cloud, device_id, _diag = _miot_credentials(hass, speaker)
    if cloud is None or not device_id:
        _LOGGER.warning("xiaomi_voice_bridge ai_music: no creds for %s", speaker)
        return False

    session = async_get_clientsession(hass)

    # 1) LLM 解析意图（TTS 提示与解析并发，缩短首曲等待）
    async def _say_thinking():
        await _tts(hass, session, cloud, device_id, speaker, "让我想想")

    llm_task = asyncio.ensure_future(_ask_llm(hass, command, cfg))
    tts_task = asyncio.ensure_future(_say_thinking())
    result, _ = await asyncio.gather(llm_task, tts_task, return_exceptions=True)

    if not isinstance(result, dict) or not result:
        await _tts(hass, session, cloud, device_id, speaker, "我没太听明白，换个说法试试")
        return False

    reply = result.get("reply") or ""
    candidates = result.get("songs") or []
    if is_knowledge_question(command):
        # 知识问句一律不放歌（即便模型误填了 songs），也不照念它的假确认。
        candidates = []
        if not reply:
            reply = "这个我暂时答不上来。"
    if not candidates:
        if not reply:
            reply = "好的，这就为你播放"
        # 非听歌意图：没有真实设备动作。绝不照念模型的假确认（"音量已调低"），
        # 换成明确的能力边界话术；"抱抱你"这类正常无动作回答原样保留。
        await _tts(hass, session, cloud, device_id, speaker, guard_llm_reply(reply, False))
        return True

    # 情绪感知：舒缓/治愈/低落等场景，钢琴版/纯音乐应优先而不是被剔除。
    prefer_calm = wants_calm(command)

    # 2) 先校验并推第一首，让声音尽快出来
    first = None
    remaining = list(candidates)
    while remaining and first is None:
        item = remaining.pop(0)
        first = await _resolve_song(session, cfg, item["title"], item["artist"], prefer_calm)
    if first is None:
        await _tts(hass, session, cloud, device_id, speaker, "曲库里没找到合适的歌")
        return False

    # The LLM's reply replaces the generic "正在搜索" hint. Strip fake device
    # confirmations before it is spoken — a song playing is the only real action
    # this path performs, so "这就为你播放" is fine but "已调低音量" is not.
    reply = guard_llm_reply(reply, False)
    announce_cfg = dict(cfg or {})
    announce_cfg["announce_mode"] = "full"

    from . import playlist_player
    await playlist_player.stop_queue(hass, speaker)
    ok = await push_song(
        hass, session, announce_cfg, cloud, device_id, speaker, first,
        announce=True, announcement=reply, takeover=True,
    )
    if not ok:
        await asyncio.sleep(1.0)
        ok = await push_song(
            hass, session, announce_cfg, cloud, device_id, speaker, first,
            announce=True, announcement=reply,
        )
    if ok:
        playlist_player.start_resolved_queue(hass, speaker, [first], name="心情歌单")
        # 3) 剩余歌曲后台校验并追加入队，不阻塞第一首播放
        if remaining:
            async def _fill():
                extra = []
                for item in remaining:
                    song = await _resolve_song(session, cfg, item["title"], item["artist"], prefer_calm)
                    if song and song["id"] != first["id"]:
                        extra.append(song)
                if extra:
                    playlist_player.extend_queue(hass, speaker, extra)
                    _LOGGER.info(
                        "xiaomi_voice_bridge ai_music: appended %d songs to %s",
                        len(extra), speaker,
                    )
                else:
                    _LOGGER.info("xiaomi_voice_bridge ai_music: no extra songs resolved")

            try:
                hass.async_create_background_task(_fill(), "xiaomi_voice_bridge_llm_fill")
            except AttributeError:
                hass.async_create_task(_fill())
    else:
        await _tts(hass, session, cloud, device_id, speaker, "播放失败了，请稍后再试")
    return ok
