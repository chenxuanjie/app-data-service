"""XY-CAR account, station data and installer release registration."""

from app_data_service.applications import ApplicationDefinition

from .assistant_sync import TABLES
from .routes import build_router

definition = ApplicationDefinition(
    id="xy_car_app",
    name="XY-CAR",
    schema="xy_car_app",
    personal_data=True,
    public_file_areas=("releases",),
    capabilities={
        "public_releases": 1,
        "station_data": 1,
        "sync_protocols": [1],
        "entities": list(TABLES),
    },
    router_factory=build_router,
    replication_tables=tuple(f"xy_car_app.{table}" for table in TABLES),
    sync_streams={
        f"xy_car_private_{table}": {
            "auto_subscribe": True,
            "query": f"SELECT {table}.* FROM xy_car_app.{table} "
            "WHERE auth.parameter('sync_scope') IS NULL AND deleted_at IS NULL "
            "AND dataset_id IN (SELECT id FROM core.datasets "
            "WHERE app_id=auth.parameter('app_id') AND app_id='xy_car_app' "
            "AND id IN (SELECT dataset_id FROM core.dataset_members WHERE user_id=auth.user_id()))",
        }
        for table in TABLES
    },
)
