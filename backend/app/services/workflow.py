"""巡检报告 ↔ 故障上报 的协同领域引擎。

围绕三条不可破坏的业务约束实现：

1. 异常项数：留空按 0 确认；非负整数正常确认并形成“确认轮次”；
   无法解释的值（如“两个”）原样保留，并在原单给出可改原因，绝不抛 500。
2. 巡检异常确认凭据：报告每确认/更正一轮就签发一枚当轮凭据
   （credential_id），历史轮次与历史凭据按原轮次保留。故障引用只接受
   “报告当前轮次 + 已确认 + 异常项数>0”的凭据，且引用项必须属于该轮。
3. 调查时段预约：同一时段任何时刻最多一张“有效”预约；预约可以只绑报告
   （报告级），更正撤项后旧预约不能调查已撤异常，可改绑到当轮保留项，
   或交回时段重新分配。引用提交幂等，重复提交同一引用只留一条。

所有跨集合写操作都在 ``store.transaction`` 的单个 ``BEGIN IMMEDIATE``
事务内完成，两个窗口并发提交时由 SQLite 写锁串行化，配合唯一业务键
保证只有一个有效办结结果。
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import re
from typing import Any

from app.store import (
    WF_AUDIT,
    WF_CREDENTIALS,
    WF_REFERENCES,
    WF_RESERVATIONS,
    Tx,
    store,
)

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def slot_key_of(timeslot: Any) -> str:
    """时段归一化键：去空白，便于并发与唯一性比对。"""
    return re.sub(r"\s+", "", str(timeslot or "").strip())


def slot_hash(slot_key: str) -> str:
    return hashlib.sha1(slot_key.encode("utf-8")).hexdigest()[:10]


def pick(values: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in values and values[key] not in (None, ""):
            return values[key]
    return default


def merge_values(entry: dict[str, Any], values: dict[str, Any] | None) -> None:
    """把动作携带的字段合并进记录（保留全部业务键，含流程扩展字段）。"""
    if not values:
        return
    for key, value in values.items():
        if key in ("id", "status") or value is None:
            continue
        entry[key] = value


# ---------------------------------------------------------------------------
# 异常项数解析与异常明细
# ---------------------------------------------------------------------------

_COUNT_RE = re.compile(r"^[+-]?\d+$")

#: 已知异常项目录：关键词命中即归一到标准编码与名称。
ITEM_CATALOG: list[tuple[str, str, list[str]]] = [
    ("OIL", "漏油", ["漏油", "油迹", "油污", "泄漏", "渗油", "油污染"]),
    ("LIGHT", "灯光异常", ["灯光异常", "灯光", "灯器", "灯亮", "光强", "闪烁频率", "航标灯"]),
    ("POWER", "电源故障", ["电源", "电池", "电压", "太阳能"]),
    ("SIGNAL", "信号异常", ["信号", "频率", "通信", "遥测"]),
]

_SPLIT_RE = re.compile(r"[,，、;；/|\\\n\r]+")


def parse_count(raw: Any) -> tuple[int | None, str | None, bool]:
    """返回 (规范数量, 错误原因, 是否留空)。

    留空/None 视为 0；纯整数（含 JSON 数字）可确认；
    “两个”之类无法解释的值返回错误，原始值由调用方保留。
    """
    if raw is None:
        return 0, None, True
    if isinstance(raw, bool):
        return None, f"异常项数「{raw}」无法识别为非负整数，请改为数字或留空", False
    if isinstance(raw, int):
        if raw < 0:
            return None, "异常项数不能为负数，请改为非负整数或留空", False
        return raw, None, False
    text = str(raw).strip()
    if text == "":
        return 0, None, True
    if _COUNT_RE.match(text):
        value = int(text)
        if value < 0:
            return None, "异常项数不能为负数，请改为非负整数或留空", False
        return value, None, False
    return (
        None,
        f"异常项数「{text}」无法识别为非负整数：请填写数字（如 1、2），"
        "或留空（留空按 0 项确认）；原内容已保留，可在原单更正后再确认。",
        False,
    )


def _normalize_item_token(token: str, index: int) -> dict[str, str]:
    text = str(token).strip()
    for code, name, keywords in ITEM_CATALOG:
        if any(kw in text for kw in keywords):
            return {"code": code, "name": name, "raw": text}
    code = text if re.fullmatch(r"[A-Za-z0-9_\-]{1,24}", text) else f"ITEM{index}"
    return {"code": code.upper(), "name": text, "raw": text}


def _items_from_value(raw: Any) -> list[dict[str, str]]:
    tokens: list[str] = []
    if raw is None:
        return []
    if isinstance(raw, list):
        for part in raw:
            if isinstance(part, dict):
                name = part.get("name") or part.get("item_name") or part.get("项目") or part.get("名称")
                code = part.get("code") or part.get("item_code") or part.get("编码")
                if name:
                    item = _normalize_item_token(str(name), len(tokens) + 1)
                    if code:
                        item["code"] = str(code)
                    tokens.append(item)  # type: ignore[arg-type]
                elif code:
                    tokens.append(_normalize_item_token(str(code), len(tokens) + 1))  # type: ignore[arg-type]
            elif part not in (None, ""):
                tokens.append(str(part))
    elif isinstance(raw, str):
        tokens = [t.strip() for t in _SPLIT_RE.split(raw) if t.strip()]
    else:
        tokens = [str(raw)]
    result: list[dict[str, str]] = []
    for idx, token in enumerate(tokens, start=1):
        if isinstance(token, dict):
            result.append(token)
        else:
            result.append(_normalize_item_token(token, idx))
    # 去重（按 code+name）
    deduped: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in result:
        key = f"{item.get('code')}|{item.get('name')}"
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


def resolve_items(entry: dict[str, Any], values: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """解析报告当轮异常明细。

    优先级：动作显式携带的明细 > 记录上维护的“异常明细”文本 > 结构化 items
    > 扫描巡检结果/附注中的已知项目关键词。重试同一轮时记录已是最新快照，
    不会从历史文本里重新捞回已撤项。
    """
    values = values or {}
    explicit = pick(
        values,
        "异常明细", "异常项明细", "异常项目", "异常项列表", "异常项", "items", "abnormal_items",
    )
    items = _items_from_value(explicit)
    if not items and isinstance(entry.get("异常明细"), str) and entry["异常明细"].strip():
        items = _items_from_value(entry["异常明细"])
    if not items and isinstance(entry.get("items"), list):
        items = [dict(it) for it in entry["items"] if isinstance(it, dict)]
    if not items:
        text_blob = " ".join(
            str(entry.get(field, "") or "")
            for field in ("巡检结果", "附注", "异常明细", "巡检路线")
        )
        for code, name, keywords in ITEM_CATALOG:
            if any(kw in text_blob for kw in keywords):
                items.append({"code": code, "name": name, "raw": name})
    return _dedup_items(items)


def _dedup_items(items: list[dict[str, str]]) -> list[dict[str, str]]:
    deduped: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        key = f"{item.get('code')}|{item.get('name')}"
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


def removed_item_hints(values: dict[str, Any]) -> list[str]:
    raw = pick(values, "removed_items", "撤掉项", "撤掉异常", "移除项", "移除异常", "removed", "撤掉")
    if raw in (None, ""):
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    return [t.strip() for t in _SPLIT_RE.split(str(raw)) if t.strip()]


def filter_removed_items(items: list[dict[str, str]], values: dict[str, Any]) -> list[dict[str, str]]:
    """按更正动作明确给出的撤项信号，从当轮明细中剔除已撤异常。"""
    hints = removed_item_hints(values)
    if not hints:
        return items
    kept = []
    for item in items:
        if any(item_matches(item, hint) for hint in hints):
            continue
        kept.append(item)
    return kept


def items_text(items: list[dict[str, Any]]) -> str:
    return "、".join(str(it.get("name") or it.get("code") or "异常项") for it in items)


def annotate_count(entry: dict[str, Any]) -> None:
    """在登记/更正后刷新数量校验状态（不改变原始录入值）。"""
    value, error, blank = parse_count(entry.get("异常项数"))
    entry["count_value"] = value
    entry["count_valid"] = error is None
    entry["count_error"] = error or ""
    # “可改原因”是前端原单与验收脚本都可能读取的中文字段。
    entry["可改原因"] = error or ""
    entry["count_blank"] = blank


def annotate_items(entry: dict[str, Any], values: dict[str, Any] | None = None) -> None:
    items = resolve_items(entry, values)
    if items:
        entry["items"] = items
        entry["异常明细"] = items_text(items)


# ---------------------------------------------------------------------------
# 记录定位
# ---------------------------------------------------------------------------


def find_report(tx: Tx, *, values: dict[str, Any] | None = None, hint: Any = None) -> dict[str, Any] | None:
    values = values or {}
    rid = pick(values, "report_id", "报告id", "巡检报告id", "关联报告id")
    if rid is None and hint is not None:
        rid = hint
    if rid is not None:
        try:
            report = tx.find("inspection", int(rid))
            if report:
                return report
        except (TypeError, ValueError):
            pass
        for row in tx.rows("inspection"):
            if str(row.get("登记编号")) == str(rid) or str(row.get("id")) == str(rid):
                return row
    rno = pick(
        values,
        "report_no", "报告编号", "报告登记编号", "关联报告编号", "关联报告", "报告",
    )
    if rno:
        for row in tx.rows("inspection"):
            if str(row.get("登记编号")) == str(rno) or str(row.get("id")) == str(rno):
                return row
    return None


def find_fault(tx: Tx, fault_id: int) -> dict[str, Any] | None:
    return tx.find("fault", fault_id)


def find_credential(tx: Tx, credential_id: str) -> dict[str, Any] | None:
    for cred in tx.wf_rows(WF_CREDENTIALS):
        if cred.get("credential_id") == credential_id or cred.get("credential_code") == credential_id:
            return cred
    # 兼容只在报告轮次里留了凭据号的情况
    for report in tx.rows("inspection"):
        for round_obj in report.get("rounds", []):
            if round_obj.get("credential_id") == credential_id:
                return _credential_from_round(report, round_obj)
    return None


def _credential_from_round(report: dict[str, Any], round_obj: dict[str, Any]) -> dict[str, Any]:
    return {
        "credential_id": round_obj.get("credential_id"),
        "report_id": report.get("id"),
        "report_no": report.get("登记编号"),
        "round": round_obj.get("round"),
        "count": round_obj.get("count"),
        "items": round_obj.get("items", []),
        "status": "有效" if round_obj.get("status") == "当前" else "已轮换",
        "issued_at": round_obj.get("confirmed_at"),
        "source": round_obj.get("source"),
        "legacy": bool(round_obj.get("legacy")),
    }


def find_reservation(
    tx: Tx, *, fault_id: int | None = None, slot_key: str | None = None,
    reservation_id: str | None = None,
) -> dict[str, Any] | None:
    for res in tx.wf_rows(WF_RESERVATIONS):
        if reservation_id and res.get("reservation_id") == reservation_id:
            return res
        if fault_id is not None and slot_key is not None:
            if res.get("fault_id") == fault_id and res.get("slot_key") == slot_key:
                return res
    return None


def active_slot_reservation(tx: Tx, slot_key: str) -> dict[str, Any] | None:
    """时段当前占用方：状态为 有效（已预约）或 已引用（已提交实际引用）。

    已交回的预约不再占用时段；等待中不是有效占用。
    """
    for res in tx.wf_rows(WF_RESERVATIONS):
        if res.get("slot_key") == slot_key and res.get("status") in ("有效", "已引用"):
            return res
    return None


def slot_other_effective_reference(
    tx: Tx, slot_key: str, fault_id: int
) -> dict[str, Any] | None:
    """同一时段上他方已经登记的有效办结引用（并发竞争的最终防线）。"""
    for ref in tx.wf_rows(WF_REFERENCES):
        if (
            ref.get("slot_key") == slot_key
            and ref.get("effective")
            and ref.get("status") == "已办结"
            and ref.get("fault_id") != fault_id
        ):
            return ref
    return None


def item_matches(item: dict[str, Any], hint: str) -> bool:
    hint_s = str(hint).strip()
    if not hint_s:
        return False
    if str(item.get("code", "")).upper() == hint_s.upper():
        return True
    name = str(item.get("name", ""))
    raw = str(item.get("raw", ""))
    if hint_s == name or hint_s == raw:
        return True
    if hint_s in name or name in hint_s:
        return True
    for _code, canon, keywords in ITEM_CATALOG:
        if canon == name and any(kw in hint_s for kw in keywords):
            return True
    return False


def resolve_round_item(
    round_items: list[dict[str, Any]], hint: Any
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    if hint in (None, ""):
        return None, round_items
    for item in round_items:
        if item_matches(item, str(hint)):
            return item, round_items
    return None, round_items


def find_historical_item(report: dict[str, Any], hint: str) -> dict[str, Any] | None:
    for round_obj in report.get("rounds", []):
        for item in round_obj.get("items", []):
            if item_matches(item, hint):
                return item
    return None


def audit(tx: Tx, action: str, entry_id: int | None, detail: dict[str, Any]) -> None:
    tx.wf_rows(WF_AUDIT).append(
        {"at": now_text(), "action": action, "entry_id": entry_id, "detail": detail}
    )


# ---------------------------------------------------------------------------
# 历史数据兼容迁移
# ---------------------------------------------------------------------------


def migrate_legacy() -> dict[str, int]:
    """为没有轮次记录的历史报告补建原轮次。

    历史已确认报告按原异常项数补第 1 轮：空值兼容为 0；可解析且 >0 的
    补一枚历史凭据；无法解释的值保留原因，不伪造凭据。
    """
    migrated = 0
    with store.transaction(["inspection"]) as tx:
        for entry in tx.rows("inspection"):
            if entry.get("rounds"):
                continue
            annotate_count(entry)
            annotate_items(entry)
            if entry.get("status") != "已确认":
                continue
            count = entry.get("count_value") or 0
            cid = f"INSP-CRED-{entry['id']}-R1"
            round_obj: dict[str, Any] = {
                "round": 1,
                "credential_id": cid,
                "count": count,
                "items": entry.get("items", []),
                "items_text": items_text(entry.get("items", [])),
                "count_input": entry.get("异常项数"),
                "source": "历史确认迁移",
                "confirmed_at": entry.get("confirmed_at") or now_text(),
                "status": "当前",
                "legacy": True,
                "note": "兼容历史报告：确认轮次按原记录保留",
            }
            entry["rounds"] = [round_obj]
            entry["current_round"] = 1
            entry["credential_id"] = cid
            entry["abnormal"] = count > 0
            if count > 0:
                tx.wf_rows(WF_CREDENTIALS).append(
                    {
                        "credential_id": cid,
                        "credential_code": cid,
                        "report_id": entry["id"],
                        "report_no": entry.get("登记编号"),
                        "round": 1,
                        "count": count,
                        "items": entry.get("items", []),
                        "status": "有效",
                        "legacy": True,
                        "issued_at": round_obj["confirmed_at"],
                        "source": "历史确认迁移",
                        "superseded_by": None,
                        "note": "历史报告兼容凭据",
                    }
                )
            migrated += 1
    return {"migrated_inspections": migrated}


# ---------------------------------------------------------------------------
# 巡检报告动作：确认 / 更正 / 提交 / 撤回
# ---------------------------------------------------------------------------


def _issue_round(
    tx: Tx,
    entry: dict[str, Any],
    *,
    source: str,
    remark: str | None,
    values: dict[str, Any],
) -> dict[str, Any]:
    """为报告签发新一轮与凭据，并把旧轮次/旧凭据置为历史。"""
    value, error, _blank = parse_count(entry.get("异常项数"))
    if error:
        raise ValueError(error)
    entry["异常项数"] = value
    entry["count_value"] = value
    entry["count_valid"] = True
    entry["count_error"] = ""
    entry["可改原因"] = ""
    entry["count_blank"] = value == 0
    items = filter_removed_items(resolve_items(entry, values), values)
    if items:
        entry["items"] = items
        entry["异常明细"] = items_text(items)

    rounds = entry.setdefault("rounds", [])
    new_round_no = max((int(r.get("round", 0)) for r in rounds), default=0) + 1
    cid = f"INSP-CRED-{entry['id']}-R{new_round_no}"
    for old in rounds:
        if old.get("status") == "当前":
            old["status"] = "历史"
            old["superseded_by"] = cid
    creds = tx.wf_rows(WF_CREDENTIALS)
    for cred in creds:
        if cred.get("report_id") == entry["id"] and cred.get("status") == "有效":
            cred["status"] = "已轮换"
            cred["superseded_by"] = cid

    round_obj = {
        "round": new_round_no,
        "credential_id": cid,
        "count": value,
        "items": items,
        "items_text": items_text(items),
        "count_input": value,
        "source": source,
        "confirmed_at": now_text(),
        "status": "当前",
        "remark": remark or "",
        "change_note": pick(values, "更正原因", "变更原因", "reason", default="") or "",
    }
    rounds.append(round_obj)
    creds.append(
        {
            "credential_id": cid,
            "credential_code": cid,
            "report_id": entry["id"],
            "report_no": entry.get("登记编号"),
            "round": new_round_no,
            "count": value,
            "items": items,
            "status": "有效",
            "legacy": False,
            "issued_at": round_obj["confirmed_at"],
            "source": source,
            "superseded_by": None,
            "remark": remark or "",
        }
    )
    entry["current_round"] = new_round_no
    entry["credential_id"] = cid
    entry["status"] = "已确认"
    entry["pending"] = False
    entry["abnormal"] = value > 0
    entry["confirmed_at"] = round_obj["confirmed_at"]

    # 更正导致的撤项：让仍持有时段的旧预约进入“待衔接”状态，但不自动释放。
    removed: list[dict[str, str]] = []
    if new_round_no > 1:
        prev = rounds[-2] if len(rounds) >= 2 else {}
        current_codes = {f"{i.get('code')}|{i.get('name')}" for i in items}
        for old_item in prev.get("items", []):
            if f"{old_item.get('code')}|{old_item.get('name')}" not in current_codes:
                removed.append(old_item)
        explicit_removed = _items_from_value(
            pick(values, "removed_items", "撤掉项", "撤掉异常", "移除项", "移除异常")
        )
        for item in explicit_removed:
            if not any(item_matches(r, item.get("name", "")) for r in removed):
                removed.append(item)
        for res in tx.wf_rows(WF_RESERVATIONS):
            if res.get("report_id") != entry["id"] or res.get("status") != "有效":
                continue
            res["stale"] = True
            res["binding_state"] = "待衔接当轮项目"
            res["stale_items"] = removed
            res["updated_at"] = now_text()
            res.setdefault("history", []).append(
                {
                    "at": now_text(),
                    "action": "报告更正",
                    "detail": (
                        f"报告已更正至 R{new_round_no}（凭据 {cid}）；"
                        f"撤掉：{items_text(removed) or '无'}；"
                        "旧预约不能再调查已撤异常，需改绑当轮保留项或交回时段"
                    ),
                }
            )
        if removed:
            entry.setdefault("todos", []).append(
                {
                    "todo_id": f"CORR-TODO-{entry['id']}-R{new_round_no}",
                    "kind": "更正通知",
                    "title": f"报告更正至第 R{new_round_no} 轮，已撤掉 {items_text(removed)}",
                    "round": new_round_no,
                    "credential_id": cid,
                    "removed_items": removed,
                    "status": "待预约衔接",
                    "created_at": now_text(),
                }
            )
    audit(
        tx,
        "issue_round",
        entry["id"],
        {"round": new_round_no, "credential_id": cid, "count": value, "source": source},
    )
    return round_obj


def confirm_report(
    entry_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = values or {}
    with store.transaction(["inspection"]) as tx:
        entry = tx.find("inspection", entry_id)
        if entry is None:
            return None, f"巡检报告 {entry_id} 不存在或已归档", False
        merge_values(entry, values)
        annotate_count(entry)
        if not entry.get("count_valid"):
            # 无法解释的值：原样保留 + 原单可改原因；事务正常提交原因字段。
            msg = entry["count_error"]
            audit(tx, "confirm_rejected", entry_id, {"reason": msg, "raw": entry.get("异常项数")})
            return entry, msg, False

        # 幂等：同一轮已确认且内容未变，重试不重复受理、不重复签发凭据。
        if entry.get("status") == "已确认" and entry.get("current_round"):
            current_round = next(
                (r for r in entry.get("rounds", []) if r.get("round") == entry.get("current_round")),
                None,
            )
            new_items = filter_removed_items(resolve_items(entry, values), values)
            same_count = int(current_round.get("count", -1)) == int(entry.get("count_value", -2))
            same_items = {f"{i.get('code')}|{i.get('name')}" for i in new_items} == {
                f"{i.get('code')}|{i.get('name')}" for i in (current_round or {}).get("items", [])
            }
            if same_count and same_items and not values.get("_force_new_round"):
                cid = entry.get("credential_id")
                entry["last_confirm_idempotent"] = True
                msg = (
                    f"巡检报告已确认第 R{entry['current_round']} 轮，"
                    f"巡检异常确认凭据 {cid} 已生效；重复确认不重复受理同一轮异常。"
                )
                audit(tx, "confirm_idempotent", entry_id, {"credential_id": cid})
                return entry, msg, True

        round_obj = _issue_round(tx, entry, source="首次确认" if not entry.get("rounds") else "重新确认",
                                remark=remark, values=values)
        if round_obj["count"] == 0:
            msg = (
                f"巡检报告已确认：异常项数留空按 0 项处理，第 R{round_obj['round']} 轮凭据 "
                f"{round_obj['credential_id']} 仅作确认留痕，不列入故障候选。"
            )
        else:
            msg = (
                f"巡检报告已确认：第 R{round_obj['round']} 轮共 {round_obj['count']} 项异常，"
                f"已签发巡检异常确认凭据 {round_obj['credential_id']}，"
                "故障引用须凭该当轮凭据办理。"
            )
        return entry, msg, True


def correct_report(
    entry_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = dict(values or {})
    with store.transaction(["inspection"]) as tx:
        entry = tx.find("inspection", entry_id)
        if entry is None:
            return None, f"巡检报告 {entry_id} 不存在或已归档", False
        merge_values(entry, values)
        annotate_count(entry)
        if not entry.get("count_valid"):
            msg = entry["count_error"]
            audit(tx, "correct_rejected", entry_id, {"reason": msg})
            return entry, msg, False

        already_confirmed = entry.get("status") == "已确认" and bool(entry.get("current_round"))
        if not already_confirmed:
            # 尚未确认的报告（含“两个”待改）：更正只落值并清原因，随后再确认生成首轮。
            annotate_items(entry, values)
            entry["count_error"] = ""
            entry["可改原因"] = ""
            entry["count_valid"] = True
            audit(tx, "correct_draft", entry_id, {"count": entry.get("异常项数")})
            return entry, "更正内容已保存，请重新执行「确认报告」；留空将按 0 项确认。", True

        # 已确认报告的更正：内容无变化时幂等返回当前轮。
        current_round = next(
            (r for r in entry.get("rounds", []) if r.get("round") == entry.get("current_round")),
            None,
        )
        new_items = filter_removed_items(resolve_items(entry, values), values)
        same_count = int(current_round.get("count", -1)) == int(entry.get("count_value", -2))
        same_items = {f"{i.get('code')}|{i.get('name')}" for i in new_items} == {
            f"{i.get('code')}|{i.get('name')}" for i in (current_round or {}).get("items", [])
        }
        if same_count and same_items and not values.get("_force_new_round"):
            return entry, (
                f"更正内容与当前第 R{entry['current_round']} 轮一致，"
                f"凭据 {entry.get('credential_id')} 继续有效，未重复受理。"
            ), True

        round_obj = _issue_round(tx, entry, source="更正确认", remark=remark, values=values)
        msg = (
            f"报告已更正并生效：采用第 R{round_obj['round']} 轮（{round_obj['count']} 项："
            f"{round_obj['items_text'] or '无明细'}），新凭据 {round_obj['credential_id']}；"
            f"历史 R{round_obj['round'] - 1} 轮按原轮次保留。"
        )
        stale = [r for r in tx.wf_rows(WF_RESERVATIONS)
                 if r.get("report_id") == entry_id and r.get("status") == "有效" and r.get("stale")]
        if stale:
            msg += f" 原有时段预约 {('、'.join(r['reservation_id'] for r in stale))} 已标记待衔接，" \
                   "不能再调查已撤异常，可改绑当轮保留项或交回时段重新分配。"
        return entry, msg, True


def inspection_action(
    entry_id: int, action: str, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    action = (action or "").strip()
    lowered = action.lower()
    if action in ("确认报告", "确认巡检报告") or (
        "确认" in action and "提交" not in action and "更正" not in action and "撤回" not in action
    ):
        return confirm_report(entry_id, values, remark)
    if "更正" in action or "修改" in action or "编辑" in action or "纠正" in action:
        return correct_report(entry_id, values, remark)
    if "提交" in action:
        return _simple_status(entry_id, "inspection", "提交确认", "待确认", "巡检报告")
    if "撤回" in action:
        return _simple_status(entry_id, "inspection", "撤回记录", "已撤回", "巡检报告")
    if "轮次" in action or "凭据" in action or "round" in lowered:
        entry = store.find("inspection", entry_id)
        if entry is None:
            return None, f"巡检报告 {entry_id} 不存在或已归档", False
        return entry, f"报告当前第 {entry.get('current_round') or 0} 轮，凭据 {entry.get('credential_id') or '未签发'}", True
    return None, f"动作「{action}」不属于巡检报告可执行范围", False


def _simple_status(
    entry_id: int, module: str, action: str, target: str, entity: str
) -> tuple[dict[str, Any] | None, str, bool]:
    with store.transaction([module]) as tx:
        entry = tx.find(module, entry_id)
        if entry is None:
            return None, f"{entity} {entry_id} 不存在或已归档", False
        entry["status"] = target
        entry["pending"] = target not in ("已确认", "已撤回")
        audit(tx, action, entry_id, {"status": target})
        return entry, f"{entity}已{action}", True


# ---------------------------------------------------------------------------
# 故障动作：预约 / 引用 / 改绑 / 交回 / 重新分配
# ---------------------------------------------------------------------------


def _assessment_for_fault(tx: Tx, fault: dict[str, Any]) -> dict[str, Any]:
    fault_id = fault["id"]
    reservations = [r for r in tx.wf_rows(WF_RESERVATIONS) if r.get("fault_id") == fault_id]
    references = [r for r in tx.wf_rows(WF_REFERENCES) if r.get("fault_id") == fault_id]
    slot_keys = {r.get("slot_key") for r in reservations if r.get("slot_key")}
    slot_views: dict[str, Any] = {}
    for key in slot_keys:
        active = active_slot_reservation(tx, key)
        waiting = [
            {"reservation_id": r.get("reservation_id"), "fault_id": r.get("fault_id"),
             "fault_no": r.get("fault_no"), "status": r.get("status")}
            for r in tx.wf_rows(WF_RESERVATIONS)
            if r.get("slot_key") == key and r.get("status") == "等待中"
        ]
        slot_views[key] = {
            "timeslot": next((r.get("timeslot") for r in reservations if r.get("slot_key") == key), key),
            "active": active and {
                "reservation_id": active.get("reservation_id"),
                "fault_id": active.get("fault_id"),
                "fault_no": active.get("fault_no"),
                "report_id": active.get("report_id"),
                "round": active.get("round"),
                "item_code": active.get("item_code"),
                "item_name": active.get("item_name"),
            },
            "waiting": waiting,
        }

    report_views: list[dict[str, Any]] = []
    linked_report_ids = {r.get("report_id") for r in reservations if r.get("report_id")}
    for ref in references:
        if ref.get("report_id"):
            linked_report_ids.add(ref["report_id"])
    for rid in linked_report_ids:
        report = tx.find("inspection", int(rid)) if rid is not None else None
        if report is None:
            continue
        cur_round = report.get("current_round")
        cur_obj = next((r for r in report.get("rounds", []) if r.get("round") == cur_round), None)
        cur_items = (cur_obj or {}).get("items", [])
        cur_cred = report.get("credential_id")
        fault_res = [r for r in reservations if r.get("report_id") == report["id"]]
        stale_items: list[dict[str, str]] = []
        for res in fault_res:
            stale_items.extend(res.get("stale_items", []) or [])
        attachable_light = [it for it in cur_items if item_matches(it, "灯光") or it.get("code") == "LIGHT"]
        compatible = True
        recommendation = "reserve"
        if fault_res:
            res = fault_res[-1]
            if res.get("status") == "已交回":
                recommendation = "release"
                compatible = False
            elif res.get("stale"):
                if attachable_light:
                    recommendation = "attach_light"
                    compatible = True
                else:
                    recommendation = "release"
                    compatible = False
            else:
                recommendation = "attached"
        report_views.append(
            {
                "report_id": report["id"],
                "report_no": report.get("登记编号"),
                "status": report.get("status"),
                "current_round": cur_round,
                "current_credential_id": cur_cred,
                "current_count": (cur_obj or {}).get("count"),
                "current_items": cur_items,
                "attachable_light_items": attachable_light,
                "stale_items": stale_items,
                "reservations": [
                    {
                        "reservation_id": r.get("reservation_id"),
                        "status": r.get("status"),
                        "round": r.get("round"),
                        "credential_id": r.get("credential_id"),
                        "item_code": r.get("item_code"),
                        "item_name": r.get("item_name"),
                        "bind_mode": r.get("bind_mode"),
                        "stale": bool(r.get("stale")),
                        "binding_state": r.get("binding_state"),
                        "timeslot": r.get("timeslot"),
                    }
                    for r in fault_res
                ],
                "compatible_with_current_round": compatible,
                "recommendation": recommendation,
            }
        )

    own_active = [r for r in reservations if r.get("status") == "有效"]
    can_schedule_now = bool(own_active) or all(
        not (active_slot_reservation(tx, key) and active_slot_reservation(tx, key).get("fault_id") != fault_id)
        for key in slot_keys
    )
    return {
        "fault_id": fault_id,
        "fault_no": fault.get("登记编号"),
        "fault_title": fault.get("故障现象"),
        "can_schedule_now": can_schedule_now,
        "timeslot": fault.get("调查时段"),
        "slot_views": slot_views,
        "reservations": reservations,
        "references": references,
        "report_assessments": report_views,
        "todos": fault.get("todos", []),
    }


def fault_assessment(fault_id: int) -> dict[str, Any] | None:
    with store.transaction(["fault", "inspection"]) as tx:
        fault = tx.find("fault", fault_id)
        if fault is None:
            return None
        return _assessment_for_fault(tx, fault)


def _apply_fault_workflow_fields(fault: dict[str, Any], **fields: Any) -> None:
    for key, value in fields.items():
        if value not in (None, ""):
            fault[key] = value


def reserve_slot(
    fault_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = values or {}
    with store.transaction(["fault", "inspection"]) as tx:
        fault = tx.find("fault", fault_id)
        if fault is None:
            return None, f"故障上报 {fault_id} 不存在或已归档", False
        merge_values(fault, values)
        timeslot = pick(values, "调查时段", "时段", "timeslot", "预约时段") or fault.get("调查时段")
        key = slot_key_of(timeslot)
        if not key:
            return fault, "预约调查需要提供调查时段（如 2026-12-03 09:00-11:00）。", False

        report = find_report(tx, values=values, hint=fault.get("关联报告id"))
        item_hint = pick(values, "item_code", "调查项", "调查项目", "异常项", "异常项目") or fault.get("调查项")
        item = None
        if item_hint and report is not None:
            cur = next((r for r in report.get("rounds", []) if r.get("round") == report.get("current_round")), None)
            item, _ = resolve_round_item((cur or {}).get("items", []), item_hint)
            if item is None:
                return fault, (
                    f"调查项「{item_hint}」不在报告 {report.get('登记编号')} 当前第 "
                    f"R{report.get('current_round')} 轮已确认异常中。"
                ), False

        existing = find_reservation(tx, fault_id=fault_id, slot_key=key)
        holder = active_slot_reservation(tx, key)

        if existing and existing.get("status") == "有效":
            assessment = _assessment_for_fault(tx, fault)
            return fault, (
                f"故障 {fault.get('登记编号')} 在时段「{timeslot}」已有有效预约 "
                f"{existing['reservation_id']}，无需重复预约。"
            ), True

        if holder and holder.get("fault_id") != fault_id:
            # 时段已被另一方有效占用：登记本故障的等待申请，绝不创建第二张有效预约。
            if existing is None:
                res_id = f"RES-F{fault_id:03d}-{slot_hash(key)}"
                waiting = {
                    "reservation_id": res_id,
                    "fault_id": fault_id,
                    "fault_no": fault.get("登记编号"),
                    "fault_title": fault.get("故障现象"),
                    "timeslot": str(timeslot),
                    "slot_key": key,
                    "report_id": report["id"] if report else None,
                    "report_no": report.get("登记编号") if report else fault.get("关联报告"),
                    "round": report.get("current_round") if report else None,
                    "credential_id": report.get("credential_id") if report else None,
                    "item_code": item.get("code") if item else None,
                    "item_name": item.get("name") if item else None,
                    "bind_mode": "项目级" if item else "报告级",
                    "status": "等待中",
                    "stale": False,
                    "binding_state": "等待时段",
                    "waiting_reason": f"时段已被有效预约 {holder['reservation_id']} 占用",
                    "created_at": now_text(),
                    "updated_at": now_text(),
                    "history": [{"at": now_text(), "action": "申请预约(等待)", "detail": holder["reservation_id"]}],
                }
                tx.wf_rows(WF_RESERVATIONS).append(waiting)
            else:
                existing["status"] = "等待中"
                existing["waiting_reason"] = f"时段已被有效预约 {holder['reservation_id']} 占用"
                existing["updated_at"] = now_text()
            _apply_fault_workflow_fields(
                fault, 调查时段=str(timeslot), 预约状态="等待中",
                关联报告=report.get("登记编号") if report else fault.get("关联报告"),
                调查项=item.get("name") if item else fault.get("调查项"),
            )
            fault["investigation_assessment"] = _assessment_for_fault(tx, fault)
            audit(tx, "reserve_waiting", fault_id, {"slot": key, "holder": holder["reservation_id"]})
            return fault, (
                f"时段「{timeslot}」已有有效预约 {holder['reservation_id']}"
                f"（故障 {holder.get('fault_no')}），同一时段只可一张有效预约；"
                f"本故障已登记等待，可在对方交回时段后重新分配。"
            ), False

        # 时段空闲（或本故障持有等待记录且占用方已不存在）：发放唯一有效预约。
        if existing is not None and existing.get("status") == "等待中":
            existing["status"] = "有效"
            existing["updated_at"] = now_text()
            existing["waiting_reason"] = None
            existing.setdefault("history", []).append({"at": now_text(), "action": "等待转有效"})
            res = existing
        else:
            res_id = f"RES-F{fault_id:03d}-{slot_hash(key)}"
            res = {
                "reservation_id": res_id,
                "fault_id": fault_id,
                "fault_no": fault.get("登记编号"),
                "fault_title": fault.get("故障现象"),
                "timeslot": str(timeslot),
                "slot_key": key,
                "report_id": report["id"] if report else None,
                "report_no": report.get("登记编号") if report else None,
                "round": report.get("current_round") if report else None,
                "credential_id": report.get("credential_id") if report else None,
                "item_code": item.get("code") if item else None,
                "item_name": item.get("name") if item else None,
                "bind_mode": "项目级" if item else "报告级",
                "status": "有效",
                "stale": False,
                "binding_state": "正常",
                "waiting_reason": None,
                "created_at": now_text(),
                "updated_at": now_text(),
                "history": [{"at": now_text(), "action": "创建预约", "detail": remark or ""}],
                "reference_id": None,
            }
            tx.wf_rows(WF_RESERVATIONS).append(res)
        _apply_fault_workflow_fields(
            fault,
            调查时段=str(timeslot),
            关联报告=report.get("登记编号") if report else fault.get("关联报告"),
            关联报告id=report["id"] if report else fault.get("关联报告id"),
            调查项=item.get("name") if item else fault.get("调查项"),
            预约编号=res["reservation_id"],
            预约状态="有效",
        )
        fault["investigation_assessment"] = _assessment_for_fault(tx, fault)
        audit(tx, "reserve_created", fault_id,
             {"reservation_id": res["reservation_id"], "slot": key, "report": res.get("report_id")})
        ready = "可以先安排" if (report is None or report.get("status") == "已确认") else "报告尚未确认，时段可先占但引用需等当轮确认"
        return fault, (
            f"预约成功：{res['reservation_id']} 已有效占用时段「{timeslot}」"
            f"（{res['bind_mode']}）。{ready}；任何时刻该时段仅这一张有效预约。"
        ), True


def submit_reference(
    fault_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = values or {}
    with store.transaction(["fault", "inspection"]) as tx:
        fault = tx.find("fault", fault_id)
        if fault is None:
            return None, f"故障上报 {fault_id} 不存在或已归档", False
        merge_values(fault, values)

        # 1) 解析并核验巡检异常确认凭据（只认当轮已确认且数量>0）
        cid_hint = pick(
            values, "credential_id", "凭据编号", "credential_code", "credential",
            "凭据码", "巡检异常确认凭据", "凭据", "token",
        ) or fault.get("引用凭据") or fault.get("credential_id")
        cred: dict[str, Any] | None = None
        if cid_hint:
            cred = find_credential(tx, str(cid_hint))
        if cred is None:
            report = find_report(tx, values=values, hint=fault.get("关联报告id"))
            if report is not None and report.get("credential_id"):
                cred = find_credential(tx, report["credential_id"])
        if cred is None:
            return fault, (
                "提交故障引用必须携带巡检异常确认凭据（确认报告时签发的 credential_id/凭据编号）；"
                "无凭据或凭据无法核验的引用不予登记。"
            ), False

        report = tx.find("inspection", int(cred["report_id"])) if cred.get("report_id") is not None else None
        if report is None:
            return fault, f"凭据 {cred.get('credential_id')} 对应的巡检报告不存在。", False
        cur_round = report.get("current_round")
        if report.get("status") != "已确认":
            return fault, (
                f"报告 {report.get('登记编号')} 当前状态为「{report.get('status')}」，"
                "故障只接受当轮为已确认的报告。"
            ), False
        if cred.get("round") != cur_round or cred.get("credential_id") != report.get("credential_id") \
                or cred.get("status") != "有效":
            return fault, (
                f"凭据 {cred.get('credential_id')} 对应第 R{cred.get('round')} 轮，"
                f"而报告 {report.get('登记编号')} 当前采用第 R{cur_round} 轮"
                f"（凭据 {report.get('credential_id')}）；历史轮次不得用于新的故障引用，"
                "请改用当轮巡检异常确认凭据。"
            ), False
        if int(cred.get("count") or 0) <= 0:
            return fault, f"凭据 {cid_hint} 当轮异常项数为 0，不列入故障候选。", False

        round_items = cred.get("items", []) or []
        if not round_items and report.get("items"):
            round_items = report["items"]

        # 2) 解析实际引用项：必须对应当轮已确认异常
        item_hint = pick(
            values, "item_code", "调查项", "调查项目", "异常项", "异常项目", "item", "item_name",
        )
        if item_hint in (None, ""):
            slot_res_for_item = find_reservation(
                tx, fault_id=fault_id, slot_key=slot_key_of(pick(values, "调查时段", "时段") or fault.get("调查时段"))
            )
            if slot_res_for_item and slot_res_for_item.get("item_code"):
                item_hint = slot_res_for_item["item_code"]
            elif fault.get("调查项"):
                item_hint = fault.get("调查项")
        item, _ = resolve_round_item(round_items, item_hint) if item_hint else (
            round_items[0] if len(round_items) == 1 else None, round_items
        )
        if item is None:
            historical = find_historical_item(report, str(item_hint)) if item_hint else None
            if historical is not None:
                return fault, (
                    f"「{historical.get('name')}」属于报告第 R{cred['round'] - 1 if cred.get('round', 1) > 1 else 1} "
                    f"及更早轮次的登记异常，但更正后的当轮 R{cur_round} 已撤掉该项，"
                    f"旧预约/旧凭据不能再调查它；当前当轮可引用：{items_text(round_items) or '无'}。"
                ), False
            available = items_text(round_items) or "（当轮无明细）"
            return fault, (
                f"实际引用项「{item_hint}」不在报告当轮 R{cur_round} 已确认异常中；"
                f"可引用项：{available}。"
            ), False

        # 3) 时段与有效预约（同一时段唯一有效占用 + 唯一有效办结结果）
        timeslot = pick(values, "调查时段", "时段", "timeslot", "预约时段") or fault.get("调查时段")
        key = slot_key_of(timeslot)
        res = find_reservation(tx, fault_id=fault_id, slot_key=key) if key else None
        if key and res is None:
            holder = active_slot_reservation(tx, key)
            other_ref = slot_other_effective_reference(tx, key, fault_id)
            if (holder and holder.get("fault_id") != fault_id) or other_ref is not None:
                occ = holder or next(
                    (r for r in tx.wf_rows(WF_RESERVATIONS)
                     if r.get("reservation_id") == (other_ref or {}).get("reservation_id")),
                    None,
                )
                occ_no = (occ or {}).get("fault_no") or (other_ref or {}).get("fault_no")
                occ_id = (occ or {}).get("reservation_id") or (other_ref or {}).get("reservation_id")
                ref_id = (other_ref or {}).get("reference_id")
                detail = f"有效预约 {occ_id}" if occ_id else "有效办结引用"
                if ref_id:
                    detail += f"（引用 {ref_id}）"
                return fault, (
                    f"时段「{timeslot}」已被故障 {occ_no} 的{detail}占用；"
                    "任何时刻同一时段只可给一张有效预约、只产生一个有效办结结果，"
                    "本故障引用不予登记，可等待时段交回后重新分配。"
                ), False
        if key and res is not None and res.get("status") == "已交回":
            res["status"] = "有效"
            res["waiting_reason"] = None
            res.setdefault("history", []).append({"at": now_text(), "action": "引用时重新启用预约"})

        # 4) 幂等：幂等键 / 自然键（同故障+同凭据轮+同项+同时段）只留一次
        idem_key = pick(values, "idempotency_key", "幂等键", "request_id", "client_request_id")
        natural_id = f"REF-F{fault_id:03d}-R{cred['round']}-{item.get('code', 'ITEM')}"
        for existing_ref in tx.wf_rows(WF_REFERENCES):
            if idem_key and existing_ref.get("idempotency_key") == idem_key:
                _attach_reference_to_fault(fault, existing_ref)
                fault["latest_reference"] = existing_ref
                return fault, (
                    f"同一调查引用（幂等键 {idem_key}）已登记为 {existing_ref['reference_id']}，"
                    "重复提交只保留一次。"
                ), True
            if existing_ref.get("reference_id") == natural_id or (
                existing_ref.get("fault_id") == fault_id
                and existing_ref.get("credential_id") == cred["credential_id"]
                and existing_ref.get("item_code") == item.get("code")
                and existing_ref.get("slot_key") == key
            ):
                _attach_reference_to_fault(fault, existing_ref)
                fault["latest_reference"] = existing_ref
                return fault, (
                    f"同一调查引用已登记（{existing_ref['reference_id']}，报告第 R{existing_ref['round']} 轮"
                    f"「{existing_ref.get('item_name')}」），重复提交只留一次，未重复受理。"
                ), True

        # 5) 登记引用（有效办结结果）
        ref_id = natural_id
        ref = {
            "reference_id": ref_id,
            "idempotency_key": idem_key,
            "fault_id": fault_id,
            "fault_no": fault.get("登记编号"),
            "fault_title": fault.get("故障现象"),
            "report_id": report["id"],
            "report_no": report.get("登记编号"),
            "round": cred["round"],
            "credential_id": cred["credential_id"],
            "item_code": item.get("code"),
            "item_name": item.get("name"),
            "timeslot": str(timeslot) if timeslot else (res.get("timeslot") if res else None),
            "slot_key": key or (res.get("slot_key") if res else ""),
            "reservation_id": res["reservation_id"] if res else None,
            "status": "已办结",
            "effective": True,
            "created_at": now_text(),
            "remark": remark or "",
        }
        tx.wf_rows(WF_REFERENCES).append(ref)

        # 6) 预约收敛为已引用（时段仍由本故障有效持有，待实际出工）；
        #    若旧预约绑的是旧轮/报告级，按当轮凭据与实际项衔接
        if res is not None:
            res["status"] = "已引用"
            res["reference_id"] = ref_id
            res["updated_at"] = now_text()
            if res.get("credential_id") != cred["credential_id"] or res.get("item_code") != item.get("code") \
                    or res.get("round") != cred["round"] or res.get("stale"):
                res.setdefault("rebind_history", []).append(
                    {
                        "at": now_text(),
                        "from_round": res.get("round"),
                        "from_credential_id": res.get("credential_id"),
                        "from_item": res.get("item_name"),
                        "to_round": cred["round"],
                        "to_credential_id": cred["credential_id"],
                        "to_item": item.get("name"),
                        "reason": "提交实际引用时按当轮已确认异常衔接",
                    }
                )
                res["round"] = cred["round"]
                res["credential_id"] = cred["credential_id"]
                res["item_code"] = item.get("code")
                res["item_name"] = item.get("name")
                res["bind_mode"] = "项目级"
                res["stale"] = False
                res["binding_state"] = "已衔接当轮项目"
            res.setdefault("history", []).append(
                {"at": now_text(), "action": "提交故障引用", "detail": ref_id}
            )
        else:
            # 没有预先预约也允许直接引用：原子占用时段并生成预约，同样受唯一约束。
            res_id = f"RES-F{fault_id:03d}-{slot_hash(key or ref_id)}"
            res = {
                "reservation_id": res_id,
                "fault_id": fault_id,
                "fault_no": fault.get("登记编号"),
                "fault_title": fault.get("故障现象"),
                "timeslot": ref["timeslot"],
                "slot_key": ref["slot_key"],
                "report_id": report["id"],
                "report_no": report.get("登记编号"),
                "round": cred["round"],
                "credential_id": cred["credential_id"],
                "item_code": item.get("code"),
                "item_name": item.get("name"),
                "bind_mode": "项目级",
                "status": "已引用",
                "stale": False,
                "binding_state": "已引用",
                "created_at": now_text(),
                "updated_at": now_text(),
                "history": [{"at": now_text(), "action": "引用时创建预约并提交引用", "detail": ref_id}],
                "reference_id": ref_id,
            }
            tx.wf_rows(WF_RESERVATIONS).append(res)
            ref["reservation_id"] = res_id

        # 7) 两处待办回写（报告待办 + 故障待办），id 与引用/清单对齐
        inspection_todo_id = f"ITODO-{ref_id}"
        fault_todo_id = f"FTODO-{ref_id}"
        report_todo = {
            "todo_id": inspection_todo_id,
            "kind": "故障引用",
            "title": (
                f"故障 {fault.get('登记编号')} 凭凭据 {cred['credential_id']} "
                f"引用本报告第 R{cred['round']} 轮「{item.get('name')}」"
                f"（时段 {ref['timeslot'] or '未指定'}），请核对并配合调查"
            ),
            "fault_id": fault_id,
            "fault_no": fault.get("登记编号"),
            "reference_id": ref_id,
            "reservation_id": res["reservation_id"],
            "credential_id": cred["credential_id"],
            "report_round": cred["round"],
            "item_code": item.get("code"),
            "item_name": item.get("name"),
            "timeslot": ref["timeslot"],
            "status": "待核对",
            "created_at": now_text(),
        }
        fault_todo = {
            "todo_id": fault_todo_id,
            "kind": "故障引用",
            "title": (
                f"按巡检异常确认凭据 {cred['credential_id']}（报告 {report.get('登记编号')} "
                f"第 R{cred['round']} 轮）执行「{item.get('name')}」调查，"
                f"时段 {ref['timeslot'] or '未指定'}，预约 {res['reservation_id']}"
            ),
            "report_id": report["id"],
            "report_no": report.get("登记编号"),
            "reference_id": ref_id,
            "reservation_id": res["reservation_id"],
            "credential_id": cred["credential_id"],
            "report_round": cred["round"],
            "item_code": item.get("code"),
            "item_name": item.get("name"),
            "timeslot": ref["timeslot"],
            "status": "待出工",
            "created_at": now_text(),
        }
        report.setdefault("todos", [])
        if not any(t.get("todo_id") == inspection_todo_id for t in report["todos"]):
            report["todos"].append(report_todo)
        fault.setdefault("todos", [])
        if not any(t.get("todo_id") == fault_todo_id for t in fault["todos"]):
            fault["todos"].append(fault_todo)

        # 8) 记录冗余引用摘要，列表/详情直接可见
        _attach_reference_to_fault(fault, ref)
        report.setdefault("references", [])
        if not any(r.get("reference_id") == ref_id for r in report["references"]):
            report["references"].append(
                {
                    "reference_id": ref_id,
                    "fault_id": fault_id,
                    "fault_no": fault.get("登记编号"),
                    "round": cred["round"],
                    "credential_id": cred["credential_id"],
                    "item_code": item.get("code"),
                    "item_name": item.get("name"),
                    "timeslot": ref["timeslot"],
                    "reservation_id": res["reservation_id"],
                    "status": "已办结",
                    "created_at": ref["created_at"],
                }
            )
        _apply_fault_workflow_fields(
            fault,
            调查时段=ref["timeslot"] or fault.get("调查时段"),
            关联报告=report.get("登记编号"),
            关联报告id=report["id"],
            调查项=item.get("name"),
            预约编号=res["reservation_id"],
            引用凭据=cred["credential_id"],
            引用轮次=cred["round"],
            引用报告编号=report.get("登记编号"),
            引用编号=ref_id,
            引用状态="已引用办结",
            预约状态="已引用",
        )
        fault["latest_reference"] = ref
        fault["investigation_assessment"] = _assessment_for_fault(tx, fault)
        audit(tx, "reference_submitted", fault_id,
              {"reference_id": ref_id, "credential": cred["credential_id"], "item": item.get("code"),
               "slot": key, "reservation": res["reservation_id"]})
        return fault, (
            f"故障 {fault.get('登记编号')} 已凭巡检异常确认凭据 {cred['credential_id']} "
            f"（报告 {report.get('登记编号')} 第 R{cred['round']} 轮）引用「{item.get('name')}」，"
            f"引用编号 {ref_id}，预约 {res['reservation_id']}；引用结果已回写报告待办与故障待办，"
            "调查清单可对账。"
        ), True


def _attach_reference_to_fault(fault: dict[str, Any], ref: dict[str, Any]) -> None:
    refs = fault.setdefault("references", [])
    summary = {
        "reference_id": ref.get("reference_id"),
        "report_id": ref.get("report_id"),
        "report_no": ref.get("report_no"),
        "round": ref.get("round"),
        "credential_id": ref.get("credential_id"),
        "item_code": ref.get("item_code"),
        "item_name": ref.get("item_name"),
        "timeslot": ref.get("timeslot"),
        "reservation_id": ref.get("reservation_id"),
        "status": ref.get("status"),
        "created_at": ref.get("created_at"),
    }
    if not any(r.get("reference_id") == summary["reference_id"] for r in refs):
        refs.append(summary)


def rebind_reservation(
    fault_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = values or {}
    with store.transaction(["fault", "inspection"]) as tx:
        fault = tx.find("fault", fault_id)
        if fault is None:
            return None, f"故障上报 {fault_id} 不存在或已归档", False
        rid = pick(values, "reservation_id", "预约编号", "预约号")
        res = find_reservation(tx, reservation_id=str(rid)) if rid else None
        if res is None:
            key = slot_key_of(pick(values, "调查时段", "时段") or fault.get("调查时段"))
            res = find_reservation(tx, fault_id=fault_id, slot_key=key) if key else None
        if res is None or res.get("fault_id") != fault_id:
            return fault, "未找到本故障持有的有效调查预约，请先预约或提供预约编号。", False
        if res.get("status") == "已交回":
            return fault, f"预约 {res['reservation_id']} 已交回时段，不能改绑，请重新预约或重新分配。", False

        report = tx.find("inspection", int(res["report_id"])) if res.get("report_id") else None
        if report is None:
            report = find_report(tx, values=values, hint=fault.get("关联报告id"))
        if report is None:
            return fault, "预约未绑定巡检报告，无法按当轮异常改绑。", False
        cur_obj = next((r for r in report.get("rounds", []) if r.get("round") == report.get("current_round")), None)
        cur_items = (cur_obj or {}).get("items", [])
        item_hint = pick(values, "item_code", "调查项", "调查项目", "异常项", "异常项目", "item")
        item, _ = resolve_round_item(cur_items, item_hint) if item_hint else (
            cur_items[0] if len(cur_items) == 1 else None, cur_items
        )
        if item is None:
            hist = find_historical_item(report, str(item_hint)) if item_hint else None
            if hist is not None:
                return fault, (
                    f"「{hist.get('name')}」已在更正中撤掉，旧预约不能再调查它；"
                    f"当前第 R{report.get('current_round')} 轮可衔接：{items_text(cur_items) or '无'}。"
                ), False
            return fault, f"请指定要衔接的当轮保留异常项；当前可衔接：{items_text(cur_items) or '无'}。", False

        res.setdefault("rebind_history", []).append(
            {
                "at": now_text(),
                "from_round": res.get("round"),
                "from_credential_id": res.get("credential_id"),
                "from_item": res.get("item_name"),
                "to_round": report.get("current_round"),
                "to_credential_id": report.get("credential_id"),
                "to_item": item.get("name"),
                "reason": remark or values.get("reason") or "更正后撤项，预约改接当轮保留项",
            }
        )
        res["round"] = report.get("current_round")
        res["credential_id"] = report.get("credential_id")
        res["item_code"] = item.get("code")
        res["item_name"] = item.get("name")
        res["bind_mode"] = "项目级"
        res["stale"] = False
        res["binding_state"] = "已衔接当轮项目"
        res["updated_at"] = now_text()
        res.setdefault("history", []).append({"at": now_text(), "action": "改绑当轮调查项", "detail": item.get("name")})
        _apply_fault_workflow_fields(
            fault, 调查项=item.get("name"), 预约编号=res["reservation_id"], 预约状态="有效",
            关联报告=report.get("登记编号"), 关联报告id=report["id"],
        )
        fault["investigation_assessment"] = _assessment_for_fault(tx, fault)
        audit(tx, "reservation_rebind", fault_id,
              {"reservation_id": res["reservation_id"], "to_round": report.get("current_round"), "item": item.get("code")})
        return fault, (
            f"原预约 {res['reservation_id']} 已从报告第 R{res['rebind_history'][-1]['from_round']} 轮报告级绑定"
            f"衔接至第 R{report.get('current_round')} 轮「{item.get('name')}」；"
            f"时段「{res.get('timeslot')}」仍由本故障有效持有，不会再调查已撤掉的异常。"
        ), True


def release_reservation(
    fault_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = values or {}
    with store.transaction(["fault", "inspection"]) as tx:
        fault = tx.find("fault", fault_id)
        if fault is None:
            return None, f"故障上报 {fault_id} 不存在或已归档", False
        rid = pick(values, "reservation_id", "预约编号", "预约号")
        res = find_reservation(tx, reservation_id=str(rid)) if rid else None
        if res is None:
            key = slot_key_of(pick(values, "调查时段", "时段") or fault.get("调查时段"))
            res = find_reservation(tx, fault_id=fault_id, slot_key=key) if key else None
        if res is None or res.get("fault_id") != fault_id:
            return fault, "未找到本故障持有的预约，无需交回。", False
        if res.get("status") in ("已交回",):
            return fault, f"预约 {res['reservation_id']} 已是交回状态。", True
        slot_key = res.get("slot_key")
        res["status"] = "已交回"
        res["released_at"] = now_text()
        res["release_reason"] = remark or values.get("reason") or "更正后不再按原项调查，交回时段重新分配"
        res["updated_at"] = now_text()
        res.setdefault("history", []).append({"at": now_text(), "action": "交回时段", "detail": res["release_reason"]})
        _apply_fault_workflow_fields(fault, 预约状态="已交回")
        waiting = [
            r for r in tx.wf_rows(WF_RESERVATIONS)
            if r.get("slot_key") == slot_key and r.get("status") == "等待中"
        ]
        fault["investigation_assessment"] = _assessment_for_fault(tx, fault)
        audit(tx, "reservation_release", fault_id,
              {"reservation_id": res["reservation_id"], "slot": slot_key, "waiting": len(waiting)})
        names = "、".join(f"{r.get('fault_no')}({r['reservation_id']})" for r in waiting) or "无"
        return fault, (
            f"预约 {res['reservation_id']} 已交回时段「{res.get('timeslot')}」，该时段现在无有效预约；"
            f"等待重新分配的故障：{names}。可对等待方执行「重新分配时段」。"
        ), True


def reallocate_reservation(
    fault_id: int, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    values = values or {}
    with store.transaction(["fault", "inspection"]) as tx:
        fault = tx.find("fault", fault_id)
        if fault is None:
            return None, f"故障上报 {fault_id} 不存在或已归档", False
        key = slot_key_of(pick(values, "调查时段", "时段", "slot_key") or fault.get("调查时段"))
        if not key:
            return fault, "重新分配需要指定调查时段。", False
        holder = active_slot_reservation(tx, key)
        if holder and holder.get("fault_id") != fault_id:
            return fault, f"时段仍被有效预约 {holder['reservation_id']} 占用，不能重新分配给本故障。", False
        res = find_reservation(tx, fault_id=fault_id, slot_key=key)
        if res is None:
            # 直接走预约发放
            return reserve_slot(fault_id, {**values, "调查时段": pick(values, "调查时段", "时段")}, remark)
        res["status"] = "有效"
        res["waiting_reason"] = None
        res["updated_at"] = now_text()
        res.setdefault("history", []).append({"at": now_text(), "action": "重新分配为有效预约", "detail": remark or ""})
        report = tx.find("inspection", int(res["report_id"])) if res.get("report_id") else find_report(tx, values=values)
        if report is not None and report.get("current_round"):
            res["round"] = report["current_round"]
            res["credential_id"] = report.get("credential_id")
        _apply_fault_workflow_fields(fault, 调查时段=res.get("timeslot"), 预约编号=res["reservation_id"], 预约状态="有效")
        fault["investigation_assessment"] = _assessment_for_fault(tx, fault)
        audit(tx, "reservation_reallocate", fault_id, {"reservation_id": res["reservation_id"], "slot": key})
        return fault, f"时段「{res.get('timeslot')}」已重新分配，预约 {res['reservation_id']} 现为有效。", True


def fault_action(
    entry_id: int, action: str, values: dict[str, Any] | None = None, remark: str | None = None
) -> tuple[dict[str, Any] | None, str, bool]:
    action = (action or "").strip()
    if any(k in action for k in ("引用", "凭证", "凭据登记")):
        return submit_reference(entry_id, values, remark)
    if any(k in action for k in ("改绑", "衔接", "接灯光", "转到灯光", "更换调查项", "重新绑定")):
        return rebind_reservation(entry_id, values, remark)
    if any(k in action for k in ("交回", "释放", "取消预约", "退回时段")):
        return release_reservation(entry_id, values, remark)
    if any(k in action for k in ("重新分配", "改派", "分配时段", "重新安排")):
        return reallocate_reservation(entry_id, values, remark)
    if any(k in action for k in ("预约", "预留", "占时段", "申请时段", "约调查", "安排调查")):
        return reserve_slot(entry_id, values, remark)
    if any(k in action for k in ("调查状态", "查询调查", "调查情况", "调查清单", "评估", "协同状态")):
        assessment = fault_assessment(entry_id)
        if assessment is None:
            return None, f"故障上报 {entry_id} 不存在或已归档", False
        fault = store.find("fault", entry_id)
        return fault, f"故障 {fault.get('登记编号')} 调查协同状态已生成（可预约 {assessment['can_schedule_now']}）。", True
    if action in ("确认故障",) or ("确认" in action and "提交" not in action and "撤回" not in action):
        return confirm_fault(entry_id)
    if "提交" in action:
        return _simple_status(entry_id, "fault", "提交确认", "待确认", "故障上报")
    if "撤回" in action:
        return _simple_status(entry_id, "fault", "撤回记录", "已撤回", "故障上报")
    return None, f"动作「{action}」不属于故障上报可执行范围", False


def confirm_fault(entry_id: int) -> tuple[dict[str, Any] | None, str, bool]:
    """保留原有“确认故障触发部件不足警告”的领域行为。"""
    with store.transaction(["fault"]) as tx:
        entry = tx.find("fault", entry_id)
        if entry is None:
            return None, f"故障上报 {entry_id} 不存在或已归档", False
        warnings: list[str] = []
        for s in tx.rows("sparepart"):
            if s.get("status") == "已确认":
                try:
                    qty = int(s.get("现有数量", 0))
                    safety = int(s.get("安全存量", 0) or 0)
                except (TypeError, ValueError):
                    continue
                if qty < safety:
                    warnings.append(str(s.get("备件名称", "未知")))
        if warnings:
            entry["附注"] = f"{entry.get('附注', '')} [部件不足: {','.join(warnings)}]"
        entry["abnormal"] = True
        entry["status"] = "已确认"
        entry["pending"] = False
        audit(tx, "confirm_fault", entry_id, {"low_spare": warnings})
        return entry, f"故障上报已确认" + (f"；部件不足警告：{','.join(warnings)}" if warnings else ""), True


# ---------------------------------------------------------------------------
# 调查清单读模型与对账
# ---------------------------------------------------------------------------


def snapshot() -> dict[str, Any]:
    credentials = store.wf_rows(WF_CREDENTIALS)
    reservations = store.wf_rows(WF_RESERVATIONS)
    references = store.wf_rows(WF_REFERENCES)
    inspections = store.rows("inspection")
    faults = store.rows("fault")
    fault_by_id = {f["id"]: f for f in faults}
    report_by_id = {r["id"]: r for r in inspections}

    res_by_id = {r.get("reservation_id"): r for r in reservations}
    investigations: list[dict[str, Any]] = []
    seen_ref_rows: set[str] = set()

    # 1) 每条故障引用对应清单一行（引用是真正的办结来源，保证不遗漏）
    for ref in references:
        res = res_by_id.get(ref.get("reservation_id")) if ref.get("reservation_id") else None
        fault = fault_by_id.get(ref.get("fault_id")) if ref.get("fault_id") is not None else None
        report = report_by_id.get(ref.get("report_id")) if ref.get("report_id") is not None else None
        ref_id = ref.get("reference_id")
        seen_ref_rows.add(ref_id)
        investigations.append(
            {
                "调查编号": ref_id,
                "调查时段": ref.get("timeslot") or (res or {}).get("timeslot") or "",
                "故障编号": ref.get("fault_no") or (fault or {}).get("登记编号") or "",
                "故障现象": ref.get("fault_title") or (fault or {}).get("故障现象") or "",
                "报告编号": ref.get("report_no") or (report or {}).get("登记编号") or "",
                "报告轮次": f"R{ref.get('round')}" if ref.get("round") else "",
                "凭据编号": ref.get("credential_id") or "",
                "调查项目": ref.get("item_name") or "",
                "预约编号": ref.get("reservation_id") or "",
                "预约状态": (res or {}).get("status") or ("已引用" if ref.get("reservation_id") else ""),
                "引用编号": ref_id,
                "引用状态": ref.get("status"),
                "对账状态": "一致",
                "_reservation_id": ref.get("reservation_id"),
                "_reference_id": ref_id,
                "_fault_id": ref.get("fault_id"),
                "_report_id": ref.get("report_id"),
                "_stale": bool((res or {}).get("stale")),
            }
        )

    # 2) 没有引用的预约（等待中/有效/已交回）也在清单中体现为预约行
    cited_res_ids = {r.get("reservation_id") for r in references if r.get("reservation_id")}
    for res in reservations:
        if res.get("reservation_id") in cited_res_ids or res.get("reference_id"):
            continue
        fault = fault_by_id.get(res.get("fault_id")) if res.get("fault_id") is not None else None
        report = report_by_id.get(res.get("report_id")) if res.get("report_id") is not None else None
        investigations.append(
            {
                "调查编号": res.get("reservation_id"),
                "调查时段": res.get("timeslot") or "",
                "故障编号": res.get("fault_no") or (fault or {}).get("登记编号") or "",
                "故障现象": res.get("fault_title") or (fault or {}).get("故障现象") or "",
                "报告编号": res.get("report_no") or (report or {}).get("登记编号") or "",
                "报告轮次": f"R{res.get('round')}" if res.get("round") else "",
                "凭据编号": res.get("credential_id") or "",
                "调查项目": res.get("item_name") or ("报告级(未选单项)" if res.get("bind_mode") == "报告级" else ""),
                "预约编号": res.get("reservation_id"),
                "预约状态": res.get("status"),
                "引用编号": "",
                "引用状态": "",
                "对账状态": "待引用" if res.get("status") == "有效" else "一致",
                "_reservation_id": res.get("reservation_id"),
                "_reference_id": None,
                "_fault_id": res.get("fault_id"),
                "_report_id": res.get("report_id"),
                "_stale": bool(res.get("stale")),
            }
        )

    inspection_todos = [
        t for report in inspections for t in report.get("todos", []) if t.get("kind") == "故障引用"
    ]
    fault_todos = [
        t for fault in faults for t in fault.get("todos", []) if t.get("kind") == "故障引用"
    ]

    ref_ids = {r.get("reference_id") for r in references}
    itodo_refs = {t.get("reference_id") for t in inspection_todos}
    ftodo_refs = {t.get("reference_id") for t in fault_todos}
    mismatches: list[str] = []
    if ref_ids != itodo_refs:
        mismatches.append(f"报告待办引用集合 {sorted(x for x in itodo_refs if x)} 与引用记录 {sorted(x for x in ref_ids if x)} 不一致")
    if ref_ids != ftodo_refs:
        mismatches.append(f"故障待办引用集合 {sorted(x for x in ftodo_refs if x)} 与引用记录 {sorted(x for x in ref_ids if x)} 不一致")
    for ref in references:
        if not any(t.get("todo_id") == f"ITODO-{ref['reference_id']}" for t in inspection_todos):
            mismatches.append(f"引用 {ref['reference_id']} 缺少报告待办")
        if not any(t.get("todo_id") == f"FTODO-{ref['reference_id']}" for t in fault_todos):
            mismatches.append(f"引用 {ref['reference_id']} 缺少故障待办")

    active_slots: dict[str, int] = {}
    for res in reservations:
        if res.get("status") in ("有效", "已引用"):
            key = res.get("slot_key", "")
            active_slots[key] = active_slots.get(key, 0) + 1
    double_booked = [k for k, n in active_slots.items() if n > 1 and k]

    # 故障候选：仅“当前轮已确认且异常项数>0”的报告及其当轮凭据/异常项。
    fault_candidates = []
    for report in inspections:
        if report.get("status") != "已确认" or not report.get("current_round"):
            continue
        cur = next((r for r in report.get("rounds", []) if r.get("round") == report.get("current_round")), None)
        count = int((cur or {}).get("count") or report.get("count_value") or 0)
        if count <= 0:
            continue
        fault_candidates.append(
            {
                "report_id": report["id"],
                "report_no": report.get("登记编号"),
                "round": report.get("current_round"),
                "credential_id": report.get("credential_id"),
                "count": count,
                "items": (cur or {}).get("items", []) or report.get("items", []),
                "route": report.get("巡检路线"),
            }
        )

    return {
        "investigations": investigations,
        "fault_candidates": fault_candidates,
        "credentials": credentials,
        "reservations": reservations,
        "references": references,
        "inspection_todos": inspection_todos,
        "fault_todos": fault_todos,
        "reconciliation": {
            "credential_count": len(credentials),
            "active_reservation_count": sum(1 for r in reservations if r.get("status") == "有效"),
            "waiting_reservation_count": sum(1 for r in reservations if r.get("status") == "等待中"),
            "released_reservation_count": sum(1 for r in reservations if r.get("status") == "已交回"),
            "reference_count": len(references),
            "valid_completed_reference_count": sum(1 for r in references if r.get("effective") and r.get("status") == "已办结"),
            "inspection_todo_count": len(inspection_todos),
            "fault_todo_count": len(fault_todos),
            "double_booked_slots": double_booked,
            "mismatches": mismatches,
            "reconciled": not mismatches and not double_booked,
        },
    }


def verify_credential(credential_id: str) -> dict[str, Any]:
    with store.transaction(["inspection"]) as tx:
        cred = find_credential(tx, credential_id)
        if cred is None:
            return {"credential_id": credential_id, "valid": False, "reason": "凭据不存在"}
        report = tx.find("inspection", int(cred["report_id"])) if cred.get("report_id") is not None else None
        reasons: list[str] = []
        valid = True
        if report is None:
            valid = False
            reasons.append("对应报告不存在")
        else:
            if report.get("status") != "已确认":
                valid = False
                reasons.append(f"报告状态为 {report.get('status')}")
            if cred.get("round") != report.get("current_round"):
                valid = False
                reasons.append(f"凭据轮次 R{cred.get('round')} 不是当前轮 R{report.get('current_round')}")
            if cred.get("status") != "有效":
                valid = False
                reasons.append(f"凭据状态为 {cred.get('status')}")
            if int(cred.get("count") or 0) <= 0:
                valid = False
                reasons.append("当轮异常项数为 0")
        return {
            "credential": cred,
            "report": report,
            "valid": valid,
            "reasons": reasons,
            "message": "凭据可用于故障引用" if valid else "；".join(reasons),
        }
