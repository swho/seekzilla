"""免 root 純 Python FAT12 / FAT16 / FAT32 唯讀檔案系統後端。

特點：
- 直接在 VirtualPartitionDevice 上解析 BPB、FAT 叢集鏈與 VFAT UTF-16 長檔名（LFN）。
- 64 KiB 分頁 LRU 快取 FAT 表，開啟 4 GiB FAT32 僅需數毫秒、不一次讀完數十 MB 的 FAT。
- 真正單層懶載入目錄與連續叢集合併讀取（最高單次 4 MiB）。
- 直接提供首個資料叢集的實體磁區偏移量供排序復原。
"""

from __future__ import annotations

import struct
import threading
from collections import OrderedDict
from datetime import datetime
from typing import Iterator, Optional

from ..partclone import VirtualPartitionDevice
from .base import EntryKind, FsNode, VirtualFilesystem

_ATTR_READ_ONLY = 0x01
_ATTR_HIDDEN = 0x02
_ATTR_SYSTEM = 0x04
_ATTR_VOLUME_ID = 0x08
_ATTR_DIRECTORY = 0x10
_ATTR_ARCHIVE = 0x20
_ATTR_LFN = 0x0F


def _lfn_checksum(short_name_11: bytes) -> int:
    s = 0
    for b in short_name_11:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


def _decode_dos_datetime(date_val: int, time_val: int, tenths: int = 0) -> Optional[float]:
    if date_val == 0:
        return None
    day = date_val & 0x1F
    month = (date_val >> 5) & 0x0F
    year = ((date_val >> 9) & 0x7F) + 1980
    sec = min(59, (time_val & 0x1F) * 2 + (tenths // 100))
    minute = (time_val >> 5) & 0x3F
    hour = (time_val >> 11) & 0x1F
    try:
        # FAT stores local wall time without a time zone, so read it in this
        # process's zone; the browser then shows exactly the stored time.
        return datetime(year, month, day, hour, minute, sec).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _decode_short_name(raw11: bytes, nt_res: int) -> str:
    base_b = raw11[:8].rstrip(b" ")
    ext_b = raw11[8:11].rstrip(b" ")
    if base_b and base_b[0] == 0x05:
        base_b = b"\xE5" + base_b[1:]
    base = base_b.decode("cp437", errors="replace")
    ext = ext_b.decode("cp437", errors="replace")
    if nt_res & 0x08:
        base = base.lower()
    if nt_res & 0x10:
        ext = ext.lower()
    return f"{base}.{ext}" if ext else base


def _extract_lfn_part(entry: bytes) -> str:
    # LFN 每個 32B entry 含 13 個 UTF-16LE 字元：offset 1..11 (5), 14..26 (6), 28..32 (2)
    raw = entry[1:11] + entry[14:26] + entry[28:32]
    chars: list[str] = []
    for i in range(0, 26, 2):
        code = raw[i] | (raw[i + 1] << 8)
        if code == 0x0000 or code == 0xFFFF:
            break
        chars.append(chr(code))
    return "".join(chars)


class FatVirtualFilesystem(VirtualFilesystem):
    fs_type = "vfat"
    supports_posix_metadata = False

    _FAT_PAGE_SIZE = 65536
    _FAT_PAGE_MAX = 64  # 4 MiB FAT 快取上限

    def __init__(self, device: VirtualPartitionDevice) -> None:
        self._device = device
        self._lock = threading.RLock()
        self._fat_pages: OrderedDict[int, bytes] = OrderedDict()

        bpb = device.read(0, 512)
        if len(bpb) < 512:
            raise ValueError("無法讀取 FAT 開機磁區（BPB）")

        self.bytes_per_sector = struct.unpack_from("<H", bpb, 11)[0]
        self.sectors_per_cluster = bpb[13]
        self.reserved_sectors = struct.unpack_from("<H", bpb, 14)[0]
        self.num_fats = bpb[16]
        self.root_entry_count = struct.unpack_from("<H", bpb, 17)[0]
        tot16 = struct.unpack_from("<H", bpb, 19)[0]
        fat_sz16 = struct.unpack_from("<H", bpb, 22)[0]
        tot32 = struct.unpack_from("<I", bpb, 32)[0]

        if self.bytes_per_sector not in (512, 1024, 2048, 4096) or self.sectors_per_cluster == 0:
            raise ValueError(
                f"無效的 FAT BPB 參數：bps={self.bytes_per_sector}, spc={self.sectors_per_cluster}"
            )

        self.total_sectors = tot16 if tot16 != 0 else tot32
        fat_sz32 = struct.unpack_from("<I", bpb, 36)[0] if fat_sz16 == 0 else 0
        self.fat_size_sectors = fat_sz16 if fat_sz16 != 0 else fat_sz32

        self.root_dir_sectors = (
            (self.root_entry_count * 32) + (self.bytes_per_sector - 1)
        ) // self.bytes_per_sector
        self.first_data_sector = (
            self.reserved_sectors + (self.num_fats * self.fat_size_sectors) + self.root_dir_sectors
        )
        data_sectors = self.total_sectors - self.first_data_sector
        self.cluster_count = data_sectors // self.sectors_per_cluster

        if self.cluster_count < 4085:
            self.fat_bits = 12
            self._eoc_min = 0xFF8
        elif self.cluster_count < 65525:
            self.fat_bits = 16
            self._eoc_min = 0xFFF8
        else:
            self.fat_bits = 32
            self._eoc_min = 0x0FFFFFF8

        self.cluster_bytes = self.bytes_per_sector * self.sectors_per_cluster
        self.fat_offset = self.reserved_sectors * self.bytes_per_sector
        self.fat_bytes = self.fat_size_sectors * self.bytes_per_sector
        self.data_offset = self.first_data_sector * self.bytes_per_sector
        self.root_dir_offset = (
            (self.reserved_sectors + self.num_fats * self.fat_size_sectors) * self.bytes_per_sector
        )
        self.root_dir_bytes = self.root_dir_sectors * self.bytes_per_sector

        if self.fat_bits == 32:
            self.root_cluster = struct.unpack_from("<I", bpb, 44)[0] & 0x0FFFFFFF
            bpb_label = bpb[71:82].decode("ascii", errors="replace").strip()
        else:
            self.root_cluster = 0  # FAT12/16 使用固定根目錄區
            bpb_label = bpb[43:54].decode("ascii", errors="replace").strip()

        self._vol_label = "" if bpb_label == "NO NAME" else bpb_label

    @property
    def volume_label(self) -> str:
        return self._vol_label

    def cluster_to_offset(self, cluster: int) -> int:
        return self.data_offset + (cluster - 2) * self.cluster_bytes

    def _read_fat_bytes(self, fat_rel_off: int, length: int) -> bytes:
        out = bytearray()
        cur = fat_rel_off
        end = fat_rel_off + length
        ps = self._FAT_PAGE_SIZE
        while cur < end:
            page_idx = cur // ps
            in_page = cur - page_idx * ps
            take = min(ps - in_page, end - cur)
            page = self._fat_pages.get(page_idx)
            if page is None:
                p_off = self.fat_offset + page_idx * ps
                p_len = min(ps, max(0, self.fat_bytes - page_idx * ps))
                page = self._device.read(p_off, p_len)
                self._fat_pages[page_idx] = page
                while len(self._fat_pages) > self._FAT_PAGE_MAX:
                    self._fat_pages.popitem(last=False)
            else:
                self._fat_pages.move_to_end(page_idx)
            out.extend(page[in_page : in_page + take])
            cur += take
        return bytes(out)

    def _next_cluster(self, cluster: int) -> Optional[int]:
        if cluster < 2 or cluster >= self.cluster_count + 2:
            return None
        if self.fat_bits == 32:
            raw = self._read_fat_bytes(cluster * 4, 4)
            if len(raw) < 4:
                return None
            val = struct.unpack("<I", raw)[0] & 0x0FFFFFFF
        elif self.fat_bits == 16:
            raw = self._read_fat_bytes(cluster * 2, 2)
            if len(raw) < 2:
                return None
            val = struct.unpack("<H", raw)[0]
        else:
            off = cluster + (cluster // 2)
            raw = self._read_fat_bytes(off, 2)
            if len(raw) < 2:
                return None
            v16 = struct.unpack("<H", raw)[0]
            val = (v16 >> 4) if (cluster & 1) else (v16 & 0x0FFF)

        if val < 2 or val >= self._eoc_min:
            return None
        if val >= self.cluster_count + 2:
            return None
        return val

    def _iter_cluster_runs(self, start_cluster: int, max_run_bytes: int) -> Iterator[tuple[int, int]]:
        """產生 (offset_bytes, run_bytes) 連續實體區塊區段，並偵測循環保護。"""
        if start_cluster < 2:
            return
        max_run_clusters = max(1, max_run_bytes // self.cluster_bytes)
        visited: set[int] = set()
        cur: Optional[int] = start_cluster

        while cur is not None:
            if cur in visited:
                break
            run_start = cur
            run_len = 1
            visited.add(cur)
            while run_len < max_run_clusters:
                nxt = self._next_cluster(cur)
                if nxt is None or nxt in visited:
                    cur = None
                    break
                if nxt == cur + 1:
                    visited.add(nxt)
                    cur = nxt
                    run_len += 1
                else:
                    cur = nxt
                    break
            else:
                cur = self._next_cluster(cur)
            yield self.cluster_to_offset(run_start), run_len * self.cluster_bytes

    def _read_dir_raw(self, start_cluster: int) -> bytes:
        if start_cluster == 0 and self.fat_bits in (12, 16):
            return self._device.read(self.root_dir_offset, self.root_dir_bytes)
        chunks: list[bytes] = []
        # 單一目錄安全上限 64 MiB，避免損壞 FAT 鏈耗盡記憶體
        total = 0
        for off, length in self._iter_cluster_runs(start_cluster, 4 * 1024 * 1024):
            chunks.append(self._device.read(off, length))
            total += length
            if total >= 64 * 1024 * 1024:
                break
        return b"".join(chunks)

    def root_node(self) -> FsNode:
        return FsNode(
            name="/",
            rel_path="",
            kind=EntryKind.DIR,
            size=0,
            mtime=None,
            mode=None,
            link_target=None,
            physical_offset=None,
            inode_key=self.root_cluster,
        )

    def list_dir(self, node: FsNode) -> list[FsNode]:
        if not node.is_browsable_dir:
            return []

        with self._lock:
            raw = self._read_dir_raw(int(node.inode_key))

        nodes: list[FsNode] = []
        lfn_parts: dict[int, str] = {}
        lfn_csum: Optional[int] = None

        for off in range(0, len(raw) - 31, 32):
            ent = raw[off : off + 32]
            first = ent[0]
            if first == 0x00:
                break
            if first == 0xE5:
                lfn_parts.clear()
                lfn_csum = None
                continue

            attr = ent[11]
            if (attr & 0x3F) == _ATTR_LFN:
                seq = first & 0x1F
                is_last = bool(first & 0x40)
                csum = ent[13]
                if is_last:
                    lfn_parts.clear()
                    lfn_csum = csum
                if lfn_csum == csum and seq >= 1:
                    lfn_parts[seq] = _extract_lfn_part(ent)
                continue

            if attr & _ATTR_VOLUME_ID:
                if node.rel_path == "" and not self._vol_label:
                    lbl = ent[:11].decode("cp437", errors="replace").strip()
                    if lbl and lbl != "NO NAME":
                        self._vol_label = lbl
                lfn_parts.clear()
                lfn_csum = None
                continue

            short_raw = ent[:11]
            nt_res = ent[12]
            name = ""
            if lfn_parts and lfn_csum == _lfn_checksum(short_raw):
                name = "".join(lfn_parts[k] for k in sorted(lfn_parts.keys()))
            lfn_parts.clear()
            lfn_csum = None

            if not name:
                name = _decode_short_name(short_raw, nt_res)
            if name in (".", ".."):
                continue

            clus_hi = struct.unpack_from("<H", ent, 20)[0] if self.fat_bits == 32 else 0
            clus_lo = struct.unpack_from("<H", ent, 26)[0]
            start_cluster = (clus_hi << 16) | clus_lo
            file_size = struct.unpack_from("<I", ent, 28)[0]
            wrt_time = struct.unpack_from("<H", ent, 22)[0]
            wrt_date = struct.unpack_from("<H", ent, 24)[0]
            mtime = _decode_dos_datetime(wrt_date, wrt_time)

            is_dir = bool(attr & _ATTR_DIRECTORY)
            rel_path = f"{node.rel_path}/{name}" if node.rel_path else name
            phys_off = (
                self.cluster_to_offset(start_cluster)
                if (not is_dir and start_cluster >= 2)
                else None
            )

            nodes.append(
                FsNode(
                    name=name,
                    rel_path=rel_path,
                    kind=EntryKind.DIR if is_dir else EntryKind.FILE,
                    size=0 if is_dir else file_size,
                    mtime=mtime,
                    mode=None,
                    link_target=None,
                    physical_offset=phys_off,
                    inode_key=start_cluster,
                )
            )

        nodes.sort(key=lambda n: (0 if n.is_dir else 1, n.name.lower(), n.name))
        return nodes

    def iter_file_chunks(
        self,
        node: FsNode,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> Iterator[bytes]:
        if not node.is_regular_file:
            raise IsADirectoryError(f"非一般檔案：{node.rel_path}")
        remaining = node.size
        if remaining <= 0:
            return
        start_cluster = int(node.inode_key)
        if start_cluster < 2:
            # 0-cluster 檔案但 size > 0（異常情況）：補零以防崩潰
            yield b"\x00" * remaining
            return

        with self._lock:
            runs = list(self._iter_cluster_runs(start_cluster, chunk_size))

        for off, length in runs:
            if remaining <= 0:
                break
            take = min(length, remaining)
            data = self._device.read(off, take)
            if not data:
                break
            yield data
            remaining -= len(data)
