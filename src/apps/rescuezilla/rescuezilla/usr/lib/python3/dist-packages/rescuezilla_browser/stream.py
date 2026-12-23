"""壓縮串流隨機存取抽象層。

目前實作：
- gzip：以 rapidgzip 搭配 SplitFileReader 支援平行解壓與 GZTOOL 索引隨機存取。
- uncompressed：直通 SplitFileReader，不經解壓。

預留擴充介面（RandomAccessStream）供未來支援 zstd / lz4。
"""

from __future__ import annotations

import bisect
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
import os
import struct
import threading
import time
import zlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

from ._zstd_compat import zstd_module as _zstd

import rapidgzip

from .constants import (
    INDEX_CHUNK_SIZE,
    INDEX_PARALLELIZATION,
    INDEX_READ_BUFFER_SIZE,
)
from .native_gzip import get_gzip_decompress_backend_name  # noqa: F401  (對外重新匯出)
from .native_gzip import gzip_decompress_member_exact
from .split_reader import SequentialPrefetchSplitReader, SplitFileReader

# SeekableFrameStream 單次合併 pread 的壓縮資料上限（避免超大 read_at 一次配置過多記憶體）
SEEKIDX_MAX_COALESCED_READ_BYTES = 64 * 1024 * 1024
# 平行解壓執行緒數上限（libdeflate / zlib 皆於 GIL 外執行）
SEEKIDX_MAX_DECOMPRESS_WORKERS = max(1, min(8, os.cpu_count() or 1))


class CancelledError(Exception):
    """使用者取消操作。"""


class UnsupportedCompressionError(Exception):
    """尚未支援的壓縮格式。"""


@dataclass(frozen=True)
class IndexProgress:
    compressed_read: int
    compressed_total: int
    decompressed_read: int
    elapsed_sec: float
    speed_bps: float
    eta_sec: float
    fraction: float


@dataclass(frozen=True)
class IndexBuildResult:
    index_path: Path
    index_size: int
    compressed_bytes: int
    decompressed_bytes: int
    elapsed_sec: float
    avg_speed_bps: float
    chunk_size: int
    parallelization: int


ProgressCallback = Callable[[IndexProgress], None]


class RandomAccessStream(ABC):
    """隨機存取解壓串流介面。"""

    @property
    @abstractmethod
    def compressed_size(self) -> int: ...

    @property
    @abstractmethod
    def has_index(self) -> bool: ...

    @property
    @abstractmethod
    def compression(self) -> str: ...

    @abstractmethod
    def read_at(self, offset: int, size: int) -> bytes:
        """從解壓後的位移 offset 讀取最多 size 位元組。"""

    def source_ranges(self, offset: int, size: int) -> Optional[list[tuple[Path, int, int]]]:
        """read_at(offset, size) 會用到的來源分片範圍 [(路徑, 位移, 長度)]；無法預知時回傳 None。"""
        return None

    @abstractmethod
    def load_index(self, index_path: Path) -> None:
        """載入既有索引以啟用快速隨機存取。"""

    @abstractmethod
    def close(self) -> None:
        """顯式釋放底層執行緒與檔案描述符。"""

    def __enter__(self) -> "RandomAccessStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class RawUncompressedStream(RandomAccessStream):
    """未壓縮分片直通串流。"""

    def __init__(self, split_paths: Sequence[Path | str]) -> None:
        self._reader = SplitFileReader(split_paths)
        self._lock = threading.Lock()
        self._closed = False

    @property
    def compressed_size(self) -> int:
        return self._reader.size

    @property
    def has_index(self) -> bool:
        return True

    @property
    def compression(self) -> str:
        return "uncompressed"

    def read_at(self, offset: int, size: int) -> bytes:
        if size <= 0:
            return b""
        with self._lock:
            if self._closed:
                raise ValueError("串流已關閉")
            self._reader.seek(offset, os.SEEK_SET)
            return self._reader.read(size)

    def source_ranges(self, offset: int, size: int) -> Optional[list[tuple[Path, int, int]]]:
        return self._reader.locate(offset, size)

    def load_index(self, index_path: Path) -> None:
        # 未壓縮串流原生即支援 O(1) 隨機存取
        pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._reader.close()


def build_gzip_index(
    split_paths: Sequence[Path | str],
    index_path: Path,
    *,
    parallelization: int = INDEX_PARALLELIZATION,
    chunk_size: int = INDEX_CHUNK_SIZE,
    read_buffer_size: int = INDEX_READ_BUFFER_SIZE,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> IndexBuildResult:
    """以 rapidgzip 平行掃描 gzip 串流並原子寫入 GZTOOL 索引檔。

    - 使用 readinto(32 MiB) 迴圈吃滿 CPU 與 USB 硬碟頻寬。
    - tell_compressed() 回傳單位為 bit，換算為 byte (// 8) 計算進度。
    - 取消或錯誤時刪除 .tmp 檔，絕不留半成品索引。
    - 完成後以 os.replace 原子替換目標路徑。
    - 結束前顯式 close() RapidgzipFile 避免 C++ 背景執行緒觸發 SIGABRT。
    """
    index_path = Path(index_path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = index_path.with_name(f"{index_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")

    # 大於 32 MiB 時啟用循序預讀緩衝，避免多執行緒交錯 seek 拖慢傳統 USB 硬碟
    total_est = sum(os.path.getsize(os.fspath(p)) for p in split_paths)
    use_prefetch = total_est >= 32 * 1024 * 1024
    reader: SplitFileReader | SequentialPrefetchSplitReader = (
        SequentialPrefetchSplitReader(split_paths) if use_prefetch else SplitFileReader(split_paths)
    )
    total_compressed = reader.size
    rg: Optional[rapidgzip.RapidgzipFile] = None
    start_ts = time.monotonic()
    last_report_ts = 0.0
    decompressed_total = 0

    try:
        rg = rapidgzip.RapidgzipFile(
            reader,
            parallelization=parallelization,
            chunk_size=chunk_size,
        )
        buf = bytearray(read_buffer_size)

        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError("使用者已取消索引建立")

            n = rg.readinto(buf)
            if not n:
                break
            decompressed_total += n

            comp_read = min(rg.tell_compressed() // 8, total_compressed)
            if isinstance(reader, SequentialPrefetchSplitReader):
                reader.advance_consumed(comp_read)

            now = time.monotonic()
            if progress_cb is not None and (now - last_report_ts >= 0.25):
                last_report_ts = now
                elapsed = max(now - start_ts, 1e-6)
                speed = comp_read / elapsed
                frac = (comp_read / total_compressed) if total_compressed > 0 else 1.0
                rem = max(0, total_compressed - comp_read)
                eta = (rem / speed) if speed > 1.0 else -1.0
                progress_cb(
                    IndexProgress(
                        compressed_read=comp_read,
                        compressed_total=total_compressed,
                        decompressed_read=decompressed_total,
                        elapsed_sec=elapsed,
                        speed_bps=speed,
                        eta_sec=eta,
                        fraction=min(1.0, max(0.0, frac)),
                    )
                )

        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("使用者已取消索引建立")

        rg.export_index(os.fspath(tmp_path), rapidgzip.IndexFormat.GZTOOL)
        os.replace(os.fspath(tmp_path), os.fspath(index_path))

        elapsed = max(time.monotonic() - start_ts, 1e-6)
        avg_speed = total_compressed / elapsed
        idx_size = index_path.stat().st_size

        if progress_cb is not None:
            progress_cb(
                IndexProgress(
                    compressed_read=total_compressed,
                    compressed_total=total_compressed,
                    decompressed_read=decompressed_total,
                    elapsed_sec=elapsed,
                    speed_bps=avg_speed,
                    eta_sec=0.0,
                    fraction=1.0,
                )
            )

        return IndexBuildResult(
            index_path=index_path,
            index_size=idx_size,
            compressed_bytes=total_compressed,
            decompressed_bytes=decompressed_total,
            elapsed_sec=elapsed,
            avg_speed_bps=avg_speed,
            chunk_size=chunk_size,
            parallelization=parallelization,
        )
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    finally:
        if rg is not None:
            try:
                rg.close()
            except Exception:
                pass
        reader.close()


class GzipRandomAccessStream(RandomAccessStream):
    """以 rapidgzip 實作的執行緒安全隨機存取 gzip 解壓串流。

    鎖紀律：
    - self._rg_lock 僅保護 RapidgzipFile，與 SplitFileReader._lock 完全分離，
      避免 rapidgzip C++ 工作執行緒回頭呼叫 SplitFileReader 時自我死鎖。
    """

    def __init__(
        self,
        split_paths: Sequence[Path | str],
        *,
        parallelization: int = INDEX_PARALLELIZATION,
        chunk_size: int = INDEX_CHUNK_SIZE,
        index_path: Optional[Path] = None,
    ) -> None:
        self._split_paths = [Path(p) for p in split_paths]
        self._parallelization = parallelization
        self._chunk_size = chunk_size
        self._rg_lock = threading.Lock()
        self._closed = False
        self._has_index = False
        self._cur_pos = 0

        self._reader = SplitFileReader(self._split_paths)
        try:
            self._rg = rapidgzip.RapidgzipFile(
                self._reader,
                parallelization=self._parallelization,
                chunk_size=self._chunk_size,
            )
            if index_path is not None:
                self.load_index(index_path)
        except Exception:
            self.close()
            raise

    @property
    def compressed_size(self) -> int:
        return self._reader.size

    @property
    def has_index(self) -> bool:
        return self._has_index

    @property
    def compression(self) -> str:
        return "gz"

    @property
    def chunk_size(self) -> int:
        return self._chunk_size

    @property
    def parallelization(self) -> int:
        return self._parallelization

    def load_index(self, index_path: Path) -> None:
        with self._rg_lock:
            if self._closed:
                raise ValueError("串流已關閉")
            self._rg.import_index(os.fspath(index_path))
            self._rg.seek(0, os.SEEK_SET)
            self._cur_pos = 0
            self._has_index = True

    def read_at(self, offset: int, size: int) -> bytes:
        if offset < 0:
            raise ValueError(f"無效的讀取位移: {offset}")
        if size <= 0:
            return b""
        with self._rg_lock:
            if self._closed:
                raise ValueError("串流已關閉")
            try:
                if offset != self._cur_pos:
                    self._rg.seek(offset, os.SEEK_SET)
                    self._cur_pos = offset
                chunks: list[bytes] = []
                remaining = size
                while remaining > 0:
                    chunk = self._rg.read(remaining)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    got = len(chunk)
                    remaining -= got
                    self._cur_pos += got
            except Exception:
                self._cur_pos = -1
                raise
            if not chunks:
                return b""
            if len(chunks) == 1:
                return chunks[0]
            return b"".join(chunks)

    def close(self) -> None:
        with self._rg_lock:
            if self._closed:
                return
            self._closed = True
            try:
                if hasattr(self, "_rg") and self._rg is not None:
                    self._rg.close()
            finally:
                if hasattr(self, "_reader") and self._reader is not None:
                    self._reader.close()


SEEKIDX_MAGIC = b"RZSKIDX1"
SEEKIDX_CODEC_GZIP = 1
SEEKIDX_CODEC_ZSTD = 2
_SEEKIDX_HDR = struct.Struct("<8sIIIIQQ")  # 40 bytes
_SEEKIDX_ENT = struct.Struct("<QQ")  # 16 bytes
_SEEKIDX_CRC = struct.Struct("<I")  # 4 bytes


@dataclass(frozen=True)
class SeekableIndex:
    path: Path
    codec: int
    codec_name: str
    frame_size: int
    frame_count: int
    total_compressed: int
    total_uncompressed: int
    comp_offsets: tuple[int, ...]  # length = frame_count + 1
    decomp_offsets: tuple[int, ...]  # length = frame_count + 1


def load_seekidx_file(index_path: Path | str) -> SeekableIndex:
    """唯讀載入並以 CRC32 驗證 Rescuezilla Fork 產生的 Info-seekidx-*.rzidx 檔案。"""
    p = Path(index_path)
    fd = os.open(os.fspath(p), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if st.st_size < _SEEKIDX_HDR.size + _SEEKIDX_ENT.size + _SEEKIDX_CRC.size:
            raise ValueError(f"seekidx 檔案過短：{p}")
        raw = os.pread(fd, st.st_size, 0)
    finally:
        os.close(fd)

    body = raw[:-4]
    stored_crc = _SEEKIDX_CRC.unpack_from(raw, len(raw) - 4)[0]
    calc_crc = zlib.crc32(body) & 0xFFFFFFFF
    if stored_crc != calc_crc:
        raise ValueError(f"seekidx CRC32 不符：{p}")

    magic, ver, codec, frame_size, frame_count, tot_c, tot_u = _SEEKIDX_HDR.unpack_from(body, 0)
    if magic != SEEKIDX_MAGIC or ver != 1:
        raise ValueError(f"不支援的 seekidx 格式：{magic!r} v{ver}")
    if frame_size <= 0:
        raise ValueError(f"無效的 seekidx frame_size：{frame_size}")
    if len(body) != _SEEKIDX_HDR.size + (frame_count + 1) * _SEEKIDX_ENT.size:
        raise ValueError(f"seekidx 長度與 frame_count 不符：{p}")

    comp_offs: list[int] = []
    decomp_offs: list[int] = []
    pos = _SEEKIDX_HDR.size
    for _ in range(frame_count + 1):
        co, uo = _SEEKIDX_ENT.unpack_from(body, pos)
        comp_offs.append(co)
        decomp_offs.append(uo)
        pos += _SEEKIDX_ENT.size

    if comp_offs[0] != 0 or decomp_offs[0] != 0:
        raise ValueError(f"seekidx 起始位移非零：{p}")
    if comp_offs[-1] != tot_c or decomp_offs[-1] != tot_u:
        raise ValueError(f"seekidx 尾端哨兵位移與標頭總長度不符：{p}")
    for i in range(frame_count):
        if comp_offs[i + 1] <= comp_offs[i]:
            raise ValueError(f"seekidx 第 {i} 幀壓縮位移未嚴格遞增：{p}")
        u_span = decomp_offs[i + 1] - decomp_offs[i]
        if u_span < 0:
            raise ValueError(f"seekidx 第 {i} 幀解壓位移遞減：{p}")
        if i < frame_count - 1:
            if u_span != frame_size:
                raise ValueError(
                    f"seekidx 第 {i} 幀解壓大小 ({u_span}) 與 frame_size ({frame_size}) 不符：{p}"
                )
        else:
            if u_span > frame_size or (frame_count > 1 and u_span == 0):
                raise ValueError(f"seekidx 末幀解壓大小異常 ({u_span})：{p}")

    cname = "gz" if codec == SEEKIDX_CODEC_GZIP else ("zst" if codec == SEEKIDX_CODEC_ZSTD else "unknown")
    return SeekableIndex(
        path=p,
        codec=codec,
        codec_name=cname,
        frame_size=frame_size,
        frame_count=frame_count,
        total_compressed=tot_c,
        total_uncompressed=tot_u,
        comp_offsets=tuple(comp_offs),
        decomp_offsets=tuple(decomp_offs),
    )


class SeekableFrameStream(RandomAccessStream):
    """直接利用 Info-seekidx-<part>.rzidx 實現 O(log N) 毫秒級隨機存取（支援 gzip 與 zstd）。

    效能設計：
    - 解壓 frame 快取以「位元組」為上限（cache_max_bytes，由 PartitionSessionManager 傳入），
      未指定時沿用 max_cached_frames × frame_size。
    - read_at() 先找出跨越的所有 frame，將「未命中且壓縮位移連續」的 frame 合併為單次 pread_at，
      再以有上限的 ThreadPoolExecutor 平行解壓（libdeflate / zlib / zstd 皆於 GIL 外執行）。
    - 每個 frame 仍嚴格驗證 gzip/zstd 邊界與解壓長度，絕不無聲截斷。
    """

    def __init__(
        self,
        split_paths: Sequence[Path | str],
        seekidx_path: Path | str,
        *,
        max_cached_frames: int = 16,
        cache_max_bytes: Optional[int] = None,
        max_workers: int = SEEKIDX_MAX_DECOMPRESS_WORKERS,
    ) -> None:
        self._reader = SplitFileReader(split_paths)
        try:
            self._idx = load_seekidx_file(seekidx_path)
            if self._idx.total_compressed != self._reader.size:
                raise ValueError(
                    f"seekidx 壓縮總大小 ({self._idx.total_compressed}) 與分片總大小 ({self._reader.size}) 不符"
                )
            if self._idx.codec not in (SEEKIDX_CODEC_GZIP, SEEKIDX_CODEC_ZSTD):
                raise UnsupportedCompressionError(f"不支援的 seekidx codec: {self._idx.codec}")
            if self._idx.codec == SEEKIDX_CODEC_ZSTD and _zstd is None:
                raise UnsupportedCompressionError("需要 Python 3.14+（compression.zstd）才能解壓 zstd seekable 映像")
        except Exception:
            self._reader.close()
            raise

        self._lock = threading.Lock()
        self._closed = False
        self._max_cached = max(2, int(max_cached_frames))
        frame_sz = max(1, int(self._idx.frame_size))
        if cache_max_bytes is None:
            budget = self._max_cached * frame_sz
        else:
            budget = int(cache_max_bytes)
        # 至少容納 2 個 frame，避免跨 frame 邊界的循序讀取反覆解壓同一 frame
        self._cache_max_bytes = max(2 * frame_sz, budget)
        self._frame_cache: OrderedDict[int, bytes] = OrderedDict()
        self._frame_cache_bytes = 0
        self._max_workers = max(1, int(max_workers))
        self._executor: Optional[ThreadPoolExecutor] = None

    @property
    def compressed_size(self) -> int:
        return self._reader.size

    @property
    def has_index(self) -> bool:
        return True

    @property
    def compression(self) -> str:
        return self._idx.codec_name

    @property
    def cache_max_bytes(self) -> int:
        return self._cache_max_bytes

    @property
    def cached_bytes(self) -> int:
        with self._lock:
            return self._frame_cache_bytes

    @property
    def decompress_backend(self) -> str:
        if self._idx.codec == SEEKIDX_CODEC_GZIP:
            return get_gzip_decompress_backend_name()
        return "zstd"

    # --- frame 快取（位元組上限 LRU） ---

    def _cache_get_locked(self, frame_idx: int) -> Optional[bytes]:
        cached = self._frame_cache.get(frame_idx)
        if cached is not None:
            self._frame_cache.move_to_end(frame_idx)
        return cached

    def _cache_put_locked(self, frame_idx: int, data: bytes) -> None:
        old = self._frame_cache.pop(frame_idx, None)
        if old is not None:
            self._frame_cache_bytes -= len(old)
        self._frame_cache[frame_idx] = data
        self._frame_cache_bytes += len(data)
        while self._frame_cache_bytes > self._cache_max_bytes and len(self._frame_cache) > 1:
            _, evicted = self._frame_cache.popitem(last=False)
            self._frame_cache_bytes -= len(evicted)

    # --- 解壓 ---

    def _decompress_frame(self, frame_idx: int, buf: bytes, start: int, length: int) -> bytes:
        """嚴格解壓 buf[start:start+length] 內的單一 frame（任何邊界或長度異常皆拋出 OSError）。"""
        expected_decomp_len = (
            self._idx.decomp_offsets[frame_idx + 1] - self._idx.decomp_offsets[frame_idx]
        )
        if self._idx.codec == SEEKIDX_CODEC_GZIP:
            return gzip_decompress_member_exact(
                buf,
                expected_decomp_len,
                start=start,
                length=length,
                label=f"Seekable gzip frame {frame_idx}",
            )
        if _zstd is None:
            raise UnsupportedCompressionError("缺少 compression.zstd 模組")
        zd = _zstd.ZstdDecompressor()
        # 解壓炸彈防護：輸出上限 expected + 1 byte（多 1 byte 以精確偵測「實際比預期長」），
        # 惡意／毀損 frame 絕不會配置超過此大小；未達 eof（尚有未輸出資料）即判定失敗。
        decomp = zd.decompress(memoryview(buf)[start : start + length], max_length=expected_decomp_len + 1)
        if not zd.eof or zd.unused_data:
            raise OSError(
                f"Seekable zstd frame {frame_idx} 邊界異常（eof={zd.eof}, unused={len(zd.unused_data)}）"
            )
        if len(decomp) != expected_decomp_len:
            raise OSError(
                f"Seekable frame {frame_idx} 解壓長度不符：索引預期 {expected_decomp_len} bytes，實際 {len(decomp)} bytes"
            )
        return decomp

    def _get_executor(self) -> Optional[ThreadPoolExecutor]:
        if self._max_workers <= 1:
            return None
        with self._lock:
            if self._closed:
                raise ValueError("串流已關閉")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers,
                    thread_name_prefix="rz-seekidx-decomp",
                )
            return self._executor

    def _read_compressed_run(self, first: int, last: int) -> bytes:
        """單次 pread_at 讀取 frame [first, last] 的連續壓縮資料並驗證長度。"""
        c_start = self._idx.comp_offsets[first]
        c_end = self._idx.comp_offsets[last + 1]
        expected = c_end - c_start
        data = self._reader.pread_at(c_start, expected)
        if len(data) != expected:
            # 找出第一個被截斷的 frame，提供精確錯誤位置
            bad = first
            for f in range(first, last + 1):
                if self._idx.comp_offsets[f + 1] - c_start > len(data):
                    bad = f
                    break
            f_exp = self._idx.comp_offsets[bad + 1] - self._idx.comp_offsets[bad]
            f_got = max(0, len(data) - (self._idx.comp_offsets[bad] - c_start))
            raise OSError(
                f"Seekable frame {bad} 壓縮資料讀取截斷：預期 {f_exp} bytes，實際 {f_got} bytes"
            )
        return data

    def _plan_runs(self, missing: list[int]) -> list[tuple[int, int]]:
        """將已排序的未命中 frame 合併為壓縮位移連續、且單次不超過上限的區段。"""
        runs: list[tuple[int, int]] = []
        comp_offs = self._idx.comp_offsets
        for f in missing:
            if runs:
                r_first, r_last = runs[-1]
                if (
                    f == r_last + 1
                    and comp_offs[f + 1] - comp_offs[r_first] <= SEEKIDX_MAX_COALESCED_READ_BYTES
                ):
                    runs[-1] = (r_first, f)
                    continue
            runs.append((f, f))
        return runs

    def _load_frames(self, frame_indices: list[int]) -> dict[int, bytes]:
        """取得多個 frame 的解壓資料（快取命中直接回傳，未命中合併讀取＋平行解壓）。"""
        result: dict[int, bytes] = {}
        missing: list[int] = []
        with self._lock:
            if self._closed:
                raise ValueError("串流已關閉")
            for f in frame_indices:
                cached = self._cache_get_locked(f)
                if cached is not None:
                    result[f] = cached
                else:
                    missing.append(f)
        if not missing:
            return result

        comp_offs = self._idx.comp_offsets
        jobs: list[tuple[int, bytes, int, int]] = []
        for r_first, r_last in self._plan_runs(missing):
            buf = self._read_compressed_run(r_first, r_last)
            base = comp_offs[r_first]
            for f in range(r_first, r_last + 1):
                jobs.append((f, buf, comp_offs[f] - base, comp_offs[f + 1] - comp_offs[f]))

        executor = self._get_executor() if len(jobs) > 1 else None
        decoded: dict[int, bytes] = {}
        if executor is None:
            for f, buf, start, length in jobs:
                decoded[f] = self._decompress_frame(f, buf, start, length)
        else:
            futures: list[tuple[int, Future[bytes]]] = []
            try:
                for f, buf, start, length in jobs:
                    futures.append((f, executor.submit(self._decompress_frame, f, buf, start, length)))
            except RuntimeError as exc:
                # 執行器已於 close() 關閉
                for _f, fut in futures:
                    fut.cancel()
                raise ValueError("串流已關閉") from exc
            first_exc: Optional[BaseException] = None
            for f, fut in futures:
                try:
                    decoded[f] = fut.result()
                except BaseException as exc:  # 等待所有工作結束後再拋出第一個錯誤
                    if first_exc is None:
                        first_exc = exc
            if first_exc is not None:
                raise first_exc

        with self._lock:
            if not self._closed:
                for f in missing:
                    self._cache_put_locked(f, decoded[f])
        result.update(decoded)
        return result

    def _get_frame(self, frame_idx: int) -> bytes:
        return self._load_frames([frame_idx])[frame_idx]

    def read_at(self, offset: int, size: int) -> bytes:
        if offset < 0:
            raise ValueError(f"無效的讀取位移: {offset}")
        if size <= 0 or offset >= self._idx.total_uncompressed or self._idx.frame_count == 0:
            return b""

        end = min(offset + size, self._idx.total_uncompressed)
        decomp_offs = self._idx.decomp_offsets
        frame_count = self._idx.frame_count
        first_f = bisect.bisect_right(decomp_offs, offset, 0, frame_count) - 1
        last_f = bisect.bisect_right(decomp_offs, end - 1, 0, frame_count) - 1
        if first_f < 0 or first_f >= frame_count:
            return b""
        last_f = max(first_f, min(last_f, frame_count - 1))

        # 以批次處理跨越的 frame（每批壓縮資料不超過合併讀取上限），限制單次 read_at 的峰值記憶體
        comp_offs = self._idx.comp_offsets
        chunks: list[bytes] = []
        cur = offset
        batch_start = first_f
        while batch_start <= last_f and cur < end:
            batch_end = batch_start
            while (
                batch_end < last_f
                and comp_offs[batch_end + 2] - comp_offs[batch_start] <= SEEKIDX_MAX_COALESCED_READ_BYTES
            ):
                batch_end += 1
            frames = self._load_frames(list(range(batch_start, batch_end + 1)))
            for f_idx in range(batch_start, batch_end + 1):
                if cur >= end:
                    break
                f_data = frames[f_idx]
                in_off = cur - decomp_offs[f_idx]
                take = min(len(f_data) - in_off, end - cur)
                if take <= 0:
                    cur = end
                    break
                if in_off == 0 and take == len(f_data):
                    chunks.append(f_data)
                else:
                    chunks.append(f_data[in_off : in_off + take])
                cur += take
            batch_start = batch_end + 1

        if not chunks:
            return b""
        if len(chunks) == 1:
            return chunks[0]
        return b"".join(chunks)

    def source_ranges(self, offset: int, size: int) -> Optional[list[tuple[Path, int, int]]]:
        idx = self._idx
        if offset < 0 or size <= 0 or offset >= idx.total_uncompressed or idx.frame_count == 0:
            return []
        end = min(offset + size, idx.total_uncompressed)
        first = max(0, bisect.bisect_right(idx.decomp_offsets, offset, 0, idx.frame_count) - 1)
        last = max(first, bisect.bisect_right(idx.decomp_offsets, end - 1, 0, idx.frame_count) - 1)
        c_start = idx.comp_offsets[first]
        return self._reader.locate(c_start, idx.comp_offsets[last + 1] - c_start)

    def load_index(self, index_path: Path) -> None:
        pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._frame_cache.clear()
            self._frame_cache_bytes = 0
            executor = self._executor
            self._executor = None
        try:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
        finally:
            self._reader.close()


def open_compression_stream(
    split_paths: Sequence[Path | str],
    compression: str,
    *,
    index_path: Optional[Path] = None,
    embedded_seekidx_path: Optional[Path] = None,
    parallelization: int = INDEX_PARALLELIZATION,
    chunk_size: int = INDEX_CHUNK_SIZE,
    frame_cache_max_bytes: Optional[int] = None,
) -> RandomAccessStream:
    """依壓縮格式開啟對應的隨機存取串流（若映像自帶 .rzidx 優先啟用 O(log N) 秒開）。

    frame_cache_max_bytes：SeekableFrameStream 解壓 frame 快取的位元組上限（None 表示使用預設 frame 數）。
    """
    if embedded_seekidx_path is not None:
        return SeekableFrameStream(
            split_paths,
            embedded_seekidx_path,
            cache_max_bytes=frame_cache_max_bytes,
        )
    comp = compression.strip().lower()
    if comp == "gz":
        return GzipRandomAccessStream(
            split_paths,
            parallelization=parallelization,
            chunk_size=chunk_size,
            index_path=index_path,
        )
    if comp in ("uncompressed", "raw", "none", ""):
        return RawUncompressedStream(split_paths)
    raise UnsupportedCompressionError(f"尚未支援的壓縮格式：{compression}")
