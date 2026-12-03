# 运维

## 部署

```powershell
cd D:\code\android\TV\tvagent
.\scripts\ship.ps1                # 打包（排除 __pycache__/*.pyc）→ scp → 解压 → build → up → 容器单测门禁 → 自检
.\scripts\ship.ps1 -NoBuild       # 只同步，不重建
.\scripts\ship.ps1 -SkipTests     # 跳过容器内单测门禁
.\scripts\ship.ps1 -Logs          # up 之后跟一段日志
.\scripts\ship.ps1 -RequireOnline # 要求电视在线并完成真机验证
```

远端目录 `/opt/tvagent`：

```
/opt/tvagent/
├─ app/                同步过来的代码
├─ docs/ scripts/
├─ Dockerfile
├─ docker-compose.yml
├─ .env                首次部署时从 .env.example 复制，之后不覆盖
└─ data/               持久数据（state.db / uploads / logcat）
```

## 自检

```bash
ssh my-debian2 "bash /opt/tvagent/scripts/verify.sh"
ssh my-debian2 "bash /opt/tvagent/scripts/verify.sh --require-online"
```

自检依次检查服务存活、首页 `/`、API 鉴权、ADB 服务、核心读接口（`/api/sources`、`/api/diagnose`、`/api/jobs`）和电视状态。启动时会等待首次设备探测。ADB 服务可用、电视端口关闭时，默认跳过应用列表和实时截图，返回 0。端口已开但 ADB 连接异常时返回失败。电视在线时会检查应用列表和新抓取的截图。自检失败时，`ship.ps1` 会报告非零退出码。需要真机在线验收时使用 `--require-online`。

宿主需要 Bash、curl 和 Python 3。默认检查 `http://127.0.0.1:8666`，并从运行中的 `tvagent` 容器读取 API 令牌。使用其他地址或令牌时，可通过 `BASE` 和 `TVAGENT_API_TOKEN` 环境变量指定。

## 单测

测试依赖容器的运行环境，所以在容器里跑：

```bash
ssh my-debian2 "docker cp /opt/tvagent/tests tvagent:/tmp/tests && \
  docker exec -w /app -e PYTHONPATH=/app tvagent python -m unittest discover -s /tmp/tests"
```

覆盖核心纯函数、SQLite 幂等迁移与裁剪、命令安全与 SSRF（含 302 重定向）、`Deployer` 异常恢复与错误码映射、`Updater` 坏包清理与异步状态机、`LogcatPump`、配置快照回滚、音量上限、Webhook 去重与 FastAPI 鉴权/异常映射。全部使用临时 SQLite 与 Mock `AdbClient`，不依赖真机与外网。

## 首次部署的前置条件

1. 宿主 `/opt/tvctl/platform-tools/adb` 存在（已有）
2. 宿主 adb server 活着：`adb devices` 能看到 `192.168.31.79:5555 device`
3. `tv_watch.sh` 守护任务在跑——**这是整套东西的底座**，tvagent 只是消费者

第 3 条不满足时容器能起来，但所有设备操作都是 503。

## 资源预算

| 项 | 上限 | 实测 |
|---|---|---|
| 内存 | 256 MB（compose `mem_limit`） | 启动后约 40 MB；跑过截图 + logcat 采集中约 95 MB（Pillow 处理 8 MB 原始帧的峰值不会立刻归还） |
| CPU | 0.5 核 | 空闲 <1%，snapshot 时短暂 5% |
| 磁盘 | logcat 归档硬配额 256 MB | 达到配额后自动删最老的，占用恒定 |

宿主只剩 6 GB 可用内存，且 Emby 全库刷新会触发 swap 雪崩。**不要把 `mem_limit` 调高**。

## 日志

```bash
docker logs -f --tail 100 tvagent                                  # 容器标准输出
ssh my-debian2 "tail -f /opt/tvagent/data/logcat/logcat-*.log"     # 电视日志
```

### 为什么默认只收 `*:W`

实测这台电视在各档位下的 logcat 产出：

| 参数 | 速率 | 一天 |
|---|---|---|
| 默认全量 | 30 MB/min | ~44 GB |
| `-b main,system,crash *:I` | 14.7 MB/min | ~21 GB |
| `-b main,system,crash *:W` | 3.2 MB/min | ~4.6 GB |

全量镜像没有意义，磁盘撑不住。默认 `*:W` + 三个 buffer，配合 256 MB 硬配额，重负载时仍有约 1 小时的可检索窗口，足够定位刚发生的问题。

要临时看全量（比如排查某个应用）：

```bash
ssh my-debian2 "cd /opt/tvagent && sed -i 's/^TVAGENT_LOGCAT_FILTER=.*/TVAGENT_LOGCAT_FILTER=*:V/' .env && docker compose up -d --force-recreate"
```

记得改回来，否则一天的日志会吃掉 44 GB。

归档按 32 MB 轮转，目录总量超过 `TVAGENT_LOGCAT_TOTAL_MB` 就从最老的开始删。电视离线时采集自动暂停，上线后续上。

## 运行期配置

| 配置 | 默认 | 说明 |
|---|---|---|
| `TZ` | `Asia/Shanghai` | 容器时区（镜像内置 `tzdata`），影响定时待机、logcat 归档命名与限流提示时间 |
| `TVAGENT_UPLOAD_TTL_HOURS` | 24 | 没有任务引用的上传 APK 保留时长，过期由 worker 清理 |
| `TVAGENT_MAX_UPLOAD_MB` | 512 | `POST /api/install` 单次上传大小上限（MB） |
| `TVAGENT_SLEEP_AT` | 空 | 每天待机时间 `HH:MM`。只能待机，不能远程唤醒 |
| `TVAGENT_HTTP_PROXY` | 空 | 更新检查与 APK 下载使用的可选 HTTP/HTTPS 代理 |
| `TVAGENT_GITHUB_MIRROR` | 空 | 可选 GitHub Release 下载镜像前缀（如 `https://ghfast.top`） |
| `TVAGENT_ALLOW_PRIVATE_SOURCES` | `false` | 是否允许 `json`/`url` 订阅源访问私网地址（回环与链路本地始终拦截） |
| `TVAGENT_ARCADIA_ADDR` | `127.0.0.1:5678` | `/api/diagnose` 探活宿主 Arcadia 端口的地址，留空跳过 |
| `TVAGENT_WEBHOOK_URL` | 空 | 可选 Webhook 通知地址，仅对高价值事件推送（安装器未恢复告警、更新结果/新版本、修复失败） |

`PUT /api/schedule` 可以在不改 `.env` 的情况下调整待机时间，并持久化到 SQLite `kv` 表（容器重启后保持生效；从未通过接口设置时回退 `TVAGENT_SLEEP_AT`）。

## 常用操作

```bash
# 重启
ssh my-debian2 "cd /opt/tvagent && docker compose restart"

# 看资源配置是否真的生效
ssh my-debian2 "docker inspect tvagent --format '{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}}'"

# 改配置（改完必须 recreate，restart 不重新读 env_file）
ssh my-debian2 "cd /opt/tvagent && vi .env && docker compose up -d --force-recreate"

# 清空日志归档
ssh my-debian2 "rm -f /opt/tvagent/data/logcat/*.log"
```

## 回滚

镜像按 `app/__init__.py` 的 `__version__` 打 tag（如 `tvagent:0.3.0`），`ship.ps1` 每次部署前自动备份为 `tvagent:rollback-<时间戳>` 并仅保留最近 3 个回滚镜像。要回退：

```bash
ssh my-debian2 "cd /opt/tvagent && docker compose down && docker run -d --name tvagent --network host ... tvagent:0.0.9"
```

更实际的做法是保留上一版源码目录：

```bash
cp -a /opt/tvagent /opt/tvagent.bak-$(date +%F)
```

`data/` 不参与回滚，SQLite 表结构只增不改。

## 排障

| 现象 | 检查 |
|---|---|
| 容器起来但全 503 | `curl 127.0.0.1:5037` 通不通；`adb devices` 有没有设备 |
| `AdbServerDown` | 宿主 adb server 挂了。重启方式：`adb kill-server` 后由 `tv_watch.sh` 下一次运行时拉起 |
| 截图 502 | `adb exec-out screencap -p > /tmp/x.png` 手动试；返回空说明 adbd 卡住 |
| 装包一直失败 | 看返回的 `steps`；如果停在 `enable` 那步失败，立刻手动 `adb shell pm enable com.android.packageinstaller` |
| 内存超限被 kill | `docker inspect tvagent --format '{{.State.OOMKilled}}'`；检查 logcat 是否在刷屏 |

## 与 tvctl 的关系

这套东西和 `D:\code\android\TV\adb` 下的脚本是**消费与供给**的关系：

- `tv_watch.sh` / `tv_connect.sh` 负责让 `192.168.31.79:5555` 一直可用
- `tvagent` 假设 5555 可用，只负责用它

所以 tvagent 出问题不影响连接维护，连接维护出问题则 tvagent 全面 503。排障顺序永远是：先看 `tv.log` / `watch.log`，再看容器。

### 连接维护的层次（2026-11-08 补）

| 层 | 位置 | 周期 | 作用 |
|---|---|---|---|
| `tv_watch.sh` | Arcadia 守护任务 → 宿主机 | 常驻 | 端口一变就切回 5555 |
| `tv_connect.sh` | Arcadia 定时任务（id=14） | 每小时 | 兜底检查一次 |
| tvagent 在线探测 | 容器 | 5 秒 | 只观测，用于展示状态 |
| tvagent 诊断 / 修复 | 容器 → SSH → 宿主机脚本 | 手动 | 定位哪一层断了，并代跑 `tv_connect.sh` |

维护动作**全部落在宿主机脚本上**。tvagent 没有第二套重连逻辑，它只做两件事：把三层的状态摊开给人看，以及把「跑一次 tv_connect.sh」这件事变成一次点击。

`tv_connect.sh` 本身幂等、连上就 `exit 0`，所以从 UI 反复点修复是安全的。

```bash
# 看它到底做了什么
tail -5 /opt/tvctl/tv.log
```

**代价要知道**：前两层都在 Arcadia 里。Arcadia 停摆时连接维护会一起停，`tvagent` 只能显示 503 加上一条「adb server 正常但设备端口不通」的诊断——它能告诉你坏了，但修不了（因为修也是调 Arcadia 之外同一个 adb server）。所以「Arcadia 是否真的在跑」值得单独看，见下一节。

### Arcadia 自查

容器 `Up (healthy)` **不代表**服务在跑。判断方法是看容器内 5678 是否有监听：

```bash
docker exec arcadia node -e "require('net').connect(5678,'127.0.0.1').on('connect',()=>{console.log('OPEN');process.exit(0)}).on('error',e=>{console.log('CLOSED',e.code);process.exit(0)})"
```

`CLOSED ECONNREFUSED` 就是要重启了。数据库在宿主 `/opt/arcadia/config/config.db`，重启前先 `cp` 一份。

服务活着时，顺手确认两个维护任务还在：

```bash
# 守护任务（应有 active=1）
curl -s -H "Authorization: Bearer $TOKEN" 'http://127.0.0.1:5679/api/daemon?page=1&size=50'
# 定时任务 id=14 TV ADB Keeper
curl -s -H "Authorization: Bearer $TOKEN" 'http://127.0.0.1:5679/api/cron?page=1&size=50'
```

注意 `/api/cron` 的结果在 `result.data` 里，不是 `result`。

服务已经死掉时，这些接口会返回**空内容而不是错误码**，别把「空响应」误判成账号密码不对。
