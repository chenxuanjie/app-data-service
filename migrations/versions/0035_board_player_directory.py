"""Populate and maintain the mention directory from board personal spaces."""

from alembic import op

revision = "0035_board_player_directory"
down_revision = "0034_vote_notices_watermarks"
branch_labels = depends_on = None


def upgrade():
    op.execute("""
    CREATE FUNCTION board_game_agent.directory_name(profile_name text, account_name text)
    RETURNS text LANGUAGE sql IMMUTABLE SET search_path=pg_catalog AS $$
      SELECT rtrim(left(coalesce(
        nullif(btrim(regexp_replace(
          replace(profile_name,'@','＠'),'[[:space:][:cntrl:]]+',' ','g')),''),
        nullif(btrim(regexp_replace(
          replace(account_name,'@','＠'),'[[:space:][:cntrl:]]+',' ','g')),''),
        '玩家'),40))
    $$;

    -- The legacy alias endpoint may only enroll an actor with a board personal space.
    ALTER POLICY players_owner ON board_game_agent.players WITH CHECK (
      core.current_app_id()='board_game_agent' AND core.app_enabled()
      AND user_id=core.actor_id() AND EXISTS (
        SELECT 1 FROM core.personal_spaces s
        WHERE s.app_id='board_game_agent' AND s.user_id=core.actor_id()
      )
    );

    CREATE FUNCTION board_game_agent.refresh_player() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
    DECLARE
      actor text;
      label text;
      joining boolean := false;
    BEGIN
      IF TG_TABLE_NAME='personal_spaces' THEN
        IF TG_OP='UPDATE' AND (OLD.app_id,OLD.user_id)=(NEW.app_id,NEW.user_id) THEN
          IF NEW.app_id <> 'board_game_agent' THEN RETURN NULL; END IF;
          actor := NEW.user_id;
        ELSE
          IF TG_OP <> 'INSERT' AND OLD.app_id='board_game_agent' THEN
            DELETE FROM board_game_agent.players WHERE user_id=OLD.user_id;
          END IF;
          IF TG_OP='DELETE' OR NEW.app_id <> 'board_game_agent' THEN RETURN NULL; END IF;
          actor := NEW.user_id;
          joining := true;
        END IF;
      ELSIF TG_TABLE_NAME='preferences' THEN
        IF TG_OP='UPDATE' AND OLD.nickname IS NOT DISTINCT FROM NEW.nickname
          AND OLD.deleted_at IS NOT DISTINCT FROM NEW.deleted_at THEN RETURN NULL; END IF;
        SELECT user_id INTO actor FROM core.personal_spaces
          WHERE app_id='board_game_agent'
            AND dataset_id=CASE WHEN TG_OP='DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id END;
      ELSE
        actor := NEW.id;
      END IF;

      -- Serialize competing profile/account changes and respect legacy opt-outs.
      IF NOT joining THEN
        PERFORM 1 FROM board_game_agent.players WHERE user_id=actor FOR UPDATE;
        IF NOT FOUND THEN RETURN NULL; END IF;
      END IF;
      SELECT board_game_agent.directory_name(p.nickname,u.display_name) INTO label
        FROM core.personal_spaces s JOIN core.users u ON u.id=s.user_id
        LEFT JOIN board_game_agent.preferences p
          ON p.dataset_id=s.dataset_id AND p.id='profile' AND p.deleted_at IS NULL
        WHERE s.app_id='board_game_agent' AND s.user_id=actor;
      IF FOUND THEN
        INSERT INTO board_game_agent.players(user_id,author_id,nickname)
          VALUES(actor,
                 encode(sha256(convert_to('board_game_agent.public.v1|'||actor,'UTF8')),'hex'),label)
          ON CONFLICT(user_id) DO UPDATE SET nickname=excluded.nickname
          WHERE board_game_agent.players.nickname IS DISTINCT FROM excluded.nickname;
      END IF;
      RETURN NULL;
    END $$;
    REVOKE ALL ON FUNCTION board_game_agent.refresh_player() FROM PUBLIC;

    CREATE TRIGGER board_directory_space
      AFTER INSERT OR DELETE OR UPDATE OF app_id,user_id,dataset_id
      ON core.personal_spaces FOR EACH ROW EXECUTE FUNCTION board_game_agent.refresh_player();
    CREATE TRIGGER board_directory_account AFTER UPDATE OF display_name ON core.users
      FOR EACH ROW WHEN (OLD.display_name IS DISTINCT FROM NEW.display_name)
      EXECUTE FUNCTION board_game_agent.refresh_player();
    CREATE TRIGGER board_directory_profile AFTER INSERT OR DELETE OR UPDATE OF nickname,deleted_at
      ON board_game_agent.preferences FOR EACH ROW
      EXECUTE FUNCTION board_game_agent.refresh_player();

    DELETE FROM board_game_agent.players p WHERE NOT EXISTS (
      SELECT 1 FROM core.personal_spaces s WHERE s.user_id=p.user_id AND s.app_id='board_game_agent'
    );
    INSERT INTO board_game_agent.players(user_id,author_id,nickname)
      SELECT s.user_id,
             encode(sha256(convert_to('board_game_agent.public.v1|'||s.user_id,'UTF8')),'hex'),
             board_game_agent.directory_name(p.nickname,u.display_name)
      FROM core.personal_spaces s JOIN core.users u ON u.id=s.user_id
      LEFT JOIN board_game_agent.preferences p
        ON p.dataset_id=s.dataset_id AND p.id='profile' AND p.deleted_at IS NULL
      WHERE s.app_id='board_game_agent'
      ON CONFLICT(user_id) DO UPDATE SET nickname=excluded.nickname;
    """)


def downgrade():
    raise RuntimeError("Directory membership changes require a forward migration.")
