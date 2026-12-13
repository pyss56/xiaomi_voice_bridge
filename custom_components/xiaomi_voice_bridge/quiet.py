"""内置「闭嘴词表」与它的整体开关 —— 与 HA 无关的纯逻辑，可离线单测。

为什么单独一个模块：这张表以前被预填进用户可编辑的 ``llm_keyword_blacklist``，
用户一保存就冻结成快照，之后代码再改表对老配置完全不生效。现在表只由代码提供，
用户能做的只有**整体开关**（``builtin_quiet_enabled``）——某台设备不认其中某个
说法时，关掉整表、用自己的额外词补，不需要改代码。

``ai_music``、``config_flow`` 和单元测试都从这里取同一份数据，避免三处各存一份
词表然后逐渐走样。
"""
import re

# 内置闭嘴词：命中后桥接一句话都不说，交给 HA 自动化或小爱自己答。
# 三类词：家电、小爱原生就会答的闲聊、小爱原生就能执行的设备指令。
#
# 注意与 ai_music 的分类顺序配合：黑名单判定在点歌之后，避免《闹钟》这类歌名
# 被误吞。音量/声音/静音是**设备本地能力**：音桥没有任何音量代码（全组件
# volume/音量 零命中），以前它们掉进 LLM，模型会回一句「好的，音量已调低，请
# 多注意保暖」却什么都没做 —— 编造确认比不答更糟，所以内置闭嘴。
BUILTIN_QUIET_MARKERS = (
    "空调,制冷,制热,送风,除湿,风速,温度,暖气,冷气,"
    "洗衣,洗衣服,洗衣机,烘干,甩干,窗帘,灯,风扇,电扇,"
    "加湿,净化,插座,门锁,扫地,拖地,热水器,冰箱,电视,机顶盒,开灯,关灯,"
    "提醒,闹钟,叫我起床,叫我,计时,倒计时,定时,"
    "几点,现在时间,今天几号,星期几,日期,天气,气温,"
    "下雨,限号,新闻,笑话,讲个故事,翻译,算一下,计算,"
    "股票,汇率,日程,会议,备忘,"
    # 小爱原生指令（1.8.3）：音量/静音/大声小声。桥接抢过来只会假装执行。
    "音量,声音,静音,小声,大声,调到百分之,"
    # 摄像头开/关（1.9.1）：摄像头已拆到 layout_companion，音桥没有任何摄像头
    # 能力。小爱原生就能开/关摄像头，桥接抢过来只会假装执行，所以整表闭嘴，
    # 交给小爱自己处理（「打开摄像头」「关闭摄像头」「看摄像头」都命中）。
    "摄像头"
)

# 与 __init__._as_list 同一套分隔符（半角/全角逗号、顿号、分号）。
_SPLIT = re.compile(r"[,，、;；]")

BUILTIN_QUIET_WORDS = tuple(w.strip() for w in _SPLIT.split(BUILTIN_QUIET_MARKERS) if w.strip())
BUILTIN_QUIET_SET = frozenset(BUILTIN_QUIET_WORDS)


def as_words(value):
    """Split a comma/、/; separated config value into a list of words."""
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value if x]
    if isinstance(value, str):
        return [x.strip() for x in _SPLIT.split(value) if x.strip()]
    return []


def builtin_quiet_on(stored):
    """内置表总开关；键缺失视为开（老配置升级后行为不变）。"""
    v = (stored or {}).get("builtin_quiet_enabled", True)
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "off", "no", "关", "否")
    return bool(v)


def keyword_options(stored):
    """解析 LLM 关键词配置，并把 1.5.x 的旧键折进来。

    * ``llm_keyword_blacklist`` 只保留**用户自己加的额外词**：老配置里存着整份
      内置表快照（1.6.0–1.8.2 的表现），这里按内置表剔除，字段就再也不会冻结
      一份过期的表。
    * ``builtin_quiet_enabled`` 是内置表的唯一开关（整体生效/失效），缺键视为开。
    * ``llm_force_keywords`` -> ``llm_keyword_whitelist``；旧的家电词/闲聊词键
      只在没有新键时折进用户额外词。

    纯函数：不读不写，运行时（``_get_config``）与配置表单（表单默认值）共用同一
    份结果，两边不可能对不上。剔除后的值等用户下次保存时才落盘。
    """
    stored = stored or {}
    if "llm_keyword_blacklist" in stored:
        raw = as_words(stored.get("llm_keyword_blacklist"))
    else:
        # 没有新键：老配置的额外词在 llm_appliance_keywords / llm_chat_keywords。
        raw = as_words(stored.get("llm_appliance_keywords")) + as_words(stored.get("llm_chat_keywords"))
    user_words = [w for w in dict.fromkeys(raw) if w not in BUILTIN_QUIET_SET]
    out = {
        "llm_keyword_blacklist": ",".join(user_words),
        "llm_keyword_whitelist": str(stored.get("llm_keyword_whitelist", "")),
        "llm_keyword_priority": str(stored.get("llm_keyword_priority", "whitelist")),
        "builtin_quiet_enabled": builtin_quiet_on(stored),
    }
    if "llm_keyword_whitelist" not in stored:
        legacy_w = str(stored.get("llm_force_keywords") or "")
        if legacy_w:
            out["llm_keyword_whitelist"] = legacy_w
    return out
