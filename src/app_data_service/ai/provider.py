"""One provider configuration and discovery policy for all installed assistants."""

import asyncio
import json
import os
from dataclasses import dataclass
from typing import Literal, get_args
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from app_data_service.dependencies import Actor

MODEL_LIST_MAX_BYTES = 512 * 1024
DEFAULT_MODEL = "gpt-6.1-sol"
MAX_OUTPUT_TOKENS = 4096
ReasoningEffort = Literal["automatic", "low", "medium", "high", "xhigh", "max"]
ServiceTier = Literal["default", "fast"]
GENERATION_OPTIONS = {"efforts": get_args(ReasoningEffort), "tiers": get_args(ServiceTier)}
AGENT_MODELS = frozenset(
    {
        "gpt-5.6",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6-luna",
    }
)


def loomex_base_url():
    base = (
        os.environ.get("APP_DATA_AI_BASE_URL")
        or os.environ.get("APP_DATA_BOARD_LOOMEX_BASE_URL", "https://www.loomex.lol/v1")
    ).rstrip("/")
    parsed = urlsplit(base)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Loomex requires a fixed HTTPS upstream without credentials")
    return base


def provider_key():
    return (
        os.environ.get("APP_DATA_AI_API_KEY") or os.environ.get("APP_DATA_BOARD_LOOMEX_API_KEY", "")
    ).strip()


def web_search_enabled():
    value = os.environ.get("APP_DATA_AI_WEB_SEARCH_ENABLED", "").strip().lower()
    return value not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class ProviderSettings:
    key: str
    base_url: str
    model: str = DEFAULT_MODEL
    max_output_tokens: int = MAX_OUTPUT_TOKENS
    web_search_enabled: bool = True

    @classmethod
    def from_env(cls):
        return cls(
            provider_key(),
            loomex_base_url(),
            web_search_enabled=web_search_enabled(),
        )


def install_model_discovery(
    router, path, *, allowed_models=None, default_model=None, generation_options=None
):
    key = provider_key()
    base = loomex_base_url()
    capacity = asyncio.Semaphore(8)

    def configured():
        if not key:
            raise HTTPException(503, "loomex_not_configured")

    async def acquire_capacity():
        try:
            await asyncio.wait_for(capacity.acquire(), timeout=2)
        except TimeoutError:
            raise HTTPException(503, "loomex_busy") from None

    @router.get(path)
    async def list_models(actor: Actor):
        configured()
        await acquire_capacity()
        try:
            async with (
                asyncio.timeout(15),
                httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
                client.stream(
                    "GET",
                    base + "/models",
                    headers={
                        "Authorization": "Bearer " + key,
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as upstream,
            ):
                if upstream.status_code == 429:
                    raise HTTPException(429, "loomex_upstream_unavailable")
                upstream.raise_for_status()
                body = bytearray()
                async for chunk in upstream.aiter_bytes():
                    if len(body) + len(chunk) > MODEL_LIST_MAX_BYTES:
                        raise HTTPException(502, "loomex_model_list_invalid")
                    body.extend(chunk)
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                raise HTTPException(502, "loomex_model_list_invalid") from None
            entries = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(entries, list):
                raise HTTPException(502, "loomex_model_list_invalid")
            models = []
            for entry in entries:
                model = entry.get("id") if isinstance(entry, dict) else None
                if not isinstance(model, str) or not model.strip():
                    raise HTTPException(502, "loomex_model_list_invalid")
                if allowed_models is not None and model not in allowed_models:
                    continue
                owner = entry.get("owned_by")
                models.append(
                    {
                        "id": model,
                        "object": "model",
                        "owned_by": owner if isinstance(owner, str) else "loomex",
                    }
                )
        except (httpx.HTTPError, TimeoutError):
            raise HTTPException(503, "loomex_unavailable") from None
        finally:
            capacity.release()
        result = {"object": "list", "data": models}
        if default_model is not None:
            result["default_model"] = default_model
        if generation_options is not None:
            result["generation_options"] = generation_options
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
