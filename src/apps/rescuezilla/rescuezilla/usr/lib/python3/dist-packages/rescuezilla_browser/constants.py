"""全域常數與路徑設定。"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "Rescuezilla 映像檔瀏覽與復原工具"
APP_ID = "rescuezilla-browser"
# SeekZilla Browser 品牌（主視窗標題）；CLI 指令、APP_ID 與設定目錄維持 rescuezilla-browser 不變
BRAND_NAME = "SeekZilla Browser"
MAIN_WINDOW_TITLE = "SeekZilla Browser — 瞬尋唯讀映像瀏覽與選擇性安全復原（相容 Rescuezilla / Clonezilla）"

CACHE_DIR = Path.home() / ".cache" / APP_ID
STATE_DIR = Path.home() / ".local" / "state" / APP_ID
LOGS_DIR = STATE_DIR / "logs"
RUN_DIR = STATE_DIR / "run"
SETTINGS_FILE = STATE_DIR / "settings.json"

# rapidgzip 建索引與載入索引必須使用完全相同的參數，避免降採樣或分塊不一致
INDEX_CHUNK_SIZE = 16 * 1024 * 1024  # 16 MiB
INDEX_PARALLELIZATION = max(1, os.cpu_count() or 1)
INDEX_READ_BUFFER_SIZE = 32 * 1024 * 1024  # 32 MiB 緩衝區

# 小磁區門檻：<= 1.5 GiB 壓縮大小（涵蓋 nvme0n1p4 1.12 GB 等小磁區）可直接快速建索引或掛載
SMALL_PARTITION_MAX_COMPRESSED_BYTES = int(1.5 * 1024 * 1024 * 1024)

# 預設記憶體區塊快取上限（2 GiB，可調整）
DEFAULT_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024

# 預估 USB 外接硬碟循序讀取速度（實測 214 MB/s）
ESTIMATED_HDD_BYTES_PER_SEC = 214_000_000

# 預估 GZTOOL 索引大小比率（相對於未壓縮串流；將於小磁區實測驗證並保持保守估計）
ESTIMATED_GZTOOL_INDEX_RATIO = 0.0015  # ~0.15% (~1.2 GiB for 800 GiB stream)

SUPPORTED_COMPRESSIONS = frozenset({"gz", "uncompressed"})
SUPPORTED_FILESYSTEMS = frozenset({"ntfs", "btrfs", "vfat"})

FS_ALIASES = {
    "ntfs": "ntfs",
    "btrfs": "btrfs",
    "vfat": "vfat",
    "fat32": "vfat",
    "fat16": "vfat",
    "fat12": "vfat",
    "msdos": "vfat",
}

def default_source_dir() -> str:
    """回傳第一個存在的預設映像來源資料夾，適配 Live USB 與本機桌面環境。"""
    candidates = [
        os.environ.get("RZ_BROWSER_SOURCE_DIR", "").strip(),
        "/run/media/swho/1bca59b2-b11f-4356-b85b-32cb385a0408",
        "/mnt/backup",
        "/media/ubuntu",
        "/mnt",
        "/media",
        "/run/media",
        str(Path.home()),
    ]
    for cand in candidates:
        if cand and Path(cand).is_dir():
            return cand
    return str(Path.home())


DEFAULT_SOURCE_DIR = default_source_dir()

RECOVERY_COPY_BUFFER_SIZE = 4 * 1024 * 1024  # 4 MiB


def ensure_user_dirs() -> None:
    """確保一般使用者的快取與狀態目錄存在。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    RUN_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(RUN_DIR, 0o700)
    except OSError:
        pass


def normalize_fs_name(fs: str) -> str:
    """正規化檔案系統名稱。"""
    cleaned = fs.strip().lower()
    return FS_ALIASES.get(cleaned, cleaned)


def format_bytes(num_bytes: int | float) -> str:
    """將位元組數格式化為易讀字串（二進位制 KiB/MiB/GiB/TiB）。"""
    val = float(num_bytes)
    if val < 0:
        return f"-{format_bytes(-val)}"
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} PiB"


def format_duration(seconds: float) -> str:
    """將秒數格式化為繁體中文易讀時間。"""
    if seconds < 0 or seconds != seconds:  # NaN check
        return "計算中..."
    s = int(round(seconds))
    if s < 60:
        return f"{s} 秒"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} 分 {s:02d} 秒"
    h, m = divmod(m, 60)
    return f"{h} 小時 {m:02d} 分 {s:02d} 秒"
