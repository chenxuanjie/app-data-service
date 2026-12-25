"""Enable XY-CAR assistant personal data on the existing sync service."""

from alembic import op

revision = "0023_xy_car_assistant_sync"
down_revision = "0022_merge_tv_xy_car"
branch_labels = depends_on = None


def enable_existing_accounts(connection):
    connection.exec_driver_sql("UPDATE core.apps SET personal_data=true WHERE id='xy_car_app'")
    connection.exec_driver_sql("""
      INSERT INTO core.datasets(id,app_id,owner_id,name,kind)
        SELECT DISTINCT 'personal-xy_car_app-'||s.user_id,'xy_car_app',s.user_id,
          '个人数据','personal'
        FROM core.app_sessions s
        WHERE s.app_id='xy_car_app' AND NOT EXISTS(
          SELECT 1 FROM core.personal_spaces p
          WHERE p.app_id='xy_car_app' AND p.user_id=s.user_id)
        ON CONFLICT(id) DO NOTHING;
      INSERT INTO core.personal_spaces(app_id,user_id,dataset_id)
        SELECT DISTINCT 'xy_car_app',s.user_id,'personal-xy_car_app-'||s.user_id
        FROM core.app_sessions s WHERE s.app_id='xy_car_app'
        ON CONFLICT(app_id,user_id) DO NOTHING;
      INSERT INTO core.dataset_members(dataset_id,user_id)
        SELECT dataset_id,user_id FROM core.personal_spaces WHERE app_id='xy_car_app'
        ON CONFLICT DO NOTHING;
    """)


def upgrade():
    enable_existing_accounts(op.get_bind())
    op.execute("GRANT USAGE ON SCHEMA xy_car_app TO app_replication")
    for table, fields in (
        (
            "assistant_conversations",
            "title TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL, modified_at "
            "TIMESTAMPTZ NOT NULL, state JSONB NOT NULL",
        ),
        (
            "assistant_messages",
            "conversation_id TEXT NOT NULL, position INTEGER NOT NULL "
            "CHECK(position>=0), body JSONB NOT NULL",
        ),
    ):
        name = "xy_car_app." + table
        op.execute(
            f"CREATE TABLE {name}(dataset_id TEXT NOT NULL REFERENCES "
            f"core.datasets(id), id TEXT NOT NULL, {fields}, row_version BIGINT "
            f"NOT NULL DEFAULT 1, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            f"deleted_at TIMESTAMPTZ, PRIMARY KEY(dataset_id,id))"
        )
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        predicate = (
            "core.current_app_id()='xy_car_app' AND core.app_enabled() "
            "AND core.can_access_dataset(dataset_id)"
        )
        op.execute(
            f"CREATE POLICY assistant_private ON {name} TO app_runtime "
            f"USING({predicate}) WITH CHECK({predicate})"
        )
        op.execute(f"GRANT SELECT,INSERT,UPDATE ON {name} TO app_runtime")
        op.execute(f"GRANT SELECT ON {name} TO app_replication")
        op.execute(f"ALTER TABLE {name} REPLICA IDENTITY FULL")
        op.execute(f"ALTER PUBLICATION powersync ADD TABLE {name}")
    op.execute(
        "ALTER TABLE xy_car_app.assistant_messages ADD FOREIGN "
        "KEY(dataset_id,conversation_id) REFERENCES "
        "xy_car_app.assistant_conversations(dataset_id,id)"
    )
    op.execute(
        "CREATE INDEX xy_assistant_message_conversation ON "
        "xy_car_app.assistant_messages(dataset_id,conversation_id,position)"
    )
    op.execute(
        "CREATE TABLE xy_car_app.assistant_mutation_receipts(user_id TEXT NOT "
        "NULL REFERENCES core.users(id), id TEXT NOT NULL, payload_hash TEXT "
        "NOT NULL, result JSONB NOT NULL, PRIMARY KEY(user_id,id))"
    )
    op.execute("ALTER TABLE xy_car_app.assistant_mutation_receipts ENABLE ROW LEVEL SECURITY")
    predicate = (
        "core.current_app_id()='xy_car_app' AND core.app_enabled() AND user_id=core.actor_id()"
    )
    op.execute(
        f"CREATE POLICY assistant_actor ON "
        f"xy_car_app.assistant_mutation_receipts TO app_runtime "
        f"USING({predicate}) WITH CHECK({predicate})"
    )
    op.execute("GRANT SELECT,INSERT ON xy_car_app.assistant_mutation_receipts TO app_runtime")


def downgrade():
    raise RuntimeError("Assistant history must be exported before a reviewed destructive downgrade")
