# 飞牛 fnOS 原生应用：USB 摄像头（usb-camera）

基于飞牛 NAS 系统内置 **Python 3.11** 与 **`/usr/bin/ffmpeg`** 开发的零外部依赖原生监控与管理应用（当前版本 **v2.2.0**）。注册为飞牛桌面 `iframe` 应用并通过统一网关（`/app/usb-camera` + `app.sock`）同时兼容局域网与 FN Connect 访问。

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
- **热插拔自动识别**：纯 Python V4L2 `ioctl` + sysfs + `ffmpeg` 兜底扫描 `/dev/video*`，自动过滤 metadata 副节点并每 3 秒热插拔轮询；未接入摄像头时展示友好引导。
- **按需拉流（平时 0 占用）**：仅在打开预览页面、手动录像、显式开启后台布防或存在 RTSP 客户端拉流时按需启动单实例 `ffmpeg`；空闲 2.5 秒后自动优雅释放进程，CPU 占用归零。
- **暗色 NVR 控制台与二级设置**：左侧导航栏 + 全聚焦监控画布（支持画质 `popover` 切换、自动淡出控制栏、镜像/翻转/旋转、全屏、今日动态抽屉）+ 6 板块二级系统设置页。
- **自定义存储路径与同目录兼容**：支持飞牛共享目录、授权目录及自定义绝对路径（内置写入权限检测）；支持「录像与抓拍共用同一目录」，缩略图隔离至 `.thumbs/`，互不混淆，并支持按天数/容量上限循环覆盖清理。
- **统一时间轴与图库**：将抓拍照片、手动录像、移动侦测与 AI 检测片段融合到同一时间轴与事件卡片中，支持点击标签筛选、双模查看（视频倍速/连续联播 + 高清抓拍灯箱）、24h/6h/1h 可缩放标尺及悬停缩略图预览。
- **多显卡硬件编码策略**：自动探测 Intel/AMD DRI（VA-API / Intel QSV）与 NVIDIA NVENC，支持用户在设置中切换「自动优选 / 核显 / 独显 / 指定设备 / CPU 软件编码」，硬件不可用时自动安全回退。
- **移动侦测 V2 与定时布防**：基于 `-lowres 3` 2fps 灰度通道极低负载检测（带 3 秒内存预录），支持**自定义多边形 / 矩形框选 ROI 区域**（警戒区/屏蔽区）、**开关灯光照突变抑制**以及**按时间段与星期定时布防**（时段外自动归零释放采集进程）。
- **按需 AI 人形/宠物识别**：包内**不预置**任何推理库或模型，支持按需安装隔离 `onnxruntime` 运行时，并通过**自定义 URL 下载 / 浏览器上传本地 `.onnx` / NAS 本地路径导入**加载 `YOLOv8n` 模型；支持「仅打标」与「仅目标触发录像」及一键卸载清理。
- **USB 转 RTSP / WebRTC 推流 (go2rtc)**：按需下载轻量单文件 **go2rtc**（约 6 MB），通过 `exec:` 桥接 `app.sock` 同时输出标准 **RTSP** 与 **WebRTC** 低延迟流，无客户端拉流 0 占用，支持账号密码鉴权与一键卸载。
- **主动报警推送（V3）**：支持移动侦测与 AI 人形/宠物识别触发后通过**企业微信机器人**（Markdown + 2MB 内现场抓拍附图）和**飞书机器人**（交互式告警卡片 + 可选 HMAC-SHA256 签名）实时推送，内置冷却防抖与跨午夜静默时段。
- **安全与隐私密码保护**：可选开启应用独立访问密码（PBKDF2-SHA256 存储 + HMAC 会话令牌 + 连续 5 次输错锁定 60 秒 + 一键锁定全端），保护控制台、视频流、时间轴回放与接口安全，同时保持内部 `go2rtc` 推流无感直通。

> 下一期 **V4 规划**（AI Agent MCP/OpenAPI 分级控制 + Home Assistant MQTT Discovery 自动发现与离家自动布防联动）详见 [docs/ROADMAP.md](docs/ROADMAP.md)。

## 目录结构

```text
.
├── usb-camera/                 # 飞牛 .fpk 应用包完整源码与清单
│   ├── manifest                # 应用元数据与权限/版本声明
│   ├── config/                 # privilege (video/plugdev/render) 与 resource 声明
│   ├── cmd/                    # 生命周期启停与回调脚本
│   ├── wizard/                 # 安装/升级向导
│   └── app/
│       ├── server/             # Python 3.11 HTTP/WebSocket 后端、AI、RTSP、推送、GPU 与存储模块
│       ├── www/                # 暗色 NVR 监控台前端 (HTML/CSS/JS)
│       └── ui/                 # 桌面图标与应用注册配置
├── scripts/
│   ├── deploy_nas.sh           # 一键通过 SSH 打包并部署到飞牛 NAS
│   └── generate_icons.py       # 应用图标生成脚本
├── tests/
│   └── test_backend.py         # 后端模块单元测试
├── docs/
│   ├── img/                    # README 桌面端与移动端展示截图
│   └── ROADMAP.md              # 功能演进与 V3 规划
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

- **推送到 `main`**：自动运行全部检查，并用官方 `fnpack`（固定版本，`--nosign` 无签名）打包 `.fpk`，产物在该次 Actions 运行的 Artifacts 中下载（保留 90 天）。
- **发布新版本**：先把 `usb-camera/manifest` 中的 `version` 改为新版本号并推送，再打同名标签，例如版本 `2.1.0` 对应标签 `v2.1.0`：

```bash
git tag v2.1.0
git push origin v2.1.0
```

标签与 manifest 版本不一致时构建会直接失败。成功后自动创建 GitHub Release，附带 `usb-camera-v<版本>.fpk` 与其 `.sha256` 校验文件。

> 无签名包仅供手动安装测试，不能提交飞牛官方商店上架；开发者签名证书就绪后，再切换为签名打包。

## 开源协议

基于 [MIT License](LICENSE) 开源。
