# tvagent

单台 Android TV 的 ADB 能力网关。把"操作一台随时会离线、无 root、安装被签名校验拦截的电视"包装成一组稳定的 HTTP 接口和一个手机可用的遥控器页面。

目标设备：TCL Smart TV Pro（`MT9655_4K_CN` / Android 14 / user build / 无 root），`192.168.31.79:5555`。

## 为什么存在

上层需求有四类，各自都要处理"连不上怎么办"：

- **部署**：装 APK 要手工三步绕开 TCL 的签名校验，忘了中间一步就失败
- **观测**：电视日志重启即丢，前台应用、温度、存储没有地方攒
- **控制**：想用手机当遥控器
- **推送**：把视频/图片推到电视上

如果每类各写一个脚本，重连、超时、离线排队会各写一遍，行为还不一致。所以先做一层通道，功能都挂在这层上。

## 目录

```
tvagent/
├─ app/
│  ├─ main.py            装配、lifespan、异常映射、队列 worker
│  ├─ config.py          TVAGENT_* 环境变量
│  ├─ api.py             HTTP 路由
│  ├─ store.py           SQLite：作业队列 + 事件
│  ├─ adblink/           连接层（白名单、串行锁、在线探测）
│  ├─ domains/           四个域：observe / control / deploy / push
│  └─ web/               单页遥控器 + 状态 + 应用墙
├─ docs/
│  ├─ 01-architecture.md 分层、四个关键决策、故障模型
│  ├─ 02-api.md          接口契约
│  └─ 03-ops.md          部署、自检、资源预算、排障
├─ scripts/
│  ├─ ship.ps1           Windows → 宿主，打包/上传/重建/自检
│  └─ verify.sh          部署后自检
├─ tests/test_core.py    纯函数单测：版本比较、选包、命令安全
├─ Dockerfile
├─ docker-compose.yml
└─ .env.example
```

## 快速开始

```powershell
.\scripts\ship.ps1
```

然后打开 `http://192.168.31.19:8666`。

手动检查：

```bash
ssh my-debian2 "curl -s 127.0.0.1:8666/api/status"
ssh my-debian2 "bash /opt/tvagent/scripts/verify.sh"
```

## 能力现状

| 能力 | 状态 | 备注 |
|---|---|---|
| 状态快照（前台/音量/亮度/屏幕/存储/CPU 温度/通路） | ✅ | 一次 shell 往返 |
| 截图 | ✅ | 手动触发，点了才抓，不复用旧帧 |
| 按键 / 触摸 / 音量 / 文字输入 / 启动应用 | ✅ | 支持点截图触摸、滑块设音量、长按连发、手势板；装有 ADBKeyboard 时支持中文 |
| Web 遥控器 | ✅ | 手机横屏友好 |
| 应用墙 | ✅ | 图标 + 版本号 + 停用状态 + 实时搜索，后台解析一次并缓存 |
| 应用操作 | ✅ | 强行停止 / 停用 / 启用 / 清数据 / 卸载，仅限第三方应用 |
| 装 APK（自动绕 TCL 校验） | ✅ | 上传即入队，后台执行，页面显示阶段与耗时 |
| 实时日志 | ✅ | 系统页读设备缓冲区最近 200 行，可自动刷新 |
| 连接统计 | ✅ | 本次运行在线时长、离线次数、最后离线时间 |
| 权限预设（Aerial 全套） | ✅ | 单条失败不影响后续 |
| 切默认桌面 | ✅ | |
| logcat 常驻归档 + 检索 | ✅ | 按大小轮转 |
| SSE 在线/离线事件 | ✅ | |
| 亮 / 暗主题 | ✅ | 默认跟随系统，可固定；`?theme=light` 可直达 |
| 连接诊断 + 一键修复 | ✅ | 三层分开看，修复代跑宿主机 tv_connect.sh |
| 离线作业队列 | ✅ | 目前只服务装包 |
| 更新订阅（GitHub / 直链） | ✅ | 定时检查，可选自动装，选包歧义时报错不倒猜 |
| 推视频上屏 | ✅ | 走 TCL 自带播放器 |
| 推图片 / 网页上屏 | ❌ | 本固件无接收方，需要展示端 APK |
| Web 上传装包页 | ✅ | 拖拽上传、安装进度、分步结果；离线排队后可按编号查看任务状态和失败原因 |
| 配置快照 / 回滚 | ✅ | `uid=2000` 权限内支持默认桌面、应用启停、关键设置、appops 与订阅源对比/选择性回滚 |
| 定时待机 | ✅ | 内置 HH:MM 计划；只能待机，不能远程唤醒 |

## 硬边界

1. **不能远程开机。** 待机后 TCL 断 Wi-Fi，ADB 连不上，WOL 对无线网卡无效。只能定时待机，不能定时开机。
2. **shell 权限上限。** `uid=2000`，能做 `input`/`am`/`pm`/`settings`/`screencap`/`logcat`/`appops`/`cmd`；不能读写 `/system`、不能读其他应用 `/data/data`、不能改 `persist.*`。
3. **不重启、不改 adb 配置。** 容器只消费宿主的 adb 连接，任何 `tcpip`/`kill-server` 都会破坏 `tv_watch.sh` 的成果，代码层已禁止。
4. **单设备。** 地址写在配置里，不做多设备路由。

## 与 TV/adb 脚本的关系

`D:\code\android\TV\adb` 下的脚本负责让 `5555` 一直可用，tvagent 只负责用它。

供给端出问题时 tvagent 全面 503，反之不影响。排障顺序：先看 `/opt/tvctl/tv.log`、`watch.log`，再看容器。

## 维护约定

1. 新接口先改 `docs/02-api.md` 再改代码，两边必须一致。
2. 新增 adb 动词要同时更新 `app/adblink/client.py` 的 `ALLOWED_VERBS`，并在 code review 时说明为什么需要它。
3. 任何会改变设备持久状态的命令（`setprop persist.*`、`pm disable`）必须带恢复逻辑。
4. 临时试验产物放 `D:\code\android\tmp`，不要进这个目录。
5. `.env` 不进版本库；凭据不写进代码。
