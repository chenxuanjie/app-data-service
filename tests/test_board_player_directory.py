import importlib
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from test_board_game_business import BASE, auth, login, upload
from test_sessions import authenticated as authenticated_fixture

from app_data_service.modules.board_game_agent.business import public_actor
from app_data_service.store import user_transaction

DIRECTORY = BASE + "/community/players"


@pytest.fixture(name="accounts")
def accounts_fixture(db):
    yield from authenticated_fixture.__wrapped__(db)


def players(client, account, **query):
    response = client.get(DIRECTORY, headers=auth(account), params=query)
    assert response.status_code == 200, response.text
    return response.json()["items"]


def rename(client, account, name):
    response = upload(
        client,
        account,
        "preferences",
        {"id": "profile", "nickname": name},
        changed_fields=["nickname"],
    )
    assert response.status_code == 200, response.text


def publish(client, account, game, body, **kwargs):
    identifier = "c" + uuid4().hex
    result = client.post(
        BASE + "/community/commands",
        headers=auth(account),
        json={
            "id": str(uuid4()),
            "action": "publish",
            "comment_id": identifier,
            "game_slug": game,
            "body": body,
            **kwargs,
        },
    )
    return identifier, result


def test_automatic_profile_mentions_and_legacy_opt_out(accounts, db):
    client, dsm, _, _ = accounts
    alice, bob = login(client), login(client, "bob")
    dsm.seed += 10
    other = login(client, "other", app="zheri")
    assert other["user_id"] not in {alice["user_id"], bob["user_id"]}
    aid = public_actor(bob["user_id"])
    # No preferences, nickname endpoint or directory visit by Bob.
    with user_transaction(db.runtime, alice["user_id"], app_id="board_game_agent") as c:
        assert (
            c.scalar(
                sa.text("SELECT count(*) FROM board_game_agent.players WHERE author_id=:id"),
                {"id": public_actor(other["user_id"])},
            )
            == 0
        )
        initial = c.scalar(
            sa.text("SELECT nickname FROM board_game_agent.players WHERE author_id=:id"),
            {"id": aid},
        )
    assert initial
    # A previous test may have seeded more than one page of accounts.
    with db.migrator.begin() as c:
        c.execute(
            sa.text("UPDATE core.users SET display_name=:name WHERE id=:id"),
            {"id": bob["user_id"], "name": "初次登录" + uuid4().hex[:10]},
        )
    result = players(client, alice, q="初次登录")
    (player,) = [p for p in result if p["author_id"] == aid]
    assert set(player) == {"nickname", "author_id"}
    assert all(p["author_id"] != public_actor(alice["user_id"]) for p in players(client, alice))
    game = "mentions-" + uuid4().hex[:8]
    mention = dict(player, start=2)
    body = "😀 @" + player["nickname"]
    cid, response = publish(client, alice, game, body, mentions=[mention])
    assert response.status_code == 200, response.text
    with user_transaction(db.runtime, bob["user_id"], app_id="board_game_agent") as c:
        assert (
            c.scalar(
                sa.text(
                    "SELECT kind FROM board_game_agent.community_notifications WHERE comment_id=:id"
                ),
                {"id": cid},
            )
            == "mention"
        )

    rename(client, bob, "   雪@山\n  " + "😀" * 46)
    (updated,) = players(client, alice, q="雪＠山")
    assert updated == {"nickname": "雪＠山 " + "😀" * 36, "author_id": aid}
    assert players(client, alice, q=player["nickname"]) == []
    _, stale = publish(client, alice, game, body, mentions=[mention])
    assert stale.status_code == 422 and stale.json()["detail"] == "comment_mention_invalid"
    page = client.get(f"{BASE}/community/comments/{game}/locate/{cid}", headers=auth(bob)).json()
    assert page["root"]["mentions"] == [mention]
    deleted = upload(client, bob, "preferences", None, record_id="profile")
    assert deleted.status_code == 200, deleted.text
    assert players(client, alice, q=player["nickname"]) == [player]

    def legacy(name):
        r = client.post(DIRECTORY + "/me", headers=auth(bob), json={"nickname": name})
        assert r.status_code == 200, r.text
        return r.json()["nickname"]

    assert legacy("") is None
    rename(client, bob, "退出后改名")
    assert not players(client, alice, q="退出后改名")
    assert legacy("恢复名录") == "恢复名录"
    assert players(client, alice, q="恢复名录") == [{"nickname": "恢复名录", "author_id": aid}]


def test_directory_orders_thread_then_same_game_then_others(accounts):
    client, dsm, _, _ = accounts
    viewer = login(client)
    tag = uuid4().hex[:10]
    game = "order-" + tag
    for suffix in ["C", "B", "A"]:
        dsm.seed += 10
        user = login(client)
        rename(client, user, tag + suffix)
        if suffix == "C":
            root, response = publish(client, user, game, "target")
            assert response.status_code == 200
        elif suffix == "B":
            _, response = publish(client, user, game, "other top-level comment")
            assert response.status_code == 200
    items = players(client, viewer, game=game, root=root, q=tag)
    assert [p["nickname"] for p in items] == [tag + s for s in "CBA"]


def test_migration_backfills_only_board_spaces_and_cleans_departures(accounts, db):
    client, _, _, _ = accounts
    board = login(client)
    other = login(client, "bob", app="zheri")
    rename(client, board, "小雪")
    migration = importlib.import_module("migrations.versions.0035_board_player_directory")
    # Recreate pre-migration state within a transaction that is always rolled back.
    with db.migrator.connect() as connection:
        connection.exec_driver_sql("""
            DROP TRIGGER board_directory_space ON core.personal_spaces;
            DROP TRIGGER board_directory_profile ON board_game_agent.preferences;
            DROP TRIGGER board_directory_account ON core.users;
            DROP FUNCTION board_game_agent.refresh_player();
            DROP FUNCTION board_game_agent.directory_name(text,text);
        """)
        connection.execute(
            sa.text("DELETE FROM board_game_agent.players WHERE user_id=:id"),
            {"id": board["user_id"]},
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()

        def name(user):
            return connection.scalar(
                sa.text("SELECT nickname FROM board_game_agent.players WHERE user_id=:id"),
                {"id": user["user_id"]},
            )

        assert name(board) == "小雪"
        assert name(other) is None
        connection.execute(
            sa.text(
                "DELETE FROM core.personal_spaces WHERE user_id=:id AND app_id='board_game_agent'"
            ),
            {"id": board["user_id"]},
        )
        assert name(board) is None
