"""Durable module records; a write transaction holds its snapshot through validation.

除了 ``modules`` 表（每个业务模块一份 JSON 记录），还提供
``workflow_collection`` 表存放跨模块的巡检异常确认凭据、调查预约、
故障引用等流程集合。``transaction`` 允许一个业务动作在同一个
``BEGIN IMMEDIATE`` 事务里同时读写多个模块快照与流程集合，
并发提交由 SQLite 写锁串行化，配合业务唯一键保证只产生一条有效结果。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from app.seed import SEED_ROWS

WORKFLOW_TABLE = "workflow_collection"

#: 跨模块流程集合名，统一在这里登记，便于初始化与快照读取。
WF_CREDENTIALS = "credentials"
WF_RESERVATIONS = "reservations"
WF_REFERENCES = "references"
WF_AUDIT = "audit_log"
WF_COLLECTIONS = [WF_CREDENTIALS, WF_RESERVATIONS, WF_REFERENCES, WF_AUDIT]


class Tx:
    """一次写事务内的可读可写快照。"""

    def __init__(
        self,
        db: sqlite3.Connection,
        records_by_module: dict[str, list[dict[str, Any]]],
        wf: dict[str, list[dict[str, Any]]],
    ):
        self.db = db
        self.records_by_module = records_by_module
        self.wf = wf

    def rows(self, module: str) -> list[dict[str, Any]]:
        if module in self.records_by_module:
            return self.records_by_module[module]
        return Store.read(self.db, module)

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        return next((row for row in self.rows(module) if row.get("id") == entry_id), None)

    def wf_rows(self, name: str) -> list[dict[str, Any]]:
        return self.wf.setdefault(name, [])


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # active token: (db, records_by_module)
        self.active: ContextVar[tuple[sqlite3.Connection, dict[str, list[dict[str, Any]]]] | None] = (
            ContextVar("workbench_transaction", default=None)
        )
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.execute(
                f"CREATE TABLE IF NOT EXISTS {WORKFLOW_TABLE} "
                "(name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )
            db.executemany(
                f"INSERT OR IGNORE INTO {WORKFLOW_TABLE} VALUES (?,?)",
                [(name, "[]") for name in WF_COLLECTIONS],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @staticmethod
    def read(db: sqlite3.Connection, module: str) -> list[dict[str, Any]]:
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    @staticmethod
    def read_wf(db: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
        row = db.execute(
            f"SELECT records FROM {WORKFLOW_TABLE} WHERE name=?", (name,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    @contextmanager
    def transaction(
        self,
        modules: tuple[str, ...] | list[str] = (),
        wf_collections: tuple[str, ...] | list[str] = WF_COLLECTIONS,
    ) -> Iterator[Tx]:
        """开启一个立即写事务，加载并在退出时写回指定模块与流程集合。"""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                f"CREATE TABLE IF NOT EXISTS {WORKFLOW_TABLE} "
                "(name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            records = {module: self.read(db, module) for module in modules}
            wf = {name: self.read_wf(db, name) for name in wf_collections}
            token = self.active.set((db, records))
            try:
                yield Tx(db, records, wf)
                for module, rows in records.items():
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(rows, ensure_ascii=False), module),
                    )
                for name, rows in wf.items():
                    db.execute(
                        f"INSERT INTO {WORKFLOW_TABLE}(name, records) VALUES (?,?) "
                        "ON CONFLICT(name) DO UPDATE SET records=excluded.records",
                        (name, json.dumps(rows, ensure_ascii=False)),
                    )
                db.commit()
            finally:
                self.active.reset(token)

    @contextmanager
    def edit(self, module: str):
        """单模块写事务，保持旧调用方 ``with store.edit(module)`` 用法不变。"""
        with self.transaction([module]) as tx:
            yield tx

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module: str) -> list[dict[str, Any]]:
        active = self.active.get()
        if active is not None:
            db, records = active
            if module in records:
                return records[module]
            return self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def wf_rows(self, name: str) -> list[dict[str, Any]]:
        """事务外读取流程集合（只读场景）。"""
        with closing(self.connect()) as db:
            return self.read_wf(db, name)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
