// ============================================================
// 学校希沃一体机运维管理系统 - 摄像头采集小工具 (Media Foundation)
// 由 Rust 客户端拉起, 纯参数传入; 摄像头采集 -> H.264(NV12) -> UDP 分片推送到媒体网关。
//
// 采集使用 Media Foundation SourceReader(替代 DirectShow SampleGrabber):
//   1. MFEnumDeviceSources 枚举视频采集设备
//   2. MFCreateSourceReaderFromMediaSource 创建 SourceReader
//   3. 枚举 native 媒体类型选出最接近请求的 分辨率/帧率
//   4. 设置输出类型 NV12(失败退 RGB32), SourceReader 内部自动转换颜色格式
//      (MJPEG/YUY2/RGB24 -> NV12), 无 qedit.dll 依赖
//   5. ReadSample 取帧 -> Media Foundation H.264 编码器(Annex-B, 关键帧含 SPS/PPS)
//   6. UDP 分片(SAF1 协议, 带 token + 1B 格式标记) 推到媒体网关 :8007
//
// 依赖: 仅 Windows SDK + 系统自带 MF H.264 编码器(Win7 起可用), 无运行时依赖。
// 编译(MSVC): cl /nologo /O2 /EHsc /MT cam_capture.cpp /link ole32.lib oleaut32.lib ws2_32.lib mfplat.lib mf.lib mfuuid.lib mfreadwrite.lib
//
// 用法:
//   school_agent_cam.exe --ip <服务器> --sn <SN> --token <TOKEN> --camera 0 \
//                        --fps 25 --width 1280 --height 720 [--frames 0] [--quality 60] [--keyint 30]
//   --quality 映射为编码码率: Q95≈4.9Mbps Q80≈3.7Mbps Q60≈2.1Mbps (线性)
// ============================================================
#define NOMINMAX
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <oaidl.h>       // VARIANT / VariantInit
#include <oleauto.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <stdarg.h>
#include <string.h>
#include <string>
#include <vector>

// Media Foundation
#include <mfapi.h>
#include <mfidl.h>
#include <mftransform.h>
#include <mfreadwrite.h>
#include <mferror.h>
#include <strmif.h>      // ICodecAPI 接口定义
#include <codecapi.h>    // CODECAPI_* GUID

// IID_ICodecAPI 符号在 strmiids.lib 中(已移除 DirectShow 依赖), 自带静态定义
static const GUID GUID_IID_ICodecAPI = { 0x901db4c7, 0x31ce, 0x41a2, { 0x85, 0xdc, 0x8f, 0xa0, 0xb4, 0x1b, 0x68, 0xda } };

#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "oleaut32.lib")
#pragma comment(lib, "ws2_32.lib")
#pragma comment(lib, "mfplat.lib")
#pragma comment(lib, "mf.lib")
#pragma comment(lib, "mfuuid.lib")
#pragma comment(lib, "mfreadwrite.lib")

#define UDP_PORT 8007
#define UDP_CHUNK 60000
#define KIND_H264 0x02

// ============================================================
// 小工具: 日志(全部走 stderr, Rust 会捕获转发)
// ============================================================
static void elog(const char* fmt, ...) {
    va_list ap; va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

// GUID -> 字符串(便于日志诊断)
static std::string guid_str(const GUID& g) {
    char b[64];
    sprintf_s(b, sizeof(b), "%08X-%04X-%04X-%02X%02X-%02X%02X%02X%02X%02X%02X",
              (unsigned)g.Data1, g.Data2, g.Data3,
              g.Data4[0], g.Data4[1], g.Data4[2], g.Data4[3],
              g.Data4[4], g.Data4[5], g.Data4[6], g.Data4[7]);
    return std::string(b);
}

// ============================================================
// 参数解析(纯 --key value)
// ============================================================
struct Options {
    std::string ip, sn, token;
    int camera = 0, fps = 25, width = 0, height = 0;
    long long frames = 0;   // 0 = 持续
    int quality = 60;
    int keyint = 30;        // GOP 大小(关键帧间隔, 帧)
};

static std::string getarg(int argc, char** argv, const char* key, const char* def = nullptr) {
    for (int i = 1; i < argc - 1; i++) {
        if (strcmp(argv[i], key) == 0) return argv[i + 1];
    }
    return def ? def : std::string();
}

static bool parse_options(int argc, char** argv, Options& o) {
    o.ip = getarg(argc, argv, "--ip");
    o.sn = getarg(argc, argv, "--sn");
    o.token = getarg(argc, argv, "--token");
    o.camera = atoi(getarg(argc, argv, "--camera", "0").c_str());
    o.fps = atoi(getarg(argc, argv, "--fps", "25").c_str());
    o.width = atoi(getarg(argc, argv, "--width", "0").c_str());
    o.height = atoi(getarg(argc, argv, "--height", "0").c_str());
    o.frames = _strtoi64(getarg(argc, argv, "--frames", "0").c_str(), nullptr, 10);
    o.quality = atoi(getarg(argc, argv, "--quality", "60").c_str());
    o.keyint = atoi(getarg(argc, argv, "--keyint", "30").c_str());
    if (o.quality < 1) o.quality = 1;
    if (o.quality > 100) o.quality = 100;
    if (o.fps < 1) o.fps = 1;
    if (o.fps > 60) o.fps = 60;
    if (o.keyint < 1) o.keyint = 1;
    if (o.keyint > 300) o.keyint = 300;
    return !o.ip.empty() && !o.sn.empty() && !o.token.empty();
}

// ============================================================
// H.264 编码器 (Windows Media Foundation H.264 Encoder MFT)
// 输入 NV12(紧密排列), 输出 Annex-B 码流(带 start code, 关键帧含 SPS/PPS)
// ============================================================
class H264Encoder {
public:
    IMFTransform* enc = nullptr;
    GUID inSub = MFVideoFormat_NV12;   // 实际协商成功的输入格式(NV12 / IYUV...)
    int w = 0, h = 0, fps = 1;
    LONGLONG ts = 0;

    ~H264Encoder() { if (enc) enc->Release(); }

    bool init(int width, int height, int frame_rate, int keyint, int bitrate) {
        w = width; h = height; fps = frame_rate;
        IMFActivate** acts = nullptr;
        UINT32 n = 0;
        // 枚举所有 H.264 编码器实例, 逐个尝试配置, 保证全机型可用
        MFT_REGISTER_TYPE_INFO outT = { MFMediaType_Video, MFVideoFormat_H264 };
        HRESULT hr = MFTEnumEx(MFT_CATEGORY_VIDEO_ENCODER,
                               MFT_ENUM_FLAG_SYNCMFT | MFT_ENUM_FLAG_SORTANDFILTER,
                               nullptr, &outT, &acts, &n);
        if (FAILED(hr) || n == 0) { elog("找不到系统 H.264 编码器 hr=0x%08x", hr); return false; }
        elog("共发现 %u 个 H.264 编码器实例:", n);

        bool ok = false;
        for (UINT32 a = 0; a < n && !ok; a++) {
            elog("  尝试编码器[%u]", a);
            ok = try_encoder(acts[a], keyint, bitrate);
        }
        for (UINT32 i = 0; i < n; i++) acts[i]->Release();
        CoTaskMemFree(acts);
        if (!ok) { elog("所有 H.264 编码器均不可用"); return false; }
        elog("H.264 编码器就绪: %dx%d %dfps GOP=%d bitrate=%dkbps 输入=%s", w, h, fps, keyint, bitrate / 1000, guid_str(inSub).c_str());
        return true;
    }

    // 编码一帧 NV12 -> Annex-B H.264; 返回是否产生输出(isKey=关键帧)
    bool encode(const BYTE* nv12, std::vector<BYTE>& out, bool& isKey) {
        out.clear();
        isKey = false;
        DWORD cap = (DWORD)((size_t)w * h * 3 / 2);

        IMFMediaBuffer* ib = nullptr;
        IMFSample* is = nullptr;
        if (FAILED(MFCreateMemoryBuffer(cap, &ib))) return false;
        BYTE* p = nullptr;
        ib->Lock(&p, nullptr, nullptr);
        memcpy(p, nv12, cap);
        ib->Unlock();
        if (FAILED(MFCreateSample(&is))) { ib->Release(); return false; }
        is->AddBuffer(ib);
        ib->Release();
        is->SetSampleTime(ts);
        is->SetSampleDuration(10000000LL / fps);
        ts += 10000000LL / fps;

        HRESULT hr = enc->ProcessInput(0, is, 0);
        is->Release();
        if (hr == MF_E_NOTACCEPTING) return false;   // 输入队列满, 稍后重试
        if (FAILED(hr)) return false;

        bool got = false;
        for (int tries = 0; tries < 8; tries++) {
            MFT_OUTPUT_DATA_BUFFER od = {};
            od.dwStreamID = 0;
            IMFMediaBuffer* ob = nullptr;
            if (FAILED(MFCreateMemoryBuffer(cap, &ob))) break;
            if (FAILED(MFCreateSample(&od.pSample))) { ob->Release(); break; }
            od.pSample->AddBuffer(ob);
            ob->Release();
            DWORD status = 0;
            hr = enc->ProcessOutput(0, 1, &od, &status);
            if (hr == MF_E_TRANSFORM_NEED_MORE_INPUT || FAILED(hr)) {
                if (od.pSample) od.pSample->Release();
                break;
            }
            IMFMediaBuffer* mb = nullptr;
            if (SUCCEEDED(od.pSample->GetBufferByIndex(0, &mb))) {
                BYTE* dp = nullptr; DWORD len = 0;
                mb->Lock(&dp, nullptr, &len);
                if (len > 0) {
                    if (nal_has_idr(dp, len)) isKey = true;
                    out.insert(out.end(), dp, dp + len);
                    got = true;
                }
                mb->Unlock();
                mb->Release();
            }
            od.pSample->Release();
        }
        return got;
    }

private:
    // 完整配置单个编码器: 输入格式选择 + 输入类型回退 + 输出 H264 + GOP/码率; 成功则接管 enc
    bool try_encoder(IMFActivate* act, int keyint, int bitrate) {
        IMFTransform* e = nullptr;
        if (FAILED(act->ActivateObject(IID_IMFTransform, (void**)&e)) || !e) return false;

        // 枚举输入类型
        struct InCand { GUID sub; IMFMediaType* mt; };
        std::vector<InCand> cands;
        for (DWORD i = 0; i < 32; i++) {
            IMFMediaType* it = nullptr;
            if (FAILED(e->GetInputAvailableType(0, i, &it))) break;
            GUID sub = GUID_NULL;
            it->GetGUID(MF_MT_SUBTYPE, &sub);
            elog("    输入[%u]: %s", i, guid_str(sub).c_str());
            cands.push_back({ sub, it });
        }
        if (cands.empty()) { elog("    无输入类型可用"); e->Release(); return false; }

        // 选输入格式: NV12 > IYUV/I420 > 第一个
        InCand* pick = &cands[0];
        for (auto& c : cands) { if (c.sub == MFVideoFormat_NV12) { pick = &c; break; } }
        if (pick == &cands[0]) {
            for (auto& c : cands) {
                if (c.sub == MFVideoFormat_IYUV || c.sub == MFVideoFormat_I420) { pick = &c; break; }
            }
        }
        GUID inSub2 = pick->sub;

        // 输入类型: 三重参数回退(完整 -> 去帧率 -> 去帧率+PAR)
        HRESULT hr = try_set_input(e, pick->mt, true, true);
        if (FAILED(hr)) hr = try_set_input(e, pick->mt, false, true);
        if (FAILED(hr)) hr = try_set_input(e, pick->mt, false, false);
        for (auto& c : cands) c.mt->Release();
        if (FAILED(hr)) { elog("    输入类型设置失败 hr=0x%08x", hr); e->Release(); return false; }

        // 输出类型: 找 H264
        hr = E_FAIL;
        for (DWORD i = 0; i < 32; i++) {
            IMFMediaType* omt = nullptr;
            if (FAILED(e->GetOutputAvailableType(0, i, &omt))) break;
            GUID sub = GUID_NULL;
            omt->GetGUID(MF_MT_SUBTYPE, &sub);
            if (sub == MFVideoFormat_H264) {
                MFSetAttributeSize(omt, MF_MT_FRAME_SIZE, (UINT32)w, (UINT32)h);
                MFSetAttributeRatio(omt, MF_MT_FRAME_RATE, (UINT32)fps, 1);
                hr = e->SetOutputType(0, omt, 0);
                omt->Release();
                break;
            }
            omt->Release();
        }
        if (FAILED(hr)) { elog("    输出类型设置失败 hr=0x%08x", hr); e->Release(); return false; }

        // GOP / 码率
        ICodecAPI* capi = nullptr;
        if (SUCCEEDED(e->QueryInterface(GUID_IID_ICodecAPI, (void**)&capi))) {
            VARIANT v; VariantInit(&v); v.vt = VT_UI4;
            if (keyint > 0) { v.ulVal = (ULONG)keyint; capi->SetValue(&CODECAPI_AVEncMPVGOPSize, &v); }
            if (bitrate > 0) { v.ulVal = (ULONG)bitrate; capi->SetValue(&CODECAPI_AVEncCommonMeanBitRate, &v); }
            VariantClear(&v);
            capi->Release();
        }
        enc = e;
        inSub = inSub2;
        elog("    编码器可用: 输入=%s", guid_str(inSub).c_str());
        return true;
    }

    // 从模板设置分辨率/帧率/PAR 后尝试 SetInputType; 失败返回错误码
    HRESULT try_set_input(IMFTransform* e, IMFMediaType* tmpl, bool withFps, bool withPar) {
        IMFMediaType* it = nullptr;
        MFCreateMediaType(&it);
        tmpl->CopyAllItems(it);
        MFSetAttributeSize(it, MF_MT_FRAME_SIZE, (UINT32)w, (UINT32)h);
        if (withFps) MFSetAttributeRatio(it, MF_MT_FRAME_RATE, (UINT32)fps, 1);
        else it->DeleteItem(MF_MT_FRAME_RATE);
        it->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
        if (withPar) MFSetAttributeSize(it, MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
        else it->DeleteItem(MF_MT_PIXEL_ASPECT_RATIO);
        HRESULT hr = e->SetInputType(0, it, 0);
        it->Release();
        return hr;
    }

    // 扫描 Annex-B start code, 判断是否含 IDR(type 5)
    static bool nal_has_idr(const BYTE* d, DWORD len) {
        size_t i = 0;
        while (i + 4 < (size_t)len) {
            if (d[i] == 0 && d[i + 1] == 0 && d[i + 2] == 1) {
                if ((d[i + 3] & 0x1F) == 5) return true;
                i += 3;
            } else if (d[i] == 0 && d[i + 1] == 0 && d[i + 2] == 0 && d[i + 3] == 1) {
                if ((d[i + 4] & 0x1F) == 5) return true;
                i += 4;
            } else {
                i++;
            }
        }
        return false;
    }
};

// ============================================================
// 颜色/布局工具
// ============================================================
static inline BYTE clamp255(int v) { return (BYTE)(v < 0 ? 0 : (v > 255 ? 255 : v)); }

// NV12 带行对齐(pitch) -> 紧密排列 w*h*3/2
static void repack_nv12(const BYTE* src, int w, int h, int pitch, BYTE* dst) {
    for (int y = 0; y < h; y++)
        memcpy(dst + (size_t)y * w, src + (size_t)y * pitch, (size_t)w);
    const BYTE* su = src + (size_t)h * pitch;
    BYTE* du = dst + (size_t)h * w;
    for (int y = 0; y < h / 2; y++)
        memcpy(du + (size_t)y * w, su + (size_t)y * pitch, (size_t)w);
}

// NV12(紧密) -> I420/IYUV(平面分离 Y/U/V)
static void nv12_to_i420(const BYTE* nv12, int w, int h, BYTE* i420) {
    memcpy(i420, nv12, (size_t)w * h);
    const BYTE* su = nv12 + (size_t)w * h;
    BYTE* u = i420 + (size_t)w * h;
    BYTE* v = u + (size_t)w * h / 4;
    size_t n = (size_t)w * h / 4;
    for (size_t i = 0; i < n; i++) { u[i] = su[i * 2]; v[i] = su[i * 2 + 1]; }
}

// RGB32(BGRA, 带 pitch) -> NV12(紧密)
static void rgb32_to_nv12(const BYTE* bgra, int w, int h, int pitch, BYTE* nv12) {
    BYTE* yp = nv12;
    BYTE* uvp = nv12 + (size_t)w * h;
    for (int y = 0; y < h; y++) {
        const BYTE* row = bgra + (size_t)y * pitch;
        for (int x = 0; x < w; x++) {
            int b = row[x * 4], g = row[x * 4 + 1], r = row[x * 4 + 2];
            int Y = ((66 * r + 129 * g + 25 * b + 128) >> 8) + 16;
            yp[(size_t)y * w + x] = clamp255(Y);
        }
    }
    for (int y = 0; y < h / 2; y++) {
        const BYTE* r0 = bgra + (size_t)(y * 2) * pitch;
        const BYTE* r1 = bgra + (size_t)(y * 2 + 1) * pitch;
        BYTE* uv = uvp + (size_t)y * w;
        for (int x = 0; x < w / 2; x++) {
            int b = (r0[x*8] + r0[x*8+4] + r1[x*8] + r1[x*8+4]) >> 2;
            int g = (r0[x*8+1] + r0[x*8+5] + r1[x*8+1] + r1[x*8+5]) >> 2;
            int r = (r0[x*8+2] + r0[x*8+6] + r1[x*8+2] + r1[x*8+6]) >> 2;
            int U = ((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128;
            int V = ((112 * r - 94 * g - 18 * b + 128) >> 8) + 128;
            uv[x * 2] = clamp255(U);
            uv[x * 2 + 1] = clamp255(V);
        }
    }
}

// ============================================================
// UDP 分片发送 (SAF1 协议, 与 Python monitor.py / Node 网关一致)
// payload 前附加 1B 格式标记: 0x02=H.264(Annex-B)
// ============================================================
static void append_bytes(std::vector<BYTE>& v, const void* p, size_t n) {
    const BYTE* b = (const BYTE*)p;
    v.insert(v.end(), b, b + n);
}

static bool udp_send_frame(SOCKET s, const sockaddr_storage& addr, const std::string& sn,
                           const std::string& token, uint32_t seq, uint32_t ts,
                           const std::vector<BYTE>& payload, BYTE kind) {
    std::vector<BYTE> body;
    body.reserve(payload.size() + 1);
    body.push_back(kind);
    body.insert(body.end(), payload.begin(), payload.end());

    std::vector<BYTE> pkt;
    pkt.push_back('S'); pkt.push_back('A'); pkt.push_back('F'); pkt.push_back('1');
    uint32_t snl = htonl((uint32_t)sn.size());
    uint32_t tkl = htonl((uint32_t)token.size());
    uint32_t seqq = htonl(seq), tss = htonl(ts);
    append_bytes(pkt, &snl, 4);
    append_bytes(pkt, sn.data(), sn.size());
    append_bytes(pkt, &tkl, 4);
    append_bytes(pkt, token.data(), token.size());
    append_bytes(pkt, &seqq, 4);
    append_bytes(pkt, &tss, 4);

    int total = (int)((body.size() + UDP_CHUNK - 1) / UDP_CHUNK);
    if (total < 1) total = 1;
    for (int i = 0; i < total; i++) {
        std::vector<BYTE> frag = pkt;
        uint16_t fi = htons((uint16_t)i), ft = htons((uint16_t)total);
        append_bytes(frag, &fi, 2);
        append_bytes(frag, &ft, 2);
        size_t off = (size_t)i * UDP_CHUNK;
        size_t n = (off + UDP_CHUNK < body.size()) ? UDP_CHUNK : body.size() - off;
        append_bytes(frag, body.data() + off, n);
        int sent = sendto(s, (const char*)frag.data(), (int)frag.size(), 0,
                          (const struct sockaddr*)&addr, addr.ss_family == AF_INET6 ? sizeof(sockaddr_in6) : sizeof(sockaddr_in));
        if (sent == SOCKET_ERROR) return false;
    }
    return true;
}

// ============================================================
// main
// ============================================================
int main(int argc, char** argv) {
    Options opt;
    if (!parse_options(argc, argv, opt)) {
        elog("用法: %s --ip <服务器> --sn <SN> --token <TOKEN> [--camera 0] [--fps 25] [--width 0] [--height 0] [--frames 0] [--quality 60] [--keyint 30]", argv[0]);
        return 1;
    }

    // ---- 初始化 ----
    if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) {
        elog("COM 初始化失败");
        return 2;
    }
    if (FAILED(MFStartup(MF_VERSION))) {
        elog("Media Foundation 初始化失败");
        CoUninitialize();
        return 2;
    }
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        elog("Winsock 初始化失败");
        MFShutdown();
        CoUninitialize();
        return 2;
    }

    // ---- 解析服务器地址 ----
    struct sockaddr_storage srv = {};
    {
        addrinfo hints = {}, * res = nullptr;
        hints.ai_family = AF_UNSPEC;
        hints.ai_socktype = SOCK_DGRAM;
        std::string portstr = std::to_string(UDP_PORT);
        if (getaddrinfo(opt.ip.c_str(), portstr.c_str(), &hints, &res) != 0 || !res) {
            elog("无法解析服务器: %s", opt.ip.c_str());
            return 2;
        }
        memcpy(&srv, res->ai_addr, res->ai_addrlen);
        freeaddrinfo(res);
    }
    SOCKET udp = socket(srv.ss_family == AF_INET6 ? AF_INET6 : AF_INET, SOCK_DGRAM, 0);
    if (udp == INVALID_SOCKET) { elog("创建 UDP socket 失败"); return 2; }

    // ---- 枚举视频采集设备 (MF) ----
    IMFActivate** acts = nullptr;
    UINT32 nActs = 0;
    {
        IMFAttributes* pAttr = nullptr;
        MFCreateAttributes(&pAttr, 1);
        pAttr->SetGUID(MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE, MF_DEVSOURCE_ATTRIBUTE_SOURCE_TYPE_VIDCAP_GUID);
        HRESULT hr = MFEnumDeviceSources(pAttr, &acts, &nActs);
        pAttr->Release();
        if (FAILED(hr) || nActs == 0) {
            elog("没有可用摄像头(枚举失败 hr=0x%08x)", hr);
            return 3;
        }
        for (UINT32 i = 0; i < nActs; i++) {
            LPWSTR fname = nullptr;
            if (SUCCEEDED(acts[i]->GetAllocatedString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, &fname, nullptr))) {
                elog("  #%d: %ls", (int)i, fname);
                CoTaskMemFree(fname);
            }
        }
    }
    if (opt.camera < 0 || opt.camera >= (int)nActs) {
        elog("摄像头索引 %d 越界(共 %d 个)", opt.camera, (int)nActs);
        return 4;
    }
    {
        LPWSTR fname = nullptr;
        if (SUCCEEDED(acts[opt.camera]->GetAllocatedString(MF_DEVSOURCE_ATTRIBUTE_FRIENDLY_NAME, &fname, nullptr))) {
            elog("使用摄像头 #%d: %ls", opt.camera, fname);
            CoTaskMemFree(fname);
        }
    }

    // ---- 创建 SourceReader (启用视频处理: 支持分辨率缩放 + 颜色转换) ----
    IMFMediaSource* pSrc = nullptr;
    IMFSourceReader* pReader = nullptr;
    {
        HRESULT hr = acts[opt.camera]->ActivateObject(IID_IMFMediaSource, (void**)&pSrc);
        if (FAILED(hr) || !pSrc) { elog("激活摄像头失败 hr=0x%08x", hr); return 4; }
        IMFAttributes* attr = nullptr;
        MFCreateAttributes(&attr, 1);
        attr->SetUINT32(MF_SOURCE_READER_ENABLE_VIDEO_PROCESSING, TRUE);
        hr = MFCreateSourceReaderFromMediaSource(pSrc, attr, &pReader);
        attr->Release();
        if (FAILED(hr) || !pReader) { elog("创建 SourceReader 失败 hr=0x%08x", hr); return 4; }
        elog("已创建 SourceReader(视频处理), 枚举 native 格式");
    }

    // ---- 选 native 类型 ----
    // 分辨率: 优先选 >= 请求且最接近的(避免放大), 无则取最大; 帧率: 该分辨率下取最大支持值
    struct ResCap { int w = 0, h = 0, maxFps = 0; IMFMediaType* mt = nullptr; };
    std::vector<ResCap> caps;
    {
        for (UINT32 i = 0;; i++) {
            IMFMediaType* t = nullptr;
            if (FAILED(pReader->GetNativeMediaType(0, i, &t))) break;   // MF_E_NO_MORE_TYPES
            UINT32 tw = 0, th = 0, tn = 0, td = 0;
            MFGetAttributeSize(t, MF_MT_FRAME_SIZE, &tw, &th);
            MFGetAttributeRatio(t, MF_MT_FRAME_RATE, &tn, &td);
            int iv = (td && tn) ? (int)(((double)tn / td) + 0.5) : 0;
            elog("  native[%u]: %ux%u @ %dfps", i, tw, th, iv);
            bool found = false;
            for (auto& c : caps) {
                if (c.w == (int)tw && c.h == (int)th) {
                    if (iv > c.maxFps) {
                        c.maxFps = iv;
                        if (c.mt) c.mt->Release();
                        c.mt = t; c.mt->AddRef();
                    }
                    found = true;
                    break;
                }
            }
            if (!found && tw > 0 && th > 0) caps.push_back({ (int)tw, (int)th, iv, t });
            if (found) t->Release();
        }
        if (caps.empty()) { elog("摄像头无有效 native 格式"); return 4; }
    }

    // 选分辨率: >= 请求中最接近, 否则最大分辨率
    ResCap* best = nullptr;
    {
        int reqW = opt.width > 0 ? opt.width : 1920, reqH = opt.height > 0 ? opt.height : 1080;
        for (auto& c : caps) {
            if (c.w >= reqW && c.h >= reqH) {
                if (!best || (c.w - reqW) + (c.h - reqH) < (best->w - reqW) + (best->h - reqH))
                    best = &c;
            }
        }
        if (!best) {   // 没有 >= 请求的, 取分辨率最大
            for (auto& c : caps) {
                if (!best || c.w * c.h > best->w * best->h) best = &c;
            }
        }
    }
    // 最终输出分辨率 = 请求值(缩放由 SourceReader 视频处理完成); 帧率 = min(请求, 最大支持)
    int outW = opt.width > 0 ? opt.width : best->w;
    int outH = opt.height > 0 ? opt.height : best->h;
    int outFps = best->maxFps > 0 ? best->maxFps : opt.fps;
    if (opt.fps > 0 && outFps > opt.fps) outFps = opt.fps;   // "多了抛弃": 帧率封顶到请求值
    elog("选定 native: %dx%d(最大%dfps) -> 输出 %dx%d @ %dfps", best->w, best->h, best->maxFps, outW, outH, outFps);

    // ---- 设置输出类型: 从 native 克隆, 改颜色格式/分辨率/帧率(视频处理负责缩放) ----
    bool outRGB = false;
    {
        IMFMediaType* outT = nullptr;
        MFCreateMediaType(&outT);
        best->mt->CopyAllItems(outT);
        outT->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
        MFSetAttributeSize(outT, MF_MT_FRAME_SIZE, (UINT32)outW, (UINT32)outH);
        if (outFps > 0) MFSetAttributeRatio(outT, MF_MT_FRAME_RATE, (UINT32)outFps, 1);
        HRESULT hr = pReader->SetCurrentMediaType(0, nullptr, outT);
        if (FAILED(hr) && outFps > 0) {   // 帧率调整可能不被支持, 去掉帧率重试
            outT->DeleteItem(MF_MT_FRAME_RATE);
            hr = pReader->SetCurrentMediaType(0, nullptr, outT);
        }
        if (FAILED(hr)) {   // 退 RGB32
            outT->DeleteItem(MF_MT_FRAME_RATE);
            outT->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_RGB32);
            MFSetAttributeSize(outT, MF_MT_FRAME_SIZE, (UINT32)outW, (UINT32)outH);
            hr = pReader->SetCurrentMediaType(0, nullptr, outT);
            if (FAILED(hr)) {
                elog("设置输出类型失败 hr=0x%08x", hr);
                outT->Release();
                return 4;
            }
            outRGB = true;
            elog("输出格式: RGB32(软件转 NV12)");
        } else {
            elog("输出格式: NV12(视频处理已缩放/转换)");
        }
        outT->Release();
    }
    for (auto& c : caps) if (c.mt) c.mt->Release();

    // ---- H.264 编码器 (quality -> 码率, 线性: Q40->500kbps Q95->4.9Mbps) ----
    int bitrate = (int)(500 + (opt.quality - 40) * 80);
    if (bitrate < 300) bitrate = 300;
    if (bitrate > 8000) bitrate = 8000;
    H264Encoder enc;
    if (!enc.init(outW, outH, outFps, opt.keyint, bitrate)) return 4;

    // ---- 取帧循环 ----
    std::vector<BYTE> packed((size_t)outW * outH * 3 / 2);
    elog("推流开始(H.264): %s:%d sn=%s camera=%d %dx%d %dfps frames=%lld", opt.ip.c_str(), UDP_PORT,
         opt.sn.c_str(), opt.camera, outW, outH, outFps, opt.frames);

    long long seq = 0, sent = 0;
    DWORD loopStart = GetTickCount64();
    DWORD lastBeat = loopStart;
    double interval = 1000.0 / outFps;
    while (opt.frames <= 0 || seq < opt.frames) {
        DWORD nowMs = GetTickCount64();
        if (nowMs - lastBeat >= 10000) {   // 10s 心跳
            lastBeat = nowMs;
            elog("推流运行中: %ds 已发送 %lld 帧", (int)((nowMs - loopStart) / 1000), sent);
        }

        IMFSample* sample = nullptr;
        DWORD flags = 0;
        HRESULT hr = pReader->ReadSample(MF_SOURCE_READER_FIRST_VIDEO_STREAM, 0,
                                         nullptr, &flags, nullptr, &sample);
        if (FAILED(hr)) { Sleep(10); continue; }
        if (flags & MF_SOURCE_READERF_ENDOFSTREAM) {
            elog("摄像头数据流结束");
            break;
        }
        if (sample == nullptr) { Sleep(5); continue; }

        IMFMediaBuffer* buf = nullptr;
        const BYTE* pixels = nullptr;
        DWORD len = 0;
        if (SUCCEEDED(sample->ConvertToContiguousBuffer(&buf))) {
            if (outRGB) {
                // RGB32(BGRA, 行对齐) -> NV12
                BYTE* p = nullptr; DWORD l = 0;
                buf->Lock(&p, nullptr, &l);
                IMF2DBuffer* two = nullptr;
                LONG pitch = (LONG)(outW * 4);
                if (SUCCEEDED(buf->QueryInterface(IID_IMF2DBuffer, (void**)&two))) {
                    two->Lock2D(&p, &pitch);
                    rgb32_to_nv12(p, outW, outH, (int)pitch, packed.data());
                    two->Unlock2D();
                    two->Release();
                } else {
                    rgb32_to_nv12(p, outW, outH, (int)pitch, packed.data());
                }
                buf->Unlock();
                pixels = packed.data();
            } else {
                // NV12: 可能带行对齐, 需要时重排
                BYTE* p = nullptr; DWORD l = 0;
                buf->Lock(&p, nullptr, &l);
                IMF2DBuffer* two = nullptr;
                LONG pitch = outW;
                if (SUCCEEDED(buf->QueryInterface(IID_IMF2DBuffer, (void**)&two))) {
                    two->Lock2D(&p, &pitch);
                    if (pitch == outW) pixels = p;
                    else { repack_nv12(p, outW, outH, (int)pitch, packed.data()); pixels = packed.data(); }
                    two->Unlock2D();
                    two->Release();
                } else {
                    if (l >= (DWORD)((size_t)outW * outH * 3 / 2)) pixels = p;
                    else { repack_nv12(p, outW, outH, outW, packed.data()); pixels = packed.data(); }
                }
                buf->Unlock();
            }
            buf->Release();

            if (pixels) {
                // 若编码器输入不是 NV12(如 IYUV/I420), 做格式转换
                const BYTE* encIn = pixels;
                std::vector<BYTE> i420;
                if (enc.inSub != MFVideoFormat_NV12) {
                    i420.resize((size_t)outW * outH * 3 / 2);
                    nv12_to_i420(pixels, outW, outH, i420.data());
                    encIn = i420.data();
                }
                bool isKey = false;
                std::vector<BYTE> h264;
                if (enc.encode(encIn, h264, isKey)) {
                    uint32_t ts = (uint32_t)(GetTickCount64() & 0xFFFFFFFF);
                    if (!udp_send_frame(udp, srv, opt.sn, opt.token, (uint32_t)seq, ts, h264, KIND_H264)) {
                        elog("UDP 发送失败, 退出");
                        sample->Release();
                        break;
                    }
                    seq++;
                    sent++;
                    if (sent % 300 == 0) elog("已发送 %lld 帧(H.264)", sent);
                }
            }
        }
        sample->Release();

        if (interval > 5) Sleep((DWORD)interval);
    }
    elog("推流结束, 共发送 %lld 帧", sent);

    // ---- 清理 ----
    if (pReader) pReader->Release();
    if (pSrc) pSrc->Release();
    for (UINT32 i = 0; i < nActs; i++) acts[i]->Release();
    CoTaskMemFree(acts);
    closesocket(udp);
    WSACleanup();
    MFShutdown();
    CoUninitialize();
    return 0;
}
