"""分片檔案唯讀虛擬串流（SplitFileReader）。

設計要點：
- 嚴格只使用 os.O_RDONLY 開啟分片檔案，絕不以任何寫入模式開啟。
- 正確排序 GNU split 字母後綴（.aa..yz, .zaaa..zyzz, .zzaaaa..）與數字後綴（.00..89, .9000..）。
- read(n) 跨分片迴圈補滿 n bytes 直到 EOF。
- 嚴禁實作 fileno()（避免 rapidgzip 試圖直接對單一 fd 進行 pread），也不包裝 io.BufferedReader。
- 擁有獨立的內部鎖，絕不與 RapidgzipFile 共用同一把鎖。
"""

from __future__ import annotations

import bisect
import errno
import io
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Iterable, Sequence

_O_RDONLY_FLAGS = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)


def split_suffix_sort_key(suffix: str) -> tuple:
    """回傳相容 GNU split 自動延伸字母／數字後綴的排序鍵。

    GNU split 預設字母後綴：
      aa..yz (長度 2) -> zaaa..zyzz (長度 4) -> zzaaaa.. (長度 6)
    固定寬度字母後綴（如 aaa..zzz）與自動延伸皆適用 (len(s), s)。
    數字後綴：
      00..89 -> 9000..9899，或 0, 1, ..., 10，皆適用 int(s)。
    """
    s = suffix.lstrip(".")
    if s.isdigit():
        return (0, int(s), len(s), s)
    if s.isascii() and s.isalpha():
        return (1, len(s), s)
    return (2, len(s), s)


def extract_split_suffix(path: Path | str) -> str:
    """由分片路徑擷取最後一個點之後的後綴。"""
    name = os.path.basename(str(path))
    idx = name.rfind(".")
    if idx < 0:
        return ""
    return name[idx + 1 :]


def sort_split_paths(paths: Iterable[Path | str]) -> list[Path]:
    """依分片後綴排序路徑清單。"""
    path_list = [Path(p) for p in paths]
    return sorted(path_list, key=lambda p: split_suffix_sort_key(extract_split_suffix(p)))


class SplitFileReader:
    """將多個連續分片串接為單一可隨機存取的唯讀 file-like 物件。

    刻意不繼承 io.IOBase 且不定義 fileno()，使 rapidgzip 走 Python file-object 路徑。
    """

    def __init__(self, paths: Sequence[Path | str], *, max_open_fds: int = 128) -> None:
        if not paths:
            raise ValueError("分片清單不可為空")
        self._paths: list[Path] = [Path(p) for p in paths]
        self._max_open_fds = max(4, int(max_open_fds))
        self._lock = threading.Lock()
        self._closed = False
        self._pos = 0

        # 累計位移：_offsets[i] 為第 i 個分片的起始位元組，長度為 len(paths) + 1
        self._sizes: list[int] = []
        self._offsets: list[int] = [0]
        self._fds: OrderedDict[int, int] = OrderedDict()

        total = 0
        try:
            for idx, p in enumerate(self._paths):
                if idx < self._max_open_fds:
                    fd = os.open(os.fspath(p), _O_RDONLY_FLAGS)
                    st = os.fstat(fd)
                    self._fds[idx] = fd
                else:
                    st = os.stat(os.fspath(p))
                if st.st_size < 0:
                    raise OSError(errno.EINVAL, f"無效的分片大小: {p}")
                self._sizes.append(st.st_size)
                total += st.st_size
                self._offsets.append(total)
        except Exception:
            self.close()
            raise

        self._total_size = total

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(self._paths)

    @property
    def size(self) -> int:
        return self._total_size

    @property
    def closed(self) -> bool:
        return self._closed

    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("I/O operation on closed SplitFileReader")

    def _get_fd_locked(self, part_idx: int) -> int:
        fd = self._fds.get(part_idx)
        if fd is not None:
            self._fds.move_to_end(part_idx)
            return fd
        if len(self._fds) >= self._max_open_fds:
            _, old_fd = self._fds.popitem(last=False)
            os.close(old_fd)
        fd = os.open(os.fspath(self._paths[part_idx]), _O_RDONLY_FLAGS)
        self._fds[part_idx] = fd
        return fd

    def _pread_exact_locked(self, part_idx: int, part_offset: int, length: int) -> bytes:
        fd = self._get_fd_locked(part_idx)
        if length <= 0:
            return b""
        chunk = os.pread(fd, length, part_offset)
        if len(chunk) == length or not chunk:
            return chunk
        parts = [chunk]
        got = len(chunk)
        while got < length:
            more = os.pread(fd, length - got, part_offset + got)
            if not more:
                break
            parts.append(more)
            got += len(more)
        return b"".join(parts)

    def pread_at(self, offset: int, size: int) -> bytes:
        """從指定絕對位移讀取最多 size 位元組（不改變內部 _pos）。"""
        if offset < 0:
            raise OSError(errno.EINVAL, "位移不可小於 0")
        with self._lock:
            self._check_open()
            if offset >= self._total_size or size <= 0:
                return b""
            want = min(int(size), self._total_size - offset)
            return self._read_range_locked(offset, want)

    def locate(self, offset: int, size: int) -> list[tuple[Path, int, int]]:
        """將串接後的範圍換算為各分片內的 [(路徑, 分片內位移, 長度)]（不讀取任何資料）。"""
        out: list[tuple[Path, int, int]] = []
        pos = max(0, offset)
        end = min(offset + size, self._total_size)
        while pos < end:
            idx = bisect.bisect_right(self._offsets, pos) - 1
            take = min(end, self._offsets[idx + 1]) - pos
            out.append((self._paths[idx], pos - self._offsets[idx], take))
            pos += take
        return out

    def _read_range_locked(self, start_pos: int, want: int) -> bytes:
        chunks: list[bytes] = []
        collected = 0
        pos = start_pos

        while collected < want and pos < self._total_size:
            # bisect_right(_offsets, pos) - 1 找到包含 pos 的分片索引
            part_idx = bisect.bisect_right(self._offsets, pos) - 1
            # 跳過可能存在的 0-byte 分片
            while part_idx < len(self._sizes) and self._sizes[part_idx] == 0:
                part_idx += 1
            if part_idx >= len(self._sizes):
                break

            part_start = self._offsets[part_idx]
            part_offset = pos - part_start
            avail_in_part = self._sizes[part_idx] - part_offset
            to_read = min(want - collected, avail_in_part)

            data = self._pread_exact_locked(part_idx, part_offset, to_read)
            if not data:
                break
            chunks.append(data)
            got = len(data)
            collected += got
            pos += got
            if got < to_read:
                # 檔案意外提早 EOF
                break

        if not chunks:
            return b""
        if len(chunks) == 1:
            return chunks[0]
        return b"".join(chunks)

    def read(self, size: int | None = -1) -> bytes:
        """從目前位移讀取最多 size 位元組；跨分片時迴圈補滿直到 EOF。"""
        with self._lock:
            self._check_open()
            if self._pos >= self._total_size:
                return b""
            remaining_in_stream = self._total_size - self._pos
            if size is None or size < 0:
                want = remaining_in_stream
            else:
                want = min(int(size), remaining_in_stream)
            if want <= 0:
                return b""

            data = self._read_range_locked(self._pos, want)
            self._pos += len(data)
            return data

    def readinto(self, buffer: bytearray | memoryview) -> int:
        mv = memoryview(buffer).cast("B")
        data = self.read(len(mv))
        n = len(data)
        mv[:n] = data
        return n

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        with self._lock:
            self._check_open()
            if whence == os.SEEK_SET:
                new_pos = offset
            elif whence == os.SEEK_CUR:
                new_pos = self._pos + offset
            elif whence == os.SEEK_END:
                new_pos = self._total_size + offset
            else:
                raise ValueError(f"無效的 whence 值: {whence}")
            if new_pos < 0:
                raise OSError(errno.EINVAL, "seek 位移不可小於 0")
            self._pos = new_pos
            return self._pos

    def tell(self) -> int:
        with self._lock:
            self._check_open()
            return self._pos

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def write(self, _data: bytes | bytearray | memoryview) -> int:
        # rapidgzip 的 _isFileObject 會檢查是否具備 write 屬性，
        # 但 SplitFileReader 嚴格唯讀，呼叫時必拋 UnsupportedOperation。
        raise io.UnsupportedOperation("SplitFileReader 為嚴格唯讀串流")

    def flush(self) -> None:
        pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for fd in self._fds.values():
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._fds.clear()

    def __enter__(self) -> "SplitFileReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class SequentialPrefetchSplitReader:
    """專為平行建索引設計的循序預讀包裝器（消除傳統硬碟多執行緒磁頭抖動）。

    問題實測證實：
    rapidgzip 16 執行緒掃描時會以 128 KiB 交錯讀取 16 個相距 16 MiB 的區塊，
    導致 USB 傳統硬碟（ROTA=1）吞吐從 ~170–214 MB/s 暴跌至 ~60 MB/s。

    解方：
    單一背景執行緒以連續大區塊（預設 8 MiB）純循序讀取分片並放入有上限的
    記憶體滑動視窗（預設 512 MiB）；rapidgzip 16 執行緒直接從記憶體高速取用，
    硬碟全程維持 100% 純循序讀取，無任何跨區 seek。
    """

    def __init__(
        self,
        paths: Sequence[Path | str],
        *,
        block_size: int = 8 * 1024 * 1024,
        window_blocks: int = 64,  # 64 * 8 MiB = 512 MiB
        horizon_blocks: int = 48,  # 384 MiB（涵蓋 16 執行緒 × 16 MiB + 餘裕）
    ) -> None:
        self._base = SplitFileReader(paths)
        self._total_size = self._base.size
        self._block_size = max(1024 * 1024, int(block_size))
        self._window_blocks = max(8, int(window_blocks))
        self._horizon_blocks = max(4, min(int(horizon_blocks), self._window_blocks))
        self._total_blocks = (self._total_size + self._block_size - 1) // self._block_size

        self._pos = 0
        self._pos_lock = threading.Lock()
        self._cond = threading.Condition()
        self._blocks: OrderedDict[int, bytes] = OrderedDict()
        self._next_fetch_blk = 0
        self._consumed_blk = 0
        self._closed = False
        self._eof = self._total_blocks == 0
        self._error: BaseException | None = None

        self._producer = threading.Thread(
            target=self._prefetch_loop,
            name="split-seq-prefetch",
            daemon=True,
        )
        self._producer.start()

    @property
    def size(self) -> int:
        return self._total_size

    @property
    def closed(self) -> bool:
        return self._closed

    def advance_consumed(self, byte_offset: int) -> None:
        """由建索引主迴圈回報已完成解壓的壓縮位移，釋放舊視窗記憶體並讓預讀繼續前進。"""
        # 保留 24 MiB 安全緩衝避免剛讀完的邊界仍被工作執行緒重讀
        safe_off = max(0, byte_offset - 3 * self._block_size)
        new_consumed = safe_off // self._block_size
        with self._cond:
            if new_consumed > self._consumed_blk:
                self._consumed_blk = new_consumed
                stale = [k for k in self._blocks if k < self._consumed_blk]
                for k in stale:
                    del self._blocks[k]
                self._cond.notify_all()

    def _prefetch_loop(self) -> None:
        try:
            while True:
                with self._cond:
                    while (
                        not self._closed
                        and self._next_fetch_blk < self._total_blocks
                        and (
                            len(self._blocks) >= self._window_blocks
                            or self._next_fetch_blk >= self._consumed_blk + self._window_blocks
                        )
                    ):
                        self._cond.wait(timeout=0.2)

                    if self._closed:
                        return
                    if self._next_fetch_blk >= self._total_blocks:
                        self._eof = True
                        self._cond.notify_all()
                        return
                    blk = self._next_fetch_blk

                off = blk * self._block_size
                want = min(self._block_size, self._total_size - off)
                data = self._base.pread_at(off, want)

                with self._cond:
                    if self._closed:
                        return
                    self._blocks[blk] = data
                    self._next_fetch_blk = blk + 1
                    if self._next_fetch_blk >= self._total_blocks:
                        self._eof = True
                    # 若舊區塊已低於 consumed_blk 立即回收
                    while len(self._blocks) > self._window_blocks:
                        oldest_k = next(iter(self._blocks))
                        if oldest_k < self._consumed_blk:
                            del self._blocks[oldest_k]
                        else:
                            break
                    self._cond.notify_all()
        except BaseException as exc:
            with self._cond:
                self._error = exc
                self._cond.notify_all()

    def _get_block(self, blk: int) -> bytes:
        with self._cond:
            data = self._blocks.get(blk)
            if data is not None:
                return data
            # 若請求落在循序預讀前沿內，等待單一循序執行緒讀到該區塊（零隨機 seek！）
            if (
                not self._closed
                and not self._eof
                and self._error is None
                and self._next_fetch_blk <= blk < self._next_fetch_blk + self._horizon_blocks
            ):
                # 若視窗剛好滿了但需要前面某個 blk，確保 consumed_blk 不阻擋前進
                while (
                    not self._closed
                    and self._error is None
                    and blk not in self._blocks
                    and not self._eof
                ):
                    if (
                        len(self._blocks) >= self._window_blocks
                        and self._next_fetch_blk <= blk
                    ):
                        # 視窗已滿且消費者確實往後移動，淘汰最舊區塊讓預讀推進
                        self._blocks.popitem(last=False)
                        if self._consumed_blk < self._next_fetch_blk - self._window_blocks + 1:
                            self._consumed_blk = max(
                                self._consumed_blk,
                                self._next_fetch_blk - self._window_blocks + 1,
                            )
                        self._cond.notify_all()
                    self._cond.wait(timeout=0.1)
                if blk in self._blocks:
                    return self._blocks[blk]
                if self._error is not None:
                    raise self._error

        # 落在視窗之外（例如 rapidgzip 初始化時探測檔案尾端或罕見往回 seek）：直接走 pread_at
        off = blk * self._block_size
        want = min(self._block_size, self._total_size - off)
        return self._base.pread_at(off, want)

    def read(self, size: int | None = -1) -> bytes:
        with self._pos_lock:
            if self._closed:
                raise ValueError("I/O operation on closed SequentialPrefetchSplitReader")
            if self._pos >= self._total_size:
                return b""
            remaining = self._total_size - self._pos
            want = remaining if (size is None or size < 0) else min(int(size), remaining)
            if want <= 0:
                return b""
            start_pos = self._pos
            self._pos += want

        # 在不持有 _pos_lock 的情況下讀取區塊資料（但 rapidgzip 的 seek+read 透過自身鎖序列化）
        bs = self._block_size
        cur = start_pos
        end = start_pos + want
        chunks: list[bytes] = []
        while cur < end:
            blk = cur // bs
            in_off = cur - blk * bs
            take = min(bs - in_off, end - cur)
            bdata = self._get_block(blk)
            if not bdata or in_off >= len(bdata):
                break
            seg = bdata[in_off : in_off + take]
            chunks.append(seg)
            cur += len(seg)
            if len(seg) < take:
                break

        if not chunks:
            return b""
        if len(chunks) == 1:
            return chunks[0]
        return b"".join(chunks)

    def readinto(self, buffer: bytearray | memoryview) -> int:
        mv = memoryview(buffer).cast("B")
        data = self.read(len(mv))
        n = len(data)
        mv[:n] = data
        return n

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        with self._pos_lock:
            if self._closed:
                raise ValueError("I/O operation on closed SequentialPrefetchSplitReader")
            if whence == os.SEEK_SET:
                new_pos = offset
            elif whence == os.SEEK_CUR:
                new_pos = self._pos + offset
            elif whence == os.SEEK_END:
                new_pos = self._total_size + offset
            else:
                raise ValueError(f"無效的 whence 值: {whence}")
            if new_pos < 0:
                raise OSError(errno.EINVAL, "seek 位移不可小於 0")
            self._pos = new_pos
            return self._pos

    def tell(self) -> int:
        with self._pos_lock:
            if self._closed:
                raise ValueError("I/O operation on closed SequentialPrefetchSplitReader")
            return self._pos

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def write(self, _data: bytes | bytearray | memoryview) -> int:
        raise io.UnsupportedOperation("SequentialPrefetchSplitReader 為嚴格唯讀串流")

    def flush(self) -> None:
        pass

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._blocks.clear()
            self._cond.notify_all()
        if self._producer.is_alive():
            self._producer.join(timeout=5.0)
        self._base.close()

    def __enter__(self) -> "SequentialPrefetchSplitReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

