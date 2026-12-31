"""Provision the required namespace without creating media or subtitle tables."""

from alembic import op

revision = "0036_maku"
down_revision = "0035_board_player_directory"
branch_labels = depends_on = None


def upgrade():
    op.execute("CREATE SCHEMA maku")
    op.execute("REVOKE ALL ON SCHEMA maku FROM PUBLIC")
    op.execute("GRANT USAGE ON SCHEMA maku TO app_runtime")


def downgrade():
    if op.get_bind().exec_driver_sql("SELECT 1 FROM core.apps WHERE id = 'maku'").scalar():
        raise RuntimeError("Remove Maku registration through a reviewed migration first")
    op.execute("DROP SCHEMA maku")
