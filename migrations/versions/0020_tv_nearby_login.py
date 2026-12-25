"""Allow opted-in TV receivers to be discovered and approved without a code."""

from alembic import op

revision = "0020_tv_nearby_login"
down_revision = "0019_tv_device_login"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      ALTER TABLE board_game_agent.tv_pairings
        ADD COLUMN discovery_id UUID UNIQUE,
        ADD COLUMN network_hash TEXT,
        ADD COLUMN request_id UUID,
        ADD COLUMN request_name TEXT,
        ADD CONSTRAINT tv_discovery_scope CHECK (
          (discovery_id IS NULL) = (network_hash IS NULL)
          AND (request_id IS NULL) = (request_name IS NULL)
          AND (request_id IS NULL OR (discovery_id IS NOT NULL AND approver IS NOT NULL))
        );
      CREATE INDEX ix_tv_pairings_nearby ON board_game_agent.tv_pairings(network_hash, expires_at)
        WHERE network_hash IS NOT NULL;
      CREATE POLICY tv_pairing_network_read ON board_game_agent.tv_pairings
        FOR SELECT TO app_runtime
        USING (current_setting('app.app_id', true) = 'board_game_agent'
          AND network_hash = current_setting('app.tv_network', true)
          AND expires_at > now() AND consumed_at IS NULL
          AND (approver IS NULL OR (request_id IS NOT NULL
            AND discovery_id::text = current_setting('app.tv_discovery', true))));
      CREATE POLICY tv_pairing_network_request ON board_game_agent.tv_pairings
        FOR UPDATE TO app_runtime
        USING (current_setting('app.app_id', true) = 'board_game_agent'
          AND network_hash = current_setting('app.tv_network', true)
          AND discovery_id::text = current_setting('app.tv_discovery', true)
          AND expires_at > now() AND consumed_at IS NULL AND approver IS NULL)
        WITH CHECK (current_setting('app.app_id', true) = 'board_game_agent'
          AND network_hash = current_setting('app.tv_network', true)
          AND discovery_id::text = current_setting('app.tv_discovery', true)
          AND request_id IS NOT NULL AND approver IS NOT NULL);
    """)


def downgrade():
    op.execute("""
      DROP POLICY tv_pairing_network_request ON board_game_agent.tv_pairings;
      DROP POLICY tv_pairing_network_read ON board_game_agent.tv_pairings;
      DROP INDEX board_game_agent.ix_tv_pairings_nearby;
      UPDATE board_game_agent.tv_pairings SET consumed_at=COALESCE(consumed_at, now())
        WHERE request_id IS NOT NULL;
      ALTER TABLE board_game_agent.tv_pairings
        DROP CONSTRAINT tv_discovery_scope,
        DROP COLUMN discovery_id,
        DROP COLUMN network_hash,
        DROP COLUMN request_id,
        DROP COLUMN request_name;
    """)
