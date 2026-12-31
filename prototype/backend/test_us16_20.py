"""Acceptance and regression tests for US-16 ~ US-20.

Covers:
- US-16 (UC-08 / FR-08 / API-15): delivery proof, state guard, notification & frozen reward
- US-17 (UC-09 / FR-09 / API-16): abandon before pickup, return to pool & access revocation
- US-18 (UC-12 / FR-12 / API-08): confirm receipt, exact payout & ledger entry
- US-19 (UC-13 / FR-13 / API-20): received / frozen / arbitration / in-progress ledger
- US-20 (UC-02 / FR-04 / US-20): cross-building isolation on list, preview, detail & accept
"""

from __future__ import annotations

import sys
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import db  # noqa: E402
import main  # noqa: E402


PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c4944415408d763f8cfc000000003000118dd8db00000000049454e44ae426082"
)


@pytest.fixture()
def client():
    db.reset_database()
    with TestClient(main.app) as test_client:
        yield test_client


def auth_headers(token: str, idem_key: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if idem_key is not None:
        headers["Idempotency-Key"] = idem_key
    return headers


def login_student(client: TestClient, account: str, credential: str = "123456") -> dict:
    resp = client.post(
        "/api/v1/auth/student/login",
        json={"campus_account": account, "credential": credential},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def create_order(client: TestClient, token: str, **overrides) -> dict:
    payload = {
        "pickup_point": "东门外卖柜",
        "pickup_proof": "取餐码：美团 8848",
        "dorm_room": "408",
        "target_floor": "4",
        "reward_amount": "3.00",
        "accept_time_limit_minutes": 15,
    }
    payload.update(overrides)
    resp = client.post("/api/v1/orders", json=payload, headers=auth_headers(token, str(uuid.uuid4())))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def upload_image(client: TestClient, token: str, purpose: str = "delivery_photo") -> str:
    resp = client.post(
        "/api/v1/files/upload",
        data={"purpose": purpose},
        files={"file": ("proof.png", PNG_1X1, "image/png")},
        headers=auth_headers(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["url"]


def accept(client: TestClient, token: str, order_id: str) -> None:
    resp = client.post(
        f"/api/v1/orders/{order_id}/accept",
        json={},
        headers=auth_headers(token, str(uuid.uuid4())),
    )
    assert resp.status_code == 200, resp.text


def pickup(client: TestClient, token: str, order_id: str) -> None:
    resp = client.post(
        f"/api/v1/orders/{order_id}/pickup",
        json={},
        headers=auth_headers(token, str(uuid.uuid4())),
    )
    assert resp.status_code == 200, resp.text


def advance_to_delivered(
    client: TestClient,
    pub_token: str,
    taker_token: str,
    reward: str = "3.50",
) -> str:
    order = create_order(client, pub_token, reward_amount=reward)
    order_id = order["order_id"]
    accept(client, taker_token, order_id)
    pickup(client, taker_token, order_id)
    photo_url = upload_image(client, taker_token)
    resp = client.post(
        f"/api/v1/orders/{order_id}/deliver",
        json={"delivery_photo_url": photo_url, "remark": "放门口了"},
        headers=auth_headers(taker_token, str(uuid.uuid4())),
    )
    assert resp.status_code == 200, resp.text
    return order_id


def balance_cents_of(client: TestClient, token: str) -> int:
    me = client.get("/api/v1/students/me", headers=auth_headers(token)).json()["data"]
    return int(round(float(me["available_balance"]) * 100))


# ---------------------------------------------------------------------------
# US-16: 标记已送达（UC-08 / FR-08 / API-15）
# ---------------------------------------------------------------------------
def test_us16_deliver_requires_picked_up_photo_and_keeps_reward_frozen(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = create_order(client, zhang, reward_amount="2.50")["order_id"]
    accept(client, li, oid)

    li_photo = upload_image(client, li)

    # 已接单但尚未取餐：不能跨状态直接送达
    r_before_pickup = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json={"delivery_photo_url": li_photo, "remark": "想提前点送达"},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert r_before_pickup.status_code == 409
    assert r_before_pickup.json()["code"] == 30008

    pickup(client, li, oid)
    balance_before = balance_cents_of(client, li)

    # 送达照片必填
    r_no_photo = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json={},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert r_no_photo.status_code == 422
    assert r_no_photo.json()["code"] == 10008

    # 必须使用本人上传的送达照片
    zhang_photo = upload_image(client, zhang)
    r_foreign_photo = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json={"delivery_photo_url": zhang_photo},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert r_foreign_photo.status_code == 422
    assert r_foreign_photo.json()["code"] == 10008

    key = str(uuid.uuid4())
    body = {"delivery_photo_url": li_photo, "remark": "已放到 408 门口"}
    r_ok = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json=body,
        headers=auth_headers(li, key),
    )
    assert r_ok.status_code == 200, r_ok.text
    data = r_ok.json()["data"]
    assert data["status"] == "delivered"
    assert data["escrow_status"] == "frozen"
    assert data["delivery_photo_url"] == li_photo

    row = db.query_one("SELECT status, escrow_status, delivery_photo_url FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "delivered"
    assert row["escrow_status"] == "frozen"
    assert row["delivery_photo_url"] == li_photo
    assert db.query_one(
        "SELECT * FROM status_log WHERE order_id=? AND to_status='delivered' AND delivery_photo_url=?",
        (oid, li_photo),
    )
    assert db.query_one(
        "SELECT * FROM notify_log WHERE receiver_id='stu_zhang' AND order_id=? AND type='delivered'",
        (oid,),
    )
    # 标记送达只留证，不结算；代取方余额不变
    assert balance_cents_of(client, li) == balance_before

    # 同一幂等键、同一参数：返回首次结果
    r_repeat = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json=body,
        headers=auth_headers(li, key),
    )
    assert r_repeat.status_code == 200
    assert r_repeat.json()["data"] == data

    # 同一幂等键、不同参数：必须拒绝，避免把不同留证请求混为一次
    r_conflict = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json={"delivery_photo_url": li_photo, "remark": "换一条备注"},
        headers=auth_headers(li, key),
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == 30009


# ---------------------------------------------------------------------------
# US-17: 放弃已接需求（UC-09 / FR-09 / API-16）
# ---------------------------------------------------------------------------
def test_us17_abandon_returns_to_pool_and_revokes_sensitive_view(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = create_order(client, zhang, reward_amount="3.00")["order_id"]
    accept(client, li, oid)
    deadline = db.query_one("SELECT accept_deadline FROM take_order WHERE order_id=?", (oid,))["accept_deadline"]

    # 接单后，接单人可以看到取餐凭证与完整寝室号
    before = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li)).json()["data"]
    assert before["role"] == "taker"
    assert before["fulfillment"]["pickup_proof"] == "取餐码：美团 8848"
    assert before["fulfillment"]["dorm_room"] == "408"

    key = str(uuid.uuid4())
    r_abandon = client.post(
        f"/api/v1/orders/{oid}/abandon",
        json={"reason": "临时有事，不能去取"},
        headers=auth_headers(li, key),
    )
    assert r_abandon.status_code == 200, r_abandon.text
    data = r_abandon.json()["data"]
    assert data["result_status"] == "pending_accept"
    assert data["remaining_seconds"] > 0

    row = db.query_one("SELECT * FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "pending_accept"
    assert row["taker_id"] is None
    assert row["escrow_status"] == "frozen"
    assert row["accept_deadline"] == deadline

    pool = client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]
    assert any(item["order_id"] == oid for item in pool["items"])

    # 原接单人不再属于该订单，隐藏取餐凭证与完整寝室号
    after = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li)).json()["data"]
    assert after["role"] == "peer"
    assert after["fulfillment"]["pickup_proof"] is None
    assert after["fulfillment"]["dorm_room"] is None
    assert after["delivery_photo_url"] is None

    # 同一幂等键、不同放弃原因：冲突
    r_conflict = client.post(
        f"/api/v1/orders/{oid}/abandon",
        json={"reason": "另一个原因"},
        headers=auth_headers(li, key),
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == 30009

    # 非接单人不能放弃
    oid2 = create_order(client, zhang, reward_amount="2.00")["order_id"]
    accept(client, li, oid2)
    r_other = client.post(
        f"/api/v1/orders/{oid2}/abandon",
        json={},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_other.status_code == 403
    assert r_other.json()["code"] == 20113

    # 已取餐后严禁放弃
    pickup(client, li, oid2)
    r_after_pickup = client.post(
        f"/api/v1/orders/{oid2}/abandon",
        json={},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert r_after_pickup.status_code == 409
    assert r_after_pickup.json()["code"] == 30009

    # 放弃原因必须是字符串
    oid3 = create_order(client, zhang, reward_amount="1.00")["order_id"]
    accept(client, li, oid3)
    r_bad = client.post(
        f"/api/v1/orders/{oid3}/abandon",
        json={"reason": 123},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert r_bad.status_code == 422
    assert r_bad.json()["code"] == 10001


def test_us17_abandon_after_deadline_closes_and_refund_retry(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = create_order(client, zhang, reward_amount="4.00")["order_id"]
    accept(client, li, oid)
    assert balance_cents_of(client, zhang) == 2600
    db.execute(
        "UPDATE take_order SET accept_deadline=? WHERE order_id=?",
        (db.iso(db.now() - timedelta(seconds=5)), oid),
    )

    original_refund = main.escrow_adapter.refund_order

    def fail_refund(conn, order, remark):
        raise main.PaymentChannelError("退款网关超时")

    monkeypatch.setattr(main.escrow_adapter, "refund_order", fail_refund)
    r_proc = client.post(
        f"/api/v1/orders/{oid}/abandon",
        json={},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert r_proc.status_code == 200, r_proc.text
    d = r_proc.json()["data"]
    assert d["result_status"] == "closed"
    assert d["refund_status"] == "processing"
    assert d["external_refund_no"] is None

    row = db.query_one("SELECT status, taker_id, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "closed" and row["taker_id"] is None and row["escrow_status"] == "frozen"
    tasks = db.query("SELECT * FROM async_task WHERE task_type='refund_retry' AND biz_id=?", (oid,))
    assert len(tasks) == 1 and tasks[0]["status"] == "pending"
    assert db.query("SELECT * FROM audit_log WHERE action='refund_reconcile_diff' AND target=?", (oid,))

    # 恢复渠道后异步补退
    monkeypatch.setattr(main.escrow_adapter, "refund_order", original_refund)
    task_result = main.process_async_tasks()
    assert task_result["succeeded"] == 1
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid,))["escrow_status"] == "refunded"
    assert balance_cents_of(client, zhang) == 3000
    assert db.query_one("SELECT status FROM async_task WHERE biz_id=?", (oid,))["status"] == "succeeded"


# ---------------------------------------------------------------------------
# US-18: 确认收货后报酬到账（UC-12 / FR-12 / API-08）
# ---------------------------------------------------------------------------
def test_us18_confirm_receipt_pays_exact_reward_and_records_income(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = advance_to_delivered(client, zhang, li, reward="3.50")
    assert balance_cents_of(client, li) == 1000

    r_confirm = client.post(
        f"/api/v1/orders/{oid}/confirm-receipt",
        json={},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_confirm.status_code == 200, r_confirm.text
    assert r_confirm.json()["data"]["status"] == "completed"

    assert balance_cents_of(client, li) == 1350
    ledger = client.get("/api/v1/income/ledger", headers=auth_headers(li)).json()["data"]
    assert ledger["summary"]["received_total"] == "3.50"
    received = [item for item in ledger["items"] if item["order_id"] == oid]
    assert len(received) == 1
    assert received[0]["ledger_status"] == "received"
    assert received[0]["reward_amount"] == "3.50"
    assert received[0]["updated_at"]
    flows = client.get("/api/v1/wallet/flows", headers=auth_headers(li)).json()["data"]["items"]
    assert any(
        flow["flow_type"] == "unfreeze"
        and flow["status"] == "success"
        and flow["order_id"] == oid
        and flow["amount"] == "3.50"
        for flow in flows
    )


# ---------------------------------------------------------------------------
# US-19: 收入页查看已到账与冻结（UC-13 / FR-13 / API-20）
# ---------------------------------------------------------------------------
def test_us19_income_ledger_separates_received_frozen_arbitration_and_in_progress(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]

    completed = advance_to_delivered(client, zhang, li, reward="1.00")
    r_confirm = client.post(
        f"/api/v1/orders/{completed}/confirm-receipt",
        json={},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_confirm.status_code == 200, r_confirm.text

    appealing = advance_to_delivered(client, zhang, li, reward="2.00")
    r_appeal = client.post(
        f"/api/v1/orders/{appealing}/appeals",
        json={"reason": "not_delivered", "description": "没有看到送达照片中的餐"},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_appeal.status_code == 200, r_appeal.text

    delivered = advance_to_delivered(client, zhang, li, reward="3.00")

    in_progress = create_order(client, zhang, reward_amount="4.00")["order_id"]
    accept(client, li, in_progress)
    pickup(client, li, in_progress)

    ledger = client.get("/api/v1/income/ledger", headers=auth_headers(li)).json()["data"]
    assert ledger["summary"] == {
        "received_total": "1.00",
        "frozen_total": "3.00",
        "frozen_pending_arbitration_total": "2.00",
    }
    by_id = {item["order_id"]: item for item in ledger["items"]}
    assert by_id[completed]["ledger_status"] == "received"
    assert by_id[appealing]["ledger_status"] == "frozen_pending_arbitration"
    assert by_id[delivered]["ledger_status"] == "frozen"
    assert in_progress not in by_id
    assert any(item["order_id"] == in_progress for item in ledger["in_progress_orders"])

    # ledger_status 过滤：履约中单独返回，不进入金额明细
    only_progress = client.get(
        "/api/v1/income/ledger?ledger_status=in_progress",
        headers=auth_headers(li),
    ).json()["data"]
    assert only_progress["items"] == []
    assert [item["order_id"] for item in only_progress["in_progress_orders"]] == [in_progress]

    # 只筛选已到账时，履约中列表不再混入
    only_received = client.get(
        "/api/v1/income/ledger?ledger_status=received",
        headers=auth_headers(li),
    ).json()["data"]
    assert [item["order_id"] for item in only_received["items"]] == [completed]
    assert only_received["in_progress_orders"] == []

    r_bad = client.get(
        "/api/v1/income/ledger?ledger_status=unknown",
        headers=auth_headers(li),
    )
    assert r_bad.status_code == 422
    assert r_bad.json()["code"] == 10001

    # 没有代取记录的已认证学生返回规范空态
    wang = login_student(client, "20230003")["access_token"]
    empty = client.get("/api/v1/income/ledger", headers=auth_headers(wang)).json()["data"]
    assert empty["summary"] == {
        "received_total": "0.00",
        "frozen_total": "0.00",
        "frozen_pending_arbitration_total": "0.00",
    }
    assert empty["items"] == []
    assert empty["in_progress_orders"] == []


# ---------------------------------------------------------------------------
# US-20: 楼栋间订单隔离（UC-02 / FR-04 / US-20）
# ---------------------------------------------------------------------------
def test_us20_cross_building_student_cannot_see_or_accept_order(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    wang = login_student(client, "20230003")["access_token"]
    oid = create_order(client, zhang, reward_amount="2.50", dorm_room="408")["order_id"]

    # 王五在 5 号楼，看不到 3 号楼的待接池
    pool = client.get("/api/v1/orders/pool", headers=auth_headers(wang)).json()["data"]
    assert pool["building_id"] == "bld_py5"
    assert all(item["order_id"] != oid for item in pool["items"])

    for path in [
        f"/api/v1/orders/{oid}/preview",
        f"/api/v1/orders/{oid}",
        f"/api/v1/orders/{oid}/accept",
    ]:
        headers = auth_headers(wang, str(uuid.uuid4())) if path.endswith("accept") else auth_headers(wang)
        r = client.get(path, headers=headers) if not path.endswith("accept") else client.post(path, json={}, headers=headers)
        assert r.status_code == 403, (path, r.text)
        assert r.json()["code"] == 20110

    assert db.query("SELECT * FROM audit_log WHERE action='cross_building_preview' AND target=?", (oid,))
    assert db.query("SELECT * FROM audit_log WHERE action='cross_building_detail' AND target=?", (oid,))

    # 同楼但非当事人的学生能看到订单摘要，但看不到取餐凭证与完整寝室号
    li_pool = client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]
    assert any(item["order_id"] == oid for item in li_pool["items"])
    li_detail = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li)).json()["data"]
    assert li_detail["role"] == "peer"
    assert li_detail["fulfillment"]["pickup_proof"] is None
    assert li_detail["fulfillment"]["dorm_room"] is None

    # 同楼学生接单后才取得完整履约信息
    accept(client, li, oid)
    taker_detail = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li)).json()["data"]
    assert taker_detail["role"] == "taker"
    assert taker_detail["fulfillment"]["pickup_proof"] == "取餐码：美团 8848"
    assert taker_detail["fulfillment"]["dorm_room"] == "408"

    # 订单被接走后，外楼学生仍不可访问详情
    r_after = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(wang))
    assert r_after.status_code == 403
    assert r_after.json()["code"] == 20110
