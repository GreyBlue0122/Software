"""Shared API envelope, money, JWT and error helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from db import TZ, now

SECRET = "shunshoudai-prototype-secret"
PAY_SECRET = "shunshoudai-pay-demo-secret"
TOKEN_TTL = 7200
MONEY_RE = re.compile(r"^\d+(\.\d{1,2})?$")
REQUEST_ID: ContextVar[str | None] = ContextVar("request_id", default=None)

STATUS_LABEL = {
    "pending_accept": "待接单",
    "accepted": "已接单",
    "picked_up": "已取餐",
    "delivered": "已送达",
    "appealing": "申诉中",
    "completed": "已完成",
    "closed": "已关闭",
    "withdrawn": "已撤回",
}

ESCROW_LABEL = {
    "pending_freeze": "待冻结",
    "freeze_failed": "冻结失败",
    "frozen": "已冻结",
    "frozen_pending_arbitration": "冻结待裁定",
    "settled": "已解冻结算",
    "refunded": "已原路退回",
}

TERMINAL = {"completed", "closed", "withdrawn"}
IN_PROGRESS = {"pending_accept", "accepted", "picked_up"}
PENDING_CONFIRM = {"delivered", "appealing"}


class ApiError(Exception):
    def __init__(self, http_status: int, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.data = data


def request_id() -> str:
    return uuid.uuid4().hex


def current_request_id() -> str:
    return REQUEST_ID.get() or request_id()


def envelope(code: int, message: str, data: Any = None, rid: str | None = None) -> dict:
    return {"code": code, "message": message, "data": data, "request_id": rid or current_request_id()}


def ok(data: Any = None, message: str = "ok") -> dict:
    return envelope(0, message, data)


def error_response(exc: ApiError, rid: str | None = None) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content=envelope(exc.code, exc.message, exc.data, rid))


def yuan_to_cents(value: Any) -> int:
    if not isinstance(value, str) or not MONEY_RE.match(value):
        raise ApiError(422, 10001, "金额须为最多两位小数的非负十进制字符串")
    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ApiError(422, 10001, "金额格式非法") from exc
    return int(amount * 100)


def cents_to_yuan(cents: int) -> str:
    return f"{Decimal(abs(cents)) / Decimal(100):.2f}"


def signed_yuan(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{cents_to_yuan(cents)}"


def mask_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    if len(phone) < 7:
        return phone[0] + "****"
    return phone[:3] + "****" + phone[-4:]


def mask_name(name: str | None) -> str:
    if not name:
        return "*"
    if len(name) == 1:
        return name
    return name[0] + "*" * (len(name) - 1)


def remaining_seconds(deadline: str) -> int:
    delta = parse_deadline(deadline) - now()
    return max(0, int(delta.total_seconds()))


def parse_deadline(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt


def status_group(status: str) -> str:
    if status in IN_PROGRESS:
        return "in_progress"
    if status in PENDING_CONFIRM:
        return "pending_confirmation"
    return "history"


def settlement_status(escrow: str, status: str) -> str | None:
    if status == "completed" and escrow == "settled":
        return "已到账"
    if status == "completed" and escrow == "refunded":
        return "已原路退回"
    if status in {"closed", "withdrawn"} and escrow == "refunded":
        return "已原路退回"
    return None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def issue_token(payload: dict) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    body = dict(payload)
    issued = int(now().timestamp())
    body["iat"] = issued
    body["exp"] = issued + TOKEN_TTL
    raw = _b64(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{raw}".encode("ascii")
    sig = _b64(hmac.new(SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest())
    return f"{header}.{raw}.{sig}"


def decode_token(token: str) -> dict:
    try:
        header, raw, sig = token.split(".")
    except ValueError as exc:
        raise ApiError(401, 20001, "访问令牌无效") from exc
    signing_input = f"{header}.{raw}".encode("ascii")
    expect = _b64(hmac.new(SECRET.encode("utf-8"), signing_input, hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expect):
        raise ApiError(401, 20001, "访问令牌无效")
    payload = json.loads(_b64decode(raw).decode("utf-8"))
    if int(payload.get("exp", 0)) < int(now().timestamp()):
        raise ApiError(401, 20001, "访问令牌已过期")
    return payload


def bearer_token(request: Request) -> str:
    header = request.headers.get("Authorization") or ""
    if not header.startswith("Bearer "):
        raise ApiError(401, 20001, "未登录或令牌缺失")
    return header[7:].strip()


def require_idempotency(request: Request) -> str:
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key:
        raise ApiError(400, 10002, "写操作必须携带 Idempotency-Key")
    return key


def sign_payment_body(raw: bytes) -> str:
    return hmac.new(PAY_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()


def verify_payment_signature(request: Request, raw: bytes) -> None:
    signature = (request.headers.get("X-Payment-Signature") or "").strip()
    expected = sign_payment_body(raw)
    if not signature or not hmac.compare_digest(signature, expected):
        raise ApiError(401, 20003, "支付回调验签失败")
