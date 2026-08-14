import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:media_kit/media_kit.dart';
import 'package:media_kit_video/media_kit_video.dart';

import 'api.dart';
import 'session.dart';

/// 监控预览页: viewer 连接 8008 -> 解密 H.264 帧 -> 本地 HTTP 流 -> libmpv 播放
class PreviewPage extends StatefulWidget {
  final String host;
  final Device device;

  const PreviewPage({super.key, required this.host, required this.device});

  @override
  State<PreviewPage> createState() => _PreviewPageState();
}

class _PreviewPageState extends State<PreviewPage> {
  late final Player _player;
  late final VideoController _controller;
  MediaSession? _session;
  HttpServer? _http;
  String _status = '连接中...';
  bool _disposed = false;

  @override
  void initState() {
    super.initState();
    _player = Player();
    _controller = VideoController(_player);
    _start();
  }

  Future<void> _start() async {
    try {
      final token = ServerApi.sessionToken;
      if (token == null) {
        throw Exception('未登录');
      }
      // 1) 本地 HTTP 流服务器: 解密帧通过 chunked 流喂给 libmpv
      _http = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
      final port = _http!.port;
      _session = MediaSession(
          host: widget.host, sn: widget.device.sn, webToken: token);
      _session!.onLog = (m) {
        if (mounted && !_disposed) setState(() => _status = m);
      };
      _http!.listen((req) async {
        if (req.uri.path != '/h264') {
          req.response.statusCode = HttpStatus.notFound;
          await req.response.close();
          return;
        }
        final sink = req.response;
        sink.headers.contentType = ContentType('video', 'h264');
        sink.headers.chunkedTransferEncoding = true;
        final fifo = _session!.fifo;
        try {
          while (!fifo.isClosed && !_disposed) {
            final chunk = await fifo.take(65536);
            if (chunk.isEmpty) break;
            sink.add(chunk);
          }
        } catch (_) {
          // 播放器断开(如离开页面), 忽略
        } finally {
          try {
            await sink.close();
          } catch (_) {}
        }
      });
      // 2) 先让 mpv 开始拉流(FIFO 空则阻塞等待)
      await _player.open(Media('http://127.0.0.1:$port/h264'));
      await _player.play();
      // 3) 连接媒体通道收帧解密
      await _session!.start();
      if (mounted && !_disposed) {
        setState(() => _status = '预览中');
      }
    } catch (e) {
      if (mounted && !_disposed) {
        setState(() => _status = '预览失败: $e');
      }
    }
  }

  Future<void> _cmd(String cmd, [Map<String, dynamic> params = const {}]) async {
    final scaffold = ScaffoldMessenger.of(context);
    try {
      final r = await ServerApi.command(widget.device.sn, cmd, params);
      scaffold.showSnackBar(
          SnackBar(content: Text('指令已下发: $cmd (${r['cmd_id']})')));
    } catch (e) {
      scaffold.showSnackBar(SnackBar(content: Text('指令失败: $e')));
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _session?.dispose();
    try {
      _http?.close(force: true);
    } catch (_) {}
    _player.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: Colors.black,
      appBar: AppBar(
        backgroundColor: Colors.black,
        foregroundColor: Colors.white,
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(widget.device.online ? '在线设备' : '离线设备',
                style: const TextStyle(fontSize: 16)),
            Text(widget.device.sn,
                style: const TextStyle(fontSize: 11, color: Colors.grey)),
          ],
        ),
        actions: [
          IconButton(
              tooltip: '锁屏',
              onPressed: () => _cmd('lock_screen'),
              icon: const Icon(Icons.lock)),
          IconButton(
              tooltip: '音量+',
              onPressed: () => _cmd('volume_up'),
              icon: const Icon(Icons.volume_up)),
          IconButton(
              tooltip: '静音',
              onPressed: () => _cmd('mute'),
              icon: const Icon(Icons.volume_off)),
          IconButton(
              tooltip: '重启',
              onPressed: () => _cmd('restart'),
              icon: const Icon(Icons.refresh)),
        ],
      ),
      body: Column(
        children: [
          Expanded(
            child: Stack(
              fit: StackFit.expand,
              children: [
                Video(controller: _controller, fit: BoxFit.contain),
                Positioned(
                  left: 8,
                  bottom: 8,
                  child: Text(_status,
                      style: const TextStyle(
                          color: Colors.white70,
                          fontSize: 12,
                          backgroundColor: Colors.black54)),
                ),
              ],
            ),
          ),
          SafeArea(
            top: false,
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 8),
              child: Wrap(
                spacing: 8,
                children: [
                  OutlinedButton.icon(
                      onPressed: () => _cmd('popup',
                          {'message': '请保持安静', 'title': '监控提示'}),
                      icon: const Icon(Icons.notification_important),
                      label: const Text('弹窗')),
                  OutlinedButton.icon(
                      onPressed: () => _cmd('set_volume', {'level': 30}),
                      icon: const Icon(Icons.volume_down),
                      label: const Text('音量30%')),
                  OutlinedButton.icon(
                      onPressed: () => _cmd('get_volume'),
                      icon: const Icon(Icons.graphic_eq),
                      label: const Text('查音量')),
                  OutlinedButton.icon(
                      onPressed: () => _cmd('stop_video'),
                      icon: const Icon(Icons.stop),
                      label: const Text('停止推流')),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}
