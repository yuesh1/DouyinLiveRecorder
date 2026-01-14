# DouyinLiveRecorder 生产环境部署指南

本文档说明如何按照 `/opt/docker/DEPLOYMENT_GUIDE.md` 规范将 DouyinLiveRecorder 部署到生产环境。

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
cd /path/to/projects/DouyinLiveRecorder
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
cd /path/to/projects/DouyinLiveRecorder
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
cd /path/to/projects/DouyinLiveRecorder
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

## 🔄 更新服务

### 更新到最新代码

1. **拉取最新代码**
```bash
cd /path/to/projects/DouyinLiveRecorder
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

2. **Web 控制台**：避免在公网暴露 Web 控制台端口，或使用反向代理 + 认证

3. **日志管理**：定期清理日志文件，避免占用过多磁盘空间

## 📝 主要变更说明

与原 `docker-compose.yaml` 相比，生产环境配置的主要变更：

1. ✅ **移除私有镜像仓库地址**
   - 原: `192.0.2.1:5000/douyin-live-recorder:latest`
   - 新: `douyin-live-recorder:latest`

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
