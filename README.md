# Xiaomi Voice Bridge

Home Assistant 自定义集成，实现以下功能：

1. 利用现有 `xiaomi_miot` 凭证，实时轮询小爱音箱对话记录（约 2 秒间隔）。
2. 将每条语音指令以 HA 事件 `xiaomi_voice_command` 广播（字段：`command`、`speaker`、`device_id`、`timestamp`）。
3. 通过 `xiaomi_voice_bridge.play` 服务处理点歌请求（Subsonic / lxserver 搜索 + 小米 audioID + 局域网流中继）。

## 项目结构

- `__init__.py` — 对话轮询器、去重状态、`xiaomi_voice_command` 事件、配置生命周期、`parse_time` 服务。
- `music_player.py` — `xiaomi_voice_bridge.play` 服务、TTS / audioID 查询、局域网 MP3 流视图、ubus 停止、语音指令分发。
- `playlist_player.py` — Subsonic 歌单发现、按音箱独立队列、ubus 播放状态轮询与自动下一首、歌单语音控制。
- `appliance_time.py` — 纯 Python 实现的中文时间短语解析器，供 `parse_time` 调用（仅用标准库，可单元测试）。

## 语音指令

- `播放<歌名>` / `点歌<歌名>` — 单曲播放。
- `播放歌单<名称>` / `随机播放歌单<名称>` — 播放歌单（搜索"我的歌单"及"共享/排行榜歌单"；"随机"会打乱队列）。
- `下一首` / `上一首` — 在当前队列内切歌。
- `暂停` — 暂停（队列观察器暂停时不会自动前进）。
- `停止播放` — 停止并清空队列。
- `收藏` — 将当前歌曲收藏到"我喜爱"（调用 Subsonic `star`）。
- 自动下一首使用 `player_get_play_status`（`play_song_detail.position/duration`）而非固定计时器，暂停或手动停止不会误触发下一首。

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

## 事件消费

```yaml
triggers:
  - platform: event
    event_type: xiaomi_voice_command
```

`trigger.event.data.command` 包含识别到的文本，`trigger.event.data.speaker` 为触发指令的音箱实体。

## 配置

在集成选项界面配置 Subsonic 基础地址 / 凭证 / 音箱列表 / `local_host`（HA 局域网地址，例如 http://127.0.0.1:8123）。真实凭证存放于 HA 本地 `.storage`，不会出现在本仓库。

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
