import os
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from app_data_service import cli, startup


class ApiStarted(BaseException):
    pass


def test_serve_retries_outage_then_replaces_process_without_migration_credential(
    monkeypatch, caplog
):
    monkeypatch.setenv("APP_DATA_MIGRATION_URL", "private-migration-fixture")
    monkeypatch.setenv("APP_DATA_DATABASE_URL", "private-runtime-fixture")
    attempts = []
    clock = [0]

    def sleep(seconds):
        assert seconds == startup.RETRY_SECONDS
        clock[0] += 120

    monkeypatch.setattr(startup.time, "sleep", sleep)
    monkeypatch.setattr(startup.time, "monotonic", lambda: clock[0])

    def initialize(url):
        assert url == "private-migration-fixture"
        assert "APP_DATA_MIGRATION_URL" not in os.environ
        attempts.append(clock[0])
        if len(attempts) < 3:
            raise OperationalError(None, None, OSError("private-error-fixture"))

    def execute(executable, arguments):
        assert len(attempts) == 3 and clock[0] > 60
        assert arguments[:4] == [
            executable,
            "-m",
            "uvicorn",
            "app_data_service.api:from_environment",
        ]
        assert arguments[arguments.index("--workers") + 1] == "1"
        assert "--no-proxy-headers" in arguments
        assert "websockets-sansio" in arguments
        assert "APP_DATA_MIGRATION_URL" not in os.environ
        assert os.environ["APP_DATA_DATABASE_URL"] == "private-runtime-fixture"
        raise ApiStarted

    monkeypatch.setattr(cli, "initialize_database", initialize)
    monkeypatch.setattr(cli.os, "execvp", execute)
    with pytest.raises(ApiStarted):
        cli.serve()
    assert "private-error-fixture" not in caplog.text
    assert "private-migration-fixture" not in caplog.text


@pytest.mark.parametrize("code", ["28P01", "42P01"])
def test_serve_does_not_retry_authentication_or_migration_sql_errors(monkeypatch, code):
    monkeypatch.setenv("APP_DATA_MIGRATION_URL", "private-fixture")
    failure = (OperationalError if code == "28P01" else ProgrammingError)(
        None, None, SimpleNamespace(sqlstate=code)
    )

    def initialize(_url):
        raise failure

    def unexpected(*_args):
        pytest.fail("A permanent failure must neither retry nor start the API")

    monkeypatch.setattr(cli, "initialize_database", initialize)
    monkeypatch.setattr(cli.os, "execvp", unexpected)
    monkeypatch.setattr(startup.time, "sleep", unexpected)
    with pytest.raises(type(failure)) as caught:
        cli.serve()
    assert caught.value is failure


def test_serve_requires_separate_migration_credential(monkeypatch):
    monkeypatch.delenv("APP_DATA_MIGRATION_URL", raising=False)
    with pytest.raises(ValueError, match="APP_DATA_MIGRATION_URL is required"):
        cli.serve()
