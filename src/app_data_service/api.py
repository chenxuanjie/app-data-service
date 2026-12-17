"""Compose shared services and explicitly installed application modules."""

import base64
import os
import tomllib
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

import jwt
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from .applications import ApplicationRegistry
from .auth import TokenAuthority
from .browser_sessions import BrowserSessions
from .client_address import TrustedClientAddress, trusted_proxy_networks
from .config import database_url, make_engine
from .dsm import DsmFailure, DsmProvider
from .files import AccountFiles
from .middleware import BoundedBody
from .modules.registry import installed_applications
from .modules.xy_car_app.discovery import build_router as discovery_router
from .platform_routes import build_router
from .runtime import ServiceRuntime
from .sessions import SessionManager
from .startup import wait_for_database
from .sync_gateway import install as install_sync_gateway


def application_version():
    # Source checkouts and the Docker image contain this exact project manifest.
    # Prefer it to stale editable-install metadata in a development environment.
    manifest = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if manifest.is_file():
        project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
        if project["name"] == "app-data-service":
            return project["version"]
    return version("app-data-service")


def create_app(
    engine: Engine,
    authority: TokenAuthority,
    sync_endpoint: str,
    *,
    dispose_engine: bool = False,
    sessions: SessionManager | None = None,
    proxy_upstream: str | None = None,
    allowed_origins: list[str] | None = None,
    applications: ApplicationRegistry | None = None,
    application_settings: dict | None = None,
    trusted_proxies: tuple[str, ...] = (),
    database_wait_seconds: float | None = 60,
) -> FastAPI:
    trusted_proxy_networks(trusted_proxies)
    endpoint = urlsplit(sync_endpoint)
    if (
        endpoint.scheme not in {"https", "http"}
        or not endpoint.hostname
        or endpoint.username
        or endpoint.password
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("A public sync endpoint without credentials is required")
    applications = applications or (sessions.applications if sessions else installed_applications())
    if sessions and sessions.applications is not applications:
        raise ValueError("Authentication and API must use the same installed registry")
    wait_for_database(lambda: applications.validate_database(engine), timeout=database_wait_seconds)
    settings = applications.validate_settings(application_settings or {})

    @asynccontextmanager
    async def lifespan(_):
        yield
        if dispose_engine:
            engine.dispose()

    app = FastAPI(title="App Data Service", version=application_version(), lifespan=lifespan)
    # SDK endpointUri uses URI.resolve: a mount path must end in '/' or it
    # resolves sync/stream beside the mount instead of underneath it.
    runtime = ServiceRuntime(
        app, engine, authority, applications, sync_endpoint.rstrip("/") + "/", sessions
    )
    runtime.application_settings = settings
    app.state.runtime, app.state.applications, app.state.engine = runtime, applications, engine
    app.add_middleware(TrustedClientAddress, proxies=trusted_proxies)
    app.add_middleware(BoundedBody)
    if allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-User-Agent",
                "X-PowerSync-User-Agent",
                "X-App-ID",
                "X-Correlation-Id",
                "X-Agent-Capabilities",
            ],
            allow_credentials=False,
        )
    if sessions:
        for definition in applications.definitions:
            config = settings.get(definition.id, {})
            if config.get("browser_origin"):
                runtime.browsers[definition.id] = BrowserSessions(
                    sessions,
                    config["browser_origin"],
                    definition.id,
                    allowed_origins=config.get("browser_allowed_origins", ()),
                )
            if definition.file_areas:
                runtime.files[definition.id] = AccountFiles(
                    sessions, config.get("file_roots", {}), definition.id
                )
        origins = [origin for b in runtime.browsers.values() for origin in b.origins]
        if len(set(origins)) != len(origins):
            raise ValueError("Each application requires its own browser origin")
    runtime.platform_router = build_router(runtime)
    app.include_router(runtime.platform_router)
    for definition in applications.definitions:
        if definition.router_factory:
            router = definition.router_factory(runtime)
            if any(
                getattr(route, "application_id", None) != definition.id for route in router.routes
            ):
                raise ValueError("Every business route must be bound to its application module")
            app.include_router(router)
    if any(definition.id == "xy_car_app" for definition in applications.definitions):
        app.include_router(discovery_router())
    if proxy_upstream:
        install_sync_gateway(app, proxy_upstream)

    @app.exception_handler(DsmFailure)
    async def dsm_error(_, error):
        return JSONResponse({"detail": error.code}, error.status)

    @app.exception_handler(jwt.InvalidTokenError)
    async def invalid_token(_, error):
        return JSONResponse({"detail": "session_rejected"}, 401)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(_, error):
        return JSONResponse({"detail": "Invalid request payload"}, 422)

    @app.exception_handler(DBAPIError)
    async def database_failure(_, error):
        code = getattr(error.orig, "sqlstate", None)
        status = 409 if code in {"23505", "23503", "23514"} else 503
        return JSONResponse(
            {"detail": "Write rejected" if status == 409 else "Database unavailable"}, status
        )

    @app.exception_handler(PoolTimeout)
    async def pool_failure(_, error):
        return JSONResponse({"detail": "Database busy"}, 503)

    @app.get("/health")
    def health():
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        return {"status": "ok"}

    @app.get("/health/details")
    def health_details():
        database = "ready"
        try:
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
        except (DBAPIError, PoolTimeout):
            database = "unavailable"
        components = {name: check() for name, check in runtime.health_checks.items()}
        ready = database == "ready" and all(
            item["status"] in {"ready", "disabled"} for item in components.values()
        )
        return JSONResponse(
            {
                "status": "ok" if ready else "degraded",
                "database": database,
                "components": components,
            },
            status_code=200 if ready else 503,
        )

    @app.get("/.well-known/jwks.json")
    def jwks():
        return {"keys": [authority.jwk]}

    return app


def from_environment() -> FastAPI:
    key = (
        base64.b64decode(os.environ["APP_DATA_SIGNING_KEY_B64"], validate=True)
        if "APP_DATA_SIGNING_KEY_B64" in os.environ
        else Path(os.environ["APP_DATA_SIGNING_KEY"]).read_bytes()
    )
    authority = TokenAuthority(key, os.environ["APP_DATA_ISSUER"])
    engine = make_engine(database_url())
    applications = installed_applications()
    mode = os.environ.get("APP_DATA_AUTH_MODE", "dsm")
    if mode == "dsm":
        provider = DsmProvider(
            os.environ["APP_DATA_DSM_ORIGIN"],
            identity_origin=os.environ.get("APP_DATA_DSM_IDENTITY_ORIGIN"),
            verify=os.environ.get("APP_DATA_DSM_CA") or True,
        )
        sessions = SessionManager(engine, authority, provider, key, applications=applications)
    elif mode == "probe" and authority.issuer == "local-sync-probe":
        sessions = None
    else:
        raise ValueError("Unsupported authentication mode")
    return create_app(
        engine,
        authority,
        os.environ["APP_DATA_SYNC_ENDPOINT"],
        dispose_engine=True,
        sessions=sessions,
        applications=applications,
        database_wait_seconds=None,
        application_settings=applications.settings_from_environment(os.environ),
        proxy_upstream=os.environ.get("APP_DATA_POWERSYNC_UPSTREAM"),
        allowed_origins=[
            v.strip()
            for v in os.environ.get("APP_DATA_ALLOWED_ORIGINS", "").split(",")
            if v.strip()
        ],
        trusted_proxies=tuple(
            value.strip()
            for value in os.environ.get("APP_DATA_TRUSTED_PROXIES", "").split(",")
            if value.strip()
        ),
    )
