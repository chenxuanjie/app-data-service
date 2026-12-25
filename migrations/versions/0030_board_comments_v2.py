"""Comments v2: media attachments, edit/spoiler metadata, like/dislike mutual exclusion."""

from alembic import op

revision = "0030_board_comments_v2"
down_revision = "0029_board_dlc"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      ALTER TABLE board_game_agent.comments
        ADD COLUMN edited_at TIMESTAMP WITH TIME ZONE,
        ADD COLUMN is_spoiler BOOLEAN NOT NULL DEFAULT false,
        ADD COLUMN pinned_at TIMESTAMP WITH TIME ZONE,
        ADD COLUMN media_count SMALLINT NOT NULL DEFAULT 0
          CHECK (media_count BETWEEN 0 AND 9);

      DO $$
      DECLARE cname TEXT;
      BEGIN
        SELECT conname INTO cname
        FROM pg_constraint
        WHERE conrelid = 'board_game_agent.comments'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%length(body)%';
        IF cname IS NOT NULL THEN
          EXECUTE format('ALTER TABLE board_game_agent.comments DROP CONSTRAINT %I', cname);
        END IF;
      END $$;

      ALTER TABLE board_game_agent.comments
        ADD CONSTRAINT board_comments_body_or_media_check
        CHECK (
          length(body) <= 1000
          AND (
            deleted_at IS NOT NULL
            OR length(btrim(body)) >= 1
            OR media_count > 0
          )
        );

      CREATE INDEX board_comment_roots
        ON board_game_agent.comments (game_slug, created_at DESC, id DESC)
        WHERE root_id IS NULL;
      CREATE INDEX board_comment_replies
        ON board_game_agent.comments (root_id, created_at ASC, id ASC)
        WHERE root_id IS NOT NULL;
      CREATE INDEX board_comment_game_root_created
        ON board_game_agent.comments (game_slug, root_id, created_at DESC, id DESC);

      ALTER TABLE board_game_agent.comment_likes
        ADD COLUMN vote SMALLINT NOT NULL DEFAULT 0 CHECK (vote IN (-1, 0, 1));
      UPDATE board_game_agent.comment_likes
        SET vote = CASE WHEN active THEN 1 ELSE 0 END;

      CREATE OR REPLACE FUNCTION board_game_agent.like_counts(target_game TEXT)
      RETURNS TABLE(comment_id TEXT, n BIGINT)
      LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
        SELECT l.comment_id, count(*)
        FROM board_game_agent.comment_likes l
        JOIN board_game_agent.comments c ON c.id = l.comment_id
        WHERE c.game_slug = target_game
          AND l.vote = 1
          AND c.deleted_at IS NULL
          AND core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
        GROUP BY l.comment_id
      $$;

      CREATE OR REPLACE FUNCTION board_game_agent.public_change_trigger()
      RETURNS TRIGGER LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
      DECLARE old_game TEXT; new_game TEXT; community BOOLEAN;
      BEGIN
        IF TG_OP = 'UPDATE' AND OLD IS NOT DISTINCT FROM NEW THEN RETURN NEW; END IF;
        community := TG_TABLE_NAME IN ('comments', 'comment_likes');
        IF TG_TABLE_NAME = 'comment_likes' THEN
          IF TG_OP = 'INSERT' AND NEW.vote <> 1 THEN RETURN NULL; END IF;
          IF TG_OP = 'DELETE' AND OLD.vote <> 1 THEN RETURN NULL; END IF;
          IF TG_OP = 'UPDATE' AND (OLD.vote = 1) IS NOT DISTINCT FROM (NEW.vote = 1) THEN
            RETURN NULL;
          END IF;
          IF TG_OP <> 'INSERT' THEN
            SELECT game_slug INTO old_game FROM board_game_agent.comments WHERE id = OLD.comment_id;
          END IF;
          IF TG_OP <> 'DELETE' THEN
            SELECT game_slug INTO new_game FROM board_game_agent.comments WHERE id = NEW.comment_id;
          END IF;
        ELSE
          IF TG_OP <> 'INSERT' THEN old_game := OLD.game_slug; END IF;
          IF TG_OP <> 'DELETE' THEN new_game := NEW.game_slug; END IF;
        END IF;
        IF old_game IS NOT NULL THEN
          PERFORM board_game_agent.touch_public_game(old_game, community);
        END IF;
        IF new_game IS NOT NULL AND new_game IS DISTINCT FROM old_game THEN
          PERFORM board_game_agent.touch_public_game(new_game, community);
        END IF;
        RETURN NULL;
      END $$;

      ALTER TABLE board_game_agent.comment_likes DROP COLUMN active;

      CREATE TABLE board_game_agent.community_media (
        id TEXT PRIMARY KEY CHECK (id ~ '^m[a-f0-9]{32}$'),
        user_id TEXT NOT NULL REFERENCES core.users (id),
        sha256 TEXT NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
        storage_key TEXT NOT NULL CHECK (storage_key ~ '^full/[a-f0-9]{2}/[a-f0-9]{64}\\.webp$'),
        thumb_key TEXT NOT NULL CHECK (thumb_key ~ '^thumb/[a-f0-9]{2}/[a-f0-9]{64}\\.webp$'),
        mime_type TEXT NOT NULL
          CHECK (mime_type IN ('image/webp', 'image/gif', 'image/jpeg', 'image/png')),
        width INTEGER NOT NULL CHECK (width BETWEEN 1 AND 8192),
        height INTEGER NOT NULL CHECK (height BETWEEN 1 AND 8192),
        size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
        created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
        attached_at TIMESTAMP WITH TIME ZONE
      );

      CREATE INDEX board_community_media_orphans
        ON board_game_agent.community_media (created_at)
        WHERE attached_at IS NULL;
      CREATE INDEX board_community_media_user
        ON board_game_agent.community_media (user_id, created_at DESC);

      CREATE TABLE board_game_agent.comment_media (
        comment_id TEXT NOT NULL REFERENCES board_game_agent.comments (id),
        media_id TEXT NOT NULL REFERENCES board_game_agent.community_media (id),
        position SMALLINT NOT NULL CHECK (position BETWEEN 0 AND 8),
        PRIMARY KEY (comment_id, position),
        UNIQUE (comment_id, media_id)
      );

      CREATE INDEX board_comment_media_media_id
        ON board_game_agent.comment_media (media_id);

      CREATE FUNCTION board_game_agent.is_public_media(target_media_id TEXT)
      RETURNS BOOLEAN
      LANGUAGE SQL STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
        SELECT core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND EXISTS (
            SELECT 1
            FROM board_game_agent.comment_media cm
            JOIN board_game_agent.comments c ON c.id = cm.comment_id
            WHERE cm.media_id = target_media_id
              AND c.deleted_at IS NULL
          )
      $$;

      CREATE FUNCTION board_game_agent.prune_orphan_media(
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
            AND m.attached_at IS NULL
            AND m.created_at < cutoff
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

      REVOKE ALL ON FUNCTION board_game_agent.is_public_media(TEXT) FROM PUBLIC;
      GRANT EXECUTE ON FUNCTION board_game_agent.is_public_media(TEXT) TO app_runtime;
      REVOKE ALL ON FUNCTION board_game_agent.prune_orphan_media(
        TIMESTAMP WITH TIME ZONE, INTEGER
      ) FROM PUBLIC;
      GRANT EXECUTE ON FUNCTION board_game_agent.prune_orphan_media(
        TIMESTAMP WITH TIME ZONE, INTEGER
      ) TO app_runtime;

      ALTER TABLE board_game_agent.community_media ENABLE ROW LEVEL SECURITY;
      GRANT SELECT, INSERT, UPDATE ON board_game_agent.community_media TO app_runtime;
      CREATE POLICY board_owner ON board_game_agent.community_media TO app_runtime
        USING (
          core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND user_id = core.actor_id()
        )
        WITH CHECK (
          core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND user_id = core.actor_id()
        );
      CREATE POLICY board_public_read ON board_game_agent.community_media
        FOR SELECT TO app_runtime
        USING (
          core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND attached_at IS NOT NULL
          AND board_game_agent.is_public_media(id)
        );

      ALTER TABLE board_game_agent.comment_media ENABLE ROW LEVEL SECURITY;
      GRANT SELECT, INSERT, DELETE ON board_game_agent.comment_media TO app_runtime;
      CREATE POLICY board_public_read ON board_game_agent.comment_media
        FOR SELECT TO app_runtime
        USING (
          core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND EXISTS (
            SELECT 1 FROM board_game_agent.comments c
            WHERE c.id = comment_media.comment_id AND c.deleted_at IS NULL
          )
        );
      CREATE POLICY board_owner_insert ON board_game_agent.comment_media
        FOR INSERT TO app_runtime
        WITH CHECK (
          core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND EXISTS (
            SELECT 1 FROM board_game_agent.comments c
            WHERE c.id = comment_media.comment_id AND c.user_id = core.actor_id()
          )
          AND EXISTS (
            SELECT 1 FROM board_game_agent.community_media m
            WHERE m.id = comment_media.media_id AND m.user_id = core.actor_id()
          )
        );
      CREATE POLICY board_owner_delete ON board_game_agent.comment_media
        FOR DELETE TO app_runtime
        USING (
          core.current_app_id() = 'board_game_agent'
          AND core.app_enabled()
          AND EXISTS (
            SELECT 1 FROM board_game_agent.comments c
            WHERE c.id = comment_media.comment_id AND c.user_id = core.actor_id()
          )
        );
    """)


def downgrade():
    raise RuntimeError("Review retained board-game community data before downgrading v2 schema")
