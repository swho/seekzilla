"""免 root 虛擬檔案系統工廠模組。"""

from __future__ import annotations

from ..constants import normalize_fs_name
from ..partclone import VirtualPartitionDevice
from .base import EntryKind, FsNode, VirtualFilesystem
from .btrfs_fs import BtrfsVirtualFilesystem
from .fat_fs import FatVirtualFilesystem
from .ntfs_fs import NtfsVirtualFilesystem

__all__ = [
    "EntryKind",
    "FsNode",
    "VirtualFilesystem",
    "NtfsVirtualFilesystem",
    "FatVirtualFilesystem",
    "BtrfsVirtualFilesystem",
    "open_virtual_filesystem",
]


def open_virtual_filesystem(
    device: VirtualPartitionDevice,
    fs_type: str,
) -> VirtualFilesystem:
    """依檔案系統類型開啟對應的純使用者空間免 root 唯讀解析器。"""
    norm = normalize_fs_name(fs_type)
    if norm == "ntfs":
        return NtfsVirtualFilesystem(device)
    if norm == "vfat":
        return FatVirtualFilesystem(device)
    if norm == "btrfs":
        return BtrfsVirtualFilesystem(device)
    raise ValueError(f"尚未支援的檔案系統類型：{fs_type}")
