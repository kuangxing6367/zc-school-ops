#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断: IAudioEndpointVolume 获取失败定位"""
import ctypes
import sys

sys.path.insert(0, r"e:\总文件\项目\school_management\client_package")

import agent

ole32 = ctypes.windll.ole32
hr = ole32.CoInitialize(None)
print("CoInitialize           -> 0x%08X" % (hr & 0xFFFFFFFF))

de = ctypes.c_void_p()
hr = ole32.CoCreateInstance(
    ctypes.byref(agent.CLSID_MMDeviceEnumerator), None,
    agent.CLSCTX_ALL, ctypes.byref(agent.IID_IMMDeviceEnumerator),
    ctypes.byref(de))
print("CoCreateInstance       -> 0x%08X ptr=%s" % (hr & 0xFFFFFFFF, hex(de.value or 0)))
if hr != 0:
    sys.exit(1)

d = ctypes.c_void_p()
hr = agent._vtbl(de, 4, agent.HRESULT,
                 [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                 (0, 0, ctypes.byref(d)))
print("GetDefaultAudioEndpoint-> 0x%08X ptr=%s" % (hr & 0xFFFFFFFF, hex(d.value or 0)))
agent._vtbl(de, 2, agent.HRESULT, [], ())  # Release enumerator
if hr != 0:
    sys.exit(1)

v = ctypes.c_void_p()
hr = agent._vtbl(d, 3, agent.HRESULT,
                 [ctypes.POINTER(agent.GUID), ctypes.c_uint, ctypes.c_void_p,
                  ctypes.POINTER(ctypes.c_void_p)],
                 (ctypes.byref(agent.IID_IAudioEndpointVolume), agent.CLSCTX_ALL,
                  None, ctypes.byref(v)))
print("Activate(AudioEndpoint)-> 0x%08X ptr=%s" % (hr & 0xFFFFFFFF, hex(v.value or 0)))
agent._vtbl(d, 2, agent.HRESULT, [], ())  # Release device
if hr != 0:
    sys.exit(1)

f = ctypes.c_float()
hr = agent._vtbl(v, 9, agent.HRESULT,
                 [ctypes.POINTER(ctypes.c_float), ctypes.c_void_p],
                 (ctypes.byref(f), None))
print("GetMasterVolumeScalar  -> 0x%08X level=%.0f%%" % (hr & 0xFFFFFFFF, f.value * 100))
agent._vtbl(v, 2, agent.HRESULT, [], ())  # Release volume
