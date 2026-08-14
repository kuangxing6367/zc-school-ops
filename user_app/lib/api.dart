import 'dart:convert';

import 'package:http/http.dart' as http;

/// 设备信息(服务端 /api/devices 返回)
class Device {
  final String sn;
  final String osVer;
  final String ip;
  final String status;
  final String? lastHeartbeat;
  final int activeTokens;

  Device({
    required this.sn,
    required this.osVer,
    required this.ip,
    required this.status,
    this.lastHeartbeat,
    required this.activeTokens,
  });

  bool get online => status == 'online';

  factory Device.fromJson(Map<String, dynamic> j) => Device(
        sn: (j['sn'] ?? '') as String,
        osVer: (j['os_ver'] ?? '') as String,
        ip: (j['ip_address'] ?? '') as String,
        status: (j['session_status'] ?? 'offline') as String,
        lastHeartbeat: j['last_heartbeat'] as String?,
        activeTokens: (j['active_tokens'] ?? 0) as int,
      );
}

/// 用户端 REST API 客户端
class ServerApi {
  String host;
  String? token;

  ServerApi(this.host) {
    _host = host;
  }

  static String _host = '127.0.0.1';
  static const int httpPort = 8006;
  static const int mediaPort = 8008;

  static String get httpBase => 'http://$_host:$httpPort';

  /// 登录, 成功后保存会话 token
  static Future<Map<String, dynamic>> login(
      String username, String password) async {
    final resp = await http
        .post(Uri.parse('$httpBase/api/login'),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({'username': username, 'password': password}))
        .timeout(const Duration(seconds: 8));
    final obj = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode == 200 && obj['token'] != null) {
      _token = obj['token'] as String;
    }
    return obj;
  }

  static String? _token;

  static String? get sessionToken => _token;

  static void setHost(String h) {
    _host = h;
  }

  /// 当前配置的服务器地址(预览页连媒体通道用)
  static String get hostForPreview => _host;

  static Map<String, String> _authHeaders() => {
        'Content-Type': 'application/json',
        if (_token != null) 'Authorization': 'Bearer $_token',
      };

  /// 设备列表
  static Future<List<Device>> devices() async {
    final resp = await http.get(Uri.parse('$httpBase/api/devices'),
        headers: _authHeaders()).timeout(const Duration(seconds: 8));
    final obj = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode != 200) {
      throw Exception(obj['error'] ?? '获取设备列表失败 (HTTP ${resp.statusCode})');
    }
    final list = (obj['devices'] as List? ?? []);
    return list
        .map((e) => Device.fromJson(e as Map<String, dynamic>))
        .toList();
  }

  /// 下发设备指令
  static Future<Map<String, dynamic>> command(
      String sn, String cmd, [Map<String, dynamic> params = const {}]) async {
    final resp = await http
        .post(Uri.parse('$httpBase/api/command'),
            headers: _authHeaders(),
            body: jsonEncode({'sn': sn, 'cmd': cmd, 'params': params}))
        .timeout(const Duration(seconds: 8));
    final obj = jsonDecode(utf8.decode(resp.bodyBytes)) as Map<String, dynamic>;
    if (resp.statusCode != 200) {
      throw Exception(obj['error'] ?? '指令下发失败 (HTTP ${resp.statusCode})');
    }
    return obj;
  }
}
