"""SQLite persistence for the 9 core entities plus prototype support tables.

Schema follows models/framework/database-er.puml and class-domain-model.puml.
Money is stored as integer fen (cents) to avoid floating-point error.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
UPLOAD_DIR = ROOT / "uploads"
DB_PATH = DATA_DIR / "shunshoudai.db"

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def now() -> datetime:
    return datetime.now(TZ)


def iso(dt: datetime | None = None) -> str:
    value = dt or now()
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ)
    return value.astimezone(TZ).isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or os.urandom(8).hex()
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, _digest = stored.split("$", 1)
    except ValueError:
        return False
    return hash_password(password, salt) == stored


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
        _conn.execute("PRAGMA journal_mode = WAL")
    return _conn


@contextmanager
def transaction():
    conn = connect()
    with _lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def query(sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    with _lock:
        return list(connect().execute(sql, params).fetchall())


def query_one(sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
    with _lock:
        return connect().execute(sql, params).fetchone()


def execute(sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
    with _lock:
        return connect().execute(sql, params)


SCHEMA = """
CREATE TABLE IF NOT EXISTS building (
  building_id TEXT PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL CHECK (status IN ('enabled', 'disabled')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS student (
  user_id TEXT PRIMARY KEY,
  building_id TEXT REFERENCES building(building_id),
  name TEXT NOT NULL,
  campus_account TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  phone TEXT NOT NULL,
  verify_status TEXT NOT NULL CHECK (verify_status IN ('unverified', 'reviewing', 'verified', 'rejected')),
  reject_remark TEXT,
  available_balance_cents INTEGER NOT NULL DEFAULT 0,
  claimed_building_id TEXT,
  binding_completed INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin (
  admin_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  employee_no TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('enabled', 'disabled'))
);

CREATE TABLE IF NOT EXISTS take_order (
  order_id TEXT PRIMARY KEY,
  publisher_id TEXT NOT NULL REFERENCES student(user_id),
  taker_id TEXT REFERENCES student(user_id),
  building_id TEXT NOT NULL REFERENCES building(building_id),
  pickup_point TEXT NOT NULL,
  pickup_proof TEXT NOT NULL,
  dorm_room TEXT NOT NULL,
  target_floor TEXT NOT NULL,
  reward_cents INTEGER NOT NULL,
  accept_time_limit_minutes INTEGER NOT NULL,
  published_at TEXT NOT NULL,
  accept_deadline TEXT NOT NULL,
  status TEXT NOT NULL,
  escrow_status TEXT NOT NULL,
  delivery_photo_url TEXT,
  last_status_changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS withdraw (
  withdraw_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES student(user_id),
  amount_cents INTEGER NOT NULL,
  pay_method TEXT NOT NULL,
  pay_account TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('processing', 'paid', 'failed')),
  external_no TEXT,
  fail_reason TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS status_log (
  log_id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL REFERENCES take_order(order_id),
  from_status TEXT,
  to_status TEXT NOT NULL,
  operator_type TEXT NOT NULL CHECK (operator_type IN ('student', 'admin', 'system')),
  operator_id TEXT,
  created_at TEXT NOT NULL,
  remark TEXT,
  delivery_photo_url TEXT
);

CREATE TABLE IF NOT EXISTS fund_flow (
  flow_id TEXT PRIMARY KEY,
  owner_user_id TEXT NOT NULL REFERENCES student(user_id),
  order_id TEXT REFERENCES take_order(order_id),
  withdraw_id TEXT REFERENCES withdraw(withdraw_id),
  type TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  external_txn_no TEXT,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  adjust_admin_id TEXT REFERENCES admin(admin_id),
  remark TEXT
);

CREATE TABLE IF NOT EXISTS appeal (
  appeal_id TEXT PRIMARY KEY,
  order_id TEXT NOT NULL UNIQUE REFERENCES take_order(order_id),
  resolver_id TEXT REFERENCES admin(admin_id),
  reason TEXT NOT NULL,
  description TEXT NOT NULL,
  attachments TEXT,
  status TEXT NOT NULL CHECK (status IN ('processing', 'awaiting_supplement', 'resolved')),
  resolution TEXT,
  resolved_at TEXT,
  resolution_reason TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notify_log (
  notify_id TEXT PRIMARY KEY,
  receiver_id TEXT NOT NULL REFERENCES student(user_id),
  order_id TEXT REFERENCES take_order(order_id),
  type TEXT NOT NULL,
  channel TEXT NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  send_result TEXT NOT NULL,
  jump_path TEXT,
  is_read INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS appeal_supplement (
  supplement_id TEXT PRIMARY KEY,
  appeal_id TEXT NOT NULL REFERENCES appeal(appeal_id),
  submitter_id TEXT NOT NULL,
  party_role TEXT NOT NULL,
  statement TEXT NOT NULL,
  attachments TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_record (
  record_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  action TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  request_hash TEXT,
  response_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(user_id, action, idem_key)
);

CREATE TABLE IF NOT EXISTS audit_log (
  audit_id TEXT PRIMARY KEY,
  actor_id TEXT,
  actor_role TEXT,
  action TEXT NOT NULL,
  target TEXT,
  path TEXT,
  detail TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recharge_order (
  recharge_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES student(user_id),
  amount_cents INTEGER NOT NULL,
  status TEXT NOT NULL,
  external_txn_no TEXT UNIQUE,
  created_at TEXT NOT NULL,
  paid_at TEXT
);

CREATE TABLE IF NOT EXISTS uploaded_file (
  file_id TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL,
  purpose TEXT NOT NULL,
  url TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS async_task (
  task_id TEXT PRIMARY KEY,
  task_type TEXT NOT NULL CHECK (task_type IN ('refund_retry', 'settle_retry', 'notify_retry')),
  biz_id TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'processing', 'succeeded', 'failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_run_at TEXT NOT NULL,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_order_pool ON take_order(building_id, status, accept_deadline);
CREATE INDEX IF NOT EXISTS idx_order_publisher ON take_order(publisher_id, published_at);
CREATE INDEX IF NOT EXISTS idx_order_taker ON take_order(taker_id, published_at);
CREATE INDEX IF NOT EXISTS idx_flow_owner ON fund_flow(owner_user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_notify_receiver ON notify_log(receiver_id, created_at);
CREATE INDEX IF NOT EXISTS idx_async_task_due ON async_task(status, next_run_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_flow_external_txn ON fund_flow(external_txn_no) WHERE external_txn_no IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_withdraw_external_no ON withdraw(external_no) WHERE external_no IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_timeout_notify_once ON notify_log(order_id) WHERE type='timeout_closed' AND order_id IS NOT NULL;
"""


def init_schema() -> None:
    conn = connect()
    with _lock:
        conn.executescript(SCHEMA)
        student_cols = {row["name"] for row in conn.execute("PRAGMA table_info(student)").fetchall()}
        if "reject_remark" not in student_cols:
            conn.execute("ALTER TABLE student ADD COLUMN reject_remark TEXT")
        idem_cols = {row["name"] for row in conn.execute("PRAGMA table_info(idempotency_record)").fetchall()}
        if "request_hash" not in idem_cols:
            conn.execute("ALTER TABLE idempotency_record ADD COLUMN request_hash TEXT")


def seed_if_empty() -> None:
    row = query_one("SELECT COUNT(*) AS n FROM building")
    if row and row["n"] > 0:
        return
    ts = iso()
    buildings = [
        ("bld_py3", "朋园3号楼"),
        ("bld_py5", "朋园5号楼"),
        ("bld_py7", "朋园7号楼"),
    ]
    with transaction() as conn:
        for bid, name in buildings:
            conn.execute(
                "INSERT INTO building(building_id, name, status, created_at, updated_at) VALUES (?, ?, 'enabled', ?, ?)",
                (bid, name, ts, ts),
            )
        students = [
            ("stu_zhang", "bld_py3", "张三", "20230001", "13800008001", "verified", 3000, 1),
            ("stu_li", "bld_py3", "李四", "20230002", "13800008002", "verified", 1000, 1),
            ("stu_wang", "bld_py5", "王五", "20230003", "13800008003", "verified", 2000, 1),
            ("stu_zhao", None, "赵六", "20230004", "13800008004", "reviewing", 0, 0),
            ("stu_sun", "bld_py7", "孙七", "20230005", "13800008005", "verified", 1500, 0),
        ]
        for uid, bid, name, account, phone, status, balance, bound in students:
            conn.execute(
                """INSERT INTO student(user_id, building_id, name, campus_account, password_hash, phone,
                   verify_status, available_balance_cents, claimed_building_id, binding_completed, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (uid, bid, name, account, hash_password("123456"), phone, status, balance, bid, bound, ts),
            )
            if balance:
                conn.execute(
                    """INSERT INTO fund_flow(flow_id, owner_user_id, order_id, withdraw_id, type, amount_cents,
                       external_txn_no, status, created_at, adjust_admin_id, remark)
                       VALUES (?, ?, NULL, NULL, 'recharge', ?, ?, 'success', ?, NULL, ?)""",
                    (new_id("flow"), uid, balance, f"SEED-{account}", ts, "演示初始充值"),
                )
        conn.execute(
            "INSERT INTO admin(admin_id, name, employee_no, password_hash, status) VALUES (?, ?, ?, ?, 'enabled')",
            ("adm_001", "平台管理员", "A001", hash_password("admin123")),
        )


def close_connection() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def reset_database() -> None:
    close_connection()
    with _lock:
        if DB_PATH.exists():
            DB_PATH.unlink()
        wal = Path(str(DB_PATH) + "-wal")
        shm = Path(str(DB_PATH) + "-shm")
        if wal.exists():
            wal.unlink()
        if shm.exists():
            shm.unlink()
    init_schema()
    seed_if_empty()
