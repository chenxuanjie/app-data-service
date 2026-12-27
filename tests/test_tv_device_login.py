from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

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


def test_tv_remote_keys_require_both_bound_sessions_and_are_delivered_once(authenticated, db):
    client, _, _, _ = authenticated
    client.headers["X-App-ID"] = "board_game_agent"
    phone, tv, another_phone, other = (
        login(client),
        login(client),
        login(client),
        login(client, "bob"),
    )
    route = f"{PREFIX}/online/{uuid4()}"
    heartbeat = f"{route}/heartbeat?remote=true"
    payload = {"kind": "web"}
    assert client.post(heartbeat, headers=bearer(tv), json=payload).status_code == 200
    opened = client.post(f"{route}/connect?remote=true", headers=bearer(phone))
    assert opened.status_code == 200, opened.text
    remote = f"{route}/remote/{opened.json()['remoteId']}"

    def post(action, session, body=None):
        return client.post(f"{remote}/{action}", headers=bearer(session), json=body)

    assert post("status", phone).json() == {"connected": False}
    assert post("key", phone, {"key": "up"}).status_code == 404
    assert client.post(heartbeat, headers=bearer(tv), json=payload).json() == {
        "connected": True,
        "remoteId": opened.json()["remoteId"],
    }
    assert post("status", phone).json() == {"connected": True}
    assert post("key", another_phone, {"key": "up"}).status_code == 404
    assert post("key", other, {"key": "up"}).status_code == 404
    assert post("key", phone, {"key": "power"}).status_code == 422
    assert post("key", phone, {"key": "right"}).status_code == 200
    assert post("key", phone, {"key": "select"}).status_code == 200
    for key in ("home", "previousPage", "nextPage"):
        assert post("key", phone, {"key": key}).status_code == 200
    launch = {"gameId": "sample-1", "target": "rulebook"}
    assert post("open", another_phone, launch).status_code == 404
    assert post("open", other, launch).status_code == 404
    assert (
        post("open", phone, {"gameId": "https://other.test", "target": "detail"}).status_code == 422
    )
    assert post("open", phone, launch).status_code == 200
    assert post("read", phone).status_code == 404
    assert post("read", another_phone).status_code == 404
    assert post("read", tv).json() == {
        "keys": ["right", "select", "home", "previousPage", "nextPage"],
        "commands": [
            *({"key": key} for key in ("right", "select", "home", "previousPage", "nextPage")),
            {"open": launch},
        ],
    }
    assert post("read", tv).json() == {"keys": []}
    assert post("key", phone, {"key": "back"}).status_code == 200
    with user_transaction(db.runtime, tv["user_id"], app_id="board_game_agent") as c:
        c.execute(
            sa.text("""
            UPDATE board_game_agent.tv_online
            SET commands='[{"key":"back","until":"2000-01-01T00:00:00Z"}]'::jsonb
        """)
        )
    assert post("read", tv).json() == {"keys": []}
    assert post("disconnect", phone).json() == {"disconnected": True}
    assert post("read", tv).status_code == 404
    assert post("key", phone, {"key": "up"}).status_code == 404
    assert client.post(heartbeat, headers=bearer(tv), json=payload).json() == {"connected": False}


@pytest.mark.parametrize("kind", ["android", "web"])
def test_signed_in_tv_is_only_discoverable_and_connectable_within_its_account(
    authenticated, db, kind
):
    client, _, _, _ = authenticated
    client.headers["X-App-ID"] = "board_game_agent"
    phone, tv, other = login(client), login(client), login(client, "bob")
    tv_id = str(uuid4())
    online = f"{PREFIX}/online"
    route = f"{online}/{tv_id}"

    def heartbeat():
        response = client.post(f"{route}/heartbeat", headers=bearer(tv), json={"kind": kind})
        assert response.status_code == 200, response.text
        return response.json()

    def status(expected):
        response = client.get(online, headers=bearer(phone))
        assert response.status_code == 200, response.text
        assert response.json() == {"devices": [{"id": tv_id, "kind": kind, "status": expected}]}

    assert client.get(online).status_code == 401
    assert heartbeat() == {"connected": False}
    status("available")
    assert client.get(online, headers=bearer(tv)).json() == {"devices": []}
    assert client.get(online, headers=bearer(other)).json() == {"devices": []}
    assert client.post(f"{route}/connect", headers=bearer(other)).status_code == 404
    assert client.post(f"{route}/connect", headers=bearer(tv)).status_code == 404
    assert client.post(f"{route}/connect", headers=bearer(phone)).json() == {"requested": True}
    status("connecting")
    assert heartbeat() == {"connected": True}
    status("connected")
    assert client.post(f"{route}/connect", headers=bearer(phone)).json() == {"requested": True}
    status("connected")
    assert client.post(f"{route}/stop", headers=bearer(phone)).status_code == 200
    status("connected")

    with user_transaction(db.runtime, other["user_id"], app_id="board_game_agent") as c:
        assert c.scalar(sa.text("SELECT count(*) FROM board_game_agent.tv_online")) == 0
    with user_transaction(db.runtime, tv["user_id"], app_id="xy_car") as c:
        assert c.scalar(sa.text("SELECT count(*) FROM board_game_agent.tv_online")) == 0
    with user_transaction(db.runtime, tv["user_id"], app_id="board_game_agent") as c:
        c.execute(sa.text("UPDATE board_game_agent.tv_online SET online_until=now()"))
    assert client.get(online, headers=bearer(phone)).json() == {"devices": []}
    assert client.post(f"{route}/connect", headers=bearer(phone)).status_code == 404
    assert heartbeat() == {"connected": False}
    status("available")
    assert client.post(f"{route}/stop", headers=bearer(tv)).status_code == 200
    assert client.get(online, headers=bearer(phone)).json() == {"devices": []}


def test_tv_advertises_native_lan_address_to_its_account_only(authenticated):
    client, _, _, _ = authenticated
    client.headers["X-App-ID"] = "board_game_agent"
    phone, tv, other = login(client), login(client), login(client, "bob")
    tv_id = str(uuid4())
    online = f"{PREFIX}/online"
    heartbeat = f"{online}/{tv_id}/heartbeat?remote=true"
    endpoint = {"host": "192.168.1.50", "port": 8765, "name": "Living room TV"}

    for invalid in (
        {"kind": "web", "lan": endpoint},
        {"kind": "windows", "lan": {**endpoint, "host": "127.0.0.1"}},
        {"kind": "windows", "lan": {**endpoint, "host": "8.8.8.8"}},
        {"kind": "android", "lan": {**endpoint, "port": 65536}},
    ):
        assert client.post(heartbeat, headers=bearer(tv), json=invalid).status_code == 422

    payload = {"kind": "windows", "lan": endpoint}
    assert client.post(heartbeat, headers=bearer(tv), json=payload).status_code == 200
    assert client.get(online, headers=bearer(other)).json() == {"devices": []}
    row = {"id": tv_id, "kind": "windows", "status": "available"}
    assert client.get(online, headers=bearer(phone)).json() == {
        "devices": [{**row, "lan": {**endpoint, "id": tv_id}}]
    }

    assert client.post(heartbeat, headers=bearer(tv), json={"kind": "windows"}).status_code == 200
    assert client.get(online, headers=bearer(phone)).json() == {"devices": [row]}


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


@pytest.mark.parametrize("kind", ["android", "web"])
def test_nearby_sign_in_requires_the_selected_receiver_to_confirm(authenticated, db, kind):
    _, _, authority, manager = authenticated
    app = create_app(
        db.runtime,
        authority,
        "https://games.test/api/powersync",
        sessions=manager,
        application_settings={"board_game_agent": {"browser_origin": "https://games.test"}},
    )
    headers = {"X-App-ID": "board_game_agent"}
    receiver_headers = {**headers, "Origin": "https://games.test"} if kind == "web" else headers
    with (
        TestClient(
            app, base_url="https://games.test", headers=headers, client=("192.168.40.31", 39000)
        ) as phone,
        TestClient(
            app, base_url="https://games.test", headers=headers, client=("192.168.41.32", 39000)
        ) as remote,
        TestClient(
            app,
            base_url="https://games.test",
            headers=receiver_headers,
            client=("192.168.40.52", 39001),
        ) as tv,
    ):
        user = login(phone)
        token = bearer(user)
        if kind == "web":
            boot = tv.post("/v1/apps/board_game_agent/auth/browser/bootstrap", json={})
            tv.headers["X-CSRF-Token"] = boot.json()["csrf_token"]
        start(tv, kind)  # Older clients did not opt in to discovery.
        opened = tv.post(PREFIX + "/start", json={"kind": kind, "discoverable": True}).json()
        tv_id = opened["discovery_id"]
        receiver = {"kind": kind, "device_key": opened["device_key"]}
        assert phone.get(PREFIX + "/nearby").status_code == 401
        assert phone.get(PREFIX + "/nearby", headers=token).json() == {
            "devices": [{"id": tv_id, "kind": kind}]
        }
        forged = {**token, "X-Forwarded-For": "192.168.40.31"}
        assert remote.get(PREFIX + "/nearby", headers=forged).json() == {"devices": []}
        route = PREFIX + f"/nearby/{tv_id}/request"
        assert remote.post(route, headers=forged).status_code == 404
        requested = phone.post(route, headers=token)
        assert requested.status_code == 200, requested.text
        assert requested.json() == {"status": "requested"}
        assert phone.get(PREFIX + "/nearby", headers=token).json() == {"devices": []}
        assert phone.post(route, headers=token).status_code == 404
        pending = tv.post(PREFIX + "/poll", json=receiver).json()
        assert set(pending) == {"status", "confirmation_id", "account_name"}
        assert pending["status"] == "confirmation_required"
        assert pending["account_name"] == user["display_name"]
        rejected = tv.post(PREFIX + "/poll", json={**receiver, "confirmation_id": tv_id})
        assert rejected.json() == pending
        accepted = tv.post(
            PREFIX + "/poll", json={**receiver, "confirmation_id": pending["confirmation_id"]}
        )
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["status"] == "approved"
        assert accepted.json()["user_id"] == user["user_id"]
        assert ("refresh_token" in accepted.json()) == (kind == "android")
        assert tv.post(PREFIX + "/poll", json=receiver).json() == {"status": "expired"}


def test_nearby_is_disabled_when_a_trusted_proxy_does_not_report_the_client(authenticated, db):
    _, _, authority, manager = authenticated
    app = create_app(
        db.runtime,
        authority,
        "https://games.test/api/powersync",
        sessions=manager,
        trusted_proxies=("192.0.2.100",),
    )
    with TestClient(
        app, headers={"X-App-ID": "board_game_agent"}, client=("192.0.2.100", 39000)
    ) as proxy:
        body = {"kind": "android", "discoverable": True}
        unresolved = proxy.post(PREFIX + "/start", json=body)
        assert unresolved.status_code == 200
        assert "discovery_id" not in unresolved.json()
        resolved = proxy.post(
            PREFIX + "/start", json=body, headers={"X-Forwarded-For": "192.168.40.52"}
        )
        assert resolved.status_code == 200
        assert "discovery_id" in resolved.json()
        token = bearer(login(proxy))
        assert proxy.get(PREFIX + "/nearby", headers=token).json() == {"devices": []}
        nearby = proxy.get(
            PREFIX + "/nearby", headers={**token, "X-Forwarded-For": "192.168.40.31"}
        )
        assert nearby.json()["devices"][0]["id"] == resolved.json()["discovery_id"]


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
