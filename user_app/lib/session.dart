import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart' as crypto;
import 'package:cryptography/cryptography.dart';

/// 帧结构(与设备端一致):
///   [4B seq][4B ts][1B kind明文][12B nonce][16B tag][AES-GCM 密文]
///   密钥 = sha256(media_token)
class MediaSession {
  static const int _maxFrame = 2 * 1024 * 1024;

  final String host;
  final String sn;
  final String webToken;

  Socket? _sock;
  bool _running = false;
  String? _mediaToken;
  SecretKey? _key;
  final AesGcm _aes = AesGcm.with256bits();

  final ByteFifo _fifo = ByteFifo(maxBytes: 16 * 1024 * 1024);

  /// 连接状态回调(用于 UI 提示)
  void Function(String msg)? onLog;

  MediaSession({required this.host, required this.sn, required this.webToken});

  bool get connected => _running;

  ByteFifo get fifo => _fifo;

  void log(String s) {
    onLog?.call(s);
  }

  /// 连接媒体通道 8008, 以 viewer 身份鉴权, 循环收帧解密写入 FIFO
  Future<void> start() async {
    _running = true;
    await _connect();
    unawaited(_readLoop());
  }

  Future<void> _connect() async {
    final sock = await Socket.connect(host, 8008,
        timeout: const Duration(seconds: 8));
    sock.setOption(SocketOption.tcpNoDelay, true);
    _sock = sock;
    // 首包: JSON 鉴权 [4B len][body]
    final auth = utf8.encode(jsonEncode(
        {'type': 'viewer', 'token': webToken, 'sn': sn}));
    _sendFramed(auth);
    log('已连接媒体通道 $host:8008, 等待鉴权...');
    // 读鉴权回复(服务端下发 media_token)
    final replyRaw = await _readFrame();
    if (replyRaw == null) {
      throw const SocketException('媒体通道连接被关闭');
    }
    final reply = jsonDecode(utf8.decode(replyRaw)) as Map<String, dynamic>;
    if (reply['status'] != 'ok') {
      throw Exception('媒体鉴权失败: ${reply['error'] ?? reply['status']}');
    }
    _mediaToken = reply['media_token'] as String?;
    if (_mediaToken == null || _mediaToken!.isEmpty) {
      log('设备当前未推流, 已订阅等待...');
    } else {
      final keyBytes = crypto.sha256.convert(utf8.encode(_mediaToken!)).bytes;
      _key = SecretKey(Uint8List.fromList(keyBytes));
      log('鉴权成功, media_token 已获取');
    }
  }

  Future<void> _readLoop() async {
    try {
      while (_running) {
        final frame = await _readFrame();
        if (frame == null) break;
        if (_key == null) {
          // 设备开始推流后 token 才会存在; 首次收到帧时若无 key 则无法解密
          continue;
        }
        if (frame.length < 9 + 12 + 16) continue; // 头+nonce+tag
        final nonce = frame.sublist(9, 9 + 12);
        final mac = frame.sublist(9 + 12, 9 + 12 + 16);
        final cipher = frame.sublist(9 + 12 + 16);
        try {
          final clear = await _aes.decrypt(
              SecretBox(cipher, nonce: nonce, mac: Mac(mac)),
              secretKey: _key!);
          _fifo.push(clear);
        } catch (e) {
          // 解密失败(如 token 轮换), 跳过该帧
        }
      }
    } catch (e) {
      log('媒体通道异常: $e');
    } finally {
      await dispose();
    }
  }

  void _sendFramed(List<int> data) {
    final head = ByteData(4)..setUint32(0, data.length);
    _sock!.add(head.buffer.asUint8List());
    _sock!.add(data);
    _sock!.flush();
  }

  Future<Uint8List?> _readFrame() async {
    final sock = _sock;
    if (sock == null) return null;
    final head = await _readExact(4);
    if (head == null) return null;
    final len = ByteData.sublistView(head).getUint32(0);
    if (len <= 0 || len > _maxFrame) return null;
    return _readExact(len);
  }

  Future<Uint8List?> _readExact(int n) async {
    final sock = _sock;
    if (sock == null) return null;
    final out = BytesBuilder(copy: false);
    while (out.length < n) {
      final chunk = await sock.timeout(const Duration(seconds: 30)).first;
      if (chunk.isEmpty) return null;
      out.add(chunk);
    }
    return out.takeBytes();
  }

  Future<void> dispose() async {
    _running = false;
    try {
      _sock?.destroy();
    } catch (_) {}
    _sock = null;
    _fifo.close();
  }
}

/// 有界 FIFO 字节缓冲: 媒体线程 push 解密帧, media_kit 数据源 take 读取
class ByteFifo {
  final List<int> _data = [];
  final int maxBytes;
  Completer<void>? _waiter;
  bool _closed = false;

  ByteFifo({required this.maxBytes});

  bool get isClosed => _closed;

  void push(List<int> chunk) {
    if (_closed) return;
    _data.addAll(chunk);
    // 超限丢旧数据(跳帧, 监控可接受; 下个 IDR 自愈)
    while (_data.length > maxBytes) {
      final over = _data.length - maxBytes;
      final drop = over > 65536 ? over : 65536;
      if (_data.length <= drop) {
        _data.clear();
        break;
      }
      _data.removeRange(0, drop);
    }
    _waiter?.complete();
    _waiter = null;
  }

  /// 取最多 [maxLen] 字节; 无数据时阻塞等待
  Future<Uint8List> take(int maxLen) async {
    while (_data.isEmpty) {
      if (_closed) return Uint8List(0);
      final w = Completer<void>();
      _waiter = w;
      await w.future;
    }
    final n = _data.length > maxLen ? maxLen : _data.length;
    final out = Uint8List.fromList(_data.sublist(0, n));
    _data.removeRange(0, n);
    return out;
  }

  void close() {
    _closed = true;
    _waiter?.complete();
    _waiter = null;
  }
}
