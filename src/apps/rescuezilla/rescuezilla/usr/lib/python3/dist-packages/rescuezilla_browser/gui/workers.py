"""PyQt6 背景執行緒 Worker 集合（所有 I/O 與長任務皆在背景執行，絕不阻塞 UI）。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from PyQt6.QtCore import QThread, pyqtSignal

from ..bhash_builder import BhashBuildResult, build_bhash_for_partition, check_image_dir_writable
from ..cache_index import IndexCacheManager
from ..fs.base import VirtualFilesystem
from ..metadata import PartitionInfo, RescuezillaImage, scan_source_directory
from ..recovery import (
    ConflictPolicy,
    PathMode,
    RecoveryPlan,
    SelectionSpec,
    execute_recovery,
    scan_recovery_selection,
)
from ..session import PartitionSession, PartitionSessionManager
from ..stream import CancelledError, IndexBuildResult, build_gzip_index


class ScanSourceWorker(QThread):
    finishedOk = pyqtSignal(list)  # list[RescuezillaImage]
    failed = pyqtSignal(str)

    def __init__(self, source_dir: Path, parent=None) -> None:
        super().__init__(parent)
        self._source_dir = Path(source_dir)

    def run(self) -> None:
        try:
            images: list[RescuezillaImage] = scan_source_directory(self._source_dir)
            self.finishedOk.emit(images)
        except Exception as exc:
            self.failed.emit(str(exc))


class BuildIndexWorker(QThread):
    progress = pyqtSignal(object)  # IndexProgress
    finishedOk = pyqtSignal(object)  # IndexBuildResult
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(
        self,
        part: PartitionInfo,
        cache_mgr: IndexCacheManager,
        *,
        target_index_path: Optional[Path] = None,
        save_to_cache_meta: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.part = part
        self._cache_mgr = cache_mgr
        self._target_index_path = target_index_path
        self._save_to_cache_meta = save_to_cache_meta
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            if self._target_index_path is not None:
                dest_path = self._target_index_path
            else:
                if not self.part.cache_key:
                    raise RuntimeError("無法計算此磁區的索引快取鍵")
                dest_path = self._cache_mgr.get_info(self.part.cache_key).index_path

            result: IndexBuildResult = build_gzip_index(
                self.part.split_paths,
                dest_path,
                progress_cb=lambda p: self.progress.emit(p),
                cancel_event=self._cancel_event,
            )
            if self._save_to_cache_meta and self.part.cache_key:
                self._cache_mgr.save_metadata(
                    self.part.cache_key,
                    result,
                    image_name=self.part.image_name,
                    partition_name=self.part.name,
                    img_id=self.part.img_id,
                )
            self.finishedOk.emit(result)
        except CancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


@dataclass
class BhashBatchReport:
    """一次補建 `.rzbhash` 批次的結果（含取消時已完成的部分）。"""

    targets: list[str]
    results: list[BhashBuildResult] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)  # (磁區, 錯誤訊息)
    cancelled: bool = False
    cancelled_part: str = ""
    elapsed_sec: float = 0.0

    @property
    def ok_count(self) -> int:
        return len(self.results)

    @property
    def total_bytes_written(self) -> int:
        return sum(r.file_size for r in self.results)


class BuildBhashWorker(QThread):
    """背景補建一個或多個磁區的 `Info-bhash-<part>.rzbhash`（來源分片僅 O_RDONLY 讀取）。

    單一磁區失敗（毀損、非 Partclone 等）會記錄於報告並繼續下一個磁區；映像資料夾唯讀等
    全域錯誤則 emit failed。取消時 emit cancelled(報告)，報告保留已成功完成的磁區。
    """

    progress = pyqtSignal(object)  # BhashBuildProgress
    partFinished = pyqtSignal(object)  # BhashBuildResult
    finishedOk = pyqtSignal(object)  # BhashBatchReport
    cancelled = pyqtSignal(object)  # BhashBatchReport（部分完成）
    failed = pyqtSignal(str)

    def __init__(self, targets: Sequence[PartitionInfo], parent=None) -> None:
        super().__init__(parent)
        self.targets: list[PartitionInfo] = list(targets)
        self._cancel_event = threading.Event()
        self._lock = threading.Lock()
        self.report = BhashBatchReport(targets=[p.name for p in self.targets])

    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def is_cancel_requested(self) -> bool:
        return self._cancel_event.is_set()

    def snapshot_results(self) -> list[BhashBuildResult]:
        with self._lock:
            return list(self.report.results)

    def run(self) -> None:
        t0 = time.monotonic()
        report = self.report
        try:
            dirs = {Path(p.image_dir) for p in self.targets}
            for d in sorted(dirs):
                check_image_dir_writable(d)
            total = len(self.targets)
            for i, part in enumerate(self.targets, start=1):
                if self._cancel_event.is_set():
                    raise CancelledError("使用者已取消 .rzbhash 建立")
                try:
                    res = build_bhash_for_partition(
                        part,
                        cancel_event=self._cancel_event,
                        progress_cb=self.progress.emit,
                        part_index=i,
                        part_total=total,
                    )
                except CancelledError:
                    with self._lock:
                        report.cancelled_part = part.name
                    raise
                except PermissionError:
                    raise
                except Exception as exc:
                    with self._lock:
                        report.errors.append((part.name, str(exc)))
                    continue
                with self._lock:
                    report.results.append(res)
                self.partFinished.emit(res)
        except CancelledError:
            with self._lock:
                report.cancelled = True
                report.elapsed_sec = time.monotonic() - t0
            self.cancelled.emit(report)
        except Exception as exc:
            with self._lock:
                report.elapsed_sec = time.monotonic() - t0
            self.failed.emit(str(exc))
        else:
            with self._lock:
                report.elapsed_sec = time.monotonic() - t0
            self.finishedOk.emit(report)


class OpenPartitionWorker(QThread):
    finishedOk = pyqtSignal(object)  # PartitionSession
    failed = pyqtSignal(str)

    def __init__(
        self,
        session_mgr: PartitionSessionManager,
        part: PartitionInfo,
        index_path: Optional[Path],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._session_mgr = session_mgr
        self._part = part
        self._index_path = index_path

    def run(self) -> None:
        try:
            sess: PartitionSession = self._session_mgr.open_partition(
                self._part,
                index_path=self._index_path,
            )
            self.finishedOk.emit(sess)
        except Exception as exc:
            self.failed.emit(str(exc))


class SelectionScanWorker(QThread):
    # total_bytes 必須用 object：pyqtSignal 的 int 是 32 位元，超過 2 GiB 會變成錯誤數字
    progress = pyqtSignal(int, object, str)  # (file_count, total_bytes, current_rel)
    finishedOk = pyqtSignal(object)  # RecoveryPlan
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(
        self,
        fs: VirtualFilesystem,
        selection: SelectionSpec,
        path_mode: PathMode = PathMode.FULL_RELATIVE,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._fs = fs
        self._selection = selection
        self._path_mode = path_mode
        self._cancel_event = threading.Event()
        # 執行緒安全的狀態快照：結果一律「先寫入快照、再 emit」，讓中途接手者（MainWindow 的
        # 「開始復原」）可在連接訊號前後以 snapshot_state() 雙重檢查，絕不遺漏已發射的完成訊號
        self._state_lock = threading.Lock()
        self._done: bool = False
        self._result_plan: Optional[RecoveryPlan] = None
        self._result_cancelled: bool = False
        self._result_error: Optional[str] = None
        self._last_progress: Optional[tuple[int, int, str]] = None

    def cancel(self) -> None:
        self._cancel_event.set()

    def snapshot_state(
        self,
    ) -> tuple[bool, Optional[RecoveryPlan], bool, Optional[str], Optional[tuple[int, int, str]]]:
        """回傳 (done, plan, cancelled, error, last_progress)。"""
        with self._state_lock:
            return (
                self._done,
                self._result_plan,
                self._result_cancelled,
                self._result_error,
                self._last_progress,
            )

    def _on_progress(self, cnt: int, bts: int, cur: str) -> None:
        with self._state_lock:
            self._last_progress = (cnt, bts, cur)
        self.progress.emit(cnt, bts, cur)

    def run(self) -> None:
        try:
            plan = scan_recovery_selection(
                self._fs,
                self._selection,
                path_mode=self._path_mode,
                cancel_event=self._cancel_event,
                progress_cb=self._on_progress,
            )
        except CancelledError:
            with self._state_lock:
                self._result_cancelled = True
                self._done = True
            self.cancelled.emit()
        except Exception as exc:
            err = str(exc)
            with self._state_lock:
                self._result_error = err
                self._done = True
            self.failed.emit(err)
        else:
            with self._state_lock:
                self._result_plan = plan
                self._done = True
            self.finishedOk.emit(plan)


class RecoveryWorker(QThread):
    progress = pyqtSignal(object)  # RecoveryProgress
    finishedOk = pyqtSignal(object)  # RecoveryReport
    failed = pyqtSignal(str)

    def __init__(
        self,
        fs: VirtualFilesystem,
        plan: RecoveryPlan,
        dest_dir: Path,
        *,
        forbidden_source_dirs: Sequence[Path],
        path_mode: PathMode,
        conflict_policy: ConflictPolicy,
        sort_by_physical_offset: bool,
        verify_hash: bool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._fs = fs
        self._plan = plan
        self._dest_dir = Path(dest_dir)
        self._forbidden_source_dirs = tuple(forbidden_source_dirs)
        self._path_mode = path_mode
        self._conflict_policy = conflict_policy
        self._sort_by_physical_offset = sort_by_physical_offset
        self._verify_hash = verify_hash
        self._pause_event = threading.Event()
        self._cancel_event = threading.Event()

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._pause_event.set()
        else:
            self._pause_event.clear()

    @property
    def is_paused(self) -> bool:
        return self._pause_event.is_set()

    def cancel(self) -> None:
        self._cancel_event.set()
        self._pause_event.clear()

    def run(self) -> None:
        try:
            report = execute_recovery(
                self._fs,
                self._plan,
                self._dest_dir,
                forbidden_source_dirs=self._forbidden_source_dirs,
                path_mode=self._path_mode,
                conflict_policy=self._conflict_policy,
                sort_by_physical_offset=self._sort_by_physical_offset,
                verify_hash=self._verify_hash,
                progress_cb=lambda p: self.progress.emit(p),
                pause_event=self._pause_event,
                cancel_event=self._cancel_event,
            )
            self.finishedOk.emit(report)
        except Exception as exc:
            self.failed.emit(str(exc))
