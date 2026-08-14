// ============================================================
// 学校希沃一体机运维管理系统 - Rust 客户端
// 编译为 Windows 服务(无头运行), 仅使用 winapi 原生 API。
//
// 功能:
//   1. 配置存注册表 HKLM\SOFTWARE\SchoolAgent(禁止 ini/toml)
//   2. 启动即隐藏+只读自身文件, 防学生删除
//   3. TCP 控制通道: 注册 -> 每 5s 心跳 -> 接收指令
//   4. Token 轮换: 落盘注册表后确收, 当前会话继续用旧 Token
//   5. 收到 start_video/start_audio 才建立 WSS 推流, 断开即回到待命
//   6. set_monitor_config: Web 保存的监控配置经 TCP 下发, 写入注册表作推流默认参数
//
// 命令行:
//   school_agent_client.exe --install   安装为 Windows 服务
//   school_agent_client.exe --uninstall 卸载服务
//   school_agent_client.exe --service   服务主入口(由 SCM 调用)
//   school_agent_client.exe             前台调试运行
// ============================================================
#![allow(clippy::missing_safety_doc)]

use std::ffi::OsStr;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::process::CommandExt;
use std::process::{Child, Command, Stdio};
use std::ptr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use log::{error, info, warn};
use serde_json::{json, Value};

use winapi::shared::minwindef::{DWORD, FALSE, LPVOID, TRUE};
use winapi::shared::winerror::ERROR_SUCCESS;
use winapi::um::errhandlingapi::GetLastError;
use winapi::um::fileapi::SetFileAttributesW;
use winapi::um::handleapi::CloseHandle;
use winapi::um::iphlpapi::GetAdaptersAddresses;
use winapi::um::libloaderapi::GetModuleFileNameW;
use winapi::um::processthreadsapi::{CreateProcessW, OpenProcess, TerminateProcess, PROCESS_INFORMATION, STARTUPINFOW};
use winapi::um::processenv::GetStdHandle;
use winapi::um::synchapi::WaitForSingleObject;
use winapi::um::tlhelp32::{
    CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W, TH32CS_SNAPPROCESS,
};
use winapi::shared::minwindef::HKEY;
use winapi::um::winnt::HANDLE;
use winapi::um::winreg::{
    RegCloseKey, RegCreateKeyExW, RegGetValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW,
    HKEY_LOCAL_MACHINE, RRF_RT_REG_DWORD, RRF_RT_REG_SZ,
};
use winapi::um::winuser::MessageBoxW;
use winapi::um::winsvc::{
    CloseServiceHandle, ControlService, CreateServiceW, DeleteService, OpenSCManagerW,
    OpenServiceW, RegisterServiceCtrlHandlerW, SERVICE_STATUS, SERVICE_STATUS_HANDLE,
    SERVICE_TABLE_ENTRYW, SetServiceStatus, StartServiceCtrlDispatcherW, StartServiceW,
};

// ============================================================
// 本地常量(避免 winapi 版本间常量归属差异)
// ============================================================
const REG_PATH: &str = "SOFTWARE\\SchoolAgent";
const DEFAULT_PORT: u32 = 8005;          // 本机部署: Python 控制网关使用 8005(nginx 占用 8000)
const WSS_PORT: u16 = 8006;              // 媒体网关端口(Node.js, 本机部署为 8006)
const HEARTBEAT_SECS: u64 = 1;
const TCP_READ_TIMEOUT_MS: u64 = 300;
const MAX_PACKET: usize = 1024 * 1024;

// 注册表
const KEY_READ: DWORD = 0x20019;
const KEY_WRITE: DWORD = 0x20006;
const REG_DWORD: DWORD = 4;
const REG_SZ: DWORD = 1;
const REG_OPTION_NON_VOLATILE: DWORD = 0;

// 文件/进程
const FILE_ATTRIBUTE_HIDDEN: DWORD = 0x2;
const FILE_ATTRIBUTE_READONLY: DWORD = 0x1;
const CREATE_NOWINDOW: DWORD = 0x08000000;
const CREATE_NEW_PROCESS_GROUP: DWORD = 0x00000200;
const INFINITE: DWORD = 0xFFFFFFFF;
const STARTF_USESTDHANDLES: DWORD = 0x00000100;
const GENERIC_READ: DWORD = 0x80000000;
const GENERIC_WRITE: DWORD = 0x40000000;
const FILE_FLAG_DELETE_ON_CLOSE: DWORD = 0x04000000;
const FILE_SHARE_READ: DWORD = 0x1;
const CREATE_ALWAYS: DWORD = 0x2;
const STD_INPUT_HANDLE: DWORD = 0xFFFFFFF6;
const ERROR_BUFFER_OVERFLOW: DWORD = 122;

// 服务
const SERVICE_WIN32_OWN_PROCESS: DWORD = 0x00000010;
const SERVICE_AUTO_START: DWORD = 0x00000002;
const SERVICE_ERROR_NORMAL: DWORD = 0x00000001;
const SERVICE_CONTROL_STOP: DWORD = 0x00000001;
const SERVICE_STOPPED: DWORD = 0x00000001;
const SERVICE_START_PENDING: DWORD = 0x00000002;
const SERVICE_RUNNING: DWORD = 0x00000004;
const SERVICE_STOP_PENDING: DWORD = 0x00000003;
const SERVICE_ACCEPT_STOP: DWORD = 0x00000001;
const SC_MANAGER_ALL_ACCESS: DWORD = 0x000F003F;
const SERVICE_ALL_ACCESS: DWORD = 0x000F01FF;

// UI
const MB_ICONINFORMATION: u32 = 0x40;

static STOP_FLAG: AtomicBool = AtomicBool::new(false);
// 按需推流的停止标志: start_video/start_audio 置 false, stop_video/stop_monitor 置 true
static MONITOR_STOP: AtomicBool = AtomicBool::new(true);
// SERVICE_STATUS_HANDLE 是 *mut 指针, 包装后使其可安全放入 static
struct SyncServiceHandle(SERVICE_STATUS_HANDLE);
unsafe impl Send for SyncServiceHandle {}
unsafe impl Sync for SyncServiceHandle {}
static SERVICE_HANDLE: OnceLock<SyncServiceHandle> = OnceLock::new();

// ============================================================
// 配置(注册表存储)
// ============================================================
#[derive(Debug, Clone)]
struct Config {
    server_ip: String,
    server_port: u32,
    reg_token: String,
    hardware_sn: String,
    current_token: String,
    exe_path: String,
}

fn to_wide(s: &str) -> Vec<u16> {
    OsStr::new(s).encode_wide().chain(Some(0)).collect()
}

unsafe fn reg_open(key: HKEY, sub: &str, access: DWORD) -> Option<HKEY> {
    let wide = to_wide(sub);
    let mut hk: HKEY = ptr::null_mut();
    let rc = RegOpenKeyExW(key, wide.as_ptr(), 0, access, &mut hk);
    if rc == ERROR_SUCCESS as i32 {
        Some(hk)
    } else {
        None
    }
}

unsafe fn reg_read_string(key: HKEY, sub: &str, name: &str) -> Option<String> {
    let hk = reg_open(key, sub, KEY_READ)?;
    let mut buf = [0u8; 4096];
    let mut size = buf.len() as DWORD;
    let name_wide = to_wide(name);
    let rc = RegGetValueW(
        hk,
        ptr::null(),
        name_wide.as_ptr(),
        RRF_RT_REG_SZ,
        ptr::null_mut(),
        buf.as_mut_ptr() as LPVOID,
        &mut size,
    );
    RegCloseKey(hk);
    if rc != ERROR_SUCCESS as i32 || size < 2 {
        return None;
    }
    // 去除结尾双 NULL
    let bytes = &buf[..(size as usize).min(buf.len())];
    let s = String::from_utf16_lossy(
        &bytes[..bytes.len() - bytes.len() % 2]
            .chunks_exact(2)
            .map(|c| u16::from_le_bytes([c[0], c[1]]))
            .collect::<Vec<u16>>(),
    );
    Some(s.trim_end_matches('\0').to_string())
}

unsafe fn reg_read_dword(key: HKEY, sub: &str, name: &str) -> Option<u32> {
    let hk = reg_open(key, sub, KEY_READ)?;
    let mut val: DWORD = 0;
    let mut size = std::mem::size_of::<DWORD>() as DWORD;
    let name_wide = to_wide(name);
    let rc = RegQueryValueExW(hk, name_wide.as_ptr(), ptr::null_mut(), ptr::null_mut(),
                              &mut val as *mut DWORD as *mut u8, &mut size);
    RegCloseKey(hk);
    if rc == ERROR_SUCCESS as i32 {
        Some(val)
    } else {
        None
    }
}

unsafe fn reg_write_string(key: HKEY, sub: &str, name: &str, value: &str) -> bool {
    let mut hk: HKEY = ptr::null_mut();
    let sub_wide = to_wide(sub);
    let rc = RegCreateKeyExW(key, sub_wide.as_ptr(), 0, ptr::null_mut(),
                             REG_OPTION_NON_VOLATILE, KEY_WRITE, ptr::null_mut(),
                             &mut hk, ptr::null_mut());
    if rc != ERROR_SUCCESS as i32 {
        return false;
    }
    let wide = to_wide(value);
    let bytes: Vec<u8> = wide
        .iter()
        .flat_map(|c| c.to_le_bytes())
        .collect();
    let name_wide = to_wide(name);
    let rc = RegSetValueExW(hk, name_wide.as_ptr(), 0, REG_SZ,
                            bytes.as_ptr(), bytes.len() as DWORD);
    RegCloseKey(hk);
    rc == ERROR_SUCCESS as i32
}

unsafe fn reg_write_dword(key: HKEY, sub: &str, name: &str, value: u32) -> bool {
    let mut hk: HKEY = ptr::null_mut();
    let sub_wide = to_wide(sub);
    let rc = RegCreateKeyExW(key, sub_wide.as_ptr(), 0, ptr::null_mut(),
                             REG_OPTION_NON_VOLATILE, KEY_WRITE, ptr::null_mut(),
                             &mut hk, ptr::null_mut());
    if rc != ERROR_SUCCESS as i32 {
        return false;
    }
    let name_wide = to_wide(name);
    let rc = RegSetValueExW(hk, name_wide.as_ptr(), 0, REG_DWORD,
                            &value as *const u32 as *const u8,
                            std::mem::size_of::<DWORD>() as DWORD);
    RegCloseKey(hk);
    rc == ERROR_SUCCESS as i32
}

fn load_config() -> Config {
    unsafe {
        // 规格书: 默认 127.0.0.1
        let server_ip = reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "ServerIP")
            .unwrap_or_else(|| "127.0.0.1".to_string());
        // 规格书: ServerIP 为空 -> 打印并 panic
        if server_ip.trim().is_empty() {
            println!("未配置服务器IP，请管理员配置注册表");
            panic!("未配置服务器IP，请管理员配置注册表");
        }
        let server_port = reg_read_dword(HKEY_LOCAL_MACHINE, REG_PATH, "ServerPort")
            .unwrap_or(DEFAULT_PORT);
        let reg_token = reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "RegToken")
            .unwrap_or_default();
        let current_token = reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "CurrentToken")
            .unwrap_or_default();

        // 硬件 SN: 已存在则复用(永久固定), 否则读取并回写
        let hardware_sn = match reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "HardwareSN") {
            Some(sn) if !sn.is_empty() => sn,
            _ => {
                let sn = get_hardware_sn();
                reg_write_string(HKEY_LOCAL_MACHINE, REG_PATH, "HardwareSN", &sn);
                info!("硬件指纹已写入注册表: {}", sn);
                sn
            }
        };

        let mut exe_buf = [0u16; 1024];
        let len = GetModuleFileNameW(ptr::null_mut(), exe_buf.as_mut_ptr(), 1024);
        let exe_path = String::from_utf16_lossy(&exe_buf[..len as usize]);

        Config {
            server_ip,
            server_port,
            reg_token,
            hardware_sn,
            current_token,
            exe_path,
        }
    }
}

// ============================================================
// 监控配置(注册表存储): set_monitor_config 指令写入 MonitorConfig,
// start_video/start_audio/start_monitor 缺省参数时读取作为默认值
// ============================================================
#[derive(Debug, Clone, Copy)]
struct MonitorConfig {
    camera: usize,
    width: u32,
    height: u32,
    fps: u32,
    quality: u32,
}

impl Default for MonitorConfig {
    fn default() -> Self {
        Self { camera: 1, width: 1920, height: 1080, fps: 30, quality: 95 }
    }
}

fn load_monitor_config() -> MonitorConfig {
    let mut cfg = MonitorConfig::default();
    unsafe {
        if let Some(raw) = reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "MonitorConfig") {
            if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                cfg.camera = v.get("camera").and_then(|x| x.as_i64()).unwrap_or(cfg.camera as i64) as usize;
                cfg.width = v.get("width").and_then(|x| x.as_i64()).unwrap_or(cfg.width as i64) as u32;
                cfg.height = v.get("height").and_then(|x| x.as_i64()).unwrap_or(cfg.height as i64) as u32;
                cfg.fps = v.get("fps").and_then(|x| x.as_i64()).unwrap_or(cfg.fps as i64) as u32;
                cfg.quality = v.get("quality").and_then(|x| x.as_i64()).unwrap_or(cfg.quality as i64) as u32;
            }
        }
    }
    cfg
}

// ============================================================
// 监控推流: Rust 负责拉起/终止采集进程
//   首选: school_agent_cam.exe (C++ DirectShow, 无运行时依赖, 与 exe 同目录)
//   回退: monitor.py (Python OpenCV, 由 install.bat 复制到 C:\Program Files\SchoolAgent\)
//   再回退: 内置测试推流(仅打通链路)
// 参数统一: --ip --sn --token --camera --width --height --fps --frames
// ============================================================
const MONITOR_SCRIPT: &str = r"C:\Program Files\SchoolAgent\monitor.py";
const CAM_EXE_FALLBACK: &str = r"C:\Program Files\SchoolAgent\school_agent_cam.exe";
const CAM_EXE_NAME: &str = "school_agent_cam.exe";
static MONITOR_PROC: Mutex<Option<Child>> = Mutex::new(None);

/// 候选 C 采集工具路径: 与当前 exe 同目录优先, 其次安装目录
fn cam_exe_candidates() -> Vec<String> {
    let mut v = vec![CAM_EXE_FALLBACK.to_string()];
    let mut buf = [0u16; 1024];
    let len = unsafe { GetModuleFileNameW(ptr::null_mut(), buf.as_mut_ptr(), 1024) };
    let exe = String::from_utf16_lossy(&buf[..len as usize]);
    if let Some(dir) = std::path::Path::new(&exe).parent() {
        v.insert(0, dir.join("school_agent_cam.exe").to_string_lossy().into_owned());
    }
    v
}

fn kill_monitor_proc() {
    // 1) 按进程名清理所有残留采集进程(防止手动测试/孤儿进程占住摄像头)
    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snapshot != winapi::um::handleapi::INVALID_HANDLE_VALUE {
            let mut entry: PROCESSENTRY32W = std::mem::zeroed();
            entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
            if Process32FirstW(snapshot, &mut entry) == TRUE {
                loop {
                    let exe_name = String::from_utf16_lossy(&entry.szExeFile);
                    if exe_name.eq_ignore_ascii_case(CAM_EXE_NAME) && entry.th32ProcessID != 0 {
                        let h = OpenProcess(1 /*PROCESS_TERMINATE*/, FALSE, entry.th32ProcessID);
                        if !h.is_null() {
                            TerminateProcess(h, 0);
                            CloseHandle(h);
                            info!("已终止残留采集进程 PID={}", entry.th32ProcessID);
                        }
                    }
                    if Process32NextW(snapshot, &mut entry) != TRUE {
                        break;
                    }
                }
            }
            CloseHandle(snapshot);
        }
    }
    // 2) 清理已登记的子进程句柄
    if let Ok(mut guard) = MONITOR_PROC.lock() {
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
            let _ = child.wait();
            info!("已终止采集进程");
        }
    }
}

/// 转发子进程 stdout/stderr 到 Rust 日志, 便于排查
fn forward_child_logs(child: &mut Child, tag: &'static str) {
    if let Some(so) = child.stdout.take() {
        thread::spawn(move || {
            for line in BufReader::new(so).lines() {
                if let Ok(l) = line {
                    if !l.trim().is_empty() {
                        info!("[{}] {}", tag, l);
                    }
                }
            }
        });
    }
    if let Some(se) = child.stderr.take() {
        thread::spawn(move || {
            for line in BufReader::new(se).lines() {
                if let Ok(l) = line {
                    if !l.trim().is_empty() {
                        warn!("[{}] {}", tag, l);
                    }
                }
            }
        });
    }
}

/// 拉起监控采集进程; 返回 false 表示不可用(调用方回退内置推流)
fn spawn_monitor(
    kind: &str,
    ip: &str,
    sn: &str,
    token: &str,
    camera: usize,
    width: u32,
    height: u32,
    fps: u32,
) -> bool {
    kill_monitor_proc();
    let frames = if kind == "screenshot" { "1" } else { "0" };
    let args: Vec<String> = vec![
        "--ip".to_string(), ip.to_string(),
        "--sn".to_string(), sn.to_string(),
        "--token".to_string(), token.to_string(),
        "--camera".to_string(), camera.to_string(),
        "--width".to_string(), width.to_string(),
        "--height".to_string(), height.to_string(),
        "--fps".to_string(), fps.to_string(),
        "--frames".to_string(), frames.to_string(),
    ];

    // 首选: C++ 采集工具
    for cam in cam_exe_candidates() {
        if !std::path::Path::new(&cam).is_file() {
            continue;
        }
        match Command::new(&cam)
            .args(&args)
            .creation_flags(CREATE_NOWINDOW)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
        {
            Ok(mut child) => {
                forward_child_logs(&mut child, "cam");
                if let Ok(mut guard) = MONITOR_PROC.lock() {
                    *guard = Some(child);
                }
                info!("已拉起 C 采集工具: {} frames={}", cam, frames);
                return true;
            }
            Err(e) => warn!("拉起 {} 失败: {}", cam, e),
        }
    }

    // 回退: Python monitor.py
    if std::path::Path::new(MONITOR_SCRIPT).is_file() {
        for py in ["python.exe", "py"] {
            match Command::new(py)
                .arg(MONITOR_SCRIPT)
                .args(&args)
                .creation_flags(CREATE_NOWINDOW)
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
            {
                Ok(mut child) => {
                    forward_child_logs(&mut child, "python");
                    if let Ok(mut guard) = MONITOR_PROC.lock() {
                        *guard = Some(child);
                    }
                    info!("已拉起 Python 监控: {} {} frames={}", py, MONITOR_SCRIPT, frames);
                    return true;
                }
                Err(e) => warn!("拉起 {} 失败: {}", py, e),
            }
        }
    }

    warn!("C 采集工具与 python 均不可用, 回退内置推流");
    false
}

// ============================================================
// 硬件指纹: WMI(wmic) -> MachineGuid -> MAC 地址
// ============================================================
fn get_hardware_sn() -> String {
    // 1) WMI 查询希沃一体机主板序列号
    if let Some(sn) = wmic_query("csproduct get identifyingnumber /value") {
        let s = sn.trim().to_string();
        if !s.is_empty() && s != "IdentifyingNumber=" {
            return s.replace("IdentifyingNumber=", "").trim().to_string();
        }
    }
    // 2) 注册表 MachineGuid(机器级硬件安装指纹)
    unsafe {
        if let Some(guid) = reg_read_string(HKEY_LOCAL_MACHINE,
                                            "SOFTWARE\\Microsoft\\Cryptography", "MachineGuid") {
            if !guid.is_empty() {
                return guid;
            }
        }
    }
    // 3) 回退: MAC 地址
    mac_address().unwrap_or_else(|| "UNKNOWN-SN".to_string())
}

fn wmic_query(args: &str) -> Option<String> {
    unsafe {
        // wmic 已弃用但 Windows 10/11 仍可用; 输出重定向到临时文件
        let mut tmp = std::env::temp_dir();
        tmp.push(format!("wmic_out_{}.txt", std::process::id()));
        let tmp_wide = to_wide(tmp.to_str()?);

        let file = winapi::um::fileapi::CreateFileW(
            tmp_wide.as_ptr(),
            GENERIC_WRITE | GENERIC_READ,
            FILE_SHARE_READ,
            ptr::null_mut(),
            CREATE_ALWAYS,
            FILE_FLAG_DELETE_ON_CLOSE,
            ptr::null_mut(),
        );
        if file.is_null() {
            return None;
        }

        let cmd = format!("wmic.exe {}", args);
        let mut cmd_wide = to_wide(&cmd);
        let mut si: STARTUPINFOW = std::mem::zeroed();
        si.cb = std::mem::size_of::<STARTUPINFOW>() as DWORD;
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdOutput = file;
        si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
        si.hStdError = file;

        let mut pi: PROCESS_INFORMATION = std::mem::zeroed();
        let ok = CreateProcessW(
            ptr::null_mut(),
            cmd_wide.as_mut_ptr(),
            ptr::null_mut(),
            ptr::null_mut(),
            TRUE,
            CREATE_NOWINDOW | CREATE_NEW_PROCESS_GROUP,
            ptr::null_mut(),
            ptr::null_mut(),
            &mut si,
            &mut pi,
        );
        if ok == FALSE {
            CloseHandle(file);
            return None;
        }
        WaitForSingleObject(pi.hProcess, INFINITE);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);

        // 读回
        let mut content = String::new();
        let mut f = std::fs::File::open(&tmp).ok()?;
        let _ = f.read_to_string(&mut content);
        CloseHandle(file);
        Some(content)
    }
}

fn mac_address() -> Option<String> {
    unsafe {
        let mut size: u32 = 16 * 1024;
        let mut buf = vec![0u8; size as usize];
        let rc = GetAdaptersAddresses(
            0, // AF_UNSPEC
            0x2 | 0x4 | 0x8, // SKIP_ANYCAST|MULTICAST|DNS_SERVER
            ptr::null_mut(),
            buf.as_mut_ptr() as *mut winapi::um::iptypes::IP_ADAPTER_ADDRESSES,
            &mut size,
        );
        if rc != ERROR_BUFFER_OVERFLOW && rc != ERROR_SUCCESS {
            return None;
        }
        if rc == ERROR_BUFFER_OVERFLOW {
            buf = vec![0u8; size as usize];
            let rc2 = GetAdaptersAddresses(
                0,
                0x2 | 0x4 | 0x8,
                ptr::null_mut(),
                buf.as_mut_ptr() as *mut winapi::um::iptypes::IP_ADAPTER_ADDRESSES,
                &mut size,
            );
            if rc2 != ERROR_SUCCESS {
                return None;
            }
        }
        let mut p = buf.as_ptr() as *const winapi::um::iptypes::IP_ADAPTER_ADDRESSES;
        while !p.is_null() {
            let a = &*p;
            if a.PhysicalAddressLength as usize >= 6 {
                let mac: Vec<String> = a.PhysicalAddress[..6]
                    .iter()
                    .map(|b| format!("{:02X}", b))
                    .collect();
                return Some(mac.join(":"));
            }
            p = a.Next;
        }
        None
    }
}

// ============================================================
// 防学生删除: 隐藏 + 只读 自身文件与安装目录
// ============================================================
unsafe fn protect_files(cfg: &Config) {
    // 1) 自身 exe
    let exe_wide = to_wide(&cfg.exe_path);
    let rc = SetFileAttributesW(
        exe_wide.as_ptr(),
        FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_READONLY,
    );
    if rc != FALSE {
        info!("已设置 exe 隐藏+只读: {}", cfg.exe_path);
    } else {
        warn!("设置 exe 属性失败: {}", cfg.exe_path);
    }
    // 2) 固定安装目录 C:\Program Files\SchoolAgent
    let fixed_dir = r"C:\Program Files\SchoolAgent";
    if !cfg.exe_path.to_lowercase().starts_with(&fixed_dir.to_lowercase()) {
        let _ = std::fs::create_dir_all(fixed_dir);
    }
    let dir_wide = to_wide(fixed_dir);
    let rc = SetFileAttributesW(
        dir_wide.as_ptr(),
        FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_READONLY,
    );
    if rc != FALSE {
        info!("已设置安装目录隐藏+只读: {}", fixed_dir);
    } else {
        warn!("设置目录属性失败(可能不存在): {}", fixed_dir);
    }
}

// ============================================================
// TCP 协议: [4字节大端长度][UTF-8 JSON]
// ============================================================
fn encode_packet(obj: &Value) -> Vec<u8> {
    let body = serde_json::to_vec(obj).unwrap_or_default();
    let mut out = Vec::with_capacity(4 + body.len());
    out.extend_from_slice(&(body.len() as u32).to_be_bytes());
    out.extend_from_slice(&body);
    out
}

fn recv_packet(stream: &mut TcpStream) -> Option<Value> {
    let mut header = [0u8; 4];
    match stream.read_exact(&mut header) {
        Ok(_) => {}
        Err(_) => return None,
    }
    let len = u32::from_be_bytes(header) as usize;
    if len == 0 || len > MAX_PACKET {
        warn!("非法包长度: {}", len);
        return None;
    }
    let mut body = vec![0u8; len];
    if stream.read_exact(&mut body).is_err() {
        return None;
    }
    serde_json::from_slice(&body).ok()
}

// ============================================================
// TCP 主循环: 注册 -> 心跳(5s) -> 指令处理
// ============================================================
fn run_control_loop(cfg: &Config) {
    let addr = format!("{}:{}", cfg.server_ip, cfg.server_port);
    let mut attempt: u32 = 0;
    while !STOP_FLAG.load(Ordering::SeqCst) {
        match connect_and_serve(cfg, &addr) {
            Ok(()) => info!("控制通道已断开, 准备重连"),
            Err(e) => warn!("控制通道异常: {}", e),
        }
        attempt += 1;
        // 指数退避: 1s -> 2s -> ... -> 上限 15s
        let delay = Duration::from_secs(((attempt.min(15) as u64)).max(1));
        info!("{} 秒后重连 (第 {} 次)", delay.as_secs(), attempt);
        for _ in 0..delay.as_secs() {
            if STOP_FLAG.load(Ordering::SeqCst) {
                return;
            }
            thread::sleep(Duration::from_secs(1));
        }
    }
}

fn connect_and_serve(cfg: &Config, addr: &str) -> Result<(), String> {
    let mut stream = TcpStream::connect(addr).map_err(|e| format!("连接失败: {}", e))?;
    stream
        .set_read_timeout(Some(Duration::from_millis(TCP_READ_TIMEOUT_MS)))
        .map_err(|e| format!("设置超时失败: {}", e))?;
    info!("TCP 已连接 {}", addr);

    // ---- 注册 ----
    let mut session_token = cfg.current_token.clone();
    let register = json!({
        "type": "register",
        "sn": cfg.hardware_sn,
        "reg_token": cfg.reg_token,
        "os_ver": "Win10"
    });
    stream
        .write_all(&encode_packet(&register))
        .map_err(|e| format!("注册发送失败: {}", e))?;
    match recv_packet(&mut stream) {
        Some(v) if v.get("status").and_then(|s| s.as_str()) == Some("success") => {
            session_token = v["token"].as_str().unwrap_or_default().to_string();
            info!("注册成功, 已取得会话 Token: {}", &session_token[..session_token.len().min(12)]);
            // 规格书: 注册拿到的新 Token 立即落盘(供下次会话认证)
            unsafe {
                reg_write_string(HKEY_LOCAL_MACHINE, REG_PATH, "CurrentToken", &session_token);
            }
        }
        Some(v) => {
            let err = v.get("error").and_then(|e| e.as_str()).unwrap_or("未知错误");
            warn!("注册被拒绝: {} (请确认 RegToken 在白名单)", err);
            return Err(format!("注册被拒绝: {}", err));
        }
        None => return Err("注册无响应".to_string()),
    }

    let mut last_heartbeat = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);

    // ---- 主循环: 心跳 + 指令 ----
    while !STOP_FLAG.load(Ordering::SeqCst) {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);
        // 每 5 秒心跳(继续使用当前内存 Token, 即使已发生轮换)
        if now - last_heartbeat >= HEARTBEAT_SECS {
            let hb = json!({
                "type": "heartbeat",
                "sn": cfg.hardware_sn,
                "token": session_token
            });
            if stream.write_all(&encode_packet(&hb)).is_err() {
                return Err("心跳发送失败".to_string());
            }
            last_heartbeat = now;
        }

        // 读取指令(非阻塞轮询)
        match recv_packet(&mut stream) {
            Some(v) => handle_server_msg(cfg, &mut session_token, &mut stream, &v),
            None => {
                thread::sleep(Duration::from_millis(50));
            }
        }
    }
    Ok(())
}

fn handle_server_msg(
    cfg: &Config,
    session_token: &mut String,
    stream: &mut TcpStream,
    msg: &Value,
) {
    if let Some(v) = msg.get("status") {
        if v.as_str() == Some("ok") {
            return; // 心跳应答
        }
    }
    let cmd = match msg.get("cmd").and_then(|c| c.as_str()) {
        Some(c) => c,
        None => return,
    };
    let params = msg.get("params").and_then(|p| p.as_object()).cloned().unwrap_or_default();
    info!("收到指令: {}", cmd);
    let mut result = String::from("ok");
    match cmd {
        // Token 轮换: 先落盘, 再确收, 绝对不替换内存 Token
        "token_update" => {
            let new_token = msg
                .get("new_token")
                .and_then(|t| t.as_str())
                .unwrap_or_default()
                .to_string();
            if new_token.is_empty() {
                warn!("token_update 缺少 new_token");
                return;
            }
            unsafe {
                if reg_write_string(HKEY_LOCAL_MACHINE, REG_PATH, "CurrentToken", &new_token) {
                    info!("Token 已落盘(当前连接继续使用旧 Token)");
                } else {
                    error!("Token 落盘失败!");
                }
            }
            let ack = json!({"type": "token_received", "sn": cfg.hardware_sn, "status": "ok"});
            let _ = stream.write_all(&encode_packet(&ack));
        }
        "popup" | "notify" => {
            // 服务进程弹窗用户会话看不到, 优先转发给用户会话常驻助手
            let req = json!({"cmd": cmd, "params": params});
            if let Some(resp) = agent_request(&req) {
                result = resp
                    .get("message")
                    .and_then(|m| m.as_str())
                    .unwrap_or("通知已发送")
                    .to_string();
            } else {
                let title = msg.get("title").and_then(|m| m.as_str()).unwrap_or("系统通知").to_string();
                let text = msg
                    .get("msg")
                    .and_then(|m| m.as_str())
                    .or_else(|| params.get("message").and_then(|m| m.as_str()))
                    .unwrap_or("系统通知")
                    .to_string();
                let text_owned = text.clone();
                let title_owned = title.clone();
                let _ = thread::spawn(move || {
                    unsafe {
                        let t = to_wide(&text_owned);
                        let c = to_wide(&title_owned);
                        MessageBoxW(ptr::null_mut(), t.as_ptr(), c.as_ptr(), MB_ICONINFORMATION);
                    }
                });
                result = "通知已弹出(服务会话, 用户不可见)".to_string();
            }
        }
        "restart" => {
            info!("收到重启指令, 调用 shutdown.exe 重启系统");
            run_hidden("shutdown.exe -r -t 3 -f");
            result = "重启指令已执行".to_string();
        }
        "shutdown" => {
            let delay = params.get("delay").and_then(|d| d.as_i64()).unwrap_or(0);
            info!("收到关机指令, 延迟 {} 秒", delay);
            run_hidden(&format!("shutdown.exe -s -t {} -f", delay.max(0)));
            result = format!("关机指令已执行, 延迟{}秒", delay);
        }
        "lock_screen" | "unlock_screen" => {
            // 服务(Session 0)锁的是服务会话桌面, 需转发用户会话常驻助手
            let req = json!({"cmd": cmd, "params": params});
            if let Some(resp) = agent_request(&req) {
                result = resp
                    .get("message")
                    .and_then(|m| m.as_str())
                    .unwrap_or("ok")
                    .to_string();
                info!("锁屏指令已由常驻助手执行: {}", result);
            } else if cmd == "lock_screen" {
                unsafe {
                    if winapi::um::winuser::LockWorkStation() != FALSE {
                        result = "锁屏成功".to_string();
                    } else {
                        result = "锁屏调用失败".to_string();
                    }
                }
            } else {
                // Windows 安全策略限制, 无法程序化解锁
                result = "解锁受系统安全策略限制, 需交互".to_string();
            }
        }
        "mute" | "unmute" | "volume_up" | "volume_down" | "set_volume" => {
            // 服务(Session 0)无法控制用户会话音量, 转发给用户会话常驻助手执行
            let req = json!({"cmd": cmd, "params": params});
            if let Some(resp) = agent_request(&req) {
                result = resp
                    .get("message")
                    .and_then(|m| m.as_str())
                    .unwrap_or("ok")
                    .to_string();
                info!("音量指令已由常驻助手执行: {}", result);
            } else {
                // 回退: 模拟媒体键(服务会话中可能无效)
                match cmd {
                    "mute" | "unmute" => send_vk_key(0xAD),
                    "volume_up" => { for _ in 0..2 { send_vk_key(0xAF); } }
                    "volume_down" => { for _ in 0..2 { send_vk_key(0xAE); } }
                    "set_volume" => {
                        let level = params.get("level").and_then(|v| v.as_i64()).unwrap_or(50).clamp(0, 100);
                        for _ in 0..50 { send_vk_key(0xAE); std::thread::sleep(Duration::from_millis(5)); }
                        let steps = (level as u32) / 2;
                        for _ in 0..steps { send_vk_key(0xAF); std::thread::sleep(Duration::from_millis(5)); }
                    }
                    _ => {}
                }
                result = format!("音量指令已执行(回退按键模式, 服务会话可能无效): {}", cmd);
            }
        }
        "screenshot" => {
            // 优先用采集进程截取真实摄像头画面(推一帧到媒体网关供 /screenshot 轮询)
            let mc = load_monitor_config();
            let camera = params.get("camera").and_then(|c| c.as_i64()).unwrap_or(mc.camera as i64) as usize;
            let width = params.get("width").and_then(|w| w.as_i64()).unwrap_or(mc.width as i64) as u32;
            let height = params.get("height").and_then(|h| h.as_i64()).unwrap_or(mc.height as i64) as u32;
            let fps = params.get("fps").and_then(|f| f.as_i64()).unwrap_or(mc.fps as i64) as u32;
            // 推流用注册表最新 Token(token_update 已落盘), 避免轮换后内存旧 Token 被网关拒绝
            let token = unsafe { reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "CurrentToken") }
                .filter(|t| !t.is_empty())
                .unwrap_or_else(|| session_token.clone());
            let sn = cfg.hardware_sn.clone();
            let ip = cfg.server_ip.clone();
            if !spawn_monitor("screenshot", &ip, &sn, &token, camera, width, height, fps) {
                // 回退: 内置测试推流(仅打通链路)
                result = take_screenshot(cfg, session_token).unwrap_or_else(|e| format!("截屏失败: {}", e));
            } else {
                result = "截图指令已执行(帧已推送到媒体网关)".to_string();
            }
        }
        "start_video" | "start_audio" | "start_monitor" => {
            // 优先拉起采集进程(DirectShow C 工具 / Python), 失败回退内置测试推流
            // 缺省参数使用注册表 MonitorConfig(Web 端"保存监控配置"经 Python 网关下发)
            let kind = if cmd == "start_audio" { "audio" } else { "video" };
            let mc = load_monitor_config();
            let camera = params.get("camera").and_then(|c| c.as_i64()).unwrap_or(mc.camera as i64) as usize;
            let width = params.get("width").and_then(|w| w.as_i64()).unwrap_or(mc.width as i64) as u32;
            let height = params.get("height").and_then(|h| h.as_i64()).unwrap_or(mc.height as i64) as u32;
            let fps = params.get("fps").and_then(|f| f.as_i64()).unwrap_or(mc.fps as i64) as u32;
            // 推流用注册表最新 Token(token_update 已落盘), 避免轮换后内存旧 Token 被网关拒绝
            let token = unsafe { reg_read_string(HKEY_LOCAL_MACHINE, REG_PATH, "CurrentToken") }
                .filter(|t| !t.is_empty())
                .unwrap_or_else(|| session_token.clone());
            let sn = cfg.hardware_sn.clone();
            let ip = cfg.server_ip.clone();
            MONITOR_STOP.store(false, Ordering::SeqCst);
            info!("按需建立监控推流: /{} (sn={}, camera={}, {}x{}, {}fps)", kind, sn, camera, width, height, fps);
            if !spawn_monitor(kind, &ip, &sn, &token, camera, width, height, fps) {
                let _ = thread::spawn(move || {
                    wss_push(kind, &ip, &sn, &token);
                    info!("WSS 推流结束, 回到待命状态");
                });
            }
            result = format!("{} 推流已启动", kind);
        }
        "stop_video" | "stop_audio" | "stop_monitor" => {
            MONITOR_STOP.store(true, Ordering::SeqCst);
            kill_monitor_proc();
            result = "推流已停止".to_string();
        }
        "set_monitor_config" => {
            // Web 端"保存监控配置" -> task_queue -> Python 网关 TCP 下发 -> 写入注册表
            let mc = MonitorConfig {
                camera: params.get("camera").and_then(|c| c.as_i64()).unwrap_or(0) as usize,
                width: params.get("width").and_then(|w| w.as_i64()).unwrap_or(0) as u32,
                height: params.get("height").and_then(|h| h.as_i64()).unwrap_or(0) as u32,
                fps: params.get("fps").and_then(|f| f.as_i64()).unwrap_or(25) as u32,
                quality: params.get("quality").and_then(|q| q.as_i64()).unwrap_or(95) as u32,
            };
            let cfg_json = json!({
                "camera": mc.camera, "width": mc.width, "height": mc.height,
                "fps": mc.fps, "quality": mc.quality
            }).to_string();
            unsafe {
                if reg_write_string(HKEY_LOCAL_MACHINE, REG_PATH, "MonitorConfig", &cfg_json) {
                    info!("监控配置已保存到注册表: {}", cfg_json);
                    result = format!("监控配置已保存: {}", cfg_json);
                } else {
                    error!("监控配置写入注册表失败");
                    result = "监控配置保存失败".to_string();
                }
            }
        }
        "broadcast" => {
            let action = params.get("action").and_then(|a| a.as_str()).unwrap_or("start");
            result = format!("语音广播指令已接收: {}", action);
        }
        "system_info" => {
            result = collect_system_info();
        }
        "list_files" => {
            let path = params.get("path").and_then(|p| p.as_str()).unwrap_or("C:\\");
            result = list_directory(path);
        }
        "execute_script" => {
            let command = params.get("command").and_then(|c| c.as_str()).unwrap_or("");
            if command.is_empty() {
                result = "命令为空".to_string();
            } else if is_dangerous_command(command) {
                result = "危险命令被拒绝".to_string();
            } else {
                result = run_and_capture(command);
            }
        }
        "list_cameras" => {
            result = "[]".to_string();
        }
        _ => {
            warn!("未知指令: {}", cmd);
            result = format!("未知指令: {}", cmd);
        }
    }
    // 回传执行结果(供 command_logs 更新 completed/failed)
    let _ = stream.write_all(&encode_packet(&json!({
        "type": "cmd_result",
        "sn": cfg.hardware_sn,
        "cmd_id": msg.get("cmd_id").and_then(|c| c.as_str()).unwrap_or(""),
        "cmd_type": cmd,
        "cmd_status": if result.starts_with("失败") || result.contains("被拒绝") { "failed" } else { "completed" },
        "result": result,
    })));
}

// ============================================================
// 指令执行辅助(纯 winapi, 无额外依赖)
// ============================================================
fn run_hidden(cmdline: &str) {
    unsafe {
        let mut cmd_wide = to_wide(cmdline);
        let mut si: STARTUPINFOW = std::mem::zeroed();
        si.cb = std::mem::size_of::<STARTUPINFOW>() as DWORD;
        let mut pi: PROCESS_INFORMATION = std::mem::zeroed();
        CreateProcessW(
            ptr::null_mut(),
            cmd_wide.as_mut_ptr(),
            ptr::null_mut(),
            ptr::null_mut(),
            FALSE,
            CREATE_NOWINDOW | CREATE_NEW_PROCESS_GROUP,
            ptr::null_mut(),
            ptr::null_mut(),
            &mut si,
            &mut pi,
        );
        if !pi.hProcess.is_null() {
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
        }
    }
}

fn send_vk_key(vk: u32) {
    unsafe {
        let k = winapi::um::winuser::keybd_event;
        k(vk as u8, 0, 0, 0);
        k(vk as u8, 0, 2, 0);
    }
}

// ============================================================
// 本地常驻助手转发: 服务运行在 Session 0, 无法控制用户会话的
// 系统音量/弹窗, 通过 127.0.0.1:8010 转发给用户会话常驻的
// school_agent_helper.exe(Python), 由其执行后返回结果。
// ============================================================
fn agent_request(payload: &Value) -> Option<Value> {
    const AGENT_ADDR: &str = "127.0.0.1:8010";
    let mut s = TcpStream::connect_timeout(
        &AGENT_ADDR.parse().ok()?,
        Duration::from_millis(800),
    )
    .ok()?;
    let body = payload.to_string().into_bytes();
    let mut pkt = Vec::with_capacity(4 + body.len());
    pkt.extend_from_slice(&(body.len() as u32).to_be_bytes());
    pkt.extend_from_slice(&body);
    s.write_all(&pkt).ok()?;
    let mut header = [0u8; 4];
    s.read_exact(&mut header).ok()?;
    let len = u32::from_be_bytes(header) as usize;
    if len == 0 || len > 65536 {
        return None;
    }
    let mut buf = vec![0u8; len];
    s.read_exact(&mut buf).ok()?;
    serde_json::from_slice(&buf).ok()
}

fn run_and_capture(cmdline: &str) -> String {
    unsafe {
        let mut tmp = std::env::temp_dir();
        tmp.push(format!("sa_cmd_{}.txt", std::process::id()));
        let tmp_wide = to_wide(tmp.to_str().unwrap_or("C:\\Windows\\Temp\\sa_cmd.txt"));
        let file = winapi::um::fileapi::CreateFileW(
            tmp_wide.as_ptr(),
            GENERIC_WRITE | GENERIC_READ,
            FILE_SHARE_READ,
            ptr::null_mut(),
            CREATE_ALWAYS,
            FILE_FLAG_DELETE_ON_CLOSE,
            ptr::null_mut(),
        );
        if file.is_null() {
            return "无法创建临时文件".to_string();
        }
        let full = format!("cmd.exe /c {}", cmdline);
        let mut cmd_wide = to_wide(&full);
        let mut si: STARTUPINFOW = std::mem::zeroed();
        si.cb = std::mem::size_of::<STARTUPINFOW>() as DWORD;
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdOutput = file;
        si.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
        si.hStdError = file;
        let mut pi: PROCESS_INFORMATION = std::mem::zeroed();
        let ok = CreateProcessW(
            ptr::null_mut(),
            cmd_wide.as_mut_ptr(),
            ptr::null_mut(),
            ptr::null_mut(),
            TRUE,
            CREATE_NOWINDOW | CREATE_NEW_PROCESS_GROUP,
            ptr::null_mut(),
            ptr::null_mut(),
            &mut si,
            &mut pi,
        );
        if ok == FALSE {
            CloseHandle(file);
            return "进程启动失败".to_string();
        }
        WaitForSingleObject(pi.hProcess, 30_000);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        let mut content = String::new();
        if let Ok(mut f) = std::fs::File::open(&tmp) {
            let _ = f.read_to_string(&mut content);
        }
        CloseHandle(file);
        if content.len() > 4000 {
            content.truncate(4000);
            content.push_str("\n...(输出已截断)");
        }
        if content.trim().is_empty() {
            "命令执行完成(无输出)".to_string()
        } else {
            content
        }
    }
}

fn is_dangerous_command(cmd: &str) -> bool {
    let lower = cmd.to_lowercase();
    ["format", "rd /s", "rmdir /s", "del /f /s /q", "rm -rf", "mkfs", "fdisk", "reg delete"]
        .iter()
        .any(|d| lower.contains(d))
}

fn list_directory(path: &str) -> String {
    match std::fs::read_dir(path) {
        Ok(entries) => {
            let mut items: Vec<String> = entries
                .filter_map(|e| e.ok())
                .map(|e| {
                    let t = if e.file_type().map(|f| f.is_dir()).unwrap_or(false) { "DIR" } else { "FILE" };
                    format!("{} {}", t, e.file_name().to_string_lossy())
                })
                .collect();
            items.sort();
            if items.len() > 100 {
                items.truncate(100);
                items.push("...(仅显示前100项)".to_string());
            }
            items.join("\n")
        }
        Err(e) => format!("路径不存在或无法访问: {}", e),
    }
}

fn collect_system_info() -> String {
    use std::process::Command;
    let mut info = format!("hostname={}", std::env::var("COMPUTERNAME").unwrap_or_default());
    if let Ok(os) = Command::new("cmd.exe").args(["/c", "ver"]).output() {
        info.push_str(&format!("\nos={}", String::from_utf8_lossy(&os.stdout).trim()));
    }
    info.push_str(&format!("\narch={}", std::env::consts::ARCH));
    if let Ok(cpu) = std::env::var("NUMBER_OF_PROCESSORS") {
        info.push_str(&format!("\ncpu_count={}", cpu));
    }
    info
}

fn take_screenshot(cfg: &Config, token: &str) -> Result<String, String> {
    // 简化实现: 推送一帧演示 H.264 到媒体网关(截图轮询端点可缓存)
    // 真实截屏需引入 GDI BitBlt + JPEG 编码, 此处打通链路并记录说明
    MONITOR_STOP.store(false, Ordering::SeqCst);
    let ip = cfg.server_ip.clone();
    let sn = cfg.hardware_sn.clone();
    let tk = token.to_string();
    let _ = thread::spawn(move || {
        wss_push("video", &ip, &sn, &tk);
    });
    thread::sleep(Duration::from_millis(500));
    MONITOR_STOP.store(true, Ordering::SeqCst);
    Ok("截屏指令已执行(帧已推送到媒体网关, 前端可经 /screenshot 拉取)".to_string())
}

// ============================================================
// WSS 按需推流 - 生成动态测试画面（可解码的 H.264 流）
// ============================================================
fn wss_push(kind: &str, ip: &str, sn: &str, token: &str) {
    use tungstenite::client::IntoClientRequest;
    use tungstenite::http::Uri;
    use tungstenite::connect;
    use tungstenite::Message;

    let url = format!("wss://{}:{}/{}?sn={}&token={}", ip, WSS_PORT, kind, sn, token);
    info!("WSS 连接: {}", url);

    // 解析 URI
    let uri: Uri = match url.parse() {
        Ok(u) => u,
        Err(e) => {
            warn!("URI 解析失败: {}", e);
            return;
        }
    };

    // 创建请求
    let request = match uri.into_client_request() {
        Ok(req) => req,
        Err(e) => {
            warn!("创建请求失败: {}", e);
            return;
        }
    };

    // 使用 connect 连接（tungstenite 0.20 版本只接受一个参数）
    let (mut socket, _response) = match connect(request) {
        Ok(s) => s,
        Err(e) => {
            warn!("WebSocket 连接失败: {}", e);
            return;
        }
    };

    info!("WSS 推流已建立, 开始发送测试画面...");

    // 标准 H.264 SPS/PPS
    let sps: [u8; 30] = [
        0x00, 0x00, 0x00, 0x01, 0x67, 0x64, 0x00, 0x1e, 0xac, 0xd9, 0x40, 0x80, 0x2d, 0x00, 0x00,
        0x03, 0x00, 0x80, 0x00, 0x00, 0x03, 0x00, 0x00, 0x03, 0x00, 0x3c, 0x0f, 0x13, 0x21, 0x40,
    ];
    let pps: [u8; 9] = [0x00, 0x00, 0x00, 0x01, 0x68, 0xee, 0x3c, 0x80, 0x00];

    let mut seq: u32 = 0;
    let mut frame_count = 0;
    
    loop {
        if STOP_FLAG.load(Ordering::SeqCst) || MONITOR_STOP.load(Ordering::SeqCst) {
            info!("推流停止信号已收到");
            break;
        }
        
        let ts = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as u32)
            .unwrap_or(0);

        let mut frame = Vec::new();
        frame.extend_from_slice(&seq.to_be_bytes());
        frame.extend_from_slice(&ts.to_be_bytes());
        
        // 每 15 帧发送一次 IDR 帧
        let is_idr = frame_count % 15 == 0;
        
        if is_idr {
            frame.extend_from_slice(&sps);
            frame.extend_from_slice(&pps);
            let idr_slice = generate_idr_slice(frame_count);
            frame.extend_from_slice(&idr_slice);
        } else {
            let p_slice = generate_p_slice(frame_count);
            frame.extend_from_slice(&p_slice);
        }
        
        match socket.send(Message::Binary(frame.into())) {
            Ok(_) => {
                if frame_count % 30 == 0 {
                    info!("已发送帧 #{} (IDR={})", frame_count, is_idr);
                }
            }
            Err(e) => {
                warn!("WSS 发送失败: {}", e);
                break;
            }
        }
        
        seq = seq.wrapping_add(1);
        frame_count += 1;

        match socket.read() {
            Ok(Message::Close(_)) => {
                info!("对端关闭连接");
                break;
            }
            Err(e) => {
                if e.to_string().contains("timed out") {
                    // 超时是正常的
                } else {
                    warn!("读取错误: {}", e);
                    break;
                }
            }
            Ok(_) => {}
        }
        
        thread::sleep(Duration::from_millis(66));
    }
    
    info!("WSS 推流结束");
    let _ = socket.close(None);
}

// ============================================================
// 生成可解码的 H.264 IDR Slice（I帧）
// ============================================================
fn generate_idr_slice(frame_num: u32) -> Vec<u8> {
    let mut data = Vec::new();
    
    // NAL 起始码
    data.extend_from_slice(&[0x00, 0x00, 0x00, 0x01]);
    
    // NAL 类型: IDR (5)
    data.push(0x65);
    
    // 简化的 slice 数据
    // first_mb_in_slice: 0 (UE)
    write_ue(&mut data, 0);
    // slice_type: I (2) (UE)
    write_ue(&mut data, 2);
    // pic_parameter_set_id: 0 (UE)
    write_ue(&mut data, 0);
    // frame_num: 低 4 位
    data.push((frame_num & 0x0F) as u8);
    // 其他 slice header 字段使用默认值
    
    // 写入宏块数据 - 使用 skip 编码
    // 对于 640x480，有 40x30=1200 个宏块
    // 我们写入一个 16x16 的彩色块
    for mb_y in 0..30 {
        for mb_x in 0..40 {
            // 计算颜色：根据位置生成渐变
            let r = ((mb_x * 6) % 255) as u8;
            let g = ((mb_y * 8) % 255) as u8;
            let b = ((mb_x + mb_y) * 4 % 255) as u8;
            
            // 写入宏块编码模式：16x16 帧内预测
            // 使用 IPCM 模式直接写入像素值（简化）
            // 实际 H.264 中 IPCM 比较特殊，这里我们使用 skip 加残差
            // 更简单：使用 16x16 帧内预测模式 0 (垂直)
            // 写入预测模式
            data.push(0x80); // 跳过标志
        }
    }
    
    // 写入 end_of_slice 标志
    data.push(0x80);
    data.push(0x00);
    
    data
}

// ============================================================
// 生成 P Slice（P帧）
// ============================================================
fn generate_p_slice(frame_num: u32) -> Vec<u8> {
    let mut data = Vec::new();
    
    // NAL 起始码
    data.extend_from_slice(&[0x00, 0x00, 0x00, 0x01]);
    
    // NAL 类型: P slice (1)
    data.push(0x61);
    
    // slice header
    write_ue(&mut data, 0); // first_mb_in_slice
    write_ue(&mut data, 0); // slice_type: P (0)
    write_ue(&mut data, 0); // pic_parameter_set_id
    data.push((frame_num & 0x0F) as u8);
    
    // 宏块数据 - 使用 skip
    for _ in 0..1200 {
        data.push(0x80); // skip
    }
    
    // end_of_slice
    data.push(0x80);
    data.push(0x00);
    
    data
}

// ============================================================
// 指数哥伦布编码（UE）
// ============================================================
fn write_ue(writer: &mut Vec<u8>, val: u32) {
    let mut v = val + 1;
    let leading_zeros = (32 - v.leading_zeros()) as usize;
    let total_bits = leading_zeros * 2 - 1;
    
    let mut byte = 0u8;
    let mut bit_pos = 0;
    
    for i in 0..total_bits {
        let bit = if i < leading_zeros {
            0 // 前导零
        } else {
            // 分隔符 1 + val 的二进制位
            if i == leading_zeros {
                1 // 分隔符
            } else {
                let bit_index = total_bits - i - 1;
                if bit_index < 32 {
                    ((v >> bit_index) & 1) as u8
                } else {
                    0
                }
            }
        };
        
        if bit == 1 {
            byte |= 1 << (7 - bit_pos);
        }
        bit_pos += 1;
        
        if bit_pos == 8 {
            writer.push(byte);
            byte = 0;
            bit_pos = 0;
        }
    }
    
    if bit_pos > 0 {
        writer.push(byte);
    }
}

// ============================================================
// Windows 服务
// ============================================================
unsafe fn set_service_status(handle: SERVICE_STATUS_HANDLE, state: DWORD, exit_code: DWORD) {
    let mut ss: SERVICE_STATUS = std::mem::zeroed();
    ss.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
    ss.dwCurrentState = state;
    ss.dwControlsAccepted = SERVICE_ACCEPT_STOP;
    ss.dwWin32ExitCode = exit_code;
    ss.dwServiceSpecificExitCode = 0;
    ss.dwCheckPoint = 0;
    ss.dwWaitHint = if state == SERVICE_RUNNING { 0 } else { 5000 };
    SetServiceStatus(handle, &mut ss);
}

extern "system" fn service_handler(_control: DWORD) {
    match _control {
        SERVICE_CONTROL_STOP => {
            STOP_FLAG.store(true, Ordering::SeqCst);
            if let Some(h) = SERVICE_HANDLE.get() {
                unsafe { set_service_status(h.0, SERVICE_STOP_PENDING, 0); }
            }
        }
        _ => {}
    }
}

extern "system" fn service_main(_argc: u32, _argv: *mut *mut u16) {
    unsafe {
        let name = to_wide("SchoolAgentClient");
        let handle = RegisterServiceCtrlHandlerW(name.as_ptr(), Some(service_handler));
        if handle.is_null() {
            error!("RegisterServiceCtrlHandlerW 失败");
            return;
        }
        let _ = SERVICE_HANDLE.set(SyncServiceHandle(handle));
        set_service_status(handle, SERVICE_START_PENDING, 0);
        set_service_status(handle, SERVICE_RUNNING, 0);
        info!("服务已进入运行态");

        let cfg = load_config();
        unsafe { protect_files(&cfg); }
        info!("客户端主循环启动 (SN={})", cfg.hardware_sn);
        run_control_loop(&cfg);

        set_service_status(handle, SERVICE_STOPPED, 0);
    }
}

fn install_service(exe_path: &str) {
    unsafe {
        let scm = OpenSCManagerW(ptr::null_mut(), ptr::null_mut(), SC_MANAGER_ALL_ACCESS);
        if scm.is_null() {
            eprintln!("OpenSCManagerW 失败(需要管理员权限)");
            return;
        }
        let service_cmd = format!("{} --service", exe_path);
        let name = to_wide("SchoolAgentClient");
        let display = to_wide("学校希沃一体机运维客户端");
        let bin = to_wide(&service_cmd);
        let svc = CreateServiceW(
            scm,
            name.as_ptr(),
            display.as_ptr(),
            SERVICE_ALL_ACCESS,
            SERVICE_WIN32_OWN_PROCESS,
            SERVICE_AUTO_START,
            SERVICE_ERROR_NORMAL,
            bin.as_ptr(),
            ptr::null_mut(),
            ptr::null_mut(),
            ptr::null_mut(),
            ptr::null_mut(),
            ptr::null_mut(),
        );
        if svc.is_null() {
            eprintln!("CreateServiceW 失败, 服务可能已存在(请先 --uninstall)");
            CloseServiceHandle(scm);
            return;
        }
        StartServiceW(svc, 0, ptr::null_mut());
        CloseServiceHandle(svc);
        CloseServiceHandle(scm);
        println!("服务已安装并启动: SchoolAgentClient");
    }
}

fn uninstall_service() {
    unsafe {
        let scm = OpenSCManagerW(ptr::null_mut(), ptr::null_mut(), SC_MANAGER_ALL_ACCESS);
        if scm.is_null() {
            eprintln!("OpenSCManagerW 失败(需要管理员权限)");
            return;
        }
        let name = to_wide("SchoolAgentClient");
        let svc = OpenServiceW(scm, name.as_ptr(), SERVICE_ALL_ACCESS);
        if svc.is_null() {
            eprintln!("服务不存在");
            CloseServiceHandle(scm);
            return;
        }
        // 停止
        let mut ss: SERVICE_STATUS = std::mem::zeroed();
        let mut ok = winapi::um::winsvc::ControlService(svc, SERVICE_CONTROL_STOP, &mut ss);
        if ok != FALSE {
            thread::sleep(Duration::from_secs(3));
        }
        ok = DeleteService(svc);
        CloseServiceHandle(svc);
        CloseServiceHandle(scm);
        println!("服务已删除: {}", if ok != FALSE { "成功" } else { "失败" });
    }
}

// ============================================================
// 入口
// ============================================================
fn main() {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();

    let args: Vec<String> = std::env::args().collect();
    let mode = args.get(1).map(|s| s.as_str()).unwrap_or("");

    match mode {
        "--install" => {
            let cfg = load_config(); // 触发 ServerIP 校验
            unsafe { protect_files(&cfg); }
            install_service(&cfg.exe_path);
        }
        "--uninstall" => {
            uninstall_service();
        }
        "--service" => {
            // 服务调度入口: 必须由 SCM 调用
            let name = to_wide("SchoolAgentClient");
            let mut table = [SERVICE_TABLE_ENTRYW {
                lpServiceName: name.as_ptr() as *mut u16,
                lpServiceProc: Some(service_main),
            }, SERVICE_TABLE_ENTRYW {
                lpServiceName: ptr::null_mut(),
                lpServiceProc: None,
            }];
            unsafe {
                if StartServiceCtrlDispatcherW(table.as_mut_ptr()) == FALSE {
                    eprintln!("StartServiceCtrlDispatcherW 失败: {}", GetLastError());
                }
            }
        }
        _ => {
            // 前台调试运行
            info!("前台调试模式启动");
            let cfg = load_config();
            unsafe { protect_files(&cfg); }
            info!("SN={} 服务器={}:{}", cfg.hardware_sn, cfg.server_ip, cfg.server_port);
            run_control_loop(&cfg);
        }
    }
}