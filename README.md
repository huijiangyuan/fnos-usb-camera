# 飞牛 fnOS 原生应用：USB 摄像头（usb-camera）

基于飞牛 NAS 系统内置 **Python 3.11** 与 **`/usr/bin/ffmpeg`** 开发的零外部依赖原生监控与管理应用。注册为飞牛桌面 `iframe` 应用并通过统一网关（`/app/usb-camera` + `app.sock`）同时兼容局域网与 FN Connect 访问。

## 界面预览

### 实时监控控制台（桌面端）

![实时监控控制台](docs/img/realtime.png)

### 时间轴回放与二级设置

| 统一时间轴与图库 | 二级系统设置中心 |
| :---: | :---: |
| ![统一时间轴与图库](docs/img/timeline.png) | ![二级系统设置](docs/img/setting.png) |

### 移动端（飞牛 App）适配与横屏全屏

<p align="center">
  <img src="docs/img/app.png" alt="移动端飞牛 App 适配界面" width="320" />
</p>

## 核心特性

- **飞牛桌面原生集成**：通过 Unix Domain Socket 对接飞牛统一网关，免额外端口映射，局域网 HTTP/HTTPS 与外网 FN Connect 开箱即用。
- **热插拔自动识别、云台控制与自愈重连**：无锁式 V4L2 `ioctl` + sysfs + `ffmpeg` 兜底扫描 `/dev/video*`（节点快照未变时自动跳过冗余探测），支持自定义摄像头名称、断流指数退避重连与节点漂移自动迁移；探测到设备支持 V4L2 PTZ 时自动提供云台方向/归位控制面板。
- **按需拉流与后台静默（平时 0 占用）**：仅在打开预览页面、手动录像、后台布防、定时录像或存在 RTSP 客户端拉流时按需启动单实例 `ffmpeg`；WebSocket 采用条件变量单帧唤醒，并在页面切换至后台时暂停推送画面帧，空闲 2.5 秒后自动优雅释放进程，CPU 占用归零。
- **暗色 NVR 控制台、多路分屏、PWA 与分组二级设置**：左侧导航栏 + 全聚焦监控画布（支持接入 ≥2 路摄像头时一键切换 **`1×1` 高清主控 / `2×2` 省流分屏总览**、画质与预览协议 `popover` 切换、UVC 成像调校与昼夜自动预设、镜像/翻转/旋转、移动端横屏全屏、云台控制、实时移动侦测/AI 目标框调试叠加、实时侦测强度折线图与灵敏度微调、今日动态抽屉），支持安装为独立桌面/移动端 **PWA 应用**并开启本机浏览器前台告警通知；配备按「核心监控 / 智能侦测 / 互联与开放 / 系统」分组的 **11 板块**二级设置中心与统一吸底保存栏。
- **定时录像与非阻塞分段**：支持按星期与跨午夜时段自动执行「仅画面变化录像」或「持续分段录像」；分段切分、触发停止与策略变更均采用后台异步 `faststart` 封尾，不阻塞实时推流与接口响应。
- **自定义存储路径与 SQLite WAL 索引**：支持飞牛共享目录、授权目录及自定义绝对路径（内置写入权限检测）；支持「录像与抓拍共用同一目录」，缩略图隔离至 `.thumbs/`，基于 `recordings.db`（SQLite WAL 模式，自动迁移历史 `recordings.json`）结合目录 `mtime_ns` 缓存维护索引，定期清理孤立缩略图，并支持按天数/容量上限循环覆盖清理。
- **统一时间轴与分页图库**：将抓拍照片、手动录像、定时录像、移动侦测与 AI 检测片段融合到同一时间轴与事件卡片中，支持 `limit/offset` 分页按需加载、全天轻量标尺、400px 抓拍缩略图（`?thumb=1`）、标签筛选、双模查看（视频倍速/连续联播 + 高清抓拍灯箱）、24h/6h/1h 可缩放标尺及悬停缩略图预览。
- **多显卡硬件编码策略**：自动探测 Intel/AMD DRI（VA-API / Intel QSV）与 NVIDIA NVENC，支持用户在设置中切换「自动优选 / 核显 / 独显 / 指定设备 / CPU 软件编码」，硬件不可用时自动安全回退。
- **移动侦测 V2、ROI 与按摄像头独立档案**：基于 `-lowres 3` 2fps 灰度通道极低负载检测（预计算像素索引并带 3 秒内存预录），支持**自定义多边形 / 矩形框选 ROI 区域**（警戒区/屏蔽区）、**开关灯光照突变抑制**、**按时间段与星期定时布防**，以及**按摄像头单独覆盖**侦测/录像配置档案（支持多摄并发看门狗守护）。
- **按需 AI 多目标识别、滞留/越线跟踪与硬件加速**：包内**不预置**任何推理库或模型，支持按需安装隔离 `onnxruntime` 运行时，自动择优 **OpenVINO / CUDA / CPU** 执行后端（异常自动回退 CPU）并自适应 ONNX 固定或动态输入尺寸（`320`~`640`）；支持通过**自定义 URL 下载（带 SSRF 校验与 ONNX 头校验）/ 浏览器上传 `.onnx` / NAS 本地路径导入**加载模型，支持人形、宠物、车辆、包裹及自定义类别映射、滞留秒数阈值与虚拟绊线越线触发，主进程与 Worker 采用零 Base64 二进制管道通信，支持一键卸载清理。
- **USB 转 RTSP / WebRTC 推流 (go2rtc) 与 NVR 模板**：按需下载轻量单文件 **go2rtc**（带 SSRF、ELF/文件大小校验），通过 `exec:` 桥接 `app.sock` 同时输出标准 **RTSP** 与 **WebRTC / MSE** 低延迟流，支持自定义端口、ICE 候选地址、统一 **ALSA 麦克风 AAC 伴音**采集与一键复制 **Frigate / Scrypted** 接入配置模板，无客户端拉流 0 占用。
- **全渠道主动报警推送、每日多模态巡检简报与飞书长连接指令（V3 ~ V5）**：支持通过**企业微信机器人**、**飞书 Webhook**、**飞书开放平台自建应用**（传图嵌卡 + 直发 MP4 短视频 + 免公网 IP `pbbp2` 长连接交互菜单与斜杠指令）、**自定义 JSON Webhook**、**Bark**（iOS 时效性通知）与 **Ntfy**（原图直传）推送移动侦测、AI 识别及运维健康告警（设备掉线 / 低空间 / 只读），内置 **AI 优先合并窗口**与**单渠道成功即止主备降级**；支持**每日定时或一键触发多模态巡检简报**（多路摄像头自动合成拼图 + 今日统计与可录天数预测 + 可选 OpenAI 兼容多模态大模型巡检结论）。
- **Home Assistant 智能家居零依赖联动（MQTT Discovery，V5）**：内置纯 Python 标准库 MQTT 3.1.1 客户端（未启用 0 线程占用），连接 Mosquitto / EMQX 后自动向 `homeassistant/` 注册后台布防、主动推送、AI 开关、手动录像、抓拍按钮、最新画面实体、实时传感器与 5 类移动/AI 二元传感器，轻松实现离家自动布防与回家自动撤防。
- **AI Agent 开放访问（MCP + OpenAPI，V4）**：支持为外部 AI 助手（Claude、OpenClaw、Dify 等）签发独立分级 `Bearer Token`（`readonly` / `arming` / `admin`，SHA-256 落盘、明文创建时仅展示一次、支持一键吊销与调用审计），提供标准 **MCP (Streamable HTTP JSON-RPC 2.0)** 与 **OpenAPI 3.0.3** 双协议（涵盖 `list_cameras`、`get_camera_status`、`capture_snapshot` 识图、`query_timeline`、`set_arming`、`start/stop_recording`、`control_ptz`）；可一键开启严格隔离的独立 TCP 端口（默认 `8556`），自动扫描物理局域网与 Tailscale/VPN 网卡（过滤 Docker 虚拟网卡）以绕开飞牛系统网关登录校验，并支持一键复制带当前配置与刚生成 Token 的完整提示词直接贴给 Agent 使用。
- **安全隐私与请求加固**：可选开启 **6 位数字 PIN** 应用独立访问密码（移动端数字键盘 + 每次打开/10分钟/30分钟/7天会话有效期 + PBKDF2-SHA256 存储 + 连续 5 次输错锁定 60 秒 + 一键锁定全端）；媒体/WebSocket 采用 **30 秒短期票据**（与配置管理 API 严格隔离），并包含 1MB 请求体 `413` 拦截、`HEAD` 鉴权及下载文件名 `Content-Disposition` 净化，同时保持内部 `go2rtc` 推流无感直通。
- **应用内更新检测与一键脱敏诊断日志**：启动静默检查 GitHub Releases 与 `fnpack.json` 应用源（6 小时缓存），发现新版本时展示可忽略的顶部提示横幅，并在「系统设置 → 关于与日志」提供更新日志预览、签名 `.fpk` 下载链接，以及一键获取、复制和下载**自动脱敏调试日志**（汇总 V4L2 全量分辨率、云台各轴参数、USB 链路速率、ALSA 麦克风与服务端日志尾部，便于提交 Issue 排障）。

> 当前最新版为 **`v2.6.0`**；各版本更新记录见 [CHANGELOG.md](CHANGELOG.md)，架构演进与远期规划详见 [docs/ROADMAP.md](docs/ROADMAP.md)。

## 目录结构

```text
.
├── usb-camera/                 # 飞牛 .fpk 应用包完整源码与清单
│   ├── manifest                # 应用元数据与权限/版本声明
│   ├── config/                 # privilege (video/audio/plugdev/render) 与 resource 声明
│   ├── cmd/                    # 生命周期启停与回调脚本
│   ├── wizard/                 # 安装/升级向导
│   └── app/
│       ├── server/             # Python 3.11 HTTP/WebSocket 后端、AI、RTSP、飞书 Bot、Agent MCP、GPU 与存储模块
│       ├── www/                # 暗色 NVR 监控台前端 (HTML/CSS/JS)
│       └── ui/                 # 桌面图标与应用注册配置
├── scripts/
│   ├── deploy_nas.sh           # 一键通过 SSH 打包并部署到飞牛 NAS
│   └── generate_icons.py       # 应用图标生成脚本
├── tests/
│   └── test_backend.py         # 后端模块单元测试
├── docs/
│   ├── img/                    # README 桌面端与移动端展示截图
│   └── ROADMAP.md              # 功能演进与远期规划
├── CHANGELOG.md                # 历次版本更新日志
└── .github/workflows/
    ├── ci.yml                  # GitHub Actions 自动化检查（PR / 推送）
    └── release.yml             # GitHub Actions 自动打包 .fpk 并发布 Release
```

## 快速开始

### 方式一：在飞牛 NAS 上手动打包安装

1. 将本仓库中的 `usb-camera/` 目录上传至飞牛 NAS（或直接在 NAS 上 `git clone` 本仓库）。
2. 使用飞牛官方 `fnpack` 工具打包并安装：

```bash
fnpack build --nosign --directory usb-camera
sudo appcenter-cli install-fpk usb-camera.fpk
```

### 方式二：本地一键 SSH 部署

确保 NAS 上已安装 `fnpack` 且当前账号具备 `sudo -n appcenter-cli` 权限：

```bash
bash scripts/deploy_nas.sh <user>@<nas-host>
# 或通过环境变量指定主机：
FNOS_SSH_HOST=<user>@<nas-host> bash scripts/deploy_nas.sh
```

> **提示**：AI 推理运行时（`onnxruntime`，约 130 MB）、`.onnx` 模型文件（由用户自主下载、上传或路径导入）以及推流网关 **go2rtc**（约 6 MB）均为按需可选组件，**安装包内均不预置**，可在应用「系统设置」内随时安装或一键卸载释放空间。

## 本地开发与校验

```bash
python3 -m py_compile usb-camera/app/server/*.py
python3 -m unittest discover -s tests -v
node --check usb-camera/app/www/app.js
bash -n scripts/deploy_nas.sh
```

## 自动构建与发布（GitHub Actions）

- **推送到 `main` 或手动触发 `workflow_dispatch`**：自动运行全部语法与单元测试校验，并用官方固定版本 `fnpack` 打包 `.fpk` 上传至该次 Actions 的 Artifacts（保留 90 天）。
- **双模式证书签名**：当仓库 Secrets 配置了 `FNOS_DEVELOPER_KEY` 与 `FNOS_DEVELOPER_CERT` 时，流水线自动校验公私钥匹配并使用开发者证书正式签名 `.fpk`；未配置时自动安全回退为 `--nosign` 无签名包用于本地测试。
- **发布新版本**：先把 `usb-camera/manifest` 中的 `version` 改为新版本号并推送，再打同名标签，例如版本 `2.5.1` 对应标签 `v2.5.1`：

```bash
git tag v2.5.1
git push origin v2.5.1
```

标签与 manifest 版本不一致时构建会直接失败。成功后自动创建 GitHub Release，附带 `usb-camera-v<版本>.fpk` 与其 `.sha256` 校验文件。

## 开源协议

基于 [MIT License](LICENSE) 开源。
