"""Short-lived phone approvals for the board-game TV clients."""

import asyncio
import hashlib
import hmac
import secrets
from contextlib import contextmanager
from ipaddress import ip_network
from typing import Literal
from uuid import UUID, uuid4

import jwt
import sqlalchemy as sa
from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app_data_service.client_address import address
from app_data_service.dependencies import Actor
from app_data_service.models import AppSession, User
from app_data_service.store import user_transaction

APP = "board_game_agent"
PREFIX = "/v1/apps/board_game_agent/tv"
ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE_PATTERN = f"^[{ALPHABET}]{{8}}$"
DEVICE_PATTERN = r"^[A-Za-z0-9_-]{43}$"
TABLE = "board_game_agent.tv_pairings"
LOCAL_IPV4 = tuple(ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


class PairBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Start(PairBody):
    kind: Literal["android", "web"]
    discoverable: bool = False


class Receiver(PairBody):
    kind: Literal["android", "web"]
    device_key: str = Field(pattern=DEVICE_PATTERN)
    confirmation_id: UUID | None = None


class Code(PairBody):
    code: str = Field(pattern=CODE_PATTERN)


class TvPairings:
    def __init__(self, sessions):
        self.sessions = sessions

    def fingerprint(self, domain, value):
        return hmac.new(
            self.sessions.browser_csrf_key,
            f"tv-pair-v1:{domain}:{value}".encode(),
            hashlib.sha256,
        ).hexdigest()

    @contextmanager
    def transaction(self, *, device="", code="", network="", discovery=""):
        with self.sessions.engine.begin() as c:
            c.exec_driver_sql("SET LOCAL transaction_timeout = '12s'")
            c.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
            c.execute(
                sa.text("""
                SELECT set_config('app.app_id', 'board_game_agent', true),
                       set_config('app.tv_device', :device, true),
                       set_config('app.tv_code', :code, true),
                       set_config('app.tv_network', :network, true),
                       set_config('app.tv_discovery', :discovery, true)
            """),
                {"device": device, "code": code, "network": network, "discovery": discovery},
            )
            self.sessions.applications.ensure_enabled(c, APP)
            yield c

    def network(self, client):
        try:
            ip = address(client)
        except ValueError:
            return None
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
            return None
        if ip.version == 6:
            size = 64
        else:
            size = 24 if any(ip in network for network in LOCAL_IPV4) else 32
        prefix = ip_network((ip, size), strict=False)
        return self.fingerprint("network", str(prefix))

    def start(self, kind, browser_id, network=None):
        device = secrets.token_urlsafe(32)
        device_hash = self.fingerprint("device", device)
        discovery = uuid4() if network else None
        with self.transaction(device=device_hash) as c:
            c.exec_driver_sql("SELECT board_game_agent.prune_tv_pairings()")
            for _ in range(3):
                code = "".join(secrets.choice(ALPHABET) for _ in range(8))
                expiry = c.scalar(
                    sa.text(f"""
                    INSERT INTO {TABLE}
                        (code_hash, device_hash, kind, browser_hash, discovery_id, network_hash)
                    VALUES (:code, :device, :kind, :browser, :discovery, :network)
                    ON CONFLICT (code_hash) DO NOTHING RETURNING expires_at
                """),
                    {
                        "code": self.fingerprint("code", code),
                        "device": device_hash,
                        "kind": kind,
                        "browser": browser_id,
                        "discovery": discovery,
                        "network": network,
                    },
                )
                if expiry is not None:
                    result = {"code": code, "device_key": device, "expires_in": 180}
                    if discovery:
                        result["discovery_id"] = str(discovery)
                    return result
        raise HTTPException(503, "tv_pairing_unavailable")

    def phone_session(self, actor):
        source = self.sessions.session(actor.user_id, actor.session_id, APP)
        if source["parent_session_id"]:
            raise HTTPException(403, "tv_pairing_requires_phone")
        return source

    def phone(self, code, actor, approve=False):
        source = self.phone_session(actor)
        digest = self.fingerprint("code", code)
        with self.transaction(code=digest) as c:
            suffix = " AND consumed_at IS NULL AND approver IS NULL AND expires_at > now()"
            if approve:
                kind = c.scalar(
                    sa.text(f"""
                    UPDATE {TABLE} SET approver=:actor, parent_session_id=:session
                    WHERE code_hash=:code {suffix} RETURNING kind
                """),
                    {"actor": actor.user_id, "session": source["id"], "code": digest},
                )
            else:
                kind = c.scalar(
                    sa.text(f"""
                    SELECT kind FROM {TABLE} WHERE code_hash=:code {suffix}
                """),
                    {"code": digest},
                )
        if kind is None:
            raise HTTPException(404, "tv_pairing_unavailable")
        return {"kind": kind, "code": code}

    def nearby(self, actor, network):
        self.phone_session(actor)
        if network is None:
            return {"devices": []}
        with self.transaction(network=network) as c:
            rows = c.execute(
                sa.text(f"""
                    SELECT discovery_id, kind FROM {TABLE}
                    WHERE network_hash=:network AND expires_at > now()
                      AND consumed_at IS NULL AND approver IS NULL
                    ORDER BY expires_at DESC LIMIT 20
                """),
                {"network": network},
            ).mappings()
            return {
                "devices": [{"id": str(row["discovery_id"]), "kind": row["kind"]} for row in rows]
            }

    def request_nearby(self, actor, network, discovery):
        source = self.phone_session(actor)
        if network is None:
            raise HTTPException(404, "tv_pairing_unavailable")
        with self.transaction(network=network, discovery=str(discovery)) as c:
            self._set_actor(c, actor.user_id)
            name = c.scalar(sa.select(User.display_name).where(User.id == actor.user_id))
            result = c.execute(
                sa.text(f"""
                    UPDATE {TABLE}
                    SET approver=:actor, parent_session_id=:session, request_id=:request,
                        request_name=:name
                    WHERE discovery_id=:discovery AND network_hash=:network
                      AND expires_at > now() AND consumed_at IS NULL AND approver IS NULL
                """),
                {
                    "actor": actor.user_id,
                    "session": source["id"],
                    "request": uuid4(),
                    "name": name or "",
                    "discovery": discovery,
                    "network": network,
                },
            )
            if result.rowcount != 1:
                raise HTTPException(404, "tv_pairing_unavailable")
        return {"status": "requested"}

    def receive(self, body, browser_id, *, cancel=False):
        device = self.fingerprint("device", body.device_key)
        with self.transaction(device=device) as c:
            row = (
                c.execute(
                    sa.text(f"""
                SELECT approver, parent_session_id, expires_at > now() AS available,
                       consumed_at, issued_session_id, request_id, request_name
                FROM {TABLE}
                WHERE device_hash=:device AND kind=:kind
                  AND browser_hash IS NOT DISTINCT FROM :browser
                FOR UPDATE
            """),
                    {"device": device, "kind": body.kind, "browser": browser_id},
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return {"status": "expired"}
            if cancel and row["issued_session_id"] is not None:
                self._set_actor(c, row["approver"])
                c.execute(
                    sa.update(AppSession)
                    .where(
                        AppSession.id == row["issued_session_id"],
                        AppSession.app_id == APP,
                        AppSession.parent_session_id.is_not(None),
                    )
                    .values(revoked_at=sa.func.now())
                )
                return {"status": "cancelled"}
            if row["consumed_at"] is not None or not row["available"]:
                return {"status": "expired"}
            if not cancel and row["approver"] is None:
                return {"status": "pending"}
            if not cancel and row["request_id"] and body.confirmation_id != row["request_id"]:
                return {
                    "status": "confirmation_required",
                    "confirmation_id": str(row["request_id"]),
                    "account_name": row["request_name"],
                }
            c.execute(
                sa.text(f"UPDATE {TABLE} SET consumed_at=now() WHERE device_hash=:device"),
                {"device": device},
            )
            if cancel:
                return {"status": "cancelled"}
            self._set_actor(c, row["approver"])
            result = self.sessions.issue_tv(c, row["approver"], row["parent_session_id"], body.kind)
            session_id = self.sessions.authority.claims(result["access_token"], app_id=APP)[
                "session_id"
            ]
            c.execute(
                sa.text(f"UPDATE {TABLE} SET issued_session_id=:session WHERE device_hash=:device"),
                {"session": UUID(session_id), "device": device},
            )
            return {"status": "approved", **result}

    @staticmethod
    def _set_actor(c, actor):
        c.execute(sa.text("SELECT set_config('app.user_id', :actor, true)"), {"actor": actor})

    def devices(self, actor, session_id=None):
        self.phone_session(actor)
        parent = AppSession.__table__.alias("source")
        filters = (
            AppSession.user_id == actor.user_id,
            AppSession.app_id == APP,
            AppSession.parent_session_id.is_not(None),
            AppSession.revoked_at.is_(None),
        )
        with user_transaction(self.sessions.engine, actor.user_id, app_id=APP) as c:
            if session_id is not None:
                c.execute(
                    sa.update(AppSession)
                    .where(*filters, AppSession.id == session_id)
                    .values(revoked_at=sa.func.now())
                )
                return {"revoked": True}
            rows = c.execute(
                sa.select(AppSession.id, AppSession.device_kind, AppSession.created_at)
                .join(parent, parent.c.id == AppSession.parent_session_id)
                .where(
                    *filters,
                    AppSession.expires_at > sa.func.now(),
                    parent.c.revoked_at.is_(None),
                    parent.c.expires_at > sa.func.now(),
                )
                .order_by(AppSession.created_at.desc())
                .limit(100)
            ).mappings()
            return {"devices": [dict(row) for row in rows]}


def install(router, runtime):
    if runtime.sessions is None:
        return
    pair = TvPairings(runtime.sessions)

    def no_store(data):
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    def receiver(request, kind):
        if kind == "android":
            if request.headers.get("origin") or request.headers.get("sec-fetch-site"):
                raise HTTPException(403, "tv_native_only")
            return None, None, None
        browser = runtime.browsers.get(APP)
        if browser is None:
            raise HTTPException(404, "browser_service_not_configured")
        identifier = browser.check(request)
        return browser, identifier, pair.fingerprint("browser", identifier)

    def client(request):
        return request.client.host if request.client else "unknown"

    def network(request):
        if getattr(request.state, "client_address_unresolved", False):
            return None
        return pair.network(client(request))

    @router.post(PREFIX + "/start")
    async def start(body: Start, request: Request):
        browser, identifier, browser_id = receiver(request, body.kind)
        runtime.auth_quota.consume(APP, [(("tv-start", client(request)), 10)])
        if browser:
            await asyncio.to_thread(browser.prepare_device_login, identifier)
        scope = network(request) if body.discoverable else None
        return no_store(await asyncio.to_thread(pair.start, body.kind, browser_id, scope))

    @router.post(PREFIX + "/poll")
    async def poll(body: Receiver, request: Request):
        browser, identifier, browser_id = receiver(request, body.kind)
        runtime.auth_quota.consume(APP, [(("tv-poll", client(request)), 240)])
        result = await asyncio.to_thread(pair.receive, body, browser_id)
        if browser and result["status"] == "approved":
            started = False
            try:
                await asyncio.to_thread(browser.begin_login, identifier)
                started = True
                result = await asyncio.to_thread(browser.finish_login, identifier, result)
            except Exception:
                claims = runtime.authority.claims(result["access_token"], app_id=APP)
                try:
                    await asyncio.to_thread(
                        runtime.sessions.revoke, claims["sub"], claims["session_id"], APP
                    )
                except jwt.InvalidTokenError:
                    pass
                finally:
                    if started:
                        await asyncio.to_thread(browser.reset_login, identifier)
                raise
        return no_store(result)

    @router.post(PREFIX + "/cancel")
    async def cancel(body: Receiver, request: Request):
        _, _, browser_id = receiver(request, body.kind)
        runtime.auth_quota.consume(APP, [(("tv-cancel", client(request)), 30)])
        return no_store(await asyncio.to_thread(pair.receive, body, browser_id, cancel=True))

    async def phone(body, request, actor, approve):
        runtime.auth_quota.consume(
            APP,
            [
                (("tv-phone-address", client(request)), 30),
                (("tv-phone-account", actor.user_id), 12),
            ],
        )
        return no_store(await asyncio.to_thread(pair.phone, body.code, actor, approve))

    @router.post(PREFIX + "/inspect")
    async def inspect(body: Code, request: Request, actor: Actor):
        return await phone(body, request, actor, False)

    @router.post(PREFIX + "/approve")
    async def approve(body: Code, request: Request, actor: Actor):
        return await phone(body, request, actor, True)

    @router.get(PREFIX + "/nearby")
    async def nearby(request: Request, actor: Actor):
        peer = client(request)
        runtime.auth_quota.consume(
            APP, [(("tv-nearby-address", peer), 90), (("tv-nearby-account", actor.user_id), 30)]
        )
        return no_store(await asyncio.to_thread(pair.nearby, actor, network(request)))

    @router.post(PREFIX + "/nearby/{discovery}/request")
    async def request_nearby(discovery: UUID, request: Request, actor: Actor):
        peer = client(request)
        runtime.auth_quota.consume(
            APP, [(("tv-request-address", peer), 30), (("tv-request-account", actor.user_id), 12)]
        )
        return no_store(
            await asyncio.to_thread(pair.request_nearby, actor, network(request), discovery)
        )

    @router.get(PREFIX + "/devices")
    def devices(actor: Actor, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return pair.devices(actor)

    @router.post(PREFIX + "/devices/{session_id}/revoke")
    def revoke(session_id: UUID, actor: Actor):
        return no_store(pair.devices(actor, session_id))
