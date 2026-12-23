"""免 root 純 Python NTFS 唯讀檔案系統後端（基於 dissect.ntfs）。

特點：
- 直接在 VirtualPartitionDevice 上解析 NTFS，完全免 root、免 FUSE、免掃描整顆 $MFT。
- 展開目錄時僅讀取該目錄之 $INDEX_ROOT / $INDEX_ALLOCATION 中的 $FILE_NAME 項目，
  完全不 dereference 子項目的 $MFT 記錄。
- 自動過濾重複的 8.3 DOS 短檔名（優先保留 Win32 / POSIX 長檔名）。
- 嚴格識別並標註 symlink、Windows junction / mount point、OneDrive 雲端佔位符、
  AppExecLink 與 Windows WOF (CompactOS) 外部壓縮檔；絕不跟隨任何 reparse point 目錄，
  亦絕不將 WOF 檔案無聲輸出成全零檔。
- 避開 dissect.ntfs 3.16 CompressedRunlistStream._read() 在檔案大小為 4096 整數倍時
  提前 break 導致未解壓 LZNT1 的無聲損毀臭蟲：對壓縮串流一律使用
  rec.open(allocated=True)（或以 compression_unit_size 向上對齊）再嚴格截斷至真實大小，
  並驗證實際讀出位元組數與權威 $DATA 大小完全相符。
"""

from __future__ import annotations

import struct
import threading
from collections import OrderedDict
from datetime import timezone
from typing import Callable, Iterator, NamedTuple, Optional, Sequence

from dissect.ntfs import NTFS
from dissect.ntfs.c_ntfs import (
    ATTRIBUTE_FLAG_COMPRESSION_MASK,
    ATTRIBUTE_FLAG_ENCRYPTED,
    ATTRIBUTE_TYPE_CODE,
    FILE_RECORD_SEGMENT_IN_USE,
)
from dissect.ntfs.mft import MftRecord
from dissect.ntfs.stream import CompressedRunlistStream
from dissect.ntfs.util import apply_fixup

from ..partclone import VirtualPartitionDevice
from .base import PAGE_SIZE, DeviceFileAdapter, EntryKind, FsNode, VirtualFilesystem, memory_budget

_REPARSE_TAG_WOF = 0x80000017
_REPARSE_TAG_APPEXECLINK = 0x8000001B
_FILE_ATTRIBUTE_ENCRYPTED = 0x4000
_NS_POSIX = 0
_NS_WIN32 = 1
_NS_DOS = 2
_NS_WIN32_AND_DOS = 3

# 已驗證 MFT 記錄的 (authoritative_size, physical_offset) 快取上限（每筆約 200 bytes；
# 262,144 筆約 50 MiB 上限，可容納 20 萬+ 檔案批次從 sort 到 copy 階段的全量命中）
NTFS_META_CACHE_MAX_ENTRIES = 262144

# prepare_files()／prepare_dirs() 預先載入資料的記憶體上限；超過後其餘項目照原方式逐筆讀取
NTFS_PREPARED_MAX_BYTES = 256 * 1024 * 1024
# 分散檔案的片段：提前保留在記憶體的總量與單檔上限
NTFS_SIDE_READ_MAX_BYTES = 512 * 1024 * 1024
NTFS_SIDE_READ_MAX_FILE_BYTES = 16 * 1024 * 1024
_PREPARED_ENTRY_OVERHEAD = 160  # dict 項目與物件標頭的估計值
# 讀取 $MFT 時合併相鄰記錄：間隔不超過此筆數、單次不超過此大小
_MFT_MERGE_GAP_RECORDS = 64
_MFT_WINDOW_BYTES = 1024 * 1024
_INDEX_WINDOW_BYTES = 1024 * 1024


class _PlainFile(NamedTuple):
    """「單純」檔案的資料位置：單一未壓縮、未加密、非稀疏的無名 $DATA，且沒有任何特殊屬性。"""

    size: int
    valid_len: int
    runs: tuple[tuple[int, int], ...]  # (LCN, cluster 數)；resident 時為空
    resident: Optional[bytes]


_ATTR_HEAD = struct.Struct("<IIBBHHH")
_NONRES_HEAD = struct.Struct("<qqHB5xqqq")
# 允許出現在「單純」檔案的屬性：STANDARD_INFORMATION、FILE_NAME、OBJECT_ID、SECURITY_DESCRIPTOR、
# DATA、EA_INFORMATION、EA。其餘（ATTRIBUTE_LIST、REPARSE_POINT、LOGGED_UTILITY_STREAM…）一律走完整解析。
_PLAIN_ATTRS = frozenset((0x10, 0x30, 0x40, 0x50, 0x80, 0xD0, 0xE0))


def _parse_runs(rec: bytes, pos: int, end: int) -> Optional[tuple[tuple[int, int], ...]]:
    """解析 mapping pairs；含稀疏區段或任何異常時回傳 None。"""
    runs = []
    lcn = 0
    while pos < end:
        head = rec[pos]
        if head == 0:
            return tuple(runs)
        n_len, n_off = head & 0x0F, head >> 4
        nxt = pos + 1 + n_len + n_off
        if not n_len or not n_off or n_len > 8 or n_off > 8 or nxt > end:
            return None
        count = int.from_bytes(rec[pos + 1 : pos + 1 + n_len], "little")
        lcn += int.from_bytes(rec[pos + 1 + n_len : nxt], "little", signed=True)
        if count <= 0 or lcn < 0:
            return None
        runs.append((lcn, count))
        pos = nxt
    return None


def parse_plain_file(
    raw: bytes, expected_seq: Optional[int], cluster_size: int, device_size: int
) -> Optional[_PlainFile]:
    """快速解析一筆 MFT 記錄。只要不是完全單純、完全一致的一般檔案就回傳 None，交由完整解析處理。"""
    try:
        if raw[:4] != b"FILE":
            return None
        rec = apply_fixup(raw)
        seq, _links, pos, flags, used, allocated = struct.unpack_from("<HHHHII", rec, 0x10)
        if flags != FILE_RECORD_SEGMENT_IN_USE or used > len(rec) or allocated != len(rec):
            return None
        if expected_seq is not None and seq != expected_seq:
            return None
        if rec[0x20:0x28] != bytes(8):  # 延伸記錄（屬於另一個檔案）
            return None
        found: Optional[_PlainFile] = None
        while True:
            if struct.unpack_from("<I", rec, pos)[0] == 0xFFFFFFFF:
                return found
            kind, length, nonres, name_len, _name_off, aflags, _inst = _ATTR_HEAD.unpack_from(rec, pos)
            end = pos + length
            if length < 24 or end > used or kind not in _PLAIN_ATTRS:
                return None
            if not nonres:
                v_len, v_off = struct.unpack_from("<IH", rec, pos + 16)
                if v_off < 24 or v_off + v_len > length:
                    return None
            if kind == 0x10:
                if nonres or v_len < 36:
                    return None
                if struct.unpack_from("<I", rec, pos + v_off + 32)[0] & _FILE_ATTRIBUTE_ENCRYPTED:
                    return None
            elif kind == 0x80:
                if aflags & ATTRIBUTE_FLAG_ENCRYPTED:
                    return None
                if name_len == 0:
                    if found is not None or aflags:
                        return None
                    if not nonres:
                        found = _PlainFile(v_len, v_len, (), rec[pos + v_off : pos + v_off + v_len])
                    else:
                        if length < 64:
                            return None
                        low, high, map_off, cunit, alloc, size, valid = _NONRES_HEAD.unpack_from(rec, pos + 16)
                        if not 64 <= map_off < length:
                            return None
                        runs = _parse_runs(rec, pos + map_off, end)
                        if runs is None or low != 0 or cunit != 0 or not 0 <= valid or size < 0:
                            return None
                        clusters = sum(count for _lcn, count in runs)
                        if clusters != high + 1 or clusters * cluster_size < size or alloc < size:
                            return None
                        if any((lcn + count) * cluster_size > device_size for lcn, count in runs):
                            return None
                        found = _PlainFile(size, min(valid, size), runs, None)
            pos = end
    except (struct.error, ValueError, IndexError):
        return None



def _dt_to_epoch(dt) -> Optional[float]:
    if dt is None:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _file_ref_from_index_entry(idx_entry) -> tuple[int, int]:
    ref = idx_entry.header.FileReference
    seg = int(ref.SegmentNumberLowPart) | (int(ref.SegmentNumberHighPart) << 32)
    seq = int(ref.SequenceNumber)
    return seg, seq


def _parse_inode_key(inode_key) -> tuple[int, Optional[int]]:
    if isinstance(inode_key, tuple) and len(inode_key) == 2:
        seg, seq = inode_key
        return int(seg), (None if seq is None else int(seq))
    return int(inode_key), None


def _get_reparse_tag_from_record(rec: MftRecord) -> Optional[int]:
    """讀取 $REPARSE_POINT 的 tag（fail-closed：若 reparse point 屬性毀損則拋出例外）。"""
    rp = rec.attributes.get(ATTRIBUTE_TYPE_CODE.REPARSE_POINT)
    if not rp:
        return None
    return int(rp[0].tag)


def _default_data_is_all_sparse(rec: MftRecord) -> bool:
    """檢查預設無名 $DATA 串流是否全部由稀疏空洞構成（fail-closed：異常時拋出例外）。"""
    if rec.resident:
        return False
    runs = rec.dataruns()
    if not runs:
        return True
    return all(lcn is None for lcn, _cnt in runs)


def _get_sorted_nonresident_default_data_attrs(rec: MftRecord) -> list:
    attrs = rec.attributes.find("", ATTRIBUTE_TYPE_CODE.DATA)
    if not attrs or attrs.header.resident:
        return []
    return sorted(
        (a for a in attrs if not a.header.resident),
        key=lambda a: a.header.lowest_vcn,
    )


def _default_data_is_compressed(rec: MftRecord) -> bool:
    """檢查預設無名 $DATA 串流是否帶有 NTFS LZNT1 壓縮旗標（fail-closed：異常時拋出例外）。"""
    stream_attrs = _get_sorted_nonresident_default_data_attrs(rec)
    if not stream_attrs:
        return False
    return bool(stream_attrs[0].header.flags & ATTRIBUTE_FLAG_COMPRESSION_MASK)


def _default_data_is_encrypted(rec: MftRecord) -> bool:
    """檢查檔案或預設無名 $DATA 串流是否帶有 NTFS EFS 加密旗標（fail-closed）。"""
    attrs = rec.attributes.find("", ATTRIBUTE_TYPE_CODE.DATA)
    if attrs:
        for a in attrs:
            if int(a.header.flags) & ATTRIBUTE_FLAG_ENCRYPTED:
                return True
    std_infos = rec.attributes.get(ATTRIBUTE_TYPE_CODE.STANDARD_INFORMATION)
    if std_infos:
        for si in std_infos:
            si_attr = getattr(si, "attr", None)
            file_attrs = getattr(si_attr, "FileAttributes", 0) if si_attr is not None else 0
            if int(file_attrs) & _FILE_ATTRIBUTE_ENCRYPTED:
                return True
    return False


def _default_data_valid_data_length(rec: MftRecord, real_size: int) -> int:
    """讀取預設無名 $DATA 的 ValidDataLength（VDL）；超過 VDL 至 FileSize 區段依法應為全零。"""
    if real_size <= 0:
        return 0
    attrs = rec.attributes.find("", ATTRIBUTE_TYPE_CODE.DATA)
    if not attrs:
        raise OSError("NTFS MFT 記錄缺少預設 $DATA 屬性")
    if attrs.header.resident:
        return real_size
    stream_attrs = _get_sorted_nonresident_default_data_attrs(rec)
    if not stream_attrs:
        raise OSError("NTFS 非駐留預設 $DATA 缺少資料段")
    first_hdr = stream_attrs[0].header
    if first_hdr.lowest_vcn not in (0, None):
        raise OSError(f"NTFS 預設 $DATA 首段 lowest_vcn 異常：{first_hdr.lowest_vcn}")

    if hasattr(first_hdr, "valid_data_length") and first_hdr.valid_data_length is not None:
        vdl = int(first_hdr.valid_data_length)
    else:
        raw_hdr = getattr(first_hdr, "header", None)
        form = getattr(raw_hdr, "Form", None)
        nonres = getattr(form, "Nonresident", None)
        if nonres is None or not hasattr(nonres, "ValidDataLength"):
            raise OSError("無法讀取 NTFS 非駐留 $DATA 的 ValidDataLength 欄位")
        vdl = int(nonres.ValidDataLength)

    if vdl < 0:
        raise OSError(f"NTFS ValidDataLength 為負值：{vdl}")
    return min(vdl, real_size)


class NtfsVirtualFilesystem(VirtualFilesystem):
    fs_type = "ntfs"
    supports_posix_metadata = False

    def __init__(self, device: VirtualPartitionDevice, *, show_system_meta: bool = False) -> None:
        self._device = device
        self._show_system_meta = show_system_meta
        self._lock = threading.RLock()
        self._adapter = DeviceFileAdapter(device)
        self._ntfs = NTFS(self._adapter)
        self._cluster_size = int(self._ntfs.cluster_size)
        self._vol_label = str(self._ntfs.volume_name or "").strip()
        self._meta_cache: OrderedDict[tuple[int, Optional[int]], tuple[int, Optional[int]]] = OrderedDict()
        self._meta_cache_max = NTFS_META_CACHE_MAX_ENTRIES
        # 預先載入：(segment, sequence) -> _PlainFile；segment -> 原始 MFT 記錄（需完整解析者）
        self._plain: dict[tuple[int, Optional[int]], _PlainFile] = {}
        self._raw_records: dict[int, bytes] = {}
        self._prepared_bytes = 0
        self._prepared_max = NTFS_PREPARED_MAX_BYTES
        self._side: dict[tuple[int, int], Optional[bytes]] = {}  # 已規劃的片段 -> 內容（尚未讀到時為 None）

    @property
    def volume_label(self) -> str:
        return self._vol_label

    def close(self) -> None:
        with self._lock:
            cache = self.__dict__.get("_meta_cache")
            if cache is not None:
                cache.clear()
            self.release_prepared()

    # --- 批次預先載入（只改變讀取順序，內容與驗證規則不變） ---

    def release_prepared(self) -> None:
        with self._lock:
            self._plain = {}
            self._raw_records = {}
            self._prepared_bytes = 0
            self._side = {}
            if self._device is not None:
                self._device.exact_reads = False
            if self._adapter is not None:
                self._adapter.pages = {}

    def _plain_file(self, node: FsNode) -> Optional[_PlainFile]:
        plain = self.__dict__.get("_plain")
        return plain.get(_parse_inode_key(node.inode_key)) if plain else None

    def _mft_get_locked(self, seg: int) -> MftRecord:
        """等同 self._ntfs.mft.get(seg)，但優先使用已預先載入的原始記錄。"""
        raw = self.__dict__.get("_raw_records", {}).get(seg)
        if raw is None:
            return self._ntfs.mft.get(seg)
        rec = MftRecord.from_bytes(raw, self._ntfs)
        rec.segment = seg
        rec.offset = seg * len(raw)
        return rec

    def _iter_mft_records(self, segs: Sequence[int]) -> Iterator[tuple[int, Optional[bytes]]]:
        """依序讀取已排序的 MFT 記錄，相鄰者合併為一次讀取；讀不到時該筆為 None。"""
        size = int(self._ntfs._record_size)
        i = 0
        while i < len(segs):
            j = i
            while (
                j + 1 < len(segs)
                and segs[j + 1] - segs[j] <= _MFT_MERGE_GAP_RECORDS
                and (segs[j + 1] - segs[i] + 1) * size <= _MFT_WINDOW_BYTES
            ):
                j += 1
            try:
                with self._lock:
                    fh = self._ntfs.mft.fh
                    fh.seek(segs[i] * size)
                    blob = fh.read((segs[j] - segs[i] + 1) * size)
            except Exception:
                blob = b""  # 稍後逐檔讀取時會得到（並回報）真正的錯誤
            for seg in segs[i : j + 1]:
                off = (seg - segs[i]) * size
                raw = bytes(blob[off : off + size])
                yield seg, raw if len(raw) == size else None
            i = j + 1

    def _keep_locked(self, store: dict, key, value, nbytes: int) -> bool:
        cost = nbytes + _PREPARED_ENTRY_OVERHEAD
        if self._prepared_bytes + cost > self._prepared_max:
            return False
        if key not in store:
            self._prepared_bytes += cost
        store[key] = value
        return True

    def prepare_files(self, nodes: Sequence[FsNode], step_cb: Optional[Callable[[int], None]] = None) -> None:
        self._device.exact_reads = True
        self._prepared_max = memory_budget(NTFS_PREPARED_MAX_BYTES)
        want: dict[int, Optional[int]] = {}
        for node in nodes:
            if node.is_regular_file:
                seg, seq = _parse_inode_key(node.inode_key)
                want[seg] = seq
        device_size = int(self._device.device_size)
        for done, (seg, raw) in enumerate(self._iter_mft_records(sorted(want)), start=1):
            if raw is not None:
                plain = parse_plain_file(raw, want[seg], self._cluster_size, device_size)
                with self._lock:
                    if plain is not None:
                        cost = len(plain.resident or b"") + 64 * len(plain.runs) + 120
                        self._keep_locked(self._plain, (seg, want[seg]), plain, cost)
                    else:
                        self._keep_locked(self._raw_records, seg, raw, len(raw))
            if step_cb is not None and done % 256 == 0:
                step_cb(done)

    def prepare_dirs(self, nodes: Sequence[FsNode], step_cb: Optional[Callable[[int], None]] = None) -> None:
        self.release_prepared()  # 只保留目前這一層
        self._device.exact_reads = True
        self._prepared_max = memory_budget(NTFS_PREPARED_MAX_BYTES)
        segs = sorted({_parse_inode_key(n.inode_key)[0] for n in nodes if n.is_browsable_dir})
        spans: list[tuple[int, int]] = []
        for done, (seg, raw) in enumerate(self._iter_mft_records(segs), start=1):
            if raw is None:
                continue
            with self._lock:
                if not self._keep_locked(self._raw_records, seg, raw, len(raw)):
                    break
                try:
                    attrs = self._mft_get_locked(seg).attributes.find("$I30", ATTRIBUTE_TYPE_CODE.INDEX_ALLOCATION)
                    for lcn, count in attrs.dataruns() if attrs else ():
                        if lcn is not None and lcn >= 0:
                            spans.append((int(lcn) * self._cluster_size, int(count) * self._cluster_size))
                except Exception:
                    pass  # list_dir() 會回報真正的錯誤
            if step_cb is not None and done % 64 == 0:
                step_cb(done)
        spans.sort()
        i = 0
        while i < len(spans):
            start, end = spans[i][0], sum(spans[i])
            i += 1
            while i < len(spans) and spans[i][0] <= end + 65536 and sum(spans[i]) - start <= _INDEX_WINDOW_BYTES:
                end = max(end, sum(spans[i]))
                i += 1
            for pos in range(start - start % PAGE_SIZE, end, _INDEX_WINDOW_BYTES):
                if self._prepared_bytes > self._prepared_max:
                    return
                if step_cb is not None:
                    step_cb(0)
                try:
                    blob = self._device.read(pos, min(_INDEX_WINDOW_BYTES, end - pos))
                except Exception:
                    continue
                pages = {pos + k: blob[k : k + PAGE_SIZE] for k in range(0, len(blob) - PAGE_SIZE + 1, PAGE_SIZE)}
                with self._lock:
                    self._adapter.pages.update(pages)
                    self._prepared_bytes += len(blob)

    def _extents(self, plain: _PlainFile) -> list[tuple[int, int]]:
        """有效資料的 [(裝置位移, 長度)]，依檔案內順序。"""
        out = []
        left = plain.valid_len
        for lcn, count in plain.runs:
            n = min(left, count * self._cluster_size)
            if n > 0:
                out.append((lcn * self._cluster_size, n))
            left -= n
        return out

    def plan_side_reads(self, nodes: Sequence[FsNode]) -> dict[object, tuple[int, list[tuple[int, int]]]]:
        """依磁碟順序掃過一次時，先經過的片段先保留，讀到檔案最後一個片段的位置再復原整個檔案。

        否則每個片段都要讓硬碟回頭，並重讀、重解壓整個 4 MiB 壓縮區塊。小檔案優先，總量有上限。
        """
        found = []
        for node in nodes:
            plain = self._plain_file(node)
            if plain is not None and len(plain.runs) > 1:
                extents = sorted(self._extents(plain))
                early = extents[:-1]
                nbytes = sum(n for _off, n in early)
                if 0 < nbytes <= NTFS_SIDE_READ_MAX_FILE_BYTES:
                    found.append((nbytes, extents[-1][0], early, node.inode_key))
        found.sort(key=lambda f: f[:2])
        out: dict[object, tuple[int, list[tuple[int, int]]]] = {}
        budget = memory_budget(NTFS_SIDE_READ_MAX_BYTES)
        for nbytes, last, early, key in found:
            if budget < nbytes:
                break
            if key not in out:
                budget -= nbytes
                out[key] = (last, early)
        with self._lock:
            self._side = {ext: None for _last, early in out.values() for ext in early}
        return out

    def keep_extent(self, offset: int, length: int) -> None:
        data = self._device.read(offset, length)
        with self._lock:
            if len(data) == length and (offset, length) in self._side:
                self._side[(offset, length)] = data

    def get_extent_ranges(self, offset: int, length: int) -> list:
        locate = getattr(self._device, "source_ranges", None)
        return (locate(offset, length) or []) if locate is not None else []

    def get_source_ranges(self, node: FsNode, max_piece: int) -> Optional[Iterator[tuple[int, list]]]:
        plain = self._plain_file(node)
        locate = getattr(self._device, "source_ranges", None)
        if locate is None:
            return None
        if plain is None:
            return self._special_file_ranges(node, locate, max_piece)

        def _pieces() -> Iterator[tuple[int, list]]:
            for pos, run_left in self._extents(plain):
                if (pos, run_left) in self._side:  # 屆時已保留在記憶體
                    yield run_left, []
                    continue
                while run_left > 0:
                    n = min(run_left, max_piece)
                    yield n, locate(pos, n) or []
                    pos += n
                    run_left -= n

        return _pieces()

    def _special_file_ranges(
        self, node: FsNode, locate: Callable, max_piece: int
    ) -> Optional[Iterator[tuple[int, list]]]:
        """NTFS 壓縮、稀疏等需完整解析的檔案：只供預讀參考，實際內容仍由完整解析讀取。"""
        seg = _parse_inode_key(node.inode_key)[0]
        if seg not in self.__dict__.get("_raw_records", {}):
            return None
        try:
            with self._lock:
                runs = self._mft_get_locked(seg).attributes.find("", ATTRIBUTE_TYPE_CODE.DATA).dataruns()
        except Exception:
            return None

        def _pieces() -> Iterator[tuple[int, list]]:
            for lcn, count in runs:
                left = int(count) * self._cluster_size
                pos = None if lcn is None or lcn < 0 else int(lcn) * self._cluster_size
                if pos is None:  # 空洞：檔案內容前進，但沒有東西要讀
                    yield left, []
                    continue
                while left > 0:
                    n = min(left, max_piece)
                    yield n, locate(pos, n) or []
                    pos += n
                    left -= n

        return _pieces()

    def _iter_plain_chunks(self, node: FsNode, plain: _PlainFile, chunk_size: int) -> Iterator[bytes]:
        """讀取單純檔案：結果與完整解析相同（VDL 之後補零、長度不符即報錯）。"""
        if plain.resident is not None:
            if plain.resident:
                yield plain.resident
            return
        parts: list[bytes] = []
        room = chunk_size
        side = self.__dict__.get("_side") or {}
        for start, run_left in self._extents(plain):
            pos = start
            kept = side.pop((start, run_left), None)
            while run_left > 0:
                n = min(run_left, room)
                piece = kept[pos - start : pos - start + n] if kept is not None else self._device.read(pos, n)
                if len(piece) != n:
                    raise IOError(
                        f"NTFS 檔案 '{node.rel_path}' 讀取長度不符：於位移 {pos} 預期 {n} bytes，實際讀得 {len(piece)} bytes"
                    )
                parts.append(piece)
                pos += n
                run_left -= n
                room -= n
                if room == 0:
                    yield parts[0] if len(parts) == 1 else b"".join(parts)
                    parts, room = [], chunk_size
        if parts:
            yield parts[0] if len(parts) == 1 else b"".join(parts)
        zero_tail = plain.size - plain.valid_len
        while zero_tail > 0:
            z = min(zero_tail, chunk_size)
            yield bytes(z)
            zero_tail -= z

    # --- 已驗證 MFT 中繼資料快取 ---

    def _meta_cache_locked(self) -> OrderedDict[tuple[int, Optional[int]], tuple[int, Optional[int]]]:
        # 允許以 object.__new__ 建立的測試替身（未經 __init__）亦可安全使用快取
        cache = self.__dict__.get("_meta_cache")
        if cache is None:
            cache = OrderedDict()
            self._meta_cache = cache
        return cache

    def _first_physical_offset_from_record(self, rec: MftRecord) -> Optional[int]:
        if rec.resident:
            return None
        for lcn, _length in rec.dataruns():
            if lcn is not None and lcn >= 0:
                return int(lcn) * self._cluster_size
        return None

    def _get_file_meta_locked(self, node: FsNode) -> tuple[int, Optional[int]]:
        """回傳 (authoritative_size, physical_offset)；僅在 MFT 記錄通過完整驗證後才寫入快取。

        快取鍵包含 SequenceNumber，因此被重複使用的 MFT segment 不會誤用舊資料；
        驗證失敗（未使用中、序號不符、$ATTRIBUTE_LIST 延伸記錄異常）絕不快取，每次呼叫都會重新拋出。
        映像為唯讀，已驗證記錄於工作階段期間不會改變。
        """
        seg, seq = _parse_inode_key(node.inode_key)
        key = (seg, seq)
        cache = self._meta_cache_locked()
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
            return hit
        rec = self._get_validated_record_locked(node.inode_key, node.rel_path)
        size = int(rec.size())
        try:
            phys = self._first_physical_offset_from_record(rec)
        except Exception:
            phys = None
        entry = (size, phys)
        cache[key] = entry
        limit = int(self.__dict__.get("_meta_cache_max", NTFS_META_CACHE_MAX_ENTRIES))
        while len(cache) > max(1, limit):
            cache.popitem(last=False)
        return entry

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
            inode_key=(5, None),  # NTFS 根目錄固定為 MFT segment 5
        )

    def _validate_extension_records_locked(
        self, base_rec: MftRecord, base_seg: int, base_seq: int, rel_path: str
    ) -> None:
        """若記錄帶有 $ATTRIBUTE_LIST，驗證每筆延伸 MFT 記錄的 IN_USE、序號與 BaseFileRecordSegment。"""
        attrs_obj = getattr(base_rec, "attributes", None)
        if attrs_obj is None:
            return
        attr_lists = attrs_obj.get(ATTRIBUTE_TYPE_CODE.ATTRIBUTE_LIST)
        if not attr_lists:
            return

        seen_ext: set[tuple[int, int]] = set()
        for al in attr_lists:
            entries = getattr(al, "entries", None)
            if not entries:
                continue
            for entry in entries:
                ref = getattr(entry, "SegmentReference", None)
                if ref is None:
                    raise OSError(f"NTFS MFT 記錄 {base_seg} ('{rel_path}') 的 $ATTRIBUTE_LIST 項目缺少 SegmentReference")
                ext_seg = int(ref.SegmentNumberLowPart) | (int(ref.SegmentNumberHighPart) << 32)
                ext_seq = int(ref.SequenceNumber)
                if ext_seg == 0:
                    continue
                if ext_seg == base_seg:
                    if ext_seq != 0 and ext_seq != base_seq:
                        raise OSError(
                            f"NTFS MFT 記錄 {base_seg} ('{rel_path}') 的 $ATTRIBUTE_LIST 自參照序號不符"
                            f"（entry={ext_seq}，base={base_seq}）"
                        )
                    continue
                key = (ext_seg, ext_seq)
                if key in seen_ext:
                    continue
                seen_ext.add(key)

                ext_rec = self._ntfs.mft.get(ext_seg)
                ext_hdr = getattr(ext_rec, "header", None)
                if ext_hdr is None:
                    raise OSError(
                        f"NTFS 延伸 MFT 記錄 {ext_seg}（屬於 {base_seg} '{rel_path}'）缺少有效標頭"
                    )
                ext_flags = int(ext_hdr.Flags)
                if not (ext_flags & FILE_RECORD_SEGMENT_IN_USE):
                    raise OSError(
                        f"NTFS 延伸 MFT 記錄 {ext_seg}（屬於 {base_seg} '{rel_path}'）未標記為使用中"
                        f" (Flags=0x{ext_flags:x})"
                    )
                actual_ext_seq = int(ext_hdr.SequenceNumber)
                if ext_seq != 0 and actual_ext_seq != ext_seq:
                    raise OSError(
                        f"NTFS 延伸 MFT 記錄 {ext_seg}（屬於 {base_seg} '{rel_path}'）序號不符"
                        f"（AttributeList={ext_seq}，MFT={actual_ext_seq}）"
                    )
                bref = getattr(ext_hdr, "BaseFileRecordSegment", None)
                if bref is None:
                    raise OSError(
                        f"NTFS 延伸 MFT 記錄 {ext_seg}（屬於 {base_seg} '{rel_path}'）缺少 BaseFileRecordSegment"
                    )
                bref_seg = int(bref.SegmentNumberLowPart) | (int(bref.SegmentNumberHighPart) << 32)
                bref_seq = int(bref.SequenceNumber)
                if bref_seg != base_seg or (bref_seq != 0 and bref_seq != base_seq):
                    raise OSError(
                        f"NTFS 延伸 MFT 記錄 {ext_seg}（屬於 {base_seg} '{rel_path}'）"
                        f"BaseFileRecordSegment 不符（指向 ({bref_seg}, {bref_seq})，預期 ({base_seg}, {base_seq})）"
                    )

    def _get_validated_record_locked(self, inode_key, rel_path: str) -> MftRecord:
        """取得 MFT 記錄並嚴格驗證 IN_USE 旗標、SequenceNumber 與 $ATTRIBUTE_LIST 延伸記錄。"""
        seg, expected_seq = _parse_inode_key(inode_key)
        rec = self._mft_get_locked(seg)
        hdr = getattr(rec, "header", None)
        if hdr is None:
            raise OSError(f"NTFS MFT 記錄 {seg} ('{rel_path}') 缺少有效標頭")
        flags = int(hdr.Flags)
        if not (flags & FILE_RECORD_SEGMENT_IN_USE):
            raise OSError(
                f"NTFS MFT 記錄 {seg} ('{rel_path}') 未標記為使用中 (Flags=0x{flags:x})，"
                "檔案可能已刪除或來源磁區未正常卸載"
            )
        actual_seq = int(hdr.SequenceNumber)
        if expected_seq is not None and actual_seq != expected_seq:
            raise OSError(
                f"NTFS MFT 記錄 {seg} ('{rel_path}') 序號不符"
                f"（目錄索引={expected_seq}，MFT={actual_seq}），"
                "記錄可能已被其他檔案重複使用"
            )
        self._validate_extension_records_locked(rec, seg, actual_seq, rel_path)
        return rec

    def get_authoritative_size(self, node: FsNode) -> Optional[int]:
        """從目標 $MFT 的預設 $DATA 讀取權威檔案大小（避免目錄 $FILE_NAME 大小過期）。"""
        if not node.is_regular_file:
            return None
        plain = self._plain_file(node)
        if plain is not None:
            return plain.size
        with self._lock:
            size, _phys = self._get_file_meta_locked(node)
            return size

    def get_physical_offset(self, node: FsNode) -> Optional[int]:
        """按需從 $MFT 記錄讀取首個實體 cluster 偏移量（僅在復原排序時呼叫，結果與權威大小一併快取）。"""
        if node.physical_offset is not None:
            return node.physical_offset
        if not node.is_regular_file:
            return None
        plain = self._plain_file(node)
        if plain is not None:
            return plain.runs[0][0] * self._cluster_size if plain.runs else None
        try:
            with self._lock:
                _size, phys = self._get_file_meta_locked(node)
                return phys
        except Exception:
            return None

    def _build_node_from_index_entry(
        self,
        idx_entry,
        name: str,
        seg: int,
        seq: int,
        parent_rel: str,
    ) -> FsNode:
        """完全依據 $INDEX_ENTRY 內的 $FILE_NAME 建構 FsNode（零 MFT dereference）。"""
        fn = idx_entry.attribute
        rel_path = f"{parent_rel}/{name}" if parent_rel else name
        mtime = _dt_to_epoch(getattr(fn, "last_modification_time", None))

        is_dir = False
        try:
            is_dir = bool(fn.is_dir())
        except Exception:
            is_dir = False

        is_reparse = False
        try:
            is_reparse = bool(fn.is_reparse_point())
        except Exception:
            is_reparse = False

        raw_file_attrs = int(getattr(getattr(fn, "attr", None), "FileAttributes", 0) or 0)
        is_encrypted = bool(raw_file_attrs & _FILE_ATTRIBUTE_ENCRYPTED)

        kind = EntryKind.DIR if is_dir else EntryKind.FILE
        link_target: Optional[str] = None
        note = ""
        restricted = False
        size = 0

        if is_reparse:
            rp_tag = getattr(getattr(fn, "attr", None), "ReparsePointTag", None)
            if fn.is_symlink():
                kind = EntryKind.SYMLINK
                note = "符號連結（不跟隨）"
            elif fn.is_mount_point():
                kind = EntryKind.JUNCTION
                note = "Windows Junction（不跟隨）"
            elif fn.is_cloud_file():
                kind = EntryKind.SPECIAL
                restricted = True
                note = "OneDrive 雲端佔位符（本機無完整資料）"
            elif rp_tag == _REPARSE_TAG_APPEXECLINK:
                kind = EntryKind.SPECIAL
                note = "Windows AppExecLink 重新剖析點"
            elif rp_tag == _REPARSE_TAG_WOF and not is_dir:
                kind = EntryKind.FILE
                restricted = True
                note = "Windows WOF/CompactOS 系統壓縮檔（免 root 模式不支援還原）"
            elif is_dir:
                kind = EntryKind.JUNCTION
                note = (
                    f"Reparse Point 目錄 (tag=0x{int(rp_tag):08x})"
                    if rp_tag is not None
                    else "Reparse Point 目錄（不跟隨）"
                )
            else:
                kind = EntryKind.SPECIAL
                note = (
                    f"NTFS 重新剖析點 (tag=0x{int(rp_tag):08x})"
                    if rp_tag is not None
                    else "NTFS 重新剖析點"
                )
        elif is_encrypted and not is_dir:
            restricted = True
            note = "NTFS EFS 加密檔案（不含解密金鑰，不支援還原）"

        if kind == EntryKind.FILE:
            try:
                size = int(fn.file_size)
            except Exception:
                size = 0

        return FsNode(
            name=name,
            rel_path=rel_path,
            kind=kind,
            size=size,
            mtime=mtime,
            mode=None,
            link_target=link_target,
            physical_offset=None,
            inode_key=(seg, seq),
            restricted=restricted,
            note=note,
        )

    def list_dir(self, node: FsNode) -> list[FsNode]:
        """僅讀取目標目錄的 $INDEX_ROOT / $INDEX_ALLOCATION，零子節點 MFT 尋址。

        保留同目錄下指向同一 MFT segment 的不同 Win32/POSIX 硬連結名稱，
        僅隱藏已有長檔名對應的 8.3 DOS 短檔名別名。
        """
        if not node.is_browsable_dir:
            return []

        parent_seg, _ = _parse_inode_key(node.inode_key)
        non_dos_by_seg: dict[int, dict[str, tuple[int, object]]] = {}
        dos_by_seg: dict[int, list[tuple[str, int, object]]] = {}

        with self._lock:
            parent_rec = self._get_validated_record_locked(node.inode_key, node.rel_path or "/")
            entries = parent_rec.listdir()
            for raw_name, idx_entry in entries.items():
                if not raw_name or raw_name in (".", ".."):
                    continue
                if not self._show_system_meta and node.rel_path == "" and raw_name.startswith("$"):
                    continue
                try:
                    seg, seq = _file_ref_from_index_entry(idx_entry)
                except Exception:
                    continue
                if seg == parent_seg:
                    continue

                fn = idx_entry.attribute
                ns = int(getattr(fn, "flags", _NS_POSIX))
                display_name = str(getattr(fn, "file_name", None) or raw_name)
                if ns == _NS_DOS:
                    dos_by_seg.setdefault(seg, []).append((display_name, seq, idx_entry))
                else:
                    non_dos_by_seg.setdefault(seg, {})[display_name] = (seq, idx_entry)

        nodes: list[FsNode] = []
        all_segs = set(non_dos_by_seg.keys()) | set(dos_by_seg.keys())
        for seg in all_segs:
            non_dos = non_dos_by_seg.get(seg)
            if non_dos:
                for best_name, (seq, idx_entry) in non_dos.items():
                    if not self._show_system_meta and node.rel_path == "" and best_name.startswith("$"):
                        continue
                    nodes.append(
                        self._build_node_from_index_entry(idx_entry, best_name, seg, seq, node.rel_path)
                    )
            else:
                for dos_name, seq, idx_entry in dos_by_seg.get(seg, []):
                    if not self._show_system_meta and node.rel_path == "" and dos_name.startswith("$"):
                        continue
                    nodes.append(
                        self._build_node_from_index_entry(idx_entry, dos_name, seg, seq, node.rel_path)
                    )

        nodes.sort(key=lambda n: (0 if n.is_dir else 1, n.name.lower(), n.name))
        return nodes

    def _open_safe_data_stream_locked(self, rec: MftRecord, rel_path: str) -> tuple[object, int, int]:
        """安全開啟 NTFS $DATA 串流，回傳 (stream, exact_real_size, valid_data_length)。

        防護：
        1. 阻擋 Windows WOF / CompactOS（含非零 size 之 WofCompressedData 檔案，避免無聲寫出全零檔）。
        2. 阻擋 NTFS EFS 加密檔案（ATTRIBUTE_FLAG_ENCRYPTED），避免無聲寫出密文。
        3. 阻擋 OneDrive 雲端佔位符、AppExecLink、symlink、junction。
        4. 尊重非駐留 $DATA 的 ValidDataLength（VDL），VDL 至 FileSize 間強制輸出全零。
        5. 對 NTFS LZNT1 壓縮串流使用 allocated=True（並確保 size 對齊 compression_unit_size），
           徹底避開 dissect.ntfs CompressedRunlistStream._read() 的 buf_len == total_remaining 臭蟲。
        """
        if rec.is_reparse_point():
            rp_tag = _get_reparse_tag_from_record(rec)
            if rec.is_cloud_file():
                raise OSError(f"檔案 '{rel_path}' 為 OneDrive 雲端佔位符，映像中不含本機實體資料")
            if rec.is_symlink() or rec.is_mount_point():
                raise OSError(f"項目 '{rel_path}' 為符號連結或 Junction，禁止當作一般檔案讀取")
            if rp_tag == _REPARSE_TAG_APPEXECLINK:
                raise OSError(f"檔案 '{rel_path}' 為 Windows AppExecLink 重新剖析點，無法當作一般檔案讀取")
            if rp_tag == _REPARSE_TAG_WOF:
                # 關鍵修正：WOF (CompactOS) 檔案的預設 $DATA size 通常非 0，但其內容全為稀疏零，
                # 真實資料藏於 WofCompressedData 串流；絕不可檢查 size == 0，必須一律攔截！
                if rec.has_stream("WofCompressedData") or _default_data_is_all_sparse(rec):
                    raise OSError(
                        f"檔案 '{rel_path}' 使用 Windows WOF (CompactOS) 外部壓縮串流（WofCompressedData），"
                        "純使用者空間 NTFS 解析尚不支援解壓此格式，已安全拒絕以避免寫出全零損毀檔"
                    )

        if _default_data_is_encrypted(rec):
            raise OSError(
                f"檔案 '{rel_path}' 使用 NTFS EFS 加密（ATTRIBUTE_FLAG_ENCRYPTED），"
                "免 root 唯讀復原工具不含使用者私鑰，已安全拒絕以避免寫出密文"
            )

        real_size = int(rec.size())
        if real_size == 0:
            return None, 0, 0

        valid_data_len = _default_data_valid_data_length(rec, real_size)
        if valid_data_len == 0:
            return None, real_size, 0

        if _default_data_is_compressed(rec):
            # 避開 dissect.ntfs CompressedRunlistStream._read() 在 real_size 為 4096 整數倍時
            # 提早 break 而漏掉後續稀疏 run、導致未解壓 LZNT1 的臭蟲：
            # 使用 allocated=True，且額外確保 size >= real_size 且對齊 compression_unit_size。
            fh = rec.open(allocated=True)
            if isinstance(fh, CompressedRunlistStream):
                cu_sz = fh.compression_unit_size
                padded = ((max(real_size, fh.size) + cu_sz - 1) // cu_sz) * cu_sz
                if fh.size < padded:
                    fh.size = padded
            return fh, real_size, valid_data_len

        return rec.open(allocated=False), real_size, valid_data_len

    def iter_file_chunks(
        self,
        node: FsNode,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> Iterator[bytes]:
        if not node.is_regular_file:
            raise IsADirectoryError(f"非一般檔案：{node.rel_path}")

        plain = self._plain_file(node)
        if plain is not None:
            yield from self._iter_plain_chunks(node, plain, chunk_size)
            return

        with self._lock:
            rec = self._get_validated_record_locked(node.inode_key, node.rel_path)
            fh, real_size, valid_data_len = self._open_safe_data_stream_locked(rec, node.rel_path)

        if real_size <= 0:
            return

        read_limit = min(real_size, valid_data_len)
        remaining = read_limit
        yielded = 0
        if fh is not None and read_limit > 0:
            try:
                while remaining > 0:
                    want = min(chunk_size, remaining)
                    with self._lock:
                        chunk = fh.read(want)
                    if not chunk:
                        break
                    if len(chunk) > remaining:
                        chunk = chunk[:remaining]
                    yield chunk
                    got = len(chunk)
                    yielded += got
                    remaining -= got
            finally:
                try:
                    fh.close()
                except Exception:
                    pass

        if yielded != read_limit:
            raise IOError(
                f"NTFS 檔案 '{node.rel_path}' 讀取長度不符：預期有效資料 {read_limit} bytes，實際讀得 {yielded} bytes"
            )

        # 超過 ValidDataLength 至 FileSize 之間的未初始化區段，依 NTFS 語意強制輸出零位元組
        zero_tail = real_size - read_limit
        while zero_tail > 0:
            z = min(zero_tail, chunk_size)
            yield b"\x00" * z
            zero_tail -= z
