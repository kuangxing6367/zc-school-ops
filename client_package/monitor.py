#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
学校希沃一体机运维管理系统 - 监控推流(Python)
由 Rust 客户端拉起, 纯参数传入; 摄像头采集 -> JPEG -> UDP 分片推送到媒体网关。

用法:
  python monitor.py --ip <服务器> --sn <SN> --token <TOKEN> --camera 0 \
                    --fps 25 --width 1280 --height 720 [--frames 0]

  --ip       媒体网关地址(域名或IP), UDP 帧端口固定 8007
  --camera   摄像头索引(0 = 默认摄像头)
  --fps      帧率
  --width/--height  分辨率(0 = 摄像头默认)
  --frames   帧数: 0 = 持续推流, N = 发 N 帧后退出(截图用 1)

UDP 协议(每包):
  [4B 'SAF1'][4B sn长度][sn][4B token长度][token][4B seq][4B ts][2B 片序号][2B 总片数][1B 格式][JPEG分片]
  格式: 0x01=JPEG 0x02=H.264(C++ 工具推 H.264)
依赖: pip install opencv-python
"""
import argparse
import socket
import struct
import sys
import time

FRAME_MAGIC = b"SAF1"
UDP_CHUNK = 60000   # 单片负载上限
UDP_PORT = 8007     # 媒体网关 UDP 帧接收端口(固定)


def send_udp(sock, ip, sn, token, seq, ts, jpeg):
    """将一帧 JPEG 切成多个 UDP 分片发送(带 token 供网关鉴权, 首字节格式标记 0x01=JPEG)"""
    sn_b = sn.encode("utf-8")
    tk_b = token.encode("utf-8")
    header = FRAME_MAGIC + struct.pack(">I", len(sn_b)) + sn_b + \
        struct.pack(">I", len(tk_b)) + tk_b + \
        struct.pack(">II", seq & 0xFFFFFFFF, ts & 0xFFFFFFFF)
    body = b"\x01" + jpeg   # 1B 格式标记 + JPEG 数据
    total = max(1, (len(body) + UDP_CHUNK - 1) // UDP_CHUNK)
    for i in range(total):
        pkt = header + struct.pack(">HH", i, total) + \
            body[i * UDP_CHUNK:(i + 1) * UDP_CHUNK]
        sock.sendto(pkt, (ip, UDP_PORT))


def main():
    ap = argparse.ArgumentParser(description="SchoolAgent 监控推流")
    # 新参数
    ap.add_argument("--ip", help="媒体网关地址")
    ap.add_argument("--frames", type=int, default=0, help="帧数(0=持续)")
    # 旧 exe 兼容参数
    ap.add_argument("--server", help="媒体网关地址(旧参数, 等价 --ip)")
    ap.add_argument("--port", type=int, default=8006, help="(旧参数, 忽略)")
    ap.add_argument("--mode", default=None, help="(旧参数) video/audio=持续, screenshot=1帧")
    ap.add_argument("--sn", required=True, help="设备SN")
    ap.add_argument("--token", required=True, help="设备会话Token")
    ap.add_argument("--camera", type=int, default=0, help="摄像头索引")
    ap.add_argument("--fps", type=int, default=25, help="帧率")
    ap.add_argument("--width", type=int, default=0, help="宽度(0=默认)")
    ap.add_argument("--height", type=int, default=0, help="高度(0=默认)")
    ap.add_argument("--quality", type=int, default=60, help="JPEG质量 1-100")
    args = ap.parse_args()

    # 兼容: 新旧 exe 参数合并
    args.ip = args.ip or args.server
    if not args.ip:
        print("缺少 --ip/--server, 退出", file=sys.stderr)
        sys.exit(1)
    if args.mode is not None and args.frames == 0:
        args.frames = 1 if args.mode == "screenshot" else 0

    try:
        import cv2
    except ImportError:
        print("缺少 opencv-python, 请执行: pip install opencv-python", file=sys.stderr)
        sys.exit(2)

    # 优先 DirectShow 后端(摄像头更稳), 失败回退默认后端
    cap = None
    for _ in range(3):
        cap = cv2.VideoCapture(args.camera, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(args.camera)
        if cap.isOpened():
            break
        cap.release()
        cap = None
        time.sleep(1)
    if cap is None or not cap.isOpened():
        print("无法打开摄像头 index=%d, 退出" % args.camera, file=sys.stderr)
        sys.exit(3)
    if args.width > 0 and args.height > 0:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.height)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    print("推流开始: %s:%d sn=%s camera=%d %dx%d %dfps frames=%d" % (
        args.ip, UDP_PORT, args.sn, args.camera, args.width, args.height,
        args.fps, args.frames), file=sys.stderr)

    seq, sent, interval = 0, 0, 1.0 / max(1, args.fps)
    while args.frames <= 0 or seq < args.frames:
        ok, frame = cap.read()
        if not ok:
            time.sleep(interval)
            continue
        ok2, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, args.quality])
        if not ok2:
            continue
        try:
            send_udp(sock, args.ip, args.sn, args.token, seq,
                     int(time.time() * 1000) & 0xFFFFFFFF, buf.tobytes())
        except OSError as e:
            print("UDP 发送失败: %s" % e, file=sys.stderr)
            break
        seq += 1
        sent += 1
        if sent % 300 == 0:
            print("已发送 %d 帧" % sent, file=sys.stderr)
        time.sleep(interval)

    cap.release()
    print("推流结束, 共发送 %d 帧" % sent, file=sys.stderr)


if __name__ == "__main__":
    main()
