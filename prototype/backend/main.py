"""「顺手带」原型后端。

模块划分对齐 models/framework/architecture-overview.puml：
认证与楼栋绑定 / 订单与履约 / 资金与钱包 / 申诉与仲裁 / 通知与消息 / 管理治理 / 公共支撑 / 后台任务。
接口路径与字段对齐 doc/openapi.yaml 与 doc/接口文档初稿.md。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from common import (
    REQUEST_ID,
    STATUS_LABEL,
    TERMINAL,
    TOKEN_TTL,
    ApiError,
    bearer_token,
    cents_to_yuan,
    decode_token,
    envelope,
    error_response,
    issue_token,
    mask_name,
    mask_phone,
    ok,
    remaining_seconds,
    request_id,
    require_idempotency,
    settlement_status,
    sign_payment_body,
    signed_yuan,
    status_group,
    verify_payment_signature,
    yuan_to_cents,
)
from db import (
    UPLOAD_DIR,
    execute,
    init_schema,
    iso,
    new_id,
    now,
    parse_iso,
    query,
    query_one,
    reset_database,
    seed_if_empty,
    transaction,
    verify_password,
    hash_password,
)

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
(FRONTEND / "student").mkdir(parents=True, exist_ok=True)
(FRONTEND / "admin").mkdir(parents=True, exist_ok=True)
REWARD_MIN, REWARD_MAX = 100, 2000
TIME_LIMIT_MIN, TIME_LIMIT_MAX = 1, 120
RECHARGE_MAX = 20000
WITHDRAW_MIN = 100
PHONE_RE = re.compile(r"^[0-9-]{7,20}$")
INT_STR_RE = re.compile(r"^[+-]?\d+$")
VALID_ORDER_STATUSES = set(STATUS_LABEL.keys())
VALID_STATUS_GROUPS = {"in_progress", "pending_confirmation", "history"}
VALID_PERSPECTIVES = {"published", "accepted"}
ASYNC_TASK_MAX_ATTEMPTS = 5
TIMEOUT_SCAN_SECONDS = 5


class PaymentChannelError(Exception):
    """Raised when an external payment/escrow channel times out or fails."""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_schema()
    seed_if_empty()
    task = asyncio.create_task(timeout_worker())
    yield
    task.cancel()


app = FastAPI(title="顺手带原型", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(ApiError)
async def handle_api_error(request: Request, exc: ApiError):
    return error_response(exc, getattr(request.state, "request_id", None))


@app.exception_handler(RequestValidationError)
async def handle_validation_error(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content=envelope(10001, "请求参数校验失败", {"errors": exc.errors()}, getattr(request.state, "request_id", None)),
    )


@app.exception_handler(StarletteHTTPException)
async def handle_http_error(request: Request, exc: StarletteHTTPException):
    code = 10100 if exc.status_code == 404 else 10001
    return JSONResponse(
        status_code=exc.status_code,
        content=envelope(code, str(exc.detail), None, getattr(request.state, "request_id", None)),
    )


@app.exception_handler(Exception)
async def handle_unexpected_error(request: Request, _exc: Exception):
    return JSONResponse(
        status_code=500,
        content=envelope(90001, "服务内部异常", None, getattr(request.state, "request_id", None)),
    )


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    rid = request_id()
    request.state.request_id = rid
    token = REQUEST_ID.set(rid)
    try:
        response = await call_next(request)
    finally:
        REQUEST_ID.reset(token)
    response.headers["X-Request-Id"] = rid
    return response


async def read_json(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:
        raise ApiError(400, 10001, "请求体不是合法 JSON") from exc
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ApiError(400, 10001, "请求体必须是 JSON 对象")
    return body


async def read_optional_json(request: Request) -> dict:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ApiError(400, 10001, "请求体不是合法 JSON") from exc
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ApiError(400, 10001, "请求体必须是 JSON 对象")
    return body


def row_dict(row) -> dict:
    return dict(row) if row is not None else {}


def audit(actor_id: str | None, role: str | None, action: str, target: str | None, path: str, detail: str = "") -> None:
    execute(
        """INSERT INTO audit_log(audit_id, actor_id, actor_role, action, target, path, detail, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (new_id("aud"), actor_id, role, action, target, path, detail, iso()),
    )


def hash_request_payload(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_idempotency(user_id: str, action: str, key: str, req_hash: str | None = None) -> dict | None:
    row = query_one(
        "SELECT response_json, request_hash FROM idempotency_record WHERE user_id=? AND action=? AND idem_key=?",
        (user_id, action, key),
    )
    if not row:
        return None
    stored_hash = row["request_hash"]
    if req_hash and stored_hash and stored_hash != req_hash:
        raise ApiError(409, 30009, "幂等键冲突：相同 Idempotency-Key 不能用于不同请求参数")
    return json.loads(row["response_json"])


def save_idempotency(conn, user_id: str, action: str, key: str, payload: dict, req_hash: str | None = None) -> None:
    conn.execute(
        """INSERT INTO idempotency_record(record_id, user_id, action, idem_key, request_hash, response_json, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (new_id("idem"), user_id, action, key, req_hash, json.dumps(payload, ensure_ascii=False), iso()),
    )


def current_student(request: Request, *, bound: bool = False, new_trade: bool = False) -> dict:
    payload = decode_token(bearer_token(request))
    if payload.get("role") != "student":
        raise ApiError(403, 20100, "学生令牌才能访问该接口")
    student = query_one("SELECT * FROM student WHERE user_id=?", (payload["sub"],))
    if not student:
        raise ApiError(401, 20001, "学生账号不存在")
    data = dict(student)
    if new_trade:
        ensure_new_trade(data)
    elif bound:
        ensure_bound_account(data)
    return data


def current_admin(request: Request) -> dict:
    payload = decode_token(bearer_token(request))
    if payload.get("role") != "admin":
        raise ApiError(403, 20100, "管理员令牌才能访问该接口")
    admin = query_one("SELECT * FROM admin WHERE admin_id=?", (payload["sub"],))
    if not admin:
        raise ApiError(401, 20001, "管理员账号不存在")
    if admin["status"] != "enabled":
        raise ApiError(403, 20101, "管理员账号已停用")
    return dict(admin)


def building_of(building_id: str | None) -> dict | None:
    if not building_id:
        return None
    row = query_one("SELECT * FROM building WHERE building_id=?", (building_id,))
    return dict(row) if row else None


def ensure_bound_account(student: dict) -> None:
    if student["verify_status"] != "verified":
        raise ApiError(403, 20102, "账号尚未通过认证，请等待管理员审核")
    if not student["binding_completed"] or not student["building_id"]:
        raise ApiError(403, 20103, "尚未绑定楼栋，请先完成楼栋绑定")


def ensure_new_trade(student: dict) -> None:
    ensure_bound_account(student)
    building = building_of(student["building_id"])
    if not building or building["status"] != "enabled":
        raise ApiError(422, 60001, "当前楼栋未开放代取或已停用，不能新发布或新接单")


def resolve_operator_masked(operator_type: str, operator_id: str | None, conn=None) -> str:
    if operator_type == "system":
        return "系统"
    if operator_type == "admin":
        if operator_id:
            sql = "SELECT name FROM admin WHERE admin_id=?"
            row = conn.execute(sql, (operator_id,)).fetchone() if conn is not None else query_one(sql, (operator_id,))
            if row and row["name"]:
                return row["name"]
        return "平台管理员"
    if operator_type == "student":
        if operator_id:
            sql = "SELECT name FROM student WHERE user_id=?"
            row = conn.execute(sql, (operator_id,)).fetchone() if conn is not None else query_one(sql, (operator_id,))
            if row and row["name"]:
                return mask_name(row["name"])
        return "同学"
    return mask_name(operator_id or operator_type)


def status_log_view(row) -> dict | None:
    if not row:
        return None
    return {
        "log_id": row["log_id"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "operator_type": row["operator_type"],
        "operator_masked": resolve_operator_masked(row["operator_type"], row["operator_id"]),
        "created_at": row["created_at"],
        "remark": row["remark"],
        "delivery_photo_url": row["delivery_photo_url"],
    }


def require_owned_file(url: str, owner_id: str, purpose: str) -> str:
    match = FILE_URL_RE.match((url or "").strip())
    if not match:
        raise ApiError(422, 10008, "附件地址必须是本人通过上传接口获得的站内文件")
    rec = query_one("SELECT * FROM uploaded_file WHERE file_id=?", (match.group(1),))
    if not rec or rec["owner_id"] != owner_id or rec["purpose"] != purpose or rec["url"] != url.strip():
        raise ApiError(422, 10008, "附件不存在、用途不符或不属于当前用户")
    return rec["url"]


def require_owned_files(urls, owner_id: str, purpose: str) -> list[str]:
    if urls is None:
        return []
    if not isinstance(urls, list) or len(urls) > 9:
        raise ApiError(422, 10008, "证据列表最多 9 项")
    return [require_owned_file(str(item), owner_id, purpose) for item in urls]


def can_access_file(file_row: dict, role: str, actor_id: str) -> bool:
    if role == "admin":
        return True
    if file_row["owner_id"] == actor_id:
        return True
    url = file_row["url"]
    if file_row["purpose"] == "delivery_photo":
        order = query_one("SELECT * FROM take_order WHERE delivery_photo_url=?", (url,))
        return bool(order and actor_id in {order["publisher_id"], order["taker_id"]})
    if file_row["purpose"] == "appeal_evidence":
        appeals = query("SELECT * FROM appeal")
        for appeal in appeals:
            urls = json.loads(appeal["attachments"] or "[]")
            if url not in urls:
                continue
            order = query_one("SELECT * FROM take_order WHERE order_id=?", (appeal["order_id"],))
            if order and actor_id in {order["publisher_id"], order["taker_id"]}:
                return True
        supplements = query("SELECT * FROM appeal_supplement")
        for item in supplements:
            urls = json.loads(item["attachments"] or "[]")
            if url not in urls:
                continue
            appeal = query_one("SELECT * FROM appeal WHERE appeal_id=?", (item["appeal_id"],))
            order = query_one("SELECT * FROM take_order WHERE order_id=?", (appeal["order_id"],)) if appeal else None
            if order and actor_id in {order["publisher_id"], order["taker_id"]}:
                return True
    return False


def _audit_in_tx(conn, actor_id: str | None, role: str | None, action: str, target: str | None,
                 path: str, detail: str = "") -> None:
    conn.execute(
        """INSERT INTO audit_log(audit_id, actor_id, actor_role, action, target, path, detail, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (new_id("aud"), actor_id, role, action, target, path, detail, iso()),
    )


class NotificationDispatcher:
    """Notification dispatcher aligned with FR-16 / UC-16 subscribe-message + in-app fallback."""

    def send_wechat_subscribe(self, receiver_id: str, ntype: str, title: str,
                              content: str, jump_path: str) -> tuple[bool, str | None]:
        return False, "未授权微信订阅消息，自动降级为站内信"

    def dispatch(self, conn, receiver_id: str, ntype: str, title: str, content: str,
                 order_id: str | None = None) -> dict:
        jump_path = f"/orders/{order_id}" if order_id else "/notifications"
        channel = "in_app"
        send_result = "degraded"
        reason: str | None = None
        try:
            ok_sent, fail_reason = self.send_wechat_subscribe(receiver_id, ntype, title, content, jump_path)
            if ok_sent:
                channel = "wechat_subscribe"
                send_result = "success"
            else:
                reason = fail_reason or "微信订阅消息未送达，降级为站内信"
        except Exception as exc:
            reason = f"微信订阅消息异常，降级为站内信：{exc}"
        notify_id = new_id("ntf")
        ts = iso()
        conn.execute(
            """INSERT INTO notify_log(notify_id, receiver_id, order_id, type, channel, title, content,
               send_result, jump_path, is_read, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            (notify_id, receiver_id, order_id, ntype, channel, title, content, send_result, jump_path, ts),
        )
        if send_result != "success":
            _audit_in_tx(conn, "system", "system", "notify_degraded", order_id or receiver_id,
                         jump_path, reason or "degraded")
        return {
            "notify_id": notify_id,
            "channel": channel,
            "send_result": send_result,
            "jump_path": jump_path,
        }


notification_dispatcher = NotificationDispatcher()


def notify(conn, receiver_id: str, ntype: str, title: str, content: str, order_id: str | None = None) -> dict:
    return notification_dispatcher.dispatch(conn, receiver_id, ntype, title, content, order_id)


def add_status_log(conn, order_id: str, from_status: str | None, to_status: str, operator_type: str,
                   operator_id: str | None, remark: str | None = None, photo: str | None = None) -> dict:
    log_id = new_id("slog")
    ts = iso()
    conn.execute(
        """INSERT INTO status_log(log_id, order_id, from_status, to_status, operator_type, operator_id,
           created_at, remark, delivery_photo_url) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (log_id, order_id, from_status, to_status, operator_type, operator_id, ts, remark, photo),
    )
    return {
        "log_id": log_id,
        "from_status": from_status,
        "to_status": to_status,
        "operator_type": operator_type,
        "operator_masked": resolve_operator_masked(operator_type, operator_id, conn=conn),
        "created_at": ts,
        "remark": remark,
        "delivery_photo_url": photo,
    }


def add_flow(conn, owner: str, ftype: str, amount: int, status: str, order_id: str | None = None,
             withdraw_id: str | None = None, external: str | None = None, admin_id: str | None = None,
             remark: str | None = None) -> str:
    flow_id = new_id("flow")
    conn.execute(
        """INSERT INTO fund_flow(flow_id, owner_user_id, order_id, withdraw_id, type, amount_cents,
           external_txn_no, status, created_at, adjust_admin_id, remark)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (flow_id, owner, order_id, withdraw_id, ftype, amount, external, status, iso(), admin_id, remark),
    )
    return flow_id


def get_order(order_id: str) -> dict:
    row = query_one("SELECT * FROM take_order WHERE order_id=?", (order_id,))
    if not row:
        raise ApiError(404, 10100, "订单不存在")
    return dict(row)


def close_if_expired(conn, order: dict) -> dict:
    if order["status"] == "pending_accept" and remaining_seconds(order["accept_deadline"]) <= 0:
        close_timeout_order(conn, order)
        refreshed = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order["order_id"],)).fetchone()
        return dict(refreshed)
    return order


def timeout_closed_content(order_id: str, refunded: bool) -> str:
    if refunded:
        return f"订单 {order_id} 在接单时限内无人接单，已关闭，悬赏已原路退回。请下楼自取。"
    return f"订单 {order_id} 在接单时限内无人接单，已关闭，悬赏将原路退回。请下楼自取。"


def notify_timeout_closed(order_id: str) -> None:
    """Write the timeout notice after the close/refund transaction commits."""
    order_row = query_one("SELECT * FROM take_order WHERE order_id=?", (order_id,))
    if not order_row or order_row["status"] != "closed":
        return
    existing = query_one(
        "SELECT notify_id FROM notify_log WHERE order_id=? AND type='timeout_closed'",
        (order_id,),
    )
    if existing:
        return
    refunded = order_row["escrow_status"] == "refunded"
    try:
        with transaction() as conn:
            again = conn.execute(
                "SELECT notify_id FROM notify_log WHERE order_id=? AND type='timeout_closed'",
                (order_id,),
            ).fetchone()
            if again:
                return
            notify(
                conn,
                order_row["publisher_id"],
                "timeout_closed",
                "暂无人接单，请下楼自取",
                timeout_closed_content(order_id, refunded),
                order_id,
            )
    except sqlite3.IntegrityError:
        return
    except Exception as exc:
        try:
            audit("system", "system", "timeout_notify_error", order_id, "/internal/timeout", str(exc))
        except Exception:
            pass


def close_freeze_flow(conn, order_id: str) -> None:
    conn.execute(
        "UPDATE fund_flow SET status='success' WHERE order_id=? AND type='freeze'",
        (order_id,),
    )


class LocalEscrowAdapter:
    """MVP local ledger adapter aligned with wallet-escrow-component.puml & ADR-004."""

    def refund_order(self, conn, order: dict, remark: str) -> str:
        order_id = order["order_id"]
        ext_no = f"RF-{order_id}"
        changed = conn.execute(
            """UPDATE take_order SET escrow_status='refunded'
               WHERE order_id=? AND escrow_status IN ('frozen', 'frozen_pending_arbitration')""",
            (order_id,),
        ).rowcount
        if changed != 1:
            return ext_no
        conn.execute(
            "UPDATE student SET available_balance_cents = available_balance_cents + ? WHERE user_id=?",
            (order["reward_cents"], order["publisher_id"]),
        )
        add_flow(conn, order["publisher_id"], "refund", order["reward_cents"], "success", order_id,
                 external=ext_no, remark=remark)
        close_freeze_flow(conn, order_id)
        return ext_no

    def settle_order(self, conn, order: dict, remark: str) -> str:
        if not order["taker_id"]:
            raise ApiError(409, 30001, "订单没有接单人，无法结算")
        order_id = order["order_id"]
        ext_no = f"ST-{order_id}"
        changed = conn.execute(
            """UPDATE take_order SET escrow_status='settled'
               WHERE order_id=? AND escrow_status IN ('frozen', 'frozen_pending_arbitration')""",
            (order_id,),
        ).rowcount
        if changed != 1:
            return ext_no
        conn.execute(
            "UPDATE student SET available_balance_cents = available_balance_cents + ? WHERE user_id=?",
            (order["reward_cents"], order["taker_id"]),
        )
        add_flow(conn, order["taker_id"], "unfreeze", order["reward_cents"], "success", order_id,
                 external=ext_no, remark=remark)
        close_freeze_flow(conn, order_id)
        return ext_no


escrow_adapter = LocalEscrowAdapter()


def refund_publisher(conn, order: dict, remark: str) -> str:
    return escrow_adapter.refund_order(conn, order, remark)


def settle_to_taker(conn, order: dict, remark: str) -> str:
    return escrow_adapter.settle_order(conn, order, remark)


def enqueue_async_task(conn, task_type: str, biz_id: str, payload: dict, last_error: str | None = None) -> str:
    task_id = new_id("task")
    ts = iso()
    conn.execute(
        """INSERT INTO async_task(task_id, task_type, biz_id, payload_json, status, attempts,
           next_run_at, last_error, created_at, updated_at)
           VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)""",
        (task_id, task_type, biz_id, json.dumps(payload, ensure_ascii=False), ts, last_error, ts, ts),
    )
    return task_id


def process_async_tasks() -> dict:
    due_rows = query(
        "SELECT * FROM async_task WHERE status='pending' AND next_run_at<=? ORDER BY created_at ASC, rowid ASC",
        (iso(),),
    )
    succeeded = 0
    failed = 0
    retried = 0
    for task_row in due_rows:
        task = dict(task_row)
        task_id = task["task_id"]
        payload = json.loads(task["payload_json"] or "{}")
        attempts = int(task["attempts"]) + 1
        ts = iso()
        try:
            with transaction() as conn:
                current_task = conn.execute(
                    "SELECT * FROM async_task WHERE task_id=? AND status='pending'",
                    (task_id,),
                ).fetchone()
                if not current_task:
                    continue
                order_row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (task["biz_id"],)).fetchone()
                if task["task_type"] == "refund_retry":
                    if order_row:
                        order = dict(order_row)
                        if order["status"] in {"withdrawn", "closed"} and order["escrow_status"] == "frozen":
                            escrow_adapter.refund_order(conn, order, payload.get("remark") or "异步重试退款")
                elif task["task_type"] == "settle_retry":
                    if order_row:
                        order = dict(order_row)
                        if order["status"] == "delivered" and order["escrow_status"] == "frozen":
                            escrow_adapter.settle_order(conn, order, payload.get("remark") or "异步重试解冻结算")
                            changed = conn.execute(
                                """UPDATE take_order SET status='completed', last_status_changed_at=?
                                   WHERE order_id=? AND status='delivered'""",
                                (ts, order["order_id"]),
                            ).rowcount
                            if changed == 1:
                                add_status_log(
                                    conn, order["order_id"], "delivered", "completed",
                                    "system", None, "结算重试成功，订单自动完成",
                                )
                                notify(
                                    conn, order["taker_id"], "delivered", "报酬已到账",
                                    f"订单 {order['order_id']} 结算已完成，报酬 {cents_to_yuan(order['reward_cents'])} 元已到账。",
                                    order["order_id"],
                                )
                conn.execute(
                    """UPDATE async_task SET status='succeeded', attempts=?, last_error=NULL, updated_at=?
                       WHERE task_id=?""",
                    (attempts, ts, task_id),
                )
            succeeded += 1
        except PaymentChannelError as exc:
            new_status = "failed" if attempts >= ASYNC_TASK_MAX_ATTEMPTS else "pending"
            next_run = iso(now() + timedelta(seconds=min(300, 5 * attempts)))
            with transaction() as conn:
                conn.execute(
                    """UPDATE async_task SET status=?, attempts=?, next_run_at=?, last_error=?, updated_at=?
                       WHERE task_id=?""",
                    (new_status, attempts, next_run, str(exc), iso(), task_id),
                )
                _audit_in_tx(conn, "system", "system", f"{task['task_type']}_error", task["biz_id"],
                             f"/internal/tasks/{task_id}", str(exc))
            if new_status == "failed":
                failed += 1
            else:
                retried += 1
    return {"succeeded": succeeded, "retried": retried, "failed": failed}


def close_timeout_order(conn, order: dict) -> bool:
    ts = iso()
    changed = conn.execute(
        """UPDATE take_order SET status='closed', last_status_changed_at=?
           WHERE order_id=? AND status='pending_accept' AND accept_deadline<=?""",
        (ts, order["order_id"], ts),
    ).rowcount
    if changed != 1:
        return False
    add_status_log(conn, order["order_id"], "pending_accept", "closed", "system", None, "接单时限到期，系统关闭")
    try:
        refund_publisher(conn, order, "超时关闭，悬赏原路退回")
    except PaymentChannelError as exc:
        enqueue_async_task(
            conn, "refund_retry", order["order_id"],
            {"order_id": order["order_id"], "remark": "超时关闭，异步重试退回悬赏"},
            last_error=str(exc),
        )
        _audit_in_tx(
            conn, "system", "system", "refund_reconcile_diff", order["order_id"],
            "/internal/timeout", f"超时退款通道失败已入重试队列：{exc}",
        )
    return True


def expire_due_orders(order_id: str | None = None, user_id: str | None = None,
                      building_id: str | None = None) -> dict:
    clauses = ["status='pending_accept'", "accept_deadline<=?"]
    params: list[Any] = [iso()]
    if order_id:
        clauses.append("order_id=?")
        params.append(order_id)
    if user_id:
        clauses.append("(publisher_id=? OR taker_id=?)")
        params.extend([user_id, user_id])
    if building_id:
        clauses.append("building_id=?")
        params.append(building_id)
    sql = f"SELECT * FROM take_order WHERE {' AND '.join(clauses)} ORDER BY accept_deadline ASC"
    due_rows = query(sql, params)
    closed_ids: list[str] = []
    for row in due_rows:
        oid = row["order_id"]
        try:
            with transaction() as conn:
                fresh = conn.execute("SELECT * FROM take_order WHERE order_id=?", (oid,)).fetchone()
                if fresh and close_timeout_order(conn, dict(fresh)):
                    closed_ids.append(oid)
        except Exception as exc:
            try:
                audit("system", "system", "timeout_close_error", oid, "/internal/timeout", str(exc))
            except Exception:
                pass
        else:
            if oid in closed_ids:
                notify_timeout_closed(oid)
    return {"closed_count": len(closed_ids), "closed_order_ids": closed_ids}


def frozen_amounts(user_id: str) -> dict:
    published = query(
        """SELECT COALESCE(SUM(reward_cents),0) AS n FROM take_order
           WHERE publisher_id=? AND escrow_status='frozen'""",
        (user_id,),
    )[0]["n"]
    pending_award = query(
        """SELECT COALESCE(SUM(reward_cents),0) AS n FROM take_order
           WHERE taker_id=? AND status='delivered' AND escrow_status='frozen'""",
        (user_id,),
    )[0]["n"]
    arbitration_pub = query(
        """SELECT COALESCE(SUM(reward_cents),0) AS n FROM take_order
           WHERE publisher_id=? AND escrow_status='frozen_pending_arbitration'""",
        (user_id,),
    )[0]["n"]
    arbitration_take = query(
        """SELECT COALESCE(SUM(reward_cents),0) AS n FROM take_order
           WHERE taker_id=? AND escrow_status='frozen_pending_arbitration'""",
        (user_id,),
    )[0]["n"]
    received = query(
        """SELECT COALESCE(SUM(amount_cents),0) AS n FROM fund_flow
           WHERE owner_user_id=? AND type='unfreeze' AND status='success'""",
        (user_id,),
    )[0]["n"]
    return {
        "frozen_published_cents": published,
        "frozen_pending_confirm_cents": pending_award,
        "arbitration_publisher_cents": arbitration_pub,
        "arbitration_taker_cents": arbitration_take,
        "received_cents": received,
    }


class FieldVisibility:
    """Server-side field masking for US-24 / NFR-04. Cropping happens here, not in the UI."""

    @staticmethod
    def can_see_fulfillment(order: dict, viewer: dict, admin: bool = False) -> bool:
        if admin:
            return True
        viewer_id = viewer.get("user_id")
        if viewer_id == order["publisher_id"]:
            return True
        return bool(order.get("taker_id") and viewer_id == order["taker_id"])

    @staticmethod
    def pool_item(order: dict, viewer_id: str) -> dict:
        return {
            "order_id": order["order_id"],
            "reward_amount": cents_to_yuan(order["reward_cents"]),
            "target_floor": order["target_floor"],
            "published_at": order["published_at"],
            "accept_deadline": order["accept_deadline"],
            "remaining_seconds": remaining_seconds(order["accept_deadline"]),
            "is_own_order": order["publisher_id"] == viewer_id,
        }

    @staticmethod
    def preview(order: dict, viewer_id: str, building: dict | None) -> dict:
        return {
            "order_id": order["order_id"],
            "building_id": order["building_id"],
            "building_name": building["name"] if building else "",
            "status": order["status"],
            "reward_amount": cents_to_yuan(order["reward_cents"]),
            "target_floor": order["target_floor"],
            "accept_time_limit_minutes": order["accept_time_limit_minutes"],
            "published_at": order["published_at"],
            "accept_deadline": order["accept_deadline"],
            "remaining_seconds": remaining_seconds(order["accept_deadline"]) if order["status"] == "pending_accept" else 0,
            "is_own_order": order["publisher_id"] == viewer_id,
        }


def fulfillment_view(order: dict, viewer: dict, admin: bool = False) -> dict | None:
    publisher = query_one("SELECT * FROM student WHERE user_id=?", (order["publisher_id"],))
    taker = query_one("SELECT * FROM student WHERE user_id=?", (order["taker_id"],)) if order["taker_id"] else None
    if FieldVisibility.can_see_fulfillment(order, viewer, admin=admin):
        return {
            "pickup_point": order["pickup_point"],
            "pickup_proof": order["pickup_proof"],
            "dorm_room": order["dorm_room"],
            "target_floor": order["target_floor"],
            "publisher_phone": mask_phone(publisher["phone"]) if publisher else None,
            "taker_phone": mask_phone(taker["phone"]) if taker else None,
            "publisher_name": publisher["name"] if publisher else None,
            "taker_name": taker["name"] if taker else None,
        }
    return {
        "pickup_point": None,
        "pickup_proof": None,
        "dorm_room": None,
        "target_floor": order["target_floor"],
        "publisher_phone": None,
        "taker_phone": None,
        "publisher_name": None,
        "taker_name": None,
    }


def order_summary(order: dict) -> dict:
    building = building_of(order["building_id"])
    remain = remaining_seconds(order["accept_deadline"]) if order["status"] == "pending_accept" else None
    return {
        "order_id": order["order_id"],
        "building_id": order["building_id"],
        "building_name": building["name"] if building else "",
        "status": order["status"],
        "status_group": status_group(order["status"]),
        "last_status_changed_at": order["last_status_changed_at"],
        "reward_amount": cents_to_yuan(order["reward_cents"]),
        "published_at": order["published_at"],
        "accept_deadline": order["accept_deadline"],
        "remaining_seconds": remain,
        "fund_status_summary": settlement_status(order["escrow_status"], order["status"]) or {
            "frozen": "已冻结",
            "frozen_pending_arbitration": "冻结待裁定",
            "settled": "已解冻结算",
            "refunded": "已原路退回",
        }.get(order["escrow_status"], order["escrow_status"]),
        "readonly": order["status"] in TERMINAL,
        "target_floor": order["target_floor"],
    }


def flow_item(row) -> dict:
    amount_cents = row["amount_cents"]
    item = {
        "flow_id": row["flow_id"],
        "flow_type": row["type"],
        "amount": cents_to_yuan(amount_cents),
        "status": row["status"],
        "order_id": row["order_id"],
        "withdrawal_id": row["withdraw_id"],
        "external_txn_no": row["external_txn_no"],
        "occurred_at": row["created_at"],
        "remark": row["remark"],
        "signed_amount": signed_yuan(amount_cents),
    }
    return item


def paginate(items: list, page: int, page_size: int) -> dict:
    page = max(1, page)
    page_size = min(20, max(1, page_size))
    start = (page - 1) * page_size
    return {"items": items[start:start + page_size], "total": len(items), "page": page, "page_size": page_size}


def student_public(student: dict) -> dict:
    building = building_of(student.get("building_id"))
    return {
        "user_id": student["user_id"],
        "name": student["name"],
        "campus_account": student["campus_account"],
        "phone_masked": mask_phone(student["phone"]),
        "verify_status": student["verify_status"],
        "reject_remark": student.get("reject_remark"),
        "building_id": student["building_id"],
        "building_name": building["name"] if building else None,
        "building_status": building["status"] if building else None,
        "binding_completed": bool(student["binding_completed"]),
        "available_balance": cents_to_yuan(student["available_balance_cents"]),
    }


# ---------------------------------------------------------------------------
# 公共支撑
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return ok({"status": "up", "service": "shunshoudai-prototype"})


@app.get("/api/db-check")
def db_check():
    query_one("SELECT 1")
    return ok({"connected": True, "db_version": "SQLite prototype / MySQL 8.0 target", "server_time": iso()})


@app.post("/api/v1/demo/reset")
def demo_reset():
    reset_database()
    return ok({"reset": True}, "演示数据已重置")


# ---------------------------------------------------------------------------
# 认证与楼栋绑定  FR-01 / FR-03
# ---------------------------------------------------------------------------
@app.post("/api/v1/auth/student/login")
async def student_login(request: Request):
    body = await read_json(request)
    account = (body.get("campus_account") or "").strip()
    credential = (body.get("credential") or "").strip()
    if not account or not credential:
        raise ApiError(422, 10001, "校园账号与校验凭证必填")
    student = query_one("SELECT * FROM student WHERE campus_account=?", (account,))
    if student:
        if not verify_password(credential, student["password_hash"]):
            raise ApiError(401, 20002, "校园账号或密码错误")
        student = dict(student)
        has_resubmit_fields = any(body.get(k) not in (None, "") for k in ("name", "phone", "claimed_building_id"))
        if student["verify_status"] == "rejected" and (body.get("resubmit") or has_resubmit_fields):
            new_name = (body.get("name") or student["name"]).strip()
            new_phone = (body.get("phone") or student["phone"]).strip()
            new_claimed = body.get("claimed_building_id") if body.get("claimed_building_id") not in (None, "") else student["claimed_building_id"]
            if not new_name:
                raise ApiError(422, 10001, "姓名不能为空")
            if not PHONE_RE.match(new_phone):
                raise ApiError(422, 10001, "联系电话格式须为 7 至 20 位数字或短横线")
            execute(
                """UPDATE student SET name=?, phone=?, claimed_building_id=?, building_id=NULL,
                   binding_completed=0, verify_status='reviewing', reject_remark=NULL WHERE user_id=?""",
                (new_name, new_phone, new_claimed, student["user_id"]),
            )
            audit(student["user_id"], "student", "resubmit_verify", new_claimed, request.url.path, new_name)
            student = dict(query_one("SELECT * FROM student WHERE user_id=?", (student["user_id"],)))
    else:
        name = (body.get("name") or "").strip()
        phone = (body.get("phone") or "").strip()
        claimed = body.get("claimed_building_id")
        if not name or not phone:
            raise ApiError(422, 10001, "首次登录须填写姓名与联系电话")
        if len(credential) < 6:
            raise ApiError(422, 10001, "首次登记登录密码长度至少 6 位")
        if not PHONE_RE.match(phone):
            raise ApiError(422, 10001, "联系电话格式须为 7 至 20 位数字或短横线")
        uid = new_id("stu")
        execute(
            """INSERT INTO student(user_id, building_id, name, campus_account, password_hash, phone,
               verify_status, reject_remark, available_balance_cents, claimed_building_id, binding_completed, created_at)
               VALUES (?, NULL, ?, ?, ?, ?, 'reviewing', NULL, 0, ?, 0, ?)""",
            (uid, name, account, hash_password(credential), phone, claimed, iso()),
        )
        student = dict(query_one("SELECT * FROM student WHERE user_id=?", (uid,)))

    claimed_id = student["building_id"] or student["claimed_building_id"]
    building = building_of(claimed_id)
    verification = {
        "building_id": building["building_id"] if building else claimed_id,
        "building_name": building["name"] if building else body.get("claimed_building_name"),
        "is_whitelisted": bool(building),
        "is_enabled": bool(building and building["status"] == "enabled"),
        "message": None,
    }
    if claimed_id and (not building or building["status"] != "enabled"):
        verification["message"] = "当前楼栋未开放代取"
    token = issue_token({"sub": student["user_id"], "role": "student"})
    return ok({
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": TOKEN_TTL,
        "student": {
            "user_id": student["user_id"],
            "name": student["name"],
            "campus_account": student["campus_account"],
            "verify_status": student["verify_status"],
        },
        "building_verification": verification,
        "binding_completed": bool(student["binding_completed"]),
    })


@app.post("/api/v1/auth/student/bind-building")
async def bind_building(request: Request):
    student = current_student(request)
    body = await read_json(request)
    raw_building_id = body.get("building_id")
    building_id = raw_building_id.strip() if isinstance(raw_building_id, str) else ""
    if not building_id:
        raise ApiError(422, 10001, "请选择要绑定的楼栋")
    if student["verify_status"] != "verified":
        raise ApiError(403, 20102, "账号尚未通过认证，不能绑定楼栋")
    if student["binding_completed"] and student["building_id"] and student["building_id"] != building_id:
        raise ApiError(409, 30002, "已绑定楼栋，未经管理员核准不得自行改绑")
    building = building_of(building_id)
    if not building or building["status"] != "enabled":
        raise ApiError(422, 60001, "当前楼栋暂不支持开展代取服务")
    if student["claimed_building_id"] and student["claimed_building_id"] != building_id:
        raise ApiError(422, 60002, "只能绑定已核准的学籍楼栋")
    execute(
        "UPDATE student SET building_id=?, binding_completed=1 WHERE user_id=?",
        (building_id, student["user_id"]),
    )
    audit(student["user_id"], "student", "bind_building", building_id, request.url.path, building["name"])
    return ok({
        "student_id": student["user_id"],
        "building_id": building_id,
        "building_name": building["name"],
        "building_status": building["status"],
        "can_trade": True,
    }, "楼栋绑定成功")


@app.get("/api/v1/students/me")
def students_me(request: Request):
    return ok(student_public(current_student(request)))


@app.post("/api/v1/admin/auth/login")
async def admin_login(request: Request):
    body = await read_json(request)
    account = (body.get("account") or "").strip()
    password = body.get("password") or ""
    admin = query_one("SELECT * FROM admin WHERE employee_no=? OR name=?", (account, account))
    if not admin or not verify_password(password, admin["password_hash"]):
        raise ApiError(401, 20002, "管理员工号或密码错误")
    if admin["status"] != "enabled":
        raise ApiError(403, 20101, "管理员账号已停用，权限已收回")
    token = issue_token({"sub": admin["admin_id"], "role": "admin"})
    return ok({
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": TOKEN_TTL,
        "admin": {
            "admin_id": admin["admin_id"],
            "name": admin["name"],
            "employee_no": admin["employee_no"],
            "status": admin["status"],
        },
    })


@app.get("/api/v1/buildings/enabled")
def enabled_buildings(keyword: str | None = None):
    rows = query("SELECT * FROM building WHERE status='enabled' ORDER BY name")
    items = [{"building_id": r["building_id"], "name": r["name"], "status": r["status"]} for r in rows]
    if keyword:
        items = [i for i in items if keyword in i["name"]]
    return ok({"items": items})


# ---------------------------------------------------------------------------
# 委托发布与订单管理  FR-04 / FR-10 / FR-12 / FR-17
# ---------------------------------------------------------------------------
@app.post("/api/v1/orders")
async def create_order(request: Request):
    student = current_student(request, new_trade=True)
    key = require_idempotency(request)
    body = await read_json(request)
    errors = []
    raw_point = body.get("pickup_point")
    pickup_point = raw_point.strip() if isinstance(raw_point, str) else ""
    raw_proof = body.get("pickup_proof")
    pickup_proof = raw_proof.strip() if isinstance(raw_proof, str) else ""
    raw_dorm = body.get("dorm_room")
    dorm_room = raw_dorm.strip() if isinstance(raw_dorm, str) else ""
    raw_floor = body.get("target_floor")
    if isinstance(raw_floor, bool) or raw_floor is None or isinstance(raw_floor, float):
        target_floor = ""
        floor_invalid = raw_floor is not None
    elif isinstance(raw_floor, int):
        target_floor = str(raw_floor) if raw_floor >= 1 else ""
        floor_invalid = raw_floor < 1
    elif isinstance(raw_floor, str):
        target_floor = raw_floor.strip()
        floor_invalid = bool(INT_STR_RE.match(target_floor) and int(target_floor) <= 0)
    else:
        target_floor = ""
        floor_invalid = True

    if not pickup_point:
        errors.append({"field": "pickup_point", "message": "取餐点不能为空"})
    elif len(pickup_point) > 100:
        errors.append({"field": "pickup_point", "message": "取餐点不能超过 100 字"})
    if not pickup_proof:
        errors.append({"field": "pickup_proof", "message": "缺少取餐凭证，请填写取餐码、货架号或外观特征"})
    elif len(pickup_proof) > 200:
        errors.append({"field": "pickup_proof", "message": "取餐凭证不能超过 200 字"})
    if not dorm_room:
        errors.append({"field": "dorm_room", "message": "寝室号不能为空"})
    elif len(dorm_room) > 50:
        errors.append({"field": "dorm_room", "message": "寝室号不能超过 50 字"})
    if floor_invalid:
        errors.append({"field": "target_floor", "message": "目标楼层须为正整数或有效楼层文本"})
    elif not target_floor:
        errors.append({"field": "target_floor", "message": "目标楼层不能为空"})
    elif len(target_floor) > 20:
        errors.append({"field": "target_floor", "message": "目标楼层不能超过 20 字"})
    try:
        reward = yuan_to_cents(body.get("reward_amount"))
    except ApiError:
        reward = -1
    if reward < REWARD_MIN or reward > REWARD_MAX:
        errors.append({"field": "reward_amount", "message": "悬赏金额须在 1.00 至 20.00 元之间"})
    raw_limit = body.get("accept_time_limit_minutes")
    if isinstance(raw_limit, bool) or raw_limit is None or isinstance(raw_limit, float):
        limit = 0
        limit_type_invalid = raw_limit is not None
    elif isinstance(raw_limit, int):
        limit = raw_limit
        limit_type_invalid = False
    elif isinstance(raw_limit, str) and INT_STR_RE.match(raw_limit.strip()):
        limit = int(raw_limit.strip())
        limit_type_invalid = False
    else:
        limit = 0
        limit_type_invalid = raw_limit not in (None, "")
    if limit_type_invalid or limit < TIME_LIMIT_MIN or limit > TIME_LIMIT_MAX:
        errors.append({"field": "accept_time_limit_minutes", "message": "接单时限须为 1 至 120 分钟的整数"})
    if errors:
        raise ApiError(422, 10001, f"发布校验失败：{errors[0]['message']}", {"fields": errors})

    req_hash = hash_request_payload({
        "pickup_point": pickup_point,
        "pickup_proof": pickup_proof,
        "dorm_room": dorm_room,
        "target_floor": target_floor,
        "reward_cents": reward,
        "accept_time_limit_minutes": limit,
    })
    cached = load_idempotency(student["user_id"], "create_order", key, req_hash)
    if cached:
        return cached
    if student["available_balance_cents"] < reward:
        raise ApiError(422, 40001, "可用余额不足，请先充值")

    published = now()
    deadline = published + timedelta(minutes=limit)
    order_id = new_id("ord")
    building = building_of(student["building_id"])
    try:
        with transaction() as conn:
            cur = conn.execute(
                """UPDATE student
                   SET available_balance_cents = available_balance_cents - ?
                   WHERE user_id = ?
                     AND verify_status = 'verified'
                     AND binding_completed = 1
                     AND available_balance_cents >= ?""",
                (reward, student["user_id"], reward),
            )
            if cur.rowcount != 1:
                raise ApiError(422, 40001, "可用余额不足，请先充值")
            conn.execute(
                """INSERT INTO take_order(order_id, publisher_id, taker_id, building_id, pickup_point, pickup_proof,
                   dorm_room, target_floor, reward_cents, accept_time_limit_minutes, published_at, accept_deadline,
                   status, escrow_status, delivery_photo_url, last_status_changed_at)
                   VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_accept', 'frozen', NULL, ?)""",
                (order_id, student["user_id"], student["building_id"], pickup_point, pickup_proof, dorm_room,
                 target_floor, reward, limit, iso(published), iso(deadline), iso(published)),
            )
            add_flow(conn, student["user_id"], "freeze", reward, "success", order_id, remark="发布代取，悬赏冻结")
            add_status_log(conn, order_id, None, "pending_accept", "student", student["user_id"], "发布成功，悬赏已冻结")
            payload = ok({
                "order_id": order_id,
                "status": "pending_accept",
                "building_id": student["building_id"],
                "building_name": building["name"],
                "reward_amount": cents_to_yuan(reward),
                "escrow_status": "frozen",
                "published_at": iso(published),
                "accept_deadline": iso(deadline),
                "remaining_seconds": remaining_seconds(iso(deadline)),
            }, "发布成功，悬赏已冻结")
            save_idempotency(conn, student["user_id"], "create_order", key, payload, req_hash)
    except sqlite3.IntegrityError:
        cached = load_idempotency(student["user_id"], "create_order", key, req_hash)
        if cached:
            return cached
        raise
    return payload


@app.get("/api/v1/orders/mine")
def my_orders(request: Request, perspective: str = "published", status_group_q: str | None = Query(None, alias="status_group"),
              status: str | None = None, page: int = 1, page_size: int = 20):
    student = current_student(request, bound=True)
    if perspective not in VALID_PERSPECTIVES:
        raise ApiError(422, 10001, "perspective 须为 published 或 accepted")
    if status_group_q is not None and status_group_q not in VALID_STATUS_GROUPS:
        raise ApiError(422, 10001, "status_group 取值非法")
    if status is not None and status not in VALID_ORDER_STATUSES:
        raise ApiError(422, 10001, "status 取值非法")
    expire_due_orders(user_id=student["user_id"], building_id=student["building_id"])
    if perspective == "accepted":
        rows = query(
            """SELECT * FROM take_order WHERE taker_id=? AND building_id=?
               ORDER BY last_status_changed_at DESC, published_at DESC, rowid DESC""",
            (student["user_id"], student["building_id"]),
        )
    else:
        rows = query(
            """SELECT * FROM take_order WHERE publisher_id=? AND building_id=?
               ORDER BY last_status_changed_at DESC, published_at DESC, rowid DESC""",
            (student["user_id"], student["building_id"]),
        )
    all_items = [order_summary(dict(r)) for r in rows]
    group_counts = {"in_progress": 0, "pending_confirmation": 0, "history": 0}
    for item in all_items:
        grp = item["status_group"]
        if grp in group_counts:
            group_counts[grp] += 1
    if status:
        items = [i for i in all_items if i["status"] == status]
    elif status_group_q:
        items = [i for i in all_items if i["status_group"] == status_group_q]
    else:
        items = all_items
    data = paginate(items, page, page_size)
    data.update({"group_counts": group_counts, "server_time": iso()})
    return ok(data)


@app.get("/api/v1/orders/pool")
def order_pool(request: Request, sort: str = "remaining_time_asc", page: int = 1, page_size: int = 20,
               building_id: str | None = None):
    # US-25: always use the building bound to the JWT; ignore any client-supplied building_id.
    student = current_student(request, new_trade=True)
    _ = building_id
    expire_due_orders(building_id=student["building_id"])
    order_sql = "ORDER BY accept_deadline ASC"
    if sort == "reward_desc":
        order_sql = "ORDER BY reward_cents DESC, accept_deadline ASC"
    elif sort == "published_at_desc":
        order_sql = "ORDER BY published_at DESC, accept_deadline ASC"
    rows = query(
        f"""SELECT * FROM take_order
            WHERE building_id=? AND status='pending_accept' AND accept_deadline>?
            {order_sql}""",
        (student["building_id"], iso()),
    )
    items = [FieldVisibility.pool_item(dict(row), student["user_id"]) for row in rows]
    building = building_of(student["building_id"])
    data = paginate(items, page, page_size)
    data.update({"building_id": student["building_id"], "building_name": building["name"], "server_time": iso()})
    return ok(data)


@app.get("/api/v1/orders/{order_id}/preview")
def order_preview(order_id: str, request: Request):
    student = current_student(request, new_trade=True)
    expire_due_orders(order_id=order_id)
    order = get_order(order_id)
    if order["building_id"] != student["building_id"]:
        audit(student["user_id"], "student", "cross_building_preview", order_id, request.url.path)
        raise ApiError(403, 20110, "无权查看其他楼栋订单")
    building = building_of(order["building_id"])
    return ok(FieldVisibility.preview(order, student["user_id"], building))


@app.get("/api/v1/orders/{order_id}")
def order_detail(order_id: str, request: Request):
    student = current_student(request, bound=True)
    expire_due_orders(order_id=order_id)
    order = get_order(order_id)
    if order["building_id"] != student["building_id"]:
        audit(student["user_id"], "student", "cross_building_detail", order_id, request.url.path)
        raise ApiError(403, 20110, "无权查看其他楼栋订单")
    logs = query("SELECT * FROM status_log WHERE order_id=? ORDER BY created_at ASC, rowid ASC", (order_id,))
    appeal = query_one("SELECT * FROM appeal WHERE order_id=?", (order_id,))
    building = building_of(order["building_id"])
    related = student["user_id"] in {order["publisher_id"], order["taker_id"]}
    if not related:
        audit(student["user_id"], "student", "peer_detail_masked", order_id, request.url.path)
    fund_summary = settlement_status(order["escrow_status"], order["status"]) or {
        "frozen": "已冻结",
        "frozen_pending_arbitration": "冻结待裁定",
        "settled": "已解冻结算",
        "refunded": "已原路退回",
    }.get(order["escrow_status"], order["escrow_status"])
    return ok({
        "order_id": order["order_id"],
        "building_id": order["building_id"],
        "building_name": building["name"],
        "status": order["status"],
        "status_group": status_group(order["status"]),
        "last_status_changed_at": order["last_status_changed_at"],
        "reward_amount": cents_to_yuan(order["reward_cents"]),
        "published_at": order["published_at"],
        "accept_time_limit_minutes": order["accept_time_limit_minutes"],
        "accept_deadline": order["accept_deadline"],
        "remaining_seconds": remaining_seconds(order["accept_deadline"]) if order["status"] == "pending_accept" else None,
        "escrow_status": order["escrow_status"],
        "settlement_status": settlement_status(order["escrow_status"], order["status"]),
        "fund_status_summary": fund_summary,
        "readonly": order["status"] in TERMINAL,
        "role": "publisher" if student["user_id"] == order["publisher_id"] else ("taker" if student["user_id"] == order["taker_id"] else "peer"),
        "fulfillment": fulfillment_view(order, student),
        "delivery_photo_url": order["delivery_photo_url"] if related else None,
        "status_timeline": [
            {
                "log_id": r["log_id"],
                "from_status": r["from_status"],
                "to_status": r["to_status"],
                "operator_type": r["operator_type"],
                "operator_masked": resolve_operator_masked(r["operator_type"], r["operator_id"]),
                "created_at": r["created_at"],
                "remark": r["remark"],
                "delivery_photo_url": r["delivery_photo_url"] if related else None,
            }
            for r in logs
        ],
        "appeal_summary": None if not appeal else {
            "appeal_id": appeal["appeal_id"],
            "status": appeal["status"],
            "resolution": appeal["resolution"],
            "resolved_at": appeal["resolved_at"],
        },
        "server_time": iso(),
    })


@app.post("/api/v1/orders/{order_id}/withdraw")
async def withdraw_order(order_id: str, request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    body = await read_optional_json(request)
    raw_reason = body.get("reason")
    if raw_reason is None:
        reason = ""
    elif not isinstance(raw_reason, str):
        raise ApiError(422, 10001, "撤回原因须为字符串")
    else:
        reason = raw_reason.strip()
        if len(reason) > 500:
            raise ApiError(422, 10001, "撤回原因不能超过 500 字")
    req_hash = hash_request_payload({"order_id": order_id, "reason": reason})
    cached = load_idempotency(student["user_id"], f"withdraw:{order_id}", key, req_hash)
    if cached:
        return cached
    expired_error: ApiError | None = None
    try:
        with transaction() as conn:
            row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
            if not row:
                raise ApiError(404, 10100, "订单不存在")
            order = dict(row)
            if order["building_id"] != student["building_id"]:
                _audit_in_tx(conn, student["user_id"], "student", "cross_building_withdraw", order_id, request.url.path)
                audit_error = ApiError(403, 20110, "无权操作其他楼栋订单")
                expired_error = audit_error
            elif order["publisher_id"] != student["user_id"]:
                _audit_in_tx(conn, student["user_id"], "student", "withdraw_not_owner", order_id, request.url.path)
                expired_error = ApiError(403, 20111, "只有发布人可以撤回需求")
            else:
                was_pending = order["status"] == "pending_accept"
                order = close_if_expired(conn, order)
                if order["status"] != "pending_accept":
                    if order["status"] == "closed":
                        if was_pending:
                            expired_error = ApiError(409, 30005, "订单已过接单时限并关闭，悬赏已原路退回")
                        else:
                            raise ApiError(409, 30003, "订单已关闭，不可撤回")
                    elif order["status"] == "withdrawn":
                        raise ApiError(409, 30003, "订单已撤回，悬赏已原路退回")
                    elif order["status"] == "completed":
                        raise ApiError(409, 30003, "订单已完成，不可撤回")
                    else:
                        raise ApiError(409, 30003, "订单已被接单或正在履约中，不可撤回，悬赏保持冻结")
                else:
                    ts = iso()
                    changed = conn.execute(
                        """UPDATE take_order SET status='withdrawn', last_status_changed_at=?
                           WHERE order_id=? AND publisher_id=? AND status='pending_accept' AND accept_deadline>?""",
                        (ts, order_id, student["user_id"], ts),
                    ).rowcount
                    if changed != 1:
                        order = close_if_expired(conn, order)
                        if order["status"] == "closed":
                            expired_error = ApiError(409, 30005, "订单已过接单时限并关闭，悬赏已原路退回")
                        else:
                            raise ApiError(409, 30003, "订单已被接单或状态已变化，不可撤回，悬赏保持冻结")
                    else:
                        add_status_log(
                            conn, order_id, "pending_accept", "withdrawn", "student",
                            student["user_id"], reason or "发布人撤回",
                        )
                        refund_status = "refunded"
                        external_refund_no: str | None = None
                        msg = "需求已撤回，悬赏已原路退回"
                        try:
                            external_refund_no = refund_publisher(conn, order, "发布人撤回，悬赏原路退回")
                        except PaymentChannelError as exc:
                            refund_status = "processing"
                            external_refund_no = None
                            msg = "需求已撤回，悬赏将原路退回"
                            enqueue_async_task(
                                conn, "refund_retry", order_id,
                                {"order_id": order_id, "remark": "撤回订单，异步重试退回悬赏"},
                                last_error=str(exc),
                            )
                            _audit_in_tx(
                                conn, "system", "system", "refund_reconcile_diff", order_id,
                                request.url.path, f"撤回退款通道失败已入重试队列：{exc}",
                            )
                        payload = ok({
                            "order_id": order_id,
                            "status": "withdrawn",
                            "refund_status": refund_status,
                            "refund_amount": cents_to_yuan(order["reward_cents"]),
                            "external_refund_no": external_refund_no,
                            "updated_at": ts,
                        }, msg)
                        save_idempotency(conn, student["user_id"], f"withdraw:{order_id}", key, payload, req_hash)
    except sqlite3.IntegrityError:
        cached = load_idempotency(student["user_id"], f"withdraw:{order_id}", key, req_hash)
        if cached:
            return cached
        raise
    if expired_error is not None:
        if expired_error.code == 30005:
            notify_timeout_closed(order_id)
        raise expired_error
    return payload


@app.post("/api/v1/orders/{order_id}/confirm-receipt")
async def confirm_receipt(order_id: str, request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    await read_optional_json(request)
    req_hash = hash_request_payload({"order_id": order_id})
    cached = load_idempotency(student["user_id"], f"confirm:{order_id}", key, req_hash)
    if cached:
        return cached
    auth_error: ApiError | None = None
    channel_error: str | None = None
    notify_payload: tuple[str, int] | None = None
    try:
        with transaction() as conn:
            row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
            if not row:
                raise ApiError(404, 10100, "订单不存在")
            order = dict(row)
            if order["building_id"] != student["building_id"]:
                _audit_in_tx(conn, student["user_id"], "student", "cross_building_confirm", order_id, request.url.path)
                auth_error = ApiError(403, 20110, "无权操作其他楼栋订单")
            elif order["publisher_id"] != student["user_id"]:
                _audit_in_tx(conn, student["user_id"], "student", "confirm_not_owner", order_id, request.url.path)
                auth_error = ApiError(403, 20111, "只有发布人可以确认收货")
            elif order["status"] == "completed" and order["escrow_status"] == "settled":
                payload = ok({
                    "order_id": order_id,
                    "status": "completed",
                    "settlement_amount": cents_to_yuan(order["reward_cents"]),
                    "fund_status": "settled",
                    "external_settlement_no": f"ST-{order_id}",
                    "completed_at": order["last_status_changed_at"],
                }, "订单已确认收货")
                save_idempotency(conn, student["user_id"], f"confirm:{order_id}", key, payload, req_hash)
            elif order["status"] == "completed" and order["escrow_status"] == "refunded":
                raise ApiError(409, 30004, "该订单已按申诉裁定退回悬赏并结案，无法再次确认收货")
            elif order["status"] != "delivered":
                raise ApiError(409, 30004, "仅已送达且未确认的订单可以确认收货")
            else:
                ts = iso()
                try:
                    ext_no = settle_to_taker(conn, order, "确认收货，悬赏解冻结算给代取方")
                except PaymentChannelError as exc:
                    channel_error = str(exc)
                    raise
                changed = conn.execute(
                    """UPDATE take_order SET status='completed', last_status_changed_at=?
                       WHERE order_id=? AND publisher_id=? AND status='delivered'""",
                    (ts, order_id, student["user_id"]),
                ).rowcount
                if changed != 1:
                    raise ApiError(409, 30004, "订单状态已变化，请刷新后重试")
                add_status_log(conn, order_id, "delivered", "completed", "student", student["user_id"], "发布人确认收货")
                payload = ok({
                    "order_id": order_id,
                    "status": "completed",
                    "settlement_amount": cents_to_yuan(order["reward_cents"]),
                    "fund_status": "settled",
                    "external_settlement_no": ext_no,
                    "completed_at": ts,
                }, "确认收货成功，报酬已解冻入账")
                save_idempotency(conn, student["user_id"], f"confirm:{order_id}", key, payload, req_hash)
                notify_payload = (order["taker_id"], order["reward_cents"])
    except PaymentChannelError:
        with transaction() as conn:
            enqueue_async_task(
                conn, "settle_retry", order_id,
                {"order_id": order_id, "remark": "确认收货结算通道失败，异步重试"},
                last_error=channel_error,
            )
            _audit_in_tx(
                conn, "system", "system", "settle_reconcile_diff", order_id,
                request.url.path, f"确认收货结算通道失败已入重试队列：{channel_error}",
            )
        raise ApiError(503, 90002, "结算暂未完成，请稍后重试")
    except sqlite3.IntegrityError:
        cached = load_idempotency(student["user_id"], f"confirm:{order_id}", key, req_hash)
        if cached:
            return cached
        raise
    if auth_error is not None:
        raise auth_error
    if notify_payload is not None:
        taker_id, reward_cents = notify_payload
        with transaction() as conn:
            notify(
                conn, taker_id, "delivered", "报酬已到账",
                f"订单 {order_id} 已确认收货，报酬 {cents_to_yuan(reward_cents)} 元已全额到账（0 抽成）。",
                order_id,
            )
    return payload


# ---------------------------------------------------------------------------
# 楼内接单与履约  FR-05 ~ FR-09
# ---------------------------------------------------------------------------
@app.post("/api/v1/orders/{order_id}/accept")
async def accept_order(order_id: str, request: Request):
    student = current_student(request, new_trade=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], f"accept:{order_id}", key)
    if cached:
        return cached
    expired_error: ApiError | None = None
    with transaction() as conn:
        row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            raise ApiError(404, 10100, "订单不存在")
        order = dict(row)
        if order["building_id"] != student["building_id"]:
            audit(student["user_id"], "student", "cross_building_accept", order_id, request.url.path)
            raise ApiError(403, 20110, "不能接其他楼栋的订单")
        if order["publisher_id"] == student["user_id"]:
            raise ApiError(403, 20112, "发布人不能接自己的单")
        order = close_if_expired(conn, order)
        if order["status"] != "pending_accept":
            if order["status"] == "closed":
                expired_error = ApiError(409, 30005, "订单已过接单时限并关闭")
            else:
                raise ApiError(409, 30006, "该订单已被他人接走，请刷新列表")
        else:
            ts = iso()
            changed = conn.execute(
                """UPDATE take_order SET status='accepted', taker_id=?, last_status_changed_at=?
                   WHERE order_id=? AND status='pending_accept' AND taker_id IS NULL AND accept_deadline>?""",
                (student["user_id"], ts, order_id, ts),
            ).rowcount
            if changed != 1:
                raise ApiError(409, 30006, "该订单已被他人接走，请刷新列表")
            add_status_log(conn, order_id, "pending_accept", "accepted", "student", student["user_id"], "同楼同学接单")
            notify(conn, order["publisher_id"], "order_accepted", "已有人接单",
                   f"订单 {order_id} 已有同楼同学接单，请留在寝室等待送达。", order_id)
            notify(conn, student["user_id"], "order_accepted", "接单成功",
                   f"你已接下订单 {order_id}，请前往查看取餐凭证并按时送达。", order_id)
            order["taker_id"] = student["user_id"]
            payload = ok({
                "order_id": order_id,
                "status": "accepted",
                "accepted_at": ts,
                "fulfillment": fulfillment_view(order, student),
            }, "接单成功")
            save_idempotency(conn, student["user_id"], f"accept:{order_id}", key, payload)
    if expired_error is not None:
        if expired_error.code == 30005:
            notify_timeout_closed(order_id)
        raise expired_error
    return payload


@app.post("/api/v1/orders/{order_id}/pickup")
async def pickup_order(order_id: str, request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], f"pickup:{order_id}", key)
    if cached:
        return cached
    with transaction() as conn:
        row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            raise ApiError(404, 10100, "订单不存在")
        order = dict(row)
        if order["taker_id"] != student["user_id"]:
            raise ApiError(403, 20113, "只有接单人可以标记已取餐")
        if order["status"] == "picked_up":
            log = conn.execute(
                "SELECT * FROM status_log WHERE order_id=? AND to_status='picked_up' ORDER BY created_at DESC",
                (order_id,),
            ).fetchone()
            payload = ok({
                "order_id": order_id,
                "status": "picked_up",
                "picked_up_at": order["last_status_changed_at"],
                "status_log": status_log_view(log),
            }, "订单已是已取餐")
            save_idempotency(conn, student["user_id"], f"pickup:{order_id}", key, payload)
            return payload
        if order["status"] != "accepted":
            raise ApiError(409, 30007, f"当前状态为 {order['status']}，不能标记已取餐")
        ts = iso()
        conn.execute(
            "UPDATE take_order SET status='picked_up', last_status_changed_at=? WHERE order_id=?",
            (ts, order_id),
        )
        log = add_status_log(conn, order_id, "accepted", "picked_up", "student", student["user_id"], "代取方已取餐")
        notify(conn, order["publisher_id"], "picked_up", "外卖已取餐",
               f"订单 {order_id} 已取餐，正在上楼。", order_id)
        payload = ok({"order_id": order_id, "status": "picked_up", "picked_up_at": ts, "status_log": log}, "已标记取餐")
        save_idempotency(conn, student["user_id"], f"pickup:{order_id}", key, payload)
    return payload


@app.post("/api/v1/orders/{order_id}/deliver")
async def deliver_order(order_id: str, request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], f"deliver:{order_id}", key)
    if cached:
        return cached
    body = await read_json(request)
    photo = require_owned_file((body.get("delivery_photo_url") or "").strip(), student["user_id"], "delivery_photo")
    remark = (body.get("remark") or "").strip() or "已送达寝室门口"
    if len(remark) > 500:
        raise ApiError(422, 10003, "送达备注不能超过 500 字")
    with transaction() as conn:
        row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            raise ApiError(404, 10100, "订单不存在")
        order = dict(row)
        if order["taker_id"] != student["user_id"]:
            raise ApiError(403, 20113, "只有接单人可以标记已送达")
        if order["status"] == "delivered":
            payload = ok({
                "order_id": order_id,
                "status": "delivered",
                "delivery_photo_url": order["delivery_photo_url"],
                "delivered_at": order["last_status_changed_at"],
                "escrow_status": "frozen",
            }, "订单已是已送达")
            save_idempotency(conn, student["user_id"], f"deliver:{order_id}", key, payload)
            return payload
        if order["status"] != "picked_up":
            raise ApiError(409, 30008, f"当前状态为 {order['status']}，不能标记已送达")
        ts = iso()
        conn.execute(
            """UPDATE take_order SET status='delivered', delivery_photo_url=?, last_status_changed_at=?
               WHERE order_id=?""",
            (photo, ts, order_id),
        )
        add_status_log(conn, order_id, "picked_up", "delivered", "student", student["user_id"], remark, photo)
        notify(conn, order["publisher_id"], "delivered", "外卖已送达门口",
               f"订单 {order_id} 已放到寝室门口，请及时取餐并确认收货。报酬仍处于冻结。", order_id)
        payload = ok({
            "order_id": order_id,
            "status": "delivered",
            "delivery_photo_url": photo,
            "delivered_at": ts,
            "escrow_status": "frozen",
        }, "已标记送达，等待确认收货")
        save_idempotency(conn, student["user_id"], f"deliver:{order_id}", key, payload)
    return payload


@app.post("/api/v1/orders/{order_id}/abandon")
async def abandon_order(order_id: str, request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], f"abandon:{order_id}", key)
    if cached:
        return cached
    body = {}
    try:
        body = await read_json(request)
    except Exception:
        body = {}
    with transaction() as conn:
        row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            raise ApiError(404, 10100, "订单不存在")
        order = dict(row)
        if order["taker_id"] != student["user_id"]:
            raise ApiError(403, 20113, "只有接单人可以放弃")
        if order["status"] != "accepted":
            raise ApiError(409, 30009, "已取餐后不能放弃，请继续送达或等待申诉裁定")
        ts = iso()
        if remaining_seconds(order["accept_deadline"]) <= 0:
            conn.execute(
                "UPDATE take_order SET status='closed', taker_id=NULL, last_status_changed_at=? WHERE order_id=?",
                (ts, order_id),
            )
            add_status_log(conn, order_id, "accepted", "closed", "student", student["user_id"], "放弃时已过时限，系统关闭")
            refund_publisher(conn, order, "放弃时已超时，悬赏原路退回")
            payload = ok({
                "order_id": order_id,
                "result_status": "closed",
                "remaining_seconds": None,
                "operated_at": ts,
            }, "已过时限，订单关闭并退回悬赏")
        else:
            conn.execute(
                "UPDATE take_order SET status='pending_accept', taker_id=NULL, last_status_changed_at=? WHERE order_id=?",
                (ts, order_id),
            )
            add_status_log(conn, order_id, "accepted", "pending_accept", "student", student["user_id"],
                           body.get("reason") or "接单人放弃，订单回池")
            payload = ok({
                "order_id": order_id,
                "result_status": "pending_accept",
                "remaining_seconds": remaining_seconds(order["accept_deadline"]),
                "operated_at": ts,
            }, "已放弃，订单重新进入本楼待接池")
        save_idempotency(conn, student["user_id"], f"abandon:{order_id}", key, payload)
    if payload["data"]["result_status"] == "closed":
        notify_timeout_closed(order_id)
    return payload


# ---------------------------------------------------------------------------
# 资金与钱包  FR-13 / FR-18 / FR-19
# ---------------------------------------------------------------------------
@app.get("/api/v1/wallet/overview")
def wallet_overview(request: Request):
    student = current_student(request, bound=True)
    fresh = dict(query_one("SELECT * FROM student WHERE user_id=?", (student["user_id"],)))
    amounts = frozen_amounts(student["user_id"])
    return ok({
        "available_balance": cents_to_yuan(fresh["available_balance_cents"]),
        "frozen_amount": cents_to_yuan(amounts["frozen_published_cents"] + amounts["frozen_pending_confirm_cents"]),
        "frozen_as_publisher_amount": cents_to_yuan(amounts["frozen_published_cents"]),
        "frozen_as_taker_amount": cents_to_yuan(amounts["frozen_pending_confirm_cents"]),
        "frozen_pending_arbitration_amount": cents_to_yuan(amounts["arbitration_publisher_cents"] + amounts["arbitration_taker_cents"]),
        "total_received_amount": cents_to_yuan(amounts["received_cents"]),
    })


@app.get("/api/v1/wallet/flows")
def wallet_flows(
    request: Request,
    flow_type: str | None = None,
    status: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    student = current_student(request, bound=True)
    rows = query("SELECT * FROM fund_flow WHERE owner_user_id=? ORDER BY created_at DESC", (student["user_id"],))
    items = []
    for r in rows:
        if flow_type and r["type"] != flow_type:
            continue
        if status and r["status"] != status:
            continue
        if start_time and r["created_at"] < start_time:
            continue
        if end_time and r["created_at"] > end_time:
            continue
        items.append(flow_item(r))
    return ok(paginate(items, page, page_size))


@app.post("/api/v1/wallet/recharges")
async def create_recharge(request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], "recharge", key)
    if cached:
        return cached
    body = await read_json(request)
    amount = yuan_to_cents(body.get("amount"))
    channel = body.get("payment_channel")
    if channel != "wechat_pay":
        raise ApiError(422, 10004, "支付渠道须为 wechat_pay")
    if amount <= 0 or amount > RECHARGE_MAX:
        raise ApiError(422, 10004, "充值金额须为正数且不超过单笔上限 200.00 元")
    recharge_id = new_id("rcg")
    prepay_id = f"PREPAY-{recharge_id}"
    execute(
        """INSERT INTO recharge_order(recharge_id, user_id, amount_cents, status, external_txn_no, created_at, paid_at)
           VALUES (?, ?, ?, 'pending', NULL, ?, NULL)""",
        (recharge_id, student["user_id"], amount, iso()),
    )
    payload = ok({
        "recharge_order_id": recharge_id,
        "external_prepay_id": prepay_id,
        "amount": cents_to_yuan(amount),
        "pay_params": {
            "channel": channel,
            "prepay_id": prepay_id,
            "demo_pay_path": f"/api/v1/demo/recharges/{recharge_id}/pay",
        },
    }, "充值单已创建，等待支付")
    with transaction() as conn:
        save_idempotency(conn, student["user_id"], "recharge", key, payload)
    return payload


@app.post("/api/v1/demo/recharges/{recharge_id}/pay")
def mock_recharge_pay(recharge_id: str, request: Request):
    student = current_student(request)
    rec = query_one("SELECT * FROM recharge_order WHERE recharge_id=?", (recharge_id,))
    if not rec or rec["user_id"] != student["user_id"]:
        raise ApiError(404, 10101, "充值单不存在")
    apply_recharge_callback({
        "external_txn_no": rec["external_txn_no"] or f"PAY-{recharge_id}",
        "recharge_order_id": recharge_id,
        "amount": cents_to_yuan(rec["amount_cents"]),
        "status": "success",
    })
    fresh = query_one("SELECT available_balance_cents FROM student WHERE user_id=?", (student["user_id"],))
    return ok({"recharge_order_id": recharge_id, "available_balance": cents_to_yuan(fresh["available_balance_cents"])}, "充值成功")


def apply_recharge_callback(body: dict) -> dict:
    rec = query_one("SELECT * FROM recharge_order WHERE recharge_id=?", (body.get("recharge_order_id"),))
    if not rec:
        raise ApiError(404, 10101, "充值单不存在")
    external = body.get("external_txn_no")
    if not external:
        raise ApiError(422, 10005, "外部交易号不能为空")
    amount = yuan_to_cents(body.get("amount"))
    if amount != rec["amount_cents"]:
        raise ApiError(422, 10005, "回调金额与充值单不一致")
    with transaction() as conn:
        current = dict(conn.execute("SELECT * FROM recharge_order WHERE recharge_id=?", (rec["recharge_id"],)).fetchone())
        existed = conn.execute("SELECT * FROM fund_flow WHERE external_txn_no=?", (external,)).fetchone()
        if existed or current["status"] == "success":
            return {"code": 0, "message": "success"}
        if body.get("status") != "success":
            conn.execute("UPDATE recharge_order SET status='failed' WHERE recharge_id=?", (rec["recharge_id"],))
            return {"code": 0, "message": "success"}
        changed = conn.execute(
            "UPDATE recharge_order SET status='success', external_txn_no=?, paid_at=? WHERE recharge_id=? AND status='pending'",
            (external, iso(), rec["recharge_id"]),
        ).rowcount
        if changed != 1:
            return {"code": 0, "message": "success"}
        conn.execute(
            "UPDATE student SET available_balance_cents = available_balance_cents + ? WHERE user_id=?",
            (amount, rec["user_id"]),
        )
        add_flow(conn, rec["user_id"], "recharge", amount, "success", external=external, remark="充值入账")
    return {"code": 0, "message": "success"}


@app.post("/api/v1/callbacks/payment/recharge")
async def recharge_callback(request: Request):
    raw = await request.body()
    verify_payment_signature(request, raw)
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ApiError(400, 10001, "回调报文不是合法 JSON") from exc
    return apply_recharge_callback(body)


@app.get("/api/v1/income/ledger")
def income_ledger(
    request: Request,
    ledger_status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    student = current_student(request, bound=True)
    rows = query("SELECT * FROM take_order WHERE taker_id=? ORDER BY published_at DESC", (student["user_id"],))
    received = frozen = arbitration = 0
    items = []
    in_progress = []
    for r in rows:
        order = dict(r)
        day = order["published_at"][:10]
        if start_date and day < start_date:
            continue
        if end_date and day > end_date:
            continue
        building = building_of(order["building_id"])
        if order["status"] in {"accepted", "picked_up"}:
            item_status = "in_progress"
            in_progress.append({
                "order_id": order["order_id"],
                "status": order["status"],
                "reward_amount": cents_to_yuan(order["reward_cents"]),
                "updated_at": order["last_status_changed_at"],
            })
        elif order["status"] == "delivered":
            item_status = "frozen"
            frozen += order["reward_cents"]
        elif order["status"] == "appealing":
            item_status = "frozen_pending_arbitration"
            arbitration += order["reward_cents"]
        elif order["status"] == "completed" and order["escrow_status"] == "settled":
            item_status = "received"
            received += order["reward_cents"]
        else:
            continue
        if ledger_status and item_status != ledger_status:
            continue
        if item_status == "in_progress":
            continue
        items.append({
            "order_id": order["order_id"],
            "building_id": order["building_id"],
            "building_name": building["name"] if building else "",
            "reward_amount": cents_to_yuan(order["reward_cents"]),
            "ledger_status": item_status,
            "updated_at": order["last_status_changed_at"],
            "refund_or_withdrawal_status": None,
        })
    data = paginate(items, page, page_size)
    data.update({
        "summary": {
            "received_total": cents_to_yuan(received),
            "frozen_total": cents_to_yuan(frozen),
            "frozen_pending_arbitration_total": cents_to_yuan(arbitration),
        },
        "in_progress_orders": in_progress,
    })
    return ok(data)


@app.post("/api/v1/withdrawals")
async def create_withdrawal(request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], "withdraw_cash", key)
    if cached:
        return cached
    body = await read_json(request)
    amount = yuan_to_cents(body.get("amount"))
    method = (body.get("payout_method") or "").strip()
    account = (body.get("payout_account") or "").strip()
    if not method or not account:
        raise ApiError(422, 10014, "收款方式与收款账号必填")
    if len(account) > 128:
        raise ApiError(422, 10014, "收款账号不能超过 128 字")
    if amount < WITHDRAW_MIN:
        raise ApiError(422, 40002, "提现金额低于最低提现额 1.00 元")
    wid = new_id("wd")
    ts = iso()
    masked = mask_phone(account) if account.isdigit() else (account[:2] + "****")
    with transaction() as conn:
        processing = conn.execute(
            "SELECT * FROM withdraw WHERE user_id=? AND status='processing'",
            (student["user_id"],),
        ).fetchone()
        if processing:
            raise ApiError(409, 30010, "已有处理中的提现申请")
        fresh = conn.execute("SELECT * FROM student WHERE user_id=?", (student["user_id"],)).fetchone()
        if fresh["available_balance_cents"] < amount:
            raise ApiError(422, 40001, "可用余额不足，冻结金额不可提现")
        conn.execute(
            "UPDATE student SET available_balance_cents = available_balance_cents - ? WHERE user_id=?",
            (amount, student["user_id"]),
        )
        conn.execute(
            """INSERT INTO withdraw(withdraw_id, user_id, amount_cents, pay_method, pay_account, status,
               external_no, fail_reason, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'processing', NULL, NULL, ?, ?)""",
            (wid, student["user_id"], amount, method, account, ts, ts),
        )
        add_flow(conn, student["user_id"], "withdraw", amount, "processing", withdraw_id=wid, remark="发起提现")
        payload = ok({
            "withdrawal_id": wid,
            "amount": cents_to_yuan(amount),
            "payout_method_masked": masked,
            "status": "processing",
            "external_payout_no": None,
            "submitted_at": ts,
        }, "提现申请已受理")
        save_idempotency(conn, student["user_id"], "withdraw_cash", key, payload)
    return payload


def apply_payout_callback(body: dict) -> dict:
    rec = query_one("SELECT * FROM withdraw WHERE withdraw_id=?", (body.get("withdrawal_id"),))
    if not rec:
        raise ApiError(404, 10102, "提现单不存在")
    if body.get("amount") is not None and yuan_to_cents(body.get("amount")) != rec["amount_cents"]:
        raise ApiError(422, 10005, "回调金额与提现单不一致")
    external = body.get("external_payout_no")
    if not external:
        raise ApiError(422, 10005, "外部打款单号不能为空")
    ts = iso()
    with transaction() as conn:
        current = dict(conn.execute("SELECT * FROM withdraw WHERE withdraw_id=?", (rec["withdraw_id"],)).fetchone())
        if current["status"] != "processing":
            return {"code": 0, "message": "success"}
        if body.get("status") == "success":
            changed = conn.execute(
                "UPDATE withdraw SET status='paid', external_no=?, updated_at=? WHERE withdraw_id=? AND status='processing'",
                (external, ts, rec["withdraw_id"]),
            ).rowcount
            if changed != 1:
                return {"code": 0, "message": "success"}
            conn.execute(
                "UPDATE fund_flow SET status='success', external_txn_no=? WHERE withdraw_id=? AND type='withdraw'",
                (external, rec["withdraw_id"]),
            )
            notify(conn, rec["user_id"], "withdrawal_result", "提现已到账",
                   f"提现 {cents_to_yuan(rec['amount_cents'])} 元已到账。")
        else:
            changed = conn.execute(
                "UPDATE withdraw SET status='failed', external_no=?, fail_reason=?, updated_at=? WHERE withdraw_id=? AND status='processing'",
                (external, body.get("failure_reason") or "打款失败", ts, rec["withdraw_id"]),
            ).rowcount
            if changed != 1:
                return {"code": 0, "message": "success"}
            conn.execute(
                "UPDATE fund_flow SET status='failed', external_txn_no=? WHERE withdraw_id=? AND type='withdraw'",
                (external, rec["withdraw_id"]),
            )
            conn.execute(
                "UPDATE student SET available_balance_cents = available_balance_cents + ? WHERE user_id=?",
                (rec["amount_cents"], rec["user_id"]),
            )
            add_flow(conn, rec["user_id"], "reversal", rec["amount_cents"], "success",
                     withdraw_id=rec["withdraw_id"], external=f"RV-{rec['withdraw_id']}", remark="提现失败冲正")
            notify(conn, rec["user_id"], "withdrawal_result", "提现失败，金额已退回",
                   f"提现失败，{cents_to_yuan(rec['amount_cents'])} 元已退回可用余额。")
    return {"code": 0, "message": "success"}


@app.post("/api/v1/callbacks/payment/payout")
async def payout_callback(request: Request):
    raw = await request.body()
    verify_payment_signature(request, raw)
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ApiError(400, 10001, "回调报文不是合法 JSON") from exc
    return apply_payout_callback(body)


@app.post("/api/v1/demo/withdrawals/{withdrawal_id}/succeed")
def demo_withdraw_succeed(withdrawal_id: str, request: Request):
    student = current_student(request, bound=True)
    rec = query_one("SELECT * FROM withdraw WHERE withdraw_id=?", (withdrawal_id,))
    if not rec or rec["user_id"] != student["user_id"]:
        raise ApiError(404, 10102, "提现单不存在")
    apply_payout_callback({
        "external_payout_no": f"PO-{withdrawal_id}",
        "withdrawal_id": withdrawal_id,
        "amount": cents_to_yuan(rec["amount_cents"]),
        "status": "success",
    })
    return ok({"withdrawal_id": withdrawal_id, "status": "paid"}, "模拟打款成功")


@app.post("/api/v1/demo/withdrawals/{withdrawal_id}/fail")
def demo_withdraw_fail(withdrawal_id: str, request: Request):
    student = current_student(request, bound=True)
    rec = query_one("SELECT * FROM withdraw WHERE withdraw_id=?", (withdrawal_id,))
    if not rec or rec["user_id"] != student["user_id"]:
        raise ApiError(404, 10102, "提现单不存在")
    apply_payout_callback({
        "external_payout_no": f"PO-{withdrawal_id}",
        "withdrawal_id": withdrawal_id,
        "amount": cents_to_yuan(rec["amount_cents"]),
        "status": "failed",
        "failure_reason": "演示打款失败",
    })
    return ok({"withdrawal_id": withdrawal_id, "status": "failed"}, "模拟打款失败并冲正")


@app.get("/api/v1/withdrawals")
def list_withdrawals(
    request: Request,
    status: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    student = current_student(request, bound=True)
    rows = query("SELECT * FROM withdraw WHERE user_id=? ORDER BY created_at DESC", (student["user_id"],))
    items = []
    for r in rows:
        if status and r["status"] != status:
            continue
        if start_time and r["created_at"] < start_time:
            continue
        if end_time and r["created_at"] > end_time:
            continue
        account = r["pay_account"]
        items.append({
            "withdrawal_id": r["withdraw_id"],
            "amount": cents_to_yuan(r["amount_cents"]),
            "payout_method_masked": mask_phone(account) if account.isdigit() else (account[:2] + "****"),
            "status": r["status"],
            "external_no": r["external_no"],
            "applied_at": r["created_at"],
            "completed_at": r["updated_at"] if r["status"] != "processing" else None,
            "failure_reason": r["fail_reason"],
        })
    return ok(paginate(items, page, page_size))


# ---------------------------------------------------------------------------
# 申诉与纠纷  FR-14 / FR-15
# ---------------------------------------------------------------------------
@app.post("/api/v1/orders/{order_id}/appeals")
async def submit_appeal(order_id: str, request: Request):
    student = current_student(request, bound=True)
    key = require_idempotency(request)
    cached = load_idempotency(student["user_id"], f"appeal:{order_id}", key)
    if cached:
        return cached
    body = await read_json(request)
    reason = body.get("reason")
    description = (body.get("description") or "").strip()
    attachments = require_owned_files(body.get("evidence_urls") or [], student["user_id"], "appeal_evidence")
    if reason not in {"not_delivered", "wrong_order"}:
        raise ApiError(422, 10006, "申诉原因须为没送到门口或送错餐")
    if not description or len(description) > 2000:
        raise ApiError(422, 10006, "申诉说明不能为空且不超过 2000 字")
    with transaction() as conn:
        row = conn.execute("SELECT * FROM take_order WHERE order_id=?", (order_id,)).fetchone()
        if not row:
            raise ApiError(404, 10100, "订单不存在")
        order = dict(row)
        if order["publisher_id"] != student["user_id"]:
            raise ApiError(403, 20111, "只有发布人可以发起申诉")
        if order["status"] != "delivered":
            raise ApiError(409, 30011, "仅已送达且尚未确认收货时可以申诉")
        existed = conn.execute("SELECT * FROM appeal WHERE order_id=?", (order_id,)).fetchone()
        if existed:
            raise ApiError(409, 30012, "该订单已存在申诉单")
        appeal_id = new_id("apl")
        ts = iso()
        conn.execute(
            """INSERT INTO appeal(appeal_id, order_id, resolver_id, reason, description, attachments, status,
               resolution, resolved_at, resolution_reason, created_at)
               VALUES (?, ?, NULL, ?, ?, ?, 'processing', NULL, NULL, NULL, ?)""",
            (appeal_id, order_id, reason, description, json.dumps(attachments, ensure_ascii=False), ts),
        )
        conn.execute(
            """UPDATE take_order SET status='appealing', escrow_status='frozen_pending_arbitration',
               last_status_changed_at=? WHERE order_id=?""",
            (ts, order_id),
        )
        conn.execute(
            "UPDATE fund_flow SET status='frozen_pending_arbitration' WHERE order_id=? AND type='freeze'",
            (order_id,),
        )
        add_status_log(conn, order_id, "delivered", "appealing", "student", student["user_id"], "发布人提交申诉，悬赏冻结待裁定")
        notify(conn, order["publisher_id"], "appeal_and_resolution", "申诉已提交", f"订单 {order_id} 已进入申诉，报酬保持冻结。", order_id)
        if order["taker_id"]:
            notify(conn, order["taker_id"], "appeal_and_resolution", "订单被申诉", f"订单 {order_id} 被发布人申诉，请等待管理员裁定。", order_id)
        payload = ok({
            "appeal_id": appeal_id,
            "order_id": order_id,
            "order_status": "appealing",
            "appeal_status": "processing",
            "fund_status": "frozen_pending_arbitration",
            "submitted_at": ts,
        }, "申诉已提交")
        save_idempotency(conn, student["user_id"], f"appeal:{order_id}", key, payload)
    return payload


def appeal_detail_payload(appeal: dict, viewer_admin: bool = False) -> dict:
    order = get_order(appeal["order_id"])
    supplements = query("SELECT * FROM appeal_supplement WHERE appeal_id=? ORDER BY created_at", (appeal["appeal_id"],))
    resolution = None
    if appeal["status"] == "resolved":
        resolution = {
            "result": appeal["resolution"],
            "reason": appeal["resolution_reason"],
            "resolved_at": appeal["resolved_at"],
            "resolver_id": appeal["resolver_id"],
        }
    data = {
        "appeal_id": appeal["appeal_id"],
        "order_id": appeal["order_id"],
        "reason": appeal["reason"],
        "description": appeal["description"],
        "initial_attachments": json.loads(appeal["attachments"] or "[]"),
        "status": appeal["status"],
        "supplements": [
            {
                "supplement_id": s["supplement_id"],
                "submitter_role": s["party_role"],
                "statement": s["statement"],
                "attachments": json.loads(s["attachments"] or "[]"),
                "submitted_at": s["created_at"],
            }
            for s in supplements
        ],
        "resolution": resolution,
    }
    if viewer_admin:
        publisher = dict(query_one("SELECT * FROM student WHERE user_id=?", (order["publisher_id"],)))
        taker = dict(query_one("SELECT * FROM student WHERE user_id=?", (order["taker_id"],))) if order["taker_id"] else None
        building = building_of(order["building_id"])
        logs = query("SELECT * FROM status_log WHERE order_id=? ORDER BY created_at", (order["order_id"],))
        data["fund_status"] = order["escrow_status"]
        data["order"] = {
            "order_id": order["order_id"],
            "building_id": order["building_id"],
            "building_name": building["name"] if building else "",
            "publisher_id": publisher["user_id"],
            "publisher_name": publisher["name"],
            "publisher_phone": publisher["phone"],
            "taker_id": taker["user_id"] if taker else None,
            "taker_name": taker["name"] if taker else None,
            "taker_phone": taker["phone"] if taker else None,
            "pickup_point": order["pickup_point"],
            "pickup_proof": order["pickup_proof"],
            "dorm_room": order["dorm_room"],
            "target_floor": order["target_floor"],
            "reward_amount": cents_to_yuan(order["reward_cents"]),
            "status": order["status"],
            "escrow_status": order["escrow_status"],
            "delivery_photo_url": order["delivery_photo_url"],
        }
        data["timeline"] = [
            {
                "log_id": r["log_id"],
                "from_status": r["from_status"],
                "to_status": r["to_status"],
                "operator_type": r["operator_type"],
                "operator_masked": r["operator_id"] or r["operator_type"],
                "created_at": r["created_at"],
                "remark": r["remark"],
                "delivery_photo_url": r["delivery_photo_url"],
            }
            for r in logs
        ]
    return data


@app.get("/api/v1/orders/{order_id}/appeal")
def get_order_appeal(order_id: str, request: Request):
    student = current_student(request, bound=True)
    order = get_order(order_id)
    if student["user_id"] not in {order["publisher_id"], order["taker_id"]}:
        audit(student["user_id"], "student", "appeal_forbidden", order_id, request.url.path)
        raise ApiError(403, 20114, "只有纠纷双方可以查看申诉")
    appeal = query_one("SELECT * FROM appeal WHERE order_id=?", (order_id,))
    if not appeal:
        raise ApiError(404, 10103, "该订单没有申诉单")
    return ok(appeal_detail_payload(dict(appeal)))


@app.post("/api/v1/appeals/{appeal_id}/supplements")
async def add_supplement(appeal_id: str, request: Request):
    student = current_student(request, bound=True)
    body = await read_json(request)
    statement = (body.get("statement") or "").strip()
    evidence = require_owned_files(body.get("evidence_urls") or [], student["user_id"], "appeal_evidence")
    if not statement or len(statement) > 2000:
        raise ApiError(422, 10007, "补充陈述不能为空且不超过 2000 字")
    appeal = query_one("SELECT * FROM appeal WHERE appeal_id=?", (appeal_id,))
    if not appeal:
        raise ApiError(404, 10103, "申诉单不存在")
    if appeal["status"] == "resolved":
        raise ApiError(409, 30013, "申诉已裁定，不能再补充材料")
    order = get_order(appeal["order_id"])
    if student["user_id"] == order["publisher_id"]:
        role = "publisher"
    elif student["user_id"] == order["taker_id"]:
        role = "taker"
    else:
        raise ApiError(403, 20114, "只有纠纷双方可以补充材料")
    sid = new_id("sup")
    ts = iso()
    with transaction() as conn:
        conn.execute(
            """INSERT INTO appeal_supplement(supplement_id, appeal_id, submitter_id, party_role, statement, attachments, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (sid, appeal_id, student["user_id"], role, statement, json.dumps(evidence, ensure_ascii=False), ts),
        )
        if appeal["status"] == "awaiting_supplement":
            conn.execute("UPDATE appeal SET status='processing' WHERE appeal_id=?", (appeal_id,))
    latest = "processing" if appeal["status"] == "awaiting_supplement" else appeal["status"]
    return ok({"supplement_id": sid, "submitter_role": role, "submitted_at": ts, "appeal_status": latest})


# ---------------------------------------------------------------------------
# 通知与文件
# ---------------------------------------------------------------------------
@app.get("/api/v1/notifications")
def list_notifications(request: Request, is_read: bool | None = None, page: int = 1, page_size: int = 20):
    student = current_student(request)
    rows = query(
        "SELECT * FROM notify_log WHERE receiver_id=? ORDER BY created_at DESC, rowid DESC",
        (student["user_id"],),
    )
    unread = sum(1 for r in rows if not r["is_read"])
    items = []
    for r in rows:
        if is_read is True and not r["is_read"]:
            continue
        if is_read is False and r["is_read"]:
            continue
        items.append({
            "notification_id": r["notify_id"],
            "order_id": r["order_id"],
            "type": r["type"],
            "title": r["title"],
            "content": r["content"],
            "channel": r["channel"],
            "send_result": r["send_result"],
            "jump_path": r["jump_path"] or "",
            "is_read": bool(r["is_read"]),
            "created_at": r["created_at"],
        })
    data = paginate(items, page, page_size)
    data["unread_count"] = unread
    return ok(data)


@app.post("/api/v1/notifications/read")
async def read_notifications(request: Request):
    student = current_student(request)
    body = await read_json(request)
    has_mark_all = "mark_all" in body and body.get("mark_all") is not None
    has_ids = "notification_ids" in body and body.get("notification_ids") is not None
    if has_mark_all == has_ids:
        raise ApiError(422, 10015, "notification_ids 与 mark_all 须二选一且不能同时传入")
    updated = 0
    if has_mark_all:
        if body.get("mark_all") is not True:
            raise ApiError(422, 10015, "mark_all 须为 true")
        updated = query_one(
            "SELECT COUNT(*) AS n FROM notify_log WHERE receiver_id=? AND is_read=0",
            (student["user_id"],),
        )["n"]
        execute("UPDATE notify_log SET is_read=1 WHERE receiver_id=?", (student["user_id"],))
    else:
        raw_ids = body.get("notification_ids")
        if not isinstance(raw_ids, list) or not raw_ids or not all(isinstance(x, str) and x.strip() for x in raw_ids):
            raise ApiError(422, 10015, "notification_ids 须为非空通知 ID 字符串数组")
        for nid in dict.fromkeys(x.strip() for x in raw_ids):
            updated += execute(
                "UPDATE notify_log SET is_read=1 WHERE notify_id=? AND receiver_id=? AND is_read=0",
                (nid, student["user_id"]),
            ).rowcount
    unread = query_one("SELECT COUNT(*) AS n FROM notify_log WHERE receiver_id=? AND is_read=0", (student["user_id"],))["n"]
    return ok({"updated_count": updated, "unread_count": unread})


MAX_UPLOAD_BYTES = 5 * 1024 * 1024
FILE_URL_RE = re.compile(r"^/api/v1/files/(file_[0-9a-f]+)$")


def detect_image_suffix(content: bytes) -> str:
    if content.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return ".webp"
    raise ApiError(422, 10008, "仅支持 JPG/PNG/WebP 图片，且须为真实图片内容")


@app.post("/api/v1/files/upload")
async def upload_file(request: Request, file: UploadFile = File(...), purpose: str = Form(...)):
    student = current_student(request)
    if purpose not in {"delivery_photo", "appeal_evidence", "identity_verification"}:
        raise ApiError(422, 10008, "上传用途非法")
    content = await file.read()
    if not content or len(content) > MAX_UPLOAD_BYTES:
        raise ApiError(422, 10008, "图片不能为空且单张不超过 5MB")
    suffix = detect_image_suffix(content)
    file_id = new_id("file")
    dest = UPLOAD_DIR / f"{file_id}{suffix}"
    dest.write_bytes(content)
    url = f"/api/v1/files/{file_id}"
    execute(
        "INSERT INTO uploaded_file(file_id, owner_id, purpose, url, created_at) VALUES (?, ?, ?, ?, ?)",
        (file_id, student["user_id"], purpose, url, iso()),
    )
    return ok({"file_id": file_id, "url": url})


@app.get("/api/v1/files/{file_id}")
def download_file(file_id: str, request: Request):
    payload = decode_token(bearer_token(request))
    role = payload.get("role")
    if role == "admin":
        actor = current_admin(request)
        actor_id = actor["admin_id"]
    elif role == "student":
        actor = current_student(request)
        actor_id = actor["user_id"]
    else:
        raise ApiError(403, 20100, "无权访问附件")
    rec = query_one("SELECT * FROM uploaded_file WHERE file_id=?", (file_id,))
    if not rec:
        raise ApiError(404, 10106, "附件不存在")
    if not can_access_file(dict(rec), role, actor_id):
        raise ApiError(403, 20115, "无权查看该附件")
    matches = list(UPLOAD_DIR.glob(f"{file_id}.*"))
    if not matches:
        raise ApiError(404, 10106, "附件不存在")
    return FileResponse(matches[0])


# ---------------------------------------------------------------------------
# 管理治理  FR-03 / FR-15 / FR-18
# ---------------------------------------------------------------------------
@app.get("/api/v1/admin/buildings")
def admin_buildings(request: Request, status: str | None = None, keyword: str | None = None, page: int = 1, page_size: int = 20):
    current_admin(request)
    rows = query("SELECT * FROM building ORDER BY created_at")
    items = []
    for r in rows:
        if status and r["status"] != status:
            continue
        if keyword and keyword not in r["name"]:
            continue
        items.append({
            "building_id": r["building_id"],
            "name": r["name"],
            "status": r["status"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        })
    return ok(paginate(items, page, page_size))


@app.post("/api/v1/admin/buildings")
async def admin_create_building(request: Request):
    admin = current_admin(request)
    body = await read_json(request)
    name = (body.get("name") or "").strip()
    if not name:
        raise ApiError(422, 10009, "楼栋名称不能为空")
    if len(name) > 100:
        raise ApiError(422, 10009, "楼栋名称不能超过 100 字")
    if query_one("SELECT * FROM building WHERE name=?", (name,)):
        raise ApiError(409, 30014, "楼栋名称已存在")
    bid = new_id("bld")
    ts = iso()
    execute(
        "INSERT INTO building(building_id, name, status, created_at, updated_at) VALUES (?, ?, 'enabled', ?, ?)",
        (bid, name, ts, ts),
    )
    audit(admin["admin_id"], "admin", "create_building", bid, request.url.path, f"name:{name}; status:enabled")
    return ok({"building_id": bid, "name": name, "status": "enabled"}, "楼栋已加入白名单")


@app.put("/api/v1/admin/buildings/{building_id}")
async def admin_edit_building(building_id: str, request: Request):
    admin = current_admin(request)
    body = await read_json(request)
    name = (body.get("name") or "").strip()
    if not name:
        raise ApiError(422, 10009, "楼栋名称不能为空")
    if len(name) > 100:
        raise ApiError(422, 10009, "楼栋名称不能超过 100 字")
    building = building_of(building_id)
    if not building:
        raise ApiError(404, 10104, "楼栋不存在")
    other = query_one("SELECT * FROM building WHERE name=? AND building_id<>?", (name, building_id))
    if other:
        raise ApiError(409, 30014, "楼栋名称已存在")
    execute("UPDATE building SET name=?, updated_at=? WHERE building_id=?", (name, iso(), building_id))
    audit(
        admin["admin_id"], "admin", "edit_building", building_id, request.url.path,
        f"name:{building['name']}->{name}; status:{building['status']}",
    )
    return ok({"building_id": building_id, "name": name, "status": building["status"]})


@app.post("/api/v1/admin/buildings/{building_id}/disable")
async def admin_disable_building(building_id: str, request: Request):
    admin = current_admin(request)
    body = await read_optional_json(request)
    raw_reason = body.get("reason")
    if raw_reason is None:
        reason = ""
    elif not isinstance(raw_reason, str):
        raise ApiError(422, 10009, "停用原因须为字符串")
    else:
        reason = raw_reason.strip()
        if len(reason) > 500:
            raise ApiError(422, 10009, "停用原因不能超过 500 字")
    building = building_of(building_id)
    if not building:
        raise ApiError(404, 10104, "楼栋不存在")
    inflight = query_one(
        """SELECT COUNT(*) AS n FROM take_order WHERE building_id=? AND status IN ('accepted','picked_up','delivered','appealing')""",
        (building_id,),
    )["n"]
    ts = iso()
    with transaction() as conn:
        changed = conn.execute(
            "UPDATE building SET status='disabled', updated_at=? WHERE building_id=? AND status='enabled'",
            (ts, building_id),
        ).rowcount
        if changed == 1:
            _audit_in_tx(
                conn, admin["admin_id"], "admin", "disable_building", building_id, request.url.path,
                f"status:enabled->disabled; reason:{reason or '-'}; inflight:{inflight}",
            )
    return ok(
        {"building_id": building_id, "status": "disabled", "affected_in_progress_orders": inflight},
        "楼栋已停用，进行中订单仍可履约",
    )


@app.get("/api/v1/admin/students")
def admin_students(request: Request, verify_status: str | None = None):
    current_admin(request)
    rows = query("SELECT * FROM student ORDER BY created_at")
    items = []
    for r in rows:
        if verify_status and r["verify_status"] != verify_status:
            continue
        items.append(student_public(dict(r)) | {"phone": r["phone"], "claimed_building_id": r["claimed_building_id"]})
    return ok({"items": items, "total": len(items)})


@app.post("/api/v1/admin/students/{student_id}/verify")
async def admin_verify_student(student_id: str, request: Request):
    admin = current_admin(request)
    body = await read_json(request)
    decision = body.get("decision")
    student = query_one("SELECT * FROM student WHERE user_id=?", (student_id,))
    if not student:
        raise ApiError(404, 10105, "学生不存在")
    ts = iso()
    if decision == "approve":
        building_id = body.get("building_id") or student["claimed_building_id"]
        building = building_of(building_id)
        if not building or building["status"] != "enabled":
            raise ApiError(422, 60001, "审核通过时必须核准启用中的白名单楼栋")
        execute(
            """UPDATE student SET verify_status='verified', reject_remark=NULL, claimed_building_id=?, building_id=? WHERE user_id=?""",
            (building_id, building_id, student_id),
        )
        audit(admin["admin_id"], "admin", "verify_student", student_id, request.url.path, "approve")
        return ok({
            "student_id": student_id,
            "verify_status": "verified",
            "building_id": building_id,
            "building_name": building["name"],
            "verified_at": ts,
        }, "审核通过")
    if decision == "reject":
        remark = (body.get("remark") or "").strip()
        if not remark:
            raise ApiError(422, 10010, "驳回时必须填写原因")
        execute("UPDATE student SET verify_status='rejected', reject_remark=? WHERE user_id=?", (remark, student_id))
        audit(admin["admin_id"], "admin", "verify_student", student_id, request.url.path, remark)
        return ok({"student_id": student_id, "verify_status": "rejected", "verified_at": ts}, "已驳回")
    raise ApiError(422, 10010, "审核结论须为 approve 或 reject")


@app.get("/api/v1/admin/appeals")
def admin_appeals(request: Request, status: str | None = None, building_id: str | None = None, page: int = 1, page_size: int = 20):
    current_admin(request)
    rows = query(
        """SELECT a.*, o.building_id, o.reward_cents, b.name AS building_name
           FROM appeal a JOIN take_order o ON a.order_id=o.order_id
           JOIN building b ON o.building_id=b.building_id
           ORDER BY a.created_at DESC"""
    )
    items = []
    for r in rows:
        if status and r["status"] != status:
            continue
        if building_id and r["building_id"] != building_id:
            continue
        items.append({
            "appeal_id": r["appeal_id"],
            "order_id": r["order_id"],
            "building_name": r["building_name"],
            "reward_amount": cents_to_yuan(r["reward_cents"]),
            "reason": r["reason"],
            "status": r["status"],
            "submitted_at": r["created_at"],
            "resolver_id": r["resolver_id"],
            "resolved_at": r["resolved_at"],
        })
    return ok(paginate(items, page, page_size))


@app.get("/api/v1/admin/appeals/{appeal_id}")
def admin_appeal_detail(appeal_id: str, request: Request):
    current_admin(request)
    appeal = query_one("SELECT * FROM appeal WHERE appeal_id=?", (appeal_id,))
    if not appeal:
        raise ApiError(404, 10103, "申诉单不存在")
    return ok(appeal_detail_payload(dict(appeal), viewer_admin=True))


@app.post("/api/v1/admin/appeals/{appeal_id}/request-supplement")
async def admin_request_supplement(appeal_id: str, request: Request):
    admin = current_admin(request)
    body = await read_json(request)
    instruction = (body.get("instruction") or "").strip()
    target = body.get("target")
    if not instruction or target not in {"publisher", "taker", "both"}:
        raise ApiError(422, 10011, "须填写补证指引并指定对象")
    if len(instruction) > 1000:
        raise ApiError(422, 10011, "补证指引不能超过 1000 字")
    appeal = query_one("SELECT * FROM appeal WHERE appeal_id=?", (appeal_id,))
    if not appeal:
        raise ApiError(404, 10103, "申诉单不存在")
    if appeal["status"] == "resolved":
        raise ApiError(409, 30015, "申诉已裁定")
    order = get_order(appeal["order_id"])
    with transaction() as conn:
        conn.execute("UPDATE appeal SET status='awaiting_supplement' WHERE appeal_id=?", (appeal_id,))
        if target in {"publisher", "both"}:
            notify(conn, order["publisher_id"], "appeal_and_resolution", "请补充申诉材料", instruction, order["order_id"])
        if target in {"taker", "both"} and order["taker_id"]:
            notify(conn, order["taker_id"], "appeal_and_resolution", "请补充申诉材料", instruction, order["order_id"])
    audit(admin["admin_id"], "admin", "request_supplement", appeal_id, request.url.path, instruction)
    return ok({
        "appeal_id": appeal_id,
        "status": "awaiting_supplement",
        "notification_result": {"success": True, "channels": ["in_app"], "failure_reason": None},
    })


@app.post("/api/v1/admin/appeals/{appeal_id}/resolve")
async def admin_resolve_appeal(appeal_id: str, request: Request):
    admin = current_admin(request)
    key = require_idempotency(request)
    cached = load_idempotency(admin["admin_id"], f"resolve:{appeal_id}", key)
    if cached:
        return cached
    body = await read_json(request)
    resolution = body.get("result")
    reason = (body.get("reason") or "").strip()
    if resolution not in {"refund_publisher", "pay_taker"}:
        raise ApiError(422, 10012, "裁定结论须二选一")
    if not reason:
        raise ApiError(422, 10012, "裁定理由不能为空")
    if len(reason) > 2000:
        raise ApiError(422, 10012, "裁定理由不能超过 2000 字")
    notify_targets: list[tuple[str, str]] = []
    with transaction() as conn:
        appeal = conn.execute("SELECT * FROM appeal WHERE appeal_id=?", (appeal_id,)).fetchone()
        if not appeal:
            raise ApiError(404, 10103, "申诉单不存在")
        if appeal["status"] == "resolved":
            raise ApiError(409, 30016, "申诉已裁定，不能再次裁定")
        if appeal["status"] not in {"processing", "awaiting_supplement"}:
            raise ApiError(409, 30016, "当前申诉状态不能裁定")
        order = dict(conn.execute("SELECT * FROM take_order WHERE order_id=?", (appeal["order_id"],)).fetchone())
        ts = iso()
        appeal_changed = conn.execute(
            """UPDATE appeal SET status='resolved', resolver_id=?, resolution=?, resolution_reason=?, resolved_at=?
               WHERE appeal_id=? AND status IN ('processing', 'awaiting_supplement')""",
            (admin["admin_id"], resolution, reason, ts, appeal_id),
        ).rowcount
        if appeal_changed != 1:
            raise ApiError(409, 30016, "申诉已裁定，不能再次裁定")
        order_changed = conn.execute(
            """UPDATE take_order SET status='completed', last_status_changed_at=?
               WHERE order_id=? AND status='appealing'""",
            (ts, order["order_id"]),
        ).rowcount
        if order_changed != 1:
            raise ApiError(409, 30016, "订单状态已变化，不能裁定")
        add_status_log(conn, order["order_id"], "appealing", "completed", "admin", admin["admin_id"], f"裁定：{resolution}；{reason}")
        if resolution == "pay_taker":
            settle_to_taker(conn, order, "申诉裁定付给代取方")
            direction = "settle_to_taker"
        else:
            refund_publisher(conn, order, "申诉裁定退回发布人")
            direction = "refund_to_publisher"
            _audit_in_tx(
                conn, admin["admin_id"], "admin", "penalty_taker", order["taker_id"], request.url.path,
                f"order:{order['order_id']}; resolver:{admin['admin_id']}; 裁定委托方有理，记录代取方违约",
            )
        payload = ok({
            "appeal_id": appeal_id,
            "appeal_status": "resolved",
            "order_id": order["order_id"],
            "order_status": "completed",
            "fund_settlement_direction": direction,
            "resolver_id": admin["admin_id"],
            "resolved_at": ts,
            "reason": reason,
        }, "裁定完成")
        save_idempotency(conn, admin["admin_id"], f"resolve:{appeal_id}", key, payload)
        notify_targets.append((order["publisher_id"], order["order_id"]))
        if order["taker_id"]:
            notify_targets.append((order["taker_id"], order["order_id"]))
    for receiver_id, oid in notify_targets:
        try:
            with transaction() as conn:
                notify(
                    conn, receiver_id, "appeal_and_resolution", "申诉已裁定",
                    f"订单 {oid} 裁定结果：{resolution}。{reason}", oid,
                )
        except Exception as exc:
            try:
                audit(admin["admin_id"], "admin", "resolve_notify_error", appeal_id, request.url.path, str(exc))
            except Exception:
                pass
    return payload


@app.get("/api/v1/admin/orders")
def admin_orders(
    request: Request,
    building_id: str | None = None,
    status: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    current_admin(request)
    rows = query("SELECT * FROM take_order ORDER BY published_at DESC")
    items = []
    for r in rows:
        order = dict(r)
        if building_id and order["building_id"] != building_id:
            continue
        if status and order["status"] != status:
            continue
        if start_time and order["published_at"] < start_time:
            continue
        if end_time and order["published_at"] > end_time:
            continue
        if keyword and keyword not in order["order_id"] and keyword not in (order["publisher_id"] or "") and keyword not in (order["taker_id"] or ""):
            continue
        publisher = query_one("SELECT name FROM student WHERE user_id=?", (order["publisher_id"],))
        taker = query_one("SELECT name FROM student WHERE user_id=?", (order["taker_id"],)) if order["taker_id"] else None
        building = building_of(order["building_id"])
        items.append({
            "order_id": order["order_id"],
            "building_id": order["building_id"],
            "building_name": building["name"] if building else "",
            "publisher_id": order["publisher_id"],
            "publisher_name": publisher["name"] if publisher else None,
            "taker_id": order["taker_id"],
            "taker_name": taker["name"] if taker else None,
            "reward_amount": cents_to_yuan(order["reward_cents"]),
            "status": order["status"],
            "escrow_status": order["escrow_status"],
            "created_at": order["published_at"],
            "accept_deadline": order["accept_deadline"],
        })
    return ok(paginate(items, page, page_size))


@app.get("/api/v1/admin/fund-flows")
def admin_flows(
    request: Request,
    owner_user_id: str | None = None,
    order_id: str | None = None,
    withdrawal_id: str | None = None,
    flow_type: str | None = None,
    status: str | None = None,
    external_txn_no: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    page: int = 1,
    page_size: int = 20,
):
    current_admin(request)
    rows = query("SELECT * FROM fund_flow ORDER BY created_at DESC")
    items = []
    for r in rows:
        if owner_user_id and r["owner_user_id"] != owner_user_id:
            continue
        if order_id and r["order_id"] != order_id:
            continue
        if withdrawal_id and r["withdraw_id"] != withdrawal_id:
            continue
        if flow_type and r["type"] != flow_type:
            continue
        if status and r["status"] != status:
            continue
        if external_txn_no and r["external_txn_no"] != external_txn_no:
            continue
        if start_time and r["created_at"] < start_time:
            continue
        if end_time and r["created_at"] > end_time:
            continue
        owner = query_one("SELECT name FROM student WHERE user_id=?", (r["owner_user_id"],))
        item = flow_item(r)
        item.update({
            "owner_user_id": r["owner_user_id"],
            "owner_name": owner["name"] if owner else None,
            "adjust_admin_id": r["adjust_admin_id"],
        })
        items.append(item)
    return ok(paginate(items, page, page_size))


@app.post("/api/v1/admin/wallet/adjust")
async def admin_adjust(request: Request):
    admin = current_admin(request)
    key = require_idempotency(request)
    cached = load_idempotency(admin["admin_id"], "adjust", key)
    if cached:
        return cached
    body = await read_json(request)
    student_id = body.get("student_id")
    direction = body.get("direction")
    reason = (body.get("reason") or "").strip()
    amount = yuan_to_cents(body.get("amount"))
    if direction not in {"increase", "decrease"} or amount <= 0 or not reason:
        raise ApiError(422, 10013, "调账方向、正数金额与原因均必填")
    student = query_one("SELECT * FROM student WHERE user_id=?", (student_id,))
    if not student:
        raise ApiError(404, 10105, "学生不存在")
    if direction == "decrease" and student["available_balance_cents"] < amount:
        raise ApiError(422, 40001, "可用余额不足，无法扣减")
    delta = amount if direction == "increase" else -amount
    with transaction() as conn:
        conn.execute(
            "UPDATE student SET available_balance_cents = available_balance_cents + ? WHERE user_id=?",
            (delta, student_id),
        )
        flow_id = add_flow(conn, student_id, "adjustment", delta, "success", admin_id=admin["admin_id"],
                           remark=f"{direction}:{reason}")
        fresh = conn.execute("SELECT available_balance_cents FROM student WHERE user_id=?", (student_id,)).fetchone()
        payload = ok({
            "flow_id": flow_id,
            "student_id": student_id,
            "amount": cents_to_yuan(amount),
            "direction": direction,
            "balance_after": cents_to_yuan(fresh["available_balance_cents"]),
            "admin_id": admin["admin_id"],
            "operated_at": iso(),
        }, "调账完成")
        save_idempotency(conn, admin["admin_id"], "adjust", key, payload)
    return payload


# ---------------------------------------------------------------------------
# 后台任务：超时关闭扫描与异步补偿重试
# ---------------------------------------------------------------------------
async def timeout_worker():
    while True:
        try:
            expire_due_orders()
            process_async_tasks()
        except Exception:
            pass
        await asyncio.sleep(TIMEOUT_SCAN_SECONDS)


# ---------------------------------------------------------------------------
# 前端静态资源
# ---------------------------------------------------------------------------
app.mount("/student", StaticFiles(directory=str(FRONTEND / "student"), html=True), name="student")
app.mount("/admin", StaticFiles(directory=str(FRONTEND / "admin"), html=True), name="admin")


@app.get("/")
def index():
    return FileResponse(FRONTEND / "student" / "index.html")
