#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
学校希沃一体机运维管理系统 - 监控推流 (H.264 版, WSS 推流)
OpenCV 采集摄像头 -> FFmpeg(libx264) 编码 H.264(Annex-B) -> WSS 推送到媒体网关(8006)。

特性:
  - WSS 双向推流: 网关检测到无预览消费时主动断开连接, 本进程感知断开即自动退出
    (不再依赖 UDP 单向回执, 避免"停不下来")
  - 注册表缓存: 推流成功后把摄像头参数写入 HKLM\\SOFTWARE\\SchoolAgent,
    下次启动直接使用缓存, 减少冷启动探测时间
  - 摄像头自动探测: 指定 index 打不开时自动遍历寻找可用摄像头
  - 回退链: OpenCV 不可用/打不开时回退 FFmpeg dshow 直采

参数与 C++ 采集工具(school_agent_cam.exe)完全兼容, 可同名替换部署:
  school_agent_cam.exe --ip <服务器> --sn <SN> --token <TOKEN> [--camera 0] \
                       [--fps 25] [--width 0] [--height 0] [--frames 0] [--quality 60] [--keyint 30]

依赖: 打包时已内置 ffmpeg.exe(libx264) 与 websocket-client
打包: pyinstaller --onefile --console --name school_agent_cam --paths wsdeps \
       --add-binary "ffmpeg.exe;." monitor_h264.py

WSS 推流帧格式(与网关 /video 推流端一致):
  [4B seq][4B ts][1B 格式=0x02][H.264 Annex-B]
"""
import argparse
import struct
import subprocess
import sys
import threading
import time

KIND_H264 = 0x02
WSS_PORT = 8006
REG_PATH = r"SOFTWARE\SchoolAgent"

# ============================================================
# 注册表缓存(成功参数落盘, 下次冷启动直接使用)
# ============================================================
def reg_read(name, default=None):
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH)
        try:
            v, _ = winreg.QueryValueEx(k, name)
            return str(v)
        finally:
            winreg.CloseKey(k)
    except Exception:
        return default


def reg_write(name, value):
    try:
        import winreg
        k = winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH)
        try:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(value))
        finally:
            winreg.CloseKey(k)
    except Exception:
        pass  # 非管理员/权限不足时忽略, 不影响推流


def get_ffmpeg():
    """返回可用的 ffmpeg 可执行文件路径(onefile 解包目录 _MEIPASS / 同目录 / PATH)"""
    import os
    import shutil
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = os.path.join(meipass, "ffmpeg.exe")
        if os.path.isfile(p):
            return p
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    p = os.path.join(here, "ffmpeg.exe")
    if os.path.isfile(p):
        return p
    p = shutil.which("ffmpeg")
    if p:
        return p
    raise RuntimeError("找不到 ffmpeg, 请与 exe 同目录放置 ffmpeg.exe")


def find_start_code(buf, start=0):
    """在 buf[start:] 中找下一个 start code(00 00 01 / 00 00 00 01)
    返回 (offset, sc_len, nal_type) 或 None"""
    n = len(buf)
    i = start
    while i + 3 < n:
        if buf[i] == 0 and buf[i + 1] == 0:
            if buf[i + 2] == 1:
                return (i, 3, buf[i + 3] & 0x1F)
            if i + 3 < n and buf[i + 3] == 1:
                return (i, 4, buf[i + 4] & 0x1F)
            i += 1
            continue
        i += 1
    return None


def ffmpeg_list_dshow():
    """ffmpeg -f dshow -list_devices true -i dummy 枚举视频设备友好名列表"""
    ff = get_ffmpeg()
    try:
        p = subprocess.run([ff, "-hide_banner", "-f", "dshow", "-list_devices", "true",
                            "-i", "dummy"], capture_output=True, timeout=15)
        out = p.stdout.decode("utf-8", "ignore") + p.stderr.decode("utf-8", "ignore")
    except Exception as e:
        print("dshow 枚举失败: %s" % e, file=sys.stderr)
        return []
    devs = []
    in_video = False
    for line in out.splitlines():
        line = line.strip()
        if "video devices" in line:
            in_video = True
            continue
        if "audio devices" in line:
            in_video = False
            continue
        if in_video and '"' in line:
            name = line[line.find('"') + 1:line.rfind('"')]
            # 过滤设备路径占位项(如 @device_pnp_...), 只保留友好名
            if name and not name.startswith("@device"):
                devs.append(name)
    return devs


def main():
    ap = argparse.ArgumentParser(description="SchoolAgent 监控推流 (H.264/WSS)")
    ap.add_argument("--ip", required=True, help="媒体网关地址")
    ap.add_argument("--sn", required=True, help="设备SN")
    ap.add_argument("--token", required=True, help="设备会话Token")
    ap.add_argument("--camera", type=int, default=0, help="摄像头索引")
    ap.add_argument("--fps", type=int, default=25, help="帧率")
    ap.add_argument("--width", type=int, default=0, help="宽度(0=摄像头默认)")
    ap.add_argument("--height", type=int, default=0, help="高度(0=摄像头默认)")
    ap.add_argument("--frames", type=int, default=0, help="帧数(0=持续)")
    ap.add_argument("--quality", type=int, default=60, help="质量, 映射码率(Q40~0.5M Q95~4.9M)")
    ap.add_argument("--keyint", type=int, default=30, help="关键帧间隔")
    args = ap.parse_args()

    # 单实例互斥: 防止多个采集进程同时抢摄像头(重复拉起时旧实例优先被杀, 这里兜底)
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW(None, False, "Global\\SchoolAgentCamMutex")
        if kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
            print("已有采集实例在运行, 退出", file=sys.stderr)
            sys.exit(0)
    except Exception:
        pass

    ff = get_ffmpeg()
    bitrate = max(300, min(8000, 500 + (args.quality - 40) * 80))  # kbps
    fps = max(1, args.fps)

    # WSS 推流(websocket-client, 打包时 --paths wsdeps)
    import websocket
    ws = [None]
    seq = [0]
    sent = [0]
    fail = [0]
    sps = [None]
    pps = [None]
    lock = threading.Lock()
    stop = threading.Event()
    proc = [None]
    t0 = time.time()

    def connect_ws():
        # 网关启用 TLS(证书已加载) -> 必须用 wss://, 自签证书跳过验证
        url = "wss://%s:%d/video?token=%s" % (args.ip, WSS_PORT, args.token)
        print("连接媒体网关: %s" % url, file=sys.stderr)
        import ssl
        c = websocket.create_connection(url, timeout=10,
                                        sslopt={"cert_reqs": ssl.CERT_NONE})
        c.settimeout(1.0)
        ws[0] = c
        print("WSS 推流连接成功", file=sys.stderr)

    def send_frame(data):
        body = bytes([KIND_H264]) + data
        frame = struct.pack(">II", seq[0] & 0xFFFFFFFF,
                            int(time.time() * 1000) & 0xFFFFFFFF) + body
        try:
            ws[0].send_binary(frame)
            fail[0] = 0
        except Exception:
            fail[0] += 1
            if fail[0] >= 50:
                print("WSS 发送连续失败 %d 次, 退出" % fail[0], file=sys.stderr)
                stop.set()
                return
        seq[0] += 1
        sent[0] += 1

    def ws_reader():
        """后台检测连接状态: 网关主动断开(viewer 全退/无消费) -> 自动退出"""
        while not stop.is_set():
            try:
                msg = ws[0].recv()
                if not msg:
                    print("网关关闭连接, 退出推流", file=sys.stderr)
                    stop.set()
                    return
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as e:
                print("WSS 连接断开: %s, 退出推流" % e, file=sys.stderr)
                stop.set()
                return

    def handle_frame(frame):
        """帧内含若干 NAL(带 start code): 提取 SPS/PPS 缓存, slice 前置参数集后发送"""
        n = len(frame)
        i = 0
        slice_part = bytearray()
        while i + 3 < n:
            sc = find_start_code(frame, i)
            if sc is None:
                break
            off, sc_len, ntype = sc
            j = off + sc_len + 1
            while j + 3 < n:
                nxt = find_start_code(frame, j)
                if nxt is not None:
                    j = nxt[0]
                    break
                j += 1
            nal = frame[off:j]
            if ntype == 7:
                sps[0] = nal
            elif ntype == 8:
                pps[0] = nal
            elif ntype in (1, 5):
                slice_part += nal
            i = j
        if not slice_part:
            return
        data = bytes(slice_part)
        if sps[0] and pps[0]:
            data = sps[0] + pps[0] + data
        with lock:
            send_frame(data)
            if sent[0] % 300 == 0:
                print("已发送 %d 帧(H.264)" % sent[0], file=sys.stderr)

    def reader():
        """读 ffmpeg stdout, 按 slice 边界切帧发送; 累计 frames 后终止"""
        buf = bytearray()
        cur = [None]
        while not stop.is_set() and (args.frames <= 0 or sent[0] < args.frames):
            chunk = proc[0].stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            n = len(buf)
            pos = 0
            while True:
                sc = find_start_code(buf, pos)
                if sc is None:
                    break
                off, sc_len, ntype = sc
                if ntype in (1, 5):
                    if cur[0] is not None:
                        handle_frame(bytes(buf[cur[0]:off]))
                    cur[0] = off
                pos = off + 1
            keep = min(4, n)
            cut = n - keep
            if cur[0] is not None:
                cur[0] = max(0, cur[0] - cut)
            buf = buf[cut:]
        if cur[0] is not None and len(buf) > cur[0]:
            try:
                handle_frame(bytes(buf[cur[0]:]))
            except Exception:
                pass

    def start_h264_process(cmd):
        proc[0] = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, bufsize=0)
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        return t

    def wait_frames(timeout=8):
        """等待第一帧或进程退出; 返回是否收到帧"""
        deadline = time.time() + timeout
        while time.time() < deadline and sent[0] == 0 and proc[0].poll() is None:
            time.sleep(0.2)
        return sent[0] > 0

    def save_cache(cam_idx, backend, w, h):
        """推流成功后写入注册表缓存, 下次冷启动直接使用"""
        reg_write("CamIndex", str(cam_idx))
        reg_write("CamBackend", backend)
        if w > 0:
            reg_write("CamWidth", str(w))
        if h > 0:
            reg_write("CamHeight", str(h))
        reg_write("CamFps", str(fps))
        print("已缓存摄像头参数到注册表: index=%s backend=%s %dx%d@%d" %
              (cam_idx, backend, w, h, fps), file=sys.stderr)

    def run_stream(desc, w, h, feed, cam_idx, backend):
        """进入推流循环: feed 是喂帧函数, None 表示 dshow 自采"""
        dshow_auto = feed is None
        if dshow_auto and not wait_frames():
            err = ""
            try:
                err = proc[0].stderr.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
            print("%s 采集失败: %s" % (desc, err), file=sys.stderr)
            return False
        try:
            connect_ws()
        except Exception as e:
            print("WSS 连接网关失败: %s" % e, file=sys.stderr)
            return False
        threading.Thread(target=ws_reader, daemon=True).start()
        print("FFmpeg 编码启动(%s): %dx%d %dfps bitrate=%dkbps GOP=%d" % (desc, w, h, fps, bitrate, args.keyint),
              file=sys.stderr)
        print("推流开始(H.264/WSS): %s:%d sn=%s" % (args.ip, WSS_PORT, args.sn), file=sys.stderr)
        last_beat = time.time()
        last_sent = -1
        no_send_at = None
        while not stop.is_set() and (args.frames <= 0 or sent[0] < args.frames):
            if feed is not None:
                ok, frame = feed()
                if not ok:
                    time.sleep(1.0 / fps)
                    continue
                try:
                    proc[0].stdin.write(frame.tobytes())
                except (BrokenPipeError, OSError) as e:
                    print("FFmpeg 管道断开: %s" % e, file=sys.stderr)
                    break
            if proc[0].poll() is not None and dshow_auto:
                print("ffmpeg 进程退出", file=sys.stderr)
                break
            if sent[0] != last_sent:
                last_sent = sent[0]
                no_send_at = None
            elif no_send_at is None:
                no_send_at = time.time()
            elif time.time() - no_send_at > 8:
                print("%s 编码 8 秒无输出, 失败" % desc, file=sys.stderr)
                break
            if time.time() - last_beat > 10:
                last_beat = time.time()
                print("推流运行中: %ds 已发送 %d 帧" % (int(time.time() - t0), sent[0]), file=sys.stderr)
            time.sleep(0.05)
        stop.set()
        try:
            proc[0].terminate()
            proc[0].wait(timeout=3)
        except Exception:
            pass
        try:
            if ws[0] is not None:
                ws[0].close()
        except Exception:
            pass
        print("推流结束, 共发送 %d 帧" % sent[0], file=sys.stderr)
        if sent[0] > 0:
            # 本次推流成功 -> 落盘缓存, 下次直接使用减少冷启动
            save_cache(cam_idx, backend, w, h)
        return True

    # ============================================================
    # 主路径: OpenCV 采集(缓存优先 -> 指定 index -> 自动探测)
    # ============================================================
    try:
        import cv2
        has_cv = True
    except ImportError:
        has_cv = False

    if has_cv:
        cached_index = reg_read("CamIndex")
        cached_backend = reg_read("CamBackend")
        used = args.camera
        backend = "dshow"
        cap = None
        # 候选列表: 注册表缓存优先(减少冷启动探测)
        candidates = []
        if cached_index is not None and cached_backend is not None:
            try:
                candidates.append((int(cached_index), cached_backend == "dshow",
                                   "缓存 #%s(%s)" % (cached_index, cached_backend)))
            except (TypeError, ValueError):
                pass
        candidates.append((args.camera, True, "指定 #%d(DSHOW)" % args.camera))
        candidates.append((args.camera, False, "指定 #%d(默认)" % args.camera))
        for idx, dshow, label in candidates:
            for _ in range(2):
                try:
                    cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW) if dshow else cv2.VideoCapture(idx)
                except Exception:
                    cap = None
                if cap is not None and cap.isOpened():
                    used = idx
                    backend = "dshow" if dshow else "default"
                    print("摄像头 #%d 打开成功(%s, %s)" % (used, backend, label), file=sys.stderr)
                    break
                if cap is not None:
                    cap.release()
                cap = None
                time.sleep(0.3)
            if cap is not None and cap.isOpened():
                break
        if cap is None or not cap.isOpened():
            # 指定/缓存打不开 -> 自动探测
            for idx in range(8):
                cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
                if cap.isOpened():
                    used = idx
                    backend = "dshow"
                    print("自动使用 #%d (DSHOW)" % idx, file=sys.stderr)
                    break
                cap.release()
                cap = None
            if cap is None or not cap.isOpened():
                for idx in range(8):
                    cap = cv2.VideoCapture(idx)
                    if cap.isOpened():
                        used = idx
                        backend = "default"
                        print("自动使用 #%d (默认后端)" % idx, file=sys.stderr)
                        break
                    cap.release()
                    cap = None
        if cap is not None and cap.isOpened():
            if args.width > 0 and args.height > 0:
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            print("摄像头就绪: #%d %dx%d %dfps" % (used, w, h, fps), file=sys.stderr)
            ffcmd = [ff, "-hide_banner", "-loglevel", "error",
                     "-f", "rawvideo", "-pix_fmt", "bgr24",
                     "-s", "%dx%d" % (w, h), "-r", str(fps),
                     "-i", "-",
                     "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                     "-profile:v", "baseline", "-level", "3.1", "-pix_fmt", "yuv420p",
                     "-g", str(max(1, args.keyint)), "-b:v", "%dk" % bitrate,
                     "-f", "h264", "-"]
            start_h264_process(ffcmd)
            if run_stream("opencv", w, h, cap.read, used, backend):
                return
            cap.release()

    # ============================================================
    # 备选: FFmpeg dshow 直采
    # ============================================================
    devs = ffmpeg_list_dshow()
    print("DirectShow 设备(ffmpeg): %s" % devs, file=sys.stderr)
    if args.camera < len(devs):
        name = devs[args.camera]
        w = args.width or 1280
        h = args.height or 720
        print("使用摄像头 #%d: %s (ffmpeg dshow)" % (args.camera, name), file=sys.stderr)
        ffcmd = [ff, "-hide_banner", "-loglevel", "error",
                 "-f", "dshow", "-video_size", "%dx%d" % (w, h),
                 "-framerate", str(fps),
                 "-i", "video=" + name,
                 "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                 "-profile:v", "baseline", "-level", "3.1", "-pix_fmt", "yuv420p",
                 "-g", str(max(1, args.keyint)), "-b:v", "%dk" % bitrate,
                 "-f", "h264", "-"]
        start_h264_process(ffcmd)
        if run_stream("dshow", w, h, None, args.camera, "ffmpeg"):
            return

    print("无法打开摄像头", file=sys.stderr)
    sys.exit(3)


if __name__ == "__main__":
    t0 = time.time()
    main()
