"""Stage S4 tests: Bug 04 verified post-confirmation streaming & A/B benchmark."""

import asyncio
import json
from time import monotonic

import httpx
import pytest
from ag_ui.core import (
    EventType,
    MessagesSnapshotEvent,
    RawEvent,
    TextMessageContentEvent,
    TextMessageStartEvent,
    ToolCallStartEvent,
)
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from test_board_agent_http import PATH, body, endpoint, events, resume
from test_board_agent_runtime import model_stream
from test_sessions import authenticated as authenticated_fixture

from app_data_service.api import create_app
from app_data_service.modules.board_game_agent import (
    agent_http,
    agent_runtime,
    rule_search,
)

STREAM_HEADERS = {"X-Agent-Capabilities": "stream-final-answer"}


@pytest.fixture(name="accounts")
def account_fixture(db):
    yield from authenticated_fixture.__wrapped__(db)


def _two_evidence_search(*_):
    return {
        "revision": 11,
        "groups": [{"id": "first/base", "ruleset_id": "first", "expansion_ids": []}],
        "official_matches": [
            {
                "evidenceId": "E01",
                "evidenceIds": ["E01"],
                "chunkId": "c1",
                "content": "Attack ends your turn without drawing a card.",
                "group": "first/base",
            },
            {
                "evidenceId": "E02",
                "evidenceIds": ["E02"],
                "chunkId": "c2",
                "content": "The next player must take two consecutive turns.",
                "group": "first/base",
            },
        ],
        "community_matches": [],
        "web_matches": [],
        "related_notes": [],
        "potential_conflicts": [],
        "citations": [
            {
                "evidenceId": "E01",
                "sourceAuthority": "official",
                "publicationRevision": 11,
                "group": "first/base",
                "rulesetId": "first",
                "title": "Rulebook p.3",
            },
            {
                "evidenceId": "E02",
                "sourceAuthority": "official",
                "publicationRevision": 11,
                "group": "first/base",
                "rulesetId": "first",
                "title": "Rulebook p.4",
            },
        ],
    }


def _install_rule_fixture(monkeypatch):
    monkeypatch.setattr(rule_search, "search", _two_evidence_search)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 11)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)


def _extract_evidence_ids(payload: dict) -> list[str]:
    for item in payload.get("input", []):
        if item.get("type") == "function_call_output":
            parsed = json.loads(item["output"])
            citations = parsed.get("data", {}).get("citations") or []
            if citations:
                return [c["evidenceId"] for c in citations]
    return []


def _preamble_and_tool_stream(preamble: str, arguments: dict, *, tool: str, call_id: str):
    item = {
        "type": "function_call",
        "name": tool,
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "arguments": "",
    }
    raw_args = json.dumps(arguments)
    frames = [
        {
            "type": "response.output_text.delta",
            "item_id": f"pre_{call_id}",
            "output_index": 0,
            "content_index": 0,
            "delta": preamble,
        },
        {"type": "response.output_item.added", "output_index": 1, "item": item},
        {
            "type": "response.function_call_arguments.delta",
            "item_id": f"fc_{call_id}",
            "output_index": 1,
            "delta": raw_args,
        },
    ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n",
    )


def _paced_text_stream(chunks: list[str], *, delay: float, initial_delay: float = 0.01):
    class _PacedByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for idx, part in enumerate(chunks):
                await asyncio.sleep(initial_delay if idx == 0 else delay)
                frame = {
                    "type": "response.output_text.delta",
                    "item_id": "msg_final",
                    "output_index": 0,
                    "content_index": 0,
                    "delta": part,
                }
                yield f"data: {json.dumps(frame)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_PacedByteStream(),
    )


def _failing_text_stream(first_chunk: str, error: Exception):
    class _FailingByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            frame = {
                "type": "response.output_text.delta",
                "item_id": "msg_final",
                "output_index": 0,
                "content_index": 0,
                "delta": first_chunk,
            }
            yield f"data: {json.dumps(frame)}\n\n".encode()
            await asyncio.sleep(0.03)
            raise error

    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_FailingByteStream(),
    )


async def _collect_sse_timed(client: httpx.AsyncClient, payload: dict, headers: dict):
    started = monotonic()
    first_text_ms: float | None = None
    parsed: list[dict] = []
    async with client.stream("POST", PATH, json=payload, headers=headers) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            item = json.loads(line[6:])
            if item.get("type") == "TEXT_MESSAGE_CONTENT" and first_text_ms is None:
                first_text_ms = (monotonic() - started) * 1000.0
            parsed.append(item)
    elapsed_ms = (monotonic() - started) * 1000.0
    return parsed, first_text_ms, elapsed_ms


def test_s4_verified_post_confirmation_streaming_and_parity(monkeypatch):
    _install_rule_fixture(monkeypatch)
    sent: list[dict] = []
    chosen: list[str] = []

    def provider(request):
        payload = json.loads(request.content)
        sent.append(payload)
        if len(sent) == 1:
            return _preamble_and_tool_stream(
                "unconfirmed preamble ",
                {"query": "attack"},
                tool="search_game_rules",
                call_id="search_1",
            )
        if len(sent) == 2:
            eids = _extract_evidence_ids(payload)
            assert len(eids) == 2
            # Intentionally reverse order to verify citation order parity.
            chosen[:] = [eids[1], eids[0]]
            return model_stream({}, tool="open_rankings", call_id="nav_1")
        if len(sent) == 3:
            return _preamble_and_tool_stream(
                "still unconfirmed ",
                {"answer_status": "answered", "used_evidence_ids": chosen},
                tool="finalize_rule_evidence",
                call_id="fin_1",
            )
        return _paced_text_stream(
            [
                "攻击牌会跳过摸牌并让下家",
                "连走两回合。\ue200ci",
                f"te\ue202{chosen[0]}\ue201 ",
                f"[[{chosen[1]}]] 同时保留 [2人局]。",
            ],
            delay=0.02,
        )

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            headers = {**STREAM_HEADERS, "X-Correlation-Id": "corr-s4-stream"}
            cmd = body("s4-rule-1", navigation=True)
            cmd["options"] = {"edition_id": "first"}
            first = events(await client.post(PATH, json=cmd, headers=headers))
            assert not any(e["type"].startswith("TEXT_MESSAGE_") for e in first)
            assert "unconfirmed preamble" not in json.dumps(first, ensure_ascii=False)
            assert "final_answer_binding" not in service.threads["thread"].rule_turn

            paused = (await client.get(PATH + "/thread", headers=headers)).json()
            assert paused["state"] == "waiting"

            cont = resume("s4-rule-resume", paused["interrupt"]["id"])
            second, first_text_ms, _ = await _collect_sse_timed(client, cont, headers)
            assert first_text_ms is not None
            assert "still unconfirmed" not in json.dumps(second, ensure_ascii=False)
            assert "unconfirmed preamble" not in json.dumps(second, ensure_ascii=False)
            assert not any(
                e["type"] in ("STATE_SNAPSHOT", "STATE_DELTA", "MESSAGES_SNAPSHOT", "RAW")
                for e in first + second
            )

            types = [e["type"] for e in second]
            assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED"
            fin_idx = next(
                i
                for i, e in enumerate(second)
                if e["type"] == "TOOL_CALL_RESULT" and e["toolCallId"] == "fin_1"
            )
            start_indices = [i for i, t in enumerate(types) if t == "TEXT_MESSAGE_START"]
            end_indices = [i for i, t in enumerate(types) if t == "TEXT_MESSAGE_END"]
            assert len(start_indices) == 1
            assert len(end_indices) == 1
            assert fin_idx < start_indices[0] < end_indices[0] < len(second) - 1

            deltas = [e["delta"] for e in second if e["type"] == "TEXT_MESSAGE_CONTENT"]
            assert len(deltas) >= 2, deltas
            emitted = "".join(deltas)
            assert "unconfirmed" not in emitted
            assert "\ue200" not in emitted
            assert "cite" not in emitted
            assert "[[" not in emitted
            assert "[2人局]" in emitted
            expected = "攻击牌会跳过摸牌并让下家连走两回合。 同时保留 [2人局]。"
            assert emitted == expected
            assert second[start_indices[0]]["messageId"] == "s4-rule-resume-answer"
            assert second[end_indices[0]]["messageId"] == "s4-rule-resume-answer"
            assert not sent[-1].get("tools")
            assert service.threads["thread"].rule_turn == {}

            recovered = (await client.get(PATH + "/thread", headers=headers)).json()
            assert recovered["state"] == "completed"
            assert recovered["text"] == expected
            assert recovered["answerStatus"] == "answered"
            assert recovered["publicationRevision"] == 11
            assert recovered["usedEvidenceIds"] == chosen
            assert [c["evidenceId"] for c in recovered["citations"]] == chosen

            replayed = events(await client.post(PATH, json=cont, headers=headers))
            replayed_text = "".join(
                e["delta"] for e in replayed if e["type"] == "TEXT_MESSAGE_CONTENT"
            )
            assert replayed_text == expected
            replay_fin = next(
                json.loads(e["content"])["data"]
                for e in replayed
                if e["type"] == "TOOL_CALL_RESULT" and e["toolCallId"] == "fin_1"
            )
            assert replay_fin["answerStatus"] == "answered"
            assert replay_fin["publicationRevision"] == 11
            assert replay_fin["usedEvidenceIds"] == chosen
            assert [c["evidenceId"] for c in replay_fin["citations"]] == chosen

            stream_metric = next(
                m
                for m in service.recent_metrics
                if m["run_id"] == "s4-rule-resume" and m["delivery_mode"] == "stream_verified"
            )
            assert stream_metric["status"] == "ok"
            assert stream_metric["correlation_id"] == "corr-s4-stream"
            assert stream_metric["first_text_ms"] is not None
            assert stream_metric["body_len"] == len(expected)

    asyncio.run(scenario())


def test_s4_forged_text_origins_and_unknown_adapter_are_blocked(monkeypatch):
    _install_rule_fixture(monkeypatch)
    real_adapter_cls = agent_http.BoardGraphAdapter

    class _InjectingAdapter(real_adapter_cls):
        async def run(self, input):
            injected = False
            async for event in super().run(input):
                if (
                    not injected
                    and event.type == EventType.TEXT_MESSAGE_CONTENT
                    and getattr(event, "message_id", None)
                ):
                    turn = agent_runtime.run_rules.get() or {}
                    binding = turn.get("final_answer_binding") or {}
                    valid_tok = binding.get("token")
                    valid_rev = binding.get("publication_revision")
                    real_id = event.message_id
                    forged_cases = [
                        (
                            TextMessageContentEvent(message_id=real_id, delta="WRONG_NODE"),
                            ("model", valid_tok, valid_rev),
                        ),
                        (
                            TextMessageContentEvent(message_id=real_id, delta="WRONG_TOK"),
                            (agent_runtime.FINAL_ANSWER_NODE, "forged-token", valid_rev),
                        ),
                        (
                            TextMessageContentEvent(message_id=real_id, delta="WRONG_REV"),
                            (agent_runtime.FINAL_ANSWER_NODE, valid_tok, 999),
                        ),
                        (
                            TextMessageStartEvent(message_id="msg_rogue", role="assistant"),
                            (agent_runtime.FINAL_ANSWER_NODE, valid_tok, valid_rev),
                        ),
                        (
                            TextMessageContentEvent(message_id="msg_rogue", delta="SECOND_MSG"),
                            (agent_runtime.FINAL_ANSWER_NODE, valid_tok, valid_rev),
                        ),
                    ]
                    # Yield the genuine chunk first so pinned_upstream_message_id is set.
                    yield event
                    injected = True
                    yield RawEvent(event={"secret": "raw"})
                    yield MessagesSnapshotEvent(messages=[])
                    yield ToolCallStartEvent(
                        tool_call_id="late_tool", tool_call_name="open_rankings"
                    )
                    for fake_event, fake_origin in forged_cases:
                        self._text_origins[id(fake_event)] = fake_origin
                        yield fake_event
                    continue
                yield event

    def make_provider():
        calls = 0

        def provider(request):
            nonlocal calls
            calls += 1
            payload = json.loads(request.content)
            if calls == 1:
                return model_stream({"query": "attack"}, tool="search_game_rules", call_id="s1")
            if calls == 2:
                eids = _extract_evidence_ids(payload)
                return model_stream(
                    {"answer_status": "answered", "used_evidence_ids": [eids[0]]},
                    tool="finalize_rule_evidence",
                    call_id="f1",
                )
            return _paced_text_stream(["合法前半句，", "合法后半句。"], delay=0.01)

        return provider

    async def scenario():
        monkeypatch.setattr(agent_http, "BoardGraphAdapter", _InjectingAdapter)
        async with endpoint(monkeypatch, make_provider()) as (client, service):
            cmd = body("s4-forged", thread="t-forged")
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            emitted = "".join(e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert emitted == "合法前半句，合法后半句。"
            assert not any(
                e["type"] in ("RAW", "MESSAGES_SNAPSHOT")
                or (e["type"] == "TOOL_CALL_START" and e.get("toolCallId") == "late_tool")
                for e in parsed
            )
            assert service.recent_metrics[-1]["delivery_mode"] == "stream_verified"

        # Unknown adapter without pop_text_origin falls back cleanly to buffered.
        class _OpaqueAdapter:
            def __init__(self, *args, **kwargs):
                self._inner = real_adapter_cls(*args, **kwargs)

            async def run(self, input):
                async for item in self._inner.run(input):
                    yield item

        monkeypatch.setattr(agent_http, "BoardGraphAdapter", _OpaqueAdapter)
        async with endpoint(monkeypatch, make_provider()) as (client, service):
            cmd = body("s4-opaque", thread="t-opaque")
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            deltas = [e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT"]
            assert deltas == ["合法前半句，合法后半句。"]
            assert service.recent_metrics[-1]["delivery_mode"] == "buffered"

    asyncio.run(scenario())


def test_s4_confirmation_failure_and_ordinary_non_rule_turn(monkeypatch):
    _install_rule_fixture(monkeypatch)

    # A: confirmation fails with forged evidence ID -> safe fallback, zero leak.
    calls = 0

    def failing_provider(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return model_stream({"query": "attack"}, tool="search_game_rules", call_id="s1")
        if calls == 2:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": ["FAKE_999"]},
                tool="finalize_rule_evidence",
                call_id="f_bad",
            )
        return model_stream(["未通过校验的危险裁定"])

    # B: ordinary non-rule greeting inside a game-bound chat -> no forced finalize.
    greeting_calls = 0

    def greeting_provider(_request):
        nonlocal greeting_calls
        greeting_calls += 1
        return model_stream(["你好！", "推荐试试卡波。"])

    async def scenario():
        async with endpoint(monkeypatch, failing_provider) as (client, service):
            cmd = body("s4-fail-conf", thread="t-fail-conf")
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            emitted = "".join(e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert "危险裁定" not in emitted
            assert emitted == "规则依据校验失败，暂时无法给出裁定。"
            metric = service.recent_metrics[-1]
            assert metric["delivery_mode"] == "buffered"
            assert metric["error_category"] == "evidence_validation_failed"

        async with endpoint(monkeypatch, greeting_provider) as (client, service):
            cmd = body("s4-greeting", thread="t-greeting")
            cmd["messages"][0]["content"] = "你好，推荐个轻松聚会游戏"
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            assert not any(
                e["type"] == "TOOL_CALL_START" and e.get("toolCallName") == "finalize_rule_evidence"
                for e in parsed
            )
            emitted = "".join(e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert emitted == "你好！推荐试试卡波。"
            recovered = (await client.get(PATH + "/t-greeting")).json()
            assert recovered["state"] == "completed"
            assert recovered["citations"] == []
            assert recovered["answerStatus"] is None
            assert greeting_calls == 1

    asyncio.run(scenario())


def test_s4_mid_stream_failure_after_partial_text_never_commits_or_duplicates(monkeypatch):
    _install_rule_fixture(monkeypatch)

    for idx, exc in enumerate(
        (httpx.RemoteProtocolError("upstream reset"), httpx.ReadTimeout("stream stalled"))
    ):
        calls = 0

        def provider(request, *, err=exc):
            nonlocal calls
            calls += 1
            payload = json.loads(request.content)
            if calls == 1:
                return model_stream({"query": "attack"}, tool="search_game_rules", call_id="s1")
            if calls == 2:
                eids = _extract_evidence_ids(payload)
                return model_stream(
                    {"answer_status": "answered", "used_evidence_ids": [eids[0]]},
                    tool="finalize_rule_evidence",
                    call_id="f1",
                )
            return _failing_text_stream("前半句已验证，", err)

        async def scenario(tid=f"t-mid-fail-{idx}", run_id=f"s4-mid-{idx}", fn=provider):
            async with endpoint(monkeypatch, fn) as (client, service):
                cmd = body(run_id, thread=tid)
                cmd["options"] = {"edition_id": "first"}
                parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
                deltas = [e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT"]
                assert deltas == ["前半句已验证，"]
                assert parsed[-1]["type"] == "RUN_ERROR"
                status = (await client.get(f"{PATH}/{tid}")).json()
                assert status["state"] == "failed"
                assert "text" not in status

        asyncio.run(scenario())
        assert calls == 3


def test_s4_old_client_and_server_rollback_switch_use_buffered_mode(monkeypatch):
    _install_rule_fixture(monkeypatch)

    def make_provider():
        calls = 0

        def provider(request):
            nonlocal calls
            calls += 1
            payload = json.loads(request.content)
            if calls == 1:
                return model_stream({"query": "attack"}, tool="search_game_rules", call_id="s1")
            if calls == 2:
                eids = _extract_evidence_ids(payload)
                return model_stream(
                    {"answer_status": "answered", "used_evidence_ids": [eids[0]]},
                    tool="finalize_rule_evidence",
                    call_id="f1",
                )
            return _paced_text_stream(["第一段。", "第二段。", "第三段。"], delay=0.01)

        return provider

    async def scenario():
        # Old client omitting X-Agent-Capabilities -> buffered single chunk.
        async with endpoint(monkeypatch, make_provider()) as (client, service):
            cmd = body("s4-old", thread="t-old")
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, {})
            assert parsed[-1]["type"] == "RUN_FINISHED"
            assert [e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT"] == [
                "第一段。第二段。第三段。"
            ]
            assert service.recent_metrics[-1]["delivery_mode"] == "buffered"

        # Server rollback toggle disables streaming even for capable clients.
        monkeypatch.setattr(agent_http, "STREAM_FINAL_ANSWER", None)
        monkeypatch.setenv("APP_DATA_BOARD_AGENT_STREAM_FINAL_ANSWER", "false")
        async with endpoint(monkeypatch, make_provider()) as (client, service):
            cmd = body("s4-off", thread="t-off")
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            assert [e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT"] == [
                "第一段。第二段。第三段。"
            ]
            assert service.recent_metrics[-1]["delivery_mode"] == "buffered"

    asyncio.run(scenario())


def test_s4_stream_parity_mismatch_aborts_without_committing(monkeypatch):
    _install_rule_fixture(monkeypatch)
    calls = 0

    def provider(request):
        nonlocal calls
        calls += 1
        payload = json.loads(request.content)
        if calls == 1:
            return model_stream({"query": "attack"}, tool="search_game_rules", call_id="s1")
        if calls == 2:
            eids = _extract_evidence_ids(payload)
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": [eids[0]]},
                tool="finalize_rule_evidence",
                call_id="f1",
            )
        return _paced_text_stream(["流式正文A", "流式正文B"], delay=0.01)

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            original_aget_tuple = service.saver.aget_tuple

            async def tampered_aget_tuple(config):
                tup = await original_aget_tuple(config)
                if tup is not None:
                    msgs = tup.checkpoint["channel_values"].get("messages") or []
                    if msgs and isinstance(msgs[-1], AIMessage) and "流式正文" in msgs[-1].text:
                        msgs[-1] = AIMessage(content="被篡改的正文", id=msgs[-1].id)
                return tup

            monkeypatch.setattr(service.saver, "aget_tuple", tampered_aget_tuple)
            cmd = body("s4-mismatch", thread="t-mismatch")
            cmd["options"] = {"edition_id": "first"}
            parsed, _, _ = await _collect_sse_timed(client, cmd, STREAM_HEADERS)
            assert parsed[-1]["type"] == "RUN_ERROR"
            assert parsed[-1]["code"] == "agent_run_failed"
            assert service.recent_metrics[-1]["error_category"] == "stream_parity_mismatch"
            status = (await client.get(PATH + "/t-mismatch")).json()
            assert status["state"] == "failed"
            assert "被篡改" not in json.dumps(status, ensure_ascii=False)

    asyncio.run(scenario())


def test_s4_real_application_cors_allows_agent_headers(db, accounts, monkeypatch):
    _, _, authority, manager = accounts
    origin = "https://games.test"
    app = create_app(
        db.runtime,
        authority,
        origin + "/powersync",
        sessions=manager,
        allowed_origins=[origin],
        application_settings={"board_game_agent": {"browser_origin": origin}},
    )
    with TestClient(app, base_url=origin) as client:
        preflight = client.options(
            PATH,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "Authorization, X-Correlation-Id, X-Agent-Capabilities"
                ),
            },
        )
        assert preflight.status_code == 200, preflight.text
        allowed = {
            h.strip().lower()
            for h in preflight.headers.get("access-control-allow-headers", "").split(",")
        }
        assert "x-correlation-id" in allowed
        assert "x-agent-capabilities" in allowed


def test_s4_deterministic_ab_benchmark_stream_vs_buffered(monkeypatch):
    _install_rule_fixture(monkeypatch)
    cases = [
        (
            "case_1_attack",
            "攻击牌会跳过摸牌吗？",
            [
                "会，攻击牌会立刻结束你的回合，",
                "且不需要从牌库摸牌，",
                "下一位玩家必须连续执行两回合，",
                "若叠加则继续累加。",
            ],
        ),
        (
            "case_2_skip",
            "跳过牌能抵消全部回合吗？",
            [
                "不能，单张跳过牌",
                "只结束当前这一个回合，",
                "若你身背两回合攻击，",
                "仍需再完成剩余回合。",
            ],
        ),
        (
            "case_3_nope",
            "否定牌可以什么时候打出？",
            [
                "否定牌可在任意时刻打出，",
                "用来取消除炸弹猫与拆除牌之外的",
                "任意行动效果，",
                "并且也能否定另一张否定牌。",
            ],
        ),
    ]
    chunk_delay = 0.055
    rows: list[tuple[str, str, float, float]] = []

    async def scenario():
        for mode, headers in (("buffered", {}), ("stream_verified", STREAM_HEADERS)):
            for case_id, prompt, chunks in cases:
                calls = 0
                expected_eids: list[str] = []

                def provider(
                    request,
                    *,
                    parts=chunks,
                    query=case_id,
                    captured=expected_eids,
                ):
                    nonlocal calls
                    calls += 1
                    payload = json.loads(request.content)
                    if calls == 1:
                        return model_stream(
                            {"query": query}, tool="search_game_rules", call_id="s1"
                        )
                    if calls == 2:
                        eids = _extract_evidence_ids(payload)
                        captured[:] = eids
                        return model_stream(
                            {"answer_status": "answered", "used_evidence_ids": eids},
                            tool="finalize_rule_evidence",
                            call_id="f1",
                        )
                    return _paced_text_stream(parts, delay=chunk_delay, initial_delay=0.01)

                tid = f"bench-{mode}-{case_id}"
                async with endpoint(monkeypatch, provider) as (client, service):
                    cmd = body(f"run-{tid}", thread=tid)
                    cmd["messages"][0]["content"] = prompt
                    cmd["options"] = {"edition_id": "first"}
                    parsed, first_text_ms, elapsed_ms = await _collect_sse_timed(
                        client, cmd, headers
                    )
                    assert parsed[-1]["type"] == "RUN_FINISHED"
                    deltas = [e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT"]
                    assert "".join(deltas) == "".join(chunks)
                    if mode == "stream_verified":
                        assert len(deltas) >= 2
                    else:
                        assert len(deltas) == 1
                    assert first_text_ms is not None
                    assert service.recent_metrics[-1]["delivery_mode"] == mode
                    status = (await client.get(f"{PATH}/{tid}")).json()
                    assert status["text"] == "".join(chunks)
                    assert status["usedEvidenceIds"] == expected_eids
                    rows.append((case_id, mode, round(first_text_ms, 1), round(elapsed_ms, 1)))

    asyncio.run(scenario())
    by_key = {(cid, mode): (ft, el) for cid, mode, ft, el in rows}
    print("\nS4_AB_BENCHMARK_START")
    for case_id, _, _ in cases:
        b_ft, b_el = by_key[(case_id, "buffered")]
        s_ft, s_el = by_key[(case_id, "stream_verified")]
        print(
            f"S4_AB case={case_id} buffered_first_ms={b_ft} buffered_elapsed_ms={b_el} "
            f"stream_first_ms={s_ft} stream_elapsed_ms={s_el} "
            f"delta_first_ms={round(b_ft - s_ft, 1)}"
        )
        assert s_ft < b_ft, (case_id, s_ft, b_ft)
    print("S4_AB_BENCHMARK_END")


def test_citation_text_rewrites_confirmed_ids_and_matches_streaming_splits():
    from app_data_service.modules.board_game_agent.citation_text import (
        CitationTextSanitizerBuffer,
        sanitize_citation_text,
    )

    idx = {"E01": 1, "E02": 2}
    raw = (
        "Draw skips turn [[E01]] next. "
        "Combo [[E02, E01, E02, E99]] and [[E01]][[E02]] work. "
        "Dropped [[E99]] word and dropped [[E98]]. "
        "Single [E01] or PUA \ue200cite\ue202E02\ue202turn0search0\ue201. "
        "Keep [E01](https://example.org) and [E01][ref] and `[[E01]]` and [1][2].\n"
        "```\n[[E01]]\n```\n"
        "Tail [E02]"
    )
    expected = (
        "Draw skips turn [1] next. "
        "Combo [2][1] and [1][2] work. "
        "Dropped word and dropped. "
        "Single [1] or PUA [2]. "
        "Keep [E01](https://example.org) and [E01][ref] and `[[E01]]` and [1][2].\n"
        "```\n[[E01]]\n```\n"
        "Tail [2]"
    )
    rewritten = sanitize_citation_text(raw, evidence_index=idx)
    assert rewritten == expected
    assert sanitize_citation_text(rewritten, evidence_index=idx) == expected
    assert sanitize_citation_text(rewritten) == expected

    for step in (1, 2, 3, 5):
        buf = CitationTextSanitizerBuffer()
        buf.set_evidence_index(idx)
        streamed = "".join(buf.add(raw[i : i + step]) for i in range(0, len(raw), step))
        streamed += buf.finish()
        assert streamed == expected

    # Empty or None evidence_index strips all markers.
    stripped = sanitize_citation_text("Text [[E01]] end.", evidence_index=None)
    assert stripped == "Text end."
    assert sanitize_citation_text("Text [[E01]] end.", evidence_index={}) == "Text end."


@pytest.mark.parametrize(
    ("header", "expect_inline", "expect_mode"),
    [
        ("stream-final-answer, inline-citations", True, "stream_verified"),
        ("inline-citations", True, "buffered"),
        ("stream-final-answer", False, "stream_verified"),
    ],
)
def test_s4_inline_citations_and_passage_locators_end_to_end(
    monkeypatch, header, expect_inline, expect_mode
):
    rect_1 = [{"page": 3, "x0": 0.1, "y0": 0.2, "x1": 0.9, "y1": 0.3}]

    def search_with_locator(*_):
        base = _two_evidence_search()
        base["citations"][0]["rects"] = [dict(rect_1[0])]
        base["citations"][0]["anchorText"] = "Attack ends"
        return base

    monkeypatch.setattr(rule_search, "search", search_with_locator)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 11)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)

    sent: list[dict] = []
    chosen: list[str] = []

    def provider(request):
        payload = json.loads(request.content)
        sent.append(payload)
        if len(sent) == 1:
            return model_stream({"query": "attack"}, tool="search_game_rules", call_id="s1")
        if len(sent) == 2:
            eids = _extract_evidence_ids(payload)
            # Confirm E01 (with locator) as [1], E02 as [2].
            chosen[:] = [eids[0], eids[1]]
            return model_stream({}, tool="open_rankings", call_id="nav_1")
        if len(sent) == 3:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": chosen},
                tool="finalize_rule_evidence",
                call_id="fin_1",
            )
        return _paced_text_stream(
            [
                f"跳过摸牌[[{chosen[0][:6]}",
                f"{chosen[0][6:]}]]，下家两回合[[{chosen[1]}, {chosen[0]}, E99]]。",
                " 忽略 [[E99]] 结尾。",
            ],
            delay=0.01,
        )

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            headers = {"X-Agent-Capabilities": header}
            cmd = body("ic-1", thread="t-ic", navigation=True)
            cmd["options"] = {"edition_id": "first", "effort": "high"}
            events(await client.post(PATH, json=cmd, headers=headers))
            paused = (await client.get(PATH + "/t-ic", headers=headers)).json()
            assert paused["state"] == "waiting"

            cont = resume("ic-2", paused["interrupt"]["id"], thread="t-ic")
            parsed, _, _ = await _collect_sse_timed(client, cont, headers)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            emitted = "".join(e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT")

            if expect_inline:
                expected = "跳过摸牌[1]，下家两回合[2][1]。 忽略 结尾。"
            else:
                expected = "跳过摸牌，下家两回合。 忽略 结尾。"
            assert emitted == expected
            assert service.recent_metrics[-1]["delivery_mode"] == expect_mode
            assert sent[0]["max_output_tokens"] == 16384

            final_system = next(
                item["content"] for item in sent[-1]["input"] if item["role"] == "system"
            )
            if expect_inline:
                assert "[[E...]]" in final_system
            else:
                assert "do not print internal evidence IDs or citation markers" in final_system

            recovered = (await client.get(PATH + "/t-ic", headers=headers)).json()
            assert recovered["text"] == expected
            assert recovered["passages"][chosen[0]]["rects"] == rect_1
            assert recovered["passages"][chosen[0]]["anchorText"] == "Attack ends"
            assert all("rects" not in c and "anchorText" not in c for c in recovered["citations"])

            replayed = events(await client.post(PATH, json=cont, headers=headers))
            assert (
                "".join(e["delta"] for e in replayed if e["type"] == "TEXT_MESSAGE_CONTENT")
                == expected
            )
            replay_fin = next(
                json.loads(e["content"])["data"]
                for e in replayed
                if e["type"] == "TOOL_CALL_RESULT" and e["toolCallId"] == "fin_1"
            )
            assert replay_fin["passages"][chosen[0]]["rects"] == rect_1
            assert replay_fin["passages"][chosen[0]]["anchorText"] == "Attack ends"

    asyncio.run(scenario())
