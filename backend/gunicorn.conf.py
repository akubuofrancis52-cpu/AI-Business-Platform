"""Production Gunicorn settings with bounded workers and safe access logs."""
import os
from pathlib import Path


def _positive_int(name, default, maximum):
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer.") from exc
    if value < 1 or value > maximum:
        raise RuntimeError(f"{name} must be between 1 and {maximum}.")
    return value


bind = f"0.0.0.0:{_positive_int('PORT', 8000, 65535)}"
workers = _positive_int("WEB_CONCURRENCY", 2, 8)
worker_class = "gthread"
threads = _positive_int("GUNICORN_THREADS", 4, 16)
timeout = _positive_int("GUNICORN_TIMEOUT", 90, 600)
graceful_timeout = _positive_int("GUNICORN_GRACEFUL_TIMEOUT", 30, 300)
keepalive = 5
max_requests = 1000
max_requests_jitter = 100
preload_app = False
forwarded_allow_ips = os.environ.get("PROXY_ALLOW_IPS", "127.0.0.1")
accesslog = "-"
errorlog = "-"
capture_output = True
loglevel = os.environ.get("LOG_LEVEL", "info").lower()
# Do not log query strings: provider callbacks may carry sensitive tokens.
access_log_format = '%(m)s %(s)s %(L)s'
if Path("/dev/shm").is_dir():
    worker_tmp_dir = "/dev/shm"
