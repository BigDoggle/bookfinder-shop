"""兼容已保存的 Windows 本机加密配置，不提供明文配置写入功能。"""

import ctypes
import json
import os
from pathlib import Path

from .books.adapters.zlibrary import ZLibraryCredentials


def load_zlibrary_credentials(path: Path) -> ZLibraryCredentials:
    if os.name != "nt":
        raise ValueError("此配置仅能由保存它的 Windows 用户读取")
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_byte))]

    encrypted = path.read_bytes()
    buffer = ctypes.create_string_buffer(encrypted)
    source = DataBlob(len(encrypted), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    target = DataBlob()
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 0, ctypes.byref(target)
    ):
        raise ValueError("当前用户无法解密此配置")
    try:
        payload = json.loads(ctypes.string_at(target.data, target.length).decode("utf-8"))
    finally:
        ctypes.memset(target.data, 0, target.length)
        kernel32.LocalFree(target.data)
    return ZLibraryCredentials(
        origin=payload["origin"], email=payload["email"], password=payload["password"]
    )
