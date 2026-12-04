"""Wait for transient PostgreSQL unavailability before starting a process."""

import logging
import time

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

logger = logging.getLogger(__name__)
STARTUP_WAIT_SECONDS = 60
RETRY_SECONDS = 2


def wait_for_database(check, *, timeout=STARTUP_WAIT_SECONDS):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return check()
        except (DBAPIError, PoolTimeout) as error:
            code = getattr(getattr(error, "orig", None), "sqlstate", None)
            transient = code is None or code.startswith("08") or code in {"57P01", "57P02", "57P03"}
            remaining = deadline - time.monotonic()
            if not transient or remaining <= 0:
                raise
            logger.warning("database_startup_wait error=%s sqlstate=%s", type(error).__name__, code)
            time.sleep(min(RETRY_SECONDS, remaining))


def check_connection(engine):
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
