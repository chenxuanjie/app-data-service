"""A new app uses the shared migration and uploader without copying XY-CAR code."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from test_sessions import authenticated as authenticated
from test_xy_car_station_data import sign_in

from app_data_service.ai.history import AssistantHistory, Upload
from app_data_service.ai.history_migration import create_history_tables
from app_data_service.models import App, Dataset, DatasetMember
from app_data_service.store import user_transaction


def test_new_app_history_registration_migration_upload_and_isolation(authenticated, db, request):
    client, *_ = authenticated
    owner, headers = sign_in(client, "alice")
    other, _ = sign_in(client, "bob")
    app_id = "assistant_notes"
    # A private metadata keeps the test application out of the installed registry.
    history = AssistantHistory(app_id, metadata=sa.MetaData())

    def cleanup():
        # db is the fixture's isolated app_data_test_* database, never the NAS.
        with db.migrator.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA IF EXISTS assistant_notes CASCADE")
            connection.exec_driver_sql(
                "DELETE FROM core.dataset_members WHERE dataset_id='notes-owner'"
            )
            connection.exec_driver_sql("DELETE FROM core.datasets WHERE id='notes-owner'")
            connection.exec_driver_sql("DELETE FROM core.apps WHERE id='assistant_notes'")

    request.addfinalizer(cleanup)
    with db.migrator.begin() as connection:
        create_history_tables(connection.exec_driver_sql, app_id)
        connection.execute(
            App.__table__.insert().values(
                id=app_id, name="Notes", schema_name=app_id, personal_data=True
            )
        )
        connection.execute(
            Dataset.__table__.insert().values(
                id="notes-owner", app_id=app_id, owner_id=owner, name="Notes", kind="personal"
            )
        )
        connection.execute(
            DatasetMember.__table__.insert().values(dataset_id="notes-owner", user_id=owner)
        )
    stamp = "2026-12-03T00:00:00Z"
    payload = Upload.model_validate(
        {
            "dataset_id": "notes-owner",
            "mutations": [
                {
                    "id": str(uuid4()),
                    "entity": "assistant_conversations",
                    "record_id": "thread",
                    "record": {
                        "id": "thread",
                        "title": "Notes",
                        "created_at": stamp,
                        "modified_at": stamp,
                        "state": {},
                    },
                }
            ],
        }
    )
    with user_transaction(db.runtime, owner, app_id=app_id) as c:
        first = history.upload(c, owner, payload)
        assert history.upload(c, owner, payload) == first
        assert c.scalar(sa.select(history.conversations.c.title)) == "Notes"
    with user_transaction(db.runtime, other, app_id=app_id) as c:
        assert c.execute(sa.select(history.conversations)).all() == []
        with pytest.raises(HTTPException) as error:
            history.upload(c, other, payload)
        assert error.value.status_code == 404
    with user_transaction(db.runtime, owner, app_id="xy_car_app") as c:
        assert c.execute(sa.select(history.conversations)).all() == []
    assert all(
        "app_id='assistant_notes'" in value["query"] for value in history.sync_streams.values()
    )
    assert history.replication_tables == (
        "assistant_notes.assistant_conversations",
        "assistant_notes.assistant_messages",
    )
    # The installed XY-CAR API continues to use its own dataset and tables.
    assert client.get("/v1/apps/xy_car_app/datasets", headers=headers).status_code == 200
