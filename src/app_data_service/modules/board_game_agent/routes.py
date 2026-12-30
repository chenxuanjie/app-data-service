"""One board-game protocol for public resources, private sync and community."""

from typing import Literal
from uuid import UUID

import jwt
import sqlalchemy as sa
from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from app_data_service.auth import SYNC_AUDIENCE
from app_data_service.dependencies import (
    Actor,
    Application,
    Credential,
    application_router,
    identity,
)
from app_data_service.store import user_transaction

from . import business
from .agent_http import AgentService
from .catalog_routes import install as install_catalog
from .community_media import install as install_community_media
from .loomex import install_model_discovery
from .rule_search_routes import install as install_rule_search
from .tv_online import install as install_tv_online
from .tv_pairing import install as install_tv_pairing

PREFIX = "/v1/apps/board_game_agent"


class DirectoryProfile(BaseModel):
    nickname: str = Field(max_length=40)


class ReadNotifications(BaseModel):
    ids: list[UUID] = Field(min_length=1, max_length=500)


def build_router(runtime):
    agent = AgentService(runtime.engine)
    runtime.health_checks[agent.lifecycle.name] = agent.lifecycle.health
    router = application_router("board_game_agent", lifespan=agent.lifespan)
    agent_path = PREFIX + "/ai/agent"
    install_model_discovery(router, agent_path + "/models")
    agent.install(router, agent_path)
    install_catalog(router, runtime)
    install_community_media(router, runtime)
    install_rule_search(router, runtime)
    install_tv_pairing(router, runtime)
    install_tv_online(router, runtime)

    reminder_audience = "board-notification-grant"
    grant_seconds = 30 * 86400

    @router.post(PREFIX + "/community/notifications/grant")
    def notification_grant(actor: Actor):
        if not actor.session_id or not runtime.sessions:
            raise HTTPException(401, "session_required")
        grant = runtime.authority.issue(
            actor.user_id,
            reminder_audience,
            app_id=actor.app_id,
            seconds=grant_seconds,
            extra={"session_id": actor.session_id},
        )
        return JSONResponse(
            {"grant": grant, "user_id": actor.user_id}, headers={"Cache-Control": "no-store"}
        )

    @router.post(PREFIX + "/community/notifications/sync-credentials")
    def notification_credentials(credentials: Credential, app_id: Application):
        if not credentials or not runtime.sessions:
            raise HTTPException(401, "session_required")
        try:
            claims = runtime.authority.claims(
                credentials.credentials,
                audience=reminder_audience,
                app_id=app_id,
                maximum_age=grant_seconds,
            )
            user = claims["sub"]
            runtime.sessions.session(user, claims.get("session_id"), app_id)
        except jwt.InvalidTokenError as exc:
            raise HTTPException(401, "reminder_grant_expired") from exc
        return JSONResponse(
            {
                "endpoint": runtime.sync_endpoint,
                "token": runtime.authority.issue(
                    user, SYNC_AUDIENCE, app_id=app_id, extra={"sync_scope": "notify"}
                ),
                "user_id": user,
                "app_id": app_id,
                "sync_scope": "notify",
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post(PREFIX + "/community/sync-credentials")
    def public_sync_credentials():
        # Same short-lived anonymous credential can be reused by public readers.
        # The sync-only audience and signed scope cannot authorize writes or private streams.
        return JSONResponse(
            {
                "endpoint": runtime.sync_endpoint,
                "token": runtime.authority.issue(
                    "public:board_game_agent",
                    SYNC_AUDIENCE,
                    app_id="board_game_agent",
                    extra={"sync_scope": "public"},
                ),
                "user_id": "public:board_game_agent",
                "app_id": "board_game_agent",
                "sync_scope": "public",
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.post(PREFIX + "/sync/upload")
    def sync_upload(body: business.Upload, actor: Actor):
        try:
            with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
                return business.upload(c, actor.user_id, body)
        except ValidationError as error:
            raise HTTPException(422, "board_payload_invalid") from error

    @router.get(PREFIX + "/community/statistics")
    def statistics(
        request: Request, response: Response, app_id: Application, credentials: Credential
    ):
        response.headers["Cache-Control"] = "no-store"
        actor = identity(request, credentials, app_id).user_id if credentials else None
        with user_transaction(runtime.engine, actor or "public-reader", app_id=app_id) as c:
            result = business.public_counts(c)
            result["own_favorites"] = []
            result["own_votes"] = []
            if actor:
                from .models import favorites, votes

                result["own_favorites"] = list(
                    c.scalars(
                        sa.select(favorites.c.game_slug).where(favorites.c.deleted_at.is_(None))
                    )
                )
                result["own_votes"] = [
                    dict(r)
                    for r in c.execute(
                        sa.select(votes.c.campaign, votes.c.game_slug).where(
                            votes.c.deleted_at.is_(None)
                        )
                    ).mappings()
                ]
            return result

    @router.get(PREFIX + "/community/comments/{game}")
    def comments(
        game: str,
        request: Request,
        response: Response,
        app_id: Application,
        credentials: Credential,
        sort: Literal["hot", "latest"] = Query(default="hot"),
        filter: Literal["all", "photos", "high", "low"] = Query(default="all"),
        rating_min: int | None = Query(default=None, ge=1, le=10),
        rating_max: int | None = Query(default=None, ge=1, le=10),
        cursor: str | None = Query(default=None, max_length=400),
        limit: int = Query(default=20, ge=1, le=100),
    ):
        response.headers["Cache-Control"] = "no-store"
        if not business.re_slug(game):
            raise HTTPException(404, "game_unavailable")
        actor = identity(request, credentials, app_id).user_id if credentials else None
        with user_transaction(runtime.engine, actor or "public-reader", app_id=app_id) as c:
            return business.feed(
                c,
                game,
                actor,
                sort=sort,
                filter_by=filter,
                rating_min=rating_min,
                rating_max=rating_max,
                cursor=cursor,
                limit=limit,
            )

    @router.get(PREFIX + "/community/comments/{game}/{root_id}/replies")
    def comment_replies(
        game: str,
        root_id: str,
        request: Request,
        response: Response,
        app_id: Application,
        credentials: Credential,
        cursor: str | None = Query(default=None, max_length=400),
        limit: int = Query(default=20, ge=1, le=50),
    ):
        response.headers["Cache-Control"] = "no-store"
        if not business.re_slug(game):
            raise HTTPException(404, "game_unavailable")
        actor = identity(request, credentials, app_id).user_id if credentials else None
        with user_transaction(runtime.engine, actor or "public-reader", app_id=app_id) as c:
            return business.replies_feed(c, game, root_id, actor, cursor=cursor, limit=limit)

    @router.get(PREFIX + "/community/players")
    def players(
        actor: Actor,
        response: Response,
        game: str = Query("", max_length=128),
        root: str = Query("", max_length=40),
        q: str = Query("", max_length=40),
    ):
        response.headers["Cache-Control"] = "no-store"
        with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
            if "\x00" in q + game + root:
                raise HTTPException(422, "invalid_search")
            own = c.scalar(
                sa.text("SELECT nickname FROM board_game_agent.players WHERE user_id=:actor"),
                {"actor": actor.user_id},
            )
            rows = c.execute(
                sa.text("""
              SELECT p.author_id,p.nickname FROM board_game_agent.players p
              LEFT JOIN (
                SELECT user_id,coalesce(bool_or(id=:root OR root_id=:root),false) AS in_thread
                FROM board_game_agent.comments
                WHERE game_slug=:game AND deleted_at IS NULL GROUP BY user_id
              ) participants USING(user_id)
              WHERE p.user_id<>:actor AND strpos(lower(p.nickname),lower(:q))>0
              ORDER BY in_thread DESC NULLS LAST,p.nickname,p.author_id LIMIT 50
            """),
                {"actor": actor.user_id, "game": game, "root": root, "q": q.strip()},
            )
            return {"nickname": own, "items": [dict(r) for r in rows.mappings()]}

    @router.post(PREFIX + "/community/players/me")
    def directory_profile(actor: Actor, body: DirectoryProfile):
        name = body.nickname.strip()
        if not name.isprintable() or "@" in name:
            raise HTTPException(422, "invalid_public_nickname")
        with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
            if name:
                c.execute(
                    sa.text("""
                  INSERT INTO board_game_agent.players(user_id,author_id,nickname)
                  VALUES(:actor,:aid,:name)
                  ON CONFLICT(user_id) DO UPDATE SET nickname=excluded.nickname
                """),
                    {
                        "actor": actor.user_id,
                        "aid": business.public_actor(actor.user_id),
                        "name": name,
                    },
                )
            else:
                c.execute(
                    sa.text("DELETE FROM board_game_agent.players WHERE user_id=:actor"),
                    {"actor": actor.user_id},
                )
            return {"nickname": name or None}

    @router.post(PREFIX + "/community/notifications/read")
    def read_notifications(actor: Actor, body: ReadNotifications):
        with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
            result = c.execute(
                sa.text("""
              UPDATE board_game_agent.community_notifications SET read_at=now()
              WHERE recipient_user_id=:actor AND read_at IS NULL AND id=ANY(:ids)
            """),
                {"actor": actor.user_id, "ids": body.ids},
            )
            return {"updated": result.rowcount}

    @router.get(PREFIX + "/community/comments/{game}/locate/{comment_id}")
    def locate_comment(actor: Actor, response: Response, game: str, comment_id: str):
        response.headers["Cache-Control"] = "no-store"
        if not business.re_slug(game) or not business.COMMENT_ID_RE.fullmatch(comment_id):
            raise HTTPException(404, "comment_unavailable")
        with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
            row = c.execute(
                sa.text("""
              SELECT root_id,parent_id FROM board_game_agent.comments
              WHERE id=:id AND game_slug=:game AND deleted_at IS NULL
            """),
                {"id": comment_id, "game": game},
            ).one_or_none()
            if row is None:
                raise HTTPException(404, "comment_unavailable")
            return business.replies_feed(
                c,
                game,
                row.root_id or comment_id,
                actor.user_id,
                focus_ids=[comment_id, row.parent_id or comment_id],
            )

    @router.post(PREFIX + "/community/commands")
    def command(body: business.CommunityCommand, actor: Actor):
        with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
            return business.community_command(c, actor.user_id, body)

    return router
