"""Durable module records; a write transaction holds its snapshot through validation.

Besides the v1 JSON module rows (``modules``), the same SQLite file carries the
v2 quota ledger (``quota_periods`` / ``quota_ledger``).  A transaction can span
several modules and the v2 tables so a lease registration and its quota
deduction commit atomically.
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.quota_ledger import ensure_schema
from app.seed import SEED_ROWS


class Store:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(
            path or os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active: ContextVar[tuple[sqlite3.Connection, dict[str, list]] | None] = (
            ContextVar("workbench_transaction", default=None)
        )
        self.initialize()

    def initialize(self) -> None:
        """Create the v1/v2 schema and load the demo rows into an empty database."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            ensure_schema(db)
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def transaction(self, *modules: str):
        """Open one immediate write transaction and yield its connection.

        The listed module snapshots are loaded once and written back on a clean
        exit.  ``store.rows()`` inside the block sees those snapshots, so a
        service can validate one module and mutate others atomically.  Nested
        calls join the already-open transaction instead of opening a second one
        (SQLite would deadlock on the write lock).
        """
        active = self.active.get()
        if active is not None:
            db, cache = active
            for module in modules:
                if module not in cache:
                    cache[module] = self.read(db, module)
            yield db
            return
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            cache = {module: self.read(db, module) for module in modules}
            token = self.active.set((db, cache))
            try:
                yield db
                for module, records in cache.items():
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(records, ensure_ascii=False), module),
                    )
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                self.active.reset(token)

    @contextmanager
    def edit(self, module):
        with self.transaction(module):
            yield

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, cache = active
            if module in cache:
                return cache[module]
            return self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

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
