"""Presence and connection state shared by the signed-in TV and phone."""

import asyncio
import json
from ipaddress import IPv4Address
from typing import Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app_data_service.dependencies import Actor
from app_data_service.store import user_transaction

from .tv_pairing import APP, LOCAL_IPV4, PREFIX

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
PHONE_ACTIVE = """
    EXISTS (SELECT 1 FROM core.app_sessions p WHERE p.id=tv.phone_session_id
        AND p.app_id=:app AND p.parent_session_id IS NULL
        AND p.revoked_at IS NULL AND p.expires_at > now())
"""
REMOTE_ALIVE = "tv.remote_id=:remote AND tv.remote_until > now()"


class LanEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: IPv4Address
    port: int = Field(ge=1, le=65535)
    name: str = Field(min_length=1, max_length=80)

    @model_validator(mode="after")
    def private_ipv4_only(self):
        if not any(self.host in network for network in LOCAL_IPV4):
            raise ValueError("LAN endpoint must use private IPv4")
        return self


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["android", "web", "windows"]
    lan: LanEndpoint | None = None

    @model_validator(mode="after")
    def native_receiver_only(self):
        if self.lan is not None and self.kind == "web":
            raise ValueError("Only a native TV can advertise a LAN receiver")
        return self


class RemoteKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: Literal[
        "up", "down", "left", "right", "select", "back", "home", "previousPage", "nextPage"
    ]


class RemoteOpen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gameId: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
    target: Literal["detail", "rulebook"]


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
    def heartbeat(tv_id: UUID, body: Heartbeat, actor: Actor, remote: bool = False):
        runtime.auth_quota.consume(APP, [(("tv-online-heartbeat", actor.session_id), 60)])
        values = params(
            actor,
            id=tv_id,
            kind=body.kind,
            supports_remote=remote,
            lan_host=str(body.lan.host) if body.lan else None,
            lan_port=body.lan.port if body.lan else None,
            display_name=body.lan.name if body.lan else None,
        )
        with scope(actor) as c:
            c.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            c.execute(
                sa.text(f"DELETE FROM {TABLE} WHERE user_id=:user AND online_until <= now()"),
                values,
            )
            saved = c.scalar(
                sa.text(f"""
                    INSERT INTO {TABLE} AS tv
                        (user_id, id, tv_session_id, kind, online_until, supports_remote,
                         lan_host, lan_port, display_name)
                    VALUES (:user, :id, :session, :kind, now() + interval '30 seconds',
                        :supports_remote, :lan_host, :lan_port, :display_name)
                    ON CONFLICT (user_id, id) DO UPDATE SET
                        online_until=excluded.online_until,
                        supports_remote=excluded.supports_remote,
                        lan_host=excluded.lan_host, lan_port=excluded.lan_port,
                        display_name=excluded.display_name
                    WHERE tv.tv_session_id=:session AND tv.kind=:kind
                    RETURNING id
                """),
                values,
            )
            if saved is None:
                raise HTTPException(409, "tv_online_id_in_use")
            confirmed = c.execute(
                sa.text(f"""
                    UPDATE {TABLE} AS tv SET acknowledged=true
                    WHERE tv.user_id=:user AND tv.id=:id AND {PHONE_ACTIVE}
                      AND (tv.remote_until IS NULL OR tv.remote_until > now())
                    RETURNING remote_id::text
                """),
                values,
            ).first()
        result = {"connected": confirmed is not None}
        if confirmed is not None and confirmed[0] is not None:
            result["remoteId"] = confirmed[0]
        return respond(result)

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
                    SELECT tv.id, tv.kind, tv.lan_host, tv.lan_port, tv.display_name,
                       CASE WHEN tv.phone_session_id IS DISTINCT FROM :session
                                 OR tv.remote_until <= now() THEN 'available'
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
                        {
                            "id": str(row["id"]),
                            "kind": row["kind"],
                            "status": row["status"],
                            **(
                                {
                                    "lan": {
                                        "id": str(row["id"]),
                                        "host": row["lan_host"],
                                        "port": row["lan_port"],
                                        "name": row["display_name"],
                                    }
                                }
                                if row["lan_host"] is not None
                                else {}
                            ),
                        }
                        for row in rows
                    ]
                }
            )

    @router.post(PREFIX + "/online/{tv_id}/connect")
    def connect(tv_id: UUID, actor: Actor, remote: bool = False):
        require_phone(actor)
        runtime.auth_quota.consume(APP, [(("tv-online-connect", actor.session_id), 30)])
        new_remote_id = uuid4() if remote else None
        with scope(actor) as c:
            linked = c.execute(
                sa.text(f"""
                    UPDATE {TABLE} AS tv
                    SET phone_session_id=:session,
                        acknowledged=(CAST(:remote AS uuid) IS NULL OR NOT tv.supports_remote)
                            AND tv.remote_id IS NULL
                            AND COALESCE(tv.phone_session_id=:session, false) AND tv.acknowledged,
                        remote_id=CASE WHEN tv.supports_remote THEN CAST(:remote AS uuid) END,
                        remote_until=CASE
                            WHEN tv.supports_remote AND CAST(:remote AS uuid) IS NOT NULL
                            THEN now() + interval '30 seconds' END,
                        commands='[]'::jsonb
                    WHERE tv.user_id=:user AND tv.id=:id AND tv.tv_session_id<>:session
                      AND {ONLINE}
                    RETURNING remote_id::text
                """),
                params(actor, id=tv_id, remote=new_remote_id),
            ).first()
            if linked is None:
                raise HTTPException(404, "tv_online_unavailable")
        result = {"requested": True}
        if linked[0] is not None:
            result["remoteId"] = linked[0]
        return respond(result)

    def phone_remote(tv_id, remote_id, actor, command=None, *, disconnect=False):
        if disconnect:
            update = """phone_session_id=NULL, acknowledged=false, remote_id=NULL,
                        remote_until=NULL, commands='[]'::jsonb"""
            active = "tv.remote_id=:remote"
        else:
            update = "remote_until=now() + interval '30 seconds'"
            active = f"{REMOTE_ALIVE} AND {ONLINE}"
        if command is not None:
            update += """, commands=(
                SELECT COALESCE(jsonb_agg(p.item ORDER BY p.ord), '[]'::jsonb)
                FROM (
                    SELECT item, ord FROM jsonb_array_elements(tv.commands)
                        WITH ORDINALITY AS q(item, ord)
                    WHERE (item->>'until')::timestamptz > now()
                    ORDER BY ord DESC LIMIT 11
                ) AS p
            ) || jsonb_build_array(CAST(:command AS jsonb) ||
                jsonb_build_object('until', now() + interval '3 seconds'))"""
            active += " AND tv.acknowledged"
        with scope(actor) as c:
            row = c.execute(
                sa.text(f"""
                    UPDATE {TABLE} AS tv SET {update}
                    WHERE tv.user_id=:user AND tv.id=:id AND tv.phone_session_id=:session
                      AND {active}
                    RETURNING acknowledged
                """),
                params(actor, id=tv_id, remote=remote_id, command=json.dumps(command)),
            ).first()
        if disconnect:
            return respond({"disconnected": True})
        if row is None:
            raise HTTPException(404, "tv_remote_unavailable")
        return respond({"connected": row.acknowledged})

    @router.post(PREFIX + "/online/{tv_id}/remote/{remote_id}/status")
    async def remote_status(tv_id: UUID, remote_id: UUID, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-remote-status", actor.session_id), 90)])
        return await asyncio.to_thread(phone_remote, tv_id, remote_id, actor)

    @router.post(PREFIX + "/online/{tv_id}/remote/{remote_id}/key")
    async def remote_key(tv_id: UUID, remote_id: UUID, body: RemoteKey, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-remote-key", actor.session_id), 240)])
        return await asyncio.to_thread(phone_remote, tv_id, remote_id, actor, {"key": body.key})

    @router.post(PREFIX + "/online/{tv_id}/remote/{remote_id}/open")
    async def remote_open(tv_id: UUID, remote_id: UUID, body: RemoteOpen, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-remote-open", actor.session_id), 30)])
        return await asyncio.to_thread(
            phone_remote, tv_id, remote_id, actor, {"open": body.model_dump()}
        )

    @router.post(PREFIX + "/online/{tv_id}/remote/{remote_id}/disconnect")
    async def remote_disconnect(tv_id: UUID, remote_id: UUID, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-remote-disconnect", actor.session_id), 30)])
        return await asyncio.to_thread(phone_remote, tv_id, remote_id, actor, disconnect=True)

    def read_remote(tv_id, remote_id, actor):
        with scope(actor) as c:
            values = params(actor, id=tv_id, remote=remote_id)
            row = c.execute(
                sa.text(f"""
                    SELECT commands FROM {TABLE} AS tv
                    WHERE tv.user_id=:user AND tv.id=:id AND tv.tv_session_id=:session
                      AND {REMOTE_ALIVE} AND tv.acknowledged AND {PHONE_ACTIVE}
                    FOR UPDATE
                """),
                values,
            ).first()
            if row is None:
                raise HTTPException(404, "tv_remote_unavailable")
            commands = []
            if row.commands:
                commands = (
                    c.execute(
                        sa.text(f"""
                        SELECT item - 'until' FROM {TABLE},
                            jsonb_array_elements(commands) WITH ORDINALITY AS q(item, ord)
                        WHERE user_id=:user AND id=:id
                          AND (item->>'until')::timestamptz > now()
                        ORDER BY ord
                    """),
                        values,
                    )
                    .scalars()
                    .all()
                )
                c.execute(
                    sa.text(
                        f"UPDATE {TABLE} SET commands='[]'::jsonb WHERE user_id=:user AND id=:id"
                    ),
                    values,
                )
        result = {"keys": [item["key"] for item in commands if "key" in item]}
        if any("open" in item for item in commands):
            result["commands"] = commands
        return respond(result)

    @router.post(PREFIX + "/online/{tv_id}/remote/{remote_id}/read")
    async def remote_read(tv_id: UUID, remote_id: UUID, actor: Actor):
        runtime.auth_quota.consume(APP, [(("tv-remote-read", actor.session_id), 180)])
        return await asyncio.to_thread(read_remote, tv_id, remote_id, actor)
