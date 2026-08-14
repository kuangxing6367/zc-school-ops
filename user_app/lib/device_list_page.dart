import 'package:flutter/material.dart';

import 'api.dart';
import 'preview_page.dart';

/// 设备列表页: 展示所有设备, 点击进入监控预览
class DeviceListPage extends StatefulWidget {
  const DeviceListPage({super.key});

  @override
  State<DeviceListPage> createState() => _DeviceListPageState();
}

class _DeviceListPageState extends State<DeviceListPage> {
  List<Device> _devices = [];
  bool _loading = true;
  String _error = '';

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = '';
    });
    try {
      final list = await ServerApi.devices();
      if (!mounted) return;
      setState(() {
        _devices = list;
        _loading = false;
      });
    } catch (e) {
      if (!mounted) return;
      setState(() {
        _error = '$e';
        _loading = false;
      });
    }
  }

  Future<void> _logout() async {
    Navigator.of(context).popUntil((r) => r.isFirst);
  }

  @override
  Widget build(BuildContext context) {
    final online = _devices.where((d) => d.online).length;
    return Scaffold(
      appBar: AppBar(
        title: const Text('设备列表'),
        actions: [
          TextButton.icon(
            onPressed: _logout,
            icon: const Icon(Icons.logout),
            label: const Text('退出'),
          ),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: _load,
        child: _buildBody(online),
      ),
    );
  }

  Widget _buildBody(int online) {
    if (_loading) {
      return const Center(child: CircularProgressIndicator());
    }
    if (_error.isNotEmpty) {
      return ListView(
        children: [
          const SizedBox(height: 120),
          const Icon(Icons.cloud_off, size: 56, color: Colors.grey),
          const SizedBox(height: 12),
          Center(child: Text('加载失败: $_error')),
          const SizedBox(height: 12),
          Center(
            child: ElevatedButton(onPressed: _load, child: const Text('重试')),
          ),
        ],
      );
    }
    if (_devices.isEmpty) {
      return ListView(
        children: [
          const SizedBox(height: 120),
          const Icon(Icons.videocam_off, size: 56, color: Colors.grey),
          const SizedBox(height: 12),
          const Center(child: Text('暂无设备, 请确认设备端已注册')),
          const SizedBox(height: 12),
          Center(
            child: ElevatedButton(onPressed: _load, child: const Text('刷新')),
          ),
        ],
      );
    }
    return ListView.builder(
      itemCount: _devices.length + 1,
      itemBuilder: (context, i) {
        if (i == 0) {
          return Padding(
            padding: const EdgeInsets.fromLTRB(16, 10, 16, 4),
            child: Text('共 ${_devices.length} 台, 在线 $online 台',
                style: const TextStyle(color: Colors.grey, fontSize: 12)),
          );
        }
        final d = _devices[i - 1];
        return Card(
          margin: const EdgeInsets.symmetric(horizontal: 12, vertical: 5),
          child: ListTile(
            leading: CircleAvatar(
              backgroundColor: d.online ? Colors.green : Colors.grey,
              child: Icon(
                d.online ? Icons.videocam : Icons.videocam_off,
                color: Colors.white,
              ),
            ),
            title: Text('SN: ${d.sn}', style: const TextStyle(fontSize: 13)),
            subtitle: Text(
              '${d.osVer.isEmpty ? '-' : d.osVer}  |  ${d.ip.isEmpty ? '-' : d.ip}  |  '
              '心跳: ${d.lastHeartbeat ?? '-'}',
              style: const TextStyle(fontSize: 11),
            ),
            trailing: const Icon(Icons.chevron_right),
            onTap: d.online
                ? () {
                    Navigator.of(context).push(MaterialPageRoute(
                      builder: (_) => PreviewPage(host: _currentHost(), device: d),
                    ));
                  }
                : null,
          ),
        );
      },
    );
  }

  String _currentHost() {
    return ServerApi.hostForPreview;
  }
}
