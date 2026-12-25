"""Opt-in public aliases and recipient-only comment notifications."""

from alembic import op

revision = "0032_comment_interactions"
down_revision = "0031_comment_lifecycle"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    ALTER TABLE board_game_agent.comments ADD COLUMN mentions jsonb NOT NULL DEFAULT '[]';
    CREATE TABLE board_game_agent.players (
      user_id text PRIMARY KEY REFERENCES core.users(id) ON DELETE CASCADE,
      author_id text NOT NULL UNIQUE
            CHECK(author_id=encode(sha256(convert_to(
                'board_game_agent.public.v1|' || user_id,'UTF8')),'hex')),
      nickname text NOT NULL CHECK(length(nickname) BETWEEN 1 AND 40)
    );
    ALTER TABLE board_game_agent.players ENABLE ROW LEVEL SECURITY;
    GRANT SELECT,INSERT,UPDATE,DELETE ON board_game_agent.players TO app_runtime;
    CREATE POLICY players_read ON board_game_agent.players FOR SELECT TO app_runtime
      USING(core.current_app_id()='board_game_agent' AND core.app_enabled()
            AND core.actor_id() <> 'public-reader');
    CREATE POLICY players_owner ON board_game_agent.players TO app_runtime
      USING(core.current_app_id()='board_game_agent' AND core.app_enabled()
            AND user_id=core.actor_id());

    CREATE TABLE board_game_agent.community_notifications (
      id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      recipient_user_id text NOT NULL REFERENCES core.users(id) ON DELETE CASCADE,
      comment_id text NOT NULL REFERENCES board_game_agent.comments(id) ON DELETE CASCADE,
      game_slug text NOT NULL, kind text NOT NULL CHECK(kind IN ('reply','mention')),
      actor_name text NOT NULL, excerpt text NOT NULL,
      created_at timestamptz NOT NULL DEFAULT now(), read_at timestamptz,
      UNIQUE(comment_id,recipient_user_id)
    );
    CREATE INDEX board_inbox ON
            board_game_agent.community_notifications(recipient_user_id,created_at DESC);
    ALTER TABLE board_game_agent.community_notifications ENABLE ROW LEVEL SECURITY;
    CREATE POLICY board_recipient ON board_game_agent.community_notifications TO app_runtime
      USING(core.current_app_id()='board_game_agent' AND core.app_enabled()
            AND recipient_user_id=core.actor_id());
    GRANT SELECT,UPDATE(read_at) ON board_game_agent.community_notifications TO app_runtime;
    GRANT SELECT ON board_game_agent.community_notifications TO app_replication;
    ALTER TABLE board_game_agent.community_notifications REPLICA IDENTITY FULL;
    ALTER PUBLICATION powersync ADD TABLE board_game_agent.community_notifications;

    CREATE FUNCTION board_game_agent.notify_comment() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
    DECLARE parent_actor text;
    BEGIN
      IF NEW.deleted_at IS NOT NULL THEN
        DELETE FROM board_game_agent.community_notifications WHERE comment_id=NEW.id;
        RETURN NEW;
      END IF;
      SELECT user_id INTO parent_actor FROM board_game_agent.comments WHERE id=NEW.parent_id;
      IF TG_OP='UPDATE' THEN
        DELETE FROM board_game_agent.community_notifications n
          WHERE n.comment_id=NEW.id AND n.kind='mention' AND NOT EXISTS (
            SELECT FROM jsonb_array_elements(NEW.mentions) m
            WHERE m->>'author_id'=encode(sha256(convert_to(
                'board_game_agent.public.v1|' || n.recipient_user_id,'UTF8')),'hex')
          );
        UPDATE board_game_agent.community_notifications SET
          excerpt=CASE WHEN NEW.is_spoiler THEN '' ELSE left(NEW.body,100) END
            WHERE comment_id=NEW.id;
      END IF;
      WITH delivered AS (
      INSERT INTO board_game_agent.community_notifications
        (recipient_user_id,comment_id,game_slug,kind,actor_name,excerpt)
        SELECT recipient,NEW.id,NEW.game_slug,
          CASE WHEN recipient=parent_actor THEN 'reply' ELSE 'mention' END,
          NEW.author_name,CASE WHEN NEW.is_spoiler THEN '' ELSE left(NEW.body,100) END
        FROM (
          SELECT parent_actor AS recipient WHERE TG_OP='INSERT'
          UNION
          SELECT p.user_id FROM board_game_agent.players p
          JOIN jsonb_array_elements(NEW.mentions) m ON m->>'author_id'=p.author_id
          WHERE TG_OP='INSERT' OR NOT EXISTS (
            SELECT FROM jsonb_array_elements(OLD.mentions) prior
            WHERE prior->>'author_id'=p.author_id
          )
        ) recipients WHERE recipient<>NEW.user_id AND recipient IS DISTINCT FROM
          (CASE WHEN TG_OP='UPDATE' THEN parent_actor END)
        ON CONFLICT(comment_id,recipient_user_id) DO NOTHING
        RETURNING recipient_user_id
      )
      DELETE FROM board_game_agent.community_notifications n USING delivered d
        WHERE n.recipient_user_id=d.recipient_user_id
          AND n.read_at < now() - interval '90 days';
      RETURN NEW;
    END $$;
    REVOKE ALL ON FUNCTION board_game_agent.notify_comment() FROM PUBLIC;
    CREATE TRIGGER comment_interactions AFTER INSERT OR UPDATE OF
            body,mentions,is_spoiler,deleted_at
      ON board_game_agent.comments FOR EACH ROW EXECUTE FUNCTION board_game_agent.notify_comment();
    """)


def downgrade():
    raise NotImplementedError("Forward-only migration")
