"""Verify discovery remains available after retiring the generation relay."""

import asyncio

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from http_helpers import serving, until

from app_data_service.ai import provider as loomex
from app_data_service.dependencies import RequestScope, identity

CLIENT = httpx.AsyncClient
AGENT_MODELS = "/v1/apps/board_game_agent/ai/agent/models"
RETIRED_PREFIX = "/v1/apps/board_game_agent/ai/loomex/v1"
BODY = {"model": "gpt-6-sol", "input": "fixture"}


class Provider:
    def __init__(self):
        self.mode = "success"
        self.clients = []
        self.requests = []

    async def request(self, request):
        self.requests.append(request)
        if request.method == "GET":
            if self.mode == "invalid-list":
                return httpx.Response(200, json={"data": "invalid"})
            if self.mode == "rejected":
                return httpx.Response(429, json={"error": "private upstream message"})
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gpt-6.1-sol", "owned_by": "openai", "extra": "private field"},
                        {"id": "codex-auto-review"},
                    ]
                },
            )
        raise AssertionError("Retired generation request reached upstream")

    def all_closed(self):
        return all(client.is_closed for client in self.clients)


def application(monkeypatch, provider):
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_API_KEY", "fixture-not-a-real-key")
    monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://provider.invalid/v1")

    def create_client(**kwargs):
        client = CLIENT(transport=httpx.MockTransport(provider.request), **kwargs)
        provider.clients.append(client)
        return client

    monkeypatch.setattr(loomex.httpx, "AsyncClient", create_client)
    app, router = FastAPI(), APIRouter()
    loomex.install_model_discovery(router, AGENT_MODELS)
    app.include_router(router)
    app.dependency_overrides[identity] = lambda: RequestScope("fixture", "board_game_agent", None)
    return app


def test_discovery_remains_and_generation_is_retired(monkeypatch):
    async def scenario():
        monkeypatch.setenv("APP_DATA_BOARD_LOOMEX_MODELS", "stale-model")
        provider = Provider()
        async with serving(application(monkeypatch, provider)) as origin:
            async with CLIENT(base_url=origin, timeout=5) as client:
                response = await client.get(AGENT_MODELS)
                assert response.status_code == 200
                assert response.headers["cache-control"] == "no-store"
                assert response.json() == {
                    "object": "list",
                    "data": [
                        {"id": "gpt-6.1-sol", "object": "model", "owned_by": "openai"},
                        {"id": "codex-auto-review", "object": "model", "owned_by": "default"},
                    ],
                    "default_model": "gpt-6.1-sol",
                }
                assert str(provider.requests[0].url) == "https://provider.invalid/v1/models"
                assert (
                    provider.requests[0].headers["authorization"] == "Bearer fixture-not-a-real-key"
                )
                assert (await client.get(RETIRED_PREFIX + "/models")).status_code == 404
                for operation in ("responses", "responses/compact", "chat/completions"):
                    retired = await client.post(RETIRED_PREFIX + "/" + operation, json=BODY)
                    assert retired.status_code == 404
                assert len(provider.requests) == 1
                await until(provider.all_closed)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode,status", [("invalid-list", 502), ("rejected", 429)])
def test_model_discovery_errors_release_capacity(monkeypatch, mode, status):
    async def scenario():
        provider = Provider()
        provider.mode = mode
        async with serving(application(monkeypatch, provider)) as origin:
            async with CLIENT(base_url=origin, timeout=5) as client:
                for _ in range(9):
                    response = await client.get(AGENT_MODELS)
                    assert response.status_code == status
                    assert "private upstream message" not in response.text
                provider.mode = "success"
                assert (await client.get(AGENT_MODELS)).status_code == 200
                await until(provider.all_closed)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("https://provider.invalid/v1/", "https://provider.invalid/v1"),
        ("http://192.168.1.55:3001/v1", "http://192.168.1.55:3001/v1"),
        ("http://127.0.0.1:3001/v1", "http://127.0.0.1:3001/v1"),
        ("http://localhost:3001/v1", "http://localhost:3001/v1"),
        ("http://new-api:3000/v1", "http://new-api:3000/v1"),
    ],
)
def test_provider_base_url_accepts_https_or_private_http(monkeypatch, raw, expected):
    monkeypatch.delenv("APP_DATA_BOARD_LOOMEX_BASE_URL", raising=False)
    if raw:
        monkeypatch.setenv("APP_DATA_AI_BASE_URL", raw)
    else:
        monkeypatch.delenv("APP_DATA_AI_BASE_URL", raising=False)
    assert loomex.loomex_base_url() == expected


@pytest.mark.parametrize(
    "raw",
    [
        "http://api.openai.com/v1",
        "http://8.8.8.8:3001/v1",
        "http://user:pass@192.168.1.55:3001/v1",
        "ftp://192.168.1.55:3001/v1",
        "https://provider.invalid/v1?x=1",
    ],
)
def test_provider_base_url_rejects_public_http_and_credentials(monkeypatch, raw):
    monkeypatch.setenv("APP_DATA_AI_BASE_URL", raw)
    with pytest.raises(ValueError):
        loomex.loomex_base_url()


def test_provider_unconfigured_without_base_url(monkeypatch):
    monkeypatch.setenv("APP_DATA_AI_API_KEY", "fixture-key")
    monkeypatch.delenv("APP_DATA_AI_BASE_URL", raising=False)
    monkeypatch.delenv("APP_DATA_BOARD_LOOMEX_BASE_URL", raising=False)
    assert not loomex.provider_configured()
