<div align="center">

# DouyinLiveRecorder

**支持 Web 控制台、NAS 聚合归档与微信视频号接入的多平台无人值守直播录制工具**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](Dockerfile)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Upstream](https://img.shields.io/badge/Based%20on-ihmily%2FDouyinLiveRecorder-lightgrey)](https://github.com/ihmily/DouyinLiveRecorder)

[English](README.md) | **简体中文**

</div>

---

## 项目简介

**DouyinLiveRecorder** 是一款基于 FFmpeg 和 Python 3.10+ 的轻量级、可循环值守的多平台直播录制工具。本项目基于 [ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder) 进行扩展，在保留多平台解析录制能力的同时，新增了以下核心特性：

- **Web 控制台（`:8721`）**：支持实时查看监控与录制状态、免重启动态管理直播间（新增、编辑、暂停/恢复、删除、批量删除），并内置基于 HTTP Range 的录制历史在线回放。
- **NAS 聚合归档引擎**：内置 `ffprobe` 媒体校验、同盘硬链接原子发布（`recording/` → `ready/`）、SQLite WAL 状态持久化；默认兼容飞牛 fnOS 外部云盘同步，也支持内置 `rclone` 幂等分发。
- **微信视频号（`@finder`）自动录播**：对接 [`wx_channels_download`](https://github.com/ltaoo/wx_channels_download) 的 API 与 Streamable HTTP MCP，实现视频号开播轮询、按直播 ID 去重下单、成品回传与统一归档。
- **生产与 NAS 容器化部署方案**：内置标准/生产/NAS 三套 Docker Compose 编排、x86_64 视频号桌面侧车构建脚本，以及保留配置的安全更新脚本。

---

## 核心特性

- **50+ 直播平台与自定义直链**：覆盖抖音、TikTok、快手、B 站、虎牙、斗鱼、小红书、YouTube、Twitch、SOOP、CHZZK、淘宝、京东等平台，支持自定义 `.flv`/`.m3u8` 直播流地址，NAS 模式下支持**微信视频号**。
- **灵活的录制与后处理**：
  - 支持全局及单直播间独立设置画质（`原画`、`蓝光`、`超清`、`高清`、`标清`、`流畅`）
  - 支持按时间分段录制、自动转封装为 `.mp4`、可选重编码为 H.264、生成时间字幕文件
  - 支持磁盘剩余空间保护、按平台配置代理路由、以及录制完成后执行自定义脚本
- **Web 控制台与在线播放**：
  - 浏览器中直接增删改查、暂停/恢复、批量管理主播，无需重启服务
  - 支持在线播放已录制的 `.mp4`、`.ts`、`.flv`、`.mkv`、`.m4a`、`.mp3` 文件（支持拖拽进度）
  - NAS 模式下支持在网页修改成品子目录、视频号服务地址与轮询间隔，空闲时安全重启生效
- **多渠道状态推送与云端同步**：
  - 支持钉钉、微信（息知 / Server 酱）、Telegram、邮箱（SMTP/SSL）、Bark、ntfy、PushPlus 开播/关播通知
  - 普通模式支持 WebDAV 自动上传；NAS 模式支持 `ready/` 外部同步或 `rclone` 多目标路由投递

---

## 支持平台

抖音 · TikTok · 快手 · B 站 · 虎牙 · 斗鱼 · YY · 小红书 · YouTube · Twitch · SOOP · CHZZK · 微信视频号 *（NAS 模式）* · 自定义 `.flv`/`.m3u8` 直链 · 以及其他 35+ 国内外直播平台。

<details>
<summary>展开查看完整平台列表与直播间链接示例</summary>

### 平台列表
- **国内 / 区域平台**：抖音、快手、虎牙、斗鱼、YY、B 站、小红书、微信视频号 *（NAS 模式 `@finder`）*、Bigo、Blued、网易 CC、千度热播、猫耳 FM、Look 直播、百度直播、微博直播、酷狗直播、花椒直播、流星直播、AcFun、映客直播、音播直播、知乎直播、嗨秀直播、VV 星球直播、17Live、浪 Live、畅聊直播、飘飘直播、六间房直播、乐嗨直播、花猫直播、淘宝直播、京东直播、咪咕直播、连接直播、来秀直播
- **海外平台**：TikTok、YouTube、Twitch、SOOP（原 AfreecaTV）、PandaTV、WinkTV、TTingLive（原 FlexTV）、PopkonTV、TwitCasting、LiveMe、ShowRoom、CHZZK、Shopee、Faceit、Picarto

### 直播间链接示例（`config/URL_config.ini`）

```text
# 抖音
https://live.douyin.com/745964462470
https://v.douyin.com/iQFeBnt/

# TikTok
https://www.tiktok.com/@pearlgaga88/live

# 快手
https://live.kuaishou.com/u/yall1102

# B站 / 虎牙 / 斗鱼 / YY
https://live.bilibili.com/320
https://www.huya.com/52333
https://www.douyu.com/3637778?dyshid=
https://www.yy.com/22490906/22490906

# 小红书 / YouTube / Twitch / SOOP / CHZZK
http://xhslink.com/xpJpfM
https://www.youtube.com/watch?v=cS6zS5hi1w0
https://www.twitch.tv/gamerbee
https://play.sooplive.co.kr/sw7love
https://chzzk.naver.com/live/458f6ec20b034f49e0fc6d03921646d2

# 自定义直链（FLV / M3U8）
https://example.com/live/stream.flv
https://example.com/live/stream.m3u8
```

</details>

---

## 快速开始

### 方式一：NAS 聚合模式（Docker Compose + 飞牛同步 / rclone + 可选微信视频号）

推荐在 NAS 上使用，统一监控**抖音、快手和微信视频号**，保证只向云盘同步校验通过的完整成品：

```bash
git clone https://github.com/yuesh1/DouyinLiveRecorder.git
cd DouyinLiveRecorder

# 将 NAS_RECORDINGS_DIR 指向 NAS 上容器可读写的共享目录
NAS_RECORDINGS_DIR="/vol1/直播录播" \
  docker compose -p nas-recorder -f docker-compose.nas.yml up -d --build
```

- **`NAS_RECORDINGS_DIR` 下的目录结构**：
  - `recording/` — 录制、转封装与下载中的工作目录（半成品不会进入同步源）
  - `ready/` — 通过 `ffprobe` 校验后原子发布的成品目录（`<platform>/<anchor>/<YYYY-MM-DD>/<file>`），可直接作为飞牛云盘同步任务的同步源
  - `state/` — SQLite WAL 归档状态库（`nas_archive.sqlite3`）与进程锁
- [docker-compose.nas.yml](docker-compose.nas.yml) 默认开启 `NAS_EXTERNAL_SYNC=1`（停用应用内 WebDAV 和 rclone 上传，交由飞牛同步任务处理），面板默认仅监听 `127.0.0.1:8721`。如需局域网或 Tailscale 访问，请设置 `NAS_BIND_ADDRESS`。
- **可选：x86_64 NAS 同机部署微信视频号**：使用 [deploy/wechat/build-amd64.sh](deploy/wechat/build-amd64.sh) 与 [deploy/wechat/compose.yml](deploy/wechat/compose.yml) 启动视频号侧车容器，扫码登录桌面微信后，在录播后台将视频号服务地址设为 `http://wx-channels:2022` 即可。

完整的 NAS 配置、飞牛同步步骤及视频号侧车部署指南请参阅 **[DEPLOYMENT.md](DEPLOYMENT.md)**。

---

### 方式二：标准 Docker 部署

适合本地或单机快速部署：

```bash
git clone https://github.com/yuesh1/DouyinLiveRecorder.git
cd DouyinLiveRecorder

# 添加直播间地址（每行一个）
vim config/URL_config.ini

# 构建并后台启动
docker compose up -d --build
```

启动后访问 `http://localhost:8721` 打开 Web 控制台。

如需规范化的生产环境部署（`/opt/docker/...` 目录结构、`deploy.sh` 首次部署、`update.sh` 安全更新），请参阅 **[DEPLOYMENT.md](DEPLOYMENT.md)** 和 **[UPDATE_GUIDE.md](UPDATE_GUIDE.md)**。

> **注意**：升级现有生产环境请使用 `sudo bash update.sh`，**切勿再次运行 `deploy.sh`**，否则会覆盖现有配置文件。

---

### 方式三：源码运行（Python 3.10+）

1. **拉取代码**
   ```bash
   git clone https://github.com/yuesh1/DouyinLiveRecorder.git
   cd DouyinLiveRecorder
   ```

2. **安装依赖**（推荐使用 [`uv`](https://github.com/astral-sh/uv)，也可使用 `pip`）
   ```bash
   # 使用 uv（推荐）
   uv sync

   # 或使用 venv + pip
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. **安装 FFmpeg**（部分需要 JS 签名的平台还需 Node.js）
   ```bash
   # Ubuntu / Debian
   sudo apt update && sudo apt install -y ffmpeg nodejs

   # macOS
   brew install ffmpeg node

   # 或运行内置安装脚本
   python ffmpeg_install.py
   ```

4. **配置并启动**
   - 在 [config/URL_config.ini](config/URL_config.ini) 中添加直播间地址
   - 按需编辑 [config/config.ini](config/config.ini)（画质、代理、Cookie、推送等）
   - 启动程序：
     ```bash
     python3 main.py
     # 或
     uv run main.py
     ```

---

## Web 控制台与 HTTP API

在 [config/config.ini](config/config.ini) 的 `[Web控制台]` 区域启用后，默认监听 `0.0.0.0:8721`（NAS Compose 默认绑定 `127.0.0.1:8721`）。

### 面板功能
- **实时监控**：查看监控总数、正在录制的直播间、实时写入码率、已录体积、假死重连次数及磁盘剩余空间。
- **监控列表管理**：支持新增直播间、编辑主播昵称与画质、单条暂停/恢复（自动切换 `#` 注释）、删除与批量删除，修改实时生效无需重启。
- **Cookie 健康状态**：支持主动探活（如 B 站 `/x/web-interface/nav`）与全平台被动连续报错检测，状态异常/恢复时自动推送告警。
- **录制历史回放**：在线浏览并直接播放已录制的视频/音频文件，支持进度条拖拽。
- **可选登录鉴权**：设置 `DASHBOARD_PASSWORD`（或 `[Web控制台] Web控制台密码`）后自动启用；支持凭据指纹绑定的持久化 Bearer 会话、防爆破锁定，以及仅限只读 `/api/video/*` 播放的零 CSRF 面 `HttpOnly; SameSite=Lax` Cookie。
- **NAS 与视频号面板** *（NAS 模式）*：在线修改成品子目录（`output_folder`）、视频号服务地址与检测间隔，支持空闲时一键重启应用；支持增删及启停视频号 `@finder` 监控账号。

<details>
<summary>HTTP API 接口列表</summary>

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/auth/status` | 查询控制台鉴权开关与当前登录态 |
| `POST` | `/api/auth/login` | 校验用户名/密码并签发 256-bit Bearer 令牌及播放 Cookie |
| `POST` | `/api/auth/logout` | 注销当前会话并清除播放 Cookie |
| `GET` | `/api/status` | 服务运行状态、监控数量、磁盘余量/熔断状态、Cookie 告警数与功能开关 |
| `GET` | `/api/live` | 当前正在录制的会话列表（含实时码率、体积与假死重连次数） |
| `GET` | `/api/cookies/health` | 各已配置平台 Cookie 健康快照（绝不暴露原始 Cookie） |
| `GET` | `/api/config` | 脱敏后的配置概览（敏感字段自动过滤；NAS 设置模式下隐藏） |
| `GET` | `/api/rooms` | 获取 `URL_config.ini` 中的直播间列表 |
| `POST` | `/api/rooms` | 新增直播间（`url`、可选 `anchor`、`ip` 与 `quality`） |
| `POST` | `/api/rooms/toggle` | 暂停或恢复直播间监控 |
| `POST` | `/api/rooms/update` | 编辑直播间主播昵称、所属 IP 或画质 |
| `DELETE` | `/api/rooms` | 删除单个直播间 |
| `DELETE` | `/api/rooms/batch` | 批量删除多个直播间 |
| `GET` | `/api/recordings` | 获取已录制的媒体文件列表 |
| `GET` / `HEAD` | `/api/video/<path>` | 视频/音频文件流式播放（支持 HTTP `Range` 请求） |
| `GET` | `/api/nas/status` | 查看 NAS 归档队列与投递状态 *（NAS 模式）* |
| `GET` / `POST` | `/api/nas/settings` | 读取或保存网页可编辑的 NAS 设置 *（NAS 模式）* |
| `POST` | `/api/nas/settings/apply` | 在空闲时安全重启以应用 NAS 设置 *（NAS 模式）* |
| `GET` / `POST` / `DELETE` | `/api/wx/rooms` | 查询、新增或移除视频号 `@finder` 监控账号 *（NAS 模式）* |
| `POST` | `/api/wx/rooms/toggle` | 启用或暂停视频号监控账号 *（NAS 模式）* |

</details>

---

## 配置与环境变量说明

### 直播间列表（`config/URL_config.ini`）
每行填写一个直播间地址；行首加 `#` 可暂停监控且保留记录；可按需指定画质、主播名与所属 IP（未填 `IP` 时默认使用主播名；同 IP 跨平台或同平台大小号填写一致的 `IP` 即可归入同一 `<IP>/` 目录）：

```text
https://live.douyin.com/745964462470
超清,https://live.kuaishou.com/u/yall1102,主播: 示例主播快手号,IP: 示例IP
# https://live.bilibili.com/320
```

### 主配置文件（`config/config.ini`）
- `[录制设置]`：保存路径、目录结构（默认 `保存目录结构(ip优先/平台优先) = ip优先`，按 `<IP>/<平台>/` 存储，核心平台映射为 `抖音` / `快手` / `小红书` / `视频号`，便于按 IP 文件夹同步分发；也可切换回 `平台优先`）、视频格式（**强烈推荐使用 `ts`**，避免异常中断损坏文件）、分段录制、自动转 `mp4` / H.264、磁盘剩余空间红线阈值、代理与循环间隔。
- `[推送配置]`：通知渠道（`微信|钉钉|tg|邮箱|bark|ntfy|pushplus`）及自定义消息模板（同时接收磁盘红线与 Cookie 健康状态跃迁告警）。
- `[WebDAV]`：录制完成后自动上传至 WebDAV（启用 NAS 归档模式时会自动禁用）。
- `[Web控制台]`：控制台开关、监听地址与端口，以及可选登录用户名/密码（密码留空时不启用鉴权）。
- `[Cookie]` / `[Authorization]` / `[账号密码]`：各平台认证凭据（仓库默认仅提供空白模板）。

### NAS 配置文件（`nas-recorder.json`）
完整结构可参考 [nas-recorder.example.json](nas-recorder.example.json)（包含 `root`、`output_folder`、`wechat_url`、`wechat_poll_seconds`、`rclone_config`、`targets`、`routes`、`categories`）。

### 环境变量一览

| 环境变量 | 作用域 | 说明 |
| --- | --- | --- |
| `DASHBOARD_USERNAME` | 应用进程 | 可选 Web 控制台登录用户名（默认 `admin`） |
| `DASHBOARD_PASSWORD` | 应用进程 | 可选 Web 控制台登录密码；非空时启用鉴权 |
| `NAS_RECORDER_CONFIG` | 应用进程 | `nas-recorder.json` 路径；设置后启用 NAS 归档模式 |
| `NAS_EXTERNAL_SYNC` | 应用进程 | 设为 `1` 时关闭内置 rclone/WebDAV 上传，交由外部 NAS 同步任务上传 `ready/` |
| `NAS_HOST_RECORDINGS_DIR` | 应用进程 | 面板中显示的宿主机同步根目录路径（`<路径>/ready`） |
| `POPKONTV_CLIENT_AUTHORIZATION` | 应用进程 | PopkonTV 自动登录所需的可选客户端授权头 |
| `HAIXIU_ACCESS_TOKEN` | 应用进程 | 嗨秀直播（`haixiutv`）访问令牌 |
| `LEHAITV_ACCESS_TOKEN` | 应用进程 | 乐嗨直播（`lehaitv`）访问令牌 |
| `NAS_RECORDINGS_DIR` | NAS Compose | 挂载到容器 `/app/downloads` 的宿主机目录（默认 `./downloads`） |
| `NAS_CONFIG_DIR` / `NAS_LOG_DIR` / `NAS_BACKUP_DIR` | NAS Compose | 配置、日志及配置备份的宿主机挂载目录 |
| `NAS_BIND_ADDRESS` / `NAS_WEB_PORT` | NAS Compose | 控制台监听地址与端口（默认 `127.0.0.1:8721`） |
| `NAS_TIMEZONE` | NAS Compose | 容器时区（默认 `Asia/Shanghai`） |

---

## 项目结构

```text
.
├── main.py                         # 主程序：循环值守、FFmpeg 录制、WebDAV 与生命周期调度
├── msg_push.py                     # 多渠道开播/关播及系统健康告警推送
├── demo.py                         # 模块级冒烟测试脚本
├── ffmpeg_install.py               # FFmpeg 辅助安装脚本
├── config/
│   ├── config.ini                  # 主配置文件模板
│   └── URL_config.ini              # 直播间地址列表模板
├── dashboard/
│   └── index.html                  # Web 控制台前端页面
├── src/
│   ├── dashboard.py                # 控制台 HTTP 服务、REST API 与 Range 视频流服务
│   ├── dashboard_auth.py           # 可选登录鉴权、凭据指纹持久化会话与零 CSRF 播放
│   ├── shutdown.py                 # SIGTERM/SIGINT 优雅停机与孤儿 FFmpeg 防护
│   ├── watchdog.py                 # 假死流看门狗、实时码率统计与录制中磁盘红线护栏
│   ├── cookie_health.py            # 主动+被动 Cookie 健康检测与状态跃迁告警
│   ├── nas_archive.py              # NAS 归档核心（ffprobe 校验 + 硬链接发布 + SQLite WAL + rclone）
│   ├── nas_recording.py            # 原生 FFmpeg 录制成品交接模块
│   ├── nas_settings.py             # 网页可编辑 NAS 设置校验与持久化
│   ├── wechat_recorder.py          # 视频号开播轮询、MCP 下单与成品导入器
│   ├── spider.py                   # 各平台直播间信息抓取
│   ├── stream.py                   # 直播流地址解析与画质选择
│   ├── room.py                     # 房间号与短链接解析
│   ├── ab_sign.py                  # 抖音签名生成辅助模块
│   ├── proxy.py                    # 系统代理检测
│   ├── http_clients/               # 同步与异步 HTTP 客户端
│   └── javascript/                 # 部分平台的 JS 签名脚本
├── tests/                          # 单元与 HTTP 集成测试（停机、看门狗、Cookie、鉴权）
├── deploy/
│   └── wechat/
│       ├── build-amd64.sh          # 固定版本的 amd64 视频号侧车镜像构建脚本
│       └── compose.yml             # 视频号侧车 Compose 编排文件
├── docker-compose.yaml             # 标准 Docker Compose 配置
├── docker-compose.production.yml   # 生产环境 Docker Compose 配置（/opt/docker 规范）
├── docker-compose.nas.yml          # NAS 聚合录播 Docker Compose 配置
├── nas-recorder.example.json       # NAS 归档配置示例
├── deploy.sh / update.sh           # 生产环境首次部署与安全更新脚本
├── DEPLOYMENT.md                   # 生产部署、NAS 归档与视频号详细指南
└── UPDATE_GUIDE.md                 # 安全升级与回滚指南
```

---

## 安全提示

- **保护 Web 控制台**：请勿直接将 `8721` 端口暴露到公网。建议仅监听 `127.0.0.1` 或可信局域网/Tailscale IP，或前置反向代理开启 HTTPS 与访问认证。
- **切勿提交敏感凭据**：不要将真实 Cookie、账号密码、Webhook 链接或平台令牌（`POPKONTV_CLIENT_AUTHORIZATION`、`HAIXIU_ACCESS_TOKEN`、`LEHAITV_ACCESS_TOKEN`）提交到 Git，应通过挂载配置或环境变量注入。
- **微信视频号账号风险**：视频号侧车需要登录桌面微信会话，请使用可承受停用的独立小号测试，详细说明见 [DEPLOYMENT.md](DEPLOYMENT.md)。

---

## 致谢

本项目的实现离不开以下开源项目与社区贡献者的支持：

- **[ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)** — 由 [Hmily](https://github.com/ihmily) 及社区贡献者维护的上游多平台直播录制核心（相关项目：[StreamCap](https://github.com/ihmily/StreamCap)、[streamget](https://github.com/ihmily/streamget)）。
- **[ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download)** — NAS 模式下微信视频号直播发现与 Streamable HTTP MCP 下载任务所依赖的上游下载器项目。
- **核心开源工具与依赖库**：[FFmpeg](https://ffmpeg.org/)（拉流录制、转封装与 `ffprobe` 媒体校验）、[rclone](https://rclone.org/)（幂等云盘投递）、[LinuxServer.io Webtop](https://github.com/linuxserver/docker-webtop)（视频号桌面侧车基础镜像）、[httpx](https://www.python-httpx.org/)、[Requests](https://requests.readthedocs.io/)、[Loguru](https://github.com/Delgan/loguru) 与 [PyCryptodome](https://www.pycryptodome.org/)。

---

## 引用与参考

如果您在文档、文章或二次开发项目中引用了本仓库，欢迎同时标注本项目与上游仓库：

```bibtex
@software{yuesh1_douyinliverecorder,
  author       = {yuesh1 and Hmily and {DouyinLiveRecorder Contributors}},
  title        = {DouyinLiveRecorder: Multi-Platform Live Stream Recorder with Web Dashboard, NAS Archiving, and WeChat Channels Support},
  url          = {https://github.com/yuesh1/DouyinLiveRecorder},
  license      = {MIT}
}

@software{hmily_douyinliverecorder,
  author       = {Hmily},
  title        = {DouyinLiveRecorder},
  url          = {https://github.com/ihmily/DouyinLiveRecorder},
  license      = {MIT}
}
```

### 主要上游参考
- 上游项目 DouyinLiveRecorder：https://github.com/ihmily/DouyinLiveRecorder
- `wx_channels_download`（`v261106` 发布版与 MCP / Docker 文档）：https://github.com/ltaoo/wx_channels_download/releases/tag/v261106

---

## 开源许可

本项目基于 **[MIT License](LICENSE)** 开源（原上游版权归 © 2025 Hmily 所有，二次开发与扩展部分由本仓库贡献者维护）。

- 构建容器时外部拉取或引用的第三方软件与组件（如 **FFmpeg**、**rclone**、**LinuxServer.io Webtop**、**wx_channels_download** 及官方 Linux 微信安装包）并未保存在本仓库中，其使用仍受各自原有开源许可或服务条款约束。
- 本项目仅供个人归档、学习与技术研究使用，请在使用过程中遵守相关法律法规、平台服务协议及内容版权规定。
