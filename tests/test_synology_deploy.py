import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("failure", ["none", "pull", "migration", "stop", "remove"])
def test_deploy_removes_old_api_only_after_migration_succeeds(tmp_path, failure):
    script = tmp_path / "deploy-api.sh"
    script.write_text(
        (ROOT / "deploy/synology/deploy-api.sh").read_text(encoding="utf-8"),
        encoding="utf-8",
        newline="\n",
    )
    (tmp_path / "failure").write_text(failure, encoding="utf-8")
    (tmp_path / "state").write_text("old-running", encoding="utf-8")
    docker = tmp_path / "docker"
    docker.write_text(
        """#!/bin/sh
set -eu
cd "$(dirname "$0")"
printf '%s\\n' "$*" >> calls
failure=$(cat failure)
case "$*" in
  *'config --services') printf 'api\\nmigrate\\n' ;;
  *'pull api migrate') [ "$failure" != pull ] || exit 9 ;;
  *'run --rm -T --no-deps --pull never migrate')
    [ "$failure" != migration ] || exit 9
    echo migrated > migration-completed ;;
  *'stop --timeout 30 api')
    [ -f migration-completed ] || exit 20
    [ "$failure" != stop ] || exit 9
    echo stopped > state ;;
  *'rm --force api')
    [ "$(cat state)" = stopped ] || exit 21
    [ "$failure" != remove ] || exit 9
    echo removed > state ;;
  *'up -d --no-deps --pull never --wait --wait-timeout 180 api')
    [ "$(cat state)" = removed ] || exit 22
    echo new-running > state ;;
esac
""",
        encoding="utf-8",
        newline="\n",
    )
    prefix = ["wsl", "-d", "Ubuntu", "--exec"] if os.name == "nt" else []
    directory = (
        subprocess.check_output([*prefix, "wslpath", "-a", str(tmp_path)], text=True).strip()
        if os.name == "nt"
        else str(tmp_path)
    )
    subprocess.run([*prefix, "chmod", "+x", directory + "/docker"], check=True, timeout=15)
    result = subprocess.run(
        [*prefix, "env", f"PATH={directory}:/usr/bin:/bin", "sh", directory + "/deploy-api.sh"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    state = (tmp_path / "state").read_text(encoding="utf-8").strip()
    assert not (tmp_path / "postgresql-database.api.compose.yml.deploy-lock").exists()
    if failure == "none":
        assert result.returncode == 0, result.stderr
        assert state == "new-running"
        assert calls.index("run --rm") < calls.index("stop --timeout") < calls.index("rm --force")
        assert calls.index("rm --force") < calls.index("up -d --no-deps")
    else:
        assert result.returncode == 9
        assert "up -d --no-deps" not in calls
        assert state == ("stopped" if failure == "remove" else "old-running")
