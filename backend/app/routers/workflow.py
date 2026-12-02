"""巡检协同专用接口：凭据、轮次、预约、引用、调查清单与对账快照。

这些路径以 ``/api/workflow`` 开头，在路由汇总中先于通用 ``/api/{module}``
注册，避免被 ``/{module}/{entry_id}`` 动态路由抢先匹配。

除了 ``/fault/{id}/...`` 的动作式入口，还提供 ``/investigations``、
``/todos`` 读别名与 ``/reservations``、``/references`` 集合式写别名，
方便验收脚本按任意一种 REST 习惯驱动同一套领域引擎。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from app.schemas import ActionResult
from app.services import workflow
from app.store import store

router = APIRouter(prefix="/api/workflow", tags=["巡检协同"])


class WorkflowBody(BaseModel):
    model_config = ConfigDict(extra="allow")

    values: dict[str, Any] = {}
    remark: str | None = None


def _body_values(body: WorkflowBody) -> dict[str, Any]:
    values = dict(body.values or {})
    for key, value in (body.model_extra or {}).items():
        if key not in ("values", "remark"):
            values.setdefault(key, value)
    return values


def _result(outcome: tuple[dict[str, Any] | None, str, bool]) -> ActionResult:
    entry, message, ok = outcome
    return ActionResult(ok=ok, message=message, entry=entry)


def _resolve_fault_id(values: dict[str, Any]) -> int | None:
    raw = values.get("fault_id") or values.get("故障id") or values.get("faultId")
    if raw is not None:
        try:
            return int(raw)
        except (TypeError, ValueError):
            pass
    no = values.get("fault_no") or values.get("故障编号")
    if no:
        for row in store.rows("fault"):
            if str(row.get("登记编号")) == str(no) or str(row.get("id")) == str(no):
                return int(row["id"])
    return None


@router.get("/snapshot")
def snapshot() -> dict[str, Any]:
    """调查清单 + 两处待办 + 对账结果的统一读模型。"""
    return workflow.snapshot()


@router.get("/investigations")
def list_investigations() -> dict[str, Any]:
    """调查清单读别名：与 ``/api/investigation`` 同源。"""
    snap = workflow.snapshot()
    return {"items": snap["investigations"], "total": len(snap["investigations"]),
            "reconciliation": snap["reconciliation"]}


@router.get("/todos")
def list_todos() -> dict[str, Any]:
    snap = workflow.snapshot()
    return {
        "inspection_todos": snap["inspection_todos"],
        "fault_todos": snap["fault_todos"],
        "total": len(snap["inspection_todos"]) + len(snap["fault_todos"]),
    }


@router.get("/credentials")
def list_credentials(report_id: int | None = None) -> dict[str, Any]:
    creds = store.wf_rows("credentials")
    if report_id is not None:
        creds = [c for c in creds if c.get("report_id") == report_id]
    return {"items": creds, "total": len(creds)}


@router.get("/reservations")
def list_reservations(status: str | None = None) -> dict[str, Any]:
    rows = store.wf_rows("reservations")
    if status:
        rows = [r for r in rows if r.get("status") == status]
    return {"items": rows, "total": len(rows)}


@router.get("/references")
def list_references() -> dict[str, Any]:
    rows = store.wf_rows("references")
    return {"items": rows, "total": len(rows)}


@router.get("/fault-candidates")
def fault_candidates() -> dict[str, Any]:
    """故障可引用的报告候选：当轮已确认且异常项数>0。"""
    items = workflow.snapshot()["fault_candidates"]
    return {"items": items, "total": len(items)}


@router.get("/credentials/verify")
def verify_credential(credential_id: str) -> dict[str, Any]:
    return workflow.verify_credential(credential_id)


@router.get("/inspection/{entry_id}/rounds")
def inspection_rounds(entry_id: int) -> dict[str, Any]:
    entry = store.find("inspection", entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"巡检报告 {entry_id} 不存在或已归档")
    creds = [c for c in store.wf_rows("credentials") if c.get("report_id") == entry_id]
    return {
        "entry": entry,
        "rounds": entry.get("rounds", []),
        "credentials": creds,
        "todos": entry.get("todos", []),
    }


@router.get("/fault/{entry_id}/investigation")
def fault_investigation(entry_id: int) -> dict[str, Any]:
    assessment = workflow.fault_assessment(entry_id)
    if assessment is None:
        raise HTTPException(status_code=404, detail=f"故障上报 {entry_id} 不存在或已归档")
    return assessment


@router.post("/inspection/{entry_id}/correct", response_model=ActionResult)
def correct_inspection(entry_id: int, body: WorkflowBody) -> ActionResult:
    return _result(workflow.correct_report(entry_id, _body_values(body), body.remark))


@router.post("/fault/{entry_id}/reserve", response_model=ActionResult)
def reserve_slot(entry_id: int, body: WorkflowBody) -> ActionResult:
    return _result(workflow.reserve_slot(entry_id, _body_values(body), body.remark))


@router.post("/fault/{entry_id}/reference", response_model=ActionResult)
def submit_reference(entry_id: int, body: WorkflowBody) -> ActionResult:
    return _result(workflow.submit_reference(entry_id, _body_values(body), body.remark))


@router.post("/fault/{entry_id}/rebind", response_model=ActionResult)
def rebind_reservation(entry_id: int, body: WorkflowBody) -> ActionResult:
    return _result(workflow.rebind_reservation(entry_id, _body_values(body), body.remark))


@router.post("/fault/{entry_id}/release", response_model=ActionResult)
def release_reservation(entry_id: int, body: WorkflowBody) -> ActionResult:
    return _result(workflow.release_reservation(entry_id, _body_values(body), body.remark))


@router.post("/fault/{entry_id}/reallocate", response_model=ActionResult)
def reallocate_reservation(entry_id: int, body: WorkflowBody) -> ActionResult:
    return _result(workflow.reallocate_reservation(entry_id, _body_values(body), body.remark))


# ---------------------------------------------------------------------------
# 集合式别名：POST /api/workflow/reservations 与 /references
# 故障 id 可放在 values、顶层字段（fault_id/故障id）或 fault_no/故障编号。
# ---------------------------------------------------------------------------


@router.post("/reservations", response_model=ActionResult)
def create_reservation(body: WorkflowBody) -> ActionResult:
    values = _body_values(body)
    fault_id = _resolve_fault_id(values)
    if fault_id is None:
        return ActionResult(ok=False, message="预约需要指定故障：fault_id 或 故障编号")
    return _result(workflow.reserve_slot(fault_id, values, body.remark))


@router.post("/references", response_model=ActionResult)
def create_reference(body: WorkflowBody) -> ActionResult:
    values = _body_values(body)
    fault_id = _resolve_fault_id(values)
    if fault_id is None:
        return ActionResult(ok=False, message="引用需要指定故障：fault_id 或 故障编号")
    return _result(workflow.submit_reference(fault_id, values, body.remark))
