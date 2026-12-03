# 接口

基址 `http://192.168.31.19:8666`。

## 认证

`.env` 里 `TVAGENT_API_TOKEN` 为空时不鉴权（仅限内网）。设了之后两种传法都认：

```
Authorization: Bearer <token>
?token=<token>
```

只有 `/healthz` 永远不需要认证，供 Docker healthcheck 使用。

## 状态类

### `GET /api/health`

```json
{
  "ok": true,
  "adb_server": true,
  "device": { "online": true, "adb_state": "device", "reason": "tcp open", ... },
  "version": "0.3.1"
}
```

### `GET /api/status`

在线时返回完整快照，离线时只返回 `{"online": false, "reason": "..."}`，**不报错**——调用方按 `online` 字段判断，不用处理异常。

同一连接上的并发请求共用一次 ADB 采样。成功结果复用 1 秒，`sampled_at` 表示实际采样时间。电视重新上线后会重新采样。

```json
{
  "online": true,
  "package": "com.hgtv.star",
  "activity": "com.hgtv.star/com.hgtv.star.tv.MainActivity",
  "screen": "on",
  "volume": 6,
  "volume_max": 100,
  "muted": false,
  "brightness": 255,
  "storage_used_pct": 12,
  "cpu_temp_c": 37.0,
  "uptime_s": 251980,
  "tv_inputs": ["HW2"],
  "sampled_at": 1762598400.12
}
```

可能为 `null` 的字段：`volume`、`volume_max`、`brightness`、`storage_used_pct`、`cpu_temp_c`、`tv_inputs`。取不到就是 `null`，不要当 0 处理。

`volume` 取的是 `streamVolume`，不是 `Current:` 后面那个数字——后者开头是设备 id，不是用户看到的音量。

`tv_inputs` 是**已连接的通路列表**，不是"当前正在看的输入源"。应用在前台时也可能有多路 connected，所以只能当清单用。

### `GET /api/screenshot?width=1280&raw=0&fresh=0`

默认返回 `image/jpeg`，缩放到 1280 宽。

- `width`：目标宽度，0 表示不缩放，上限 3840
- `raw=1`：返回未处理的 PNG
- `fresh=1`：**跳过缓存并清空缓存**，保证这张一定是本次请求时抓的
- 响应头附带 `X-Device-Width` / `X-Device-Height`（原图分辨率），供前端触摸换算坐标

**为什么默认不走 PNG**：`screencap -p` 要在设备端把 1920×1080 编码成 PNG，实测 2.7–2.9 秒；改成传 raw RGBA（8.3 MB）+ 服务端编码，全程约 1.1 秒。

缓存策略（实测）：

| 请求 | 第一次 | 第二次 |
|---|---|---|
| `?fresh=1` | 1136 ms | 1080 ms（重新抓） |
| 不带 fresh | 1796 ms | 415 ms（3 秒内复用） |

Web UI 默认**不自动刷新**，点按钮才抓一次，并且总是带 `fresh=1`。所以页面上看到的每一张都是点击那一刻的画面，不会拿到上一次的残留。

### `GET /api/apps`

只列第三方应用（`pm list packages -3`），并结合 `pm list packages -3 -d` 标出停用状态，按 label 排序。

```json
{
  "apps": [
    { "package": "app.orchard.tv", "label": "Aerial", "version": "1.2.3", "disabled": false, "icon": true },
    { "package": "com.hunantv.market", "label": "芒果TV", "version": "5.0.1", "disabled": false, "icon": true }
  ],
  "total": 19,
  "missing_labels": 0
}
```

### `GET /api/apps/{package}/icon`

返回已缓存的 ≤ 96×96 PNG 图标（`image/png`），未缓存时返回 404。拉取 APK 解析标签时顺带提取，卸载同步清理。

`label` 可能是 `null`——首次启动时后台正在逐个 pull APK 解析，此时客户端应回退显示包名，并在几秒后重新拉取。`missing_labels` 就是还有多少个没解析出来。

**为什么不能只靠 adb**：`dumpsys package` 只给出 `labelRes`（资源 id），不给解析后的字符串。要拿到真实名称只能读 APK 里的 `resources.arsc`，所以流程是 `pm path` → `adb pull` → `aapt dump badging`。局域网下 47 MB/s，单个应用约 0.6 秒，结果写进 SQLite，同一版本只做一次。

### `POST /api/apps/refresh?force=0`

重新解析标签。默认只补缺失的；`force=1` 全部重来。同步执行，首次约 20–40 秒。

### `GET /api/logs?needle=&package=&limit=`

从归档文件里检索，最新文件优先。`limit` 上限 2000。

```json
{ "count": 2, "lines": ["06-12 20:31:02.123  1234  5678 I ActivityManager: ..."] }
```

### `GET /api/logs/tail?lines=200`

读设备当前的 logcat 缓冲区（`logcat -d -t N`），不读磁盘归档。归档每 32 MB 才轮转，刚发生的问题可能还没落盘，这个接口就是补这个窗口。`lines` 上限 2000，过滤级别与 `TVAGENT_LOGCAT_FILTER` 一致。

### `GET /api/events/history?limit=50`

读取持久化在 SQLite `events` 表中的近期事件（上下线、装包结果、应用自动/订阅更新发现与成败、定时待机、配置快照、安装器告警等），`limit` 上限 200。对历史遗留的 `job.done`/`job.failed` 事件会自动关联 `jobs` 表补齐文件名，对带包名的事件自动补齐缓存应用名。

```json
{
  "events": [
    {"id": 12, "ts": 1762598400.1, "kind": "device.online", "payload": {"reason": "tcp open", "adb_state": "device"}}
  ],
  "count": 1
}
```

### `GET /api/events`

SSE。事件类型：`hello`、`device.online`、`device.offline`、`job.updated`、`transfer.updated`。15 秒无事件发一次注释帧保活。

```
data: {"kind":"device.online","ts":1762598400.1,"state":{...}}
data: {"kind":"job.updated","ts":1762598401.2,"job_id":12,"status":"running"}
data: {"kind":"transfer.updated","ts":1762598402.3,"source_id":1,"delivery":{"state":"downloading","version":"32.80s"}}

: keepalive
```

## 控制类

| 方法 | 路径 | 请求体 | 说明 |
|---|---|---|---|
| POST | `/api/key/{name}` | — | 见下表 |
| POST | `/api/tap` | `{"x": 960, "y": 540}` | 模拟触摸（0..7680, 0..4320） |
| POST | `/api/volume` | `{"level": 15, "stream": 3}` | 一步设音量（按设备 `dumpsys audio` 的 `Max` 上限动态校验，取不到回退 100，默认媒体音量 stream 3） |
| POST | `/api/text` | `{"value":"abc"}` | ASCII 走 `input text`；装有 `com.android.adbkeyboard` 时支持 UTF-8/中文广播 |
| POST | `/api/launch` | `{"package":"app.orchard.tv"}` | 走 monkey LAUNCHER |
| POST | `/api/screen` | `{"on":true}` | WAKEUP / SLEEP，不是 power 切换 |

按键名：`home` `back` `up` `down` `left` `right` `ok` `enter` `vol_up` `vol_down` `mute` `play_pause` `menu` `power` `tv_input` `settings` `rewind` `fast_forward`。

## 应用管理

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/apps/{package}/uninstall` | `pm uninstall`，成功同时清掉 label 与 icon 缓存 |
| POST | `/api/apps/{package}/enable?enabled=false` | 缺省启用；`enabled=false` 是 `pm disable-user --user 0` |
| POST | `/api/apps/{package}/clear` | `pm clear`，清掉应用数据 |
| POST | `/api/apps/{package}/force-stop` | `am force-stop`，强行停止第三方应用 |

四者都只接受 `pm list packages -3` 里存在的包——操作或禁用系统包可能把桌面或设置一起弄没，且没有 adb 就救不回来，所以直接拒绝。

返回 `{"package": "...", "ok": true, "output": "Success"}`；`ok` 为 false 时 `output` 是设备原话。

## 部署类

### `POST /api/install`

`multipart/form-data`，字段名 `file`，必须是 `.apk`（校验 ZIP 魔数 `PK\x03\x04`，大小上限由 `TVAGENT_MAX_UPLOAD_MB` 控制，默认 512 MB，超限返回 413）。

上传完成后立即返回，安装交给后台任务执行（`adb install` 要 10–30 秒，电视也可能中途待机）：

- `?queue=true`：离线时落队列，电视上线后自动执行
- 不带 `queue` 且离线：503，并删除上传文件

```json
{"queued": true, "job_id": 12, "size": 2910208, "online": true, "reason": "tcp open"}
```

轮询 `GET /api/jobs` 看结果：`running` → `done` / `failed`。失败时 `error` 是安装器的原始拒绝原因；`warning` 表示应用装上了，但 TCL 安装器没能恢复（补救：`adb shell pm enable com.android.packageinstaller`）。

队列里的安装同样走「停用 TCL 校验器 → `install -r -g` → 恢复」，不是裸 `adb install`。

### `POST /api/preset/{name}?package=`

内置预设：`aerial`（Aerial 桌面全套授权）、`launcher`（需要 `package` 参数）。

逐条执行，单条失败不影响后续，返回值里每条都有 `ok`。`Unknown operation` 视为正常——本固件不认 `AUTO_START` 这类 appops。

### `GET /api/presets`

列出所有预设及其命令，便于核对。

### `POST /api/home`

`{"component": "app.orchard.tv/app.orchard.tv.MainActivity"}`

### `POST /api/push`

`{"kind": "video", "src": "http://.../a.mp4"}`

`src` 可以是 http(s) URL，也可以是受控目录（`/data/media` 或 `/data/uploads`，允许传相对于 `/data/media` 的路径）下已存在的本地文件（会先 `push` 到 `/sdcard/Download/tvagent/`）。任意越界本地路径或 `file://` URI 会直接返回 400。

`kind=image|url` 目前返回 **501**：本固件只有框架桩接收方，需要先装展示端 APK。

### `GET /api/jobs?limit=`

离线队列历史，状态 `pending` / `running` / `done` / `failed`。`error` 是失败原因，`warning` 是「装成功但安装器未恢复」。

网页应用页显示最近 50 条排队安装记录，包括任务编号、更新时间和失败原因。记录由 SSE `job.updated` 实时驱动，保留 30 秒低频兜底刷新。

每次上传单独保存，即使文件同名也对应不同任务。队列安装与上传直装走同一条路径：临时停用 TCL 安装器再执行 `adb install -r -g`，装完恢复。裸 `adb install` 会被 TCL 拒绝（`INSTALL_FAILED_VERIFICATION_FAILURE`）。
服务重启后会重新领取中断任务，并先核对包名和 versionCode。相同版本标记完成，
设备版本更高则记录失败。ADB 服务离线或命令超时最多尝试三次，失败原因可在 `error` 查看。

## 连接诊断

### `GET /api/diagnose`

逐层检查，随时可调。当 `TVAGENT_ARCADIA_ADDR` 非空时同时探活宿主 Arcadia 端口；当连接正常时还会检查系统安装器（`VERIFIER_PACKAGES`）是否处于异常禁用状态。

```json
{
  "healthy": false,
  "verdict": "端口通但 adb 状态是 unknown，连接已失效需要重绑",
  "hint": "修复会重新 connect 并尝试切回 5555",
  "can_repair": true,
  "verifier_disabled": [],
  "checks": [
    {"key": "adb_server",  "label": "宿主 adb server", "ok": true,  "detail": "127.0.0.1:5037"},
    {"key": "device_port", "label": "设备端口",        "ok": true,  "detail": "192.168.31.79:5555"},
    {"key": "adb_state",   "label": "adb 连接状态",    "ok": false, "detail": "unknown"}
  ]
}
```

三项按依赖顺序判定：

| server | 端口 | state | 结论 |
|---|---|---|---|
| ✗ | — | — | adb server 没在监听，脚本也无能为力（`can_repair=false`） |
| ✓ | ✗ | — | 电视关机/断网，或 adb 端口已漂移 |
| ✓ | ✓ | ≠ device | 连接失效，重绑即可 |
| ✓ | ✓ | device | 正常 |

### `POST /api/repair`

调用宿主机的 `/opt/tvctl/tv_connect.sh`（SSH，复用 Arcadia 那把密钥），然后重新诊断。

```json
{
  "script_output": "ok 192.168.31.79:5555",
  "error_output": "",
  "fixed": true,
  "diagnosis": { "...": "同 /api/diagnose" }
}
```

`script_output` 是脚本原样输出，可能是 `ok` / `offline` / `no-mdns` / `reconnected` / `switched N -> 5555` / `attach-failed` / `switch-failed`，直接展示给用户即可。

**不自己实现恢复逻辑的原因**：容器里重写一遍 mDNS 发现 + `tcpip` 切换，就等于有两个进程抢着改同一台设备的端口——正是当前架构刻意避免的失败模式。所以这里只做「诊断 + 代跑宿主脚本」，能力边界没有扩大。

`can_repair=false` 时（adb server 挂了）调用会返回 500，因为脚本本身也依赖那个 server。

### `POST /api/repair/verifier`

一键重新启用处于异常禁用状态的系统安装器（`VERIFIER_PACKAGES`），返回恢复结果与最新诊断信息。

```json
{
  "ok": true,
  "restored": ["com.android.packageinstaller"],
  "remaining_disabled": [],
  "results": [{"package": "com.android.packageinstaller", "ok": true, "output": "..."}],
  "diagnosis": { "...": "同 /api/diagnose" }
}
```

## 更新订阅

订阅一个应用的发布源，检查是否有新版本，可选自动安装。

### `GET /api/device`

```json
{
  "online": true,
  "abi": "arm64-v8a",
  "model": "Smart TV Pro",
  "android": "14",
  "abilist": ["arm64-v8a", "armeabi-v7a", "armeabi"],
  "ip": "192.168.31.79",
  "port": 5555
}
```

`abi` 就是选包时的默认依据。UI 拿它显示「留空即按 arm64-v8a 自动挑包」，省得用户去猜该填什么。结果缓存在内存里，加 `?refresh=1` 可重读。

额外的 `probe` 字段是本次进程启动以来的连接统计：

```json
{
  "probe": {
    "online": true,
    "online_seconds": 5400,
    "offline_count": 3,
    "last_offline_at": 1762598400.1,
    "last_change": 1762599000.0,
    "reason": "tcp open"
  }
}
```

计数器只在进程内存里，容器重启即归零——它回答的是「这次部署以来电视掉了几次」，不是历史报表。

### `GET /api/schedule` / `PUT /api/schedule`

```json
{"sleep_at": "23:30"}
```

`PUT` 接受 `{"sleep_at": "HH:MM"}`，空字符串表示关闭。到点只发一次 SLEEP，同一天不重复。配置与当日执行记录持久化在 SQLite `kv` 表中（未设置时回退 `TVAGENT_SLEEP_AT`），容器重启不丢失；电视待机后断 Wi-Fi，**无法远程唤醒**。

### `GET /api/sources`

```json
{
  "sources": [{
    "id": 1,
    "package": "org.smarttube.stable",
    "label": "SmartTube",
    "kind": "github",
    "spec": "yuliskov/SmartTube",
    "asset_pattern": "arm64-v8a",
    "version_regex": "",
    "include_prerelease": false,
    "auto_install": false,
    "installed": "32.71",
    "latest": "32.71s",
    "asset": "SmartTube_stable_32.71_arm64-v8a.apk",
    "checked_at": 1762598400.1,
    "error": null,
    "update_available": false
  }],
  "total": 1,
  "rate_limit": {
    "limited": false,
    "reset_at": null,
    "retry_in_seconds": 0
  }
}
```

`rate_limit` 是 GitHub 的限流状态。`limited=true` 时 `reset_at` 是配额重置的 Unix 时间戳，UI 会据此显示横幅并给「更新」tab 加红点。被限流期间后台 sweep 会整体跳过，不会逐个小时去撞一次墙。

`installed` 读的是缓存（`apps.version_name`），`/check` 才会实时查设备并刷新缓存。

电视离线时这个缓存值**仍然参与比对**——它是最后一次确认的事实，比"什么都不敢判断"有用，只是 UI 会显示「按上次读数」提示。`installed_stale` 就是这个标记：数据未经实时验证，但结论照给。

### `POST /api/sources`

```json
{
  "package": "app.orchard.tv",
  "kind": "github",
  "spec": "pengchujin/aerial-tv",
  "asset_pattern": "standard",
  "auto_install": false
}
```

- `kind=github`：`spec` 是 `owner/repo`，也接受完整链接（`https://github.com/owner/repo/releases` 会被自动裁成 `owner/repo`）
- `kind=json`：`spec` 指向一个自建更新清单，形如 `{"version": "3.3.9", "apk_url": "...", "apk_url_backup": "..."}`。只接受**值以 `.apk` 结尾**的下载字段，所以清单里把落地页放在 `apk_url`、真实文件放 `apk_url_backup` 也能正确取到；仅允许 `http`/`https`，默认拦截回环/链路本地/私网地址（可通过 `TVAGENT_ALLOW_PRIVATE_SOURCES=true` 放开私网）
- `kind=url`：`spec` 是 APK 直链，靠 `version_regex` 从 URL 抠版本；没正则则用 ETag 指纹判断"变没变"；同样受 `http`/`https` 与 SSRF 规则约束
- `asset_pattern`：正则，选 release 里的哪个 APK

`package` 必须满足合法 Android 包名格式。

### `PATCH /api/sources/{id}` / `DELETE /api/sources/{id}`

只传要改的字段。可改 `enabled` 停用某个源。

### `POST /api/sources/check`

全部检查一遍，返回每个源的结果。串行执行，避免 GitHub 限流。

### `POST /api/sources/{id}/check`

```json
{
  "id": 1,
  "package": "org.smarttube.stable",
  "installed": "32.68",
  "latest": "32.71s",
  "asset": "SmartTube_stable_32.71_arm64-v8a.apk",
  "update_available": true,
  "error": null
}
```

检查失败时 `error` 有内容、`update_available` 为 false，不抛 HTTP 错误——因为"某个源挂了"不该让整个检查请求失败。

### `POST /api/sources/{id}/install`

校验并触发后台异步下载与安装，HTTP 立即返回当前 `delivery` 状态（避免反代超时），后续状态通过 SSE `transfer.updated` 推送。

```json
{"ok": true, "queued": true, "source_id": 1, "requested": "32.71s", "delivery": {"state": "downloading", "version": "32.71s", "error": null, "warning": null}}
```

若已是最新版本则立即返回 `{"ok": true, "already_current": true, "installed": "32.71"}`。

宿主机定期检查已启用的订阅，发现更新后在后台按订阅缓存一份 APK 并核对清单包名。
手动订阅等待点击安装，开启自动安装或手动排队的订阅会在电视上线后核对 versionCode 并安装。
已安装相同或更高版本会跳过安装。
`GET /api/sources` 的 `delivery` 包含版本、状态和失败原因，前端通过 SSE 实时更新并保留低频兜底。
任务和缓存可跨容器重启保留；完成、删除或停用订阅后清理缓存。

### 选包的三种情况

| 情况 | 行为 |
|---|---|
| 有 `asset_pattern` | 匹配就选它，优先于一切 |
| release 里只有一个 APK | 直接选 |
| 多个 APK，文件名含设备 ABI（`arm64-v8a` 或 `arm64v8`） | 选 ABI 匹配的 |
| 多个 APK，判断不出来 | **报错并列出候选**，要求填 `asset_pattern` |

最后一条是有意的。Aerial 的 release 里 `aerial-standard.apk` 和 `aerial-guard.apk` 只差 222 字节，靠大小猜不出来，装错变体比不更新更糟。

## 配置快照与回滚

在 `uid=2000` 权限内采集、对比、导出与选择性恢复电视配置（默认桌面、第三方应用启停清单、白名单系统设置、关键 appops 与更新订阅源）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/snapshots` | 列出已保存快照及摘要 |
| POST | `/api/snapshots` | 采集并保存当前配置快照（可选 `{"name": "..."}`） |
| GET | `/api/snapshots/{id}` | 获取单个快照完整 JSON（可用于导出备份） |
| GET | `/api/snapshots/{id}/diff` | 对比快照与当前实时状态差异 |
| POST | `/api/snapshots/{id}/restore` | 请求体 `{"sections": ["home","apps_disabled","settings","appops","sources"]}`，按项选择性回滚 |
| DELETE | `/api/snapshots/{id}` | 删除快照 |

## 错误码

| 码 | 含义 | 来源 |
|---|---|---|
| 400 | 参数不合法，或命令被白名单拒绝 | `ValueError` / `CommandForbidden` |
| 401 | token 不匹配 | `require_token` |
| 404 | 订阅源、快照或图标缓存不存在 | `HTTPException(404)` |
| 413 | 上传的 APK 超过 `TVAGENT_MAX_UPLOAD_MB` 上限 | `POST /api/install` |
| 501 | 该功能需要额外组件（展示端 APK） | `NotImplementedError` |
| 502 | adb 命令执行失败 | `AdbError` |
| 503 | 电视离线 / 宿主 adb server 不可用 | `DeviceOffline` / `AdbServerDown` |
| 504 | 命令超时 | `AdbTimeout` |
