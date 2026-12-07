"""單一 gzip member 精確解壓（優先使用原生 libdeflate.so.0，缺少時乾淨退回 zlib）。

設計要點：
- 以 ctypes 呼叫 libdeflate_gzip_decompress_ex()，呼叫期間 ctypes 會釋放 GIL，
  可搭配 ThreadPoolExecutor 真正平行解壓多個 seekable frame。
- 每個執行緒持有獨立的 libdeflate_decompressor（thread-local RAII 包裝），
  執行緒結束或包裝物件被回收時必定呼叫 libdeflate_free_decompressor()。
- S1 嚴格邊界檢查：rc == 0 且 actual_in == 壓縮長度 且 actual_out == 預期長度，
  任一不符（多個 gzip member、尾端垃圾、長度不符、資料毀損）一律拋出 OSError，絕不無聲截斷。
- 設定環境變數 RZ_BROWSER_DISABLE_LIBDEFLATE=1 可強制使用 zlib（除錯／比對用）。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
import zlib
from typing import Optional

_LIBDEFLATE_SONAME = "libdeflate.so.0"
_LIBDEFLATE_SUCCESS = 0
_LIBDEFLATE_RC_NAMES = {
    0: "SUCCESS",
    1: "BAD_DATA",
    2: "SHORT_OUTPUT",
    3: "INSUFFICIENT_SPACE",
}

BACKEND_LIBDEFLATE = "libdeflate"
BACKEND_ZLIB = "zlib"

Buffer = bytes | bytearray | memoryview


class _LibdeflateApi:
    """已綁定型別的 libdeflate 函式集合。"""

    def __init__(self, lib: ctypes.CDLL) -> None:
        self.alloc = lib.libdeflate_alloc_decompressor
        self.alloc.argtypes = []
        self.alloc.restype = ctypes.c_void_p

        self.free = lib.libdeflate_free_decompressor
        self.free.argtypes = [ctypes.c_void_p]
        self.free.restype = None

        self.gzip_decompress_ex = lib.libdeflate_gzip_decompress_ex
        self.gzip_decompress_ex.argtypes = [
            ctypes.c_void_p,  # decompressor
            ctypes.c_void_p,  # in
            ctypes.c_size_t,  # in_nbytes
            ctypes.c_void_p,  # out
            ctypes.c_size_t,  # out_nbytes_avail
            ctypes.POINTER(ctypes.c_size_t),  # actual_in_nbytes_ret
            ctypes.POINTER(ctypes.c_size_t),  # actual_out_nbytes_ret
        ]
        self.gzip_decompress_ex.restype = ctypes.c_int


_api_lock = threading.Lock()
_api: Optional[_LibdeflateApi] = None
_api_tried = False


def _load_libdeflate() -> Optional[_LibdeflateApi]:
    """嘗試載入 libdeflate.so.0；任何失敗（缺檔、缺符號）皆回傳 None。"""
    if os.environ.get("RZ_BROWSER_DISABLE_LIBDEFLATE", "").strip() not in ("", "0"):
        return None
    candidates = [_LIBDEFLATE_SONAME]
    found = ctypes.util.find_library("deflate")
    if found and found not in candidates:
        candidates.append(found)
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
            return _LibdeflateApi(lib)
        except (OSError, AttributeError):
            continue
    return None


def _get_api() -> Optional[_LibdeflateApi]:
    global _api, _api_tried
    if _api_tried:
        return _api
    with _api_lock:
        if not _api_tried:
            _api = _load_libdeflate()
            _api_tried = True
    return _api


def _reset_backend_for_tests() -> None:
    """（測試專用）清除已載入狀態，下次呼叫時重新偵測後端。"""
    global _api, _api_tried
    with _api_lock:
        _api = None
        _api_tried = False
    _tls.__dict__.clear()


def get_gzip_decompress_backend_name() -> str:
    """回傳目前使用的 gzip frame 解壓後端名稱（'libdeflate' 或 'zlib'）。"""
    return BACKEND_LIBDEFLATE if _get_api() is not None else BACKEND_ZLIB


class LibdeflateDecompressor:
    """libdeflate_decompressor 的 RAII 包裝（含可重複使用的輸出暫存區）。"""

    def __init__(self, api: _LibdeflateApi) -> None:
        self._api = api
        handle = api.alloc()
        if not handle:
            raise MemoryError("libdeflate_alloc_decompressor() 失敗")
        self._handle: Optional[int] = handle
        self._out_buf: Optional[ctypes.Array] = None
        self._out_cap = 0

    def close(self) -> None:
        handle = self._handle
        self._handle = None
        self._out_buf = None
        self._out_cap = 0
        if handle:
            self._api.free(handle)

    def __enter__(self) -> "LibdeflateDecompressor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _ensure_out(self, size: int) -> ctypes.Array:
        if self._out_buf is None or self._out_cap < size:
            cap = max(size, 64 * 1024)
            self._out_buf = ctypes.create_string_buffer(cap)
            self._out_cap = cap
        return self._out_buf

    def decompress_exact(self, data: bytes, start: int, length: int, expected_len: int, label: str) -> bytes:
        """解壓 data[start:start+length] 這一個 gzip member，嚴格要求精確消耗與精確輸出長度。"""
        if self._handle is None:
            raise ValueError("libdeflate 解壓器已關閉")
        if start < 0 or length < 0 or start + length > len(data):
            raise ValueError(f"{label} 壓縮資料範圍無效")
        # 多配置 1 byte：若實際解壓長度大於預期，可精確偵測為長度不符而非 INSUFFICIENT_SPACE 混淆
        out_avail = expected_len + 1
        out_buf = self._ensure_out(out_avail)
        in_ptr = ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p).value
        if in_ptr is None:
            raise OSError(f"{label} 無法取得壓縮資料指標")
        actual_in = ctypes.c_size_t(0)
        actual_out = ctypes.c_size_t(0)
        rc = self._api.gzip_decompress_ex(
            self._handle,
            in_ptr + start,
            length,
            ctypes.addressof(out_buf),
            out_avail,
            ctypes.byref(actual_in),
            ctypes.byref(actual_out),
        )
        if rc != _LIBDEFLATE_SUCCESS or actual_in.value != length or actual_out.value != expected_len:
            raise OSError(
                f"{label} 邊界異常（libdeflate rc={_LIBDEFLATE_RC_NAMES.get(rc, rc)}，"
                f"consumed={actual_in.value}/{length}，out={actual_out.value}/{expected_len}）"
            )
        return ctypes.string_at(ctypes.addressof(out_buf), expected_len)


_tls = threading.local()


def _get_thread_decompressor(api: _LibdeflateApi) -> LibdeflateDecompressor:
    dec: Optional[LibdeflateDecompressor] = getattr(_tls, "decompressor", None)
    if dec is None or dec._api is not api or dec._handle is None:
        if dec is not None:
            dec.close()
        dec = LibdeflateDecompressor(api)
        _tls.decompressor = dec
    return dec


def _zlib_decompress_exact(data: Buffer, start: int, length: int, expected_len: int, label: str) -> bytes:
    view = memoryview(data)[start : start + length]
    dobj = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        # 解壓炸彈防護：輸出上限為 expected_len + 1（多 1 byte 以精確偵測「實際比預期長」），
        # 惡意／毀損 frame 即使可展開成數 GB，也只會配置 expected_len + 1 bytes 便立即判定失敗。
        # 不呼叫 flush()：flush() 不受 max_length 限制；eof=True 時所有輸出皆已產生。
        decomp = dobj.decompress(view, expected_len + 1)
    except zlib.error as exc:
        raise OSError(f"{label} gzip 解壓失敗：{exc}") from exc
    if dobj.unconsumed_tail or not dobj.eof or dobj.unused_data:
        raise OSError(
            f"{label} 邊界異常（eof={dobj.eof}, unused={len(dobj.unused_data)}, "
            f"unconsumed={len(dobj.unconsumed_tail)}, out={len(decomp)}/{expected_len}）"
        )
    if len(decomp) != expected_len:
        raise OSError(
            f"{label} 解壓長度不符：索引預期 {expected_len} bytes，實際 {len(decomp)} bytes"
        )
    return decomp


def gzip_decompress_member_exact(
    data: Buffer,
    expected_len: int,
    *,
    start: int = 0,
    length: Optional[int] = None,
    label: str = "gzip frame",
) -> bytes:
    """解壓 data[start:start+length] 內恰好一個完整 gzip member，輸出長度必須等於 expected_len。

    優先使用 libdeflate（GIL 外執行）；無法載入時使用 zlib，兩者邊界檢查語意一致。
    """
    if length is None:
        length = len(data) - start
    if expected_len < 0:
        raise ValueError(f"{label} 預期長度無效：{expected_len}")
    api = _get_api()
    if api is not None and isinstance(data, bytes):
        try:
            dec = _get_thread_decompressor(api)
        except MemoryError:
            dec = None
        if dec is not None:
            return dec.decompress_exact(data, start, length, expected_len, label)
    return _zlib_decompress_exact(data, start, length, expected_len, label)
