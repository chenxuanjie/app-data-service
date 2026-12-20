"""Keep expansion presentation separate from base edition metadata."""

from alembic import op

revision = "0029_board_dlc"
down_revision = "0028_board_play_details"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE board_game_agent.library_expansions
          ADD COLUMN display jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(display)='object'),
          ADD COLUMN coverage jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(coverage)='object'),
          ADD COLUMN changes jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(changes)='array')
    """)


def downgrade():
    op.execute("""
        ALTER TABLE board_game_agent.library_expansions
          DROP COLUMN changes, DROP COLUMN coverage, DROP COLUMN display
    """)
