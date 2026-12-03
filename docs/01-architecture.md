# 架构

## 定位

`tvagent` 是 TV 和调用方之间唯一的通道层。它不实现业务场景，只负责把"操作一台可能随时离线的 Android TV"这件事包装成稳定的 HTTP 接口。

```
调用方  Web UI · curl · cron · 其他容器 · 手机浏览器
           │
        tvagent 容器（host 网络，8666）
           │  adb client
        宿主 adb server  127.0.0.1:5037  ← tv_watch.sh 维护
           │  tcp 5555
        电视 adbd
```

## 四个关键决策

### 1. 复用宿主 adb server，而不是容器自带

宿主的 `tv_watch.sh` 已经解决了端口漂移问题：监听 mDNS，一发现新端口就 `tcpip 5555` 切回来。这是套跑了很久、已经稳定的逻辑。

容器如果自带 adb server 自己 `connect`，就等于出现第二个进程独立维护同一台设备的状态。端口一变，两套都要重新适应，两边各自重连、各自失败——把一个已经稳的系统搞成两个都不稳的系统。

所以容器用 `network_mode: host`，直接访问 `127.0.0.1:5037`。代价是容器与宿主的 adb server 强耦合，收益是**重连逻辑一行都不用写**。

这条决策带来一个硬性约束：容器内**禁止**执行 `tcpip`、`kill-server`、`disconnect`。它们会直接破坏 `tv_watch.sh` 的成果。这一条在 `adblink/client.py` 里用白名单强制。

### 2. 命令白名单，不是黑名单

黑名单的问题是你永远不知道漏了什么。这里反过来：只有 `ALLOWED_VERBS` 里的动词能通过，其余一律在 `create_subprocess_exec` 之前就被拒绝。`shell` 是最大的口子，所以额外加了一层 shell 前缀检查（`reboot`、`stop adbd`、`setprop service.adb` 等）。

### 3. 全局串行锁

同一设备的所有 adb 调用走一把 `asyncio.Lock`。原因不是性能，是正确性：

- 并发 adb 命令的 stdout 会交错
- `pm install` 执行期间插进一个 `input keyevent`，可能让设备停在半应用状态

串行化多花几十毫秒，换掉一整类竞态问题。

### 4. 状态快照批量采集

`/api/status` 要拿前台应用、音量、亮度、屏幕状态、存储、温度六项。逐条 `adb shell` 是六次往返，约 1.5 秒；合成一次 shell 脚本、用 `@@MARKER` 分段，约 0.3 秒。

解析在 Python 侧做，缺段返回 `null` 而不是让整体错位。

## 在线判定

两个信号必须同时成立：

| 信号 | 证明什么 | 单独用会怎样 |
|---|---|---|
| TCP connect `192.168.31.79:5555` | 电视此刻可达 | 不知道 adbd 是否还会应答 |
| `adb get-state` == `device` | adb server 有可用 transport | 可能是已经失效的旧连接 |

5 秒轮询一次，状态翻转时通过 SSE 广播 `device.online` / `device.offline`。

## 故障模型

| 故障 | 表现 | 处理 |
|---|---|---|
| 电视关机/待机 | TCP 不通 | 判离线，写操作返回 503，队列任务等待 |
| adbd 换端口 | `get-state` 变成 unknown | 判离线，等 `tv_watch.sh` 切回 5555 后自动恢复 |
| 宿主 adb server 挂 | 5037 连不上 | `AdbServerDown` → 503，不尝试自行拉起 |
| 容器重启 | 全部状态内存丢失 | 队列在 SQLite 里，重启后继续 |
| 命令超时 | 进程不返回 | `killpg` 整个进程组，返回 504 |

## 数据落点

```
/data/state.db          作业队列 + 事件，SQLite WAL
/data/uploads/          上传的 APK
/data/logcat/           logcat 归档，按大小轮转，保留 6 份
```

`data/` 挂到宿主的 `/opt/tvagent/data`，容器重建不丢。

## 队列与安装任务

上传、离线排队、更新订阅最终都落到同一张 `jobs` 表，由单个 worker 串行执行：

- `/api/install` 只负责落盘 + 入队，立刻返回 `job_id`；worker 被 `asyncio.Event` 唤醒，不必等 5 秒轮询
- 执行前读 APK 的包名和 versionCode。重试时（`attempts > 1`）比对设备版本，已装同版或更高版直接收工
- 标签顺带写进 `apps` 表，应用墙不必等下一轮全量解析
- 只有 `pending` / `running` 任务引用的上传文件才保留，其余超过 `upload_ttl_hours` 的每 10 分钟清一次

安装本身必须走 `Deployer.install()`：临时停用 TCL 校验器 → `install -r -g` → `finally` 恢复。`enable` 失败不再只写日志，而是作为 `warning` 落进 `jobs` / `transfers` 并在 UI 上标出——安装器一直停用会让电视自己装不了任何东西。

## 应用管理

`apps` 域只做三件事：卸载、停用/启用、清数据。全部先校验包名，再确认它出现在 `pm list packages -3` 里。系统包一律拒绝：从容器里停用 `com.tcl.cyberui` 之类的包，没有 adb 就恢复不了，这个能力不值得开放。

所有进入 `adb shell` 的用户输入统一走 `adblink/safe.py` 的 `quote_arg` 加白名单校验。设备端是真正的 `sh`，一个没转义的 `;` 就能执行任意命令。

## 应用名的来源

`pm list packages` 只给包名。想显示"芒果TV"而不是 `com.hunantv.market`，没有纯 adb 的路子：`dumpsys package` 里只有 `labelRes=0x7f...`（资源 id），真实字符串在 APK 的 `resources.arsc` 里。

所以流程只能是：

```
pm path <pkg>  →  /data/app/.../base.apk
adb pull       →  /data/tmp/<pkg>.apk     (局域网 47 MB/s，单个约 0.6s)
aapt dump badging  →  application-label-zh-CN:'芒果TV'
写入 SQLite    →  下次直接读缓存
```

代价是首次启动要拉 19 个 APK（约 300 MB，20–40 秒），但只在版本变化时重做。拉完立刻删除，`/data/tmp` 不驻留。

标签优先级 `zh-CN` → `zh` → 默认，因为部分应用的默认资源只有英文。

## 更新订阅

一个订阅源 = `(包名, 来源类型, 来源标识, 选包规则)`。检查是只读的，安装复用 deploy 域的 `Deployer.install()`——上传、离线队列、更新订阅三条路径都必须是它，裸 `adb install` 会被 TCL 判 `INSTALL_FAILED_VERIFICATION_FAILURE`。

### 版本比较为什么不用 semver

真实 tag 是 `32.71s`、`v1.88`、`1.18.2`——没有一个能过 semver 解析。做法是把所有整数抠出来逐段比较、短的一侧补零：

| 对比 | 结果 | 理由 |
|---|---|---|
| `32.71s` vs `32.68` | 更新 | (32,71) > (32,68) |
| `v1.88` vs `1.88` | 不更新 | 前缀无关 |
| `1.18` vs `1.8` | 更新 | (1,18) > (1,8) |

拿不到数字时（例如 `kind=url` 用 ETag 指纹）退化成"不同即更新"，只能判变化，不能判先后。

### 选包是这里最容易出错的地方

同一份 release 里常有多个 APK：SmartTube 有 arm64/armeabi/universal/x86 四个，Aerial 有 `guard`/`lite`/`standard` 三个，LocalSend 的 ABI 写成 `arm64v8` 而不是 `arm64-v8a`。

选择顺序：显式 `asset_pattern` → 文件名含设备 ABI（两边都做 `-` 归一化）→ universal → **判断不出来就报错**。

最后一步是刻意的。Aerial 的 `standard` 和 `guard` 只差 222 字节，按大小猜不出，按名字猜就是碰运气。装错变体（比如把 guard 版装成主用桌面）比不更新麻烦得多，所以宁可停下来要求填 `asset_pattern`。

### 定时检查

启动 3 分钟后跑第一轮（避开标签解析的 APK 拉取高峰），之后每 `update_check_hours` 小时一次，默认 6 小时。`auto_install=1` 的源检测到新版本会直接装，其余只标记"可更新"，由人在 UI 上点。

### 不做什么

不猜官网。`kind=url` 只处理"给我一个固定直链"的情况，抓 HTML 找下载按钮那套东西对每个站点都要单独写，坏得比修得快。

## 为什么不做的事

- **不做远程开机**：待机时 TCL 断 Wi-Fi，ADB 连不上，WOL 对无线网卡无效。任何"定时开机"的设计都是假的。
- **不做多设备**：一台电视一块固定地址，抽象成多设备只会增加无谓的复杂度。真需要时再加一层 serial 路由。
- **不在容器内起 adb server**：见决策 1。
