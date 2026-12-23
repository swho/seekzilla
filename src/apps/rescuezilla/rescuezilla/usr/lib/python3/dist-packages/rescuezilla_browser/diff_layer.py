"""SeekZilla `rzdiff` v1 差異映像唯讀支援（RZDMETA1 / RZBHASH1 / 清單驗證 / 疊層虛擬磁區）。

格式與 Rescuezilla Fork（SeekZilla Phase 1/2）`block_hash.py`、`diff_format.py` 完全一致：

- `<part>.<fs>-rzdiff.meta`：`RZDMZST1`（zstd，解壓上限 512 MiB）或 `RZDMRAW1` 外殼，
  內含 `RZDMETA1` 酬載（新 Partclone 標頭＋bitmap、變更 chunk bitmap、`<QQQ` 位移表）＋ SHA-256 尾碼。
- `<part>.<fs>-rzdiff-img.<comp>.aa..`：僅含「變更 chunk」已使用區塊的串接資料（seekable 幀）。
- `Info-seekidx-<part>.rzdiff.rzidx`：差異資料串流的 RZSKIDX1 seek 索引。
- `Info-rzdiff-manifest.json`：連結基準映像（Base）的目錄層級清單（內容一律視為不可信）。
- 基準映像的 `Info-bhash-<part>.rzbhash`：每個邏輯 chunk 一個 SHA-256（RZBH1 domain）。

安全原則：所有檔案皆以 O_RDONLY 開啟；清單中的每個檔名都必須是單純 basename，
解析後的實際路徑（含 symlink）必須位於其所屬目錄內；Base 身分（.rzbhash SHA-256、
幾何、檔案系統、標頭 SHA-256、chunk 雜湊）任何不符一律 Fail-Closed。

`LayeredPartitionDevice` 的關鍵正確性不變式：新 bitmap 中「未使用」的區塊一律讀回全零，
絕不回傳 Base 的殘留資料；整個 chunk 在新映像中皆未使用時完全不讀取 Base。
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
import struct
import threading
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from .constants import DEFAULT_CACHE_MAX_BYTES
from .partclone import (
    PARTCLONE_MAGIC,
    BitmapIndex,
    DeviceCacheStats,
    PartcloneError,
    PartcloneHeader,
    VirtualPartitionDevice,
    parse_partclone_header_bytes,
    partclone_crc32,
)
from .stream import (
    RandomAccessStream,
    RawUncompressedStream,
    SeekableFrameStream,
    load_seekidx_file,
    open_compression_stream,
)

_O_RDONLY_FLAGS = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)

# ----------------------------------------------------------------------
# 常數（與 Rescuezilla Fork diff_format.py / block_hash.py 一致）
# ----------------------------------------------------------------------

DIFF_MANIFEST_FILENAME = "Info-rzdiff-manifest.json"
DIFF_README_FILENAME = "README-RZDIFF.txt"
DIFF_MANIFEST_FORMAT = "rzdiff"
DIFF_MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 4 * 1024 * 1024

META_MAGIC = b"RZDMETA1"
META_VERSION = 1
META_ENVELOPE_ZSTD = b"RZDMZST1"
META_ENVELOPE_RAW = b"RZDMRAW1"
META_TRAILER_SIZE = 32
ZERO_SHA256 = b"\x00" * 32
MAX_META_UNCOMPRESSED_BYTES = 512 * 1024 * 1024

# magic, version, flags, chunk_size, block_size, totalblock, device_size,
# num_chunks, changed_chunk_count, base_bhash_sha256, base_header_sha256,
# raw_header_len, raw_bitmap_len, delta_chunk_bitmap_len, offsets_table_len
_META_HEADER_STRUCT = struct.Struct("<8sIIIIQQQQ32s32sIIIQ")
META_HEADER_SIZE = _META_HEADER_STRUCT.size
_OFFSET_ENTRY_STRUCT = struct.Struct("<QQQ")
OFFSET_ENTRY_SIZE = _OFFSET_ENTRY_STRUCT.size  # 24
_U64 = struct.Struct("<Q")
_U32 = struct.Struct("<I")

BHASH_MAGIC = b"RZBHASH1"
BHASH_VERSION = 1
BHASH_ALGO_SHA256 = 1
_BHASH_HEADER_STRUCT = struct.Struct("<8sIIIIQQQ16sI")  # 68 bytes
BHASH_HEADER_SIZE = _BHASH_HEADER_STRUCT.size
BHASH_TRAILER_SIZE = 32
DIGEST_SIZE = 32
EMPTY_CHUNK_DIGEST = b"\x00" * 32
CHUNK_DIGEST_DOMAIN = b"RZBH1"
_CHUNK_DIGEST_PREFIX_STRUCT = struct.Struct("<II")
MAX_BHASH_BYTES = MAX_META_UNCOMPRESSED_BYTES

PARTCLONE_FIXED_HEADER_SIZE = 88
PARTCLONE_MIN_FEATURE_SIZE = 18
PARTCLONE_MAX_FEATURE_SIZE = 65536
PARTCLONE_CRC_SIZE = 4

SUPPORTED_DELTA_COMPRESSIONS = ("gzip", "zstd", "uncompressed")
# 清單的 compression 名稱 -> 本工具串流層使用的名稱
DELTA_COMPRESSION_TO_STREAM = {"gzip": "gz", "zstd": "zst", "uncompressed": "uncompressed"}
# Clonezilla 分片檔名中的壓縮後綴 -> 本工具串流層使用的名稱
SPLIT_SUFFIX_TO_STREAM = {"gz": "gz", "zst": "zst", "uncomp": "uncompressed", "uncompressed": "uncompressed"}

_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PTCL_IMAGE_RE = re.compile(
    r"^(?P<part>[^/\\]+?)\.(?P<fs>[^./\\]+)-ptcl-img\.(?P<comp>[A-Za-z0-9]+)\.aa$"
)
_SPLIT_SUFFIX_RE = re.compile(r"^[a-z]{2,}$")


# ----------------------------------------------------------------------
# 例外
# ----------------------------------------------------------------------


class DiffError(ValueError):
    """差異映像相關錯誤的共同基底（一律 Fail-Closed）。"""


class DiffFormatError(DiffError):
    """差異中繼資料、清單或 .rzbhash 格式毀損／不一致／不安全。"""


class DiffCorruptionError(DiffError):
    """差異資料串流與中繼資料不一致（截斷、長度不符等）。"""


class BaseMissingError(DiffError):
    """找不到差異備份所需的基準映像目錄或檔案。"""


class BaseMismatchError(DiffError):
    """基準映像與差異備份記錄的身分不符（被替換、錯置或遭竄改）。"""


# ----------------------------------------------------------------------
# 路徑安全
# ----------------------------------------------------------------------


def validate_safe_identifier(value: object, label: str) -> str:
    """`[A-Za-z0-9._-]+`，且不得為 `.`／`..` 或包含 `..`（磁區名／檔案系統名）。"""
    if (
        not isinstance(value, str)
        or not _SAFE_IDENTIFIER_RE.fullmatch(value)
        or value in (".", "..")
        or ".." in value
    ):
        raise DiffFormatError(f"rzdiff 清單中的 {label} 不安全：{value!r}")
    return value


def validate_safe_basename(value: object, label: str) -> str:
    """單純檔名：非空、不含 `/`、`\\`、NUL，且不為 `.`／`..`。"""
    if (
        not isinstance(value, str)
        or not value
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or value in (".", "..")
        or os.path.basename(value) != value
    ):
        raise DiffFormatError(f"rzdiff 清單中的 {label} 不安全：{value!r}")
    return value


def assert_path_within(child_path: Path | str, root_dir: Path | str, *, allow_equal: bool = False) -> Path:
    """回傳 realpath(child_path)；若其（解析 symlink 後）不在 root_dir 之內則拋出 DiffFormatError。"""
    root = os.path.realpath(os.fspath(root_dir))
    child = os.path.realpath(os.fspath(child_path))
    try:
        common = os.path.commonpath([root, child])
    except ValueError:
        common = ""
    if common != root or (child == root and not allow_equal):
        raise DiffFormatError(f"路徑 {os.fspath(child_path)!r} 逸出所屬目錄 {root!r}")
    return Path(child)


def safe_join(root: Path | str, name: object, label: str) -> Path:
    """root / basename，並確認解析後的實際路徑嚴格位於 root 之內。"""
    path = Path(root) / validate_safe_basename(name, label)
    assert_path_within(path, root)
    return path


def list_split_files(prefix_path: Path | str) -> list[Path]:
    """依 GNU split 後綴排序的 `<prefix>aa`, `<prefix>ab`, ...（每個分片都必須位於 prefix 目錄內）。"""
    prefix = Path(prefix_path)
    directory = prefix.parent
    base = prefix.name
    found: list[Path] = []
    try:
        with os.scandir(os.fspath(directory)) as it:
            for entry in it:
                if not entry.name.startswith(base):
                    continue
                suffix = entry.name[len(base) :]
                if not _SPLIT_SUFFIX_RE.match(suffix):
                    continue
                if not entry.is_file():  # 跟隨 symlink，再由 assert_path_within 檢查逸出
                    continue
                p = directory / entry.name
                assert_path_within(p, directory)
                found.append(p)
    except FileNotFoundError:
        return []
    found.sort(key=lambda p: (len(p.name), p.name))
    return found


def _read_file_bounded(path: Path | str, max_bytes: int, label: str) -> bytes:
    fd = os.open(os.fspath(path), _O_RDONLY_FLAGS)
    try:
        size = os.fstat(fd).st_size
        if size > max_bytes:
            raise DiffFormatError(f"{label} 檔案過大（{size} bytes > {max_bytes}）：{path}")
        chunks: list[bytes] = []
        pos = 0
        while pos < size:
            piece = os.pread(fd, min(16 * 1024 * 1024, size - pos), pos)
            if not piece:
                break
            chunks.append(piece)
            pos += len(piece)
        if pos != size:
            raise DiffFormatError(f"{label} 檔案讀取不完整：{path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


# ----------------------------------------------------------------------
# 區塊雜湊幾何
# ----------------------------------------------------------------------


def compute_chunk_geometry(block_size: int, totalblock: int, requested_chunk_size: int) -> tuple[int, int, int]:
    """回傳 (chunk_size, blocks_per_chunk, num_chunks)（與 Fork compute_chunk_geometry 一致）。"""
    if block_size <= 0:
        raise DiffFormatError(f"無效的 block_size {block_size}")
    if requested_chunk_size <= 0:
        raise DiffFormatError(f"無效的 chunk_size {requested_chunk_size}")
    chunk_size = max(int(requested_chunk_size), int(block_size))
    if chunk_size % block_size != 0:
        raise DiffFormatError(f"chunk_size {chunk_size} 不是 block_size {block_size} 的倍數")
    if chunk_size > 0xFFFFFFFF:
        raise DiffFormatError(f"chunk_size {chunk_size} 超出 uint32")
    bpc = chunk_size // block_size
    num_chunks = (int(totalblock) + bpc - 1) // bpc
    return chunk_size, bpc, num_chunks


def normalize_fs_name(fs: bytes | str) -> bytes:
    """Partclone `fs` char[16] -> 16 位元組 NUL 結尾、補零形式。"""
    raw = fs.encode("utf-8") if isinstance(fs, str) else bytes(fs)
    raw = raw.split(b"\x00", 1)[0]
    if len(raw) > 16:
        raise DiffFormatError(f"檔案系統名稱過長：{raw!r}")
    return raw.ljust(16, b"\x00")


def compute_chunk_digest(n_blocks: int, bm_slice: bytes, used_block_bytes: bytes, used_count: int) -> bytes:
    """RZBH1 正規 chunk 雜湊（無已使用區塊時為全零）。"""
    if used_count == 0:
        return EMPTY_CHUNK_DIGEST
    h = hashlib.sha256()
    h.update(CHUNK_DIGEST_DOMAIN)
    h.update(_CHUNK_DIGEST_PREFIX_STRUCT.pack(n_blocks, len(bm_slice)))
    h.update(bm_slice)
    h.update(used_block_bytes)
    return h.digest()


def iter_bit_runs(bits: int) -> Iterator[tuple[int, int]]:
    """由 LSB 起產生連續 1 位元區段 (start, end)。"""
    x = bits
    while x:
        start = (x & -x).bit_length() - 1
        y = x >> start
        run_len = ((~y) & (y + 1)).bit_length() - 1
        end = start + run_len
        yield start, end
        x &= ~((1 << end) - 1)


# ----------------------------------------------------------------------
# .rzbhash（RZBHASH1）
# ----------------------------------------------------------------------


@dataclass
class BlockHashIndex:
    chunk_size: int
    block_size: int
    totalblock: int
    device_size: int
    num_chunks: int
    fs_name: bytes  # 16-byte normalized
    digests: bytes = field(repr=False)
    file_sha256: bytes = b""

    @property
    def blocks_per_chunk(self) -> int:
        return self.chunk_size // self.block_size

    @property
    def fs_str(self) -> str:
        return self.fs_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace")

    def get_digest(self, chunk_idx: int) -> bytes:
        if chunk_idx < 0 or chunk_idx >= self.num_chunks:
            raise IndexError(f"chunk {chunk_idx} 超出範圍")
        off = chunk_idx * DIGEST_SIZE
        return self.digests[off : off + DIGEST_SIZE]


def parse_bhash_bytes(raw: bytes) -> BlockHashIndex:
    """解析並完整驗證 `.rzbhash`（magic／版本／演算法／標頭 CRC32／精確長度／SHA-256 尾碼）。"""
    if len(raw) < BHASH_HEADER_SIZE + BHASH_TRAILER_SIZE:
        raise DiffFormatError(".rzbhash 檔案截斷")
    (
        magic,
        version,
        algo,
        chunk_size,
        block_size,
        totalblock,
        device_size,
        num_chunks,
        fs_name,
        header_crc,
    ) = _BHASH_HEADER_STRUCT.unpack_from(raw, 0)
    if magic != BHASH_MAGIC:
        raise DiffFormatError(f"無效的 .rzbhash magic：{magic!r}")
    if version != BHASH_VERSION:
        raise DiffFormatError(f"不支援的 .rzbhash 版本：{version}")
    if algo != BHASH_ALGO_SHA256:
        raise DiffFormatError(f"不支援的 .rzbhash 雜湊演算法：{algo}")
    calc_crc = zlib.crc32(raw[:64]) & 0xFFFFFFFF
    if calc_crc != header_crc:
        raise DiffFormatError(f".rzbhash 標頭 CRC32 不符：記錄 0x{header_crc:08x}，計算 0x{calc_crc:08x}")
    expected_len = BHASH_HEADER_SIZE + num_chunks * DIGEST_SIZE + BHASH_TRAILER_SIZE
    if len(raw) != expected_len:
        raise DiffFormatError(f".rzbhash 長度不符：{len(raw)} != {expected_len}")
    body_end = len(raw) - BHASH_TRAILER_SIZE
    with memoryview(raw) as mv:
        if hashlib.sha256(mv[:body_end]).digest() != bytes(mv[body_end:]):
            raise DiffFormatError(".rzbhash SHA-256 尾碼不符")
        cs, _bpc, expect_chunks = compute_chunk_geometry(block_size, totalblock, chunk_size)
        if cs != chunk_size or expect_chunks != num_chunks:
            raise DiffFormatError(f".rzbhash num_chunks {num_chunks} 與幾何不一致")
        digests = bytes(mv[BHASH_HEADER_SIZE:body_end])
        file_sha = hashlib.sha256(mv).digest()
    return BlockHashIndex(
        chunk_size=chunk_size,
        block_size=block_size,
        totalblock=totalblock,
        device_size=device_size,
        num_chunks=num_chunks,
        fs_name=normalize_fs_name(fs_name),
        digests=digests,
        file_sha256=file_sha,
    )


def load_bhash_file(path: Path | str) -> BlockHashIndex:
    """以 O_RDONLY 載入並完整驗證 `.rzbhash`。"""
    return parse_bhash_bytes(_read_file_bounded(path, MAX_BHASH_BYTES, ".rzbhash"))


# ----------------------------------------------------------------------
# Delta offset table
# ----------------------------------------------------------------------


class _ChunkKeyView:
    """封裝位移表 chunk_idx 欄的唯讀序列（供 bisect 使用，零複製）。"""

    __slots__ = ("_buf", "_n")

    def __init__(self, buf: bytes, n: int) -> None:
        self._buf = buf
        self._n = n

    def __len__(self) -> int:
        return self._n

    def __getitem__(self, i: int) -> int:
        return _U64.unpack_from(self._buf, i * OFFSET_ENTRY_SIZE)[0]


class DeltaOffsetTable:
    """緊湊 `<QQQ`（chunk_idx, delta_offset, length）位移表，O(log K) 查詢。"""

    __slots__ = ("_buf",)

    def __init__(self, packed: bytes = b"") -> None:
        packed = bytes(packed)
        if len(packed) % OFFSET_ENTRY_SIZE:
            raise DiffFormatError(f"位移表長度 {len(packed)} 不是 {OFFSET_ENTRY_SIZE} 的倍數")
        self._buf = packed

    @property
    def packed(self) -> bytes:
        return self._buf

    def __len__(self) -> int:
        return len(self._buf) // OFFSET_ENTRY_SIZE

    def __getitem__(self, i: int) -> tuple[int, int, int]:
        n = len(self)
        if i < 0:
            i += n
        if not 0 <= i < n:
            raise IndexError("delta offset index out of range")
        return _OFFSET_ENTRY_STRUCT.unpack_from(self._buf, i * OFFSET_ENTRY_SIZE)

    def __iter__(self) -> Iterator[tuple[int, int, int]]:
        return _OFFSET_ENTRY_STRUCT.iter_unpack(self._buf)

    def find_chunk(self, chunk_idx: int) -> Optional[tuple[int, int]]:
        """回傳 (delta_offset, length) 或 None（二分搜尋，需已排序）。"""
        n = len(self)
        i = bisect.bisect_left(_ChunkKeyView(self._buf, n), chunk_idx)
        if i < n:
            c, off, ln = self[i]
            if c == chunk_idx:
                return off, ln
        return None


def chunk_bit_is_set(bitmap: bytes, chunk_idx: int) -> bool:
    return bool((bitmap[chunk_idx >> 3] >> (chunk_idx & 7)) & 1)


# ----------------------------------------------------------------------
# RZDMETA1
# ----------------------------------------------------------------------


@dataclass
class DiffMeta:
    chunk_size: int
    block_size: int
    totalblock: int
    device_size: int
    num_chunks: int
    base_bhash_sha256: bytes
    base_header_sha256: bytes
    raw_partclone_header: bytes = field(repr=False)
    raw_partclone_bitmap: bytes = field(repr=False)
    delta_chunk_bitmap: bytes = field(repr=False)
    delta_chunk_offsets: DeltaOffsetTable = field(repr=False)
    flags: int = 0
    version: int = META_VERSION

    def find_chunk(self, chunk_idx: int) -> Optional[tuple[int, int]]:
        return self.delta_chunk_offsets.find_chunk(chunk_idx)

    def is_changed(self, chunk_idx: int) -> bool:
        return chunk_bit_is_set(self.delta_chunk_bitmap, chunk_idx)

    @property
    def changed_chunk_count(self) -> int:
        return len(self.delta_chunk_offsets)

    @property
    def delta_stream_size(self) -> int:
        if not len(self.delta_chunk_offsets):
            return 0
        _c, off, ln = self.delta_chunk_offsets[-1]
        return off + ln

    def validate(self) -> None:
        """結構一致性檢查（與 Fork DiffMeta.validate 相同規則）。"""
        for name in ("chunk_size", "block_size", "totalblock", "device_size", "num_chunks"):
            value = getattr(self, name)
            if not isinstance(value, int) or value < 0:
                raise DiffFormatError(f"無效的 RZDMETA1 {name}：{value!r}")
        if self.block_size <= 0 or self.chunk_size <= 0:
            raise DiffFormatError(
                f"無效的 RZDMETA1 幾何：block_size={self.block_size} chunk_size={self.chunk_size}"
            )
        if len(self.base_bhash_sha256) != 32 or len(self.base_header_sha256) != 32:
            raise DiffFormatError("RZDMETA1 SHA-256 欄位必須為 32 位元組")
        if len(self.delta_chunk_bitmap) != (self.num_chunks + 7) // 8:
            raise DiffFormatError("RZDMETA1 delta_chunk_bitmap 長度與 num_chunks 不符")
        rem = self.num_chunks % 8
        if rem and self.delta_chunk_bitmap[-1] >> rem:
            raise DiffFormatError("RZDMETA1 delta_chunk_bitmap 在 num_chunks 之後仍有位元")
        popcount = int.from_bytes(self.delta_chunk_bitmap, "little").bit_count()
        if popcount != len(self.delta_chunk_offsets):
            raise DiffFormatError(
                f"RZDMETA1 變更 chunk 數 {popcount} 與位移表 {len(self.delta_chunk_offsets)} 不符"
            )
        expected_off = 0
        prev = -1
        for chunk_idx, off, ln in self.delta_chunk_offsets:
            if chunk_idx <= prev or chunk_idx >= self.num_chunks:
                raise DiffFormatError(f"RZDMETA1 位移表 chunk {chunk_idx} 順序錯誤或越界")
            if not chunk_bit_is_set(self.delta_chunk_bitmap, chunk_idx):
                raise DiffFormatError(f"RZDMETA1 chunk {chunk_idx} 有位移但 bitmap 位元為 0")
            if off != expected_off:
                raise DiffFormatError(f"RZDMETA1 chunk {chunk_idx} 位移 {off} != 預期 {expected_off}")
            if ln <= 0 or ln % self.block_size:
                raise DiffFormatError(f"RZDMETA1 chunk {chunk_idx} 長度 {ln} 無效")
            expected_off += ln
            prev = chunk_idx


def _require_zstd() -> Any:
    from ._zstd_compat import zstd_module

    return zstd_module


def zstd_decompress_bounded(data: bytes, limit: int) -> bytes:
    """有上限的串流 zstd 解壓（支援串接多個 frame；超過 limit 立即失敗，防解壓炸彈）。"""
    zstd_mod = _require_zstd()
    out = bytearray()
    remaining_input = bytes(data)
    if not remaining_input:
        raise DiffFormatError("RZDMZST1 zstd 外殼為空")
    while remaining_input:
        dec = zstd_mod.ZstdDecompressor()
        budget = limit - len(out)
        try:
            piece = dec.decompress(remaining_input, max_length=budget + 1)
        except zstd_mod.ZstdError as exc:
            raise DiffFormatError(f"RZDMZST1 zstd 外殼毀損：{exc}") from exc
        out += piece
        if len(out) > limit:
            raise DiffFormatError(f"RZDMETA1 解壓後超過上限 {limit} bytes")
        if not dec.eof:
            raise DiffFormatError("RZDMZST1 zstd 外殼截斷")
        remaining_input = dec.unused_data
    return bytes(out)


def _parse_meta_body(body: memoryview) -> DiffMeta:
    if len(body) < META_HEADER_SIZE:
        raise DiffFormatError("RZDMETA1 酬載截斷")
    (
        magic,
        version,
        flags,
        chunk_size,
        block_size,
        totalblock,
        device_size,
        num_chunks,
        changed,
        base_bhash_sha256,
        base_header_sha256,
        raw_header_len,
        raw_bitmap_len,
        dbm_len,
        offsets_len,
    ) = _META_HEADER_STRUCT.unpack_from(body, 0)
    if magic != META_MAGIC:
        raise DiffFormatError(f"無效的 RZDMETA1 magic：{magic!r}")
    if version != META_VERSION:
        raise DiffFormatError(f"不支援的 RZDMETA1 版本：{version}")
    if offsets_len != changed * OFFSET_ENTRY_SIZE:
        raise DiffFormatError("RZDMETA1 offsets_table_len != changed_chunk_count * 24")
    expected = META_HEADER_SIZE + raw_header_len + raw_bitmap_len + dbm_len + offsets_len
    if len(body) != expected:
        raise DiffFormatError(f"RZDMETA1 長度不符：{len(body)} != {expected}")
    pos = META_HEADER_SIZE
    raw_header = bytes(body[pos : pos + raw_header_len])
    pos += raw_header_len
    raw_bitmap = bytes(body[pos : pos + raw_bitmap_len])
    pos += raw_bitmap_len
    dbm = bytes(body[pos : pos + dbm_len])
    pos += dbm_len
    offsets = DeltaOffsetTable(bytes(body[pos : pos + offsets_len]))
    meta = DiffMeta(
        chunk_size=chunk_size,
        block_size=block_size,
        totalblock=totalblock,
        device_size=device_size,
        num_chunks=num_chunks,
        base_bhash_sha256=bytes(base_bhash_sha256),
        base_header_sha256=bytes(base_header_sha256),
        raw_partclone_header=raw_header,
        raw_partclone_bitmap=raw_bitmap,
        delta_chunk_bitmap=dbm,
        delta_chunk_offsets=offsets,
        flags=flags,
        version=version,
    )
    meta.validate()
    return meta


def parse_diff_meta_payload(payload: bytes | memoryview) -> DiffMeta:
    """驗證 SHA-256 尾碼（memoryview 零複製）後解析 RZDMETA1 酬載。"""
    if len(payload) < META_HEADER_SIZE + META_TRAILER_SIZE:
        raise DiffFormatError("RZDMETA1 酬載截斷")
    with memoryview(payload) as whole:
        with whole[:-META_TRAILER_SIZE] as body:
            if hashlib.sha256(body).digest() != bytes(whole[-META_TRAILER_SIZE:]):
                raise DiffFormatError("RZDMETA1 SHA-256 尾碼不符")
            return _parse_meta_body(body)


def parse_diff_meta(blob: bytes) -> DiffMeta:
    """解析 RZDMZST1／RZDMRAW1 外殼的 `.rzdiff.meta`。"""
    envelope = bytes(blob[:8])
    limit = MAX_META_UNCOMPRESSED_BYTES
    if envelope == META_ENVELOPE_RAW:
        if len(blob) - 8 > limit:
            raise DiffFormatError(f"RZDMETA1 酬載超過 {limit} bytes")
        with memoryview(blob) as mv:
            with mv[8:] as payload:
                return parse_diff_meta_payload(payload)
    if envelope == META_ENVELOPE_ZSTD:
        return parse_diff_meta_payload(zstd_decompress_bounded(blob[8:], limit))
    raise DiffFormatError(f"未知的 rzdiff meta 外殼：{envelope!r}")


def load_diff_meta(path: Path | str) -> DiffMeta:
    """以 O_RDONLY 載入並完整驗證 `.rzdiff.meta`。"""
    return parse_diff_meta(_read_file_bounded(path, MAX_META_UNCOMPRESSED_BYTES + 8, "rzdiff meta"))


@dataclass(frozen=True)
class DiffMetaSummary:
    """`.rzdiff.meta` 前導摘要（掃描目錄用，不驗證完整 SHA-256，開啟磁區時才完整驗證）。"""

    chunk_size: int
    block_size: int
    totalblock: int
    device_size: int
    num_chunks: int
    changed_chunk_count: int
    base_bhash_sha256: bytes
    raw_partclone_header: bytes


def _read_payload_prefix(fd: int, envelope: bytes, file_size: int, need: int) -> bytes:
    if envelope == META_ENVELOPE_RAW:
        return os.pread(fd, need, 8)
    if envelope != META_ENVELOPE_ZSTD:
        raise DiffFormatError(f"未知的 rzdiff meta 外殼：{envelope!r}")
    zstd_mod = _require_zstd()
    dec = zstd_mod.ZstdDecompressor()
    out = bytearray()
    pos = 8
    try:
        while len(out) < need and not dec.eof:
            if dec.needs_input:
                chunk = os.pread(fd, 65536, pos) if pos < file_size else b""
                if not chunk:
                    break
                pos += len(chunk)
            else:
                chunk = b""
            out += dec.decompress(chunk, max_length=need - len(out))
    except zstd_mod.ZstdError as exc:
        raise DiffFormatError(f"RZDMZST1 zstd 外殼毀損：{exc}") from exc
    return bytes(out)


def peek_diff_meta_header(path: Path | str) -> DiffMetaSummary:
    """快速讀取 `.rzdiff.meta` 的 RZDMETA1 標頭與新 Partclone 標頭（僅解壓前段資料）。"""
    fd = os.open(os.fspath(path), _O_RDONLY_FLAGS)
    try:
        size = os.fstat(fd).st_size
        if size > MAX_META_UNCOMPRESSED_BYTES + 8:
            raise DiffFormatError(f"rzdiff meta 檔案過大（{size} bytes）：{path}")
        envelope = os.pread(fd, 8, 0)
        head = _read_payload_prefix(fd, envelope, size, META_HEADER_SIZE)
        if len(head) < META_HEADER_SIZE:
            raise DiffFormatError("RZDMETA1 標頭截斷")
        fields = _META_HEADER_STRUCT.unpack_from(head, 0)
        magic, version = fields[0], fields[1]
        if magic != META_MAGIC:
            raise DiffFormatError(f"無效的 RZDMETA1 magic：{magic!r}")
        if version != META_VERSION:
            raise DiffFormatError(f"不支援的 RZDMETA1 版本：{version}")
        raw_header_len = fields[11]
        if raw_header_len > PARTCLONE_FIXED_HEADER_SIZE + PARTCLONE_MAX_FEATURE_SIZE + PARTCLONE_CRC_SIZE:
            raise DiffFormatError(f"RZDMETA1 raw_header_len {raw_header_len} 過大")
        full = _read_payload_prefix(fd, envelope, size, META_HEADER_SIZE + raw_header_len)
        if len(full) < META_HEADER_SIZE + raw_header_len:
            raise DiffFormatError("RZDMETA1 Partclone 標頭截斷")
    finally:
        os.close(fd)
    return DiffMetaSummary(
        chunk_size=fields[3],
        block_size=fields[4],
        totalblock=fields[5],
        device_size=fields[6],
        num_chunks=fields[7],
        changed_chunk_count=fields[8],
        base_bhash_sha256=bytes(fields[9]),
        raw_partclone_header=full[META_HEADER_SIZE : META_HEADER_SIZE + raw_header_len],
    )


# ----------------------------------------------------------------------
# Partclone 原始標頭（Fork 語意：標頭 CRC32 永遠存在）
# ----------------------------------------------------------------------


def raw_partclone_header_size(prefix: bytes) -> int:
    """由 >= 92 位元組前導計算 Partclone v0002 原始標頭總長（88 + feature_size + 4）。"""
    if len(prefix) < PARTCLONE_FIXED_HEADER_SIZE + 4 or prefix[:16] != PARTCLONE_MAGIC:
        raise DiffFormatError("非 Partclone v0002 標頭（magic 不符或截斷）")
    (feature_size,) = _U32.unpack_from(prefix, PARTCLONE_FIXED_HEADER_SIZE)
    if feature_size < PARTCLONE_MIN_FEATURE_SIZE or feature_size > PARTCLONE_MAX_FEATURE_SIZE:
        raise DiffFormatError(f"無效的 Partclone feature_size {feature_size}")
    return PARTCLONE_FIXED_HEADER_SIZE + feature_size + PARTCLONE_CRC_SIZE


def verify_raw_partclone_header(raw: bytes) -> None:
    """確認原始標頭長度精確且（永遠存在的）標頭 CRC32 正確。"""
    total = raw_partclone_header_size(raw)
    if len(raw) != total:
        raise DiffFormatError(f"Partclone 原始標頭長度 {len(raw)} != {total}")
    crc_off = total - PARTCLONE_CRC_SIZE
    (stored,) = _U32.unpack_from(raw, crc_off)
    calc = partclone_crc32(raw[:crc_off])
    if stored != calc:
        raise DiffFormatError(f"Partclone 標頭 CRC32 不符：記錄 0x{stored:08x}，計算 0x{calc:08x}")


def read_raw_partclone_header(stream: RandomAccessStream) -> bytes:
    """自（已解壓）Partclone 串流讀出原始標頭位元組（供 base_header_sha256 比對）。"""
    probe = stream.read_at(0, PARTCLONE_FIXED_HEADER_SIZE + 4)
    total = raw_partclone_header_size(bytes(probe))
    raw = bytes(stream.read_at(0, total))
    if len(raw) != total:
        raise BaseMismatchError("基準映像 Partclone 標頭截斷")
    return raw


def _raw_header_fs(raw: bytes) -> bytes:
    return normalize_fs_name(raw[36:52])


# ----------------------------------------------------------------------
# 清單（Info-rzdiff-manifest.json）
# ----------------------------------------------------------------------


def parse_ptcl_split_name(name: str) -> Optional[tuple[str, str, str]]:
    """`sda1.ntfs-ptcl-img.zst.aa` -> ("sda1", "ntfs", "zst")，否則 None。"""
    m = _PTCL_IMAGE_RE.match(name)
    if not m:
        return None
    return m.group("part"), m.group("fs"), m.group("comp")


def bhash_index_filename(short_part: str) -> str:
    return f"Info-bhash-{short_part}.rzbhash"


def validate_partition_entry(short_part: object, entry: object) -> dict[str, Any]:
    """驗證單一清單磁區項目並補上預設值（所有檔名必須為安全 basename）。"""
    part = validate_safe_identifier(short_part, "磁區名稱")
    if not isinstance(entry, dict):
        raise DiffFormatError(f"清單中 {part!r} 的項目不是物件")
    out: dict[str, Any] = dict(entry)
    validate_safe_identifier(out.get("fs"), "檔案系統名稱")
    if out.get("compression") not in SUPPORTED_DELTA_COMPRESSIONS:
        raise DiffFormatError(f"{part} 的差異壓縮格式不支援：{out.get('compression')!r}")
    for key in ("meta", "data_prefix", "seekidx"):
        if key not in out:
            raise DiffFormatError(f"清單中 {part} 缺少 {key!r}")
        validate_safe_basename(out[key], key)
    out.setdefault("base_bhash", bhash_index_filename(part))
    out.setdefault("base_seekidx", f"Info-seekidx-{part}.rzidx")
    validate_safe_basename(out["base_bhash"], "base_bhash")
    validate_safe_basename(out["base_seekidx"], "base_seekidx")
    if out.get("base_part") is not None:
        validate_safe_identifier(out["base_part"], "基準磁區名稱")
    prefix = out.get("base_image_prefix")
    if prefix is not None:
        validate_safe_basename(prefix, "base_image_prefix")
        if parse_ptcl_split_name(prefix + "aa") is None:
            raise DiffFormatError(f"無效的 base_image_prefix：{prefix!r}")
    sha_hex = out.get("base_bhash_sha256")
    if sha_hex is not None:
        if not isinstance(sha_hex, str):
            raise DiffFormatError("清單 base_bhash_sha256 不是字串")
        try:
            if len(bytes.fromhex(sha_hex)) != 32:
                raise ValueError("長度不是 32 位元組")
        except ValueError as exc:
            raise DiffFormatError(f"清單 base_bhash_sha256 無效：{exc}") from exc
    return out


def load_diff_manifest(diff_dir: Path | str) -> Optional[dict[str, Any]]:
    """讀取並完整驗證清單；不存在時回傳 None，無效時拋出 DiffFormatError。"""
    path = Path(diff_dir) / DIFF_MANIFEST_FILENAME
    if not os.path.lexists(path):
        return None
    assert_path_within(path, diff_dir)
    if not path.is_file():
        raise DiffFormatError(f"{path} 不是一般檔案")
    try:
        raw = _read_file_bounded(path, MAX_MANIFEST_BYTES, "rzdiff 清單")
        manifest = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        if isinstance(exc, DiffFormatError):
            raise
        raise DiffFormatError(f"無法讀取 {path}：{exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != DIFF_MANIFEST_FORMAT:
        raise DiffFormatError(f"{path} 不是 rzdiff 清單")
    if manifest.get("version") != DIFF_MANIFEST_VERSION:
        raise DiffFormatError(f"不支援的 rzdiff 清單版本：{manifest.get('version')!r}")
    partitions = manifest.get("partitions")
    base = manifest.get("base_image")
    if not isinstance(partitions, dict) or not isinstance(base, dict):
        raise DiffFormatError(f"{path} 缺少 base_image／partitions")
    # Fail-Closed：任何呼叫端由項目推導路徑之前先驗證全部項目
    validated: dict[str, dict[str, Any]] = {}
    for short_part, entry in partitions.items():
        validated[short_part] = validate_partition_entry(short_part, entry)
    for key in ("relative_path", "suggested_dir_name"):
        value = base.get(key)
        if value is not None and not isinstance(value, str):
            raise DiffFormatError(f"清單 base_image.{key} 不是字串")
        if isinstance(value, str) and "\x00" in value:
            raise DiffFormatError(f"清單 base_image.{key} 含 NUL 字元")
    if base.get("suggested_dir_name"):
        validate_safe_basename(base["suggested_dir_name"], "base_image.suggested_dir_name")
    out = dict(manifest)
    out["partitions"] = validated
    return out


def base_dir_hint(manifest: Optional[dict[str, Any]]) -> str:
    """供錯誤訊息使用的基準映像資料夾名稱提示。"""
    if not manifest:
        return "未知"
    base = manifest.get("base_image") or {}
    name = base.get("suggested_dir_name")
    if isinstance(name, str) and name:
        return name
    rel = base.get("relative_path")
    if isinstance(rel, str) and rel:
        return os.path.basename(os.path.normpath(rel)) or rel
    return "未知"


def resolve_base_dir(
    diff_dir: Path | str,
    manifest: dict[str, Any],
    explicit_base_dir: Optional[Path | str] = None,
) -> Path:
    """定位基準映像目錄：explicit -> relative_path -> 同層 suggested_dir_name。"""
    diff_dir = Path(diff_dir)
    diff_real = os.path.realpath(os.fspath(diff_dir))
    candidates: list[Path] = []
    if explicit_base_dir is not None:
        p = Path(explicit_base_dir)
        if not p.is_dir():
            raise BaseMissingError(f"指定的基準映像目錄不存在：{p}")
        candidates.append(p)
    else:
        base = manifest.get("base_image") or {}
        rel = base.get("relative_path")
        if isinstance(rel, str) and rel:
            candidates.append(diff_dir / rel)
        name = base.get("suggested_dir_name")
        if isinstance(name, str) and name:
            candidates.append(diff_dir.parent / name)
    tried: list[str] = []
    for p in candidates:
        tried.append(str(p))
        if p.is_dir():
            if os.path.realpath(os.fspath(p)) == diff_real:
                raise DiffFormatError("基準映像目錄不可為差異備份目錄本身")
            norm = Path(os.path.normpath(os.fspath(p)))
            return norm if norm.name not in ("", ".", "..") else Path(os.path.realpath(os.fspath(p)))
    raise BaseMissingError(
        f"找不到差異備份所需的基準映像資料夾「{base_dir_hint(manifest)}」"
        f"（已嘗試：{'、'.join(tried) or '無'}）"
    )


def find_base_partition_splits(
    base_dir: Path | str, short_part: str, prefix_name: Optional[str] = None
) -> tuple[list[Path], str]:
    """回傳基準映像磁區 (已排序分片路徑, 串流壓縮名稱 gz/zst/uncompressed)。"""
    base_dir = Path(base_dir)
    validate_safe_identifier(short_part, "磁區名稱")
    if prefix_name:
        validate_safe_basename(prefix_name, "base_image_prefix")
        parsed = parse_ptcl_split_name(prefix_name + "aa")
        if parsed is None:
            raise BaseMismatchError(f"無效的基準映像前綴：{prefix_name!r}")
        comp_suffix = parsed[2]
        prefix = base_dir / prefix_name
    else:
        cands: list[tuple[str, str]] = []
        try:
            names = sorted(os.listdir(os.fspath(base_dir)))
        except OSError as exc:
            raise BaseMissingError(f"無法讀取基準映像目錄 {base_dir}：{exc}") from exc
        for name in names:
            parsed = parse_ptcl_split_name(name)
            if parsed is None or parsed[0] != short_part or parsed[1] == "dd":
                continue
            cands.append((name[:-2], parsed[2]))
        if len(cands) != 1:
            raise BaseMissingError(
                f"基準映像資料夾「{base_dir.name}」內應恰有 1 個磁區 {short_part} 的完整映像，實際找到 {len(cands)} 個"
            )
        prefix = base_dir / cands[0][0]
        comp_suffix = cands[0][1]
    comp = SPLIT_SUFFIX_TO_STREAM.get(comp_suffix)
    if comp is None:
        raise BaseMismatchError(f"基準映像壓縮後綴不支援：{comp_suffix!r}")
    assert_path_within(prefix, base_dir)
    paths = list_split_files(prefix)
    if not paths:
        raise BaseMissingError(f"基準映像資料夾「{base_dir.name}」內找不到 {prefix.name}* 分片")
    return paths, comp


# ----------------------------------------------------------------------
# 疊層虛擬磁區裝置
# ----------------------------------------------------------------------


class LayeredPartitionDevice:
    """Base（VirtualPartitionDevice）＋ Delta（變更 chunk）疊層的唯讀虛擬磁區裝置。

    與 VirtualPartitionDevice 介面相容（read／read_at／device_size／aligned_size／
    header／bitmap／stats／cache_stats／close）。建構子取得 base_stream 與
    delta_stream 的所有權：建構失敗時兩者皆會被關閉。
    """

    def __init__(
        self,
        meta: DiffMeta,
        base_bhash: BlockHashIndex,
        base_stream: RandomAccessStream,
        delta_stream: RandomAccessStream,
        *,
        expected_base_bhash_sha256: Optional[bytes] = None,
        delta_stream_size: Optional[int] = None,
        base_cache_max_bytes: int = (DEFAULT_CACHE_MAX_BYTES * 3) // 4,
        delta_cache_max_bytes: int = DEFAULT_CACHE_MAX_BYTES // 4,
        readahead_groups: int = 4,
        verify_base_chunks: bool = True,
    ) -> None:
        self._closed = False
        self._lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._base_stream = base_stream
        self._delta_stream = delta_stream
        self._base_device: Optional[VirtualPartitionDevice] = None
        self._chunk_cache: OrderedDict[int, bytes] = OrderedDict()
        self._chunk_cache_bytes = 0
        self._delta_hits = 0
        self._delta_misses = 0
        self._delta_bytes_read = 0
        try:
            self._init_checked(
                meta,
                base_bhash,
                expected_base_bhash_sha256=expected_base_bhash_sha256,
                delta_stream_size=delta_stream_size,
                base_cache_max_bytes=base_cache_max_bytes,
                delta_cache_max_bytes=delta_cache_max_bytes,
                readahead_groups=readahead_groups,
                verify_base_chunks=verify_base_chunks,
            )
        except BaseException:
            self._closed = True
            self._release()
            raise

    # --- 初始化與 Fail-Closed 驗證 ---

    def _init_checked(
        self,
        meta: DiffMeta,
        base_bhash: BlockHashIndex,
        *,
        expected_base_bhash_sha256: Optional[bytes],
        delta_stream_size: Optional[int],
        base_cache_max_bytes: int,
        delta_cache_max_bytes: int,
        readahead_groups: int,
        verify_base_chunks: bool,
    ) -> None:
        meta.validate()
        raw_hdr = meta.raw_partclone_header
        verify_raw_partclone_header(raw_hdr)
        try:
            header = parse_partclone_header_bytes(raw_hdr, verify_crc=True)
        except PartcloneError as exc:
            raise DiffFormatError(f"差異映像的新 Partclone 標頭無效：{exc}") from exc
        if (header.block_size, header.totalblock, header.device_size) != (
            meta.block_size,
            meta.totalblock,
            meta.device_size,
        ):
            raise DiffFormatError("差異映像中繼資料幾何與新 Partclone 標頭不一致")
        if len(meta.raw_partclone_bitmap) != header.bitmap_bytes:
            raise DiffFormatError(
                f"差異映像 bitmap 長度 {len(meta.raw_partclone_bitmap)} != {header.bitmap_bytes}"
            )
        try:
            bitmap = BitmapIndex(meta.raw_partclone_bitmap, header.totalblock, header.bitmap_mode)
        except PartcloneError as exc:
            raise DiffFormatError(f"差異映像 bitmap 無效：{exc}") from exc
        chunk_size, bpc, num_chunks = compute_chunk_geometry(
            header.block_size, header.totalblock, meta.chunk_size
        )
        if chunk_size != meta.chunk_size or num_chunks != meta.num_chunks:
            raise DiffFormatError("差異映像 chunk 幾何與中繼資料不一致")
        bs = header.block_size
        for chunk_idx, _off, ln in meta.delta_chunk_offsets:
            b0 = chunk_idx * bpc
            used = bitmap.rank(min(header.totalblock, b0 + bpc)) - bitmap.rank(b0)
            if ln != used * bs:
                raise DiffFormatError(
                    f"差異 chunk {chunk_idx} 長度 {ln} != {used} 個已使用區塊 × {bs}"
                )
        if delta_stream_size is not None and delta_stream_size != meta.delta_stream_size:
            raise DiffCorruptionError(
                f"差異資料串流大小 {delta_stream_size} != 中繼資料記錄 {meta.delta_stream_size}"
            )

        # --- Base 身分（.rzbhash）---
        if base_bhash.file_sha256 != meta.base_bhash_sha256:
            raise BaseMismatchError(
                f"基準映像 .rzbhash SHA-256 {base_bhash.file_sha256.hex()} 與差異備份記錄的 "
                f"{meta.base_bhash_sha256.hex()} 不符（基準映像被替換或錯置）"
            )
        if expected_base_bhash_sha256 is not None and expected_base_bhash_sha256 != meta.base_bhash_sha256:
            raise BaseMismatchError("清單 base_bhash_sha256 與差異中繼資料記錄不符")
        if (
            base_bhash.chunk_size,
            base_bhash.block_size,
            base_bhash.totalblock,
            base_bhash.device_size,
            base_bhash.num_chunks,
        ) != (meta.chunk_size, meta.block_size, meta.totalblock, meta.device_size, meta.num_chunks):
            raise BaseMismatchError("基準映像 .rzbhash 幾何與差異備份不符")
        new_fs = _raw_header_fs(raw_hdr)
        if base_bhash.fs_name != new_fs:
            raise BaseMismatchError("基準映像 .rzbhash 檔案系統與差異備份不符")

        # --- Base Partclone 映像 ---
        base_raw_hdr = read_raw_partclone_header(self._base_stream)
        try:
            base_device = VirtualPartitionDevice(
                self._base_stream,
                cache_max_bytes=base_cache_max_bytes,
                readahead_groups=readahead_groups,
                verify_header_crc=True,
                verify_data_crc=True,
            )
        except PartcloneError as exc:
            raise BaseMismatchError(f"基準映像不是有效的 Partclone v0002 映像：{exc}") from exc
        self._base_device = base_device  # 自此由 base_device 負責關閉 base_stream
        bh = base_device.header
        if (_raw_header_fs(base_raw_hdr), bh.device_size, bh.block_size, bh.totalblock) != (
            new_fs,
            header.device_size,
            header.block_size,
            header.totalblock,
        ):
            raise BaseMismatchError("基準映像 Partclone 標頭的幾何／檔案系統與差異備份不符")
        if meta.base_header_sha256 != ZERO_SHA256:
            if hashlib.sha256(base_raw_hdr).digest() != meta.base_header_sha256:
                raise BaseMismatchError("基準映像 Partclone 標頭 SHA-256 不符")

        self._meta = meta
        self._base_bhash = base_bhash
        self.header: PartcloneHeader = header
        self.bitmap: BitmapIndex = bitmap
        self.used_blocks = bitmap.used_count
        self.block_size = bs
        self.totalblock = header.totalblock
        self.device_size = header.device_size
        self.aligned_size = ((self.device_size + 511) // 512) * 512
        self.data_limit_bytes = self.totalblock * bs
        self.chunk_size = chunk_size
        self.blocks_per_chunk = bpc
        self.num_chunks = num_chunks
        self._chunk_bytes = bpc * bs
        self._delta_bitmap = meta.delta_chunk_bitmap
        self._verify_base_chunks = bool(verify_base_chunks)
        self._verified = bytearray((num_chunks + 7) // 8)
        self._chunk_cache_max = max(2 * chunk_size, int(delta_cache_max_bytes))

    # --- 公開屬性 ---

    @property
    def meta(self) -> DiffMeta:
        return self._meta

    @property
    def base_bhash(self) -> BlockHashIndex:
        return self._base_bhash

    @property
    def base_device(self) -> VirtualPartitionDevice:
        if self._base_device is None:
            raise ValueError("基準映像裝置尚未開啟")
        return self._base_device

    @property
    def exact_reads(self) -> bool:
        return self.base_device.exact_reads

    @exact_reads.setter
    def exact_reads(self, value: bool) -> None:
        self.base_device.exact_reads = value

    @property
    def base_stream(self) -> RandomAccessStream:
        return self._base_stream

    @property
    def delta_stream(self) -> RandomAccessStream:
        return self._delta_stream

    @property
    def closed(self) -> bool:
        return self._closed

    # --- 讀取 ---

    def read(self, offset: int, length: int, *, verify_crc: Optional[bool] = None) -> bytes:
        """自疊層虛擬磁區邏輯位移 offset 讀取 length 位元組（行為與 VirtualPartitionDevice.read 相同）。"""
        if self._closed:
            raise ValueError("虛擬磁區裝置已關閉")
        if offset < 0 or length < 0:
            raise ValueError(f"無效的讀取範圍: offset={offset}, length={length}")
        if length == 0 or offset >= self.aligned_size:
            return b""
        actual_len = min(length, self.aligned_size - offset)
        if offset >= self.data_limit_bytes:
            return bytes(actual_len)
        out = bytearray(actual_len)
        end = min(offset + actual_len, self.data_limit_bytes)
        cb = self._chunk_bytes
        cur = offset
        while cur < end:
            c = cur // cb
            sub_end = min(end, (c + 1) * cb)
            self._fill_chunk(c, cur, sub_end, out, cur - offset, verify_crc)
            cur = sub_end
        return bytes(out)

    def read_at(self, offset: int, length: int) -> bytes:
        return self.read(offset, length)

    def source_ranges(self, offset: int, length: int) -> Optional[list]:
        """read(offset, length) 會用到的 Base／差異資料分片範圍（供循序預讀）；無法預知時回傳 None。"""
        end = min(offset + length, self.data_limit_bytes)
        if offset < 0 or offset >= end:
            return []
        out: list = []
        bpc = self.blocks_per_chunk
        base = self.base_device
        for c in range(offset // self._chunk_bytes, (end - 1) // self._chunk_bytes + 1):
            if chunk_bit_is_set(self._delta_bitmap, c):
                loc = self._meta.find_chunk(c)
                part = self._delta_stream.source_ranges(*loc) if loc is not None else []
            else:
                # 首次觸及的未變更 chunk 會整塊讀取以核對 SHA-256
                b_start = c * bpc
                b_end = min(self.totalblock, b_start + bpc)
                part = base.source_ranges_for_ranks(base.bitmap.rank(b_start), base.bitmap.rank(b_end))
            if part is None:
                return None
            out.extend(part)
        return out

    def _fill_chunk(
        self,
        c: int,
        start: int,
        end: int,
        out: bytearray,
        out_pos: int,
        verify_crc: Optional[bool],
    ) -> None:
        bpc = self.blocks_per_chunk
        b_start = c * bpc
        b_end = min(self.totalblock, b_start + bpc)
        bm = self.bitmap
        used = bm.rank(b_end) - bm.rank(b_start)
        if used == 0:
            # 新映像中整個 chunk 皆未使用（含「Base 有資料但已在 Delta 中全數釋放」）：
            # out 已是全零，絕不讀取 Base。
            return
        if chunk_bit_is_set(self._delta_bitmap, c):
            data = self._get_delta_chunk(c, used)
            self._copy_used_runs(bm.range_bits(b_start, b_end), b_start, data, start, end, out, out_pos)
            return
        # 未變更 chunk：新 bitmap 切片與資料皆與 Base 相同（首次觸及時驗證 bitmap 與 chunk SHA-256）
        self._ensure_base_chunk(c, b_start, b_end, used)
        piece = self.base_device.read(start, end - start, verify_crc=verify_crc)
        if len(piece) != end - start:
            raise DiffCorruptionError(f"基準映像 chunk {c} 讀取截斷")
        out[out_pos : out_pos + len(piece)] = piece

    def _copy_used_runs(
        self,
        bits: int,
        b_start: int,
        data: bytes,
        start: int,
        end: int,
        out: bytearray,
        out_pos: int,
    ) -> None:
        """依新 bitmap 的連續已使用區段，自 chunk 的 used_block_bytes 複製；未使用區塊保持全零。"""
        bs = self.block_size
        chunk_off = b_start * bs
        rel_lo = start - chunk_off
        rel_hi = end - chunk_off
        src_rank = 0
        for rs, re_ in iter_bit_runs(bits):
            run_lo = rs * bs
            run_hi = re_ * bs
            if run_lo >= rel_hi:
                break
            lo = max(rel_lo, run_lo)
            hi = min(rel_hi, run_hi)
            if lo < hi:
                src = src_rank * bs + (lo - run_lo)
                dst = out_pos + (lo - rel_lo)
                out[dst : dst + (hi - lo)] = data[src : src + (hi - lo)]
            src_rank += re_ - rs

    def _get_delta_chunk(self, c: int, used: int) -> bytes:
        with self._lock:
            if self._closed:
                raise ValueError("虛擬磁區裝置已關閉")
            cached = self._chunk_cache.get(c)
            if cached is not None:
                self._chunk_cache.move_to_end(c)
                self._delta_hits += 1
                return cached
            self._delta_misses += 1
        loc = self._meta.find_chunk(c)
        if loc is None:
            raise DiffCorruptionError(f"差異 chunk {c} 缺少位移表項目")
        off, ln = loc
        if ln != used * self.block_size:
            raise DiffCorruptionError(f"差異 chunk {c} 長度 {ln} 與新 bitmap 不符")
        data = bytes(self._delta_stream.read_at(off, ln))
        if len(data) != ln:
            raise DiffCorruptionError(
                f"差異資料串流於位移 {off} 截斷：預期 {ln} bytes，實得 {len(data)} bytes"
            )
        with self._lock:
            self._delta_bytes_read += ln
            if not self._closed:
                old = self._chunk_cache.pop(c, None)
                if old is not None:
                    self._chunk_cache_bytes -= len(old)
                self._chunk_cache[c] = data
                self._chunk_cache_bytes += len(data)
                while self._chunk_cache_bytes > self._chunk_cache_max and len(self._chunk_cache) > 1:
                    _k, evicted = self._chunk_cache.popitem(last=False)
                    self._chunk_cache_bytes -= len(evicted)
        return data

    def _ensure_base_chunk(self, c: int, b_start: int, b_end: int, used: int) -> None:
        with self._lock:
            if self._verified[c >> 3] >> (c & 7) & 1:
                return
        base = self.base_device
        new_bits = self.bitmap.range_bits(b_start, b_end)
        if base.bitmap.range_bits(b_start, b_end) != new_bits:
            raise BaseMismatchError(f"未變更 chunk {c} 在基準映像中的 bitmap 不同（基準映像不符）")
        if self._verify_base_chunks:
            n_blocks = b_end - b_start
            bm_slice = new_bits.to_bytes((n_blocks + 7) // 8, "little")
            used_bytes = base.read_used_blocks(base.bitmap.rank(b_start), used)
            digest = compute_chunk_digest(n_blocks, bm_slice, used_bytes, used)
            if digest != self._base_bhash.get_digest(c):
                raise BaseMismatchError(f"基準映像 chunk {c} SHA-256 不符（位元腐蝕、竄改或基準映像被替換）")
        with self._lock:
            self._verified[c >> 3] |= 1 << (c & 7)

    # --- 快取與統計 ---

    def stats(self) -> DeviceCacheStats:
        base_stats = self.base_device.stats() if self._base_device is not None else DeviceCacheStats()
        with self._lock:
            return DeviceCacheStats(
                hits=base_stats.hits + self._delta_hits,
                misses=base_stats.misses + self._delta_misses,
                readahead_groups=base_stats.readahead_groups,
                stream_bytes_read=base_stats.stream_bytes_read + self._delta_bytes_read,
                cache_bytes=base_stats.cache_bytes + self._chunk_cache_bytes,
                cache_max_bytes=base_stats.cache_max_bytes + self._chunk_cache_max,
                cached_groups=base_stats.cached_groups + len(self._chunk_cache),
            )

    def cache_stats(self) -> DeviceCacheStats:
        return self.stats()

    def clear_cache(self) -> None:
        with self._lock:
            self._chunk_cache.clear()
            self._chunk_cache_bytes = 0
        if self._base_device is not None:
            self._base_device.clear_cache()

    # --- 關閉 ---

    def _release(self) -> None:
        with self._lock:
            self._chunk_cache.clear()
            self._chunk_cache_bytes = 0
        try:
            if self._base_device is not None:
                self._base_device.close()
            else:
                self._base_stream.close()
        finally:
            self._delta_stream.close()

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._release()

    def __enter__(self) -> "LayeredPartitionDevice":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


# ----------------------------------------------------------------------
# 由檔案開啟
# ----------------------------------------------------------------------


def open_delta_stream(
    split_paths: Sequence[Path],
    compression: str,
    seekidx_path: Optional[Path],
    *,
    frame_cache_max_bytes: Optional[int] = None,
) -> tuple[RandomAccessStream, int]:
    """開啟差異資料串流，回傳 (串流, 解壓後總長度)。gz／zst 必須附帶有效 seek 索引。"""
    if not split_paths:
        raise DiffCorruptionError("找不到差異資料分片")
    if compression in ("gz", "zst"):
        if seekidx_path is None:
            raise DiffCorruptionError("壓縮的差異資料缺少 Info-seekidx-*.rzdiff.rzidx 索引")
        try:
            idx = load_seekidx_file(seekidx_path)
        except (OSError, ValueError) as exc:
            raise DiffCorruptionError(f"差異資料 seek 索引無效：{exc}") from exc
        if idx.codec_name != compression:
            raise DiffCorruptionError(f"差異資料 seek 索引格式 {idx.codec_name} 與 {compression} 不符")
        stream: RandomAccessStream = SeekableFrameStream(
            split_paths, seekidx_path, cache_max_bytes=frame_cache_max_bytes
        )
        return stream, idx.total_uncompressed
    if compression == "uncompressed":
        raw = RawUncompressedStream(split_paths)
        return raw, raw.compressed_size
    raise DiffCorruptionError(f"不支援的差異資料壓縮格式：{compression}")


def open_layered_partition_device(
    *,
    diff_dir: Path,
    base_dir: Path,
    meta_path: Path,
    delta_split_paths: Sequence[Path],
    delta_compression: str,
    delta_seekidx_path: Optional[Path],
    base_bhash_path: Path,
    base_split_paths: Sequence[Path],
    base_compression: str,
    base_seekidx_path: Optional[Path] = None,
    base_gzidx_path: Optional[Path] = None,
    manifest_entry: Optional[dict[str, Any]] = None,
    base_device_cache_bytes: int = (DEFAULT_CACHE_MAX_BYTES * 3) // 4,
    base_frame_cache_bytes: Optional[int] = None,
    delta_chunk_cache_bytes: int = DEFAULT_CACHE_MAX_BYTES // 8,
    delta_frame_cache_bytes: Optional[int] = None,
    verify_base_chunks: bool = True,
) -> LayeredPartitionDevice:
    """重新驗證所有路徑後開啟 Base 與 Delta 串流並建立 LayeredPartitionDevice（失敗時零洩漏）。"""
    # 重新檢查路徑（掃描與開啟之間檔案可能被替換為 symlink）
    for p in (meta_path, *delta_split_paths):
        assert_path_within(p, diff_dir)
    if delta_seekidx_path is not None:
        assert_path_within(delta_seekidx_path, diff_dir)
    for p in (base_bhash_path, *base_split_paths):
        assert_path_within(p, base_dir)
    for opt in (base_seekidx_path, base_gzidx_path):
        if opt is not None:
            assert_path_within(opt, base_dir)

    meta = load_diff_meta(meta_path)
    try:
        base_bhash = load_bhash_file(base_bhash_path)
    except FileNotFoundError as exc:
        raise BaseMissingError(f"找不到基準映像區塊雜湊索引：{base_bhash_path}") from exc
    expected_sha: Optional[bytes] = None
    if manifest_entry is not None and isinstance(manifest_entry.get("base_bhash_sha256"), str):
        expected_sha = bytes.fromhex(manifest_entry["base_bhash_sha256"])
    # 開啟任何串流前先做便宜的身分比對（替換的 Base 不會耗用任何 fd）
    if base_bhash.file_sha256 != meta.base_bhash_sha256:
        raise BaseMismatchError(
            f"基準映像 .rzbhash SHA-256 {base_bhash.file_sha256.hex()} 與差異備份記錄的 "
            f"{meta.base_bhash_sha256.hex()} 不符（基準映像被替換或錯置）"
        )
    if expected_sha is not None and expected_sha != meta.base_bhash_sha256:
        raise BaseMismatchError("清單 base_bhash_sha256 與差異中繼資料記錄不符")

    delta_stream, delta_size = open_delta_stream(
        list(delta_split_paths),
        delta_compression,
        delta_seekidx_path,
        frame_cache_max_bytes=delta_frame_cache_bytes,
    )
    try:
        base_stream = open_compression_stream(
            list(base_split_paths),
            base_compression,
            index_path=base_gzidx_path,
            embedded_seekidx_path=base_seekidx_path,
            frame_cache_max_bytes=base_frame_cache_bytes,
        )
    except BaseException:
        delta_stream.close()
        raise
    return LayeredPartitionDevice(
        meta,
        base_bhash,
        base_stream,
        delta_stream,
        expected_base_bhash_sha256=expected_sha,
        delta_stream_size=delta_size,
        base_cache_max_bytes=base_device_cache_bytes,
        delta_cache_max_bytes=delta_chunk_cache_bytes,
        verify_base_chunks=verify_base_chunks,
    )
