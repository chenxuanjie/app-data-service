"""Revocable application sessions; upstream SID stays encrypted on the server."""

import base64
import hashlib
import hmac
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken

from app_data_service.models import AppSession, Dataset, User

from .auth import API_AUDIENCE, TokenAuthority
from .dsm import DsmFailure, DsmProvider, VerifiedDsm
from .store import user_transaction

REFRESH_AUDIENCE = "app-data-refresh"
REFRESH_LIFETIME = 30 * 86400


class SessionManager:
    def __init__(
        self,
        engine,
        authority: TokenAuthority,
        provider: DsmProvider,
        encryption_key: bytes,
        *,
        applications=None,
    ):
        self.engine, self.authority, self.provider = engine, authority, provider
        if applications is None:
            from .modules.registry import installed_applications

            applications = installed_applications()
        self.applications = applications
        self.browser_csrf_key = hashlib.sha256(b"browser-csrf-v1|" + encryption_key).digest()
        self.cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(encryption_key).digest()))

    def access(self, actor: str, session_id, app_id: str) -> str:
        return self.authority.issue(
            actor, API_AUDIENCE, app_id=app_id, seconds=900, extra={"session_id": str(session_id)}
        )

    def create(self, verified: VerifiedDsm, app_id: str) -> dict:
        self.applications.get(app_id)
        with user_transaction(self.engine, verified.user_id, app_id=app_id) as c:
            return self._issue(
                c,
                verified.user_id,
                verified.display_name,
                app_id,
                self.cipher.encrypt(json.dumps(verified.context).encode()).decode(),
            )

    def _issue(self, c, actor, name, app_id, context, *, parent=None, kind=None):
        session_id = uuid4()
        refresh = self.authority.issue(
            actor,
            REFRESH_AUDIENCE,
            app_id=app_id,
            seconds=REFRESH_LIFETIME,
            extra={"session_id": str(session_id), "nonce": str(uuid4())},
        )
        self.applications.ensure_enabled(c, app_id)
        dataset_id = c.scalar(sa.text("SELECT core.ensure_app_account(:name)"), {"name": name})
        dataset_kind = c.scalar(sa.select(Dataset.kind).where(Dataset.id == dataset_id))
        expires = datetime.now(UTC) + timedelta(seconds=REFRESH_LIFETIME)
        c.execute(
            sa.insert(AppSession).values(
                id=session_id,
                user_id=actor,
                app_id=app_id,
                refresh_hash=hashlib.sha256(refresh.encode()).hexdigest(),
                dsm_context=context,
                expires_at=min(expires, parent["expires_at"]) if parent else expires,
                parent_session_id=parent["id"] if parent else None,
                device_kind=kind,
            )
        )
        return {
            "access_token": self.access(actor, session_id, app_id),
            "app_id": app_id,
            "refresh_token": refresh,
            "user_id": actor,
            "display_name": name,
            "dataset_id": dataset_id,
            "dataset_kind": dataset_kind,
        }

    def issue_tv(self, c, actor, source, kind):
        app_id = "board_game_agent"
        parent = (
            c.execute(
                sa.select(AppSession)
                .where(
                    AppSession.id == source,
                    AppSession.user_id == actor,
                    AppSession.app_id == app_id,
                    AppSession.parent_session_id.is_(None),
                    AppSession.revoked_at.is_(None),
                    AppSession.expires_at > sa.func.now(),
                )
                .with_for_update(read=True)
            )
            .mappings()
            .one_or_none()
        )
        if parent is None:
            raise jwt.InvalidTokenError("Approving session unavailable")
        name = c.scalar(sa.select(User.display_name).where(User.id == actor))
        return self._issue(c, actor, name, app_id, "", parent=parent, kind=kind)

    def session(self, actor: str, session_id, app_id: str, *, refresh: str | None = None) -> dict:
        with self._active_session(actor, session_id, app_id, refresh=refresh) as (_, row):
            return dict(row)

    @contextmanager
    def _active_session(self, actor: str, session_id, app_id: str, *, refresh: str | None = None):
        try:
            identifier = UUID(str(session_id))
        except ValueError as error:
            raise jwt.InvalidTokenError("Invalid session") from error
        parent = AppSession.__table__.alias("parent_session")
        available_parent = sa.exists(
            sa.select(parent.c.id).where(
                parent.c.id == AppSession.parent_session_id,
                parent.c.user_id == actor,
                parent.c.app_id == app_id,
                parent.c.revoked_at.is_(None),
                parent.c.expires_at > sa.func.now(),
            )
        )
        with user_transaction(self.engine, actor, app_id=app_id) as c:
            self.applications.ensure_enabled(c, app_id)
            row = (
                c.execute(
                    sa.select(AppSession).where(
                        AppSession.id == identifier,
                        AppSession.user_id == actor,
                        AppSession.app_id == app_id,
                        AppSession.revoked_at.is_(None),
                        AppSession.expires_at > datetime.now(UTC),
                        sa.or_(AppSession.parent_session_id.is_(None), available_parent),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                not row
                or refresh is not None
                and not hmac.compare_digest(
                    row["refresh_hash"], hashlib.sha256(refresh.encode()).hexdigest()
                )
            ):
                raise jwt.InvalidTokenError("Session unavailable")
            yield c, row

    def _refresh_identity(self, actor: str, session_id, app_id: str, token: str) -> dict:
        with self._active_session(actor, session_id, app_id, refresh=token) as (c, _):
            profile = (
                c.execute(
                    sa.text("""
                    SELECT u.display_name, d.id AS dataset_id, d.kind AS dataset_kind
                    FROM core.users AS u
                    LEFT JOIN core.personal_spaces AS p ON p.user_id = u.id AND p.app_id = :app
                    LEFT JOIN core.datasets AS d ON d.id = p.dataset_id
                    WHERE u.id = :actor
                """),
                    {"actor": actor, "app": app_id},
                )
                .mappings()
                .one()
            )
            return dict(profile)

    def verify_access(self, token: str, app_id: str) -> str:
        claims = self.authority.claims(token, app_id=app_id)
        self.session(claims["sub"], claims.get("session_id"), app_id)
        return claims["sub"]

    def upstream_context(self, token: str, app_id: str) -> dict:
        claims = self.authority.claims(token, app_id=app_id)
        row = self.session(claims["sub"], claims.get("session_id"), app_id)
        if row["parent_session_id"]:
            raise jwt.InvalidTokenError("TV session has no upstream access")
        try:
            return json.loads(self.cipher.decrypt(row["dsm_context"].encode()))
        except (InvalidToken, ValueError) as error:
            raise jwt.InvalidTokenError("Session unavailable") from error

    async def refresh(self, token: str, app_id: str) -> dict:
        import asyncio

        claims = self.authority.claims(
            token, audience=REFRESH_AUDIENCE, maximum_age=REFRESH_LIFETIME, app_id=app_id
        )
        actor = claims["sub"]
        row = await asyncio.to_thread(
            self.session, actor, claims.get("session_id"), app_id, refresh=token
        )
        context_row = row
        if row["parent_session_id"]:
            context_row = await asyncio.to_thread(
                self.session, actor, row["parent_session_id"], app_id
            )
        try:
            context = json.loads(self.cipher.decrypt(context_row["dsm_context"].encode()))
        except InvalidToken as error:
            raise jwt.InvalidTokenError("Session key changed; login required") from error
        verified = await self.provider.profile(context)
        if verified != actor:
            raise DsmFailure("session_rejected", 401)
        # Recheck after network I/O: a concurrent logout must not revive a session.
        identity = await asyncio.to_thread(self._refresh_identity, actor, row["id"], app_id, token)
        return {
            "access_token": self.access(actor, row["id"], app_id),
            "user_id": actor,
            "app_id": app_id,
            **identity,
        }

    def revoke(self, actor, session_id, app_id):
        row = self.session(actor, session_id, app_id)
        with user_transaction(self.engine, actor, app_id=app_id) as c:
            c.execute(
                sa.update(AppSession)
                .where(AppSession.id == row["id"])
                .values(revoked_at=datetime.now(UTC), dsm_context="")
            )
        if row["parent_session_id"]:
            return None
        return json.loads(self.cipher.decrypt(row["dsm_context"].encode()))
