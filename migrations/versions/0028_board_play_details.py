"""Add optional catalog play conditions and component specifications."""

from alembic import op

revision = "0028_board_play_details"
down_revision = "0027_board_ai_model_preferences"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE board_game_agent.library_editions
          ADD COLUMN recommended_players integer[] NOT NULL DEFAULT '{}',
          ADD COLUMN minimum_age smallint
            CHECK (minimum_age > 0),
          ADD COLUMN portability text
            CHECK (portability IN ('portable','moderate','bulky')),
          ADD COLUMN table_space text
            CHECK (table_space IN ('small','medium','large','extra_large')),
          ADD COLUMN card_sizes jsonb NOT NULL DEFAULT '[]'
            CHECK (jsonb_typeof(card_sizes)='array'),
          ADD COLUMN components jsonb NOT NULL DEFAULT '[]'
            CHECK (jsonb_typeof(components)='array'),
          ADD CONSTRAINT library_recommendations_supported
            CHECK (recommended_players <@ supported_players)
    """)


def downgrade():
    op.execute("""
        ALTER TABLE board_game_agent.library_editions
          DROP COLUMN components, DROP COLUMN card_sizes, DROP COLUMN table_space,
          DROP COLUMN portability, DROP COLUMN minimum_age, DROP COLUMN recommended_players
    """)
