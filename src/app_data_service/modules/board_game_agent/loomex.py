"""Compatibility imports; assistant provider configuration is platform-owned."""

from app_data_service.ai.provider import (  # noqa: F401
    MODEL_LIST_MAX_BYTES,
    install_model_discovery,
    is_valid_model_id,
    loomex_base_url,
    provider_configured,
    resolve_default_model,
)
