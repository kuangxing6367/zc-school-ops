# -*- coding: utf-8 -*-
"""
学校希沃一体机运维管理系统 - 统一 Python 服务端 (单进程)
合并原: Python 控制网关(8005) + Node.js 媒体网关(8006/8007) 为单一 asyncio 进程。

服务:
  1. TCP 8005  设备控制通道: 注册 / 心跳(1s) / 指令下发(轮询 task_queue), RSA 握手 + AES-GCM
  2. TCP 8008  媒体通道: 推流端/预览端, 首包 JSON 鉴权(临时token), 帧应用层加密
  3. HTTP 8006 /screenshot 截图接口(最近帧)
  4. UDP 8007  兼容旧采集端(SAF1 分片帧): 重组 -> 转发/缓存, 无消费回 STOP

依赖: pycryptodome + pymysql (存储: MySQL)
运行: python main.py   (MCSM 托管)
"""
import asyncio
import hashlib
import json
import logging
import logging.handlers
import os
import re
import secrets
import socket
import struct
import threading
import time
from urllib.parse import parse_qs

from Crypto.PublicKey import RSA
from Crypto.Cipher import AES, PKCS1_OAEP
from Crypto.Hash import SHA256
from Crypto.Random import get_random_bytes
import pymysql

# ============================================================
# 配置区(部署时按实际环境修改)
# ============================================================
# MySQL 存储(通过环境变量配置, 便于部署; 缺省按实际环境)
MYSQL_HOST = os.environ.get("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.environ.get("MYSQL_PORT", "3306"))
MYSQL_USER = os.environ.get("MYSQL_USER", "school_monitor")
MYSQL_PASSWORD = os.environ.get("MYSQL_PASSWORD", "CHANGE_ME")
MYSQL_DB = os.environ.get("MYSQL_DB", "school_monitor")
# 注册密钥(设备端 RegToken 需一致)与超管初始密码, 部署时务必通过环境变量修改
REGISTER_KEY = os.environ.get("REGISTER_KEY", "CHANGE_ME")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")  # 首次播种用, 上线后请立即修改
TCP_HOST = "0.0.0.0"
TCP_PORT = 8005          # 设备控制通道(RSA握手 + AES-GCM)
WSS_PORT = 8006          # HTTP /screenshot 截图接口
MEDIA_PORT = 8008        # 媒体通道(TCP): 推流端/预览端, 帧应用层加密
UDP_PORT = 8007          # 兼容旧 UDP 采集端
HEARTBEAT_INTERVAL = 5
OFFLINE_TIMEOUT = 15
POLL_INTERVAL = 2
MAX_PACKET = 1024 * 1024
TOKEN_HEX_LEN = 64
FRAME_MAX = 2 * 1024 * 1024   # 单帧上限
IDLE_GRACE_MS = 15000         # 无 viewer/截图消费宽限, 超时断开推流端
VIEWER_TIMEOUT = 30           # viewer 无帧 30s 主动断开

# RSA 密钥(首次启动生成; 公钥导出到 keys/public.pem 供设备内置)
KEYS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keys")
RSA_KEY_FILE = os.path.join(KEYS_DIR, "server_rsa.pem")
PUB_KEY_FILE = os.path.join(KEYS_DIR, "public.pem")

_rsa_key = None


def get_rsa_key():
    """加载/生成服务器 RSA 私钥, 导出公钥供设备内置"""
    global _rsa_key
    if _rsa_key is not None:
        return _rsa_key
    os.makedirs(KEYS_DIR, exist_ok=True)
    if os.path.isfile(RSA_KEY_FILE):
        with open(RSA_KEY_FILE, "rb") as f:
            _rsa_key = RSA.import_key(f.read())
    else:
        _rsa_key = RSA.generate(2048)
        with open(RSA_KEY_FILE, "wb") as f:
            f.write(_rsa_key.export_key())
    with open(PUB_KEY_FILE, "wb") as f:
        f.write(_rsa_key.publickey().export_key())
    _logger.info("RSA 密钥就绪: %s (公钥已导出 %s)", RSA_KEY_FILE, PUB_KEY_FILE)
    return _rsa_key


def rsa_decrypt(ciphertext: bytes) -> bytes:
    """服务器私钥解密(设备注册握手用)"""
    key = get_rsa_key()
    try:
        return PKCS1_OAEP.new(key).decrypt(ciphertext)
    except Exception:
        return b""


def aes_gcm_decrypt(aes_key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes) -> bytes:
    try:
        c = AES.new(aes_key, AES.MODE_GCM, nonce=nonce)
        return c.decrypt_and_verify(ciphertext, tag)
    except Exception:
        return b""


def aes_gcm_encrypt(aes_key: bytes, nonce: bytes, plaintext: bytes) -> (bytes, bytes):
    c = AES.new(aes_key, AES.MODE_GCM, nonce=nonce)
    ct, tag = c.encrypt_and_digest(plaintext)
    return ct, tag


def media_key(token: str) -> bytes:
    """媒体 token 派生帧加密密钥(AES-256)"""
    return SHA256.new(token.encode("utf-8")).digest()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

# ============================================================
# 日志
# ============================================================
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
_logger = logging.getLogger("school-server")
_fh = logging.handlers.RotatingFileHandler(
    os.path.join(LOG_DIR, "server.log"), maxBytes=10 * 1024 * 1024,
    backupCount=5, encoding="utf-8")
_fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
_logger.addHandler(_fh)


def log(*args):
    _logger.info(" ".join(str(a) for a in args))


# ============================================================
# 数据库(MySQL; 首次运行自动建库建表 + 播种默认数据)
# ============================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  id INT AUTO_INCREMENT PRIMARY KEY,
  sn VARCHAR(128) UNIQUE NOT NULL,
  reg_token VARCHAR(255), os_ver VARCHAR(255), ip_address VARCHAR(64),
  session_status VARCHAR(32) DEFAULT 'offline',
  current_token VARCHAR(255), last_heartbeat VARCHAR(64),
  name VARCHAR(255) DEFAULT '', grade VARCHAR(255) DEFAULT '', classroom VARCHAR(255) DEFAULT '',
  monitor_config TEXT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS tokens (
  id INT AUTO_INCREMENT PRIMARY KEY,
  sn VARCHAR(128) NOT NULL, token VARCHAR(255) NOT NULL,
  status VARCHAR(32) DEFAULT 'active',
  rotated_at VARCHAR(64), expired_at VARCHAR(64),
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS web_sessions (
  id INT AUTO_INCREMENT PRIMARY KEY,
  token VARCHAR(255), user_id INT, expires_at VARCHAR(64)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS users (
  id INT AUTO_INCREMENT PRIMARY KEY,
  username VARCHAR(128) UNIQUE NOT NULL,
  password VARCHAR(255) NOT NULL,
  display_name VARCHAR(255),
  role VARCHAR(32) DEFAULT 'teacher',
  grade VARCHAR(255) DEFAULT '',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS task_queue (
  id INT AUTO_INCREMENT PRIMARY KEY,
  sn VARCHAR(128) NOT NULL, cmd_type VARCHAR(64), payload TEXT,
  status VARCHAR(32) DEFAULT 'pending',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS command_logs (
  id INT AUTO_INCREMENT PRIMARY KEY,
  cmd_id VARCHAR(64), sn VARCHAR(128), cmd_type VARCHAR(64), status VARCHAR(32),
  result TEXT, executed_at VARCHAR(64),
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS audit_log (
  id INT AUTO_INCREMENT PRIMARY KEY,
  username VARCHAR(128), action VARCHAR(64), detail TEXT, ip_address VARCHAR(64),
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS system_config (
  id INT AUTO_INCREMENT PRIMARY KEY,
  config_key VARCHAR(128) UNIQUE, config_value TEXT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS scheduled_tasks (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(255) DEFAULT '', sn VARCHAR(128) NOT NULL, cmd VARCHAR(64) NOT NULL,
  params TEXT,
  hour INT DEFAULT 0, minute INT DEFAULT 0,
  weekdays VARCHAR(255) DEFAULT '',
  enabled INT DEFAULT 1,
  last_run VARCHAR(64),
  created_by VARCHAR(128), created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS custom_commands (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(255) DEFAULT '', command TEXT,
  enabled INT DEFAULT 1,
  created_by VARCHAR(128), created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS user_devices (
  id INT AUTO_INCREMENT PRIMARY KEY,
  user_id INT NOT NULL,
  sn VARCHAR(128) NOT NULL,
  UNIQUE KEY uk_user_sn (user_id, sn)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

# 用 RLock(可重入): fetch_one 等持锁初始化时, _connect 内部 _execute_raw/_scalar 会再次加锁,
# 普通 Lock 不可重入会导致同线程死锁
_db_lock = threading.RLock()

# 参数占位符转换: SQLite '?' -> MySQL '%s'
_QMARK_RE = re.compile(r"\?")
_SQLITE_DT_RE = re.compile(r"datetime\('now','localtime','\+30 days'\)")
_SQLITE_NOW_RE = re.compile(r"datetime\('now','localtime'\)")
# MySQL 时间表达式: % 必须写成 %%(pymysql execute 内部用 sql % args 格式化, %% 还原为 %)
NOW_LOCAL = "DATE_FORMAT(NOW(), '%%Y-%%m-%%d %%H:%%i:%%s')"
NOW_LOCAL_P30D = "DATE_FORMAT(DATE_ADD(NOW(), INTERVAL 30 DAY), '%%Y-%%m-%%d %%H:%%i:%%s')"


def _mysql_sql(sql):
    """把 SQLite 方言转换成 MySQL 方言(占位符/返回行数限制), 业务 SQL 无需改动"""
    sql = _QMARK_RE.sub("%s", sql)
    # sqlite 行数上限 "LIMIT -1" -> MySQL 不支持, 去掉
    sql = sql.replace(" LIMIT -1", "")
    # sqlite 时间函数 -> MySQL 表达式
    sql = _SQLITE_DT_RE.sub(NOW_LOCAL_P30D, sql)
    sql = _SQLITE_NOW_RE.sub(NOW_LOCAL, sql)
    return sql


class DB:
    _pool = None
    _connected = False

    @classmethod
    def _new_conn(cls):
        return pymysql.connect(
            host=MYSQL_HOST, port=MYSQL_PORT, user=MYSQL_USER,
            password=MYSQL_PASSWORD, database=MYSQL_DB, charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor, autocommit=True)

    @classmethod
    def _connect(cls):
        if cls._pool is None:
            import queue
            cls._pool = queue.Queue(maxsize=16)
            try:
                conn = cls._new_conn()
                cls._pool.put(conn)
                cls._connected = True
            except Exception as e:
                _logger.error("MySQL 连接失败: %s", e)
                raise
            try:
                for stmt in SCHEMA.split(";"):
                    stmt = stmt.strip()
                    if stmt:
                        cls._execute_raw(stmt)
            except Exception as e:
                _logger.error("MySQL 建表失败: %s", e)
            cls._seed()
            _logger.info("MySQL 数据库就绪: %s@%s:%d/%s", MYSQL_USER, MYSQL_HOST, MYSQL_PORT, MYSQL_DB)
        try:
            conn = cls._pool.get(timeout=10)
        except Exception:
            # 池空(理论不应发生): 重建连接, 避免死锁
            conn = cls._new_conn()
        try:
            # 只探测不断线; reconnect=True 在 pymysql 2.x 会无条件重连,
            # MySQL 8 caching_sha2_password 下重连可能卡死在 socket
            conn.ping(reconnect=False)
        except Exception:
            # 连接已断: 丢弃旧连接, 手动新建(避免内部重连卡死)
            try:
                conn.close()
            except Exception:
                pass
            conn = cls._new_conn()
        return conn

    @classmethod
    def _put(cls, conn):
        try:
            cls._pool.put(conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    @classmethod
    def _execute_raw(cls, sql, args=()):
        with _db_lock:
            conn = cls._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(_mysql_sql(sql), args)
                conn.commit()
            finally:
                cls._put(conn)

    @classmethod
    def _seed(cls):
        """首次启动播种: 默认注册密钥 + 超管账号(密码取环境变量 ADMIN_PASSWORD)"""
        try:
            n = cls._scalar("SELECT COUNT(*) FROM system_config WHERE config_key='register_key'")
            if not n:
                cls._execute_raw("INSERT INTO system_config (config_key, config_value) VALUES (%s, %s)",
                                 ("register_key", REGISTER_KEY))
            n = cls._scalar("SELECT COUNT(*) FROM users")
            if not n:
                cls._execute_raw(
                    "INSERT INTO users (username, password, display_name, role, grade) VALUES (%s, %s, %s, 'super', '')",
                    ("admin", hashlib.sha256(ADMIN_PASSWORD.encode("utf-8")).hexdigest(), "超级管理员"))
            else:
                cls._execute_raw(
                    "UPDATE users SET role='super' WHERE username='admin' AND role='teacher' AND (grade IS NULL OR grade='')")
        except Exception as e:
            _logger.error("数据库播种失败: %s", e)

    @classmethod
    def _scalar(cls, sql, args=()):
        with _db_lock:
            conn = cls._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(_mysql_sql(sql), args)
                    row = cur.fetchone()
                    if not row:
                        return None
                    return list(row.values())[0]
            except Exception as e:
                _logger.error("DB 标量查询失败: %s | SQL: %s", e, sql)
                return None
            finally:
                cls._put(conn)

    @classmethod
    def fetch_one(cls, sql, args=()):
        with _db_lock:
            conn = cls._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(_mysql_sql(sql), args)
                    return cur.fetchone()
            except Exception as e:
                _logger.error("DB 查询失败: %s | SQL: %s", e, sql)
                return None
            finally:
                cls._put(conn)

    @classmethod
    def fetch_all(cls, sql, args=()):
        with _db_lock:
            conn = cls._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(_mysql_sql(sql), args)
                    return cur.fetchall()
            except Exception as e:
                _logger.error("DB 批量查询失败: %s | SQL: %s", e, sql)
                return []
            finally:
                cls._put(conn)

    @classmethod
    def execute(cls, sql, args=()):
        with _db_lock:
            conn = cls._connect()
            try:
                with conn.cursor() as cur:
                    cur.execute(_mysql_sql(sql), args)
                conn.commit()
                return cur.rowcount
            except Exception as e:
                _logger.error("DB 执行失败: %s | SQL: %s", e, sql)
                return 0
            finally:
                cls._put(conn)


# ============================================================
# 控制通道协议
# ============================================================
def encode_packet(obj: dict) -> bytes:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return struct.pack(">I", len(body)) + body


async def read_packet(reader: asyncio.StreamReader, aes_key: bytes = None):
    """读取一个完整数据包。
    aes_key=None 时按 RSA 密文解析(注册握手); 否则按 AES-GCM 密文解析。
    返回 (dict, aes_key) 或 None。"""
    try:
        header = await asyncio.wait_for(reader.readexactly(4), timeout=30)
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
        return None
    length = struct.unpack(">I", header)[0]
    if length <= 0 or length > MAX_PACKET:
        return None
    try:
        body = await asyncio.wait_for(reader.readexactly(length), timeout=30)
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
        return None
    if aes_key is None:
        # RSA 握手包: 明文 = JSON {sn, reg_token, os_ver, aes_key: b64}
        plain = rsa_decrypt(body)
        if not plain:
            _logger.warning("RSA 握手包解密失败: len=%d", length)
            return None
        try:
            msg = json.loads(plain.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            _logger.warning("RSA 握手包 JSON 解析失败: %s", e)
            return None
        ak = msg.get("aes_key") or ""
        import base64
        try:
            aes_key = base64.b64decode(ak)
        except Exception as e:
            _logger.warning("aes_key 解码失败: %s", e)
            aes_key = None
        if not aes_key or len(aes_key) != 32:
            _logger.warning("aes_key 长度非法: %s", len(aes_key) if aes_key else 0)
            return None
        return (msg, aes_key)
    else:
        if len(body) < 28:
            return None
        nonce, tag, ct = body[:12], body[12:28], body[28:]
        plain = aes_gcm_decrypt(aes_key, nonce, ct, tag)
        if not plain:
            return None
        try:
            msg = json.loads(plain.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return (msg, aes_key)


async def _safe_send(writer, obj, aes_key: bytes = None) -> bool:
    try:
        if aes_key is None:
            writer.write(encode_packet(obj))
        else:
            nonce = get_random_bytes(12)
            ct, tag = aes_gcm_encrypt(aes_key, nonce, json.dumps(obj, ensure_ascii=False).encode("utf-8"))
            writer.write(struct.pack(">I", 12 + 16 + len(ct)) + nonce + tag + ct)
        await writer.drain()
        return True
    except (ConnectionError, OSError):
        return False


def generate_token() -> str:
    return secrets.token_hex(TOKEN_HEX_LEN // 2)


# ============================================================
# 设备控制通道(注册/心跳/指令)
# ============================================================
active_devices = {}          # sn -> {"writer", "token", "last_heartbeat"}
_blacklist_tokens = set()
_devices_lock = threading.Lock()


def handle_register(msg: dict, writer, addr, aes_key: bytes) -> str:
    sn = str(msg.get("sn") or "").strip()
    reg_token = str(msg.get("reg_token") or "").strip()
    os_ver = str(msg.get("os_ver") or "").strip()
    _logger.info("注册请求: sn=%s reg_token=%s aes_key_len=%s", sn, reg_token,
                 len(aes_key) if aes_key else 0)
    if not sn or not reg_token or not aes_key:
        _logger.warning("注册参数缺失: sn=%s reg_token=%s", sn, reg_token)
        asyncio.ensure_future(_safe_send(writer, {"status": "error", "error": "注册参数缺失"}, aes_key))
        return "参数缺失"
    device = DB.fetch_one(
        "SELECT id, sn, reg_token, current_token, session_status FROM devices WHERE sn=?", (sn,))
    if not device:
        try:
            row = DB.fetch_one(
                "SELECT config_value FROM system_config WHERE config_key='register_key'")
            register_key = str(row.get("config_value") or "") if row else ""
        except Exception:
            register_key = ""
        if not register_key:
            asyncio.ensure_future(_safe_send(writer, {"status": "error", "error": "服务器未配置注册密钥"}))
            return "未授权"
        if reg_token != register_key:
            asyncio.ensure_future(_safe_send(writer, {"status": "error", "error": "注册密钥错误"}))
            return "未授权"
        try:
            DB.execute(
                "INSERT INTO devices (sn, reg_token, os_ver, ip_address, session_status, last_heartbeat) "
                "VALUES (?, ?, ?, ?, 'online', datetime('now','localtime'))", (sn, reg_token, os_ver, addr[0]))
            DB.execute(
                "INSERT INTO audit_log (username, action, detail, ip_address) "
                "VALUES ('system', 'device_auto_register', ?, ?)", (sn, addr[0]))
        except Exception as e:
            _logger.error("自动注册入库失败: %s", e)
            asyncio.ensure_future(_safe_send(writer, {"status": "error", "error": "自动注册失败"}))
            return "自动注册失败"
        device = DB.fetch_one(
            "SELECT id, sn, reg_token, current_token, session_status FROM devices WHERE sn=?", (sn,))
        if not device:
            asyncio.ensure_future(_safe_send(writer, {"status": "error", "error": "设备未授权"}))
            return "未授权"
    else:
        if reg_token != str(device.get("reg_token") or ""):
            asyncio.ensure_future(_safe_send(writer, {"status": "error", "error": "reg_token 不匹配"}))
            return "未授权"
    with _devices_lock:
        old = active_devices.get(sn)
        if old and old["writer"] is not writer:
            try:
                old["writer"].close()
            except Exception:
                pass
    token = generate_token()
    if device.get("current_token"):
        DB.execute(
            "UPDATE tokens SET status='rotated', rotated_at=datetime('now','localtime') WHERE token=? AND status='active'",
            (device["current_token"],))
    DB.execute("INSERT INTO tokens (sn, token, status) VALUES (?, ?, 'active')", (sn, token))
    DB.execute(
        "UPDATE devices SET current_token=?, os_ver=?, ip_address=?, session_status='online', last_heartbeat=datetime('now','localtime') WHERE sn=?",
        (token, os_ver or device.get("os_ver") or "", addr[0], sn))
    with _devices_lock:
        active_devices[sn] = {"writer": writer, "token": token,
                              "aes_key": aes_key, "last_heartbeat": time.time()}
    _logger.info("设备注册成功(加密会话): sn=%s token=%s... from %s", sn, token[:12], addr[0])
    DB.execute(
        "INSERT INTO audit_log (username, action, detail, ip_address) "
        "VALUES ('system', 'device_register', ?, ?)", (sn, addr[0]))
    asyncio.ensure_future(_safe_send(writer, {"status": "success", "token": token}, aes_key))
    return "ok"


def handle_heartbeat(msg: dict, writer, addr) -> str:
    sn = str(msg.get("sn") or "").strip()
    token = str(msg.get("token") or "").strip()
    if not sn or not token:
        return "参数缺失"
    with _devices_lock:
        entry = active_devices.get(sn)
        if not entry or entry["token"] != token:
            return "token无效"
        entry["last_heartbeat"] = time.time()
        ak = entry.get("aes_key")
    DB.execute(
        "UPDATE devices SET session_status='online', last_heartbeat=datetime('now','localtime'), ip_address=? "
        "WHERE sn=?", (addr[0], sn))
    asyncio.ensure_future(_safe_send(writer, {"status": "ok"}, ak))
    return "ok"


async def handle_conn(reader, writer):
    addr = writer.get_extra_info("peername")
    _logger.info("设备 TCP 连接: %s", addr)
    aes_key = None
    try:
        while True:
            resp = await read_packet(reader, aes_key)
            if resp is None:
                break
            msg, aes_key = resp
            mtype = msg.get("type", "")
            if mtype == "register":
                handle_register(msg, writer, addr, aes_key)
            elif mtype == "heartbeat":
                handle_heartbeat(msg, writer, addr)
            elif mtype == "token_received":
                sn = str(msg.get("sn") or "").strip()
                DB.execute("INSERT INTO audit_log (username, action, detail, ip_address) "
                           "VALUES ('system', 'token_received', ?, ?)", (sn, addr[0]))
            elif mtype == "cmd_result":
                sn = str(msg.get("sn") or "").strip()
                cmd_id = str(msg.get("cmd_id") or "").strip()
                cmd_status = str(msg.get("cmd_status") or "completed").strip()
                result = str(msg.get("result") or "")[:4000]
                st = cmd_status if cmd_status in ("completed", "failed", "timeout", "executing") else "completed"
                if cmd_id:
                    DB.execute(
                        "UPDATE command_logs SET status=?, result=?, executed_at=datetime('now','localtime') WHERE cmd_id=?",
                        (st, result, cmd_id))
                    _logger.info("指令结果回写: cmd_id=%s sn=%s status=%s", cmd_id, sn, cmd_status)
                else:
                    cmd_type = str(msg.get("cmd_type") or "").strip()
                    rid = DB.fetch_one(
                        "SELECT id FROM command_logs WHERE sn=? AND cmd_type=? "
                        "AND status IN ('pending','sent') ORDER BY id DESC LIMIT 1", (sn, cmd_type))
                    if rid:
                        DB.execute(
                            "UPDATE command_logs SET status=?, result=?, executed_at=datetime('now','localtime') WHERE id=?",
                            (st, result, rid["id"]))
            else:
                _logger.warning("未知消息类型: %s from %s", mtype, addr)
    except (ConnectionError, OSError) as e:
        _logger.info("连接异常断开 %s: %s", addr, e)
    except Exception as e:
        _logger.error("连接处理异常 %s: %s", addr, e)
    finally:
        try:
            writer.close()
        except Exception:
            pass
        with _devices_lock:
            for sn, entry in list(active_devices.items()):
                if entry["writer"] is writer:
                    del active_devices[sn]
                    DB.execute(
                        "UPDATE devices SET session_status='offline', last_heartbeat=datetime('now','localtime') WHERE sn=?", (sn,))


async def poll_task_queue():
    while True:
        try:
            await asyncio.sleep(POLL_INTERVAL)
            rows = DB.fetch_all(
                "SELECT id, sn, cmd_type, payload FROM task_queue "
                "WHERE status='pending' ORDER BY id ASC LIMIT 200")
            for row in rows:
                sn = row["sn"]
                cmd_type = row["cmd_type"]
                payload = row["payload"]
                if payload is not None and not isinstance(payload, dict):
                    try:
                        payload = json.loads(payload)
                    except (ValueError, TypeError):
                        payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                with _devices_lock:
                    entry = active_devices.get(sn)
                if not entry:
                    continue
                cmd = {"cmd": cmd_type}
                if isinstance(payload, dict):
                    cmd["params"] = payload
                if cmd_type == "popup":
                    cmd["msg"] = payload.get("msg", "")
                elif cmd_type == "notify":
                    cmd["msg"] = payload.get("message", "")
                    cmd["title"] = payload.get("title", "系统通知")
                elif cmd_type == "set_volume":
                    cmd["level"] = payload.get("level", 50)
                elif cmd_type == "token_update":
                    cmd["new_token"] = payload.get("new_token", "")
                    new_tk = payload.get("new_token", "")
                    if new_tk:
                        DB.execute(
                            "UPDATE tokens SET status='rotated', rotated_at=datetime('now','localtime') "
                            "WHERE token=? AND status='active'", (entry["token"],))
                        DB.execute(
                            "INSERT INTO tokens (sn, token, status) VALUES (?, ?, 'active')",
                            (sn, new_tk))
                if cmd_type in ("start_video", "start_audio", "start_monitor", "screenshot"):
                    # 临时媒体 token: 随指令下发, 设备用它连媒体通道推流, 会话结束(断开)即废弃
                    # viewer 触发自动推流时 payload 已带 media_token, 直接复用
                    media_tk = payload.get("media_token") if isinstance(payload, dict) else None
                    if not media_tk:
                        media_tk = generate_token()
                        DB.execute(
                            "INSERT INTO tokens (sn, token, status) VALUES (?, ?, 'active')",
                            (sn, media_tk))
                    cmd["media_token"] = media_tk
                sent = await _safe_send(entry["writer"], cmd, entry.get("aes_key"))
                if sent:
                    DB.execute("UPDATE task_queue SET status='sent' WHERE id=?", (row["id"],))
                    # SQLite 不支持 UPDATE...ORDER BY LIMIT, 两段式更新 command_logs
                    rid = DB.fetch_one(
                        "SELECT id FROM command_logs WHERE sn=? AND cmd_type=? AND status='pending' "
                        "ORDER BY id DESC LIMIT 1", (sn, cmd_type))
                    if rid:
                        DB.execute("UPDATE command_logs SET status='sent' WHERE id=?", (rid["id"],))
                    _logger.info("指令已下发: id=%s sn=%s cmd=%s", row["id"], sn, cmd_type)
        except Exception as e:
            _logger.error("任务队列轮询异常: %s", e)


async def offline_checker():
    while True:
        try:
            await asyncio.sleep(OFFLINE_TIMEOUT)
            now = time.time()
            expired = []
            with _devices_lock:
                for sn, entry in list(active_devices.items()):
                    if now - entry["last_heartbeat"] > OFFLINE_TIMEOUT:
                        expired.append((sn, entry))
                        _blacklist_tokens.add(entry["token"])
            for sn, entry in expired:
                with _devices_lock:
                    active_devices.pop(sn, None)
                try:
                    entry["writer"].close()
                except Exception:
                    pass
                DB.execute(
                    "UPDATE devices SET session_status='offline' WHERE sn=?", (sn,))
                _logger.warning("心跳超时(%ds)标记离线并拉黑 Token: sn=%s", OFFLINE_TIMEOUT, sn)
        except Exception as e:
            _logger.error("离线检测异常: %s", e)


# ============================================================
# 媒体网关(WSS/WS: 推流端 + 预览端)
# ============================================================
# ============================================================
# 媒体通道(TCP 8008): 帧协议 [4B len][body]
#   body = [4B seq][4B ts][1B kind][payload(加密)]
# 鉴权包(首包) = JSON {"type":"pusher"|"viewer","token":"...","sn":"..."}
# ============================================================
class Conn:
    """TCP 连接封装: [4B 长度][数据] 帧收发"""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.closed = False

    async def send(self, data: bytes):
        if self.closed:
            raise ConnectionError("closed")
        self.writer.write(struct.pack(">I", len(data)) + data)
        await self.writer.drain()

    async def recv(self) -> bytes:
        header = await self.reader.readexactly(4)
        n = struct.unpack(">I", header)[0]
        if n <= 0 or n > FRAME_MAX:
            return b""
        return await self.reader.readexactly(n)

    def close(self):
        self.closed = True
        try:
            self.writer.close()
        except Exception:
            pass


viewers = {}      # sn -> {conn: last_seen}
pushers = {}      # sn -> set[conn]
last_frames = {}  # sn -> (buf, ts, kind)
sn_active = {}    # sn -> last consume ts (viewer 连接 / screenshot)
audio_recvs = {}  # sn -> set[conn]  (设备端语音广播接收连接)
bcasters = {}     # target_sn -> set[conn] (教师端语音广播推送连接)

_ws_lock = threading.Lock()


def touch_active(sn):
    sn_active[sn] = time.time()


async def validate_token(token):
    if not token:
        return None
    # 临时媒体 token(推流端, 会话结束即废弃)
    row = DB.fetch_one("SELECT sn FROM tokens WHERE token=? AND status='active' LIMIT 1", (token,))
    if row:
        return ("pusher", row["sn"])
    # Web 会话 token(预览端)
    sess = DB.fetch_one(
        "SELECT user_id FROM web_sessions WHERE token=? AND expires_at > datetime('now','localtime') LIMIT 1", (token,))
    if sess:
        return ("viewer", None)
    return None


def add_pusher(sn, conn):
    with _ws_lock:
        pushers.setdefault(sn, set()).add(conn)


def remove_pusher(sn, conn):
    with _ws_lock:
        s = pushers.get(sn)
        if s:
            s.discard(conn)
            if not s:
                pushers.pop(sn, None)


def add_viewer(sn, conn):
    with _ws_lock:
        viewers.setdefault(sn, {})[conn] = time.time()
    touch_active(sn)


def remove_viewer(sn, conn):
    with _ws_lock:
        d = viewers.get(sn)
        if d:
            d.pop(conn, None)
            if not d:
                viewers.pop(sn, None)
                _logger.info("前端取消订阅: sn=%s", sn)


async def disconnect_pushers(sn, reason):
    with _ws_lock:
        s = list(pushers.get(sn) or [])
    if not s:
        return
    last_frames.pop(sn, None)
    for p in s:
        try:
            p.close()
        except Exception:
            pass
    _logger.info("无预览消费, 已断开推流端连接: sn=%s (%s)", sn, reason)


async def media_handler(reader, writer):
    conn = Conn(reader, writer)
    addr = writer.get_extra_info("peername")
    try:
        # 首包: 鉴权
        raw = await conn.recv()
        if not raw:
            return
        try:
            auth_msg = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            _logger.info("媒体鉴权包解析失败: %s", addr)
            return
        token = str(auth_msg.get("token") or "")
        mtype = str(auth_msg.get("type") or "")
        _logger.info("媒体通道连接: %s addr=%s", mtype, addr)
        auth = await validate_token(token)
        if not auth:
            _logger.info("媒体 Token 校验失败, 拒绝连接: %s", addr)
            try:
                await conn.send(b"ERR:unauthorized")
            except Exception:
                pass
            return
        role, sn = auth
        # ---- 语音广播: 教师端推音频 (bcast) ----
        if mtype == "bcast":
            target = str(auth_msg.get("sn") or "")
            if not target:
                return
            with _devices_lock:
                dev_online = target in active_devices
            if not dev_online:
                _logger.info("语音广播目标设备离线: sn=%s", target)
                try:
                    await conn.send(json.dumps(
                        {"status": "error", "error": "设备离线"}).encode("utf-8"))
                except Exception:
                    pass
                return
            with _ws_lock:
                bcasters.setdefault(target, set()).add(conn)
            _logger.info("语音广播接入: target=%s addr=%s", target, addr)
            try:
                await conn.send(json.dumps({"status": "ok"}).encode("utf-8"))
            except Exception:
                pass
            try:
                while True:
                    chunk = await conn.recv()
                    if not chunk:
                        break
                    # 转发给该设备的所有音频接收连接(可能多台/多个实例)
                    with _ws_lock:
                        rs = list((audio_recvs.get(target) or set()))
                    if rs:
                        for r in rs:
                            try:
                                await r.send(chunk)
                            except Exception:
                                pass
            except Exception:
                pass
            finally:
                with _ws_lock:
                    s = bcasters.get(target)
                    if s:
                        s.discard(conn)
                        if not s:
                            bcasters.pop(target, None)
                _logger.info("语音广播结束: target=%s", target)
            return
        # ---- 设备端音频接收 (audio_recv): 用设备控制会话 token 校验 ----
        if mtype == "audio_recv":
            sn_d = str(auth_msg.get("sn") or "")
            dev = DB.fetch_one("SELECT current_token FROM devices WHERE sn=? LIMIT 1", (sn_d,))
            if not dev or not dev["current_token"] or dev["current_token"] != token:
                _logger.info("音频接收鉴权失败: sn=%s addr=%s", sn_d, addr)
                try:
                    await conn.send(json.dumps(
                        {"status": "error", "error": "unauthorized"}).encode("utf-8"))
                except Exception:
                    pass
                return
            with _ws_lock:
                audio_recvs.setdefault(sn_d, set()).add(conn)
            _logger.info("设备音频接收接入: sn=%s addr=%s", sn_d, addr)
            try:
                await conn.send(json.dumps({"status": "ok"}).encode("utf-8"))
            except Exception:
                pass
            try:
                while True:
                    raw = await conn.recv()
                    if not raw:
                        break
            except Exception:
                pass
            finally:
                with _ws_lock:
                    s = audio_recvs.get(sn_d)
                    if s:
                        s.discard(conn)
                        if not s:
                            audio_recvs.pop(sn_d, None)
                _logger.info("设备音频接收断开: sn=%s", sn_d)
            return
        if role == "pusher":
            media_tk = token
            add_pusher(sn, conn)
            touch_active(sn)  # 接入即开始空闲计时(此后仅 viewer 消费续命)
            _logger.info("设备推流接入成功(临时token): sn=%s addr=%s", sn, addr)
            try:
                while True:
                    frame = await conn.recv()
                    if not frame:
                        break
                    if len(frame) > 8 and len(frame) <= FRAME_MAX:
                        raw8 = frame[8]
                        kind = raw8 if raw8 in (1, 2) else 1
                        last_frames[sn] = (frame, time.time(), kind)
                        # 注意: 不在收帧时 touch_active(sn)!
                        # 否则设备推流会自我续命, 空闲超时永远不触发, 推流停不下来
                    with _ws_lock:
                        vs = list((viewers.get(sn) or {}).keys())
                    if vs:
                        for v in vs:
                            try:
                                await v.send(frame)
                                with _ws_lock:
                                    d = viewers.get(sn)
                                    if d and v in d:
                                        d[v] = time.time()
                                touch_active(sn)  # 有 viewer 消费才算活跃
                            except Exception:
                                pass
            except Exception:
                pass
            finally:
                remove_pusher(sn, conn)
                DB.execute("UPDATE tokens SET status='expired', expired_at=datetime('now','localtime') WHERE token=?",
                           (media_tk,))
                _logger.info("设备推流连接关闭, 临时token已废弃: sn=%s", sn)
        else:
            sn_v = str(auth_msg.get("sn") or "")
            if not sn_v:
                return
            add_viewer(sn_v, conn)
            _logger.info("前端预览接入成功: sn=%s (viewer数=%d)", sn_v, len(viewers.get(sn_v) or {}))
            # 设备离线则直接返回错误, 不生成僵尸推流指令(否则会残留 pending start_video + 过期 token)
            with _devices_lock:
                online = sn_v in active_devices
            if not online:
                _logger.info("viewer 接入但设备离线, 拒绝预览: sn=%s", sn_v)
                try:
                    await conn.send(json.dumps(
                        {"status": "error", "error": "设备离线"}).encode("utf-8"))
                except Exception:
                    pass
                remove_viewer(sn_v, conn)
                return
            # 判断设备当前是否真的在推流(内存 pusher 集合), 而不是看残留 token
            with _ws_lock:
                has_pusher = sn_v in pushers and bool(pushers.get(sn_v))
            media_tk = ""
            if has_pusher:
                mt = DB.fetch_one(
                    "SELECT token FROM tokens WHERE sn=? AND status='active' ORDER BY id DESC LIMIT 1",
                    (sn_v,))
                media_tk = mt["token"] if mt else ""
            if not media_tk:
                # 设备当前未推流: 自动触发推流(按需), 生成 token 并下发 start_video / start_monitor
                # 有 pending 的同类型推流任务则跳过, 避免重复下发
                # 先废弃该 sn 残留的 active token, 避免与新 token 混淆
                DB.execute(
                    "UPDATE tokens SET status='expired', expired_at=datetime('now','localtime') "
                    "WHERE sn=? AND status='active'", (sn_v,))
                # 读取设备监控配置, 按 kind 决定摄像头(start_video)还是桌面(start_monitor)
                mcfg = {}
                row = DB.fetch_one(
                    "SELECT monitor_config FROM devices WHERE sn=? LIMIT 1", (sn_v,))
                if row and row["monitor_config"]:
                    try:
                        mcfg = json.loads(row["monitor_config"]) or {}
                    except (ValueError, TypeError):
                        mcfg = {}
                if not isinstance(mcfg, dict):
                    mcfg = {}
                cmd_type = "start_monitor" if str(mcfg.get("kind") or "") == "desktop" else "start_video"
                pend = DB.fetch_one(
                    "SELECT id FROM task_queue WHERE sn=? AND cmd_type=? AND status='pending' LIMIT 1",
                    (sn_v, cmd_type))
                if not pend:
                    media_tk = generate_token()
                    DB.execute(
                        "INSERT INTO tokens (sn, token, status) VALUES (?, ?, 'active')",
                        (sn_v, media_tk))
                    # 合并设备已保存的监控参数(devices.monitor_config),
                    # 保证自动按需推流使用用户详情页选择的分辨率/帧率/质量/摄像头
                    merged = {"media_token": media_tk, "kind": str(mcfg.get("kind") or "camera")}
                    for k in ("camera", "width", "height", "fps", "quality"):
                        if k in mcfg:
                            merged[k] = mcfg[k]
                    DB.execute(
                        "INSERT INTO task_queue (sn, cmd_type, payload) VALUES (?, ?, ?)",
                        (sn_v, cmd_type,
                         json.dumps(merged, ensure_ascii=False)))
                    _logger.info("viewer 接入自动触发推流: sn=%s cmd=%s params=%s", sn_v, cmd_type, merged)
                else:
                    # 已有 pending 推流任务, 用它的 token
                    mp = DB.fetch_one(
                        "SELECT payload FROM task_queue WHERE sn=? AND cmd_type=? "
                        "AND status='pending' LIMIT 1", (sn_v, cmd_type))
                    try:
                        mpd = json.loads(mp["payload"]) if mp and mp["payload"] else {}
                    except (ValueError, TypeError):
                        mpd = {}
                    media_tk = mpd.get("media_token") or ""
                    # 校验 pending 里的 token 是否仍 active, 过期则重新生成并刷新 pending payload
                    if media_tk:
                        act = DB.fetch_one(
                            "SELECT token FROM tokens WHERE token=? AND status='active' LIMIT 1",
                            (media_tk,))
                        if not act:
                            media_tk = ""
                    if not media_tk:
                        media_tk = generate_token()
                        DB.execute(
                            "INSERT INTO tokens (sn, token, status) VALUES (?, ?, 'active')",
                            (sn_v, media_tk))
                        new_payload = dict(mpd)
                        new_payload["media_token"] = media_tk
                        DB.execute("UPDATE task_queue SET payload=? WHERE id=?",
                                   (json.dumps(new_payload, ensure_ascii=False), pend["id"]))
            reply = {"status": "ok", "media_token": media_tk}
            try:
                await conn.send(json.dumps(reply).encode("utf-8"))
            except Exception:
                pass
            try:
                while True:
                    raw = await conn.recv()
                    if not raw:
                        break
            except Exception:
                pass
            finally:
                remove_viewer(sn_v, conn)
                with _ws_lock:
                    empty = sn_v not in viewers
                if empty:
                    await disconnect_pushers(sn_v, "viewer 全部断开")
    except (ConnectionError, OSError, asyncio.IncompleteReadError):
        pass
    finally:
        conn.close()


# ============================================================
# HTTP 8006: REST API + /screenshot
#   POST /api/login        {username,password} -> {token,username,display_name}
#   GET  /api/devices      Bearer <web_token>  -> 设备列表
#   POST /api/command      Bearer <web_token>  {sn,cmd,params} -> 写 task_queue
#   GET  /screenshot?sn=   最近帧(加密帧, 调用方需 media_token 解密)
# ============================================================
def http_resp(writer, status, body: bytes = b"", ctype="application/json"):
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized",
              403: "Forbidden", 404: "Not Found", 500: "Internal Server Error"}.get(status, "OK")
    writer.write(("HTTP/1.1 %d %s\r\nContent-Type: %s\r\n"
                  "Cache-Control: no-store\r\nContent-Length: %d\r\n\r\n"
                  % (status, reason, ctype, len(body))).encode() + body)


def json_resp(writer, status, obj):
    http_resp(writer, status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def require_session(token):
    """校验 Web 会话 token, 返回 user 字典(含 role/grade)或 None"""
    if not token:
        return None
    row = DB.fetch_one(
        "SELECT w.user_id, u.username, u.display_name, u.role, u.grade FROM web_sessions w "
        "JOIN users u ON u.id = w.user_id "
        "WHERE w.token=? AND w.expires_at > datetime('now','localtime') LIMIT 1", (token,))
    return row


# ---- 权限分级: super 超管 / grade_admin 年级主任 / teacher 教师 ----
def is_super(user):
    return bool(user and (user.get("role") == "super"))


def can_manage_grade(user, device_grade):
    """年级主任/教师是否可操作指定年级的设备(空年级视为不受限, 超管总是 True)"""
    if is_super(user):
        return True
    return str(user.get("grade") or "") == str(device_grade or "")


def can_manage_device(user, sn):
    """超管全部; 年级主任按年级; 教师按关联设备(user_devices)"""
    if is_super(user):
        return True
    dev = DB.fetch_one("SELECT grade FROM devices WHERE sn=? LIMIT 1", (sn,))
    if not dev:
        return False
    if user.get("role") == "grade_admin":
        return str(user.get("grade") or "") == str(dev["grade"] or "")
    # teacher: 仅分配给自己的设备
    row = DB.fetch_one("SELECT 1 FROM user_devices WHERE user_id=? AND sn=? LIMIT 1",
                       (user["user_id"], sn))
    return bool(row)


# 教师可下发的指令(基础控制)
TEACHER_CMDS = {
    "popup", "notify", "set_volume", "volume_up", "volume_down", "mute", "unmute",
    "get_volume", "lock_screen", "screenshot", "start_video", "start_audio",
    "start_monitor", "stop_video", "stop_monitor", "set_monitor_config",
}
# 年级主任额外可下发: 重启/关机/文件浏览
GRADE_ADMIN_CMDS = TEACHER_CMDS | {"restart", "shutdown", "list_files"}


def cmd_allowed(user, cmd):
    """按角色校验指令权限"""
    if is_super(user):
        return True
    if user.get("role") == "grade_admin":
        return cmd in GRADE_ADMIN_CMDS
    return cmd in TEACHER_CMDS


async def api_login(body):
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    _logger.info("登录尝试: username=%r, password_len=%d", username, len(password))
    if not username or not password:
        return 400, {"error": "用户名或密码为空"}
    user = DB.fetch_one("SELECT * FROM users WHERE username=? LIMIT 1", (username,))
    if not user:
        _logger.warning("登录失败: 用户不存在 username=%r", username)
        return 401, {"error": "用户名或密码错误"}
    if user["password"] != hashlib.sha256(password.encode("utf-8")).hexdigest():
        _logger.warning("登录失败: 密码不匹配 username=%r password_len=%d",
                        username, len(password))
        return 401, {"error": "用户名或密码错误"}
    token = secrets.token_hex(32)
    DB.execute(
        "INSERT INTO web_sessions (token, user_id, expires_at) "
        "VALUES (?, ?, datetime('now','localtime','+30 days'))", (token, user["id"]))
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'login', '用户登录')",
               (username,))
    return 200, {"status": "ok", "token": token, "username": username,
                 "display_name": user["display_name"] or username,
                 "role": user["role"] or "teacher",
                 "grade": user["grade"] or ""}


async def api_devices(user):
    # 权限分级: 超管全部; 年级主任看本年级; 教师看分配的设备
    if is_super(user):
        rows = DB.fetch_all(
            "SELECT sn, os_ver, ip_address, session_status, last_heartbeat, name, grade, classroom, "
            "monitor_config, "
            "(SELECT COUNT(*) FROM tokens WHERE tokens.sn=devices.sn AND tokens.status='active') AS active_tokens "
            "FROM devices ORDER BY id DESC")
    elif user.get("role") == "grade_admin":
        grade = str(user.get("grade") or "")
        rows = DB.fetch_all(
            "SELECT sn, os_ver, ip_address, session_status, last_heartbeat, name, grade, classroom, "
            "monitor_config, "
            "(SELECT COUNT(*) FROM tokens WHERE tokens.sn=devices.sn AND tokens.status='active') AS active_tokens "
            "FROM devices WHERE grade=? ORDER BY id DESC", (grade,))
    else:
        # teacher: 仅分配的设备
        rows = DB.fetch_all(
            "SELECT d.sn, d.os_ver, d.ip_address, d.session_status, d.last_heartbeat, d.name, "
            "d.grade, d.classroom, d.monitor_config, "
            "(SELECT COUNT(*) FROM tokens WHERE tokens.sn=d.sn AND tokens.status='active') AS active_tokens "
            "FROM devices d JOIN user_devices ud ON ud.sn=d.sn "
            "WHERE ud.user_id=? ORDER BY d.id DESC", (user["user_id"],))
    devices = []
    for r in (rows or []):
        d = dict(r)
        mc = d.get("monitor_config") or ""
        try:
            d["monitor_config"] = json.loads(mc) if mc else {}
        except (ValueError, TypeError):
            d["monitor_config"] = {}
        devices.append(d)
    return 200, {"status": "ok", "devices": devices}


async def api_device_add(body, user):
    # 仅超管/年级主任可添加设备
    if not (is_super(user) or user.get("role") == "grade_admin"):
        return 403, {"error": "无权限添加设备"}
    sn = str(body.get("sn") or "").strip()
    if not sn:
        return 400, {"error": "缺少设备 SN"}
    name = str(body.get("name") or "")
    grade = str(body.get("grade") or "")
    classroom = str(body.get("classroom") or "")
    if user.get("role") == "grade_admin":
        # 年级主任只能添加本年级设备
        grade = str(user.get("grade") or "")
    reg_key = DB.fetch_one(
        "SELECT config_value FROM system_config WHERE config_key='register_key' LIMIT 1")
    reg_token = reg_key["config_value"] if reg_key else REGISTER_KEY
    DB.execute(
        "INSERT OR IGNORE INTO devices (sn, reg_token, name, grade, classroom) VALUES (?, ?, ?, ?, ?)",
        (sn, reg_token, name, grade, classroom))
    return 200, {"status": "ok", "reg_token": reg_token,
                 "reg_script": "注册密钥: %s" % reg_token}


async def api_device_update(body, user):
    """更新设备信息(名称/年级/教室); 非超管只能改本年级设备"""
    sn = str(body.get("sn") or "")
    if not sn:
        return 400, {"error": "缺少设备 SN"}
    dev = DB.fetch_one("SELECT sn, grade FROM devices WHERE sn=? LIMIT 1", (sn,))
    if not dev:
        return 404, {"error": "设备不存在: %s" % sn}
    if not can_manage_device(user, sn):
        return 403, {"error": "无权操作其他年级设备"}
    if "name" in body:
        DB.execute("UPDATE devices SET name=? WHERE sn=?", (str(body.get("name") or ""), sn))
    if "grade" in body:
        if is_super(user):
            DB.execute("UPDATE devices SET grade=? WHERE sn=?", (str(body.get("grade") or ""), sn))
    if "classroom" in body:
        DB.execute("UPDATE devices SET classroom=? WHERE sn=?", (str(body.get("classroom") or ""), sn))
    return 200, {"status": "ok"}


async def api_device_delete(body, user):
    # 仅超管可删除设备
    if not is_super(user):
        return 403, {"error": "仅超管可删除设备"}
    sn = str(body.get("sn") or "")
    if not sn:
        return 400, {"error": "缺少设备 SN"}
    DB.execute("DELETE FROM devices WHERE sn=?", (sn,))
    DB.execute("DELETE FROM tokens WHERE sn=?", (sn,))
    DB.execute("DELETE FROM task_queue WHERE sn=?", (sn,))
    _logger.info("超管删除设备: sn=%s user=%s", sn, user["username"])
    return 200, {"status": "ok"}


async def api_change_password(body, user):
    old = str(body.get("old_password") or "")
    new = str(body.get("new_password") or "")
    if not old or not new:
        return 400, {"error": "密码不能为空"}
    if len(new) < 6:
        return 400, {"error": "新密码至少 6 位"}
    row = DB.fetch_one("SELECT id, password FROM users WHERE username=? LIMIT 1", (user["username"],))
    if not row or row["password"] != hashlib.sha256(old.encode("utf-8")).hexdigest():
        return 403, {"error": "原密码错误"}
    DB.execute("UPDATE users SET password=? WHERE id=?",
               (hashlib.sha256(new.encode("utf-8")).hexdigest(), row["id"]))
    DB.execute("DELETE FROM web_sessions WHERE user_id=?", (row["id"],))
    return 200, {"status": "ok", "message": "密码已修改, 请重新登录"}


async def api_logs(q, user):
    ltype = (q.get("type") or ["command"])[0]
    try:
        limit = min(200, max(1, int((q.get("limit") or ["50"])[0])))
    except (ValueError, TypeError):
        limit = 50
    if ltype == "audit":
        # 审计日志仅超管可见
        if not is_super(user):
            return 403, {"error": "无权限查看审计日志"}
        rows = DB.fetch_all(
            "SELECT username, action, detail, ip_address, created_at FROM audit_log "
            "ORDER BY id DESC LIMIT ?", (limit,))
    else:
        rows = DB.fetch_all(
            "SELECT cmd_id, sn, cmd_type, status, result, created_at FROM command_logs "
            "ORDER BY id DESC LIMIT ?", (limit,))
    return 200, {"status": "ok", "logs": rows or []}


# ---- 用户管理(仅超管) ----
ROLE_NAMES = {"super": "超管", "grade_admin": "年级主任", "teacher": "教师"}


def require_super(user):
    if not is_super(user):
        return False
    return True


async def api_users_list(user):
    if not require_super(user):
        return 403, {"error": "仅超管可管理用户"}
    rows = DB.fetch_all(
        "SELECT id, username, display_name, role, grade, created_at FROM users ORDER BY id")
    users = []
    for r in (rows or []):
        d = dict(r)
        d["devices"] = [x["sn"] for x in DB.fetch_all(
            "SELECT sn FROM user_devices WHERE user_id=?", (d["id"],))]
        users.append(d)
    return 200, {"status": "ok", "users": users}


def _set_user_devices(user_id, sns):
    """替换用户的关联设备列表(教师按设备分配)"""
    DB.execute("DELETE FROM user_devices WHERE user_id=?", (user_id,))
    for sn in (sns or []):
        sn = str(sn or "").strip()
        if sn:
            DB.execute("INSERT OR IGNORE INTO user_devices (user_id, sn) VALUES (?, ?)",
                       (user_id, sn))


async def api_user_add(body, user):
    if not require_super(user):
        return 403, {"error": "仅超管可管理用户"}
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    role = str(body.get("role") or "teacher")
    grade = str(body.get("grade") or "")
    display_name = str(body.get("display_name") or "")
    devices = body.get("devices") if isinstance(body.get("devices"), list) else []
    if not username or not password:
        return 400, {"error": "用户名和密码不能为空"}
    if len(password) < 6:
        return 400, {"error": "密码至少 6 位"}
    if role not in ROLE_NAMES:
        role = "teacher"
    if role != "super" and not grade:
        return 400, {"error": "年级主任/教师必须指定年级"}
    try:
        DB.execute(
            "INSERT INTO users (username, password, display_name, role, grade) VALUES (?, ?, ?, ?, ?)",
            (username, hashlib.sha256(password.encode("utf-8")).hexdigest(),
             display_name, role, grade))
    except Exception:
        return 400, {"error": "用户名已存在"}
    row = DB.fetch_one("SELECT id FROM users WHERE username=? LIMIT 1", (username,))
    new_id = (row or {}).get("id") or 0
    _set_user_devices(new_id, devices)
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'user_add', ?)",
               (user["username"], "%s(%s/%s/%d台设备)" % (username, role, grade, len(devices))))
    return 200, {"status": "ok"}


async def api_user_update(body, user):
    if not require_super(user):
        return 403, {"error": "仅超管可管理用户"}
    uid = int(body.get("id") or 0)
    if uid <= 0:
        return 400, {"error": "缺少用户 id"}
    if uid == user["user_id"]:
        return 400, {"error": "不能修改自己的角色"}
    target = DB.fetch_one("SELECT username FROM users WHERE id=? LIMIT 1", (uid,))
    if not target:
        return 404, {"error": "用户不存在"}
    role = str(body.get("role") or "teacher")
    if role not in ROLE_NAMES:
        return 400, {"error": "无效角色"}
    grade = str(body.get("grade") or "")
    display_name = str(body.get("display_name") or "")
    if role != "super" and not grade:
        return 400, {"error": "年级主任/教师必须指定年级"}
    DB.execute("UPDATE users SET role=?, grade=?, display_name=? WHERE id=?",
               (role, grade, display_name, uid))
    if body.get("devices") is not None:
        _set_user_devices(uid, body["devices"])
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'user_update', ?)",
               (user["username"], "%s -> %s/%s" % (target["username"], role, grade)))
    return 200, {"status": "ok"}


async def api_user_delete(body, user):
    if not require_super(user):
        return 403, {"error": "仅超管可管理用户"}
    uid = int(body.get("id") or 0)
    if uid <= 0:
        return 400, {"error": "缺少用户 id"}
    if uid == user["user_id"]:
        return 400, {"error": "不能删除自己"}
    target = DB.fetch_one("SELECT username FROM users WHERE id=? LIMIT 1", (uid,))
    if not target:
        return 404, {"error": "用户不存在"}
    DB.execute("DELETE FROM users WHERE id=?", (uid,))
    DB.execute("DELETE FROM web_sessions WHERE user_id=?", (uid,))
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'user_delete', ?)",
               (user["username"], target["username"]))
    return 200, {"status": "ok"}


async def api_user_reset_password(body, user):
    if not require_super(user):
        return 403, {"error": "仅超管可管理用户"}
    uid = int(body.get("id") or 0)
    new_password = str(body.get("new_password") or "")
    if uid <= 0 or len(new_password) < 6:
        return 400, {"error": "参数错误或密码至少 6 位"}
    target = DB.fetch_one("SELECT username FROM users WHERE id=? LIMIT 1", (uid,))
    if not target:
        return 404, {"error": "用户不存在"}
    DB.execute("UPDATE users SET password=? WHERE id=?",
               (hashlib.sha256(new_password.encode("utf-8")).hexdigest(), uid))
    DB.execute("DELETE FROM web_sessions WHERE user_id=?", (uid,))
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'user_reset_pwd', ?)",
               (user["username"], target["username"]))
    return 200, {"status": "ok"}


async def api_command(body, user):
    sn = str(body.get("sn") or "")
    cmd = str(body.get("cmd") or "")
    params = body.get("params") or {}
    if not sn or not cmd:
        return 400, {"error": "缺少 sn 或 cmd"}
    if not isinstance(params, dict):
        params = {}
    dev = DB.fetch_one("SELECT sn, grade FROM devices WHERE sn=? LIMIT 1", (sn,))
    if not dev:
        return 404, {"error": "设备不存在: %s" % sn}
    # 权限分级: 非超管不能操作权限外的设备
    if not can_manage_device(user, sn):
        return 403, {"error": "无权操作该设备"}
    # 权限分级: 指令按角色白名单校验
    if not cmd_allowed(user, cmd):
        return 403, {"error": "当前角色无权执行该指令: %s" % cmd}
    # set_monitor_config: 持久化到 devices.monitor_config, 供详情页读取与自动推流合并
    if cmd == "set_monitor_config":
        DB.execute("UPDATE devices SET monitor_config=? WHERE sn=?",
                   (json.dumps(params, ensure_ascii=False), sn))
    cmd_id = enqueue_task(sn, cmd, params)
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'command', ?)",
               (user["username"], "%s -> %s" % (sn, cmd)))
    _logger.info("用户端下发指令: user=%s sn=%s cmd=%s", user["username"], sn, cmd)
    return 200, {"status": "ok", "cmd_id": cmd_id}


def enqueue_task(sn, cmd, params):
    """写入 task_queue + command_logs, 返回 cmd_id(轮询线程会自动下发给在线设备)"""
    if cmd == "set_monitor_config":
        DB.execute("UPDATE devices SET monitor_config=? WHERE sn=?",
                   (json.dumps(params, ensure_ascii=False), sn))
    DB.execute(
        "INSERT INTO task_queue (sn, cmd_type, payload) VALUES (?, ?, ?)",
        (sn, cmd, json.dumps(params, ensure_ascii=False)))
    cmd_id = secrets.token_hex(8)
    DB.execute(
        "INSERT INTO command_logs (cmd_id, sn, cmd_type, status) VALUES (?, ?, ?, 'pending')",
        (cmd_id, sn, cmd))
    return cmd_id


# ---- 批量操作: 对多台设备同时下发指令(逐台校验年级+指令权限) ----
async def api_command_batch(body, user):
    sns = body.get("sns") or []
    cmd = str(body.get("cmd") or "")
    params = body.get("params") or {}
    if not isinstance(sns, list) or not sns:
        return 400, {"error": "缺少设备列表 sns"}
    if not cmd:
        return 400, {"error": "缺少指令 cmd"}
    if not isinstance(params, dict):
        params = {}
    if not cmd_allowed(user, cmd):
        return 403, {"error": "当前角色无权执行该指令: %s" % cmd}
    ok, denied, missing = [], [], []
    for sn in sns:
        sn = str(sn or "").strip()
        if not sn:
            continue
        dev = DB.fetch_one("SELECT sn, grade FROM devices WHERE sn=? LIMIT 1", (sn,))
        if not dev:
            missing.append(sn)
            continue
        if not can_manage_device(user, sn):
            denied.append(sn)
            continue
        enqueue_task(sn, cmd, params)
        ok.append(sn)
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'batch_command', ?)",
               (user["username"], "%s x%d -> %s" % (cmd, len(ok), ",".join(ok[:10]))))
    _logger.info("批量下发指令: user=%s cmd=%s ok=%d denied=%d missing=%d",
                 user["username"], cmd, len(ok), len(denied), len(missing))
    return 200, {"status": "ok", "ok": ok, "denied": denied, "missing": missing}


# ---- 定时任务 ----
async def api_tasks_list(user):
    if is_super(user):
        rows = DB.fetch_all("SELECT * FROM scheduled_tasks ORDER BY id DESC")
    elif user.get("role") == "grade_admin":
        # 年级主任: 本年级设备的任务
        grade = str(user.get("grade") or "")
        rows = DB.fetch_all(
            "SELECT t.* FROM scheduled_tasks t JOIN devices d ON d.sn=t.sn "
            "WHERE d.grade=? ORDER BY t.id DESC", (grade,))
    else:
        # 教师: 分配设备的任务
        rows = DB.fetch_all(
            "SELECT t.* FROM scheduled_tasks t JOIN user_devices ud ON ud.sn=t.sn "
            "WHERE ud.user_id=? ORDER BY t.id DESC", (user["user_id"],))
    return 200, {"status": "ok", "tasks": rows or []}


async def api_task_add(body, user):
    if not (is_super(user) or user.get("role") == "grade_admin"):
        return 403, {"error": "仅超管/年级主任可创建定时任务"}
    name = str(body.get("name") or "")
    sn = str(body.get("sn") or "")
    cmd = str(body.get("cmd") or "")
    params = body.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    if not sn or not cmd:
        return 400, {"error": "缺少设备或指令"}
    try:
        hour = max(0, min(23, int(body.get("hour", 0))))
        minute = max(0, min(59, int(body.get("minute", 0))))
    except (ValueError, TypeError):
        return 400, {"error": "时间格式错误"}
    weekdays = str(body.get("weekdays") or "")
    dev = DB.fetch_one("SELECT sn, grade FROM devices WHERE sn=? LIMIT 1", (sn,))
    if not dev:
        return 404, {"error": "设备不存在"}
    if not can_manage_device(user, sn):
        return 403, {"error": "无权操作该设备"}
    if not cmd_allowed(user, cmd):
        return 403, {"error": "当前角色无权执行该指令: %s" % cmd}
    DB.execute(
        "INSERT INTO scheduled_tasks (name, sn, cmd, params, hour, minute, weekdays, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (name, sn, cmd, json.dumps(params, ensure_ascii=False), hour, minute, weekdays,
         user["username"]))
    return 200, {"status": "ok"}


async def api_task_update(body, user):
    tid = int(body.get("id") or 0)
    if tid <= 0:
        return 400, {"error": "缺少任务 id"}
    task = DB.fetch_one("SELECT * FROM scheduled_tasks WHERE id=? LIMIT 1", (tid,))
    if not task:
        return 404, {"error": "任务不存在"}
    if not can_manage_device(user, task["sn"]):
        return 403, {"error": "无权操作该任务"}
    sets, args = [], []
    if "enabled" in body:
        sets.append("enabled=?")
        args.append(1 if body.get("enabled") else 0)
    if "hour" in body:
        try:
            sets.append("hour=?")
            args.append(max(0, min(23, int(body.get("hour")))))
        except (ValueError, TypeError):
            return 400, {"error": "时间格式错误"}
    if "minute" in body:
        try:
            sets.append("minute=?")
            args.append(max(0, min(59, int(body.get("minute")))))
        except (ValueError, TypeError):
            return 400, {"error": "时间格式错误"}
    if "weekdays" in body:
        sets.append("weekdays=?")
        args.append(str(body.get("weekdays") or ""))
    if "name" in body:
        sets.append("name=?")
        args.append(str(body.get("name") or ""))
    if sets:
        DB.execute("UPDATE scheduled_tasks SET %s WHERE id=?" % ", ".join(sets), args + [tid])
    return 200, {"status": "ok"}


async def api_task_delete(body, user):
    tid = int(body.get("id") or 0)
    if tid <= 0:
        return 400, {"error": "缺少任务 id"}
    task = DB.fetch_one("SELECT * FROM scheduled_tasks WHERE id=? LIMIT 1", (tid,))
    if not task:
        return 404, {"error": "任务不存在"}
    if not can_manage_device(user, task["sn"]):
        return 403, {"error": "无权操作该任务"}
    DB.execute("DELETE FROM scheduled_tasks WHERE id=?", (tid,))
    return 200, {"status": "ok"}


def scheduler_loop():
    """定时任务调度线程: 每 20s 检查一次, 命中时间且本周匹配则入队执行"""
    while True:
        time.sleep(20)
        try:
            now = time.localtime()
            mark = time.strftime("%Y-%m-%d %H:%M", now)
            weekday = now.tm_wday + 1  # 1=周一 ... 7=周日
            rows = DB.fetch_all(
                "SELECT * FROM scheduled_tasks WHERE enabled=1 AND hour=? AND minute=? "
                "AND (last_run IS NULL OR last_run != ?)",
                (now.tm_hour, now.tm_min, mark))
            for t in (rows or []):
                wd = str(t["weekdays"] or "").strip()
                if wd and str(weekday) not in [x.strip() for x in wd.split(",")]:
                    continue
                if not t["cmd"] or not t["sn"]:
                    continue
                try:
                    params = json.loads(t["params"] or "{}")
                except (ValueError, TypeError):
                    params = {}
                enqueue_task(t["sn"], t["cmd"], params)
                DB.execute("UPDATE scheduled_tasks SET last_run=? WHERE id=?", (mark, t["id"]))
                _logger.info("定时任务触发: id=%s name=%s sn=%s cmd=%s",
                             t["id"], t["name"] or "-", t["sn"], t["cmd"])
        except Exception as e:
            _logger.error("定时任务调度异常: %s", e)


# ---- 自定义指令(仅超管管理, 通过 execute_script 下发执行) ----
async def api_custom_commands_list(user):
    rows = DB.fetch_all("SELECT id, name, command, enabled, created_by, created_at "
                        "FROM custom_commands ORDER BY id DESC")
    return 200, {"status": "ok", "commands": rows or []}


async def api_custom_command_add(body, user):
    if not is_super(user):
        return 403, {"error": "仅超管可管理自定义指令"}
    name = str(body.get("name") or "").strip()
    command = str(body.get("command") or "").strip()
    if not name or not command:
        return 400, {"error": "名称和命令不能为空"}
    DB.execute("INSERT INTO custom_commands (name, command, created_by) VALUES (?, ?, ?)",
               (name, command, user["username"]))
    DB.execute("INSERT INTO audit_log (username, action, detail) VALUES (?, 'custom_cmd_add', ?)",
               (user["username"], name))
    return 200, {"status": "ok"}


async def api_custom_command_delete(body, user):
    if not is_super(user):
        return 403, {"error": "仅超管可管理自定义指令"}
    cid = int(body.get("id") or 0)
    if cid <= 0:
        return 400, {"error": "缺少指令 id"}
    DB.execute("DELETE FROM custom_commands WHERE id=?", (cid,))
    return 200, {"status": "ok"}


async def http_handler(reader, writer):
    addr = writer.get_extra_info("peername")
    try:
        # 完整读取请求: 先收 header(以 \r\n\r\n 结尾), 再按 Content-Length 收 body。
        # 不能只 reader.read() 一次——header 与 body 可能分多个 TCP 段到达, 会导致 body 丢失(参数为空)。
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=15)
            if not chunk:
                return
            raw += chunk
            if len(raw) > 65536:
                return
        head, _, body_raw = raw.partition(b"\r\n\r\n")
        content_length = 0
        for ln in head.decode("utf-8", "ignore").split("\r\n"):
            if ln.lower().startswith("content-length:"):
                try:
                    content_length = int(ln.split(":", 1)[1].strip())
                except ValueError:
                    content_length = 0
                break
        while len(body_raw) < content_length:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=15)
            if not chunk:
                break
            body_raw += chunk
        lines = head.decode("utf-8", "ignore").split("\r\n")
        if not lines:
            return
        parts = lines[0].split(" ")
        if len(parts) < 2:
            return
        method, path_q = parts[0], parts[1]
        path = path_q.split("?", 1)[0]
        q = parse_qs(path_q.split("?", 1)[1]) if "?" in path_q else {}

        if path.startswith("/screenshot"):
            sn = (q.get("sn") or [""])[0]
            if sn:
                touch_active(sn)
            fr = last_frames.get(sn)
            if fr and time.time() - fr[1] <= 30 and len(fr[0]) > 8:
                kind = fr[2]
                body = fr[0][9:] if kind else fr[0][8:]
                ctype = "video/h264" if kind == 2 else "image/jpeg"
                http_resp(writer, 200, body, ctype)
            else:
                http_resp(writer, 404, b"no frame", "text/plain")
            return

        # ---- 客户端自动更新: 版本信息 + 安装包下载(免登录) ----
        if path == "/api/update":
            vj = os.path.join(BASE_DIR, "updates", "version.json")
            if os.path.isfile(vj):
                try:
                    with open(vj, "rb") as f:
                        http_resp(writer, 200, f.read())
                except Exception:
                    json_resp(writer, 500, {"error": "读取版本配置失败"})
            else:
                json_resp(writer, 404, {"error": "未配置更新"})
            return
        if path.startswith("/updates/"):
            rel = path[len("/updates/"):].replace("\\", "/")
            if not rel or ".." in rel or "/" in rel:
                http_resp(writer, 403, b"forbidden", "text/plain")
                return
            fpath = os.path.join(BASE_DIR, "updates", rel)
            if os.path.isfile(fpath):
                ext = os.path.splitext(rel)[1].lower()
                ctype = {"apk": "application/vnd.android.package-archive",
                         "exe": "application/octet-stream",
                         "json": "application/json"}.get(ext, "application/octet-stream")
                try:
                    with open(fpath, "rb") as f:
                        http_resp(writer, 200, f.read(), ctype)
                except Exception:
                    json_resp(writer, 500, {"error": "读取文件失败"})
            else:
                http_resp(writer, 404, b"not found", "text/plain")
            return

        if method == "POST" and path == "/api/login":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_login(body)
            json_resp(writer, code, obj)
            return

        # 以下接口需要 Web 会话 token
        auth_hdr = ""
        for ln in lines[1:]:
            if ln.lower().startswith("authorization:"):
                auth_hdr = ln.split(":", 1)[1].strip()
                break
        token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
        user = require_session(token)
        if not user:
            json_resp(writer, 401, {"error": "未登录或会话已过期"})
            return

        if method == "GET" and path == "/api/devices":
            code, obj = await api_devices(user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/devices/add":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_device_add(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/devices/update":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_device_update(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/devices/delete":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_device_delete(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/change_password":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_change_password(body, user)
            json_resp(writer, code, obj)
            return
        if method == "GET" and path == "/api/logs":
            code, obj = await api_logs(q, user)
            json_resp(writer, code, obj)
            return
        if method == "GET" and path == "/api/diag":
            # 设备预览诊断: 在线/推流连接数/最近帧(便于定位"无画面")
            sn = (q.get("sn") or [""])[0]
            with _devices_lock:
                online = sn in active_devices
            with _ws_lock:
                np = len(pushers.get(sn) or set())
                nv = len(viewers.get(sn) or {})
            fr = last_frames.get(sn)
            age = round(time.time() - fr[1], 1) if fr else None
            size = len(fr[0]) if fr else 0
            json_resp(writer, 200, {"status": "ok", "sn": sn, "online": online,
                                    "pushers": np, "viewers": nv,
                                    "last_frame_age_sec": age,
                                    "last_frame_size": size})
            return
        if method == "POST" and path == "/api/command":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_command(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/command/batch":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_command_batch(body, user)
            json_resp(writer, code, obj)
            return
        # ---- 定时任务 ----
        if method == "GET" and path == "/api/tasks":
            code, obj = await api_tasks_list(user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/tasks/add":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_task_add(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/tasks/update":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_task_update(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/tasks/delete":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_task_delete(body, user)
            json_resp(writer, code, obj)
            return
        # ---- 自定义指令 ----
        if method == "GET" and path == "/api/custom_commands":
            code, obj = await api_custom_commands_list(user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/custom_commands/add":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_custom_command_add(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/custom_commands/delete":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_custom_command_delete(body, user)
            json_resp(writer, code, obj)
            return
        # ---- 用户管理(仅超管) ----
        if method == "GET" and path == "/api/users":
            code, obj = await api_users_list(user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/users/add":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_user_add(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/users/update":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_user_update(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/users/delete":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_user_delete(body, user)
            json_resp(writer, code, obj)
            return
        if method == "POST" and path == "/api/users/reset_password":
            try:
                body = json.loads(body_raw.decode("utf-8") or "{}")
            except ValueError:
                body = {}
            code, obj = await api_user_reset_password(body, user)
            json_resp(writer, code, obj)
            return
        json_resp(writer, 404, {"error": "接口不存在: %s" % path})
    except Exception as e:
        _logger.error("HTTP 处理异常: %s %s -> %r", method, path, e, exc_info=True)
        try:
            json_resp(writer, 500, {"error": "服务器内部错误"})
        except Exception:
            pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


# ============================================================
# UDP 8007 兼容旧采集端(SAF1 分片帧)
# ============================================================
SAF1_MAGIC = b"SAF1"
STOP_MAGIC = b"SAF1STOP"
UDP_CHUNK = 60000
udp_frags = {}       # key(sn,seq) -> {frags: {i: bytes}, total, last}
udp_stats = {}


class UDPProto(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
        try:
            if data.startswith(STOP_MAGIC):
                return
            if len(data) < 4 or data[:4] != SAF1_MAGIC:
                return
            p = 4
            sn_len = struct.unpack(">I", data[p:p+4])[0]
            p += 4
            sn = data[p:p+sn_len].decode("utf-8", "ignore")
            p += sn_len
            tk_len = struct.unpack(">I", data[p:p+4])[0]
            p += 4
            token = data[p:p+tk_len].decode("utf-8", "ignore")
            p += tk_len
            seq, ts = struct.unpack(">II", data[p:p+8])
            p += 8
            idx, total = struct.unpack(">HH", data[p:p+4])
            p += 4
            payload = data[p:]
            key = (sn, seq)
            entry = udp_frags.get(key)
            if entry is None:
                entry = {"frags": {}, "total": total, "last": time.time()}
                udp_frags[key] = entry
            entry["frags"][idx] = payload
            entry["last"] = time.time()
            if len(entry["frags"]) >= total:
                parts = [entry["frags"][i] for i in range(total)]
                udp_frags.pop(key, None)
                frame = b"".join(parts)
                if len(frame) > 8 and len(frame) <= FRAME_MAX:
                    raw8 = frame[8]
                    kind = raw8 if raw8 in (1, 2) else 1
                    last_frames[sn] = (frame, time.time(), kind)
                    touch_active(sn)
                    st = udp_stats.get(sn)
                    if not st:
                        udp_stats[sn] = {"frames": 1, "lastLog": time.time()}
                        _logger.info("UDP 帧: sn=%s 开始接收", sn)
                    else:
                        st["frames"] += 1
                        if time.time() - st["lastLog"] > 10:
                            st["lastLog"] = time.time()
                            _logger.info("UDP 帧: sn=%s 已收 %d 帧", sn, st["frames"])
                    with _ws_lock:
                        vs = list((viewers.get(sn) or {}).keys())
                    if vs:
                        for v in vs:
                            try:
                                asyncio.ensure_future(v.send(frame))
                                with _ws_lock:
                                    d = viewers.get(sn)
                                    if d and v in d:
                                        d[v] = time.time()
                            except Exception:
                                pass
                    else:
                        if time.time() - (sn_active.get(sn) or 0) > IDLE_GRACE_MS / 1000:
                            lastS = sn_stop_sent.get(sn) or 0
                            if time.time() - lastS > 10:
                                sn_stop_sent[sn] = time.time()
                                last_frames.pop(sn, None)
                                try:
                                    self.transport.sendto(STOP_MAGIC, addr)
                                except Exception:
                                    pass
                                _logger.info("UDP 帧: sn=%s 无预览消费, 已通知设备停止推流", sn)
        except Exception:
            pass

    def error_received(self, exc):
        _logger.warning("UDP 错误: %s", exc)


sn_stop_sent = {}


# ============================================================
# 兜底扫描(每 5s): 无消费断推流端 / viewer 无帧超时
# ============================================================
async def sweep_loop():
    while True:
        await asyncio.sleep(5)
        now = time.time()
        # 1) pusher 无 viewer 且超宽限无消费 -> 断开
        with _ws_lock:
            p_sns = list(pushers.keys())
        for sn in p_sns:
            with _ws_lock:
                has_viewer = sn in viewers
            if has_viewer:
                continue
            if now - (sn_active.get(sn) or 0) > IDLE_GRACE_MS / 1000:
                await disconnect_pushers(sn, "空闲超时")
        # 2) viewer 30s 无帧 -> 断开
        with _ws_lock:
            v_items = [(sn, ws, t) for sn, d in viewers.items() for ws, t in d.items()]
        for sn, ws, t in v_items:
            if now - t > VIEWER_TIMEOUT:
                try:
                    ws.close()
                except Exception:
                    pass


# ============================================================
# 主入口
# ============================================================
async def start_udp():
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(UDPProto, local_addr=("0.0.0.0", UDP_PORT))
    _logger.info("UDP 帧接收端口已启动: %d", UDP_PORT)
    return transport


async def main():
    _logger.info("=" * 60)
    _logger.info("统一 Python 服务端启动")

    # 启动即初始化 MySQL(建表 + 播种 admin/注册密钥), 连不上直接 fail-fast。
    # 用 fetch_one 触发: 内部 _connect() 取连接 -> 执行 -> 放回, 池始终保持有连接,
    # 若直接调 _connect() 会把池里唯一连接拿走不放回, 导致后续 DB 操作池空死锁
    DB.fetch_one("SELECT 1")

    # TCP 控制通道
    tcp_server = await asyncio.start_server(handle_conn, TCP_HOST, TCP_PORT)
    _logger.info("设备控制通道: %s:%d (TCP, RSA握手 + AES-GCM)", TCP_HOST, TCP_PORT)
    asyncio.create_task(poll_task_queue())
    asyncio.create_task(offline_checker())
    asyncio.create_task(sweep_loop())
    await start_udp()

    # TCP 媒体通道(8008): 推流端/预览端, 临时 token 鉴权 + 帧应用层加密
    media_server = await asyncio.start_server(media_handler, TCP_HOST, MEDIA_PORT)
    _logger.info("媒体通道: %s:%d (TCP, 临时token鉴权 + 帧应用层加密)", TCP_HOST, MEDIA_PORT)

    # HTTP 截图接口(8006): /screenshot
    http_server = await asyncio.start_server(http_handler, TCP_HOST, WSS_PORT)
    _logger.info("HTTP 截图接口: %s:%d (/screenshot)", TCP_HOST, WSS_PORT)

    _logger.info("=" * 60)
    await asyncio.gather(tcp_server.serve_forever(),
                         media_server.serve_forever(),
                         http_server.serve_forever())


if __name__ == "__main__":
    # 定时任务调度线程(独立于 asyncio 循环)
    threading.Thread(target=scheduler_loop, daemon=True).start()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        _logger.info("服务端已停止")
    except Exception as e:
        _logger.critical("服务端启动失败: %s", e)
