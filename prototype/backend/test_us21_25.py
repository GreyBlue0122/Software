"""Acceptance and regression tests for US-21 ~ US-25.

Covers the detailed design in doc/详细设计-US21-25.md:
- US-21 building whitelist, disable vs in-progress fulfillment
- US-22 appeal evidence and final arbitration
- US-23 timeout notice within 1 minute, degrade and dedupe
- US-24 pickup proof / dorm room visibility
- US-25 pool visibility, expiry filter, JWT building isolation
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


def login_admin(client: TestClient) -> str:
    resp = client.post(
        "/api/v1/admin/auth/login",
        json={"account": "A001", "password": "admin123"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["access_token"]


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


def upload_image(client: TestClient, token: str, purpose: str) -> str:
    resp = client.post(
        "/api/v1/files/upload",
        data={"purpose": purpose},
        files={"file": ("proof.png", PNG_1X1, "image/png")},
        headers=auth_headers(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["url"]


def register_peer(client: TestClient, admin: str) -> str:
    peer_reg = client.post(
        "/api/v1/auth/student/login",
        json={
            "campus_account": "20230099",
            "credential": "123456",
            "name": "周八",
            "phone": "13800009999",
            "claimed_building_id": "bld_py3",
        },
    ).json()["data"]
    peer_id = peer_reg["student"]["user_id"]
    peer_token = peer_reg["access_token"]
    assert client.post(
        f"/api/v1/admin/students/{peer_id}/verify",
        json={"decision": "approve", "building_id": "bld_py3"},
        headers=auth_headers(admin),
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py3"},
        headers=auth_headers(peer_token),
    ).status_code == 200
    return peer_token


def advance_to_delivered(client: TestClient, pub_token: str, taker_token: str) -> str:
    oid = create_order(client, pub_token)["order_id"]
    assert client.post(f"/api/v1/orders/{oid}/accept", json={}, headers=auth_headers(taker_token, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/pickup", json={}, headers=auth_headers(taker_token, str(uuid.uuid4()))).status_code == 200
    photo = upload_image(client, taker_token, "delivery_photo")
    delivered = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json={"delivery_photo_url": photo, "remark": "放门口了"},
        headers=auth_headers(taker_token, str(uuid.uuid4())),
    )
    assert delivered.status_code == 200, delivered.text
    return oid


# ---------------------------------------------------------------------------
# US-21 维护楼栋白名单
# ---------------------------------------------------------------------------
def test_us21_whitelist_disable_keeps_inflight_and_blocks_new_trade(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    sun = login_student(client, "20230005")["access_token"]
    admin = login_admin(client)

    bind_off = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "校外商业街"},
        headers=auth_headers(sun),
    )
    assert bind_off.status_code == 422
    assert bind_off.json()["code"] == 60001

    student_admin = client.get("/api/v1/admin/buildings", headers=auth_headers(zhang))
    assert student_admin.status_code == 403

    dup = client.post("/api/v1/admin/buildings", json={"name": "朋园3号楼"}, headers=auth_headers(admin))
    assert dup.status_code == 409

    created = client.post("/api/v1/admin/buildings", json={"name": "朋园8号楼"}, headers=auth_headers(admin))
    assert created.status_code == 200
    assert created.json()["data"]["status"] == "enabled"
    new_bid = created.json()["data"]["building_id"]
    enabled = client.get("/api/v1/buildings/enabled").json()["data"]["items"]
    assert any(item["building_id"] == new_bid for item in enabled)

    inflight = create_order(client, zhang, reward_amount="2.00")["order_id"]
    assert client.post(f"/api/v1/orders/{inflight}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    pending = create_order(client, zhang, reward_amount="1.50")["order_id"]

    disabled = client.post(
        "/api/v1/admin/buildings/bld_py3/disable",
        json={"reason": "楼栋维修"},
        headers=auth_headers(admin),
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["data"]["affected_in_progress_orders"] == 1
    audits = db.query("SELECT * FROM audit_log WHERE action='disable_building' AND target='bld_py3'")
    assert len(audits) == 1
    assert "enabled->disabled" in (audits[0]["detail"] or "")
    assert "楼栋维修" in (audits[0]["detail"] or "")

    again = client.post("/api/v1/admin/buildings/bld_py3/disable", json={}, headers=auth_headers(admin))
    assert again.status_code == 200
    assert again.json()["data"]["status"] == "disabled"
    assert len(db.query("SELECT * FROM audit_log WHERE action='disable_building' AND target='bld_py3'")) == 1

    blocked_pub = client.post(
        "/api/v1/orders",
        json={
            "pickup_point": "东门", "pickup_proof": "1", "dorm_room": "101",
            "target_floor": "1", "reward_amount": "1.00", "accept_time_limit_minutes": 10,
        },
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert blocked_pub.status_code == 422 and blocked_pub.json()["code"] == 60001
    blocked_accept = client.post(f"/api/v1/orders/{pending}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4())))
    assert blocked_accept.status_code == 422 and blocked_accept.json()["code"] == 60001
    blocked_pool = client.get("/api/v1/orders/pool", headers=auth_headers(li))
    assert blocked_pool.status_code == 422 and blocked_pool.json()["code"] == 60001

    picked = client.post(f"/api/v1/orders/{inflight}/pickup", json={}, headers=auth_headers(li, str(uuid.uuid4())))
    assert picked.status_code == 200 and picked.json()["data"]["status"] == "picked_up"
    photo = upload_image(client, li, "delivery_photo")
    delivered = client.post(
        f"/api/v1/orders/{inflight}/deliver",
        json={"delivery_photo_url": photo},
        headers=auth_headers(li, str(uuid.uuid4())),
    )
    assert delivered.status_code == 200
    confirmed = client.post(f"/api/v1/orders/{inflight}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4())))
    assert confirmed.status_code == 200
    assert confirmed.json()["data"]["status"] == "completed"


# ---------------------------------------------------------------------------
# US-22 申诉裁定报酬归属
# ---------------------------------------------------------------------------
def test_us22_resolve_pay_taker_and_reject_second_resolve(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    admin = login_admin(client)
    oid = advance_to_delivered(client, zhang, li)
    evidence = upload_image(client, zhang, "appeal_evidence")
    appeal = client.post(
        f"/api/v1/orders/{oid}/appeals",
        json={"reason": "not_delivered", "description": "门口没有餐", "evidence_urls": [evidence]},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert appeal.status_code == 200, appeal.text
    appeal_id = appeal.json()["data"]["appeal_id"]

    detail = client.get(f"/api/v1/admin/appeals/{appeal_id}", headers=auth_headers(admin)).json()["data"]
    assert detail["reason"] == "not_delivered"
    assert detail["initial_attachments"] == [evidence]
    assert detail["order"]["delivery_photo_url"]
    assert detail["order"]["pickup_proof"]
    assert detail["timeline"]
    assert "supplements" in detail

    student_resolve = client.post(
        f"/api/v1/admin/appeals/{appeal_id}/resolve",
        json={"result": "pay_taker", "reason": "学生不能裁定"},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert student_resolve.status_code == 403

    li_before = int(round(float(client.get("/api/v1/students/me", headers=auth_headers(li)).json()["data"]["available_balance"]) * 100))
    resolved = client.post(
        f"/api/v1/admin/appeals/{appeal_id}/resolve",
        json={"result": "pay_taker", "reason": "送达照片可证明已放门口"},
        headers=auth_headers(admin, str(uuid.uuid4())),
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["data"]["fund_settlement_direction"] == "settle_to_taker"
    assert db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))["status"] == "completed"
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid,))["escrow_status"] == "settled"
    li_after = int(round(float(client.get("/api/v1/students/me", headers=auth_headers(li)).json()["data"]["available_balance"]) * 100))
    assert li_after == li_before + 300

    publisher_appeal = client.get(f"/api/v1/orders/{oid}/appeal", headers=auth_headers(zhang)).json()["data"]
    taker_appeal = client.get(f"/api/v1/orders/{oid}/appeal", headers=auth_headers(li)).json()["data"]
    assert publisher_appeal["resolution"]["reason"] == "送达照片可证明已放门口"
    assert taker_appeal["resolution"]["result"] == "pay_taker"

    second = client.post(
        f"/api/v1/admin/appeals/{appeal_id}/resolve",
        json={"result": "refund_publisher", "reason": "再次裁定"},
        headers=auth_headers(admin, str(uuid.uuid4())),
    )
    assert second.status_code == 409
    li_again = int(round(float(client.get("/api/v1/students/me", headers=auth_headers(li)).json()["data"]["available_balance"]) * 100))
    assert li_again == li_after


def test_us22_resolve_refund_publisher_writes_penalty_audit(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    admin = login_admin(client)
    oid = advance_to_delivered(client, zhang, li)
    appeal = client.post(
        f"/api/v1/orders/{oid}/appeals",
        json={"reason": "wrong_order", "description": "送错餐了", "evidence_urls": []},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    appeal_id = appeal.json()["data"]["appeal_id"]
    zhang_before = int(round(float(client.get("/api/v1/students/me", headers=auth_headers(zhang)).json()["data"]["available_balance"]) * 100))
    resolved = client.post(
        f"/api/v1/admin/appeals/{appeal_id}/resolve",
        json={"result": "refund_publisher", "reason": "照片显示餐品不符"},
        headers=auth_headers(admin, str(uuid.uuid4())),
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["data"]["fund_settlement_direction"] == "refund_to_publisher"
    row = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "completed" and row["escrow_status"] == "refunded"
    zhang_after = int(round(float(client.get("/api/v1/students/me", headers=auth_headers(zhang)).json()["data"]["available_balance"]) * 100))
    assert zhang_after == zhang_before + 300
    assert db.query("SELECT * FROM audit_log WHERE action='penalty_taker'")


# ---------------------------------------------------------------------------
# US-23 超时提示 1 分钟内送达
# ---------------------------------------------------------------------------
def test_us23_timeout_notice_within_budget_dedupe_and_degrade(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = create_order(client, zhang, reward_amount="2.00")["order_id"]
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id=?", (db.iso(db.now() - timedelta(seconds=1)), oid))

    def boom_wechat(receiver_id, ntype, title, content, jump_path):
        raise RuntimeError("wechat timeout")

    monkeypatch.setattr(main.notification_dispatcher, "send_wechat_subscribe", boom_wechat)
    assert main.TIMEOUT_SCAN_SECONDS <= 10
    report = main.expire_due_orders()
    assert report["closed_count"] == 1
    row = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "closed" and row["escrow_status"] == "refunded"
    notes = db.query("SELECT * FROM notify_log WHERE order_id=? AND type='timeout_closed'", (oid,))
    assert len(notes) == 1
    assert notes[0]["title"] == "暂无人接单，请下楼自取"
    assert notes[0]["channel"] == "in_app" and notes[0]["send_result"] == "degraded"
    inbox = client.get("/api/v1/notifications?is_read=false", headers=auth_headers(zhang)).json()["data"]
    assert inbox["unread_count"] >= 1
    assert any(item["type"] == "timeout_closed" and item["title"] == "暂无人接单，请下楼自取" for item in inbox["items"])

    main.expire_due_orders()
    main.notify_timeout_closed(oid)
    assert len(db.query("SELECT * FROM notify_log WHERE order_id=? AND type='timeout_closed'", (oid,))) == 1
    assert len(db.query("SELECT * FROM fund_flow WHERE order_id=? AND type='refund'", (oid,))) == 1

    pool_ids = {item["order_id"] for item in client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]["items"]}
    assert oid not in pool_ids


def test_us23_refund_failure_still_notifies_with_pending_refund_text(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    oid = create_order(client, zhang, reward_amount="2.50")["order_id"]
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id=?", (db.iso(db.now() - timedelta(seconds=1)), oid))

    def fail_refund(conn, order, remark):
        raise main.PaymentChannelError("支付渠道超时")

    monkeypatch.setattr(main.escrow_adapter, "refund_order", fail_refund)
    main.expire_due_orders()
    row = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "closed" and row["escrow_status"] == "frozen"
    note = db.query_one("SELECT * FROM notify_log WHERE order_id=? AND type='timeout_closed'", (oid,))
    assert note is not None
    assert "悬赏将原路退回" in note["content"]


# ---------------------------------------------------------------------------
# US-24 取餐凭证与寝室号可见性
# ---------------------------------------------------------------------------
def test_us24_field_visibility_and_abandon_revokes_access(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    wang = login_student(client, "20230003")["access_token"]
    admin = login_admin(client)
    peer = register_peer(client, admin)
    oid = create_order(client, zhang)["order_id"]

    pool_item = client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]["items"][0]
    for secret in ("pickup_proof", "dorm_room", "pickup_point", "publisher_phone"):
        assert secret not in pool_item
    preview = client.get(f"/api/v1/orders/{oid}/preview", headers=auth_headers(li)).json()["data"]
    for secret in ("pickup_proof", "dorm_room", "pickup_point"):
        assert secret not in preview

    peer_before = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(peer)).json()["data"]
    assert peer_before["fulfillment"]["pickup_proof"] is None
    assert peer_before["fulfillment"]["dorm_room"] is None

    cross = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(wang))
    assert cross.status_code == 403
    assert "pickup_proof" not in str(cross.json().get("data"))
    assert "408" not in str(cross.json())
    assert db.query("SELECT * FROM audit_log WHERE action='cross_building_detail' AND target=?", (oid,))

    assert client.post(f"/api/v1/orders/{oid}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    taker_detail = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li)).json()["data"]
    assert taker_detail["fulfillment"]["pickup_proof"] == "取餐码：美团 8848"
    assert taker_detail["fulfillment"]["dorm_room"] == "408"
    peer_after = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(peer)).json()["data"]
    assert peer_after["fulfillment"]["pickup_proof"] is None
    assert peer_after["fulfillment"]["dorm_room"] is None

    abandoned = client.post(f"/api/v1/orders/{oid}/abandon", json={}, headers=auth_headers(li, str(uuid.uuid4())))
    assert abandoned.status_code == 200, abandoned.text
    former = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li)).json()["data"]
    assert former["fulfillment"]["pickup_proof"] is None
    assert former["fulfillment"]["dorm_room"] is None
    publisher = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(zhang)).json()["data"]
    assert publisher["fulfillment"]["pickup_proof"] == "取餐码：美团 8848"


# ---------------------------------------------------------------------------
# US-25 发布后 3 秒内可见
# ---------------------------------------------------------------------------
def test_us25_pool_visibility_building_isolation_and_expiry_filter(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    wang = login_student(client, "20230003")["access_token"]
    oid = create_order(client, zhang, reward_amount="2.00")["order_id"]

    li_pool = client.get("/api/v1/orders/pool?building_id=bld_py5", headers=auth_headers(li)).json()["data"]
    assert li_pool["building_id"] == "bld_py3"
    match = [item for item in li_pool["items"] if item["order_id"] == oid]
    assert len(match) == 1
    assert set(match[0]).issuperset({"reward_amount", "target_floor", "remaining_seconds"})
    assert "pickup_proof" not in match[0] and "dorm_room" not in match[0]

    wang_pool = client.get("/api/v1/orders/pool", headers=auth_headers(wang)).json()["data"]
    assert oid not in {item["order_id"] for item in wang_pool["items"]}

    expired = create_order(client, zhang, reward_amount="1.20")["order_id"]
    db.execute(
        "UPDATE take_order SET accept_deadline=? WHERE order_id=?",
        (db.iso(db.now() - timedelta(seconds=2)), expired),
    )
    pool_ids = {item["order_id"] for item in client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]["items"]}
    assert expired not in pool_ids
    indexes = [row["name"] for row in db.query("SELECT name FROM sqlite_master WHERE type='index'")]
    assert "idx_order_pool" in indexes
