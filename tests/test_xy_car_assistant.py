"""The station model route uses XY-CAR sessions and a server-owned provider key."""

import json
from types import SimpleNamespace

import httpx
import pytest
from test_sessions import authenticated as authenticated
from test_xy_car_station_data import sign_in

from app_data_service.ai import provider as loomex
from app_data_service.ai import runtime as assistant_runtime
from app_data_service.modules.xy_car_app import assistant

RUN = {
    "threadId": "test-thread",
    "runId": "test-run",
    "messages": [{"role": "user", "content": "为什么车辆未连接？"}],
    "forwardedProps": {
        "locale": "zh",
        "topic": "connection",
        "diagnostics": {"control": "disconnected", "excluded": "private-fixture"},
    },
}


@pytest.mark.parametrize(
    ("selected_model", "options", "expected_reasoning", "expected_tier"),
    [
        (None, {}, {"effort": "low"}, "default"),
        ("gpt-6-sol", {"effort": "high", "tier": "fast"}, {"effort": "high"}, "fast"),
        ("gpt-6-sol", {"effort": "automatic"}, None, "default"),
    ],
)
@pytest.mark.parametrize("terminal", ["response.completed", "response.incomplete"])
def test_assistant_streams_from_default_provider_for_xy_account(
    monkeypatch, request, selected_model, options, expected_reasoning, expected_tier, terminal
):
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "provider-fixture")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://provider.test/v1")
    client, *_ = request.getfixturevalue("authenticated")
    _, xy_account = sign_in(client, "alice")
    _, board_account = sign_in(client, "alice", "board_game_agent")
    calls = []

    def upstream(model_request):
        assert model_request.headers["Authorization"] == "Bearer provider-fixture"
        if model_request.method == "GET":
            assert str(model_request.url) == "https://provider.test/v1/models"
            return httpx.Response(
                200,
                json={"data": [{"id": "gpt-6-sol"}, {"id": "unapproved-model"}]},
            )
        assert str(model_request.url) == "https://provider.test/v1/responses"
        payload = json.loads(model_request.content)
        assert payload["model"] == (selected_model or assistant.DEFAULT_MODEL)
        assert payload["store"] is False and payload["stream"] is True
        assert payload["max_output_tokens"] == 4096
        assert payload.get("reasoning") == expected_reasoning
        assert payload["service_tier"] == expected_tier
        assert "tools" not in payload
        assert payload["input"][-1]["content"] == RUN["messages"][-1]["content"]
        assert "general AI assistant" in payload["instructions"]
        assert "Diagnostic topic" not in payload["instructions"]
        assert "private-fixture" not in payload["input"][-1]["content"]
        calls.append(payload)
        events = [
            {"type": "response.output_text.delta", "delta": "检查车辆连接"},
            {"type": terminal, "response": {}},
        ]
        return httpx.Response(
            200,
            text="".join("data: " + json.dumps(event) + "\n\n" for event in events),
            headers={"Content-Type": "text/event-stream"},
        )

    transport = SimpleNamespace(
        AsyncClient=lambda **options: httpx.AsyncClient(
            transport=httpx.MockTransport(upstream), **options
        ),
        Timeout=httpx.Timeout,
        HTTPError=httpx.HTTPError,
    )
    monkeypatch.setattr(assistant_runtime, "httpx", transport)
    monkeypatch.setattr(loomex, "httpx", transport)
    assert (
        client.post(assistant.PATH, headers={"X-App-ID": "xy_car_app"}, json=RUN).status_code == 401
    )
    assert client.post(assistant.PATH, headers=board_account, json=RUN).status_code == 401
    models = assistant.PATH + "/models"
    assert client.get(models, headers=board_account).status_code == 401
    catalog = client.get(models, headers=xy_account)
    assert catalog.status_code == 200
    assert catalog.json()["default_model"] == assistant.DEFAULT_MODEL
    assert [model["id"] for model in catalog.json()["data"]] == ["gpt-6-sol"]
    assert catalog.json()["generation_options"] == {
        "efforts": ["automatic", "low", "medium", "high", "xhigh", "max"],
        "tiers": ["default", "fast"],
    }
    payload = {**RUN, "forwardedProps": {**RUN["forwardedProps"], "model": "unapproved-model"}}
    assert client.post(assistant.PATH, headers=xy_account, json=payload).status_code == 422
    assert not calls
    payload["forwardedProps"]["model"] = selected_model
    payload["forwardedProps"]["tier"] = "unsupported"
    assert client.post(assistant.PATH, headers=xy_account, json=payload).status_code == 422
    assert not calls
    payload["forwardedProps"].pop("tier")
    payload["forwardedProps"].update(options)
    response = client.post(assistant.PATH, headers=xy_account, json=payload)
    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("text/event-stream")
    events = [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]
    assert [event["type"] for event in events] == (
        [
            "RUN_STARTED",
            "STEP_STARTED",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_END",
            "STEP_FINISHED",
            "RUN_FINISHED",
        ]
        if terminal == "response.completed"
        else [
            "RUN_STARTED",
            "STEP_STARTED",
            "TEXT_MESSAGE_START",
            "TEXT_MESSAGE_CONTENT",
            "RUN_ERROR",
        ]
    )
    assert (
        next(event["delta"] for event in events if event["type"] == "TEXT_MESSAGE_CONTENT")
        == "检查车辆连接"
    )
    assert len(calls) == 1
    assert "provider-fixture" not in response.text


def test_assistant_reports_missing_provider_configuration(monkeypatch, request):
    monkeypatch.delenv("APP_DATA_BOARD_LOOMEX_API_KEY", raising=False)
    client, *_ = request.getfixturevalue("authenticated")
    _, xy_account = sign_in(client, "alice")
    response = client.post(assistant.PATH, headers=xy_account, json=RUN)
    assert response.status_code == 503
    assert response.json() == {"detail": "xy_car_model_not_configured"}
