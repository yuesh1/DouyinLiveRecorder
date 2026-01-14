#!/bin/bash

# DouyinLiveRecorder 更新脚本
# 安全地更新服务到最新版本，保留配置文件

set -e

SERVICE_NAME="douyin-live-recorder"
BASE_DIR="/opt/docker"
COMPOSE_DIR="${BASE_DIR}/compose/${SERVICE_NAME}"
CONFIG_DIR="${BASE_DIR}/config/${SERVICE_NAME}"
BACKUP_DIR="${BASE_DIR}/backups/${SERVICE_NAME}/$(date +%Y%m%d_%H%M%S)"

echo "================================"
echo "DouyinLiveRecorder 更新脚本"
echo "================================"
echo ""

# 检查是否以 root 或 sudo 权限运行
if [ "$EUID" -ne 0 ]; then
    echo "错误: 请使用 sudo 运行此脚本"
    echo "用法: sudo bash update.sh"
    exit 1
fi

echo "📋 更新前检查..."

# 检查服务是否存在
if ! docker ps -a --filter "name=${SERVICE_NAME}" --format "{{.Names}}" | grep -q "${SERVICE_NAME}"; then
    echo "❌ 错误: 服务不存在，请使用 deploy.sh 进行首次部署"
    exit 1
fi

echo "✓ 服务已存在"
echo ""

# 备份配置文件
echo "1. 备份现有配置..."
mkdir -p "${BACKUP_DIR}"

if [ -f "${CONFIG_DIR}/config.ini" ]; then
    cp "${CONFIG_DIR}/config.ini" "${BACKUP_DIR}/"
    echo "✓ 已备份 config.ini"
fi

if [ -f "${CONFIG_DIR}/URL_config.ini" ]; then
    cp "${CONFIG_DIR}/URL_config.ini" "${BACKUP_DIR}/"
    echo "✓ 已备份 URL_config.ini"
fi

echo "✓ 配置文件已备份到: ${BACKUP_DIR}"
echo ""

# 停止服务
echo "2. 停止现有服务..."
cd "${COMPOSE_DIR}"
docker compose stop
echo "✓ 服务已停止"
echo ""

# 返回项目目录
cd -

# 更新 docker-compose 文件（如果有变化）
echo "3. 更新 docker-compose 配置..."
if [ -f "docker-compose.production.yml" ]; then
    cp docker-compose.production.yml "${COMPOSE_DIR}/docker-compose.yml"
    echo "✓ 已更新 docker-compose.yml"
else
    echo "⚠ 警告: docker-compose.production.yml 不存在，跳过"
fi
echo ""

# 构建新镜像
echo "4. 构建新版本镜像..."
docker build -t ${SERVICE_NAME}:latest .
echo "✓ 镜像构建完成"
echo ""

# 重新创建并启动容器
echo "5. 启动更新后的服务..."
cd "${COMPOSE_DIR}"
docker compose up -d --force-recreate
echo "✓ 服务启动完成"
echo ""

# 等待服务启动
echo "6. 等待服务就绪..."
sleep 5

# 检查服务状态
if docker ps --filter "name=${SERVICE_NAME}" --format "{{.Status}}" | grep -q "Up"; then
    echo "✓ 服务运行正常"
else
    echo "❌ 警告: 服务可能启动失败，请检查日志"
    docker compose logs --tail=50
    exit 1
fi

echo ""
echo "================================"
echo "✅ 更新完成！"
echo "================================"
echo ""
echo "更新信息:"
echo "  - 服务名称: ${SERVICE_NAME}"
echo "  - Web 控制台: http://localhost:8721"
echo "  - 配置备份: ${BACKUP_DIR}"
echo ""
echo "常用命令:"
echo "  查看日志: docker compose -f ${COMPOSE_DIR}/docker-compose.yml logs -f"
echo "  查看状态: docker compose -f ${COMPOSE_DIR}/docker-compose.yml ps"
echo "  重启服务: docker compose -f ${COMPOSE_DIR}/docker-compose.yml restart"
echo ""
echo "如果遇到问题，可以恢复备份:"
echo "  cp ${BACKUP_DIR}/*.ini ${CONFIG_DIR}/"
echo "  docker compose -f ${COMPOSE_DIR}/docker-compose.yml restart"
echo ""
