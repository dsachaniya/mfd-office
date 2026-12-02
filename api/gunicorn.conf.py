"""gunicorn settings for the API image (docker-entrypoint.sh `api`). Every value reads an env var.

    WEB_CONCURRENCY        worker processes (default 2 per CPU, at most 8)
    PORT                   listen port (default 8000)
    FORWARDED_ALLOW_IPS    proxies whose X-Forwarded-For/-Proto are trusted. Default 127.0.0.1;
                           docker-compose.prod.yml sets "*" because only Caddy can reach the API there.
                           On ECS behind an ALB, set the VPC range.
    GUNICORN_TIMEOUT       seconds a request may take (default 120: large statement uploads)
"""

import multiprocessing
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = int(os.environ.get("WEB_CONCURRENCY") or min(8, max(2, multiprocessing.cpu_count() * 2)))
worker_class = "uvicorn_worker.UvicornWorker"
forwarded_allow_ips = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
proxy_allow_ips = forwarded_allow_ips
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "120"))
graceful_timeout = 30
keepalive = 5
max_requests = 2000  # recycle workers now and then, so a slow leak never grows
max_requests_jitter = 200
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("LOG_LEVEL", "info").lower()
# each worker imports the app itself: the database pool must not be shared across a fork
preload_app = False
worker_tmp_dir = "/dev/shm" if os.path.isdir("/dev/shm") else None


def on_starting(server):  # noqa: ARG001
    """Last line of defence when config.py does not yet call settings_guard itself."""
    from app import settings_guard
    from app.config import settings

    settings_guard.enforce(settings)
