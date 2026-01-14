# DouyinLiveRecorder 更新指南

本文档说明如何安全地更新 DouyinLiveRecorder 到最新版本，同时保留所有配置和直播间列表。

## 🔄 更新流程

### 方法一：使用更新脚本（推荐）⭐

**适用场景**：已通过 `deploy.sh` 部署的生产环境

1. **进入项目目录**
```bash
cd /path/to/projects/DouyinLiveRecorder
```

2. **拉取最新代码**
```bash
git pull
```

3. **运行更新脚本**
```bash
sudo bash update.sh
```

**脚本会自动完成：**
- ✅ 备份现有配置到 `/opt/docker/backups/douyin-live-recorder/日期时间/`
- ✅ 停止现有服务
- ✅ 更新 docker-compose 配置
- ✅ 构建新版本镜像
- ✅ 重新创建并启动容器
- ✅ 验证服务状态

**更新时间**：约 2-5 分钟

---

### 方法二：手动更新

**适用场景**：需要更精细的控制或调试问题

1. **备份配置**
```bash
sudo mkdir -p /opt/docker/backups/douyin-live-recorder/$(date +%Y%m%d)
sudo cp /opt/docker/config/douyin-live-recorder/*.ini \
   /opt/docker/backups/douyin-live-recorder/$(date +%Y%m%d)/
```

2. **拉取最新代码**
```bash
cd /path/to/projects/DouyinLiveRecorder
git pull
```

3. **停止服务**
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml stop
```

4. **构建新镜像**
```bash
docker build -t douyin-live-recorder:latest .
```

5. **重新创建容器**
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml up -d --force-recreate
```

6. **验证服务**
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml ps
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml logs --tail=50
```

---

## 📋 更新检查清单

### 更新前检查

- [ ] 确认服务正在运行：`docker ps | grep douyin-live-recorder`
- [ ] 记录当前监控的直播间数量（通过 Web 控制台）
- [ ] 确认磁盘空间充足：`df -h /opt/docker`
- [ ] 检查最新提交：`git log --oneline -5`

### 更新后验证

- [ ] 容器状态正常：`docker ps | grep douyin-live-recorder`
- [ ] Web 控制台可访问：http://localhost:8721
- [ ] 直播间列表完整（与更新前一致）
- [ ] 配置文件正确（WebDAV、推送等）
- [ ] 日志无严重错误：查看最近日志

---

## 🆕 更新内容说明

### v4.0.8 (2026-01-14)

本次更新包含以下新功能：

#### Web 控制台功能增强
- ✨ **批量删除**：支持选择多个直播间一键批量删除
- ✨ **暂停/恢复**：一键暂停或恢复主播监控，无需删除配置
- ✨ **编辑信息**：可修改主播昵称和录制画质
- ✨ **批量操作模式**：全选/取消全选，显示选中数量

#### 部署优化
- 🚀 新增安全更新脚本 `update.sh`
- 🚀 优化 Docker 部署流程
- 🚀 添加配置文件自动备份

#### API 新增
- `POST /api/rooms/toggle` - 暂停/恢复监控
- `POST /api/rooms/update` - 更新主播信息
- `DELETE /api/rooms/batch` - 批量删除

查看完整更新日志：
```bash
git log --oneline origin/main
```

---

## ⚠️ 注意事项

### 重要警告

**❌ 不要使用 `deploy.sh` 更新现有服务！**

`deploy.sh` 是首次部署脚本，会：
- 覆盖你的配置文件
- 清空你添加的所有直播间
- 重置 WebDAV、推送等设置

### 配置文件保护

更新时以下文件会被保留：
- ✅ `/opt/docker/config/douyin-live-recorder/config.ini`
- ✅ `/opt/docker/config/douyin-live-recorder/URL_config.ini`
- ✅ `/opt/docker/data/douyin-live-recorder/downloads/` (所有录制的视频)

### 回滚到旧版本

如果更新后遇到问题，可以回滚：

```bash
# 1. 恢复配置文件
sudo cp /opt/docker/backups/douyin-live-recorder/最新备份/*.ini \
   /opt/docker/config/douyin-live-recorder/

# 2. 切换到旧版本代码
cd /path/to/projects/DouyinLiveRecorder
git checkout 提交哈希

# 3. 重新构建并启动
docker build -t douyin-live-recorder:latest .
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml up -d --force-recreate
```

---

## 🔍 故障排查

### 问题1：更新后 Web 控制台打不开

**检查服务状态：**
```bash
docker ps | grep douyin-live-recorder
```

**查看日志：**
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml logs --tail=100
```

**重启服务：**
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml restart
```

### 问题2：直播间列表丢失

**原因**：可能误用了 `deploy.sh`

**解决**：恢复备份
```bash
sudo ls -la /opt/docker/backups/douyin-live-recorder/
sudo cp /opt/docker/backups/douyin-live-recorder/最新备份/URL_config.ini \
   /opt/docker/config/douyin-live-recorder/
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml restart
```

### 问题3：新功能无法使用

**清除浏览器缓存：**
- Chrome: `Ctrl + Shift + R` (强制刷新)
- Firefox: `Ctrl + F5`

**检查镜像版本：**
```bash
docker images | grep douyin-live-recorder
```

如果创建时间不是今天，重新构建：
```bash
cd /path/to/projects/DouyinLiveRecorder
docker build -t douyin-live-recorder:latest . --no-cache
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml up -d --force-recreate
```

---

## 📊 更新日志查看

### 查看本地与远程的差异
```bash
cd /path/to/projects/DouyinLiveRecorder
git fetch
git log HEAD..origin/main --oneline
```

### 查看文件变更
```bash
git diff HEAD..origin/main
```

### 查看特定文件的更新
```bash
git log --oneline -- dashboard/index.html
git log --oneline -- src/dashboard.py
```

---

## 🆘 获取帮助

如果更新过程中遇到问题：

1. **查看详细日志**
```bash
docker compose -f /opt/docker/compose/douyin-live-recorder/docker-compose.yml logs -f
```

2. **检查备份位置**
```bash
ls -la /opt/docker/backups/douyin-live-recorder/
```

3. **提交 Issue**
- 项目地址: https://github.com/yuesh1/DouyinLiveRecorder
- 附上错误日志和环境信息

---

## 🎯 快速更新（一键命令）

如果你信任更新脚本，可以一键完成：

```bash
cd /path/to/projects/DouyinLiveRecorder && \
git pull && \
sudo bash update.sh
```

**预计时间**：2-5 分钟

---

## ✅ 更新完成检查

更新完成后，访问 Web 控制台验证新功能：

1. 打开：http://localhost:8721
2. 检查监控列表是否完整
3. 测试新功能：
   - 点击"批量操作"按钮
   - 点击"编辑"按钮修改主播信息
   - 点击"暂停"按钮测试暂停功能

**所有功能正常** = 更新成功！🎉
