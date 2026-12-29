"""Add comment vote notifications, reply parent excerpts, and activity read watermarks."""

from alembic import op

revision = "0034_vote_notices_watermarks"
down_revision = "0033_tv_lan_presence"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    ALTER TABLE board_game_agent.community_notifications
      ADD COLUMN actor_user_id text REFERENCES core.users(id) ON DELETE CASCADE,
      ADD COLUMN parent_excerpt text NOT NULL DEFAULT '';

    ALTER TABLE board_game_agent.community_notifications
      DROP CONSTRAINT community_notifications_kind_check,
      ADD CONSTRAINT community_notifications_kind_check
        CHECK (kind IN ('reply', 'mention', 'like', 'dislike'));

    ALTER TABLE board_game_agent.community_notifications
      DROP CONSTRAINT community_notifications_comment_id_recipient_user_id_key;

    CREATE UNIQUE INDEX board_notif_comment_unique
      ON board_game_agent.community_notifications(comment_id, recipient_user_id)
      WHERE kind IN ('reply', 'mention');

    CREATE UNIQUE INDEX board_notif_vote_unique
      ON board_game_agent.community_notifications(comment_id, recipient_user_id, actor_user_id)
      WHERE kind IN ('like', 'dislike');

    UPDATE board_game_agent.community_notifications n
      SET parent_excerpt = CASE
        WHEN p.is_spoiler OR p.deleted_at IS NOT NULL THEN ''
        ELSE left(p.body, 100)
      END
      FROM board_game_agent.comments c
      JOIN board_game_agent.comments p ON p.id = c.parent_id
      WHERE n.comment_id = c.id AND n.kind = 'reply';

    CREATE OR REPLACE FUNCTION board_game_agent.notify_comment() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    DECLARE
      parent_actor text;
      parent_quote text := '';
    BEGIN
      IF NEW.deleted_at IS NOT NULL THEN
        DELETE FROM board_game_agent.community_notifications WHERE comment_id = NEW.id;
        UPDATE board_game_agent.community_notifications n
          SET parent_excerpt = ''
          FROM board_game_agent.comments child
          WHERE n.comment_id = child.id
            AND child.parent_id = NEW.id
            AND n.kind = 'reply';
        RETURN NEW;
      END IF;

      SELECT user_id,
             CASE WHEN is_spoiler OR deleted_at IS NOT NULL THEN '' ELSE left(body, 100) END
        INTO parent_actor, parent_quote
        FROM board_game_agent.comments
        WHERE id = NEW.parent_id;
      parent_quote := COALESCE(parent_quote, '');

      IF TG_OP = 'UPDATE' THEN
        DELETE FROM board_game_agent.community_notifications n
          WHERE n.comment_id = NEW.id AND n.kind = 'mention' AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(NEW.mentions) m
            WHERE m->>'author_id' = encode(sha256(convert_to(
                'board_game_agent.public.v1|' || n.recipient_user_id, 'UTF8')), 'hex')
          );
        UPDATE board_game_agent.community_notifications
          SET excerpt = CASE WHEN NEW.is_spoiler THEN '' ELSE left(NEW.body, 100) END
          WHERE comment_id = NEW.id;
        UPDATE board_game_agent.community_notifications n
          SET parent_excerpt = CASE WHEN NEW.is_spoiler THEN '' ELSE left(NEW.body, 100) END
          FROM board_game_agent.comments child
          WHERE n.comment_id = child.id
            AND child.parent_id = NEW.id
            AND n.kind = 'reply';
      END IF;

      WITH delivered AS (
        INSERT INTO board_game_agent.community_notifications
          (recipient_user_id, comment_id, game_slug, kind, actor_name, excerpt, parent_excerpt)
        SELECT recipient, NEW.id, NEW.game_slug,
          CASE WHEN recipient = parent_actor THEN 'reply' ELSE 'mention' END,
          NEW.author_name,
          CASE WHEN NEW.is_spoiler THEN '' ELSE left(NEW.body, 100) END,
          CASE WHEN recipient = parent_actor THEN parent_quote ELSE '' END
        FROM (
          SELECT parent_actor AS recipient WHERE TG_OP = 'INSERT'
          UNION
          SELECT p.user_id FROM board_game_agent.players p
          JOIN jsonb_array_elements(NEW.mentions) m ON m->>'author_id' = p.author_id
          WHERE TG_OP = 'INSERT' OR NOT EXISTS (
            SELECT FROM jsonb_array_elements(OLD.mentions) prior
            WHERE prior->>'author_id' = p.author_id
          )
        ) recipients
        WHERE recipient <> NEW.user_id
          AND recipient IS DISTINCT FROM (CASE WHEN TG_OP = 'UPDATE' THEN parent_actor END)
        ON CONFLICT (comment_id, recipient_user_id)
          WHERE kind IN ('reply', 'mention')
        DO NOTHING
        RETURNING recipient_user_id
      )
      DELETE FROM board_game_agent.community_notifications n USING delivered d
        WHERE n.recipient_user_id = d.recipient_user_id
          AND n.read_at < now() - interval '90 days';
      RETURN NEW;
    END $$;
    REVOKE ALL ON FUNCTION board_game_agent.notify_comment() FROM PUBLIC;

    CREATE FUNCTION board_game_agent.notify_comment_vote() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
    DECLARE
      target_owner text;
      target_game text;
      target_body text;
      target_spoiler boolean;
      target_deleted timestamptz;
      voter_name text;
      vote_kind text;
      comment_excerpt text;
    BEGIN
      IF TG_OP = 'DELETE' OR NEW.vote = 0 THEN
        DELETE FROM board_game_agent.community_notifications
          WHERE comment_id = COALESCE(NEW.comment_id, OLD.comment_id)
            AND actor_user_id = COALESCE(NEW.user_id, OLD.user_id)
            AND kind IN ('like', 'dislike');
        RETURN COALESCE(NEW, OLD);
      END IF;

      IF NEW.vote NOT IN (1, -1) THEN
        RETURN NEW;
      END IF;

      SELECT user_id, game_slug, body, is_spoiler, deleted_at
        INTO target_owner, target_game, target_body, target_spoiler, target_deleted
        FROM board_game_agent.comments
        WHERE id = NEW.comment_id;

      IF target_owner IS NULL OR target_deleted IS NOT NULL OR target_owner = NEW.user_id THEN
        RETURN NEW;
      END IF;

      SELECT left(COALESCE(
        NULLIF(
          (SELECT p.nickname FROM board_game_agent.players p WHERE p.user_id = NEW.user_id),
          ''
        ),
        NULLIF((SELECT pr.nickname FROM board_game_agent.preferences pr
                JOIN core.datasets ds ON ds.id = pr.dataset_id
                WHERE ds.owner_id = NEW.user_id AND ds.app_id = 'board_game_agent'
                  AND pr.deleted_at IS NULL
                ORDER BY pr.updated_at DESC LIMIT 1), ''),
        NULLIF((SELECT u.display_name FROM core.users u WHERE u.id = NEW.user_id), ''),
        '玩家'
      ), 80) INTO voter_name;

      vote_kind := CASE WHEN NEW.vote = 1 THEN 'like' ELSE 'dislike' END;
      comment_excerpt := CASE WHEN target_spoiler THEN '' ELSE left(target_body, 100) END;

      WITH delivered AS (
        INSERT INTO board_game_agent.community_notifications (
          recipient_user_id, comment_id, game_slug, kind,
          actor_user_id, actor_name, excerpt, parent_excerpt
        )
        VALUES (
          target_owner, NEW.comment_id, target_game, vote_kind,
          NEW.user_id, voter_name, comment_excerpt, ''
        )
        ON CONFLICT (comment_id, recipient_user_id, actor_user_id)
          WHERE kind IN ('like', 'dislike')
        DO UPDATE SET
          kind = EXCLUDED.kind,
          actor_name = EXCLUDED.actor_name,
          excerpt = EXCLUDED.excerpt,
          created_at = now(),
          read_at = NULL
        WHERE board_game_agent.community_notifications.kind IS DISTINCT FROM EXCLUDED.kind
        RETURNING recipient_user_id
      )
      DELETE FROM board_game_agent.community_notifications n USING delivered d
        WHERE n.recipient_user_id = d.recipient_user_id
          AND n.read_at < now() - interval '90 days';
      RETURN NEW;
    END $$;
    REVOKE ALL ON FUNCTION board_game_agent.notify_comment_vote() FROM PUBLIC;

    CREATE TRIGGER comment_vote_interactions
      AFTER INSERT OR UPDATE OF vote OR DELETE
      ON board_game_agent.comment_likes
      FOR EACH ROW EXECUTE FUNCTION board_game_agent.notify_comment_vote();

    ALTER TABLE board_game_agent.preferences
      ADD COLUMN activity_read_catalog_revision bigint NOT NULL DEFAULT 0
        CHECK (activity_read_catalog_revision >= 0),
      ADD COLUMN activity_read_at timestamptz;
    """)


def downgrade():
    raise NotImplementedError("Forward-only migration")
