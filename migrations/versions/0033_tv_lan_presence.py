"""Record a native TV's LAN endpoint alongside account-scoped presence."""

from alembic import op

revision = "0033_tv_lan_presence"
down_revision = "0032_comment_interactions"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      ALTER TABLE board_game_agent.tv_online
        DROP CONSTRAINT tv_online_kind_check,
        ADD CONSTRAINT tv_online_kind_check CHECK (kind IN ('android', 'web', 'windows')),
        ADD COLUMN lan_host TEXT,
        ADD COLUMN lan_port INTEGER CHECK (lan_port BETWEEN 1 AND 65535),
        ADD COLUMN display_name TEXT,
        ADD CONSTRAINT tv_online_lan_endpoint CHECK ((lan_host IS NULL) = (lan_port IS NULL));
    """)


def downgrade():
    op.execute("""
      DELETE FROM board_game_agent.tv_online WHERE kind = 'windows';
      ALTER TABLE board_game_agent.tv_online
        DROP CONSTRAINT tv_online_kind_check,
        ADD CONSTRAINT tv_online_kind_check CHECK (kind IN ('android', 'web')),
        DROP CONSTRAINT tv_online_lan_endpoint,
        DROP COLUMN lan_host,
        DROP COLUMN lan_port,
        DROP COLUMN display_name;
    """)
