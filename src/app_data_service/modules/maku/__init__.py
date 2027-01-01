"""Installer distribution and authenticated, stateless subtitle translation."""

from app_data_service.applications import ApplicationDefinition

from .routes import build_router

definition = ApplicationDefinition(
    id="maku",
    name="叠幕 · Maku",
    schema="maku",
    personal_data=False,
    public_file_areas=("releases",),
    capabilities={"public_releases": 1, "subtitle_translation": 1},
    router_factory=build_router,
)
