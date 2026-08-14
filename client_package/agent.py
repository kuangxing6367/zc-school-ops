#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
学校希沃一体机运维管理系统 - 纯 Python 客户端 (school_agent)
替代原 Rust 服务 + 采集 exe + 常驻助手, 一个进程全部承担:

  - TCP 控制通道: 注册 -> 1s 心跳 -> 接收指令(协议与旧 Rust 客户端一致, 服务器端无需改动)
  - 指令执行: start_video/start_audio(内联采集+TCP推流) / screenshot / token_update /
              set_monitor_config / 音量 / 锁屏 / 弹窗 / 重启 / 关机 / 文件 / 脚本
  - 内联采集推流: OpenCV 采集 -> ffmpeg libx264 -> TCP 推送到媒体通道(8008)
  - 摄像头自动探测 + 注册表缓存(成功参数落盘, 下次冷启动直接使用)
  - 网关无预览消费断开推流连接 -> 自动停止推流(agent 本体保持常驻)

以用户会话常驻(HKLM/HKCU Run 自启), 因此能控制用户会话音量/弹窗/锁屏。

打包: pyinstaller --onefile --console --name school_agent --paths wsdeps \
       --add-binary "ffmpeg.exe;." agent.py
"""
import ctypes
import json
import os
import platform
import socket
import struct
import subprocess
import sys
import threading
import time
import base64
import secrets

# 客户端版本(注册时上报给服务端, 用于在线升级判定)
AGENT_VERSION = "0.0.1"

# --noconsole 打包时 stdout/stderr 为 None: 重定向到日志文件(便于诊断)
def _agent_log_path():
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "SchoolAgent")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "agent.log")


if sys.stdout is None or sys.stderr is None:
    try:
        _logf = open(_agent_log_path(), "a", encoding="utf-8")
    except Exception:
        _logf = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _logf
    if sys.stderr is None:
        sys.stderr = _logf

from Crypto.PublicKey import RSA
from Crypto.Cipher import AES, PKCS1_OAEP
from Crypto.Hash import SHA256
from Crypto.Random import get_random_bytes

# 源码调试: 自动加载 wsdeps 依赖目录(打包时 PyInstaller 已通过 --paths 内置)
_WSDEPS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wsdeps")
if os.path.isdir(_WSDEPS) and _WSDEPS not in sys.path:
    sys.path.insert(0, _WSDEPS)

SERVER_PORT = 8005
MEDIA_PORT = 8008       # 媒体通道(TCP): 推流端, 首包 JSON 鉴权 + 帧应用层加密
REG_PATH = r"SOFTWARE\SchoolAgent"
HEARTBEAT_SECS = 1
KIND_H264 = 0x02
MAX_PACKET = 1024 * 1024

# 服务器公钥(与 server_python/keys/public.pem 一致, 服务端私钥解密)
SERVER_PUB_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAnXd0d8b57TVJ+kucyoKV
uB9RHu0CeBox5M9AfFhDtsbQS8Rn3/m1WFU6LlgFJXJ+1gon1JEM/oaZbfGOcyyx
ytVtyUeZpYI9LPBniJkwZLZ1eJA8/fEaxK2pl9lcIOsxTmgLqu76g6bdj2JsaIPm
8Nvzh55TyyJsXeJRBlbG7v6qBhVTfdWZM9dxKt2wCfIvQuajXFrjgRhaGi+J+++m
K9FHPWR62N3nqrxUA86VOMU6lvVv7HCJVhAHONmqZyiRZJIHFtkTc9TGmn5sfHsl
o+dfa8Z3GO8NHqf2W2ROrsV6rP9a65VM9uzURuUHI96VBu3NcLyiKtq4ibGd0fvg
KQIDAQAB
-----END PUBLIC KEY-----"""


def rsa_encrypt(plaintext: bytes) -> bytes:
    """服务器公钥加密(注册握手)"""
    key = RSA.import_key(SERVER_PUB_KEY)
    return PKCS1_OAEP.new(key).encrypt(plaintext)


def aes_gcm_encrypt(aes_key: bytes, nonce: bytes, plaintext: bytes):
    c = AES.new(aes_key, AES.MODE_GCM, nonce=nonce)
    return c.encrypt_and_digest(plaintext)


def aes_gcm_decrypt(aes_key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes) -> bytes:
    try:
        c = AES.new(aes_key, AES.MODE_GCM, nonce=nonce)
        return c.decrypt_and_verify(ciphertext, tag)
    except Exception:
        return b""


def media_key(token: str) -> bytes:
    """媒体 token 派生帧加密密钥"""
    return SHA256.new(token.encode("utf-8")).digest()

# ============================================================
# 注册表
# ============================================================
def reg_read(name, default=None):
    try:
        import winreg
        # 32 位进程必须加 KEY_WOW64_64KEY, 否则被重定向到 WOW6432Node 读不到配置
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, REG_PATH, 0,
                           winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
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
        k = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, REG_PATH, 0,
                               winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY)
        try:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, str(value))
        finally:
            winreg.CloseKey(k)
    except Exception:
        pass


def load_config():
    return {
        "server_ip": reg_read("ServerIP", "your-server.example.com"),
        "server_port": int(reg_read("ServerPort", "8005") or 8005),
        "reg_token": reg_read("RegToken", ""),
        "sn": reg_read("HardwareSN", ""),
        "current_token": reg_read("CurrentToken", ""),
    }


def load_monitor_config():
    try:
        return json.loads(reg_read("MonitorConfig", "{}") or "{}")
    except Exception:
        return {}


# ============================================================
# ffmpeg 定位
# ============================================================
def get_ffmpeg():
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


# 编码器选择缓存: 0=soft(libx264) 1=qsv(Intel 硬编) 2=nvenc 3=amf
_ENC_CACHE = [None]


def pick_encoder(ff):
    """优先硬件编码(降低 CPU 压力, 1080p30 更流畅), 不支持则回退软编。
    仅检测到编码器还不够, 必须实际编码一帧验证(虚拟机/无驱动时 qsv 会初始化失败)"""
    if _ENC_CACHE[0] is not None:
        return _ENC_CACHE[0]
    enc = "soft"
    try:
        p = subprocess.run([ff, "-hide_banner", "-encoders"],
                           capture_output=True, timeout=10,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        out = (p.stdout + p.stderr).decode("utf-8", "ignore")
        for cand in ("qsv", "nvenc", "amf"):
            if "h264_%s" % cand in out and _test_encoder(ff, cand):
                enc = cand
                break
    except Exception:
        pass
    _ENC_CACHE[0] = enc
    print("视频编码器: %s" % enc, file=sys.stderr)
    return enc


def _test_encoder(ff, enc):
    """实际编码一帧, 验证硬件编码器真的可用(避免选了但初始化失败 -> 推流 0 帧)"""
    args = [ff, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=black:s=320x240:r=5",
            "-frames:v", "1", "-c:v", "h264_%s" % enc, "-f", "null", "-"]
    try:
        p = subprocess.run(args, capture_output=True, timeout=10,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        if p.returncode == 0:
            return True
        err = p.stderr.decode("utf-8", "ignore")
        if err.strip():
            print("硬件编码器 %s 测试失败, 跳过: %s" % (enc, err.strip().splitlines()[-1]),
                  file=sys.stderr)
        return False
    except Exception as e:
        print("硬件编码器 %s 测试异常: %s" % (enc, e), file=sys.stderr)
        return False


def encoder_args(enc, bitrate, keyint):
    """根据编码器返回 ffmpeg 编码参数(-c:v 之后的部分)"""
    if enc == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast",
                "-b:v", "%dk" % bitrate, "-g", str(keyint)]
    if enc == "nvenc":
        # 该 ffmpeg 版本的 h264_nvenc -preset 是整数(0-11), 不支持 p1 字符串;
        # 9 = llhp(超低延迟高优先级), 适合监控直播
        return ["-c:v", "h264_nvenc", "-preset", "9",
                "-b:v", "%dk" % bitrate, "-g", str(keyint)]
    if enc == "amf":
        return ["-c:v", "h264_amf", "-usage", "lowlatency", "-quality", "speed",
                "-b:v", "%dk" % bitrate, "-g", str(keyint)]
    # 软编: 保持现有参数
    return ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-profile:v", "baseline", "-level", "3.1",
            "-b:v", "%dk" % bitrate, "-g", str(keyint)]


# ============================================================
# H.264 NAL 处理
# ============================================================
def find_start_code(buf, start=0):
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
    ff = get_ffmpeg()
    try:
        p = subprocess.run([ff, "-hide_banner", "-f", "dshow", "-list_devices", "true",
                            "-i", "dummy"], capture_output=True, timeout=15,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        out = p.stdout.decode("utf-8", "ignore") + p.stderr.decode("utf-8", "ignore")
    except Exception:
        return []
    devs, in_video = [], False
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
            if name and not name.startswith("@device"):
                devs.append(name)
    return devs


def ffmpeg_list_dshow_audio():
    """枚举 DirectShow 音频设备(麦克风)名"""
    ff = get_ffmpeg()
    try:
        p = subprocess.run([ff, "-hide_banner", "-f", "dshow", "-list_devices", "true",
                            "-i", "dummy"], capture_output=True, timeout=15,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        out = p.stdout.decode("utf-8", "ignore") + p.stderr.decode("utf-8", "ignore")
    except Exception:
        return []
    devs, in_audio = [], False
    for line in out.splitlines():
        line = line.strip()
        if "audio devices" in line:
            in_audio = True
            continue
        if "video devices" in line:
            in_audio = False
            continue
        if in_audio and '"' in line:
            name = line[line.find('"') + 1:line.rfind('"')]
            if name and not name.startswith("@device"):
                devs.append(name)
    return devs


_AUDIO_DEV_CACHE = [None]


def _test_audio_open(mic):
    """验证麦克风能被 dshow 打开(避免带音频导致整个推流启动失败)"""
    ff = get_ffmpeg()
    try:
        p = subprocess.run([ff, "-hide_banner", "-loglevel", "error",
                            "-f", "dshow", "-i", "audio=" + mic,
                            "-t", "1", "-f", "null", "-"],
                           capture_output=True, timeout=6,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        return p.returncode == 0
    except Exception:
        return False


# 音频设备名打分: 排除摄像头内置麦, 优先真正的麦克风
_AUDIO_GOOD = ("microphone", "mic", "麦克风", "阵列", "array", "usb", "audio", "line")
_AUDIO_BAD = ("camera", "webcam", "cam", "摄像头", "相机", "rear", "front", "hdmi")


def _audio_score(name):
    low = name.lower()
    s = 0
    for kw in _AUDIO_BAD:
        if kw in low:
            s -= 10
    for kw in _AUDIO_GOOD:
        if kw in low:
            s += 2
    return s


def find_audio_device():
    """音频可选(注册表控制, 改完重启设备端生效):
      - DisableAudio=1 : 强制纯视频, 不带音频
      - AudioDevice=设备名 : 指定麦克风(如 "Microphone (Realtek...)")
      - 未配置 : 自动选择(排除摄像头内置麦), 无可用则纯视频
    返回设备名, 空串表示本次推流纯视频"""
    if reg_read("DisableAudio", "") == "1":
        print("注册表 DisableAudio=1, 本次推流为纯视频", file=sys.stderr)
        return ""
    specified = reg_read("AudioDevice", "")
    if specified:
        if _test_audio_open(specified):
            print("使用注册表指定音频设备: %s" % specified, file=sys.stderr)
            return specified
        print("指定音频设备打不开: %s, 本次推流为纯视频" % specified, file=sys.stderr)
        return ""
    if _AUDIO_DEV_CACHE[0] is None:
        _AUDIO_DEV_CACHE[0] = ""
        try:
            names = ffmpeg_list_dshow_audio()
            for name in sorted(names, key=_audio_score, reverse=True):
                if _test_audio_open(name):
                    _AUDIO_DEV_CACHE[0] = name
                    break
            if _AUDIO_DEV_CACHE[0]:
                print("选用音频输入设备: %s" % _AUDIO_DEV_CACHE[0], file=sys.stderr)
            else:
                print("未找到可用音频输入设备, 本次推流为纯视频", file=sys.stderr)
        except Exception:
            _AUDIO_DEV_CACHE[0] = ""
    return _AUDIO_DEV_CACHE[0]


def audio_input_args():
    """音频输入参数(放在视频输入之后作为第二个 -i); 麦克风不可用返回空"""
    mic = find_audio_device()
    if not mic:
        return []
    return ["-f", "dshow", "-i", "audio=" + mic]


# 音频编码参数(与视频流一起混入 FLV, 用户端 mpv 直接播放)
AUDIO_ENC_ARGS = ["-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "48k"]


# ============================================================
# 音量控制(COM 优先, 按键回退)
# ============================================================
class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]


CLSID_MMDeviceEnumerator = GUID(0xBCDE0395, 0xE52F, 0x467C,
                                (ctypes.c_ubyte * 8)(0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E))
IID_IMMDeviceEnumerator = GUID(0xA95664D2, 0x9614, 0x4F35,
                               (ctypes.c_ubyte * 8)(0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6))
IID_IAudioEndpointVolume = GUID(0x5CDF2C82, 0x841E, 0x4546,
                                (ctypes.c_ubyte * 8)(0x97, 0x22, 0x0C, 0xF7, 0x40, 0x78, 0x22, 0x95))
CLSCTX_ALL = 0x17
HRESULT = ctypes.c_long
BOOL_T = ctypes.c_int
FLOAT_T = ctypes.c_float
VK_VOLUME_MUTE, VK_VOLUME_DOWN, VK_VOLUME_UP = 0xAD, 0xAE, 0xAF


def _press_vk(vk, count=1):
    k = ctypes.windll.user32.keybd_event
    for _ in range(count):
        k(vk, 0, 0, 0)
        k(vk, 0, 2, 0)
        time.sleep(0.01)


def _vtbl(obj, index, restype, argtypes, args):
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.cast(vtable[index], ctypes.CFUNCTYPE(restype, ctypes.c_void_p, *argtypes))
    return fn(obj, *args)


class AudioVolume(object):
    _volume = None

    def __init__(self):
        self._ole32 = ctypes.windll.ole32
        self._ole32.CoInitialize(None)
        self._acquire()

    def _acquire(self):
        try:
            dev_enum = ctypes.c_void_p()
            hr = self._ole32.CoCreateInstance(byref(CLSID_MMDeviceEnumerator), None,
                                              CLSCTX_ALL, byref(IID_IMMDeviceEnumerator), byref(dev_enum))
            if hr != 0 or not dev_enum:
                return
            device = ctypes.c_void_p()
            hr = _vtbl(dev_enum, 4, HRESULT, [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                       (0, 0, ctypes.byref(device)))
            if hr == 0 and device:
                self._try_activate(device)
                _vtbl(device, 2, HRESULT, [], ())
            if not self._volume:
                col = ctypes.c_void_p()
                hr = _vtbl(dev_enum, 3, HRESULT,
                           [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                           (0, 1, ctypes.byref(col)))
                if hr == 0 and col:
                    cnt = ctypes.c_int()
                    if _vtbl(col, 3, HRESULT, [ctypes.POINTER(ctypes.c_int)], (ctypes.byref(cnt),)) == 0:
                        for i in range(cnt.value):
                            dev = ctypes.c_void_p()
                            if _vtbl(col, 4, HRESULT, [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)],
                                     (i, ctypes.byref(dev))) != 0 or not dev:
                                continue
                            self._try_activate(dev)
                            _vtbl(dev, 2, HRESULT, [], ())
                            if self._volume:
                                break
                    _vtbl(col, 2, HRESULT, [], ())
            _vtbl(dev_enum, 2, HRESULT, [], ())
        except Exception:
            self._volume = None

    def _try_activate(self, device):
        if self._volume:
            return
        v = ctypes.c_void_p()
        hr = _vtbl(device, 3, HRESULT,
                   [ctypes.POINTER(GUID), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                   (ctypes.byref(IID_IAudioEndpointVolume), CLSCTX_ALL, None, ctypes.byref(v)))
        if hr == 0 and v:
            self._volume = v

    def get_level(self):
        if not self._volume:
            return None
        f = FLOAT_T()
        if _vtbl(self._volume, 9, HRESULT, [ctypes.POINTER(FLOAT_T), ctypes.c_void_p],
                 (ctypes.byref(f), None)) != 0:
            return None
        return int(round(f.value * 100))

    def set_level(self, pct):
        if self._volume:
            f = FLOAT_T(max(0.0, min(1.0, pct / 100.0)))
            return _vtbl(self._volume, 7, HRESULT, [FLOAT_T, ctypes.c_void_p], (f, None)) == 0
        _press_vk(VK_VOLUME_DOWN, 50)
        time.sleep(0.1)
        _press_vk(VK_VOLUME_UP, max(1, int(pct) // 2))
        return True

    def set_mute(self, mute):
        if self._volume:
            return _vtbl(self._volume, 14, HRESULT, [BOOL_T, ctypes.c_void_p],
                         (1 if mute else 0, None)) == 0
        _press_vk(VK_VOLUME_MUTE)
        return True

    def get_mute(self):
        if not self._volume:
            return None
        b = BOOL_T()
        if _vtbl(self._volume, 15, HRESULT, [ctypes.POINTER(BOOL_T), ctypes.c_void_p],
                 (ctypes.byref(b), None)) != 0:
            return None
        return bool(b.value)

    def step(self, delta_pct):
        if self._volume:
            cur = self.get_level()
            if cur is None:
                return None
            if not self.set_level(cur + delta_pct):
                return None
            return self.get_level()
        _press_vk(VK_VOLUME_UP if delta_pct > 0 else VK_VOLUME_DOWN, max(1, abs(delta_pct) // 2))
        return None


_vol = None
_vol_lock = threading.Lock()


def get_volume():
    global _vol
    with _vol_lock:
        if _vol is None:
            _vol = AudioVolume()
        return _vol


# ============================================================
# 内联采集推流(OpenCV -> ffmpeg libx264 -> TCP)
# ============================================================
class Streamer(object):
    def __init__(self, kind, ip, sn, token, params):
        self.kind = kind
        self.ip = ip
        self.sn = sn
        self.token = token
        self.fps = max(1, int(params.get("fps") or 25))
        self.width = int(params.get("width") or 0)
        self.height = int(params.get("height") or 0)
        self.quality = int(params.get("quality") or 60)
        self.keyint = max(1, int(params.get("keyint") or 30))
        self.frames = int(params.get("frames") or 0)   # 0=持续
        # 指令指定的摄像头(-1=未指定), 优先于注册表缓存
        self.camera = int(params.get("camera") if params.get("camera") is not None else -1)
        self.bitrate = max(300, min(8000, 500 + (self.quality - 40) * 80))
        # 临时媒体 token(服务器 start_video 指令下发) + 帧加密密钥
        self.media_token = str(params.get("media_token") or "")
        self.media_key = media_key(self.media_token) if self.media_token else b""
        self.stop_evt = threading.Event()
        self.ws = None
        self.seq = [0]
        self.sent = [0]
        self.fail = [0]
        self.sps = [None]
        self.pps = [None]
        self.lock = threading.Lock()
        self.proc = [None]
        self.t0 = time.time()
        self.last_result = ""

    # ---- 摄像头打开(缓存优先 -> 指定 -> 自动探测) ----
    def open_camera(self):
        try:
            import cv2
        except ImportError:
            return None, 0, "none"
        cached_index = reg_read("CamIndex")
        cached_backend = reg_read("CamBackend")
        used, backend, cap = 0, "dshow", None
        candidates = []
        # 1) 指令明确指定的摄像头最优先(客户端改了摄像头必须生效)
        if self.camera >= 0:
            candidates.append((self.camera, True, "指令指定 #%d(DSHOW)" % self.camera))
        # 2) 缓存的摄像头(上次成功使用的)
        if cached_index is not None and cached_backend is not None:
            try:
                candidates.append((int(cached_index), cached_backend == "dshow",
                                   "缓存 #%s(%s)" % (cached_index, cached_backend)))
            except (TypeError, ValueError):
                pass
        # 3) 注册表 MonitorConfig 里的摄像头
        mc = load_monitor_config()
        cam_default = int(mc.get("camera", 0))
        candidates.append((cam_default, True, "配置 #%d(DSHOW)" % cam_default))
        candidates.append((0, True, "指定 #0(DSHOW)"))
        candidates.append((0, False, "指定 #0(默认)"))
        for idx, dshow, label in candidates:
            for _ in range(2):
                try:
                    cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW) if dshow else cv2.VideoCapture(idx)
                except Exception:
                    cap = None
                if cap is not None and cap.isOpened():
                    used, backend = idx, "dshow" if dshow else "default"
                    print("摄像头 #%d 打开成功(%s, %s)" % (used, backend, label), file=sys.stderr)
                    return cap, used, backend
                if cap is not None:
                    cap.release()
                cap = None
                time.sleep(0.3)
        for idx in range(8):  # 自动探测
            cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
            if cap.isOpened():
                print("自动使用 #%d (DSHOW)" % idx, file=sys.stderr)
                return cap, idx, "dshow"
            cap.release()
            cap = None
        for idx in range(8):
            cap = cv2.VideoCapture(idx)
            if cap.isOpened():
                print("自动使用 #%d (默认后端)" % idx, file=sys.stderr)
                return cap, idx, "default"
            cap.release()
            cap = None
        return None, 0, "none"

    # ---- TCP 推流(媒体通道 8008: 首包 JSON 鉴权 + 帧应用层 AES 加密) ----
    def connect_ws(self):
        addr = (self.ip, MEDIA_PORT)
        print("连接媒体通道: %s:%d" % addr, file=sys.stderr)
        s = socket.create_connection(addr, timeout=10)
        s.settimeout(1.0)
        auth = {"type": "pusher", "token": self.media_token, "sn": self.sn}
        self.sock_send(s, json.dumps(auth).encode("utf-8"))
        self.ws = s
        print("TCP 推流连接成功", file=sys.stderr)

    @staticmethod
    def sock_send(s, data):
        s.sendall(struct.pack(">I", len(data)) + data)

    def ws_reader(self):
        while not self.stop_evt.is_set():
            try:
                data = self.ws.recv(4)
                if not data:
                    print("网关关闭连接, 停止推流", file=sys.stderr)
                    self.stop_evt.set()
                    return
            except socket.timeout:
                continue
            except Exception as e:
                print("媒体通道断开: %s, 停止推流" % e, file=sys.stderr)
                self.stop_evt.set()
                return

    def send_frame(self, data):
        # 帧结构: [4B seq][4B ts][1B kind明文][12B nonce][16B tag][AES密文数据]
        # 加密密钥 = sha256(media_token), 预览端用同一 media_token 解密
        nonce = get_random_bytes(12)
        ct, tag = aes_gcm_encrypt(self.media_key, nonce, data)
        frame = (struct.pack(">II", self.seq[0] & 0xFFFFFFFF,
                             int(time.time() * 1000) & 0xFFFFFFFF) +
                 bytes([KIND_H264]) + nonce + tag + ct)
        try:
            self.sock_send(self.ws, frame)
            self.fail[0] = 0
        except Exception:
            self.fail[0] += 1
            if self.fail[0] >= 50:
                print("TCP 发送连续失败 %d 次, 停止推流" % self.fail[0], file=sys.stderr)
                self.stop_evt.set()
                return
        self.seq[0] += 1
        self.sent[0] += 1

    def handle_frame(self, frame):
        n, i = len(frame), 0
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
                self.sps[0] = nal
            elif ntype == 8:
                self.pps[0] = nal
            elif ntype in (1, 5):
                slice_part += nal
            i = j
        if not slice_part:
            return
        data = bytes(slice_part)
        if self.sps[0] and self.pps[0]:
            data = self.sps[0] + self.pps[0] + data
        with self.lock:
            self.send_frame(data)
            if self.sent[0] % 300 == 0:
                print("已发送 %d 帧(H.264)" % self.sent[0], file=sys.stderr)

    def reader(self):
        # FLV 是流式容器(自带时间戳), 无需按 H.264 NAL 切分, 直接按块加密发送,
        # 解码端 mpv 收到连续 FLV 字节流即可自动识别并播放
        while not self.stop_evt.is_set() and (self.frames <= 0 or self.sent[0] < self.frames):
            chunk = self.proc[0].stdout.read(65536)
            if not chunk:
                break
            with self.lock:
                self.send_frame(chunk)

    def run(self):
        """进入推流: 打开摄像头 -> ffmpeg 编码 -> TCP 推送"""
        import cv2
        ff = get_ffmpeg()
        cap, used, backend = self.open_camera()
        if cap is None:
            # 回退 ffmpeg dshow 直采
            devs = ffmpeg_list_dshow()
            print("DirectShow 设备(ffmpeg): %s" % devs, file=sys.stderr)
            mc = load_monitor_config()
            idx = int(mc.get("camera", 0))
            if idx < len(devs):
                name = devs[idx]
                w = self.width or 1280
                h = self.height or 720
                enc = pick_encoder(ff)
                audio = audio_input_args()
                cmd = ([ff, "-hide_banner", "-loglevel", "error",
                        "-f", "dshow", "-video_size", "%dx%d" % (w, h), "-framerate", str(self.fps),
                        "-i", "video=" + name] +
                       audio +
                       (["-map", "0:v", "-map", "1:a"] if audio else []) +
                       encoder_args(enc, self.bitrate, self.keyint) +
                       (AUDIO_ENC_ARGS if audio else []) +
                       ["-pix_fmt", "yuv420p", "-f", "flv", "-"])
                self.proc[0] = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                                creationflags=subprocess.CREATE_NO_WINDOW)
                self._stream_loop(1280, 720, "dshow", None, idx, "ffmpeg")
                return
            self.last_result = "无法打开摄像头"
            print(self.last_result, file=sys.stderr)
            return
        if self.width > 0 and self.height > 0:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        # 减少摄像头内部缓冲: 默认缓冲几帧会让 read() 返回旧帧, 画面延迟累积
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        # 摄像头刚打开时 cap.get() 可能返回 -1(尚未就绪), 先读一帧唤醒再取尺寸,
        # 否则 -1x-1 传给 ffmpeg 会直接编码失败(推流 0 帧)
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if w <= 0 or h <= 0:
            ok, _ = cap.read()
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if w <= 0 or h <= 0:
            w, h = self.width or 640, self.height or 480  # 最后兜底
        print("摄像头就绪: #%d %dx%d %dfps" % (used, w, h, self.fps), file=sys.stderr)
        enc = pick_encoder(ff)
        audio = audio_input_args()
        cmd = ([ff, "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "%dx%d" % (w, h), "-r", str(self.fps),
                "-i", "-"] +
               audio +
               (["-map", "0:v", "-map", "1:a"] if audio else []) +
               encoder_args(enc, self.bitrate, self.keyint) +
               (AUDIO_ENC_ARGS if audio else []) +
               ["-pix_fmt", "yuv420p", "-f", "flv", "-"])
        self.proc[0] = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
        self._stream_loop(w, h, "opencv", cap.read, used, backend)

    def _stream_loop(self, w, h, desc, feed, cam_idx, backend):
        try:
            self.connect_ws()
        except Exception as e:
            self.last_result = "TCP 连接媒体通道失败: %s" % e
            print(self.last_result, file=sys.stderr)
            self._cleanup()
            return
        threading.Thread(target=self.ws_reader, daemon=True).start()
        # reader 必须在 connect_ws 之后启动, 否则 FLV 头(流开头)会因 self.ws 未就绪而丢失
        threading.Thread(target=self.reader, daemon=True).start()
        print("FFmpeg 编码启动(%s): %dx%d %dfps bitrate=%dkbps GOP=%d" %
              (desc, w, h, self.fps, self.bitrate, self.keyint), file=sys.stderr)
        print("推流开始(FLV/TCP): %s:%d sn=%s" % (self.ip, MEDIA_PORT, self.sn), file=sys.stderr)
        last_beat, last_sent, no_send_at = time.time(), -1, None
        frame_interval = 1.0 / self.fps
        while not self.stop_evt.is_set() and (self.frames <= 0 or self.sent[0] < self.frames):
            t0 = time.time()
            if feed is not None:
                ok, frame = feed()
                if not ok:
                    time.sleep(frame_interval)
                    continue
                try:
                    self.proc[0].stdin.write(frame.tobytes())
                except (BrokenPipeError, OSError) as e:
                    print("FFmpeg 管道断开: %s" % e, file=sys.stderr)
                    break
            if self.proc[0].poll() is not None and feed is None:
                print("ffmpeg 进程退出", file=sys.stderr)
                break
            if self.sent[0] != last_sent:
                last_sent, no_send_at = self.sent[0], None
            elif no_send_at is None:
                no_send_at = time.time()
            elif time.time() - no_send_at > 8:
                print("%s 编码 8 秒无输出, 失败" % desc, file=sys.stderr)
                break
            if time.time() - last_beat > 10:
                last_beat = time.time()
                print("推流运行中: %ds 已发送 %d 帧" % (int(time.time() - self.t0), self.sent[0]), file=sys.stderr)
            # 精确节流到目标帧率(仅 opencv 采集路径; 原固定 sleep 0.05 会把 30fps 拖到 ~12fps,
            # 与 ffmpeg -r 声明错位, 导致 mpv 卡顿+追帧加速)
            if feed is not None:
                elapsed = time.time() - t0
                if elapsed < frame_interval:
                    time.sleep(frame_interval - elapsed)
        self._cleanup()
        print("推流结束, 共发送 %d 帧" % self.sent[0], file=sys.stderr)
        if self.sent[0] > 0:
            reg_write("CamIndex", str(cam_idx))
            reg_write("CamBackend", backend)
            reg_write("CamWidth", str(w))
            reg_write("CamHeight", str(h))
            reg_write("CamFps", str(self.fps))
        self.last_result = "已推流 %d 帧" % self.sent[0]

    def _cleanup(self):
        self.stop_evt.set()
        try:
            if self.proc[0] is not None:
                self.proc[0].terminate()
                self.proc[0].wait(timeout=3)
        except Exception:
            pass
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass
        self.ws = None

    def stop(self):
        self.stop_evt.set()
        self._cleanup()


# ============================================================
# 语音广播接收: winmm waveOut 流式播放 PCM(16kHz 16bit mono)
# ============================================================
def _recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def media_send_frame(s, data):
    s.sendall(struct.pack(">I", len(data)) + data)


def media_recv_frame(s):
    head = _recv_exact(s, 4)
    if head is None:
        return None
    ln = struct.unpack(">I", head)[0]
    if ln <= 0 or ln > MAX_PACKET:
        return None
    return _recv_exact(s, ln)


class AudioPlayer:
    """winmm waveOut 流式播放 PCM(16kHz 16bit mono), 无第三方依赖"""

    WHDR_DONE = 0x00000001
    WHDR_PREPARED = 0x00000002

    class WAVEFORMATEX(ctypes.Structure):
        _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort),
                    ("nSamplesPerSec", ctypes.c_uint), ("nAvgBytesPerSec", ctypes.c_uint),
                    ("nBlockAlign", ctypes.c_ushort), ("wBitsPerSample", ctypes.c_ushort),
                    ("cbSize", ctypes.c_ushort)]

    class WAVEHDR(ctypes.Structure):
        _fields_ = [("lpData", ctypes.c_void_p), ("dwBufferLength", ctypes.c_uint),
                    ("dwBytesRecorded", ctypes.c_uint), ("dwUser", ctypes.c_uint),
                    ("dwFlags", ctypes.c_uint), ("dwLoops", ctypes.c_uint),
                    ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_void_p)]

    def __init__(self, rate=16000, channels=1, bits=16, gain=None):
        self.rate, self.channels, self.bits = rate, channels, bits
        # 播放增益(默认 1.8, 用户端广播时可动态下发; 注册表 AudioGain 可覆盖 0.5~10)
        if gain is None:
            try:
                gain = float(reg_read("AudioGain", "1.8"))
            except Exception:
                gain = 1.8
        self.gain = max(0.5, min(gain, 10.0))
        self._winmm = ctypes.windll.winmm
        fmt = self.WAVEFORMATEX()
        fmt.wFormatTag = 1  # WAVE_FORMAT_PCM
        fmt.nChannels = channels
        fmt.nSamplesPerSec = rate
        fmt.nAvgBytesPerSec = rate * channels * bits // 8
        fmt.nBlockAlign = channels * bits // 8
        fmt.wBitsPerSample = bits
        self.hwo = ctypes.c_void_p()
        ret = self._winmm.waveOutOpen(ctypes.byref(self.hwo), -1,  # WAVE_MAPPER
                                      ctypes.byref(fmt), 0, 0, 0)
        if ret != 0:
            raise RuntimeError("waveOutOpen 失败: %d" % ret)
        self._busy = {}   # id(hdr) -> (buf, hdr), 保持引用防止 GC
        self._closed = False
        threading.Thread(target=self._reaper, daemon=True).start()

    def _amplify(self, data):
        """16bit PCM 软件增益(乘系数 + 削波), 数据长度不变"""
        if self.gain == 1.0 or len(data) < 2:
            return data
        import array
        n = len(data) - (len(data) % 2)
        a = array.array("h")
        a.frombytes(data[:n])
        g = self.gain
        for i in range(len(a)):
            v = int(a[i] * g)
            if v > 32767:
                v = 32767
            elif v < -32768:
                v = -32768
            a[i] = v
        return a.tobytes()

    def _refresh_gain(self):
        """动态读取注册表 AudioGain(改完几秒内生效, 无需重启)"""
        if getattr(self, "_user_gain", False):
            return  # 用户端已实时下发增益, 不再用注册表覆盖
        try:
            g = float(reg_read("AudioGain", "1.8"))
            self.gain = max(0.5, min(g, 10.0))
        except Exception:
            pass

    def play(self, data):
        if not data:
            return
        # 用户端广播流中的增益控制帧: [AUDG][float32 little-endian]
        if data[:4] == b"AUDG":
            try:
                g = struct.unpack("<f", data[4:8])[0]
                self.gain = max(0.5, min(g, 10.0))
                self._user_gain = True
                print("收到广播增益设置: x%.2f" % self.gain, file=sys.stderr)
            except Exception:
                pass
            return
        self._play_cnt = getattr(self, "_play_cnt", 0) + 1
        if self._play_cnt % 20 == 1:  # 每 20 个缓冲刷新一次增益并打印
            self._refresh_gain()
            print("音频播放: 第 %d 次, 缓冲 %d 字节, 增益 x%.1f" % (
                self._play_cnt, len(data), self.gain), file=sys.stderr)
        buf = ctypes.create_string_buffer(self._amplify(bytes(data)))
        hdr = self.WAVEHDR()
        hdr.lpData = ctypes.addressof(buf)
        hdr.dwBufferLength = len(data)
        if self._winmm.waveOutPrepareHeader(self.hwo, ctypes.byref(hdr),
                                            ctypes.sizeof(hdr)) != 0:
            return
        if self._winmm.waveOutWrite(self.hwo, ctypes.byref(hdr),
                                    ctypes.sizeof(hdr)) != 0:
            self._winmm.waveOutUnprepareHeader(self.hwo, ctypes.byref(hdr),
                                               ctypes.sizeof(hdr))
            return
        self._busy[id(hdr)] = (buf, hdr)

    def _reaper(self):
        while not self._closed:
            time.sleep(0.3)
            for key, (buf, hdr) in list(self._busy.items()):
                if hdr.dwFlags & self.WHDR_DONE:
                    try:
                        self._winmm.waveOutUnprepareHeader(self.hwo, ctypes.byref(hdr),
                                                           ctypes.sizeof(hdr))
                    except Exception:
                        pass
                    self._busy.pop(key, None)

    def close(self):
        self._closed = True
        try:
            self._winmm.waveOutReset(self.hwo)
        except Exception:
            pass
        for key, (buf, hdr) in list(self._busy.items()):
            try:
                self._winmm.waveOutUnprepareHeader(self.hwo, ctypes.byref(hdr),
                                                   ctypes.sizeof(hdr))
            except Exception:
                pass
        self._busy.clear()
        try:
            self._winmm.waveOutClose(self.hwo)
        except Exception:
            pass


# ============================================================
# 控制通道(注册 -> 心跳 -> 指令)
# ============================================================
def encode_packet(obj, aes_key=None):
    """aes_key=None -> RSA 密文(注册握手); 否则 -> AES-GCM 密文"""
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if aes_key is None:
        return struct.pack(">I", 256) + rsa_encrypt(body)   # RSA-2048 密文固定 256B
    nonce = get_random_bytes(12)
    ct, tag = aes_gcm_encrypt(aes_key, nonce, body)
    return struct.pack(">I", 12 + 16 + len(ct)) + nonce + tag + ct


def recv_packet(sock, aes_key):
    try:
        header = b""
        while len(header) < 4:
            chunk = sock.recv(4 - len(header))
            if not chunk:
                return None
            header += chunk
        n = struct.unpack(">I", header)[0]
        if n == 0 or n > MAX_PACKET:
            return None
        body = b""
        while len(body) < n:
            chunk = sock.recv(n - len(body))
            if not chunk:
                return None
            body += chunk
        if len(body) < 28:
            return None
        nonce, tag, ct = body[:12], body[12:28], body[28:]
        plain = aes_gcm_decrypt(aes_key, nonce, ct, tag)
        if not plain:
            return None
        return json.loads(plain.decode("utf-8"))
    except socket.timeout:
        raise
    except Exception:
        return None


class Agent(object):
    def __init__(self):
        self.cfg = load_config()
        self.session_token = self.cfg["current_token"]
        self.aes_key = None          # 控制通道会话密钥(RSA 握手后协商)
        self.streamer = None
        self.stream_lock = threading.Lock()
        self.stop_evt = threading.Event()
        # 语音广播: 常驻音频接收线程(设备喇叭播放教师端推来的 PCM)
        threading.Thread(target=self._audio_recv_loop, daemon=True).start()

    def start_stream(self, kind, params, max_frames=0):
        with self.stream_lock:
            if self.streamer is not None:
                self.streamer.stop()
                self.streamer = None
            if max_frames > 0:
                params = dict(params)
                params["frames"] = max_frames
            token = reg_read("CurrentToken") or self.session_token
            st = Streamer(kind, self.cfg["server_ip"], self.cfg["sn"], token, params)
            self.streamer = st
            threading.Thread(target=st.run, daemon=True).start()

    def stop_stream(self):
        with self.stream_lock:
            if self.streamer is not None:
                self.streamer.stop()
                self.streamer = None
            return "推流已停止"

    # ---- 语音广播: 常驻音频接收(设备喇叭播放教师端 PCM) ----
    def _audio_recv_loop(self):
        while not self.stop_evt.is_set():
            s = None
            player = None
            try:
                # 每次重连读最新 token(控制通道注册成功后才有效)
                token = reg_read("CurrentToken") or self.session_token
                if not token:
                    time.sleep(5)
                    continue
                s = socket.create_connection((self.cfg["server_ip"], MEDIA_PORT), timeout=10)
                s.settimeout(10)
                media_send_frame(s, json.dumps({
                    "type": "audio_recv", "sn": self.cfg["sn"], "token": token,
                }).encode("utf-8"))
                reply = media_recv_frame(s)
                if not reply:
                    raise RuntimeError("无鉴权回复")
                if reply.startswith(b"ERR:"):
                    # 启动初期控制通道尚未注册成功, token 未就绪属正常, 稍后自愈
                    print("音频鉴权未就绪(%s), 5s 后重试" % reply.decode("utf-8", "ignore"),
                          file=sys.stderr)
                    time.sleep(5)
                    continue
                try:
                    st = json.loads(reply.decode("utf-8"))
                except Exception:
                    raise RuntimeError("鉴权回复异常: %r" % reply[:40])
                if st.get("status") != "ok":
                    print("语音广播鉴权失败: %r, 10s 后重试" % st, file=sys.stderr)
                    time.sleep(10)
                    continue
                print("语音广播接收就绪(sn=%s)" % self.cfg["sn"], file=sys.stderr)
                player = AudioPlayer()
                while not self.stop_evt.is_set():
                    try:
                        data = media_recv_frame(s)
                    except socket.timeout:
                        # 广播间隙无数据属正常, 保持连接继续等
                        continue
                    if data is None:
                        break  # 对端关闭, 触发重连
                    if data:
                        player.play(data)
            except Exception as e:
                if not self.stop_evt.is_set():
                    print("语音广播接收异常: %s" % e, file=sys.stderr)
            finally:
                try:
                    if player is not None:
                        player.close()
                except Exception:
                    pass
                try:
                    if s is not None:
                        s.close()
                except Exception:
                    pass
            if self.stop_evt.is_set():
                break
            time.sleep(5)

    # ---- 指令处理 ----
    def handle_cmd(self, msg):
        cmd = msg.get("cmd")
        params = msg.get("params") or {}
        try:
            if cmd == "token_update":
                new_token = msg.get("new_token") or ""
                if new_token:
                    reg_write("CurrentToken", new_token)
                    self.session_token = new_token
                return "token 已落盘"
            if cmd in ("popup", "notify"):
                title = str(params.get("title") or "系统通知")
                text = str(params.get("message") or params.get("msg") or "通知")
                threading.Thread(target=lambda: ctypes.windll.user32.MessageBoxW(0, text, title, 0x40 | 0x1000),
                                 daemon=True).start()
                return "通知已弹出"
            if cmd == "restart":
                subprocess.Popen("shutdown.exe -r -t 3 -f", shell=True,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
                return "重启指令已执行"
            if cmd == "shutdown":
                delay = int(params.get("delay") or 0)
                subprocess.Popen("shutdown.exe -s -t %d -f" % max(0, delay), shell=True,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
                return "关机指令已执行, 延迟%d秒" % max(0, delay)
            if cmd == "lock_screen":
                ok = bool(ctypes.windll.user32.LockWorkStation())
                return "屏幕已锁定" if ok else "锁屏失败"
            if cmd == "unlock_screen":
                return "解锁受系统安全策略限制, 需交互"
            if cmd == "set_volume":
                level = max(0, min(100, int(params.get("level", 50))))
                if get_volume().set_level(level):
                    return "音量已设置为%d%%" % level
                return "音量控制不可用"
            if cmd in ("volume_up", "volume_down"):
                v = get_volume()
                lv = v.step(6 if cmd == "volume_up" else -6)
                return ("音量已%s到%d%%" % ("增大", lv)) if lv is not None else ("音量已%s" % ("增大" if cmd == "volume_up" else "减小"))
            if cmd in ("mute", "unmute"):
                if get_volume().set_mute(cmd == "mute"):
                    return "已静音" if cmd == "mute" else "已取消静音"
                return "静音控制不可用"
            if cmd == "get_volume":
                v = get_volume()
                return "level=%s muted=%s" % (v.get_level(), v.get_mute())
            if cmd in ("start_video", "start_audio", "start_monitor"):
                kind = "audio" if cmd == "start_audio" else "video"
                # media_token 由服务端放在指令顶层, 需并入 params 供 Streamer 使用
                if isinstance(params, dict):
                    params = dict(params)
                else:
                    params = {}
                params.setdefault("media_token", msg.get("media_token") or "")
                self.start_stream(kind, params)
                return "推流已启动: /%s" % kind
            if cmd == "stop_video":
                return self.stop_stream()
            if cmd == "screenshot":
                if isinstance(params, dict):
                    params = dict(params)
                else:
                    params = {}
                params.setdefault("media_token", msg.get("media_token") or "")
                self.start_stream("video", params, max_frames=10)
                return "截图指令已执行(已推帧到媒体通道)"
            if cmd == "set_monitor_config":
                reg_write("MonitorConfig", json.dumps(params, ensure_ascii=False))
                return "监控配置已保存到注册表: %s" % json.dumps(params, ensure_ascii=False)
            if cmd == "list_files":
                path = params.get("path") or "C:\\"
                try:
                    items = os.listdir(path)
                    return ",\n".join(items[:200])
                except Exception as e:
                    return "列出失败: %s" % e
            if cmd == "execute_script":
                command = params.get("command") or ""
                if not command:
                    return "命令为空"
                if _is_dangerous(command):
                    return "危险命令被拒绝"
                return _run_capture(command)
            if cmd == "list_cameras":
                return "[]"
            return "未知指令: %s" % cmd
        except Exception as e:
            return "处理异常: %s" % e

    # ---- 控制通道主循环 ----
    def control_loop(self):
        addr = (self.cfg["server_ip"], self.cfg["server_port"])
        attempt = 0
        while not self.stop_evt.is_set():
            try:
                self._serve(addr)
            except Exception as e:
                print("控制通道异常: %s" % e, file=sys.stderr)
            attempt += 1
            delay = min(attempt, 15)
            print("%d 秒后重连 (第 %d 次)" % (delay, attempt), file=sys.stderr)
            for _ in range(delay):
                if self.stop_evt.is_set():
                    return
                time.sleep(1)

    def _serve(self, addr):
        sock = socket.create_connection(addr, timeout=10)
        sock.settimeout(0.2)
        print("TCP 已连接(加密通道) %s:%d" % addr, file=sys.stderr)
        # RSA 握手: 生成随机会话密钥, 用服务器公钥加密注册包
        self.aes_key = get_random_bytes(32)
        reg = {"type": "register", "sn": self.cfg["sn"], "reg_token": self.cfg["reg_token"],
               "os_ver": platform.system(), "client_ver": AGENT_VERSION,
               "aes_key": base64.b64encode(self.aes_key).decode("utf-8")}
        sock.sendall(encode_packet(reg, None))
        sock.settimeout(5.0)  # 注册响应放宽(首次 DB 初始化可能较慢)
        try:
            resp = recv_packet(sock, self.aes_key)
        except socket.timeout:
            print("注册响应超时(5s)", file=sys.stderr)
            resp = None
        except Exception as e:
            print("注册响应异常: %r" % e, file=sys.stderr)
            resp = None
        sock.settimeout(0.2)  # 恢复短超时用于心跳循环
        if resp and resp.get("status") == "success":
            self.session_token = resp.get("token") or self.session_token
            reg_write("CurrentToken", self.session_token)
            print("注册成功(加密会话), 已取得会话 Token: %s" % self.session_token[:12], file=sys.stderr)
        else:
            err = (resp or {}).get("error", "未知错误")
            print("注册被拒绝: %s (resp=%r)" % (err, resp), file=sys.stderr)
            sock.close()
            time.sleep(3)
            return
        last_hb = time.time()
        while not self.stop_evt.is_set():
            try:
                msg = recv_packet(sock, self.aes_key)
                if msg is None:
                    break
                if msg.get("status") == "ok":
                    continue  # 心跳应答
                if msg.get("cmd"):
                    self._handle_with_reply(sock, msg)
            except socket.timeout:
                pass
            if time.time() - last_hb >= HEARTBEAT_SECS:
                try:
                    sock.sendall(encode_packet({"type": "heartbeat", "sn": self.cfg["sn"],
                                                "token": self.session_token}, self.aes_key))
                    last_hb = time.time()
                except OSError:
                    break
        try:
            sock.close()
        except Exception:
            pass

    def _handle_with_reply(self, sock, msg):
        cmd = msg.get("cmd", "")
        cmd_id = msg.get("cmd_id") or ""
        print("收到指令: %s" % cmd, file=sys.stderr)
        result = self.handle_cmd(msg)
        status = "failed" if (result.startswith("失败") or "被拒绝" in result) else "completed"
        try:
            sock.sendall(encode_packet({"type": "cmd_result", "sn": self.cfg["sn"],
                                        "cmd_id": cmd_id, "cmd_type": cmd,
                                        "cmd_status": status, "result": result}, self.aes_key))
        except Exception:
            pass


def _is_dangerous(command):
    low = command.lower()
    dangerous = ["format ", "del ", "rmdir", "rd ", "reg delete", "shutdown", "taskkill",
                 "net user", "diskpart", "cipher /w", ">nul", "cls"]
    return any(d in low for d in dangerous)


def _run_capture(command):
    try:
        p = subprocess.run(command, shell=True, capture_output=True, timeout=20,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        out = (p.stdout + p.stderr).decode("utf-8", "ignore")
        return out[:2000] or "执行完成(无输出)"
    except subprocess.TimeoutExpired:
        return "命令执行超时"
    except Exception as e:
        return "执行失败: %s" % e


# ============================================================
# 自启 + 单实例
# ============================================================
def ensure_autostart():
    try:
        import winreg
        exe = sys.executable if getattr(sys, "frozen", False) else sys.argv[0]
        cmd = '"%s"' % exe
        for root, key_path in [(winreg.HKEY_LOCAL_MACHINE,
                                r"Software\Microsoft\Windows\CurrentVersion\Run"),
                               (winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run")]:
            try:
                k = winreg.OpenKey(root, key_path, 0, winreg.KEY_SET_VALUE)
                try:
                    winreg.SetValueEx(k, "SchoolAgent", 0, winreg.REG_SZ, cmd)
                finally:
                    winreg.CloseKey(k)
                break
            except Exception:
                continue
    except Exception:
        pass


def main():
    # 单实例互斥
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW(None, False, "Global\\SchoolAgentMutex")
        if kernel32.GetLastError() == 183:
            print("已有 SchoolAgent 实例在运行, 退出", file=sys.stderr)
            return
    except Exception:
        pass
    ensure_autostart()
    print("SchoolAgent 纯 Python 客户端启动, SN=%s 服务器=%s:%d" %
          (load_config()["sn"], load_config()["server_ip"], load_config()["server_port"]), file=sys.stderr)
    agent = Agent()
    agent.control_loop()


if __name__ == "__main__":
    main()
