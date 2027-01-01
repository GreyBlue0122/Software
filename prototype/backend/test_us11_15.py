"""Regression checks for US-13 order acceptance and US-15 pickup reporting."""

from __future__ import annotations

import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import db  # noqa: E402


def auth_headers(token: str, idem_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Idempotency-Key": idem_key,
    }


def login_student(client: TestClient, account: str) -> dict:
    response = client.post(
        "/api/v1/auth/student/login",
        json={"campus_account": account, "credential": "123456"},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def register_same_building_taker(client: TestClient) -> tuple[str, str]:
    registration = client.post(
        "/api/v1/auth/student/login",
        json={
            "campus_account": "20239998",
            "credential": "pass1234",
            "name": "钱八",
            "phone": "13900009998",
            "claimed_building_id": "bld_py3",
        },
    )
    assert registration.status_code == 200, registration.text
    data = registration.json()["data"]
    user_id = data["student"]["user_id"]
    token = data["access_token"]

    admin_login = client.post(
        "/api/v1/admin/auth/login",
        json={"account": "A001", "password": "admin123"},
    )
    assert admin_login.status_code == 200, admin_login.text
    admin_token = admin_login.json()["data"]["access_token"]

    approval = client.post(
        f"/api/v1/admin/students/{user_id}/verify",
        json={"decision": "approve", "building_id": "bld_py3"},
        headers=auth_headers(admin_token, str(uuid.uuid4())),
    )
    assert approval.status_code == 200, approval.text

    binding = client.post(
        "/api/v1/auth/student/bind-building",
        json={"building_id": "bld_py3"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert binding.status_code == 200, binding.text
    return token, user_id


def test_us13_concurrent_accept_only_assigns_one_taker(client: TestClient):
    publisher = login_student(client, "20230001")
    taker_one = login_student(client, "20230002")
    taker_two_token, taker_two_id = register_same_building_taker(client)
    taker_one_id = client.get(
        "/api/v1/students/me",
        headers={"Authorization": f"Bearer {taker_one['access_token']}"},
    ).json()["data"]["user_id"]

    published = client.post(
        "/api/v1/orders",
        json={
            "pickup_point": "东门外卖柜",
            "pickup_proof": "取餐码：3821",
            "dorm_room": "408",
            "target_floor": "4",
            "reward_amount": "2.00",
            "accept_time_limit_minutes": 15,
        },
        headers=auth_headers(publisher["access_token"], str(uuid.uuid4())),
    )
    assert published.status_code == 200, published.text
    order_id = published.json()["data"]["order_id"]

    start = Barrier(2)

    def accept(token: str):
        start.wait(timeout=5)
        return client.post(
            f"/api/v1/orders/{order_id}/accept",
            json={},
            headers=auth_headers(token, str(uuid.uuid4())),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(accept, [taker_one["access_token"], taker_two_token]))

    assert sorted(response.status_code for response in responses) == [200, 409]
    loser = next(response for response in responses if response.status_code == 409)
    assert loser.json()["code"] == 30006

    order = db.query_one(
        "SELECT status, taker_id FROM take_order WHERE order_id=?",
        (order_id,),
    )
    assert order["status"] == "accepted"
    assert order["taker_id"] in {taker_one_id, taker_two_id}
    accept_logs = db.query(
        "SELECT * FROM status_log WHERE order_id=? AND to_status='accepted'",
        (order_id,),
    )
    assert len(accept_logs) == 1


def test_us15_pickup_is_taker_only_idempotent_and_visible_to_publisher(client: TestClient):
    publisher = login_student(client, "20230001")
    taker = login_student(client, "20230002")
    published = client.post(
        "/api/v1/orders",
        json={
            "pickup_point": "东门外卖柜",
            "pickup_proof": "取餐码：3821",
            "dorm_room": "408",
            "target_floor": "4",
            "reward_amount": "2.00",
            "accept_time_limit_minutes": 15,
        },
        headers=auth_headers(publisher["access_token"], str(uuid.uuid4())),
    )
    assert published.status_code == 200, published.text
    order_id = published.json()["data"]["order_id"]

    accepted = client.post(
        f"/api/v1/orders/{order_id}/accept",
        json={},
        headers=auth_headers(taker["access_token"], str(uuid.uuid4())),
    )
    assert accepted.status_code == 200, accepted.text

    denied = client.post(
        f"/api/v1/orders/{order_id}/pickup",
        json={},
        headers=auth_headers(publisher["access_token"], str(uuid.uuid4())),
    )
    assert denied.status_code == 403
    assert denied.json()["code"] == 20113
    assert db.query_one(
        "SELECT status FROM take_order WHERE order_id=?",
        (order_id,),
    )["status"] == "accepted"

    pickup_key = str(uuid.uuid4())
    picked_up = client.post(
        f"/api/v1/orders/{order_id}/pickup",
        json={},
        headers=auth_headers(taker["access_token"], pickup_key),
    )
    assert picked_up.status_code == 200, picked_up.text
    pickup_data = picked_up.json()["data"]
    assert pickup_data["status"] == "picked_up"
    assert pickup_data["picked_up_at"]
    pickup_log_id = pickup_data["status_log"]["log_id"]

    retry = client.post(
        f"/api/v1/orders/{order_id}/pickup",
        json={},
        headers=auth_headers(taker["access_token"], str(uuid.uuid4())),
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["data"]["status_log"]["log_id"] == pickup_log_id

    publisher_detail = client.get(
        f"/api/v1/orders/{order_id}",
        headers={"Authorization": f"Bearer {publisher['access_token']}"},
    ).json()["data"]
    assert publisher_detail["status"] == "picked_up"
    assert publisher_detail["last_status_changed_at"] == pickup_data["picked_up_at"]

    pickup_logs = db.query(
        "SELECT * FROM status_log WHERE order_id=? AND to_status='picked_up'",
        (order_id,),
    )
    pickup_notifications = db.query(
        """SELECT * FROM notify_log
           WHERE order_id=? AND receiver_id='stu_zhang' AND type='picked_up'""",
        (order_id,),
    )
    assert len(pickup_logs) == 1
    assert len(pickup_notifications) == 1
