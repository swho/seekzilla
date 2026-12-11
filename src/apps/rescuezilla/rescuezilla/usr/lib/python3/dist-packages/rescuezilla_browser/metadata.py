"""Rescuezilla 映像目錄掃描與中繼資料解析。

嚴格處理已驗證之解析地雷：
1. blkid.list 含有當時 Live USB 看到的所有磁碟（含 Ventoy、外接碟），必須嚴格比對 parts 過濾。
2. *-pt.parted 的列順序不一定等於磁區編號（如 nvme0n1 為 1, 2, 4, 3），必須以磁區編號／名稱對應。
3. Info-img-id.txt 可能無結尾換行。
4. dd-ptcl-img 與非支援檔案系統／壓縮格式標示為停用與原因，絕不隱藏或崩潰。
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from .cache_index import compute_partition_cache_key
from .constants import (
    SMALL_PARTITION_MAX_COMPRESSED_BYTES,
    SUPPORTED_COMPRESSIONS,
    SUPPORTED_FILESYSTEMS,
    normalize_fs_name,
)
from .diff_layer import (
    DELTA_COMPRESSION_TO_STREAM,
    DIFF_MANIFEST_FILENAME,
    DiffError,
    base_dir_hint,
    bhash_index_filename,
    find_base_partition_splits,
    list_split_files,
    load_diff_manifest,
    peek_diff_meta_header,
    resolve_base_dir,
    safe_join,
)
from .partclone import PartcloneError, PartcloneHeader, parse_partclone_header_bytes, peek_partclone_header
from .split_reader import sort_split_paths
from .stream import load_seekidx_file

# 匹配：<part>.<fs>-ptcl-img.<comp>.<suffix> 或 <part>.<fs>-ptcl-img.<comp> 或 <part>.<fs>-ptcl-img.<suffix>
_PTCL_IMG_RE = re.compile(
    r"^(?P<part>.+?)\.(?P<fs>[A-Za-z0-9_-]+)-ptcl-img(?:\.(?P<rest>.+))?$"
)
# SeekZilla 差異映像：<part>.<fs>-rzdiff-img.<comp>.<suffix> 與 <part>.<fs>-rzdiff.meta
_RZDIFF_IMG_RE = re.compile(r"^(?P<part>.+?)\.(?P<fs>[A-Za-z0-9_-]+)-rzdiff-img\.(?P<comp>[A-Za-z0-9]+)\.[a-z]{2,}$")
_RZDIFF_META_RE = re.compile(r"^(?P<part>.+?)\.(?P<fs>[A-Za-z0-9_-]+)-rzdiff\.meta$")
_KNOWN_COMPRESSIONS = {"gz", "zst", "lz4", "lzo", "bz2", "xz", "uncompressed"}
_IMG_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})")
_CLONEZILLA_DATE_RE = re.compile(
    r"saved by (?:Rescuezilla|SeekZilla)\b.*? at (\d{4}-\d{2}-\d{2}-\d{4})", re.IGNORECASE
)
_SAVED_BY_VER_RE = re.compile(r"^Saved by\s+(.+?)\s+\d{4}-\d{2}-\d{2}T", re.IGNORECASE)
_PKG_VERSION_RE = re.compile(r"(?:rescuezilla|seekzilla)-([\w.\-]+)")
# Clonezilla 的 `.uncomp.` 分片於本模組正規化為 "uncompressed"；兩種寫法皆接受
_BHASH_BUILD_COMPRESSIONS = frozenset({"gz", "zst", "uncomp", "uncompressed"})


@dataclass
class PartitionInfo:
    image_dir: Path
    image_name: str
    img_id: str
    name: str  # e.g. nvme0n1p1
    fs_type: str  # 正規化後的檔案系統（ntfs / btrfs / vfat / dd / ...）
    raw_fs_type: str  # 原始來源字串
    compression: str  # gz / uncompressed / zst / ...
    split_paths: list[Path]
    split_count: int
    compressed_bytes: int
    partition_size_bytes: int  # 磁區總容量（優先取 Partclone device_size，否則取 parted/sf）
    used_bytes: Optional[int]  # Partclone used_bitmap * block_size
    block_size: Optional[int]
    label: str
    uuid: str
    partlabel: str
    partuuid: str
    is_partclone: bool
    browsable: bool
    disabled_reason: str
    requires_preindex: bool
    cache_key: Optional[str] = None
    embedded_seekidx_path: Optional[Path] = None
    embedded_gzidx_path: Optional[Path] = None
    header: Optional[PartcloneHeader] = None
    # 完整映像同目錄的 Info-bhash-<part>.rzbhash（SeekZilla 差異備份基準；僅確認為目錄內一般檔案）
    embedded_bhash_path: Optional[Path] = None
    # --- SeekZilla 差異映像（rzdiff v1）欄位：預設值維持完整映像的既有行為 ---
    # 差異磁區時 split_paths／compression／embedded_seekidx_path 指向「差異資料」串流，
    # diff_base_* 指向基準映像（Base）的對應檔案。
    is_diff: bool = False
    diff_meta_path: Optional[Path] = None
    diff_base_dir: Optional[Path] = None
    diff_base_part: Optional[str] = None
    diff_base_split_paths: list[Path] = field(default_factory=list)
    diff_base_compression: str = ""
    diff_base_seekidx_path: Optional[Path] = None
    diff_base_gzidx_path: Optional[Path] = None
    diff_base_bhash_path: Optional[Path] = None
    diff_manifest_entry: Optional[dict] = None

    @property
    def diff_base_name(self) -> str:
        return self.diff_base_dir.name if self.diff_base_dir is not None else ""

    @property
    def can_build_bhash(self) -> bool:
        """可事後補建 `.rzbhash`：完整 Partclone 映像（不限可否瀏覽，含 ext4 / xfs 等）且壓縮為 gz / zst / uncomp。"""
        return (
            self.is_partclone
            and not self.is_diff
            and bool(self.split_paths)
            and self.compression in _BHASH_BUILD_COMPRESSIONS
        )


@dataclass
class RescuezillaImage:
    path: Path
    name: str
    img_id: str
    created_at: str
    disk_name: str
    disk_model: str
    disk_size_text: str
    rescuezilla_version: str
    partitions: list[PartitionInfo] = field(default_factory=list)
    is_diff: bool = False
    diff_base_name: str = ""


def _read_text_safe(path: Path, max_bytes: int = 65536) -> str:
    if not path.is_file():
        return ""
    fd = os.open(os.fspath(path), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        raw = os.pread(fd, max_bytes, 0)
    finally:
        os.close(fd)
    return raw.decode("utf-8", errors="replace")


def parse_img_id(image_dir: Path) -> str:
    """讀取 Info-img-id.txt 中的 IMG_ID（處理無結尾換行）。"""
    text = _read_text_safe(image_dir / "Info-img-id.txt", 4096)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("IMG_ID="):
            return line.split("=", 1)[1].strip()
    return image_dir.name


def parse_parts_file(image_dir: Path) -> list[str]:
    text = _read_text_safe(image_dir / "parts", 8192)
    return [tok.strip() for tok in text.split() if tok.strip()]


def parse_disk_file(image_dir: Path) -> str:
    text = _read_text_safe(image_dir / "disk", 4096)
    toks = text.split()
    return toks[0].strip() if toks else ""


def parse_dev_fs_list(image_dir: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    text = _read_text_safe(image_dir / "dev-fs.list", 16384)
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        toks = s.split()
        dev = toks[0]
        part = os.path.basename(dev)
        fs = toks[1] if len(toks) >= 2 else ""
        result[part] = fs
    return result


def parse_blkid_list(image_dir: Path, valid_parts: set[str]) -> dict[str, dict[str, str]]:
    """解析 blkid.list 並嚴格只保留屬於 valid_parts 的磁區（過濾 Ventoy 與外接磁碟）。"""
    result: dict[str, dict[str, str]] = {}
    text = _read_text_safe(image_dir / "blkid.list", 65536)
    for line in text.splitlines():
        s = line.strip()
        if not s or ":" not in s:
            continue
        dev_path, rest = s.split(":", 1)
        dev_path = dev_path.strip()
        # 嚴格只接受 /dev/<part>，拒絕 /dev/mapper/* 等非目標裝置
        if not dev_path.startswith("/dev/") or dev_path.startswith("/dev/mapper/"):
            continue
        part_name = dev_path[len("/dev/") :]
        if "/" in part_name or part_name not in valid_parts:
            continue

        attrs: dict[str, str] = {}
        try:
            tokens = shlex.split(rest)
        except ValueError:
            tokens = rest.split()
        for tok in tokens:
            if "=" in tok:
                k, v = tok.split("=", 1)
                attrs[k.strip().upper()] = v.strip().strip('"')
        result[part_name] = attrs
    return result


def parse_blkdev_list(image_dir: Path, disk_name: str) -> tuple[str, str, dict[str, str]]:
    """從 blkdev.list 擷取來源磁碟型號、磁碟容量字串與各磁區容量字串。"""
    text = _read_text_safe(image_dir / "blkdev.list", 16384)
    disk_model = ""
    disk_size = ""
    part_sizes: dict[str, str] = {}
    lines = text.splitlines()
    if not lines:
        return disk_model, disk_size, part_sizes

    header = lines[0]
    model_col = header.find("MODEL")

    for line in lines[1:]:
        if not line.strip():
            continue
        toks = line.split()
        if len(toks) < 4:
            continue
        kname = toks[0]
        size_str = toks[2]
        dev_type = toks[3]
        if dev_type == "disk" and (not disk_name or kname == disk_name):
            disk_size = size_str
            if model_col >= 0 and len(line) > model_col:
                disk_model = line[model_col:].strip()
            elif len(toks) >= 5:
                disk_model = " ".join(toks[4:]).strip()
        elif dev_type == "part":
            part_sizes[kname] = size_str
    return disk_model, disk_size, part_sizes


def parse_sf_sizes(image_dir: Path, disk_name: str) -> dict[str, int]:
    """從 *-pt.sf 依磁區名稱解析精確磁區位元組大小（不受 parted 列順序影響）。"""
    sizes: dict[str, int] = {}
    candidates = []
    if disk_name:
        candidates.append(image_dir / f"{disk_name}-pt.sf")
    candidates.extend(sorted(image_dir.glob("*-pt.sf")))

    sf_path = next((p for p in candidates if p.is_file()), None)
    if sf_path is None:
        return sizes

    text = _read_text_safe(sf_path, 32768)
    sector_size = 512
    for line in text.splitlines():
        m_ss = re.match(r"^\s*sector-size:\s*(\d+)", line)
        if m_ss:
            sector_size = int(m_ss.group(1))
            continue
        m_part = re.match(r"^\s*/dev/([^\s:]+)\s*:\s*(.*)$", line)
        if m_part:
            part_name = m_part.group(1).strip()
            body = m_part.group(2)
            m_sz = re.search(r"\bsize=\s*(\d+)", body)
            if m_sz:
                sizes[part_name] = int(m_sz.group(1)) * sector_size
    return sizes


def parse_parted_sizes(image_dir: Path, disk_name: str, valid_parts: list[str]) -> dict[str, int]:
    """從 *-pt.parted 解析磁區大小，嚴格依 Number 欄位對應磁區編號（不依列順序）。"""
    sizes: dict[str, int] = {}
    candidates = []
    if disk_name:
        candidates.append(image_dir / f"{disk_name}-pt.parted")
    candidates.extend(sorted(image_dir.glob("*-pt.parted")))

    parted_path = next((p for p in candidates if p.is_file()), None)
    if parted_path is None:
        return sizes

    # 建立編號 -> 磁區名稱對應（支援 nvme0n1p3 與 sda3）
    num_to_part: dict[int, str] = {}
    for p in valid_parts:
        m = re.search(r"(\d+)$", p)
        if m:
            num_to_part[int(m.group(1))] = p

    text = _read_text_safe(parted_path, 32768)
    sector_size = 512
    in_table = False
    for line in text.splitlines():
        m_ss = re.search(r"Sector size \(logical/physical\):\s*(\d+)B/", line)
        if m_ss:
            sector_size = int(m_ss.group(1))
            continue
        if line.strip().startswith("Number"):
            in_table = True
            continue
        if not in_table or not line.strip():
            continue
        toks = line.split()
        if len(toks) >= 4 and toks[0].isdigit() and toks[3].endswith("s"):
            num = int(toks[0])
            sectors_str = toks[3][:-1]
            if sectors_str.isdigit() and num in num_to_part:
                sizes[num_to_part[num]] = int(sectors_str) * sector_size
    return sizes


def parse_version_and_time(image_dir: Path) -> tuple[str, str]:
    """解析 Rescuezilla 版本與映像建立時間。"""
    version = ""
    created = ""

    # 1. clonezilla-img 前幾行（記錄確切備份時間與版本）
    cz_head = _read_text_safe(image_dir / "clonezilla-img", 2048)
    for line in cz_head.splitlines()[:10]:
        s = line.strip()
        if not created:
            m_dt = _CLONEZILLA_DATE_RE.search(s)
            if m_dt:
                raw_dt = m_dt.group(1)  # 2026-11-19-1145
                m2 = _IMG_DATE_RE.match(raw_dt)
                if m2:
                    created = f"{m2.group(1)} {m2.group(2)}:{m2.group(3)}"
        if not version:
            m_v = _SAVED_BY_VER_RE.match(s)
            if m_v:
                version = m_v.group(1).strip()

    # 2. Info-packages.txt 補充版本
    if not version:
        pkg = _read_text_safe(image_dir / "Info-packages.txt", 4096)
        for line in pkg.splitlines():
            m_v = _SAVED_BY_VER_RE.match(line.strip())
            if m_v:
                version = m_v.group(1).strip()
                break
        if not version:
            m_rz = _PKG_VERSION_RE.search(pkg)
            if m_rz:
                version = m_rz.group(1)

    # 3. 從資料夾名稱或 mtime 補充建立時間
    if not created:
        m_dir = _IMG_DATE_RE.search(image_dir.name)
        if m_dir:
            created = f"{m_dir.group(1)} {m_dir.group(2)}:{m_dir.group(3)}"
        else:
            st = image_dir.stat()
            created = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")

    return version or "未知", created


def _parse_ptcl_filename(filename: str) -> Optional[tuple[str, str, str]]:
    """解析 partclone 分片檔名，回傳 (part_name, img_fs, compression)。"""
    m = _PTCL_IMG_RE.match(filename)
    if not m:
        return None
    part = m.group("part")
    img_fs = m.group("fs").lower()
    rest = m.group("rest") or ""

    if not rest:
        return part, img_fs, "uncompressed"

    tokens = rest.split(".")
    first_tok = tokens[0].lower()
    if first_tok in _KNOWN_COMPRESSIONS:
        return part, img_fs, first_tok
    # 例如 <part>.<fs>-ptcl-img.aa（未壓縮直接分割）
    return part, img_fs, "uncompressed"


def is_rescuezilla_image_dir(path: Path) -> bool:
    """檢查目錄本身是否為一個 Rescuezilla 映像資料夾。"""
    if not path.is_dir():
        return False
    if not (path / "parts").is_file():
        return False
    try:
        with os.scandir(os.fspath(path)) as it:
            for entry in it:
                name = entry.name
                is_image_file = (
                    "-ptcl-img" in name
                    or "-rzdiff-img." in name
                    or name.endswith("-rzdiff.meta")
                    or name == DIFF_MANIFEST_FILENAME
                )
                if is_image_file and entry.is_file(follow_symlinks=False):
                    return True
    except OSError:
        return False
    return False


def parse_rescuezilla_image(image_dir: Path) -> RescuezillaImage:
    """解析單一 Rescuezilla 映像目錄。"""
    image_dir = Path(image_dir)
    img_id = parse_img_id(image_dir)
    disk_name = parse_disk_file(image_dir)
    parts = parse_parts_file(image_dir)
    valid_parts = set(parts)

    dev_fs = parse_dev_fs_list(image_dir)
    blkid = parse_blkid_list(image_dir, valid_parts)
    disk_model, disk_size_text, _ = parse_blkdev_list(image_dir, disk_name)
    sf_sizes = parse_sf_sizes(image_dir, disk_name)
    parted_sizes = parse_parted_sizes(image_dir, disk_name, parts)
    rz_version, created_at = parse_version_and_time(image_dir)

    # 收集每個磁區的實際映像分片
    part_files: dict[str, list[Path]] = {}
    part_img_fs: dict[str, str] = {}
    part_comp: dict[str, str] = {}
    diff_file_parts: set[str] = set()

    with os.scandir(os.fspath(image_dir)) as it:
        for entry in it:
            if not entry.is_file(follow_symlinks=False):
                continue
            m_diff = _RZDIFF_IMG_RE.match(entry.name) or _RZDIFF_META_RE.match(entry.name)
            if m_diff is not None:
                diff_file_parts.add(m_diff.group("part"))
                continue
            parsed = _parse_ptcl_filename(entry.name)
            if parsed is None:
                continue
            p_name, img_fs, comp = parsed
            part_files.setdefault(p_name, []).append(Path(entry.path))
            part_img_fs[p_name] = img_fs
            part_comp[p_name] = comp

    # SeekZilla 差異備份：清單無效時絕不崩潰，相關磁區標示為停用並附原因
    diff_ctx = _DiffDirContext.load(image_dir, diff_file_parts)
    # 同一磁區同時有完整映像（full-fallback）與差異檔時，以可獨立還原的完整映像為準
    diff_parts = {p for p in diff_ctx.partition_names if p not in part_files}

    # 依 parts 順序建立磁區清單（也補入存在映像檔但漏列於 parts 者）
    ordered_parts = list(parts)
    for p_name in sorted(set(part_files.keys()) | diff_parts):
        if p_name not in valid_parts:
            ordered_parts.append(p_name)

    partitions: list[PartitionInfo] = []
    for p_name in ordered_parts:
        if p_name in diff_parts:
            partitions.append(
                _build_diff_partition(
                    diff_ctx,
                    img_id=img_id,
                    p_name=p_name,
                    dev_fs=dev_fs,
                    blkid_entry=blkid.get(p_name, {}),
                )
            )
            continue
        splits = sort_split_paths(part_files.get(p_name, []))
        comp_bytes = 0
        for sp in splits:
            try:
                comp_bytes += sp.stat().st_size
            except OSError:
                pass

        comp = part_comp.get(p_name, "")
        img_fs = part_img_fs.get(p_name, "")
        blkid_entry = blkid.get(p_name, {})
        raw_fs = (
            dev_fs.get(p_name)
            or blkid_entry.get("TYPE")
            or img_fs
            or ""
        )
        norm_fs = normalize_fs_name(raw_fs) if raw_fs else ("dd" if img_fs == "dd" else "")

        # 檢查映像目錄是否內建 Rescuezilla Fork 產生的 Info-seekidx-<part>.rzidx（支援 gz 與 zst 秒開）
        embedded_seekidx_path: Optional[Path] = None
        cand_seekidx = image_dir / f"Info-seekidx-{p_name}.rzidx"
        if splits and cand_seekidx.is_file():
            try:
                sk = load_seekidx_file(cand_seekidx)
                if sk.total_compressed == comp_bytes and sk.codec_name == comp:
                    embedded_seekidx_path = cand_seekidx
            except Exception:
                embedded_seekidx_path = None

        # 檢查映像目錄是否附帶事後補建的可攜式 Info-gzidx-<part>.gztool.idx（支援既有 .gz 秒開）
        embedded_gzidx_path: Optional[Path] = None
        if embedded_seekidx_path is None and comp == "gz" and splits:
            cand_gzidx = image_dir / f"Info-gzidx-{p_name}.gztool.idx"
            if cand_gzidx.is_file() and cand_gzidx.stat().st_size > 0:
                embedded_gzidx_path = cand_gzidx

        comp_supported = (comp in SUPPORTED_COMPRESSIONS) or (
            comp == "zst" and embedded_seekidx_path is not None
        )

        # 輕量探測首分片 Partclone 標頭（<1ms）；無 .rzidx 的 zst 雖不可瀏覽，仍探測以便補建 .rzbhash
        header: Optional[PartcloneHeader] = None
        is_partclone = False
        peek_error = ""
        if splits and (comp_supported or comp == "zst"):
            try:
                header = peek_partclone_header(splits, comp)
                is_partclone = header is not None
            except Exception as exc:
                peek_error = str(exc)

        if header is not None and not norm_fs:
            norm_fs = normalize_fs_name(header.fs)

        # 決定磁區總容量與已使用量
        part_size = (
            header.device_size
            if header is not None
            else sf_sizes.get(p_name, parted_sizes.get(p_name, 0))
        )
        used_bytes = (
            header.used_bitmap * header.block_size if header is not None else None
        )
        block_size = header.block_size if header is not None else None

        # 判斷是否可瀏覽與停用原因
        browsable = True
        disabled_reason = ""
        if not splits:
            browsable = False
            disabled_reason = "找不到對應的映像分片檔案"
        elif not comp_supported:
            browsable = False
            if comp == "zst":
                disabled_reason = "zstd 壓縮映像尚未附帶 Info-seekidx-*.rzidx 索引檔"
            else:
                disabled_reason = f"不支援的壓縮格式（{comp or '未知'}）"
        elif img_fs == "dd" or not is_partclone:
            browsable = False
            if peek_error:
                disabled_reason = f"Partclone 標頭解析失敗：{peek_error}"
            else:
                disabled_reason = "dd 原始磁區影像（無支援的 Partclone 檔案系統）"
        elif norm_fs not in SUPPORTED_FILESYSTEMS:
            browsable = False
            disabled_reason = f"尚未支援的檔案系統（{raw_fs or header.fs if header else '未知'}）"

        embedded_bhash_path = _find_embedded_bhash(image_dir, p_name) if splits else None

        cache_key: Optional[str] = None
        if browsable and comp == "gz" and splits and embedded_seekidx_path is None:
            try:
                cache_key = compute_partition_cache_key(img_id, p_name, splits)
            except OSError:
                cache_key = None

        requires_preindex = (
            browsable
            and comp == "gz"
            and embedded_seekidx_path is None
            and embedded_gzidx_path is None
            and comp_bytes > SMALL_PARTITION_MAX_COMPRESSED_BYTES
        )

        partitions.append(
            PartitionInfo(
                image_dir=image_dir,
                image_name=image_dir.name,
                img_id=img_id,
                name=p_name,
                fs_type=norm_fs or "未知",
                raw_fs_type=raw_fs or img_fs or "未知",
                compression=comp or "未知",
                split_paths=splits,
                split_count=len(splits),
                compressed_bytes=comp_bytes,
                partition_size_bytes=part_size,
                used_bytes=used_bytes,
                block_size=block_size,
                label=blkid_entry.get("LABEL", ""),
                uuid=blkid_entry.get("UUID", ""),
                partlabel=blkid_entry.get("PARTLABEL", ""),
                partuuid=blkid_entry.get("PARTUUID", ""),
                is_partclone=is_partclone,
                browsable=browsable,
                disabled_reason=disabled_reason,
                requires_preindex=requires_preindex,
                cache_key=cache_key,
                embedded_seekidx_path=embedded_seekidx_path,
                embedded_gzidx_path=embedded_gzidx_path,
                header=header,
                embedded_bhash_path=embedded_bhash_path,
            )
        )

    return RescuezillaImage(
        path=image_dir,
        name=image_dir.name,
        img_id=img_id,
        created_at=created_at,
        disk_name=disk_name,
        disk_model=disk_model or "未知型號",
        disk_size_text=disk_size_text or "未知",
        rescuezilla_version=rz_version,
        partitions=partitions,
        is_diff=diff_ctx.is_diff,
        diff_base_name=diff_ctx.base_name,
    )


@dataclass
class _DiffDirContext:
    """單一映像目錄的差異備份上下文（清單、基準目錄解析結果與錯誤訊息）。"""

    image_dir: Path
    is_diff: bool
    manifest: Optional[dict]
    manifest_error: str
    base_dir: Optional[Path]
    base_error: str
    base_name: str
    partition_names: set[str]

    @classmethod
    def load(cls, image_dir: Path, diff_file_parts: set[str]) -> "_DiffDirContext":
        manifest_path = image_dir / DIFF_MANIFEST_FILENAME
        has_manifest = os.path.lexists(manifest_path)
        manifest: Optional[dict] = None
        manifest_error = ""
        if has_manifest:
            try:
                manifest = load_diff_manifest(image_dir)
            except (DiffError, OSError) as exc:
                manifest_error = str(exc)
        elif diff_file_parts:
            manifest_error = f"找不到 {DIFF_MANIFEST_FILENAME}"

        base_dir: Optional[Path] = None
        base_error = ""
        if manifest is not None:
            try:
                base_dir = resolve_base_dir(image_dir, manifest)
            except (DiffError, OSError) as exc:
                base_error = str(exc)
        names = set(diff_file_parts)
        if manifest is not None:
            names |= set(manifest["partitions"].keys())
        is_diff = bool(has_manifest or diff_file_parts)
        if base_dir is not None:
            base_name = base_dir.name
        else:
            base_name = base_dir_hint(manifest) if is_diff else ""
        return cls(
            image_dir=image_dir,
            is_diff=is_diff,
            manifest=manifest,
            manifest_error=manifest_error,
            base_dir=base_dir,
            base_error=base_error,
            base_name=base_name,
            partition_names=names,
        )


def _find_embedded_bhash(image_dir: Path, p_name: str) -> Optional[Path]:
    """`Info-bhash-<part>.rzbhash` 必須是映像目錄內的一般檔案（拒絕 symlink 與路徑逸出）；內容於使用時才完整驗證。"""
    try:
        cand = safe_join(image_dir, bhash_index_filename(p_name), "rzbhash")
    except (DiffError, OSError):
        return None
    try:
        if cand.is_symlink() or not cand.is_file():
            return None
    except OSError:
        return None
    return cand


def _validated_seekidx(path: Optional[Path], comp: str, comp_bytes: int) -> Optional[Path]:
    """僅在 seek 索引存在、CRC 正確且與分片總大小／壓縮格式相符時回傳路徑。"""
    if path is None or comp not in ("gz", "zst") or not path.is_file():
        return None
    try:
        sk = load_seekidx_file(path)
    except (OSError, ValueError):
        return None
    if sk.total_compressed != comp_bytes or sk.codec_name != comp:
        return None
    return path


def _sum_sizes(paths: list[Path]) -> int:
    total = 0
    for sp in paths:
        try:
            total += sp.stat().st_size
        except OSError:
            pass
    return total


def _build_diff_partition(
    ctx: _DiffDirContext,
    *,
    img_id: str,
    p_name: str,
    dev_fs: dict[str, str],
    blkid_entry: dict[str, str],
) -> PartitionInfo:
    """建立差異磁區資訊；任何缺漏或不一致皆標示 browsable=False 與清楚原因，絕不拋出例外。"""
    image_dir = ctx.image_dir
    reason = ""
    entry: Optional[dict] = None
    meta_path: Optional[Path] = None
    delta_splits: list[Path] = []
    delta_comp = ""
    delta_seekidx: Optional[Path] = None
    header: Optional[PartcloneHeader] = None
    base_dir: Optional[Path] = None
    base_splits: list[Path] = []
    base_comp = ""
    base_seekidx: Optional[Path] = None
    base_gzidx: Optional[Path] = None
    base_bhash: Optional[Path] = None
    # Name of this partition inside the base (differs when the drive was
    # renamed between the Full and the Differential backup, v2.4.1).
    base_part_name = p_name

    if ctx.manifest is None:
        reason = f"差異備份清單無效：{ctx.manifest_error or '無法讀取'}"
    else:
        entry = ctx.manifest["partitions"].get(p_name)
        if entry is None:
            reason = f"差異資料檔未列於 {DIFF_MANIFEST_FILENAME}"
        else:
            base_part_name = str(entry.get("base_part") or p_name)

    if entry is not None:
        try:
            meta_path = safe_join(image_dir, entry["meta"], "meta")
            delta_comp = DELTA_COMPRESSION_TO_STREAM[entry["compression"]]
            delta_splits = list_split_files(safe_join(image_dir, entry["data_prefix"], "data_prefix"))
            delta_bytes = _sum_sizes(delta_splits)
            if not meta_path.is_file():
                reason = f"找不到差異中繼資料 {meta_path.name}"
            elif not delta_splits:
                reason = f"找不到差異資料分片 {entry['data_prefix']}*"
            else:
                summary = peek_diff_meta_header(meta_path)
                header = parse_partclone_header_bytes(summary.raw_partclone_header, verify_crc=True)
                if delta_comp in ("gz", "zst"):
                    delta_seekidx = _validated_seekidx(
                        safe_join(image_dir, entry["seekidx"], "seekidx"), delta_comp, delta_bytes
                    )
                    if delta_seekidx is None:
                        reason = f"差異資料缺少或附帶無效的 seek 索引 {entry['seekidx']}"
        except (DiffError, PartcloneError, OSError, ValueError) as exc:
            reason = f"差異映像中繼資料無效：{exc}"

        if not reason:
            if ctx.base_dir is None:
                reason = (
                    f"找不到基準映像資料夾「{ctx.base_name}」，差異映像無法單獨瀏覽"
                    f"（{ctx.base_error}）"
                )
            else:
                base_dir = ctx.base_dir
                try:
                    base_splits, base_comp = find_base_partition_splits(
                        base_dir, p_name, entry.get("base_image_prefix")
                    )
                    base_bhash_cand = safe_join(base_dir, entry["base_bhash"], "base_bhash")
                    if not base_bhash_cand.is_file():
                        reason = (
                            f"基準映像資料夾「{base_dir.name}」缺少區塊雜湊索引 {base_bhash_cand.name}"
                        )
                    else:
                        base_bhash = base_bhash_cand
                    base_bytes = _sum_sizes(base_splits)
                    base_seekidx = _validated_seekidx(
                        safe_join(base_dir, entry["base_seekidx"], "base_seekidx"), base_comp, base_bytes
                    )
                    if base_comp == "gz" and base_seekidx is None:
                        gz_cand = safe_join(base_dir, f"Info-gzidx-{base_part_name}.gztool.idx", "base_gzidx")
                        if gz_cand.is_file() and gz_cand.stat().st_size > 0:
                            base_gzidx = gz_cand
                    if not reason and not (
                        base_comp in SUPPORTED_COMPRESSIONS or (base_comp == "zst" and base_seekidx is not None)
                    ):
                        reason = (
                            f"基準映像「{base_dir.name}」的磁區 {p_name} 壓縮格式（{base_comp}）"
                            "缺少可用的 seek 索引或尚未支援"
                        )
                except (DiffError, OSError) as exc:
                    reason = f"基準映像「{base_dir.name}」不可用：{exc}"

    raw_fs = (
        dev_fs.get(p_name)
        or blkid_entry.get("TYPE")
        or (entry.get("fs") if entry is not None else "")
        or (header.fs if header is not None else "")
        or ""
    )
    norm_fs = normalize_fs_name(raw_fs) if raw_fs else ""
    if not reason and norm_fs not in SUPPORTED_FILESYSTEMS:
        reason = f"尚未支援的檔案系統（{raw_fs or '未知'}）"

    browsable = not reason
    requires_preindex = (
        browsable and base_comp == "gz" and base_seekidx is None and base_gzidx is None
    )
    return PartitionInfo(
        image_dir=image_dir,
        image_name=image_dir.name,
        img_id=img_id,
        name=p_name,
        fs_type=norm_fs or "未知",
        raw_fs_type=raw_fs or "未知",
        compression=delta_comp or "未知",
        split_paths=delta_splits,
        split_count=len(delta_splits),
        compressed_bytes=_sum_sizes(delta_splits),
        partition_size_bytes=header.device_size if header is not None else 0,
        used_bytes=header.used_bitmap * header.block_size if header is not None else None,
        block_size=header.block_size if header is not None else None,
        label=blkid_entry.get("LABEL", ""),
        uuid=blkid_entry.get("UUID", ""),
        partlabel=blkid_entry.get("PARTLABEL", ""),
        partuuid=blkid_entry.get("PARTUUID", ""),
        is_partclone=header is not None,
        browsable=browsable,
        disabled_reason=reason,
        requires_preindex=requires_preindex,
        cache_key=None,
        embedded_seekidx_path=delta_seekidx,
        embedded_gzidx_path=None,
        header=header,
        is_diff=True,
        diff_meta_path=meta_path,
        diff_base_dir=base_dir,
        diff_base_part=base_part_name if base_splits else None,
        diff_base_split_paths=base_splits,
        diff_base_compression=base_comp,
        diff_base_seekidx_path=base_seekidx,
        diff_base_gzidx_path=base_gzidx,
        diff_base_bhash_path=base_bhash,
        diff_manifest_entry=entry,
    )


@dataclass
class BackupSetGroup:
    """將同一個備份集的完整基準與 snapshots/ 差異／完整時間點歸類為一條時間軸（由舊到新）。"""

    set_dir: Path
    display_name: str
    points: list[RescuezillaImage] = field(default_factory=list)

    @property
    def point_count(self) -> int:
        return len(self.points)

    @property
    def latest_image(self) -> RescuezillaImage:
        return self.points[-1]

    @property
    def disk_summary(self) -> str:
        latest = self.latest_image
        model = str(getattr(latest, "disk_model", "") or "").strip()
        size = str(getattr(latest, "disk_size_text", "") or "").strip()
        if model and size:
            return f"{model} ({size})"
        return model or size


def group_backup_set_by_full_base(grp: BackupSetGroup) -> list[dict]:
    """依各完整基準歸類同一備份集的時間點（上排完整、下排直接差異，不串接差異→差異）。"""
    points = list(getattr(grp, "points", ()) or ())
    groups: list[dict] = []
    by_real: dict[str, dict] = {}
    for pt in points:
        if not getattr(pt, "is_diff", False):
            idx = len(groups) + 1
            item = {"index": idx, "label": f"F{idx}", "full": pt, "diffs": []}
            groups.append(item)
            path_obj = getattr(pt, "path", None)
            if path_obj is not None:
                by_real[os.path.realpath(os.fspath(path_obj))] = item

    orphan_diffs: list[RescuezillaImage] = []
    for pt in points:
        if not getattr(pt, "is_diff", False):
            continue
        bdir = next(
            (
                getattr(p, "diff_base_dir", None)
                for p in getattr(pt, "partitions", ())
                if getattr(p, "diff_base_dir", None) is not None
            ),
            None,
        )
        matched = by_real.get(os.path.realpath(os.fspath(bdir))) if bdir is not None else None
        if matched is not None:
            matched["diffs"].append(pt)
        else:
            orphan_diffs.append(pt)

    if orphan_diffs:
        groups.append({"index": None, "label": "?", "full": None, "diffs": orphan_diffs})
    return groups


def _image_chronological_key(img: RescuezillaImage) -> tuple[str, str]:
    m = re.match(r"^(\d{4}-\d{2}-\d{2})-(\d{4})(?:-(\d{2}))?", img.name or "")
    if m:
        ts = f"{m.group(1)} {m.group(2)[:2]}:{m.group(2)[2:]}:{m.group(3) or '00'}"
        return (ts, img.name)
    return (img.created_at or "", img.name)


def _image_compressed_total_bytes(img: RescuezillaImage) -> int:
    return sum(p.compressed_bytes for p in img.partitions)


def group_images_into_backup_sets(images: list[RescuezillaImage]) -> list[BackupSetGroup]:
    """依備份集目錄歸類映像清單，每個群組內的 points 依時間由舊到新排列。"""
    if not images:
        return []
    by_real: dict[str, RescuezillaImage] = {
        os.path.realpath(os.fspath(im.path)): im for im in images
    }
    children_by_root: dict[str, list[RescuezillaImage]] = {r: [] for r in by_real}
    attached: set[str] = set()

    # 第一輪：將 <set_dir>/snapshots/<point> 歸回其所屬 <set_dir>
    for im in images:
        real = os.path.realpath(os.fspath(im.path))
        if im.path.parent.name == "snapshots":
            parent_root = os.path.realpath(os.fspath(im.path.parent.parent))
            if parent_root in by_real and parent_root != real:
                children_by_root[parent_root].append(im)
                attached.add(real)
                continue
        if im.is_diff:
            base_dir = next(
                (
                    getattr(p, "diff_base_dir", None)
                    for p in getattr(im, "partitions", ())
                    if getattr(p, "diff_base_dir", None) is not None
                ),
                None,
            )
            if base_dir is not None:
                base_real = os.path.realpath(os.fspath(base_dir))
                if base_real in by_real and base_real != real:
                    children_by_root[base_real].append(im)
                    attached.add(real)

    groups: list[BackupSetGroup] = []
    for im in images:
        real = os.path.realpath(os.fspath(im.path))
        if real in attached:
            continue
        snaps = sorted(
            children_by_root.get(real, []),
            key=_image_chronological_key,
        )
        points = [im] + snaps
        groups.append(
            BackupSetGroup(
                set_dir=im.path,
                display_name=im.name,
                points=points,
            )
        )
    return groups


def _scan_snapshots_subdir(set_dir: Path, seen_real: set[str], images: list[RescuezillaImage]) -> None:
    """掃描備份集目錄底下的 snapshots/<snapshot>（SeekZilla v2.3+ 差異備份結構），忽略符號連結並去重。"""
    snaps = set_dir / "snapshots"
    try:
        if snaps.is_symlink() or not snaps.is_dir():
            return
        with os.scandir(os.fspath(snaps)) as it:
            children = sorted(it, key=lambda e: e.name)
    except OSError:
        return
    for entry in children:
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        child = Path(entry.path)
        if not is_rescuezilla_image_dir(child):
            continue
        real = os.path.realpath(os.fspath(child))
        if real in seen_real:
            continue
        seen_real.add(real)
        images.append(parse_rescuezilla_image(child))


def scan_source_directory(source_dir: Path | str) -> list[RescuezillaImage]:
    """掃描指定目錄：若本身即為映像則直接開啟（含 snapshots/），否則往下掃描映像與其 snapshots/。"""
    root = Path(source_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"來源目錄不存在：{root}")

    images: list[RescuezillaImage] = []
    seen_real: set[str] = set()
    if is_rescuezilla_image_dir(root):
        seen_real.add(os.path.realpath(os.fspath(root)))
        images.append(parse_rescuezilla_image(root))
        _scan_snapshots_subdir(root, seen_real, images)
        return images

    with os.scandir(os.fspath(root)) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        if entry.is_dir(follow_symlinks=False):
            sub = Path(entry.path)
            if is_rescuezilla_image_dir(sub):
                real = os.path.realpath(os.fspath(sub))
                if real not in seen_real:
                    seen_real.add(real)
                    images.append(parse_rescuezilla_image(sub))
                _scan_snapshots_subdir(sub, seen_real, images)
    return images
