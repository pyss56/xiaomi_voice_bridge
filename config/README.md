# Xiaomi Voice Bridge 配置说明

本目录是**部署侧独立配置目录**，用来放站点私有的配置文件草稿与说明；仓库不包含任何真实地址、账号、令牌或设备 ID。除本 `README.md` 外，`config/` 下的所有文件都已被 `.gitignore` 忽略，**不要**把真实配置提交进仓库。

> 注意：本目录不是插件运行时读取的位置。插件实际读取的是 **HA 配置目录根下的 `xiaomi_voice_bridge_site.json`**（例如 `/config/xiaomi_voice_bridge_site.json`），不是 `custom_components/xiaomi_voice_bridge/` 组件目录内——后者在 HACS / Marketplace 升级时会被整体替换。

## 1. 推荐配置方式（HA 界面）

绝大多数配置应直接写在 HA「设置 → 设备与服务 → Xiaomi Voice Bridge → 配置」的集成条目里：

- **语音点歌**：Subsonic / Navidrome / lxserver 地址与账号、音箱实体列表、`local_host`、点歌关键词。
- **AI 助手**：LLM 开关、OpenAI 兼容 API 地址 / Key / 模型（直连 `/chat/completions`，不依赖其他 LLM 集成）、自称、关键词白名单 / 黑名单 / 优先级。1.15.x 的旧数据源配置会在升级时自动迁入本条目。
- **家电控制**（默认关闭，需在「更多功能」添加）：总开关、控制模式（放行 / 接管）、设备清单、实体、语音别名、类型（普通家电 / 洗衣机）、高级 JSON。

这些值保存在 HA 本地 `.storage`，不会进入本仓库。

## 2. 站点兜底配置 `xiaomi_voice_bridge_site.json`

`xiaomi_voice_bridge_site.json` 仅作为**本机预填 / 兜底**使用：

1. 优先读集成条目 `data` + `options`（HA 界面保存的值）；
2. 条目里没有的字段，再从 HA 配置目录根的 `xiaomi_voice_bridge_site.json` 读取；
3. 两处都没有则为空，相关功能自动跳过，不影响其余功能。

有效结构（顶层必须是 JSON 对象，示例值均为占位符）：

```json
{
  "WASHER": {
    "device_id": "0000000000000",
    "program_entity": "input_select.example_washer_program"
  }
}
```

字段说明：

| 键 | 含义 |
|---|---|
| `WASHER.device_id` | 美的 / midealocal 洗衣机的设备 ID（旧版单设备兜底；1.9.0 起推荐在「家电控制 → 设备详情」里配置） |
| `WASHER.program_entity` | 可选，洗衣机默认程序的 `input_select` 实体；不填 = 跟随机器面板上次设置 |

说明：

- 1.7.0 起摄像头（`CAM_TALK` / `CAM_LIVE` / `CAM_PTZ`）和爱快在场（`PRESENCE`）已从音桥移除；旧文件里即使残留这些键也不会再被读取，升级后按提示清理即可。
- 1.9.0 起洗衣机并入「家电控制」，设备级配置（`appliance_devices`、别名、程序、`washer_device_id`）存在集成条目里，不在本文件。
- 旧版可执行配置 `local_site.py` 已废弃；新部署不要再用 Python 文件存配置，统一使用 JSON。

## 3. 部署与权限

```bash
# 在 NAS / HA 宿主机上，把草稿放到 HA 配置目录根（不要让组件目录覆盖它）
sudo install -m 600 -o root -g root \
  xiaomi_voice_bridge_site.json \
  /config/xiaomi_voice_bridge_site.json
```

- 权限建议 `600`，仅 HA 运行用户可读。
- 修改后重载集成或重启 HA 生效；如果界面条目里已有同名字段，以界面值为准。
- 该文件由 NAS 每日备份任务覆盖（`*.json` 已纳入备份规则），不会随 HACS 更新丢失。

## 4. 安全约定

- 真实配置文件放本目录时，文件名随意，但必须保持被 `.gitignore` 忽略（`config/*`）；禁止使用 `git add -f` 强行入库。
- 不要把真实密码、API Key、令牌、内网域名 / IP、设备 ID、MAC 写进 `README.md` 或任何已跟踪文件。
- 若配置曾进入版本历史，立即轮换对应凭据，而不是只删文件。
