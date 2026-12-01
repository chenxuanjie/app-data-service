from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from test_sessions import authenticated as authenticated_fixture

from app_data_service.api import create_app
from app_data_service.auth import API_AUDIENCE
from app_data_service.store import user_transaction

PREFIX = "/v1/apps/board_game_agent/tv"


@pytest.fixture(name="authenticated")
def auth(db):
    yield from authenticated_fixture.__wrapped__(db)


def login(client, account="alice"):
    response = client.post(
        "/v1/apps/board_game_agent/auth/login",
        json={"account": account, "password": "fixture-password", "otp": "123456"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def bearer(session):
    return {"Authorization": f"Bearer {session['access_token']}"}


def start(client, kind="android"):
    response = client.post(PREFIX + "/start", json={"kind": kind})
    assert response.status_code == 200, response.text
    data = response.json()
    return data["code"], {"kind": kind, "device_key": data["device_key"]}


def test_native_pairing_is_single_use_and_revocable_by_its_owner(authenticated):
    client, _, _, _ = authenticated
    client.headers["X-App-ID"] = "board_game_agent"
    phone = login(client)
    other = login(client, "bob")
    code, receiver = start(client)
    assert client.post(PREFIX + "/poll", json=receiver).json() == {"status": "pending"}
    assert client.post(PREFIX + "/approve", json={"code": code}).status_code == 401
    proof = client.post(PREFIX + "/inspect", json={"code": code}, headers=bearer(phone))
    assert proof.json() == {"kind": "android", "code": code}
    assert (
        client.post(PREFIX + "/approve", json={"code": code}, headers=bearer(phone)).status_code
        == 200
    )
    assert (
        client.post(PREFIX + "/approve", json={"code": code}, headers=bearer(other)).status_code
        == 404
    )

    barrier = Barrier(2)

    def poll():
        barrier.wait(timeout=5)
        result = client.post(PREFIX + "/poll", json=receiver)
        assert result.status_code == 200, result.text
        return result.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: poll(), range(2)))
    assert sorted(result["status"] for result in responses) == ["approved", "expired"]
    tv = next(result for result in responses if result["status"] == "approved")
    assert tv["user_id"] == phone["user_id"]
    assert tv["dataset_id"] == phone["dataset_id"]
    assert tv["refresh_token"] != phone["refresh_token"]
    assert client.get(PREFIX + "/devices", headers=bearer(tv)).status_code == 403
    devices = client.get(PREFIX + "/devices", headers=bearer(phone)).json()["devices"]
    assert len(devices) == 1 and devices[0]["device_kind"] == "android"
    revoke = PREFIX + f"/devices/{devices[0]['id']}/revoke"
    assert client.post(revoke, headers=bearer(other)).status_code == 200
    assert client.get(PREFIX + "/devices", headers=bearer(phone)).json()["devices"]
    assert client.post(revoke, headers=bearer(phone)).status_code == 200
    assert (
        client.post(
            "/v1/apps/board_game_agent/auth/refresh", json={"refresh_token": tv["refresh_token"]}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/apps/board_game_agent/auth/refresh", json={"refresh_token": phone["refresh_token"]}
        ).status_code
        == 200
    )


def test_web_pairing_uses_origin_csrf_and_initiating_cookie(authenticated, db):
    client, _, authority, manager = authenticated
    client.headers["X-App-ID"] = "board_game_agent"
    phone = login(client)
    app = create_app(
        db.runtime,
        authority,
        "https://games.test/api/powersync",
        sessions=manager,
        application_settings={"board_game_agent": {"browser_origin": "https://games.test"}},
    )
    headers = {"Origin": "https://games.test", "X-App-ID": "board_game_agent"}
    with (
        TestClient(app, base_url="https://games.test", headers=headers) as browser,
        TestClient(app, base_url="https://games.test", headers=headers) as other,
    ):
        for target in (browser, other):
            boot = target.post("/v1/apps/board_game_agent/auth/browser/bootstrap", json={})
            assert "HttpOnly" in boot.headers["set-cookie"]
            target.headers["X-CSRF-Token"] = boot.json()["csrf_token"]
        code, receiver = start(browser, "web")
        assert (
            client.post(PREFIX + "/approve", json={"code": code}, headers=bearer(phone)).status_code
            == 200
        )
        assert other.post(PREFIX + "/poll", json=receiver).json() == {"status": "expired"}
        assert (
            browser.post(
                PREFIX + "/poll", json=receiver, headers={"X-CSRF-Token": "wrong"}
            ).status_code
            == 403
        )
        accepted = browser.post(PREFIX + "/poll", json=receiver)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "approved"
        assert accepted.json()["user_id"] == phone["user_id"]
        assert "refresh_token" not in accepted.json()
        assert (
            browser.post("/v1/apps/board_game_agent/auth/browser/restore", json={}).status_code
            == 200
        )
        device = client.get(PREFIX + "/devices", headers=bearer(phone)).json()["devices"][0]
        assert (
            client.post(
                PREFIX + f"/devices/{device['id']}/revoke", headers=bearer(phone)
            ).status_code
            == 200
        )
        assert (
            browser.post("/v1/apps/board_game_agent/auth/browser/restore", json={}).status_code
            == 401
        )
        new_code, new_receiver = start(browser, "web")
        assert (
            client.post(
                PREFIX + "/approve", json={"code": new_code}, headers=bearer(phone)
            ).status_code
            == 200
        )
        assert browser.post(PREFIX + "/poll", json=new_receiver).status_code == 200
        assert (
            browser.post("/v1/apps/board_game_agent/auth/browser/logout", json={}).status_code
            == 200
        )
        assert (
            client.post(
                "/v1/apps/board_game_agent/auth/refresh",
                json={"refresh_token": phone["refresh_token"]},
            ).status_code
            == 200
        )


def test_cancel_expiry_and_parent_logout(authenticated, db):
    client, _, authority, manager = authenticated
    client.headers["X-App-ID"] = "board_game_agent"
    phone = login(client)
    code, receiver = start(client)
    assert client.post(PREFIX + "/cancel", json=receiver).json() == {"status": "cancelled"}
    assert (
        client.post(PREFIX + "/approve", json={"code": code}, headers=bearer(phone)).status_code
        == 404
    )
    code, receiver = start(client)
    with db.migrator.begin() as c:
        c.execute(sa.text("UPDATE board_game_agent.tv_pairings SET expires_at=now()"))
    assert client.post(PREFIX + "/poll", json=receiver).json() == {"status": "expired"}
    assert (
        client.post(PREFIX + "/approve", json={"code": code}, headers=bearer(phone)).status_code
        == 404
    )
    code, receiver = start(client)
    assert (
        client.post(PREFIX + "/approve", json={"code": code}, headers=bearer(phone)).status_code
        == 200
    )
    tv = client.post(PREFIX + "/poll", json=receiver).json()
    assert tv["status"] == "approved"
    assert (
        client.post(
            "/v1/apps/board_game_agent/auth/logout", json={"refresh_token": phone["refresh_token"]}
        ).status_code
        == 200
    )
    claims = authority.claims(tv["access_token"], audience=API_AUDIENCE, app_id="board_game_agent")
    with user_transaction(db.runtime, claims["sub"], app_id="board_game_agent") as c:
        assert c.scalar(sa.text("SELECT count(*) FROM board_game_agent.tv_pairings")) == 0
    assert (
        client.post(
            "/v1/apps/board_game_agent/auth/refresh", json={"refresh_token": tv["refresh_token"]}
        ).status_code
        == 401
    )
