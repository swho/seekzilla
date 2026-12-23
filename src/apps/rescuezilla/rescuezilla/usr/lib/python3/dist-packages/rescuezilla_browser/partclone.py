"""Partclone v0002 映像解析、O(1) 邏輯區塊對映與記憶體 LRU 虛擬磁區裝置。

實證細節：
- Partclone v0002 little-endian 結構，動態尊重 feature_size（標準 18B -> 檔頭總長 110B）。
- CSM_CRC32 (0x20) 為省略最終位元反轉的 IEEE CRC32：(~zlib.crc32(data)) & 0xFFFFFFFF；
  reseed_checksum == 0 時以 (~prev) & 0xFFFFFFFF 續算。
- superBlockUsedBlocks 在 NTFS 上可能為 0，嚴禁使用；一律以 popcount(bitmap) 為準。
- 支援 BM_BIT (0x01, LSB-first) 與 BM_BYTE (0x08)。
- 超出 totalblock * block_size 的尾端與 512B 對齊補位一律回傳全零。
"""

from __future__ import annotations

import os
import struct
import threading
import zlib
from array import array
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from .constants import DEFAULT_CACHE_MAX_BYTES
from .stream import RandomAccessStream

PARTCLONE_MAGIC = b"partclone-image\x00"
PARTCLONE_VERSION_V2 = b"0002"
PARTCLONE_ENDIANESS = 0xC0DE

CSM_NONE = 0x00
CSM_CRC32 = 0x20

BM_NONE = 0x00
BM_BIT = 0x01
BM_BYTE = 0x08

_HEAD_V2_FMT = "<16s14s4sH"  # 36 bytes
_FS_INFO_V2_FMT = "<16sQQQQI"  # 52 bytes
_OPT_V2_BASE_FMT = "<IHHHHIBB"  # 18 bytes
_HEAD_V2_SIZE = struct.calcsize(_HEAD_V2_FMT)
_FS_INFO_V2_SIZE = struct.calcsize(_FS_INFO_V2_FMT)
_OPT_V2_BASE_SIZE = struct.calcsize(_OPT_V2_BASE_FMT)
_FIXED_PREFIX_SIZE = _HEAD_V2_SIZE + _FS_INFO_V2_SIZE  # 88 bytes


class PartcloneError(Exception):
    """Partclone 格式或讀取錯誤。"""


class NotPartcloneError(PartcloneError):
    """非 Partclone 映像檔（例如 dd-ptcl-img 原始影像）。"""


class ChecksumMismatchError(PartcloneError):
    """Partclone CRC32 校驗失敗。"""


def partclone_crc32(data: bytes | bytearray | memoryview, prev_crc: Optional[int] = None) -> int:
    """計算 Partclone CSM_CRC32（省略最終位元反轉的 IEEE CRC32）。"""
    if prev_crc is None:
        return (~zlib.crc32(data)) & 0xFFFFFFFF
    return (~zlib.crc32(data, (~prev_crc) & 0xFFFFFFFF)) & 0xFFFFFFFF


@dataclass(frozen=True)
class PartcloneHeader:
    ptc_version: str
    image_version_str: str
    endianess: int
    fs: str
    device_size: int
    totalblock: int
    superblock_used_blocks: int  # 僅供資訊參考，不可用於對映
    used_bitmap: int
    block_size: int
    feature_size: int
    image_version: int
    cpu_bits: int
    checksum_mode: int
    checksum_size: int
    blocks_per_checksum: int
    reseed_checksum: int
    bitmap_mode: int
    header_crc: Optional[int]
    header_total_size: int  # bitmap 起始位移（標準為 110）

    @property
    def checksum_enabled(self) -> bool:
        return self.checksum_mode != CSM_NONE and self.checksum_size > 0

    @property
    def bitmap_bytes(self) -> int:
        if self.bitmap_mode == BM_BIT:
            return (self.totalblock + 7) // 8
        if self.bitmap_mode == BM_BYTE:
            return self.totalblock
        if self.bitmap_mode == BM_NONE:
            return 0
        raise PartcloneError(f"不支援的 bitmap_mode: 0x{self.bitmap_mode:02x}")

    @property
    def bitmap_crc_offset(self) -> int:
        return self.header_total_size + self.bitmap_bytes

    @property
    def data_start(self) -> int:
        extra = self.checksum_size if (self.checksum_enabled and self.bitmap_bytes > 0) else 0
        return self.header_total_size + self.bitmap_bytes + extra


def parse_partclone_header_bytes(raw: bytes, *, verify_crc: bool = True) -> PartcloneHeader:
    """由已解壓的前導位元組解析 Partclone v0002 標頭。"""
    if len(raw) < 16:
        raise NotPartcloneError("資料長度不足 16 位元組，無法辨識 Partclone 標頭")
    if raw[:16] != PARTCLONE_MAGIC:
        raise NotPartcloneError("非 Partclone 映像檔（無 partclone-image 檔頭）")
    if len(raw) < _FIXED_PREFIX_SIZE + _OPT_V2_BASE_SIZE:
        raise PartcloneError("Partclone v0002 標頭不完整")

    _, ptc_ver_b, ver_b, endianess = struct.unpack_from(_HEAD_V2_FMT, raw, 0)
    if ver_b != PARTCLONE_VERSION_V2:
        raise PartcloneError(f"不支援的 Partclone 映像版本: {ver_b!r}（僅支援 0002）")
    if endianess != PARTCLONE_ENDIANESS:
        raise PartcloneError(f"不支援的位元組序標記: 0x{endianess:04x}")

    fs_b, device_size, totalblock, sb_used, used_bitmap, block_size = struct.unpack_from(
        _FS_INFO_V2_FMT, raw, _HEAD_V2_SIZE
    )
    if block_size <= 0:
        raise PartcloneError(f"無效的 block_size: {block_size}")

    (
        feature_size,
        image_version,
        cpu_bits,
        checksum_mode,
        checksum_size,
        blocks_per_checksum,
        reseed_checksum,
        bitmap_mode,
    ) = struct.unpack_from(_OPT_V2_BASE_FMT, raw, _FIXED_PREFIX_SIZE)

    if feature_size < _OPT_V2_BASE_SIZE:
        raise PartcloneError(f"無效的 feature_size: {feature_size}")

    header_body_size = _FIXED_PREFIX_SIZE + feature_size
    has_hdr_crc = checksum_mode != CSM_NONE and checksum_size > 0
    header_total_size = header_body_size + (checksum_size if has_hdr_crc else 0)
    if len(raw) < header_total_size:
        raise PartcloneError(
            f"標頭資料不足：需要 {header_total_size} 位元組，僅取得 {len(raw)} 位元組"
        )

    header_crc: Optional[int] = None
    if has_hdr_crc:
        if checksum_mode == CSM_CRC32 and checksum_size == 4:
            header_crc = struct.unpack_from("<I", raw, header_body_size)[0]
            if verify_crc:
                expected = partclone_crc32(raw[:header_body_size])
                if header_crc != expected:
                    raise ChecksumMismatchError(
                        f"Partclone 標頭 CRC32 不符：預期 0x{expected:08x}，實際 0x{header_crc:08x}"
                    )

    if bitmap_mode not in (BM_BIT, BM_BYTE, BM_NONE):
        raise PartcloneError(f"不支援的 bitmap_mode: 0x{bitmap_mode:02x}")

    return PartcloneHeader(
        ptc_version=ptc_ver_b.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip(),
        image_version_str=ver_b.decode("ascii", errors="replace"),
        endianess=endianess,
        fs=fs_b.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip(),
        device_size=device_size,
        totalblock=totalblock,
        superblock_used_blocks=sb_used,
        used_bitmap=used_bitmap,
        block_size=block_size,
        feature_size=feature_size,
        image_version=image_version,
        cpu_bits=cpu_bits,
        checksum_mode=checksum_mode,
        checksum_size=checksum_size,
        blocks_per_checksum=blocks_per_checksum,
        reseed_checksum=reseed_checksum,
        bitmap_mode=bitmap_mode,
        header_crc=header_crc,
        header_total_size=header_total_size,
    )


def _read_splits_prefix(split_paths: Sequence[Path | str], limit: int) -> bytes:
    """跨分片唯讀讀取前 limit bytes（避免首分片過小或 zstd 首 block 跨分片時截斷）。"""
    chunks: list[bytes] = []
    remaining = limit
    for sp in split_paths:
        if remaining <= 0:
            break
        fd = os.open(os.fspath(sp), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        try:
            data = os.pread(fd, remaining, 0)
        finally:
            os.close(fd)
        if data:
            chunks.append(data)
            remaining -= len(data)
    return b"".join(chunks)


def peek_partclone_header(
    split_paths: Sequence[Path | str],
    compression: str,
) -> Optional[PartcloneHeader]:
    """極輕量探測首分片前段以解析 Partclone 標頭（<1ms、不啟動多執行緒）。

    若為 dd 映像（無 partclone-image 檔頭）回傳 None。
    """
    if not split_paths:
        return None
    comp = compression.strip().lower()
    # zstd 單一壓縮區塊最大可達 128 KiB，先讀 64 KiB、不足時再讀 256 KiB（仍跨分片唯讀）
    head_raw = _read_splits_prefix(split_paths, 262144 if comp == "zst" else 65536)

    if comp == "gz":
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        raw = dec.decompress(head_raw, 512)
    elif comp == "zst":
        from ._zstd_compat import ZstdDecompressor

        dec = ZstdDecompressor()
        raw = dec.decompress(head_raw, max_length=512)
    elif comp in ("uncompressed", "uncomp", "raw", "none", ""):
        raw = head_raw[:512]
    else:
        return None

    if len(raw) < 16 or raw[:16] != PARTCLONE_MAGIC:
        return None
    return parse_partclone_header_bytes(raw, verify_crc=True)


class BitmapIndex:
    """Partclone bitmap O(1) 查詢與前綴和索引。

    - BM_BIT：每 128 bytes（1024 bits）存一筆 uint64 前綴和（1 TB NTFS 僅 ~2 MiB RAM）。
    - BM_BYTE：每 256 bytes 存一筆 uint64 前綴和。
    """

    BIT_CHUNK_BYTES = 128  # 1024 blocks per prefix entry
    BYTE_CHUNK_BYTES = 256

    def __init__(self, bitmap: bytes, totalblock: int, bitmap_mode: int) -> None:
        self._bitmap = bitmap
        self._totalblock = totalblock
        self._mode = bitmap_mode
        self._prefix = array("Q")

        if bitmap_mode == BM_BIT:
            expected_bytes = (totalblock + 7) // 8
            if len(bitmap) < expected_bytes:
                raise PartcloneError(
                    f"BM_BIT bitmap 長度不足：需要 {expected_bytes}，實際 {len(bitmap)}"
                )
            # 確保最後一個 byte 超出 totalblock 的無效位元不影響 popcount
            rem_bits = totalblock & 7
            if rem_bits and expected_bytes > 0:
                mask = (1 << rem_bits) - 1
                last_byte = bitmap[expected_bytes - 1]
                if last_byte & ~mask:
                    ba = bytearray(bitmap[:expected_bytes])
                    ba[-1] &= mask
                    self._bitmap = bytes(ba)
                else:
                    self._bitmap = bitmap[:expected_bytes]
            else:
                self._bitmap = bitmap[:expected_bytes]

            acc = 0
            self._prefix.append(0)
            bm = self._bitmap
            step = self.BIT_CHUNK_BYTES
            for start in range(0, len(bm), step):
                chunk = bm[start : start + step]
                acc += int.from_bytes(chunk, "little").bit_count()
                self._prefix.append(acc)
            self._used_count = acc

        elif bitmap_mode == BM_BYTE:
            if len(bitmap) < totalblock:
                raise PartcloneError(
                    f"BM_BYTE bitmap 長度不足：需要 {totalblock}，實際 {len(bitmap)}"
                )
            self._bitmap = bitmap[:totalblock]
            acc = 0
            self._prefix.append(0)
            bm = self._bitmap
            step = self.BYTE_CHUNK_BYTES
            for start in range(0, totalblock, step):
                chunk = bm[start : start + step]
                # 非零位元組代表已使用區塊
                acc += len(chunk) - chunk.count(0)
                self._prefix.append(acc)
            self._used_count = acc

        elif bitmap_mode == BM_NONE:
            self._bitmap = b""
            self._prefix.append(0)
            self._used_count = totalblock
        else:
            raise PartcloneError(f"不支援的 bitmap_mode: 0x{bitmap_mode:02x}")

    @property
    def totalblock(self) -> int:
        return self._totalblock

    @property
    def used_count(self) -> int:
        return self._used_count

    def is_used(self, block_idx: int) -> bool:
        if block_idx < 0 or block_idx >= self._totalblock:
            return False
        if self._mode == BM_BIT:
            return bool((self._bitmap[block_idx >> 3] >> (block_idx & 7)) & 1)
        if self._mode == BM_BYTE:
            return self._bitmap[block_idx] != 0
        return True

    def rank(self, block_idx: int) -> int:
        """回傳 [0, block_idx) 內已使用區塊的數量（O(1)）。"""
        if block_idx <= 0:
            return 0
        if block_idx >= self._totalblock:
            return self._used_count

        if self._mode == BM_BIT:
            chunk_idx = block_idx >> 10  # // 1024
            base = self._prefix[chunk_idx]
            byte_start = chunk_idx << 7  # * 128
            byte_idx = block_idx >> 3
            bit_in_byte = block_idx & 7
            if byte_idx > byte_start:
                base += int.from_bytes(self._bitmap[byte_start:byte_idx], "little").bit_count()
            if bit_in_byte:
                base += (self._bitmap[byte_idx] & ((1 << bit_in_byte) - 1)).bit_count()
            return base

        if self._mode == BM_BYTE:
            chunk_idx = block_idx >> 8  # // 256
            base = self._prefix[chunk_idx]
            start = chunk_idx << 8
            if block_idx > start:
                seg = self._bitmap[start:block_idx]
                base += len(seg) - seg.count(0)
            return base

        return block_idx

    def range_bits(self, b_start: int, b_end: int) -> int:
        """回傳 [b_start, b_end) 區塊的使用位元整數（bit i 對應區塊 b_start + i，LSB-first）。

        BM_BIT／BM_BYTE 皆輸出與 Partclone 正規 BM_BIT 相同的位元序，供差異映像比對
        區塊雜湊範圍的 bitmap 切片（RZBH1 chunk digest 的 bm_slice）。
        """
        b_start = max(0, int(b_start))
        b_end = min(self._totalblock, int(b_end))
        n = b_end - b_start
        if n <= 0:
            return 0
        if self._mode == BM_BIT:
            first = b_start >> 3
            last = (b_end + 7) >> 3
            val = int.from_bytes(self._bitmap[first:last], "little") >> (b_start & 7)
            return val & ((1 << n) - 1)
        if self._mode == BM_BYTE:
            flags = bytes(self._bitmap[b_start:b_end]).translate(_NONZERO_TO_ONE)
            acc = 0
            for lane in range(8):
                part = flags[lane::8]
                if any(part):
                    # part[i] 對應區塊 lane + 8*i；from_bytes 後位於 bit 8*i，左移 lane 即為正確位元
                    acc |= int.from_bytes(part, "little") << lane
            return acc
        return (1 << n) - 1


_NONZERO_TO_ONE = bytes([0] + [1] * 255)


@dataclass
class DeviceCacheStats:
    hits: int = 0
    misses: int = 0
    readahead_groups: int = 0
    stream_bytes_read: int = 0
    cache_bytes: int = 0
    cache_max_bytes: int = 0
    cached_groups: int = 0


class VirtualPartitionDevice:
    """基於 Partclone v0002 與隨機存取串流的唯讀虛擬磁區區塊裝置。"""

    def __init__(
        self,
        stream: RandomAccessStream,
        *,
        cache_max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
        readahead_groups: int = 4,
        verify_header_crc: bool = True,
        verify_data_crc: bool = False,
    ) -> None:
        self._stream = stream
        self._cache_max_bytes = max(4 * 1024 * 1024, int(cache_max_bytes))
        self._readahead_groups = max(0, int(readahead_groups))
        # True：呼叫端已知道接下來要讀哪裡（批次復原），不再自行猜測多讀後面的群組
        self.exact_reads = False
        self._verify_data_crc = verify_data_crc
        self._cache_lock = threading.Lock()
        self._closed = False

        # 解析標頭（先讀 512 bytes，若 feature_size 特大再補讀）
        probe = stream.read_at(0, 512)
        if len(probe) < 16 or probe[:16] != PARTCLONE_MAGIC:
            raise NotPartcloneError("非 Partclone 映像檔（無 partclone-image 檔頭）")
        if len(probe) >= _FIXED_PREFIX_SIZE + 4:
            feat_sz = struct.unpack_from("<I", probe, _FIXED_PREFIX_SIZE)[0]
            needed = _FIXED_PREFIX_SIZE + feat_sz + 16
            if needed > len(probe):
                probe = stream.read_at(0, needed)

        self.header = parse_partclone_header_bytes(probe, verify_crc=verify_header_crc)

        # 讀取並驗證 bitmap
        bm_bytes = self.header.bitmap_bytes
        if bm_bytes > 0:
            read_len = bm_bytes + (self.header.checksum_size if self.header.checksum_enabled else 0)
            bm_raw = stream.read_at(self.header.header_total_size, read_len)
            if len(bm_raw) < read_len:
                raise PartcloneError(
                    f"bitmap 區段不完整：預期 {read_len} 位元組，僅讀得 {len(bm_raw)}"
                )
            bitmap_data = bm_raw[:bm_bytes]
            if (
                verify_header_crc
                and self.header.checksum_mode == CSM_CRC32
                and self.header.checksum_size == 4
            ):
                bm_crc = struct.unpack_from("<I", bm_raw, bm_bytes)[0]
                calc_crc = partclone_crc32(bitmap_data)
                if bm_crc != calc_crc:
                    raise ChecksumMismatchError(
                        f"Partclone bitmap CRC32 不符：預期 0x{calc_crc:08x}，實際 0x{bm_crc:08x}"
                    )
        else:
            bitmap_data = b""

        self.bitmap = BitmapIndex(bitmap_data, self.header.totalblock, self.header.bitmap_mode)
        self.used_blocks = self.bitmap.used_count
        self.block_size = self.header.block_size
        self.totalblock = self.header.totalblock
        self.device_size = self.header.device_size
        # 512B 對齊虛擬大小（供 NBD 512B 磁區綁定，處理 nvme1n1p5 這類奇數磁區）
        self.aligned_size = ((self.device_size + 511) // 512) * 512
        self.data_limit_bytes = self.totalblock * self.block_size

        # 決定快取分群大小（對齊 blocks_per_checksum 時可零跨 CRC 整群讀取與驗證）
        self._has_data_crc = (
            self.header.checksum_enabled and self.header.blocks_per_checksum > 0
        )
        self._bpc = self.header.blocks_per_checksum if self._has_data_crc else 0
        self._csz = self.header.checksum_size if self._has_data_crc else 0

        if self._has_data_crc and (self._bpc * self.block_size) <= 4 * 1024 * 1024:
            self._group_aligned_to_bpc = True
            self._group_blocks = self._bpc
        else:
            self._group_aligned_to_bpc = False
            self._group_blocks = max(1, (1024 * 1024) // self.block_size)

        self._total_groups = (
            (self.used_blocks + self._group_blocks - 1) // self._group_blocks
            if self.used_blocks > 0
            else 0
        )

        # LRU 快取：group_idx -> 純區塊資料 bytes（不含尾端 CRC）
        self._cache: OrderedDict[int, bytes] = OrderedDict()
        self._cache_bytes = 0
        self._last_miss_group = -2
        self._seq_streak = 0
        self._hits = 0
        self._misses = 0
        self._ra_groups = 0
        self._stream_bytes_read = 0

    def stream_offset_for_rank(self, rank: int) -> int:
        """計算第 rank 個已使用區塊在解壓串流中的起始位元組位移。"""
        base = self.header.data_start + rank * self.block_size
        if self._has_data_crc:
            base += (rank // self._bpc) * self._csz
        return base

    def _group_block_count(self, group_idx: int) -> int:
        start_r = group_idx * self._group_blocks
        return min(self._group_blocks, self.used_blocks - start_r)

    def _put_cache_locked(self, group_idx: int, data: bytes) -> None:
        old = self._cache.pop(group_idx, None)
        if old is not None:
            self._cache_bytes -= len(old)
        self._cache[group_idx] = data
        self._cache_bytes += len(data)
        while self._cache_bytes > self._cache_max_bytes and len(self._cache) > 1:
            _, evicted = self._cache.popitem(last=False)
            self._cache_bytes -= len(evicted)

    def _load_groups_aligned(self, start_group: int, count: int, verify_crc: bool) -> bytes:
        """當 _group_aligned_to_bpc=True 時，單次連續讀取 count 個 checksum 群組。"""
        end_group = min(self._total_groups, start_group + count)
        actual_count = end_group - start_group
        if actual_count <= 0:
            raise PartcloneError(f"無效的群組索引: {start_group}")

        start_r = start_group * self._group_blocks
        stream_off = self.stream_offset_for_rank(start_r)

        # 計算每個群組在串流中的資料長度與 CRC 長度
        group_specs: list[tuple[int, int, int]] = []  # (g_idx, data_len, crc_len)
        total_raw = 0
        for g in range(start_group, end_group):
            blks = self._group_block_count(g)
            dlen = blks * self.block_size
            clen = self._csz
            group_specs.append((g, dlen, clen))
            total_raw += dlen + clen

        raw = self._stream.read_at(stream_off, total_raw)
        if len(raw) < total_raw:
            raise PartcloneError(
                f"解壓串流在位移 {stream_off} 意外截斷：預期 {total_raw}，僅讀得 {len(raw)}"
            )

        # 拆出每個群組的資料並可選驗證 CRC32
        parsed: list[tuple[int, bytes]] = []
        pos = 0
        for g, dlen, clen in group_specs:
            payload = raw[pos : pos + dlen]
            pos += dlen
            if (
                verify_crc
                and clen == 4
                and self.header.checksum_mode == CSM_CRC32
                and self.header.reseed_checksum == 1
            ):
                stored_crc = struct.unpack_from("<I", raw, pos)[0]
                calc_crc = partclone_crc32(payload)
                if stored_crc != calc_crc:
                    raise ChecksumMismatchError(
                        f"群組 {g} 資料 CRC32 不符：預期 0x{calc_crc:08x}，實際 0x{stored_crc:08x}"
                    )
            pos += clen
            parsed.append((g, payload))

        with self._cache_lock:
            self._stream_bytes_read += len(raw)
            if actual_count > 1:
                self._ra_groups += actual_count - 1
            for g, payload in parsed:
                self._put_cache_locked(g, payload)
        return parsed[0][1]

    def _load_group_general(self, group_idx: int) -> bytes:
        """通用群組載入（處理無 CRC 或超大 bpc 的情況，自動跨過內嵌 CRC）。"""
        start_r = group_idx * self._group_blocks
        n_blocks = self._group_block_count(group_idx)
        end_r = start_r + n_blocks

        if not self._has_data_crc:
            stream_off = self.stream_offset_for_rank(start_r)
            want = n_blocks * self.block_size
            data = self._stream.read_at(stream_off, want)
            if len(data) < want:
                raise PartcloneError(f"解壓串流截斷：預期 {want}，實得 {len(data)}")
        else:
            # 計算從 start_r 到 end_r 之間包含的所有資料與中間 CRC，一次讀出再去除 CRC
            stream_start = self.stream_offset_for_rank(start_r)
            stream_end = self.stream_offset_for_rank(end_r)
            # 若 end_r 剛好落在 bpc 邊界，stream_offset_for_rank(end_r) 會包含該 CRC，扣掉即可
            if end_r % self._bpc == 0:
                stream_end -= self._csz
            raw = self._stream.read_at(stream_start, stream_end - stream_start)
            if len(raw) < (stream_end - stream_start):
                raise PartcloneError("解壓串流截斷")

            parts: list[bytes] = []
            r = start_r
            pos = 0
            while r < end_r:
                next_crc_r = ((r // self._bpc) + 1) * self._bpc
                take = min(end_r, next_crc_r) - r
                byte_len = take * self.block_size
                parts.append(raw[pos : pos + byte_len])
                pos += byte_len
                r += take
                if r < end_r and (r % self._bpc == 0):
                    pos += self._csz
            data = b"".join(parts)

        with self._cache_lock:
            self._stream_bytes_read += len(data)
            self._put_cache_locked(group_idx, data)
        return data

    def _get_group(self, group_idx: int, verify_crc: bool) -> bytes:
        with self._cache_lock:
            cached = self._cache.get(group_idx)
            if cached is not None:
                self._cache.move_to_end(group_idx)
                self._hits += 1
                return cached
            self._misses += 1
            if group_idx == self._last_miss_group + 1:
                self._seq_streak += 1
            else:
                self._seq_streak = 0
            self._last_miss_group = group_idx
            fetch_count = 1
            if (
                self._group_aligned_to_bpc
                and self._readahead_groups > 0
                and not self.exact_reads
                and self._seq_streak >= 1
            ):
                # 偵測到連續群組讀取時一次預讀多個群組，但不覆蓋已在快取中的群組
                max_ra = min(self._readahead_groups, self._total_groups - group_idx - 1)
                for step in range(1, max_ra + 1):
                    if (group_idx + step) in self._cache:
                        break
                    fetch_count += 1

        if self._group_aligned_to_bpc:
            return self._load_groups_aligned(group_idx, fetch_count, verify_crc)
        return self._load_group_general(group_idx)

    def read(self, offset: int, length: int, *, verify_crc: Optional[bool] = None) -> bytes:
        """從虛擬磁區邏輯位移 offset 讀取 length 位元組。

        允許讀取至 aligned_size（512B 對齊大小）；未配置區塊與超出 totalblock*block_size 的尾端回傳全零。
        """
        if self._closed:
            raise ValueError("虛擬磁區裝置已關閉")
        if offset < 0 or length < 0:
            raise ValueError(f"無效的讀取範圍: offset={offset}, length={length}")
        if length == 0:
            return b""
        if offset >= self.aligned_size:
            return b""

        actual_len = min(length, self.aligned_size - offset)
        do_verify = self._verify_data_crc if verify_crc is None else verify_crc

        # 完全落在 totalblock * block_size 之後的尾端區域（例如 device_size 多出的 3584B 或 512B 補齊區）
        if offset >= self.data_limit_bytes:
            return b"\x00" * actual_len

        bs = self.block_size
        gb = self._group_blocks
        out = bytearray(actual_len)
        out_pos = 0
        cur = offset
        end = offset + actual_len

        # 僅處理落於 data_limit_bytes 內的部分，其餘 out 預設即為 0
        mapped_end = min(end, self.data_limit_bytes)
        bm = self.bitmap

        while cur < mapped_end:
            blk = cur // bs
            in_blk_off = cur - blk * bs
            chunk_len = min(bs - in_blk_off, mapped_end - cur)

            if not bm.is_used(blk):
                # 未配置區塊：out 已經初始化為全零，直接前進
                cur += chunk_len
                out_pos += chunk_len
                continue

            r = bm.rank(blk)
            g_idx = r // gb
            in_g_blk = r - g_idx * gb
            g_data = self._get_group(g_idx, do_verify)

            # 若連續多個邏輯區塊皆在同一個已快取的 group 內（極常見！），一次整段拷貝
            src_start = in_g_blk * bs + in_blk_off
            out[out_pos : out_pos + chunk_len] = g_data[src_start : src_start + chunk_len]
            cur += chunk_len
            out_pos += chunk_len

            # 連續加速迴圈：同一 group 內連續 used 區塊直接切片複製，無需重算 rank
            next_blk = blk + 1
            next_r = r + 1
            while cur < mapped_end and (next_r // gb) == g_idx and bm.is_used(next_blk):
                step = min(bs, mapped_end - cur)
                s_off = (next_r - g_idx * gb) * bs
                out[out_pos : out_pos + step] = g_data[s_off : s_off + step]
                cur += step
                out_pos += step
                next_blk += 1
                next_r += 1

        return bytes(out)

    def read_at(self, offset: int, length: int) -> bytes:
        """`read()` 的別名（與 LayeredPartitionDevice 介面一致）。"""
        return self.read(offset, length)

    def source_ranges(self, offset: int, length: int) -> Optional[list]:
        """read(offset, length) 會用到的來源分片範圍（供循序預讀）；無法預知時回傳 None。"""
        end = min(offset + length, self.data_limit_bytes)
        if offset < 0 or offset >= end:
            return []
        bs = self.block_size
        return self.source_ranges_for_ranks(
            self.bitmap.rank(offset // bs), self.bitmap.rank((end + bs - 1) // bs)
        )

    def source_ranges_for_ranks(self, first: int, last: int) -> Optional[list]:
        """第 first..last-1 個已使用區塊（含所屬校驗群組）在來源分片中的範圍。"""
        if first >= last:
            return []
        gb = self._group_blocks
        g_first = first // gb * gb
        g_last = min(self.used_blocks, (last + gb - 1) // gb * gb)
        start = self.stream_offset_for_rank(g_first)
        return self._stream.source_ranges(start, self.stream_offset_for_rank(g_last) - start)

    def read_used_blocks(
        self, first_rank: int, count: int, *, verify_crc: Optional[bool] = None
    ) -> bytes:
        """依 rank 讀取連續 count 個「已使用區塊」的原始資料（Partclone 資料區順序，不含 CRC）。"""
        if self._closed:
            raise ValueError("虛擬磁區裝置已關閉")
        if first_rank < 0 or count < 0 or first_rank + count > self.used_blocks:
            raise ValueError(
                f"無效的已使用區塊範圍：first_rank={first_rank}, count={count}, used={self.used_blocks}"
            )
        do_verify = self._verify_data_crc if verify_crc is None else verify_crc
        bs = self.block_size
        gb = self._group_blocks
        parts: list[bytes] = []
        r = first_rank
        end = first_rank + count
        while r < end:
            g_idx = r // gb
            in_g = r - g_idx * gb
            take = min(gb - in_g, end - r)
            g_data = self._get_group(g_idx, do_verify)
            piece = g_data[in_g * bs : (in_g + take) * bs]
            if len(piece) != take * bs:
                raise PartcloneError(f"群組 {g_idx} 資料不足：預期 {take * bs}，實得 {len(piece)}")
            parts.append(piece)
            r += take
        return b"".join(parts)

    def cache_stats(self) -> DeviceCacheStats:
        """`stats()` 的別名（與 LayeredPartitionDevice 介面一致）。"""
        return self.stats()

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()
            self._cache_bytes = 0

    def stats(self) -> DeviceCacheStats:
        with self._cache_lock:
            return DeviceCacheStats(
                hits=self._hits,
                misses=self._misses,
                readahead_groups=self._ra_groups,
                stream_bytes_read=self._stream_bytes_read,
                cache_bytes=self._cache_bytes,
                cache_max_bytes=self._cache_max_bytes,
                cached_groups=len(self._cache),
            )

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def stream(self) -> RandomAccessStream:
        return self._stream

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.clear_cache()
        self._stream.close()

    def __enter__(self) -> "VirtualPartitionDevice":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
