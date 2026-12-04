"""租约分配领域服务：登记时按逐周期配额记录办理额度占用。

实际扣额在 SQLite v2 台账（``quota_periods`` / ``quota_ledger``）中完成，
与租约行同一事务提交；同一请求编号重复提交只保留一条扣额记录。
"""
from __future__ import annotations

from app.quota_ledger import allocate_quota
from app.services.base import BaseModuleService
from app.store import store


class LeaseService(BaseModuleService):
    TRANSACTION_MODULES = ("quota",)

    def _new_entry(self, values):
        entry, problems = super()._new_entry(values)
        if entry is None:
            return entry, problems
        request_id = (
            str(values.get("请求编号") or "").strip()
            or str(entry.get("租约编号") or "").strip()
            or f"lease-{entry['id']}"
        )
        entry["请求编号"] = request_id
        db = store.active.get()[0]
        reservation = allocate_quota(
            db,
            task_type=str(entry.get("任务类型") or "").strip(),
            request_id=request_id,
            lease_id=entry["id"],
            lease_code=entry.get("租约编号"),
        )
        if reservation.record:
            entry["配额记录编号"] = reservation.record["id"]
            entry["配额周期"] = reservation.record["period"]
            entry["原始剩余额度"] = reservation.record.get("remaining_raw")
            entry["当前可用"] = reservation.record.get("available")
        if reservation.ledger:
            entry["配额登记编号"] = reservation.ledger["id"]
            entry["扣减额度"] = (
                reservation.ledger["delta"]
                if reservation.status == "allocated"
                else 0
            )
        if not reservation.ok:
            return None, [reservation.message]

        entry["配额占用"] = (
            "已受理（重复提交，不重复扣额）"
            if reservation.status == "duplicate"
            else "已受理（未配置配额）"
            if reservation.status == "no_config"
            else "已扣减"
        )
        if reservation.status == "allocated":
            self.last_create_message = f"租约已登记，{reservation.message}"
        elif reservation.status == "duplicate":
            self.last_create_message = "租约已登记；该申请已受理，未重复扣减额度"
        else:
            self.last_create_message = "未配置该任务类型的配额，租约已登记但未占用额度"
        if reservation.status == "no_config":
            entry["附注"] = "未配置该任务类型的配额，未占用额度"
        return entry, []

    def after_action(self, entry, action):
        if action == "回收确认" or entry.get("status") == "已撤回":
            dr = store.rows("deadletter")
            did = max((int(r.get("id", 0)) for r in dr), default=0) + 1
            dr.append({"id": did, "死信编号": f"DL-{entry['id']}",
                "原始队列": entry.get("任务类型", ""), "失败原因": "租约超时未确认",
                "重投次数": 0, "负责人": entry.get("负责人", ""), "附注": "",
                "status": "草稿", "pending": True, "abnormal": True,
                "配额登记编号": entry.get("配额登记编号")})
    MODULE = "lease"
    ENTITY = "租约"
    OPERATION_TERM = "租约确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注",
                   "请求编号", "配额记录编号", "配额周期", "配额登记编号",
                   "原始剩余额度", "当前可用", "扣减额度"]
    # Quota fields above are derived from the ledger, never taken from input.
    INPUT_FIELDS = ["租约编号", "任务类型", "分配时间", "过期时间", "负责人", "附注"]
    REQUIRED_FIELDS = ["租约编号", "任务类型", "分配时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"租约确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
