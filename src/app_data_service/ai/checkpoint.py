"""Shared PostgreSQL checkpoint registry with independent application leases.

The legacy board namespace keeps its keys and lock unchanged. New application
namespaces cannot collide with legacy IDs (whose protocol forbids colons).
"""

from contextlib import AsyncExitStack, asynccontextmanager

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg import AsyncConnection, Connection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app_data_service.applications import application_id

CONNECTION = {
    "autocommit": True,
    "prepare_threshold": 0,
    "row_factory": dict_row,
    "connect_timeout": 5,
    "options": "-c search_path=public -c statement_timeout=10000 -c lock_timeout=2000",
}
SERVICE_LOCK = 1834910327
SETUP_LOCK = 1834910328
TABLES = ("agent_threads", "checkpoints", "checkpoint_blobs", "checkpoint_writes")


def setup_checkpoint_database(dsn, role):
    with Connection.connect(dsn, **CONNECTION) as connection:
        if not connection.execute(
            "SELECT pg_try_advisory_lock(%s) AS locked", (SETUP_LOCK,)
        ).fetchone()["locked"]:
            raise ValueError("agent_checkpoint_database_busy")
        row = connection.execute(
            "SELECT pg_try_advisory_lock(%s) AS locked", (SERVICE_LOCK,)
        ).fetchone()
        if not row["locked"]:
            raise ValueError("agent_checkpoint_database_busy")
        if connection.execute("SELECT to_regclass('core.apps') IS NOT NULL AS business").fetchone()[
            "business"
        ]:
            raise ValueError("agent_checkpoint_requires_dedicated_database")
        PostgresSaver(connection).setup()
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_threads (
                thread_id text PRIMARY KEY,
                state jsonb NOT NULL
            )
            """
        )
        connection.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
                sql.SQL(", ").join(map(sql.Identifier, TABLES)), sql.Identifier(role)
            )
        )


class PostgresThreads:
    def __init__(self, dsn, saver, lease, namespace=None):
        self.dsn = dsn
        self.saver = saver
        self.lease = lease
        self.connection = None
        self.namespace = application_id(namespace) if namespace is not None else None
        self.prefix = f"ai:{self.namespace}:" if self.namespace is not None else ""

    def key(self, identifier):
        return self.prefix + identifier

    async def reconnect(self):
        if self.connection and not self.connection.closed:
            return
        await self.lease.aclose()
        async with AsyncExitStack() as lease:
            connection = await lease.enter_async_context(
                await AsyncConnection.connect(self.dsn, **CONNECTION)
            )
            setup_lease = await (
                await connection.execute(
                    "SELECT pg_try_advisory_lock_shared(%s) AS locked", (SETUP_LOCK,)
                )
            ).fetchone()
            if not setup_lease["locked"]:
                raise ValueError("agent_checkpoint_database_busy")
            cursor = (
                await connection.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s,%s)) AS locked",
                    (self.namespace, SERVICE_LOCK),
                )
                if self.namespace is not None
                else await connection.execute(
                    "SELECT pg_try_advisory_lock(%s) AS locked", (SERVICE_LOCK,)
                )
            )
            row = await cursor.fetchone()
            if not row["locked"]:
                raise ValueError("agent_checkpoint_database_busy")
            if (
                await (
                    await connection.execute(
                        "SELECT to_regclass('core.apps') IS NOT NULL AS business"
                    )
                ).fetchone()
            )["business"]:
                raise ValueError("agent_checkpoint_requires_dedicated_database")
            self.connection = connection
            await self.lease.enter_async_context(lease.pop_all())

    @classmethod
    @asynccontextmanager
    async def open(cls, dsn, *, namespace=None):
        async with (
            AsyncExitStack() as lease,
            AsyncConnectionPool(
                dsn, kwargs=CONNECTION, min_size=1, max_size=4, timeout=5, open=False
            ) as pool,
        ):
            storage = cls(
                dsn,
                AsyncPostgresSaver(pool, serde=JsonPlusSerializer(allowed_msgpack_modules=None)),
                lease,
                namespace,
            )
            await storage.reconnect()
            await pool.wait(timeout=5)
            yield storage

    async def load(self):
        rows = await (
            await self.connection.execute(
                "SELECT thread_id,state FROM agent_threads WHERE starts_with(thread_id,%s)"
                if self.prefix
                else "SELECT thread_id,state FROM agent_threads "
                "WHERE NOT starts_with(thread_id,%s)",
                (self.prefix or "ai:",),
            )
        ).fetchall()
        return {row["thread_id"][len(self.prefix) :]: row["state"] for row in rows}

    async def save(self, thread_id, state):
        await self.connection.execute(
            """
            INSERT INTO agent_threads (thread_id, state) VALUES (%s, %s)
            ON CONFLICT (thread_id) DO UPDATE SET state = EXCLUDED.state
            """,
            (self.key(thread_id), Jsonb(state)),
        )

    async def delete(self, thread_id):
        await self.connection.execute(
            "DELETE FROM agent_threads WHERE thread_id = %s", (self.key(thread_id),)
        )
