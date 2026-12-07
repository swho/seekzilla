"""免 root 純 Python Btrfs 唯讀 B-tree 檔案系統後端。

特點：
- 直接在 VirtualPartitionDevice 上解析 Btrfs superblock、CHUNK_TREE、ROOT_TREE 與各 subvolume FS_TREE，
  100% 免 root、免掛載、絕不觸碰本機 /sys/fs/btrfs UUID。
- 真正 O(log N) 單層懶載入：展開任何目錄只查該目錄的 DIR_INDEX 葉節點（含所有 subvolume，等同 subvolid=5）。
- 完整支援 inline / regular / prealloc / sparse extents，以及未壓縮、zlib、zstd（Python 3.14 內建
  compression.zstd）、LZO（透過本機既有 /usr/lib/liblzo2.so.2 ctypes）壓縮檔案。
- 完整保留 POSIX 權限位元（mode）與 symlink 目標字串，並直接由 EXTENT_DATA 提供實體磁區偏移。
"""

from __future__ import annotations

import bisect
import ctypes
import hashlib
import stat as stat_mod
import struct
import threading
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Iterator, Optional

from .._zstd_compat import zstd_module as _zstd

from ..btrfs_probe import BTRFS_MAGIC, BTRFS_SUPER_INFO_OFFSET, BTRFS_SUPER_INFO_SIZE
from ..partclone import VirtualPartitionDevice
from .base import EntryKind, FsNode, VirtualFilesystem

# 已以 gcc 驗證自 /usr/include/linux/btrfs_tree.h 的精確常數與位移
_BTRFS_FS_TREE_OBJECTID = 5
_BTRFS_FIRST_FREE_OBJECTID = 256

_KEY_INODE_ITEM = 1
_KEY_DIR_INDEX = 96
_KEY_EXTENT_DATA = 108
_KEY_ROOT_ITEM = 132
_KEY_CHUNK_ITEM = 228

_FT_REG_FILE = 1
_FT_DIR = 2
_FT_CHRDEV = 3
_FT_BLKDEV = 4
_FT_FIFO = 5
_FT_SOCK = 6
_FT_SYMLINK = 7

_EXTENT_INLINE = 0
_EXTENT_REG = 1
_EXTENT_PREALLOC = 2

_COMP_NONE = 0
_COMP_ZLIB = 1
_COMP_LZO = 2
_COMP_ZSTD = 3

# 結構解包格式（已以 gcc sizeof/offsetof 100% 驗證）
_DISK_KEY_STRUCT = struct.Struct("<QBQ")  # 17 bytes: objectid, type, offset
_HEADER_STRUCT = struct.Struct("<32s16sQQ16sQQIB")  # 101 bytes
_ITEM_STRUCT = struct.Struct("<QBQII")  # 25 bytes: key(17) + offset(4) + size(4)
_KEY_PTR_STRUCT = struct.Struct("<QBQQQ")  # 33 bytes: key(17) + blockptr(8) + generation(8)
_CHUNK_BASE_STRUCT = struct.Struct("<QQQQIIIHH")  # 48 bytes
_STRIPE_STRUCT = struct.Struct("<QQ16s")  # 32 bytes
_DIR_ITEM_STRUCT = struct.Struct("<QBQQHHB")  # 30 bytes
_EXTENT_HDR_STRUCT = struct.Struct("<QQBBHB")  # 21 bytes (offset 0x15)
_EXTENT_REG_STRUCT = struct.Struct("<QQQQ")  # 32 bytes

_HEADER_SIZE = _HEADER_STRUCT.size  # 101

# Btrfs superblock 欄位位移
_SB_OFF_FSID = 0x20
_SB_OFF_ROOT = 0x50
_SB_OFF_CHUNK_ROOT = 0x58
_SB_OFF_NUM_DEVICES = 0x88
_SB_OFF_SECTORSIZE = 0x90
_SB_OFF_NODESIZE = 0x94
_SB_OFF_SYS_CHUNK_ARRAY_SIZE = 0xA0
_SB_OFF_CSUM_TYPE = 0xC4
_SB_OFF_DEV_ITEM_DEVID = 0xC9
_SB_OFF_LABEL = 0x12B
_SB_OFF_SYS_CHUNK_ARRAY = 0x32B

_CSUM_CRC32C = 0
_CSUM_XXHASH = 1
_CSUM_SHA256 = 2
_CSUM_BLAKE2 = 3

# 預先計算 slicing-by-4 Castagnoli CRC32C 查表（16 KiB 節點約 1 ms）
def _build_crc32c_tables() -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    poly = 0x82F63B78
    t0 = [0] * 256
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ poly if (c & 1) else (c >> 1)
        t0[i] = c
    t1 = [t0[t0[i] & 0xFF] ^ (t0[i] >> 8) for i in range(256)]
    t2 = [t0[t1[i] & 0xFF] ^ (t1[i] >> 8) for i in range(256)]
    t3 = [t0[t2[i] & 0xFF] ^ (t2[i] >> 8) for i in range(256)]
    return tuple(t0), tuple(t1), tuple(t2), tuple(t3)


_CRC32C_T0, _CRC32C_T1, _CRC32C_T2, _CRC32C_T3 = _build_crc32c_tables()
_XXHASH_LIB = None
_XXHASH_TRIED = False


def _btrfs_crc32c(data: bytes) -> bytes:
    t0, t1, t2, t3 = _CRC32C_T0, _CRC32C_T1, _CRC32C_T2, _CRC32C_T3
    c = 0xFFFFFFFF
    n4 = len(data) & ~3
    for (word,) in struct.iter_unpack("<I", memoryview(data)[:n4]):
        c ^= word
        c = t3[c & 0xFF] ^ t2[(c >> 8) & 0xFF] ^ t1[(c >> 16) & 0xFF] ^ t0[(c >> 24) & 0xFF]
    for b in memoryview(data)[n4:]:
        c = t0[(c ^ b) & 0xFF] ^ (c >> 8)
    return struct.pack("<I", c ^ 0xFFFFFFFF)


def _btrfs_xxhash64(data: bytes) -> bytes:
    global _XXHASH_LIB, _XXHASH_TRIED
    if not _XXHASH_TRIED:
        _XXHASH_TRIED = True
        for libname in ("libxxhash.so.0", "libxxhash.so"):
            try:
                lib = ctypes.CDLL(libname)
                lib.XXH64.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint64]
                lib.XXH64.restype = ctypes.c_uint64
                _XXHASH_LIB = lib
                break
            except OSError:
                continue
    if _XXHASH_LIB is None:
        raise OSError("系統找不到 libxxhash.so.0，無法驗證 Btrfs XXHASH64 校驗碼")
    return struct.pack("<Q", int(_XXHASH_LIB.XXH64(data, len(data), 0)))


def _verify_btrfs_csum(csum_type: int, stored_32: bytes, payload: bytes, context: str) -> None:
    if csum_type == _CSUM_CRC32C:
        calc = _btrfs_crc32c(payload)
    elif csum_type == _CSUM_XXHASH:
        calc = _btrfs_xxhash64(payload)
    elif csum_type == _CSUM_SHA256:
        calc = hashlib.sha256(payload).digest()
    elif csum_type == _CSUM_BLAKE2:
        calc = hashlib.blake2b(payload, digest_size=32).digest()
    else:
        raise ValueError(f"不支援的 Btrfs checksum 類型：{csum_type}（{context}）")
    if stored_32[: len(calc)] != calc:
        raise OSError(
            f"Btrfs {context} 校驗碼不符（csum_type={csum_type}, "
            f"預期 {stored_32[: len(calc)].hex()}, 計算得 {calc.hex()}）"
        )

# btrfs_root_item 欄位位移
_ROOT_ITEM_OFF_ROOT_DIRID = 0xA8
_ROOT_ITEM_OFF_BYTENR = 0xB0

# btrfs_inode_item 欄位位移
_INODE_OFF_SIZE = 0x10
_INODE_OFF_UID = 0x2C
_INODE_OFF_GID = 0x30
_INODE_OFF_MODE = 0x34
_INODE_OFF_MTIME = 0x88  # <QI (sec, nsec)

# 選用 LZO 解壓（使用系統已有的 liblzo2.so.2，免裝套件）
_LZO_LIB = None
_LZO_TRIED = False


def _decompress_lzo_btrfs(raw: bytes, sectorsize: int, expected_size: int) -> bytes:
    """解壓 Btrfs 頁框式 LZO 壓縮資料（total_len + 每頁 seg_len + lzo1x 區塊）。"""
    global _LZO_LIB, _LZO_TRIED
    if not _LZO_TRIED:
        _LZO_TRIED = True
        for libname in ("liblzo2.so.2", "liblzo2.so"):
            try:
                lib = ctypes.CDLL(libname)
                lib.lzo1x_decompress_safe.argtypes = [
                    ctypes.c_char_p,
                    ctypes.c_size_t,
                    ctypes.c_char_p,
                    ctypes.POINTER(ctypes.c_size_t),
                    ctypes.c_void_p,
                ]
                lib.lzo1x_decompress_safe.restype = ctypes.c_int
                _LZO_LIB = lib
                break
            except OSError:
                continue
    if _LZO_LIB is None:
        raise OSError("系統找不到 liblzo2.so.2，無法解壓 Btrfs LZO 壓縮區段")

    if len(raw) < 4:
        raise OSError("Btrfs LZO 壓縮區段過短（缺少總長度標頭）")
    total_len = struct.unpack_from("<I", raw, 0)[0]
    if total_len < 4 or total_len > len(raw):
        raise OSError(f"Btrfs LZO 壓縮標頭總長度無效（total_len={total_len}, raw={len(raw)}）")
    end = total_len
    pos = 4
    out = bytearray()
    page_buf = ctypes.create_string_buffer(max(sectorsize, 65536))

    while pos < end:
        # Btrfs LZO 在頁邊界若剩餘不足 4 bytes 會對齊到下一頁（sectorsize）
        rem_in_page = sectorsize - (pos % sectorsize)
        if rem_in_page < 4:
            pos += rem_in_page
            if pos >= end:
                break
        if pos + 4 > end:
            raise OSError(f"Btrfs LZO 壓縮區段在位移 {pos} 截斷（end={end}）")
        seg_len = struct.unpack_from("<I", raw, pos)[0]
        pos += 4
        if seg_len == 0 or pos + seg_len > end:
            raise OSError(
                f"Btrfs LZO 壓縮區段無效（pos={pos}, seg_len={seg_len}, end={end}）"
            )
        seg = raw[pos : pos + seg_len]
        pos += seg_len
        out_len = ctypes.c_size_t(len(page_buf))
        rc = _LZO_LIB.lzo1x_decompress_safe(
            seg, len(seg), page_buf, ctypes.byref(out_len), None
        )
        if rc != 0:
            raise OSError(f"Btrfs LZO 解壓失敗（錯誤碼 {rc}）")
        out.extend(page_buf.raw[: out_len.value])
        if expected_size > 0 and len(out) >= expected_size:
            break

    if expected_size > 0 and len(out) < expected_size:
        raise OSError(
            f"Btrfs LZO 解壓長度不足（預期至少 {expected_size} bytes，實際 {len(out)} bytes）"
        )
    return bytes(out)


@dataclass(frozen=True)
class _ChunkMapping:
    logical: int
    length: int
    physical: int
    devid: int
    chunk_type: int


@dataclass(frozen=True)
class _SubvolRoot:
    root_id: int
    bytenr: int
    root_dirid: int


@dataclass(frozen=True)
class _InodeMeta:
    size: int
    uid: int
    gid: int
    mode: int
    mtime: Optional[float]


class BtrfsVirtualFilesystem(VirtualFilesystem):
    fs_type = "btrfs"
    supports_posix_metadata = True

    _NODE_CACHE_MAX = 2048  # 最多快取 ~32 MiB B-tree 節點

    def __init__(self, device: VirtualPartitionDevice) -> None:
        self._device = device
        self._lock = threading.RLock()
        self._node_cache: OrderedDict[int, bytes] = OrderedDict()

        sb = device.read(BTRFS_SUPER_INFO_OFFSET, BTRFS_SUPER_INFO_SIZE)
        if len(sb) < BTRFS_SUPER_INFO_SIZE or sb[0x40:0x48] != BTRFS_MAGIC:
            raise ValueError("非有效的 Btrfs superblock（位移 0x10000）")

        self.fsid = sb[_SB_OFF_FSID : _SB_OFF_FSID + 16]
        self.csum_type = struct.unpack_from("<H", sb, _SB_OFF_CSUM_TYPE)[0]
        _verify_btrfs_csum(self.csum_type, sb[:32], sb[32:], "superblock")

        self.num_devices = struct.unpack_from("<Q", sb, _SB_OFF_NUM_DEVICES)[0]
        if self.num_devices > 1:
            raise ValueError(
                f"此 Btrfs 屬於多裝置陣列（num_devices={self.num_devices}），"
                "單一磁區映像缺少其餘成員裝置，無法安全完整讀取。"
            )

        self.root_tree_bytenr = struct.unpack_from("<Q", sb, _SB_OFF_ROOT)[0]
        self.chunk_tree_bytenr = struct.unpack_from("<Q", sb, _SB_OFF_CHUNK_ROOT)[0]
        self.sectorsize = struct.unpack_from("<I", sb, _SB_OFF_SECTORSIZE)[0]
        self.nodesize = struct.unpack_from("<I", sb, _SB_OFF_NODESIZE)[0]
        if self.sectorsize <= 0 or self.nodesize < _HEADER_SIZE:
            raise ValueError(f"無效的 Btrfs 幾何參數：sectorsize={self.sectorsize}, nodesize={self.nodesize}")
        self.devid = struct.unpack_from("<Q", sb, _SB_OFF_DEV_ITEM_DEVID)[0]
        sys_chunk_sz = struct.unpack_from("<I", sb, _SB_OFF_SYS_CHUNK_ARRAY_SIZE)[0]
        self._vol_label = (
            sb[_SB_OFF_LABEL : _SB_OFF_LABEL + 256]
            .split(b"\x00", 1)[0]
            .decode("utf-8", errors="replace")
            .strip()
        )

        # 1. 由 superblock.sys_chunk_array 建立啟動 chunk 映射表
        self._chunks: list[_ChunkMapping] = []
        self._chunk_starts: list[int] = []
        self._parse_sys_chunk_array(
            sb[_SB_OFF_SYS_CHUNK_ARRAY : _SB_OFF_SYS_CHUNK_ARRAY + sys_chunk_sz]
        )

        # 2. 掃描 CHUNK_TREE 補齊全部 logical -> physical 映射
        self._load_chunk_tree()

        # 3. 掃描 ROOT_TREE 取得 FS_TREE (5) 與所有 subvolume 根節點
        self._subvols: dict[int, _SubvolRoot] = {}
        self._load_subvolume_roots()

        if _BTRFS_FS_TREE_OBJECTID not in self._subvols:
            raise ValueError("在 Btrfs ROOT_TREE 中找不到主檔案系統樹（FS_TREE=5）")

    @property
    def volume_label(self) -> str:
        return self._vol_label

    def _rebuild_chunk_index(self) -> None:
        by_logical = {c.logical: c for c in self._chunks}
        self._chunks = [by_logical[k] for k in sorted(by_logical.keys())]
        self._chunk_starts = [c.logical for c in self._chunks]

    def _parse_chunk_item(self, logical: int, payload: bytes) -> Optional[_ChunkMapping]:
        if len(payload) < _CHUNK_BASE_STRUCT.size + _STRIPE_STRUCT.size:
            return None
        length, _owner, _stripe_len, ctype, _, _, _, num_stripes, _sub_stripes = (
            _CHUNK_BASE_STRUCT.unpack_from(payload, 0)
        )
        if num_stripes < 1:
            return None
        # 單裝置 Btrfs 使用 SINGLE 或 DUP（各 stripe 資料相同），優先挑符合本裝置 devid 的 stripe
        chosen_devid = 0
        chosen_phys = 0
        found = False
        for i in range(num_stripes):
            s_off = _CHUNK_BASE_STRUCT.size + i * _STRIPE_STRUCT.size
            if s_off + _STRIPE_STRUCT.size > len(payload):
                break
            s_devid, s_phys, _ = _STRIPE_STRUCT.unpack_from(payload, s_off)
            if not found or s_devid == self.devid:
                chosen_devid = s_devid
                chosen_phys = s_phys
                found = True
                if s_devid == self.devid:
                    break
        if not found:
            return None
        return _ChunkMapping(
            logical=logical,
            length=length,
            physical=chosen_phys,
            devid=chosen_devid,
            chunk_type=ctype,
        )

    def _parse_sys_chunk_array(self, data: bytes) -> None:
        pos = 0
        total = len(data)
        while pos + _DISK_KEY_STRUCT.size + _CHUNK_BASE_STRUCT.size <= total:
            _objid, ktype, logical = _DISK_KEY_STRUCT.unpack_from(data, pos)
            pos += _DISK_KEY_STRUCT.size
            if ktype != _KEY_CHUNK_ITEM:
                break
            _, _, _, _, _, _, _, num_stripes, _ = _CHUNK_BASE_STRUCT.unpack_from(data, pos)
            chunk_sz = _CHUNK_BASE_STRUCT.size + num_stripes * _STRIPE_STRUCT.size
            if pos + chunk_sz > total:
                break
            mapping = self._parse_chunk_item(logical, data[pos : pos + chunk_sz])
            if mapping is not None:
                self._chunks.append(mapping)
            pos += chunk_sz
        self._rebuild_chunk_index()

    def logical_to_physical(self, logical: int) -> int:
        idx = bisect.bisect_right(self._chunk_starts, logical) - 1
        if idx >= 0:
            c = self._chunks[idx]
            if c.logical <= logical < c.logical + c.length:
                return c.physical + (logical - c.logical)
        raise KeyError(f"找不到 Btrfs logical 位址 0x{logical:x} 對應的 chunk 映射")

    def _read_logical(self, logical: int, length: int) -> bytes:
        out = bytearray()
        cur = logical
        rem = length
        while rem > 0:
            idx = bisect.bisect_right(self._chunk_starts, cur) - 1
            if idx < 0:
                raise KeyError(f"找不到 Btrfs logical 位址 0x{cur:x} 的 chunk")
            c = self._chunks[idx]
            if not (c.logical <= cur < c.logical + c.length):
                raise KeyError(f"Btrfs logical 位址 0x{cur:x} 超出 chunk 範圍")
            avail = (c.logical + c.length) - cur
            take = min(rem, avail)
            phys = c.physical + (cur - c.logical)
            data = self._device.read(phys, take)
            if len(data) < take:
                raise OSError(f"Btrfs 邏輯區塊 0x{cur:x} 讀取截斷")
            out.extend(data)
            cur += take
            rem -= take
        return bytes(out)

    def _read_tree_block(self, logical: int) -> bytes:
        cached = self._node_cache.get(logical)
        if cached is not None:
            self._node_cache.move_to_end(logical)
            return cached
        raw = self._read_logical(logical, self.nodesize)
        if len(raw) != self.nodesize or len(raw) < _HEADER_SIZE:
            raise OSError(f"Btrfs tree block 0x{logical:x} 讀取長度異常（{len(raw)} != {self.nodesize}）")
        csum, blk_fsid, blk_bytenr, _flags, _chunk_uuid, _gen, _owner, nritems, level = (
            _HEADER_STRUCT.unpack_from(raw, 0)
        )
        if blk_fsid != self.fsid:
            raise OSError(f"Btrfs tree block 0x{logical:x} fsid 不符（節點可能損毀或過期）")
        if blk_bytenr != logical:
            raise OSError(
                f"Btrfs tree block 邏輯位址不符（預期 0x{logical:x}，標頭為 0x{blk_bytenr:x}）"
            )
        _verify_btrfs_csum(self.csum_type, csum, raw[32:], f"tree block 0x{logical:x}")
        item_sz = _ITEM_STRUCT.size if level == 0 else _KEY_PTR_STRUCT.size
        if _HEADER_SIZE + nritems * item_sz > self.nodesize:
            raise OSError(
                f"Btrfs tree block 0x{logical:x} nritems={nritems}（level={level}）超出 nodesize={self.nodesize}"
            )
        self._node_cache[logical] = raw
        while len(self._node_cache) > self._NODE_CACHE_MAX:
            self._node_cache.popitem(last=False)
        return raw

    def _search_range(
        self,
        root_bytenr: int,
        min_key: tuple[int, int, int],
        max_key: tuple[int, int, int],
    ) -> list[tuple[tuple[int, int, int], bytes]]:
        """在 Btrfs B-tree 中以 O(log N + K) 範圍查詢 [min_key, max_key] 內所有葉項目。"""
        results: list[tuple[tuple[int, int, int], bytes]] = []

        def _visit(
            bytenr: int,
            expected_level: Optional[int] = None,
            expected_gen: Optional[int] = None,
        ) -> None:
            blk = self._read_tree_block(bytenr)
            _, _, _, _, _, blk_gen, _, nritems, level = _HEADER_STRUCT.unpack_from(blk, 0)
            if expected_level is not None and level != expected_level:
                raise OSError(
                    f"Btrfs tree block 0x{bytenr:x} level 異常（預期 {expected_level}，實際 {level}）"
                )
            if expected_gen is not None and expected_gen != 0 and blk_gen != expected_gen:
                raise OSError(
                    f"Btrfs tree block 0x{bytenr:x} generation 不符（父節點預期 {expected_gen}，實際 {blk_gen}）"
                )
            if nritems == 0:
                return

            if level == 0:
                # 葉節點：二分搜尋起點後線性掃描至超出 max_key
                # 先抽首尾鍵快速剪枝
                first_k = _DISK_KEY_STRUCT.unpack_from(blk, _HEADER_SIZE)
                if first_k > max_key:
                    return
                last_k = _DISK_KEY_STRUCT.unpack_from(
                    blk, _HEADER_SIZE + (nritems - 1) * _ITEM_STRUCT.size
                )
                if last_k < min_key:
                    return

                # 二分找第一個 >= min_key 的項目
                lo, hi = 0, nritems
                while lo < hi:
                    mid = (lo + hi) // 2
                    mk = _DISK_KEY_STRUCT.unpack_from(blk, _HEADER_SIZE + mid * _ITEM_STRUCT.size)
                    if mk < min_key:
                        lo = mid + 1
                    else:
                        hi = mid

                for i in range(lo, nritems):
                    objid, ktype, koff, d_off, d_sz = _ITEM_STRUCT.unpack_from(
                        blk, _HEADER_SIZE + i * _ITEM_STRUCT.size
                    )
                    key = (objid, ktype, koff)
                    if key > max_key:
                        break
                    data_start = _HEADER_SIZE + d_off
                    if data_start + d_sz > self.nodesize:
                        raise OSError(
                            f"Btrfs leaf 0x{bytenr:x} item {i} 資料範圍 [{data_start}:{data_start + d_sz}] 超出節點大小 {self.nodesize}"
                        )
                    results.append((key, blk[data_start : data_start + d_sz]))
                return

            # 內部節點：key_ptr[i].key 為子樹 i 的最小鍵下界
            ptrs: list[tuple[tuple[int, int, int], int, int]] = []
            for i in range(nritems):
                objid, ktype, koff, child_ptr, child_gen = _KEY_PTR_STRUCT.unpack_from(
                    blk, _HEADER_SIZE + i * _KEY_PTR_STRUCT.size
                )
                ptrs.append(((objid, ktype, koff), child_ptr, child_gen))

            # 找到最後一個 ptr.key <= min_key 的起點（或 0）
            start_idx = 0
            for i in range(nritems):
                if ptrs[i][0] <= min_key:
                    start_idx = i
                else:
                    break

            for i in range(start_idx, nritems):
                if ptrs[i][0] > max_key:
                    break
                _visit(ptrs[i][1], level - 1, ptrs[i][2])

        _visit(root_bytenr, None, None)
        return results

    def _load_chunk_tree(self) -> None:
        items = self._search_range(
            self.chunk_tree_bytenr,
            (0, 0, 0),
            (0xFFFFFFFFFFFFFFFF, 255, 0xFFFFFFFFFFFFFFFF),
        )
        for (_, ktype, logical), payload in items:
            if ktype == _KEY_CHUNK_ITEM:
                mapping = self._parse_chunk_item(logical, payload)
                if mapping is not None:
                    self._chunks.append(mapping)
        self._rebuild_chunk_index()

    def _load_subvolume_roots(self) -> None:
        items = self._search_range(
            self.root_tree_bytenr,
            (0, 0, 0),
            (0xFFFFFFFFFFFFFFFF, 255, 0xFFFFFFFFFFFFFFFF),
        )
        for (objid, ktype, _offset), payload in items:
            if ktype == _KEY_ROOT_ITEM and len(payload) >= _ROOT_ITEM_OFF_BYTENR + 8:
                root_dirid = struct.unpack_from("<Q", payload, _ROOT_ITEM_OFF_ROOT_DIRID)[0]
                bytenr = struct.unpack_from("<Q", payload, _ROOT_ITEM_OFF_BYTENR)[0]
                # 同一 objid 若有多個版本（snapshot 轉移），offset 較大者排在後面會覆蓋為最新
                self._subvols[objid] = _SubvolRoot(
                    root_id=objid,
                    bytenr=bytenr,
                    root_dirid=root_dirid or _BTRFS_FIRST_FREE_OBJECTID,
                )

    def _get_inode_meta(self, tree_bytenr: int, ino: int) -> Optional[_InodeMeta]:
        items = self._search_range(
            tree_bytenr,
            (ino, _KEY_INODE_ITEM, 0),
            (ino, _KEY_INODE_ITEM, 0),
        )
        if not items:
            return None
        payload = items[0][1]
        if len(payload) < _INODE_OFF_MTIME + 12:
            return None
        size = struct.unpack_from("<Q", payload, _INODE_OFF_SIZE)[0]
        uid = struct.unpack_from("<I", payload, _INODE_OFF_UID)[0]
        gid = struct.unpack_from("<I", payload, _INODE_OFF_GID)[0]
        mode = struct.unpack_from("<I", payload, _INODE_OFF_MODE)[0]
        m_sec, m_nsec = struct.unpack_from("<QI", payload, _INODE_OFF_MTIME)
        mtime = float(m_sec) + (m_nsec / 1e9) if m_sec > 0 else None
        return _InodeMeta(size=size, uid=uid, gid=gid, mode=mode, mtime=mtime)

    def _first_extent_physical_offset(self, tree_bytenr: int, ino: int) -> Optional[int]:
        items = self._search_range(
            tree_bytenr,
            (ino, _KEY_EXTENT_DATA, 0),
            (ino, _KEY_EXTENT_DATA, 0xFFFFFFFFFFFFFFFF),
        )
        for _, payload in items:
            if len(payload) < _EXTENT_HDR_STRUCT.size:
                continue
            _, _, _comp, _enc, _other, ext_type = _EXTENT_HDR_STRUCT.unpack_from(payload, 0)
            if ext_type == _EXTENT_REG and len(payload) >= _EXTENT_HDR_STRUCT.size + _EXTENT_REG_STRUCT.size:
                disk_bytenr, _, _, _ = _EXTENT_REG_STRUCT.unpack_from(
                    payload, _EXTENT_HDR_STRUCT.size
                )
                if disk_bytenr != 0:
                    try:
                        return self.logical_to_physical(disk_bytenr)
                    except KeyError:
                        return None
        return None

    def _read_file_all_small(self, tree_bytenr: int, ino: int, size: int) -> bytes:
        """讀取小型檔案（用於讀取 symlink 目標字串）。"""
        chunks = list(self._iter_inode_chunks(tree_bytenr, ino, size, 65536))
        return b"".join(chunks)[:size]

    def _decompress_extent(
        self,
        comp: int,
        raw: bytes,
        expected_size: int,
    ) -> bytes:
        if comp == _COMP_NONE:
            return raw
        if comp == _COMP_ZLIB:
            return zlib.decompress(raw)
        if comp == _COMP_ZSTD:
            if _zstd is None:
                raise OSError("需要 Python 3.14+（compression.zstd）才能解壓 Btrfs Zstd 壓縮區段")
            # Btrfs 磁碟上的 Zstd 壓縮 extent 會補零對齊至 4 KiB sector 邊界；
            # Python 3.14 的 compression.zstd.decompress() 預設會嘗試連續解壓多幀而撞到尾端補零報錯，
            # 因此必須使用 ZstdDecompressor 單幀解壓並確認 eof=True。
            decompressor = _zstd.ZstdDecompressor()
            out = decompressor.decompress(raw)
            if not decompressor.eof:
                raise OSError("Btrfs Zstd 壓縮區段未完整結束（資料可能截斷）")
            return out
        if comp == _COMP_LZO:
            return _decompress_lzo_btrfs(raw, self.sectorsize, expected_size)
        raise OSError(f"不支援的 Btrfs 壓縮類型：{comp}")

    def _iter_inode_chunks(
        self,
        tree_bytenr: int,
        ino: int,
        file_size: int,
        chunk_size: int,
    ) -> Iterator[bytes]:
        if file_size <= 0:
            return
        with self._lock:
            items = self._search_range(
                tree_bytenr,
                (ino, _KEY_EXTENT_DATA, 0),
                (ino, _KEY_EXTENT_DATA, 0xFFFFFFFFFFFFFFFF),
            )

        cur_pos = 0
        for (_objid, _ktype, file_off), payload in items:
            if cur_pos >= file_size:
                break
            if len(payload) < _EXTENT_HDR_STRUCT.size:
                raise OSError(
                    f"Btrfs inode {ino} 在位移 {file_off} 的 EXTENT_DATA 標頭截斷（len={len(payload)}）"
                )

            # 補齊兩個 extent 之間的稀疏空洞（hole）
            if file_off > cur_pos:
                gap = min(file_off, file_size) - cur_pos
                while gap > 0:
                    z = min(gap, chunk_size)
                    yield b"\x00" * z
                    cur_pos += z
                    gap -= z
                if cur_pos >= file_size:
                    break

            _gen, ram_bytes, comp, enc, _other, ext_type = _EXTENT_HDR_STRUCT.unpack_from(payload, 0)
            if enc != 0:
                raise OSError(f"不支援加密的 Btrfs extent（encryption={enc}）")

            if ext_type == _EXTENT_INLINE:
                inline_raw = payload[_EXTENT_HDR_STRUCT.size :]
                data = self._decompress_extent(comp, inline_raw, ram_bytes)
                # 若 cur_pos > file_off 則裁掉重疊前綴
                skip = max(0, cur_pos - file_off)
                expected_end = min(file_off + ram_bytes, file_size)
                want_inline = max(0, expected_end - cur_pos)
                if skip + want_inline > len(data):
                    raise OSError(
                        f"Btrfs inode {ino} inline extent 解壓長度不足："
                        f"需要 [{skip}:{skip + want_inline}]，實際僅得 {len(data)} bytes"
                    )
                piece = data[skip : skip + want_inline]
                if piece:
                    yield piece
                    cur_pos += len(piece)
                continue

            if ext_type not in (_EXTENT_REG, _EXTENT_PREALLOC):
                raise OSError(f"不支援或損毀的 Btrfs extent 類型：{ext_type}（inode={ino}, off={file_off}）")
            if len(payload) < _EXTENT_HDR_STRUCT.size + _EXTENT_REG_STRUCT.size:
                raise OSError(
                    f"Btrfs inode {ino} 在位移 {file_off} 的 regular extent 結構截斷（len={len(payload)}）"
                )
            disk_bytenr, disk_num_bytes, ext_offset, ext_num_bytes = _EXTENT_REG_STRUCT.unpack_from(
                payload, _EXTENT_HDR_STRUCT.size
            )
            want_end = min(file_off + ext_num_bytes, file_size)
            want_len = max(0, want_end - cur_pos)
            if want_len == 0:
                continue
            extra_skip = max(0, cur_pos - file_off)

            if ext_type == _EXTENT_PREALLOC or disk_bytenr == 0:
                rem = want_len
                while rem > 0:
                    z = min(rem, chunk_size)
                    yield b"\x00" * z
                    cur_pos += z
                    rem -= z
                continue

            if comp == _COMP_NONE:
                # 未壓縮正規 extent：依 chunk_size 分塊串流，零額外記憶體膨脹
                logical_pos = disk_bytenr + ext_offset + extra_skip
                rem = want_len
                while rem > 0:
                    take = min(rem, chunk_size)
                    with self._lock:
                        piece = self._read_logical(logical_pos, take)
                    yield piece
                    logical_pos += take
                    cur_pos += len(piece)
                    rem -= len(piece)
            else:
                # 壓縮正規 extent（Btrfs 單一壓縮 extent 上限為 128 KiB）
                with self._lock:
                    comp_raw = self._read_logical(disk_bytenr, disk_num_bytes)
                decomp = self._decompress_extent(comp, comp_raw, ram_bytes)
                start_in = ext_offset + extra_skip
                if start_in + want_len > len(decomp):
                    raise OSError(
                        f"Btrfs inode {ino} 壓縮區段解壓長度不足："
                        f"需要 [{start_in}:{start_in + want_len}]，實際僅解得 {len(decomp)} bytes"
                    )
                piece = decomp[start_in : start_in + want_len]
                yield piece
                cur_pos += len(piece)

        # 若檔案尾端為稀疏空洞
        if cur_pos < file_size:
            rem = file_size - cur_pos
            while rem > 0:
                z = min(rem, chunk_size)
                yield b"\x00" * z
                rem -= z

    def root_node(self) -> FsNode:
        root_sv = self._subvols[_BTRFS_FS_TREE_OBJECTID]
        return FsNode(
            name="/",
            rel_path="",
            kind=EntryKind.DIR,
            size=0,
            mtime=None,
            mode=0o755,
            link_target=None,
            physical_offset=None,
            inode_key=(_BTRFS_FS_TREE_OBJECTID, root_sv.root_dirid),
            is_subvolume=True,
        )

    def list_dir(self, node: FsNode) -> list[FsNode]:
        if not node.is_browsable_dir:
            return []
        tree_id, dir_ino = node.inode_key
        sv = self._subvols.get(tree_id)
        if sv is None:
            return []

        nodes: list[FsNode] = []
        with self._lock:
            dir_items = self._search_range(
                sv.bytenr,
                (dir_ino, _KEY_DIR_INDEX, 0),
                (dir_ino, _KEY_DIR_INDEX, 0xFFFFFFFFFFFFFFFF),
            )
            for _key, payload in dir_items:
                if len(payload) < _DIR_ITEM_STRUCT.size:
                    continue
                loc_objid, loc_type, _loc_off, _transid, _data_len, name_len, raw_ftype = (
                    _DIR_ITEM_STRUCT.unpack_from(payload, 0)
                )
                name_bytes = payload[_DIR_ITEM_STRUCT.size : _DIR_ITEM_STRUCT.size + name_len]
                name = name_bytes.decode("utf-8", errors="surrogateescape")
                if not name or name in (".", ".."):
                    continue
                rel_path = f"{node.rel_path}/{name}" if node.rel_path else name
                ftype = raw_ftype & 0x7F

                # 子項目是嵌套的 Btrfs Subvolume
                if loc_type == _KEY_ROOT_ITEM:
                    child_sv = self._subvols.get(loc_objid)
                    if child_sv is None:
                        nodes.append(
                            FsNode(
                                name=name,
                                rel_path=rel_path,
                                kind=EntryKind.SPECIAL,
                                size=0,
                                mtime=None,
                                mode=None,
                                link_target=None,
                                physical_offset=None,
                                inode_key=(loc_objid, _BTRFS_FIRST_FREE_OBJECTID),
                                is_subvolume=True,
                                note=f"空的或已刪除的子卷 (subvol id={loc_objid})",
                            )
                        )
                        continue
                    meta = self._get_inode_meta(child_sv.bytenr, child_sv.root_dirid)
                    nodes.append(
                        FsNode(
                            name=name,
                            rel_path=rel_path,
                            kind=EntryKind.DIR,
                            size=0,
                            mtime=meta.mtime if meta else None,
                            mode=(stat_mod.S_IMODE(meta.mode) if meta else 0o755),
                            link_target=None,
                            physical_offset=None,
                            inode_key=(child_sv.root_id, child_sv.root_dirid),
                            is_subvolume=True,
                            note=f"Btrfs Subvolume (id={child_sv.root_id})",
                        )
                    )
                    continue

                meta = self._get_inode_meta(sv.bytenr, loc_objid)
                perm_mode = stat_mod.S_IMODE(meta.mode) if meta else None
                mtime = meta.mtime if meta else None
                size = meta.size if meta else 0
                restricted = bool(
                    meta is not None and meta.uid == 0 and (perm_mode is not None and (perm_mode & 0o004) == 0)
                )

                link_target: Optional[str] = None
                phys_off: Optional[int] = None
                note = ""

                if ftype == _FT_DIR:
                    kind = EntryKind.DIR
                    size = 0
                elif ftype == _FT_REG_FILE:
                    kind = EntryKind.FILE
                    if meta is None:
                        note = "警告：遺失 Btrfs inode 中繼資料"
                    else:
                        phys_off = self._first_extent_physical_offset(sv.bytenr, loc_objid)
                elif ftype == _FT_SYMLINK:
                    kind = EntryKind.SYMLINK
                    try:
                        raw_tgt = self._read_file_all_small(sv.bytenr, loc_objid, min(size, 4096))
                        link_target = raw_tgt.decode("utf-8", errors="surrogateescape")
                    except Exception:
                        link_target = None
                    note = f"符號連結 → {link_target}" if link_target else "符號連結"
                else:
                    kind = EntryKind.SPECIAL
                    ft_names = {
                        _FT_CHRDEV: "字元裝置檔",
                        _FT_BLKDEV: "區塊裝置檔",
                        _FT_FIFO: "FIFO 管線",
                        _FT_SOCK: "Unix Socket",
                    }
                    note = ft_names.get(ftype, f"特殊檔案 (type={ftype})")

                if restricted and not note:
                    note = "原為 root 專屬權限（唯讀映像可直接讀取）"

                nodes.append(
                    FsNode(
                        name=name,
                        rel_path=rel_path,
                        kind=kind,
                        size=size,
                        mtime=mtime,
                        mode=perm_mode,
                        link_target=link_target,
                        physical_offset=phys_off,
                        inode_key=(tree_id, loc_objid),
                        restricted=restricted,
                        note=note,
                    )
                )

        nodes.sort(key=lambda n: (0 if n.is_dir else 1, n.name.lower(), n.name))
        return nodes

    def get_authoritative_size(self, node: FsNode) -> Optional[int]:
        """從 Btrfs FS_TREE 讀取 INODE_ITEM 權威大小；若遺失 inode 中繼資料直接拋出例外。"""
        if not node.is_regular_file:
            return None
        tree_id, ino = node.inode_key
        sv = self._subvols.get(tree_id)
        if sv is None:
            raise FileNotFoundError(f"找不到 Btrfs subvolume {tree_id}（{node.rel_path}）")
        with self._lock:
            meta = self._get_inode_meta(sv.bytenr, ino)
        if meta is None:
            raise FileNotFoundError(
                f"找不到 Btrfs inode {ino} 的 INODE_ITEM 中繼資料（subvol={tree_id}, path={node.rel_path}）"
            )
        return meta.size

    def iter_file_chunks(
        self,
        node: FsNode,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> Iterator[bytes]:
        if not node.is_regular_file:
            raise IsADirectoryError(f"非一般檔案：{node.rel_path}")
        tree_id, ino = node.inode_key
        sv = self._subvols.get(tree_id)
        if sv is None:
            raise FileNotFoundError(f"找不到 Btrfs subvolume {tree_id}")
        with self._lock:
            meta = self._get_inode_meta(sv.bytenr, ino)
        if meta is None:
            raise FileNotFoundError(
                f"找不到 Btrfs inode {ino} 的 INODE_ITEM 中繼資料（subvol={tree_id}, path={node.rel_path}）"
            )
        yield from self._iter_inode_chunks(sv.bytenr, ino, meta.size, chunk_size)
