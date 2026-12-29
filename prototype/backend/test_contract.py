"""Contract and fund-path regression checks against doc/openapi.yaml."""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request
import uuid

from common import PAY_SECRET

BASE = "http://127.0.0.1:8080"


def req(method, path, data=None, token=None, idem=False, headers=None, raw=None):
    hdrs = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = "Bearer " + token
    if idem:
        hdrs["Idempotency-Key"] = str(uuid.uuid4())
    if headers:
        hdrs.update(headers)
    body = raw if raw is not None else (None if data is None else json.dumps(data).encode("utf-8"))
    request = urllib.request.Request(BASE + path, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request) as resp:
            payload = resp.read().decode("utf-8")
            return resp.status, json.loads(payload) if payload else {}
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8")
        return exc.code, json.loads(payload) if payload else {}


def login(account):
    code, body = req("POST", "/api/v1/auth/student/login", {"campus_account": account, "credential": "123456"})
    assert code == 200 and body["code"] == 0, body
    token = body["data"]["access_token"]
    assert token.count(".") == 2, token
    return token


def admin_login():
    code, body = req("POST", "/api/v1/admin/auth/login", {"account": "A001", "password": "admin123"})
    assert code == 200, body
    return body["data"]["access_token"]


def pay_headers(payload: dict) -> tuple[bytes, dict]:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(PAY_SECRET.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Payment-Signature": signature, "Content-Type": "application/json"}


def reconstruct(flows):
    balance = 0
    for item in reversed(flows):
        amount = int(round(float(item["amount"]) * 100))
        signed = int(round(float(item.get("signed_amount", item["amount"])) * 100))
        kind = item["flow_type"]
        status = item["status"]
        if kind == "recharge" and status == "success":
            balance += amount
        elif kind == "unfreeze" and status == "success":
            balance += amount
        elif kind == "refund" and status == "success":
            balance += amount
        elif kind == "reversal" and status == "success":
            balance += amount
        elif kind == "freeze" and status in {"success", "frozen_pending_arbitration"}:
            balance -= amount
        elif kind == "withdraw" and status in {"processing", "success", "failed"}:
            balance -= amount
        elif kind == "adjustment" and status == "success":
            balance += signed
    return balance


PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c4944415408d763f8cfc000000003000118dd8db00000000049454e44ae426082"
)


def upload(token, purpose):
    boundary = "----ssd" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\n{purpose}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.png\"\r\n"
        f"Content-Type: image/png\r\n\r\n"
    ).encode("utf-8") + PNG_1X1 + f"\r\n--{boundary}--\r\n".encode("utf-8")
    request = urllib.request.Request(
        BASE + "/api/v1/files/upload",
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(request) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    assert payload["code"] == 0, payload
    return payload["data"]["url"]


def download(token, url):
    request = urllib.request.Request(BASE + url, headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(request) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main():
    req("POST", "/api/v1/demo/reset", {})
    zhang = login("20230001")
    li = login("20230002")
    wang = login("20230003")
    zhao = login("20230004")
    admin = admin_login()

    code, body = req("GET", "/api/v1/wallet/overview", token=zhao)
    assert code == 403, body

    code, overview = req("GET", "/api/v1/wallet/overview", token=zhang)
    assert code == 200, overview
    for key in [
        "available_balance", "frozen_amount", "frozen_as_publisher_amount",
        "frozen_as_taker_amount", "frozen_pending_arbitration_amount", "total_received_amount",
    ]:
        assert key in overview["data"], overview

    code, created = req("POST", "/api/v1/orders", {
        "pickup_point": "东门外卖柜",
        "pickup_proof": "美团取餐码 3821",
        "dorm_room": "408",
        "target_floor": "4",
        "reward_amount": "2.00",
        "accept_time_limit_minutes": 15,
    }, token=zhang, idem=True)
    assert code == 200, created
    oid = created["data"]["order_id"]

    code, detail = req("GET", f"/api/v1/orders/{oid}", token=zhang)
    assert detail["data"]["settlement_status"] is None, detail

    code, disabled = req("POST", "/api/v1/admin/buildings/bld_py3/disable", {}, token=admin)
    assert code == 200 and "affected_in_progress_orders" in disabled["data"], disabled

    code, blocked = req("POST", "/api/v1/orders", {
        "pickup_point": "东门", "pickup_proof": "1", "dorm_room": "101",
        "target_floor": "1", "reward_amount": "1.00", "accept_time_limit_minutes": 10,
    }, token=zhang, idem=True)
    assert code == 422, blocked

    code, accepted = req("POST", f"/api/v1/orders/{oid}/accept", {}, token=li, idem=True)
    assert code == 422, accepted

    req("POST", "/api/v1/demo/reset", {})
    zhang = login("20230001")
    li = login("20230002")
    admin = admin_login()
    code, created = req("POST", "/api/v1/orders", {
        "pickup_point": "东门外卖柜",
        "pickup_proof": "<img src=x onerror=alert(1)>",
        "dorm_room": "408",
        "target_floor": "4",
        "reward_amount": "2.00",
        "accept_time_limit_minutes": 15,
    }, token=zhang, idem=True)
    oid = created["data"]["order_id"]
    req("POST", f"/api/v1/orders/{oid}/accept", {}, token=li, idem=True)
    req("POST", "/api/v1/admin/buildings/bld_py3/disable", {}, token=admin)
    pickup_key = str(uuid.uuid4())
    code, picked = req("POST", f"/api/v1/orders/{oid}/pickup", {}, token=li, headers={"Idempotency-Key": pickup_key})
    assert code == 200 and picked["data"]["status"] == "picked_up", picked
    code, picked_again = req("POST", f"/api/v1/orders/{oid}/pickup", {}, token=li, headers={"Idempotency-Key": pickup_key})
    assert picked_again["data"]["status_log"]["operator_masked"], picked_again
    code, external = req("POST", f"/api/v1/orders/{oid}/deliver", {"delivery_photo_url": "https://evil.example/steal"}, token=li, idem=True)
    assert code == 422, external
    own_photo = upload(li, "delivery_photo")
    other_photo = upload(zhang, "delivery_photo")
    code, stolen = req("POST", f"/api/v1/orders/{oid}/deliver", {"delivery_photo_url": other_photo}, token=li, idem=True)
    assert code == 422, stolen
    code, delivered = req("POST", f"/api/v1/orders/{oid}/deliver", {"delivery_photo_url": own_photo}, token=li, idem=True)
    assert code == 200 and delivered["data"]["escrow_status"] == "frozen", delivered
    assert download(zhang, own_photo) == 200
    assert download(wang, own_photo) == 403
    code, confirmed = req("POST", f"/api/v1/orders/{oid}/confirm-receipt", {}, token=zhang, idem=True)
    assert code == 200 and confirmed["data"]["settlement_amount"] == "2.00", confirmed

    code, recharge = req("POST", "/api/v1/wallet/recharges", {"amount": "5.00", "payment_channel": "wechat_pay"}, token=zhang, idem=True)
    assert code == 200 and "recharge_order_id" in recharge["data"] and "pay_params" in recharge["data"], recharge
    raw, headers = pay_headers({
        "external_txn_no": "TXN-UNSIGNED",
        "recharge_order_id": recharge["data"]["recharge_order_id"],
        "amount": "5.00",
        "status": "success",
    })
    code, unsigned = req("POST", "/api/v1/callbacks/payment/recharge", raw=raw, headers={"Content-Type": "application/json"})
    assert code == 401, unsigned
    code, signed = req("POST", "/api/v1/callbacks/payment/recharge", raw=raw, headers=headers)
    assert code == 200 and signed["code"] == 0, signed
    code, replay = req("POST", "/api/v1/callbacks/payment/recharge", raw=raw, headers=headers)
    assert code == 200, replay

    code, wd = req("POST", "/api/v1/withdrawals", {
        "amount": "1.00", "payout_method": "wechat_balance", "payout_account": "wechat",
    }, token=li, idem=True)
    assert code == 200 and wd["data"]["status"] == "processing", wd
    code, again = req("POST", "/api/v1/withdrawals", {
        "amount": "1.00", "payout_method": "wechat_balance", "payout_account": "wechat",
    }, token=li, idem=True)
    assert code == 409, again
    fail_raw, fail_headers = pay_headers({
        "external_payout_no": "PO-FAIL-1",
        "withdrawal_id": wd["data"]["withdrawal_id"],
        "amount": "1.00",
        "status": "failed",
        "failure_reason": "渠道失败",
    })
    code, failed = req("POST", "/api/v1/callbacks/payment/payout", raw=fail_raw, headers=fail_headers)
    assert code == 200, failed
    li_me = req("GET", "/api/v1/students/me", token=li)[1]["data"]
    li_flows = req("GET", "/api/v1/wallet/flows", token=li)[1]["data"]["items"]
    assert reconstruct(li_flows) == int(round(float(li_me["available_balance"]) * 100)), (li_me, li_flows)
    failed_wd = [f for f in li_flows if f["flow_type"] == "withdraw"][0]
    assert failed_wd["status"] == "failed" and failed_wd["external_txn_no"] == "PO-FAIL-1", failed_wd
    code, listed = req("GET", "/api/v1/withdrawals?status=failed", token=li)
    assert listed["data"]["items"][0]["external_no"] == "PO-FAIL-1", listed

    req("POST", "/api/v1/demo/reset", {})
    zhang = login("20230001")
    li = login("20230002")
    admin = admin_login()
    code, created = req("POST", "/api/v1/orders", {
        "pickup_point": "西侧货架", "pickup_proof": "A3", "dorm_room": "301",
        "target_floor": "3", "reward_amount": "3.00", "accept_time_limit_minutes": 20,
    }, token=zhang, idem=True)
    assert code == 200, created
    oid2 = created["data"]["order_id"]
    req("POST", f"/api/v1/orders/{oid2}/accept", {}, token=li, idem=True)
    req("POST", f"/api/v1/orders/{oid2}/pickup", {}, token=li, idem=True)
    req("POST", f"/api/v1/orders/{oid2}/deliver", {"delivery_photo_url": upload(li, "delivery_photo")}, token=li, idem=True)
    evidence = upload(zhang, "appeal_evidence")
    code, bad_evidence = req("POST", f"/api/v1/orders/{oid2}/appeals", {
        "reason": "not_delivered",
        "description": "门口没有餐",
        "evidence_urls": ["https://evil.example/admin-token"],
    }, token=zhang, idem=True)
    assert code == 422, bad_evidence
    code, appeal = req("POST", f"/api/v1/orders/{oid2}/appeals", {
        "reason": "not_delivered",
        "description": "门口没有餐",
        "evidence_urls": [evidence],
    }, token=zhang, idem=True)
    assert code == 200 and appeal["data"]["fund_status"] == "frozen_pending_arbitration", appeal
    code, detail = req("GET", f"/api/v1/orders/{oid2}/appeal", token=zhang)
    assert detail["data"]["initial_attachments"] == [evidence], detail
    assert download(li, evidence) == 200
    assert download(wang, evidence) == 403
    code, resolved = req("POST", f"/api/v1/admin/appeals/{appeal['data']['appeal_id']}/resolve", {
        "result": "refund_publisher",
        "reason": "现场证据支持未送达",
    }, token=admin, idem=True)
    assert code == 200 and resolved["data"]["fund_settlement_direction"] == "refund_to_publisher", resolved

    code, flows = req("GET", "/api/v1/wallet/flows", token=zhang)
    freeze_left = [f for f in flows["data"]["items"] if f["flow_type"] == "freeze" and f["status"] == "frozen_pending_arbitration"]
    assert not freeze_left, freeze_left
    me = req("GET", "/api/v1/students/me", token=zhang)[1]["data"]
    rebuilt = reconstruct(flows["data"]["items"])
    assert rebuilt == int(round(float(me["available_balance"]) * 100)), (rebuilt, me["available_balance"], flows["data"]["items"])

    code, notes = req("GET", "/api/v1/notifications", token=zhang)
    assert "notification_id" in notes["data"]["items"][0], notes
    code, marked = req("POST", "/api/v1/notifications/read", {"mark_all": True}, token=zhang)
    assert marked["data"]["updated_count"] >= 1 and marked["data"]["unread_count"] == 0, marked

    code, too_long = req("POST", "/api/v1/orders", {
        "pickup_point": "东" * 101, "pickup_proof": "A3", "dorm_room": "301",
        "target_floor": "3", "reward_amount": "1.00", "accept_time_limit_minutes": 10,
    }, token=zhang, idem=True)
    assert code == 422, too_long
    code, bad_json = req("POST", "/api/v1/orders", raw=b"{", token=zhang, idem=True, headers={"Content-Type": "application/json"})
    assert code == 400, bad_json
    code, admin_flows = req("GET", f"/api/v1/admin/fund-flows?owner_user_id={req('GET','/api/v1/students/me', token=zhang)[1]['data']['user_id']}", token=admin)
    assert all(item["owner_user_id"] == req("GET", "/api/v1/students/me", token=zhang)[1]["data"]["user_id"] for item in admin_flows["data"]["items"]), admin_flows

    print("CONTRACT CHECKS PASSED")


if __name__ == "__main__":
    main()
