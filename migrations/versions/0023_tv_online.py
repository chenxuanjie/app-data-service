"""Account-scoped, expiring presence for signed-in television clients."""

from alembic import op

revision = "0023_tv_online"
down_revision = "0022_merge_tv_xy_car"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      CREATE TABLE board_game_agent.tv_online (
        user_id TEXT NOT NULL REFERENCES core.users(id) ON DELETE CASCADE,
        id UUID NOT NULL,
        tv_session_id UUID NOT NULL REFERENCES core.app_sessions(id) ON DELETE CASCADE,
        phone_session_id UUID REFERENCES core.app_sessions(id) ON DELETE SET NULL,
        kind TEXT NOT NULL CHECK (kind IN ('android', 'web')),
        online_until TIMESTAMPTZ NOT NULL,
        acknowledged BOOLEAN NOT NULL DEFAULT false,
        PRIMARY KEY (user_id, id)
      );
      ALTER TABLE board_game_agent.tv_online ENABLE ROW LEVEL SECURITY;
      CREATE POLICY tv_online_owner ON board_game_agent.tv_online TO app_runtime
        USING (current_setting('app.app_id', true) = 'board_game_agent'
          AND user_id = current_setting('app.user_id', true))
        WITH CHECK (current_setting('app.app_id', true) = 'board_game_agent'
          AND user_id = current_setting('app.user_id', true));
      GRANT SELECT, INSERT, UPDATE, DELETE ON board_game_agent.tv_online TO app_runtime;
    """)


def downgrade():
    op.execute("DROP TABLE board_game_agent.tv_online")
