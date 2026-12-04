"""配额配置领域服务：v1 配额行是配置视图，SQLite v2 逐周期记录才是实际台账。

存量行迁移后保留原始周期值与原始额度值；台账编号回写存量行，使新旧读取都能
追到同一条周期记录。调度员可通过 ``usage`` 查看每个周期的原始值与当前可用值。
"""
from __future__ import annotations

from app.quota_ledger import (
    ensure_period_record,
    sync_legacy_quota,
)
from app.services.base import BaseModuleService
from app.store import store


class QuotaService(BaseModuleService):
    MODULE = "quota"
    ENTITY = "配额"
    OPERATION_TERM = "配额确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["配额名称", "周期类型", "最大调用", "剩余额度", "负责人", "附注",
                   "配额记录编号", "配额周期", "原始剩余额度", "当前可用", "已用额度"]
    INPUT_FIELDS = ["配额名称", "周期类型", "最大调用", "剩余额度", "负责人", "附注"]
    REQUIRED_FIELDS = ["配额名称", "周期类型", "最大调用"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"配额确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values):
        # Legacy databases accept any raw period/amount text.  A value the
        # ledger cannot resolve is still stored, but imported as unverified so
        # leases refuse to occupy it.
        entry, problems = super()._create_entry(values)
        if entry is None:
            return entry, problems
        with store.transaction(self.MODULE, "lease"):
            record, _ = ensure_period_record(
                store.active.get()[0],
                quota_name=str(entry.get("配额名称") or "").strip(),
                period_raw=entry.get("周期类型"),
                period_type_raw=entry.get("周期类型"),
                max_calls_raw=entry.get("最大调用"),
                remaining_raw=entry.get("剩余额度"),
                source="quota-register",
            )
            entry["配额记录编号"] = record.get("id")
            entry["配额周期"] = record.get("period")
            entry["原始剩余额度"] = record.get("remaining_raw")
            entry["当前可用"] = record.get("available") if record.get("verified") else None
            entry["已用额度"] = record.get("used") if record.get("verified") else None
            if not record.get("verified"):
                entry["abnormal"] = True
                entry["附注"] = (
                    f"周期未通过迁移核对：{record.get('parse_error') or '无法解析'}"
                )
        return entry, []

    def _run_action(self, entry_id, action):
        result = super()._run_action(entry_id, action)
        if result[0] is not None:
            with store.transaction(self.MODULE, "lease"):
                sync_legacy_quota(store.active.get()[0])
        return result

    def usage(self, entry_id: int) -> dict | None:
        """调度员视角：原周期用量与当前可用值，附存量原始值。"""
        row = store.find(self.MODULE, entry_id)
        if row is None:
            return None
        with store.transaction(self.MODULE, "lease"):
            db = store.active.get()[0]
            sync_legacy_quota(db)
            records = db.execute(
                "SELECT * FROM quota_periods WHERE quota_name=? ORDER BY id",
                (str(row.get("配额名称") or "").strip(),),
            ).fetchall()
        periods = [
            {
                "台账编号": record["id"],
                "周期": record["period"],
                "周期原始值": record["period_raw"],
                "原始剩余额度": record["remaining_raw"],
                "当前可用": record["available"],
                "已用额度": record["used"],
                "已核对": bool(record["verified"]),
                "核对说明": record["parse_error"],
            }
            for record in records
        ]
        return {"配额记录编号": row.get("配额记录编号"), "periods": periods}
