"""PyQt6 主視窗（繁體中文、完全免 root、適配 KDE Plasma 系統主題）。"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QPoint, QPointF, QThread, Qt, QTimer
from PyQt6.QtGui import QBrush, QColor, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from ..bhash_builder import (
    BhashBuildResult,
    check_image_dir_writable,
    estimate_bhash_size,
    exact_bhash_size,
    inspect_existing_bhash,
)
from ..cache_index import IndexCacheManager, estimate_index_build
from ..constants import (
    DEFAULT_CACHE_MAX_BYTES,
    MAIN_WINDOW_TITLE,
    DEFAULT_SOURCE_DIR,
    SETTINGS_FILE,
    ensure_user_dirs,
    format_bytes,
    format_duration,
)
from ..metadata import (
    BackupSetGroup,
    PartitionInfo,
    RescuezillaImage,
    group_backup_set_by_full_base,
    group_images_into_backup_sets,
)
from ..recovery import (
    ConflictPolicy,
    PathMode,
    RecoveryPlan,
    check_free_space,
    validate_destination_dir,
)
from ..session import PartitionSession, PartitionSessionManager
from .dialogs import BhashBuildDialog, IndexBuildDialog, RecoveryProgressDialog, elide_path
from .plan_cache import PlanCacheKey, RecoveryPlanCache
from .tree_model import LazyCheckableFsModel
from .workers import (
    BuildBhashWorker,
    BuildIndexWorker,
    OpenPartitionWorker,
    RecoveryWorker,
    ScanSourceWorker,
    SelectionScanWorker,
)


class _BranchBusWidget(QWidget):
    """繪製單層正交分枝線：由上方完整卡直連下方每個差異卡（絕不畫差異→差異）。"""

    def __init__(self, full_btn: QPushButton, child_btns: list[QPushButton], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._full_btn = full_btn
        self._child_btns = list(child_btns)
        self._active_index: Optional[int] = None
        self.setFixedHeight(20)

    def set_active_index(self, idx: Optional[int]) -> None:
        self._active_index = idx
        self.update()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        if not self._child_btns:
            return
        w = max(2, self.width())
        h = max(6, self.height())
        parent = self.parentWidget()
        origin_x = self.mapTo(parent, QPoint(0, 0)).x() if parent is not None else 0
        if parent is not None and parent.isAncestorOf(self._full_btn) and self._full_btn.width() > 1:
            fx = float(
                self._full_btn.mapTo(parent, QPoint(self._full_btn.width() // 2, 0)).x() - origin_x
            )
        else:
            fx = w / 2.0
        cxs: list[float] = []
        for idx, btn in enumerate(self._child_btns):
            if parent is not None and parent.isAncestorOf(btn) and btn.width() > 1:
                cxs.append(float(btn.mapTo(parent, QPoint(btn.width() // 2, 0)).x() - origin_x))
            else:
                cxs.append(w * (idx + 0.5) / max(1, len(self._child_btns)))

        bus_y = 8.0
        head_y = float(h - 5)
        tip_y = float(h - 1)
        min_x = min([fx] + cxs)
        max_x = max([fx] + cxs)

        p = QPainter(self)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            gray = QColor("#94a3b8")
            p.setPen(QPen(gray, 1.5))
            p.setBrush(gray)
            p.drawLine(QPointF(fx, 0.0), QPointF(fx, bus_y))
            if max_x - min_x > 0.5:
                p.drawLine(QPointF(min_x, bus_y), QPointF(max_x, bus_y))
            for cx in cxs:
                p.drawLine(QPointF(cx, bus_y), QPointF(cx, head_y))
                p.drawPolygon(QPolygonF([QPointF(cx - 3.5, head_y), QPointF(cx + 3.5, head_y), QPointF(cx, tip_y)]))

            if isinstance(self._active_index, int) and 0 <= self._active_index < len(cxs):
                acx = cxs[self._active_index]
                emerald = QColor("#059669")
                p.setPen(QPen(emerald, 2.2))
                p.setBrush(emerald)
                p.drawLine(QPointF(fx, 0.0), QPointF(fx, bus_y))
                if abs(acx - fx) > 0.5:
                    p.drawLine(QPointF(min(fx, acx), bus_y), QPointF(max(fx, acx), bus_y))
                p.drawLine(QPointF(acx, bus_y), QPointF(acx, head_y))
                p.drawPolygon(QPolygonF([QPointF(acx - 4.0, head_y), QPointF(acx + 4.0, head_y), QPointF(acx, tip_y)]))
        finally:
            p.end()


class MainWindow(QMainWindow):
    def __init__(self, initial_source_dir: Optional[str] = None) -> None:
        super().__init__()
        ensure_user_dirs()
        self.setWindowTitle(MAIN_WINDOW_TITLE)
        target_w, target_h = 1380, 840
        screen = QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            if avail.width() > 0 and avail.height() > 0:
                target_w = min(target_w, max(800, avail.width() - 24))
                target_h = min(target_h, max(560, avail.height() - 36))
        self.resize(target_w, target_h)
        self._target_w = target_w
        self._initial_source_dir = initial_source_dir.strip() if initial_source_dir else None
        self._mounted_by_app: list[tuple[str, str, bool]] = []

        self._cache_mgr = IndexCacheManager()
        self._cache_mgr.cleanup_stale_tmp_files()
        self._session_mgr = PartitionSessionManager(cache_max_bytes=DEFAULT_CACHE_MAX_BYTES)

        self._images: list[RescuezillaImage] = []
        self._image_groups: list[BackupSetGroup] = []
        self._current_group: Optional[BackupSetGroup] = None
        self._timeline_buttons: dict[str, QPushButton] = {}
        self._timeline_buses: list[tuple[_BranchBusWidget, list[str]]] = []
        self._current_image: Optional[RescuezillaImage] = None
        self._current_session: Optional[PartitionSession] = None

        self._scan_worker: Optional[ScanSourceWorker] = None
        self._open_worker: Optional[OpenPartitionWorker] = None
        self._sel_calc_worker: Optional[SelectionScanWorker] = None
        # 目前容量預估 worker 對應的 PlanCacheKey：「開始復原」時若相同即直接接手，不重掃
        self._sel_calc_key: Optional[PlanCacheKey] = None
        # 已取消但仍在執行中的容量預估 worker：保留 Python 參照直到 finished（再 deleteLater），
        # 絕不在 QThread 仍執行時丟棄參照（避免 "QThread: Destroyed while thread is still running"）
        self._retiring_workers: list[QThread] = []
        self._sel_debounce = QTimer(self)
        self._sel_debounce.setSingleShot(True)
        self._sel_debounce.setInterval(200)
        self._sel_debounce.timeout.connect(self._start_selection_calc)
        # 背景容量預估完成的 RecoveryPlan；勾選／路徑模式／磁區不變時「開始復原」直接重用
        self._plan_cache = RecoveryPlanCache()
        # 補建差異基準（.rzbhash）背景工作（執行中視為長任務忙碌）
        self._bhash_worker: Optional[BuildBhashWorker] = None

        self._settings = self._load_settings()
        self._build_ui()
        self._apply_loaded_settings()
        self._update_cache_label()

        # 若預設來源路徑存在，啟動後自動掃描一次
        init_src = self._edit_source.text().strip()
        if init_src and Path(init_src).is_dir():
            QTimer.singleShot(150, self._scan_source)

    # --- 設定持久化 ---

    def _load_settings(self) -> dict:
        if SETTINGS_FILE.is_file():
            try:
                return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_settings(self) -> None:
        data = {
            "source_dir": self._edit_source.text().strip(),
            "dest_dir": self._edit_dest.text().strip(),
            "cache_mib": self._spin_cache_mib.value(),
            "path_mode": self._combo_path_mode.currentData().value,
            "conflict_policy": self._combo_conflict.currentData().value,
            "sort_physical": self._chk_sort_physical.isChecked(),
            "verify_hash": self._chk_verify_hash.isChecked(),
        }
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = SETTINGS_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(os.fspath(tmp), os.fspath(SETTINGS_FILE))
        except OSError:
            pass

    def _apply_loaded_settings(self) -> None:
        src = (
            self._initial_source_dir
            or self._settings.get("source_dir")
            or DEFAULT_SOURCE_DIR
        )
        self._edit_source.setText(src)
        dest = self._settings.get("dest_dir") or ""
        self._edit_dest.setText(dest)
        cache_mib = int(self._settings.get("cache_mib", DEFAULT_CACHE_MAX_BYTES // (1024 * 1024)))
        self._spin_cache_mib.setValue(max(128, min(8192, cache_mib)))
        self._session_mgr.set_cache_max_bytes(self._spin_cache_mib.value() * 1024 * 1024)

        pm = self._settings.get("path_mode", PathMode.FULL_RELATIVE.value)
        for i in range(self._combo_path_mode.count()):
            if self._combo_path_mode.itemData(i).value == pm:
                self._combo_path_mode.setCurrentIndex(i)
                break

        cp = self._settings.get("conflict_policy", ConflictPolicy.SKIP.value)
        for i in range(self._combo_conflict.count()):
            if self._combo_conflict.itemData(i).value == cp:
                self._combo_conflict.setCurrentIndex(i)
                break

        self._chk_sort_physical.setChecked(bool(self._settings.get("sort_physical", True)))
        self._chk_verify_hash.setChecked(bool(self._settings.get("verify_hash", False)))

    # --- 建構介面 ---

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(8, 8, 8, 6)
        root_layout.setSpacing(6)

        # 頂部來源列
        top_row = QHBoxLayout()
        top_row.addWidget(QLabel("映像來源目錄："))
        self._edit_source = QLineEdit()
        self._edit_source.setMinimumWidth(140)
        self._edit_source.setPlaceholderText("選擇 Rescuezilla 映像目錄或存放多個映像的父目錄")
        self._edit_source.returnPressed.connect(self._scan_source)
        top_row.addWidget(self._edit_source, stretch=1)

        btn_browse_src = QPushButton("選擇資料夾…")
        btn_browse_src.clicked.connect(self._on_browse_source)
        top_row.addWidget(btn_browse_src)

        btn_mount_ro = QPushButton("掛載磁碟 (唯讀)…")
        btn_mount_ro.setToolTip("唯讀掛載本機或外接分割區以瀏覽其中的備份映像（絕不寫入）")
        btn_mount_ro.clicked.connect(self._on_mount_disk_readonly)
        top_row.addWidget(btn_mount_ro)

        self._btn_scan = QPushButton("掃描映像")
        self._btn_scan.clicked.connect(self._scan_source)
        top_row.addWidget(self._btn_scan)

        top_row.addSpacing(12)
        top_row.addWidget(QLabel("記憶體快取上限："))
        self._spin_cache_mib = QSpinBox()
        self._spin_cache_mib.setRange(128, 8192)
        self._spin_cache_mib.setSingleStep(256)
        self._spin_cache_mib.setSuffix(" MiB")
        self._spin_cache_mib.setValue(2048)
        self._spin_cache_mib.valueChanged.connect(
            lambda v: self._session_mgr.set_cache_max_bytes(v * 1024 * 1024)
        )
        top_row.addWidget(self._spin_cache_mib)

        root_layout.addLayout(top_row)

        # 安全模式提示列
        banner = QLabel(
            "唯讀安全保護：來源映像檔僅以 O_RDONLY 唯讀開啟、絕不修改原檔；"
            "全程免 root 權限、免系統掛載，支援 NTFS / Btrfs / FAT32 原生樹狀瀏覽。"
        )
        banner.setStyleSheet("padding: 4px 8px; border-radius: 4px; background: rgba(46, 160, 67, 0.14);")
        root_layout.addWidget(banner)

        # 主分割視窗：左側（映像＋磁區） / 右側（樹狀瀏覽＋復原控制）
        main_split = QSplitter(Qt.Orientation.Horizontal)
        root_layout.addWidget(main_split, stretch=1)

        # === 左側：垂直分割（映像清單 + 磁區清單）===
        left_split = QSplitter(Qt.Orientation.Vertical)
        main_split.addWidget(left_split)

        # 1. 映像備份集清單
        img_box = QGroupBox("1. 映像備份集清單")
        img_layout = QVBoxLayout(img_box)
        self._tbl_images = QTableWidget(0, 4)
        self._tbl_images.setHorizontalHeaderLabels(["備份集名稱", "最新時間", "來源磁碟（型號 / 容量）", "時間點 / 版本"])
        self._tbl_images.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tbl_images.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tbl_images.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tbl_images.verticalHeader().setVisible(False)
        self._tbl_images.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self._tbl_images.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._tbl_images.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._tbl_images.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self._tbl_images.itemSelectionChanged.connect(self._on_image_selected)
        img_layout.addWidget(self._tbl_images)
        left_split.addWidget(img_box)

        # 1.5 時間軸（點選時間點即時切換下方的磁區與檔案樹）
        self._timeline_box = QGroupBox("時間軸（點擊時間點切換瀏覽，由舊到新）")
        self._timeline_box.setMinimumWidth(120)
        tl_outer = QVBoxLayout(self._timeline_box)
        tl_outer.setContentsMargins(6, 4, 6, 4)
        self._timeline_scroll = QScrollArea()
        self._timeline_scroll.setMinimumWidth(120)
        self._timeline_scroll.setWidgetResizable(True)
        self._timeline_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._timeline_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._timeline_scroll.setFixedHeight(148)
        self._timeline_inner = QWidget()
        self._timeline_layout = QHBoxLayout(self._timeline_inner)
        self._timeline_layout.setContentsMargins(2, 2, 2, 2)
        self._timeline_layout.setSpacing(4)
        self._timeline_layout.addWidget(QLabel("請先於上方選擇映像備份集"))
        self._timeline_layout.addStretch()
        self._timeline_scroll.setWidget(self._timeline_inner)
        # 重新排版後捲軸範圍才會更新，此時再捲到目前時間點
        self._timeline_scroll.horizontalScrollBar().rangeChanged.connect(self._show_current_timeline_button)
        tl_outer.addWidget(self._timeline_scroll)
        left_split.addWidget(self._timeline_box)

        # 2. 磁區清單
        part_box = QGroupBox("2. 磁區清單與索引管理")
        part_layout = QVBoxLayout(part_box)
        self._tbl_parts = QTableWidget(0, 8)
        self._tbl_parts.setHorizontalHeaderLabels(
            ["磁區", "格式", "大小", "已使用", "卷標", "壓縮 (片)", "索引狀態", "索引"]
        )
        self._tbl_parts.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._tbl_parts.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._tbl_parts.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._tbl_parts.verticalHeader().setVisible(False)
        self._tbl_parts.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self._tbl_parts.horizontalHeader().setStretchLastSection(True)
        self._tbl_parts.itemSelectionChanged.connect(self._update_part_buttons)
        self._tbl_parts.cellDoubleClicked.connect(lambda _r, _c: self._on_open_partition())
        part_layout.addWidget(self._tbl_parts)

        part_btn_row1 = QHBoxLayout()
        self._btn_open_part = QPushButton("開啟瀏覽")
        self._btn_open_part.clicked.connect(self._on_open_partition)
        self._btn_build_idx = QPushButton("建立索引")
        self._btn_build_idx.setToolTip(
            "於映像同目錄建立 Info-gzidx-<磁區>.gztool.idx（若映像目錄為唯讀權限則自動改存 ~/.cache/rescuezilla-browser/）"
        )
        self._btn_build_idx.clicked.connect(self._on_build_index_clicked)
        self._btn_del_idx = QPushButton("刪除索引")
        self._btn_del_idx.clicked.connect(self._on_delete_index_clicked)
        self._btn_close_part = QPushButton("關閉目前磁區")
        self._btn_close_part.clicked.connect(self._on_close_current_session)
        self._btn_build_bhash = QPushButton("補建差異基準 (.rzbhash)")
        self._btn_build_bhash.setToolTip(
            "為既有完整備份補建 Info-bhash-<磁區>.rzbhash（存於映像資料夾），"
            "使其可直接作為 SeekZilla Live USB 差異備份基準；來源分片僅唯讀讀取、絕不修改"
        )
        self._btn_build_bhash.clicked.connect(self._on_build_bhash_clicked)
        part_btn_row1.addWidget(self._btn_open_part)
        part_btn_row1.addWidget(self._btn_close_part)
        part_btn_row1.addStretch()
        self._lbl_cache_usage = QLabel("索引快取：0 B")
        part_btn_row1.addWidget(self._lbl_cache_usage)
        part_layout.addLayout(part_btn_row1)

        part_btn_row2 = QHBoxLayout()
        part_btn_row2.addWidget(self._btn_build_idx)
        part_btn_row2.addWidget(self._btn_del_idx)
        part_btn_row2.addWidget(self._btn_build_bhash)
        part_btn_row2.addStretch()
        part_layout.addLayout(part_btn_row2)

        left_split.addWidget(part_box)
        left_split.setSizes([130, 178, 330])

        # === 右側：檔案樹與復原控制 ===
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        main_split.addWidget(right_panel)

        tree_box = QGroupBox("3. 檔案與資料夾樹狀瀏覽（展開才懶載入）")
        tree_layout = QVBoxLayout(tree_box)

        tree_hdr = QHBoxLayout()
        self._lbl_active_part = QLabel("尚未開啟磁區 — 請於左側選擇可瀏覽磁區並點選「開啟瀏覽」")
        self._lbl_active_part.setWordWrap(True)  # 長備份名稱換行，不可把視窗撐到螢幕外
        tree_hdr.addWidget(self._lbl_active_part, stretch=1)
        self._btn_check_all = QPushButton("全選頂層")
        self._btn_check_all.setEnabled(False)
        self._btn_check_all.clicked.connect(lambda: self._fs_model.check_all_top_level(True))
        self._btn_uncheck_all = QPushButton("清除勾選")
        self._btn_uncheck_all.setEnabled(False)
        self._btn_uncheck_all.clicked.connect(lambda: self._fs_model.check_all_top_level(False))
        tree_hdr.addWidget(self._btn_check_all)
        tree_hdr.addWidget(self._btn_uncheck_all)
        tree_layout.addLayout(tree_hdr)

        self._fs_model = LazyCheckableFsModel(self)
        self._fs_model.selectionChanged.connect(self._on_tree_selection_changed)
        self._fs_model.dirLoadError.connect(
            lambda p, e: self.statusBar().showMessage(f"讀取目錄 /{p} 失敗：{e}", 6000)
        )

        self._tree_view = QTreeView()
        self._tree_view.setModel(self._fs_model)
        self._tree_view.setUniformRowHeights(True)
        self._tree_view.setAlternatingRowColors(True)
        self._tree_view.setAnimated(False)
        self._tree_view.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._tree_view.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._tree_view.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._tree_view.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        tree_layout.addWidget(self._tree_view, stretch=1)

        sel_row = QHBoxLayout()
        self._lbl_selection = QLabel("已勾選：0 個檔案（0 B）")
        self._lbl_selection.setWordWrap(True)
        sel_row.addWidget(self._lbl_selection, stretch=1)
        self._btn_cancel_calc = QPushButton("停止計算")
        self._btn_cancel_calc.setVisible(False)
        self._btn_cancel_calc.clicked.connect(self._on_cancel_calc_clicked)
        sel_row.addWidget(self._btn_cancel_calc)
        tree_layout.addLayout(sel_row)

        right_layout.addWidget(tree_box, stretch=1)

        # 4. 復原面板
        rec_box = QGroupBox("4. 選擇性安全復原設定")
        rec_layout = QVBoxLayout(rec_box)

        dest_row = QHBoxLayout()
        dest_row.addWidget(QLabel("本機目的資料夾："))
        self._edit_dest = QLineEdit()
        self._edit_dest.setPlaceholderText("請選擇要將勾選檔案復原至本機的資料夾（不可在來源映像目錄內）")
        dest_row.addWidget(self._edit_dest, stretch=1)
        btn_browse_dest = QPushButton("選擇目的…")
        btn_browse_dest.clicked.connect(self._on_browse_dest)
        dest_row.addWidget(btn_browse_dest)
        rec_layout.addLayout(dest_row)

        opts_row1 = QHBoxLayout()
        opts_row1.addWidget(QLabel("路徑模式："))
        self._combo_path_mode = QComboBox()
        self._combo_path_mode.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._combo_path_mode.setMinimumContentsLength(34)
        self._combo_path_mode.addItem("保留自磁區根目錄完整相對路徑（預設）", PathMode.FULL_RELATIVE)
        self._combo_path_mode.addItem("僅保留勾選項目本身名稱", PathMode.SELECTED_NAME_ONLY)
        self._combo_path_mode.currentIndexChanged.connect(self._on_path_mode_changed)
        opts_row1.addWidget(self._combo_path_mode)

        opts_row1.addSpacing(8)
        opts_row1.addWidget(QLabel("檔名衝突："))
        self._combo_conflict = QComboBox()
        self._combo_conflict.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._combo_conflict.setMinimumContentsLength(14)
        self._combo_conflict.addItem("略過已存在（預設）", ConflictPolicy.SKIP)
        self._combo_conflict.addItem("自動改名", ConflictPolicy.RENAME)
        self._combo_conflict.addItem("覆蓋已存在", ConflictPolicy.OVERWRITE)
        opts_row1.addWidget(self._combo_conflict)
        opts_row1.addStretch()
        rec_layout.addLayout(opts_row1)

        opts_row2 = QHBoxLayout()
        self._chk_sort_physical = QCheckBox("實體位移排序加速")
        self._chk_sort_physical.setChecked(True)
        self._chk_sort_physical.setToolTip("依磁區實體區塊偏移排序複製順序，大幅減少傳統硬碟與 gzip 亂序跳轉")
        opts_row2.addWidget(self._chk_sort_physical)

        self._chk_verify_hash = QCheckBox("寫入後 SHA-256 落盤校驗")
        self._chk_verify_hash.setToolTip(
            "寫入目的磁碟後重新讀回比對 SHA-256，確認寫出內容與讀取串流一致（若 Partclone 映像本身含校驗碼，底層亦會同步驗證區塊 CRC32）"
        )
        opts_row2.addWidget(self._chk_verify_hash)

        opts_row2.addStretch()
        self._btn_recover = QPushButton("開始復原勾選項目…")
        self._btn_recover.setEnabled(False)
        self._btn_recover.setMinimumHeight(34)
        self._btn_recover.clicked.connect(self._on_start_recovery)
        opts_row2.addWidget(self._btn_recover)
        rec_layout.addLayout(opts_row2)

        right_layout.addWidget(rec_box)
        main_split.setSizes([int(self._target_w * 0.46), int(self._target_w * 0.54)])

        # 狀態列
        self.setStatusBar(QStatusBar(self))
        self.statusBar().showMessage("就緒")
        self._update_part_buttons()

    # --- 來源掃描與映像／磁區清單 ---

    def _on_browse_source(self) -> None:
        start = self._edit_source.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "選擇 Rescuezilla 映像來源資料夾", start)
        if chosen:
            self._edit_source.setText(chosen)
            self._save_settings()
            self._scan_source()

    def _on_mount_disk_readonly(self) -> None:
        try:
            proc = subprocess.run(
                ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,FSTYPE,LABEL,MOUNTPOINT,TYPE"],
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            )
            data = json.loads(proc.stdout or "{}")
        except Exception as exc:
            QMessageBox.critical(self, "讀取磁碟清單失敗", f"無法執行 lsblk：{exc}")
            return

        parts: list[dict] = []

        def _collect(nodes: list[dict]) -> None:
            for node in nodes:
                fstype = (node.get("fstype") or "").strip()
                ntype = (node.get("type") or "").strip()
                if ntype in ("part", "lvm", "crypt", "dm") and fstype and fstype != "swap":
                    parts.append(node)
                elif ntype == "disk" and fstype and not node.get("children"):
                    parts.append(node)
                if node.get("children"):
                    _collect(node["children"])

        _collect(data.get("blockdevices", []))
        if not parts:
            QMessageBox.information(self, "找不到可掛載分割區", "目前偵測不到具有檔案系統的分割區。")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("選擇要唯讀掛載的分割區")
        dlg.resize(680, 340)
        lay = QVBoxLayout(dlg)
        lay.addWidget(QLabel("請選擇存放 Rescuezilla / SeekZilla 備份映像的分割區（將以唯讀 ro 模式掛載）："))
        tbl = QTableWidget(len(parts), 5, dlg)
        tbl.setHorizontalHeaderLabels(["裝置", "檔案系統", "容量", "標籤", "目前掛載點"])
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.verticalHeader().setVisible(False)
        for row, p in enumerate(parts):
            size_val = int(p.get("size") or 0)
            tbl.setItem(row, 0, QTableWidgetItem(p.get("path") or ""))
            tbl.setItem(row, 1, QTableWidgetItem(p.get("fstype") or ""))
            tbl.setItem(row, 2, QTableWidgetItem(format_bytes(size_val)))
            tbl.setItem(row, 3, QTableWidgetItem(p.get("label") or ""))
            tbl.setItem(row, 4, QTableWidgetItem(p.get("mountpoint") or "（未掛載）"))
        tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        tbl.horizontalHeader().setStretchLastSection(True)
        tbl.selectRow(0)
        tbl.cellDoubleClicked.connect(lambda _r, _c: dlg.accept())
        lay.addWidget(tbl)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, dlg)
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        lay.addWidget(btns)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        row = tbl.currentRow()
        if row < 0 or row >= len(parts):
            return
        chosen = parts[row]
        dev_path = chosen.get("path") or ""
        existing_mnt = (chosen.get("mountpoint") or "").strip()
        if existing_mnt:
            self._edit_source.setText(existing_mnt)
            self._save_settings()
            self._scan_source()
            return

        mnt_path = ""
        try:
            if os.geteuid() == 0:
                target = Path("/mnt/seekzilla-browse") / (chosen.get("name") or Path(dev_path).name)
                target.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    ["mount", "-o", "ro", dev_path, os.fspath(target)],
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
                mnt_path = os.fspath(target)
                self._mounted_by_app.append((dev_path, mnt_path, True))
            else:
                res = subprocess.run(
                    ["udisksctl", "mount", "-b", dev_path, "-o", "ro"],
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
                # Parse "Mounted /dev/xxx at /media/..."
                out_text = (res.stdout or "").strip()
                if " at " in out_text:
                    mnt_path = out_text.split(" at ", 1)[1].rstrip(".")
                if not mnt_path:
                    probe = subprocess.run(
                        ["lsblk", "-no", "MOUNTPOINT", dev_path],
                        text=True,
                        capture_output=True,
                        timeout=5,
                    )
                    mnt_path = (probe.stdout or "").strip().splitlines()[0] if (probe.stdout or "").strip() else ""
                if mnt_path:
                    self._mounted_by_app.append((dev_path, mnt_path, False))
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            QMessageBox.critical(self, "唯讀掛載失敗", f"無法掛載 {dev_path}：\n{detail}")
            return
        except Exception as exc:
            QMessageBox.critical(self, "唯讀掛載失敗", f"無法掛載 {dev_path}：\n{exc}")
            return

        if mnt_path and Path(mnt_path).is_dir():
            self._edit_source.setText(mnt_path)
            self._save_settings()
            self._scan_source()
            self.statusBar().showMessage(f"已唯讀掛載 {dev_path} 至 {mnt_path}", 6000)

    def _on_browse_dest(self) -> None:
        start = self._edit_dest.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "選擇復原目的資料夾", start)
        if chosen:
            self._edit_dest.setText(chosen)
            self._save_settings()

    def _scan_source(self) -> None:
        src = self._edit_source.text().strip()
        if not src:
            QMessageBox.warning(self, "未指定路徑", "請先輸入或選擇映像來源資料夾。")
            return
        if self._scan_worker is not None and self._scan_worker.isRunning():
            return

        self._save_settings()
        self._btn_scan.setEnabled(False)
        self.statusBar().showMessage(f"正在掃描 {src} ...")

        w = ScanSourceWorker(Path(src), self)
        w.finishedOk.connect(self._on_scan_finished)
        w.failed.connect(self._on_scan_failed)
        self._scan_worker = w
        w.start()

    def _on_scan_finished(self, images: list[RescuezillaImage]) -> None:
        self._btn_scan.setEnabled(True)
        self._images = images
        self._current_group = None
        self._current_image = None
        self._tbl_parts.setRowCount(0)
        self._populate_images_table()

        if self._image_groups:
            self._tbl_images.selectRow(0)
            self.statusBar().showMessage(
                f"已找到 {len(self._image_groups)} 個備份集（共 {len(images)} 個時間點）"
            )
        else:
            self._render_browser_timeline()
            self.statusBar().showMessage("此目錄內未找到 Rescuezilla 映像（需含 parts 與 *-ptcl-img.*）")
        self._update_part_buttons()

    @staticmethod
    def _image_display_name(img: RescuezillaImage) -> str:
        """映像表格名稱欄：差異映像加上「[差異] 」徽章。"""
        return f"[差異] {img.name}" if img.is_diff else img.name

    @staticmethod
    def _image_tooltip(img: RescuezillaImage) -> str:
        if not img.is_diff:
            return ""
        base = img.diff_base_name or "未知"
        return (
            f"SeekZilla 差異映像：僅儲存相對於基準映像的變更資料區塊。\n"
            f"基準映像：{base}（必須存在且未被修改才能瀏覽）"
        )

    def _populate_images_table(self) -> None:
        self._image_groups = group_images_into_backup_sets(self._images)
        self._tbl_images.setRowCount(0)
        for row, grp in enumerate(self._image_groups):
            self._tbl_images.insertRow(row)
            latest = grp.latest_image
            if grp.point_count > 1:
                name_text = grp.display_name
                name_item = QTableWidgetItem(name_text)
                name_item.setToolTip(
                    f"包含 {grp.point_count} 個時間點（點擊下方時間軸切換瀏覽）\n{grp.set_dir}"
                )
                ver_txt = f"{grp.point_count} 個時間點 · {latest.rescuezilla_version}"
            else:
                name_item = QTableWidgetItem(self._image_display_name(latest))
                tip = self._image_tooltip(latest)
                if tip:
                    name_item.setToolTip(tip)
                ver_txt = latest.rescuezilla_version
                if latest.is_diff:
                    ver_txt = f"{ver_txt}（差異 → 基準：{latest.diff_base_name or '未知'}）"
            self._tbl_images.setItem(row, 0, name_item)
            self._tbl_images.setItem(row, 1, QTableWidgetItem(latest.created_at))
            self._tbl_images.setItem(row, 2, QTableWidgetItem(f"{latest.disk_model} ({latest.disk_size_text})"))
            ver_item = QTableWidgetItem(ver_txt)
            self._tbl_images.setItem(row, 3, ver_item)

    def _on_scan_failed(self, msg: str) -> None:
        self._btn_scan.setEnabled(True)
        self.statusBar().showMessage(f"掃描失敗：{msg}")
        QMessageBox.critical(self, "掃描映像失敗", msg)

    def _on_image_selected(self) -> None:
        rows = self._tbl_images.selectionModel().selectedRows()
        if not rows:
            self._current_group = None
            self._current_image = None
            self._render_browser_timeline()
            self._tbl_parts.setRowCount(0)
            self._update_part_buttons()
            return
        idx = rows[0].row()
        if 0 <= idx < len(self._image_groups):
            grp = self._image_groups[idx]
            self._current_group = grp
            self._render_browser_timeline()
            self._select_timeline_image(grp.latest_image)

    def _render_browser_timeline(self) -> None:
        while self._timeline_layout.count():
            item = self._timeline_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._timeline_buttons.clear()
        self._timeline_buses.clear()
        grp = self._current_group
        if grp is None or not grp.points:
            self._timeline_box.setTitle("時間軸（點擊時間點切換瀏覽，由舊到新）")
            self._timeline_layout.addWidget(QLabel("請先於上方選擇映像備份集"))
            self._timeline_layout.addStretch()
            return

        disk_txt = getattr(grp, "disk_summary", "") or ""
        title_target = f"{disk_txt} · {grp.display_name}" if disk_txt else grp.display_name
        short_target = disk_txt or grp.display_name
        if len(short_target) > 36:
            short_target = short_target[:35] + "…"
        self._timeline_box.setTitle(f"時間軸：{short_target}（{grp.point_count} 個時間點）")
        self._timeline_box.setToolTip(
            f"備份集：{title_target}\n上排為完整備份、下排為直接差異分枝（由舊到新，點擊切換瀏覽）"
        )
        clusters = group_backup_set_by_full_base(grp)
        for gidx, cl in enumerate(clusters):
            if gidx > 0:
                div = QLabel("▸")
                div.setStyleSheet("color: #64748b; font-weight: bold; padding: 0 2px;")
                self._timeline_layout.addWidget(div)

            frame = QFrame()
            frame.setFrameShape(QFrame.Shape.StyledPanel)
            frame.setStyleSheet(
                "QFrame { border: 1px solid #cbd5e1; border-radius: 6px; background-color: #f8fafc; }"
            )
            glay = QVBoxLayout(frame)
            glay.setContentsMargins(6, 5, 6, 5)
            glay.setSpacing(2)

            fpt = cl.get("full")
            dpts: list[RescuezillaImage] = list(cl.get("diffs") or [])
            cl_label = str(cl.get("label") or "?")
            full_btn: Optional[QPushButton] = None

            if fpt is not None:
                tag = "[初始完整]" if gidx == 0 else "[完整]"
                sz = format_bytes(sum(getattr(p, "compressed_bytes", 0) or 0 for p in getattr(fpt, "partitions", ())))
                t_short = fpt.created_at[5:] if len(fpt.created_at) >= 16 else (fpt.created_at or fpt.name)
                full_btn = QPushButton(f"● {cl_label} · {t_short}\n{tag} · {sz}")
                full_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                full_btn.setMinimumHeight(40)
                full_btn.setToolTip(f"{fpt.path}\n建立時間：{fpt.created_at}\n類型：完整映像（點擊切換瀏覽）")
                full_btn.clicked.connect(lambda _chk=False, img=fpt: self._select_timeline_image(img))
                self._timeline_buttons[os.path.realpath(os.fspath(fpt.path))] = full_btn
                frow = QHBoxLayout()
                frow.setContentsMargins(0, 0, 0, 0)
                frow.addStretch()
                frow.addWidget(full_btn)
                frow.addStretch()
                glay.addLayout(frow)

            if dpts:
                child_btns: list[QPushButton] = []
                child_keys: list[str] = []
                drow = QHBoxLayout()
                drow.setContentsMargins(0, 0, 0, 0)
                drow.setSpacing(6)
                drow.addStretch()
                for dpt in dpts:
                    sz = format_bytes(sum(getattr(p, "compressed_bytes", 0) or 0 for p in getattr(dpt, "partitions", ())))
                    t_short = dpt.created_at[5:] if len(dpt.created_at) >= 16 else (dpt.created_at or dpt.name)
                    base_note = f"基準 {cl_label}" if cl_label != "?" else (f"基準 {dpt.diff_base_name}" if dpt.diff_base_name else "差異")
                    dbtn = QPushButton(f"▲ {t_short}\n[差異] · {base_note} · {sz}")
                    dbtn.setCursor(Qt.CursorShape.PointingHandCursor)
                    dbtn.setMinimumHeight(40)
                    tip = f"{dpt.path}\n建立時間：{dpt.created_at}\n類型：差異映像"
                    if dpt.diff_base_name:
                        tip += f"\n基準映像：{dpt.diff_base_name}"
                    dbtn.setToolTip(tip)
                    dbtn.clicked.connect(lambda _chk=False, img=dpt: self._select_timeline_image(img))
                    dkey = os.path.realpath(os.fspath(dpt.path))
                    self._timeline_buttons[dkey] = dbtn
                    child_btns.append(dbtn)
                    child_keys.append(dkey)
                    drow.addWidget(dbtn)
                drow.addStretch()

                if full_btn is not None:
                    bus = _BranchBusWidget(full_btn, child_btns, frame)
                    glay.addWidget(bus)
                    self._timeline_buses.append((bus, child_keys))
                glay.addLayout(drow)

            self._timeline_layout.addWidget(frame)
        self._timeline_layout.addStretch()
        self._update_browser_timeline_styles()
        QTimer.singleShot(0, self._repaint_timeline_buses)

    def _repaint_timeline_buses(self) -> None:
        for bus, _keys in self._timeline_buses:
            bus.update()

    def _show_current_timeline_button(self, *_scroll_range: int) -> None:
        """將目前時間點捲入可視範圍（字體放大後，時間軸一次能顯示的時間點較少）。"""
        if self._current_image is None:
            return
        btn = self._timeline_buttons.get(os.path.realpath(os.fspath(self._current_image.path)))
        if btn is not None:
            self._timeline_scroll.ensureWidgetVisible(btn, 12, 0)

    def _update_browser_timeline_styles(self) -> None:
        cur_real = os.path.realpath(os.fspath(self._current_image.path)) if self._current_image else ""
        base_real = ""
        if self._current_image is not None and self._current_image.is_diff:
            bdir = next(
                (
                    getattr(p, "diff_base_dir", None)
                    for p in getattr(self._current_image, "partitions", ())
                    if getattr(p, "diff_base_dir", None) is not None
                ),
                None,
            )
            if bdir is not None:
                base_real = os.path.realpath(os.fspath(bdir))
        for key, btn in self._timeline_buttons.items():
            if key == cur_real:
                btn.setStyleSheet(
                    "QPushButton { border: 2px solid #0284c7; border-radius: 5px; "
                    "background-color: #e0f2fe; color: #0c4a6e; font-weight: bold; padding: 3px 8px; }"
                )
            elif base_real and key == base_real:
                btn.setStyleSheet(
                    "QPushButton { border: 2px solid #059669; border-radius: 5px; "
                    "background-color: #dcfce7; color: #14532d; font-weight: bold; padding: 3px 8px; }"
                )
            else:
                btn.setStyleSheet(
                    "QPushButton { border: 1px solid #94a3b8; border-radius: 5px; "
                    "background-color: #ffffff; color: #0f172a; padding: 3px 8px; }"
                )
        for bus, child_keys in self._timeline_buses:
            bus.set_active_index(child_keys.index(cur_real) if cur_real in child_keys else None)

    def _select_timeline_image(self, img: RescuezillaImage) -> None:
        self._current_image = img
        self._update_browser_timeline_styles()
        QTimer.singleShot(0, self._show_current_timeline_button)
        self._populate_partitions_table()
        kind = "差異" if img.is_diff else "完整"
        self.statusBar().showMessage(f"已切換時間點：{img.name}（{kind} · {img.created_at}）")

    def _populate_partitions_table(self) -> None:
        self._tbl_parts.setRowCount(0)
        if self._current_image is None:
            self._update_part_buttons()
            return

        muted_brush = QBrush(QColor("#888888"))
        ready_brush = QBrush(QColor("#2ea043"))
        warn_brush = QBrush(QColor("#d99b26"))

        for row, p in enumerate(self._current_image.partitions):
            self._tbl_parts.insertRow(row)
            used_txt = format_bytes(p.used_bytes) if p.used_bytes is not None else "-"
            comp_txt = f"{format_bytes(p.compressed_bytes)} ({p.split_count})"

            idx_status = "-"
            idx_size_txt = "-"
            idx_brush = None
            if not p.browsable:
                idx_status = f"停用：{p.disabled_reason}"
                idx_brush = muted_brush
            elif p.is_diff:
                idx_status = f"差異磁區（Base: {p.diff_base_name or '未知'}）"
                if p.requires_preindex:
                    idx_status += "（基準無索引，按需解壓）"
                    idx_brush = warn_brush
                else:
                    idx_brush = ready_brush
            elif p.embedded_seekidx_path is not None:
                idx_status = "自帶 .rzidx"
                try:
                    idx_size_txt = format_bytes(p.embedded_seekidx_path.stat().st_size)
                except OSError:
                    idx_size_txt = "-"
                idx_brush = ready_brush
            elif p.embedded_gzidx_path is not None:
                idx_status = "自帶 GZ 索引（秒開）"
                try:
                    idx_size_txt = format_bytes(p.embedded_gzidx_path.stat().st_size)
                except OSError:
                    idx_size_txt = "-"
                idx_brush = ready_brush
            elif p.compression == "uncompressed":
                idx_status = "不需索引"
                idx_brush = ready_brush
            elif p.cache_key:
                info = self._cache_mgr.get_info(p.cache_key)
                if info.exists:
                    idx_status = "已就緒"
                    idx_size_txt = format_bytes(info.index_size)
                    idx_brush = ready_brush
                else:
                    idx_status = "未建立"
                    idx_brush = warn_brush

            bhash_txt = self._bhash_status_text(p)
            if bhash_txt:
                idx_status = f"{idx_status} ｜ {bhash_txt}"

            vals = [
                p.name,
                p.fs_type.upper(),
                format_bytes(p.partition_size_bytes) if p.partition_size_bytes else "-",
                used_txt,
                p.label or "-",
                comp_txt,
                idx_status,
                idx_size_txt,
            ]
            for col, text in enumerate(vals):
                it = QTableWidgetItem(text)
                if not p.browsable:
                    it.setForeground(muted_brush)
                    it.setToolTip(p.disabled_reason)
                elif col == 6 and idx_brush is not None:
                    it.setForeground(idx_brush)
                if col == 6 and bhash_txt:
                    tip = self._bhash_tooltip(p)
                    it.setToolTip(f"{it.toolTip()}\n{tip}".strip() if it.toolTip() else tip)
                if col in (2, 3, 5, 7):
                    it.setTextAlignment(int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter))
                self._tbl_parts.setItem(row, col, it)

        self._update_cache_label()
        self._update_part_buttons()

    @staticmethod
    def _bhash_status_text(p: PartitionInfo) -> str:
        """完整 Partclone 磁區的差異基準狀態（差異磁區／不適用者回傳空字串）。"""
        if getattr(p, "is_diff", False) or not getattr(p, "can_build_bhash", False):
            return ""
        return "差異基準 ✓" if getattr(p, "embedded_bhash_path", None) is not None else "未建差異基準"

    @staticmethod
    def _bhash_tooltip(p: PartitionInfo) -> str:
        path = getattr(p, "embedded_bhash_path", None)
        if path is not None:
            return f"差異基準：{Path(path).name}（可作為 SeekZilla Live USB 差異備份基準）"
        return "尚未建立 .rzbhash：可按「補建差異基準 (.rzbhash)」為此完整備份補建"

    def _refresh_partitions_keep_selection(self) -> None:
        rows = self._tbl_parts.selectionModel().selectedRows() if self._tbl_parts.selectionModel() else []
        prev = rows[0].row() if rows else -1
        self._populate_partitions_table()
        if 0 <= prev < self._tbl_parts.rowCount():
            self._tbl_parts.selectRow(prev)
        self._update_part_buttons()

    def _selected_partition(self) -> Optional[PartitionInfo]:
        if self._current_image is None:
            return None
        rows = self._tbl_parts.selectionModel().selectedRows()
        if not rows:
            return None
        r = rows[0].row()
        if 0 <= r < len(self._current_image.partitions):
            return self._current_image.partitions[r]
        return None

    def _is_bhash_busy(self) -> bool:
        w = getattr(self, "_bhash_worker", None)
        return w is not None and w.isRunning()

    def _bhash_button_enabled(self) -> bool:
        img = self._current_image
        if img is None or img.is_diff:
            return False
        if self._open_worker is not None and self._open_worker.isRunning():
            return False
        if self._is_bhash_busy():
            return False
        return any(p.can_build_bhash for p in img.partitions)

    def _update_part_buttons(self) -> None:
        if hasattr(self, "_btn_build_bhash"):
            self._btn_build_bhash.setEnabled(self._bhash_button_enabled())
        p = self._selected_partition()
        busy = (self._open_worker is not None and self._open_worker.isRunning()) or self._is_bhash_busy()
        can_browse = p is not None and p.browsable and not busy
        has_idx = bool(p and p.cache_key and self._cache_mgr.get_info(p.cache_key).exists)

        self._btn_open_part.setEnabled(can_browse)
        is_plain_gz = bool(
            can_browse
            and p.compression == "gz"
            and p.embedded_seekidx_path is None
        )
        can_del_embedded_gz = bool(
            p is not None
            and p.embedded_gzidx_path is not None
            and os.access(os.fspath(p.image_dir), os.W_OK)
        )
        self._btn_build_idx.setEnabled(is_plain_gz and p.embedded_gzidx_path is None)
        self._btn_del_idx.setEnabled((has_idx or can_del_embedded_gz) and not busy)
        self._btn_close_part.setEnabled(self._current_session is not None and not busy)

    def _update_cache_label(self) -> None:
        total = self._cache_mgr.total_cache_bytes()
        self._lbl_cache_usage.setText(f"索引快取總計：{format_bytes(total)}")

    # --- 索引建立、刪除與開啟磁區 ---

    def _resolve_index_build_target(self, p: PartitionInfo) -> tuple[Path, bool]:
        """決定建立索引的儲存位置：映像同目錄可寫時優先寫入同目錄 Info-gzidx-*.gztool.idx，否則存快取目錄。"""
        if os.access(os.fspath(p.image_dir), os.W_OK):
            return p.image_dir / f"Info-gzidx-{p.name}.gztool.idx", True
        if not p.cache_key:
            raise RuntimeError("無法計算此磁區的索引快取鍵")
        return self._cache_mgr.get_info(p.cache_key).index_path, False

    def _confirm_and_build_index(self, p: PartitionInfo, *, force_confirm: bool) -> bool:
        if not p.cache_key and p.embedded_seekidx_path is None:
            return False
        target_path, in_image_dir = self._resolve_index_build_target(p)
        est_sec, est_idx = estimate_index_build(p.compressed_bytes, p.used_bytes)
        loc_desc = (
            f"映像同目錄 <code>{target_path.name}</code>（自動偵測、換電腦也免重掃，絕不改動原始備份分片）"
            if in_image_dir
            else "本機快取 <code>~/.cache/rescuezilla-browser/</code>（因映像目錄目前為唯讀權限，無法直接寫入同目錄）"
        )
        if force_confirm or p.requires_preindex:
            reply = QMessageBox.question(
                self,
                f"確認建立索引 — {p.name}",
                f"磁區 <b>{p.name}</b>（{p.fs_type.upper()}，壓縮大小 {format_bytes(p.compressed_bytes)}，"
                f"共 {p.split_count} 片）尚未建立隨機存取索引。<br><br>"
                f"• 預估耗時（依 ~214 MB/s 推估）：<b>{format_duration(est_sec)}</b><br>"
                f"• 預估索引檔案大小：約 <b>{format_bytes(est_idx)}</b><br>"
                f"• 儲存位置：{loc_desc}<br>"
                f"• 過程可隨時取消，建立一次後未來開啟即可秒開。<br><br>"
                "確定要現在建立索引嗎？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return False

        worker = BuildIndexWorker(
            p,
            self._cache_mgr,
            target_index_path=target_path,
            save_to_cache_meta=not in_image_dir,
            parent=self,
        )
        dlg = IndexBuildDialog(worker, f"{p.image_name} / {p.name}", self)
        worker.start()
        dlg.exec()
        worker.wait()

        if dlg.result_obj is not None:
            if in_image_dir:
                p.embedded_gzidx_path = target_path
                p.requires_preindex = False
            self._populate_partitions_table()
            saved_where = target_path.name if in_image_dir else "~/.cache/rescuezilla-browser/"
            self.statusBar().showMessage(
                f"{p.name} 索引完成（存於 {saved_where}，{format_bytes(dlg.result_obj.index_size)}），"
                f"耗時 {dlg.result_obj.elapsed_sec:.2f} 秒"
                f"（{dlg.result_obj.avg_speed_bps / 1e6:.1f} MB/s）",
                8000,
            )
            return True
        if dlg.error_msg:
            QMessageBox.critical(self, "建立索引失敗", dlg.error_msg)
        else:
            self.statusBar().showMessage(f"已取消 {p.name} 的索引建立", 4000)
        return False

    def _on_build_index_clicked(self) -> None:
        p = self._selected_partition()
        if p is None or not p.browsable:
            return
        self._confirm_and_build_index(p, force_confirm=True)

    def _on_delete_index_clicked(self) -> None:
        p = self._selected_partition()
        if p is None:
            return

        # 優先處理同目錄自帶 GZ 索引（若目錄可寫），否則刪除本機快取索引
        if p.embedded_gzidx_path is not None and os.access(os.fspath(p.image_dir), os.W_OK):
            idx_p = p.embedded_gzidx_path
            sz = idx_p.stat().st_size if idx_p.is_file() else 0
            reply = QMessageBox.question(
                self,
                "刪除同目錄索引檔",
                f"確定要刪除映像目錄內的索引檔 {idx_p.name}（{format_bytes(sz)}）嗎？\n"
                "只會刪除索引檔，絕不會動到任何原始備份分片。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                if self._current_session and self._current_session.partition_key == self._session_mgr.key_for(p):
                    self._on_close_current_session()
                try:
                    idx_p.unlink(missing_ok=True)
                    p.embedded_gzidx_path = None
                except OSError as exc:
                    QMessageBox.critical(self, "刪除索引失敗", str(exc))
                    return
                self._populate_partitions_table()
                self.statusBar().showMessage(f"已刪除 {idx_p.name}", 4000)
            return

        if not p.cache_key:
            return
        info = self._cache_mgr.get_info(p.cache_key)
        if not info.exists:
            return
        reply = QMessageBox.question(
            self,
            "刪除索引快取",
            f"確定要刪除 {p.name} 的索引檔（{format_bytes(info.index_size)}）嗎？\n"
            "這不會影響原始映像檔，下次開啟時重新建立即可。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            if self._current_session and self._current_session.partition.cache_key == p.cache_key:
                self._on_close_current_session()
            self._cache_mgr.delete_index(p.cache_key)
            self._populate_partitions_table()
            self.statusBar().showMessage(f"已刪除 {p.name} 的索引快取", 4000)

    # --- 補建差異基準（.rzbhash） ---

    @staticmethod
    def _bhash_out_size(p: PartitionInfo) -> int:
        """精確 .rzbhash 輸出大小（優先依 Partclone totalblock/block_size，否則依 device_size 估算）。"""
        h = p.header
        if h is not None and h.block_size > 0:
            try:
                return exact_bhash_size(h.block_size, h.totalblock)
            except Exception:
                pass
        return estimate_bhash_size(p.partition_size_bytes)

    @classmethod
    def _bhash_plan_html(cls, parts: list[PartitionInfo]) -> str:
        scan = sum(p.compressed_bytes for p in parts)
        out = sum(cls._bhash_out_size(p) for p in parts)
        names = "、".join(f"{p.name}（{p.fs_type.upper()}）" for p in parts)
        return (
            f"分區：{names}<br>"
            f"• 將循序掃描壓縮資料：<b>{format_bytes(scan)}</b>（{scan:,} bytes）<br>"
            f"• 將寫出 .rzbhash：<b>{format_bytes(out)}</b>（{out:,} bytes），存於映像資料夾<br>"
            "• 來源備份分片僅以 <b>O_RDONLY</b> 唯讀開啟，絕不寫入或修改；可隨時取消且不留半成品檔案。"
        )

    @staticmethod
    def _find_mount_point(path: Path) -> Path:
        p = Path(os.path.abspath(os.fspath(path)))
        while not os.path.ismount(os.fspath(p)) and p.parent != p:
            p = p.parent
        return p

    @classmethod
    def _bhash_readonly_help(cls, image_dir: Path, exc: BaseException) -> str:
        mnt = cls._find_mount_point(image_dir)
        return (
            f"無法在映像資料夾寫入 .rzbhash：\n{image_dir}\n\n{exc}\n\n"
            "如何改為可寫入：\n"
            f"• 若以唯讀方式掛載：sudo mount -o remount,rw {mnt}\n"
            "• 或於 Dolphin 側欄先「安全卸載」該備份碟，再重新點選掛載；\n"
            "• NTFS 備份碟若因 Windows「快速啟動／休眠」被強制唯讀，請於 Windows 完整關機後再掛載；\n"
            "• 若為權限不足，請確認目前使用者對該資料夾擁有寫入權限。\n\n"
            "（本程式不會自動變更掛載狀態，也不會修改任何備份分片。）"
        )

    def _ask_bhash_choice(self, title: str, text: str, options: list[tuple[str, str, str]], default_key: str) -> str:
        """顯示選擇對話框；options 為 (key, 按鈕文字, role)，回傳被按下的 key（關閉視窗視為 "cancel"）。"""
        roles = {
            "accept": QMessageBox.ButtonRole.AcceptRole,
            "action": QMessageBox.ButtonRole.ActionRole,
            "reject": QMessageBox.ButtonRole.RejectRole,
        }
        msg = QMessageBox(self)
        msg.setIcon(QMessageBox.Icon.Question)
        msg.setWindowTitle(title)
        msg.setTextFormat(Qt.TextFormat.RichText)
        msg.setText(text)
        buttons = {}
        for key, label, role in options:
            buttons[key] = msg.addButton(label, roles[role])
        if default_key in buttons:
            msg.setDefaultButton(buttons[default_key])
        msg.exec()
        clicked = msg.clickedButton()
        msg.deleteLater()
        for key, btn in buttons.items():
            if clicked is btn:
                return key
        return "cancel"

    def _plan_bhash_targets(self, img: RescuezillaImage) -> Optional[list[PartitionInfo]]:
        """依規格詢問使用者並回傳要建立 .rzbhash 的分區（None 表示取消）。"""
        eligible = [p for p in img.partitions if p.can_build_bhash]
        if not eligible:
            QMessageBox.information(self, "沒有可建立差異基準的分區", "此映像沒有 gz / zst / uncomp 的 Partclone 完整分區。")
            return None
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            checks = [(p, inspect_existing_bhash(p)) for p in eligible]
        finally:
            QApplication.restoreOverrideCursor()
        missing: list[PartitionInfo] = []
        for p, (ok, _why) in checks:
            if ok:
                p.embedded_bhash_path = p.image_dir / f"Info-bhash-{p.name}.rzbhash"
            else:
                p.embedded_bhash_path = None  # 缺少或毀損：視為未建立，可直接重建
                missing.append(p)
        self._refresh_partitions_keep_selection()
        sel = self._selected_partition()
        current = sel if sel is not None and any(sel is p for p in eligible) else None
        invalid_note = "".join(
            f"<br>• {p.name}：{why}" for p, (ok, why) in checks if not ok and why != "尚未建立"
        )
        if invalid_note:
            invalid_note = "<br><br>以下既有檔案驗證失敗，將視為缺少並可重建：" + invalid_note

        if not missing:
            text = (
                f"此映像所有 {len(eligible)} 個 Partclone 分區皆已具備有效的 .rzbhash，"
                "已可直接作為 SeekZilla Live USB 差異備份基準。"
            )
            options = []
            if current is not None:
                text += "<br><br><b>重新建立目前分區：</b><br>" + self._bhash_plan_html([current])
                options.append(("rebuild", "重新建立目前分區", "action"))
            options.append(("close", "關閉", "reject"))
            key = self._ask_bhash_choice("差異基準已就緒", text, options, "close")
            return [current] if key == "rebuild" and current is not None else None

        if len(missing) >= 2:
            text = (
                f"此映像有 <b>{len(missing)}</b> 個分區缺少有效的 .rzbhash 差異基準。<br><br>"
                f"<b>補建整顆映像（建議）：</b><br>{self._bhash_plan_html(missing)}"
            )
            options = [("all", f"補建整顆映像（全部缺少的 {len(missing)} 個分區）", "accept")]
            if current is not None:
                text += f"<br><br><b>僅補建目前選取分區：</b><br>{self._bhash_plan_html([current])}"
                options.append(("current", f"僅補建目前選取分區（{current.name}）", "action"))
            options.append(("cancel", "取消", "reject"))
            key = self._ask_bhash_choice("補建差異基準 (.rzbhash)", text + invalid_note, options, "all")
            if key == "all":
                return missing
            if key == "current" and current is not None:
                return [current]
            return None

        only = missing[0]
        text = f"分區 <b>{only.name}</b> 缺少有效的 .rzbhash 差異基準。<br><br>{self._bhash_plan_html([only])}"
        options = [("all", f"補建 {only.name}", "accept")]
        if current is not None and current is not only:
            text += f"<br><br><b>重新建立目前選取分區：</b><br>{self._bhash_plan_html([current])}"
            options.append(("current", f"僅重新建立目前選取分區（{current.name}）", "action"))
        options.append(("cancel", "取消", "reject"))
        key = self._ask_bhash_choice("補建差異基準 (.rzbhash)", text + invalid_note, options, "all")
        if key == "all":
            return [only]
        if key == "current" and current is not None:
            return [current]
        return None

    def _on_build_bhash_clicked(self, _checked: bool = False) -> None:
        img = self._current_image
        if img is None or img.is_diff or not self._bhash_button_enabled():
            return
        try:
            check_image_dir_writable(img.path)
        except OSError as exc:  # PermissionError / FileNotFoundError
            QMessageBox.warning(self, "映像資料夾為唯讀，無法建立差異基準", self._bhash_readonly_help(img.path, exc))
            return
        targets = self._plan_bhash_targets(img)
        if not targets:
            return
        self._run_bhash_build(targets)

    def _apply_bhash_result(self, r: BhashBuildResult) -> None:
        for img in self._images or ([self._current_image] if self._current_image else []):
            for p in img.partitions:
                if p.name == r.part_name and Path(p.image_dir) == Path(r.output_path).parent and not p.is_diff:
                    p.embedded_bhash_path = Path(r.output_path)

    def _on_bhash_part_finished(self, r: BhashBuildResult) -> None:
        self._apply_bhash_result(r)
        self._refresh_partitions_keep_selection()

    def _run_bhash_build(self, targets: list[PartitionInfo]) -> None:
        worker = BuildBhashWorker(targets, parent=self)
        worker.partFinished.connect(self._on_bhash_part_finished)
        dlg = BhashBuildDialog(worker, self)
        self._bhash_worker = worker
        self._update_part_buttons()
        worker.start()
        try:
            dlg.exec()
        finally:
            worker.wait()
            QApplication.processEvents()  # 送達仍在佇列中的 partFinished
            for r in worker.snapshot_results():
                self._apply_bhash_result(r)
            self._bhash_worker = None
        rep = dlg.report
        err = dlg.error_msg
        self._disconnect_worker_signals(worker)
        worker.deleteLater()
        dlg.deleteLater()
        self._refresh_partitions_keep_selection()
        if err:
            self.statusBar().showMessage(f"差異基準建立失敗：{err}", 10000)
        elif rep is not None:
            state = "已取消" if rep.cancelled else "完成"
            self.statusBar().showMessage(
                f"差異基準建立{state}：成功 {rep.ok_count} / {len(rep.targets)} 個分區"
                + (f"，失敗 {len(rep.errors)}" if rep.errors else ""),
                10000,
            )

    def _on_open_partition(self) -> None:
        p = self._selected_partition()
        if p is None:
            return
        if not p.browsable:
            QMessageBox.information(self, "無法瀏覽此磁區", p.disabled_reason)
            return
        if self._open_worker is not None and self._open_worker.isRunning():
            return

        index_path: Optional[Path] = None
        if p.embedded_seekidx_path is not None:
            # 映像自帶 Info-seekidx-<part>.rzidx：直接秒開，無需建快取索引
            index_path = None
        elif p.embedded_gzidx_path is not None:
            # 映像自帶事後補建的 Info-gzidx-<part>.gztool.idx：直接秒開
            index_path = p.embedded_gzidx_path
        elif p.compression == "gz" and p.cache_key:
            info = self._cache_mgr.get_info(p.cache_key)
            if info.exists:
                index_path = info.index_path
            elif not p.requires_preindex:
                # 小磁區（<= 1.5 GiB）：數秒內自動建立索引
                ok = self._confirm_and_build_index(p, force_confirm=False)
                if not ok:
                    return
                index_path = (
                    p.embedded_gzidx_path
                    or self._cache_mgr.get_info(p.cache_key).index_path
                )
            else:
                # 大磁區未建索引：讓使用者自由選擇「建完整索引」或「不建索引直接嘗試開啟」
                est_sec, est_idx = estimate_index_build(p.compressed_bytes, p.used_bytes)
                msg = QMessageBox(self)
                msg.setIcon(QMessageBox.Icon.Question)
                msg.setWindowTitle(f"開啟大磁區 — {p.name}")
                msg.setText(
                    f"磁區 <b>{p.name}</b>（{p.fs_type.upper()}，壓縮 {format_bytes(p.compressed_bytes)}，"
                    f"共 {p.split_count} 片）尚未建立隨機存取索引。<br><br>"
                    f"• <b>建立完整索引（推薦）</b>：預估約 <b>{format_duration(est_sec)}</b>，"
                    f"索引約 <b>{format_bytes(est_idx)}</b>，建立一次後未來開啟與復原皆秒開。<br>"
                    f"• <b>不建索引直接開啟</b>：按需從頭解壓到目錄表位置（若目錄表靠前僅需數秒；"
                    f"若目錄表位於壓縮檔中後段則仍需等待數分鐘，且關閉後不會保留進度）。"
                )
                btn_build = msg.addButton("建立完整索引並開啟（推薦）", QMessageBox.ButtonRole.AcceptRole)
                btn_direct = msg.addButton("不建索引，直接嘗試開啟", QMessageBox.ButtonRole.ActionRole)
                btn_cancel = msg.addButton("取消", QMessageBox.ButtonRole.RejectRole)
                msg.setDefaultButton(btn_build)
                msg.exec()
                clicked = msg.clickedButton()
                if clicked is btn_cancel or clicked is None:
                    return
                if clicked is btn_build:
                    ok = self._confirm_and_build_index(p, force_confirm=False)
                    if not ok:
                        return
                    index_path = (
                        p.embedded_gzidx_path
                        or self._cache_mgr.get_info(p.cache_key).index_path
                    )
                elif clicked is btn_direct:
                    index_path = None

        # 開啟／切換磁區前：取消並「等待」所有容量預估 worker 結束，避免其讀取即將變動的 session
        self._cancel_selection_calc(wait_all=True)
        self._btn_open_part.setEnabled(False)
        mode_note = (
            "（無索引按需讀取中，請稍候...）"
            if (p.compression == "gz" and index_path is None and p.embedded_seekidx_path is None)
            else ""
        )
        self._lbl_active_part.setText(f"正在開啟 {p.name} ({p.fs_type.upper()})...{mode_note}")
        self.statusBar().showMessage(f"正在開啟 {p.name} ({p.fs_type.upper()}) 唯讀檔案系統...{mode_note}")

        w = OpenPartitionWorker(self._session_mgr, p, index_path, self)
        w.finishedOk.connect(self._on_partition_opened)
        w.failed.connect(self._on_partition_open_failed)
        self._open_worker = w
        w.start()

    def _on_partition_opened(self, sess: PartitionSession) -> None:
        self._plan_cache.invalidate()
        self._current_session = sess
        self._fs_model.set_filesystem(sess.fs)
        lbl = f"（卷標：{sess.fs.volume_label}）" if sess.fs.volume_label else ""
        idx_tag = "" if (sess.stream is None or sess.stream.has_index) else " [無索引模式]"
        part = sess.partition
        diff_tag = ""
        if getattr(part, "is_diff", False):
            diff_tag = f" [差異 → 基準：{part.diff_base_name or '未知'}]"
        self._lbl_active_part.setText(
            f"已開啟：<b>{part.image_name} / {part.name}</b> "
            f"[{part.fs_type.upper()}]{lbl}{diff_tag}{idx_tag} — 開啟耗時 {sess.open_seconds:.2f} 秒"
        )
        self._btn_check_all.setEnabled(True)
        self._btn_uncheck_all.setEnabled(True)
        self._update_part_buttons()
        self.statusBar().showMessage(
            f"已開啟 {sess.partition.name}（耗時 {sess.open_seconds:.3f} 秒）", 5000
        )

    def _on_partition_open_failed(self, msg: str) -> None:
        self._update_part_buttons()
        self.statusBar().showMessage(f"開啟失敗：{msg}")
        QMessageBox.critical(self, "開啟磁區失敗", msg)

    def _on_close_current_session(self) -> None:
        # 必須在 close_partition() 之前等待所有 worker 結束：絕不讓任何 QThread 讀取已關閉的 session
        self._cancel_selection_calc(wait_all=True)
        self._plan_cache.invalidate()
        self._fs_model.clear()
        if self._current_session is not None:
            part = self._current_session.partition
            self._current_session = None
            self._session_mgr.close_partition(part)
        self._lbl_active_part.setText("尚未開啟磁區 — 請於左側選擇可瀏覽磁區並點選「開啟瀏覽」")
        self._lbl_selection.setText("已勾選：0 個檔案（0 B）")
        self._btn_check_all.setEnabled(False)
        self._btn_uncheck_all.setEnabled(False)
        self._btn_recover.setEnabled(False)
        self._update_part_buttons()

    # --- 非同步已勾選容量計算 ---

    def _on_path_mode_changed(self, _index: int) -> None:
        # 路徑模式影響每個項目的 dest_rel_path，既有計畫必須失效並重新預估
        self._plan_cache.invalidate()
        if self._current_session is not None and self._fs_model.has_any_selection():
            self._sel_debounce.start()

    def _current_plan_key(self) -> Optional[PlanCacheKey]:
        if self._current_session is None:
            return None
        return self._plan_cache.make_key(
            self._current_session.fs,
            self._combo_path_mode.currentData(),
            self._fs_model.build_selection_spec(),
        )

    def _on_tree_selection_changed(self) -> None:
        self._plan_cache.invalidate()
        has_sel = self._fs_model.has_any_selection()
        self._btn_recover.setEnabled(has_sel and self._current_session is not None)
        if not has_sel:
            self._cancel_selection_calc()
            self._lbl_selection.setText("已勾選：0 個檔案（0 B）")
            return
        self._sel_debounce.start()

    def _cancel_selection_calc(self, wait_all: bool = False) -> None:
        """取消目前的容量預估 worker。

        wait_all=False（一般勾選變更）：取消並斷開目前 worker 的所有訊號，若仍在執行則移入
            self._retiring_workers（保留參照、finished 後 deleteLater），完全不阻塞 UI。
        wait_all=True（關閉 session／開啟或切換磁區／關閉主視窗前）：取消目前及所有退役中的 worker，
            並無上限 wait() 每一個，確保之後的 close_partition()/close_all() 絕不與任何 QThread 並行讀取。
        """
        self._sel_debounce.stop()
        w = self._sel_calc_worker
        self._sel_calc_worker = None
        self._sel_calc_key = None
        if w is not None:
            w.cancel()
            self._disconnect_worker_signals(w)  # 退役 worker 的後續訊號絕不再觸及 UI
            if w.isRunning() and not wait_all:
                self._retire_worker(w)
            else:
                if w.isRunning():
                    w.wait()
                w.deleteLater()
        if wait_all:
            self._wait_retiring_workers()
        self._btn_cancel_calc.setVisible(False)

    def _wait_retiring_workers(self) -> None:
        """取消並無上限 wait() 所有退役中的容量預估 worker（之後絕無任何 worker 仍讀取 session）。"""
        retiring = list(self._retiring_workers)
        self._retiring_workers.clear()
        for rw in retiring:
            cancel = getattr(rw, "cancel", None)
            if cancel is not None:
                cancel()
            rw.wait()
            rw.deleteLater()

    def _on_cancel_calc_clicked(self, _checked: bool = False) -> None:
        had_worker = self._sel_calc_worker is not None
        self._cancel_selection_calc()
        if had_worker:
            # worker 訊號已斷開，不會再收到 cancelled：直接於此更新狀態文字
            self._lbl_selection.setText("已停止容量預估（仍可直接開始復原）")

    @staticmethod
    def _disconnect_worker_signals(w: QThread) -> None:
        """斷開 worker 所有對外訊號（逐一 signal.disconnect()，同時釋放 PyQt 的 lambda 代理物件）。"""
        for name in ("progress", "finishedOk", "cancelled", "failed", "finished"):
            sig = getattr(w, name, None)
            if sig is None:
                continue
            try:
                sig.disconnect()
            except (TypeError, RuntimeError):
                pass  # 此訊號沒有任何連線

    def _retire_worker(self, w: QThread) -> None:
        self._retiring_workers.append(w)
        w.finished.connect(lambda rw=w: self._on_retired_worker_finished(rw))
        if w.isFinished():
            # 於 disconnect() 與重新連接 finished 之間已結束：立即回收（處理函式具冪等性）
            self._on_retired_worker_finished(w)

    def _on_retired_worker_finished(self, w: QThread) -> None:
        try:
            self._retiring_workers.remove(w)
        except ValueError:
            return  # 已由 wait_all 路徑或先前呼叫回收
        w.deleteLater()

    def _on_sel_calc_thread_finished(self, w: QThread) -> None:
        if w is self._sel_calc_worker:
            self._sel_calc_worker = None
            self._sel_calc_key = None
            w.deleteLater()

    def _is_stale_sel_calc_signal(self, worker: Optional[QThread] = None) -> bool:
        """訊號來源不是目前作用中的容量預估 worker（例如已取消的舊 worker 晚到的訊號）即視為過期。"""
        src = worker if worker is not None else self.sender()
        return src is not None and src is not self._sel_calc_worker

    def _start_selection_calc(self) -> None:
        self._cancel_selection_calc()
        if self._current_session is None or not self._fs_model.has_any_selection():
            return
        key = self._current_plan_key()
        if key is None:
            return
        self._lbl_selection.setText("正在計算已勾選項目容量...")
        self._btn_cancel_calc.setVisible(True)

        w = SelectionScanWorker(self._current_session.fs, key.spec, key.path_mode, self)
        # 每個連線都明確綁定來源 worker，供過期訊號防護比對（不依賴 lambda 代理下的 sender()）
        w.progress.connect(lambda cnt, bts, cur, src=w: self._on_sel_calc_progress(cnt, bts, cur, worker=src))
        w.finishedOk.connect(lambda plan, k=key, src=w: self._on_sel_calc_done(plan, k, worker=src))
        w.cancelled.connect(lambda src=w: self._on_sel_calc_cancelled(worker=src))
        w.failed.connect(lambda e, src=w: self._on_sel_calc_failed(e, worker=src))
        w.finished.connect(lambda src=w: self._on_sel_calc_thread_finished(src))
        self._sel_calc_worker = w
        self._sel_calc_key = key
        w.start()

    def _on_sel_calc_progress(
        self, cnt: int, bts: int, _cur: str = "", *, worker: Optional[QThread] = None
    ) -> None:
        if self._is_stale_sel_calc_signal(worker):
            return
        self._lbl_selection.setText(f"計算中：已掃描 {cnt:,} 個檔案（{format_bytes(bts)}）...")

    def _on_sel_calc_failed(self, err: str, *, worker: Optional[QThread] = None) -> None:
        if self._is_stale_sel_calc_signal(worker):
            return
        self._btn_cancel_calc.setVisible(False)
        self._lbl_selection.setText(f"計算失敗：{err}")

    def _on_sel_calc_done(
        self,
        plan: RecoveryPlan,
        key: Optional[PlanCacheKey] = None,
        *,
        worker: Optional[QThread] = None,
    ) -> None:
        if self._is_stale_sel_calc_signal(worker):
            return
        if key is not None and not self._plan_cache.store(key, plan):
            # 勾選／路徑模式／磁區已於計算期間變更：丟棄過期結果
            return
        self._btn_cancel_calc.setVisible(False)
        self._lbl_selection.setText(self._format_plan_selection_html(plan))

    @staticmethod
    def _format_plan_selection_html(plan: RecoveryPlan) -> str:
        """已勾選項目摘要（背景預估完成與「開始復原」接手／重掃完成時共用同一格式）。"""
        extra = f"、{plan.total_symlinks} 連結" if plan.total_symlinks else ""
        skip_note = f"（將安全略過 {len(plan.skipped_specials)} 個特殊項目）" if plan.skipped_specials else ""
        return (
            f"已勾選：{plan.total_files:,} 個檔案、{plan.total_dirs:,} 個資料夾{extra}，"
            f"共 <b>{format_bytes(plan.total_bytes)}</b>{skip_note}"
        )

    def _on_sel_calc_cancelled(self, *, worker: Optional[QThread] = None) -> None:
        if self._is_stale_sel_calc_signal(worker):
            return
        self._btn_cancel_calc.setVisible(False)
        self._lbl_selection.setText("已停止容量預估（仍可直接開始復原）")

    # --- 執行復原 ---

    def _on_start_recovery(self) -> None:
        if self._current_session is None or not self._fs_model.has_any_selection():
            return
        dest_txt = self._edit_dest.text().strip()
        if not dest_txt:
            QMessageBox.warning(self, "未指定目的資料夾", "請先選擇本機復原目的資料夾。")
            return
        dest_dir = Path(dest_txt)

        # 嚴格檢查目的資料夾不可位於來源映像目錄內
        forbidden = [img.path for img in self._images]
        src_root = Path(self._edit_source.text().strip())
        if src_root.exists():
            forbidden.append(src_root)
        try:
            validate_destination_dir(dest_dir, forbidden)
        except ValueError as exc:
            QMessageBox.critical(self, "危險路徑已阻擋", str(exc))
            return

        self._save_settings()

        path_mode: PathMode = self._combo_path_mode.currentData()
        conflict_policy: ConflictPolicy = self._combo_conflict.currentData()
        sort_phys = self._chk_sort_physical.isChecked()
        verify_hash = self._chk_verify_hash.isChecked()
        plan_key = self._current_plan_key()
        if plan_key is None:
            return

        def _run(plan: RecoveryPlan) -> None:
            self._run_recovery_with_plan(
                plan,
                dest_dir,
                forbidden=forbidden,
                path_mode=path_mode,
                conflict_policy=conflict_policy,
                sort_phys=sort_phys,
                verify_hash=verify_hash,
            )

        # (1) 背景容量預估已完成且勾選／路徑模式／磁區皆未變更：直接重用計畫，免除第二次完整掃描
        cached_plan = self._plan_cache.lookup(plan_key)
        if cached_plan is not None:
            # 復原會讀取同一來源檔案系統：先等待所有（含退役中）容量預估 worker 結束，避免並行讀取
            self._cancel_selection_calc(wait_all=True)
            self.statusBar().showMessage("沿用已完成的容量預估結果，直接開始復原", 4000)
            _run(cached_plan)
            return

        # (2) 背景預估仍在進行且 key 完全相同：直接接手（不取消、不重啟），否則取消並重新掃描
        bg_worker = self._sel_calc_worker
        adopted = False
        if bg_worker is not None and self._sel_calc_key == plan_key:
            adopted = True
            self._sel_debounce.stop()
            scan_worker = bg_worker
            self._sel_calc_worker = None
            self._sel_calc_key = None
            self._btn_cancel_calc.setVisible(False)
            self._disconnect_worker_signals(scan_worker)  # 舊的背景預估 slot 絕不再觸發
        else:
            self._cancel_selection_calc(wait_all=True)
            scan_worker = SelectionScanWorker(self._current_session.fs, plan_key.spec, path_mode, self)

        # (3) 雙重檢查閂鎖：worker 一律「先寫快照、再 emit」，故於連接訊號前後各讀一次快照，
        #     即可涵蓋「完成訊號已發射（甚至仍在事件佇列）」與「於檢查與連接之間完成」兩種競態
        snapshot = getattr(scan_worker, "snapshot_state", None) if adopted else None
        state = snapshot() if snapshot is not None else None
        plan_holder: list[Optional[RecoveryPlan]] = [None]
        err_holder: list[str] = [""]
        dialog_shown = False

        if state is not None and state[0]:
            _done, plan_holder[0], _cancelled, res_err, _prog = state
            err_holder[0] = res_err or ""
        else:
            scan_dlg = QMessageBox(self)
            scan_dlg.setWindowTitle("掃描復原清單")
            last_prog = state[4] if state is not None else None
            if adopted and last_prog is not None:
                p_cnt, p_bts, p_cur = last_prog
                scan_dlg.setText(
                    f"正在接手進行中的掃描：{p_cnt:,} 個檔案（{format_bytes(p_bts)}）\n{elide_path(p_cur, 480)}"
                )
            elif adopted:
                scan_dlg.setText("正在接手進行中的掃描...")
            else:
                scan_dlg.setText("正在掃描所有勾選項目並計算所需磁碟空間...")
            btn_abort = scan_dlg.addButton("取消", QMessageBox.ButtonRole.RejectRole)

            scan_worker.progress.connect(
                lambda cnt, bts, cur: scan_dlg.setText(
                    f"正在掃描：{cnt:,} 個檔案（{format_bytes(bts)}）\n{elide_path(cur, 480)}"
                )
            )

            def _scan_ok(plan: RecoveryPlan) -> None:
                plan_holder[0] = plan
                scan_dlg.accept()

            def _scan_err(e: str) -> None:
                err_holder[0] = e
                scan_dlg.reject()

            scan_worker.finishedOk.connect(_scan_ok)
            scan_worker.cancelled.connect(scan_dlg.reject)
            scan_worker.failed.connect(_scan_err)
            btn_abort.clicked.connect(scan_worker.cancel)

            recheck = snapshot() if snapshot is not None else None
            if recheck is not None and recheck[0]:
                # 於第一次檢查與連接訊號之間完成：完成訊號可能已錯過，直接採用快照結果
                self._disconnect_worker_signals(scan_worker)
                _done, plan_holder[0], _cancelled, res_err, _prog = recheck
                err_holder[0] = res_err or ""
            else:
                if not adopted:
                    scan_worker.start()
                dialog_shown = True
                scan_dlg.exec()
                if plan_holder[0] is None:
                    scan_worker.cancel()  # 含 Esc／視窗 X 關閉
            scan_dlg.deleteLater()

        scan_worker.wait()
        self._disconnect_worker_signals(scan_worker)
        scan_worker.deleteLater()
        # 復原會讀取同一來源檔案系統：確保沒有任何退役中的預估 worker 仍在讀取，才可啟動 RecoveryWorker
        self._wait_retiring_workers()

        if err_holder[0]:
            if adopted:
                self._lbl_selection.setText(f"計算失敗：{err_holder[0]}")
            QMessageBox.critical(self, "掃描失敗", err_holder[0])
            return
        plan = plan_holder[0]
        if plan is None:
            if adopted:
                self._lbl_selection.setText("已停止容量預估（仍可直接開始復原）")
            return
        # 掃描期間勾選不可能變更（模態對話框／同步流程），保存供下次「開始復原」重用
        self._plan_cache.store(plan_key, plan)
        self._lbl_selection.setText(self._format_plan_selection_html(plan))
        if not dialog_shown:
            self.statusBar().showMessage("沿用剛完成的容量預估結果，直接開始復原", 4000)
        _run(plan)

    def _run_recovery_with_plan(
        self,
        plan: RecoveryPlan,
        dest_dir: Path,
        *,
        forbidden: list[Path],
        path_mode: PathMode,
        conflict_policy: ConflictPolicy,
        sort_phys: bool,
        verify_hash: bool,
    ) -> None:
        if self._current_session is None:
            return
        if plan.total_files == 0 and plan.total_dirs == 0 and plan.total_symlinks == 0:
            QMessageBox.information(self, "無可復原項目", "所選項目中沒有一般檔案、資料夾或可復原的符號連結。")
            return

        enough, free_bytes = check_free_space(dest_dir, plan.total_bytes)
        if not enough:
            reply = QMessageBox.warning(
                self,
                "目的磁碟空間不足",
                f"復原共需約 <b>{format_bytes(plan.total_bytes)}</b>，"
                f"但目的磁碟僅剩 <b>{format_bytes(free_bytes)}</b>！<br><br>"
                "建議先清理空間或改選其他磁碟。仍要強制繼續嗎？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        rec_worker = RecoveryWorker(
            self._current_session.fs,
            plan,
            dest_dir,
            forbidden_source_dirs=forbidden,
            path_mode=path_mode,
            conflict_policy=conflict_policy,
            sort_by_physical_offset=sort_phys,
            verify_hash=verify_hash,
            parent=self,
        )
        # 進度對話框於完成時原地切換為摘要（不另開模態視窗、不搶焦點），由使用者按「關閉」結束
        prog_dlg = RecoveryProgressDialog(rec_worker, self)
        rec_worker.start()
        prog_dlg.exec()
        rec_worker.wait()

        # 取出結果後即排程釋放 worker 與對話框（parent=self，否則會隨每次復原累積於主視窗之下）
        error_msg = prog_dlg.error_msg
        rep = prog_dlg.report
        rec_worker.deleteLater()
        prog_dlg.deleteLater()

        if error_msg:
            self.statusBar().showMessage(f"復原發生嚴重錯誤：{error_msg}", 10000)
            return
        if rep is not None:
            state = "已取消" if rep.cancelled else "完成"
            self.statusBar().showMessage(
                f"復原{state}：成功 {rep.files_ok:,} 個檔案（{format_bytes(rep.bytes_written)}），"
                f"略過 {rep.skipped_existing + rep.skipped_special:,}，失敗 {rep.failed:,}",
                10000,
            )

    def closeEvent(self, event) -> None:
        self._timeline_buttons.clear()  # 關閉後不再捲動時間軸
        self._save_settings()
        # 先取消並等待所有背景 worker（容量預估、掃描、開啟磁區）結束，再安全關閉所有 session
        self._cancel_selection_calc(wait_all=True)
        if self._bhash_worker is not None and self._bhash_worker.isRunning():
            self._bhash_worker.cancel()
        for w in (self._scan_worker, self._open_worker, self._bhash_worker):
            if w is not None and w.isRunning():
                self._disconnect_worker_signals(w)
                w.wait()
        self._session_mgr.close_all()
        for dev_path, mnt_path, as_root in reversed(self._mounted_by_app):
            try:
                cmd = ["umount", mnt_path] if as_root else ["udisksctl", "unmount", "-b", dev_path]
                res = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
                if res.returncode != 0:
                    logging.warning(
                        "卸載唯讀掛載點失敗 (%s, rc=%s): %s",
                        dev_path,
                        res.returncode,
                        (res.stderr or res.stdout or "").strip(),
                    )
            except Exception as exc:
                logging.warning("卸載唯讀掛載點異常 (%s): %s", dev_path, exc)
        self._mounted_by_app.clear()
        super().closeEvent(event)
