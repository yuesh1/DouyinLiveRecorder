<div align="center">

# DouyinLiveRecorder

**Unattended Multi-Platform Live Stream Recorder with Web Dashboard, NAS Archiving & WeChat Channels Support**

[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](Dockerfile)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Upstream](https://img.shields.io/badge/Based%20on-ihmily%2FDouyinLiveRecorder-lightgrey)](https://github.com/ihmily/DouyinLiveRecorder)

**English** | [简体中文](README_zh.md)

</div>

---

## Overview

**DouyinLiveRecorder** is a lightweight, unattended live stream recorder powered by FFmpeg and Python 3.10+. Based on [ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder), this repository extends the core multi-platform recorder with:

- **Web Dashboard (`:8721`)**: Real-time monitoring, hot-reloading room management (add, edit, pause/resume, delete, batch delete), and online video playback with HTTP Range streaming.
- **Durable NAS Archive Pipeline**: `ffprobe` media validation, atomic `recording/` → `ready/` hardlink publishing, SQLite WAL state tracking, external NAS sync compatibility (e.g., fnOS cloud sync), and idempotent `rclone` cloud delivery.
- **WeChat Channels (`@finder`) Integration**: Automated live polling and task orchestration via [`wx_channels_download`](https://github.com/ltaoo/wx_channels_download) API + Streamable HTTP MCP, publishing finished recordings into the unified NAS archive and dashboard history.
- **Production & NAS Docker Tooling**: Ready-to-use Compose stacks, amd64 WeChat Channels sidecar builder, deployment script, and config-preserving update workflow.

---

## Key Features

- **50+ Platforms & Direct Streams**: Supports Douyin, TikTok, Kuaishou, Bilibili, Huya, Douyu, Xiaohongshu, YouTube, Twitch, SOOP, CHZZK, Taobao, JD, direct `.flv`/`.m3u8` URLs, plus **WeChat Channels** in NAS mode.
- **Flexible Recording Engine**:
  - Per-room quality overrides (`原画`, `蓝光`, `超清`, `高清`, `标清`, `流畅`)
  - Time-based video segmentation, auto remux to `.mp4`, optional H.264 re-encoding, and timestamp subtitle generation
  - Disk space threshold guard, platform-level proxy routing, and custom post-recording scripts
- **Web Console & Online Playback**:
  - Manage rooms without restarting the recorder
  - Stream recorded `.mp4`, `.ts`, `.flv`, `.mkv`, `.m4a`, `.mp3` files directly in the browser (`Range` requests supported)
  - Configure NAS output folder and WeChat Channels polling directly from the UI (applies cleanly on idle restart)
- **Notifications & Cloud Delivery**:
  - Live status notifications via DingTalk, WeChat (Xizhi / ServerChan), Telegram, Email (SMTP/SSL), Bark, ntfy, and PushPlus
  - Built-in WebDAV uploader (standard mode) or `ready/` sync / `rclone` multi-target routing (NAS mode)

---

## Supported Platforms

Douyin · TikTok · Kuaishou · Bilibili · Huya · Douyu · YY · Xiaohongshu · YouTube · Twitch · SOOP · CHZZK · WeChat Channels *(NAS mode)* · Custom `.flv`/`.m3u8` streams · and 35+ more.

<details>
<summary>View full list of supported platforms and URL examples</summary>

### Platforms
- **China / Regional**: Douyin, Kuaishou, Huya, Douyu, YY, Bilibili, Xiaohongshu, WeChat Channels *(NAS mode via `@finder`)*, Bigo, Blued, NetEase CC, Qiandurebo, Maoer FM, Look, Baidu, Weibo, Kugou, Huajiao, Liuxing, AcFun, Inke, Yinbo, Zhihu, Haixiu, VVStar, 17Live, LangLive, Changliao, Piaopiao, 6Room, Lehai, Huamao, Taobao, JD, Migu, Lianjie, Laixiu
- **International**: TikTok, YouTube, Twitch, SOOP (AfreecaTV), PandaTV, WinkTV, TTingLive (FlexTV), PopkonTV, TwitCasting, LiveMe, ShowRoom, CHZZK, Shopee, Faceit, Picarto

### Room URL Examples (`config/URL_config.ini`)

```text
# Douyin
https://live.douyin.com/745964462470
https://v.douyin.com/iQFeBnt/

# TikTok
https://www.tiktok.com/@pearlgaga88/live

# Kuaishou
https://live.kuaishou.com/u/yall1102

# Bilibili / Huya / Douyu / YY
https://live.bilibili.com/320
https://www.huya.com/52333
https://www.douyu.com/3637778?dyshid=
https://www.yy.com/22490906/22490906

# Xiaohongshu / YouTube / Twitch / SOOP / CHZZK
http://xhslink.com/xpJpfM
https://www.youtube.com/watch?v=cS6zS5hi1w0
https://www.twitch.tv/gamerbee
https://play.sooplive.co.kr/sw7love
https://chzzk.naver.com/live/458f6ec20b034f49e0fc6d03921646d2

# Direct stream URL (FLV / M3U8)
https://example.com/live/stream.flv
https://example.com/live/stream.m3u8
```

</details>

---

## Quick Start

### Option 1: NAS Mode (Docker Compose + fnOS Sync / rclone + WeChat Channels)

Recommended for NAS setups aggregating **Douyin, Kuaishou, and WeChat Channels** with reliable atomic archiving:

```bash
git clone https://github.com/yuesh1/DouyinLiveRecorder.git
cd DouyinLiveRecorder

# Point NAS_RECORDINGS_DIR to a writable shared volume on your NAS
NAS_RECORDINGS_DIR="/vol1/live-recordings" \
  docker compose -p nas-recorder -f docker-compose.nas.yml up -d --build
```

- **Directory layout under `NAS_RECORDINGS_DIR`**:
  - `recording/` — active work directory (in-progress recordings, remuxing, and downloads)
  - `ready/` — validated, finalized media files (`<platform>/<anchor>/<YYYY-MM-DD>/<file>`), safe to use as your fnOS cloud sync source
  - `state/` — SQLite WAL archive database (`nas_archive.sqlite3`) and process lock
- By default, [docker-compose.nas.yml](docker-compose.nas.yml) sets `NAS_EXTERNAL_SYNC=1` (disabling in-app WebDAV and rclone uploads so your NAS sync task handles cloud delivery) and binds the dashboard to `127.0.0.1:8721`. Set `NAS_BIND_ADDRESS` to your LAN or Tailscale IP to access it remotely.
- **Optional WeChat Channels Sidecar (x86_64 NAS)**: Build and run the companion WeChat desktop + `wx_channels_download` container via [deploy/wechat/build-amd64.sh](deploy/wechat/build-amd64.sh) and [deploy/wechat/compose.yml](deploy/wechat/compose.yml), then configure `http://wx-channels:2022` in the dashboard's NAS settings.

For the full NAS setup, fnOS sync instructions, and WeChat Channels deployment guide, see **[DEPLOYMENT.md](DEPLOYMENT.md)**.

---

### Option 2: Standard Docker Deployment

For quick local or single-host Docker usage:

```bash
git clone https://github.com/yuesh1/DouyinLiveRecorder.git
cd DouyinLiveRecorder

# Add live room URLs (one per line)
vim config/URL_config.ini

# Build and start
docker compose up -d --build
```

Open the Web Dashboard at `http://localhost:8721`.

For structured production deployment (`/opt/docker/...` layout, `deploy.sh`, and config-preserving updates via `update.sh`), see **[DEPLOYMENT.md](DEPLOYMENT.md)** and **[UPDATE_GUIDE.md](UPDATE_GUIDE.md)**.

> **Warning**: Never re-run `deploy.sh` to upgrade an existing production installation — it overwrites configs. Use `sudo bash update.sh` instead.

---

### Option 3: Run from Source (Python 3.10+)

1. **Clone the repository**
   ```bash
   git clone https://github.com/yuesh1/DouyinLiveRecorder.git
   cd DouyinLiveRecorder
   ```

2. **Install Python dependencies** (using [`uv`](https://github.com/astral-sh/uv) or `pip`)
   ```bash
   # With uv (recommended)
   uv sync

   # Or with pip in a virtual environment
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. **Install FFmpeg** (and Node.js for platforms that require JS signing)
   ```bash
   # Ubuntu / Debian
   sudo apt update && sudo apt install -y ffmpeg nodejs

   # macOS
   brew install ffmpeg node

   # Or use the bundled helper script
   python ffmpeg_install.py
   ```

4. **Configure and run**
   - Add target rooms to [config/URL_config.ini](config/URL_config.ini)
   - Adjust recording, proxy, cookie, or push settings in [config/config.ini](config/config.ini)
   - Start the recorder:
     ```bash
     python3 main.py
     # or
     uv run main.py
     ```

---

## Web Dashboard & HTTP API

When enabled (`[Web控制台]` in [config/config.ini](config/config.ini)), the dashboard listens on `0.0.0.0:8721` by default (loopback `127.0.0.1:8721` in `docker-compose.nas.yml`).

### Dashboard Capabilities
- **Live Monitor**: View active recordings with real-time write bitrate, recorded size, stall-reconnect count, remaining disk space, and runtime status.
- **Room Management**: Add new rooms, edit anchor names/quality, pause or resume individual rooms (toggles `#` prefix), delete or batch-delete rooms — all applied live without restarting.
- **Cookie Health Panel**: Active probing (e.g., Bilibili `/x/web-interface/nav`) + passive consecutive-error monitoring across configured platforms, with state-transition push alerts.
- **Recording History**: Browse archived/downloaded recordings and play them directly in the browser with seeking support.
- **Optional Login Auth**: Enable by setting `DASHBOARD_PASSWORD` (or `[Web控制台] Web控制台密码`). Uses persisted credential-fingerprinted Bearer sessions, brute-force lockout, and CSRF-safe `HttpOnly; SameSite=Lax` cookie fallback strictly limited to read-only `/api/video/*` playback.
- **NAS & WeChat Channels Panel** *(NAS mode)*: Edit `output_folder`, `wechat_url`, and `wechat_poll_seconds`, trigger safe idle-restart to apply changes, and manage `@finder` WeChat Channels accounts.

<details>
<summary>HTTP API Endpoints</summary>

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/auth/status` | Check whether dashboard authentication is enabled and active |
| `POST` | `/api/auth/login` | Authenticate credentials and issue a 256-bit Bearer token + media Cookie |
| `POST` | `/api/auth/logout` | Revoke active session token and clear media Cookie |
| `GET` | `/api/status` | Service status, monitoring count, disk status, cookie alert count, feature flags |
| `GET` | `/api/live` | Currently active recording sessions (with live bitrate, size, stall restarts) |
| `GET` | `/api/cookies/health` | Per-platform Cookie health status (never exposes raw cookie strings) |
| `GET` | `/api/config` | Sanitized config overview (secrets redacted; hidden in NAS settings mode) |
| `GET` | `/api/rooms` | List rooms from `URL_config.ini` |
| `POST` | `/api/rooms` | Add a room (`url`, optional `anchor`, `ip`, `quality`) |
| `POST` | `/api/rooms/toggle` | Pause or resume a room |
| `POST` | `/api/rooms/update` | Update a room's anchor name, IP group, or quality |
| `DELETE` | `/api/rooms` | Remove a room |
| `DELETE` | `/api/rooms/batch` | Batch-delete multiple rooms |
| `GET` | `/api/recordings` | List recorded media files |
| `GET` / `HEAD` | `/api/video/<path>` | Stream a recording (supports HTTP `Range` requests) |
| `GET` | `/api/nas/status` | NAS archive queue and delivery status *(NAS mode)* |
| `GET` / `POST` | `/api/nas/settings` | Read or save editable NAS settings *(NAS mode)* |
| `POST` | `/api/nas/settings/apply` | Apply saved NAS settings on idle restart *(NAS mode)* |
| `GET` / `POST` / `DELETE` | `/api/wx/rooms` | List, add, or remove WeChat Channels `@finder` rooms *(NAS mode)* |
| `POST` | `/api/wx/rooms/toggle` | Enable or pause a WeChat Channels room *(NAS mode)* |

</details>

---

## Configuration & Environment Variables

### Room List (`config/URL_config.ini`)
One room per line. Prefix a line with `#` to pause monitoring without removing it. Optionally specify per-room quality, anchor name, and IP group (`IP:` defaults to the anchor name when omitted; rooms sharing the same `IP` across platforms or alt accounts archive into the same `<IP>/` folder):

```text
https://live.douyin.com/745964462470
超清,https://live.kuaishou.com/u/yall1102,主播: ExampleAnchorKS,IP: ExampleIP
# https://live.bilibili.com/320
```

### Main Config (`config/config.ini`)
- `[录制设置]` — Output path, folder structure (`保存目录结构(ip优先/平台优先) = ip优先` by default, organizing files as `<IP>/<platform>/` with normalized folders `抖音` / `快手` / `小红书` / `视频号` for IP-level distribution; can be switched back to `平台优先`), format (**`ts` is strongly recommended** to prevent file corruption on unexpected shutdowns), segmentation, auto `.mp4` remux, H.264 re-encoding, disk space redline threshold, proxy settings, loop interval.
- `[推送配置]` — Notification channels (`微信|钉钉|tg|邮箱|bark|ntfy|pushplus`) and custom templates (also receives disk redline & Cookie health transition alerts).
- `[WebDAV]` — Auto-upload finished files to WebDAV (automatically disabled in NAS archive mode).
- `[Web控制台]` — Enable/disable dashboard, listen host/port, and optional login username/password (disabled when password is empty).
- `[Cookie]` / `[Authorization]` / `[账号密码]` — Platform authentication credentials (shipped blank in repository templates).

### NAS Config (`nas-recorder.json`)
See [nas-recorder.example.json](nas-recorder.example.json) for the JSON schema (`root`, `output_folder`, `wechat_url`, `wechat_poll_seconds`, `rclone_config`, `targets`, `routes`, `categories`).

### Environment Variables

| Variable | Scope | Description |
| --- | --- | --- |
| `DASHBOARD_USERNAME` | App | Optional Web Dashboard login username (default: `admin`) |
| `DASHBOARD_PASSWORD` | App | Optional Web Dashboard login password; enables authentication when non-empty |
| `NAS_RECORDER_CONFIG` | App | Path to `nas-recorder.json`; enables NAS archive mode when set |
| `NAS_EXTERNAL_SYNC` | App | Set to `1` to disable in-app rclone/WebDAV uploads and let an external NAS sync tool upload `ready/` |
| `NAS_HOST_RECORDINGS_DIR` | App | Host path displayed in the Web Dashboard as the sync root (`<path>/ready`) |
| `POPKONTV_CLIENT_AUTHORIZATION` | App | Optional client authorization header for PopkonTV auto-login |
| `HAIXIU_ACCESS_TOKEN` | App | Required access token for Haixiu (`haixiutv`) recording |
| `LEHAITV_ACCESS_TOKEN` | App | Required access token for Lehai (`lehaitv`) recording |
| `NAS_RECORDINGS_DIR` | NAS Compose | Host directory mounted to `/app/downloads` (default: `./downloads`) |
| `NAS_CONFIG_DIR` / `NAS_LOG_DIR` / `NAS_BACKUP_DIR` | NAS Compose | Host paths for config, logs, and config backups |
| `NAS_BIND_ADDRESS` / `NAS_WEB_PORT` | NAS Compose | Dashboard bind IP and port (default: `127.0.0.1:8721`) |
| `NAS_TIMEZONE` | NAS Compose | Container timezone (default: `Asia/Shanghai`) |

---

## Project Structure

```text
.
├── main.py                         # Main watcher, FFmpeg recorder, WebDAV & lifecycle entrypoint
├── msg_push.py                     # Multi-channel live status & system alert notifications
├── demo.py                         # Module-level smoke test harness
├── ffmpeg_install.py               # FFmpeg helper installer
├── config/
│   ├── config.ini                  # Main configuration template
│   └── URL_config.ini              # Monitored live room list template
├── dashboard/
│   └── index.html                  # Web Dashboard frontend UI
├── src/
│   ├── dashboard.py                # HTTP server, REST API & Range video streaming
│   ├── dashboard_auth.py           # Optional login auth, fingerprinted sessions & CSRF-safe playback
│   ├── shutdown.py                 # Graceful SIGTERM/SIGINT shutdown & orphan FFmpeg guard
│   ├── watchdog.py                 # Stall stream watchdog, live bitrate & mid-recording disk guard
│   ├── cookie_health.py            # Active + passive Cookie health monitor & transition alerting
│   ├── nas_archive.py              # Durable NAS archiver (ffprobe + hardlink + SQLite WAL + rclone)
│   ├── nas_recording.py            # Native FFmpeg output hand-off to NasArchive
│   ├── nas_settings.py             # Validated web-editable NAS settings
│   ├── wechat_recorder.py          # WeChat Channels poller, MCP task runner & importer
│   ├── spider.py                   # Platform room & metadata scrapers
│   ├── stream.py                   # Stream URL extraction & quality selection
│   ├── room.py                     # Room ID & short URL resolution
│   ├── ab_sign.py                  # Douyin signature helper
│   ├── proxy.py                    # System proxy detection
│   ├── http_clients/               # Sync and async HTTP clients
│   └── javascript/                 # Platform JS signing helpers
├── tests/                          # Unit & HTTP integration tests (shutdown, watchdog, cookie, auth)
├── deploy/
│   └── wechat/
│       ├── build-amd64.sh          # Pinned amd64 WeChat Channels sidecar image builder
│       └── compose.yml             # WeChat Channels sidecar Compose stack
├── docker-compose.yaml             # Standard Docker Compose
├── docker-compose.production.yml   # Production Docker Compose (/opt/docker layout)
├── docker-compose.nas.yml          # NAS aggregated recording Docker Compose
├── nas-recorder.example.json       # NAS archive configuration example
├── deploy.sh / update.sh           # Production deployment & safe update scripts
├── DEPLOYMENT.md                   # Detailed production, NAS & WeChat Channels guide
└── UPDATE_GUIDE.md                 # Safe upgrade & rollback guide
```

---

## Security Notes

- **Protect the Web Dashboard**: Do not expose port `8721` directly to the public internet. Bind to `127.0.0.1` or a trusted LAN/Tailscale IP, or place it behind a reverse proxy with HTTPS and authentication.
- **Keep Credentials Out of Git**: Never commit real cookies, account passwords, webhook URLs, or platform tokens (`POPKONTV_CLIENT_AUTHORIZATION`, `HAIXIU_ACCESS_TOKEN`, `LEHAITV_ACCESS_TOKEN`). Store them in mounted config volumes or runtime environment variables.
- **WeChat Channels Risk**: The WeChat desktop sidecar requires a logged-in WeChat session. Use a dedicated secondary account for testing and review the risk notes in [DEPLOYMENT.md](DEPLOYMENT.md).

---

## Acknowledgements

This project builds upon the work of many open-source projects and contributors:

- **[ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)** — The upstream live stream recording engine created by [Hmily](https://github.com/ihmily) and its community contributors (see also [StreamCap](https://github.com/ihmily/StreamCap) and [streamget](https://github.com/ihmily/streamget)).
- **[ltaoo/wx_channels_download](https://github.com/ltaoo/wx_channels_download)** — Upstream WeChat Channels downloader and Streamable HTTP MCP server used for automated WeChat Channels live recording in NAS mode.
- **Core Open-Source Tooling**: [FFmpeg](https://ffmpeg.org/) (recording, remuxing, and `ffprobe` validation), [rclone](https://rclone.org/) (idempotent cloud delivery), [LinuxServer.io Webtop](https://github.com/linuxserver/docker-webtop) (base container for the WeChat Channels desktop sidecar), [httpx](https://www.python-httpx.org/), [Requests](https://requests.readthedocs.io/), [Loguru](https://github.com/Delgan/loguru), and [PyCryptodome](https://www.pycryptodome.org/).

---

## Citation & References

If you reference or build upon this repository in documentation, blog posts, or derivative projects, please credit both this fork and the upstream project:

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

### Key Upstream References
- Upstream DouyinLiveRecorder: https://github.com/ihmily/DouyinLiveRecorder
- `wx_channels_download` (`v261106` MCP & Docker docs): https://github.com/ltaoo/wx_channels_download/releases/tag/v261106

---

## License

This project is licensed under the **[MIT License](LICENSE)** (original upstream copyright © 2025 Hmily, with extensions by contributors to this repository).

- Third-party tools and binaries referenced or fetched at container build time (such as **FFmpeg**, **rclone**, **LinuxServer.io Webtop**, **wx_channels_download**, and the official Linux WeChat package) are not stored in this repository and remain governed by their respective licenses and terms.
- This software is intended for personal archiving, learning, and technical research. Please comply with applicable laws, platform terms of service, and content copyrights when recording streams.
