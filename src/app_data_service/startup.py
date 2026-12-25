"""Wait for transient PostgreSQL unavailability before starting a process."""

import logging
import time

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout

logger = logging.getLogger(__name__)
STARTUP_WAIT_SECONDS = 60
RETRY_SECONDS = 2


def transient_connection_error(error):
    original = getattr(error, "orig", None)
    code = getattr(original, "sqlstate", None)
    if code is not None:
        return code.startswith("08") or code in {"57P01", "57P02", "57P03"}
    # libpq can reject authentication before exposing a SQLSTATE. The message
    # stays local, while diagnostics contain only exception types and codes.
    message = str(original).lower()
    permanent = (
        "password authentication failed",
        "no password supplied",
        "no pg_hba.conf entry",
        "does not exist",
        "invalid connection option",
        "invalid dsn",
        "invalid sslmode",
    )
    return not any(reason in message for reason in permanent)


def wait_for_database(check, *, timeout=STARTUP_WAIT_SECONDS):
    # A long-running service may keep retrying; each connection/query still has
    # its own bounded timeout. Maintenance commands retain the default budget.
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            return check()
        except (DBAPIError, PoolTimeout) as error:
            code = getattr(getattr(error, "orig", None), "sqlstate", None)
            remaining = None if deadline is None else deadline - time.monotonic()
            if not transient_connection_error(error) or (remaining is not None and remaining <= 0):
                raise
            logger.warning("database_startup_wait error=%s sqlstate=%s", type(error).__name__, code)
            time.sleep(RETRY_SECONDS if remaining is None else min(RETRY_SECONDS, remaining))


def check_connection(engine):
    with engine.connect() as connection:
        connection.exec_driver_sql("SELECT 1")
