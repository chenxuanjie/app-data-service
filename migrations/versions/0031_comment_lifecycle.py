"""Track withdrawn ratings and reclaim detached comment photos."""

from alembic import op

revision = "0031_comment_lifecycle"
down_revision = "0030_board_comments_v2"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
      ALTER TABLE board_game_agent.comments
        ADD COLUMN rating_withdrawn BOOLEAN NOT NULL DEFAULT false;
      CREATE INDEX board_media_attachment_lookup ON board_game_agent.comment_media (media_id);
      CREATE OR REPLACE FUNCTION board_game_agent.prune_orphan_media(
        cutoff TIMESTAMP WITH TIME ZONE,
        max_rows INTEGER DEFAULT 100
      )
      RETURNS TABLE(storage_key TEXT, thumb_key TEXT)
      LANGUAGE SQL SECURITY DEFINER SET search_path=pg_catalog AS $$
        WITH doomed AS (
          SELECT m.id, m.storage_key, m.thumb_key
          FROM board_game_agent.community_media m
          WHERE core.current_app_id() = 'board_game_agent'
            AND core.app_enabled()
            AND (m.attached_at IS NOT NULL OR m.created_at < cutoff)
            AND NOT EXISTS (
              SELECT 1 FROM board_game_agent.comment_media cm WHERE cm.media_id = m.id
            )
          ORDER BY m.created_at ASC
          LIMIT greatest(1, least(max_rows, 500))
          FOR UPDATE SKIP LOCKED
        ),
        deleted AS (
          DELETE FROM board_game_agent.community_media m
          USING doomed d
          WHERE m.id = d.id
          RETURNING d.storage_key, d.thumb_key
        )
        SELECT DISTINCT
          CASE WHEN EXISTS (
            SELECT 1 FROM board_game_agent.community_media rem
            WHERE rem.storage_key = deleted.storage_key
              AND rem.id NOT IN (SELECT id FROM doomed)
          ) THEN NULL ELSE deleted.storage_key END AS storage_key,
          CASE WHEN EXISTS (
            SELECT 1 FROM board_game_agent.community_media rem
            WHERE rem.thumb_key = deleted.thumb_key
              AND rem.id NOT IN (SELECT id FROM doomed)
          ) THEN NULL ELSE deleted.thumb_key END AS thumb_key
        FROM deleted
      $$;
    """)


def downgrade():
    raise NotImplementedError("Forward-only migration")
