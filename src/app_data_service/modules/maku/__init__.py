"""Maku distributes installers without client accounts or server-side media."""

from app_data_service.applications import ApplicationDefinition

definition = ApplicationDefinition(
    id="maku",
    name="叠幕 · Maku",
    schema="maku",
    personal_data=False,
    public_file_areas=("releases",),
    capabilities={"public_releases": 1},
)
