# Changelog

## 2027-01-01 — 1.20.0

洗碗机（Midea E1）补齐底层状态与操作服务（官方 midea 集成只映射童锁）：

- 新增只读服务 `dishwasher_status`：直接读 midea 配置条目的 `runtime_data`（`midealocal` E1 设备对象），返回电源、运行状态、程序、阶段、剩余分钟、门、水温、盐/漂洗剂、童锁、烘干状态、新风存碗、故障码与可选程序列表。
- 新增 `dishwasher_control`：支持 `power_on / power_off / start / storage_on / storage_off / lock_on / lock_off`；`start` 可带程序（中文名或键），未开机时先开机并轮询确认上电；运行中启动或关电源默认拒绝，需显式 `force`；支持 `dry_run` 只校验不发送。
- 协议限制如实返回：`pause` 与独立烘干开关 `midealocal` E1 不支持，`storage` 为新风存碗。
- 布局图 3D 厨房加入洗碗机模型与锚定浮层（状态 + 电源/程序/启动/新风存碗/童锁按钮），侧栏洗碗机卡片同步显示完整状态与操作区。

## 2026-12-31 — 1.19.2

撤回并纠正 1.19.1 的称重等待逻辑（会必然超时中止）：

- 实测该机型 `progress=weight` 从上电一直持续到进水/洗涤（start 后约 100 秒才变 `wash`），不存在「称重结束」这个启动前节点；1.19.1 等待 weight 消失会一直等到 120s 超时并中止。历史成功启动都在开机后 1~5 秒内（`progress` 仍为 weight），而 05:50 失败发生在旧逻辑 30 秒后下发时。
- 改为开机后轮询 `power/status`（0.2s 一次）确认上电，随即下发 start（默认 `power_delay=1.0`，显式 0 生效）；不再等固定时长或 weight 消失。
- 新增 `status=fault` / `status=delay` 中止提示；协议无称重数值/超重字段，超重由机器自身控制，机器报故障或拒绝启动时由服务/自动化报错提示。
- 测试 `_test_washer_ready.py` 改为 24 项：weight 中立即就绪、开机确认轮询、故障/预约/超时中止、未就绪回关电源、被抢先启动拒绝重复下发等。
- 按面板逐模式实测重写 `PROGRAM_ALIASES` / `PROGRAM_CHOICES`：只保留该机真实存在的 16 个程序，去掉不存在的 标准洗/除螨/空气洗/夜间洗/丝绸/牛仔/运动服/强力；修正与 midealocal 枚举的对应：棉麻=`new_water_cotton`、衬衫=`fast_wash_60`、婴儿服=`water_cotton`、智能洗=`water_intelligent`、浸泡洗=`water_steep`、节能=`water_eco`、桶自洁=`ssp`、活性酶=`enzyme`；面板「速洗15分」正名「快洗15分」（`fast_wash`），「快洗30」正名「速洗30分」（`fast_wash_30`）。
- `site_config.py` 修复站点配置读取路径 `/config/xiaomi_voice_bridge_site.json` → `/config/.storage/xiaomi_voice_bridge_site.json`，未显式指定程序时默认程序回落恢复生效。


## 2026-12-31 — 1.19.1

修复定时/语音启动洗衣机时程序被机器忽略（说要混合洗却跑标准洗）：称重未结束就下发 start，机器会丢弃程序并沿用记忆程序。

- `washer.py`：`READY_TIMEOUT` 30s → 120s，等待机器结束称重（progress=weight）后再下发启动；若超时仍处于称重/未就绪，不再冒险下发 start，改为抛错中止，并在本次指令刚开机的情况下把电源关回去。
- `washer.py`：修复 `power_delay` 为 0 时被 `or 5` 改成 5 秒的问题（仅缺省才用 5s）。
- 测试 `_test_washer_ready.py` 新增超时中止用例（18 项全过）。

## 2026-12-29 — 1.19.0

文字助手支持设备型号/品牌/规格查询：新增 `device_info` 意图，由设备注册表确定性作答。

- `understand_intent` 的意图新增 `device_info`（问型号/品牌/参数/固件等），并新增 `device` 槽位；提示词只做分类与槽位抽取，不编造型号。
- 音桥读取 HA 设备/区域/实体注册表，按用户原句匹配设备（完整名优先、同区域同型号的重复集成去重），返回「设备名 + 型号 + 品牌 + 固件」；匹配不到给出明确提示。
- LLM 调用失败（如 429）时，显式问型号/品牌/规格的句子仍直接查注册表作答，不再落到问答引擎报 `no_valid_targets`。
- 面板（`www/assist-panel.js` v14）新增 `device_info` 分支，直接回显注册表答案，不走控制事件、不占用音箱。

## 2026-12-29 — 1.18.0

为文字助手面板新增 AI 意图理解层：自然语言先由大模型理解，再按结构化结果确定性地执行。

- 新增 `understand_intent` 服务（`assistant_intent.py`）：一次调用把用户输入解析为 `intent`（`qa` / `state` / `control` / `music` / `hint`）与 `room` / `speaker` / `command` / `answer` 槽位；模型只输出 JSON，不挂工具、不碰设备；房间与音箱名按调用方提供的白名单过滤。
- 面板（`www/assist-panel.js` v13）改为 AI 优先分流：状态查询仍读 HA 实体，控制/点歌仍走事件与音桥服务，纯问答仍走 Assist 首选引擎；AI 服务失败、超时或输出不合法时自动降级到原关键词规则。
- 兼容自然说法与省略句（如「那客厅呢」由 AI 结合上下文补全为「打开客厅空调」），不再依赖词表逐词命中。

## 2026-12-29 — 1.17.1

补齐 `get_queue` 实时进度字段，配合播放页 2 秒级状态刷新。

- `playlist_player.py`：`queue_state()` 返回 `position`（ubus 2s 级进度）、`duration`（优先 `_seen_dur`，回退当前曲目时长）、`status`（末次播放状态码，缺失为 `-1`）；前端播放页在队列在播时优先用这些字段，绕过米家云约 30s 的轮询滞后。

## 2026-12-29 — 1.17.0

去掉对具体 conversation agent 实体 id 的硬编码，LLM 代理选择统一跟随 HA Assist 首选引擎。

- `ai_music.py`：`ASSIST_AGENT_DEFAULT` 由 `"conversation.agens_flash"` 改为空；新增 `preferred_assist_agent(hass)` 读取 `assist_pipeline` 首选管道的 `conversation_engine`；`llm_assist_agent` 留空时自动跟随，仍可显式指定覆盖。
- `__init__.py` / `config_flow.py` / `translations/`：默认值与界面文案同步改为「留空 = 跟随 HA Assist 首选引擎」。
- 更换 LLM URL、模型编码或对话代理时，只需在 HA 侧修改对应集成 / 首选管道，无需改本插件代码。

## 2026-12-29 — 1.16.0

移除 `extended_openai_conversation` 软依赖：LLM 端点改为本条目自持、直连 OpenAI 兼容 `/chat/completions`。

- `__init__.py`：新增 `_migrate_llm_endpoint`，升级时从原 `llm_mode=ha_oneapi` / `llm_source` 指向的条目一次性迁移 `base_url` / `api_key` / `model` 到本条目，清除 `llm_mode` / `llm_source`；找不到旧数据源时告警提醒手填，不覆盖已有手填值，迁移幂等。
- `ai_music.py`：`_llm_settings` 只读本条目 `llm_base_url` / `llm_api_key` / `llm_model`，不再枚举其他集成的 config entry；请求仍由 `_llm_request` 直连 `POST {base}/chat/completions`。
- `config_flow.py` / `strings.json` / `translations/`：删除「LLM 模式」与「数据源」下拉，字段说明改为直连端点；`site_config` 的通用数据源工具保留但不再指向具体 LLM 集成。
- 配套的「官方对话代理」（`llm_assist_agent`，如 `conversation.agens_flash`）不受影响，仍走 HA conversation agent，失败时回退直连端点。

## 2026-12-28 — 1.15.0

电视投屏：控制/跳转按设备维度定位，未指定电视时按音箱所在房间找电视。

- `tv_player.py`：新增 `speaker_room()`，通过 HA 实体/设备区域注册表解析触发音箱所在房间名；投屏、暂停/继续/停止、进度口令请求统一附带可选 `room` 字段（解析不到则不带，向后兼容旧后端）。
- 配合网关（`home-cast-gateway`）：`.last_cast.json` 改为按设备分档（`devices`/`speakers`/`rooms`）；未指定 `device` 时按 `room` 或历史音箱映射定位房间电视，房间无投屏记录返回 404 `no_cast` 不再串台；仅无设备/音箱/房间信息时回退全局最近一条。
- 契约 `api-contract.json`：`/api/voice/cast`、`/api/dlna/control` 请求追加可选 `room`；跨项目契约测试补充房间解析与请求携带 `room` 用例。

## 2026-12-28 — 1.14.0

电视投屏：支持无片名进度口令与最近投屏记录控制。

- `tv_player.py`：新增进度口令解析：`快进到十分钟`、`跳转到1小时20分30秒`、`跳到第20分钟`、`快退30秒`、`快进5分钟`、`回到开头` / `从头播放`，支持中文数字、`1:20:30` 与半小时/一刻钟/一个半小时；可带「电视/投屏」前缀，也可不带片名直接说，交给后端 `/api/dlna/control` 的 `action=seek` 处理。
- `tv_player.py`：跳转成功后复用小爱 TTS 播报新位置（`好的，已快进到10分` 等），同样受 `tv_cast_announce` 控制。
- 网关（`home-cast-gateway`）：`/api/dlna/control` 新增 `seek`（`position` 绝对秒 / `delta` 相对秒），并持久化最近一次投屏记录 `.last_cast.json`（条目、电视、档位、进度）；未指定设备/片名的暂停、继续、停止、跳转均默认作用于最近一次投屏记录。
- 网关 `/dlna/{id}` 支持 DLNA `TimeSeekRange.dlna.org` 与 `X-AvailableSeekRange`，电视遥控器拖动进度条时可按目标时间重启转码流。
- 契约 `api-contract.json` 追加 `seek` 请求/响应字段（可选，向后兼容 v1.1）；跨项目契约测试补充进度口令、请求字段与播报文案用例。
## 2026-12-28 — 1.13.3

电视投屏：新增确认播报与电视剧 / 综艺 / 纪录片 / 动漫类型支持。

- `tv_player.py`：投屏成功后复用小爱 TTS 播报「好的，正在电视上播放《XXX》」，用于盖过小爱原生的「对不起，我还在学习中」；配置项 `tv_cast_announce` 默认开，可设为 `false` 关闭，仅对 play 成功播报。
- `tv_player.py`：显式影视口令解析出 `kind`（movie/series/variety/documentary/anime）随 `/api/voice/cast` 发送；「播放电视剧/综艺/纪录片/动漫…」与「用电视看电视剧…」均带类型提示；`脱口秀和Ta的朋友们` 这类以类型词开头的片名不再被误剥离。
- 网关 `/api/voice/cast`（`home-cast-gateway`）：`kind` 可选；同名条目按类型/题材（真人秀、纪录、动画）收窄候选；近音片名（如「两清十五日」→《两京十五日》）按局部片段回查 + 标题相似度兜底；缺失 `IndexNumber` 的分集用名称 `SxxExx` 恢复季/集号与显示；空分集错误提示更明确。
- 契约 `api-contract.json` 追加可选请求字段 `kind`（向后兼容 v1.1）；跨项目契约测试补充类型口令、请求字段与播报文案用例。
## 2026-12-28 — 1.13.2

修复「播放电影 XXX」被当成点歌（如「播放电影欢迎来龙餐馆」匹配到同名歌曲《欢迎来龙餐馆·美食篇》）。

- `tv_player.py`：新增显式影视口令解析——`播放/看/找 + 电影/电视剧/纪录片/动漫/综艺… + 片名` 无需带「电视/投屏」也走投屏；自动剥离类型词、书名号与尾部语气词，`原画/直推` 仍生效；「电视剧」里的「电视」不再误判为电视设备词。主题曲/原声类仍交回点歌。
- `ai_music.py`：纯类型词（「播放电影」「播放电视剧」）加入 `GENERIC_TITLES`，避免搜到同名歌曲直接播放。
- 跨项目契约测试补充显式影视口令用例。

## 2026-12-28 — 1.13.1

修复歌单切歌播放失败，并把默认码率策略改为 320k 封顶，从源头绕开 lxserver 转码偶发「HTTP 200 + 0 字节」问题。

- `music_player.py`：预载与实时流检测到上游空 body 不再直接 502，改为降级重试；边播边缓存只对首块合法 MP3 原子提交，不把 FLAC 冒充 .mp3。
- `DEFAULT_CONFIG.stream_bitrate` 及取流默认码率 128 → 320；`PRELOAD_FALLBACKS` 收敛为 `[(False, 320)]`，去掉 raw 自动兜底（`fmt=raw` 仅手动调试）。依据 lxserver `maxBitRate` 上限 + 向下兼容降级语义，避免请求 128k 而只有 320k 源时被强制转码，并省去首播先转码再重试的延迟。
- `playlist_player.py` 新增 `queue_state`；`__init__.py` 新增只读 `get_queue` 服务；`services.yaml` 补回 `washer_start:`；`PLAY_PLAYLIST_SCHEMA` 补 `mode` 修复布局图 HTTP 400。
- 前端 `ha-panel.js` / `ha-panel.css` 播放页新增当前播放队列显示。

## 2026-12-27 — 1.13.0

为布局图播放器弹窗新增歌词、每日推荐、电台能力。

- 新增 `music_extras.py`：`get_lyrics`（`getLyricsBySongId` 逐行歌词 + 翻译合并，回退 `getLyrics` / `search3`，缓存 10 分钟）、`daily_songs`（lxserver `getDailySongs`，回退 `getRandomSongs` / `getStarred2`，按日缓存 30 分钟）、`list_radio`（`getInternetRadioStations`）、`play_radio`（先 `stop_queue` 再推电台流），其中前三项带返回值。
- 新增电台转码中继 `GET /api/xiaomi_voice_bridge/radio/{station_id}.mp3`：ffmpeg 将 HLS/AAC 转 128k MP3 流式回传，首块 15s 超时返回 502；免 Bearer（音箱拉流用）。
- `push_song` 支持 `stream_path` 并在 `store` 记录 `_last_song`（含 `radio` 标记），供歌词按最近推送歌曲取词与电台归属判断。
- `manifest.json` 1.13.0，`services.yaml` 追加 4 个服务定义。

## 2026-12-26 — 1.11.0

非点歌请求切换到 HA 官方 AI tools（Assist 对话代理）；回答改成分段 TTS，修掉长回答「说一半不说了」。

- **官方 tools 接入**：`llm` 路由拆成两类——点歌/听歌/情绪放歌（含 `小智，播放 XX`、`推荐几首歌`、`心情不好放歌`）仍走旧的直连 one-api JSON `{reply, songs}` 路径（官方 Assist 代理不能推 Subsonic 歌）；家居控制、状态查询、自我介绍和其余闲聊改走 HA 官方对话代理（`conversation.process`，默认 `conversation.agens_flash`，即 LiteLLM 集成 → one-api + `Device control` 工具集）。代理超时/报错/关闭时自动回退旧直连路径。
- 官方 tools 的「大脑」仍可以是 one-api：LiteLLM 只负责把 one-api 的 OpenAI 兼容端点接成 HA conversation agent 并挂上 AI tools；`extended_openai_conversation` 不受影响。
- 路由判定（纯函数）：`looks_like_music_request`（音乐意图优先，保留 `songs` 能力）、`looks_like_home_request`（房间/设备/开关/温湿度查询 → 官方代理）、`looks_like_self_question`（我是谁/你会什么 → 官方代理）、`is_knowledge_question`（知识问句 → 360 搜索先行，不变）。
- 官方代理回复标记 `source=assist`，不再套 `guard_llm_reply` 假确认兜底（否则真执行成功的「好的，已经打开了」会被替换成「做不到」）。
- **分段 TTS**：小爱 `intelligent_speaker.play_text` 单次文本过长会被云端截断（实测现象：回答说到一半停住）。新增 `split_speech_text` / `speak_text`：按标点切成 ≤32 字的段，逐段 `_tts` 并按 `tts_char_sec` 估算间隔等待；新口令到来时 `bump_speech_token` 让旧回复未播完的段自觉停掉。知识搜索提示词同步要求「电影/电视剧先用一句话概括剧情，整段不超过 60 字」。
- 新增配置项（AI 助手页）：`llm_assist_enabled`（默认开）、`llm_assist_agent`（默认 `conversation.agens_flash`）；`DEFAULT_CONFIG` 另含 `llm_assist_timeout_sec=15`、`llm_reply_max_chars=120`。
- 官方代理会按音箱复用 `conversation_id`（10 分钟有效），支持「那关掉它」这类追问。

## 2026-12-26 — 1.10.2

知识问句改为「先搜索、再让模型总结」，修掉 1.10.1 的两个实测问题。

- 实测发现网关模型面对「欢迎来龙餐馆讲的什么故事」经常**不调用** `web_search` 工具，直接凭旧记忆否认该片；现在 `is_knowledge_question` 命中时由桥确定性先搜（不再依赖模型自觉），把标题+摘要放进 system 消息再让模型回答；模型返回 `songs` 时强制清空。
- 搜索源改为 **360（so.com）优先、Bing（`ensearch=1`）兜底**：NAS 出口实测百度直接弹验证码；Bing ensearch 时好时坏（偶尔 0 条或返回无关结果）；360 连续多次返回正确的电影剧情摘要。
- 搜索失败仍走固定话术「抱歉，我这边暂时查不到相关资料，等会儿再问我吧。」且不放歌；`web_search` 工具循环保留给非知识类请求。

## 2026-12-26 — 1.10.1

LLM 兜底接入 Bing 联网搜索：小爱问影视剧情、新闻等非音乐问题，不再只靠小模型记忆瞎猜或答「没找到」。

- 新增 `web_search` 工具循环：先带工具定义请求模型；模型返回 `tool_calls` 后，由桥抓取 Bing（`cn.bing.com/search`，必须带 `ensearch=1`，否则从本机出去会被降级成「沈」字词典结果），把标题+摘要以 `tool` 消息回传再生成最终 `{reply, songs}`。
- 搜索失败（超时 / 非 200 / 无可用结果）播固定话术「抱歉，我这边暂时查不到相关资料，等会儿再问我吧。」，`songs` 为空，不编造也不放歌。
- 新增知识问句判定 `is_knowledge_question`：含问句词（讲什么/剧情/主演/新闻…）且无点歌意图词时，即使模型误填 `songs` 也不推流，修复把影视问题当点歌、放出无关儿歌的问题。
- `SYSTEM_PROMPT` 由「家庭音乐助手」调整为「家庭语音助手」：允许回答常识，明确只有点歌/听歌意图才返回 `songs`。

## 2026-12-26 — 1.10.0

新增**电视语音投屏**：小爱说「用电视看 XX / 电视暂停 / 停止投屏」由语音桥独占处理，调用部署侧的播放器后端（`/api/voice/cast`、`/api/dlna/control`）完成搜索选片、DLNA 投屏与暂停/继续/停止，不再被点歌、歌单或 LLM 兜底抢走。

- 新模块 `tv_player.py`：口令解析（`用电视/在电视上/投屏到客厅电视 + 播放/看/放/直推`，`原画/直推` 表示不转码）与后端 HTTP 调用；请求把触发音箱的 `speaker`（HA 实体 id）带给后端，供按「音箱 → 绿联账号」绑定决定续播进度与回写账号；每次命中发 `xiaomi_voice_bridge_tv_result` 事件；不发 TTS。
- `music_player.py`：事件监听器在停止/家电/歌单之前先交给 `tv_player`；`play` 服务把 `tv` 路由视为已由监听器处理，不点歌；`ai_music.classify_command` 新增 `tv` 路由（排在播放控制之前）。
- `__init__.py`：`DEFAULT_CONFIG` 新增 `tv_cast_enabled / tv_cast_base / tv_device / tv_cast_keywords / tv_cast_timeout_sec`；`tv_cast_base` 默认留空，仓库不写内网地址——未配置时该功能整体不生效（口令照旧走原路由）。
- 启用：在 HA 配置根的私有文件 `xiaomi_voice_bridge_site.json` 写 `{"tv_cast_base": "http://<nas>:18098"}`（`site_config.local_config()` 读取；配置条目的同名字段优先），并保证后端提供 `/api/voice/cast`、`/api/dlna/control`。
- 边界：不带电视关键词的 `播放 XX` 仍走点歌；`打开电视/关闭电视/电视音量` 留给家电接管或小爱原生；「停止电视播放」按投屏停止处理，「停止电视」不接管。

Incident notes and release history for Xiaomi Voice Bridge. The README keeps
the install/usage surface; the "why" lives here.

## 2026-12-13 — 1.9.2

修洗衣机"语音选混合洗、机器却跑棉麻/超长"的启动时序问题。根因不是时长字节
（实测机器上报的 `wash_time`/`dehydration_time` 恒为 0，并非 0xFF），而是桥在
开机后固定睡 5 秒就下发 `start`：此时机器还在**称重**（`progress=weight`），
启动帧里的 `program` 被丢弃，机器沿用面板记忆的程序继续跑，一轮洗涤被拉长。

recorder 数据可复现：失败两次是 `standby+weight` 后 5 秒 `start`（报 `cotton`），
成功那次是 `weight` 结束后 23 秒 `start`（报 `water_mixed_wash`）。人也一样——
面板操作总是在称重结束后才按启动。

修复：`washer.py` 新增 `_wait_until_ready()`，开机后轮询等到 `progress` 离开
`weight` 且 `status` 落到 `standby/idle` 再下发 `start`（最短仍尊重 `power_delay`，
最长 30 秒兜底）；等待期间若机器已被别人启动则拒绝重复下发，避免叠加成一轮超长洗涤；
"运行中"的保护从只看 `start` 扩展到 `start`/`pause`。

## 2026-12-13 — 1.9.1

内置闭嘴表新增「摄像头」：摄像头能力已拆到布局图配套模块，音桥没有任何摄像头代码，
语音里出现「打开摄像头 / 关闭摄像头 / 看摄像头」时桥接整句闭嘴，交给小爱原生处理，
避免抢过来编一句假执行。闭嘴表仍由代码内置、整体开关控制，用户无需改配置。

## 2026-12-13 — 1.9.0

洗衣机配置节并入「家电控制」，配置界面重构为按 HA 设备聚合的两步向导：

- **拆掉独立洗衣机节**：菜单不再有「洗衣机」项，`washer` 不再是可选模块；洗衣机作为
  家电的一种 `kind=washer` 存在，复用 `washer.py` 的 `washing_data`（HA 原生集成做不到
  选程序）。老 `washer_enabled`/`washer_devices`/`program__*` 成死数据，升级首次启动清理。
- **按设备聚合**：家电控制主表按 HA `device_registry` 把实体归到设备，每台设备只显示一行
  （名称 · 区域 · N 个实体）；勾选设备默认纳入其下**全部实体**。无 device 归属的实体按
  domain 归到「未分组」。
- **设备详情页（两步向导）**：主表勾设备后从「编辑设备详情」下拉选一台进入详情页，
  可勾选/反选实体、改语音别名、选设备类型、用 JSON 框配置高级项（洗衣机多模式、
  `default_program`、`washer_device_id`）；坏 JSON 拒绝保存。受 HA 原生 options flow
  是静态表单的约束，用「进详情页」替代行内展开，不引入自定义前端。
- **数据结构**：存 `appliance_devices`（一台一条，config 为 JSON 字符串）；运行时
  `appliance.index()` 展开成扁平条目并保留 1.8.x `appliance_index` 兼容层，老用户不重配
  也不失效。`_appliance_ready`/`_washer_ready` 同步认新结构，否则升级后服务不注册。

注：洗衣机时长偏长（只传 program 不传 wash_time）与本次配置改造无关，另案处理。

## 2026-12-13 — 1.8.4

大模型接手后爱编造「好的，已帮你调低音量/关灯/设闹钟」这类确认，可组件根本没有
调用任何 HA 服务的代码——TTS 把它念出来，等于替模型撒谎。1.8.3 用内置闭嘴表盖住
了几个已知说法，但换一句话模型照样编。1.8.4 从两处根治：

- **提示词**：明确告诉模型它没有任何控制设备/执行操作的能力；非点歌请求必须说明
  能力边界，禁止说「好的」「已经帮你…」这类确认。
- **代码兜底**（`ai_music.guard_llm_reply`）：LLM 路径唯一的真实动作是「从曲库放出
  一首歌」。没放出歌时，回复里若出现「确认/进行 + 动作动词」（调/开关/设/提醒/
  查询…）就替换成明确的能力边界话术，绝不照念；「抱抱你」这类正常安慰、身份问答
  不受影响。真的放出歌时原样保留「好的这就为你播放」。

判定纯函数 `is_fake_confirmation` / `guard_llm_reply` 可离线单测，新增 19 项；回归
ai_music 153/0、appliance 17/0、quiet 46/0、playlist_next 37/0、site_config 24/0、
module_removal fail=0，全量 py_compile 通过。

## 2026-12-12 — 1.8.3

音响说「好的，音量已调低，请多注意保暖。」—— 谁说的？答案是 **LLM 写的、音桥念的**，
音量一点没动。

Live log, one utterance:

```
18:51:53.129  poll: new cmd '音量调到百分之二十' from media_player.xiaomi_x6a_1fd9_play_control
18:51:53.149  .play: LLM fallback for '音量调到百分之二十'
18:51:53.282  tts:xiaomi_miot ok '让我想想'
18:51:54.243  tts:xiaomi_miot ok '好的，音量已调低，请多注意保暖。'
```

「音量」既不在播放控制词表、也不在旧的内置闭嘴表里，于是 `classify_command`
一路落到最后的 LLM 分支；LLM 的 system prompt 只要求输出 `{"reply", "songs"}`，
**没有任何调用 HA 服务的能力**（整个组件 `volume`/`音量` 零命中，日志里也没有一次
音量写入）。所以它编了一句确认，还答错了数值：用户说「调到百分之二十」，它说
「已调低」。

根因不是「少了一个词」，而是内置表被预填进用户可编辑字段：用户一保存就冻结成
快照，代码再改表对老配置完全不生效（线上 options 里就是这样一份 184 字快照）。

1.8.3 改成：

* 内置表搬到 `quiet.py`，只由代码提供，加入小爱原生指令（音量 / 声音 / 静音 /
  小声 / 大声 / 调到百分之）。
* 唯一可用操作是**整体开关** `builtin_quiet_enabled`（默认开）。某台设备不认其中
  某个说法时，关掉整表、用自己的额外词补 —— 不需要改代码，也不会陷入「一个词一个
  词删」。
* `llm_keyword_blacklist` 只保留用户自己加的额外词；老配置里的整份内置快照在读取
  时被剥掉（`quiet.keyword_options` 纯函数，运行时与表单共用），下次保存表单就只留
  用户的词。
* `ai_music` 里那份 `APPLIANCE_MARKERS` / `CHAT_MARKERS` 兜底删除 —— 同一张表之前
  在三个地方各存一份，改一处忘两处。
* 顺序没动：内置表仍在「明确点歌」之后判定，`播放声音` / `播放静音` 这类歌名照样点。

代价写在 README 里：关掉整表后，原本被吞的家电 / 闲聊句子会一路走到 LLM，可能被
模型编一句「已帮你提醒」。

## 2026-12-12 — 1.8.2

`下一首` did nothing (or stopped the music) once the queue was gone. Voice skip now falls back to the speaker.

Two holes, both visible in the live log for one session:

1. `下一首` arriving with **no queue** logged only `poll: new cmd '下一首歌'` and then
   nothing — `handle_command` returned False and the event listener has no ubus
   fallback (only the `media_control` panel service had one). After a single song
   finished and cleared its queue, every later `下一首` was a no-op.
2. `下一首` arriving on a **one-song queue** hit `end of queue -> stop`: `_advance`
   ran out of order entries and called `ubus stop`, so asking for the next song
   killed playback instead of moving on.

`_advance` now returns a status (`ok / debounced / end / none / fail`) instead of a
bool, and `handle_command` falls back to `_device_skip()` (ubus `next` / `play_next`,
`previous` / `prev` / `play_previous`) when the queue cannot serve the request. The
fallback drops the bridge queue first, otherwise the watcher would treat the
speaker's new track as "our song finished" and stop it. An **auto**-advance at the
end of a list still stops, as it should — only the voice path hands control back.
The `media_control` service passes `device_fallback=False` because it already does
its own ubus retry; without that a single panel click could skip twice.

Also: `换首歌` / `换一首歌` now count as next (previously they fell through to the
LLM, which asked "换首什么风格的？"), and the watcher remembers the duration the
speaker reported for the current song (`_seen_dur`). Search-derived queue entries
(artist queue, LLM list) carry no duration metadata, so the "idle with no duration"
finish check could never fire and such a queue could sit on one track forever.

## 2026-12-12 — 1.8.1

`播放胡彦斌的歌曲` used to play exactly one track. Artist-only requests now build a queue.

The utterance already parsed correctly (`keyword=""`, `artist="胡彦斌"`), but `play`
still ran the point-song selector, so `_ideal()` matched the first hit by that artist
and `start_single_queue` stopped after it. The user asked for *songs*, got one song.
Now an artist-only request goes through `ai_music.artist_song_list()`: keep every hit
whose artist really is that singer, drop duplicate titles (same song from several
albums), push accompaniment/instrumental versions to the end, cap at 30, then start a
normal queue via `start_playlist()` (first song + auto-advance + preload).

Two related fixes in the same path:

- `start_playlist()` accepts an `announcement` argument, so the queue can say
  「好的，为你播放胡彦斌的歌曲」 instead of the generic 「即将播放歌单…」.
- A bare `播放胡彦斌` (no 「的歌」) is detected by `looks_like_artist()`: 2+ results
  credited to that exact name and no same-named track means the user meant the artist.
  This remains a heuristic — a one-track artist still falls back to single-song.

The queue also forces `mode="sequential"` instead of inheriting the global
`play_mode`, otherwise a configured repeat-one would loop one song all night.

## 2026-12-12 — 1.8.0

Generalize the washer-only module into appliance control, gated by a master switch and an entity allowlist.

The washer was never a general feature: it existed because HA's midea integration only
exposes power/start and cannot choose a program. It also had no notion of "which
appliances may the bridge touch" — appliance words were simply in a blacklist that
made the bridge go quiet. 1.8.0 adds a real appliance layer: a master switch
(`appliance_enabled`, off by default), a per-appliance HA-entity allowlist, and a
mode that decides passthrough vs takeover. The washer becomes one appliance kind
with its program logic as "advanced settings" on that entity, reusing the existing
`washing_data` provider. The camera/presence removal from 1.7.0 stays; their rightful
home is the 3D/floor-plan module, which is noted in the README.

- `appliance.py`: `appliance_control` service + alias matching. Only idempotent
  `turn_on` / `turn_off` are supported (never `toggle`) because the bridge polls
  utterances ~2s late and Xiaoai may already have acted — repeating an idempotent
  command is harmless, repeating a toggle cancels it. The washer kind forwards to
  `washer_start` for program selection.
- Routing: `control → whitelist → appliance takeover → song → blacklist → appliance
  passthrough → llm`. Takeover needs an explicit on/off action plus an alias hit, so
  song titles like 《天气预报》 are never mistaken for appliance commands.
- `config_flow`: new "家电控制" section (master switch / mode / HA-entity multiselect
  / per-entity alias+kind+program) with in-page delete; `more features` can add both
  washer (legacy) and appliance. Services and translations updated.
- README documents the double-execution risk and recommends passthrough when HA
  automations already control appliances.
- Tests: `_test_appliance.py` (17 checks) + updated ai_music/module-removal suites.

## 2026-12-12 — 1.7.0

Remove the camera and iKuai-presence modules; fold deletion into each function's own page.

These two modules never took part in voice routing — `ai_music.py` and
`music_player.py` had no references to them. They only registered standalone
HA services / HTTP endpoints (NVR talk, live stream, snapshots/clips, router
terminal presence, `device_tracker`), which duplicated what Frigate/go2rtc +
HA camera and HA's own device_tracker/router integrations already do. Keeping
them here only bloated the options menu, dependency surface and docs. Washer
stays: it has a real voice-control scenario ("启动洗衣机 / 标准洗") and is the
only addable module now.

Changes:

- Deleted `cam_intercom.py`, `cam_live.py`, `presence.py`, `device_tracker.py`
  and all their service/endpoint/poller registration in `__init__.py` /
  `site_config.py`; `services.yaml`, translations and README cleaned to match.
- Options menu: "添加功能" -> "更多功能", and the label no longer spells out
  the module list. The standalone "删除功能" step is gone.
- Washer's config page now has a "删除此功能" checkbox at the bottom. Checking
  and submitting disables the module, clears its config (`program__*` included),
  and removes it from `added_modules` — same "stop + wipe" semantics as 1.6.2,
  now in-place instead of a separate menu step.
- On setup, stale `camera_*` / `presence_*` / `nvr_*` / `ikuai_*` keys (including
  the old NVR password and iKuai token) are stripped from options once, so
  upgrading installs do not keep dead sensitive data.
- Screenshot regenerated from a sanitized mock (no real addresses/credentials).

This is a breaking change (removed features), so the version bumps the minor
number to 1.7.0 rather than a patch.

## 2026-12-12 — 1.6.2

Add a matching "删除功能" step: removing an optional module hides it from the
menu AND disables + wipes its configuration.

The 1.6.1 menu let users add optional modules (camera / washer / presence) but
offered no way to take them back. The options menu now shows "删除功能"
whenever at least one module is added; it lists only the currently-added
modules, and removing one:

- drops it from `added_modules` (step disappears from the menu),
- clears all its config keys (address / token / device list / maps / window),
- explicitly writes its `*_enabled` switch to `False`.

The switch must be written as `False`, not deleted: `site_config._switched_on`
treats a missing key as ON (for pre-1.5.0 configs), so simply popping the key
would keep the feature running invisibly in the background.

Only already-added modules can be removed, so a partially-configured or
never-added module is never silently wiped. Washer's dynamic `program__*`
keys are cleared too.

## 2026-12-12 — 1.6.1

Optional modules are now opt-in in the options menu, and "AI 音乐助手" is
renamed to "AI 助手" everywhere (labels, prompts, docs).

Camera / washer / iKuai presence are not part of the core voice-playback setup,
but used to sit in the options menu unconditionally. The menu now shows only
主配置 and AI 助手 by default plus an "添加功能" entry; checking a module there
adds its configuration step to the menu. This is purely a **menu visibility**
change: the `camera_enabled` / `washer_enabled` / `presence_enabled` switches
and all service registration are untouched, so what a module *does* is exactly
the same as before. `added_modules` (comma-separated) is stored in options and
filtered out of the runtime config by the DEFAULT_CONFIG whitelist.

The section was already more than music (chat answers, LLM fallback), so the
user-facing name is now "AI 助手" / "AI assistant" in strings, translations and
the LLM prompt hint. Internal step id stays `llm` so existing config keys are
unchanged.

## 2026-12-12 — 1.6.0

Merge the two "stay quiet" keyword lists into one, and make the force-LLM
list a true whitelist with a configurable priority.

Before this release the options form had three overlapping keyword fields:

- `llm_appliance_keywords` - 命中则闭嘴，交给 HA 自动化
- `llm_chat_keywords` - 命中则闭嘴，交给小爱自己答
- `llm_force_keywords` - 命中则强制走大模型

From the bridge's point of view the first two did exactly the same thing
(`route in ("control", "appliance", "chat"): return`) - only the comment
said who owned the answer. So they are now one field:

- `llm_keyword_blacklist` - 命中则桥接闭嘴（默认预填内置家电+闲聊词表）
- `llm_keyword_whitelist` - 命中则强制走大模型（renamed from force）
- `llm_keyword_priority` - `whitelist` (default) or `blacklist`, decides the
  winner when one utterance hits both lists

Order inside `classify_command`: control → whitelist → song → blacklist → llm.
Whitelist stays before song (that was force's behaviour). Blacklist stays
*after* song so a song titled 《闹钟》 or 《时间都去哪儿了》 still plays.
Playback control always wins, so neither list can hijack stop / next / playlist.

Configuration migration is handled in one place (`_keyword_options`), shared
by the runtime config and the options form:

- never-saved entries get the built-in blacklist pre-filled;
- old `llm_appliance_keywords` + `llm_chat_keywords` are appended to the
  built-in list, old `llm_force_keywords` becomes the whitelist;
- once a new key is saved, the saved value wins - including an empty string
  (user explicitly cleared the list).

The old keys are still read as a fallback inside `classify_command` for
callers that pass a raw cfg dict without going through `_get_config`.

## 2026-12-11 — 1.5.9

Let the LLM answer under a configured name (`llm_persona_name`), and remove the
last English-only placeholder from the options form.

The bridge always introduced itself as "家庭音乐助手" — hard-coded in
`SYSTEM_PROMPT`. If the house calls its assistant 小智, every answer that says
"我是助手" is off-key. `llm_persona_name` replaces the leading role sentence:

```
你叫「小智」，是这家的语音助手。别人问你是谁，就回答是「小智」。
所有回复用第一人称，需要提自己时说「小智」，不要说自己是助手、AI 或模型。
<original JSON contract unchanged>
```

Empty (default) keeps the old prompt byte-for-byte, so nothing changes until it
is filled in. The name is trimmed of whitespace/newlines and capped at 24
characters before it reaches the prompt.

Also in this release:

- `llm_model` defaulted to the literal string `default`, which is what showed up
  in the 模型名 box — an English placeholder with no explanation. It now defaults
  to empty with the label "留空 = 用端点默认模型"; `_llm_settings` still falls
  back to `default` for the wire call.
- `salt` was labelled "Subsonic salt" (English-only) → "Subsonic 加盐（salt，
  改动会导致账号校验失败）".

## 2026-12-11 — 1.5.8

Add `llm_force_keywords`: a comma-separated list that always routes to the LLM.

The routing table (`control` / `appliance` / `song` / `chat` / `llm`) is a set of
heuristics, and heuristics misfire: "帮我查一下卧室空调现在多少度" hits the
appliance list and gets muted, even though the user clearly wants an answer.
`llm_force_keywords` is the manual override — any utterance containing one of
these strings goes to the LLM, skipping the appliance / song / chat buckets.

Playback control still wins (`停止播放`, `下一首`), so a force keyword can never
hijack the transport. Order inside `classify_command` is now:
control → force → appliance → song → chat → llm.

Two small fixes found while wiring it up:

- `llm_chat_keywords` was read but never declared in `DEFAULT_CONFIG`, so
  `_get_config`'s whitelist silently dropped it — the option only worked if you
  edited `.storage` by hand. Both keyword fields are now real options in the
  "AI 音乐助手" step.
- `_as_list` only split on the ASCII comma; full-width `，`, `、` and `；` are
  what a Chinese keyboard produces, so `"帮我查，帮我看看"` used to become one
  giant keyword that could never match. Now it splits on all four.

## 2026-12-11 — 1.5.7

Scope the event-snapshot list per camera; a chatty camera was starving the rest.

`list_camera_snaps` returned the newest N snapshots across every camera, and the
panel filtered afterwards. The living-room camera (AI object-motion events) had
been writing a snapshot every ~15-30s — its dedup template pointed at
`automation.keting_cam_motion_snapshot`, an entity that does not exist (the real
one is `automation.ke_ting_she_xiang_tou_wu_ti_yi_dong_zhua_pai`), so the "3 分钟
不重复" condition always passed. Result: the top-24 window was 100% keting, and
the corridor / indoor cards showed "本摄像头暂无事件快照" despite having files.

- `list_camera_snaps` gains an optional `cam` field, filtered server-side.
- Panel requests per open camera and caches per camera (10 min, per key).
- `automations.yaml`: both dedup conditions now reference the real automation
  entity ids (corridor was already correct by luck; living room + indoor fixed).

## 2026-12-11 — 1.5.6

Stop the bridge from answering non-music utterances that Xiaoai already answers.

"九点整提醒我" was classified as `llm` (the routing only knew control /
appliance / song / llm) and reached the music LLM, which replied "好的，我会在
九点准时提醒您。" — a line that sets no reminder. The speaker's own Xiaoai had
already answered the same utterance, so the user heard two replies.

`classify_command` now returns a fifth bucket `chat` for 提醒 / 闹钟 / 计时 /
倒计时 / 几点 / 天气 / 新闻 / 翻译 ... (checked *after* concrete point-song
matching, so 《闹钟》《时间都去哪儿了》 still play). `play` skips `chat` the
same way it skips `control` and `appliance`: no TTS, no LLM call.

Overridable via config `llm_chat_keywords` (comma list) — same shape as
`llm_appliance_keywords`.

## 2026-12-10 — 1.5.5

Panel-driven playback mode for a single playlist start.

The integration already supported three play modes (sequential / repeat_one /
shuffle) as a global option, but a panel user could not pick a mode for the
current playlist. This release adds an optional `mode` field to the
`play_playlist` service and lets `start_playlist` accept a per-call mode that
overrides the configured default. The voice flow ("随机") is unchanged and
still wins over both.

- `play_playlist` service: new optional `mode` (`sequential` / `repeat_one` /
  `shuffle`).
- `start_playlist(..., mode=None)`: per-call mode overrides the configured
  `play_mode`; omitted = previous behaviour.
- Pairs with the panel change that renames the playlist button to "播放歌单"
  and adds a per-speaker mode dropdown.

Additional 1.5.5 changes (same patch release):

- **Site config moves from `local_site.py` to JSON.** Private deployment config
  (NVR address/credentials, camera IDs, go2rtc streams, washer device, presence
  members) now lives in `xiaomi_voice_bridge_site.json` at the HA config root.
  `site_config` reads only this JSON — the executable `.py` fallback is removed.
  Config is data, not code, and one file at the config root survives Marketplace
  updates that wipe `custom_components/`.
- **LLM two explicit modes.** `llm_mode` selects `ha_oneapi` (borrow HA's
  `extended_openai_conversation` one-api config, default) or `custom` (use the
  base_url/api_key/model entered in the entry). Replaces the ambiguous
  "source dropdown + override fields" behaviour.
- **Camera event snapshots carry a cam prefix.** `list_camera_snaps` now returns
  a `cam` field parsed from filenames (`keting_`/`shinei_`/`loudao_`; old
  un-prefixed files map to `loudao`), so the 3D/2D panel can show each camera its
  own event clips. Pairs with new HA automations that snapshot keting/shinei on
  their own motion events.

## 2026-12-10 — 1.5.4

Rename the config entry title from "Xiaomi Voice Bridge 语音点歌" to "音桥".
Cosmetic only — no data model, service, or option key changed. Existing entries
were renamed in-place via the HA config-entry API; new entries get the short
title from `config_flow.py` and the `main` step translation.

## 2026-12-10 — 1.5.3

Washer configuration moves into the integration entry itself.

The washer used to read a single `device_id` and a default-program helper from
`local_site.py`, and the list of selectable programs was hand-maintained in
`configuration.yaml` (which had drifted out of sync with the canonical list in
the code). This release makes the config entry the source of truth:

- **Device dropdown**: washers are discovered from the `midea` integration
  (DB models with `_build_washing_data`); pick as many as you like. Multiple
  washers are now supported.
- **Per-device program dropdown**: each selected device gets its own default
  program, chosen from the canonical `PROGRAM_CHOICES` list in `washer.py`
  (single source of truth, no more hand-copied YAML options). "跟随机器" keeps
  the panel's last setting.
- The program is only a fallback when a voice command says just "启动洗衣机"
  without naming a program; explicit programs ("标准洗", ...) are unaffected.
- Old `device_id` / `program_entity` fields and `local_site.py` still work as a
  migration fallback until you save the "洗衣机" options page once.

## 2026-12-09 — 1.5.2

Private site config survives an update now.

Home Assistant's Marketplace (and HACS) replaces the whole integration
directory when it installs a release. `local_site.py` lives inside that
directory and is not part of the repository, so every update deleted it -
and with it the NVR address, the camera map, the washer device id and the
iKuai member list. The three optional modules then looked "not configured"
and quietly stopped registering their services and endpoints.

- `site_config` now also looks for `xiaomi_voice_bridge_local_site.py` in the
  HA configuration directory (the parent of `custom_components`), and uses it
  when the copy inside the component directory is gone.
- The file inside the component directory still wins, so existing setups keep
  working unchanged.
- Deployments that keep their private settings outside the component
  directory survive the next update.

## 2026-12-09 — 1.5.0

One entry instead of one entry per module.

Until now every optional capability was its own config entry, tagged with a
private `_entry_kind` in `entry.data`, and "add integration" opened a menu
listing the ones you had not added yet. That menu was the tell: the entries
were features, not devices. None of them owned a device either — the
`device_tracker` platform hangs off the main entry and everything else
registers globally — so the entries were buying exactly one thing, the ability
to delete a feature on its own.

- **A single entry.** `Xiaomi Voice Bridge` is now added once. Its options
  open a menu of sections: 点歌 / AI 音乐助手 / 摄像头 / 洗衣机 / 爱快在场.
  Each section saves only its own fields, so editing one never clears another.
- **Each optional module has a switch** (`camera_enabled`, `washer_enabled`,
  `presence_enabled`). Off means "not configured": no services, no endpoints,
  no polling. The key is absent in older configs and treated as on.
- **Old entries are migrated, not abandoned.** Whatever you had as separate
  LLM / camera / washer / presence entries is merged into the surviving
  entry's options, the switches are written in as on, and the old entries are
  removed. Nothing has to be retyped.
- **Adding the integration twice now just says "already configured"** instead
  of showing a four-row menu of half-labelled options.
- `site_config` reads the one entry; `camera_enabled` / `washer_enabled`
  / `presence_enabled` decide whether a module counts as configured.
- `_get_config` merges a single config again; the LLM namespace special case
  stays only for configs that have not been migrated yet.

## 2026-12-09 — 1.4.3

Two real bugs behind "the add-entry page is empty" and "tapping two of the rows
errors out". Both were in 1.4.2, and only one of them was mine.

**Chinese UI never loaded.** HA resolves a translation file by literal language
code — `helpers/translation.py` does `file_name = f"{language}.json"` — and
Simplified Chinese is `zh-Hans`, not `zh`. The integration shipped
`translations/zh.json`, so nothing ever matched it: the menu returned four
option keys and the frontend had no labels to render them with, leaving four
arrows pointing at nothing. Renamed to `translations/zh-Hans.json`, matching
every other custom integration on the same host (`ikuai_connect`,
`xiaomi_miot`, `xiaomi_home`). `en.json` was correct all along, which is why
the failure only showed up in Chinese.

**The data-source dropdown broke the form.** 1.4.3's new field validated with
`vol.All(_clean, SelectSelector)`. HA serialises the schema to describe each
field to the frontend, and `probatio` refuses to serialise a bare callable:
`ValueError: unable to serialize schema: <function _source_field.<locals>._clean>`,
raised inside the HTTP handler, so opening the LLM or presence step returned a
500 and the app showed a generic error. Any `vol.All` wrapping a plain function
hits this; the validation is now a plain `SelectSelector` and the default is
sanitised when the form is built instead. Covered by a serialisation check that
runs the real `probatio.to_field_list` inside the HA container, since the local
unit tests never touch that path.

Deploying either fix needs an HA restart; the app also caches the translation
bundle, so a stale row of labels can survive one reload.

## 2026-12-09 — 1.4.2

Borrowed config becomes an explicit reference instead of an implicit
"first entry of that domain".

The LLM entry and the presence entry both reused another integration's
credentials when their own fields were blank — `extended_openai_conversation`
and `ikuai_connect` respectively. That still holds, but which entry gets read
was invisible and always "the first one".

- **New "data source" dropdown** in both entries. It lists the sibling
  integration's configured entries and stores the chosen `entry_id`; the
  credentials themselves stay in that one place. Blank = automatic, which
  keeps the old behaviour, so no migration is needed.
- **Explicit means explicit.** Picking an entry makes only that one a
  candidate; if its key/token is empty the feature degrades and says so
  instead of silently reading a different entry.
- **Deleted source is handled.** If the referenced entry disappears, the
  runtime logs a warning and falls back to automatic; the form also reopens on
  "automatic" rather than failing validation with a stale id.
- **Missing credentials now warn once**, naming what was missing and where it
  looked, instead of a bare "no LLM endpoint/key configured" per call.
- Creating a presence entry no longer copies the router address into the form
  when `ikuai_connect` exists — it just follows it.
- `site_config` gains `source_entries` / `source_options` / `source_candidates`.
- No `dependencies` in the manifest: requiring `ikuai_connect` would make the
  integration uninstallable for everyone without that router. Manual values
  still work when the sibling integration is absent.

## 2026-12-09 — 1.4.1

Presence becomes an optional config entry, ships in the repo, and is configured
entirely from the UI.

- **Entry-gated.** Presence used to be "on" for anyone whose deployment happened
  to contain `presence.py`: a 30s poller started at every boot, with no switch
  in the UI. Now the 爱快在场 entry is the switch — without it there is no
  poller, no `/api/xiaomi_voice_bridge/presence` (404), no `get_presence` /
  `set_presence_devices` services, and no `device_tracker` entities.
- **`presence.py` and `device_tracker.py` are now part of the integration.**
  They contain no site data: the two iKuai endpoints are read-only public API
  paths, and everything deployment-specific (router address, token, member/MAC
  bindings) lives in the entry.
- **Human ↔ MAC binding is configuration**, one member per line:
  `zhangsan = mac=aa:bb:cc:00:11:22; model=某品牌手机`. The left side is a person
  object id (`zhangsan` → `person.zhangsan`, name inherited from it) or, for people
  without a person entity, just a display name. The right side takes `mac`,
  `term` (iKuai comment) and `model`; any match identifies the device, and one
  member may list several devices.
- **No hardcoded fallback credentials.** `presence.py` used to fall back to a
  literal LAN address and API token. Resolution is now entry → `ikuai_connect`
  → disabled, with a single warning instead of a guess.
- **Members no longer live in code.** Edits rebuild the `device_tracker`
  entities immediately instead of on the next restart, and the last member
  removed stops the poller on its own.
- `site_config._entry()` also reads the config-entry registry, so a platform set
  up before its sibling entry (device_tracker vs. the presence entry) no longer
  sees an empty config depending on load order.
- `local_site.PRESENCE` (untracked) is only used to prefill the new entry form.

## 2026-12-09 — 1.3.0

Camera and washer become optional config entries; nothing is registered for
hardware you do not have.

- **Optional entries.** Besides 语音点歌 (main) and AI 音乐助手 (llm), the
  integration now offers 摄像头 (camera) and 洗衣机 (washer) as their own
  entries. Each stores only its own fields, and each is gated: without the
  entry (and without a local `local_site.py`) the camera endpoints, the
  `list_camera_snaps` / `make_camera_clip` services and `washer_start` are not
  registered at all, instead of existing and failing at call time.
- **`site_config.py`** resolves site values with a clear precedence: config
  entry first, then the untracked `local_site.py` (still honoured so an
  existing deployment keeps working without touching the UI), then nothing.
  Empty entry fields no longer shadow working local values.
- **Migration is free.** New entries prefill from `local_site.py` when present,
  and the camera entry takes `短名=ID` / `短名=流名` lines, so moving off the
  file is a matter of opening the form and pressing submit.
- Entries added while HA is running take effect immediately: services and HTTP
  endpoints are (re)evaluated in the update listener instead of waiting for a
  restart.

## 2026-12-09 — 1.2.1

Security fix: site-specific values that had been committed by mistake now live
in an untracked `local_site.py`.

- 1.2.0 shipped `cam_intercom.py`, `cam_live.py` and `washer.py` with the
  author's own deployment values baked in: an NVR HTTP-Basic credential, three
  camera UUIDs, a go2rtc stream map, the washer's `midealocal` device id and
  the default-program helper entity. None of that belongs in a public plugin.
- Those constants (and the `CAM_TALK` / `CAM_LIVE` / `WASHER` blocks used by
  the snapshot and clip handlers in `__init__.py`) now come from
  `custom_components/xiaomi_voice_bridge/local_site.py`, which is gitignored.
  When the file is absent the camera endpoints, the intercom proxy and the
  washer helper lookup are disabled — the integration still loads, and
  `make_camera_clip` returns `nvr_not_configured` instead of failing.
- Anyone who deployed 1.2.0 should rotate the NVR credential it exposed:
  removing the value from the tree does not remove it from git history or from
  the 1.2.0 release artifact.

## 2026-12-09 — 1.2.0

LLM music assistant: the bridge now understands "心情有点低落，帮我放歌" style
requests, and stops blindly playing the first Subsonic search hit.

- **Four-way routing in `play`**: every utterance is classified as playback
  control, appliance, explicit song request, or LLM fallback. Control commands
  still belong to the event listener, appliance commands to HA automations, and
  only the leftover (no song name, no control word) reaches the LLM. The route
  decision happens before the existing 90s dedup so the LLM is not called twice
  for one sentence.
- **LLM calls the OpenAI-compatible endpoint directly**, not HA's
  `conversation.process`: the configured conversation agent has an
  announcement action that fails (`media_player.media_play_announcement not
  found`), and a chat completion gives parseable JSON without that layer.
- **Mood playlists are memory-only**: the model returns `{reply, songs[]}`,
  each suggestion is validated with Subsonic `search3` (title is mandatory,
  artist mismatch only down-ranks), misses are dropped, the first verified
  track is pushed immediately and the rest are appended to the per-speaker
  queue. Nothing is written back to Subsonic. The model's reply replaces the
  old "正在搜索" TTS.
- **Point-song miss now asks the LLM to pick**: previously, when neither an
  artist match nor a title match existed, the code played `tags[0]` — often a
  children's-choir or guitar cover of the requested song. Now, whenever the
  ideal hit (artist match + title exactly equal to the query) is absent, the
  LLM gets the candidate list and returns an index. Falls back to the old
  behaviour when the switch is off or the call fails.
- **Version-aware scoring**: "钢琴版 / 纯音乐 / 伴奏" used to be penalised
  unconditionally, which is exactly wrong for 舒缓/治愈 requests, and "原唱"
  was in the penalty list by mistake. Scoring is now intent-aware — calm
  requests boost instrumental versions, explicit requests only slightly
  down-rank covers, and 原唱 is never penalised.
- **Two config entries**: the integration now exposes 语音点歌 (main) and
  AI 音乐助手 (LLM) as separate entries, so LLM endpoint/key/model/timeouts
  and the three switches live in their own dialog. Entries store an
  `_entry_kind` marker; entries created before this release have no marker and
  are treated as the main entry, so upgrades need no migration. LLM settings
  are merged into the flat config that the rest of the code reads, and only the
  main entry forwards the `device_tracker` platform.
- **Repo completeness**: `washer.py`, `cam_live.py` and `cam_intercom.py` were
  running on the HA host but had never been committed; `__init__.py` imports
  them, so they are now in the tree along with their `services.yaml` entries.
- **Deployment-side modules stay out**: `presence.py` (iKuai terminal presence,
  holds a router API token) and its `device_tracker` platform are local
  deployment code, not plugin features. `__init__.py` now imports them
  optionally and skips the presence services / HTTP endpoints / background
  poller / platform forward when the files are absent, so the public repo loads
  cleanly while a deployment that ships those files keeps the feature.

## 2026-12-06 — 1.1.11

Subsonic salt is now generated by the plugin at runtime instead of being a
user-entered config field.

- Removed the `salt` field from the config flow. The salt was never validated
  by the server (lxserver recomputes `md5(password + s)` from the `s` in each
  request), so asking the user to enter one had no effect beyond picking a
  value that is sent in clear text.
- A random salt is generated once per runtime with `secrets.token_hex(16)` and
  reused for all requests, keeping stream URLs and token checks consistent.
- Existing config entries that still hold an old `your_salt` value keep working:
  stored salt is deliberately ignored and replaced by the runtime value. Only
  the Subsonic `u/t/s` scheme is affected; playback behaviour is unchanged.

## 2026-12-06 — 1.1.10

Playback target is now bound to the speaker that actually heard the command.

- **"谁发起谁播放"**: removed the `speakers[0]` fallback from the play/stop
  routing. When a voice command has no originating speaker, the bridge now
  skips instead of guessing the first checked speaker, so a command spoken on
  one device can no longer start or stop playback on a different one.
- The UI "speakers" checkboxes remain a discovery/selection aid only; they are
  not a playback-routing priority.

## 2026-12-05 — 1.1.9

Stream and config hardening, driven by "playlist plays then fails" reports.

- **Stream view caches while playing**: bytes relayed to the speaker are teed
  into `xiaomi_preload/*.part` and atomically promoted only when the whole
  track arrived and the mp3 header is valid; an aborted relay drops the part
  file. Playback never waits for the cache, so the first track of a playlist
  still starts immediately, and the next track hits a ready local file.
- **Config flow**: the default `local_host` is a LAN address instead of
  `http://127.0.0.1:8123` (speakers used to pull the stream from themselves);
  pre-selected speakers are filtered against the live `media_player` list so a
  hard-coded placeholder can no longer be submitted; `stream_bitrate` is a
  numeric field (32-320), fixing `expected str` when the UI submits a string.
- **ubus calls are serialised per device** (`asyncio.Lock`, matching
  songloft's ubus queue), and only `data.code != 0` counts as failure.
- **Push falls back** to `player_play_url` when `player_play_music` is
  rejected; TTS walks `xiaomi_miot.intelligent_speaker` →
  `player_play_tts` → `mibrain/text_to_speech`, with a start margin before the
  announce wait.

## 2026-12-03 — 1.1.8

Added `xiaomi_voice_bridge.parse_time` (response-only service). It turns a
Chinese time phrase into an absolute local datetime so automations can schedule
appliances without re-implementing date parsing in Jinja:

- dates: 今天 / 今晚 / 明天 / 明早 / 后天 / 大后天 / 周X / 下周X;
- times: `6:30`, `6点半`, `18点30`, `下午3点`, `晚上8点`, `中午1点`;
- relative: `半小时后`, `2小时后`, `10分钟后`;
- refuses anything beyond 7 days (`too_far`) and explicit dates such as
  `12月5日` (`unsupported_date`) instead of guessing;
- a time that already passed *today* returns `past: true` so the caller can ask
  instead of silently rolling to tomorrow.

Pure parser (`appliance_time.py`), no HA imports, unit-testable with plain
Python.

## 2026-12-02 — latency

Symptom: after "播放歌单三石" the speaker said "稍后" and then waited roughly
10-16 seconds before audio; "下一首" took about 12-13 seconds; one track failed
with `stream view: empty upstream body`.

Root cause: `push_song` probed the mp3 stream twice (5s each) before every push,
but the probe result no longer changed the URL, so it only added latency. The
queue watcher and a near-simultaneous voice "next" could also both advance.

Changes:

- removed the pre-push probe; the URL is pushed immediately;
- preload the next queue song to `/config/xiaomi_preload/<id>_<kbps>.mp3` in the
  background, and let the stream view serve it when complete (falls back to the
  live relay on any failure);
- `_advance` ignores a second advance within 1s, covering watcher auto-advance
  racing a voice "next";
- single-song playback has no next item, so it is not preloaded.

## 2026-12-02 — empty stream body

Symptom: point-song occasionally played nothing; HA log showed
`stream view: empty upstream body` and `upstream error ... [Connection reset by peer]`.

Root cause (two independent faults):

1. The upstream handed a third-party CDN direct link over as a 302. The HA host could
   not reach that CDN hop (TLS reset), so the relay had nothing to forward.
2. lxserver sends `200` before ffmpeg produces data, so a failed transcode surfaced as
   "200 + 0 bytes". The probe treated that as usable and fell back to the original
   stream, which is normally FLAC (20MB+) and unplayable on the speaker.

Changes:

- probe timeout `1.8s -> 5.0s` (cold transcode first byte measured 0.26-1.23s);
- removed the automatic fall back to the untouched original stream;
- fallback is now a single retry with the same mp3 request (failures are usually transient);
- `?fmt=raw` is kept for manual debugging only; `?fmt=<kbps>` added for ad-hoc bitrate override;
- bitrate is never lowered as a fallback: measured TTFB rises to 7-10s below 128k.

The client always declares `format=mp3` plus `maxBitRate`, so transcoding stays a
server-side responsibility (verified: mp3/128 -> 128kbps, raw -> FLAC, same duration).

When the server side cannot serve the request, prefer letting the relay report the error
over silently degrading to a format the speaker cannot decode.
