#!/bin/sh
# Run beside the private Compose. Optional first argument selects another Compose file.
set -eu
cd "$(dirname "$0")"
compose_file=${1:-postgresql-database.api.compose.yml}
docker_bin=$(command -v docker || true)
if [ -z "$docker_bin" ]; then
    docker_bin=/var/packages/ContainerManager/target/usr/bin/docker
fi
lock_dir="${compose_file}.deploy-lock"
if ! mkdir "$lock_dir" 2>/dev/null; then
    echo 'An API deployment is already running.' >&2
    exit 1
fi
trap 'rmdir "$lock_dir"' EXIT
compose() { "$docker_bin" compose -f "$compose_file" "$@"; }
compose config --quiet
if compose config --services | grep -qx postgres; then
    compose up -d --wait --wait-timeout 300 postgres
fi
compose pull api migrate
log_file="migration-$(date +%Y%m%dT%H%M%S).log"
if compose run --rm -T --no-deps --pull never migrate >"$log_file" 2>&1; then
    cat "$log_file"
else
    result=$?
    cat "$log_file" >&2
    echo "Migration failed with exit code $result. Log saved in $log_file" >&2
    exit "$result"
fi
compose stop --timeout 30 api
compose rm --force api
compose up -d --no-deps --pull never --wait --wait-timeout 180 api
echo 'API deployment completed. The migration container has been removed.'
