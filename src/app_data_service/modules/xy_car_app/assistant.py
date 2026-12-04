"""Ordinary conversation profile for the XY-CAR assistant."""

from app_data_service.ai.provider import DEFAULT_MODEL  # noqa: F401
from app_data_service.ai.runtime import AssistantProfile, AssistantService, GenerationOptions

PATH = "/v1/apps/xy_car_app/ai/agent"

INSTRUCTIONS = (
    "You are a general AI assistant. "
    "Answer the user directly, clearly and naturally. "
    "Do not invent facts or claim access to app, vehicle or live data."
)


def instructions(context):
    language = "Chinese" if context.locale == "zh" else "English"
    return f"{INSTRUCTIONS} Reply in {language}."


def service():
    return AssistantService(
        AssistantProfile(
            app_id="xy_car_app",
            instructions=instructions,
            context_model=GenerationOptions,
            missing_provider_code="xy_car_model_not_configured",
        )
    )
