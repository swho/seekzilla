"""無需 root 權限的虛擬檔案系統抽象層。"""

from __future__ import annotations

import io
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterator, Optional

from ..partclone import VirtualPartitionDevice


class EntryKind(Enum):
    DIR = "dir"
    FILE = "file"
    SYMLINK = "symlink"
    JUNCTION = "junction"
    SPECIAL = "special"


@dataclass(frozen=True)
class FsNode:
    """代表唯讀虛擬檔案系統中的單一目錄／檔案／特殊項目。"""

    name: str
    rel_path: str  # 以 POSIX '/' 分隔、相對於磁區根目錄，根目錄為 ""
    kind: EntryKind
    size: int
    mtime: Optional[float]  # UTC epoch seconds
    mode: Optional[int]  # POSIX 權限位元（僅 Btrfs 等具備 POSIX 權限者有值）
    link_target: Optional[str]
    physical_offset: Optional[int]  # 實體磁區位元組偏移（供排序復原使用）
    inode_key: Any  # 各後端內部唯一鍵（如 MFT segment / FAT cluster / (tree_id, ino)）
    is_subvolume: bool = False
    restricted: bool = False  # 例如 Linux root-only 權限或特殊受限標記
    note: str = ""

    @property
    def is_dir(self) -> bool:
        return self.kind == EntryKind.DIR

    @property
    def is_regular_file(self) -> bool:
        return self.kind == EntryKind.FILE

    @property
    def is_browsable_dir(self) -> bool:
        # 嚴禁跟隨 symlink 或 Windows junction，僅真正目錄可展開
        return self.kind == EntryKind.DIR


class DeviceFileAdapter(io.RawIOBase):
    """將執行緒安全的 VirtualPartitionDevice 包裝為獨立游標的唯讀 seekable 檔案物件。"""

    def __init__(self, device: VirtualPartitionDevice) -> None:
        super().__init__()
        self._device = device
        self._pos = 0
        self._lock = threading.Lock()

    def readable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        with self._lock:
            if whence == io.SEEK_SET:
                new_pos = offset
            elif whence == io.SEEK_CUR:
                new_pos = self._pos + offset
            elif whence == io.SEEK_END:
                new_pos = self._device.device_size + offset
            else:
                raise ValueError(f"無效的 whence: {whence}")
            if new_pos < 0:
                raise OSError("seek 位移不可小於 0")
            self._pos = new_pos
            return self._pos

    def tell(self) -> int:
        with self._lock:
            return self._pos

    def readinto(self, b: bytearray | memoryview) -> int:
        mv = memoryview(b).cast("B")
        with self._lock:
            if self._pos >= self._device.device_size or len(mv) == 0:
                return 0
            want = min(len(mv), self._device.device_size - self._pos)
            data = self._device.read(self._pos, want)
            n = len(data)
            mv[:n] = data
            self._pos += n
            return n


class VirtualFilesystem(ABC):
    """所有免 root 檔案系統後端（NTFS / FAT / Btrfs）的共同介面。"""

    fs_type: str = "unknown"
    supports_posix_metadata: bool = False

    @property
    @abstractmethod
    def volume_label(self) -> str: ...

    @abstractmethod
    def root_node(self) -> FsNode:
        """回傳磁區根目錄節點。"""

    @abstractmethod
    def list_dir(self, node: FsNode) -> list[FsNode]:
        """懶載入列出單一目錄的直接子項目（絕不跟隨 symlink／junction）。"""

    @abstractmethod
    def iter_file_chunks(
        self,
        node: FsNode,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> Iterator[bytes]:
        """串流讀取一般檔案內容。"""

    def get_physical_offset(self, node: FsNode) -> Optional[int]:
        """取得檔案第一個實體區塊的磁區偏移量（供實體位移排序復原用）。"""
        return node.physical_offset

    def get_authoritative_size(self, node: FsNode) -> Optional[int]:
        """取得一般檔案的權威位元組大小（供復原寫入後嚴格核對位元組數）。"""
        if not node.is_regular_file:
            return None
        return node.size

    def close(self) -> None:
        pass

    def __enter__(self) -> "VirtualFilesystem":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
