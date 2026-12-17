import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from test_sessions import authenticated as authenticated

from app_data_service import startup
from app_data_service.ai import lifecycle, runtime
from app_data_service.modules.board_game_agent import agent_http as board


def test_database_wait_retries_connection_failure_but_rejects_bad_credentials(monkeypatch):
    attempts = []
    monkeypatch.setattr(startup.time, "sleep", lambda _: None)

    def check():
        attempts.append(1)
        if len(attempts) < 3:
            raise OperationalError(None, None, OSError("unavailable"))
        return "ready"

    assert startup.wait_for_database(check) == "ready"
    assert len(attempts) == 3
    failure = OperationalError(None, None, SimpleNamespace(sqlstate="28P01"))
    with pytest.raises(OperationalError) as caught:
        startup.wait_for_database(lambda: (_ for _ in ()).throw(failure))
    assert caught.value is failure
    failure = OperationalError(None, None, OSError("password authentication failed for fixture"))
    with pytest.raises(OperationalError) as caught:
        startup.wait_for_database(lambda: (_ for _ in ()).throw(failure))
    assert caught.value is failure
    with pytest.raises(OperationalError):
        startup.wait_for_database(
            lambda: (_ for _ in ()).throw(OperationalError(None, None, OSError())), timeout=0
        )


@pytest.mark.parametrize("kind", ["common", "board"])
def test_assistant_recovers_initial_dependency_failure_without_api_restart(monkeypatch, kind):
    monkeypatch.setattr(lifecycle, "RETRY_SECONDS", 0.01)
    monkeypatch.setenv("APP_DATA_AI_API_KEY", "test-key")
    monkeypatch.setenv("APP_DATA_AI_BASE_URL", "http://127.0.0.1:3001/v1")
    monkeypatch.setenv("APP_DATA_AI_CHECKPOINT_DSN", "test-placeholder")
    available = False

    class Storage:
        saver = object()

        async def load(self):
            return {}

        async def reconnect(self):
            pass

    @asynccontextmanager
    async def open_storage(*_args, **_kwargs):
        if not available:
            raise OSError("private fixture")
        yield Storage()

    monkeypatch.setattr(runtime.PostgresThreads, "open", open_storage)
    monkeypatch.setattr(board, "build_agent", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(board, "loomex_model", lambda _: object())

    async def scenario():
        nonlocal available
        service = (
            runtime.AssistantService(runtime.AssistantProfile("review_app", lambda _: "test"))
            if kind == "common"
            else board.AgentService(None)
        )
        async with service.lifespan(None):
            assert service.lifecycle.health()["status"] == "unavailable"
            available = True
            async with asyncio.timeout(2):
                while not service.lifecycle.ready:
                    await asyncio.sleep(0.01)
            assert service.lifecycle.health()["status"] == "ready"
            if kind == "common":
                service._check_ready()
            else:
                assert service.graph is not None
        assert service.lifecycle.task.done()

    asyncio.run(scenario())


def test_cleanup_exception_is_reported_and_retried(monkeypatch):
    monkeypatch.setattr(lifecycle, "RETRY_SECONDS", 0.01)
    monkeypatch.setattr(lifecycle, "CLEANUP_SECONDS", 0)
    calls = 0
    recover = False

    async def initialize(_resources):
        pass

    async def cleanup():
        nonlocal calls
        calls += 1
        if not recover:
            raise TypeError("private fixture")

    async def scenario():
        nonlocal recover
        service = lifecycle.RecoveringService(
            "test", initialize, cleanup, lambda: None, lambda: True
        )
        async with service.lifespan():
            async with asyncio.timeout(2):
                while calls == 0:
                    await asyncio.sleep(0.01)
            assert service.health() == {"status": "unavailable", "error": "TypeError"}
            recover = True
            async with asyncio.timeout(2):
                while service.health()["status"] != "ready":
                    await asyncio.sleep(0.01)
            assert calls >= 2 and not service.task.done()

    asyncio.run(scenario())


def test_corrupt_checkpoint_contains_failure_and_recovers_after_repair(monkeypatch):
    monkeypatch.setattr(lifecycle, "RETRY_SECONDS", 0.01)
    monkeypatch.setenv("APP_DATA_AI_API_KEY", "test-key")
    monkeypatch.setenv("APP_DATA_AI_BASE_URL", "http://127.0.0.1:3001/v1")
    monkeypatch.setenv("APP_DATA_AI_CHECKPOINT_DSN", "test-placeholder")
    repaired = False

    class Storage:
        async def load(self):
            return {} if repaired else {"thread": {"format": 1, "runs": None}}

    @asynccontextmanager
    async def open_storage(*_args, **_kwargs):
        yield Storage()

    monkeypatch.setattr(runtime.PostgresThreads, "open", open_storage)

    async def scenario():
        nonlocal repaired
        service = runtime.AssistantService(runtime.AssistantProfile("review_app", lambda _: "test"))
        async with service.lifespan(None):
            with pytest.raises(HTTPException):
                service._check_ready()
            assert service.lifecycle.error == "ValueError"
            repaired = True
            async with asyncio.timeout(2):
                while not service.ready:
                    await asyncio.sleep(0.01)
            service._check_ready()

    asyncio.run(scenario())


def test_detailed_health_reports_component_failure(authenticated):
    client, *_ = authenticated
    checks = client.app.state.runtime.health_checks
    checks["fixture"] = lambda: {"status": "unavailable", "error": "TypeError"}
    result = client.get("/health/details")
    assert result.status_code == 503
    assert result.json()["database"] == "ready"
    checks["fixture"] = lambda: {"status": "ready"}
    assert client.get("/health/details").status_code == 200


def test_restored_board_thread_rejects_invalid_timestamp():
    state = board.Thread("owner", 1).snapshot()
    state["touched"] = "invalid"
    with pytest.raises(ValueError, match="checkpoint_fields"):
        board.Thread.restore(state)


def test_real_database_outage_returns_503_then_recovers(authenticated, db):
    from app_data_service.cli import local_config
    from app_data_service.config import make_engine

    client, *_ = authenticated
    name = db.runtime.url.database
    assert name.startswith("app_data_test_") and len(name) == 46
    admin = make_engine(local_config()["urls"]["admin"])
    try:
        assert client.get("/health").status_code == 200
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false')
            connection.exec_driver_sql(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (name,)
            )
        assert client.get("/health").status_code == 503
        assert client.get("/.well-known/jwks.json").status_code == 200
    finally:
        with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.exec_driver_sql(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS true')
        admin.dispose()
    assert client.get("/health").status_code == 200
