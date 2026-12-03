import importlib
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from test_sessions import authenticated as authenticated
from test_xy_car_station_data import sign_in

from app_data_service.modules.xy_car_app.assistant_sync import conversations, messages
from app_data_service.store import user_transaction

STAMP = "2026-12-03T00:00:00Z"


def test_existing_xy_sessions_receive_a_personal_space_without_relogin(authenticated, db):
    client, *_ = authenticated
    with db.migrator.begin() as connection:
        connection.exec_driver_sql("UPDATE core.apps SET personal_data=false WHERE id='xy_car_app'")
    _, owner = sign_in(client, "alice")
    route = "/v1/apps/xy_car_app/datasets"
    assert client.get(route, headers=owner).json()["datasets"] == []
    migration = importlib.import_module("migrations.versions.0023_xy_car_assistant_sync")
    with db.migrator.begin() as connection:
        migration.enable_existing_accounts(connection)
        migration.enable_existing_accounts(connection)
    rows = client.get(route, headers=owner).json()["datasets"]
    assert len(rows) == 1 and rows[0]["id"].startswith("personal-xy_car_app-")


def test_assistant_sync_idempotency_account_isolation_and_deletion(authenticated, db):
    client, *_ = authenticated
    user, owner = sign_in(client, "alice")
    other_user, other = sign_in(client, "bob")
    _, board = sign_in(client, "alice", "board_game_agent")
    datasets = "/v1/apps/xy_car_app/datasets"
    dataset = client.get(datasets, headers=owner).json()["datasets"][0]["id"]
    route = "/v1/apps/xy_car_app/sync/upload"

    def upload(entity, record_id, record, headers=owner, identifier=None):
        return client.post(
            route,
            headers=headers,
            json={
                "dataset_id": dataset,
                "mutations": [
                    {
                        "id": identifier or str(uuid4()),
                        "entity": entity,
                        "record_id": record_id,
                        "record": record,
                    }
                ],
            },
        )

    thread = {
        "id": "test-thread",
        "title": "Question",
        "created_at": STAMP,
        "modified_at": STAMP,
        "state": {"version": 1},
    }
    mutation = str(uuid4())
    first = upload("assistant_conversations", thread["id"], thread, identifier=mutation)
    assert first.status_code == 200, first.text
    assert (
        upload("assistant_conversations", thread["id"], thread, identifier=mutation).json()
        == first.json()
    )
    assert (
        upload(
            "assistant_conversations",
            thread["id"],
            {**thread, "title": "Changed"},
            identifier=mutation,
        ).status_code
        == 409
    )
    assert upload("assistant_conversations", thread["id"], thread, headers=other).status_code == 404
    assert upload("assistant_conversations", thread["id"], thread, headers=board).status_code == 401
    message = {
        "id": "test-thread|question",
        "conversation_id": "test-thread",
        "position": 0,
        "body": {"message": {"id": "question", "role": "user", "content": "Question", "at": STAMP}},
    }
    assert upload("assistant_messages", message["id"], message).status_code == 200
    assert (
        upload(
            "assistant_messages", message["id"], {**message, "conversation_id": "elsewhere"}
        ).status_code
        == 422
    )
    with user_transaction(db.runtime, user, app_id="xy_car_app") as c:
        assert len(c.execute(sa.select(messages)).all()) == 1
    with user_transaction(db.runtime, other_user, app_id="xy_car_app") as c:
        assert c.execute(sa.select(messages)).all() == []
    with pytest.raises(DBAPIError):
        with user_transaction(db.runtime, other_user, app_id="xy_car_app") as c:
            c.execute(conversations.insert().values(dataset_id=dataset, **thread))
    assert upload("assistant_conversations", thread["id"], None).status_code == 200
    # Delayed offline updates cannot resurrect a deleted conversation.
    assert upload("assistant_conversations", thread["id"], thread).status_code == 200
    assert upload("assistant_messages", message["id"], message).status_code == 200
    with user_transaction(db.runtime, user, app_id="xy_car_app") as c:
        assert c.scalar(sa.select(conversations.c.deleted_at)) is not None
        assert c.scalar(sa.select(messages.c.deleted_at)) is not None
