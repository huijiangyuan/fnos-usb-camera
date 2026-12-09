# 飞牛 fnOS 原生应用：USB 摄像头（usb-camera）

基于飞牛 NAS 系统内置 **Python 3.11** 与 **`/usr/bin/ffmpeg`** 开发的零外部依赖原生监控与管理应用（当前版本 **v2.0.0**）。注册为飞牛桌面 `iframe` 应用并通过统一网关（`/app/usb-camera` + `app.sock`）同时兼容局域网与 FN Connect 访问。

## 核心特性

- **飞牛桌面原生集成**：通过 Unix Domain Socket 对接飞牛统一网关，免额外端口映射，局域网 HTTP/HTTPS 与外网 FN Connect 开箱即用。
- **热插拔自动识别**：纯 Python V4L2 `ioctl` + sysfs + `ffmpeg` 兜底扫描 `/dev/video*`，自动过滤 metadata 副节点并每 3 秒热插拔轮询；未接入摄像头时展示友好引导。
- **按需拉流（平时 0 占用）**：仅在打开预览页面、手动录像、显式开启后台布防或存在 RTSP 客户端拉流时按需启动单实例 `ffmpeg`；空闲 2.5 秒后自动优雅释放进程，CPU 占用归零。
- **暗色 NVR 控制台与二级设置**：左侧导航栏 + 全聚焦监控画布（支持画质 `popover` 切换、自动淡出控制栏、镜像/翻转/旋转、全屏、今日动态抽屉）+ 6 板块二级系统设置页。
- **自定义存储路径与同目录兼容**：支持飞牛共享目录、授权目录及自定义绝对路径（内置写入权限检测）；支持「录像与抓拍共用同一目录」，缩略图隔离至 `.thumbs/`，互不混淆，并支持按天数/容量上限循环覆盖清理。
- **统一时间轴与图库**：将抓拍照片、手动录像、移动侦测与 AI 检测片段融合到同一时间轴与事件卡片中，支持点击标签筛选、双模查看（视频倍速/连续联播 + 高清抓拍灯箱）、24h/6h/1h 可缩放标尺及悬停缩略图预览。
- **多显卡硬件编码策略**：自动探测 Intel/AMD DRI（VA-API / Intel QSV）与 NVIDIA NVENC，支持用户在设置中切换「自动优选 / 核显 / 独显 / 指定设备 / CPU 软件编码」，硬件不可用时自动安全回退。
- **移动侦测 V2**：基于 `-lowres 3` 2fps 灰度通道极低负载检测（带 3 秒内存预录），支持 **8×6 交互式 ROI 警戒区域掩码**与**开关灯全局光照突变抑制**。
- **按需 AI 人形/宠物识别**：支持一键部署隔离 `ai-venv` + `YOLOv8n` ONNX 模型，支持「移动侦测附带 AI 标签」与「仅检测到人形/宠物才触发录像」两种模式及实时画框叠加；空闲关闭时 0 内存占用。
- **USB 转 RTSP 推流**：支持一键部署轻量级 **MediaMTX**，通过 `runOnDemand` 从本机 `app.sock` 按需转码为标准 H.264 RTSP 流，供 VLC、Home Assistant、Frigate、NVR 接入，无客户端拉流时 0 占用，支持账号密码鉴权。

## 目录结构

```text
.
├── usb-camera/                 # 飞牛 .fpk 应用包完整源码与清单
│   ├── manifest                # 应用元数据与权限/版本声明
│   ├── config/                 # privilege (video/plugdev/render) 与 resource 声明
│   ├── cmd/                    # 生命周期启停与回调脚本
│   ├── wizard/                 # 安装/升级向导
│   └── app/
│       ├── server/             # Python 3.11 HTTP/WebSocket 后端、AI、RTSP、GPU 与存储模块
│       ├── www/                # 暗色 NVR 监控台前端 (HTML/CSS/JS)
│       └── ui/                 # 桌面图标与应用注册配置
├── scripts/
│   ├── deploy_nas.sh           # 一键通过 SSH 打包并部署到飞牛 NAS
│   └── generate_icons.py       # 应用图标生成脚本
├── tests/
│   └── test_backend.py         # 后端模块单元测试
├── docs/
│   └── ROADMAP.md              # 功能演进与 V3 规划
└── .github/workflows/ci.yml    # GitHub Actions 自动化检查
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

> **提示**：AI 人形/宠物识别（`ai-venv` + `yolov8n.onnx`，约 150 MB）和 RTSP 服务（`MediaMTX`，约 15 MB）均为按需可选组件，可在应用「系统设置」内一键在线安装，不会强行增大基础安装包体积。

## 本地开发与校验

```bash
python3 -m py_compile usb-camera/app/server/*.py
python3 -m unittest discover -s tests -v
node --check usb-camera/app/www/app.js
bash -n scripts/deploy_nas.sh
```

## 开源协议

基于 [MIT License](LICENSE) 开源。
