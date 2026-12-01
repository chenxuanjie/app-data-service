"""One-time board-game TV authorization and revocable delegated sessions."""

from alembic import op

revision = "0019_tv_device_login"
down_revision = "0018_release_batches"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      ALTER TABLE core.app_sessions ADD COLUMN parent_session_id UUID
        REFERENCES core.app_sessions(id) ON DELETE CASCADE;
      ALTER TABLE core.app_sessions ADD COLUMN device_kind TEXT;
      ALTER TABLE core.app_sessions ADD CONSTRAINT tv_session_kind CHECK (
        (device_kind IS NULL AND parent_session_id IS NULL) OR
        (device_kind IS NOT NULL AND device_kind IN ('android', 'web')
         AND parent_session_id IS NOT NULL AND app_id = 'board_game_agent')
      );
      CREATE TABLE board_game_agent.tv_pairings (
        code_hash TEXT PRIMARY KEY,
        device_hash TEXT UNIQUE NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('android', 'web')),
        browser_hash TEXT,
        expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '3 minutes',
        approver TEXT,
        parent_session_id UUID,
        consumed_at TIMESTAMPTZ,
        issued_session_id UUID,
        CHECK ((kind = 'web') = (browser_hash IS NOT NULL)),
        CHECK ((approver IS NULL) = (parent_session_id IS NULL))
      );
      CREATE INDEX ix_tv_pairings_expiry ON board_game_agent.tv_pairings(expires_at);
      ALTER TABLE board_game_agent.tv_pairings ENABLE ROW LEVEL SECURITY;
      CREATE POLICY tv_pairing_key ON board_game_agent.tv_pairings TO app_runtime
        USING (current_setting('app.app_id', true) = 'board_game_agent' AND (
          device_hash = current_setting('app.tv_device', true)
          OR code_hash = current_setting('app.tv_code', true)
        ))
        WITH CHECK (current_setting('app.app_id', true) = 'board_game_agent' AND (
          device_hash = current_setting('app.tv_device', true)
          OR code_hash = current_setting('app.tv_code', true)
        ));
      GRANT SELECT, INSERT, UPDATE ON board_game_agent.tv_pairings TO app_runtime;
      CREATE FUNCTION board_game_agent.prune_tv_pairings()
      RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DELETE FROM board_game_agent.tv_pairings WHERE code_hash IN (
          SELECT code_hash FROM board_game_agent.tv_pairings WHERE expires_at <= now()
          ORDER BY expires_at LIMIT 50 FOR UPDATE SKIP LOCKED
        )
      $$;
      REVOKE ALL ON FUNCTION board_game_agent.prune_tv_pairings() FROM PUBLIC;
      GRANT EXECUTE ON FUNCTION board_game_agent.prune_tv_pairings() TO app_runtime;
    """)


def downgrade():
    op.execute("""
      DROP FUNCTION board_game_agent.prune_tv_pairings();
      DROP TABLE board_game_agent.tv_pairings;
      DELETE FROM core.app_sessions WHERE device_kind IS NOT NULL;
      ALTER TABLE core.app_sessions DROP CONSTRAINT tv_session_kind,
        DROP COLUMN device_kind, DROP COLUMN parent_session_id;
    """)
