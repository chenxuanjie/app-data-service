"""Add per-account default AI preference columns to board_game_agent.preferences."""

import sqlalchemy as sa
from alembic import op

revision = "0027_board_ai_model_preferences"
down_revision = "0026_board_rule_rag"
branch_labels = depends_on = None

SCHEMA = "board_game_agent"
TABLE = "preferences"


def upgrade():
    op.add_column(
        TABLE,
        sa.Column("account_ai_model", sa.Text, nullable=False, server_default=""),
        schema=SCHEMA,
    )
    op.add_column(
        TABLE,
        sa.Column("account_ai_reasoning_effort", sa.Text, nullable=False, server_default="low"),
        schema=SCHEMA,
    )
    op.add_column(
        TABLE,
        sa.Column("account_ai_response_speed", sa.Text, nullable=False, server_default="standard"),
        schema=SCHEMA,
    )


def downgrade():
    op.drop_column(TABLE, "account_ai_response_speed", schema=SCHEMA)
    op.drop_column(TABLE, "account_ai_reasoning_effort", schema=SCHEMA)
    op.drop_column(TABLE, "account_ai_model", schema=SCHEMA)
