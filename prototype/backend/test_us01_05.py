"""Acceptance and regression tests for US-01 ~ US-05 (auth, binding, publish & escrow freeze)."""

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


def sample_order_payload(**overrides) -> dict:
    payload = {
        "pickup_point": "东门外卖柜",
        "pickup_proof": "取餐码：美团 3821",
        "dorm_room": "408",
        "target_floor": "4",
        "reward_amount": "2.00",
        "accept_time_limit_minutes": 15,
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# US-01: 校园账号登录与楼栋绑定
# ---------------------------------------------------------------------------
def test_us01_bind_flow_and_building_isolation(client: TestClient):
    zhang_token = login_student(client, "20230001")["access_token"]
    sun_login = login_student(client, "20230005")
    sun_token = sun_login["access_token"]
    assert sun_login["binding_completed"] is False
    assert sun_login["building_verification"]["building_name"] == "朋园7号楼"

    # 张三在朋园3号楼先发一单，用于验证跨楼隔离
    r_zhang_order = client.post(
        "/api/v1/orders",
        json=sample_order_payload(),
        headers=auth_headers(zhang_token, str(uuid.uuid4())),
    )
    assert r_zhang_order.status_code == 200, r_zhang_order.text
    py3_order_id = r_zhang_order.json()["data"]["order_id"]

    # 未绑定时尝试发布 -> 403 / 20103
    r_unbound_pub = client.post(
        "/api/v1/orders",
        json=sample_order_payload(),
        headers=auth_headers(sun_token, str(uuid.uuid4())),
    )
    assert r_unbound_pub.status_code == 403
    assert r_unbound_pub.json()["code"] == 20103

    # 绑定空楼栋 -> 422 / 10001
    r_empty = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "   "},
        headers=auth_headers(sun_token),
    )
    assert r_empty.status_code == 422
    assert r_empty.json()["code"] == 10001

    # 绑定不在白名单的楼栋 -> 422 / 60001
    r_not_wl = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_offcampus"},
        headers=auth_headers(sun_token),
    )
    assert r_not_wl.status_code == 422
    assert r_not_wl.json()["code"] == 60001

    # 绑定非学籍楼栋 -> 422 / 60002
    r_mismatch = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py3"},
        headers=auth_headers(sun_token),
    )
    assert r_mismatch.status_code == 422
    assert r_mismatch.json()["code"] == 60002

    # 确认绑定朋园7号楼 -> 成功并写审计日志
    r_bind = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py7"},
        headers=auth_headers(sun_token),
    )
    assert r_bind.status_code == 200, r_bind.text
    assert r_bind.json()["data"]["building_name"] == "朋园7号楼"
    assert r_bind.json()["data"]["can_trade"] is True

    bind_audits = db.query(
        "SELECT * FROM audit_log WHERE actor_id='stu_sun' AND action='bind_building'"
    )
    assert len(bind_audits) == 1
    assert bind_audits[0]["target"] == "bld_py7"

    # 已绑定后尝试自行改绑 3 号楼 -> 409 / 30002
    r_rebind = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py3"},
        headers=auth_headers(sun_token),
    )
    assert r_rebind.status_code == 409
    assert r_rebind.json()["code"] == 30002

    # 跨楼查看/预览 3 号楼订单 -> 403 / 20110
    r_preview = client.get(f"/api/v1/orders/{py3_order_id}/preview", headers=auth_headers(sun_token))
    assert r_preview.status_code == 403
    assert r_preview.json()["code"] == 20110
    r_detail = client.get(f"/api/v1/orders/{py3_order_id}", headers=auth_headers(sun_token))
    assert r_detail.status_code == 403
    assert r_detail.json()["code"] == 20110


def test_us01_register_reject_resubmit_and_approve(client: TestClient):
    # 短密码被拒绝
    r_short_pwd = client.post(
        "/api/v1/auth/student/login",
        json={
            "campus_account": "20249999",
            "credential": "123",
            "name": "钱八",
            "phone": "13900009999",
            "claimed_building_id": "bld_py7",
        },
    )
    assert r_short_pwd.status_code == 422
    assert r_short_pwd.json()["code"] == 10001

    # 非法手机号被拒绝
    r_bad_phone = client.post(
        "/api/v1/auth/student/login",
        json={
            "campus_account": "20249999",
            "credential": "pass1234",
            "name": "钱八",
            "phone": "abc",
            "claimed_building_id": "bld_py7",
        },
    )
    assert r_bad_phone.status_code == 422
    assert r_bad_phone.json()["code"] == 10001

    # 合法登记进入 reviewing
    r_reg = client.post(
        "/api/v1/auth/student/login",
        json={
            "campus_account": "20249999",
            "credential": "pass1234",
            "name": "钱八",
            "phone": "13900009999",
            "claimed_building_id": "bld_py7",
        },
    )
    assert r_reg.status_code == 200, r_reg.text
    reg_data = r_reg.json()["data"]
    user_id = reg_data["student"]["user_id"]
    token = reg_data["access_token"]
    assert reg_data["student"]["verify_status"] == "reviewing"

    # 审核中不可绑定、不可发单 -> 403 / 20102
    assert client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py7"},
        headers=auth_headers(token),
    ).status_code == 403
    r_pub = client.post(
        "/api/v1/orders",
        json=sample_order_payload(),
        headers=auth_headers(token, str(uuid.uuid4())),
    )
    assert r_pub.status_code == 403
    assert r_pub.json()["code"] == 20102

    # 管理员驳回后，/students/me 展示 reject_remark
    admin_token = login_admin(client)
    r_reject = client.post(
        f"/api/v1/admin/students/{user_id}/verify",
        json={"decision": "reject", "remark": "楼栋与学籍不符"},
        headers=auth_headers(admin_token),
    )
    assert r_reject.status_code == 200, r_reject.text
    me_rejected = client.get("/api/v1/students/me", headers=auth_headers(token)).json()["data"]
    assert me_rejected["verify_status"] == "rejected"
    assert me_rejected["reject_remark"] == "楼栋与学籍不符"

    # 重新提交审核 -> 回到 reviewing 且清空 reject_remark
    r_resubmit = client.post(
        "/api/v1/auth/student/login",
        json={
            "campus_account": "20249999",
            "credential": "pass1234",
            "name": "钱八",
            "phone": "13900008888",
            "claimed_building_id": "bld_py5",
            "resubmit": True,
        },
    )
    assert r_resubmit.status_code == 200, r_resubmit.text
    me_reviewing = client.get("/api/v1/students/me", headers=auth_headers(token)).json()["data"]
    assert me_reviewing["verify_status"] == "reviewing"
    assert me_reviewing["reject_remark"] is None

    # 管理员通过后可确认绑定
    r_approve = client.post(
        f"/api/v1/admin/students/{user_id}/verify",
        json={"decision": "approve", "building_id": "bld_py5"},
        headers=auth_headers(admin_token),
    )
    assert r_approve.status_code == 200, r_approve.text
    r_bind = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py5"},
        headers=auth_headers(token),
    )
    assert r_bind.status_code == 200
    assert r_bind.json()["data"]["building_name"] == "朋园5号楼"


# ---------------------------------------------------------------------------
# US-02: 发布代取需求并冻结悬赏（含原子扣款与幂等冲突检测）
# ---------------------------------------------------------------------------
def test_us02_publish_freeze_balance_and_idempotency(client: TestClient):
    zhang_token = login_student(client, "20230001")["access_token"]
    li_token = login_student(client, "20230002")["access_token"]  # 余额 10.00 元

    # 余额充足发布成功
    idem_key = str(uuid.uuid4())
    payload = sample_order_payload(reward_amount="3.50")
    r_ok = client.post("/api/v1/orders", json=payload, headers=auth_headers(zhang_token, idem_key))
    assert r_ok.status_code == 200, r_ok.text
    data = r_ok.json()["data"]
    order_id = data["order_id"]
    assert data["status"] == "pending_accept"
    assert data["escrow_status"] == "frozen"

    me_after = client.get("/api/v1/students/me", headers=auth_headers(zhang_token)).json()["data"]
    assert me_after["available_balance"] == "26.50"

    freeze_flows = db.query("SELECT * FROM fund_flow WHERE order_id=? AND type='freeze'", (order_id,))
    assert len(freeze_flows) == 1
    assert freeze_flows[0]["amount_cents"] == 350

    init_logs = db.query("SELECT * FROM status_log WHERE order_id=?", (order_id,))
    assert len(init_logs) == 1
    assert init_logs[0]["from_status"] is None
    assert init_logs[0]["to_status"] == "pending_accept"

    # 同幂等键 + 同参数 -> 返回缓存订单，不重复扣款或建单
    r_replay = client.post("/api/v1/orders", json=payload, headers=auth_headers(zhang_token, idem_key))
    assert r_replay.status_code == 200
    assert r_replay.json()["data"]["order_id"] == order_id
    me_replay = client.get("/api/v1/students/me", headers=auth_headers(zhang_token)).json()["data"]
    assert me_replay["available_balance"] == "26.50"
    assert db.query_one("SELECT COUNT(*) AS n FROM take_order")["n"] == 1

    # 同幂等键 + 不同参数 -> 409 / 30009 幂等键冲突
    diff_payload = sample_order_payload(reward_amount="4.00")
    r_conflict = client.post("/api/v1/orders", json=diff_payload, headers=auth_headers(zhang_token, idem_key))
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == 30009

    # 余额不足发布 -> 422 / 40001，不产生脏订单或流水
    order_count_before = db.query_one("SELECT COUNT(*) AS n FROM take_order")["n"]
    flow_count_before = db.query_one("SELECT COUNT(*) AS n FROM fund_flow")["n"]
    r_low = client.post(
        "/api/v1/orders",
        json=sample_order_payload(reward_amount="15.00"),
        headers=auth_headers(li_token, str(uuid.uuid4())),
    )
    assert r_low.status_code == 422
    assert r_low.json()["code"] == 40001
    assert client.get("/api/v1/students/me", headers=auth_headers(li_token)).json()["data"]["available_balance"] == "10.00"
    assert db.query_one("SELECT COUNT(*) AS n FROM take_order")["n"] == order_count_before
    assert db.query_one("SELECT COUNT(*) AS n FROM fund_flow")["n"] == flow_count_before


# ---------------------------------------------------------------------------
# US-03 & US-04: 取餐凭证、寝室号、楼层、报酬校验与敏感字段脱敏
# ---------------------------------------------------------------------------
def test_us03_pickup_proof_validation_and_visibility(client: TestClient):
    zhang_token = login_student(client, "20230001")["access_token"]
    li_token = login_student(client, "20230002")["access_token"]

    for bad_proof in ["", "   "]:
        r_bad = client.post(
            "/api/v1/orders",
            json=sample_order_payload(pickup_proof=bad_proof),
            headers=auth_headers(zhang_token, str(uuid.uuid4())),
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["code"] == 10001
        fields = {f["field"]: f["message"] for f in r_bad.json()["data"]["fields"]}
        assert "pickup_proof" in fields
        assert "取餐凭证" in fields["pickup_proof"]

    r_ok = client.post(
        "/api/v1/orders",
        json=sample_order_payload(pickup_proof="货架号：西架2层 #56"),
        headers=auth_headers(zhang_token, str(uuid.uuid4())),
    )
    assert r_ok.status_code == 200
    oid = r_ok.json()["data"]["order_id"]

    # 接单前：待接池、预览、同楼非接单人详情均不可见取餐凭证与完整寝室号
    pool_items = client.get("/api/v1/orders/pool", headers=auth_headers(li_token)).json()["data"]["items"]
    assert len(pool_items) == 1
    for secret_key in ("pickup_proof", "dorm_room", "pickup_point"):
        assert secret_key not in pool_items[0]
    assert set(pool_items[0]).issuperset({"reward_amount", "target_floor", "remaining_seconds"})

    preview = client.get(f"/api/v1/orders/{oid}/preview", headers=auth_headers(li_token)).json()["data"]
    for secret_key in ("pickup_proof", "dorm_room", "pickup_point"):
        assert secret_key not in preview
    assert preview["reward_amount"] == "2.00"
    assert preview["target_floor"] == "4"

    peer_detail = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li_token)).json()["data"]
    assert peer_detail["fulfillment"]["pickup_proof"] is None
    assert peer_detail["fulfillment"]["dorm_room"] is None
    assert peer_detail["fulfillment"]["pickup_point"] is None

    # 接单后：接单人详情可见完整取餐凭证与寝室号
    r_accept = client.post(
        f"/api/v1/orders/{oid}/accept",
        json={},
        headers=auth_headers(li_token, str(uuid.uuid4())),
    )
    assert r_accept.status_code == 200, r_accept.text
    taker_detail = client.get(f"/api/v1/orders/{oid}", headers=auth_headers(li_token)).json()["data"]
    assert taker_detail["fulfillment"]["pickup_proof"] == "货架号：西架2层 #56"
    assert taker_detail["fulfillment"]["dorm_room"] == "408"


@pytest.mark.parametrize(
    ("overrides", "expected_field"),
    [
        ({"dorm_room": ""}, "dorm_room"),
        ({"dorm_room": "   "}, "dorm_room"),
        ({"target_floor": ""}, "target_floor"),
        ({"target_floor": "0"}, "target_floor"),
        ({"target_floor": "-2"}, "target_floor"),
        ({"target_floor": True}, "target_floor"),
        ({"target_floor": 1.5}, "target_floor"),
        ({"reward_amount": "0.50"}, "reward_amount"),
        ({"reward_amount": "20.01"}, "reward_amount"),
        ({"reward_amount": "2.123"}, "reward_amount"),
        ({"reward_amount": 2}, "reward_amount"),
    ],
)
def test_us04_invalid_dorm_floor_or_reward(client: TestClient, overrides: dict, expected_field: str):
    zhang_token = login_student(client, "20230001")["access_token"]
    r = client.post(
        "/api/v1/orders",
        json=sample_order_payload(**overrides),
        headers=auth_headers(zhang_token, str(uuid.uuid4())),
    )
    assert r.status_code == 422, f"{overrides} -> {r.status_code} {r.text}"
    assert r.json()["code"] == 10001
    field_names = {item["field"] for item in r.json()["data"]["fields"]}
    assert expected_field in field_names, r.json()


# ---------------------------------------------------------------------------
# US-05: 接单时限与截止时间边界
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_limit", [None, "", 0, -1, 121, True, 15.5, "15.5"])
def test_us05_invalid_time_limit(client: TestClient, bad_limit):
    zhang_token = login_student(client, "20230001")["access_token"]
    r = client.post(
        "/api/v1/orders",
        json=sample_order_payload(accept_time_limit_minutes=bad_limit),
        headers=auth_headers(zhang_token, str(uuid.uuid4())),
    )
    assert r.status_code == 422, f"{bad_limit!r} -> {r.status_code} {r.text}"
    assert r.json()["code"] == 10001
    field_names = {item["field"] for item in r.json()["data"]["fields"]}
    assert "accept_time_limit_minutes" in field_names, r.json()


def test_us05_deadline_calculation_and_expiry_blocks_accept(client: TestClient):
    zhang_token = login_student(client, "20230001")["access_token"]
    li_token = login_student(client, "20230002")["access_token"]

    r = client.post(
        "/api/v1/orders",
        json=sample_order_payload(accept_time_limit_minutes=15, reward_amount="2.50"),
        headers=auth_headers(zhang_token, str(uuid.uuid4())),
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    oid = data["order_id"]

    published_dt = db.parse_iso(data["published_at"])
    deadline_dt = db.parse_iso(data["accept_deadline"])
    assert deadline_dt - published_dt == timedelta(minutes=15)

    # 模拟超过接单时限
    expired_deadline = db.iso(db.now() - timedelta(seconds=10))
    db.execute("UPDATE take_order SET accept_deadline=? WHERE order_id=?", (expired_deadline, oid))

    r_accept = client.post(
        f"/api/v1/orders/{oid}/accept",
        json={},
        headers=auth_headers(li_token, str(uuid.uuid4())),
    )
    assert r_accept.status_code == 409
    assert r_accept.json()["code"] == 30005

    order_row = db.query_one("SELECT * FROM take_order WHERE order_id=?", (oid,))
    assert order_row["status"] == "closed"
    assert order_row["escrow_status"] == "refunded"
    me_zhang = client.get("/api/v1/students/me", headers=auth_headers(zhang_token)).json()["data"]
    assert me_zhang["available_balance"] == "30.00"
    notifies = db.query("SELECT * FROM notify_log WHERE receiver_id='stu_zhang' AND order_id=?", (oid,))
    assert len(notifies) == 1
    assert "暂无人接单" in notifies[0]["title"]
