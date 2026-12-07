"""事後補建 SeekZilla `.rzbhash`（RZBHASH1 區塊雜湊索引）。

讓既有的 Rescuezilla / SeekZilla 完整備份（v1.0 / v1.1 等）不必重跑完整備份，
即可直接作為 SeekZilla Live USB 差異備份（rzdiff）的基準映像（Base）。

線格式與 Rescuezilla Fork `block_hash.py`（`build-from-image`）100% 位元一致：

- 68 位元組標頭 `<8sIIIIQQQ16sI`：magic `RZBHASH1`、version 1、hash_algo 1（SHA-256）、
  chunk_size、block_size、totalblock、device_size、num_chunks、fs[16]、
  前 64 位元組的 IEEE CRC32（`zlib.crc32`）。
- 本體：num_chunks × 32 位元組 chunk 雜湊。非空 chunk 的雜湊為
  `SHA-256(b"RZBH1" + <II>(n_blocks, len(bm_slice)) + bm_slice + 已使用區塊位元組)`，
  其中 bm_slice 為該 chunk 的正規 LSB-first BM_BIT 位元圖切片；無任何已使用區塊的
  chunk 一律為 32 個零位元組。
- 尾碼：`SHA-256(標頭 + 本體)`。

Partclone v0002 串流解析（逐位元組移植自 Fork `PartcloneStreamParser`）：
標頭 CRC32 一律存在且必驗；bitmap CRC32 於 bitmap_mode != BM_NONE 時存在（BM_BYTE 時
涵蓋位元打包後的 bitmap）；資料區於 CSM_CRC32 且 blocks_per_checksum > 0 時每組
（含最後不足一組者）皆附 CRC32。任何 CRC 不符、截斷、尾端多餘資料、非 v0002
或非 Partclone（partclone.dd）一律 Fail-Closed，絕不寫出任何輸出檔。

I/O 原則：所有來源分片僅以 `O_RDONLY | O_CLOEXEC` 開啟，絕不寫入或修改；
輸出先寫入同目錄的 `.Info-bhash-<part>.rzbhash.rz-tmp.<pid>.<seq>`
（`O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`），fsync 後 `os.replace()`，再 fsync 目錄。
"""

from __future__ import annotations

import array
import contextlib
import hashlib
import itertools
import os
import struct
import threading
import time
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from ._zstd_compat import zstd_module as _zstd

import rapidgzip

from .constants import INDEX_CHUNK_SIZE
from .diff_layer import (
    DiffError,
    assert_path_within,
    load_bhash_file,
    parse_bhash_bytes,
    safe_join,
    validate_safe_basename,
)
from .native_gzip import get_gzip_decompress_backend_name, gzip_decompress_member_exact
from .split_reader import SequentialPrefetchSplitReader, SplitFileReader
from .stream import SEEKIDX_CODEC_GZIP, SEEKIDX_CODEC_ZSTD, CancelledError, SeekableIndex, load_seekidx_file

__all__ = [
    "BHASH_HEADER_SIZE",
    "BHASH_TRAILER_SIZE",
    "DEFAULT_BHASH_CHUNK_SIZE",
    "BhashBuildError",
    "BhashBuildProgress",
    "BhashBuildResult",
    "BhashComputation",
    "CancelledError",
    "PartcloneStreamError",
    "PartcloneUnsupportedError",
    "bhash_index_filename",
    "bhash_output_path",
    "build_bhash_for_partition",
    "build_bhash_from_splits",
    "check_image_dir_writable",
    "compute_bhash_from_splits",
    "compute_bhash_from_stream",
    "estimate_bhash_size",
    "exact_bhash_size",
    "inspect_existing_bhash",
    "write_bhash_atomic",
]

# ----------------------------------------------------------------------
# 常數（與 Fork block_hash.py 一致）
# ----------------------------------------------------------------------

PARTCLONE_MAGIC = b"partclone-image\x00"
PARTCLONE_VERSION_V2 = b"0002"
PARTCLONE_ENDIANESS = 0xC0DE

CSM_NONE = 0x00
CSM_CRC32 = 0x20

BM_NONE = 0x00
BM_BIT = 0x01
BM_BYTE = 0x08

PARTCLONE_FIXED_HEADER_SIZE = 88
PARTCLONE_MIN_FEATURE_SIZE = 18
PARTCLONE_MAX_FEATURE_SIZE = 65536
PARTCLONE_CRC_SIZE = 4

_PTCL_HEAD_STRUCT = struct.Struct("<16s14s4sH16sQQQQI")  # 88 bytes
_PTCL_OPTS_STRUCT = struct.Struct("<IHHHHIBB")  # 18 bytes
_U32 = struct.Struct("<I")
_MASK32 = 0xFFFFFFFF

DEFAULT_BHASH_CHUNK_SIZE = 1048576
DIGEST_SIZE = 32
EMPTY_CHUNK_DIGEST = b"\x00" * 32
BHASH_MAGIC = b"RZBHASH1"
BHASH_VERSION = 1
BHASH_ALGO_SHA256 = 1
_BHASH_HEADER_STRUCT = struct.Struct("<8sIIIIQQQ16sI")  # 68 bytes
BHASH_HEADER_SIZE = _BHASH_HEADER_STRUCT.size
BHASH_TRAILER_SIZE = 32
CHUNK_DIGEST_DOMAIN = b"RZBH1"
_CHUNK_DIGEST_PREFIX_STRUCT = struct.Struct("<II")

# 來源分片一律經 SplitFileReader 以 O_RDONLY | O_CLOEXEC 開啟；以下僅用於輸出暫存檔
_O_TMP_FLAGS = (
    os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
)

# 解壓／讀取參數
SEQ_READ_SIZE = 4 * 1024 * 1024
GZIP_READ_SIZE = 8 * 1024 * 1024
ZSTD_OUT_CHUNK = 8 * 1024 * 1024
SEEKIDX_BATCH_BYTES = 16 * 1024 * 1024
PROGRESS_INTERVAL_SEC = 0.25
PREFETCH_MIN_BYTES = 32 * 1024 * 1024

BACKEND_SEEKIDX = "seekidx-parallel"
BACKEND_RAPIDGZIP = "rapidgzip"
BACKEND_ZSTD_STREAM = "zstd-stream"
BACKEND_UNCOMPRESSED = "uncompressed"

_TMP_SEQ = itertools.count(1)


def default_worker_count() -> int:
    """規格：min(os.cpu_count() or 2, 8)。"""
    return max(1, min(os.cpu_count() or 2, 8))


# ----------------------------------------------------------------------
# 例外
# ----------------------------------------------------------------------


class BhashBuildError(Exception):
    """補建 `.rzbhash` 失敗（共同基底，一律不寫出任何輸出檔）。"""


class PartcloneStreamError(BhashBuildError):
    """Partclone v0002 串流毀損或截斷（CRC32／長度不符、解壓失敗）。"""


class PartcloneUnsupportedError(BhashBuildError):
    """非 Partclone v0002（含 partclone.dd 原始影像）或不支援的模式／壓縮格式。"""


# ----------------------------------------------------------------------
# 尺寸估算
# ----------------------------------------------------------------------


def estimate_bhash_size(device_size: int, chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE) -> int:
    """`68 + ceil(device_size / chunk_size) * 32 + 32`。"""
    if chunk_size <= 0:
        raise ValueError(f"無效的 chunk_size：{chunk_size}")
    n = (max(0, int(device_size)) + chunk_size - 1) // chunk_size
    return BHASH_HEADER_SIZE + n * DIGEST_SIZE + BHASH_TRAILER_SIZE


def compute_chunk_geometry(
    block_size: int, totalblock: int, requested_chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE
) -> tuple[int, int, int]:
    """回傳 (chunk_size, blocks_per_chunk, num_chunks)（與 Fork compute_chunk_geometry 一致）。"""
    if block_size <= 0:
        raise PartcloneUnsupportedError(f"無效的 block_size {block_size}")
    if requested_chunk_size <= 0:
        raise PartcloneUnsupportedError(f"無效的 chunk_size {requested_chunk_size}")
    chunk_size = max(int(requested_chunk_size), int(block_size))
    if chunk_size % block_size != 0:
        raise PartcloneUnsupportedError(f"chunk_size {chunk_size} 不是 block_size {block_size} 的倍數")
    if chunk_size > _MASK32:
        raise PartcloneUnsupportedError(f"chunk_size {chunk_size} 超出 uint32")
    bpc = chunk_size // block_size
    num_chunks = (int(totalblock) + bpc - 1) // bpc
    return chunk_size, bpc, num_chunks


def exact_bhash_size(block_size: int, totalblock: int, chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE) -> int:
    """依 Partclone 幾何計算的精確 `.rzbhash` 檔案大小（num_chunks 以 totalblock 為準）。"""
    _cs, _bpc, n = compute_chunk_geometry(block_size, totalblock, chunk_size)
    return BHASH_HEADER_SIZE + n * DIGEST_SIZE + BHASH_TRAILER_SIZE


def bhash_index_filename(short_part: str) -> str:
    """`Info-bhash-<part>.rzbhash`（與 Fork bhash_index_filename 一致）。"""
    return "Info-bhash-" + short_part + ".rzbhash"


# ----------------------------------------------------------------------
# Partclone v0002 標頭（移植自 Fork parse_partclone_header）
# ----------------------------------------------------------------------


def partclone_crc32(data, prev_crc: Optional[int] = None) -> int:
    if prev_crc is None:
        return (~zlib.crc32(data)) & _MASK32
    return (~zlib.crc32(data, (~prev_crc) & _MASK32)) & _MASK32


def normalize_fs_name(fs) -> bytes:
    raw = fs.encode("utf-8") if isinstance(fs, str) else bytes(fs)
    raw = raw.split(b"\x00", 1)[0]
    if len(raw) > 16:
        raise PartcloneUnsupportedError(f"檔案系統名稱過長：{raw!r}")
    return raw.ljust(16, b"\x00")


@dataclass
class _V2Header:
    fs: bytes  # 16-byte normalized
    device_size: int
    totalblock: int
    block_size: int
    feature_size: int
    checksum_mode: int
    checksum_size: int
    blocks_per_checksum: int
    reseed_checksum: int
    bitmap_mode: int
    raw: bytes = field(repr=False)

    @property
    def fs_str(self) -> str:
        return self.fs.split(b"\x00", 1)[0].decode("utf-8", errors="replace")

    @property
    def checksum_enabled(self) -> bool:
        return (
            self.checksum_mode == CSM_CRC32
            and self.checksum_size == PARTCLONE_CRC_SIZE
            and self.blocks_per_checksum > 0
        )

    @property
    def bitmap_crc_size(self) -> int:
        return PARTCLONE_CRC_SIZE if self.bitmap_mode != BM_NONE else 0

    @property
    def bitmap_bytes(self) -> int:
        if self.bitmap_mode == BM_BIT:
            return (self.totalblock + 7) // 8
        if self.bitmap_mode == BM_BYTE:
            return self.totalblock
        return 0


def _partclone_header_size(prefix) -> int:
    if len(prefix) < PARTCLONE_FIXED_HEADER_SIZE + 12:
        raise PartcloneStreamError("Partclone 標頭截斷")
    if bytes(prefix[:16]) != PARTCLONE_MAGIC:
        raise PartcloneUnsupportedError("非 Partclone 映像（無 partclone-image 檔頭）")
    version = bytes(prefix[30:34])
    if version != PARTCLONE_VERSION_V2:
        raise PartcloneUnsupportedError(f"不支援的 Partclone 映像版本 {version!r}（僅支援 0002）")
    (endianess,) = struct.unpack_from("<H", prefix, 34)
    if endianess != PARTCLONE_ENDIANESS:
        raise PartcloneUnsupportedError(f"不支援的 Partclone 位元組序標記 0x{endianess:04x}")
    (feature_size,) = _U32.unpack_from(prefix, PARTCLONE_FIXED_HEADER_SIZE)
    if feature_size < PARTCLONE_MIN_FEATURE_SIZE or feature_size > PARTCLONE_MAX_FEATURE_SIZE:
        raise PartcloneStreamError(f"無效的 Partclone feature_size {feature_size}")
    # image_desc_v2 一律以標頭 CRC32 結尾（與 checksum_mode 無關）
    return PARTCLONE_FIXED_HEADER_SIZE + feature_size + PARTCLONE_CRC_SIZE


def _parse_v2_header(raw: bytes) -> _V2Header:
    total = _partclone_header_size(raw)
    if len(raw) < total:
        raise PartcloneStreamError("Partclone 標頭截斷")
    raw = bytes(raw[:total])
    (_m, _pv, _v, _e, fs, device_size, totalblock, _used, _used_bm, block_size) = _PTCL_HEAD_STRUCT.unpack_from(raw, 0)
    (
        feature_size,
        _image_version,
        _cpu_bits,
        checksum_mode,
        checksum_size,
        blocks_per_checksum,
        reseed_checksum,
        bitmap_mode,
    ) = _PTCL_OPTS_STRUCT.unpack_from(raw, PARTCLONE_FIXED_HEADER_SIZE)
    if checksum_mode not in (CSM_NONE, CSM_CRC32):
        raise PartcloneUnsupportedError(f"不支援的 Partclone checksum_mode 0x{checksum_mode:02x}")
    if checksum_mode == CSM_CRC32 and checksum_size != 4:
        raise PartcloneUnsupportedError(f"不支援的 Partclone CRC32 checksum_size {checksum_size}")
    if bitmap_mode not in (BM_NONE, BM_BIT, BM_BYTE):
        raise PartcloneUnsupportedError(f"不支援的 Partclone bitmap_mode 0x{bitmap_mode:02x}")
    if block_size <= 0:
        raise PartcloneStreamError(f"無效的 Partclone block_size {block_size}")
    crc_off = PARTCLONE_FIXED_HEADER_SIZE + feature_size
    (stored,) = _U32.unpack_from(raw, crc_off)
    calc = partclone_crc32(raw[:crc_off])
    if calc != stored:
        raise PartcloneStreamError(f"Partclone 標頭 CRC32 不符：記錄 0x{stored:08x}，計算 0x{calc:08x}")
    if checksum_mode == CSM_CRC32 and blocks_per_checksum <= 0:
        raise PartcloneUnsupportedError("不支援 blocks_per_checksum 為 0 的 CSM_CRC32 Partclone 映像")
    return _V2Header(
        fs=normalize_fs_name(fs),
        device_size=device_size,
        totalblock=totalblock,
        block_size=block_size,
        feature_size=feature_size,
        checksum_mode=checksum_mode,
        checksum_size=checksum_size,
        blocks_per_checksum=blocks_per_checksum,
        reseed_checksum=reseed_checksum,
        bitmap_mode=bitmap_mode,
        raw=raw,
    )


# ----------------------------------------------------------------------
# 正規 bitmap（移植自 Fork BitmapHelper）
# ----------------------------------------------------------------------

_SUPERBLOCK_BYTES = 512
_SUPERBLOCK_SHIFT = 12
_NONZERO_TO_ONE = bytes([0] + [1] * 255)


def _bytes_to_lsb_bits(flags: bytes) -> bytes:
    n = len(flags)
    pad = (-n) % 8
    if pad:
        flags = flags + b"\x00" * pad
    out_len = len(flags) // 8
    acc = 0
    for i in range(8):
        lane = flags[i::8]
        if any(lane):
            acc |= int.from_bytes(lane, "little") << i
    return acc.to_bytes(out_len, "little")


def _byte_map_to_lsb_bits(raw_byte_map) -> bytes:
    if not isinstance(raw_byte_map, (bytes, bytearray)):
        raw_byte_map = bytes(raw_byte_map)
    return _bytes_to_lsb_bits(bytes(raw_byte_map).translate(_NONZERO_TO_ONE))


class _CanonicalBitmap:
    def __init__(self, raw_bitmap: bytes, bitmap_mode: int, totalblock: int) -> None:
        self.totalblock = int(totalblock)
        nbytes = (self.totalblock + 7) // 8
        rem = self.totalblock % 8
        tail_mask = ((1 << rem) - 1) if rem else 0xFF
        if bitmap_mode == BM_BIT:
            if len(raw_bitmap) != nbytes:
                raise PartcloneStreamError(f"BM_BIT bitmap 長度 {len(raw_bitmap)} != {nbytes}")
            if nbytes and raw_bitmap[-1] & ~tail_mask & 0xFF:
                masked = bytearray(raw_bitmap)
                masked[-1] &= tail_mask
                bits = bytes(masked)
            else:
                bits = bytes(raw_bitmap)
        elif bitmap_mode == BM_BYTE:
            if len(raw_bitmap) != self.totalblock:
                raise PartcloneStreamError(f"BM_BYTE bitmap 長度 {len(raw_bitmap)} != {self.totalblock}")
            bits = _byte_map_to_lsb_bits(raw_bitmap)
        elif bitmap_mode == BM_NONE:
            bits = (b"\xff" * (nbytes - 1) + bytes([tail_mask])) if nbytes else b""
        else:
            raise PartcloneUnsupportedError(f"不支援的 bitmap_mode {bitmap_mode}")
        self.bits = bits
        n_super = (nbytes + _SUPERBLOCK_BYTES - 1) // _SUPERBLOCK_BYTES
        table = array.array("Q", [0]) * (n_super + 1)
        acc = 0
        for i in range(n_super):
            table[i] = acc
            s = i * _SUPERBLOCK_BYTES
            acc += int.from_bytes(bits[s : s + _SUPERBLOCK_BYTES], "little").bit_count()
        table[n_super] = acc
        self._super = table
        self.used_count = acc

    def rank(self, block_idx: int) -> int:
        if block_idx <= 0:
            return 0
        if block_idx >= self.totalblock:
            return self.used_count
        sb = block_idx >> _SUPERBLOCK_SHIFT
        count = self._super[sb]
        start = sb * _SUPERBLOCK_BYTES
        full = block_idx >> 3
        if full > start:
            count += int.from_bytes(self.bits[start:full], "little").bit_count()
        rem = block_idx & 7
        if rem:
            count += (self.bits[full] & ((1 << rem) - 1)).bit_count()
        return count

    def chunk_slice(self, chunk_idx: int, bpc: int) -> tuple[bytes, int, int]:
        """(bm_slice, used_count, n_blocks)：正規 LSB-first 切片，尾端未用位元清零。"""
        b_start = chunk_idx * bpc
        b_end = min(self.totalblock, b_start + bpc)
        n_blocks = b_end - b_start
        out_len = (n_blocks + 7) // 8
        if (b_start & 7) == 0:
            sl = self.bits[b_start >> 3 : (b_start >> 3) + out_len]
            rem = n_blocks & 7
            if rem:
                sl = sl[:-1] + bytes([sl[-1] & ((1 << rem) - 1)])
            return sl, int.from_bytes(sl, "little").bit_count(), n_blocks
        first = b_start >> 3
        last = (b_end + 7) >> 3
        val = int.from_bytes(self.bits[first:last], "little") >> (b_start & 7)
        val &= (1 << n_blocks) - 1
        return val.to_bytes(out_len, "little"), val.bit_count(), n_blocks


def _bitmap_crc32(header: _V2Header, raw_bitmap: bytes, bitmap: _CanonicalBitmap) -> int:
    if header.bitmap_mode == BM_BIT:
        return partclone_crc32(raw_bitmap)
    return partclone_crc32(bitmap.bits)  # BM_BYTE：涵蓋位元打包後的 bitmap


# ----------------------------------------------------------------------
# 串流 Partclone v0002 解析＋雜湊（移植自 Fork PartcloneStreamParser / StreamingBlockHashFeed）
# ----------------------------------------------------------------------

_ST_PROBE = 0
_ST_HEADER = 1
_ST_BITMAP = 2
_ST_DATA = 3
_ST_DONE = 4


class StreamingBhashBuilder:
    """邊餵入未壓縮 Partclone v0002 位元組、邊驗證每個 CRC32 並計算 chunk 雜湊。"""

    def __init__(self, chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE) -> None:
        self.requested_chunk_size = int(chunk_size)
        self._state = _ST_PROBE
        self._buf = bytearray()
        self.header: Optional[_V2Header] = None
        self.bitmap: Optional[_CanonicalBitmap] = None
        self.chunk_size = 0
        self.blocks_per_chunk = 0
        self.num_chunks = 0
        self.used_blocks = 0
        self.bytes_consumed = 0
        self._digests: Optional[bytearray] = None
        self._hasher = None
        self._cs_enabled = False
        self._group_target = 0
        self._group_done = 0
        self._groups_done = 0
        self._z = 0
        self._crc_buf = bytearray()
        self._expect_crc = False
        self._data_total = 0
        self._data_done = 0
        self._chunk = -1
        self._chunk_left = 0

    @property
    def used_bytes_total(self) -> int:
        return self._data_total

    @property
    def done(self) -> bool:
        return self._state == _ST_DONE

    def feed(self, data) -> None:
        n = len(data)
        if n == 0:
            return
        self.bytes_consumed += n
        if self._state == _ST_DONE:
            raise PartcloneStreamError(f"Partclone 資料區結尾之後仍有 {n} 位元組多餘資料")
        if self._state in (_ST_PROBE, _ST_HEADER, _ST_BITMAP):
            self._buf += data
            leftover = self._advance_preamble()
            if leftover is None:
                return
            data = leftover
            if not len(data):
                return
            if self._state == _ST_DONE:
                raise PartcloneStreamError(f"Partclone 資料區結尾之後仍有 {len(data)} 位元組多餘資料")
        self._feed_data(memoryview(data).cast("B"))

    def _advance_preamble(self):
        buf = self._buf
        if self._state == _ST_PROBE:
            m = len(PARTCLONE_MAGIC)
            if len(buf) < m:
                if bytes(buf) != PARTCLONE_MAGIC[: len(buf)]:
                    raise _not_partclone_error()
                return None
            if bytes(buf[:m]) != PARTCLONE_MAGIC:
                raise _not_partclone_error()
            self._state = _ST_HEADER
        if self._state == _ST_HEADER:
            if len(buf) < PARTCLONE_FIXED_HEADER_SIZE + 12:
                return None
            total = _partclone_header_size(buf)
            if len(buf) < total:
                return None
            header = _parse_v2_header(bytes(buf[:total]))
            self.chunk_size, self.blocks_per_chunk, self.num_chunks = compute_chunk_geometry(
                header.block_size, header.totalblock, self.requested_chunk_size
            )
            self.header = header
            del buf[:total]
            self._state = _ST_BITMAP
        if self._state == _ST_BITMAP:
            header = self.header
            assert header is not None
            nbm = header.bitmap_bytes
            need = nbm + header.bitmap_crc_size
            if len(buf) < need:
                return None
            raw_bitmap = bytes(buf[:nbm])
            crc_bytes = bytes(buf[nbm:need])
            leftover = bytes(buf[need:])
            self._buf = bytearray()
            del buf
            bitmap = _CanonicalBitmap(raw_bitmap, header.bitmap_mode, header.totalblock)
            if header.bitmap_crc_size:
                (stored,) = _U32.unpack(crc_bytes)
                calc = _bitmap_crc32(header, raw_bitmap, bitmap)
                if stored != calc:
                    raise PartcloneStreamError(
                        f"Partclone bitmap CRC32 不符：記錄 0x{stored:08x}，計算 0x{calc:08x}"
                    )
            del raw_bitmap
            self.bitmap = bitmap
            self.used_blocks = bitmap.used_count
            self._digests = bytearray(self.num_chunks * DIGEST_SIZE)
            self._init_data_state()
            return leftover
        return None

    def _init_data_state(self) -> None:
        header = self.header
        assert header is not None
        self._cs_enabled = header.checksum_enabled
        self._data_total = self.used_blocks * header.block_size
        self._data_done = 0
        self._groups_done = 0
        self._group_done = 0
        self._z = 0
        self._group_target = self._next_group_target()
        if self.used_blocks == 0:
            self._state = _ST_DONE
            return
        self._state = _ST_DATA
        self._advance_chunk()

    def _next_group_target(self) -> int:
        if not self._cs_enabled:
            return 0
        header = self.header
        assert header is not None
        bpcs = header.blocks_per_checksum
        remaining = self.used_blocks - self._groups_done * bpcs
        return min(bpcs, max(0, remaining)) * header.block_size

    def _advance_chunk(self) -> None:
        c = self._chunk + 1
        bitmap = self.bitmap
        assert bitmap is not None and self.header is not None
        bpc = self.blocks_per_chunk
        while c < self.num_chunks:
            b_start = c * bpc
            b_end = min(bitmap.totalblock, b_start + bpc)
            if bitmap.rank(b_end) - bitmap.rank(b_start):
                bm_slice, used, n_blocks = bitmap.chunk_slice(c, bpc)
                self._chunk = c
                self._chunk_left = used * self.header.block_size
                h = hashlib.sha256()
                h.update(CHUNK_DIGEST_DOMAIN)
                h.update(_CHUNK_DIGEST_PREFIX_STRUCT.pack(n_blocks, len(bm_slice)))
                h.update(bm_slice)
                self._hasher = h
                return
            c += 1
        self._chunk = self.num_chunks
        self._chunk_left = 0

    def _feed_data(self, mv: memoryview) -> None:
        n = len(mv)
        pos = 0
        while pos < n:
            if self._state == _ST_DONE:
                raise PartcloneStreamError(f"Partclone 資料區結尾之後仍有 {n - pos} 位元組多餘資料")
            if self._expect_crc:
                take = min(PARTCLONE_CRC_SIZE - len(self._crc_buf), n - pos)
                self._crc_buf += mv[pos : pos + take]
                pos += take
                if len(self._crc_buf) == PARTCLONE_CRC_SIZE:
                    self._check_group_crc()
                continue
            take = min(n - pos, self._chunk_left)
            if self._cs_enabled:
                take = min(take, self._group_target - self._group_done)
            if take <= 0:
                raise PartcloneStreamError("Partclone 資料串流狀態不一致")
            piece = mv[pos : pos + take]
            if self._cs_enabled:
                self._z = zlib.crc32(piece, self._z)
                self._group_done += take
            self._hasher.update(piece)
            pos += take
            self._data_done += take
            self._chunk_left -= take
            if self._chunk_left == 0:
                off = self._chunk * DIGEST_SIZE
                self._digests[off : off + DIGEST_SIZE] = self._hasher.digest()
                self._hasher = None
                self._advance_chunk()
            if self._cs_enabled:
                if self._group_done == self._group_target:
                    self._expect_crc = True
            elif self._data_done == self._data_total:
                self._state = _ST_DONE

    def _check_group_crc(self) -> None:
        (stored,) = _U32.unpack(bytes(self._crc_buf))
        calc = (~self._z) & _MASK32
        if stored != calc:
            raise PartcloneStreamError(
                f"Partclone 資料 CRC32 不符（第 {self._groups_done} 組）："
                f"記錄 0x{stored:08x}，計算 0x{calc:08x}"
            )
        self._groups_done += 1
        self._crc_buf = bytearray()
        self._expect_crc = False
        self._group_done = 0
        if self.header.reseed_checksum:
            self._z = 0
        self._group_target = self._next_group_target()
        if self._data_done == self._data_total:
            self._state = _ST_DONE

    def finish(self) -> bytes:
        """確認串流恰好結束於 Partclone 資料區尾端，回傳完整 `.rzbhash` 位元組。"""
        if self._state == _ST_PROBE:
            raise _not_partclone_error()
        if self._state in (_ST_HEADER, _ST_BITMAP):
            raise PartcloneStreamError("Partclone 串流於標頭／bitmap 內截斷")
        if self._state != _ST_DONE:
            raise PartcloneStreamError(
                f"Partclone 串流截斷：資料 {self._data_done}/{self._data_total} 位元組，"
                f"已驗證 {self._groups_done} 組 CRC32"
            )
        header = self.header
        assert header is not None and self._digests is not None
        return serialize_bhash(
            chunk_size=self.chunk_size,
            block_size=header.block_size,
            totalblock=header.totalblock,
            device_size=header.device_size,
            num_chunks=self.num_chunks,
            fs_name=header.fs,
            digests=self._digests,
        )


def _not_partclone_error() -> PartcloneUnsupportedError:
    return PartcloneUnsupportedError(
        "此磁區不是 Partclone v0002 映像（例如 partclone.dd 原始磁區影像），無法建立 .rzbhash 差異基準"
    )


def serialize_bhash(
    *,
    chunk_size: int,
    block_size: int,
    totalblock: int,
    device_size: int,
    num_chunks: int,
    fs_name: bytes,
    digests,
) -> bytes:
    """RZBHASH1 序列化（與 Fork BlockHashIndex.serialize 逐位元組相同）。"""
    if len(digests) != num_chunks * DIGEST_SIZE:
        raise BhashBuildError(f"digest 表長度 {len(digests)} != {num_chunks} * {DIGEST_SIZE}")
    head = bytearray(
        _BHASH_HEADER_STRUCT.pack(
            BHASH_MAGIC,
            BHASH_VERSION,
            BHASH_ALGO_SHA256,
            chunk_size,
            block_size,
            totalblock,
            device_size,
            num_chunks,
            normalize_fs_name(fs_name),
            0,
        )
    )
    _U32.pack_into(head, 64, zlib.crc32(bytes(head[:64])) & _MASK32)
    h = hashlib.sha256()
    h.update(head)
    h.update(digests)
    return bytes(head) + bytes(digests) + h.digest()


# ----------------------------------------------------------------------
# 進度與結果
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class BhashBuildProgress:
    part_name: str
    part_index: int
    part_total: int
    compressed_read: int
    compressed_total: int
    decompressed_bytes: int
    used_bytes_total: int
    fraction: float
    speed_bps: float
    eta_sec: float
    elapsed_sec: float


ProgressCallback = Callable[[BhashBuildProgress], None]


@dataclass(frozen=True)
class BhashComputation:
    blob: bytes = field(repr=False)
    backend: str
    compressed_bytes: int
    decompressed_bytes: int
    used_bytes: int
    num_chunks: int
    chunk_size: int
    block_size: int
    totalblock: int
    device_size: int
    fs_name: str
    elapsed_sec: float
    note: str = ""


@dataclass(frozen=True)
class BhashBuildResult:
    part_name: str
    output_path: Path
    file_size: int
    file_sha256: bytes
    backend: str
    compressed_bytes: int
    decompressed_bytes: int
    used_bytes: int
    num_chunks: int
    chunk_size: int
    fs_name: str
    elapsed_sec: float
    avg_speed_bps: float
    note: str = ""


class _ProgressReporter:
    def __init__(
        self,
        cb: Optional[ProgressCallback],
        *,
        part_name: str,
        part_index: int,
        part_total: int,
        compressed_total: int,
        interval: float = PROGRESS_INTERVAL_SEC,
    ) -> None:
        self._cb = cb
        self._part_name = part_name
        self._part_index = part_index
        self._part_total = part_total
        self._total = max(0, int(compressed_total))
        self._interval = interval
        self._t0 = time.monotonic()
        self._last = -1e9

    @property
    def elapsed(self) -> float:
        return max(time.monotonic() - self._t0, 1e-6)

    def report(self, comp_read: int, decomp: int, used_total: int, *, force: bool = False) -> None:
        if self._cb is None:
            return
        now = time.monotonic()
        if not force and now - self._last < self._interval:
            return
        self._last = now
        elapsed = max(now - self._t0, 1e-6)
        comp_read = max(0, min(int(comp_read), self._total)) if self._total else int(comp_read)
        speed = comp_read / elapsed
        frac = (comp_read / self._total) if self._total > 0 else 1.0
        rem = max(0, self._total - comp_read)
        eta = (rem / speed) if speed > 1.0 else (0.0 if rem == 0 else -1.0)
        self._cb(
            BhashBuildProgress(
                part_name=self._part_name,
                part_index=self._part_index,
                part_total=self._part_total,
                compressed_read=comp_read,
                compressed_total=self._total,
                decompressed_bytes=int(decomp),
                used_bytes_total=int(used_total),
                fraction=min(1.0, max(0.0, frac)),
                speed_bps=speed,
                eta_sec=eta,
                elapsed_sec=elapsed,
            )
        )


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise CancelledError("使用者已取消 .rzbhash 建立")


# ----------------------------------------------------------------------
# 解壓後端（皆產生 (未壓縮片段, 已讀壓縮位移)）
# ----------------------------------------------------------------------


def _normalize_compression(compression: str) -> str:
    comp = (compression or "").strip().lower()
    if comp in ("gz", "gzip"):
        return "gz"
    if comp in ("zst", "zstd"):
        return "zst"
    if comp in ("uncomp", "uncompressed", "raw", "none", ""):
        return "uncompressed"
    raise PartcloneUnsupportedError(f"不支援的壓縮格式（{compression}），無法建立 .rzbhash")


def _decompress_seekable_frame(codec: int, buf: bytes, start: int, length: int, expected: int, frame_idx: int) -> bytes:
    if codec == SEEKIDX_CODEC_GZIP:
        return gzip_decompress_member_exact(
            buf, expected, start=start, length=length, label=f"Seekable gzip frame {frame_idx}"
        )
    if _zstd is None:
        raise PartcloneUnsupportedError("需要 Python 3.14+（compression.zstd）才能解壓 zstd 映像")
    zd = _zstd.ZstdDecompressor()
    try:
        out = zd.decompress(memoryview(buf)[start : start + length], max_length=expected + 1)
    except _zstd.ZstdError as exc:
        raise PartcloneStreamError(f"Seekable zstd frame {frame_idx} 解壓失敗：{exc}") from exc
    if not zd.eof or zd.unused_data:
        raise PartcloneStreamError(
            f"Seekable zstd frame {frame_idx} 邊界異常（eof={zd.eof}, unused={len(zd.unused_data)}）"
        )
    if len(out) != expected:
        raise PartcloneStreamError(f"Seekable frame {frame_idx} 解壓長度不符：預期 {expected}，實際 {len(out)}")
    return out


def _iter_seekidx_frames(
    reader: SplitFileReader,
    idx: SeekableIndex,
    *,
    workers: int,
    cancel_event: Optional[threading.Event],
) -> Iterator[tuple[bytes, int]]:
    """循序讀取壓縮 frame（合併 pread），以有上限的滑動視窗平行解壓，並嚴格依 frame 順序輸出。"""
    comp_offs = idx.comp_offsets
    decomp_offs = idx.decomp_offsets
    n = idx.frame_count
    codec = idx.codec
    max_inflight = max(2, workers * 2)
    executor = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="rz-bhash-decomp")
    pending: deque = deque()
    next_frame = 0
    try:
        while next_frame < n or pending:
            while next_frame < n and len(pending) < max_inflight:
                _check_cancel(cancel_event)
                first = next_frame
                last = first
                while (
                    last + 1 < n
                    and len(pending) + (last + 1 - first) + 1 <= max_inflight
                    and comp_offs[last + 2] - comp_offs[first] <= SEEKIDX_BATCH_BYTES
                ):
                    last += 1
                c_start = comp_offs[first]
                expected = comp_offs[last + 1] - c_start
                buf = reader.pread_at(c_start, expected)
                if len(buf) != expected:
                    raise PartcloneStreamError(
                        f"壓縮分片讀取截斷：frame {first}..{last} 預期 {expected} bytes，實際 {len(buf)} bytes"
                    )
                for f in range(first, last + 1):
                    pending.append(
                        (
                            f,
                            executor.submit(
                                _decompress_seekable_frame,
                                codec,
                                buf,
                                comp_offs[f] - c_start,
                                comp_offs[f + 1] - comp_offs[f],
                                decomp_offs[f + 1] - decomp_offs[f],
                                f,
                            ),
                        )
                    )
                next_frame = last + 1
            _check_cancel(cancel_event)
            f, fut = pending.popleft()
            try:
                data = fut.result()
            except BhashBuildError:
                raise
            except Exception as exc:  # libdeflate / zlib OSError、zstd 錯誤等一律視為毀損
                raise PartcloneStreamError(f"壓縮 frame {f} 解壓失敗：{exc}") from exc
            yield data, comp_offs[f + 1]
    finally:
        for _f, fut in pending:
            fut.cancel()
        executor.shutdown(wait=True, cancel_futures=True)


def _iter_rapidgzip(
    split_paths: Sequence[Path], *, workers: int, cancel_event: Optional[threading.Event]
) -> Iterator[tuple[bytes, int]]:
    total = sum(os.path.getsize(os.fspath(p)) for p in split_paths)
    reader = SequentialPrefetchSplitReader(split_paths) if total >= PREFETCH_MIN_BYTES else SplitFileReader(split_paths)
    rg = None
    try:
        # rapidgzip.open() 只是 RapidgzipFile 的薄包裝；直接以 RapidgzipFile 指定平行度（與 build_gzip_index 相同用法）
        rg = rapidgzip.RapidgzipFile(reader, parallelization=workers, chunk_size=INDEX_CHUNK_SIZE)
        buf = bytearray(GZIP_READ_SIZE)
        mv = memoryview(buf)
        while True:
            _check_cancel(cancel_event)
            try:
                n = rg.readinto(buf)
            except (CancelledError, BhashBuildError):
                raise
            except Exception as exc:
                raise PartcloneStreamError(f"gzip 解壓失敗：{exc}") from exc
            if not n:
                break
            comp_read = min(rg.tell_compressed() // 8, total)
            if isinstance(reader, SequentialPrefetchSplitReader):
                reader.advance_consumed(comp_read)
            yield mv[:n], comp_read
        yield b"", total
    finally:
        if rg is not None:
            try:
                rg.close()
            except Exception:
                pass
        reader.close()


def _iter_zstd_stream(
    split_paths: Sequence[Path], *, cancel_event: Optional[threading.Event]
) -> Iterator[tuple[bytes, int]]:
    if _zstd is None:
        raise PartcloneUnsupportedError("需要 Python 3.14+（compression.zstd）才能解壓 zstd 映像")
    reader = SplitFileReader(split_paths)
    try:
        dec = _zstd.ZstdDecompressor()
        fed_into_frame = False
        output_full = False
        comp_read = 0
        while True:
            _check_cancel(cancel_event)
            if dec.eof:
                leftover = dec.unused_data
                dec = _zstd.ZstdDecompressor()
                fed_into_frame = False
                output_full = False
                data_in = leftover
                if not data_in:
                    data_in = reader.read(SEQ_READ_SIZE)
                    comp_read += len(data_in)
                    if not data_in:
                        break  # 恰好結束於 frame 邊界
            elif output_full:
                data_in = b""
            else:
                data_in = reader.read(SEQ_READ_SIZE)
                comp_read += len(data_in)
                if not data_in:
                    if fed_into_frame:
                        raise PartcloneStreamError("zstd 串流截斷（最後一個 frame 不完整）")
                    break
            if data_in:
                fed_into_frame = True
            try:
                out = dec.decompress(data_in, max_length=ZSTD_OUT_CHUNK)
            except _zstd.ZstdError as exc:
                raise PartcloneStreamError(f"zstd 解壓失敗：{exc}") from exc
            output_full = len(out) >= ZSTD_OUT_CHUNK
            if out:
                yield out, comp_read
    finally:
        reader.close()


def _iter_uncompressed(
    split_paths: Sequence[Path], *, cancel_event: Optional[threading.Event]
) -> Iterator[tuple[bytes, int]]:
    reader = SplitFileReader(split_paths)
    try:
        pos = 0
        while True:
            _check_cancel(cancel_event)
            piece = reader.read(SEQ_READ_SIZE)
            if not piece:
                break
            pos += len(piece)
            yield piece, pos
    finally:
        reader.close()


def _try_load_seekidx(seekidx_path: Optional[Path], comp: str, comp_total: int) -> tuple[Optional[SeekableIndex], str]:
    if seekidx_path is None or comp not in ("gz", "zst"):
        return None, ""
    try:
        idx = load_seekidx_file(seekidx_path)
    except (OSError, ValueError) as exc:
        return None, f"忽略無效的 seek 索引 {Path(seekidx_path).name}：{exc}"
    want_codec = SEEKIDX_CODEC_GZIP if comp == "gz" else SEEKIDX_CODEC_ZSTD
    if idx.codec != want_codec:
        return None, f"忽略 seek 索引 {Path(seekidx_path).name}：壓縮格式不符"
    if idx.total_compressed != comp_total:
        return None, f"忽略 seek 索引 {Path(seekidx_path).name}：壓縮總大小與分片不符"
    if idx.codec == SEEKIDX_CODEC_ZSTD and _zstd is None:
        return None, "缺少 compression.zstd，無法使用 seek 索引平行解壓"
    return idx, ""


def compute_bhash_from_splits(
    split_paths: Sequence[Path | str],
    compression: str,
    *,
    seekidx_path: Optional[Path | str] = None,
    chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[ProgressCallback] = None,
    part_name: str = "",
    part_index: int = 1,
    part_total: int = 1,
    workers: Optional[int] = None,
) -> BhashComputation:
    """純讀取：循序解壓分片、驗證所有 Partclone CRC32 並回傳 `.rzbhash` 位元組（不寫任何檔案）。"""
    paths = [Path(p) for p in split_paths]
    if not paths:
        raise BhashBuildError("找不到任何映像分片檔案")
    comp = _normalize_compression(compression)
    n_workers = int(workers) if workers else default_worker_count()
    comp_total = sum(os.path.getsize(os.fspath(p)) for p in paths)
    reporter = _ProgressReporter(
        progress_cb, part_name=part_name, part_index=part_index, part_total=part_total, compressed_total=comp_total
    )
    builder = StreamingBhashBuilder(chunk_size=chunk_size)
    _check_cancel(cancel_event)

    note = ""
    idx, note = _try_load_seekidx(Path(seekidx_path) if seekidx_path is not None else None, comp, comp_total)
    seek_reader: Optional[SplitFileReader] = None
    if idx is not None:
        seek_reader = SplitFileReader(paths)
        if seek_reader.size != idx.total_compressed:  # 理論上不會發生（上方已比對）
            seek_reader.close()
            seek_reader, idx = None, None
    try:
        if idx is not None and seek_reader is not None:
            backend = BACKEND_SEEKIDX + ("/" + (get_gzip_decompress_backend_name() if comp == "gz" else "zstd"))
            source = _iter_seekidx_frames(seek_reader, idx, workers=n_workers, cancel_event=cancel_event)
        elif comp == "gz":
            backend = BACKEND_RAPIDGZIP
            source = _iter_rapidgzip(paths, workers=n_workers, cancel_event=cancel_event)
        elif comp == "zst":
            backend = BACKEND_ZSTD_STREAM
            source = _iter_zstd_stream(paths, cancel_event=cancel_event)
        else:
            backend = BACKEND_UNCOMPRESSED
            source = _iter_uncompressed(paths, cancel_event=cancel_event)

        decomp = 0
        reporter.report(0, 0, 0, force=True)
        with contextlib.closing(source):
            for piece, comp_read in source:
                if piece:
                    _check_cancel(cancel_event)
                    builder.feed(piece)
                    decomp += len(piece)
                reporter.report(comp_read, decomp, builder.used_bytes_total)
        _check_cancel(cancel_event)
        blob = builder.finish()
    finally:
        if seek_reader is not None:
            seek_reader.close()

    reporter.report(comp_total, decomp, builder.used_bytes_total, force=True)
    header = builder.header
    assert header is not None
    return BhashComputation(
        blob=blob,
        backend=backend,
        compressed_bytes=comp_total,
        decompressed_bytes=decomp,
        used_bytes=builder.used_bytes_total,
        num_chunks=builder.num_chunks,
        chunk_size=builder.chunk_size,
        block_size=header.block_size,
        totalblock=header.totalblock,
        device_size=header.device_size,
        fs_name=header.fs_str,
        elapsed_sec=reporter.elapsed,
        note=note,
    )


def compute_bhash_from_stream(stream, chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE, read_size: int = SEQ_READ_SIZE) -> bytes:
    """由任何可讀的未壓縮 Partclone 串流計算 `.rzbhash` 位元組（測試／工具用）。"""
    builder = StreamingBhashBuilder(chunk_size=chunk_size)
    while True:
        piece = stream.read(read_size)
        if not piece:
            break
        builder.feed(piece)
    return builder.finish()


# ----------------------------------------------------------------------
# 目錄安全檢查與原子寫入
# ----------------------------------------------------------------------


def check_image_dir_writable(image_dir: Path | str) -> None:
    """映像資料夾必須可寫（.rzbhash 必須與備份分片同目錄，Live USB 差異備份才找得到）。"""
    d = os.fspath(image_dir)
    if not os.path.isdir(d):
        raise FileNotFoundError(f"映像資料夾不存在：{d}")
    read_only_mount = False
    try:
        read_only_mount = bool(os.statvfs(d).f_flag & getattr(os, "ST_RDONLY", 1))
    except OSError:
        read_only_mount = False
    if read_only_mount or not os.access(d, os.W_OK | os.X_OK):
        reason = "所在檔案系統以唯讀方式掛載" if read_only_mount else "目前使用者沒有寫入權限"
        raise PermissionError(
            f"映像資料夾為唯讀（{reason}）：{d}\n"
            ".rzbhash 必須存放在備份資料夾內（與 *-ptcl-img.* 分片同目錄），"
            "SeekZilla Live USB 才能以此完整備份作為差異備份基準。"
            "請先將備份碟重新掛載為可寫入後再試。"
        )


def bhash_output_path(image_dir: Path | str, part_name: str) -> Path:
    """`<image_dir>/Info-bhash-<part>.rzbhash`；拒絕路徑穿越、symlink 與非一般檔案。"""
    try:
        name = validate_safe_basename(
            bhash_index_filename(validate_safe_basename(part_name, "磁區名稱")), ".rzbhash"
        )
    except DiffError as exc:
        raise BhashBuildError(str(exc)) from exc
    target = Path(image_dir) / name
    if os.path.islink(target):
        raise BhashBuildError(f"拒絕覆寫符號連結：{target}")
    if os.path.lexists(target) and not os.path.isfile(target):
        raise BhashBuildError(f"目標已存在且不是一般檔案：{target}")
    try:
        return safe_join(image_dir, name, ".rzbhash")
    except DiffError as exc:
        raise BhashBuildError(str(exc)) from exc


def _fsync_dir(d: str) -> None:
    try:
        fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_bhash_atomic(
    image_dir: Path | str, part_name: str, blob: bytes, *, cancel_event: Optional[threading.Event] = None
) -> Path:
    """原子寫入 `Info-bhash-<part>.rzbhash`（暫存檔 O_EXCL|O_NOFOLLOW → fsync → os.replace → fsync 目錄）。"""
    target = bhash_output_path(image_dir, part_name)
    d = os.fspath(target.parent)
    tmp = os.path.join(d, f".{target.name}.rz-tmp.{os.getpid()}.{next(_TMP_SEQ)}")
    created = False
    replaced = False
    try:
        fd = os.open(tmp, _O_TMP_FLAGS, 0o644)
        created = True
        try:
            mv = memoryview(blob)
            written = 0
            while written < len(mv):
                n = os.write(fd, mv[written:])
                if n <= 0:
                    raise OSError("寫入 .rzbhash 暫存檔失敗（short write）")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
        _check_cancel(cancel_event)
        if os.path.islink(target):
            raise BhashBuildError(f"拒絕覆寫符號連結：{target}")
        os.replace(tmp, os.fspath(target))
        replaced = True
        _fsync_dir(d)
    finally:
        if created and not replaced:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return target


# ----------------------------------------------------------------------
# 高階 API
# ----------------------------------------------------------------------


def build_bhash_from_splits(
    split_paths: Sequence[Path | str],
    compression: str,
    image_dir: Path | str,
    part_name: str,
    *,
    seekidx_path: Optional[Path | str] = None,
    chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[ProgressCallback] = None,
    part_index: int = 1,
    part_total: int = 1,
    workers: Optional[int] = None,
) -> BhashBuildResult:
    """完整流程：先檢查目錄可寫與路徑安全 → 純讀取計算 → 自我驗證 → 原子寫入。"""
    check_image_dir_writable(image_dir)
    bhash_output_path(image_dir, part_name)  # 於大量 I/O 前先拒絕 symlink／路徑穿越
    for p in split_paths:
        try:
            assert_path_within(p, image_dir)
        except DiffError as exc:
            raise BhashBuildError(str(exc)) from exc
    t0 = time.monotonic()
    comp = compute_bhash_from_splits(
        split_paths,
        compression,
        seekidx_path=seekidx_path,
        chunk_size=chunk_size,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        part_name=part_name,
        part_index=part_index,
        part_total=part_total,
        workers=workers,
    )
    try:
        parsed = parse_bhash_bytes(comp.blob)  # 寫出前以瀏覽器自身的完整驗證器自我檢查
    except DiffError as exc:  # pragma: no cover - 自我一致性防護
        raise BhashBuildError(f"產生的 .rzbhash 自我驗證失敗：{exc}") from exc
    _check_cancel(cancel_event)
    target = write_bhash_atomic(image_dir, part_name, comp.blob, cancel_event=cancel_event)
    elapsed = max(time.monotonic() - t0, 1e-6)
    return BhashBuildResult(
        part_name=part_name,
        output_path=target,
        file_size=len(comp.blob),
        file_sha256=parsed.file_sha256,
        backend=comp.backend,
        compressed_bytes=comp.compressed_bytes,
        decompressed_bytes=comp.decompressed_bytes,
        used_bytes=comp.used_bytes,
        num_chunks=comp.num_chunks,
        chunk_size=comp.chunk_size,
        fs_name=comp.fs_name,
        elapsed_sec=elapsed,
        avg_speed_bps=comp.compressed_bytes / elapsed,
        note=comp.note,
    )


def build_bhash_for_partition(
    part,
    *,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[ProgressCallback] = None,
    part_index: int = 1,
    part_total: int = 1,
    chunk_size: int = DEFAULT_BHASH_CHUNK_SIZE,
    workers: Optional[int] = None,
) -> BhashBuildResult:
    """為 metadata.PartitionInfo 補建 `.rzbhash`（成功後更新 part.embedded_bhash_path）。"""
    if getattr(part, "is_diff", False):
        raise PartcloneUnsupportedError("差異磁區本身不能作為差異基準；請於其基準（完整）映像補建 .rzbhash")
    if not getattr(part, "can_build_bhash", False):
        reason = getattr(part, "disabled_reason", "") or "非 Partclone 磁區"
        raise PartcloneUnsupportedError(
            f"磁區 {part.name} 無法建立 .rzbhash（僅支援 Partclone v0002 的 gz / zst / uncomp 完整映像；"
            f"partclone.dd 等原始影像不適用）：{reason}"
        )
    result = build_bhash_from_splits(
        part.split_paths,
        part.compression,
        part.image_dir,
        part.name,
        seekidx_path=part.embedded_seekidx_path,
        chunk_size=chunk_size,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        part_index=part_index,
        part_total=part_total,
        workers=workers,
    )
    part.embedded_bhash_path = result.output_path
    return result


def inspect_existing_bhash(part) -> tuple[bool, str]:
    """(是否為有效的差異基準, 說明)：完整驗證既有 `.rzbhash`，並比對 Partclone 標頭幾何。"""
    try:
        path = bhash_output_path(part.image_dir, part.name)
    except (BhashBuildError, DiffError) as exc:
        return False, str(exc)
    if not path.is_file():
        return False, "尚未建立"
    try:
        idx = load_bhash_file(path)
    except (DiffError, OSError) as exc:
        return False, f"既有 .rzbhash 無效：{exc}"
    header = getattr(part, "header", None)
    if header is not None:
        mism = []
        if idx.block_size != header.block_size:
            mism.append("block_size")
        if idx.totalblock != header.totalblock:
            mism.append("totalblock")
        if idx.device_size != header.device_size:
            mism.append("device_size")
        try:
            if idx.fs_name != normalize_fs_name(header.fs):
                mism.append("fs")
        except BhashBuildError:
            mism.append("fs")
        if mism:
            return False, f"既有 .rzbhash 與映像標頭不符（{', '.join(mism)}）"
    return True, "有效"
