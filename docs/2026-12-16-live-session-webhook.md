# 开播 / 关播结构化 Webhook 接入记录

> Implemented 2026-12-16.

**What:** 为直播录制主循环接入独立的开播（`started`）与关播（`ended`）JSON Webhook 推送，通过 `Authorization: Bearer <LIVE_WEBHOOK_SECRET>` 鉴权，并支持同场 `externalSessionId` 关联、容器重启状态续接与可选公网 `recordingUrl` 拼接。

**Why:** 下游业务系统需要准确感知每个直播间的开播/关播场次生命周期，与面向个人的通知渠道（Server酱等）及其「关播推送开启」开关解耦，避免漏报关播或因断流重连重复建场。

**Key files:**
- `src/live_webhook.py` — `LiveSessionWebhookManager`、`build_external_session_id`、`build_recording_url`；FIFO 单工作线程保序投递、直连绕过录制代理、仅对网络/408/429/5xx 重试、原子持久化活跃场次至 `backup_config/live_webhook_sessions.json`（NAS 模式写入 `state_dir`）。
- `src/wechat_recorder.py` — 微信视频号轮询（`_poll_room`）及房间停用/移除时触发同一个 `live_webhook`，统一使用 `https://channels.weixin.qq.com/<account>` 作为 `liveUrl`（`externalSessionId` 前缀为 `wechat-`），上游断连报错时不误发 `ended`。
- `main.py` — 在开播/关播检测点、Web 控制台手动停止房间、转码/分段产出文件与优雅停机处挂载 `live_webhook`，向 `WechatRecorder` 透传 `live_webhook`，并向 `DashboardState` 注入脱敏运行状态。
- `src/dashboard.py` — `/api/status` 返回脱敏后的 `live_webhook` 状态摘要（绝不返回密钥明文）。
- `src/config_store.py` — 在日志脱敏规则中新增 `Bearer ***` 遮蔽。
- `docker-compose.production.yml` / `docker-compose.yaml` / `docker-compose.nas.yml` / `.env.example` — 透传 `LIVE_WEBHOOK_URL`、`LIVE_WEBHOOK_SECRET`、`LIVE_WEBHOOK_TIMEOUT_SECONDS`、`LIVE_WEBHOOK_MAX_RETRIES`、`LIVE_WEBHOOK_RECORDING_BASE_URL`（默认空值以便由 `config/.env` 注入）。
- `tests/test_live_webhook.py` — 覆盖载荷契约、场次去重、重启恢复、可选 `recordingUrl`、重试策略与密钥脱敏。

**Decisions:**
- **凭据仅走 `.env`**：`LIVE_WEBHOOK_URL` 与 `LIVE_WEBHOOK_SECRET` 均只放在被 `.gitignore` 与 `.dockerignore` 忽略的 `.env` / 飞牛 NAS `/home/daniel/.local/share/fnos-live-recorder/config/.env`（权限 `600`），不写入代码、文档或镜像。
- **独立于人工推送开关**：不依赖 `直播状态推送渠道` 与 `关播推送开启(是/否)`，只要配置了 `LIVE_WEBHOOK_URL` 即成对推送 `started` 与 `ended`。
- **`recordingUrl` 按需附带**：默认 WebDAV 归档到内网 NAS 时不输出内网地址，直接省略 `recordingUrl` 字段；仅在显式配置公网 `LIVE_WEBHOOK_RECORDING_BASE_URL` 后按录屏相对路径拼接并发送。
- **停机不误发 `ended`**：容器重启/优雅停机仅排空投递队列并保留持久化场次；重启后若主播仍在播则无缝续接同 `externalSessionId` 且不重发 `started`，若已下播则在首次离线探测时补发 `ended`。
- **异常与网络故障告警统一路由至 Server酱**：`LiveSessionWebhookManager` 推送重试耗尽失败、`WechatRecorder` 会话断连/网络不可达/录播任务失败、`RoomHealthTracker` 连续 3 次探测或网络错误均通过 `send_system_alert` 推送至 Server酱（内置冷却防刷屏并在恢复时发送恢复通知）。
