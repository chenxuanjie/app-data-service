"""Migration-only assistant schema installer. Never invoked from HTTP/startup."""

from app_data_service.applications import application_id


def create_history_tables(execute, app_id):
    """Call once in a new app's reviewed Alembic migration: execute=op.execute.

    Existing applied migrations stay immutable. Each app retains its own schema,
    RLS boundary, publication rows and independently versioned upgrade history.
    """
    schema = application_id(app_id)
    execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
    execute(f"GRANT USAGE ON SCHEMA {schema} TO app_runtime,app_replication")
    predicate = (
        f"core.current_app_id()='{schema}' AND core.app_enabled() "
        "AND core.can_access_dataset(dataset_id)"
    )
    for table, fields in (
        (
            "assistant_conversations",
            "title TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL,"
            "modified_at TIMESTAMPTZ NOT NULL,state JSONB NOT NULL",
        ),
        (
            "assistant_messages",
            "conversation_id TEXT NOT NULL,position INTEGER NOT NULL "
            "CHECK(position>=0),body JSONB NOT NULL",
        ),
    ):
        name = f"{schema}.{table}"
        execute(
            f"CREATE TABLE {name}(dataset_id TEXT NOT NULL REFERENCES core.datasets(id),"
            f"id TEXT NOT NULL,{fields},row_version BIGINT NOT NULL DEFAULT 1,"
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),deleted_at TIMESTAMPTZ,"
            "PRIMARY KEY(dataset_id,id))"
        )
        execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        execute(
            f"CREATE POLICY assistant_private ON {name} TO app_runtime "
            f"USING({predicate}) WITH CHECK({predicate})"
        )
        execute(f"GRANT SELECT,INSERT,UPDATE ON {name} TO app_runtime")
        execute(f"GRANT SELECT ON {name} TO app_replication")
        execute(f"ALTER TABLE {name} REPLICA IDENTITY FULL")
        execute(f"ALTER PUBLICATION powersync ADD TABLE {name}")
    execute(
        f"ALTER TABLE {schema}.assistant_messages ADD FOREIGN KEY(dataset_id,conversation_id) "
        f"REFERENCES {schema}.assistant_conversations(dataset_id,id)"
    )
    execute(
        f"CREATE INDEX assistant_message_conversation ON {schema}.assistant_messages"
        "(dataset_id,conversation_id,position)"
    )
    table = f"{schema}.assistant_mutation_receipts"
    execute(
        f"CREATE TABLE {table}(user_id TEXT NOT NULL REFERENCES core.users(id),id TEXT NOT NULL,"
        "payload_hash TEXT NOT NULL,result JSONB NOT NULL,PRIMARY KEY(user_id,id))"
    )
    execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    predicate = (
        f"core.current_app_id()='{schema}' AND core.app_enabled() AND user_id=core.actor_id()"
    )
    execute(
        f"CREATE POLICY assistant_actor ON {table} TO app_runtime "
        f"USING({predicate}) WITH CHECK({predicate})"
    )
    execute(f"GRANT SELECT,INSERT ON {table} TO app_runtime")
