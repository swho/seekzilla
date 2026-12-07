"""rapidgzip 索引快取鍵與管理模組。

快取鍵組成（依規格 5.3）：
- IMG_ID（來自 Info-img-id.txt）
- 磁區名稱
- 排序後所有分片的 (檔名, 大小, mtime_ns)
- 首分片前 4 KiB 的 SHA-256
- 索引格式與 chunk_size（確保參數一致）
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from .constants import (
    CACHE_DIR,
    ESTIMATED_GZTOOL_INDEX_RATIO,
    ESTIMATED_HDD_BYTES_PER_SEC,
    INDEX_CHUNK_SIZE,
)
from .stream import IndexBuildResult


@dataclass(frozen=True)
class IndexInfo:
    cache_key: str
    index_path: Path
    meta_path: Path
    exists: bool
    index_size: int
    meta: dict


def compute_partition_cache_key(
    img_id: str,
    partition_name: str,
    split_paths: Sequence[Path | str],
    *,
    chunk_size: int = INDEX_CHUNK_SIZE,
    index_format: str = "gztool",
) -> str:
    """計算磁區索引的穩定 SHA-256 快取鍵（唯讀開啟首分片前 4 KiB）。"""
    paths = [Path(p) for p in split_paths]
    if not paths:
        raise ValueError("split_paths 不可為空")

    split_records: list[list] = []
    for p in paths:
        st = os.stat(os.fspath(p))
        split_records.append([p.name, st.st_size, st.st_mtime_ns])

    # 僅以 O_RDONLY 讀取首分片前 4 KiB
    fd = os.open(os.fspath(paths[0]), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        head_4k = os.pread(fd, 4096, 0)
    finally:
        os.close(fd)
    head_sha = hashlib.sha256(head_4k).hexdigest()

    payload = {
        "v": 1,
        "img_id": img_id,
        "partition": partition_name,
        "format": index_format,
        "chunk_size": chunk_size,
        "splits": split_records,
        "first_4k_sha256": head_sha,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class IndexCacheManager:
    """管理 ~/.cache/rescuezilla-browser/ 內的 rapidgzip 索引檔案。"""

    def __init__(self, cache_dir: Path = CACHE_DIR) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def get_info(self, cache_key: str) -> IndexInfo:
        idx_path = self.cache_dir / f"{cache_key}.gztool.idx"
        meta_path = self.cache_dir / f"{cache_key}.meta.json"
        exists = idx_path.is_file()
        size = idx_path.stat().st_size if exists else 0
        meta: dict = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        return IndexInfo(
            cache_key=cache_key,
            index_path=idx_path,
            meta_path=meta_path,
            exists=exists,
            index_size=size,
            meta=meta,
        )

    def save_metadata(
        self,
        cache_key: str,
        result: IndexBuildResult,
        *,
        image_name: str,
        partition_name: str,
        img_id: str,
    ) -> Path:
        meta_path = self.cache_dir / f"{cache_key}.meta.json"
        tmp_path = meta_path.with_name(f"{meta_path.name}.{os.getpid()}.tmp")
        data = {
            "cache_key": cache_key,
            "image_name": image_name,
            "partition_name": partition_name,
            "img_id": img_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "index_size": result.index_size,
            "compressed_bytes": result.compressed_bytes,
            "decompressed_bytes": result.decompressed_bytes,
            "elapsed_sec": round(result.elapsed_sec, 3),
            "avg_speed_bps": round(result.avg_speed_bps, 1),
            "chunk_size": result.chunk_size,
            "parallelization": result.parallelization,
        }
        tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(os.fspath(tmp_path), os.fspath(meta_path))
        return meta_path

    def delete_index(self, cache_key: str) -> bool:
        removed = False
        for suffix in (".gztool.idx", ".meta.json"):
            p = self.cache_dir / f"{cache_key}{suffix}"
            try:
                if p.exists():
                    p.unlink()
                    removed = True
            except OSError:
                pass
        return removed

    def cleanup_stale_tmp_files(self) -> int:
        """清除上次異常中止遺留的 .tmp 暫存索引檔。"""
        count = 0
        if not self.cache_dir.is_dir():
            return 0
        for p in self.cache_dir.glob("*.tmp"):
            try:
                p.unlink()
                count += 1
            except OSError:
                pass
        return count

    def total_cache_bytes(self) -> int:
        if not self.cache_dir.is_dir():
            return 0
        total = 0
        for p in self.cache_dir.iterdir():
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        return total


def estimate_index_build(
    compressed_bytes: int,
    estimated_decompressed_bytes: Optional[int] = None,
    *,
    hdd_bytes_per_sec: float = ESTIMATED_HDD_BYTES_PER_SEC,
) -> tuple[float, int]:
    """預估建立索引所需時間（秒）與預估索引空間（bytes）。"""
    est_seconds = compressed_bytes / max(1.0, hdd_bytes_per_sec)
    stream_est = (
        estimated_decompressed_bytes
        if (estimated_decompressed_bytes and estimated_decompressed_bytes > 0)
        else int(compressed_bytes * 2.2)
    )
    # 至少保留 64 KiB 下限
    est_index_bytes = max(65536, int(stream_est * ESTIMATED_GZTOOL_INDEX_RATIO))
    return est_seconds, est_index_bytes
