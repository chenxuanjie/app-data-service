"""Compatibility imports; assistant provider configuration is platform-owned."""

from app_data_service.ai.provider import (  # noqa: F401
    AGENT_MODELS,
    MODEL_LIST_MAX_BYTES,
    install_model_discovery,
    loomex_base_url,
)
