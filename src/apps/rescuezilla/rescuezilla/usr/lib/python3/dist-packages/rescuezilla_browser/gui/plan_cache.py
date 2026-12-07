"""已計算 RecoveryPlan 的安全重用快取（不依賴 Qt，便於單元測試）。

背景容量預估（SelectionScanWorker）完成後的 RecoveryPlan 會被保存；按下「開始復原」時，
若「勾選內容、路徑模式、已開啟磁區」皆與預估時完全相同，即可直接重用，省去第二次完整掃描。

失效規則（任一發生即清除並遞增 generation）：
- 樹狀勾選變更（selectionChanged）
- 路徑模式變更
- 開啟／關閉／切換磁區
過期的背景結果（generation 不符）一律拒絕寫入。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from ..fs.base import VirtualFilesystem
from ..recovery import PathMode, RecoveryPlan, SelectionSpec


@dataclass(frozen=True)
class PlanCacheKey:
    generation: int
    fs_token: int
    path_mode: PathMode
    spec: SelectionSpec


class RecoveryPlanCache:
    def __init__(self) -> None:
        self._generation = 0
        self._entry: Optional[tuple[PlanCacheKey, RecoveryPlan]] = None

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def has_plan(self) -> bool:
        return self._entry is not None

    def invalidate(self) -> int:
        """清除已快取計畫並遞增世代；回傳新的 generation。"""
        self._generation += 1
        self._entry = None
        return self._generation

    def make_key(self, fs: VirtualFilesystem, path_mode: PathMode, spec: SelectionSpec) -> PlanCacheKey:
        return PlanCacheKey(
            generation=self._generation,
            fs_token=id(fs),
            path_mode=path_mode,
            spec=spec,
        )

    def store(self, key: PlanCacheKey, plan: RecoveryPlan) -> bool:
        """僅在 key 仍屬目前世代時保存；過期結果回傳 False 並忽略。"""
        if key.generation != self._generation:
            return False
        self._entry = (key, plan)
        return True

    def lookup(self, key: PlanCacheKey) -> Optional[RecoveryPlan]:
        if self._entry is None or key.generation != self._generation:
            return None
        cached_key, plan = self._entry
        if cached_key != key:
            return None
        return plan
