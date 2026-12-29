# Xiaomi Voice Bridge

Home Assistant 自定义集成，把小爱音箱的语音指令桥接到 HA 自动化，并接管音乐播放。核心功能：

1. 利用现有 `xiaomi_miot` 凭证，实时轮询小爱音箱对话记录（约 2 秒间隔）。
2. 将每条语音指令以 HA 事件 `xiaomi_voice_command` 广播（字段：`command`、`speaker`、`device_id`、`timestamp`）；HA 自动化据此抢在或让给小爱原生应答。
3. 通过 `xiaomi_voice_bridge.play` 服务处理点歌请求（Subsonic / lxserver 搜索 + 小米 audioID + 局域网流中继）。
4. **AI 助手**：心情 / 模糊点歌交给大模型生成歌单；点歌无精确命中时由大模型从候选里挑歌；知识问句自动联网搜索后回答；家居控制 / 状态查询 / 闲聊优先交 HA 官方对话代理（LiteLLM → one-api + Device control 工具）执行。长回答分段 TTS，避免小爱截断。可配置自称（如「小智」）、关键词白名单 / 黑名单及优先级。代码实现见下文「AI 助手实现（代码，1.10.1–1.11.0）」。
5. **家电控制**（1.8.0，1.9.0 重构，可选）：按 HA 设备勾选后，按「放行 / 接管」处理语音里的家电指令——放行交给小爱或 HA 自动化，接管由音桥直接调用 HA 服务。默认关闭，不勾选就完全不碰家电。1.9.0 起按设备聚合（每台一行、勾选默认全选其实体），并可进详情页挑实体 / 配 JSON 高级项。
6. **洗衣机**（1.9.0 起并入家电控制）：作为家电的一种「洗衣机」类型存在，选程序走 `washer_start`（复用 `washer.py` 的 `washing_data`，HA 原生集成做不到）。不再是独立配置节；升级后需在家电控制里重新勾选。

> 1.7.0 起移除了摄像头（对讲 / 实时流 / 抓拍）与爱快在场（路由器终端判定）两个模块：它们与语音路由无关，只是独立的 HA 服务 / HTTP 端点。**已移交给 3D / 平面布局图模块处理**（视频流、抓拍、在场热点在那里更合适）。老配置里这两个模块的残留键（含 NVR 密码 / 爱快令牌）会在升级时自动清除。

## 依赖

**必需**：

| 依赖 | 用途 | 说明 |
| --- | --- | --- |
| Home Assistant ≥ 2024.1.0 | 运行平台 | 见 `hacs.json` |
| `xiaomi_miot` 集成 | 读取小爱音箱对话记录、下发播放 / TTS | 唯一声明在 `manifest.json` 的 `after_dependencies`；**装了它本集成才拿得到音箱凭证** |
| 小米账号 + 至少一台小爱音箱 | 语音来源 | 音箱需与小爱 App 里已登录的账号绑定 |
| Subsonic 兼容音乐服务器 | 曲库搜索与推流 | 如 Subsonic / Navidrome / Airsonic / lxserver；配置里填地址和账号 |

**可选**（都是软引用，不装不影响安装，只影响对应功能）：

| 依赖 | 解锁的功能 | 不装会怎样 |
| --- | --- | --- |
| OpenAI 兼容 API 端点（在「AI 助手」里填地址与 Key，直连 `/chat/completions`） | AI 助手的情绪歌单 / 挑歌 / 问答 | LLM 相关路径自动停用，点歌仍走关键词 + 搜索结果第一条 |
| HA Assist 首选引擎（1.17.0 起自动跟随，通常由 `litellm` 提供） | 家居控制 / 状态查询 / 自我介绍 / 闲聊走 HA 官方对话代理 | 不配或代理不可用时回退直连 one-api 的纯文本路径 |
| `midea` / `midealocal` 集成 | 家电控制里洗衣机设备的程序（需在详情页 JSON 填 `washer_device_id`） | 洗衣机程序不可用，其它家电（灯 / 空调 / 窗帘…）用 HA 原生实体即可 |
| HA 里已配置的灯 / 空调 / 窗帘 / 开关等实体 | 「家电控制」按设备聚合枚举供勾选（每台一行） | 勾不到设备，家电控制形同关闭 |

> 这里刻意不写进 `manifest.json` 的 `dependencies`：那是**硬依赖**，没装可选集成的人会直接装不上本集成。可选能力走运行时检测或按开关启用，找不到就静默跳过；LLM 端点直接保存在本集成条目里，不软引用其他 LLM 集成。真凭证只存在 HA 本地 `.storage`，本仓库没有任何密钥或内网地址。

## 项目结构

- `__init__.py` — 对话轮询器、去重状态、`xiaomi_voice_command` 事件、配置生命周期（单条目 + 旧多条目迁移）、`parse_time` 服务。
- `music_player.py` — `xiaomi_voice_bridge.play` 服务、TTS / audioID 查询、局域网 MP3 流视图、ubus 停止、语音指令分流（播放控制 / 家电 / 明确点歌 / LLM 兜底）。
- `playlist_player.py` — Subsonic 歌单发现、按音箱独立队列、ubus 播放状态轮询与自动下一首、歌单语音控制。
- `music_extras.py`（1.13.0）— 歌词（`get_lyrics`）、每日推荐（`daily_songs`）、电台列表与点播（`list_radio` / `play_radio`），以及电台转码中继 `GET /api/xiaomi_voice_bridge/radio/{station_id}.mp3`（ffmpeg 转 128k MP3）。
- `ai_music.py` — LLM 音乐助手：情绪点歌生成歌单、点歌无匹配时从候选里挑歌（Subsonic `search3` 校验后入内存队列播放）；1.10.1–1.11.0 起还负责知识问句联网搜索（360 优先 / Bing 兜底）、非点歌请求路由到 HA 官方对话代理（`conversation.process`）以及长回答分段 TTS。
- `quiet.py` — 内置闭嘴词表（家电 / 闲聊 / 小爱原生指令）与它的整体开关、用户额外词的解析；纯 Python，无 HA 依赖，可离线单测。
- `appliance_time.py` — 纯 Python 实现的中文时间短语解析器，供 `parse_time` 调用（仅用标准库，可单元测试）。
- `washer.py` — `washer_start` 服务（洗衣程序 / 水温 / 转速 / 水位，可 dry-run 试算）；也是家电控制里「洗衣机」类型的高级设置 provider。
- `appliance.py` — 家电控制（1.8.0，1.9.0 改设备为中心）：配置存 `appliance_devices`（一台一条，config 为 JSON 字符串），`index()` 展开成扁平条目并兼容 1.8.x 的 `appliance_index`；总开关 + 模式 + 语音别名匹配；`appliance_control` 服务只接受 `turn_on` / `turn_off`（幂等），洗衣机类型转发到 `washer_start`。
- `site_config.py` — 站点配置解析：条目 → `xiaomi_voice_bridge_site.json` → 空；家电控制由 `appliance_enabled` 决定开不开；洗衣机（1.9.0 起）从 `appliance_devices` 里的洗衣机类型推导，老 `washer_enabled` 仅向后兼容。
- `tv_player.py` — 电视投屏/控制/进度口令解析、投屏与跳转确认播报，以及按 HA 实体/设备区域解析触发音箱所在房间（`speaker_room`，1.15.0），随请求把 `room` 传给投屏网关；不持有投屏记录或设备控制地址。

> **站点私有配置放在 HA 配置目录根下的 `xiaomi_voice_bridge_site.json`**（已 gitignore）：洗衣机设备 id 等。这个文件不随仓库发布，也不会被 HACS 更新覆盖。
> 文件不存在时洗衣机默认程序查询自动跳过，其余功能照常。

## 语音指令

- `播放<歌名>` / `点歌<歌名>` — 单曲播放。
- `播放<歌手>的歌曲` / `播放<歌手>的歌` / `来一首<歌手>的歌` — **按歌手出整张队列**：`search3` 取该歌手的曲目，去掉重名版本、把伴奏 / 纯音乐排到队尾，最多 30 首连续播放；播报「好的，为你播放<歌手>的歌曲」。
  只说 `播放<歌手>`（不带「的歌」）时，若结果里有 2 首以上记在该歌手名下且没有同名歌曲，也按歌手处理。
- `播放歌单<名称>` / `随机播放歌单<名称>` — 播放歌单（搜索"我的歌单"及"共享/排行榜歌单"；"随机"会打乱队列）。
- `下一首` / `下一首歌` / `切歌` / `换首歌` / `上一首` — 先切桥接队列；**没有队列**（例如单曲已放完、队列已被清空）或**队列已到底**时，直接让音箱自己切下一首，不会把音乐停掉。
- `暂停` — 暂停（队列观察器暂停时不会自动前进）。
- `停止播放` — 停止并清空队列。
- `收藏` — 将当前歌曲收藏到"我喜爱"（调用 Subsonic `star`）。
- 自动下一首使用 `player_get_play_status`（`play_song_detail.position/duration`）而非固定计时器，暂停或手动停止不会误触发下一首。
- 情绪点歌 — `心情有点低落，帮我放歌`、`想听点安静的钢琴曲放松一下`：命中 LLM 兜底后，由模型给出一句回应 + 歌单，
  逐首用 Subsonic `search3` 校验（曲库里没有的剔除），第一首校验通过立即推流，其余入内存队列（不写 Subsonic 歌单）。

### 分流规则

`play` 服务对每条语音只走一条路径，避免抢家电 automation 的活。判定顺序：

```
电视投屏 → 播放控制 → 关键词白名单 → 家电接管 → 明确点歌 → 关键词黑名单 → 家电放行 → LLM 兜底
```

| 类别 | 例子 | 处理方 |
| --- | --- | --- |
| 电视投屏（1.10.0） | 用电视看现在就出发 / 电视暂停 / 停止投屏 | 事件监听器最先接管（`tv_player.py`），调播放器后端的 `/api/voice/cast`、`/api/dlna/control` |
| 播放控制 | 下一首 / 暂停 / 停止播放 / 收藏 / 播放歌单X | 事件监听器（`xiaomi_voice_command`），永远最高优先级 |
| 关键词白名单 | 帮我查一下客厅空调多少度 | 强制走 LLM；命中即跳过后面所有判定（控制除外） |
| 家电接管（1.8.0） | 打开客厅空调 / 关掉卧室灯（需勾选该实体 + takeover 模式） | 音桥直接调 HA `turn_on`/`turn_off`（幂等），TTS 抢占小爱 |
| 明确点歌 | 播放周杰伦的晴天 / 来一首稻香 | `play` 的关键词路径 |
| 关键词黑名单（内置表 + 你的额外词） | 打开空调 / 九点提醒我 / 今天天气 / 音量调到百分之二十 | 桥接闭嘴，交给 HA 自动化或小爱原生应答 |
| 家电放行（1.8.0） | 客厅空调（无需动作词，勾选实体 + passthrough 模式） | 桥接闭嘴，交给 HA 自动化或小爱 |
| 其余 | 心情不好帮我放歌 / 随便来点舒缓的 | LLM 兜底（可在 AI 助手里关掉） |

**LLM 兜底内部再分流（1.10.1–1.11.0）**：

| 类型 | 例子 | 走向 |
| --- | --- | --- |
| 点歌 / 听歌 / 情绪放歌 | 播放七里香 / 推荐几首歌 / 心情不好放歌 | 直连 one-api，返回 JSON `{reply, songs}`，可推 Subsonic 歌 |
| 家居控制 / 状态查询 / 自我介绍 / 闲聊 | 打开客厅电视插座 / 书房温湿度多少 / 你是谁 | HA 官方对话代理 `conversation.process`（1.17.0 起默认取 Assist 首选引擎，可显式填 `llm_assist_agent` 覆盖）；超时 / 报错 / 关闭时回退直连 |
| 知识问句 | 欢迎来龙餐馆讲的什么故事 / 今天有什么新闻 | 桥先用 360 搜索（失败用 Bing），把结果交给直连模型总结，`songs` 强制为空；搜索失败播固定话术不放歌 |

**为什么顺序是这样**：白名单放在点歌之前，这样「帮我看看周杰伦的晴天是哪年的」进 LLM 而不是被当成点歌；家电接管要求「明确开关动作 + 勾选别名」才算命中，《闹钟》《天气预报》这类歌名不会被误控；黑名单放在点歌之后，这样歌名不会被「提醒 / 天气」吞掉。一句话同时命中黑白名单时，由 `llm_keyword_priority`（默认白名单优先）裁决。

关键词字段都在「AI 助手」一节，逗号分隔可配多条，半角 `,`、全角 `，`、顿号 `、`、分号 `；` 都认。

**内置闭嘴表（1.8.3 起）只能整体开关，不能逐词编辑**：

- 家电（开灯 / 几点 / 天气 / 提醒…）和小爱原生指令（音量 / 声音 / 静音 / 小声点 / 大声点 / 调到百分之…）统一由代码里的内置表提供，开关叫「内置闭嘴词表」，默认开。
- 为什么要闭嘴：音量这类是**设备本地能力**，小爱自己就能执行，音桥没有对应实现。以前它们掉进 LLM，模型会回一句「好的，音量已调低，请多注意保暖」却什么都没做 —— 编造确认比不答更误导。
- 为什么要能整表关掉：某台设备不认其中某个说法时，把整表关掉，再在「额外闭嘴词」里补你自己要的词就行，不用等改代码。
- 「额外闭嘴词」文本框只存**你自己加的**词；以前存进去的整份内置表快照会在读取时被自动剔除，下一次保存表单就只留你的词（不会冻结成一份过期的表）。
- 关掉整表后，原本被吞掉的家电 / 闲聊句子会一路往下走到 LLM，所以关之前想清楚。

**大模型不会替没做的操作说「好的」（1.8.4 起）**：即使关掉闭嘴表、或模型不理会提示词，
LLM 路径里只要没真的从曲库放出歌，回复中出现「好的 / 已经帮你… + 调音量 / 开关 /
设闹钟 / 查询」这类确认就会被替换成一句明确的「抱歉，这个我暂时做不到，我只能帮你
点歌放歌」。安慰类和身份问答照常，真放歌时的「这就为你播放」也照常。

点歌时如果没有命中"歌手匹配 + 标题精确等于歌名"的理想结果，会先让 LLM 从候选里挑一首，取代原来直接播搜索结果第一条；
LLM 关闭或调用失败时回退到原逻辑。舒缓/治愈类意图下钢琴版、纯音乐不会被降权剔除，明确点歌时才轻微降权改编版本。

> 心情类（「心情有点低落，帮我放歌」）走的是最后的 **LLM 兜底**，不是白名单：它命中情绪词但没有具体歌名，天然落进 `llm` 分支，由 `llm_enabled` + `llm_mood_enabled` 两个开关控制。

### 电视语音投屏（1.10.0）

给语音桥配一个「播放器后端」（本仓库之外的 18098 服务，提供搜索选片、DLNA 投屏、转码/字幕、进度回写），就能用小爱把影视投到电视：

- `用电视看现在就出发` / `在电视上播放天赐的声音` / `把龙猫投屏到客厅电视` — 后端搜索片库并投屏；剧集按该账号的观看记录续播（由后端决定播哪一集、第几秒）。
- `播放电影欢迎来龙餐馆` / `我想看电视剧庆余年` / `播放综艺天赐的声音` / `播放纪录片书简阅中国` / `播放动漫罗小黑战记` — 明确说了「电影/电视剧/纪录片/动漫/综艺… + 片名」时，不带「电视/投屏」也走投屏；片名前的类型词会被剥离并作为 `kind` 传给后端（同名电影/剧集/综艺时优先匹配对应类型与题材）。只说了「播放电影」「播放电视剧」但没有片名时不乱点歌。
- 电视剧/综艺/纪录片支持季/集点播与缺集号兜底：`播放电视剧两京十五日第一集`、`播放综艺现在就出发第19集`；后端按 `SxxExx` / 名称恢复季集号，缺失 `IndexNumber` 的综艺分集也能选中，显示不再出现「第 0 集」。口述/ASR 听错片名（如「两清十五日」→《两京十五日》）时后端会做局部片段回查 + 标题相似度兜底。
- 句尾带 `原画` / `直推` — 要求原画直推（不转码）；默认走服务端转码 + 字幕烧录。
- `电视暂停` / `电视继续` / `停止投屏` — 控制当前投屏会话；未配置 `tv_device` 时后端沿用最近一次投屏记录里的电视。`关闭电视`、`电视音量调小`、`打开电视` 等**不会**被接管，仍交家电控制或小爱原生。
- 进度口令（无需再说片名，后端按设备定位该音箱所在房间的投屏记录并重投）：`快进到十分钟`、`跳转到1小时20分`、`快进到 10:30`、`快退30秒`、`快进5分钟`、`回到开头` / `从头播放`；可带「电视/投屏」前缀（如 `电视快进到十分钟`），也可直接说 `快进到十分钟`。
- 房间定位（1.15.0）：语音桥按 HA 实体/设备区域解析触发音箱所在房间，随投屏/控制/跳转请求附带 `room`；后端按设备维度保存投屏记录，未指定电视时只控制该房间的电视，多房间互不串台。
- 请求会把触发音箱的 `speaker`（HA 实体 id）带给后端，后端可据此按「音箱 → 绿联账号」绑定决定续播位置与回写账号。
- 每次命中会触发 `xiaomi_voice_bridge_tv_result` 事件（`ok / command / speaker / parsed / detail / response`），方便自动化或排障。
- 投屏成功后会复用小爱 TTS 播报一句 `好的，正在电视上播放《XXX》`（用于盖过小爱先回的「对不起，我还在学习中」），由 `tv_cast_announce` 控制，默认 `true`；设为 `false` 可关闭。跳转成功同样播报新位置（如 `好的，已快进到10分`）；暂停/继续/停止等控制句不播报。

**启用方式**（两处任选其一；都不配时该功能完全不生效，口令照旧走点歌/LLM）：

1. 配置条目里加 `tv_cast_base: "http://<nas>:18098"`（还可配 `tv_cast_enabled: false` 单独关掉、`tv_device: "客厅"` 指定投屏设备名子串、`tv_cast_keywords` 自定义触发设备词、`tv_cast_timeout_sec` 超时、`tv_cast_announce: false` 关闭投屏确认播报）；
2. 或放到 HA 配置目录根的私有文件 `xiaomi_voice_bridge_site.json`：`{"tv_cast_base": "http://<nas>:18098"}`（公网仓库不写内网地址，推荐这种）。

**注意**：带电视设备词（电视/投屏/大屏）或明确说「电影/电视剧/纪录片/动漫/综艺… + 片名」的口令走投屏；普通点歌的 `播放 XX` 不受影响。「电影主题曲/原声」这类仍交回点歌；「打开电视 / 关闭电视 / 电视音量」留给家电接管或小爱原生，只接管含播放动词的句子和明确的投屏控制词。

**跨项目边界**：本仓库只负责口令解析、HA 侧音箱所在房间解析、HTTP 调用与 `xiaomi_voice_bridge_tv_result` 事件；媒体搜索、选集续播、DLNA 发现/控制、转码/字幕、播放进度以及按设备维度的投屏记录缓存（`devices`/`speakers`/`rooms`）全部在独立项目 `../home-cast-gateway`（原 `ugreen-web-player`）中完成，两端只通过版本化契约 `../home-cast-gateway/docs/api-contract.json` 衔接（联合测试：`../home-cast-gateway/tests/test_voice_bridge_contract.py`）。仓库不含内网地址、密钥或对方代码。部署侧的线上文件只做单向核对：`node deploy/pull_live.mjs` 从 HA 组件目录拉取只读快照到 `deploy/snapshots/current/` 并与本仓库比对 md5，绝不反向修改源码；`deploy/snapshots/1.9.3/` 为早期历史快照归档。

## 安装

将 `custom_components/xiaomi_voice_bridge/` 复制到 HA 配置目录，重启 HA 后在 设置 → 设备与服务 中添加集成。

## 从 GitHub 部署

发布 = 在仓库 commit + push。部署 = 在 HA 主机上从 GitHub 拉取：

```sh
git clone --depth 1 https://github.com/pyss56/xiaomi_voice_bridge.git <cache-dir>   # 首次拉取
git -C <cache-dir> fetch --depth 1 origin main && git -C <cache-dir> reset --hard origin/main  # 更新
cp -f <cache-dir>/custom_components/xiaomi_voice_bridge/* <HA_CONFIG>/custom_components/xiaomi_voice_bridge/
cp -f <cache-dir>/custom_components/xiaomi_voice_bridge/translations/* <HA_CONFIG>/custom_components/xiaomi_voice_bridge/translations/
rm -rf <HA_CONFIG>/custom_components/xiaomi_voice_bridge/__pycache__
# 重启 HA
```

真实凭证始终存放在 HA 本地 `.storage` 中，不会出现在本仓库。

改过 `translations/*.json` 后必须重启 HA，否则配置界面还是旧文案。客户端还会再缓存一层：手机 App 里新增的配置项可能显示成**空行**（只有箭头没有文字），彻底退出 App 重开、或 App 里「设置 → 疑难解答 → 重置前端缓存」即可恢复。判断是缓存还是真缺文案：菜单项数量对、但文字全空，就是缓存。

## 发布流程

Marketplace 安装基于版本号：单纯 push 新 commit 不会触发更新，必须创建 **tag 等于 `manifest.json` 中 `version` 的 GitHub Release**。

`.github/workflows/release.yml` 会在 push `main` 且当前版本尚无 Release 时自动创建，当 `custom_components/**` 有改动但未升级版本号时会发出警告。

推荐在仓库根目录使用发布脚本：

```sh
node scripts/release.mjs                    # 1.1.3 -> 1.1.4，自动 commit、push 并等待 Release 创建
node scripts/release.mjs --minor            # 1.2.0
node scripts/release.mjs --set 2.0.0 --notes "说明变更内容"
node scripts/release.mjs --dry-run          # 仅检查，不发布
```

脚本在确认 Release 真实存在（draft 或 pre-release 视为失败）后才会报告成功。可选 `--ha` 参数刷新 Home Assistant Marketplace 条目并打印当前版本状态；`--ha --install` 同时执行安装（之后需重启 HA）。`--ha` 需要 `HA_URL` 加 `HA_TOKEN` 或 `HA_TOKEN_FILE`，地址和 token 均不会写入本仓库。

### 版本号约定

`x.y.z` 三位各有含义，不是「改一次升一位」：

- **第三位 `z`（patch）** — 修 bug、改文案、内部整理、安全修补。凡是让已发布功能「按原样工作得更好」的改动都走这里。安全修复必须单独发 patch，不等下一个功能批次。
- **第二位 `y`（minor）** — 一批新功能。本项目里基本对应「新增一个配置分节」或一条新的服务链。功能先在本地攒成一批，一次发一个 minor，而不是做一半发一次。
  **默认不动第二位**：除非明确要求升 minor，否则只升第三位（patch）。
- **第一位 `x`（major）** — 不兼容变更：条目字段改名或语义变化、服务参数含义变化、要求用户手动迁移（例如历史上那次全历史脱敏重写）。

配套规则：

- 一个 minor 之后紧跟着的修补只升 patch，别把修补再升成 minor。
- 同一个版本号只发一次。改了代码就升 patch 出新 Release，不要用 `--set` 复用旧号去改已有 Release 的内容。
- 已发布版本确实有遗漏需要修（如 1.4.1 发出去才发现文案里留着真实地址）：删 Release、删本地和远端 tag，提交修正后重推，让工作流按同一个号重建到新 commit。
- 允许空号。1.4.0 曾在开发期写进 `manifest.json` 但从未打 tag，随后按 patch 递增成 1.4.1；Marketplace 只比较版本大小，跳号不影响更新判断，不必补发。
- `CHANGELOG.md` 的标题用最终发布号，并在发版前改好 —— 发版脚本只提交 `manifest.json`，`CHANGELOG` 要单独 commit。

## 事件消费

```yaml
triggers:
  - platform: event
    event_type: xiaomi_voice_command
```

`trigger.event.data.command` 包含识别到的文本，`trigger.event.data.speaker` 为触发指令的音箱实体。

## 配置

集成只有**一个条目**。点「添加集成」选中本集成后，会先进「语音点歌」主配置页；以后在条目的「配置」里按节编辑。

主配置页要填：Subsonic 基础地址 / 用户 / 密码、音箱列表、`local_host`（HA 的局域网地址）、以及一组关键词（点歌 / 下一首 / 暂停 / 停止 / 歌单 / 收藏等）。这些是通用功能，始终可见。

可选功能（家电控制）**默认不在菜单里**——点「更多功能」勾选后才出现它的配置节。不想要了就进到家电控制配置页，勾底部的「删除此功能」并提交：它会从菜单移除、清空配置、并关掉功能开关（不可撤销）；不再有单独的「删除功能」菜单项。1.9.0 起洗衣机并入家电控制，不再单独占一个配置节。

| 分节 | 里面配什么 | 关掉 / 删除会怎样 |
| --- | --- | --- |
| **语音点歌**（必需） | Subsonic 基础地址 / 凭证 / 音箱列表 / `local_host` / 点歌关键词 | 语音点歌整体不可用 |
| **AI 助手** | LLM 总开关、情绪兜底、点歌挑歌、OpenAI 兼容 API 地址 / Key / 模型 / 超时、**大模型自称**、**关键词白名单 / 黑名单 / 优先级**、**官方对话代理开关与实体 id（1.11.0）** | 不调 LLM，点歌走关键词 + 搜索结果第一条 |
| **家电控制**（1.8.0，1.9.0 重构，在「更多功能」添加后可见） | **总开关**、**控制模式**（放行 / 接管）、**允许控制的设备**（按 HA 设备聚合，每台一行）、**编辑设备详情**（挑实体 / 别名 / 类型 / JSON 高级配置，含洗衣机） | 总开关关掉：音桥完全不碰家电，`appliance_control` / `washer_start` 服务不注册；删除则清空全部配置 |

### 家电控制（1.8.0，1.9.0 重构为按设备两步向导）

**默认关闭**：不打开总开关、不勾选设备，音桥对家电零干预——小爱原生和 HA 自动化照常工作，跟没装插件一样。这正是「开启才能控制家电」的语义。

主表字段：

| 字段 | 作用 |
| --- | --- |
| **启用家电控制** | 总开关。关闭时连 `appliance_control` / `washer_start` 服务都不注册 |
| **控制模式** | `放行`：命中的语音桥接闭嘴，交给 HA 自动化 / 小爱；`接管`：音桥直接调 HA `turn_on`/`turn_off` 并用 TTS 抢占小爱。默认放行 |
| **允许控制的设备** | 按 HA `device_registry` 聚合，**每台设备一行**（名称 · 区域 · 实体数）；勾选一台即默认纳入其下**全部实体**。无归属实体按 domain 归到「未分组」 |
| **编辑设备详情** | 先勾选设备并保存一次，再从下拉选一台进详情页（见下） |

详情页字段（选一台设备进入）：

| 字段 | 作用 |
| --- | --- |
| **纳入的实体 / 反选** | 挑该设备要纳入的实体；勾「反选」取补集（实现逆勾选）。只有纳入的实体才会被放行或接管 |
| **语音别名** | 至少 2 个字的别名，逗号分隔多条，如 `客厅空调,客厅的空调`。语音里出现别名才算命中该设备 |
| **设备类型** | 普通家电：只做开关；**洗衣机**：可选程序（复用 `washer.py` 的 `washing_data`，HA 现有 midea 集成做不到选程序） |
| **默认程序 / JSON 高级配置** | 默认程序下拉写入 JSON 的 `default_program`；JSON 框可配 `programs`（多模式清单）、`washer_device_id`（midea 设备 id）等。顶层须为对象 `{...}`，写错会拦截不保存。留空 = 跟随机器面板设置 |

**双重执行风险（务必了解）**：音桥靠轮询（约 2 秒）拿到语音，而小爱对「开灯 / 关灯」是即时执行的。接管模式下音桥很可能晚于小爱动作，于是同一句被处理两次。缓解手段：只发 `turn_on` / `turn_off` 幂等指令（绝不用 `toggle`），所以「开灯」重复下发仍然只是开；温度 / 程序这类幂等设置也无害。若你家已有可靠的 HA 自动化在控家电，**用放行模式**即可，不必接管。

> 摄像头与爱快在场已从音桥移除，归属 3D / 平面布局图模块处理；这里不再提供对讲、实时流、抓拍与人在家判定。

### AI 助手的关键词配置

| 字段 | 作用 |
| --- | --- |
| **关键词白名单** | 命中就强制走大模型，优先于点歌 / 黑名单判定。适合「帮我查一下客厅空调多少度」这类本该回答、却会被家电词静音的话 |
| **内置闭嘴词表** | 家电 / 闲聊 / 小爱原生指令（音量、静音、大声小声…）整表开关，默认开。只能整体生效或整体失效，不逐词编辑 —— 某台设备不认某个说法时关掉整表，再用下一行的字段补词 |
| **额外闭嘴词** | 只填你自己要加的闭嘴词（逗号分隔）。内置词不在这里；旧配置存进去的整份内置表快照会被自动剔除 |
| **优先级** | 一句话同时命中白/黑名单时谁胜出，默认白名单优先 |
| **大模型自称** | 如填 `小智`，LLM 会以「小智」自居并用第一人称回答；留空则沿用「家庭语音助手」 |

三个关键词字段都是逗号分隔可配多条，子串匹配：写 `帮我查` 就能命中「帮我查一下客厅空调」。是全角逗号 `，`、顿号 `、`、分号 `；` 都认。

**LLM 端点 = 本条目自持，直连 OpenAI 兼容 `/chat/completions`（1.16.0）。** 「AI 助手」节直接填 API 地址、Key 与模型名，不再需要 `extended_openai_conversation` 或其他 LLM 集成。从 1.15.x 升级时，`async_setup_entry` 会把原「数据源」指向的条目端点 / 密钥一次性迁入本条目并清掉旧字段；升级后即可从 HA 删除旧集成。若当时没找到旧数据源，会告警提醒手填，其余功能不受影响。

「官方对话代理」（`llm_assist_enabled` / `llm_assist_agent`）是另一条独立路径：非点歌请求优先交给 HA 的 conversation agent（通常由 `litellm` 提供，可带 AI tools），不可用时回退到上面的直连端点。

真实凭证存放于 HA 本地 `.storage`，不会出现在本仓库。`xiaomi_voice_bridge_site.json` 作为**本机预填 / 兜底**：条目里没填的值会从它读取，没有就视为未配置。

### 界面截图

下图为脱敏示意图（所有地址 / 账号 / 设备 ID 均为占位符，非真实数据）：

![配置菜单、更多功能与页内删除](docs/images/config-menu.png)

![AI 助手关键词配置](docs/images/ai-assistant.png)

## 服务

- `xiaomi_voice_bridge.play` — 供内部轮询器调用的音乐分发服务。
- `xiaomi_voice_bridge.parse_time` — 纯响应、无副作用：将中文时间短语解析为本地绝对时间。
- `xiaomi_voice_bridge.search_songs` / `play_songs`（1.12.0，带返回值）— 只读搜歌返回候选；按传入歌曲列表建队列播放。
- `xiaomi_voice_bridge.get_lyrics` / `daily_songs` / `list_radio`（1.13.0，带返回值）— 当前曲目逐行歌词（可含翻译）、当日推荐曲目、电台列表。
- `xiaomi_voice_bridge.play_radio`（1.13.0）— 清空队列并把指定电台经转码中继推送到音箱。

```yaml
- action: xiaomi_voice_bridge.parse_time
  data:
    text: "明天早上六点半"
  response_variable: parsed
# parsed: {ok: true, datetime: "2026-12-04 06:30:00", label: "明天 06:30", past: false}
```

支持的日期：今天 / 今晚 / 明天 / 明早 / 后天 / 大后天 / 周X / 下周X。支持的时间：`6:30`、`6点半`、`18点30`、`下午3点`、`晚上8点`、`中午1点`。相对时间：`半小时后`、`2小时后`、`10分钟后`。

解析失败返回 `{"ok": false, "reason": ...}`，可能的原因有 `no_time`、`too_far`（超过 7 天）或 `unsupported_date`（例如 `12月5日`）。若时间已过，则返回 `past: true` 而不会静默滚动到明天。

## AI 助手实现（代码，1.10.1–1.11.0）

> 本节只讲代码实现。HA 侧的 LiteLLM / 对话代理配置、暴露清单、设备命名与备份等属于私有部署信息，保存在本地 `local/ai-assistant-config.md`（已 gitignore，不随仓库发布）。

### 路由：`ai_music._ask_llm`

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

- 知识问句无论模型返回什么，都强制 `candidates = []`，绝不放歌；
- 非点歌、无候选时：`source == "assist"` 的回复视为工具真实执行结果，标记 `trusted`，**不套** `guard_llm_reply()`；只有直连模型路径继续把「好的，已经帮你…」这类假确认替换为能力边界话术；
- 播报改走 `speak_text()`（见「分段 TTS」）。

### 联网搜索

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

### 官方 AI tools 调用

- `assist_enabled(cfg)` / `assist_agent_id(cfg)` / `preferred_assist_agent(hass)`：读取 `llm_assist_enabled` / `llm_assist_agent`；`llm_assist_agent` 留空时不写死任何具体 agent 实体 id，运行时读取 HA Assist 首选管道的 `conversation_engine`，因此更换 LLM URL、模型编码或代理只需在 HA 界面操作。
- `_ask_assist_agent(hass, command, cfg)`：
  - `hass.services.async_call("conversation", "process", data, blocking=True, return_response=True)`；
  - `data = {"text": command, "agent_id": agent_id}`，会话复用后再加 `conversation_id`；
  - 外层 `asyncio.wait_for` 超时（默认 15 秒），超时 / 异常 / 返回空文本都返回 `None`，由 `_ask_llm()` 回退直连；
  - `hass.data[DOMAIN]["_assist_conversations"]` 保存最近一次 `conversation_id` 与时间戳（按音箱缺省键 `_default` 复用），TTL 为 `ASSIST_CONV_TTL_SEC = 600` 秒，支持「那关掉它」这类追问；
  - 取 `response.speech.plain.speech`，经 `clean_spoken_text(reply, llm_reply_max_chars)` 清洗后返回 `source: "assist"`；无内容视为失败。
- 调用官方 tools 的对话代理由 HA 侧提供（如 LiteLLM 集成 → one-api + `Device control` 工具集）；音桥不直接接触其配置和密钥。

### 分段 TTS

常量：`TTS_CHUNK_MAX_CHARS = 32`，`REPLY_MAX_CHARS_DEFAULT = 120`。

- `clean_spoken_text(text, limit)`：去 Markdown / 链接 / emoji、压缩空白、按句读截断到上限；官方代理与直连回复共用。
- `split_speech_text(text, max_chars)`：按 `。！？!?；;…` 与 `，,、` 切分后重新装箱，单段不超过 32 字；超长无标点片段按 32 字硬切；最小阈值 8 字。
- `_speech_wait_seconds(chunk, cfg)`：`0.9 + max(tts_char_sec, 0.24) * 有效字数 + max(tts_tail_sec, 0.4)`，保守估计上一段播放结束时间。
- `speak_text(hass, session, cloud, device_id, speaker, text, cfg)`：进入时 `_speech_token(..., bump=True)` 取新令牌，逐段 `await _tts(...)`；每段前比对令牌，不一致立即停止（被新口令抢占）；段间 `await asyncio.sleep(等待秒数)`。
- `bump_speech_token(hass, speaker)`：由 `__init__.py` 的轮询器在新语音指令到来时调用，使上一轮未播完的分段循环自觉退出。
- 原因：`xiaomi_miot.intelligent_speaker` 的 `play_text` 单次文本过长会被小爱云端截断，表现为回答说到一半没声；分段后每段都很短，同时允许被新口令及时打断。

### 配置定义与测试

- `__init__.py` 的 `DEFAULT_CONFIG` 新增：`llm_assist_enabled: True`、`llm_assist_agent: ""`（跟随 Assist 首选引擎）、`llm_assist_timeout_sec: 15.0`、`llm_reply_max_chars: 120`；
- `config_flow.py` 的 AI 助手表单新增 `llm_assist_enabled`（布尔）与 `llm_assist_agent`（字符串）字段；`translations/zh-Hans.json` 与 `en.json` 补充对应文案；
- 离线测试：`_test_ai_music_logic.py` 覆盖路由纯函数（音乐 / 家居 / 知识 / 自我介绍）、`split_speech_text`、`clean_spoken_text`、官方代理调用与失败回退、`source=assist` 不套假确认、分段播报与抢占取消等；纯假对象即可运行，不访问网络或真实 HA。

### 已知边界

- 唤醒词与片名偶尔被小爱 ASR 听错（如「餐馆」→「餐厅馆」），属于小爱云端识别，音桥无法修正；
- 官方 AI tools 直接执行、不逐条确认；能操作的范围完全由暴露清单决定；
- Bing（`ensearch=1`）从部分出口仍不稳定，360 也可能改版；搜索失败一律固定话术拒答，不编造、不放歌；
- 知识问答的联网链路依赖直连 one-api 的模型总结，因此知识问句不受 `llm_assist_enabled` 开关影响。

## 更新日志

参见 [CHANGELOG.md](CHANGELOG.md)。

## 致谢

- 整体架构和语音指令分发流程深度参考了 [songloft-org/songloft](https://github.com/songloft-org/songloft) 的设计，感谢该项目展示了如何将小米音箱事件与 HA 自动化干净地桥接起来。
