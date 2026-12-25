"""One board-game protocol for public resources, private sync and community."""

from typing import Literal

import sqlalchemy as sa
from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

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

    @router.post(PREFIX + "/community/commands")
    def command(body: business.CommunityCommand, actor: Actor):
        with user_transaction(runtime.engine, actor.user_id, app_id=actor.app_id) as c:
            return business.community_command(c, actor.user_id, body)

    return router
