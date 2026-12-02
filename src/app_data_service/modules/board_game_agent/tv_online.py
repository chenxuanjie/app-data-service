"""Presence and connection state shared by the signed-in TV and phone."""

from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from app_data_service.dependencies import Actor
from app_data_service.store import user_transaction

from .tv_pairing import APP, PREFIX

TABLE = "board_game_agent.tv_online"
ONLINE = """
    tv.online_until > now() AND EXISTS (
        SELECT 1 FROM core.app_sessions s
        WHERE s.id = tv.tv_session_id AND s.app_id = :app
          AND s.revoked_at IS NULL AND s.expires_at > now()
          AND (s.parent_session_id IS NULL OR EXISTS (
              SELECT 1 FROM core.app_sessions p WHERE p.id = s.parent_session_id
                AND p.app_id = :app AND p.revoked_at IS NULL AND p.expires_at > now()
          ))
    )
"""


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["android", "web"]


def install(router, runtime):
    if runtime.sessions is None:
        return

    def scope(actor):
        return user_transaction(runtime.sessions.engine, actor.user_id, app_id=APP)

    def params(actor, **values):
        return {"user": actor.user_id, "session": UUID(actor.session_id), "app": APP, **values}

    def respond(result):
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.post(PREFIX + "/online/{tv_id}/heartbeat")
    def heartbeat(tv_id: UUID, body: Heartbeat, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-online-heartbeat", actor.session_id), 60)])
        values = params(actor, id=tv_id, kind=body.kind)
        with scope(actor) as c:
            c.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            c.execute(
                sa.text(f"DELETE FROM {TABLE} WHERE user_id=:user AND online_until <= now()"),
                values,
            )
            saved = c.scalar(
                sa.text(f"""
                    INSERT INTO {TABLE} AS tv (user_id, id, tv_session_id, kind, online_until)
                    VALUES (:user, :id, :session, :kind, now() + interval '30 seconds')
                    ON CONFLICT (user_id, id) DO UPDATE SET online_until=excluded.online_until
                    WHERE tv.tv_session_id=:session AND tv.kind=:kind
                    RETURNING id
                """),
                values,
            )
            if saved is None:
                raise HTTPException(409, "tv_online_id_in_use")
            confirmed = c.scalar(
                sa.text(f"""
                    UPDATE {TABLE} AS tv SET acknowledged=true
                    WHERE tv.user_id=:user AND tv.id=:id AND EXISTS (
                        SELECT 1 FROM core.app_sessions p WHERE p.id=tv.phone_session_id
                          AND p.app_id=:app AND p.parent_session_id IS NULL
                          AND p.revoked_at IS NULL AND p.expires_at > now()
                    )
                    RETURNING id
                """),
                values,
            )
        return respond({"connected": confirmed is not None})

    @router.post(PREFIX + "/online/{tv_id}/stop")
    def stop(tv_id: UUID, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-online-stop", actor.session_id), 30)])
        with scope(actor) as c:
            c.execute(
                sa.text(
                    f"DELETE FROM {TABLE} WHERE user_id=:user AND id=:id AND tv_session_id=:session"
                ),
                params(actor, id=tv_id),
            )
        return respond({"stopped": True})

    def require_phone(actor):
        session = runtime.sessions.session(actor.user_id, actor.session_id, APP)
        if session["parent_session_id"] is not None:
            raise HTTPException(403, "tv_online_requires_phone")

    @router.get(PREFIX + "/online")
    def online(actor: Actor):
        require_phone(actor)
        runtime.auth_quota.consume(APP, [(("tv-online-list", actor.session_id), 60)])
        with scope(actor) as c:
            rows = c.execute(
                sa.text(f"""
                    SELECT tv.id, tv.kind,
                       CASE WHEN tv.phone_session_id IS DISTINCT FROM :session THEN 'available'
                            WHEN tv.acknowledged THEN 'connected' ELSE 'connecting' END AS status
                    FROM {TABLE} AS tv WHERE tv.user_id=:user AND tv.tv_session_id<>:session
                      AND {ONLINE}
                    ORDER BY tv.id LIMIT 20
                """),
                params(actor),
            ).mappings()
            return respond(
                {
                    "devices": [
                        dict(id=str(row["id"]), kind=row["kind"], status=row["status"])
                        for row in rows
                    ]
                }
            )

    @router.post(PREFIX + "/online/{tv_id}/connect")
    def connect(tv_id: UUID, actor: Actor):
        require_phone(actor)
        runtime.auth_quota.consume(APP, [(("tv-online-connect", actor.session_id), 30)])
        with scope(actor) as c:
            linked = c.scalar(
                sa.text(f"""
                    UPDATE {TABLE} AS tv
                    SET phone_session_id=:session,
                        acknowledged=COALESCE(tv.phone_session_id=:session, false)
                                     AND tv.acknowledged
                    WHERE tv.user_id=:user AND tv.id=:id AND tv.tv_session_id<>:session
                      AND {ONLINE}
                    RETURNING id
                """),
                params(actor, id=tv_id),
            )
            if linked is None:
                raise HTTPException(404, "tv_online_unavailable")
        return respond({"requested": True})
