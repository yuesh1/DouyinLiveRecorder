#!/bin/bash

# DouyinLiveRecorder 部署脚本
# 按照 /opt/docker/DEPLOYMENT_GUIDE.md 规范进行部署

set -e

SERVICE_NAME="douyin-live-recorder"
BASE_DIR="/opt/docker"
COMPOSE_DIR="${BASE_DIR}/compose/${SERVICE_NAME}"
CONFIG_DIR="${BASE_DIR}/config/${SERVICE_NAME}"
DATA_DIR="${BASE_DIR}/data/${SERVICE_NAME}"
LOGS_DIR="${BASE_DIR}/logs/${SERVICE_NAME}"

echo "================================"
echo "DouyinLiveRecorder 部署脚本"
echo "================================"
echo ""

# 检查是否以 root 或 sudo 权限运行
if [ "$EUID" -ne 0 ]; then
    echo "错误: 请使用 sudo 运行此脚本"
    echo "用法: sudo bash deploy.sh"
    exit 1
fi

echo "1. 创建目录结构..."
mkdir -p "${COMPOSE_DIR}"
mkdir -p "${CONFIG_DIR}"
mkdir -p "${DATA_DIR}/downloads"
mkdir -p "${DATA_DIR}/backup_config"
mkdir -p "${LOGS_DIR}"

echo "✓ 目录创建完成"
echo ""

echo "2. 复制配置文件..."
if [ -f "config/config.ini" ]; then
    cp config/config.ini "${CONFIG_DIR}/"
    echo "✓ 已复制 config.ini"
else
    echo "⚠ 警告: config/config.ini 不存在"
fi

if [ -f "config/URL_config.ini" ]; then
    cp config/URL_config.ini "${CONFIG_DIR}/"
    echo "✓ 已复制 URL_config.ini"
else
    echo "⚠ 警告: config/URL_config.ini 不存在"
fi
echo ""

echo "3. 复制 docker-compose 文件..."
cp docker-compose.production.yml "${COMPOSE_DIR}/docker-compose.yml"
echo "✓ 已复制 docker-compose.yml"
echo ""

echo "4. 检查 home-lan 网络..."
if ! docker network inspect home-lan >/dev/null 2>&1; then
    echo "⚠ home-lan 网络不存在，正在创建..."
    docker network create home-lan
    echo "✓ home-lan 网络创建完成"
else
    echo "✓ home-lan 网络已存在"
fi
echo ""

echo "5. 构建 Docker 镜像..."
docker build -t ${SERVICE_NAME}:latest .
echo "✓ 镜像构建完成"
echo ""

echo "6. 启动服务..."
cd "${COMPOSE_DIR}"
docker compose up -d
echo "✓ 服务启动完成"
echo ""

echo "================================"
echo "部署完成！"
echo "================================"
echo ""
echo "服务信息:"
echo "  - 容器名称: ${SERVICE_NAME}"
echo "  - Web 控制台: http://localhost:8721"
echo "  - 配置目录: ${CONFIG_DIR}"
echo "  - 数据目录: ${DATA_DIR}"
echo "  - 日志目录: ${LOGS_DIR}"
echo "  - Compose 目录: ${COMPOSE_DIR}"
echo ""
echo "常用命令:"
echo "  查看日志: docker compose -f ${COMPOSE_DIR}/docker-compose.yml logs -f"
echo "  停止服务: docker compose -f ${COMPOSE_DIR}/docker-compose.yml stop"
echo "  启动服务: docker compose -f ${COMPOSE_DIR}/docker-compose.yml start"
echo "  重启服务: docker compose -f ${COMPOSE_DIR}/docker-compose.yml restart"
echo "  查看状态: docker compose -f ${COMPOSE_DIR}/docker-compose.yml ps"
echo ""
echo "配置文件位置:"
echo "  - ${CONFIG_DIR}/config.ini"
echo "  - ${CONFIG_DIR}/URL_config.ini"
echo ""
echo "下载的视频保存在: ${DATA_DIR}/downloads"
echo ""
