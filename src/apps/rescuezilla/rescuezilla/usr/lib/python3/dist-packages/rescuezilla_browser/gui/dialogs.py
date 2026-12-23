"""對話框元件：索引建立進度對話框、復原執行進度（完成後原地顯示摘要）與結果摘要對話框。"""

from __future__ import annotations

import html

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFontMetrics
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..constants import format_bytes, format_duration
from ..recovery import (
    PHASE_DIR_META,
    PHASE_MKDIR,
    PHASE_SORT,
    PHASE_SYNCFS,
    RecoveryProgress,
    RecoveryReport,
)
from ..bhash_builder import BhashBuildProgress, BhashBuildResult
from ..stream import IndexBuildResult, IndexProgress
from .workers import BhashBatchReport, BuildBhashWorker, BuildIndexWorker, RecoveryWorker

_RECORD_STATUS_LABELS = {
    "skipped_exists": "略過（已存在）",
    "skipped_special": "略過（特殊項目）",
    "error": "失敗",
    "warning": "警告",
}


def elide_path(path: str, width: int) -> str:
    """將過長路徑縮成一行（省略中間，保留開頭與檔名），避免沒有斷點的長檔名被視窗邊緣切掉。"""
    return QFontMetrics(QApplication.font()).elidedText(path, Qt.TextElideMode.ElideMiddle, width)


def build_recovery_summary_html(report: RecoveryReport) -> str:
    """產生復原結果摘要（RichText），供進度對話框原地摘要與 RecoverySummaryDialog 共用。

    路徑（dest_dir / log_path）一律經 html.escape()，避免含 <、&、" 等字元的資料夾名稱破壞或注入 RichText。
    """
    if report.cancelled:
        status_line = (
            "檔案複製已完成，但已於落盤同步階段取消（拔除磁碟前建議先安全退出）"
            if report.cancelled_in_syncfs
            else "復原已中途取消（暫存檔已安全清除）"
        )
    else:
        status_line = "復原作業已完成"
    summary = (
        f"<b>{status_line}</b><br>"
        f"目的目錄：{html.escape(str(report.dest_dir))}<br>"
        f"成功複製：<b>{report.files_ok}</b> 個檔案"
        + (f"、<b>{report.symlinks_ok}</b> 個符號連結" if report.symlinks_ok else "")
        + f"（共 {format_bytes(report.bytes_written)}，耗時 {format_duration(report.elapsed_sec)}，"
        f"平均 {report.avg_speed_bps / 1e6:.2f} MB/s）<br>"
        f"略過已存在：{report.skipped_existing}  |  略過特殊項目（Junction/裝置檔等）：{report.skipped_special}  |  "
        f"失敗：<b>{report.failed}</b>"
    )
    if report.log_path:
        summary += f"<br>完整日誌已儲存至：<code>{html.escape(str(report.log_path))}</code>"
    return summary


def build_recovery_detail_text(report: RecoveryReport) -> str:
    """產生略過／失敗／警告項目明細純文字。"""
    non_ok = [r for r in report.records if r.status != "ok"]
    if not non_ok:
        return "所有已勾選項目皆成功復原，沒有略過或失敗項目。"
    lines = []
    for r in non_ok:
        tag = _RECORD_STATUS_LABELS.get(r.status, r.status)
        lines.append(f"[{tag}] /{r.rel_path}\n  說明：{r.message}")
    return "\n".join(lines)


def describe_recovery_phase(p: RecoveryProgress) -> str:
    """將復原進度轉為使用者可讀的階段描述。"""
    if p.paused:
        return "已暫停"
    if p.phase == PHASE_MKDIR:
        return f"正在建立目錄結構（{p.phase_done:,} / {p.phase_total:,}）"
    if p.phase == PHASE_SORT:
        return f"正在依實體位移排序復原順序（{p.phase_done:,} / {p.phase_total:,}）"
    if p.phase == PHASE_DIR_META:
        return f"正在還原資料夾時間與權限（{p.phase_done:,} / {p.phase_total:,}）"
    if p.phase == PHASE_SYNCFS:
        return "正在將資料同步寫入目的磁碟（syncfs）..."
    if p.verifying:
        return "正在進行落盤 SHA-256 校驗..."
    return "正在復原檔案..."


class IndexBuildDialog(QDialog):
    """顯示 rapidgzip 平行索引建立進度、速率、ETA 並支援隨時取消。"""

    def __init__(self, worker: BuildIndexWorker, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"建立索引 — {title}")
        self.setMinimumWidth(520)
        self.setModal(True)
        self._worker = worker
        self.result_obj: IndexBuildResult | None = None
        self.error_msg: str = ""
        self.was_cancelled: bool = False

        layout = QVBoxLayout(self)
        self._lbl_title = QLabel(f"正在平行掃描並建立 GZTOOL 隨機存取索引：{title}")
        self._lbl_title.setWordWrap(True)
        layout.addWidget(self._lbl_title)

        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setValue(0)
        layout.addWidget(self._bar)

        self._lbl_stats = QLabel("準備中...")
        layout.addWidget(self._lbl_stats)

        self._lbl_note = QLabel("提示：建立完成後會自動儲存至 ~/.cache/rescuezilla-browser/，下次開啟即可秒開。")
        self._lbl_note.setWordWrap(True)
        layout.addWidget(self._lbl_note)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._btn_cancel = QPushButton("取消")
        self._btn_cancel.clicked.connect(self._on_cancel)
        btn_row.addWidget(self._btn_cancel)
        layout.addLayout(btn_row)

        worker.progress.connect(self._on_progress)
        worker.finishedOk.connect(self._on_finished)
        worker.cancelled.connect(self._on_cancelled)
        worker.failed.connect(self._on_failed)

    def _on_progress(self, p: IndexProgress) -> None:
        self._bar.setValue(int(p.fraction * 1000))
        speed_mb = p.speed_bps / 1e6
        eta_str = format_duration(p.eta_sec) if p.eta_sec >= 0 else "估算中..."
        self._lbl_stats.setText(
            f"進度：{p.fraction * 100:.1f}%  |  "
            f"已讀壓縮：{format_bytes(p.compressed_read)} / {format_bytes(p.compressed_total)}  |  "
            f"速率：{speed_mb:.1f} MB/s  |  預估剩餘：{eta_str}"
        )

    def _on_cancel(self) -> None:
        self._btn_cancel.setEnabled(False)
        self._btn_cancel.setText("正在中止並清理暫存...")
        self._worker.cancel()

    def _on_finished(self, res: IndexBuildResult) -> None:
        self.result_obj = res
        self.accept()

    def _on_cancelled(self) -> None:
        self.was_cancelled = True
        self.reject()

    def _on_failed(self, msg: str) -> None:
        self.error_msg = msg
        self.reject()

    def closeEvent(self, event) -> None:
        if self._worker.isRunning():
            self._on_cancel()
            event.ignore()
            return
        super().closeEvent(event)


class RecoveryProgressDialog(QDialog):
    """復原進度（位元組／檔案數／速率／ETA／暫停／繼續／取消）對話框。

    完成（或失敗）時於同一視窗原地切換為結果摘要：不另開新的模態對話框、不呼叫
    raise_()／activateWindow() 搶焦點；若視窗目前非作用中，只以 QApplication.alert(self, 0)
    溫和提示（工作列閃爍），由使用者自行切回查看。
    """

    def __init__(self, worker: RecoveryWorker, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("選擇性復原進度")
        self.setMinimumWidth(620)
        self.setModal(True)
        self._worker = worker
        self.report: RecoveryReport | None = None
        self.error_msg: str = ""
        self._finished = False
        self._cancel_requested = False

        layout = QVBoxLayout(self)

        self._lbl_status = QLabel("正在準備復原...")
        layout.addWidget(self._lbl_status)

        self._bar_bytes = QProgressBar()
        self._bar_bytes.setRange(0, 1000)
        self._bar_bytes.setFormat("容量進度：%p%")
        layout.addWidget(self._bar_bytes)

        self._bar_files = QProgressBar()
        self._bar_files.setRange(0, 1000)
        self._bar_files.setFormat("檔案數進度：%p%")
        layout.addWidget(self._bar_files)

        self._lbl_current = QLabel("目前檔案：-")
        self._lbl_current.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._lbl_current)

        self._lbl_metrics = QLabel("速率：-  |  預估剩餘：-")
        layout.addWidget(self._lbl_metrics)

        # 完成後原地顯示的摘要區（預設隱藏）
        self._summary_box = QWidget(self)
        summary_layout = QVBoxLayout(self._summary_box)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        self._lbl_summary = QLabel()
        self._lbl_summary.setTextFormat(Qt.TextFormat.RichText)
        self._lbl_summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._lbl_summary.setWordWrap(True)
        summary_layout.addWidget(self._lbl_summary)
        self._txt_detail = QPlainTextEdit()
        self._txt_detail.setReadOnly(True)
        summary_layout.addWidget(self._txt_detail, stretch=1)
        self._summary_box.setVisible(False)
        layout.addWidget(self._summary_box, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._btn_pause = QPushButton("暫停")
        self._btn_pause.clicked.connect(self._on_toggle_pause)
        self._btn_cancel = QPushButton("取消復原")
        self._btn_cancel.clicked.connect(self._on_cancel)
        self._btn_close = QPushButton("關閉")
        self._btn_close.clicked.connect(self.accept)
        self._btn_close.setVisible(False)
        btn_row.addWidget(self._btn_pause)
        btn_row.addWidget(self._btn_cancel)
        btn_row.addWidget(self._btn_close)
        layout.addLayout(btn_row)

        worker.progress.connect(self._on_progress)
        worker.finishedOk.connect(self._on_finished)
        worker.failed.connect(self._on_failed)

    @property
    def is_showing_summary(self) -> bool:
        return self._finished

    def _on_progress(self, p: RecoveryProgress) -> None:
        if self._finished:
            # 完成後仍可能有排隊中的進度訊號，忽略以免覆蓋摘要
            return
        b_frac = (p.bytes_done / p.bytes_total) if p.bytes_total > 0 else (1.0 if p.files_done >= p.files_total else 0.0)
        f_frac = (p.files_done / p.files_total) if p.files_total > 0 else 1.0
        self._bar_bytes.setValue(min(1000, int(b_frac * 1000)))
        self._bar_files.setValue(min(1000, int(f_frac * 1000)))

        state = describe_recovery_phase(p)
        if self._cancel_requested:
            state = f"正在安全中止（{state}）"
        self._lbl_status.setText(
            f"{state}（{p.files_done} / {p.files_total} 檔，{format_bytes(p.bytes_done)} / {format_bytes(p.bytes_total)}）"
        )
        self._lbl_current.setText(elide_path(f"目前檔案：{p.current_file or '-'}", self.minimumWidth() - 40))
        self._lbl_current.setToolTip(p.current_file or "")
        eta_str = format_duration(p.eta_sec) if p.eta_sec >= 0 else "估算中..."
        self._lbl_metrics.setText(
            f"平均速率：{p.speed_bps / 1e6:.2f} MB/s  |  已耗時：{format_duration(p.elapsed_sec)}  |  預估剩餘：{eta_str}"
        )

    def _on_toggle_pause(self) -> None:
        if self._worker.is_paused:
            self._worker.set_paused(False)
            self._btn_pause.setText("暫停")
        else:
            self._worker.set_paused(True)
            self._btn_pause.setText("繼續")

    def _on_cancel(self) -> None:
        if self._finished or self._cancel_requested:
            return
        reply = QMessageBox.question(
            self,
            "確認取消復原",
            "確定要取消復原嗎？正在複製中的暫存檔會自動清除，不會殘留半成品檔案。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes and not self._finished:
            self._cancel_requested = True
            self._btn_cancel.setEnabled(False)
            self._btn_pause.setEnabled(False)
            self._btn_cancel.setText("正在安全中止...")
            self._worker.cancel()

    def _switch_to_summary(self, *, title: str, status: str, html: str, detail: str) -> None:
        """原地切換為摘要模式（不搶焦點、不開新視窗）。"""
        self._finished = True
        self.setWindowTitle(title)
        self._lbl_status.setText(status)
        self._lbl_current.setVisible(False)
        self._btn_pause.setVisible(False)
        self._btn_cancel.setVisible(False)
        self._lbl_summary.setText(html)
        self._txt_detail.setPlainText(detail)
        self._summary_box.setVisible(True)
        self._btn_close.setVisible(True)
        self._btn_close.setDefault(True)
        self.setMinimumSize(680, 440)
        self.resize(max(self.width(), 680), max(self.height(), 440))
        if not self.isActiveWindow():
            # 僅工作列／視窗標題溫和提示，絕不 raise_() 或 activateWindow()
            QApplication.alert(self, 0)

    def _on_finished(self, report: RecoveryReport) -> None:
        self.report = report
        if not report.cancelled and report.failed == 0:
            self._bar_bytes.setValue(1000)
            self._bar_files.setValue(1000)
        if report.cancelled_in_syncfs:
            title = "復原結果摘要（未等待落盤完成）"
            status = "檔案複製已完成（已取消等待落盤同步）"
        elif report.cancelled:
            title = "復原已取消（部分完成）"
            status = "復原已取消（部分完成）"
        else:
            title = "復原結果摘要"
            status = "復原完成（含失敗項目，請檢視下方明細）" if report.failed else "復原完成"
        self._lbl_metrics.setText(
            f"平均速率：{report.avg_speed_bps / 1e6:.2f} MB/s  |  總耗時：{format_duration(report.elapsed_sec)}"
        )
        self._switch_to_summary(
            title=title,
            status=status,
            html=build_recovery_summary_html(report),
            detail=build_recovery_detail_text(report),
        )

    def _on_failed(self, msg: str) -> None:
        self.error_msg = msg
        self._switch_to_summary(
            title="復原發生嚴重錯誤",
            status="復原發生嚴重錯誤，已中止",
            html="<b>復原發生嚴重錯誤，作業已中止。</b><br>詳細錯誤如下：",
            detail=msg,
        )

    def reject(self) -> None:
        # Esc 鍵或視窗關閉：未切換至摘要前絕不關閉對話框（執行中詢問取消；
        # 執行緒剛結束但 queued finishedOk 訊號尚未送達的窄時間窗內亦略過，避免遺失摘要）
        if not self._finished:
            if self._worker.isRunning():
                self._on_cancel()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if not self._finished:
            if self._worker.isRunning():
                self._on_cancel()
            event.ignore()
            return
        super().closeEvent(event)


def build_bhash_summary_html(report: BhashBatchReport) -> str:
    """補建 `.rzbhash` 結果摘要（RichText；路徑一律 html.escape）。"""
    total = len(report.targets)
    if report.cancelled:
        head = f"已取消：{report.ok_count} / {total} 個分區已完成（已完成者保留，進行中分區未寫出任何檔案）"
    elif report.errors:
        head = f"部分完成：成功 {report.ok_count} 個、失敗 {len(report.errors)} 個分區"
    else:
        head = f"完成：{report.ok_count} 個分區的差異基準（.rzbhash）已建立"
    lines = [f"<b>{html.escape(head)}</b>"]
    lines.append(
        f"總耗時：{format_duration(report.elapsed_sec)}　｜　寫出 .rzbhash 共 {format_bytes(report.total_bytes_written)}"
    )
    for r in report.results:
        lines.append(
            f"✓ {html.escape(r.part_name)}（{html.escape(r.fs_name or '-')}）：<code>{html.escape(r.output_path.name)}</code> "
            f"{format_bytes(r.file_size)}，掃描 {format_bytes(r.compressed_bytes)}，"
            f"{format_duration(r.elapsed_sec)}（{r.avg_speed_bps / 1e6:.1f} MB/s）"
        )
    for name, msg in report.errors:
        lines.append(f"✗ {html.escape(name)}：{html.escape(msg)}")
    if report.cancelled and report.cancelled_part:
        lines.append(f"⏹ {html.escape(report.cancelled_part)}：已取消（未寫出任何暫存或半成品檔案）")
    if report.results:
        lines.append("來源備份分片全程僅以 O_RDONLY 唯讀開啟，未被修改；這些分區現在可作為 SeekZilla Live USB 差異備份基準。")
    return "<br>".join(lines)


class BhashBuildDialog(QDialog):
    """補建差異基準（.rzbhash）進度：目前分區、進度條、壓縮讀取量、速率、ETA 與「取消」。

    完成／取消／失敗時於同一視窗原地切換為摘要（不另開模態視窗、不呼叫 raise_()／
    activateWindow()）；視窗非作用中時僅以 QApplication.alert(self, 0) 溫和提示。
    """

    def __init__(self, worker: BuildBhashWorker, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("補建差異基準（.rzbhash）")
        self.setMinimumWidth(620)
        self.setModal(True)
        self._worker = worker
        self.report: BhashBatchReport | None = None
        self.error_msg: str = ""
        self._finished = False
        self._cancel_requested = False
        self._fs_by_name = {p.name: (p.fs_type or "").upper() for p in worker.targets}
        self._done_lines: list[str] = []

        layout = QVBoxLayout(self)
        self._lbl_part = QLabel(self._part_caption(1, len(worker.targets), worker.targets[0].name if worker.targets else "-"))
        layout.addWidget(self._lbl_part)

        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setValue(0)
        layout.addWidget(self._bar)

        self._lbl_stats = QLabel("準備中...")
        self._lbl_stats.setWordWrap(True)
        layout.addWidget(self._lbl_stats)

        self._lbl_note = QLabel("來源備份分片僅以 O_RDONLY 唯讀開啟、絕不修改；取消時不會留下任何暫存或半成品檔案。")
        self._lbl_note.setWordWrap(True)
        layout.addWidget(self._lbl_note)

        self._txt_done = QPlainTextEdit()
        self._txt_done.setReadOnly(True)
        self._txt_done.setMaximumHeight(90)
        self._txt_done.setVisible(len(worker.targets) > 1)
        layout.addWidget(self._txt_done)

        self._summary_box = QWidget(self)
        summary_layout = QVBoxLayout(self._summary_box)
        summary_layout.setContentsMargins(0, 0, 0, 0)
        self._lbl_summary = QLabel()
        self._lbl_summary.setTextFormat(Qt.TextFormat.RichText)
        self._lbl_summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._lbl_summary.setWordWrap(True)
        summary_layout.addWidget(self._lbl_summary)
        self._summary_box.setVisible(False)
        layout.addWidget(self._summary_box, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._btn_cancel = QPushButton("取消")
        self._btn_cancel.clicked.connect(self._on_cancel)
        self._btn_close = QPushButton("關閉")
        self._btn_close.clicked.connect(self.accept)
        self._btn_close.setVisible(False)
        btn_row.addWidget(self._btn_cancel)
        btn_row.addWidget(self._btn_close)
        layout.addLayout(btn_row)

        worker.progress.connect(self._on_progress)
        worker.partFinished.connect(self._on_part_finished)
        worker.finishedOk.connect(self._on_finished)
        worker.cancelled.connect(self._on_cancelled)
        worker.failed.connect(self._on_failed)

    @property
    def is_showing_summary(self) -> bool:
        return self._finished

    def _part_caption(self, idx: int, total: int, name: str) -> str:
        fs = self._fs_by_name.get(name, "")
        fs_txt = f" ({fs})" if fs else ""
        return f"[{idx}/{total}] {name}{fs_txt}"

    def _on_progress(self, p: BhashBuildProgress) -> None:
        if self._finished:
            return
        self._lbl_part.setText(self._part_caption(p.part_index, p.part_total, p.part_name))
        self._bar.setValue(min(1000, int(p.fraction * 1000)))
        eta_str = format_duration(p.eta_sec) if p.eta_sec >= 0 else "估算中..."
        state = "正在安全中止..." if self._cancel_requested else f"{p.fraction * 100:.1f}%"
        self._lbl_stats.setText(
            f"{state}  |  已讀壓縮：{format_bytes(p.compressed_read)} / {format_bytes(p.compressed_total)}  |  "
            f"速率：{p.speed_bps / 1e6:.1f} MB/s  |  預估剩餘：{eta_str}"
        )

    def _on_part_finished(self, r: BhashBuildResult) -> None:
        self._done_lines.append(f"✓ {r.part_name}：{r.output_path.name}（{format_bytes(r.file_size)}，{format_duration(r.elapsed_sec)}）")
        self._txt_done.setPlainText("\n".join(self._done_lines))

    def _on_cancel(self) -> None:
        if self._finished or self._cancel_requested:
            return
        self._cancel_requested = True
        self._btn_cancel.setEnabled(False)
        self._btn_cancel.setText("正在中止並清理...")
        self._worker.cancel()

    def _switch_to_summary(self, *, title: str, status: str, html_text: str) -> None:
        """原地切換為摘要模式（不搶焦點、不開新視窗）。"""
        self._finished = True
        self.setWindowTitle(title)
        self._lbl_part.setText(status)
        self._lbl_note.setVisible(False)
        self._txt_done.setVisible(False)
        self._btn_cancel.setVisible(False)
        self._lbl_summary.setText(html_text)
        self._summary_box.setVisible(True)
        self._btn_close.setVisible(True)
        self._btn_close.setDefault(True)
        if not self.isActiveWindow():
            QApplication.alert(self, 0)

    def _on_finished(self, report: BhashBatchReport) -> None:
        self.report = report
        if not report.errors:
            self._bar.setValue(1000)
        self._lbl_stats.setText(f"總耗時：{format_duration(report.elapsed_sec)}")
        status = "差異基準建立完成" if not report.errors else "差異基準建立完成（含失敗分區）"
        self._switch_to_summary(title="差異基準建立結果", status=status, html_text=build_bhash_summary_html(report))

    def _on_cancelled(self, report: BhashBatchReport) -> None:
        self.report = report
        self._lbl_stats.setText(f"總耗時：{format_duration(report.elapsed_sec)}")
        self._switch_to_summary(
            title="差異基準建立已取消（部分完成）" if report.results else "差異基準建立已取消",
            status="已取消",
            html_text=build_bhash_summary_html(report),
        )

    def _on_failed(self, msg: str) -> None:
        self.error_msg = msg
        self.report = self._worker.report
        self._switch_to_summary(
            title="差異基準建立失敗",
            status="發生錯誤，作業已中止",
            html_text=f"<b>差異基準建立失敗，作業已中止。</b><br>{html.escape(msg).replace(chr(10), '<br>')}",
        )

    def reject(self) -> None:
        if not self._finished:
            if self._worker.isRunning():
                self._on_cancel()
            return
        super().reject()

    def closeEvent(self, event) -> None:
        if not self._finished:
            if self._worker.isRunning():
                self._on_cancel()
            event.ignore()
            return
        super().closeEvent(event)


class RecoverySummaryDialog(QDialog):
    """復原結束後的詳細摘要與略過／失敗項目檢視對話框。

    主視窗已改為在 RecoveryProgressDialog 內原地顯示摘要；本類別保留匯出以維持向下相容。
    """

    def __init__(self, report: RecoveryReport, parent=None) -> None:
        super().__init__(parent)
        if report.cancelled_in_syncfs:
            title = "復原結果摘要（未等待落盤完成）"
        elif report.cancelled:
            title = "復原已取消（部分完成）"
        else:
            title = "復原結果摘要"
        self.setWindowTitle(title)
        self.setMinimumSize(680, 440)

        layout = QVBoxLayout(self)

        lbl = QLabel(build_recovery_summary_html(report))
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        detail.setPlainText(build_recovery_detail_text(report))
        layout.addWidget(detail, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_ok = QPushButton("關閉")
        btn_ok.clicked.connect(self.accept)
        btn_row.addWidget(btn_ok)
        layout.addLayout(btn_row)
