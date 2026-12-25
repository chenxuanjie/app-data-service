"""Typed assistant history over existing application-scoped PowerSync uploads."""

from datetime import UTC, datetime
from typing import Literal

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.dialects.postgresql import JSONB, insert

from app_data_service.applications import application_id
from app_data_service.dependencies import Actor
from app_data_service.models import Base, Dataset
from app_data_service.mutation_receipts import apply_once
from app_data_service.store import user_transaction


def personal(metadata, schema, name, *columns):
    return sa.Table(
        name,
        metadata,
        sa.Column("dataset_id", sa.Text, sa.ForeignKey("core.datasets.id"), primary_key=True),
        sa.Column("id", sa.Text, primary_key=True),
        *columns,
        sa.Column("row_version", sa.BigInteger, nullable=False, server_default="1"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        schema=schema,
    )


def create_tables(schema, metadata):
    conversations = personal(
        metadata,
        schema,
        "assistant_conversations",
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("modified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", JSONB, nullable=False),
    )
    messages = personal(
        metadata,
        schema,
        "assistant_messages",
        sa.Column("conversation_id", sa.Text, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("body", JSONB, nullable=False),
    )
    receipts = sa.Table(
        "assistant_mutation_receipts",
        metadata,
        sa.Column("user_id", sa.Text, sa.ForeignKey("core.users.id"), primary_key=True),
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("payload_hash", sa.Text, nullable=False),
        sa.Column("result", JSONB, nullable=False),
        schema=schema,
    )

    return conversations, messages, receipts


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00]+$")


class Conversation(Record):
    title: str = Field(max_length=200)
    created_at: AwareDatetime
    modified_at: AwareDatetime
    state: dict


class Message(Record):
    conversation_id: str = Field(min_length=1, max_length=100)
    position: int = Field(ge=0)
    body: dict

    @model_validator(mode="after")
    def message_identity(self):
        message = self.body.get("message", {})
        if (
            message.get("role") not in ("user", "assistant")
            or not isinstance(message.get("id"), str)
            or self.id != self.conversation_id + "|" + message["id"]
            or not isinstance(message.get("content"), str)
        ):
            raise ValueError("Invalid assistant message")
        return self


RECORDS = {"assistant_conversations": Conversation, "assistant_messages": Message}


class Mutation(Record):
    entity: Literal["assistant_conversations", "assistant_messages"]
    record_id: str = Field(min_length=1, max_length=200)
    record: dict | None

    @model_validator(mode="after")
    def bounded_payload(self):
        def validate(value, depth=0):
            if depth > 24 or isinstance(value, str) and "\x00" in value:
                raise ValueError("Invalid assistant payload")
            if isinstance(value, dict):
                for key, item in value.items():
                    validate(key, depth + 1)
                    validate(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    validate(item, depth + 1)

        validate(self.record)
        if len(self.model_dump_json().encode()) > 480 * 1024:
            raise ValueError("Assistant record exceeds upload budget")
        return self


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str = Field(min_length=1, max_length=200)
    mutations: list[Mutation] = Field(min_length=1, max_length=100)


class AssistantHistory:
    """An app opts into typed assistant history without copying the upload engine."""

    def __init__(self, app_id, *, stream_prefix=None, metadata=None):
        self.app_id = application_id(app_id)
        self.stream_prefix = application_id(stream_prefix or app_id)
        self.conversations, self.messages, self.receipts = create_tables(
            self.app_id, metadata if metadata is not None else Base.metadata
        )
        self.tables = {table.name: table for table in (self.conversations, self.messages)}

    @property
    def replication_tables(self):
        return tuple(f"{self.app_id}.{name}" for name in self.tables)

    @property
    def sync_streams(self):
        app = self.app_id
        return {
            f"{self.stream_prefix}_{name}": {
                "auto_subscribe": True,
                "query": f"SELECT {name}.* FROM {app}.{name} "
                "WHERE auth.parameter('sync_scope') IS NULL AND deleted_at IS NULL "
                "AND dataset_id IN (SELECT id FROM core.datasets "
                f"WHERE app_id=auth.parameter('app_id') AND app_id='{app}' "
                "AND id IN (SELECT dataset_id FROM core.dataset_members "
                "WHERE user_id=auth.user_id()))",
            }
            for name in self.tables
        }

    def upload(self, connection, actor, body):
        return upload(connection, actor, body, self)

    def install(self, router, runtime):
        @router.post(f"/v1/apps/{self.app_id}/sync/upload")
        def upload_history(body: Upload, actor: Actor):
            try:
                with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
                    return self.upload(c, actor.user_id, body)
            except ValidationError:
                raise HTTPException(422, "assistant_payload_invalid") from None


def upload(connection, actor, body, history):
    conversations, messages, receipts = history.conversations, history.messages, history.receipts
    if not connection.scalar(
        sa.select(Dataset.id).where(Dataset.id == body.dataset_id, Dataset.app_id == history.app_id)
    ):
        raise HTTPException(404, "dataset_unavailable")
    results = []
    for mutation in body.mutations:

        def apply(mutation=mutation):
            table = history.tables[mutation.entity]
            predicate = (table.c.dataset_id == body.dataset_id, table.c.id == mutation.record_id)
            old = (
                connection.execute(sa.select(table).where(*predicate).with_for_update())
                .mappings()
                .one_or_none()
            )
            now = datetime.now(UTC)
            version = old["row_version"] if old else 0
            # A deleted thread cannot be resurrected by an older offline upload.
            if mutation.record is None:
                if old:
                    version += 1
                    connection.execute(
                        table.update()
                        .where(*predicate)
                        .values(deleted_at=now, updated_at=now, row_version=version)
                    )
                    if table is conversations:
                        connection.execute(
                            messages.update()
                            .where(
                                messages.c.dataset_id == body.dataset_id,
                                messages.c.conversation_id == mutation.record_id,
                            )
                            .values(
                                deleted_at=now,
                                updated_at=now,
                                row_version=messages.c.row_version + 1,
                            )
                        )
            elif not old or old["deleted_at"] is None:
                record = RECORDS[mutation.entity].model_validate(mutation.record)
                if record.id != mutation.record_id:
                    raise HTTPException(422, "record_identity_mismatch")
                parent_deleted = False
                if isinstance(record, Message):
                    parent = connection.execute(
                        sa.select(conversations.c.deleted_at).where(
                            conversations.c.dataset_id == body.dataset_id,
                            conversations.c.id == record.conversation_id,
                        )
                    ).one_or_none()
                    if parent is None:
                        raise HTTPException(409, "conversation_unavailable")
                    parent_deleted = parent.deleted_at is not None
                version += 1
                values = {
                    **record.model_dump(),
                    "dataset_id": body.dataset_id,
                    "row_version": version,
                    "updated_at": now,
                    "deleted_at": now if parent_deleted else None,
                }
                statement = insert(table).values(**values)
                connection.execute(
                    statement.on_conflict_do_update(
                        index_elements=[table.c.dataset_id, table.c.id], set_=values
                    )
                )
            return {"id": mutation.id, "status": "applied", "version": version}

        results.append(
            apply_once(
                connection,
                receipts,
                actor,
                mutation.id,
                {"dataset_id": body.dataset_id, **mutation.model_dump()},
                apply,
                lock_key=714,
                compact=False,
            )
        )
    return {"results": results}
