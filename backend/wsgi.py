"""Production WSGI entrypoint; development/staging use their own launchers."""
from __future__ import annotations

import os

environment = os.environ.get("APP_ENV", "").strip().lower()
if environment not in {"production", "prod"}:
    raise RuntimeError("wsgi.py requires APP_ENV=production.")

from app import app  # noqa: E402

try:
    proxy_hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "0"))
except ValueError as exc:
    raise RuntimeError("TRUSTED_PROXY_HOPS must be a non-negative integer.") from exc

if proxy_hops < 0 or proxy_hops > 5:
    raise RuntimeError("TRUSTED_PROXY_HOPS must be between 0 and 5.")

if proxy_hops:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=proxy_hops,
        x_proto=proxy_hops,
        x_host=proxy_hops,
        x_port=proxy_hops,
        x_prefix=0,
    )
