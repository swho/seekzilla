"""懶載入三態勾選檔案樹 Model（QAbstractItemModel）。

核心語意（規格 5.4）：
- 展開目錄才懶載入該層子項目（不預先掃描整顆磁區）。
- 勾選未展開目錄不強制立即展開；日後展開時子項目自動繼承 Checked。
- 取消任一子項目時，祖先節點自動轉為 PartiallyChecked。
- 檔案可單獨勾選；受限權限、symlink、Windows junction、Btrfs subvolume 皆清楚標示。
- 提供 build_selection_spec() 產生精確且無重疊的已勾選項目清單。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from PyQt6.QtCore import QAbstractItemModel, QModelIndex, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QIcon
from PyQt6.QtWidgets import QApplication, QStyle

from ..constants import format_bytes
from ..fs.base import EntryKind, FsNode, VirtualFilesystem
from ..recovery import SelectionSpec


class TreeItem:
    """檔案樹節點狀態。"""

    __slots__ = ("fs_node", "parent", "row", "children", "loaded", "check_state", "load_error")

    def __init__(
        self,
        fs_node: FsNode,
        parent: Optional["TreeItem"] = None,
        row: int = 0,
        check_state: Qt.CheckState = Qt.CheckState.Unchecked,
    ) -> None:
        self.fs_node = fs_node
        self.parent = parent
        self.row = row
        self.children: list[TreeItem] = []
        self.loaded: bool = not fs_node.is_browsable_dir
        self.check_state: Qt.CheckState = check_state
        self.load_error: str = ""


class LazyCheckableFsModel(QAbstractItemModel):
    """結合懶載入與精確三態勾選語意的唯讀檔案系統樹狀 Model。"""

    selectionChanged = pyqtSignal()
    dirLoadError = pyqtSignal(str, str)  # (rel_path, error_msg)

    COL_NAME = 0
    COL_SIZE = 1
    COL_MTIME = 2
    COL_TYPE = 3
    HEADERS = ("名稱", "大小", "修改時間", "類型與狀態")

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._fs: Optional[VirtualFilesystem] = None
        self._root: Optional[TreeItem] = None

    def set_filesystem(self, fs: Optional[VirtualFilesystem]) -> None:
        self.beginResetModel()
        self._fs = fs
        if fs is None:
            self._root = None
        else:
            root_fs_node = fs.root_node()
            self._root = TreeItem(root_fs_node, parent=None, row=0)
            self._load_children_sync(self._root)
        self.endResetModel()
        self.selectionChanged.emit()

    def clear(self) -> None:
        self.set_filesystem(None)

    def _item_from_index(self, index: QModelIndex) -> Optional[TreeItem]:
        if not index.isValid():
            return self._root
        return index.internalPointer()

    def _index_for_item(self, item: TreeItem, column: int = 0) -> QModelIndex:
        if item is self._root or item.parent is None:
            return QModelIndex()
        return self.createIndex(item.row, column, item)

    def _load_children_sync(self, item: TreeItem) -> list[TreeItem]:
        if item.loaded or self._fs is None or not item.fs_node.is_browsable_dir:
            item.loaded = True
            return item.children
        try:
            fs_children = self._fs.list_dir(item.fs_node)
            # 若父節點已勾選，新載入的子節點自動繼承 Checked；否則 Unchecked
            inherit_state = (
                Qt.CheckState.Checked
                if item.check_state == Qt.CheckState.Checked
                else Qt.CheckState.Unchecked
            )
            item.children = [
                TreeItem(child_fs, parent=item, row=i, check_state=inherit_state)
                for i, child_fs in enumerate(fs_children)
            ]
            item.load_error = ""
        except Exception as exc:
            item.children = []
            item.load_error = str(exc)
            self.dirLoadError.emit(item.fs_node.rel_path or "/", str(exc))
        item.loaded = True
        return item.children

    # --- QAbstractItemModel 基本介面 ---

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(self.HEADERS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if 0 <= section < len(self.HEADERS):
                return self.HEADERS[section]
        return None

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if self._root is None or row < 0 or column < 0 or column >= len(self.HEADERS):
            return QModelIndex()
        parent_item = self._item_from_index(parent)
        if parent_item is None or not parent_item.loaded:
            return QModelIndex()
        if row >= len(parent_item.children):
            return QModelIndex()
        return self.createIndex(row, column, parent_item.children[row])

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid() or self._root is None:
            return QModelIndex()
        item: TreeItem = index.internalPointer()
        if item is None or item.parent is None or item.parent is self._root:
            return QModelIndex()
        return self.createIndex(item.parent.row, 0, item.parent)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if self._root is None or parent.column() > 0:
            return 0
        parent_item = self._item_from_index(parent)
        if parent_item is None or not parent_item.loaded:
            return 0
        return len(parent_item.children)

    def hasChildren(self, parent: QModelIndex = QModelIndex()) -> bool:
        if self._root is None:
            return False
        parent_item = self._item_from_index(parent)
        if parent_item is None:
            return False
        if not parent_item.fs_node.is_browsable_dir:
            return False
        if not parent_item.loaded:
            return True  # 允許使用者展開後才觸發 fetchMore
        return len(parent_item.children) > 0

    def canFetchMore(self, parent: QModelIndex) -> bool:
        if self._root is None or self._fs is None:
            return False
        item = self._item_from_index(parent)
        return item is not None and item.fs_node.is_browsable_dir and not item.loaded

    def fetchMore(self, parent: QModelIndex) -> None:
        if not self.canFetchMore(parent):
            return
        item = self._item_from_index(parent)
        if item is None or self._fs is None:
            return

        # 先在 Model 結構外讀取資料，再透過 beginInsertRows 通知 View
        try:
            fs_children = self._fs.list_dir(item.fs_node)
            item.load_error = ""
        except Exception as exc:
            item.loaded = True
            item.load_error = str(exc)
            self.dirLoadError.emit(item.fs_node.rel_path or "/", str(exc))
            return

        inherit_state = (
            Qt.CheckState.Checked
            if item.check_state == Qt.CheckState.Checked
            else Qt.CheckState.Unchecked
        )
        if fs_children:
            self.beginInsertRows(parent, 0, len(fs_children) - 1)
            item.children = [
                TreeItem(child_fs, parent=item, row=i, check_state=inherit_state)
                for i, child_fs in enumerate(fs_children)
            ]
            item.loaded = True
            self.endInsertRows()
        else:
            item.children = []
            item.loaded = True
            # 讓 Qt 重繪展開箭頭（空目錄隱藏箭頭）
            self.dataChanged.emit(parent, parent)

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == self.COL_NAME:
            base |= Qt.ItemFlag.ItemIsUserCheckable
        return base

    def _type_label(self, node: FsNode) -> str:
        if node.kind == EntryKind.DIR:
            if node.is_subvolume:
                return f"Btrfs 子卷 ({node.note})" if node.note else "Btrfs 子卷"
            return "資料夾"
        if node.kind == EntryKind.FILE:
            if node.note:
                return f"檔案（{node.note}）"
            return "檔案"
        if node.kind == EntryKind.SYMLINK:
            return node.note or "符號連結"
        if node.kind == EntryKind.JUNCTION:
            return node.note or "Windows Junction（不跟隨）"
        return node.note or "特殊檔案"

    def _icon_for_node(self, node: FsNode) -> Optional[QIcon]:
        app = QApplication.instance()
        if app is None:
            return None
        style = app.style()
        if style is None:
            return None
        if node.kind == EntryKind.DIR:
            return style.standardIcon(QStyle.StandardPixmap.SP_DirIcon)
        if node.kind in (EntryKind.SYMLINK, EntryKind.JUNCTION):
            return style.standardIcon(QStyle.StandardPixmap.SP_DirLinkIcon)
        if node.kind == EntryKind.SPECIAL:
            return style.standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
        return style.standardIcon(QStyle.StandardPixmap.SP_FileIcon)

    def _display_name(self, node: FsNode) -> str:
        prefix = ""
        if node.is_subvolume:
            prefix += "📦 "
        if node.restricted:
            prefix += "🔒 "
        if node.kind == EntryKind.SYMLINK:
            prefix += "🔗 "
        elif node.kind == EntryKind.JUNCTION:
            prefix += "↪ "
        elif node.kind == EntryKind.SPECIAL:
            prefix += "⚠ "
        return f"{prefix}{node.name}"

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        item: TreeItem = index.internalPointer()
        node = item.fs_node
        col = index.column()

        if role == Qt.ItemDataRole.CheckStateRole and col == self.COL_NAME:
            return item.check_state

        if role == Qt.ItemDataRole.DecorationRole and col == self.COL_NAME:
            return self._icon_for_node(node)

        if role == Qt.ItemDataRole.DisplayRole:
            if col == self.COL_NAME:
                return self._display_name(node)
            if col == self.COL_SIZE:
                if node.kind == EntryKind.FILE:
                    return format_bytes(node.size)
                return ""
            if col == self.COL_MTIME:
                if node.mtime is not None:
                    try:
                        return datetime.fromtimestamp(node.mtime).strftime("%Y-%m-%d %H:%M:%S")
                    except (OSError, OverflowError, ValueError):
                        return ""
                return ""
            if col == self.COL_TYPE:
                return self._type_label(node)

        if role == Qt.ItemDataRole.TextAlignmentRole and col == self.COL_SIZE:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [f"路徑：/{node.rel_path}", f"類型：{self._type_label(node)}"]
            if node.kind == EntryKind.FILE:
                parts.append(f"大小：{format_bytes(node.size)} ({node.size:,} bytes)")
            if node.mode is not None:
                parts.append(f"權限：0o{node.mode:03o}")
            if node.link_target:
                parts.append(f"連結目標：{node.link_target}（復原時絕不跟隨）")
            if node.note:
                parts.append(f"備註：{node.note}")
            if item.load_error:
                parts.append(f"載入錯誤：{item.load_error}")
            return "\n".join(parts)

        if role == Qt.ItemDataRole.ForegroundRole:
            if node.kind in (EntryKind.JUNCTION, EntryKind.SPECIAL):
                return QColor("#d99b26")
            if node.kind == EntryKind.SYMLINK:
                return QColor("#4ea8de")

        return None

    # --- 精確三態勾選邏輯 ---

    def _propagate_down(self, item: TreeItem, state: Qt.CheckState) -> None:
        """向下傳播至所有『已載入』子孫；絕不強制展開未載入的資料夾。"""
        item.check_state = state
        if not item.loaded or not item.children:
            return
        for child in item.children:
            self._propagate_down(child, state)
        top_left = self.createIndex(0, self.COL_NAME, item.children[0])
        bottom_right = self.createIndex(len(item.children) - 1, self.COL_NAME, item.children[-1])
        self.dataChanged.emit(top_left, bottom_right, [Qt.ItemDataRole.CheckStateRole])

    def _recompute_ancestors(self, item: TreeItem) -> None:
        parent = item.parent
        while parent is not None and parent is not self._root:
            checked_cnt = 0
            unchecked_cnt = 0
            partial_cnt = 0
            for ch in parent.children:
                if ch.check_state == Qt.CheckState.Checked:
                    checked_cnt += 1
                elif ch.check_state == Qt.CheckState.Unchecked:
                    unchecked_cnt += 1
                else:
                    partial_cnt += 1

            total = len(parent.children)
            if total == 0:
                new_state = Qt.CheckState.Unchecked
            elif partial_cnt > 0 or (checked_cnt > 0 and unchecked_cnt > 0):
                new_state = Qt.CheckState.PartiallyChecked
            elif checked_cnt == total:
                new_state = Qt.CheckState.Checked
            else:
                new_state = Qt.CheckState.Unchecked

            if parent.check_state == new_state:
                break
            parent.check_state = new_state
            p_idx = self._index_for_item(parent, self.COL_NAME)
            self.dataChanged.emit(p_idx, p_idx, [Qt.ItemDataRole.CheckStateRole])
            parent = parent.parent

    def setData(
        self,
        index: QModelIndex,
        value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if not index.isValid() or role != Qt.ItemDataRole.CheckStateRole or index.column() != self.COL_NAME:
            return False
        item: TreeItem = index.internalPointer()
        target_state = (
            Qt.CheckState(value)
            if not isinstance(value, Qt.CheckState)
            else value
        )
        # 使用者點擊半選節點時統一轉為 Checked 或 Unchecked
        if target_state == Qt.CheckState.PartiallyChecked:
            target_state = Qt.CheckState.Checked

        if item.check_state == target_state:
            return True

        self._propagate_down(item, target_state)
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
        self._recompute_ancestors(item)
        self.selectionChanged.emit()
        return True

    def check_all_top_level(self, checked: bool) -> None:
        if self._root is None or not self._root.children:
            return
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for child in self._root.children:
            self._propagate_down(child, state)
        top_left = self.createIndex(0, self.COL_NAME, self._root.children[0])
        bottom_right = self.createIndex(
            len(self._root.children) - 1, self.COL_NAME, self._root.children[-1]
        )
        self.dataChanged.emit(top_left, bottom_right, [Qt.ItemDataRole.CheckStateRole])
        self.selectionChanged.emit()

    def build_selection_spec(self) -> SelectionSpec:
        """收集精確、無重疊的已勾選項目清單（未展開且勾選的目錄會整個納入）。"""
        if self._root is None:
            return SelectionSpec(selected_nodes=())

        selected: list[FsNode] = []

        def _collect(item: TreeItem) -> None:
            for ch in item.children:
                if ch.check_state == Qt.CheckState.Checked:
                    selected.append(ch.fs_node)
                elif ch.check_state == Qt.CheckState.PartiallyChecked:
                    _collect(ch)

        _collect(self._root)
        return SelectionSpec(selected_nodes=tuple(selected))

    def has_any_selection(self) -> bool:
        if self._root is None:
            return False
        return any(ch.check_state != Qt.CheckState.Unchecked for ch in self._root.children)
