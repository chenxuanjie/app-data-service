"""Expiring phone remote controls within a single TV connection."""

from alembic import op

revision = "0024_tv_remote"
down_revision = "0023_tv_online"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      ALTER TABLE board_game_agent.tv_online
        ADD COLUMN supports_remote BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN remote_id UUID,
        ADD COLUMN remote_until TIMESTAMPTZ,
        ADD COLUMN commands JSONB NOT NULL DEFAULT '[]'::jsonb;
    """)


def downgrade():
    op.execute("""
      ALTER TABLE board_game_agent.tv_online
        DROP COLUMN commands, DROP COLUMN remote_until, DROP COLUMN remote_id,
        DROP COLUMN supports_remote;
    """)
