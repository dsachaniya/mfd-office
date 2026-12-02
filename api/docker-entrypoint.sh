#!/bin/sh
# api | worker | migrate | cli <args> | any other command
set -eu

case "${1:-api}" in
  api)
    shift || true
    # stops here, with every problem listed, when ENV=prod/staging settings are unsafe
    python -m app.cli check-config --no-db
    exec gunicorn app.main:app -c gunicorn.conf.py "$@"
    ;;
  worker)
    shift
    python -m app.cli check-config --no-db
    # exit code 75 asks to be restarted (a stuck job); the orchestrator's restart policy does that
    exec python -m app.jobs.worker --concurrency "${WORKER_CONCURRENCY:-4}" "$@"
    ;;
  migrate)
    shift
    python -m app.cli check-config --no-db
    alembic upgrade head
    exec python -m app.cli check-config
    ;;
  cli)
    shift
    exec python -m app.cli "$@"
    ;;
  *)
    exec "$@"
    ;;
esac
