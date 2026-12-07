"""Python 3.12+ 相容 Zstandard 解壓縮層。

Python 3.14+ 優先使用標準函式庫 ``compression.zstd``；
Ubuntu 24.04 Live ISO（Python 3.12）則透過 ``ctypes`` 直接呼叫系統既有
``libzstd.so.1``（``ZSTD_DStream``），無須額外 pip 套件，且保持完全相同之
單幀 EOF、``unused_data`` 與 ``max_length`` 上限語意（GIL 外執行）。
"""

from __future__ import annotations

import ctypes
import ctypes.util
from typing import Optional

try:
    from compression import zstd as _stdlib_zstd
except ImportError:
    _stdlib_zstd = None


class _CompatZstdError(Exception):
    """與 compression.zstd.ZstdError 對齊之解壓縮例外。"""


_LIBZSTD: Optional[ctypes.CDLL] = None
_DSTREAM_OUT_SIZE: int = 131072


class _ZstdInBuffer(ctypes.Structure):
    _fields_ = [
        ("src", ctypes.c_void_p),
        ("size", ctypes.c_size_t),
        ("pos", ctypes.c_size_t),
    ]


class _ZstdOutBuffer(ctypes.Structure):
    _fields_ = [
        ("dst", ctypes.c_void_p),
        ("size", ctypes.c_size_t),
        ("pos", ctypes.c_size_t),
    ]


def _load_libzstd() -> ctypes.CDLL:
    global _LIBZSTD, _DSTREAM_OUT_SIZE
    if _LIBZSTD is not None:
        return _LIBZSTD
    candidates = ["libzstd.so.1"]
    found = ctypes.util.find_library("zstd")
    if found and found not in candidates:
        candidates.append(found)
    last_err: Optional[OSError] = None
    lib: Optional[ctypes.CDLL] = None
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError as exc:
            last_err = exc
    if lib is None:
        raise ImportError(f"無法載入 libzstd.so.1：{last_err}")

    lib.ZSTD_createDStream.argtypes = []
    lib.ZSTD_createDStream.restype = ctypes.c_void_p

    lib.ZSTD_freeDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_freeDStream.restype = ctypes.c_size_t

    lib.ZSTD_initDStream.argtypes = [ctypes.c_void_p]
    lib.ZSTD_initDStream.restype = ctypes.c_size_t

    lib.ZSTD_decompressStream.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_ZstdOutBuffer),
        ctypes.POINTER(_ZstdInBuffer),
    ]
    lib.ZSTD_decompressStream.restype = ctypes.c_size_t

    lib.ZSTD_DStreamOutSize.argtypes = []
    lib.ZSTD_DStreamOutSize.restype = ctypes.c_size_t

    lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
    lib.ZSTD_isError.restype = ctypes.c_uint

    lib.ZSTD_getErrorName.argtypes = [ctypes.c_size_t]
    lib.ZSTD_getErrorName.restype = ctypes.c_char_p

    lib.ZSTD_compressBound.argtypes = [ctypes.c_size_t]
    lib.ZSTD_compressBound.restype = ctypes.c_size_t

    lib.ZSTD_compress.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
    ]
    lib.ZSTD_compress.restype = ctypes.c_size_t

    out_sz = int(lib.ZSTD_DStreamOutSize())
    _DSTREAM_OUT_SIZE = out_sz if out_sz > 0 else 131072
    _LIBZSTD = lib
    return lib


class _CtypesZstdDecompressor:
    """模擬 Python 3.14 ``compression.zstd.ZstdDecompressor`` 介面。"""

    def __init__(self) -> None:
        self._lib = _load_libzstd()
        self._dstream = self._lib.ZSTD_createDStream()
        if not self._dstream:
            raise _CompatZstdError("ZSTD_createDStream 失敗")
        rc = self._lib.ZSTD_initDStream(self._dstream)
        if self._lib.ZSTD_isError(rc):
            msg = self._lib.ZSTD_getErrorName(rc).decode("utf-8", errors="replace")
            self._lib.ZSTD_freeDStream(self._dstream)
            self._dstream = None
            raise _CompatZstdError(f"ZSTD_initDStream 失敗：{msg}")
        self.eof: bool = False
        self.unused_data: bytes = b""
        self.needs_input: bool = True
        self._pending: bytes = b""

    def __del__(self) -> None:
        ds = getattr(self, "_dstream", None)
        lib = getattr(self, "_lib", None)
        if ds and lib is not None:
            self._dstream = None
            try:
                lib.ZSTD_freeDStream(ds)
            except Exception:
                pass

    def decompress(self, data: bytes | bytearray | memoryview, max_length: int = -1) -> bytes:
        if self.eof:
            raise EOFError("Already at the end of a Zstandard frame.")
        if max_length < -1:
            raise ValueError("max_length must be >= -1")

        chunk_bytes = bytes(data)
        if chunk_bytes:
            self._pending = self._pending + chunk_bytes if self._pending else chunk_bytes

        if max_length == 0:
            self.needs_input = len(self._pending) == 0
            return b""

        pending = self._pending
        if pending:
            src_buf = (ctypes.c_char * len(pending)).from_buffer_copy(pending)
            in_buf = _ZstdInBuffer(
                ctypes.cast(src_buf, ctypes.c_void_p).value,
                len(pending),
                0,
            )
        else:
            src_buf = None
            in_buf = _ZstdInBuffer(0, 0, 0)

        out = bytearray()
        lib = self._lib
        while True:
            if max_length >= 0:
                rem = max_length - len(out)
                if rem <= 0:
                    self._pending = pending[in_buf.pos :]
                    self.needs_input = False
                    break
                cap = min(_DSTREAM_OUT_SIZE, rem)
            else:
                cap = _DSTREAM_OUT_SIZE

            dst_buf = (ctypes.c_char * cap)()
            out_buf = _ZstdOutBuffer(
                ctypes.cast(dst_buf, ctypes.c_void_p).value,
                cap,
                0,
            )
            ret = lib.ZSTD_decompressStream(
                self._dstream, ctypes.byref(out_buf), ctypes.byref(in_buf)
            )
            if lib.ZSTD_isError(ret):
                msg = lib.ZSTD_getErrorName(ret).decode("utf-8", errors="replace")
                raise _CompatZstdError(f"Unable to decompress Zstandard data: {msg}")
            if out_buf.pos:
                out.extend(memoryview(dst_buf)[: out_buf.pos])
            if ret == 0:
                self.eof = True
                self.unused_data = pending[in_buf.pos :]
                self._pending = b""
                self.needs_input = False
                break
            if max_length >= 0 and len(out) >= max_length:
                self._pending = pending[in_buf.pos :]
                self.needs_input = False
                break
            if in_buf.pos == in_buf.size and out_buf.pos == 0:
                self._pending = b""
                self.needs_input = True
                break

        return bytes(out)


if _stdlib_zstd is not None:
    ZstdError = _stdlib_zstd.ZstdError
    ZstdDecompressor = _stdlib_zstd.ZstdDecompressor
    compress = _stdlib_zstd.compress
else:
    ZstdError = _CompatZstdError
    ZstdDecompressor = _CtypesZstdDecompressor

    def compress(data: bytes | bytearray | memoryview, level: int = 3) -> bytes:
        lib = _load_libzstd()
        raw = bytes(data)
        bound = int(lib.ZSTD_compressBound(len(raw)))
        dst = (ctypes.c_char * max(1, bound))()
        src = (ctypes.c_char * max(1, len(raw))).from_buffer_copy(raw) if raw else (ctypes.c_char * 1)()
        rc = lib.ZSTD_compress(
            ctypes.cast(dst, ctypes.c_void_p).value,
            bound,
            ctypes.cast(src, ctypes.c_void_p).value,
            len(raw),
            int(level),
        )
        if lib.ZSTD_isError(rc):
            msg = lib.ZSTD_getErrorName(rc).decode("utf-8", errors="replace")
            raise _CompatZstdError(f"ZSTD_compress 失敗：{msg}")
        return dst.raw[: int(rc)]


class _ZstdCompatModule:
    """提供與 ``compression.zstd`` 相同屬性（ZstdError / ZstdDecompressor / compress）。"""

    ZstdError = ZstdError
    ZstdDecompressor = ZstdDecompressor
    compress = staticmethod(compress)


zstd_module = _ZstdCompatModule()
