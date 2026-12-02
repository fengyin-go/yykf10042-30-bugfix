"""故障上报领域服务。

确认故障保留部件不足警告；调查时段预约、凭巡检异常确认凭据提交引用、
更正后改绑/交回与两处待办回写由 :mod:`app.services.workflow` 统一处理，
保证故障引用只对应当轮已确认且异常项数>0 的报告。
"""
from __future__ import annotations

from typing import Any

from app.services import workflow
from app.services.base import BaseModuleService
from app.store import store


class FaultService(BaseModuleService):
    MODULE = "fault"
    ENTITY = "故障上报"
    OPERATION_TERM = "确认故障"
    # 前七个为通用字段；后三个为调查协同扩展字段，登记时即可携带时段与报告线索。
    LIST_FIELDS = [
        "故障时间", "故障现象", "影响范围", "紧急程度",
        "调查时段", "关联报告", "调查项",
        "登记编号", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["故障时间", "故障现象", "影响范围"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认故障": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def related_inspections(self) -> list[dict[str, Any]]:
        """查找当前轮为已确认且异常项数>0 的巡检报告（故障候选）。"""
        candidates = []
        for r in store.rows("inspection"):
            if r.get("status") != "已确认":
                continue
            count = r.get("count_value")
            if count is None:
                _value, error, _blank = workflow.parse_count(r.get("异常项数"))
                count = _value or 0
            if int(count or 0) > 0 and r.get("current_round"):
                candidates.append(r)
        return candidates

    def low_spare_warning(self) -> list[str]:
        """查找部件现有量低于安全储备量的项。"""
        spare_rows = store.rows("sparepart")
        warnings = []
        for s in spare_rows:
            if s.get("status") == "已确认":
                try:
                    qty = int(s.get("现有数量", 0))
                    safety = int(s.get("安全存量", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if qty < safety:
                    warnings.append(s.get("备件名称", "未知"))
        return warnings

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry: dict[str, Any] = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        for field in self.LIST_FIELDS:
            entry[field] = values.get(field, "")
        for key, value in values.items():
            entry.setdefault(key, value)
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        entry["todos"] = []
        entry["references"] = []
        rows.append(entry)
        return entry, []

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        values: dict[str, Any] | None = None,
        remark: str | None = None,
    ) -> tuple[dict[str, Any] | None, str, bool]:
        return workflow.fault_action(entry_id, action, values or {}, remark)
