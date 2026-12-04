"""SQLite v2 per-period quota ledger.

The v1 database keeps quota configuration as JSON rows in ``modules``: one row
per quota name with a single ``剩余额度`` counter.  The v2 ledger splits that
counter into one record per (quota name, period), keeps the original raw
values from the legacy row for reconciliation, and records every deduction in
an append-only idempotent ledger.

Legacy values are parsed leniently where that is safe (``"3"`` and ``3`` both
mean three) and strictly where it matters: a period that cannot be resolved is
imported but marked unverified, so leases refuse to occupy it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re
import sqlite3
import time
from typing import Any


SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quota_name TEXT NOT NULL,
    period TEXT NOT NULL,
    period_raw TEXT,
    period_type_raw TEXT,
    max_calls_raw TEXT,
    remaining_raw TEXT,
    opening INTEGER,
    available INTEGER,
    used INTEGER,
    verified INTEGER NOT NULL DEFAULT 0,
    parse_error TEXT,
    source TEXT NOT NULL DEFAULT 'legacy-json',
    mirrored_remaining TEXT,
    migrated_at TEXT,
    updated_at TEXT,
    UNIQUE (quota_name, period)
);
CREATE TABLE IF NOT EXISTS quota_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_id INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    lease_id INTEGER,
    lease_code TEXT,
    delta INTEGER NOT NULL,
    available_after INTEGER,
    source TEXT NOT NULL DEFAULT 'lease',
    created_at TEXT NOT NULL,
    UNIQUE (period_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_quota_ledger_period ON quota_ledger(period_id);
"""


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    # Upgrade a database that already has the v2 tables from an earlier build.
    columns = {row[1] for row in db.execute("PRAGMA table_info(quota_periods)")}
    if "mirrored_remaining" not in columns:
        db.execute("ALTER TABLE quota_periods ADD COLUMN mirrored_remaining TEXT")
    if "opening" not in columns:
        db.execute("ALTER TABLE quota_periods ADD COLUMN opening INTEGER")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ---------------------------------------------------------------------------
# Legacy value parsing
# ---------------------------------------------------------------------------

_QUARTER = re.compile(r"^(?P<year>\d{4})-?Q(?P<quarter>[1-4])$", re.IGNORECASE)
_QUARTER_TOKEN = re.compile(r"^Q(?P<number>\d+)$", re.IGNORECASE)
_DATE = re.compile(
    r"^(?P<year>\d{4})(?:[-/.](?P<month>\d{1,2})(?:[-/.](?P<day>\d{1,2}))?)?$"
)
_CN_DATE = re.compile(
    r"^(?P<year>\d{4})年(?:(?P<month>\d{1,2})月(?:(?P<day>\d{1,2})日)?)?$"
)
_COMPACT_DATE = re.compile(r"^(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})?$")
_CYCLE_NUMBER = re.compile(r"^第?\s*(?P<number>\d+)\s*(期|周期|季度|cycle)?$", re.IGNORECASE)


def normalize_period(value: Any) -> tuple[str | None, str | None]:
    """Return ``(canonical period, error)`` for a legacy ``周期类型`` value.

    Accepted shapes: whole numbers (``"202610"``, ``35``), years/months/days
    (``"2026"``, ``"2026-10"``, ``"2026/10"``, ``"2026-10-01"``), compact
    dates (``"202610"``, ``"20261001"``), quarters (``"2026-Q4"``, ``"Q35"``),
    cycle numbers (``"第35期"``) and the equivalent Chinese date notation.
    Anything else is unresolvable.
    """
    if value is None:
        return None, "周期为空"
    if isinstance(value, bool):
        return None, "周期值无法解析"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            return None, f"周期「{value}」不是整数"
        number = int(value)
        if number < 0:
            return None, f"周期「{value}」不能为负数"
        return str(number), None

    text = str(value).strip()
    if not text:
        return None, "周期为空"
    if text.isdigit():
        return str(int(text)), None

    match = _QUARTER.match(text)
    if match:
        return f"{int(match['year']):04d}-Q{int(match['quarter'])}", None

    match = _QUARTER_TOKEN.match(text)
    if match:
        return f"Q{int(match['number'])}", None

    match = _CYCLE_NUMBER.match(text)
    if match:
        return str(int(match["number"])), None

    match = _DATE.match(text) or _CN_DATE.match(text) or _COMPACT_DATE.match(text)
    if match:
        year = int(match["year"])
        month_text = match.groupdict().get("month")
        day_text = match.groupdict().get("day")
        if not month_text:
            return str(year), None
        month = int(month_text)
        if not 1 <= month <= 12:
            return None, f"周期「{text}」的月份不合法"
        if not day_text:
            return f"{year:04d}-{month:02d}", None
        try:
            date(year, month, int(day_text))
        except ValueError:
            return None, f"周期「{text}」的日期不合法"
        return f"{year:04d}-{month:02d}-{int(day_text):02d}", None

    return None, f"周期「{text}」无法解析"


def parse_amount(value: Any) -> tuple[int | None, str | None]:
    """Parse a legacy quota amount, preserving the raw value at the call site."""
    if value is None:
        return None, "额度为空"
    if isinstance(value, bool):
        return None, "额度值无法解析"
    if isinstance(value, int):
        return value, None if value >= 0 else "额度不能为负数"
    if isinstance(value, float):
        if value.is_integer():
            return int(value), None
        return None, f"额度「{value}」不是整数"
    text = str(value).strip()
    if not text:
        return None, "额度为空"
    try:
        number = int(text, 10)
    except ValueError:
        try:
            float_number = float(text)
        except ValueError:
            return None, f"额度「{text}」无法解析"
        if not float_number.is_integer():
            return None, f"额度「{text}」不是整数"
        number = int(float_number)
    if number < 0:
        return None, f"额度「{text}」不能为负数"
    return number, None


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _row_for_period(db: sqlite3.Connection, quota_name: str, period: str):
    return db.execute(
        "SELECT * FROM quota_periods WHERE quota_name=? AND period=?",
        (quota_name, period),
    ).fetchone()


def ensure_period_record(
    db: sqlite3.Connection,
    *,
    quota_name: str,
    period_raw: Any,
    period_type_raw: Any,
    max_calls_raw: Any,
    remaining_raw: Any,
    source: str = "legacy-json",
) -> tuple[dict[str, Any], bool]:
    """Create (or reuse) the v2 record for one legacy quota row.

    Returns ``(record, created)``.  Re-running for the same (name, period)
    returns the existing record and never appends a second period row.

    ``mirrored_remaining`` records the last balance this ledger wrote to the
    legacy row.  If the JSON row now differs, another writer (the old process
    during the switch-over) changed it, and the ledger adopts that value.
    """
    canonical, period_error = normalize_period(period_raw)
    key = canonical if canonical is not None else str(period_raw or "").strip()
    verified = canonical is not None
    errors: list[str] = []
    if period_error:
        errors.append(period_error)

    remaining, remaining_error = parse_amount(remaining_raw)
    if remaining_error:
        verified = False
        errors.append(remaining_error)
    max_calls, _ = parse_amount(max_calls_raw)
    # ``最大调用`` only feeds the derived usage figure; a missing or odd
    # maximum must not invalidate an otherwise usable remaining balance.
    opening = max_calls if (verified and max_calls is not None) else (
        remaining if verified else None
    )
    used = opening - remaining if (opening is not None and remaining is not None) else None
    raw_text = None if remaining_raw is None else str(remaining_raw)
    now = _now()

    existing_row = _row_for_period(db, quota_name, key)
    if existing_row is not None:
        existing = dict(existing_row)
        if (
            existing.get("verified")
            and raw_text is not None
            and raw_text != existing.get("mirrored_remaining")
        ):
            # Balance was changed outside the v2 ledger (old process write):
            # adopt the legacy row, which already accounts for that deduction.
            refreshed = remaining if remaining is not None else existing.get("available")
            opened = existing.get("opening")
            if opened is None and max_calls is not None:
                opened = max_calls
            db.execute(
                "UPDATE quota_periods SET available=?, used=?, opening=?,"
                " remaining_raw=?, mirrored_remaining=?, updated_at=? WHERE id=?",
                (
                    refreshed,
                    opened - refreshed if (opened is not None and refreshed is not None) else None,
                    opened,
                    raw_text,
                    raw_text,
                    now,
                    existing["id"],
                ),
            )
            existing.update(
                available=refreshed,
                used=opened - refreshed if (opened is not None and refreshed is not None) else None,
                opening=opened,
                remaining_raw=raw_text,
                mirrored_remaining=raw_text,
                updated_at=now,
            )
        return existing, False

    db.execute(
        """
        INSERT INTO quota_periods
            (quota_name, period, period_raw, period_type_raw, max_calls_raw,
             remaining_raw, opening, available, used, verified, parse_error,
             source, mirrored_remaining, migrated_at, updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT (quota_name, period) DO NOTHING
        """,
        (
            quota_name,
            key,
            None if period_raw is None else str(period_raw),
            None if period_type_raw is None else str(period_type_raw),
            None if max_calls_raw is None else str(max_calls_raw),
            raw_text,
            opening,
            remaining if verified else None,
            used,
            1 if verified else 0,
            "；".join(errors) or None,
            source,
            raw_text,
            now,
            now,
        ),
    )
    row = _row_for_period(db, quota_name, key)
    return (dict(row) if row is not None else {}), True


def mirror_legacy_row(
    db: sqlite3.Connection, row: dict[str, Any], record: dict[str, Any]
) -> None:
    """Publish the ledger figures back onto the v1 JSON row for old readers."""
    row["配额记录编号"] = record["id"]
    row["配额周期"] = record["period"]
    row["原始剩余额度"] = record.get("remaining_raw")
    if not record.get("verified"):
        row["当前可用"] = None
        row["已用额度"] = None
        return
    available = record.get("available")
    row["剩余额度"] = None if available is None else str(available)
    row["当前可用"] = available
    row["已用额度"] = record.get("used")
    # Remember what we wrote so a later sync can tell our own write from an
    # external (old-process) update of the same JSON row.
    mirrored = row["剩余额度"]
    if mirrored != record.get("mirrored_remaining"):
        db.execute(
            "UPDATE quota_periods SET mirrored_remaining=? WHERE id=?",
            (mirrored, record["id"]),
        )
        record["mirrored_remaining"] = mirrored


def migrate_legacy_quota(
    db: sqlite3.Connection,
    quota_rows: list[dict[str, Any]],
    lease_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Import v1 quota rows into the v2 ledger; safe to call repeatedly.

    Existing lease rows are registered in the ledger with ``delta 0`` so a
    registration made by the old process is visible to, and deduplicated
    against, the new process during the switch-over.  The v1 quota rows are
    updated in place with the period-record id and the reconciled balance.
    """
    report = {
        "created": 0,
        "reused": 0,
        "verified": 0,
        "unverified": 0,
        "backfilled_leases": 0,
        "periods": [],
    }
    name_to_period: dict[str, tuple[str, dict[str, Any]]] = {}
    verified_names: set[str] = set()
    for row in quota_rows:
        quota_name = str(row.get("配额名称") or "").strip()
        if not quota_name:
            continue
        record, created = ensure_period_record(
            db,
            quota_name=quota_name,
            period_raw=row.get("周期类型"),
            period_type_raw=row.get("周期类型"),
            max_calls_raw=row.get("最大调用"),
            remaining_raw=row.get("剩余额度"),
        )
        if not record:
            continue
        report["created" if created else "reused"] += 1
        report["verified" if record.get("verified") else "unverified"] += 1
        mirror_legacy_row(db, row, record)
        name_to_period.setdefault(quota_name, (record["period"], record))
        if record.get("verified"):
            verified_names.add(quota_name)
        report["periods"].append(
            {
                "id": record["id"],
                "配额名称": quota_name,
                "周期": record["period"],
                "周期原始值": record.get("period_raw"),
                "原始剩余额度": record.get("remaining_raw"),
                "实际余额": record.get("available"),
                "已用额度": record.get("used"),
                "已核对": bool(record.get("verified")),
                "核对说明": record.get("parse_error"),
            }
        )

    for lease in lease_rows:
        task_type = str(lease.get("任务类型") or "").strip()
        # Only a verified period gets a ledger entry; an unverified legacy
        # period must never appear to own a lease.
        if task_type not in verified_names or task_type not in name_to_period:
            continue
        period, record = name_to_period[task_type]
        if lease.get("配额记录编号") and str(lease.get("配额周期") or "") == period:
            continue
        request_id = str(
            lease.get("请求编号") or lease.get("租约编号") or ""
        ).strip()
        if not request_id:
            continue
        existing = db.execute(
            "SELECT * FROM quota_ledger WHERE period_id=? AND request_id=?",
            (record["id"], request_id),
        ).fetchone()
        if existing is not None:
            ledger = dict(existing)
        else:
            cursor = db.execute(
                """
                INSERT INTO quota_ledger
                    (period_id, request_id, lease_id, lease_code, delta,
                     available_after, source, created_at)
                VALUES (?,?,?,?,0,?,?,?)
                """,
                (
                    record["id"],
                    request_id,
                    lease.get("id"),
                    lease.get("租约编号"),
                    record.get("available"),
                    "legacy-lease",
                    _now(),
                ),
            )
            ledger = {
                "id": cursor.lastrowid,
                "delta": 0,
                "available_after": record.get("available"),
            }
            report["backfilled_leases"] += 1
        lease["配额记录编号"] = record["id"]
        lease["配额周期"] = record["period"]
        if not lease.get("配额登记编号"):
            lease["配额登记编号"] = ledger["id"]
    return report


def sync_legacy_quota(db: sqlite3.Connection) -> dict[str, Any]:
    """Run the migration against the current v1 snapshots of quota and lease."""
    from app.store import store

    return migrate_legacy_quota(db, store.rows("quota"), store.rows("lease"))


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------


@dataclass
class Reservation:
    status: str  # allocated | duplicate | exhausted | rejected | no_config
    record: dict[str, Any] | None = None
    ledger: dict[str, Any] | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("allocated", "duplicate", "no_config")


def allocate_quota(
    db: sqlite3.Connection,
    *,
    task_type: str,
    request_id: str,
    lease_id: int | None,
    lease_code: str | None,
) -> Reservation:
    """Atomically deduct one unit for ``(task_type, request_id)``.

    The caller must hold an immediate transaction covering the ``quota`` and
    ``lease`` module snapshots.  The ledger's unique key makes a retried
    request reuse the original reservation instead of charging twice.
    """
    from app.store import store

    quota_row = next(
        (row for row in store.rows("quota")
         if str(row.get("配额名称") or "").strip() == task_type),
        None,
    )
    if quota_row is None:
        return Reservation(status="no_config", message="未配置该任务类型的配额")

    canonical, period_error = normalize_period(quota_row.get("周期类型"))
    key = canonical if canonical is not None else str(quota_row.get("周期类型") or "").strip()
    # Import this exact row first so an old process's raw (possibly string)
    # remaining balance is reconciled before anything is deducted.
    record_row = ensure_period_record(
        db,
        quota_name=task_type,
        period_raw=quota_row.get("周期类型"),
        period_type_raw=quota_row.get("周期类型"),
        max_calls_raw=quota_row.get("最大调用"),
        remaining_raw=quota_row.get("剩余额度"),
    )[0]
    if not record_row:
        return Reservation(
            status="rejected",
            message=f"配额周期「{quota_row.get('周期类型')}」未通过迁移核对，未占用额度",
        )
    record = dict(record_row)
    if not record.get("verified"):
        reason = record.get("parse_error") or period_error or "周期记录未核对"
        return Reservation(
            status="rejected",
            record=record,
            message=f"配额周期「{record.get('period_raw')}」未通过迁移核对，未占用额度：{reason}",
        )

    # Register a lease the old process wrote after startup, so a request it
    # already served is recognised as handled instead of being charged again.
    # The caller's new lease row is already in the snapshot, so skip it and
    # only look at registrations that predate the current allocation.
    for old_lease in store.rows("lease"):
        if lease_id is not None and old_lease.get("id") == lease_id:
            continue
        old_request = str(
            old_lease.get("请求编号") or old_lease.get("租约编号") or ""
        ).strip()
        if old_request != request_id or str(old_lease.get("任务类型") or "").strip() != task_type:
            continue
        if not db.execute(
            "SELECT 1 FROM quota_ledger WHERE period_id=? AND request_id=?",
            (record["id"], request_id),
        ).fetchone():
            db.execute(
                """
                INSERT INTO quota_ledger
                    (period_id, request_id, lease_id, lease_code, delta,
                     available_after, source, created_at)
                VALUES (?,?,?,?,0,?,?,?)
                """,
                (record["id"], request_id, old_lease.get("id"),
                 old_lease.get("租约编号"), record.get("available"),
                 "legacy-lease", _now()),
            )
        old_lease.setdefault("配额记录编号", record["id"])
        old_lease.setdefault("配额周期", record["period"])
        old_lease.setdefault(
            "配额登记编号",
            db.execute(
                "SELECT id FROM quota_ledger WHERE period_id=? AND request_id=?",
                (record["id"], request_id),
            ).fetchone()[0],
        )
        break

    prior_row = db.execute(
        "SELECT * FROM quota_ledger WHERE period_id=? AND request_id=?",
        (record["id"], request_id),
    ).fetchone()
    if prior_row is not None:
        # The ledger already handled this request; publish the reconciled
        # figures (including any balance adopted from the old process) back to
        # the legacy row without charging again.
        mirror_legacy_row(db, quota_row, record)
        return Reservation(
            status="duplicate",
            record=record,
            ledger=dict(prior_row),
            message="该申请已受理，未重复扣减额度",
        )

    available = record.get("available")
    if available is None or int(available) <= 0:
        mirror_legacy_row(db, quota_row, record)
        return Reservation(status="exhausted", record=record, message="配额已用完")

    remaining_after = int(available) - 1
    opening = record.get("opening")
    if opening is not None:
        used_after = int(opening) - remaining_after
    else:
        used_after = int(record.get("used") or 0) + 1
    now = _now()
    db.execute(
        "UPDATE quota_periods SET available=?, used=?, updated_at=? WHERE id=?",
        (remaining_after, used_after, now, record["id"]),
    )
    cursor = db.execute(
        """
        INSERT INTO quota_ledger
            (period_id, request_id, lease_id, lease_code, delta,
             available_after, source, created_at)
        VALUES (?,?,?,?,?,?,?,?)
        """,
        (record["id"], request_id, lease_id, lease_code, -1,
         remaining_after, "lease", now),
    )
    ledger = db.execute(
        "SELECT * FROM quota_ledger WHERE id=?", (cursor.lastrowid,)
    ).fetchone()
    record["available"] = remaining_after
    record["used"] = used_after
    record["updated_at"] = now
    mirror_legacy_row(db, quota_row, record)
    return Reservation(
        status="allocated",
        record=record,
        ledger=dict(ledger) if ledger else None,
        message=f"已扣减额度，当前可用 {remaining_after}",
    )
