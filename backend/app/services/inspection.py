"""巡检报告领域服务。

确认报告时做异常项数归一化并签发“巡检异常确认凭据”、维护确认轮次；
跨模块的预约/引用协同全部在 :mod:`app.services.workflow` 中实现，
本服务只负责登记落值与动作分派（路由层不做业务判断）。
"""
from __future__ import annotations

from typing import Any

from app.services import workflow
from app.services.base import BaseModuleService
from app.store import store


class InspectionService(BaseModuleService):
    MODULE = "inspection"
    ENTITY = "巡检报告"
    OPERATION_TERM = "确认报告"
    LIST_FIELDS = ["报告日期", "巡检路线", "巡检结果", "异常项数", "异常明细", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["报告日期", "巡检路线", "巡检结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认报告": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def linked_beacon_count(self, route_name: str) -> int:
        """通过巡检路线→航段→航标链，返回该路线下航标数量。"""
        route_rows = store.rows("route")
        waterway_names = []
        for r in route_rows:
            if r.get("路线名称") == route_name:
                segments = str(r.get("包含航段", ""))
                waterway_names = [s.strip() for s in segments.split(",") if s.strip()]
                break
        if not waterway_names:
            return 0
        beacon_rows = store.rows("beacon")
        return sum(1 for b in beacon_rows
                   if b.get("所属航道") in waterway_names and b.get("status") == "已确认")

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
        # 保留流程扩展字段（异常明细结构化值、来源等），不被通用登记丢弃。
        for key, value in values.items():
            entry.setdefault(key, value)
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        entry["rounds"] = []
        entry["todos"] = []
        entry["references"] = []
        workflow.annotate_count(entry)
        workflow.annotate_items(entry, values)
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
        return workflow.inspection_action(entry_id, action, values or {}, remark)

    def update_entry(
        self, entry_id: int, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str, bool]:
        # REST 更新与「更正报告」动作共用轮次/凭据引擎，避免两条路径状态不一致。
        return workflow.correct_report(entry_id, values or {}, None)
