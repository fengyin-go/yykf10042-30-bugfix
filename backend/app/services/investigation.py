"""调查清单：跨巡检报告与故障上报的只读读模型，数据来自 workflow 引擎。

它不持有独立 JSON 记录，列表/筛选/分页直接基于
``workflow.snapshot()`` 的对账结果，保证清单、两处待办与凭据/预约/引用
永远同源、可对账。
"""
from __future__ import annotations

from typing import Any

from app.services import workflow
from app.services.base import BaseModuleService


class InvestigationService(BaseModuleService):
    MODULE = "investigation"
    ENTITY = "调查清单"
    LIST_FIELDS = [
        "调查编号", "调查时段", "故障编号", "故障现象", "报告编号",
        "报告轮次", "凭据编号", "调查项目", "预约编号", "预约状态",
        "引用编号", "引用状态", "对账状态",
    ]
    STATUS_ORDER = ["等待中", "有效", "已办结", "已交回"]
    ACTION_RULES = {}

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(workflow.snapshot()["investigations"])
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            hay_fields = ["调查编号", "故障编号", "报告编号", "凭据编号", "调查项目", "引用编号"]
            rows = [
                row for row in rows
                if keyword.casefold() in " ".join(str(row.get(f, "")) for f in hay_fields).casefold()
            ]
        if status:
            rows = [
                row for row in rows
                if row.get("预约状态") == status or row.get("引用状态") == status
            ]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        for row in workflow.snapshot()["investigations"]:
            if str(row.get("调查编号")) == str(entry_id) or str(row.get("引用编号")) == str(entry_id):
                return row
        return None
