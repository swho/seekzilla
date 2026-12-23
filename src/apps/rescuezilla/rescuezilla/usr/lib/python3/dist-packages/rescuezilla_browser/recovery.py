"""選擇性安全復原引擎（免 root、實體位移排序、原子寫入、錯誤容忍與日誌）。

安全原則：
1. 目的資料夾絕不可位於任何來源映像目錄內。
2. 嚴禁跟隨任何 symlink 或 Windows NTFS junction / reparse point。
3. 所有復原檔案一律先寫入同目錄暫存檔 .{name}.rz-tmp.{pid}.{seq}（O_EXCL|O_NOFOLLOW 建立），
   完整寫入並核對位元組數（及選用 SHA-256）後才原子改名為最終檔名：
   覆蓋策略使用 os.replace()；其餘（全新目標）使用 renameat2(RENAME_NOREPLACE)（不支援時退回
   os.link() 或重新檢查後 os.replace()），絕不覆蓋並行出現的外部檔案。
   因此即使遭 SIGKILL／斷電／OOM，最終檔名上也絕不會出現截斷的半成品（以 SKIP 重跑必可正確補齊）；
   取消、失敗或位元組數不符時必刪除本次建立的暫存檔。
4. 單檔錯誤絕不中斷整體復原，記錄詳細原因與建議處理方式並輸出日誌至 ~/.local/state/rescuezilla-browser/logs/。
5. 複製緩衝區使用 4 MiB、避免逐檔 fsync；支援依實體磁區偏移排序加速傳統硬碟＋gzip 讀取。
6. 小檔案（<= 2 MiB）由背景讀取執行緒依排序順序預讀（最多 64 筆、48 MiB），與目的端寫入重疊；
   大檔案由寫入端直接串流讀取，期間背景執行緒暫停，來源檔案系統同一時間只會有一個復原執行緒存取。
7. 五個階段（mkdir / sort / copy / dir_meta / syncfs）皆提供節流進度回報並可即時取消。
"""

from __future__ import annotations

import bisect
import ctypes
import errno
import hashlib
import os
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from itertools import chain
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional, Sequence

from .constants import LOGS_DIR, RECOVERY_COPY_BUFFER_SIZE, format_bytes, format_duration
from .fs.base import EntryKind, FsNode, VirtualFilesystem, memory_budget
from .stream import CancelledError

# 進度回報節流間隔（秒）：掃描與復原各階段共用
PROGRESS_THROTTLE_SEC = 0.15

# 背景預讀（producer-consumer I/O 重疊）參數
PREFETCH_SMALL_FILE_MAX_BYTES = 2 * 1024 * 1024
PREFETCH_MAX_ITEMS = 64
PREFETCH_MAX_BUFFERED_BYTES = 48 * 1024 * 1024
# 預讀時若來源實際吐出的位元組遠超權威大小，立即停止讀取並判定失敗（防止損毀來源撐爆記憶體）
PREFETCH_OVERREAD_LIMIT_BYTES = PREFETCH_SMALL_FILE_MAX_BYTES + RECOVERY_COPY_BUFFER_SIZE

# 來源循序預讀：每批先收集這麼多壓縮資料再依磁碟位置讀取；最多保留幾批、最多領先寫入端多少檔案內容
READAHEAD_BATCH_BYTES = 64 * 1024 * 1024
READAHEAD_MAX_BATCHES = 4
READAHEAD_LEAD_BYTES = 256 * 1024 * 1024
READAHEAD_MERGE_GAP_BYTES = 1024 * 1024
READAHEAD_IO_BYTES = 4 * 1024 * 1024

# 復原階段名稱
PHASE_MKDIR = "mkdir"
PHASE_SORT = "sort"
PHASE_COPY = "copy"
PHASE_DIR_META = "dir_meta"
PHASE_SYNCFS = "syncfs"
PHASE_DONE = "done"


class PathMode(Enum):
    FULL_RELATIVE = "full_relative"  # 保留自磁區根目錄起算的完整相對路徑（預設）
    SELECTED_NAME_ONLY = "selected_name_only"  # 僅保留勾選資料夾／檔案本身名稱


class ConflictPolicy(Enum):
    SKIP = "skip"  # 預設：略過已存在
    OVERWRITE = "overwrite"  # 覆蓋（原子替換）
    RENAME = "rename"  # 自動改名（name (1).ext）


@dataclass(frozen=True)
class SelectionSpec:
    """精確表達三態勾選結果：已勾選的頂層節點＋（若有半選目錄）被排除的子路徑集合。"""

    selected_nodes: tuple[FsNode, ...]
    excluded_rel_paths: frozenset[str] = frozenset()


@dataclass
class PlannedItem:
    node: FsNode
    dest_rel_path: str  # 相對於目的資料夾的路徑


@dataclass
class RecoveryPlan:
    dirs: list[PlannedItem] = field(default_factory=list)
    files: list[PlannedItem] = field(default_factory=list)
    symlinks: list[PlannedItem] = field(default_factory=list)
    skipped_specials: list[tuple[FsNode, str]] = field(default_factory=list)
    scan_errors: list[tuple[str, str]] = field(default_factory=list)
    total_bytes: int = 0

    @property
    def total_files(self) -> int:
        return len(self.files)

    @property
    def total_dirs(self) -> int:
        return len(self.dirs)

    @property
    def total_symlinks(self) -> int:
        return len(self.symlinks)


@dataclass(frozen=True)
class RecoveryProgress:
    files_done: int
    files_total: int
    bytes_done: int
    bytes_total: int
    current_file: str
    elapsed_sec: float
    speed_bps: float
    eta_sec: float
    paused: bool = False
    verifying: bool = False
    phase: str = PHASE_COPY  # mkdir / sort / copy / dir_meta / syncfs / done
    phase_done: int = 0
    phase_total: int = 0


@dataclass
class RecoveryRecord:
    rel_path: str
    dest_path: str
    status: str  # "ok", "skipped_exists", "skipped_special", "error", "warning"
    size: int = 0
    message: str = ""


@dataclass
class RecoveryReport:
    started_at: str
    finished_at: str
    elapsed_sec: float
    dest_dir: Path
    path_mode: PathMode
    conflict_policy: ConflictPolicy
    sorted_by_physical_offset: bool
    verify_hash: bool
    cancelled: bool = False
    cancelled_in_syncfs: bool = False
    files_ok: int = 0
    symlinks_ok: int = 0
    dirs_created: int = 0
    bytes_written: int = 0
    skipped_existing: int = 0
    skipped_special: int = 0
    failed: int = 0
    avg_speed_bps: float = 0.0
    records: list[RecoveryRecord] = field(default_factory=list)
    log_path: Optional[Path] = None


def _make_temp_path(parent: Path, target_name: str, tag: str, seq: int) -> Path:
    """建立同目錄隱藏暫存檔路徑；若原檔名加前後綴超過 255 bytes (NAME_MAX)，自動改用短暫存名。"""
    suffix = f".{tag}.{os.getpid()}.{seq}"
    candidate = f".{target_name}{suffix}"
    if len(os.fsencode(candidate)) > 255:
        candidate = suffix  # 例如 ".rz-tmp.<pid>.<seq>"（約 20 bytes）
    return parent / candidate


def validate_destination_dir(dest_dir: Path, forbidden_source_dirs: Sequence[Path]) -> None:
    """確保復原目標目錄合法且絕不位於任何來源映像資料夾內。"""
    dest_resolved = Path(dest_dir).resolve()
    if dest_resolved.exists() and not dest_resolved.is_dir():
        raise ValueError(f"目標路徑不是資料夾：{dest_resolved}")
    for src in forbidden_source_dirs:
        src_resolved = Path(src).resolve()
        try:
            dest_resolved.relative_to(src_resolved)
            raise ValueError(
                f"為保護原始備份，復原目的目錄 ({dest_resolved}) 不可位於來源映像目錄 ({src_resolved}) 之內！"
            )
        except ValueError as exc:
            if "為保護原始備份" in str(exc):
                raise
            # not relative -> safe


_LIBC_SYNCFS = None
_LIBC_SYNCFS_TRIED = False


def _open_dir_fd(path: Path) -> Optional[int]:
    """以唯讀目錄 fd 開啟 path（O_RDONLY | O_DIRECTORY | O_CLOEXEC），失敗回傳 None。"""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        return os.open(os.fspath(path), flags)
    except OSError:
        return None


def _sync_destination_fs(dest_root: Path, dir_fd: Optional[int] = None) -> Optional[str]:
    """同步目的資料夾所在檔案系統（優先使用 Linux syncfs 並檢查 errno 回報 writeback 錯誤）。

    dir_fd：若提供，必須是「寫入開始前」即已開啟的目的目錄 fd。Linux syncfs() 依該 struct file
    開啟時取樣的 errseq_t 回報錯誤，因此提早開啟才能涵蓋整個復原期間的 writeback 錯誤；
    此函式不會關閉呼叫端提供的 dir_fd。未提供時才於此臨時開啟（僅能偵測開啟之後發生的錯誤）。

    成功回傳 None；若偵測到 writeback 或同步失敗則回傳錯誤訊息。
    """
    global _LIBC_SYNCFS, _LIBC_SYNCFS_TRIED
    if not _LIBC_SYNCFS_TRIED:
        _LIBC_SYNCFS_TRIED = True
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fn = getattr(libc, "syncfs", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_int]
                fn.restype = ctypes.c_int
                _LIBC_SYNCFS = fn
        except OSError:
            _LIBC_SYNCFS = None

    if _LIBC_SYNCFS is not None:
        fd = -1
        owns_fd = dir_fd is None
        try:
            if dir_fd is not None:
                fd = dir_fd
            else:
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
                fd = os.open(os.fspath(dest_root), flags)
            ctypes.set_errno(0)
            rc = _LIBC_SYNCFS(fd)
            if rc == 0:
                return None
            err_no = ctypes.get_errno()
            err_str = os.strerror(err_no) if err_no else f"rc={rc}"
            return f"目的檔案系統 syncfs 失敗（可能有未寫入完成的資料或磁碟 I/O 錯誤）：{err_str}"
        except OSError as exc:
            return f"無法開啟目的目錄進行 syncfs：{exc}"
        finally:
            if owns_fd and fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if hasattr(os, "sync"):
        try:
            os.sync()
            return None
        except OSError as exc:
            return f"os.sync 失敗：{exc}"
    return None


def _run_syncfs_cancellable(
    dest_root: Path,
    cancel_event: Optional[threading.Event],
    on_tick: Optional[Callable[[], None]] = None,
    *,
    poll_sec: float = 0.1,
    dir_fd: Optional[int] = None,
) -> tuple[Optional[str], bool]:
    """於背景 daemon 執行緒執行 syncfs，主執行緒每 poll_sec 輪詢取消旗標。

    dir_fd：寫入開始前即開啟的目的目錄 fd。此處先 os.dup() 一份交由背景執行緒獨占並自行關閉
    （dup 共用同一 struct file，errseq_t 取樣點不變），因此即使放棄等待後呼叫端立即關閉原 fd，
    背景執行緒也絕不會對已關閉或被重複使用的 fd 編號呼叫 syncfs。

    回傳 (錯誤訊息或 None, 是否因取消而放棄等待)。放棄等待時，核心仍會在背景持續將資料寫回磁碟。
    """
    outcome: dict[str, Optional[str]] = {}
    thread_fd: Optional[int] = None
    if dir_fd is not None:
        try:
            thread_fd = os.dup(dir_fd)
        except OSError:
            thread_fd = None

    def _target() -> None:
        try:
            if thread_fd is not None:
                outcome["err"] = _sync_destination_fs(dest_root, dir_fd=thread_fd)
            else:
                outcome["err"] = _sync_destination_fs(dest_root)
        except Exception as exc:  # 防禦：任何非預期例外都轉為錯誤訊息
            outcome["err"] = f"syncfs 發生非預期例外：{exc}"
        finally:
            if thread_fd is not None:
                try:
                    os.close(thread_fd)
                except OSError:
                    pass

    t = threading.Thread(target=_target, name="rz-recovery-syncfs", daemon=True)
    t.start()
    while True:
        t.join(poll_sec)
        if not t.is_alive():
            return outcome.get("err"), False
        if cancel_event is not None and cancel_event.is_set():
            return None, True
        if on_tick is not None:
            on_tick()


def _sanitize_rel_path(rel_path: str, *, is_posix: bool = False) -> Path:
    """將虛擬檔案系統的相對路徑轉為安全子路徑，阻擋 '..' 或絕對路徑逃逸。"""
    normalized = rel_path if is_posix else rel_path.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p and p != "."]
    safe_parts: list[str] = []
    for part in parts:
        if part == "..":
            safe_parts.append("_parent_")
        else:
            safe_parts.append(part.replace("\x00", "_"))
    return Path(*safe_parts) if safe_parts else Path("_root_")


def _ensure_safe_dir_chain(dest_root: Path, rel_dir: Path) -> Path:
    """逐層檢查並建立目的目錄鏈，絕不跟隨目的資料夾內既有 symlink，防止路徑逃逸。"""
    cur = dest_root
    for part in rel_dir.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if os.path.islink(os.fspath(cur)):
            raise OSError(
                f"目的路徑包含既有符號連結 '{cur}'，為防止路徑逃逸至目的資料夾外已拒絕寫入"
            )
        if os.path.exists(os.fspath(cur)):
            if not os.path.isdir(os.fspath(cur)):
                raise OSError(f"目的父路徑不是資料夾：{cur}")
        else:
            os.mkdir(os.fspath(cur))
    resolved = cur.resolve()
    try:
        resolved.relative_to(dest_root)
    except ValueError as exc:
        raise OSError(f"目的路徑 '{cur}' 解析後超出目的資料夾 '{dest_root}'，已拒絕寫入") from exc
    return cur


def _is_excluded(rel_path: str, excluded: frozenset[str]) -> bool:
    if not excluded:
        return False
    if rel_path in excluded:
        return True
    # 檢查是否有祖先路徑被排除
    cur = rel_path
    while "/" in cur:
        cur = cur.rsplit("/", 1)[0]
        if cur in excluded:
            return True
    return False


def _compute_dest_rel(node: FsNode, anchor_rel: str, anchor_name: str, path_mode: PathMode) -> str:
    if path_mode == PathMode.FULL_RELATIVE:
        return node.rel_path
    # SELECTED_NAME_ONLY：以勾選的頂層項目名稱為根
    if not anchor_rel:
        return node.rel_path
    if node.rel_path == anchor_rel:
        return anchor_name
    prefix = anchor_rel + "/"
    if node.rel_path.startswith(prefix):
        suffix = node.rel_path[len(prefix) :]
        return f"{anchor_name}/{suffix}"
    return node.name


def _release_prepared(fs: VirtualFilesystem) -> None:
    release = getattr(fs, "release_prepared", None)
    if release is not None:
        release()


def scan_recovery_selection(
    fs: VirtualFilesystem,
    selection: SelectionSpec,
    *,
    path_mode: PathMode = PathMode.FULL_RELATIVE,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> RecoveryPlan:
    """非同步安全掃描已勾選項目，計算總檔案數與總容量（嚴禁跟隨 symlink / junction）。"""
    plan = RecoveryPlan()
    excluded = selection.excluded_rel_paths
    visited_inodes: set[object] = set()
    seen_source_files: set[str] = set()
    def _check_cancel(_done: int = 0) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("已取消掃描")

    # 先逐層列出所有目錄，讓後端可依磁碟順序批次讀取（避免傳統硬碟來回尋軌）；
    # 計畫仍由下方 _visit() 以原本的順序與規則建立，只是直接取用這裡的結果。
    listings: dict[object, tuple[str, list[FsNode] | Exception]] = {}
    found_files = 0
    found_bytes = 0
    last_emit_ts = 0.0

    def _maybe_emit(cur_rel: str) -> None:
        # 依時間節流（0.15 秒）回報，避免大量小檔案時以固定筆數間隔洗版 UI 事件佇列
        nonlocal last_emit_ts
        if progress_cb is None:
            return
        now = time.monotonic()
        if last_emit_ts and (now - last_emit_ts) < PROGRESS_THROTTLE_SEC:
            return
        last_emit_ts = now
        progress_cb(found_files, found_bytes, cur_rel)

    def _collect_listings() -> None:
        nonlocal found_files, found_bytes
        level = [n for n in selection.selected_nodes if n.kind == EntryKind.DIR]
        while level:
            todo: dict[object, FsNode] = {}
            for node in level:
                if node.inode_key not in listings and not (node.rel_path and _is_excluded(node.rel_path, excluded)):
                    todo.setdefault(node.inode_key, node)
            level = []
            prepare = getattr(fs, "prepare_dirs", None)
            if prepare is not None and len(todo) > 1:
                try:
                    prepare(list(todo.values()), _check_cancel)
                except CancelledError:
                    raise
                except Exception:
                    pass  # 僅為加速；list_dir() 會逐一照原方式讀取
            for key, node in todo.items():
                _check_cancel()
                try:
                    children = fs.list_dir(node)
                except Exception as exc:
                    listings[key] = (node.rel_path, exc)
                    continue
                listings[key] = (node.rel_path, children)
                for child in children:
                    if child.kind == EntryKind.DIR:
                        level.append(child)
                    elif child.kind == EntryKind.FILE and not _is_excluded(child.rel_path, excluded):
                        found_files += 1
                        found_bytes += max(0, child.size)
                        _maybe_emit(child.rel_path)
                _maybe_emit(node.rel_path)

    def _visit(node: FsNode, anchor_rel: str, anchor_name: str) -> None:
        _check_cancel()
        if node.rel_path and _is_excluded(node.rel_path, excluded):
            return

        dest_rel = _compute_dest_rel(node, anchor_rel, anchor_name, path_mode)

        if node.kind == EntryKind.DIR:
            # 防止損壞檔案系統造成目錄循環
            if node.inode_key in visited_inodes:
                plan.skipped_specials.append((node, "偵測到重複目錄節點，為避免迴圈已略過"))
                return
            visited_inodes.add(node.inode_key)

            if dest_rel:
                plan.dirs.append(PlannedItem(node=node, dest_rel_path=dest_rel))

            listed_path, children = listings.pop(node.inode_key, ("", None))
            if children is None or listed_path != node.rel_path:
                try:
                    children = fs.list_dir(node)
                except Exception as exc:
                    children = exc
            if isinstance(children, Exception):
                plan.scan_errors.append((node.rel_path or "/", f"列出目錄失敗：{children}"))
                return

            for child in children:
                _visit(child, anchor_rel, anchor_name)

        elif node.kind == EntryKind.FILE:
            # 僅依來源路徑去重（避免重複勾選同一來源檔）；不同來源檔若映射到同目的檔名
            # 交由復原階段依衝突策略顯式處理（略過/改名/報錯），絕不無聲丟棄。
            if node.rel_path in seen_source_files:
                return
            seen_source_files.add(node.rel_path)
            plan.files.append(PlannedItem(node=node, dest_rel_path=dest_rel))
            plan.total_bytes += max(0, node.size)

        elif node.kind == EntryKind.SYMLINK:
            if fs.supports_posix_metadata and node.link_target is not None:
                plan.symlinks.append(PlannedItem(node=node, dest_rel_path=dest_rel))
            else:
                reason = node.note or "非 POSIX 符號連結（不跟隨，已安全略過）"
                plan.skipped_specials.append((node, reason))

        elif node.kind == EntryKind.JUNCTION:
            reason = node.note or "Windows NTFS Junction / Mount Point（不跟隨，已安全略過）"
            plan.skipped_specials.append((node, reason))

        else:
            reason = node.note or "特殊檔案（FIFO / Socket / 裝置檔 / 雲端佔位符，已略過）"
            plan.skipped_specials.append((node, reason))

    try:
        _collect_listings()
        for top in selection.selected_nodes:
            _visit(top, top.rel_path, top.name)
    finally:
        _release_prepared(fs)

    if progress_cb is not None:
        progress_cb(len(plan.files), plan.total_bytes, "")
    return plan


def check_free_space(dest_dir: Path, required_bytes: int) -> tuple[bool, int]:
    """檢查目標目錄所在磁碟剩餘空間是否足夠。"""
    probe = Path(dest_dir)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(os.fspath(probe))
    return usage.free >= required_bytes, int(usage.free)


def sort_planned_files(
    items: Sequence[PlannedItem],
    *,
    fs: Optional[VirtualFilesystem] = None,
    by_physical_offset: bool = True,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
    paused_cb: Optional[Callable[[int, int, str], None]] = None,
    side_reads: Optional[dict[int, list[tuple[int, int]]]] = None,
) -> list[PlannedItem]:
    """依實體磁區偏移量排序；若無實體偏移（例如 resident/inline 檔案）退回 (parent_dir, inode_key)。

    取得實體偏移可能需逐筆讀取 $MFT（大量檔案時耗時數十秒），因此逐筆檢查 cancel_event / pause_event
    並以 progress_cb(done, total, rel_path) 節流回報進度；進入暫停前先呼叫 paused_cb(done, total, rel_path)。
    取消時拋出 CancelledError。

    side_reads：若提供，分散在多處的檔案改排在其最後一個片段的位置，並填入
    {結果中的索引: [讀該檔案之前應先保留的片段 (位移, 長度)]}。
    """
    if not by_physical_offset:
        return list(items)

    late: dict[object, tuple[int, list[tuple[int, int]]]] = {}

    def _sort_key(item: PlannedItem) -> tuple:
        off = item.node.physical_offset
        if late and item.node.inode_key in late:
            off = late[item.node.inode_key][0]
        if off is None and fs is not None:
            try:
                off = fs.get_physical_offset(item.node)
            except Exception:
                off = None
        if off is not None and off >= 0:
            return (0, off, "")
        parent = item.node.rel_path.rsplit("/", 1)[0] if "/" in item.node.rel_path else ""
        return (1, str(parent), str(item.node.inode_key))

    total = len(items)
    keyed: list[tuple[tuple, PlannedItem]] = []
    last_emit_ts = 0.0
    prepared = 0

    def _step(done: int, rel_path: str = "") -> None:
        nonlocal last_emit_ts
        if pause_event is not None and pause_event.is_set():
            if paused_cb is not None:
                paused_cb(max(prepared, done - 1), total, rel_path)
            _wait_if_paused(pause_event, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("使用者已取消復原")
        if progress_cb is not None and done:
            now = time.monotonic()
            if not last_emit_ts or (now - last_emit_ts) >= PROGRESS_THROTTLE_SEC:
                last_emit_ts = now
                progress_cb(max(prepared, done), total, rel_path)

    # 依 $MFT 順序一次載入所有檔案的位置，避免逐檔來回讀取同一段映像
    prepare = getattr(fs, "prepare_files", None)
    if prepare is not None and total:
        try:
            nodes = [item.node for item in items]
            prepare(nodes, _step)
            prepared = total
            if side_reads is not None:
                late = fs.plan_side_reads(nodes)
        except CancelledError:
            raise
        except Exception:
            pass  # 僅為加速；下方仍會逐檔照原方式讀取
    for done, item in enumerate(items, start=1):
        _step(done, item.node.rel_path)
        keyed.append((_sort_key(item), item))
    # list.sort 為穩定排序：鍵值相同時維持原始順序（與舊版 sorted(items, key=...) 完全一致）
    keyed.sort(key=lambda kv: kv[0])
    if side_reads is not None and late:
        offsets = [key[1] if key[0] == 0 else float("inf") for key, _item in keyed]
        for off, length in sorted(ext for _last, early in late.values() for ext in early):
            side_reads.setdefault(bisect.bisect_left(offsets, off), []).append((off, length))
    if progress_cb is not None:
        progress_cb(total, total, "")
    return [item for _key, item in keyed]


def _resolve_conflict_path(target: Path, policy: ConflictPolicy) -> tuple[Optional[Path], bool]:
    """依衝突策略決定實際寫入路徑，回傳 (目標路徑或 None 表示略過, 是否略過已存在)。"""
    if not os.path.lexists(os.fspath(target)):
        return target, False
    if policy == ConflictPolicy.SKIP:
        return None, True
    if policy == ConflictPolicy.OVERWRITE:
        return target, False
    # ConflictPolicy.RENAME
    stem = target.stem
    suffix = target.suffix
    parent = target.parent
    idx = 1
    while True:
        cand = parent / f"{stem} ({idx}){suffix}"
        if not os.path.lexists(os.fspath(cand)):
            return cand, False
        idx += 1


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_LIBC_RENAMEAT2 = None
_LIBC_RENAMEAT2_TRIED = False


def _renameat2_noreplace(src: Path, dst: Path) -> Optional[int]:
    """呼叫 Linux renameat2(RENAME_NOREPLACE)。成功回傳 0；失敗回傳 errno；libc 無此函式回傳 None。"""
    global _LIBC_RENAMEAT2, _LIBC_RENAMEAT2_TRIED
    if not _LIBC_RENAMEAT2_TRIED:
        _LIBC_RENAMEAT2_TRIED = True
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fn = getattr(libc, "renameat2", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
                fn.restype = ctypes.c_int
                _LIBC_RENAMEAT2 = fn
        except OSError:
            _LIBC_RENAMEAT2 = None
    if _LIBC_RENAMEAT2 is None:
        return None
    ctypes.set_errno(0)
    rc = _LIBC_RENAMEAT2(
        _AT_FDCWD, os.fsencode(os.fspath(src)), _AT_FDCWD, os.fsencode(os.fspath(dst)), _RENAME_NOREPLACE
    )
    if rc == 0:
        return 0
    return ctypes.get_errno() or errno.EIO


def _atomic_install(tmp_path: Path, target: Path, *, allow_replace: bool) -> None:
    """將已完整寫入並驗證的暫存檔原子改名為最終檔名。

    allow_replace=True（覆蓋策略）：os.replace() 原子替換既有目標。
    allow_replace=False（全新目標）：絕不覆蓋並行出現的外部檔案——
      1. renameat2(RENAME_NOREPLACE)（ext4 / btrfs / xfs / vfat / exfat / ntfs3 / tmpfs 皆支援）；
      2. 不支援時退回 os.link()（同樣具備「目標已存在即失敗」語意）後刪除暫存檔；
      3. 兩者皆不支援（例如部分 FUSE）時，重新檢查目標不存在後以 os.replace() 原子改名。
    任何路徑下，最終檔名要嘛不存在、要嘛是完整檔案；目標已存在時拋出 FileExistsError，暫存檔交由呼叫端清除。
    """
    if allow_replace:
        os.replace(os.fspath(tmp_path), os.fspath(target))
        return

    err_no = _renameat2_noreplace(tmp_path, target)
    if err_no == 0:
        return
    if err_no == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, "目標檔案於復原期間被其他程式建立，為避免覆蓋已拒絕", os.fspath(target))
    if err_no is not None and err_no not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
        raise OSError(err_no, os.strerror(err_no), os.fspath(target))

    try:
        os.link(os.fspath(tmp_path), os.fspath(target), follow_symlinks=False)
    except FileExistsError as exc:
        raise FileExistsError(
            errno.EEXIST, "目標檔案於復原期間被其他程式建立，為避免覆蓋已拒絕", os.fspath(target)
        ) from exc
    except OSError:
        # 此檔案系統不支援硬連結：最後防線為重新檢查後原子改名（殘留極小競態窗口，但絕不產生截斷檔）
        if os.path.lexists(os.fspath(target)):
            raise FileExistsError(
                errno.EEXIST, "目標檔案於復原期間被其他程式建立，為避免覆蓋已拒絕", os.fspath(target)
            )
        os.replace(os.fspath(tmp_path), os.fspath(target))
        return
    try:
        os.unlink(os.fspath(tmp_path))
    except OSError:
        pass


def _wait_if_paused(
    pause_event: Optional[threading.Event],
    cancel_event: Optional[threading.Event],
) -> None:
    if pause_event is None:
        return
    while pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("使用者已取消復原")
        time.sleep(0.1)


def _sha256_file(path: Path, cancel_event: Optional[threading.Event] = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError("使用者已取消驗證")
            chunk = f.read(RECOVERY_COPY_BUFFER_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def write_recovery_log(report: RecoveryReport, logs_dir: Path = LOGS_DIR) -> Path:
    """將復原摘要與詳細紀錄寫入 ~/.local/state/rescuezilla-browser/logs/。"""
    logs_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = logs_dir / f"recovery-{ts}-{os.getpid()}.log"
    lines = [
        "=== Rescuezilla 選擇性復原日誌 ===",
        f"開始時間：{report.started_at}",
        f"結束時間：{report.finished_at}",
        f"耗時：{format_duration(report.elapsed_sec)} ({report.elapsed_sec:.2f}s)",
        f"目的目錄：{report.dest_dir}",
        f"路徑模式：{report.path_mode.value}",
        f"衝突策略：{report.conflict_policy.value}",
        f"實體位移排序：{'開啟' if report.sorted_by_physical_offset else '關閉'}",
        f"落盤雜湊校驗：{'開啟' if report.verify_hash else '關閉'}",
        f"是否中途取消：{'是' if report.cancelled else '否'}",
        f"成功檔案：{report.files_ok}，符號連結：{report.symlinks_ok}，建立目錄：{report.dirs_created}",
        f"總寫入位元組：{format_bytes(report.bytes_written)} ({report.bytes_written} B)",
        f"平均速率：{report.avg_speed_bps / 1e6:.2f} MB/s",
        f"略過已存在：{report.skipped_existing}，略過特殊項目：{report.skipped_special}，失敗：{report.failed}",
        "",
        "--- 詳細項目紀錄 ---",
    ]
    for rec in report.records:
        if rec.status != "ok":
            lines.append(f"[{rec.status.upper()}] {rec.rel_path} -> {rec.dest_path} | {rec.message}")
    ok_count = sum(1 for r in report.records if r.status == "ok")
    lines.append(f"（另有 {ok_count} 筆成功複製紀錄省略顯示）")
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log_path


@dataclass
class _PrefetchedFile:
    """背景讀取執行緒交給寫入端的單一檔案結果。

    direct=True 表示寫入端必須自行以 fs.iter_file_chunks() 串流讀取（大檔案或預期會略過的檔案），
    此時背景執行緒會暫停直到寫入端呼叫 done(index)。
    """

    index: int
    direct: bool
    size_known: bool = False
    expected_size: Optional[int] = None
    size_error: Optional[BaseException] = None
    chunks: list[bytes] = field(default_factory=list)
    nbytes: int = 0
    read_error: Optional[BaseException] = None

    def replay(self) -> Iterator[bytes]:
        """依原順序回放預讀資料；若預讀途中失敗，於回放完已讀部分後拋出相同例外（與直接讀取語意一致）。"""
        yield from self.chunks
        if self.read_error is not None:
            raise self.read_error


class _SourceReadAhead:
    """在讀取執行緒之前，先依磁碟順序把接下來要用到的壓縮資料讀進系統的檔案快取。

    完全是提示性質：這裡讀到的內容直接丟棄，實際復原仍由原本的路徑讀取、解壓與驗證。
    因此預讀失敗、來源位置未知或快取被系統回收，都只會變慢，不會影響復原結果。
    """

    def __init__(
        self,
        fs: VirtualFilesystem,
        items: Sequence[PlannedItem],
        *,
        skip_hint: Optional[Callable[[PlannedItem], bool]] = None,
        pause_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
        batch_bytes: Optional[int] = None,
        lead_bytes: int = READAHEAD_LEAD_BYTES,
        side_reads: Optional[dict[int, list[tuple[int, int]]]] = None,
    ) -> None:
        self._fs = fs
        self._side_reads = side_reads or {}
        self._items = items
        self._skip_hint = skip_hint
        self._pause_event = pause_event
        self._cancel_event = cancel_event
        if batch_bytes is None:
            batch_bytes = memory_budget(READAHEAD_BATCH_BYTES * READAHEAD_MAX_BATCHES) // READAHEAD_MAX_BATCHES
        self._batch_bytes = max(1, int(batch_bytes))
        self._lead_bytes = max(1, int(lead_bytes))
        self._starts = [0]  # 各檔案在「依序串接的內容」中的起點
        for item in items:
            self._starts.append(self._starts[-1] + max(0, item.node.size))
        self._cond = threading.Condition()
        self._ready = 0  # 已預讀到的位置
        self._used = 0  # 讀取端目前的位置
        self._wanted = 0  # 讀取端正在等待的位置
        self._unused: deque[int] = deque()  # 已讀好但尚未用完的各批終點
        self._stop = False
        self._finished = False
        self.bytes_read = 0
        self._fds: dict[str, int] = {}
        self._thread = threading.Thread(target=self._run, name="rz-recovery-readahead", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread.ident is not None:
            self._thread.join(timeout)

    # --- 讀取端 ---

    def _is_set(self, event: Optional[threading.Event]) -> bool:
        return event is not None and event.is_set()

    def _wait_ready(self, pos: int, limit: int) -> None:
        with self._cond:
            if pos > self._used:
                self._used = pos
                while self._unused and self._unused[0] <= pos:
                    self._unused.popleft()
                self._cond.notify_all()
            target = min(pos + RECOVERY_COPY_BUFFER_SIZE, limit)
            if target > self._ready:
                self._wanted = target
                self._cond.notify_all()
            while self._ready < target and not (self._finished or self._stop):
                if self._is_set(self._cancel_event):
                    raise CancelledError("使用者已取消復原")
                if self._is_set(self._pause_event):
                    return
                self._cond.wait(0.1)

    def wait_index(self, index: int) -> None:
        self._wait_ready(self._starts[index], self._starts[index + 1])

    def iter_chunks(self, index: int, node: FsNode, chunk_size: int) -> Iterator[bytes]:
        """等同 fs.iter_file_chunks()，但每次讀取前先等待該段完成預讀。"""
        pos = self._starts[index]
        limit = self._starts[index + 1]
        self._wait_ready(pos, limit)
        for chunk in self._fs.iter_file_chunks(node, chunk_size):
            yield chunk
            pos = min(limit, pos + len(chunk))
            self._wait_ready(pos, limit)

    # --- 預讀執行緒 ---

    def _wait_turn(self) -> bool:
        """暫停中或已領先太多時等待；應結束時回傳 False。讀取端正在等待時一律繼續，因此不會互相等待。"""
        with self._cond:
            while not (self._stop or self._is_set(self._cancel_event)):
                if not self._is_set(self._pause_event) and (
                    self._wanted > self._ready
                    or (
                        len(self._unused) < READAHEAD_MAX_BATCHES
                        and self._ready - self._used <= self._lead_bytes
                    )
                ):
                    return True
                self._cond.wait(0.1)
            return False

    def _read_batch(self, ranges: list[tuple[str, int, int]], ready: int) -> bool:
        """依 (分片, 位移) 順序讀完一批，再宣告到 ready 為止的內容可用。"""
        ranges.sort()
        merged: list[list] = []
        for path, start, end in ranges:
            if merged and merged[-1][0] == path and start <= merged[-1][2] + READAHEAD_MERGE_GAP_BYTES:
                merged[-1][2] = max(merged[-1][2], end)
            else:
                merged.append([path, start, end])
        for path, start, end in merged:
            fd = self._fds.get(path)
            if fd is None:
                if len(self._fds) >= 32:
                    os.close(self._fds.pop(next(iter(self._fds))))
                fd = self._fds[path] = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            while start < end:
                if not self._wait_turn():
                    return False
                got = len(os.pread(fd, min(READAHEAD_IO_BYTES, end - start), start))
                if got == 0:
                    break
                self.bytes_read += got
                start += got
        with self._cond:
            self._ready = max(self._ready, ready)
            if ready > self._used:
                self._unused.append(ready)
            self._cond.notify_all()
        return True

    def _run(self) -> None:
        try:
            batch: list[tuple[str, int, int]] = []
            pending = 0  # 這一批要讀的壓縮資料量
            batch_start = 0
            last_end: dict[str, int] = {}
            for index, item in enumerate(self._items):
                pos, limit = self._starts[index], self._starts[index + 1]
                pieces = None
                if self._skip_hint is None or not self._skip_hint(item):
                    pieces = self._fs.get_source_ranges(item.node, RECOVERY_COPY_BUFFER_SIZE)
                early = [r for ext in self._side_reads.get(index, ()) for r in self._fs.get_extent_ranges(*ext)]
                for size, ranges in chain(((0, early),), pieces or (), ((limit - pos, ()),)):
                    pos = min(pos + size, limit)
                    for path, off, length in ranges:
                        key, end = os.fspath(path), off + length
                        prev = last_end.get(key, 0)
                        if off <= prev and end <= prev and prev - off <= self._batch_bytes:
                            continue  # 與前一個檔案共用同一段壓縮資料
                        pending += end - prev if off <= prev < end else length
                        last_end[key] = end
                        batch.append((key, off, end))
                    if pending >= self._batch_bytes or pos - batch_start >= self._lead_bytes:
                        if not self._wait_turn() or not self._read_batch(batch, pos):
                            return
                        batch, pending, batch_start = [], 0, pos
            if self._wait_turn():
                self._read_batch(batch, self._starts[-1])
        except Exception:
            pass  # 放棄預讀；讀取端會照原方式讀取並回報真正的錯誤
        finally:
            for fd in self._fds.values():
                os.close(fd)
            self._fds.clear()
            with self._cond:
                self._finished = True
                self._cond.notify_all()


class _SmallFilePrefetcher:
    """有記憶體上限的背景小檔案預讀器（producer），寫入端（consumer）依相同順序取用。

    同步規則：
    - 背景執行緒依 ordered_files 順序處理；小檔案讀入記憶體後發布（最多 max_items 筆且 <= max_bytes）。
    - 遇到大檔案（或 SKIP 策略下目標已存在者）只發布 direct 標記，並等待寫入端完成該索引後才繼續，
      因此來源檔案系統永遠只被一個復原執行緒存取，且讀取順序維持實體位移排序。
    - 尊重 pause_event／cancel_event；stop() 後保證可被 join()。
    """

    def __init__(
        self,
        fs: VirtualFilesystem,
        items: Sequence[PlannedItem],
        *,
        skip_hint: Optional[Callable[[PlannedItem], bool]] = None,
        pause_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
        small_file_max: int = PREFETCH_SMALL_FILE_MAX_BYTES,
        max_items: int = PREFETCH_MAX_ITEMS,
        max_bytes: int = PREFETCH_MAX_BUFFERED_BYTES,
        chunk_size: int = RECOVERY_COPY_BUFFER_SIZE,
        read_ahead: Optional[_SourceReadAhead] = None,
        side_reads: Optional[dict[int, list[tuple[int, int]]]] = None,
    ) -> None:
        self._fs = fs
        self._read_ahead = read_ahead
        self._side_reads = side_reads or {}
        self._items = items
        self._skip_hint = skip_hint
        self._pause_event = pause_event
        self._cancel_event = cancel_event
        self._small_file_max = max(0, int(small_file_max))
        self._max_items = max(1, int(max_items))
        self._max_bytes = max(1, int(max_bytes))
        self._chunk_size = chunk_size
        self._overread_limit = self._small_file_max + max(1, int(chunk_size))

        self._cond = threading.Condition()
        self._queue: deque[_PrefetchedFile] = deque()
        self._buffered_bytes = 0
        self._consumer_done_idx = -1
        self._stop = False
        self._finished = False
        self._peak_buffered_bytes = 0
        self._peak_items = 0
        self._thread = threading.Thread(target=self._run, name="rz-recovery-prefetch", daemon=True)

    # --- 統計（供測試驗證記憶體上限） ---

    @property
    def peak_buffered_bytes(self) -> int:
        with self._cond:
            return self._peak_buffered_bytes

    @property
    def peak_items(self) -> int:
        with self._cond:
            return self._peak_items

    # --- 生命週期 ---

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._queue.clear()
            self._buffered_bytes = 0
            self._cond.notify_all()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread.ident is not None:  # 僅已啟動的執行緒可 join
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    # --- consumer 端 ---

    def take(self, index: int) -> Optional[_PrefetchedFile]:
        """取得第 index 筆結果；背景執行緒已結束（未發布該筆）時回傳 None，代表寫入端可安全直接讀取。

        呼叫 take(index) 隱含寫入端已完成 index - 1（含其 direct 串流讀取）。
        若等待期間 cancel_event 被設定則拋出 CancelledError。
        """
        with self._cond:
            if index - 1 > self._consumer_done_idx:
                self._consumer_done_idx = index - 1
                self._cond.notify_all()
            while True:
                while self._queue and self._queue[0].index < index:
                    stale = self._queue.popleft()
                    self._buffered_bytes -= stale.nbytes
                if self._queue and self._queue[0].index == index:
                    item = self._queue.popleft()
                    self._buffered_bytes -= item.nbytes
                    self._cond.notify_all()
                    return item
                if self._cancel_event is not None and self._cancel_event.is_set():
                    raise CancelledError("使用者已取消復原")
                if self._finished or self._stop:
                    return None
                self._cond.wait(0.1)

    def done(self, index: int) -> None:
        """寫入端已完成（或略過）第 index 筆，允許背景執行緒繼續處理 direct 項目之後的檔案。"""
        with self._cond:
            if index > self._consumer_done_idx:
                self._consumer_done_idx = index
                self._cond.notify_all()

    # --- producer 端 ---

    def _should_abort_locked(self) -> bool:
        return self._stop or (self._cancel_event is not None and self._cancel_event.is_set())

    def _wait_unpaused(self) -> bool:
        if self._pause_event is None:
            return not self._should_abort_unlocked()
        with self._cond:
            while self._pause_event.is_set() and not self._should_abort_locked():
                self._cond.wait(0.1)
            return not self._should_abort_locked()

    def _should_abort_unlocked(self) -> bool:
        with self._cond:
            return self._should_abort_locked()

    def _publish(self, item: _PrefetchedFile) -> bool:
        with self._cond:
            if self._stop:
                return False
            self._queue.append(item)
            self._buffered_bytes += item.nbytes
            self._peak_buffered_bytes = max(self._peak_buffered_bytes, self._buffered_bytes)
            self._peak_items = max(self._peak_items, len(self._queue))
            self._cond.notify_all()
            return True

    def _wait_capacity(self, want_bytes: int) -> bool:
        with self._cond:
            while not self._should_abort_locked() and (
                len(self._queue) >= self._max_items
                or (self._queue and self._buffered_bytes + want_bytes > self._max_bytes)
            ):
                self._cond.wait(0.1)
            return not self._should_abort_locked()

    def _wait_consumer_done(self, index: int) -> bool:
        with self._cond:
            while not self._stop and self._consumer_done_idx < index:
                self._cond.wait(0.1)
            return not self._stop

    def _read_small(self, idx: int, item: PlannedItem, expected: int) -> Optional[_PrefetchedFile]:
        result = _PrefetchedFile(index=idx, direct=False, size_known=True, expected_size=expected)
        try:
            if self._read_ahead is not None:
                it = iter(self._read_ahead.iter_chunks(idx, item.node, self._chunk_size))
            else:
                it = iter(self._fs.iter_file_chunks(item.node, self._chunk_size))
        except CancelledError:
            return None
        except Exception as exc:
            # 部分後端（非 generator 實作）在呼叫時即拋出例外：與直接讀取相同，記錄為讀取錯誤
            result.read_error = exc
            return result
        try:
            while True:
                if not self._wait_unpaused():
                    return None
                try:
                    chunk = next(it)
                except StopIteration:
                    break
                except CancelledError:
                    return None
                except Exception as exc:
                    result.read_error = exc
                    break
                result.chunks.append(chunk)
                result.nbytes += len(chunk)
                if result.nbytes > self._overread_limit:
                    result.read_error = IOError(
                        f"復原位元組數不符：預期 {expected} bytes，來源實際吐出超過 {result.nbytes} bytes（已中止讀取）"
                    )
                    break
            if self._should_abort_unlocked():
                return None
            return result
        finally:
            close = getattr(it, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:
                    pass

    def _run(self) -> None:
        try:
            for idx, item in enumerate(self._items):
                for offset, length in self._side_reads.get(idx, ()):
                    if not self._wait_unpaused():
                        return
                    try:
                        if self._read_ahead is not None:
                            self._read_ahead.wait_index(idx)
                        self._fs.keep_extent(offset, length)
                    except CancelledError:
                        return
                    except Exception:
                        pass  # 復原該檔案時會重新讀取，並回報真正的錯誤
                if not self._wait_unpaused():
                    return

                if self._skip_hint is not None:
                    try:
                        hinted_skip = self._skip_hint(item)
                    except Exception:
                        hinted_skip = False
                    if hinted_skip:
                        if not self._wait_capacity(0) or not self._publish(
                            _PrefetchedFile(index=idx, direct=True)
                        ):
                            return
                        if not self._wait_consumer_done(idx):
                            return
                        continue

                try:
                    expected = self._fs.get_authoritative_size(item.node)
                except Exception as exc:
                    if not self._wait_capacity(0) or not self._publish(
                        _PrefetchedFile(index=idx, direct=False, size_known=True, size_error=exc)
                    ):
                        return
                    continue

                if expected is None or expected > self._small_file_max:
                    # 大檔案：交由寫入端直接串流，背景執行緒暫停以避免交錯 I/O
                    if not self._wait_capacity(0) or not self._publish(
                        _PrefetchedFile(index=idx, direct=True, size_known=True, expected_size=expected)
                    ):
                        return
                    if not self._wait_consumer_done(idx):
                        return
                    continue

                if not self._wait_capacity(max(0, expected)):
                    return
                result = self._read_small(idx, item, expected)
                if result is None or not self._publish(result):
                    return
        finally:
            with self._cond:
                self._finished = True
                self._cond.notify_all()


def execute_recovery(
    fs: VirtualFilesystem,
    plan: RecoveryPlan,
    dest_dir: Path,
    *,
    forbidden_source_dirs: Sequence[Path] = (),
    path_mode: PathMode = PathMode.FULL_RELATIVE,
    conflict_policy: ConflictPolicy = ConflictPolicy.SKIP,
    sort_by_physical_offset: bool = True,
    verify_hash: bool = False,
    progress_cb: Optional[Callable[[RecoveryProgress], None]] = None,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    logs_dir: Path = LOGS_DIR,
) -> RecoveryReport:
    """執行安全選擇性復原（原子寫入、實體位移排序、容錯不中斷）。"""
    dest_root = Path(dest_dir).resolve()
    validate_destination_dir(dest_root, forbidden_source_dirs)
    dest_root.mkdir(parents=True, exist_ok=True)

    # 於任何寫入開始「之前」開啟目的目錄 fd：Linux syncfs() 以此 struct file 開啟時取樣的 errseq_t
    # 為基準回報錯誤，提早開啟才能涵蓋整個復原期間（含 Step 1 mkdir 起）的所有 writeback 錯誤。
    sync_dir_fd = _open_dir_fd(dest_root)
    try:
        return _execute_recovery_impl(
            fs,
            plan,
            dest_root,
            sync_dir_fd=sync_dir_fd,
            path_mode=path_mode,
            conflict_policy=conflict_policy,
            sort_by_physical_offset=sort_by_physical_offset,
            verify_hash=verify_hash,
            progress_cb=progress_cb,
            pause_event=pause_event,
            cancel_event=cancel_event,
            logs_dir=logs_dir,
        )
    finally:
        if sync_dir_fd is not None:
            try:
                os.close(sync_dir_fd)
            except OSError:
                pass


def _execute_recovery_impl(
    fs: VirtualFilesystem,
    plan: RecoveryPlan,
    dest_root: Path,
    *,
    sync_dir_fd: Optional[int],
    path_mode: PathMode,
    conflict_policy: ConflictPolicy,
    sort_by_physical_offset: bool,
    verify_hash: bool,
    progress_cb: Optional[Callable[[RecoveryProgress], None]],
    pause_event: Optional[threading.Event],
    cancel_event: Optional[threading.Event],
    logs_dir: Path,
) -> RecoveryReport:
    started_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t_start = time.monotonic()

    report = RecoveryReport(
        started_at=started_iso,
        finished_at="",
        elapsed_sec=0.0,
        dest_dir=dest_root,
        path_mode=path_mode,
        conflict_policy=conflict_policy,
        sorted_by_physical_offset=sort_by_physical_offset,
        verify_hash=verify_hash,
    )

    # 先記錄掃描階段已略過的特殊項目與掃描錯誤
    for node, reason in plan.skipped_specials:
        report.skipped_special += 1
        report.records.append(
            RecoveryRecord(
                rel_path=node.rel_path,
                dest_path="",
                status="skipped_special",
                size=node.size,
                message=reason,
            )
        )
    for err_path, err_msg in plan.scan_errors:
        report.failed += 1
        report.records.append(
            RecoveryRecord(
                rel_path=err_path,
                dest_path="",
                status="error",
                message=err_msg,
            )
        )

    is_posix = bool(fs.supports_posix_metadata)
    written_inodes: dict[tuple[int, int], str] = {}
    written_exact_paths: dict[Path, str] = {}

    def _intra_batch_conflict_source(path: Path) -> Optional[str]:
        """檢查 path 是否指向本批次稍早已寫入的檔案或符號連結（精確路徑 + os.lstat dev/ino 雙重防護）。"""
        exact_hit = written_exact_paths.get(path)
        if exact_hit is not None:
            return exact_hit
        try:
            st = os.lstat(os.fspath(path))
        except OSError:
            return None
        return written_inodes.get((st.st_dev, st.st_ino))

    def _record_written_inode(path: Path, src_rel_path: str) -> None:
        written_exact_paths[path] = src_rel_path
        try:
            st = os.lstat(os.fspath(path))
            written_inodes[(st.st_dev, st.st_ino)] = src_rel_path
        except OSError:
            pass

    files_total = len(plan.files)
    bytes_total = plan.total_bytes
    files_done = 0
    bytes_done = 0
    last_cb_ts = 0.0
    t_copy: Optional[float] = None
    tmp_seq = 0

    def _emit_progress(
        cur_file: str,
        *,
        paused: bool = False,
        verifying: bool = False,
        force: bool = False,
        phase: str = PHASE_COPY,
        phase_done: int = 0,
        phase_total: int = 0,
    ) -> None:
        nonlocal last_cb_ts
        if progress_cb is None:
            return
        now = time.monotonic()
        if not force and (now - last_cb_ts) < PROGRESS_THROTTLE_SEC:
            return
        last_cb_ts = now
        elapsed = max(now - t_start, 1e-6)
        # 速率與剩餘時間只計算實際複製的時間，不含前面的建立資料夾與排序
        speed = bytes_done / max(now - t_copy, 1e-6) if t_copy is not None else 0.0
        rem = max(0, bytes_total - bytes_done)
        eta = (rem / speed) if speed > 1.0 else -1.0
        progress_cb(
            RecoveryProgress(
                files_done=files_done,
                files_total=files_total,
                bytes_done=bytes_done,
                bytes_total=bytes_total,
                current_file=cur_file,
                elapsed_sec=elapsed,
                speed_bps=speed,
                eta_sec=eta,
                paused=paused,
                verifying=verifying,
                phase=phase,
                phase_done=phase_done,
                phase_total=phase_total,
            )
        )

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    # 已通過 _ensure_safe_dir_chain 逐層檢查（非 symlink、確為資料夾、解析後位於目的資料夾內）的相對目錄。
    # 同一批次內只會新增一般檔案與資料夾（symlink 於最後階段且不使用此快取），因此快取結果於複製階段持續有效。
    verified_dirs: set[Path] = set()

    def _mark_verified(rel_dir: Path) -> None:
        p = rel_dir
        while p not in verified_dirs:
            verified_dirs.add(p)
            parent = p.parent
            if parent == p:
                break
            p = parent

    def _ensure_parent_verified(rel_dir: Path) -> None:
        if rel_dir in verified_dirs:
            return
        _ensure_safe_dir_chain(dest_root, rel_dir)
        _mark_verified(rel_dir)

    # 1. 建立目錄骨架（僅對本次新建的目錄保留待最後套用 mtime/mode，不更動既有目錄）
    created_dir_metas: list[tuple[Path, FsNode]] = []
    dirs_total = len(plan.dirs)
    _emit_progress("", force=True, phase=PHASE_MKDIR, phase_done=0, phase_total=dirs_total)
    for d_idx, d_item in enumerate(plan.dirs, start=1):
        if pause_event is not None and pause_event.is_set():
            _emit_progress(
                d_item.node.rel_path,
                paused=True,
                force=True,
                phase=PHASE_MKDIR,
                phase_done=d_idx - 1,
                phase_total=dirs_total,
            )
            try:
                _wait_if_paused(pause_event, cancel_event)
            except CancelledError:
                report.cancelled = True
                break
        if _is_cancelled():
            report.cancelled = True
            break
        rel_dir = _sanitize_rel_path(d_item.dest_rel_path, is_posix=is_posix)
        target_dir = dest_root / rel_dir
        try:
            existed = os.path.lexists(os.fspath(target_dir))
            safe_dir = _ensure_safe_dir_chain(dest_root, rel_dir)
            _mark_verified(rel_dir)
            if not existed:
                report.dirs_created += 1
                created_dir_metas.append((safe_dir, d_item.node))
        except OSError as exc:
            report.failed += 1
            report.records.append(
                RecoveryRecord(
                    rel_path=d_item.node.rel_path,
                    dest_path=os.fspath(target_dir),
                    status="error",
                    message=f"建立目錄失敗：{exc}",
                )
            )
        _emit_progress(d_item.node.rel_path, phase=PHASE_MKDIR, phase_done=d_idx, phase_total=dirs_total)

    ordered_files: list[PlannedItem] = []
    side_reads: dict[int, list[tuple[int, int]]] = {}
    prefetcher: Optional[_SmallFilePrefetcher] = None
    read_ahead: Optional[_SourceReadAhead] = None

    def _skip_hint(p_item: PlannedItem) -> bool:
        # 僅作為預讀提示：SKIP 策略下目標已存在者多半會被略過，不值得預讀；實際判斷仍由寫入端執行
        if conflict_policy != ConflictPolicy.SKIP:
            return False
        hint_target = dest_root / _sanitize_rel_path(p_item.dest_rel_path, is_posix=is_posix)
        return os.path.lexists(os.fspath(hint_target))

    try:
        if report.cancelled:
            raise CancelledError("使用者已取消復原")

        # 2. 依實體位移排序（可能逐筆讀取 $MFT，提供進度並可即時取消）
        _emit_progress("", force=True, phase=PHASE_SORT, phase_done=0, phase_total=files_total)
        ordered_files = sort_planned_files(
            plan.files,
            fs=fs,
            by_physical_offset=sort_by_physical_offset,
            progress_cb=lambda done, total, cur: _emit_progress(
                cur, phase=PHASE_SORT, phase_done=done, phase_total=total
            ),
            cancel_event=cancel_event,
            pause_event=pause_event,
            paused_cb=lambda done, total, cur: _emit_progress(
                cur, paused=True, force=True, phase=PHASE_SORT, phase_done=done, phase_total=total
            ),
            side_reads=side_reads,
        )

        # 3. 逐檔複製（背景預讀小檔案與寫入重疊）
        t_copy = time.monotonic()
        _emit_progress("", force=True, phase=PHASE_COPY)
        if ordered_files:
            if type(fs).get_source_ranges is not VirtualFilesystem.get_source_ranges:
                read_ahead = _SourceReadAhead(
                    fs,
                    ordered_files,
                    skip_hint=_skip_hint,
                    pause_event=pause_event,
                    cancel_event=cancel_event,
                    side_reads=side_reads,
                )
                read_ahead.start()
            prefetcher = _SmallFilePrefetcher(
                fs,
                ordered_files,
                skip_hint=_skip_hint,
                pause_event=pause_event,
                cancel_event=cancel_event,
                read_ahead=read_ahead,
                side_reads=side_reads,
            )
            prefetcher.start()

        for f_idx, item in enumerate(ordered_files):
            if pause_event is not None and pause_event.is_set():
                _emit_progress(item.node.rel_path, paused=True, force=True)
                _wait_if_paused(pause_event, cancel_event)
            if _is_cancelled():
                report.cancelled = True
                break

            # take() 同時代表寫入端已完成前一筆，允許背景執行緒越過前一個 direct（大檔案）項目
            pre = prefetcher.take(f_idx) if prefetcher is not None else None

            rel_sub = _sanitize_rel_path(item.dest_rel_path, is_posix=is_posix)
            raw_target = dest_root / rel_sub
            try:
                _ensure_parent_verified(rel_sub.parent)
            except OSError as exc:
                report.failed += 1
                files_done += 1
                report.records.append(
                    RecoveryRecord(
                        rel_path=item.node.rel_path,
                        dest_path=os.fspath(raw_target),
                        status="error",
                        size=item.node.size,
                        message=str(exc),
                    )
                )
                continue

            # 檢查是否與同批次稍早已寫入的項目衝突（含 exFAT/NTFS 不分大小寫碰撞）
            if conflict_policy != ConflictPolicy.RENAME:
                prior_src = _intra_batch_conflict_source(raw_target)
                if prior_src is not None:
                    report.failed += 1
                    files_done += 1
                    report.records.append(
                        RecoveryRecord(
                            rel_path=item.node.rel_path,
                            dest_path=os.fspath(raw_target),
                            status="error",
                            size=item.node.size,
                            message=(
                                f"批次內目的路徑衝突（與同批次已復原項目 '{prior_src}' 對應到相同目標檔案），"
                                "為避免覆蓋或誤判已存在已拒絕；建議改用「自動改名」或「保留完整路徑」"
                            ),
                        )
                    )
                    continue

            target, skipped = _resolve_conflict_path(raw_target, conflict_policy)
            if skipped or target is None:
                report.skipped_existing += 1
                files_done += 1
                bytes_done += item.node.size
                report.records.append(
                    RecoveryRecord(
                        rel_path=item.node.rel_path,
                        dest_path=os.fspath(raw_target),
                        status="skipped_exists",
                        size=item.node.size,
                        message="目標檔案已存在，依設定略過",
                    )
                )
                _emit_progress(item.node.rel_path)
                continue

            # 一律寫入同目錄 .rz-tmp 暫存檔，完整寫入＋核對後才原子改名為最終檔名：
            # 即使遭 SIGKILL／斷電／OOM 中斷，最終檔名上也絕不會出現截斷的半成品。
            # 僅「覆蓋策略且目標確實已存在」時允許 os.replace() 替換；其餘一律 no-clobber 安裝。
            allow_replace = conflict_policy == ConflictPolicy.OVERWRITE and os.path.lexists(
                os.fspath(target)
            )
            tmp_seq += 1
            write_path = _make_temp_path(target.parent, target.name, "rz-tmp", tmp_seq)
            created_path: Optional[Path] = None  # 僅記錄「本次成功建立」的暫存檔，失敗時只刪除它
            file_written = 0
            completed = False

            try:
                if pre is not None and pre.size_known:
                    if pre.size_error is not None:
                        raise pre.size_error
                    expected_size = pre.expected_size
                else:
                    expected_size = fs.get_authoritative_size(item.node)
                src_hasher = hashlib.sha256() if verify_hash else None
                open_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                out_fd = os.open(os.fspath(write_path), open_flags, 0o600)
                created_path = write_path
                try:
                    out_f = os.fdopen(out_fd, "wb")
                except BaseException:
                    os.close(out_fd)
                    raise
                if pre is not None and not pre.direct:
                    chunk_source: Iterable[bytes] = pre.replay()
                else:
                    chunk_source = (
                        read_ahead.iter_chunks(f_idx, item.node, RECOVERY_COPY_BUFFER_SIZE)
                        if read_ahead is not None
                        else fs.iter_file_chunks(item.node, RECOVERY_COPY_BUFFER_SIZE)
                    )
                with out_f:
                    for chunk in chunk_source:
                        if pause_event is not None and pause_event.is_set():
                            _emit_progress(item.node.rel_path, paused=True, force=True)
                            _wait_if_paused(pause_event, cancel_event)
                        if cancel_event is not None and cancel_event.is_set():
                            raise CancelledError("使用者已取消復原")
                        out_f.write(chunk)
                        if src_hasher is not None:
                            src_hasher.update(chunk)
                        clen = len(chunk)
                        file_written += clen
                        bytes_done += clen
                        _emit_progress(item.node.rel_path)

                # 嚴格核對寫出位元組數與檔案系統權威大小一致，不符即判定失敗並刪除暫存檔
                if expected_size is not None and file_written != expected_size:
                    raise IOError(
                        f"復原位元組數不符：預期 {expected_size} bytes，實際寫入 {file_written} bytes"
                    )

                if verify_hash and src_hasher is not None:
                    _emit_progress(item.node.rel_path, verifying=True, force=True)
                    dst_digest = _sha256_file(write_path, cancel_event)
                    src_digest = src_hasher.hexdigest()
                    if dst_digest != src_digest:
                        raise IOError(
                            f"落盤寫入 SHA-256 校驗失敗（來源串流 {src_digest[:16]} != 目標檔案 {dst_digest[:16]}）"
                        )

                # 保留修改時間與（Btrfs）POSIX 權限位元
                if item.node.mtime is not None:
                    try:
                        os.utime(write_path, (item.node.mtime, item.node.mtime))
                    except OSError:
                        pass
                if fs.supports_posix_metadata and item.node.mode is not None:
                    try:
                        # 僅套用一般權限與特殊位元（去除 setuid/setgid 避免安全風險）
                        os.chmod(write_path, item.node.mode & 0o1777)
                    except OSError:
                        pass

                _atomic_install(write_path, target, allow_replace=allow_replace)
                completed = True
                _record_written_inode(target, item.node.rel_path)
                report.files_ok += 1
                report.bytes_written += file_written
                files_done += 1
                report.records.append(
                    RecoveryRecord(
                        rel_path=item.node.rel_path,
                        dest_path=os.fspath(target),
                        status="ok",
                        size=file_written,
                    )
                )
                _emit_progress(item.node.rel_path)

            except CancelledError:
                report.cancelled = True
                break
            except Exception as exc:
                report.failed += 1
                files_done += 1
                report.records.append(
                    RecoveryRecord(
                        rel_path=item.node.rel_path,
                        dest_path=os.fspath(target),
                        status="error",
                        size=item.node.size,
                        message=str(exc),
                    )
                )
            finally:
                # 任何失敗／取消／位元組數不符／安裝失敗：刪除本次建立的暫存檔（最終檔名從未被寫入）。
                # 絕不刪除非本次建立的路徑（例如 O_EXCL 因既有暫存檔而失敗時）。
                if not completed and created_path is not None:
                    try:
                        os.unlink(os.fspath(created_path))
                    except FileNotFoundError:
                        pass
                    except OSError:
                        pass

        # 背景預讀器於複製階段結束即停止（後續階段不再讀取來源）
        if read_ahead is not None:
            read_ahead.stop()
        if prefetcher is not None:
            prefetcher.stop()
            prefetcher.join()
        if read_ahead is not None:
            read_ahead.join()

        # 4. 復原 POSIX symlink（僅 Btrfs，絕不跟隨目標；不使用 verified_dirs 快取，逐層重新檢查）
        if not report.cancelled and fs.supports_posix_metadata:
            for s_item in plan.symlinks:
                if pause_event is not None and pause_event.is_set():
                    _emit_progress(s_item.node.rel_path, paused=True, force=True)
                    _wait_if_paused(pause_event, cancel_event)
                if cancel_event is not None and cancel_event.is_set():
                    report.cancelled = True
                    break
                if s_item.node.link_target is None:
                    continue
                rel_sub = _sanitize_rel_path(s_item.dest_rel_path, is_posix=is_posix)
                raw_target = dest_root / rel_sub
                try:
                    _ensure_safe_dir_chain(dest_root, rel_sub.parent)
                except OSError as exc:
                    report.failed += 1
                    report.records.append(
                        RecoveryRecord(
                            rel_path=s_item.node.rel_path,
                            dest_path=os.fspath(raw_target),
                            status="error",
                            message=f"建立符號連結失敗：{exc}",
                        )
                    )
                    continue
                if conflict_policy != ConflictPolicy.RENAME:
                    prior_src = _intra_batch_conflict_source(raw_target)
                    if prior_src is not None:
                        report.failed += 1
                        report.records.append(
                            RecoveryRecord(
                                rel_path=s_item.node.rel_path,
                                dest_path=os.fspath(raw_target),
                                status="error",
                                message=f"批次內目的路徑衝突（與同批次已復原項目 '{prior_src}' 重名），已拒絕",
                            )
                        )
                        continue
                target, skipped = _resolve_conflict_path(raw_target, conflict_policy)
                if skipped or target is None:
                    report.skipped_existing += 1
                    report.records.append(
                        RecoveryRecord(
                            rel_path=s_item.node.rel_path,
                            dest_path=os.fspath(raw_target),
                            status="skipped_exists",
                            message="目標符號連結已存在，依設定略過",
                        )
                    )
                    continue
                tmp_seq += 1
                tmp_link = _make_temp_path(target.parent, target.name, "rz-lnk", tmp_seq)
                try:
                    os.symlink(s_item.node.link_target, tmp_link)
                    os.replace(os.fspath(tmp_link), os.fspath(target))
                    _record_written_inode(target, s_item.node.rel_path)
                    report.symlinks_ok += 1
                    report.records.append(
                        RecoveryRecord(
                            rel_path=s_item.node.rel_path,
                            dest_path=os.fspath(target),
                            status="ok",
                            message=f"symlink -> {s_item.node.link_target}",
                        )
                    )
                except OSError as exc:
                    try:
                        if os.path.lexists(os.fspath(tmp_link)):
                            os.unlink(os.fspath(tmp_link))
                    except OSError:
                        pass
                    report.failed += 1
                    report.records.append(
                        RecoveryRecord(
                            rel_path=s_item.node.rel_path,
                            dest_path=os.fspath(target),
                            status="error",
                            message=f"建立符號連結失敗：{exc}",
                        )
                    )

        # 5. 由深至淺還原目錄修改時間與權限（僅限本次新建目錄）
        if not report.cancelled:
            meta_total = len(created_dir_metas)
            _emit_progress("", force=True, phase=PHASE_DIR_META, phase_done=0, phase_total=meta_total)
            for m_idx, (d_path, d_node) in enumerate(reversed(created_dir_metas), start=1):
                if pause_event is not None and pause_event.is_set():
                    _emit_progress(
                        os.fspath(d_path),
                        paused=True,
                        force=True,
                        phase=PHASE_DIR_META,
                        phase_done=m_idx - 1,
                        phase_total=meta_total,
                    )
                    _wait_if_paused(pause_event, cancel_event)  # 取消時拋出 CancelledError，由外層 except 處理
                if _is_cancelled():
                    report.cancelled = True
                    break
                _emit_progress(
                    os.fspath(d_path), phase=PHASE_DIR_META, phase_done=m_idx, phase_total=meta_total
                )
                if os.path.islink(os.fspath(d_path)):
                    continue
                if d_node.mtime is not None:
                    try:
                        os.utime(d_path, (d_node.mtime, d_node.mtime))
                    except OSError:
                        pass
                if fs.supports_posix_metadata and d_node.mode is not None:
                    try:
                        # 保留使用者可讀寫進入權限 (0o700) 避免把剛建立的目錄鎖死
                        os.chmod(d_path, (d_node.mode & 0o1777) | 0o700)
                    except OSError:
                        pass
    except CancelledError:
        report.cancelled = True
    finally:
        # 保證背景預讀執行緒在任何情況（正常、取消、例外）下都被停止並 join
        if read_ahead is not None:
            read_ahead.stop()
        if prefetcher is not None:
            prefetcher.stop()
            prefetcher.join()
        if read_ahead is not None:
            read_ahead.join()
        _release_prepared(fs)

    # 6. 回報完成前強制將目的檔案系統緩衝刷入磁碟，若發生 writeback 錯誤必記錄失敗；
    #    syncfs 於背景執行緒進行，等待期間可即時取消（核心仍會於背景完成寫回）
    if report.files_ok > 0 or report.symlinks_ok > 0 or report.dirs_created > 0:
        was_cancelled_before_syncfs = report.cancelled
        _emit_progress("", force=True, phase=PHASE_SYNCFS)
        sync_err, sync_abandoned = _run_syncfs_cancellable(
            dest_root,
            cancel_event,
            on_tick=lambda: _emit_progress("", phase=PHASE_SYNCFS),
            dir_fd=sync_dir_fd,
        )
        if sync_abandoned:
            report.cancelled = True
            if not was_cancelled_before_syncfs:
                report.cancelled_in_syncfs = True
            report.records.append(
                RecoveryRecord(
                    rel_path="<syncfs>",
                    dest_path=os.fspath(dest_root),
                    status="warning",
                    message=(
                        "使用者取消等待 syncfs：已寫入的資料仍由系統於背景寫回磁碟，"
                        "拔除目的磁碟前請先安全退出或執行 sync"
                    ),
                )
            )
        if sync_err is not None:
            report.failed += 1
            report.records.append(
                RecoveryRecord(
                    rel_path="<syncfs>",
                    dest_path=os.fspath(dest_root),
                    status="error",
                    message=sync_err,
                )
            )

    elapsed = max(time.monotonic() - t_start, 1e-6)
    report.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    report.elapsed_sec = elapsed
    report.avg_speed_bps = report.bytes_written / elapsed
    _emit_progress("", force=True, phase=PHASE_DONE)

    try:
        report.log_path = write_recovery_log(report, logs_dir=logs_dir)
    except OSError:
        report.log_path = None

    return report
