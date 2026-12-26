# AI 助手：联网问答、官方 AI tools 与分段播报（1.10.1 – 1.11.0）

本文档对应 1.10.1 ~ 1.11.0 新增的 AI 能力，按 **配置** 与 **代码** 两部分说明。
所有新增能力均为可选或自动降级：不配置官方对话代理时，音桥照旧直连 one-api；搜索失败时按固定话术拒答，不放歌。

## 一、配置

### 1. HA 侧：启用官方 AI tools（1.11.0 起）

官方 AI tools 的「大脑」仍然可以是 one-api。HA 只负责给模型挂工具，链路是：

```
小爱语音 → xiaomi_voice_bridge → conversation.process
        → conversation.agens_flash（LiteLLM 集成子条目）
        → one-api（OpenAI 兼容）→ HA Device control 工具集 → 执行 / 查询实体
```

步骤：

1. **添加 HA 内置 LiteLLM 集成**：设置 → 设备与服务 → 添加集成 → LiteLLM；填 one-api 的 OpenAI 兼容地址（以 `/v1` 结尾）和 API Key。LiteLLM 会读取 `/models` 列表，并要求模型支持 tool calling（`agnes-3.0-flash` 实测可用）。
2. **创建 conversation 子条目**：模型选择网关返回的模型名（如 `agens-flash`），系统提示词写中文「家庭语音助手」之类；**AI tools 只勾 `Device control`**，不要勾 `Home Assistant`（管理员级全量工具集，可读全部实体/日志并直接改集成配置、自动化等）。
3. **记下对话代理实体 id**：保存后生成 `conversation.<模型名>`，例如 `conversation.agens_flash`。
4. **暴露实体给语音助手**：设置 → 语音助手 → 暴露，只勾「需要让小爱控制或查询」的实体。工具只能操作暴露清单里的实体，而且**直接执行、不逐条确认**。
5. **命名与区域**（直接影响识别准确率）：
   - HA 对声明了 `has_entity_name` 的实体，友好名是 `设备名 + 实体名`；只改实体名会出现「空调 客厅空调」「吊灯 开关」这类重复前缀。
   - 推荐做法：把设备 `name_by_user` 改成「房间 + 设备」的完整称呼（如「厨房吊灯」「主卧电视插座」「玄关夜灯」「楼上主卧空调」），单实体设备把实体的自定义名清空，友好名就恰好等于设备名。
   - 同时把设备 / 实体的区域填对（如温湿度传感器放回对应房间），按房间汇总时不会串区。
6. **（可选）Assist 管线**：若希望 HA App 的 Assist 对话也走这个代理，把语音助手「AI 助手」管线的对话引擎改为该 `conversation.*` 实体；仅给音桥调用时不需要改管线，音桥用 `conversation.process` 直接指定 `agent_id`。

暴露清单建议（按类别给上限，宁少勿多；名称冲突、用途不明的先改名再暴露）：

| 类别 | 建议保留 | 说明 |
| --- | --- | --- |
| `climate` | 全部房间空调 | 只留 climate 实体，不暴露空调子功能 switch |
| 温湿度 `sensor` | 各房间温湿度传感器 | 只留 temperature / humidity，不留电量、按钮 |
| `light` | 常用房间灯 | 名字改成「房间 + 灯」（如玄关夜灯、主卧小灯） |
| `switch` | 常用于语音的插座 / 灯 / 热水器电源 | 每个设备只留主开关，不留子功能开关 |
| `vacuum` / `media_player` | 扫地机、电视红外（可选） | 音箱自身的 `play_control` 不需要暴露 |
| 不建议暴露 | 摄像头设置开关、空调子功能开关（云适应/静音/屏显…）、热水器/冰箱模式开关、人体与门窗传感器、购物清单 | 数量大、噪音高，且误识别会直接改设备设置 |

### 2. 集成侧：AI 助手配置节

「AI 助手」页新增 / 相关配置：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `llm_assist_enabled` | `true` | 非点歌请求优先走 HA 官方对话代理；关闭或代理不可用时回退直连 one-api |
| `llm_assist_agent` | `conversation.agens_flash` | 官方对话代理实体 id（由 LiteLLM 集成提供） |
| `llm_assist_timeout_sec` | `15.0` | 调用 `conversation.process` 的超时（秒），高级项，表单未暴露，可在条目 / 站点配置中覆盖 |
| `llm_reply_max_chars` | `120` | 播报前文本清洗后的最大字数，高级项 |
| `tts_char_sec` | `0.20` | 原有语速估算；分段播报等待时至少按 `0.24` 秒/字估算，保守防抢播 |
| `tts_tail_sec` | `0.4` | 原有每段尾部停顿估算，分段等待时至少取 `0.4` 秒 |

知识问句的联网搜索不需要配置项：搜索源固定为 **360（so.com）优先、Bing（`ensearch=1`）兜底**；超时、非 200 或无结果时统一降级为固定话术「抱歉，我这边暂时查不到相关资料，等会儿再问我吧。」且 `songs` 为空。

**语音走向一览**（1.11.0 起）：

| 用户说法 | 走向 | 能否推歌 |
| --- | --- | --- |
| 播放七里香 / 推荐几首歌 / 心情不好帮我放歌 | 直连 one-api，返回 JSON `{reply, songs}` | 能（Subsonic 校验后入队） |
| 打开客厅电视插座 / 书房温湿度多少 / 你是谁 / 闲聊 | HA 官方对话代理（`conversation.process`，Device control 工具） | 不能（`songs: []`） |
| 欢迎来龙餐馆讲的什么故事 / 今天有什么新闻 | 桥先联网搜索，再把结果交给直连模型总结 | 不能（强制 `songs: []`） |
| 官方代理超时 / 报错 / 关闭 | 非知识问句回退直连 one-api；知识问句走搜索 | 仅点歌路径能 |

## 二、代码

### 1. 路由：`ai_music._ask_llm`

`_ask_llm(hass, command, cfg)` 是 LLM 兜底的统一入口，1.11.0 起按以下顺序分流：

1. `looks_like_music_request(command, cfg)`（纯函数）：命中 `_MUSIC_WORDS`（歌 / 音乐 / 歌曲 / 唱）、`_MUSIC_PHRASES`（来一首、想听、歌单、歌手…）或 `_MUSIC_MOOD_WORDS`（心情、低落、放松、治愈…）→ `_ask_llm_songs()`，保留 `{reply, songs}` 能力。设置项里的 `trigger_keywords` 也参与判定。
2. `looks_like_home_request(command, hass, cfg)`（纯函数）：命中房间/位置词（`_HOME_PLACE_WORDS`）、设备词（`_HOME_DEVICE_WORDS`），或属性词（`_HOME_ATTR_WORDS`）叠加提示词 → 走官方代理 `_ask_assist_agent()`；失败则回退 `_ask_llm_songs()`。
3. `looks_like_self_question(command)`：`你是谁 / 你会什么…` → 官方代理，失败回退直连。
4. 其余：若 `is_knowledge_question(command)` 为真 → `_answer_with_search()` 确定性搜索；否则先尝试官方代理，失败再 `_ask_llm_songs()`。

返回值：

- 官方代理：`{"reply", "songs": [], "source": "assist"}`
- 搜索成功：`{"reply", "songs": []}`
- 搜索失败：`{"reply": SEARCH_FAIL_REPLY, "songs": [], "search_failed": True}`

`handle_llm_music()` 配套调整：

- 知识问句无论模型返回什么，都强制 `candidates = []`，绝不放歌。
- 非点歌、无候选时：`source == "assist"` 的回复视为工具真实执行结果，标记 `trusted`，**不套** `guard_llm_reply()`；只有直连模型路径继续把「好的，已经帮你…」这类假确认替换为能力边界话术。
- 播报改走 `speak_text()`（见第 4 节）。

### 2. 联网搜索

相关常量（`ai_music.py`）：

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `SEARCH_TIMEOUT_SEC` | `6.0` | 单次抓取超时 |
| `MAX_SEARCH_ROUNDS` / `MAX_SEARCH_QUERIES` | `2` / `2` | 旧工具循环最多轮次 / 每题最多查询数 |
| `SEARCH_FAIL_REPLY` | 固定话术 | 搜索失败时的 TTS 文本 |
| `_SO_URL` / `_BING_URL` | `https://www.so.com/s` / `https://cn.bing.com/search` | 360 主源 / Bing 兜底 |

函数：

- `parse_so_results(html_text, limit=5)` / `parse_bing_results(html_text, limit=5)`：解析搜索结果页 `<li>` 块（360 用 `res-list`，Bing 用 `b_algo`），提取标题与摘要。
- `_so_search(session, query, limit=5)` / `_bing_search(session, query, limit=5)`：带浏览器 UA 请求；Bing 必须带 `ensearch=1`，否则会被降级成词典结果；360 在其后作为兜底调用。
- `web_search(session, query, limit=5)`：**360 优先 → Bing 兜底 → `[]`**。百度从 NAS 出口返回验证码页，未接入。
- `format_search_results(query, results)`：拼成注入 system 消息的「【联网搜索结果】标题 + 摘要」文本。
- `build_search_query(command)`：去掉唤醒词（小智 / 小爱…）与句尾标点，截断到 80 字。
- `is_knowledge_question(command)`：命中 `_KNOWLEDGE_QUESTION_MARKERS`（什么 / 为什么 / 讲 / 剧情 / 主演 / 新闻…）且未命中 `_MUSIC_INTENT_MARKERS` 时为真。
- `_answer_with_search(hass, command, cfg)`：确定性流程——先 `web_search()`；无结果直接返回失败结构，不调用模型；有结果则把 `SEARCH_ANSWER_HINT`（要求口语化、≤60 字、影视先概括剧情、`songs` 必须为 `[]`）与搜索结果拼进 system，再 `_llm_chat()` 让模型总结，并强制 `parsed["songs"] = []`。
- `_ask_llm_songs()`（直连路径）仍保留 OpenAI `tools` 形式的 `web_search` 工具循环：模型返回 `tool_calls` 后抓取、以 `role: "tool"` 回传、最多 2 轮；`MAX_SEARCH_QUERIES` 限制单轮工具调用数；全部查询都无结果时直接返回失败结构。

设计原因：网关上的 `agnes-3.0-flash` 支持 function calling，但实际经常不调用工具、直接凭旧记忆否认新片；所以知识问句改为桥端**先搜后答**，不再依赖模型自觉。

### 3. 官方 AI tools 调用

- `assist_enabled(cfg)` / `assist_agent_id(cfg)`：读取 `llm_assist_enabled` / `llm_assist_agent`，后者为空时用 `ASSIST_AGENT_DEFAULT`。
- `_ask_assist_agent(hass, command, cfg)`：
  - `hass.services.async_call("conversation", "process", data, blocking=True, return_response=True)`；
  - `data = {"text": command, "agent_id": agent_id}`，会话复用后再加 `conversation_id`；
  - 外层 `asyncio.wait_for` 超时（默认 15 秒），超时 / 异常 / 返回空文本都返回 `None`，由 `_ask_llm()` 回退直连；
  - `hass.data[DOMAIN]["_assist_conversations"]` 保存最近一次 `conversation_id` 与时间戳（按音箱缺省键 `_default` 复用），TTL 为 `ASSIST_CONV_TTL_SEC = 600` 秒，支持「那关掉它」这类追问；
  - 取 `response.speech.plain.speech`，经 `clean_spoken_text(reply, llm_reply_max_chars)` 清洗后返回 `source: "assist"`；无内容视为失败。
- HA 侧暴露与命名不是音桥代码的一部分，由 HA 的 `entity_registry.options.conversation.should_expose` 控制；可用 websocket `homeassistant/expose_entity` / `expose_entity/list` 批量读写，设备名通过 `config/device_registry/update` 的 `name_by_user` 修改，实体自定义名通过 `config/entity_registry/update` 置空以得到干净的友好名。

### 4. 分段 TTS

常量：`TTS_CHUNK_MAX_CHARS = 32`，`REPLY_MAX_CHARS_DEFAULT = 120`。

- `clean_spoken_text(text, limit)`：去 Markdown / 链接 / emoji、压缩空白、按句读截断到上限；官方代理与直连回复共用。
- `split_speech_text(text, max_chars)`：按 `。！？!?；;…` 与 `，,、` 切分后重新装箱，单段不超过 32 字；超长无标点片段按 32 字硬切；最小阈值 8 字。
- `_speech_wait_seconds(chunk, cfg)`：`0.9 + max(tts_char_sec, 0.24) * 有效字数 + max(tts_tail_sec, 0.4)`，保守估计上一段播放结束时间。
- `speak_text(hass, session, cloud, device_id, speaker, text, cfg)`：进入时 `_speech_token(..., bump=True)` 取新令牌，逐段 `await _tts(...)`；每段前比对令牌，不一致立即停止（被新口令抢占）；段间 `await asyncio.sleep(等待秒数)`。
- `bump_speech_token(hass, speaker)`：由 `__init__.py` 的轮询器在新语音指令到来时调用（`play` 服务 / 新口令路径），使上一轮未播完的分段循环自觉退出。
- 原因：`xiaomi_miot.intelligent_speaker` 的 `play_text` 单次文本过长会被小爱云端截断，表现为回答说到一半没声；分段后每段都很短，同时允许被新口令及时打断。

### 5. 配置定义与测试

- `__init__.py` 的 `DEFAULT_CONFIG` 新增：`llm_assist_enabled: True`、`llm_assist_agent: "conversation.agens_flash"`、`llm_assist_timeout_sec: 15.0`、`llm_reply_max_chars: 120`。
- `config_flow.py` 的 AI 助手表单新增 `llm_assist_enabled`（布尔）与 `llm_assist_agent`（字符串）字段；`translations/zh-Hans.json` 与 `en.json` 补充对应文案。
- 离线测试：`_test_ai_music_logic.py` 覆盖路由纯函数（音乐 / 家居 / 知识 / 自我介绍）、`split_speech_text`、`clean_spoken_text`、官方代理调用与失败回退、`source=assist` 不套假确认、分段播报与抢占取消等；纯假对象即可运行，不访问网络或真实 HA。

### 6. 已知边界

- 唤醒词与片名偶尔被小爱 ASR 听错（如「餐馆」→「餐厅馆」），属于小爱云端识别，音桥无法修正。
- 官方 AI tools 直接执行、不逐条确认；能操作的范围完全由暴露清单决定，误暴露摄像头 / 空调子功能开关会产生真实副作用。
- Bing（`ensearch=1`）从部分出口仍不稳定，360 也可能改版；搜索失败一律固定话术拒答，不编造、不放歌。
- 知识问答的联网链路依赖直连 one-api 的模型总结，因此知识问句不受 `llm_assist_enabled` 开关影响。
