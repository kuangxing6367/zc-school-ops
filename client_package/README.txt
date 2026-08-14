学校希沃一体机运维管理系统 - 客户端部署包
========================================

一、部署步骤(每台教室电脑)
1. 把本文件夹拷贝到目标电脑(任意目录, 建议 C:\SchoolAgent)
2. 确认已安装 Python 3.10+ 并勾选 "Add Python to PATH"
3. 右键 install.bat → 以管理员身份运行
4. 脚本会自动完成: 写注册表(服务器 your-server.example.com:8005) → 安装 Python 依赖(OpenCV/websocket-client)
   → 复制 monitor.py → 安装服务 → 启动服务
5. 安装完成后会显示本机设备序列号(SN), 把 SN 发给管理员加入白名单, 设备即上线

二、服务器信息(部署时按实际环境修改)
   Web 管理后台: http://your-server.example.com:8007   (管理员账号由服务端初始化时设定)
   控制网关:     your-server.example.com:8005 (TCP, 注册/心跳/指令)
   媒体网关:     your-server.example.com:8006 (WSS/HTTP, 实时画面帧缓存)

三、常见问题
1. 服务未启动: 运行 services.msc → SchoolAgentClient → 启动
2. 设备未授权: 确认本机 SN 已由管理员加入 devices 白名单
3. 监控无画面: 确认 Python 已安装且依赖成功:
     python -c "import cv2, websocket"
   缺少时安装: pip install opencv-python websocket-client
4. 卸载: 右键 uninstall.bat → 以管理员身份运行

四、文件说明
   school_agent_client.exe  Windows 客户端程序(无头后台服务)
   monitor.py               Python 监控推流脚本(OpenCV 采集 -> WSS 推 JPEG 帧)
   install.bat              一键安装(写注册表 + 装 Python 依赖 + 复制脚本 + 装服务 + 启动)
   uninstall.bat            卸载服务
