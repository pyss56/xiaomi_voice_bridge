# Xiaomi Voice Bridge

Home Assistant 自定义集成，把小爱音箱的语音指令桥接到 HA 自动化，并接管音乐播放。核心功能：

1. 利用现有 `xiaomi_miot` 凭证，实时轮询小爱音箱对话记录（约 2 秒间隔）。
2. 将每条语音指令以 HA 事件 `xiaomi_voice_command` 广播（字段：`command`、`speaker`、`device_id`、`timestamp`）；HA 自动化据此抢在或让给小爱原生应答。
3. 通过 `xiaomi_voice_bridge.play` 服务处理点歌请求（Subsonic / lxserver 搜索 + 小米 audioID + 局域网流中继）。
4. **AI 助手**：心情 / 模糊点歌交给大模型生成歌单；点歌无精确命中时由大模型从候选里挑歌。可配置自称（如「小智」）、关键词白名单 / 黑名单及优先级。
5. 可选模块（在配置里「添加功能」后才显示）：摄像头对讲 / 实时流 / 抓拍、洗衣机程序控制、爱快路由器在场判定。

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
| `extended_openai_conversation` 集成，或自建 OpenAI 兼容 API | AI 助手的情绪歌单 / 挑歌 / 问答 | LLM 相关路径自动停用，点歌仍走关键词 + 搜索结果第一条 |
| `ikuai_connect` 集成 | 爱快在场的「数据源」下拉可直接选它 | 需在「爱快在场」节手填地址与令牌 |
| `midea` / `midealocal` 集成 | 洗衣机设备下拉自动枚举 | 洗衣机设备需手填 device id |
| go2rtc + ffmpeg（装在 HA 主机上） | 摄像头实时流与抓拍切片 | 对讲代理 / 抓拍等服务不注册 |

> 这里刻意不写进 `manifest.json` 的 `dependencies`：那是**硬依赖**，没装可选集成的人会直接装不上本集成。可选依赖全部走运行时软引用——打开对应配置节的开关、且能找到数据源时才启用，否则静默跳过。真凭证只存在 HA 本地 `.storage`，本仓库没有任何密钥或内网地址。

## 项目结构

- `__init__.py` — 对话轮询器、去重状态、`xiaomi_voice_command` 事件、配置生命周期（单条目 + 旧多条目迁移）、`parse_time` 服务。
- `music_player.py` — `xiaomi_voice_bridge.play` 服务、TTS / audioID 查询、局域网 MP3 流视图、ubus 停止、语音指令分流（播放控制 / 家电 / 明确点歌 / LLM 兜底）。
- `playlist_player.py` — Subsonic 歌单发现、按音箱独立队列、ubus 播放状态轮询与自动下一首、歌单语音控制。
- `ai_music.py` — LLM 音乐助手：情绪点歌生成歌单、点歌无匹配时从候选里挑歌（Subsonic `search3` 校验后入内存队列播放）。
- `appliance_time.py` — 纯 Python 实现的中文时间短语解析器，供 `parse_time` 调用（仅用标准库，可单元测试）。
- `washer.py` — `washer_start` 服务（洗衣程序 / 水温 / 转速 / 水位，可 dry-run 试算）。
- `cam_live.py`、`cam_intercom.py` — 摄像头抓拍片段与门铃对讲相关服务。
- `presence.py` — 爱快（iKuai）在场判定：读路由器的终端在线快照与上下线记录，算出每人 `online` / `home`；HTTP 端点 `/api/xiaomi_voice_bridge/presence`。
- `device_tracker.py` — 把在场判定暴露成 HA 原生 `device_tracker`，并按 person id 自动绑定到 `person.*`。
- `site_config.py` — 站点配置解析：条目 → `local_site.py` → 空，统一给摄像头 / 洗衣机 / 爱快在场用；每个可选项由 `*_enabled` 开关决定开不开。

> **站点私有配置放在 `local_site.py`**（已 gitignore）：NVR 地址/账号、摄像头 ID、go2rtc 流名、洗衣机设备 id 等。
>
> ⚠️ **Marketplace / HACS 更新会整体替换组件目录**，放在目录里的 `local_site.py` 会被一起删掉（表现为摄像头 / 洗衣机 / 爱快在场突然变成「未配置」）。对策：把同一份文件再放一份到 **HA 配置目录根下**，命名为 `xiaomi_voice_bridge_local_site.py`——组件目录里的那份优先，目录里那份被删了就自动顶上。
> 该文件不存在时摄像头端点、对讲代理、洗衣机默认程序查询自动跳过，其余功能照常。

## 爱快在场（可选开关）

只对接爱快（iKuai）路由器的两个接口，没有替代数据源，所以**打开开关才有这项功能**：

- `/api/v4.0/monitoring/clients-online` — 终端在线快照
- `/api/v4.0/log/terminal-presence` — 上下线记录（`timestamp + online_time == logout_time`）

「爱快在场」开关关着时，`get_presence` / `set_presence_devices` 服务、HTTP 端点、30 秒轮询和 `device_tracker` 实体都不会创建。
地址/令牌留空即跟随条目里选的「数据源」（默认 `ikuai_connect` 集成），两者都没有就直接停用（代码里没有任何兜底凭据）。

**人 ↔ 设备绑定**在「爱快在场」这一节的「成员」字段里配，一行一人：

```
zhangsan = mac=aa:bb:cc:00:11:22; model=某品牌手机
lisi     = mac=aa:bb:cc:00:11:33; model=iPhone
奶奶      = mac=aa:bb:cc:00:11:44
```

- 左边写 `person.zhangsan` 的 `zhangsan`：自动绑定该 person，显示名沿用它的友好名；
- 左边写没有对应 person 实体的名字（如「奶奶」）：就当普通成员，左边即显示名；
- 右边是设备特征，`mac`（精确）、`term`（爱快备注名）、`model`（机型）任一命中即算这台设备；
  一台设备换了私有地址就多写一条 `mac=`，同一个人可以写多台设备。

判定口径：`online` = 此刻真的连着路由器；`home` = 最近 `home_window_min`（默认 10 分钟）内有过上线活动。
后者才是「人在家」的判据 —— 手机省电策略会每隔一两分钟掉线重连，只看瞬时在线会大量误报。

## 语音指令

- `播放<歌名>` / `点歌<歌名>` — 单曲播放。
- `播放歌单<名称>` / `随机播放歌单<名称>` — 播放歌单（搜索"我的歌单"及"共享/排行榜歌单"；"随机"会打乱队列）。
- `下一首` / `上一首` — 在当前队列内切歌。
- `暂停` — 暂停（队列观察器暂停时不会自动前进）。
- `停止播放` — 停止并清空队列。
- `收藏` — 将当前歌曲收藏到"我喜爱"（调用 Subsonic `star`）。
- 自动下一首使用 `player_get_play_status`（`play_song_detail.position/duration`）而非固定计时器，暂停或手动停止不会误触发下一首。
- 情绪点歌 — `心情有点低落，帮我放歌`、`想听点安静的钢琴曲放松一下`：命中 LLM 兜底后，由模型给出一句回应 + 歌单，
  逐首用 Subsonic `search3` 校验（曲库里没有的剔除），第一首校验通过立即推流，其余入内存队列（不写 Subsonic 歌单）。

### 分流规则

`play` 服务对每条语音只走一条路径，避免抢家电 automation 的活。判定顺序：

```
播放控制 → 关键词白名单 → 明确点歌 → 关键词黑名单 → LLM 兜底
```

| 类别 | 例子 | 处理方 |
| --- | --- | --- |
| 播放控制 | 下一首 / 暂停 / 停止播放 / 收藏 / 播放歌单X | 事件监听器（`xiaomi_voice_command`），永远最高优先级 |
| 关键词白名单 | 帮我查一下客厅空调多少度 | 强制走 LLM；命中即跳过后面所有判定（控制除外） |
| 明确点歌 | 播放周杰伦的晴天 / 来一首稻香 | `play` 的关键词路径 |
| 关键词黑名单 | 打开空调 / 九点提醒我 / 今天天气 | 桥接闭嘴，交给 HA 自动化或小爱原生应答 |
| 其余 | 心情不好帮我放歌 / 随便来点舒缓的 | LLM 兜底（可在 AI 助手里关掉） |

**为什么顺序是这样**：白名单放在点歌之前，这样「帮我看看周杰伦的晴天是哪年的」进 LLM 而不是被当成点歌；黑名单放在点歌之后，这样《闹钟》《天气预报》这类歌名不会被「提醒 / 天气」吞掉。一句话同时命中黑白名单时，由 `llm_keyword_priority`（默认白名单优先）裁决。

关键词字段都在「AI 助手」一节，逗号分隔可配多条，半角 `,`、全角 `，`、顿号 `、`、分号 `；` 都认。黑名单默认预填了内置家电 / 闲聊词表（开灯、几点、提醒、天气等），你保存过就以你的为准。

点歌时如果没有命中"歌手匹配 + 标题精确等于歌名"的理想结果，会先让 LLM 从候选里挑一首，取代原来直接播搜索结果第一条；
LLM 关闭或调用失败时回退到原逻辑。舒缓/治愈类意图下钢琴版、纯音乐不会被降权剔除，明确点歌时才轻微降权改编版本。

> 心情类（「心情有点低落，帮我放歌」）走的是最后的 **LLM 兜底**，不是白名单：它命中情绪词但没有具体歌名，天然落进 `llm` 分支，由 `llm_enabled` + `llm_mood_enabled` 两个开关控制。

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

其余三块（摄像头 / 洗衣机 / 爱快在场）不是每家都有，所以**默认不在菜单里**——点「添加功能」勾选后才出现对应的配置节；不想要了点「删除功能」，会同时把它从菜单移除、清空它的配置、并关掉功能开关（不可撤销）。

| 分节 | 里面配什么 | 关掉 / 删除会怎样 |
| --- | --- | --- |
| **语音点歌**（必需） | Subsonic 基础地址 / 凭证 / 音箱列表 / `local_host` / 点歌关键词 | 语音点歌整体不可用 |
| **AI 助手** | LLM 总开关、情绪兜底、点歌挑歌、数据源、API 地址 / Key / 模型 / 超时、**大模型自称**、**关键词白名单 / 黑名单 / 优先级** | 不调 LLM，点歌走关键词 + 搜索结果第一条 |
| **摄像头**（添加后可见） | 功能开关、NVR 地址 / 账号、摄像头映射（`短名=NVR 摄像头 ID`）、go2rtc RTSP 模板、流映射、ffmpeg 路径 | 对讲代理、实时流端点、抓拍 / 切片服务都不注册 |
| **洗衣机**（添加后可见） | 功能开关、midealocal 设备多选 + 每台默认程序 | `washer_start` 服务不注册 |
| **爱快在场**（添加后可见） | 功能开关、数据源、爱快地址 / 令牌、判定窗口、成员与设备绑定 | 在场服务、HTTP 端点、轮询和 `device_tracker` 都不注册 |

### AI 助手的关键词配置

| 字段 | 作用 |
| --- | --- |
| **关键词白名单** | 命中就强制走大模型，优先于点歌 / 黑名单判定。适合「帮我查一下客厅空调多少度」这类本该回答、却会被家电词静音的话 |
| **关键词黑名单** | 命中就桥接闭嘴，交给 HA 自动化或小爱。默认已填内置家电 / 闲聊词表，你保存过就以你的为准（可故意清空） |
| **优先级** | 一句话同时命中两表时谁胜出，默认白名单优先 |
| **大模型自称** | 如填 `小智`，LLM 会以「小智」自居并用第一人称回答；留空则沿用「家庭音乐助手」 |

三个关键词字段都是逗号分隔可配多条，子串匹配：写 `帮我查` 就能命中「帮我查一下客厅空调」。是全角逗号 `，`、顿号 `、`、分号 `；` 都认。

**数据源 = 软引用，不是复制。** 「AI 助手」和「爱快在场」两节各有「数据源」下拉，列出对方集成配好的条目（`extended_openai_conversation`、`ikuai_connect`）。选了谁就存谁的 `entry_id`，端点 / 密钥 / 地址 / 令牌仍只存在对方那一个地方；字段留空即跟随，直接填则覆盖。空值 = 自动取该集成的第一个可用条目。没装对方集成时手填一份照样能用。选定的条目后来被删掉时，运行时会告警并退回自动，不会让功能无声停摆。

真实凭证存放于 HA 本地 `.storage`，不会出现在本仓库。`local_site.py`（或 HA 配置根下的 `xiaomi_voice_bridge_local_site.py`）仍作为**本机预填 / 兜底**：条目里没填的值会从它读取，两个都没有就视为未配置。

### 界面截图

下图为脱敏示意图（所有地址 / 账号 / 设备 ID 均为占位符，非真实数据）：

![配置菜单与添加/删除功能](docs/images/config-menu.png)

![AI 助手关键词配置](docs/images/ai-assistant.png)

## 服务

- `xiaomi_voice_bridge.play` — 供内部轮询器调用的音乐分发服务。
- `xiaomi_voice_bridge.parse_time` — 纯响应、无副作用：将中文时间短语解析为本地绝对时间。

```yaml
- action: xiaomi_voice_bridge.parse_time
  data:
    text: "明天早上六点半"
  response_variable: parsed
# parsed: {ok: true, datetime: "2026-12-04 06:30:00", label: "明天 06:30", past: false}
```

支持的日期：今天 / 今晚 / 明天 / 明早 / 后天 / 大后天 / 周X / 下周X。支持的时间：`6:30`、`6点半`、`18点30`、`下午3点`、`晚上8点`、`中午1点`。相对时间：`半小时后`、`2小时后`、`10分钟后`。

解析失败返回 `{"ok": false, "reason": ...}`，可能的原因有 `no_time`、`too_far`（超过 7 天）或 `unsupported_date`（例如 `12月5日`）。若时间已过，则返回 `past: true` 而不会静默滚动到明天。

## 更新日志

参见 [CHANGELOG.md](CHANGELOG.md)。

## 致谢

- 整体架构和语音指令分发流程深度参考了 [songloft-org/songloft](https://github.com/songloft-org/songloft) 的设计，感谢该项目展示了如何将小米音箱事件与 HA 自动化干净地桥接起来。
