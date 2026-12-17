"""One provider configuration and discovery policy for all installed assistants."""

import asyncio
import ipaddress
import json
import os
import re
from dataclasses import dataclass
from typing import Literal, get_args
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from app_data_service.dependencies import Actor

MODEL_LIST_MAX_BYTES = 512 * 1024
MAX_OUTPUT_TOKENS = 4096
MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_INTERNAL_LABEL_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
ReasoningEffort = Literal["automatic", "low", "medium", "high", "xhigh", "max"]
ServiceTier = Literal["default", "fast"]
GENERATION_OPTIONS = {"efforts": get_args(ReasoningEffort), "tiers": get_args(ServiceTier)}


def is_valid_model_id(value: str | None) -> bool:
    return isinstance(value, str) and bool(MODEL_ID_PATTERN.fullmatch(value))


def _is_private_or_loopback_http(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host and bool(_INTERNAL_LABEL_PATTERN.fullmatch(host))
    return address.is_private or address.is_loopback or address.is_link_local


def loomex_base_url():
    base = (
        (
            os.environ.get("APP_DATA_AI_BASE_URL")
            or os.environ.get("APP_DATA_BOARD_LOOMEX_BASE_URL", "")
        )
        .strip()
        .rstrip("/")
    )
    if not base:
        return ""
    parsed = urlsplit(base)
    scheme_ok = parsed.scheme == "https" or (
        parsed.scheme == "http"
        and parsed.hostname is not None
        and _is_private_or_loopback_http(parsed.hostname)
    )
    if (
        not scheme_ok
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "AI provider requires an HTTPS upstream or an explicit private/loopback HTTP "
            "upstream without credentials"
        )
    return base


def provider_key():
    return (
        os.environ.get("APP_DATA_AI_API_KEY") or os.environ.get("APP_DATA_BOARD_LOOMEX_API_KEY", "")
    ).strip()


def provider_configured() -> bool:
    return bool(provider_key() and loomex_base_url())


def web_search_enabled():
    value = os.environ.get("APP_DATA_AI_WEB_SEARCH_ENABLED", "").strip().lower()
    return value not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class ProviderSettings:
    key: str
    base_url: str
    max_output_tokens: int = MAX_OUTPUT_TOKENS
    web_search_enabled: bool = True

    @property
    def configured(self) -> bool:
        return bool(self.key and self.base_url)

    @classmethod
    def from_env(cls):
        return cls(
            provider_key(),
            loomex_base_url(),
            web_search_enabled=web_search_enabled(),
        )


async def fetch_models(provider: ProviderSettings, *, client=None, allowed_models=None):
    if not provider.configured:
        raise HTTPException(503, "loomex_not_configured")
    owned = client is None
    if owned:
        client = httpx.AsyncClient(trust_env=False, follow_redirects=False)
    try:
        async with (
            asyncio.timeout(15),
            client.stream(
                "GET",
                provider.base_url + "/models",
                headers={
                    "Authorization": "Bearer " + provider.key,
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
                    "owned_by": owner if isinstance(owner, str) else "default",
                }
            )
        return models
    except (httpx.HTTPError, TimeoutError):
        raise HTTPException(503, "loomex_unavailable") from None
    finally:
        if owned:
            await client.aclose()


async def resolve_default_model(
    provider: ProviderSettings, *, client=None, missing_code="loomex_model_not_configured"
) -> str:
    models = await fetch_models(provider, client=client)
    if not models:
        raise HTTPException(503, missing_code)
    return models[0]["id"]


def install_model_discovery(router, path, *, allowed_models=None, generation_options=None):
    settings = ProviderSettings.from_env()
    capacity = asyncio.Semaphore(8)

    async def acquire_capacity():
        try:
            await asyncio.wait_for(capacity.acquire(), timeout=2)
        except TimeoutError:
            raise HTTPException(503, "loomex_busy") from None

    @router.get(path)
    async def list_models(actor: Actor):
        if not settings.configured:
            raise HTTPException(503, "loomex_not_configured")
        await acquire_capacity()
        try:
            models = await fetch_models(settings, allowed_models=allowed_models)
        finally:
            capacity.release()
        result = {
            "object": "list",
            "data": models,
            "default_model": models[0]["id"] if models else None,
        }
        if generation_options is not None:
            result["generation_options"] = generation_options
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
