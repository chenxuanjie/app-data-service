"""Move deployment-only credentials and commands into a disposable Compose service."""

from copy import deepcopy


def configure_migrations(configuration):
    services = configuration["services"]
    api = services["api"]
    environment = api["environment"]
    previous = services.get("migrate", {})
    url = environment.pop("APP_DATA_MIGRATION_URL", None) or previous.get("environment", {}).get(
        "APP_DATA_DATABASE_URL"
    )
    if not url:
        raise ValueError("An existing migration database URL is required")
    api["command"] = [
        "python",
        "-m",
        "uvicorn",
        "app_data_service.api:from_environment",
        "--factory",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--workers",
        "1",
        "--ws",
        "websockets-sansio",
        "--ws-max-size",
        "16384",
        "--no-access-log",
        "--no-proxy-headers",
    ]
    api.setdefault("healthcheck", {})["start_period"] = "90s"
    migration = {
        "image": api["image"],
        "pull_policy": api.get("pull_policy", "never"),
        "restart": "no",
        "profiles": ["maintenance"],
        "command": ["app-data", "initialize"],
        "environment": {"APP_DATA_DATABASE_URL": url},
        "mem_limit": "256m",
    }
    for key in ("platform", "networks", "extra_hosts"):
        if key in api:
            migration[key] = deepcopy(api[key])
    services["migrate"] = migration
