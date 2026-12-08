# DouyinLiveRecorder 生产环境部署指南

本指南介绍如何部署 DouyinLiveRecorder，包括生产环境和 NAS 两种 Docker 部署方式。

## 📋 部署前准备

### 1. 系统要求
- Linux 系统（推荐 Ubuntu 20.04+ 或 CentOS 8+）
- Docker 20.10+
- Docker Compose v2+
- sudo 权限

### 2. 检查依赖
```bash
# 检查 Docker
docker --version

# 检查 Docker Compose
docker compose version
```

## 🚀 快速部署

### 方法一：使用部署脚本（推荐）

1. **进入项目目录**
```bash
cd /path/to/DouyinLiveRecorder
```

2. **配置直播间地址（首次部署必做）**

编辑配置文件，添加要录制的直播间地址：
```bash
vim config/URL_config.ini
```

在文件中添加直播间地址，一行一个：
```
https://live.douyin.com/745964462470
https://live.kuaishou.com/u/yall1102
```

3. **运行部署脚本**
```bash
sudo bash deploy.sh
```

脚本会自动完成以下操作：
- ✅ 创建规范的目录结构
- ✅ 复制配置文件到 `/opt/docker/config/douyin-live-recorder/`
- ✅ 复制 docker-compose 文件到 `/opt/docker/compose/douyin-live-recorder/`
- ✅ 创建 `home-lan` 网络（如不存在）
- ✅ 构建 Docker 镜像
- ✅ 启动服务

### 方法二：手动部署

1. **创建目录结构**
```bash
sudo mkdir -p /opt/docker/compose/douyin-live-recorder
sudo mkdir -p /opt/docker/config/douyin-live-recorder
sudo mkdir -p /opt/docker/data/douyin-live-recorder/downloads
sudo mkdir -p /opt/docker/data/douyin-live-recorder/backup_config
sudo mkdir -p /opt/docker/logs/douyin-live-recorder
```

2. **复制配置文件**
```bash
cd /path/to/DouyinLiveRecorder
sudo cp config/*.ini /opt/docker/config/douyin-live-recorder/
```

3. **复制 docker-compose 文件**
```bash
sudo cp docker-compose.production.yml /opt/docker/compose/douyin-live-recorder/docker-compose.yml
```

4. **创建 home-lan 网络**（如果不存在）
```bash
docker network create home-lan
```

5. **构建镜像**
```bash
cd /path/to/DouyinLiveRecorder
docker build -t douyin-live-recorder:latest .
```

6. **启动服务**
```bash
cd /opt/docker/compose/douyin-live-recorder
docker compose up -d
```

## 📁 部署后的目录结构

```
/opt/docker/
├── compose/
│   └── douyin-live-recorder/
│       └── docker-compose.yml          # Docker Compose 配置文件
├── config/
│   └── douyin-live-recorder/
│       ├── config.ini                  # 主配置文件（可读写）
│       └── URL_config.ini              # 直播间地址配置（可读写）
├── data/
│   └── douyin-live-recorder/
│       ├── downloads/                  # 录制的视频文件
│       └── backup_config/              # 配置备份
└── logs/
    └── douyin-live-recorder/
        └── (日志文件)
```

## 🎮 服务管理

### 查看服务状态
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml ps
```

### 查看实时日志
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml logs -f
```

### 停止服务
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml stop
```

### 启动服务
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml start
```

### 重启服务
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml restart
```

### 停止并删除容器
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml down
```

## ⚙️ 配置管理

### 方式一：通过 Web 控制台修改（推荐）

访问 Web 控制台 **http://localhost:8721** 可以：
- ✅ 直接新增直播间地址
- ✅ 实时查看录制状态
- ✅ 查看完整配置信息

**优势**：通过 Web 控制台添加的直播间地址会自动生效，**无需重启服务**。

### 方式二：直接修改配置文件

配置文件位于 `/opt/docker/config/douyin-live-recorder/`

1. **修改主配置**
```bash
sudo vim /opt/docker/config/douyin-live-recorder/config.ini
```

2. **添加/修改直播间地址**
```bash
sudo vim /opt/docker/config/douyin-live-recorder/URL_config.ini
```

3. **重启服务使配置生效**

**注意**：直接修改配置文件后，需要重启容器才能生效：
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml restart
```

### 配置文件权限

配置文件以**读写模式**挂载，支持：
- ✅ Web 控制台直接修改
- ✅ 容器内程序自动更新配置
- ✅ 手动编辑配置文件

## 🌐 Web 控制台

服务启动后，可以通过浏览器访问 Web 控制台：

- **地址**: http://localhost:8721
- **功能**:
  - 实时查看监控数量
  - 查看正在录制的直播
  - 查看 URL 列表
  - 查看完整配置信息
  - ✨ **直接新增直播间地址（无需重启）**

### 安全建议

如果服务器暴露在公网，建议：
1. 使用 Caddy 反向代理并启用 HTTPS
2. 添加访问认证
3. 或将监听地址改为 `127.0.0.1`

修改 `/opt/docker/config/douyin-live-recorder/config.ini` 中的 Web 控制台配置：
```ini
[Web控制台]
启用Web控制台(是/否) = 是
监听地址 = 127.0.0.1  # 仅本地访问
端口 = 8721
```

## NAS 聚合录播与飞牛同步

在 NAS 上运行 Docker，统一监控抖音、快手和微信视频号。录制器把文件归档到 `ready/`，飞牛的同步任务负责将成品上传到云盘。

### 安装与配置

1. 在飞牛上准备一个容器可读写的共享目录，然后从仓库目录启动录播。`NAS_RECORDINGS_DIR` 指向共享目录根，此挂载在首次部署时配置。需要从局域网访问面板时，将 `NAS_BIND_ADDRESS` 设为 NAS 局域网 IP。已有同端口服务时可设置 `NAS_WEB_PORT=18721`。

   ```bash
   NAS_RECORDINGS_DIR="/vol1/直播录播" docker compose -p nas-recorder -f docker-compose.nas.yml up -d --build
   ```

2. 在录播后台的 NAS 设置中填写成品子目录、视频号下载器地址和开播检查间隔，点击「保存设置」，再点击「应用设置」。应用设置会在录制空闲时重启录播进程，网页会自动重连。修改成品子目录只影响后续归档，已有成品继续在录制历史中显示。
3. 视频号下载器地址例如 `http://wx-recorder.lan:2022`。下载器需启用 API 和 MCP，并保持桌面微信登录和视频号页面连接。没有视频号节点时留空，抖音和快手照常使用。
4. 在飞牛创建同步任务，选择面板显示的同步源，如 `/vol1/直播录播/ready`，再在飞牛选择云盘和目标目录。同步源包含所有已选成品子目录。只同步 `ready/`，录制文件和任务状态分别在同级 `recording/` 和 `state/`。

默认 NAS Compose 使用飞牛同步模式，停用应用内的 WebDAV 和 rclone 上传。暂停或移除视频号主播会停止监控新场次，已登记的录制任务继续归档。

### 抖音、快手、视频号接入

抖音和快手使用现有录制器，视频号由 `wx_channels_download` 录制。三路成品都可在同一个面板的录制历史里查看。

| 渠道 | 面板里的配置 | 录制方式 |
| --- | --- | --- |
| 抖音 | 直播间链接，按需配置 Cookie | 现有抖音解析和 FFmpeg 录制。 |
| 快手 | 直播间链接，按需配置 Cookie | 现有快手解析和 FFmpeg 录制。 |
| 视频号 | 主播的 `@finder` 用户名 | 通过已登录的桌面微信会话取流，由独立下载器录制。首次登录和页面连接条件见下文。 |

1. **视频号开播监控。** 通过上游 `GET /api/channels/contact/feed/list` 按 `@finder` 用户名查询当前直播。取得直播 ID 后调用 `download_wxchannels_live`，将 `existing_action` 设为 `skip`，并保存返回的实际直播 ID 和下载任务 ID。按 `wxchannels + 直播 ID` 去重。服务重启或启动请求超时时，先核对已登记场次和上游任务，再决定是否补发。会话断开和未开播在面板分别显示。 [直播查询实现](https://github.com/ltaoo/wx_channels_download/blob/v261106/internal/mcpserver/wxchannels_download_tools.go#L359-L386) · [建任务及去重参数](https://github.com/ltaoo/wx_channels_download/blob/v261106/internal/mcpserver/wxchannels_download_tools.go#L433-L486)
2. **统一成品交接。** 抖音和快手在录制或转封装成功并关闭文件后登记成品。视频号按任务 ID 查询 `GET /api/v1/download_task/detail`，任务结束后从上游文件接口下载成品到 NAS 工作目录，校验后再归档。多段文件分别登记。 [任务详情和文件清单](https://github.com/ltaoo/wx_channels_download/blob/v261106/docs/public/openapi/download_task/detail.json)
3. **视频号节点部署。** x86_64 NAS 可使用下节的同机方案。ARM64 NAS 可使用上游桌面镜像，也可在可信网络中的独立设备上运行下载器。 [上游 Docker 文档](https://github.com/ltaoo/wx_channels_download/blob/v261106/docs/guide/docker.md)

### 在 x86_64 NAS 上同机部署视频号

先启动录播容器。按上文命令部署时，录播器的 Docker 网络是 `nas-recorder_default`。已有部署时，将 `NAS_RECORDER_NETWORK` 设为录播容器实际加入的 Docker 网络。下载器部署需要 `/dev/net/tun`，其 API 通过 Docker 网络供录播器访问。

在仓库根目录运行以下命令。构建会下载官方 Linux 微信和上游下载器。桌面密码文件应无尾部换行。

```bash
bash deploy/wechat/build-amd64.sh
install -d -m 700 deploy/wechat/secrets
(umask 077; printf '%s' "$(openssl rand -hex 24)" > deploy/wechat/secrets/webtop-auth)
export NAS_RECORDER_NETWORK=nas-recorder_default
docker compose -f deploy/wechat/compose.yml up -d
```

- 桌面默认监听 `https://127.0.0.1:3001/`，用户名默认是 `abc`，密码保存在 `deploy/wechat/secrets/webtop-auth`。如需远程访问，启动前将 `WX_BIND_ADDRESS` 设为 NAS 的 Tailscale IP 或可信局域网 IP，可用 `WX_HTTPS_PORT` 换端口。首次连接会遇到自签名证书提示。
- 登录桌面后，用手机扫码登录微信并打开视频号页面。在录播后台将视频号服务地址设为 `http://wx-channels:2022`，保存并应用，再添加主播的 `@finder` 用户名。
- 下载临时文件默认保存在 Docker 卷。可用 `WX_DOWNLOADS_DIR` 指向 NAS 数据卷上的绝对路径，供微信下载器暂存大文件。录播器会将下载完成的录像归档到自己的 `ready/`。
- 暂停使用时执行 `docker compose -f deploy/wechat/compose.yml stop`。再次执行 `up -d` 可恢复，微信会话仍由持久卷保存，失效时需重新扫码。

构建脚本固定了上游下载器版本。若腾讯的下载链接已更新到其他微信版本，脚本会提示版本差异，可以用 `WX_WECHAT_DEB` 指向保存的安装包。

### 从录制到成品

录制中、转封装中和下载中的文件留在工作目录。文件关闭并通过媒体校验后，以最终文件名发布到 `ready/`。`recording/` 和 `ready/` 应位于同一支持硬链接的文件系统，例如飞牛的 ext4 数据卷。

### 部署验收

- 通过面板保存并应用设置，确认重启后仍能读到设置，原有录制历史仍在。
- 录制测试期间确认同步源无半成品，录制结束后确认飞牛同步任务能上传成品。
- 用真实视频号验证自动开录和归档，并检查微信页面断开后面板的会话状态。

## 微信视频号直播录制评估

本项目目前可通过 `.flv` 或 `.m3u8` 直链录制视频号直播。上游 `wx_channels_download` 可以从已登录的桌面微信中取得正在播出的直播流。手动验证时，可从上游直播页复制 FFmpeg 命令，再把命令中的直链填入本项目 Web 控制台的「直播间地址」。上游将直播下载标为实验性功能，已结束的直播回放不在本方案范围内。 [上游直播下载说明](https://github.com/ltaoo/wx_channels_download/blob/1d3b4678e355da1276c88b9d129ede78fd1aef10/docs/feature/wxchannels/live.md)

| 项目 | 评估结果 |
| --- | --- |
| 单账号录制并发 | 同一个已登录的微信号可用于录制多场直播。上游维护者确认自 `v260907` 起，直播录制不占用普通下载的 `maxRunning` 名额。单账号可稳定同时录制多少场暂无实测数据。 [Issue #547](https://github.com/ltaoo/wx_channels_download/issues/547#issuecomment-5568381838) |
| 无人值守接入 | NAS 模式按登记的 `@finder` 主播轮询直播状态，开播后通过 `download_wxchannels_live` 启动任务，并按直播 ID 去重。 [MCP 工具源码](https://github.com/ltaoo/wx_channels_download/blob/v261106/internal/mcpserver/wxchannels_download_tools.go#L66-L94) |
| 微信会话 | 首次使用需用个人微信号登录桌面微信并打开视频号页面。Docker 的 `/config` 卷可以持久化微信数据。页面断开时可能需要重新打开或刷新，登录失效时需要重新登录。 [Docker 文档](https://github.com/ltaoo/wx_channels_download/blob/1d3b4678e355da1276c88b9d129ede78fd1aef10/docs/guide/docker.md#L59-L75) · [前端连接要求](https://github.com/ltaoo/wx_channels_download/blob/1d3b4678e355da1276c88b9d129ede78fd1aef10/docs/public/openapi/index.json#L15-L17) |
| Docker 架构 | 上游已发布 ARM64 桌面镜像。x86_64 NAS 可按上节构建 amd64 镜像。已验证 amd64 微信桌面和录播器的 MCP 连通性。 [上游镜像](https://github.com/ltaoo/wx_channels_download/pkgs/container/wx_video_download) · [下载器发布包](https://github.com/ltaoo/wx_channels_download/releases/tag/v261106) |

上游 Docker 文档建议用小号，并提醒多个容器同时运行多个微信账号有封号风险。公开 Issues 中有 VMware 里运行桌面微信后被封的用户自述，以及分享链接解析 Worker 的元宝账号被封的维护者报告。检索到的案例不足以确认本方案会导致个人微信号被封，也无法估计单账号长期录播的封号概率。测试应使用可承受停用的独立微信号。 [上游账号风险提醒](https://github.com/ltaoo/wx_channels_download/blob/1d3b4678e355da1276c88b9d129ede78fd1aef10/docs/guide/docker.md#L65-L71) · [Issue #418](https://github.com/ltaoo/wx_channels_download/issues/418#issuecomment-4681580567) · [Issue #495](https://github.com/ltaoo/wx_channels_download/issues/495)

已在飞牛 ext4 数据卷上验证后台保存和应用设置、网页重连、归档目录切换和历史保留。归档测试使用本地直播流和视频号接口样本。真实视频号直播和飞牛云盘同步仍需用实际账号验收。

## 🔄 更新服务

### 更新到最新代码

1. **拉取最新代码**
```bash
cd /path/to/DouyinLiveRecorder
git pull
```

2. **重新构建镜像**
```bash
docker build -t douyin-live-recorder:latest .
```

3. **重新创建容器**
```bash
cd /opt/docker/compose/douyin-live-recorder
docker compose up -d --force-recreate
```

## 🔍 故障排查

### 1. 服务无法启动
```bash
# 查看容器日志
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml logs

# 检查网络是否存在
docker network inspect home-lan
```

### 2. 配置修改不生效
- 确认配置文件路径是否正确
- 检查文件权限
- 重启容器使配置生效

### 3. 无法录制直播
- 检查 URL_config.ini 中的直播间地址是否正确
- 查看容器日志排查错误
- 确认网络连接正常

### 4. 视频文件在哪里
录制的视频保存在：
```
/opt/docker/data/douyin-live-recorder/downloads/
```

按平台分类存储，例如：
```
/opt/docker/data/douyin-live-recorder/downloads/
├── 抖音/
├── 快手/
├── B站/
└── ...
```

## 📊 数据备份

建议定期备份以下目录：

```bash
# 备份配置文件
sudo tar -czf douyin-config-$(date +%Y%m%d).tar.gz /opt/docker/config/douyin-live-recorder/

# 备份录制的视频（可选，视频文件通常很大）
sudo tar -czf douyin-data-$(date +%Y%m%d).tar.gz /opt/docker/data/douyin-live-recorder/
```

## 🛡️ 安全注意事项

1. **配置文件权限**：配置文件包含敏感信息，确保权限设置正确
```bash
sudo chmod 600 /opt/docker/config/douyin-live-recorder/*.ini
```

`config/config.ini` 和 `config/URL_config.ini` 提供空白配置模板。部署时从挂载目录填写所需的 Cookie、账号和直播间。使用 PopkonTV 自动登录且服务要求客户端授权时，在录播进程环境中设置 `POPKONTV_CLIENT_AUTHORIZATION`。

嗨秀和乐嗨直播可分别通过录播进程的 `HAIXIU_ACCESS_TOKEN` 和 `LEHAITV_ACCESS_TOKEN` 环境变量配置访问令牌。

2. **Web 控制台**：避免在公网暴露 Web 控制台端口，或使用反向代理 + 认证

3. **日志管理**：定期清理日志文件，避免占用过多磁盘空间

## 📝 主要变更说明

与原 `docker-compose.yaml` 相比，生产环境配置的主要变更：

1. ✅ **使用本地构建镜像** `douyin-live-recorder:latest`

2. ✅ **符合部署规范**
   - 添加容器名称: `douyin-live-recorder`
   - 添加时区环境变量: `TZ: Asia/Shanghai`
   - 加入外部网络: `home-lan`

3. ✅ **规范化路径**
   - 配置文件: `/opt/docker/config/douyin-live-recorder/` (读写)
   - 数据文件: `/opt/docker/data/douyin-live-recorder/`
   - 日志文件: `/opt/docker/logs/douyin-live-recorder/`

4. ✅ **Dockerfile 优化**
   - 基础镜像改为官方 `python:3.11-slim`
   - 在构建时安装 FFmpeg

## 🆘 获取帮助

- 项目主页: https://github.com/ihmily/DouyinLiveRecorder
- 提交 Issue: https://github.com/ihmily/DouyinLiveRecorder/issues
