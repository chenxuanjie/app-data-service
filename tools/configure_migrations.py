"""Run migration and the API sequentially in one container without host scripts."""


def configure_migrations(configuration):
    services = configuration["services"]
    api = services["api"]
    environment = api["environment"]
    previous = services.get("migrate", {})
    url = environment.get("APP_DATA_MIGRATION_URL") or previous.get("environment", {}).get(
        "APP_DATA_DATABASE_URL"
    )
    if not url:
        raise ValueError("An existing migration database URL is required")
    environment["APP_DATA_MIGRATION_URL"] = url
    api["command"] = ["app-data", "serve"]
    api.setdefault("healthcheck", {})["start_period"] = "90s"
    dependencies = api.get("depends_on", {})
    if isinstance(dependencies, dict):
        dependencies.pop("migrate", None)
    else:
        dependencies = [name for name in dependencies if name != "migrate"]
    if dependencies:
        api["depends_on"] = dependencies
    else:
        api.pop("depends_on", None)
    services.pop("migrate", None)
