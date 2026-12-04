# 更新日志

本项目版本号以 `app/__init__.py` 的 `__version__` 为单一来源，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [0.3.2] - 2026-12-04

### 修复
- **兼容透明代理 Fake-IP 网段**：`validate_source_url()` 对公网域名经 DNS 解析返回的 `198.18.0.0/15`（OpenClash / Mihomo Fake-IP 池）放行，修复 `json`/`url` 订阅源在透明代理环境下被 SSRF 误杀的问题；字面量 IP 及回环、链路本地、RFC 1918 私网仍严格拦截。
- **修复预发布版本阶段比较错误**：`parse_version()` 按 `dev < alpha < beta < pre < rc < 正式版` 区分权重，修复 `4.0.0-beta6` 升级到 `4.0.0-rc` 被误判为无需更新的问题。
- **修复 `resume_transfers()` 陈旧快照竞态**：持锁后重新读取最新 `transfer` 状态，避免覆盖已终结的 `done`/`failed` 任务。

---

## [0.3.1] - 2026-12-03

### 新增
- **应用更新事件持久化**：订阅/自动更新在定时发现新版本（`update.available`，按源+版本去重）、更新安装成功（`update.succeeded`）及下载/安装失败（`update.failed`）时均写入 SQLite `events` 表，并在系统页「近期事件」完整展示。

### 优化
- **近期事件中文化与历史补全**：
  - 装包事件写入原始文件名、应用名、包名与版本号；
  - `GET /api/events/history` 自动关联 `jobs` 表与 `apps` 缓存，为历史遗留的 `job.done`/`job.failed` 事件补齐 APK 文件名与应用名；
  - 前端「近期事件」改为全中文语义化明细展示（如 `任务 #5 · 安装 APK · xxx.apk`、`自动更新 · SmartTube · 已更新至 32.80`），替代原始英文 `id=5 · kind=install`。

---

## [0.3.0] - 2026-12-03

### 新增
- **配置快照与选择性回滚**（`uid=2000` 权限内）：支持采集、对比、导出及按项恢复默认桌面、第三方应用启停清单、白名单系统设置、关键 `appops` 与更新订阅源（`GET/POST/DELETE /api/snapshots`、`diff`、`restore`），并在系统页提供完整 UI。
- **遥控器增强**：
  - 点截图模拟触摸（`POST /api/tap`，响应头返回 `X-Device-Width` / `X-Device-Height` 按比例换算坐标）；
  - 一步设音量（`POST /api/volume`，自动读取设备 `dumpsys audio` 的 `Max` 上限动态校验并同步滑块上限）；
  - 方向键/音量/快进快退长按连发、移动端滑动手势板，新增 `tv_input`、`settings`、`rewind`、`fast_forward` 按键；
  - 自动探测 `com.android.adbkeyboard`，已安装时 `/api/text` 支持中文/UTF-8 广播输入。
- **应用墙增强**：拉取 APK 解析标签时顺带提取 ≤ 96×96 PNG 图标缓存至 `/data/icons/`（`GET /api/apps/{package}/icon`，卸载同步清理），展示应用版本号、停用状态，新增实时搜索过滤框与「强行停止」（`POST /api/apps/{package}/force-stop`）。
- **运维与告警闭环**：
  - `/api/diagnose` 新增宿主 Arcadia 端口探活（`TVAGENT_ARCADIA_ADDR`，默认 `127.0.0.1:5678`）及系统安装器异常禁用检测；
  - 新增 `POST /api/repair/verifier` 一键恢复遗留禁用的系统安装器，并在设备上线时自动巡检；
  - 新增可选 Webhook 通知（`TVAGENT_WEBHOOK_URL`），覆盖安装器未恢复严重告警、更新结果/新版本通知与连接修复失败；
  - 为常见 `INSTALL_FAILED_*` 安装失败码提供中文原因解释与排查建议。
- **前端补齐已有后端能力**：
  - 系统页新增归档日志检索（`GET /api/logs`）、权限预设与默认桌面设置（`GET /api/presets`、`POST /api/preset/{name}`、`POST /api/home`）、近期事件时间线（`GET /api/events/history`）；
  - 更新页支持行内开关与编辑订阅源（`PATCH /api/sources/{id}`），添加表单补齐 `include_prerelease` 与 `version_regex`；
  - 遥控页新增显式待机按钮与电源键二次防误触确认，补充视频推送上屏入口（`POST /api/push`）；
  - 应用墙新增「刷新缓存」按钮（`POST /api/apps/refresh?force=1`）。

### 优化
- **ADB 锁粒度拆分**：纯本地只读查询（`get-state`、`devices`、`version`）绕过设备串行锁，避免长耗时装包或 `adb pull` 阻塞在线探针与诊断。
- **订阅更新异步化与网络优化**：`POST /api/sources/{id}/install` 与离线预下载改为后台异步任务立即返回状态；复用 `httpx.AsyncClient` 连接池，支持可选 `TVAGENT_HTTP_PROXY` 与 `TVAGENT_GITHUB_MIRROR`。
- **SSE 驱动收敛轮询**：`/api/events` 扩展推送 `job.updated` 与 `transfer.updated`，前端大幅降低轮询频率；`LogcatPump` 与队列 worker 订阅 `device.online` 上线即时唤醒；`Repairer.repair()` 增加防并发锁并在完成后主动刷新探针。
- **存储与日志优化**：SQLite `_write()` 合并为单次原子事务并新增定期裁剪过旧 `events` / 已终结 `jobs`；`LogcatPump` 改为缓冲定时 flush，同秒复用文件按实际大小计数，`_prune()` 跳过当前写入文件；任务安装复用首轮 `aapt` 解析结果提取图标，避免重复启动 `aapt`。
- **工程化与发布流程**：统一 `app/__init__.py` 单一版本号并自动注入首页静态资源 `?v=`；`scripts/ship.ps1` 打包排除 `__pycache__`/`*.pyc`、自动仅保留最近 3 个 `tvagent:rollback-*` 镜像并纳入容器内单测门禁；`scripts/verify.sh` 增补 `/`、`/api/sources`、`/api/diagnose`、`/api/jobs` 冒烟检查。

### 安全与修复
- **时区与定时待机持久化**：镜像安装 `tzdata` 并默认设置 `TZ=Asia/Shanghai`，修复定时待机、logcat 归档命名和限流提示偏移 UTC 的问题；SQLite 新增 `kv` 表持久化 `sleep_at` 与 `sleep_last_day`，重启不丢失。
- **修复 `/api/push` 任意本地文件读取漏洞**：本地视频源严格限制在 `/data/media` 与 `/data/uploads` 内并通过 `resolve(strict=True)` 拦截路径穿越与符号链接。
- **SSRF 全链路防护**：`json`/`url` 订阅源校验合法包名与 `http(s)` 协议，默认拦截回环/链路本地/私网地址（支持 `TVAGENT_ALLOW_PRIVATE_SOURCES` 开关）；关闭自动重定向并逐跳校验 `Location`（上限 5 跳，跨源剥离 `Authorization`），封堵 302 重定向绕过。
- **上传与 Shell 安全加固**：`POST /api/install` 增加 `TVAGENT_MAX_UPLOAD_MB`（默认 512 MB）流式上限、累积 4 字节校验 ZIP 魔数 `PK\x03\x04` 并走异步线程写盘；`AdbClient.check()` 支持按 `;`/`&&`/`||`/`|`/`()`/反引号/换行切分并剥离路径前缀；`pm path` 补齐 `quote_arg`。
- **修复更新缓存与状态机缺陷**：下载 `.part` 绑定 `(url, version)` 指纹与 `If-Range`，`aapt` 解析失败立即清理坏包防续传死循环；修复后台交付与 `resume_transfers()` 的并发重复下载竞态；修复 `LogcatPump` 订阅队列满丢失 `device.online` 的问题；修复 Webhook 瞬时失败即记录 `dedupe_key` 导致永久吞告警的问题。
- **前端与发布脚本修复**：普通请求改用 `Authorization: Bearer` 鉴权，收到 `401` 自动清缓存弹出认证门；修复应用停用后无法在 UI 重新启用的问题；修复订阅源编辑表单保存后不收起及后台刷新冲掉输入的问题；修复 `/api/diagnose` 与后台探针 5 秒窗口竞态误报；修复 `ship.ps1` 清理容器 `/tmp/tests` 的非 root 权限报错。

### 测试
- 自动化单测由 20 项扩充至 **46 项**（`tests/test_core.py`、`tests/test_phase1.py`、`tests/test_phase2.py`、`tests/test_regression.py`），覆盖旧库幂等迁移、命令安全、302 SSRF 拦截、上传校验、`Deployer` 异常恢复、`Updater` 异步状态机、配置快照、音量上限、Webhook 重试及 FastAPI 鉴权与异常映射。

---

## [0.2.0] - 2026-12-03

### 初始入库基线
- 单台 Android TV（TCL Smart TV Pro / Android 14 / 无 root）的 ADB HTTP 网关与移动端单页 Web 遥控器。
- 复用宿主机 `127.0.0.1:5037` adb server（`network_mode: host`），命令白名单 + 全局串行锁 + 在线双信号探测 + SSE 状态广播。
- 支持批量状态快照、按需 JPEG/PNG 截图、按键/ASCII 文字/启动应用、第三方应用墙与标签缓存、自动绕过 TCL 签名校验的异步队列装包、logcat 按配额轮转归档与实时查看、连接三层诊断与宿主机 `tv_connect.sh` 一键修复、GitHub/JSON/直链更新订阅、视频推送上屏与定时待机。
