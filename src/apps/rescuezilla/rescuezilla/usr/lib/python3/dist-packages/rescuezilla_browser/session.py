"""免 root 磁區工作階段管理（取代核心 NBD 掛載，全程於一般使用者空間運作）。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Union

from .constants import DEFAULT_CACHE_MAX_BYTES
from .diff_layer import DiffError, LayeredPartitionDevice, open_layered_partition_device
from .fs import VirtualFilesystem, open_virtual_filesystem
from .metadata import PartitionInfo
from .partclone import VirtualPartitionDevice
from .stream import RandomAccessStream, open_compression_stream

# SeekableFrameStream 解壓 frame 快取占「記憶體快取上限」的比例；
# 其餘額度保留給 VirtualPartitionDevice 的區塊群組快取，兩者合計不超過使用者設定值。
SEEKIDX_FRAME_CACHE_FRACTION = 0.25
SEEKIDX_FRAME_CACHE_MIN_BYTES = 16 * 1024 * 1024

# 差異映像：Base（裝置群組快取＋frame 快取）與 Delta（chunk 快取＋frame 快取）的預算比例
DIFF_BASE_CACHE_FRACTION = 0.75

PartitionDevice = Union[VirtualPartitionDevice, LayeredPartitionDevice]


def split_cache_budget(cache_max_bytes: int, *, has_frame_cache: bool) -> tuple[int, Optional[int]]:
    """將使用者設定的快取上限切分為 (裝置區塊快取, seekidx frame 快取) 兩份預算。"""
    total = max(0, int(cache_max_bytes))
    if not has_frame_cache:
        return total, None
    frame_budget = max(SEEKIDX_FRAME_CACHE_MIN_BYTES, int(total * SEEKIDX_FRAME_CACHE_FRACTION))
    frame_budget = min(frame_budget, total // 2)
    return total - frame_budget, frame_budget


@dataclass(frozen=True)
class DiffCacheBudget:
    base_device_bytes: int
    base_frame_bytes: Optional[int]
    delta_chunk_bytes: int
    delta_frame_bytes: Optional[int]

    @property
    def total(self) -> int:
        return (
            self.base_device_bytes
            + (self.base_frame_bytes or 0)
            + self.delta_chunk_bytes
            + (self.delta_frame_bytes or 0)
        )


def split_diff_cache_budget(
    cache_max_bytes: int, *, base_has_frame_cache: bool, delta_has_frame_cache: bool
) -> DiffCacheBudget:
    """差異磁區：75% 給 Base（裝置＋frame 快取）、25% 給 Delta（chunk＋frame 快取），合計等於上限。"""
    total = max(0, int(cache_max_bytes))
    base_total = int(total * DIFF_BASE_CACHE_FRACTION)
    delta_total = total - base_total
    base_dev, base_frame = split_cache_budget(base_total, has_frame_cache=base_has_frame_cache)
    delta_chunk, delta_frame = split_cache_budget(delta_total, has_frame_cache=delta_has_frame_cache)
    return DiffCacheBudget(base_dev, base_frame, delta_chunk, delta_frame)


@dataclass
class PartitionSession:
    """代表一個已開啟的免 root 唯讀虛擬磁區與檔案系統工作階段。

    stream：完整映像為其解壓串流；差異映像為「基準映像」串流（has_index／load_index 皆作用於 Base）。
    """

    partition_key: str
    partition: PartitionInfo
    stream: Optional[RandomAccessStream]
    device: PartitionDevice
    fs: VirtualFilesystem
    open_seconds: float

    @property
    def is_diff(self) -> bool:
        return isinstance(self.device, LayeredPartitionDevice)

    @property
    def has_index(self) -> bool:
        return self.stream is None or self.stream.has_index

    def close(self) -> None:
        try:
            self.fs.close()
        finally:
            self.device.close()


class PartitionSessionManager:
    """管理所有已開啟的免 root 磁區工作階段（零系統掛載、關閉即刻釋放）。"""

    def __init__(self, *, cache_max_bytes: int = DEFAULT_CACHE_MAX_BYTES) -> None:
        self._cache_max_bytes = cache_max_bytes
        self._sessions: dict[str, PartitionSession] = {}
        self._lock = threading.Lock()

    @property
    def cache_max_bytes(self) -> int:
        return self._cache_max_bytes

    def set_cache_max_bytes(self, value: int) -> None:
        self._cache_max_bytes = max(32 * 1024 * 1024, int(value))

    @staticmethod
    def key_for(part: PartitionInfo) -> str:
        # 含 image_dir：差異備份與其基準映像即使共用 img_id 也絕不互相衝突
        return f"{part.image_dir}::{part.img_id}::{part.name}"

    def get_session(self, part: PartitionInfo) -> Optional[PartitionSession]:
        with self._lock:
            return self._sessions.get(self.key_for(part))

    @staticmethod
    def _maybe_load_index(sess: PartitionSession, index_path: Optional[Path]) -> None:
        if index_path is not None and sess.stream is not None and not sess.stream.has_index:
            sess.stream.load_index(index_path)

    def _open_device(
        self, part: PartitionInfo, index_path: Optional[Path]
    ) -> tuple[Optional[RandomAccessStream], PartitionDevice]:
        """開啟（並完整驗證）磁區裝置；失敗時已釋放所有串流與 fd。"""
        if part.is_diff:
            return self._open_diff_device(part, index_path)
        device_budget, frame_budget = split_cache_budget(
            self._cache_max_bytes,
            has_frame_cache=part.embedded_seekidx_path is not None,
        )
        stream = open_compression_stream(
            part.split_paths,
            part.compression,
            index_path=index_path or part.embedded_gzidx_path,
            embedded_seekidx_path=part.embedded_seekidx_path,
            frame_cache_max_bytes=frame_budget,
        )
        try:
            device = VirtualPartitionDevice(
                stream,
                cache_max_bytes=device_budget,
                verify_data_crc=True,
            )
        except BaseException:
            stream.close()
            raise
        return stream, device

    def _open_diff_device(
        self, part: PartitionInfo, index_path: Optional[Path]
    ) -> tuple[Optional[RandomAccessStream], PartitionDevice]:
        if not part.browsable:
            raise DiffError(part.disabled_reason or "差異磁區目前無法瀏覽")
        if (
            part.diff_meta_path is None
            or part.diff_base_dir is None
            or part.diff_base_bhash_path is None
            or not part.diff_base_split_paths
        ):
            raise DiffError(f"差異磁區 {part.name} 的基準映像資訊不完整")
        budget = split_diff_cache_budget(
            self._cache_max_bytes,
            base_has_frame_cache=part.diff_base_seekidx_path is not None,
            delta_has_frame_cache=part.embedded_seekidx_path is not None,
        )
        device = open_layered_partition_device(
            diff_dir=part.image_dir,
            base_dir=part.diff_base_dir,
            meta_path=part.diff_meta_path,
            delta_split_paths=part.split_paths,
            delta_compression=part.compression,
            delta_seekidx_path=part.embedded_seekidx_path,
            base_bhash_path=part.diff_base_bhash_path,
            base_split_paths=part.diff_base_split_paths,
            base_compression=part.diff_base_compression,
            base_seekidx_path=part.diff_base_seekidx_path,
            base_gzidx_path=index_path or part.diff_base_gzidx_path,
            manifest_entry=part.diff_manifest_entry,
            base_device_cache_bytes=budget.base_device_bytes,
            base_frame_cache_bytes=budget.base_frame_bytes,
            delta_chunk_cache_bytes=budget.delta_chunk_bytes,
            delta_frame_cache_bytes=budget.delta_frame_bytes,
        )
        return device.base_stream, device

    def open_partition(
        self,
        part: PartitionInfo,
        *,
        index_path: Optional[Path] = None,
    ) -> PartitionSession:
        key = self.key_for(part)
        with self._lock:
            existing = self._sessions.get(key)
        if existing is not None:
            self._maybe_load_index(existing, index_path)
            return existing

        t0 = time.monotonic()
        stream, device = self._open_device(part, index_path)
        fs: Optional[VirtualFilesystem] = None
        try:
            fs = open_virtual_filesystem(device, part.fs_type)  # type: ignore[arg-type]
            session = PartitionSession(
                partition_key=key,
                partition=part,
                stream=stream,
                device=device,
                fs=fs,
                open_seconds=time.monotonic() - t0,
            )
        except BaseException:
            try:
                if fs is not None:
                    fs.close()
            except Exception:
                pass
            finally:
                device.close()
            raise

        with self._lock:
            existing = self._sessions.get(key)
            if existing is None:
                self._sessions[key] = session
                return session
        # 其他執行緒已搶先開啟同一磁區：關閉本次開啟的資源並回傳既有工作階段
        session.close()
        self._maybe_load_index(existing, index_path)
        return existing

    def close_partition(self, part: PartitionInfo) -> None:
        key = self.key_for(part)
        with self._lock:
            sess = self._sessions.pop(key, None)
        if sess is not None:
            sess.close()

    def close_all(self) -> None:
        with self._lock:
            items = list(self._sessions.values())
            self._sessions.clear()
        for sess in items:
            try:
                sess.close()
            except Exception:
                pass
