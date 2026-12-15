# 按 IP 优先的录播目录结构与跨平台归并实现记录

> Implemented 2026-12-15.

**What:** 将默认录制与 WebDAV 分发目录由 `<平台>/<主播>/` 调整为按 IP 优先的 `<IP>/<平台>/`（核心四平台简名为 `抖音` / `快手` / `小红书` / `视频号`，按需创建），并支持在 `URL_config.ini` 与 Web 控制台为直播间配置可选的「所属 IP」字段以归并跨平台账号与同平台大小号。

**Why:** 业务侧需要直接以 `<IP>` 文件夹为单位在 NAS / 网盘中对团队或客户分发，避免同一 IP 的录播散落在多个平台目录下重复配置共享权限。

**Key files:**
- `src/storage_layout.py` — 平台子目录规范映射、`URL_config.ini` 可选 `IP:` 字段解析与格式化、`ip_first` / `platform_first` 路径构建、以及同时兼容新旧两种目录结构的相对路径解析。
- `main.py` — 接入 `保存目录结构(ip优先/平台优先)` 配置（默认 `ip优先`）、`URL_config.ini` 四元组解析、`room_metadata_by_url` 热同步（编辑 IP/主播名 3 秒内对运行中线程生效，无需重启）与 IP 优先目录生成；WebDAV 按相对路径自动上传到 `<远程目录>/<IP>/<平台>/`。
- `src/config_store.py` & `config/config.ini` — 新增 `保存目录结构(ip优先/平台优先) = ip优先` 配置项，并在基础设置 API 中支持 `folder_layout` 与 `folder_by_time` 热编辑。
- `src/dashboard.py` & `dashboard/{index.html,app.js,styles.css}` — 直播间新增/编辑/批量导入支持「所属 IP」与实时归档路径预览、支持按 IP/平台/平铺分组视图、录播库与统计接口兼容解析新旧目录并按 IP 跨平台聚合。
- `src/nas_archive.py` & `src/nas_recording.py` — 预留 `layout="ip_first"` 与 `ip` 参数支持，默认保持现有 NAS 模式 `platform_first` 兼容不变。
- `tests/test_ip_storage_layout.py` — 单元测试与 Dashboard API 集成测试。

**Decisions:**
- **按需创建平台子目录**：不预建空目录，录到对应平台时再创建 `<IP>/抖音`、`<IP>/快手`、`<IP>/小红书`、`<IP>/视频号`。
- **同平台大小号保留原文件名**：同一 IP 下的多个账号（如 `罗天行` 与 `罗天行-给个面子`）进入同一 `<IP>/抖音/` 目录，但文件名仍保留各自主播名（`罗天行-给个面子_YYYY-MM-DD_...mp4`），避免混淆与冲突。
- **日期子目录沿用原开关**：标准模式受 `保存文件夹是否以时间区分` 控制（支持在网页热改），NAS 归档模式保留 `YYYY-MM-DD` 层。
- **向后兼容**：现有旧格式 `URL_config.ini` 无需修改即可生效（未写 `IP:` 时自动用主播名作为 IP 目录名）；录播库自动识别历史上已存在的 `<平台>/<主播>/` 旧文件。
