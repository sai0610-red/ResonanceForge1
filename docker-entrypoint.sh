#!/bin/sh
# Ensure DATA_DIR exists and is writable by the non-root app user, optionally run
# database migrations, then drop privileges and start the app.
#   RUN_MIGRATIONS=true  -> `alembic upgrade head` before the server starts
#                           (the app also migrates on startup; this makes failures
#                           visible before uvicorn binds the port).
set -eu
DATA_DIR="${DATA_DIR:-/app/data}"
mkdir -p "$DATA_DIR"

as_app() {
    if [ "$(id -u)" = "0" ]; then
        if command -v setpriv >/dev/null 2>&1; then
            setpriv --reuid=appuser --regid=appuser --init-groups -- "$@"
        else
            su -s /bin/sh appuser -c 'exec "$0" "$@"' -- "$@"
        fi
    else
        "$@"
    fi
}

if [ "$(id -u)" = "0" ]; then
    chown -R appuser:appuser "$DATA_DIR" || true
fi

case "${RUN_MIGRATIONS:-false}" in
    true|1|yes)
        echo "docker-entrypoint: alembic upgrade head" >&2
        as_app alembic upgrade head
        ;;
esac

if [ "$(id -u)" = "0" ]; then
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid=appuser --regid=appuser --init-groups -- "$@"
    fi
    exec su -s /bin/sh appuser -c 'exec "$0" "$@"' -- "$@"
fi

exec "$@"
