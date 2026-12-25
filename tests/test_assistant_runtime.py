"""The reusable runtime serves independent apps, including one shared checkpoint DB."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from http_helpers import serving, until
from psycopg import Connection, sql
from sqlalchemy.engine import make_url

from app_data_service.ai import runtime
from app_data_service.ai.checkpoint import PostgresThreads, setup_checkpoint_database
from app_data_service.ai.provider import ProviderSettings
from app_data_service.ai.transport import agent_identity
from app_data_service.dependencies import (
    RequestScope,
    application_router,
    identity,
    request_application,
)

APPS = ("assistant_one", "assistant_two")


def path(app=APPS[0]):
    return f"/v1/apps/{app}/ai/agent"


def body(run="run", *, prompt="Remember the setting", model="test-model", **context):
    if model is not None:
        context = {"model": model, **context}
    return {
        "threadId": "thread",
        "runId": run,
        "messages": [{"id": run + "-question", "role": "user", "content": prompt}],
        "forwardedProps": context,
    }


def events(response):
    assert response.status_code == 200, response.text
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


def run_scenario(scenario):
    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop if os.name == "nt" else None)


@asynccontextmanager
async def endpoint(monkeypatch, output, *, dsn=None):
    monkeypatch.setenv("APP_DATA_AI_API_KEY", "private-provider-fixture")
    monkeypatch.setenv("APP_DATA_AI_BASE_URL", "https://provider.invalid/v1")
    monkeypatch.delenv("APP_DATA_BOARD_AGENT_CHECKPOINT_DSN", raising=False)
    if dsn:
        monkeypatch.setenv("APP_DATA_AI_CHECKPOINT_DSN", dsn)
    else:
        monkeypatch.delenv("APP_DATA_AI_CHECKPOINT_DSN", raising=False)
    monkeypatch.setattr(runtime, "model_output", output)
    app = FastAPI()

    def owner(request: Request):
        return request.scope["route"].application_id

    def authenticated(request: Request):
        user = request.headers.get("authorization")
        if not user:
            raise HTTPException(401)
        return RequestScope(user, owner(request), "session")

    app.dependency_overrides[request_application] = owner
    app.dependency_overrides[agent_identity] = authenticated
    app.dependency_overrides[identity] = authenticated
    services = {}
    for app_id in APPS:
        profile = runtime.AssistantProfile(
            app_id,
            instructions=lambda context, app_id=app_id: "Assistant for " + app_id,
        )
        service = services[app_id] = runtime.AssistantService(profile)
        router = application_router(app_id, lifespan=service.lifespan)
        service.install(router, path(app_id))
        app.include_router(router)
    async with app.router.lifespan_context(app), serving(app) as origin:
        async with httpx.AsyncClient(
            base_url=origin, headers={"authorization": "alice"}, trust_env=False, timeout=10
        ) as client:
            yield client, services


def test_runtime_reuses_completed_results_and_isolates_app_and_user(monkeypatch, caplog):
    calls = []

    async def output(settings, model, context, instructions, messages):
        calls.append((instructions, messages))
        assert settings.max_output_tokens == 4096
        yield "Saved answer"

    async def scenario():
        async with endpoint(monkeypatch, output) as (client, _services):
            for app in APPS:
                health = (await client.get(path(app) + "/health")).json()
                assert health == {
                    "status": "ready",
                    "checkpoint": "memory",
                    "run_protocol": 1,
                    "max_output_tokens": 4096,
                }
                result = events(await client.post(path(app), json=body()))
                assert result[-1]["type"] == "RUN_FINISHED"
                replay = events(await client.post(path(app), json=body()))
                assert replay[-1]["type"] == "RUN_FINISHED"
                assert any(item.get("name") == "reconnect" for item in replay)
                retried = {**body(), "runId": "new-run-same-question"}
                assert (
                    events(await client.post(path(app), json=retried))[-1]["type"] == "RUN_FINISHED"
                )
                assert (
                    await client.post(path(app), json=body(prompt="changed"))
                ).status_code == 409
                current = (await client.get(path(app) + "/thread/runs/run")).json()
                assert current["state"] == "completed" and current["text"] == "Saved answer"
                assert (
                    await client.get(path(app) + "/thread", headers={"authorization": "bob"})
                ).status_code == 404
            assert len(calls) == 2
            assert calls[0][0] != calls[1][0]
            assert (
                events(await client.post(path(), json=body(), headers={"authorization": "bob"}))[
                    -1
                ]["type"]
                == "RUN_FINISHED"
            )
            assert len(calls) == 3
            assert (await client.delete(path() + "/thread")).status_code == 204
            assert (await client.post(path(), json=body("after-delete"))).status_code == 410
            assert (await client.get(path(APPS[1]) + "/thread")).json()["state"] == "completed"

    with caplog.at_level("INFO"):
        run_scenario(scenario)
    assert "private-provider-fixture" not in caplog.text
    assert "Remember the setting" not in caplog.text


def test_runtime_cancel_disconnect_and_deadline_release_upstream(monkeypatch):
    started, closed = asyncio.Event(), asyncio.Event()
    holding = True

    async def output(*_args):
        if holding:
            try:
                started.set()
                yield "Partial"
                await asyncio.sleep(10)
            finally:
                closed.set()
        else:
            yield "Complete"

    async def scenario():
        nonlocal holding
        async with endpoint(monkeypatch, output) as (client, services):
            async with client.stream("POST", path(), json=body("cancel")):
                await asyncio.wait_for(started.wait(), 4)
                assert (await client.post(path() + "/thread/runs/cancel/cancel")).status_code == 204
                await asyncio.wait_for(closed.wait(), 4)
            await until(lambda: not services[APPS[0]].stops)
            state = (await client.get(path() + "/thread")).json()
            assert state["state"] == "failed" and state["code"] == "assistant_cancelled"
            started.clear()
            closed.clear()
            async with client.stream("POST", path(), json=body("disconnect")):
                await asyncio.wait_for(started.wait(), 4)
            await asyncio.wait_for(closed.wait(), 4)
            await until(lambda: not services[APPS[0]].stops)
            assert (await client.get(path() + "/thread")).json()["code"] == "assistant_interrupted"
            monkeypatch.setattr(runtime, "RUN_TIMEOUT_SECONDS", 0.05)
            result = events(await client.post(path(), json=body("timeout")))
            assert result[-1]["code"] == "assistant_timeout"
            await until(lambda: not services[APPS[0]].stops)
            holding = False
            assert (
                events(await client.post(path(), json=body("after-failure")))[-1]["type"]
                == "RUN_FINISHED"
            )

    run_scenario(scenario)


def test_runtime_preserves_checkpoint_when_terminal_save_fails(monkeypatch):
    async def output(*_args):
        yield "Committed only after storage"

    class FailedStorage:
        async def reconnect(self):
            pass

        async def save(self, _key, thread):
            if thread["runs"][thread["latest"]]["state"] == "completed":
                raise OSError("private storage details")

    async def scenario():
        async with endpoint(monkeypatch, output) as (client, services):
            service = services[APPS[0]]
            assert (
                events(await client.post(path(), json=body("first")))[-1]["type"] == "RUN_FINISHED"
            )
            (key,) = service.threads
            checkpoint = service.threads[key]["checkpoint"].copy()
            service.storage = FailedStorage()
            failed = events(await client.post(path(), json=body("second")))
            assert failed[-1]["type"] == "RUN_ERROR"
            assert service.threads[key]["checkpoint"] == checkpoint
            stored = (await client.get(path() + "/thread")).json()
            assert stored["state"] == "failed"
            assert stored["code"] == failed[-1]["code"] == "assistant_checkpoint_unavailable"
            service.storage = None

    run_scenario(scenario)


def test_shared_postgres_checkpoint_survives_restart_without_cross_app_keys(db, monkeypatch):
    database = "shared_ai_" + uuid4().hex
    payloads = []

    def dsn(role):
        return (
            make_url(db.urls[role])
            .set(drivername="postgresql", database=database if role != "admin" else None)
            .render_as_string(hide_password=False)
        )

    async def output(_settings, _model, _context, instructions, messages):
        payloads.append((instructions, messages))
        yield "Remembered " + instructions

    async def scenario():
        setup_checkpoint_database(dsn("migrator"), "app_runtime")
        async with endpoint(monkeypatch, output, dsn=dsn("runtime")) as (client, services):
            for app in APPS:
                assert (await client.get(path(app) + "/health")).json()["checkpoint"] == "postgres"
                assert (
                    events(await client.post(path(app), json=body()))[-1]["type"] == "RUN_FINISHED"
                )
            async with PostgresThreads.open(dsn("runtime")) as legacy:
                await legacy.save("legacy-thread", {"legacy": True})
                assert await legacy.load() == {"legacy-thread": {"legacy": True}}
            with pytest.raises(ValueError, match="database_busy"):
                async with PostgresThreads.open(dsn("runtime"), namespace=APPS[0]):
                    pass
            with pytest.raises(ValueError, match="database_busy"):
                setup_checkpoint_database(dsn("migrator"), "app_runtime")
            await services[APPS[0]].storage.connection.close()
            assert (await client.get(path() + "/health")).status_code == 200
        async with endpoint(monkeypatch, output, dsn=dsn("runtime")) as (client, _services):
            for app in APPS:
                saved = (await client.get(path(app) + "/thread")).json()
                assert saved["state"] == "completed" and app in saved["text"]
            assert events(await client.post(path(), json=body()))[-1]["type"] == "RUN_FINISHED"
            assert len(payloads) == 2
            assert (
                events(await client.post(path(), json=body("followup", checkpointMode="continue")))[
                    -1
                ]["type"]
                == "RUN_FINISHED"
            )
            assert APPS[0] in json.dumps(payloads[-1][1])
            assert APPS[1] not in json.dumps(payloads[-1][1])

    with Connection.connect(dsn("admin"), dbname="postgres", autocommit=True) as connection:
        name = sql.Identifier(database)
        connection.execute(sql.SQL("CREATE DATABASE {} OWNER app_migrator").format(name))
        try:
            connection.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(name))
            connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO app_runtime").format(name))
            run_scenario(scenario)
        finally:
            connection.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))


def test_common_provider_configuration_preserves_old_deployment_names(monkeypatch):
    monkeypatch.delenv("APP_DATA_AI_API_KEY", raising=False)
    monkeypatch.delenv("APP_DATA_AI_BASE_URL", raising=False)
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "legacy-key")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://legacy.test/v1")
    assert ProviderSettings.from_env().key == "legacy-key"
    monkeypatch.setenv("APP_DATA_AI_API_KEY", "shared-key")
    monkeypatch.setenv("APP_DATA_AI_BASE_URL", "https://shared.test/v1")
    settings = ProviderSettings.from_env()
    assert settings.key == "shared-key" and settings.base_url == "https://shared.test/v1"
    assert settings.max_output_tokens == 4096


def test_configured_checkpoint_failure_does_not_fall_back_to_memory(monkeypatch):
    @asynccontextmanager
    async def unavailable(*_args, **_kwargs):
        raise ValueError("private-database-fixture")
        yield

    async def output(*_args):
        pytest.fail("A configured but unavailable checkpoint must block generation")
        yield

    monkeypatch.setattr(runtime.PostgresThreads, "open", unavailable)

    async def scenario():
        async with endpoint(monkeypatch, output, dsn="private-database-fixture") as (client, _):
            assert (await client.get(path() + "/health")).status_code == 503
            failure = await client.post(path(), json=body())
            assert failure.status_code == 503
            assert "private-database-fixture" not in failure.text

    run_scenario(scenario)


@pytest.mark.parametrize(
    "failure,code",
    [
        (RuntimeError("private-adapter-fixture"), "assistant_run_failed"),
        (HTTPException(503, "assistant_busy"), "assistant_busy"),
    ],
)
def test_adapter_errors_finish_the_run_without_exposing_private_details(monkeypatch, failure, code):
    async def output(*_args):
        raise failure
        yield

    async def scenario():
        async with endpoint(monkeypatch, output) as (client, services):
            result = events(await client.post(path(), json=body()))
            assert result[-1]["type"] == "RUN_ERROR" and result[-1]["code"] == code
            assert "private-adapter-fixture" not in str(result)
            state = (await client.get(path() + "/thread")).json()
            assert state["state"] == "failed" and state["code"] == code
            assert not services[APPS[0]].stops

    run_scenario(scenario)


def test_runtime_provider_errors_log_bounded_metadata_without_changing_codes(monkeypatch, caplog):
    from openai import BadRequestError

    req = httpx.Request("POST", "https://provider.test/v1/responses")
    resp = httpx.Response(400, request=req)
    error = BadRequestError(
        "secret-upstream-body",
        response=resp,
        body={"code": "invalid_model_param", "type": "invalid_request_error"},
    )

    async def output(*_args):
        raise error
        yield

    async def scenario():
        async with endpoint(monkeypatch, output) as (client, _services):
            result = events(await client.post(path(), json=body()))
            assert result[-1]["type"] == "RUN_ERROR"
            assert result[-1]["code"] == "assistant_provider_unavailable"
            assert "secret-upstream-body" not in str(result)

    with caplog.at_level("WARNING", logger=runtime.__name__):
        run_scenario(scenario)
    assert "op=model_output" in caplog.text
    assert "status=400" in caplog.text
    assert "code=invalid_model_param" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "secret-upstream-body" not in caplog.text
