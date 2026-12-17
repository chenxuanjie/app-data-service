import asyncio
import json

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from openai import APIConnectionError, BadRequestError
from sqlalchemy.exc import SQLAlchemyError

from app_data_service.ai.provider import MAX_OUTPUT_TOKENS, ProviderSettings
from app_data_service.modules.board_game_agent import agent_cli, agent_runtime


def model_stream(output=None, *, error=None, tool="get_favorite_rankings", call_id="call_1"):
    if error:
        events = [{"type": "error", "code": "test_error", "message": error}]
    elif isinstance(output, dict):
        item = {
            "type": "function_call",
            "name": tool,
            "id": "fc_1",
            "call_id": call_id,
            "arguments": "",
        }
        arguments = json.dumps(output)
        events = [
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            *[
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": "fc_1",
                    "output_index": 0,
                    "delta": part,
                }
                for part in (arguments[:4], arguments[4:])
            ],
        ]
    else:
        events = [
            {
                "type": "response.output_text.delta",
                "item_id": "msg_1",
                "output_index": 0,
                "content_index": 0,
                "delta": part,
            }
            for part in output
        ]
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text="".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n",
    )


def test_responses_graph_streams_tools_and_checkpoints(monkeypatch, capsys):
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "fixture")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://provider.invalid/v1")
    requests = []
    reads = []

    def rankings(engine, limit, locale):
        reads.append((limit, locale))
        if len(reads) == 2:
            raise SQLAlchemyError("private database diagnostics")
        return {"catalog_revision": 1, "items": [{"title": "Cabo", "rank": 1, "favorite_count": 7}]}

    def provider(request):
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["model"] == "test-model"
        assert body["reasoning"]["effort"] == "low"
        assert body["store"] is False and body["stream"] is True
        assert "previous_response_id" not in body
        assert [t["name"] for t in body["tools"]] == ["get_favorite_rankings"]
        requests.append(body)
        return next(responses)

    responses = iter(
        [
            model_stream({"limit": 1, "locale": "en"}),
            model_stream(["Cabo ", "is first."]),
            model_stream(error="private provider diagnostics"),
            model_stream(["You asked about Cabo."]),
            model_stream({"limit": 3, "locale": "en"}),
            model_stream(["Rankings are unavailable."]),
        ]
    )
    monkeypatch.setattr(agent_runtime, "read_favorite_rankings", rankings)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            agent = agent_runtime.build_agent(
                None,
                agent_runtime.loomex_model(client, model="test-model"),
                checkpointer=InMemorySaver(),
            )
            start = {"configurable": {"thread_id": "fixture"}}
            checkpoint, ok = await agent_cli.stream_turn(agent, "Who is first?", start)
            assert ok and checkpoint["configurable"]["checkpoint_id"]
            failed, ok = await agent_cli.stream_turn(agent, "failed prompt", checkpoint)
            assert not ok and failed == checkpoint
            checkpoint, ok = await agent_cli.stream_turn(agent, "What did I ask?", failed)
            assert ok
            _, ok = await agent_cli.stream_turn(agent, "Check again.", checkpoint)
            assert ok

    asyncio.run(scenario())
    assert reads == [(1, "en"), (3, "en")]
    first_tool_result = next(
        item for item in requests[1]["input"] if item["type"] == "function_call_output"
    )
    assert first_tool_result["call_id"] == "call_1"
    assert json.loads(first_tool_result["output"])["items"][0]["favorite_count"] == 7
    followup = json.dumps(requests[3]["input"])
    assert "Who is first?" in followup and "Cabo is first." in followup
    assert "failed prompt" not in followup
    assert "rankings_unavailable" in json.dumps(requests[-1]["input"])
    output = capsys.readouterr().out
    assert "Cabo is first." in output and "You asked about Cabo." in output
    assert "model_request_failed" in output and "Rankings are unavailable." in output
    assert "private" not in output


def test_run_deadline_returns_previous_checkpoint(monkeypatch, capsys):
    class SlowAgent:
        async def astream(self, *args, **kwargs):
            await asyncio.sleep(60)
            yield None

    monkeypatch.setattr(agent_cli, "RUN_TIMEOUT_SECONDS", 0.01)
    start = {"configurable": {"thread_id": "fixture"}}
    assert asyncio.run(agent_cli.stream_turn(SlowAgent(), "Wait", start)) == (start, False)
    assert "run_timeout" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("options", "base_tokens", "expected_tokens"),
    [
        ({}, 4096, 4096),
        ({"effort": "none"}, 4096, 4096),
        ({"effort": "low"}, 4096, 4096),
        ({"model": "test-model"}, None, MAX_OUTPUT_TOKENS),
        ({"effort": "medium"}, 4096, 8192),
        ({"effort": "medium"}, 12000, 12000),
        ({"effort": "high"}, 4096, 16384),
        ({"effort": "xhigh"}, 4096, 24576),
        ({"effort": "max"}, 4096, 32768),
    ],
)
def test_apply_model_options_scales_max_tokens_by_effort(
    monkeypatch, options, base_tokens, expected_tokens
):
    assert MAX_OUTPUT_TOKENS == 4096
    assert ProviderSettings("k", "https://provider.invalid/v1").max_output_tokens == 4096
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "fixture")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://provider.invalid/v1")

    async def scenario():
        async with httpx.AsyncClient() as client:
            base = agent_runtime.loomex_model(client, model="test-model").model_copy(
                update={"max_tokens": base_tokens}
            )
            updated = agent_runtime._apply_model_options(base, options)
            assert updated.max_tokens == expected_tokens

    asyncio.run(scenario())


def test_invoke_model_handles_httpx_error_and_logs_bounded_metadata(caplog):
    req = httpx.Request("POST", "https://provider.invalid/v1/responses")
    resp = httpx.Response(
        400,
        request=req,
        json={"error": {"message": "secret prompt body", "code": "context_length_exceeded"}},
    )
    bad_request = BadRequestError(
        "secret prompt body",
        response=resp,
        body={"code": "context_length_exceeded", "type": "invalid_request_error"},
    )
    unsafe_code_err = BadRequestError(
        "secret prompt body",
        response=resp,
        body={"code": "sk-secret-key-leak", "type": "contains spaces and secret"},
    )

    async def fail_with(exc):
        async def call():
            raise exc

        return await agent_runtime._invoke_model_with_stop(call, "gpt-test")

    metrics: dict = {}
    token = agent_runtime.run_metrics.set(metrics)
    try:
        with caplog.at_level("WARNING", logger=agent_runtime.__name__):
            with pytest.raises(RuntimeError, match="model_request_failed"):
                asyncio.run(fail_with(httpx.ConnectError("secret transport detail", request=req)))
            assert metrics["error_category"] == "model_error"

            with pytest.raises(agent_runtime.UpstreamTimeoutError, match="upstream_read_timeout"):
                asyncio.run(fail_with(httpx.ReadTimeout("secret timeout detail", request=req)))
            assert metrics["error_category"] == "upstream_timeout"

            with pytest.raises(RuntimeError, match="model_request_failed"):
                asyncio.run(fail_with(bad_request))

            with pytest.raises(RuntimeError, match="model_request_failed"):
                asyncio.run(fail_with(unsafe_code_err))
    finally:
        agent_runtime.run_metrics.reset(token)

    assert "model=gpt-test" in caplog.text
    assert "model_error=ConnectError" in caplog.text
    assert "status=400" in caplog.text
    assert "code=context_length_exceeded" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "secret prompt body" not in caplog.text
    assert "secret transport detail" not in caplog.text
    assert "secret timeout detail" not in caplog.text
    assert "sk-secret-key-leak" not in caplog.text
    assert "contains spaces" not in caplog.text


def test_agent_cli_logs_bounded_metadata_without_leaking_error_text(caplog):
    req = httpx.Request("POST", "https://provider.invalid/v1/responses")

    class FailingAgent:
        async def astream(self, *args, **kwargs):
            raise APIConnectionError(message="secret cli diagnostics", request=req)
            yield None

    start = {"configurable": {"thread_id": "cli-t"}}
    with caplog.at_level("WARNING", logger=agent_cli.__name__):
        checkpoint, ok = asyncio.run(
            agent_cli.stream_turn(FailingAgent(), "hi", start, model_label="gpt-cli")
        )
    assert (checkpoint, ok) == (start, False)
    assert "model=gpt-cli" in caplog.text
    assert "model_error=APIConnectionError" in caplog.text
    assert "secret cli diagnostics" not in caplog.text


def test_build_system_message_inline_citations_toggle():
    confirmed = {
        "publicationRevision": 5,
        "answerStatus": "answered",
        "usedEvidenceIds": ["Eabc01", "Eabc02"],
    }
    plain = agent_runtime._build_system_message(None, {"edition_id": "cabo"}, confirmed=confirmed)
    assert "do not print internal evidence IDs or citation markers" in plain.content
    assert "do not append a trailing source line" in plain.content

    inline = agent_runtime._build_system_message(
        None, {"edition_id": "cabo"}, confirmed=confirmed, inline_citations=True
    )
    assert "[[E...]]" in inline.content
    assert "[[E01]][[E02]]" in inline.content
    assert "usedEvidenceIds" in inline.content
    assert "do not append a trailing source line" in inline.content

    empty = agent_runtime._build_system_message(
        None,
        {"edition_id": "cabo"},
        confirmed={**confirmed, "answerStatus": "insufficient", "usedEvidenceIds": []},
        inline_citations=True,
    )
    assert "do not print internal evidence IDs or citation markers" in empty.content
