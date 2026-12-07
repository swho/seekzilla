"""Btrfs superblock 探測與系統 UUID 衝突檢查。

在核心掛載 Btrfs 映像前，直接由第一層虛擬磁區讀取邏輯位移 0x10000 的 primary superblock，
解析 fsid (UUID) 與 num_devices，並與 /sys/fs/btrfs/ 進行比對：
- 單裝置（num_devices == 1）：Linux 6.7+ 會自動啟用 temp_fsid 安全唯讀掛載。
- 多裝置（num_devices > 1）且 fsid 已存在於 /sys/fs/btrfs/：阻擋掛載並明確警示，避免污染本機多裝置 Btrfs。
"""

from __future__ import annotations

import os
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

BTRFS_SUPER_INFO_OFFSET = 0x10000  # 64 KiB
BTRFS_SUPER_INFO_SIZE = 4096
BTRFS_MAGIC = b"_BHRfS_M"

# 依 /usr/include/linux/btrfs_tree.h struct btrfs_super_block 定義之位移
_OFF_FSID = 0x20  # 16 bytes
_OFF_MAGIC = 0x40  # 8 bytes
_OFF_TOTAL_BYTES = 0x70  # le64
_OFF_BYTES_USED = 0x78  # le64
_OFF_NUM_DEVICES = 0x88  # le64
_OFF_SECTORSIZE = 0x90  # le32
_OFF_NODESIZE = 0x94  # le32
_OFF_LABEL = 0x12B  # 256 bytes (待以 offsetof 實測確認)


class ReadableDevice(Protocol):
    def read(self, offset: int, length: int) -> bytes: ...


@dataclass(frozen=True)
class BtrfsSuperblockInfo:
    fsid: str
    num_devices: int
    total_bytes: int
    bytes_used: int
    sectorsize: int
    nodesize: int
    label: str
    conflicts_with_host: bool
    safe_to_mount: bool
    warning_message: str


def list_host_btrfs_fsids(sysfs_root: Path = Path("/sys/fs/btrfs")) -> set[str]:
    """列出目前本機核心已登錄的所有 Btrfs fsid (UUID)。"""
    fsids: set[str] = set()
    if not sysfs_root.is_dir():
        return fsids
    try:
        for entry in os.scandir(os.fspath(sysfs_root)):
            if not entry.is_dir(follow_symlinks=False):
                continue
            name = entry.name.lower()
            try:
                uuid.UUID(name)
                fsids.add(name)
            except ValueError:
                continue
    except OSError:
        pass
    return fsids


def probe_btrfs_superblock(
    device: ReadableDevice,
    *,
    sysfs_root: Path = Path("/sys/fs/btrfs"),
) -> BtrfsSuperblockInfo:
    """從虛擬磁區 0x10000 讀取並解析 Btrfs superblock，檢查與本機 Btrfs UUID 衝突。"""
    sb = device.read(BTRFS_SUPER_INFO_OFFSET, BTRFS_SUPER_INFO_SIZE)
    if len(sb) < 0x230:
        raise ValueError("無法讀取完整的 Btrfs superblock")

    magic = sb[_OFF_MAGIC : _OFF_MAGIC + 8]
    if magic != BTRFS_MAGIC:
        raise ValueError(f"位移 0x10000 非有效的 Btrfs superblock（magic={magic!r}）")

    fsid_raw = sb[_OFF_FSID : _OFF_FSID + 16]
    fsid = str(uuid.UUID(bytes=fsid_raw)).lower()
    total_bytes = struct.unpack_from("<Q", sb, _OFF_TOTAL_BYTES)[0]
    bytes_used = struct.unpack_from("<Q", sb, _OFF_BYTES_USED)[0]
    num_devices = struct.unpack_from("<Q", sb, _OFF_NUM_DEVICES)[0]
    sectorsize = struct.unpack_from("<I", sb, _OFF_SECTORSIZE)[0]
    nodesize = struct.unpack_from("<I", sb, _OFF_NODESIZE)[0]
    label = sb[_OFF_LABEL : _OFF_LABEL + 256].split(b"\x00", 1)[0].decode("utf-8", errors="replace")

    host_fsids = list_host_btrfs_fsids(sysfs_root)
    conflicts = fsid in host_fsids

    if conflicts and num_devices > 1:
        safe = False
        warning = (
            f"偵測到多裝置 Btrfs（num_devices={num_devices}）且其 UUID ({fsid}) "
            f"與本機掛載中的 Btrfs 衝突，已阻擋掛載以保護本機檔案系統。"
        )
    elif conflicts and num_devices == 1:
        safe = True
        warning = (
            f"此單裝置 Btrfs 映像的 UUID ({fsid}) 與本機 Btrfs 相同，"
            f"Linux 6.7+ 核心將自動啟用 temp_fsid 安全隔離唯讀掛載。"
        )
    elif num_devices > 1:
        safe = False
        warning = (
            f"此 Btrfs 映像屬於多裝置陣列（num_devices={num_devices}），"
            f"單一磁區映像缺少其他成員裝置，可能無法安全完整掛載。"
        )
    else:
        safe = True
        warning = ""

    return BtrfsSuperblockInfo(
        fsid=fsid,
        num_devices=num_devices,
        total_bytes=total_bytes,
        bytes_used=bytes_used,
        sectorsize=sectorsize,
        nodesize=nodesize,
        label=label,
        conflicts_with_host=conflicts,
        safe_to_mount=safe,
        warning_message=warning,
    )
