import 'package:flutter/material.dart';
import 'package:media_kit/media_kit.dart';

import 'api.dart';
import 'device_list_page.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  MediaKit.ensureInitialized();
  runApp(const SchoolMonitorApp());
}

class SchoolMonitorApp extends StatelessWidget {
  const SchoolMonitorApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: '校园监控',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        colorScheme: ColorScheme.fromSeed(seedColor: Colors.blue),
        useMaterial3: true,
      ),
      home: const LoginPage(),
    );
  }
}

/// 登录页: 服务器地址 + 账号密码
class LoginPage extends StatefulWidget {
  const LoginPage({super.key});

  @override
  State<LoginPage> createState() => _LoginPageState();
}

class _LoginPageState extends State<LoginPage> {
  final _hostCtrl = TextEditingController(text: '127.0.0.1');
  final _userCtrl = TextEditingController(text: '');
  final _passCtrl = TextEditingController(text: '');
  bool _busy = false;
  String _err = '';

  @override
  void dispose() {
    _hostCtrl.dispose();
    _userCtrl.dispose();
    _passCtrl.dispose();
    super.dispose();
  }

  Future<void> _login() async {
    final host = _hostCtrl.text.trim();
    if (host.isEmpty) {
      setState(() => _err = '请输入服务器地址');
      return;
    }
    setState(() {
      _busy = true;
      _err = '';
    });
    ServerApi.setHost(host);
    try {
      final r = await ServerApi.login(_userCtrl.text.trim(), _passCtrl.text);
      if (!mounted) return;
      if (r['token'] == null) {
        setState(() {
          _busy = false;
          _err = r['error'] ?? '登录失败';
        });
        return;
      }
      Navigator.of(context).pushReplacement(
          MaterialPageRoute(builder: (_) => const DeviceListPage()));
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _busy = false;
        _err = '连接失败: $e';
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: Center(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(32),
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 420),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                const Icon(Icons.school, size: 64, color: Colors.blue),
                const SizedBox(height: 8),
                const Text('校园设备监控系统',
                    textAlign: TextAlign.center,
                    style:
                        TextStyle(fontSize: 22, fontWeight: FontWeight.bold)),
                const SizedBox(height: 28),
                TextField(
                  controller: _hostCtrl,
                  decoration: const InputDecoration(
                    labelText: '服务器地址',
                    hintText: 'IP 或域名, 内网/公网均可',
                    prefixIcon: Icon(Icons.dns),
                    border: OutlineInputBorder(),
                  ),
                  onSubmitted: (_) => _login(),
                ),
                const SizedBox(height: 14),
                TextField(
                  controller: _userCtrl,
                  decoration: const InputDecoration(
                    labelText: '用户名',
                    prefixIcon: Icon(Icons.person),
                    border: OutlineInputBorder(),
                  ),
                  onSubmitted: (_) => _login(),
                ),
                const SizedBox(height: 14),
                TextField(
                  controller: _passCtrl,
                  obscureText: true,
                  decoration: const InputDecoration(
                    labelText: '密码',
                    prefixIcon: Icon(Icons.lock),
                    border: OutlineInputBorder(),
                  ),
                  onSubmitted: (_) => _login(),
                ),
                const SizedBox(height: 8),
                if (_err.isNotEmpty)
                  Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Text(_err,
                        style: const TextStyle(color: Colors.red, fontSize: 13)),
                  ),
                FilledButton(
                  onPressed: _busy ? null : _login,
                  style: FilledButton.styleFrom(
                      padding: const EdgeInsets.symmetric(vertical: 16)),
                  child: _busy
                      ? const SizedBox(
                          width: 20,
                          height: 20,
                          child: CircularProgressIndicator(strokeWidth: 2))
                      : const Text('登 录'),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
