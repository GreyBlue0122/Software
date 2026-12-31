"""Acceptance and regression tests for US-06 ~ US-10.

Covers:
- US-06 (UC-11 / FR-11 / NFR-02 / US-23): timeout close, refund & async retry
- US-07 (UC-10 / FR-10 / API-07): withdraw pending order, idempotency & refund retry
- US-08 (UC-16 / FR-16 / NFR-03 / API-26, API-27): notifications, fallback & read API
- US-09 (UC-17 / FR-17 / API-09, API-10): my orders grouping, filtering & detail timeline
- US-10 (UC-12 / FR-12 / API-08): confirm receipt, 0% fee settle, idempotency & retry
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


def advance_to_delivered(client: TestClient, pub_token: str, taker_token: str, reward: str = "3.50") -> str:
    order = create_order(client, pub_token, reward_amount=reward)
    oid = order["order_id"]
    assert client.post(f"/api/v1/orders/{oid}/accept", json={}, headers=auth_headers(taker_token, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/pickup", json={}, headers=auth_headers(taker_token, str(uuid.uuid4()))).status_code == 200
    photo_url = upload_image(client, taker_token, "delivery_photo")
    r_deliv = client.post(
        f"/api/v1/orders/{oid}/deliver",
        json={"delivery_photo_url": photo_url, "remark": "放门口了"},
        headers=auth_headers(taker_token, str(uuid.uuid4())),
    )
    assert r_deliv.status_code == 200, r_deliv.text
    return oid


def reconstruct_balance_cents(flows: list[dict]) -> int:
    balance = 0
    for item in reversed(flows):
        amount = int(round(float(item["amount"]) * 100))
        signed = int(round(float(item.get("signed_amount", item["amount"])) * 100))
        kind = item["flow_type"]
        status = item["status"]
        if kind in {"recharge", "unfreeze", "refund", "reversal"} and status == "success":
            balance += amount
        elif kind == "freeze" and status in {"success", "frozen_pending_arbitration"}:
            balance -= amount
        elif kind == "withdraw" and status in {"processing", "success", "failed"}:
            balance -= amount
        elif kind == "adjustment" and status == "success":
            balance += signed
    return balance


def balance_cents_of(client: TestClient, token: str) -> int:
    me = client.get("/api/v1/students/me", headers=auth_headers(token)).json()["data"]
    return int(round(float(me["available_balance"]) * 100))


def flows_of(client: TestClient, token: str) -> list[dict]:
    resp = client.get("/api/v1/wallet/flows", headers=auth_headers(token))
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["items"]


# ---------------------------------------------------------------------------
# US-06: 超时关闭与资金退回（UC-11 / FR-11 / NFR-02 / US-23）
# ---------------------------------------------------------------------------
def test_us06_timeout_close_refund_notify_and_idempotent(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]

    expired_order = create_order(client, zhang, reward_amount="2.50")
    active_order = create_order(client, zhang, reward_amount="2.00")
    accepted_order = create_order(client, zhang, reward_amount="1.50")

    oid_exp = expired_order["order_id"]
    oid_act = active_order["order_id"]
    oid_acc = accepted_order["order_id"]

    # 已接单订单即使截止时间已过，也不能被超时任务误关
    assert client.post(f"/api/v1/orders/{oid_acc}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    past_ts = db.iso(db.now() - timedelta(seconds=10))
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id IN (?, ?)", (past_ts, oid_exp, oid_acc))

    report1 = main.expire_due_orders()
    assert report1["closed_count"] == 1
    assert report1["closed_order_ids"] == [oid_exp]

    # 重复扫描完全幂等
    report2 = main.expire_due_orders()
    assert report2["closed_count"] == 0

    # 检查状态与资金
    assert db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid_exp,))["status"] == "closed"
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid_exp,))["escrow_status"] == "refunded"
    assert db.query_one("SELECT status FROM take_order WHERE order_id=?", (oid_act,))["status"] == "pending_accept"
    assert db.query_one("SELECT status FROM take_order WHERE order_id=?", (oid_acc,))["status"] == "accepted"

    # 待接池不再包含过期订单
    pool_ids = {i["order_id"] for i in client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]["items"]}
    assert oid_exp not in pool_ids
    assert oid_act in pool_ids

    # 系统日志与资金流水还原守恒（退回仅 1 条）
    sys_logs = db.query("SELECT * FROM status_log WHERE order_id=? AND to_status='closed'", (oid_exp,))
    assert len(sys_logs) == 1 and sys_logs[0]["operator_type"] == "system"
    refund_flows = db.query("SELECT * FROM fund_flow WHERE order_id=? AND type='refund'", (oid_exp,))
    assert len(refund_flows) == 1
    assert balance_cents_of(client, zhang) == reconstruct_balance_cents(flows_of(client, zhang))
    assert balance_cents_of(client, zhang) == 3000 - 200 - 150

    # 超时通知恰好 1 条，文案与跳转正确
    notes = db.query("SELECT * FROM notify_log WHERE receiver_id='stu_zhang' AND order_id=? AND type='timeout_closed'", (oid_exp,))
    assert len(notes) == 1
    assert "暂无人接单，请下楼自取" in notes[0]["title"]
    assert notes[0]["jump_path"] == f"/orders/{oid_exp}"
    assert notes[0]["channel"] == "in_app" and notes[0]["send_result"] == "degraded"


def test_us06_lazy_expiry_on_mine_and_detail(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    o1 = create_order(client, zhang, reward_amount="2.00")["order_id"]
    o2 = create_order(client, zhang, reward_amount="3.00")["order_id"]
    past_ts = db.iso(db.now() - timedelta(seconds=5))
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id IN (?, ?)", (past_ts, o1, o2))

    # my_orders 触发惰性同步
    r_mine = client.get("/api/v1/orders/mine?perspective=published&status_group=history", headers=auth_headers(zhang))
    assert r_mine.status_code == 200
    items = r_mine.json()["data"]["items"]
    ids = {i["order_id"] for i in items}
    assert o1 in ids and o2 in ids
    assert all(i["status"] == "closed" and i["readonly"] is True for i in items)

    # order_detail 对未扫描订单也自动同步
    o3 = create_order(client, zhang, reward_amount="1.50")["order_id"]
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id=?", (past_ts, o3))
    detail = client.get(f"/api/v1/orders/{o3}", headers=auth_headers(zhang)).json()["data"]
    assert detail["status"] == "closed"
    assert detail["escrow_status"] == "refunded"
    assert detail["readonly"] is True


def test_us06_timeout_refund_failure_enqueues_retry_and_recovers(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    oid = create_order(client, zhang, reward_amount="4.00")["order_id"]
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id=?", (db.iso(db.now() - timedelta(seconds=5)), oid))

    orig_refund = main.escrow_adapter.refund_order

    def fail_once(conn, order, remark):
        raise main.PaymentChannelError("支付渠道超时")

    monkeypatch.setattr(main.escrow_adapter, "refund_order", fail_once)
    report = main.expire_due_orders()
    assert report["closed_count"] == 1

    # 关单不被阻塞，资金保持 frozen，写入 refund_retry 与对账审计，超时通知仍发送
    row = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "closed" and row["escrow_status"] == "frozen"
    tasks = db.query("SELECT * FROM async_task WHERE task_type='refund_retry' AND biz_id=?", (oid,))
    assert len(tasks) == 1 and tasks[0]["status"] == "pending"
    assert db.query("SELECT * FROM audit_log WHERE action='refund_reconcile_diff' AND target=?", (oid,))
    assert db.query("SELECT * FROM notify_log WHERE receiver_id='stu_zhang' AND order_id=? AND type='timeout_closed'", (oid,))

    # 恢复渠道后重试一次成功补退
    monkeypatch.setattr(main.escrow_adapter, "refund_order", orig_refund)
    task_res = main.process_async_tasks()
    assert task_res["succeeded"] == 1
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid,))["escrow_status"] == "refunded"
    assert balance_cents_of(client, zhang) == 3000
    assert db.query_one("SELECT status FROM async_task WHERE biz_id=?", (oid,))["status"] == "succeeded"

    # 再次执行不重复退款
    main.process_async_tasks()
    assert len(db.query("SELECT * FROM fund_flow WHERE order_id=? AND type='refund'", (oid,))) == 1


# ---------------------------------------------------------------------------
# US-07: 撤回待接需求（UC-10 / FR-10 / API-07）
# ---------------------------------------------------------------------------
def test_us07_withdraw_success_validation_and_idempotency(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = create_order(client, zhang, reward_amount="5.00")["order_id"]

    # 超长原因 -> 422
    r_long = client.post(
        f"/api/v1/orders/{oid}/withdraw",
        json={"reason": "a" * 501},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_long.status_code == 422

    # 非法 JSON -> 400
    r_bad_json = client.post(
        f"/api/v1/orders/{oid}/withdraw",
        content=b"{bad",
        headers={**auth_headers(zhang, str(uuid.uuid4())), "Content-Type": "application/json"},
    )
    assert r_bad_json.status_code == 400

    # 正常撤回（带原因与幂等键）
    idem_key = str(uuid.uuid4())
    r_ok = client.post(
        f"/api/v1/orders/{oid}/withdraw",
        json={"reason": "自己下楼去拿了"},
        headers=auth_headers(zhang, idem_key),
    )
    assert r_ok.status_code == 200, r_ok.text
    data = r_ok.json()["data"]
    assert data["status"] == "withdrawn"
    assert data["refund_status"] == "refunded"
    assert data["refund_amount"] == "5.00"
    assert data["external_refund_no"] == f"RF-{oid}"

    # 余额全额退回且 0 扣费，待接池移除
    assert balance_cents_of(client, zhang) == 3000
    assert reconstruct_balance_cents(flows_of(client, zhang)) == 3000
    pool_ids = {i["order_id"] for i in client.get("/api/v1/orders/pool", headers=auth_headers(li)).json()["data"]["items"]}
    assert oid not in pool_ids

    # 相同幂等键 + 相同参数 -> 返回缓存成功
    r_replay = client.post(
        f"/api/v1/orders/{oid}/withdraw",
        json={"reason": "自己下楼去拿了"},
        headers=auth_headers(zhang, idem_key),
    )
    assert r_replay.status_code == 200 and r_replay.json()["data"] == data

    # 相同幂等键 + 不同参数 -> 409 / 30009
    r_conflict = client.post(
        f"/api/v1/orders/{oid}/withdraw",
        json={"reason": "另一个原因"},
        headers=auth_headers(zhang, idem_key),
    )
    assert r_conflict.status_code == 409 and r_conflict.json()["code"] == 30009

    # 新幂等键重复撤回 -> 409 / 30003
    r_again = client.post(
        f"/api/v1/orders/{oid}/withdraw",
        json={},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_again.status_code == 409 and r_again.json()["code"] == 30003

    # 无请求体空 POST 也允许撤回
    oid2 = create_order(client, zhang, reward_amount="2.00")["order_id"]
    r_empty = client.post(f"/api/v1/orders/{oid2}/withdraw", headers=auth_headers(zhang, str(uuid.uuid4())))
    assert r_empty.status_code == 200 and r_empty.json()["data"]["status"] == "withdrawn"
    assert balance_cents_of(client, zhang) == 3000


def test_us07_withdraw_auth_and_non_pending_states_rejected(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    wang = login_student(client, "20230003")["access_token"]

    oid = create_order(client, zhang, reward_amount="3.00")["order_id"]

    # 跨楼学生与同楼非发布人撤回 -> 403 且写审计
    r_cross = client.post(f"/api/v1/orders/{oid}/withdraw", json={}, headers=auth_headers(wang, str(uuid.uuid4())))
    assert r_cross.status_code == 403 and r_cross.json()["code"] == 20110
    assert db.query("SELECT * FROM audit_log WHERE action='cross_building_withdraw' AND target=?", (oid,))

    r_peer = client.post(f"/api/v1/orders/{oid}/withdraw", json={}, headers=auth_headers(li, str(uuid.uuid4())))
    assert r_peer.status_code == 403 and r_peer.json()["code"] == 20111
    assert db.query("SELECT * FROM audit_log WHERE action='withdraw_not_owner' AND target=?", (oid,))

    # 已接单不可撤回，保持冻结
    assert client.post(f"/api/v1/orders/{oid}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    r_acc = client.post(f"/api/v1/orders/{oid}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4())))
    assert r_acc.status_code == 409 and r_acc.json()["code"] == 30003
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid,))["escrow_status"] == "frozen"

    # 已取餐不可撤回
    assert client.post(f"/api/v1/orders/{oid}/pickup", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409

    # 已送达不可撤回
    photo = upload_image(client, li, "delivery_photo")
    assert client.post(f"/api/v1/orders/{oid}/deliver", json={"delivery_photo_url": photo}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409

    # 申诉中不可撤回
    r_app = client.post(
        f"/api/v1/orders/{oid}/appeals",
        json={"reason": "not_delivered", "description": "没收到"},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    )
    assert r_app.status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409

    # 另一笔已完成订单不可撤回
    oid_done = advance_to_delivered(client, zhang, li, reward="2.00")
    assert client.post(f"/api/v1/orders/{oid_done}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid_done}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409


def test_us07_withdraw_expired_order_commits_close_and_refund_retry(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    oid_exp = create_order(client, zhang, reward_amount="2.00")["order_id"]
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id=?", (db.iso(db.now() - timedelta(seconds=10)), oid_exp))

    # 过期后撤回：必须先提交超时关单与退款，再返回 409 / 30005
    r_exp = client.post(f"/api/v1/orders/{oid_exp}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4())))
    assert r_exp.status_code == 409 and r_exp.json()["code"] == 30005
    row = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid_exp,))
    assert row["status"] == "closed" and row["escrow_status"] == "refunded"
    assert balance_cents_of(client, zhang) == 3000

    # 撤回时退款通道失败：返回 processing，不阻塞撤回，随后异步重试成功
    oid_retry = create_order(client, zhang, reward_amount="3.00")["order_id"]
    orig_refund = main.escrow_adapter.refund_order

    def fail_refund(conn, order, remark):
        raise main.PaymentChannelError("退款网关超时")

    monkeypatch.setattr(main.escrow_adapter, "refund_order", fail_refund)
    r_proc = client.post(f"/api/v1/orders/{oid_retry}/withdraw", json={}, headers=auth_headers(zhang, str(uuid.uuid4())))
    assert r_proc.status_code == 200, r_proc.text
    d = r_proc.json()["data"]
    assert d["status"] == "withdrawn" and d["refund_status"] == "processing" and d["external_refund_no"] is None
    assert "悬赏将原路退回" in r_proc.json()["message"]

    monkeypatch.setattr(main.escrow_adapter, "refund_order", orig_refund)
    assert main.process_async_tasks()["succeeded"] == 1
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid_retry,))["escrow_status"] == "refunded"
    assert balance_cents_of(client, zhang) == 3000


# ---------------------------------------------------------------------------
# US-08: 接收状态通知与降级（UC-16 / FR-16 / NFR-03 / API-26, API-27）
# ---------------------------------------------------------------------------
def test_us08_notifications_lifecycle_fallback_and_read_validation(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]

    # 微信推送网关抛异常时，不阻塞接单主流程并自动降级站内信
    def boom_wechat(receiver_id, ntype, title, content, jump_path):
        raise RuntimeError("wechat timeout")

    monkeypatch.setattr(main.notification_dispatcher, "send_wechat_subscribe", boom_wechat)
    oid = create_order(client, zhang, reward_amount="2.00")["order_id"]
    r_acc = client.post(f"/api/v1/orders/{oid}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4())))
    assert r_acc.status_code == 200

    # 发布人与接单人分别收到接单通知
    z_notes = client.get("/api/v1/notifications", headers=auth_headers(zhang)).json()["data"]
    assert z_notes["unread_count"] == 1
    z_n = z_notes["items"][0]
    assert z_n["type"] == "order_accepted" and "已有人接单" in z_n["title"]
    assert z_n["channel"] == "in_app" and z_n["send_result"] == "degraded"
    assert z_n["jump_path"] == f"/orders/{oid}"

    l_notes = client.get("/api/v1/notifications", headers=auth_headers(li)).json()["data"]
    assert l_notes["unread_count"] == 1 and l_notes["items"][0]["title"] == "接单成功"

    # 取餐 + 送达 + 确认通知链
    assert client.post(f"/api/v1/orders/{oid}/pickup", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    photo = upload_image(client, li, "delivery_photo")
    assert client.post(f"/api/v1/orders/{oid}/deliver", json={"delivery_photo_url": photo}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 200

    z_all = client.get("/api/v1/notifications", headers=auth_headers(zhang)).json()["data"]
    z_types = [i["type"] for i in z_all["items"]]
    assert {"order_accepted", "picked_up", "delivered"}.issubset(set(z_types))
    l_all = client.get("/api/v1/notifications", headers=auth_headers(li)).json()["data"]
    assert any(i["title"] == "报酬已到账" for i in l_all["items"])

    # is_read 筛选与互斥校验
    assert client.post("/api/v1/notifications/read", json={}, headers=auth_headers(zhang)).status_code == 422
    assert client.post(
        "/api/v1/notifications/read",
        json={"mark_all": True, "notification_ids": [z_n["notification_id"]]},
        headers=auth_headers(zhang),
    ).status_code == 422
    assert client.post("/api/v1/notifications/read", json={"mark_all": False}, headers=auth_headers(zhang)).status_code == 422
    assert client.post("/api/v1/notifications/read", json={"notification_ids": []}, headers=auth_headers(zhang)).status_code == 422

    # 不能标记他人通知
    r_other = client.post(
        "/api/v1/notifications/read",
        json={"notification_ids": [l_all["items"][0]["notification_id"]]},
        headers=auth_headers(zhang),
    )
    assert r_other.status_code == 200 and r_other.json()["data"]["updated_count"] == 0

    # 标记单条已读
    r_one = client.post(
        "/api/v1/notifications/read",
        json={"notification_ids": [z_n["notification_id"]]},
        headers=auth_headers(zhang),
    )
    assert r_one.status_code == 200 and r_one.json()["data"]["updated_count"] == 1
    assert client.get("/api/v1/notifications?is_read=true", headers=auth_headers(zhang)).json()["data"]["total"] == 1
    assert client.get("/api/v1/notifications?is_read=false", headers=auth_headers(zhang)).json()["data"]["unread_count"] == z_all["unread_count"] - 1

    # 一键全部已读
    r_all = client.post("/api/v1/notifications/read", json={"mark_all": True}, headers=auth_headers(zhang))
    assert r_all.status_code == 200 and r_all.json()["data"]["unread_count"] == 0


# ---------------------------------------------------------------------------
# US-09: 我的订单与状态跟踪（UC-17 / FR-17 / API-09, API-10）
# ---------------------------------------------------------------------------
def test_us09_my_orders_grouping_filter_timeline_and_privacy(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    wang = login_student(client, "20230003")["access_token"]
    # 再登记一个同楼非参与方学生（朋园3号楼）
    admin = login_admin(client)
    peer_reg = client.post(
        "/api/v1/auth/student/login",
        json={"campus_account": "20230099", "credential": "123456", "name": "周八", "phone": "13800009999", "claimed_building_id": "bld_py3"},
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

    # 造 3 笔单：进行中 / 待确认 / 已终结（已完成）
    oid_pending = create_order(client, zhang, reward_amount="1.50")["order_id"]
    oid_delivered = advance_to_delivered(client, zhang, li, reward="2.00")
    oid_done = advance_to_delivered(client, zhang, li, reward="2.50")
    assert client.post(f"/api/v1/orders/{oid_done}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 200

    # 非法查询参数 -> 422
    assert client.get("/api/v1/orders/mine?perspective=invalid", headers=auth_headers(zhang)).status_code == 422
    assert client.get("/api/v1/orders/mine?status_group=invalid", headers=auth_headers(zhang)).status_code == 422
    assert client.get("/api/v1/orders/mine?status=invalid", headers=auth_headers(zhang)).status_code == 422

    # 分组计数
    r_inprog = client.get("/api/v1/orders/mine?perspective=published&status_group=in_progress", headers=auth_headers(zhang)).json()["data"]
    assert r_inprog["group_counts"] == {"in_progress": 1, "pending_confirmation": 1, "history": 1}
    assert [i["order_id"] for i in r_inprog["items"]] == [oid_pending]
    assert r_inprog["items"][0]["remaining_seconds"] is not None

    # status 精确筛选优先于 status_group
    r_override = client.get(
        "/api/v1/orders/mine?perspective=published&status_group=in_progress&status=completed",
        headers=auth_headers(zhang),
    ).json()["data"]
    assert [i["order_id"] for i in r_override["items"]] == [oid_done]
    assert r_override["items"][0]["readonly"] is True
    assert r_override["items"][0]["fund_status_summary"] == "已到账"

    # 代取视角
    r_taker = client.get("/api/v1/orders/mine?perspective=accepted&status_group=pending_confirmation", headers=auth_headers(li)).json()["data"]
    assert [i["order_id"] for i in r_taker["items"]] == [oid_delivered]

    # 详情时间轴升序 + 中文脱敏操作人 + 增强字段
    detail = client.get(f"/api/v1/orders/{oid_done}", headers=auth_headers(zhang)).json()["data"]
    assert detail["readonly"] is True
    assert detail["status_group"] == "history"
    assert detail["fund_status_summary"] == "已到账"
    assert "last_status_changed_at" in detail and "server_time" in detail
    states = [n["to_status"] for n in detail["status_timeline"]]
    assert states == ["pending_accept", "accepted", "picked_up", "delivered", "completed"]
    assert detail["status_timeline"][0]["operator_masked"] == "张*"
    assert detail["status_timeline"][1]["operator_masked"] == "李*"

    # 跨楼访问拒绝并留审计
    assert client.get(f"/api/v1/orders/{oid_done}", headers=auth_headers(wang)).status_code == 403
    assert db.query("SELECT * FROM audit_log WHERE action='cross_building_detail' AND target=?", (oid_done,))

    # 同楼非参与方严格脱敏并留审计
    peer_detail = client.get(f"/api/v1/orders/{oid_done}", headers=auth_headers(peer_token)).json()["data"]
    assert peer_detail["role"] == "peer"
    assert peer_detail["fulfillment"]["pickup_point"] is None
    assert peer_detail["fulfillment"]["pickup_proof"] is None
    assert peer_detail["fulfillment"]["dorm_room"] is None
    assert peer_detail["delivery_photo_url"] is None
    assert all(n["delivery_photo_url"] is None for n in peer_detail["status_timeline"])
    assert db.query("SELECT * FROM audit_log WHERE action='peer_detail_masked' AND target=?", (oid_done,))


# ---------------------------------------------------------------------------
# US-10: 确认收货与解冻结算（UC-12 / FR-12 / API-08）
# ---------------------------------------------------------------------------
def test_us10_confirm_receipt_settle_zero_fee_and_idempotency(client: TestClient):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    oid = advance_to_delivered(client, zhang, li, reward="4.50")

    li_before = balance_cents_of(client, li)
    assert li_before == 1000  # 送达后仍冻结，未入账

    k1 = str(uuid.uuid4())
    r1 = client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, k1))
    assert r1.status_code == 200, r1.text
    d1 = r1.json()["data"]
    assert d1["status"] == "completed"
    assert d1["settlement_amount"] == "4.50"
    assert d1["fund_status"] == "settled"
    assert d1["external_settlement_no"] == f"ST-{oid}"

    # 0 抽成全额到账，双方流水还原守恒
    assert balance_cents_of(client, li) == 1450
    assert balance_cents_of(client, zhang) == 2550
    assert reconstruct_balance_cents(flows_of(client, li)) == 1450
    assert reconstruct_balance_cents(flows_of(client, zhang)) == 2550

    # 相同幂等键重试 -> 返回首次结果且不重复加钱
    r_same = client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, k1))
    assert r_same.status_code == 200 and r_same.json()["data"] == d1

    # 新幂等键重复确认 -> 依然幂等返回 200，不重复划账/写日志
    r_new_key = client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4())))
    assert r_new_key.status_code == 200 and r_new_key.json()["data"]["status"] == "completed"
    assert balance_cents_of(client, li) == 1450
    assert len(db.query("SELECT * FROM fund_flow WHERE order_id=? AND type='unfreeze'", (oid,))) == 1
    assert len(db.query("SELECT * FROM status_log WHERE order_id=? AND to_status='completed'", (oid,))) == 1


def test_us10_confirm_receipt_guards_and_channel_retry(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    zhang = login_student(client, "20230001")["access_token"]
    li = login_student(client, "20230002")["access_token"]
    wang = login_student(client, "20230003")["access_token"]
    admin = login_admin(client)

    # 待接单 / 已接单 / 已取餐确认均 409 且保持冻结
    oid = create_order(client, zhang, reward_amount="2.00")["order_id"]
    assert client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409
    assert client.post(f"/api/v1/orders/{oid}/accept", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409
    assert client.post(f"/api/v1/orders/{oid}/pickup", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409
    assert db.query_one("SELECT escrow_status FROM take_order WHERE order_id=?", (oid,))["escrow_status"] == "frozen"

    # 送达后非发布人 / 跨楼确认 -> 403 且写审计
    photo = upload_image(client, li, "delivery_photo")
    assert client.post(f"/api/v1/orders/{oid}/deliver", json={"delivery_photo_url": photo}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 200
    assert client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(li, str(uuid.uuid4()))).status_code == 403
    assert client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(wang, str(uuid.uuid4()))).status_code == 403
    assert db.query("SELECT * FROM audit_log WHERE action='confirm_not_owner' AND target=?", (oid,))
    assert db.query("SELECT * FROM audit_log WHERE action='cross_building_confirm' AND target=?", (oid,))

    # 结算通道失败：订单保持 delivered、资金保持 frozen、返回 503/90002、写入 settle_retry，恢复后自动完成
    orig_settle = main.escrow_adapter.settle_order

    def fail_settle(conn, order, remark):
        raise main.PaymentChannelError("结算通道不可用")

    monkeypatch.setattr(main.escrow_adapter, "settle_order", fail_settle)
    r_fail = client.post(f"/api/v1/orders/{oid}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4())))
    assert r_fail.status_code == 503 and r_fail.json()["code"] == 90002
    row = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row["status"] == "delivered" and row["escrow_status"] == "frozen"
    assert db.query("SELECT * FROM async_task WHERE task_type='settle_retry' AND biz_id=? AND status='pending'", (oid,))
    assert balance_cents_of(client, li) == 1000

    monkeypatch.setattr(main.escrow_adapter, "settle_order", orig_settle)
    assert main.process_async_tasks()["succeeded"] == 1
    row2 = db.query_one("SELECT status, escrow_status FROM take_order WHERE order_id=?", (oid,))
    assert row2["status"] == "completed" and row2["escrow_status"] == "settled"
    assert balance_cents_of(client, li) == 1200

    # 申诉中与申诉裁定退款结案后均不可确认收货
    oid_app = advance_to_delivered(client, zhang, li, reward="3.00")
    appeal = client.post(
        f"/api/v1/orders/{oid_app}/appeals",
        json={"reason": "not_delivered", "description": "没看到餐"},
        headers=auth_headers(zhang, str(uuid.uuid4())),
    ).json()["data"]
    assert client.post(f"/api/v1/orders/{oid_app}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409
    assert client.post(
        f"/api/v1/admin/appeals/{appeal['appeal_id']}/resolve",
        json={"result": "refund_publisher", "reason": "核实未送达"},
        headers=auth_headers(admin, str(uuid.uuid4())),
    ).status_code == 200
    assert client.post(f"/api/v1/orders/{oid_app}/confirm-receipt", json={}, headers=auth_headers(zhang, str(uuid.uuid4()))).status_code == 409
    assert balance_cents_of(client, li) == 1200
