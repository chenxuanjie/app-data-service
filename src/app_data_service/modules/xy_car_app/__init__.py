"""XY-CAR account, station data and installer release registration."""

from app_data_service.applications import ApplicationDefinition

from .assistant_sync import TABLES, history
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
    replication_tables=history.replication_tables,
    sync_streams=history.sync_streams,
)
