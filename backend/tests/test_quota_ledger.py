"""配额周期迁移与租约占用的验收测试。

覆盖：存量 Q35 字符串额度、原始值保留、幂等迁移、并发/重复登记唯一扣额、
未核对周期拒绝占用且不返回成功、健康周期正常办理、新旧读取同一台账编号。
"""
from __future__ import annotations

import json

import pytest

from app.quota_ledger import migrate_legacy_quota, normalize_period, parse_amount
from app.services import SERVICES
from app.store import Store, store as default_store


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Point the shared store at a fresh database and reset the services."""
    db_path = tmp_path / "quota-v2.sqlite3"
    from app import store as store_module

    fresh = Store(path=db_path)
    monkeypatch.setattr(store_module, "store", fresh)
    # Services import ``store`` by name at call time in most paths, but a few
    # helpers captured the module-level object.  Rebind the references too.
    import app.quota_ledger as ledger_module
    import app.services.base as base_module
    import app.services.quota as quota_module
    import app.services.lease as lease_module

    monkeypatch.setattr(base_module, "store", fresh)
    monkeypatch.setattr(quota_module, "store", fresh)
    monkeypatch.setattr(lease_module, "store", fresh)

    quota_svc = SERVICES["quota"]
    lease_svc = SERVICES["lease"]
    return fresh, quota_svc, lease_svc


def _replace_rows(db_store: Store, module: str, rows: list[dict]) -> None:
    with db_store.edit(module):
        current = db_store.rows(module)
        current.clear()
        current.extend(rows)


def _legacy_q35(db_store: Store) -> None:
    _replace_rows(
        db_store,
        "quota",
        [
            {
                "id": 1, "status": "已确认", "pending": False, "abnormal": False,
                "配额名称": "Q35", "周期类型": "2026-Q4", "最大调用": "10",
                "剩余额度": "3", "负责人": "旧进程", "附注": "存量周期",
            },
            {
                "id": 2, "status": "已确认", "pending": False, "abnormal": False,
                "配额名称": "坏周期", "周期类型": "无法解析的值", "最大调用": "4",
                "剩余额度": "2", "负责人": "旧进程", "附注": "",
            },
            {
                "id": 3, "status": "已确认", "pending": False, "abnormal": False,
                "配额名称": "健康周期", "周期类型": "2026-12", "最大调用": "8",
                "剩余额度": "5", "负责人": "调度员", "附注": "",
            },
        ],
    )
    _replace_rows(
        db_store,
        "lease",
        [
            {
                "id": 1, "租约编号": "LEG-1", "任务类型": "Q35",
                "分配时间": "2026-11-01", "status": "已确认", "pending": False,
                "abnormal": False, "负责人": "旧进程", "附注": "",
            }
        ],
    )


def test_legacy_q35_raw_value_and_balance(env):
    db_store, quota_svc, _ = env
    _legacy_q35(db_store)
    with db_store.transaction("quota", "lease"):
        report = migrate_legacy_quota(
            db_store.active.get()[0], db_store.rows("quota"), db_store.rows("lease")
        )
    period = next(p for p in report["periods"] if p["配额名称"] == "Q35")
    assert period["周期原始值"] == "2026-Q4"
    assert period["原始剩余额度"] == "3"
    assert period["实际余额"] == 3
    assert period["已核对"] is True
    assert period["已用额度"] == 7  # 最大调用 10 - 剩余 3
    # Legacy row still exposes its original raw value and the reconciled one.
    q35_row = next(r for r in db_store.rows("quota") if r["配额名称"] == "Q35")
    assert q35_row["原始剩余额度"] == "3"
    assert q35_row["剩余额度"] == "3"
    assert q35_row["当前可用"] == 3


def test_repeat_migration_does_not_add_second_period(env):
    db_store, _, _ = env
    _legacy_q35(db_store)
    with db_store.transaction("quota", "lease"):
        db = db_store.active.get()[0]
        first = migrate_legacy_quota(db, db_store.rows("quota"), db_store.rows("lease"))
        second = migrate_legacy_quota(db, db_store.rows("quota"), db_store.rows("lease"))
        count = db.execute(
            "SELECT COUNT(*) FROM quota_periods WHERE quota_name='Q35'"
        ).fetchone()[0]
    assert count == 1
    assert first["created"] > second["created"]
    assert second["backfilled_leases"] == 0


def test_two_identical_registrations_deduct_once(env):
    db_store, quota_svc, lease_svc = env
    _legacy_q35(db_store)
    with db_store.transaction("quota", "lease"):
        migrate_legacy_quota(db_store.active.get()[0], db_store.rows("quota"),
                             db_store.rows("lease"))

    payload = {
        "租约编号": "L-REQ-1", "任务类型": "Q35", "分配时间": "2026-12-04",
        "负责人": "调度员",
    }
    first, _ = lease_svc.create_entry(dict(payload))
    second, _ = lease_svc.create_entry(dict(payload))

    assert first["配额登记编号"] == second["配额登记编号"]
    assert first["配额登记编号"] is not None
    assert first["当前可用"] == 2
    assert second["当前可用"] == 2  # second submission did not deduct again
    assert first["扣减额度"] == -1
    assert second["扣减额度"] == 0  # duplicate ledger row is delta 0 replay

    q35_row = next(r for r in db_store.rows("quota") if r["配额名称"] == "Q35")
    assert q35_row["剩余额度"] == "2"
    assert q35_row["当前可用"] == 2

    with db_store.transaction("quota"):
        db = db_store.active.get()[0]
        ledger = db.execute(
            "SELECT delta FROM quota_ledger WHERE period_id=? AND source='lease' ORDER BY id",
            (first["配额记录编号"],),
        ).fetchall()
        assert [r[0] for r in ledger] == [-1]


def test_unparseable_period_never_returns_occupancy(env):
    db_store, _, lease_svc = env
    _legacy_q35(db_store)
    entry, problems = lease_svc.create_entry(
        {"租约编号": "L-BAD", "任务类型": "坏周期", "分配时间": "2026-12-04"}
    )
    assert entry is None
    assert problems and "未通过迁移核对" in problems[0]
    assert "未占用额度" in problems[0]


def test_healthy_period_still_allocates(env):
    db_store, _, lease_svc = env
    _legacy_q35(db_store)
    entry, problems = lease_svc.create_entry(
        {"租约编号": "L-OK", "任务类型": "健康周期", "分配时间": "2026-12-04"}
    )
    assert entry is not None and not problems
    assert entry["配额登记编号"] is not None
    assert entry["当前可用"] == 4


def test_usage_reports_original_and_current(env):
    db_store, quota_svc, lease_svc = env
    _legacy_q35(db_store)
    entry, _ = lease_svc.create_entry(
        {"租约编号": "L-U", "任务类型": "Q35", "分配时间": "2026-12-04"}
    )
    usage = quota_svc.usage(1)
    q35 = next(p for p in usage["periods"] if p["周期"] == "2026-Q4")
    assert q35["原始剩余额度"] == "3"
    assert q35["当前可用"] == 2
    assert q35["已用额度"] == 8
    assert q35["周期原始值"] == "2026-Q4"
    assert entry["当前可用"] == 2
    # Old and new readers must resolve to the same ledger/period id.
    assert usage["配额记录编号"] == entry["配额记录编号"] == q35["台账编号"]
    assert entry["配额登记编号"] is not None


def test_parsers():
    assert normalize_period("2026-Q4") == ("2026-Q4", None)
    assert normalize_period("2026/10") == ("2026-10", None)
    assert normalize_period("202610") == ("202610", None)
    assert normalize_period(35) == ("35", None)
    assert normalize_period("第35期") == ("35", None)
    assert normalize_period("无法解析")[1]
    assert parse_amount("3") == (3, None)
    assert parse_amount(" 3 ") == (3, None)
    assert parse_amount("3.0") == (3, None)
    assert parse_amount(3) == (3, None)
    assert parse_amount("abc")[1]
    assert parse_amount(-1)[1]


def test_old_process_write_is_adopted_then_deduped(env):
    """During the switch-over the old process keeps writing the JSON balance."""
    db_store, quota_svc, lease_svc = env
    _legacy_q35(db_store)
    with db_store.transaction("quota", "lease"):
        migrate_legacy_quota(db_store.active.get()[0], db_store.rows("quota"),
                             db_store.rows("lease"))
    # The old process deducts once in its own JSON row (3 -> 2) and records
    # the request it served.
    with db_store.edit("quota"):
        row = next(r for r in db_store.rows("quota") if r["配额名称"] == "Q35")
        assert row["剩余额度"] == "3"
        row["剩余额度"] = "2"
    with db_store.edit("lease"):
        db_store.rows("lease").append(
            {"id": 9, "租约编号": "OLD-REQ", "任务类型": "Q35",
             "分配时间": "2026-12-01", "status": "已确认", "pending": False,
             "abnormal": False}
        )

    # The new version sees the same request again: it must not charge again.
    entry, problems = lease_svc.create_entry(
        {"租约编号": "OLD-REQ", "任务类型": "Q35", "分配时间": "2026-12-01"}
    )
    assert entry is not None and not problems
    assert entry["扣减额度"] == 0
    q35 = next(r for r in db_store.rows("quota") if r["配额名称"] == "Q35")
    assert q35["当前可用"] == 2
    usage = quota_svc.usage(1)
    period = usage["periods"][0]
    assert period["当前可用"] == 2
    assert period["已用额度"] == 8


def test_concurrent_identical_requests_deduct_once(env):
    import threading

    db_store, _, lease_svc = env
    _replace_rows(
        db_store,
        "quota",
        [{"id": 1, "status": "已确认", "pending": False, "abnormal": False,
          "配额名称": "并发", "周期类型": "2026-12", "最大调用": "20",
          "剩余额度": "20", "负责人": "调度员", "附注": ""}],
    )
    results = []
    errors = []

    def submit():
        try:
            entry, problems = lease_svc.create_entry(
                {"租约编号": "SAME", "任务类型": "并发", "分配时间": "2026-12-04"}
            )
            results.append((entry, problems))
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    assert all(entry is not None for entry, _ in results)
    with db_store.transaction("quota"):
        db = db_store.active.get()[0]
        ledgers = db.execute(
            "SELECT delta FROM quota_ledger WHERE request_id='SAME'"
        ).fetchall()
        period = db.execute(
            "SELECT available, used FROM quota_periods WHERE quota_name='并发'"
        ).fetchone()
    assert [row[0] for row in ledgers] == [-1]
    assert tuple(period) == (19, 1)
