import asyncio
import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from http_helpers import serving, until
from psycopg import Connection, sql
from sqlalchemy.engine import make_url
from test_board_agent_runtime import model_stream
from test_sessions import authenticated as authenticated_fixture

from app_data_service.api import create_app
from app_data_service.dependencies import (
    RequestScope,
    application_router,
    identity,
    request_application,
)
from app_data_service.modules.board_game_agent import agent_http, agent_runtime
from app_data_service.modules.board_game_agent.agent_checkpoint import setup_checkpoint_database

PATH = "/v1/apps/board_game_agent/ai/agent"


@pytest.fixture(name="accounts")
def account_fixture(db):
    yield from authenticated_fixture.__wrapped__(db)


def body(run, *, thread="thread", navigation=False, model="test-model"):
    payload = {
        "threadId": thread,
        "runId": run,
        "messages": [{"id": run, "role": "user", "content": "fixture"}],
        "tools": [{"name": "open_rankings", "description": "fixture", "parameters": {}}]
        if navigation
        else [],
    }
    if model is not None:
        payload["options"] = {"model": model}
    return payload


def resume(run, interrupt_id, *, thread="thread"):
    return {
        "threadId": thread,
        "runId": run,
        "messages": [],
        "resume": [
            {
                "interruptId": interrupt_id,
                "status": "resolved",
                "payload": {"status": "opened"},
            }
        ],
    }


def events(response):
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


@asynccontextmanager
async def endpoint(monkeypatch, provider):
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "fixture")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://provider.invalid/v1")
    model = agent_runtime.loomex_model
    app = FastAPI()
    app.dependency_overrides[request_application] = lambda: "board_game_agent"
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as upstream:

        async def fallback_default(*_args, **_kwargs):
            return "test-model"

        monkeypatch.setattr(agent_http, "loomex_model", lambda _: model(upstream))
        monkeypatch.setattr(agent_http, "resolve_default_model", fallback_default)
        service = agent_http.AgentService(None)
        router = application_router("board_game_agent", lifespan=service.lifespan)
        service.install(router, PATH)
        app.include_router(router)

        def authenticated(request: Request):
            user = request.headers.get("authorization")
            if not user:
                raise HTTPException(401)
            return RequestScope(user, "board_game_agent", "session")

        app.dependency_overrides[identity] = authenticated
        app.dependency_overrides[agent_http._agent_identity] = authenticated
        async with app.router.lifespan_context(app), serving(app) as url:
            async with httpx.AsyncClient(
                base_url=url, headers={"authorization": "alice"}, trust_env=False
            ) as client:
                yield client, service


def navigation_stream():
    response = model_stream({})
    response.read()
    return httpx.Response(
        200,
        headers=response.headers,
        content=response.content.replace(b"get_favorite_rankings", b"open_rankings"),
    )


def test_agui_stream_tool_and_resume(monkeypatch):
    requests = []

    def provider(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return next(responses)

    responses = iter(
        [
            model_stream({"limit": 1, "locale": "en"}),
            model_stream(["First ", "is Cabo."]),
            navigation_stream(),
            model_stream(["Rankings opened."]),
            navigation_stream(),
            model_stream(error="private provider diagnostics"),
        ]
    )
    monkeypatch.setattr(agent_runtime, "read_favorite_rankings", lambda *_: {"items": ["Cabo"]})

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            assert (await client.get(PATH + "/health")).json()["status"] == "ready"
            assert (
                await client.post(PATH, json=body("missing"), headers={"authorization": ""})
            ).status_code == 401
            response = await client.post(PATH, json=body("read"))
            assert response.headers["content-type"].startswith("text/event-stream")
            read = events(response)
            kinds = [event["type"] for event in read]
            assert kinds[0] == "RUN_STARTED" and kinds[-1] == "RUN_FINISHED", read
            assert {
                "TOOL_CALL_START",
                "TOOL_CALL_ARGS",
                "TOOL_CALL_END",
                "TOOL_CALL_RESULT",
                "TEXT_MESSAGE_START",
                "TEXT_MESSAGE_CONTENT",
                "TEXT_MESSAGE_END",
            } <= set(kinds), read
            assert (await client.post(PATH, json=body("read"))).status_code == 409

            payload = body("navigation", navigation=True)
            paused = events(await client.post(PATH, json=payload))
            outcome = paused[-1]["outcome"]
            assert outcome["type"] == "interrupt"
            pending = outcome["interrupts"][0]
            assert pending["reason"] == "client_tool"
            assert pending["toolCallId"] == next(
                e["toolCallId"] for e in paused if e["type"] == "TOOL_CALL_START"
            )
            assert (await client.post(PATH, json=resume("bad", "wrong"))).status_code == 409
            assert (
                await client.post(
                    PATH, json=resume("foreign", pending["id"]), headers={"authorization": "bob"}
                )
            ).status_code == 404
            result = resume("continued", pending["id"])
            resumed = events(await client.post(PATH, json=result))
            assert resumed[-1]["type"] == "RUN_FINISHED"
            assert "Rankings opened." in str(resumed)
            assert events(await client.post(PATH, json=result))[-1]["type"] == "RUN_FINISHED"

            paused_again = events(await client.post(PATH, json=body("stop", navigation=True)))
            pending_id = paused_again[-1]["outcome"]["interrupts"][0]["id"]
            assert (await client.post(PATH + "/thread/runs/stop/cancel")).status_code == 204
            assert (await client.post(PATH, json=resume("late", pending_id))).status_code == 409
            failure = events(await client.post(PATH, json=body("failed", thread="new-thread")))
            assert failure[-1]["type"] == "RUN_ERROR"
            assert failure[-1]["code"] == "agent_run_failed"
            assert "private provider diagnostics" not in str(failure)

    asyncio.run(scenario())
    assert [tool["name"] for tool in requests[0]["tools"]] == ["get_favorite_rankings"]
    assert any(
        item["type"] == "function_call_output" and "opened" in item["output"]
        for item in requests[3]["input"]
    )


def test_multiple_client_tools_resume_with_server_owned_definitions(monkeypatch):
    requests = []
    responses = iter(
        [
            model_stream({"players": 4}, tool="list_favorites", call_id="find"),
            model_stream(
                {"page": "game_detail", "game_id": "cabo"}, tool="navigate_to_page", call_id="open"
            ),
            model_stream(["Opened Cabo."]),
        ]
    )

    def provider(request):
        requests.append(json.loads(request.content))
        return next(responses)

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            payload = body("find")
            payload["tools"] = [
                {"name": name, "description": "ignored client description", "parameters": {}}
                for name in ("list_favorites", "navigate_to_page")
            ]
            first = events(await client.post(PATH, json=payload))[-1]
            item = first["outcome"]["interrupts"][0]
            raw = item["metadata"]["langgraph"]["raw"]
            assert raw["tool"] == "list_favorites"
            assert raw["arguments"]["players"] == 4
            malformed = resume("bad-receipt", item["id"])
            assert (await client.post(PATH, json=malformed)).status_code == 422
            result = resume("after-favorites", item["id"])
            result["resume"][0]["payload"] = {
                "status": "succeeded",
                "code": "data_read",
                "data": {"game_id": "cabo"},
            }
            second = events(await client.post(PATH, json=result))[-1]
            item = second["outcome"]["interrupts"][0]
            assert item["metadata"]["langgraph"]["raw"]["tool"] == "navigate_to_page"
            result = resume("after-navigation", item["id"])
            result["resume"][0]["payload"] = {"status": "succeeded", "code": "opened"}
            final = events(await client.post(PATH, json=result))
            assert final[-1]["type"] == "RUN_FINISHED"
            assert "Opened Cabo." in str(final)

    asyncio.run(scenario())
    for request in requests:
        assert {tool["name"] for tool in request["tools"]} == {
            "get_favorite_rankings",
            "list_favorites",
            "navigate_to_page",
        }
        assert "ignored client description" not in str(request["tools"])
    assert "data_read" in str(requests[1]["input"])


def test_postgres_checkpoint_survives_restart_and_isolates_threads(db, monkeypatch):
    database = "agent_test_" + uuid4().hex

    def dsn(role):
        return (
            make_url(db.urls[role])
            .set(drivername="postgresql", database=database if role != "admin" else None)
            .render_as_string(hide_password=False)
        )

    monkeypatch.setenv("APP_DATA_BOARD_AGENT_CHECKPOINT_DSN", dsn("runtime"))
    payloads = []
    responses = iter(
        [
            model_stream(["Remember Cabo."]),
            navigation_stream(),
            model_stream(["Opened."]),
            model_stream(["Cabo."]),
        ]
    )

    def provider(request):
        payloads.append(json.loads(request.content))
        return next(responses)

    async def scenario():
        setup_checkpoint_database(dsn("migrator"), "app_runtime")
        async with endpoint(monkeypatch, provider) as (client, service):
            assert (await client.get(PATH + "/health")).json()["checkpoint"] == "postgres"
            await service.storage.connection.close()
            assert (await client.get(PATH + "/health")).json()["checkpoint"] == "postgres"
            assert (
                events(await client.post(PATH, json=body("remember")))[-1]["type"] == "RUN_FINISHED"
            )
            outcome = events(await client.post(PATH, json=body("pause", navigation=True)))[-1]
            pending = outcome["outcome"]["interrupts"][0]["id"]
            assert service.threads["thread"].pending == pending

        async with endpoint(monkeypatch, provider) as (client, service):
            result = resume("resume", pending)
            assert (
                await client.post(PATH, json=result, headers={"authorization": "bob"})
            ).status_code == 404
            assert events(await client.post(PATH, json=result))[-1]["type"] == "RUN_FINISHED"
            assert events(await client.post(PATH, json=result))[-1]["type"] == "RUN_FINISHED"
            assert (
                events(await client.post(PATH, json=body("follow-up")))[-1]["type"]
                == "RUN_FINISHED"
            )
            assert (
                await client.delete(PATH + "/thread", headers={"authorization": "bob"})
            ).status_code == 404
            assert (await client.delete(PATH + "/thread")).status_code == 204
            assert not await service.saver.aget_tuple({"configurable": {"thread_id": "thread"}})
            service.threads["thread"].touched = 0
            await service._save("thread", service.threads["thread"])

        async with endpoint(monkeypatch, provider) as (client, service):
            assert "thread" not in service.threads
            assert not await service.saver.aget_tuple({"configurable": {"thread_id": "thread"}})
            assert (await client.post(PATH, json=resume("late", pending))).status_code == 409

    with Connection.connect(dsn("admin"), dbname="postgres", autocommit=True) as connection:
        name = sql.Identifier(database)
        connection.execute(sql.SQL("CREATE DATABASE {} OWNER app_migrator").format(name))
        try:
            connection.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(name))
            connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO app_runtime").format(name))
            asyncio.run(
                scenario(), loop_factory=asyncio.SelectorEventLoop if os.name == "nt" else None
            )
        finally:
            connection.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))
    assert "Remember Cabo." in json.dumps(payloads[-1]["input"])
    assert any(
        item["type"] == "function_call_output" and "opened" in item["output"]
        for item in payloads[2]["input"]
    )


def test_agui_disconnect_and_cancel_release_active_run(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def provider(_request):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            async with client.stream("POST", PATH, json=body("disconnect")) as response:
                assert response.status_code == 200
                await asyncio.wait_for(started.wait(), 4)
                assert (await client.post(PATH, json=body("concurrent"))).status_code == 409
            await asyncio.wait_for(cancelled.wait(), 4)
            await until(lambda: service.threads["thread"].active is None)
            started.clear()
            cancelled.clear()
            async with client.stream("POST", PATH, json=body("cancel", thread="other")) as response:
                assert response.status_code == 200
                await asyncio.wait_for(started.wait(), 4)
                assert (await client.post(PATH + "/other/runs/cancel/cancel")).status_code == 204
                await asyncio.wait_for(cancelled.wait(), 4)
            await until(lambda: service.threads["other"].active is None)
            started.clear()
            cancelled.clear()
            monkeypatch.setattr(agent_http, "RUN_TIMEOUT_SECONDS", 0.3)
            timed_out = events(await client.post(PATH, json=body("timeout", thread="deadline")))
            assert timed_out[-1]["code"] == "agent_timeout"
            assert started.is_set()
            await asyncio.wait_for(cancelled.wait(), 4)
            await until(lambda: service.threads["deadline"].active is None)

    asyncio.run(scenario())


def test_agui_real_application_bearer_and_browser_csrf(db, accounts, monkeypatch):
    _, _, authority, manager = accounts
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "fixture")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://provider.invalid/v1")
    model = agent_runtime.loomex_model
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: model_stream(["Ready."])))
    monkeypatch.setattr(agent_http, "loomex_model", lambda _: model(upstream))
    origin = "https://games.test"
    app = create_app(
        db.runtime,
        authority,
        origin + "/powersync",
        sessions=manager,
        application_settings={"board_game_agent": {"browser_origin": origin}},
    )
    auth = PATH.split("/ai/")[0] + "/auth"
    with TestClient(app, base_url=origin, headers={"origin": origin}) as client:
        try:
            assert client.post(PATH, json=body("unauthenticated")).status_code == 401
            assert client.get(PATH + "/models").status_code == 401
            assert client.get(PATH.replace("/agent", "/loomex/v1/models")).status_code == 404
            paths = client.get("/openapi.json").json()["paths"]
            assert PATH + "/models" in paths
            assert not any("/ai/loomex/" in path for path in paths)
            boot = client.post(auth + "/browser/bootstrap", json={})
            client.headers["X-CSRF-Token"] = boot.json()["csrf_token"]
            login = client.post(
                auth + "/browser/login", json={"account": "alice", "password": "fixture"}
            )
            assert login.status_code == 200, login.text
            token = {"Authorization": "Bearer " + login.json()["access_token"]}
            assert client.get(PATH + "/health", headers=token).json()["status"] == "ready"
            assert events(client.post(PATH, json=body("cookie")))[-1]["type"] == "RUN_FINISHED"
            csrf = client.headers.pop("X-CSRF-Token")
            assert client.post(PATH, json=body("no-csrf")).status_code == 403
            assert (
                events(client.post(PATH, json=body("bearer"), headers=token))[-1]["type"]
                == "RUN_FINISHED"
            )
            client.headers["X-CSRF-Token"] = csrf
            assert client.post(auth + "/browser/logout", json={}).status_code == 200
            assert client.post(PATH, json=body("revoked"), headers=token).status_code == 401
        finally:
            client.portal.call(upstream.aclose)


def test_last_turn_can_resume_and_cancel_preserves_previous_checkpoint(monkeypatch):
    responses = iter(
        [
            model_stream(["Remember Cabo."]),
            navigation_stream(),
            navigation_stream(),
            model_stream(["Cabo is still here."]),
        ]
    )
    calls = []

    def provider(request):
        calls.append(json.loads(request.content))
        return next(responses)

    async def scenario():
        monkeypatch.setattr(agent_http, "MAX_TURNS_PER_THREAD", 3)
        async with endpoint(monkeypatch, provider) as (client, service):
            request = body("first")
            request["options"] = {"model": "gpt-6.1-terra", "effort": "medium", "tier": "fast"}
            assert events(await client.post(PATH, json=request))[-1]["type"] == "RUN_FINISHED"
            checkpoint = service.threads["thread"].committed_checkpoint
            paused = await client.post(PATH, json=body("second", navigation=True))
            assert events(paused)[-1]["outcome"]["type"] == "interrupt"
            assert (await client.post(PATH + "/thread/runs/second/cancel")).status_code == 204
            assert service.threads["thread"].committed_checkpoint == checkpoint
            paused = await client.post(PATH, json=body("third", navigation=True))
            pending = events(paused)[-1]["outcome"]["interrupts"][0]["id"]
            assert (await client.get(PATH + "/thread")).json()["state"] == "waiting"
            assert (
                await client.get(PATH + "/thread", headers={"authorization": "bob"})
            ).status_code == 404
            done = events(await client.post(PATH, json=resume("resume-last", pending)))
            assert done[-1]["type"] == "RUN_FINISHED"
            assert (await client.get(PATH + "/thread")).json()["text"] == "Cabo is still here."
            assert (await client.post(PATH, json=body("fourth"))).json()[
                "detail"
            ] == "agent_thread_limit"
        assert calls[0]["model"] == "gpt-6.1-terra"
        assert calls[0]["reasoning"]["effort"] == "medium"
        assert calls[0]["service_tier"] == "fast"
        assert "Remember Cabo." in str(calls[-1]["input"])

    asyncio.run(scenario())


def test_client_supplied_rule_context_is_rejected(monkeypatch):
    async def scenario():
        async with endpoint(monkeypatch, lambda _: model_stream(["unused"])) as (client, service):
            req = body("indexed")
            req["options"] = {"indexed_context": "Caller provided evidence"}
            response = await client.post(PATH, json=req)
            assert response.status_code == 422
            assert not service.threads

    asyncio.run(scenario())


def _evidence_fixture(*_):
    return {
        "revision": 7,
        "groups": [{"id": "first/base", "ruleset_id": "first", "expansion_ids": []}],
        "official_matches": [{"chunkId": "setup", "evidenceId": "E01", "evidenceIds": ["E01"]}],
        "community_matches": [],
        "web_matches": [],
        "related_notes": [],
        "potential_conflicts": [],
        "citations": [
            {
                "evidenceId": "E01",
                "sourceAuthority": "official",
                "publicationRevision": 7,
                "group": "first/base",
                "title": "Example rulebook",
            }
        ],
    }


@pytest.mark.parametrize("mode", ["official_only", "library_all", "smart_supplement"])
def test_rule_confirmation_emits_only_adopted_evidence_and_guarded_text(monkeypatch, mode):
    from app_data_service.modules.board_game_agent import rule_search

    monkeypatch.setattr(rule_search, "search", _evidence_fixture)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 7)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)
    sent = []
    evidence_ids = []

    def provider(request):
        payload = json.loads(request.content)
        sent.append(payload)
        if len(sent) == 1:
            return model_stream({"query": "setup"}, tool="search_game_rules")
        if len(sent) == 2:
            tool_output = next(
                item for item in payload["input"] if item["type"] == "function_call_output"
            )
            citation = json.loads(tool_output["output"])["data"]["citations"][0]
            evidence_ids.append(citation["evidenceId"])
            return model_stream(["unconfirmed draft"])
        if len(sent) == 3:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": evidence_ids * 2},
                tool="finalize_rule_evidence",
                call_id="call_2",
            )
        return model_stream(["confirmed answer"])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            command = body("rules")
            command["options"] = {
                "edition_id": "first",
                "answer_mode": mode,
                "model": "gpt-6.1-terra",
                "effort": "medium",
                "tier": "fast",
                "enabled_expansion_ids": ["a"],
            }
            stream = events(await client.post(PATH, json=command))
            assert stream[-1]["type"] == "RUN_FINISHED", stream
            assert not any("unconfirmed draft" in str(event) for event in stream)
            assert [e["delta"] for e in stream if e["type"] == "TEXT_MESSAGE_CONTENT"] == [
                "confirmed answer"
            ]
            calls = {
                e["toolCallId"]: e["toolCallName"] for e in stream if e["type"] == "TOOL_CALL_START"
            }
            assert calls["call_2"] == "finalize_rule_evidence"
            receipt = next(
                e for e in stream if e["type"] == "TOOL_CALL_RESULT" and e["toolCallId"] == "call_2"
            )
            assert json.loads(receipt["content"])["data"]["usedEvidenceIds"] == evidence_ids
            status = (await client.get(PATH + "/thread")).json()
            assert status["answerStatus"] == "answered" and status["publicationRevision"] == 7
            assert status["usedEvidenceIds"] == evidence_ids and len(status["citations"]) == 1
        tool_names = {t["name"] for t in sent[0]["tools"]}
        assert ("web_search_rules" in tool_names) == (mode == "smart_supplement")
        for tool in sent[0]["tools"]:
            if tool["name"] in ("get_rule_toc", "search_game_rules", "read_rule_sections"):
                assert "edition_id" not in tool["parameters"]["properties"]
        assert sent[0]["model"] == "gpt-6.1-terra" and sent[0]["service_tier"] == "fast"
        assert sent[0]["reasoning"]["effort"] == "medium"
        assert [t["name"] for t in sent[2]["tools"]] == ["finalize_rule_evidence"]
        assert sent[2].get("tool_choice") in (None, "auto")
        assert not sent[-1].get("tools")

    asyncio.run(scenario())


def test_rule_confirmation_single_repair_and_no_results_on_failure(monkeypatch):
    from app_data_service.modules.board_game_agent import rule_search

    monkeypatch.setattr(rule_search, "search", _evidence_fixture)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 7)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)
    responses = iter(
        [
            model_stream({"query": "setup"}, tool="search_game_rules"),
            model_stream(
                {"answer_status": "answered", "used_evidence_ids": ["E09"]},
                tool="finalize_rule_evidence",
                call_id="call_2",
            ),
            model_stream(["skipped confirmation"]),
        ]
    )

    async def scenario():
        async with endpoint(monkeypatch, lambda _: next(responses)) as (client, _):
            command = body("rules")
            command["options"] = {"edition_id": "first"}
            stream = events(await client.post(PATH, json=command))
            assert stream[-1]["type"] == "RUN_FINISHED", stream
            assert "skipped confirmation" not in json.dumps(stream)
            status = (await client.get(PATH + "/thread")).json()
            assert status["evidenceError"] == "rule_evidence_validation_failed"
            assert not status["citations"] and not status["answerStatus"]

    asyncio.run(scenario())


def test_rule_candidates_survive_client_interrupt_and_replay(monkeypatch):
    from app_data_service.modules.board_game_agent import rule_search

    monkeypatch.setattr(rule_search, "search", _evidence_fixture)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 7)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)
    calls = []
    selected = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            return model_stream({"query": "setup"}, tool="search_game_rules")
        if len(calls) == 2:
            selected.append(
                next(
                    json.loads(item["output"])["data"]["citations"][0]["evidenceId"]
                    for item in payload["input"]
                    if item["type"] == "function_call_output"
                )
            )
            return model_stream({}, tool="open_rankings", call_id="nav_1")
        if len(calls) == 3:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": selected},
                tool="finalize_rule_evidence",
                call_id="final_1",
            )
        return model_stream(["Ruling after navigation."])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            command = body("rules", navigation=True)
            command["options"] = {"edition_id": "first"}
            first = events(await client.post(PATH, json=command))
            assert first[-1]["type"] == "RUN_FINISHED", first
            paused = (await client.get(PATH + "/thread")).json()
            assert paused["state"] == "waiting"
            continuation = resume("resume", paused["interrupt"]["id"])
            second = events(await client.post(PATH, json=continuation))
            assert second[-1]["type"] == "RUN_FINISHED", second
            completed = (await client.get(PATH + "/thread")).json()
            assert completed["usedEvidenceIds"] == selected
            assert completed["publicationRevision"] == 7
            assert completed["text"] == "Ruling after navigation."
            assert len(calls) == 4
            retry = events(await client.post(PATH, json=continuation))
            assert retry[-1]["type"] == "RUN_FINISHED"
            recorded = next(e for e in retry if e["type"] == "TOOL_CALL_RESULT")
            assert recorded["toolCallId"] == completed["finalizeCallId"] == "final_1"
            assert json.loads(recorded["content"])["data"]["usedEvidenceIds"] == selected
            assert len(calls) == 4
            assert (await client.get(PATH + "/thread")).json() == completed

    asyncio.run(scenario())


def test_deleted_threads_do_not_block_new_threads(monkeypatch):
    monkeypatch.setattr(agent_http, "MAX_THREADS", 1)

    async def scenario():
        async with endpoint(monkeypatch, lambda _: model_stream(["Fixture."])) as (client, _):
            first = await client.post(PATH, json=body("one", thread="old"))
            assert events(first)[-1]["type"] == "RUN_FINISHED"
            assert (await client.post(PATH, json=body("two", thread="new"))).status_code == 503
            assert (await client.delete(PATH + "/old")).status_code == 204
            assert (await client.post(PATH, json=body("late", thread="old"))).status_code == 410
            second = await client.post(PATH, json=body("two", thread="new"))
            assert events(second)[-1]["type"] == "RUN_FINISHED"

    asyncio.run(scenario())


def test_web_search_env_toggle_hides_tool_in_smart_supplement(monkeypatch):
    monkeypatch.setenv("APP_DATA_AI_WEB_SEARCH_ENABLED", "false")
    sent = []

    def provider(request):
        sent.append(json.loads(request.content))
        return model_stream(["No web search offered."])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            command = body("rules")
            command["options"] = {"edition_id": "first", "answer_mode": "smart_supplement"}
            stream = events(await client.post(PATH, json=command))
            assert stream[-1]["type"] == "RUN_FINISHED", stream
        tool_names = {t["name"] for t in sent[0]["tools"]}
        assert "search_game_rules" in tool_names
        assert "web_search_rules" not in tool_names

    asyncio.run(scenario())


def test_restricted_archive_refusal_finalizes_as_insufficient(monkeypatch):
    from app_data_service.modules.board_game_agent import rule_search

    monkeypatch.setattr(rule_search, "search", _evidence_fixture)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 7)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)
    sent = []

    def provider(request):
        sent.append(json.loads(request.content))
        if len(sent) == 1:
            return model_stream({"query": "archive snapshot"}, tool="search_game_rules")
        if len(sent) == 2:
            return model_stream(
                {"answer_status": "insufficient", "used_evidence_ids": []},
                tool="finalize_rule_evidence",
                call_id="call_refuse",
            )
        return model_stream(["Internal archive snapshots are not available."])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            command = body("archive")
            command["options"] = {"edition_id": "first", "answer_mode": "library_all"}
            stream = events(await client.post(PATH, json=command))
            assert stream[-1]["type"] == "RUN_FINISHED", stream
            status = (await client.get(PATH + "/thread")).json()
            assert status["answerStatus"] == "insufficient"
            assert status["citations"] == []
            assert status["usedEvidenceIds"] == []
        system_text = next(item["content"] for item in sent[0]["input"] if item["role"] == "system")
        assert "private archive snapshots" in system_text
        assert "answer_status='conflict'" in system_text

    asyncio.run(scenario())


def test_agent_resolves_default_model_dynamically_and_rejects_empty_catalog(monkeypatch):
    from types import SimpleNamespace

    from app_data_service.ai import provider as ai_provider

    catalog = ["custom-first-model", "custom-second-model"]
    seen_models = []

    def handle(request):
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": item} for item in catalog]})
        payload = json.loads(request.content)
        seen_models.append(payload["model"])
        return model_stream(["Dynamic reply."])

    real_resolve = ai_provider.resolve_default_model

    async def scenario():
        async with endpoint(monkeypatch, handle) as (client, _):
            monkeypatch.setattr(agent_http, "resolve_default_model", real_resolve)
            monkeypatch.setattr(
                ai_provider,
                "httpx",
                SimpleNamespace(
                    AsyncClient=lambda **kw: httpx.AsyncClient(
                        transport=httpx.MockTransport(handle), **kw
                    ),
                    HTTPError=httpx.HTTPError,
                ),
            )
            response = await client.post(PATH, json=body("dyn-1", model=None))
            assert response.status_code == 200, response.text
            stream = events(response)
            assert stream[-1]["type"] == "RUN_FINISHED", stream
            assert seen_models == ["custom-first-model"]
            catalog.clear()
            empty = await client.post(PATH, json=body("dyn-2", thread="empty", model=None))
            assert empty.status_code == 503
            assert empty.json()["detail"] == "agent_model_not_configured"
            invalid = await client.post(PATH, json=body("dyn-3", thread="bad", model="bad model"))
            assert invalid.status_code == 422

    asyncio.run(scenario())


@pytest.mark.parametrize("edition", [None, "first"])
def test_global_search_with_or_without_game(monkeypatch, edition):
    from app_data_service.modules.board_game_agent import rule_agent

    monkeypatch.setenv("APP_DATA_AI_WEB_SEARCH_ENABLED", "true")
    queries = []

    async def search(client, provider, prompt, model):
        queries.append(prompt)
        return "News", [("https://example.org/news", "Source")]

    monkeypatch.setattr(rule_agent, "search_public_web", search)
    requests = []

    def provider(request):
        requests.append(json.loads(request.content))
        if len(requests) <= 3:
            return model_stream(
                {"query": "public news"},
                tool="general_web_search",
                call_id=f"search_{len(requests)}",
            )
        return model_stream(["News summary"])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            payload = body("globalsearch")
            payload["options"].update(
                assistant_scope="global",
                answer_mode="smart_supplement",
                force_web_search=True,
                edition_id=edition,
            )
            stream = events(await client.post(PATH, json=payload))
            assert stream[-1]["type"] == "RUN_FINISHED", stream
            assert len(queries) == 3
            assert all("fixture" not in q and "public news" in q for q in queries)
            assert [t["name"] for t in requests[0]["tools"]] == ["general_web_search"]
            names = {t["name"] for t in requests[1]["tools"]}
            assert ("web_search_rules" in names) == bool(edition)
            assert "general_web_search" in names
            assert not any(t["name"] == "general_web_search" for t in requests[-1].get("tools", []))
            assert "https://example.org/news" in str(stream)
            result = next(iter(service.threads.values())).result
            assert result["answerStatus"] is None and not result["citations"]
            assert len(result["webSources"]) == 1 and result["text"] == "News summary"
            recovered = (await client.get(PATH + "/thread")).json()
            assert "https://example.org/news" in str(recovered)
            assert len(queries) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "scope,mode,enabled",
    [
        ("game", "smart_supplement", True),
        ("global", "library_all", True),
        ("global", "official_only", True),
        ("global", "smart_supplement", False),
    ],
)
def test_general_web_scope(monkeypatch, scope, mode, enabled):
    monkeypatch.setenv("APP_DATA_AI_WEB_SEARCH_ENABLED", str(enabled))
    sent = []

    def provider(request):
        sent.append(json.loads(request.content))
        return model_stream(["Fixture"])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            payload = body("scope")
            payload["options"].update(assistant_scope=scope, answer_mode=mode, edition_id="first")
            stream = events(await client.post(PATH, json=payload))
            assert stream[-1]["type"] == "RUN_FINISHED", stream
            names = {t["name"] for t in sent[0]["tools"]}
            assert "general_web_search" not in names
            if enabled:
                payload["options"]["force_web_search"] = True
                assert (await client.post(PATH, json=payload)).status_code == 422
            assert ("web_search_rules" in names) == (enabled and mode == "smart_supplement")

    asyncio.run(scenario())
