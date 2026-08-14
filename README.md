# ZC-School-Ops · 校园多媒体设备运维监控系统

![Version](https://img.shields.io/badge/version-v0.0.1-blue)
![License](https://img.shields.io/badge/license-MIT%20%7C%20Apache%202.0-green)
![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)

面向学校多媒体设备（希沃一体机等）的集中运维与监控平台：设备自动注册、远程控制、桌面监控、摄像头音视频监控、语音广播、定时任务、用户分级权限与自动更新。

> 本系统仅用于合法的教育信息化运维场景。监控涉及隐私，请遵守当地法律法规，并在醒目位置告知被监控对象。

## 功能特性

- **设备管理**：设备自动注册（RSA 握手 + AES-GCM 加密会话）、心跳保活、在线/离线判定、SN 白名单
- **远程控制**：重启/关机/锁屏/音量/通知弹窗/自定义指令等
- **桌面监控**：DXGI 桌面采集 → H.264 编码 → 实时预览
- **摄像头监控**：DirectShow 采集（支持多摄像头切换）→ 硬件编码（NVENC，自动回退 libx264）→ 视频+音频（AAC）实时预览
- **语音广播**：教师端对设备实时喊话
- **截图**：最近一帧缓存 + HTTP 拉取
- **定时任务**：按设备/年级批量下发指令
- **权限分级**：超管 / 年级主任 / 教师 / 家长，设备按年级或逐个分配
- **用户管理**：创建/编辑/改密/重置密码/审计日志
- **自动更新**：客户端版本检查 + 安装包下载

## 开发手记

做**摄像头监控**这一块，我前前后后折腾了快一个星期。一开始从 Python 入手，OpenCV 采集倒是顺，可一到硬件解码/编码就各种翻车；转头换 Rust（nokhwa 那套绑定），不行；换 C++ 直接怼 DirectShow + Media Foundation，还跟 `strmiids` 库干了一架，还是不行；连 Go 的绑定库都试了一轮——**硬件解码愣是没整明白**。

最后想通了：别硬造轮子。设备端直接交给 ffmpeg，`h264_nvenc` 硬编、不行自动回退 `libx264`；浏览器端用 Broadway.js 的 WASM 软解，再不行还有 JPEG 轮询兜底。技术栈绕了一大圈，落回最朴素的方案，反倒最稳。

> 血泪教训：能用现成编码器就别自己写解码器，你的头发经不起这么折腾。

## 架构

```
┌──────────────┐     ┌───────────────────────────────────┐     ┌──────────────┐
│   设备端      │────▶│            服务端 (server_python)    │◀────│   客户端      │
│ client_package│ 8005│  TCP 控制通道(注册/心跳/指令)        │ 8006│ frontend(WEB)│
│ client_rust   │     │  HTTP 管理 API / 截图 (8006)        │ 8008│ user_app     │
│               │     │  UDP 兼容帧接收 (8007)              │     │ (Flutter)    │
│               │ 8008│  TCP 媒体通道(加密帧转发)            │     │              │
└──────────────┘     │  MySQL 存储                         │     └──────────────┘
                     └───────────────────────────────────┘
```

### 目录结构

```
school_management/
├─ server_python/        服务端(统一 asyncio 进程, MySQL 存储)
│  ├─ main.py            控制通道 8005 / HTTP API 8006 / UDP 8007 / 媒体通道 8008
│  └─ requirements.txt
├─ client_package/       设备端(Python: 注册/心跳/指令/OpenCV+ffmpeg 采集推流)
│  ├─ agent.py           设备主程序(注册/心跳/指令执行/推流调度)
│  ├─ monitor.py         摄像头推流(OpenCV DirectShow → JPEG/UDP)
│  └─ install.bat        一键安装脚本
├─ client_rust/          (可选) Rust 设备端(Windows 服务)
├─ frontend/             Web 管理端/用户端(纯静态 HTML + JS)
│  ├─ admin.html         管理面板(设备/用户/指令/日志/配置/监控)
│  └─ index.html         用户端(我的设备/控制/监控)
├─ user_app/             Flutter 客户端(Windows/Android 监控与控制)
├─ installers/           Inno Setup 打包脚本
│  ├─ school_agent.iss   设备端安装程序
│  └─ school_monitor.iss 客户端安装程序
└─ build_app.bat         客户端构建脚本
```

## 快速开始

### 1. 服务端

依赖：Python 3.10+、MySQL 8.0。

```bash
cd server_python
pip install -r requirements.txt

# 通过环境变量配置(务必修改为你的实际值)
set MYSQL_HOST=127.0.0.1
set MYSQL_PORT=3306
set MYSQL_USER=school_monitor
set MYSQL_PASSWORD=你的数据库密码
set MYSQL_DB=school_monitor
set REGISTER_KEY=你的设备注册密钥       # 与设备端 RegToken 保持一致
set ADMIN_PASSWORD=初始管理员密码        # 首次启动播种超管账号 admin

python main.py
```

首次启动自动建库建表，并播种超管 `admin` 与注册密钥。RSA 密钥对首次启动自动生成到 `server_python/keys/`（公钥需内置到设备端）。

### 2. 设备端

- Python 设备端：安装 Python 3.10+，将 `client_package` 部署到设备，注册表 `HKLM\SOFTWARE\SchoolAgent` 写入 `ServerIP/ServerPort/RegToken/HardwareSN` 后运行 `agent.py`
- 或使用 Inno 安装包（`installers/school_agent.iss`），安装时自动写注册表、开机自启与看门狗
- 采集推流需要 `ffmpeg.exe`（与 `agent.py` 同目录或加入 PATH）

### 3. 客户端

- Web：直接打开 `frontend/index.html` / `admin.html`，修改 `WSS_BASE` 为你的服务器
- Flutter：`user_app` 目录 `flutter run`，登录后即可看到设备列表与实时预览

## 端口约定

| 端口 | 用途 |
|------|------|
| 8005 | 设备控制通道（TCP，RSA 握手 + AES-GCM） |
| 8006 | HTTP 管理 API / 截图接口 |
| 8007 | UDP 兼容帧接收（旧采集端） |
| 8008 | 媒体通道（TCP，临时 token 鉴权 + 帧加密） |

## 技术实现

### 技术栈

| 端 | 技术 | 说明 |
|----|------|------|
| 服务端 | Python 3.10+ / asyncio / PyMySQL / pycryptodome | 单进程承载 4 个服务，MySQL 8.0 持久化 |
| 设备端 | Python（OpenCV / websocket-client / ctypes）+ ffmpeg | 注册/心跳/指令/采集推流/音量控制 |
| 设备端(可选) | Rust（Windows 服务） | 轻量注册/心跳/指令执行 |
| Web 客户端 | 原生 HTML/JS + Broadway.js | H.264 WASM 软解，JPEG 轮询回退 |
| Flutter 客户端 | Flutter + media_kit(libmpv) | Windows/Android 预览与控制 |
| 打包 | PyInstaller / Inno Setup | 设备端 exe / 安装程序 |

### 核心流程

```
设备上线:  设备 ---TCP 8005(注册)→ 服务端校验 reg_token → 分配会话Token → 每1s心跳
指令下发:  管理端 ---HTTP 8006(/api/command)→ 写入 task_queue → 服务端2s轮询 → TCP 下发 → 设备执行回执
实时预览:  客户端 ---TCP 8008(viewer鉴权)→ 服务端按 monitor_config 自动触发推流指令
          → 设备 ffmpeg 采集编码 → TCP 8008(pusher)推加密帧 → 服务端转发 viewer → 客户端解密播放
截图:      客户端 ---HTTP 8006(/screenshot?sn=)→ 服务端返回最近一帧(30s内, 加密帧需 media_token 解密)
```

### 协议细节

#### 控制通道（TCP 8005）

包格式：`[4B 大端长度][负载]`。

- **注册**：设备生成 32 字节随机 AES 密钥，用服务器 RSA 公钥 OAEP(SHA1) 加密注册包
  `{type:register, sn, reg_token, os_ver, aes_key}` 发送；服务端解密、校验 `reg_token`（与 `system_config.register_key` 一致），生成 64 位十六进制会话 Token 返回
- **会话加密**：注册成功后所有包使用 AES-256-GCM，负载为 `[12B nonce][16B tag][密文]`，密钥即注册时设备提供的随机密钥
- **心跳**：设备每 1 秒发送 `{type:heartbeat, sn, token}`；服务端连续 15 秒未收到心跳即标记离线并拉黑 Token
- **指令下发**：服务端每 2 秒轮询 `task_queue(status=pending)`，经当前连接下发 `{cmd, cmd_id, params}`；设备执行后回执 `{type:cmd_result, cmd_id, cmd_status, result}`，服务端回写 `command_logs`
- **Token 轮换**：服务端可下发 `token_update(new_token)`，设备写入注册表并回执，防重放

#### 媒体通道（TCP 8008）

- **鉴权**：首包 `[4B len][JSON {type, token, sn}]`；`pusher`（设备推流端）使用一次性媒体 Token，`viewer`（预览端）使用 Web 会话 Token
- **帧格式**：`[4B 长度][4B seq][4B 时间戳][1B kind][12B nonce][16B tag][AES-GCM 密文]`，帧加密密钥 = `sha256(media_token)`
- **kind**：`1`=JPEG，`2`=H.264
- **按需推流**：viewer 接入时若设备未在推流，服务端读取设备 `monitor_config` 决定下发 `start_video`（摄像头）或 `start_monitor`（桌面），并生成临时 `media_token` 随指令下发
- **保活**：推流端无 viewer 消费 15 秒断开；viewer 30 秒无帧主动断开

#### UDP 兼容帧（端口 8007）

旧采集端分片协议：`[4B 'SAF1'][sn][token][seq][ts][片序号][总片数][1B kind][帧数据]`，服务端重组后按媒体帧格式缓存与转发。

#### HTTP 管理 API（端口 8006）

| 接口 | 说明 |
|------|------|
| `POST /api/login` | 登录，返回 Web Token（Bearer） |
| `GET /api/devices` | 设备列表（含在线状态/监控配置/活跃 Token 数） |
| `POST /api/devices/add\|update\|delete` | 设备注册/编辑/删除（删除会校验权限） |
| `POST /api/command` | 单设备下发指令 |
| `POST /api/command/batch` | 批量下发（按年级/指令权限逐台校验） |
| `GET /api/tasks`、`POST /api/tasks/add\|update\|delete` | 定时任务管理 |
| `GET /api/custom_commands`、`POST /api/custom_commands/add\|delete` | 自定义指令 |
| `GET /api/users`、`POST /api/users/add\|update\|delete\|reset_password` | 用户管理（超管） |
| `GET /api/logs` | 审计/指令日志 |
| `GET /api/diag` | 设备预览诊断（在线/推流连接数/最近帧） |
| `POST /api/change_password` | 修改自己密码 |
| `GET /screenshot?sn=` | 最近一帧（加密，需 media_token 解密） |
| `GET /api/update`、`/updates/*` | 客户端自动更新（版本信息 + 安装包下载） |

### 设备端实现（client_package）

- **配置**：全部存注册表 `HKLM\SOFTWARE\SchoolAgent`（`ServerIP/ServerPort/RegToken/HardwareSN/CurrentToken/MonitorConfig`）
- **推流调度**：`Streamer` 统一处理 OpenCV/ffmpeg 两种采集源，摄像头 DirectShow 枚举 + 音频设备自动探测
- **编码器**：ffmpeg 自动选择 —— 优先 `h264_nvenc`（硬件编码，`-preset llhq -tune ll`），失败回退 `libx264`；编码后经媒体通道推送加密 FLV 帧
- **音量控制**：通过 COM `IMMDevice`/`IAudioEndpointVolume` 接口读写系统音量
- **语音广播**：`AudioPlayer` 播放 16kHz/单声道/16bit PCM，支持增益调节
- **指令集**：注册/心跳/推流/截图/锁屏/重启/关机/音量/弹窗通知/语音广播/自定义指令等

### 客户端实现

- **Web**：`admin.html` 管理面板（总览/设备/用户/指令/日志/配置/监控），`index.html` 用户端（我的设备/控制/监控）；H.264 用 Broadway.js WASM 软解，无 WSS/Token 时自动回退 JPEG 轮询
- **Flutter**（`user_app`）：登录 → 设备列表 → 详情（摄像头/桌面预览，media_kit 播放解密后的 FLV 流）→ 批量控制/定时任务/自定义指令/用户管理/日志

### 部署安全配置

以下配置项在部署时通过环境变量指定（默认值仅为占位，生产环境切勿沿用）：

- **MySQL 连接**：`MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD / MYSQL_DB`
- **设备注册密钥**：`REGISTER_KEY`，需与设备端 `RegToken` 一致，否则设备无法注册
- **超管初始密码**：`ADMIN_PASSWORD`，首次播种后应尽快在管理端修改
- **RSA 私钥**：`server_python/keys/server_rsa.pem` 由服务端首次启动自动生成，属服务器机密文件，不应公开
- **传输安全**：媒体通道使用临时 token + 应用层加密；生产环境建议在服务端前置 HTTPS/WSS 反向代理

## 许可

本项目采用双许可授权，使用者可任选其一：

- **MIT License** — 宽松许可，允许自由使用、修改与分发（保留版权声明即可）
- **Apache License 2.0** — 含专利授权与贡献者条款，适合企业场景

完整条款请参见仓库根目录的 `LICENSE` 文件（MIT 与 Apache-2.0 各一份）。
