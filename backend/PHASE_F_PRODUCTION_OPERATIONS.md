# Phase F — Production infrastructure and operations

## Runtime contract

The active application remains the Flask monolith in app.py. Production must start through Gunicorn and wsgi.py, not python app.py or the local staging launcher:

~~~bash
gunicorn --config gunicorn.conf.py wsgi:app
~~~

wsgi.py refuses to start unless APP_ENV=production (or prod). The production app also refuses to start when:

- SECRET_KEY is missing or shorter than 32 characters.
- DATABASE_URL is missing, SQLite, or a non-PostgreSQL dialect.
- SESSION_COOKIE_SECURE or CSRF protection is disabled.
- TRUSTED_HOSTS is empty.
- Persistent rate limiting is explicitly disabled.

Use .env.production.example as a variable-name template only. Put actual values in the deployment's secret manager. Never commit .env, .env.staging, a populated production env file, database URLs, or provider credentials.

## Gunicorn sizing and database connections

Defaults are two gthread workers with four request threads each. Each process gets a SQLAlchemy pool of three connections plus one overflow connection. The default maximum application pool footprint is therefore:

~~~text
WEB_CONCURRENCY × (DB_POOL_SIZE + DB_MAX_OVERFLOW) = 2 × (3 + 1) = 8
~~~

This excludes migration/backup/admin sessions and other services. Tune the values to the actual PostgreSQL connection budget before scaling workers. Do not increase worker count without recalculating the pool budget. Gunicorn does not preload the app; each worker creates its own process-local SQLAlchemy engine.

The Gunicorn access log intentionally records method, status and elapsed time only. It does not log URL paths or query strings, because signed demo paths and payment callback parameters can contain bearer-like values. Application request logs use Flask route templates rather than concrete paths.

## Reverse proxy and HTTPS

Set:

- TRUSTED_HOSTS to comma-separated public hostnames only (no scheme).
- TRUSTED_PROXY_HOPS to the exact number of trusted reverse-proxy hops.
- PROXY_ALLOW_IPS to the exact proxy source IPs/ranges Gunicorn should trust.
- SESSION_COOKIE_SECURE=true.
- WTF_CSRF_ENABLED=true.

ProxyFix is enabled only when TRUSTED_PROXY_HOPS is non-zero. Do not set it to a guessed value. Do not use PROXY_ALLOW_IPS=* unless the app is network-isolated and only the trusted proxy can reach the Gunicorn listener. The proxy must terminate HTTPS and forward the correct scheme/host headers. Confirm public HTTPS and certificate renewal separately before production acceptance.

Production responses add X-Content-Type-Options, Referrer-Policy, X-Frame-Options, and HSTS when Flask sees a secure request. HSTS is not a substitute for a working HTTPS reverse proxy.

## Health checks

- GET /health and /health/live: process liveness; intentionally independent of database availability.
- GET /health/ready: executes SELECT 1; returns 503 when the database cannot be reached.

Configure the hosting platform's readiness check to use /health/ready and liveness to use /health/live. Do not expose database error details in health responses.

## Persistent request rate limiting

Rate limits are database-backed and shared across Gunicorn workers. They use HMAC-SHA256 bucket keys; raw IP addresses and request bodies are not persisted.

| Endpoint | Limit |
|---|---:|
| POST /login and login page requests | 30 per IP / 15 minutes, in addition to the existing 5-failure email+IP throttle |
| POST /register and registration page requests | 5 per IP / hour |
| /demo | 30 per IP / 10 minutes |
| /demo/trial/<token> | 60 per IP / 10 minutes |
| POST /demo/chat | 10 per IP / minute |
| POST /demo/reset | 5 per IP / 10 minutes |

The limiter fails closed with 503 if its database table cannot be reached. It returns 429 with Retry-After when a bucket is exceeded. Meta and PayDunya callbacks are deliberately excluded from these application-level limits so legitimate provider retries are not accidentally blocked; configure provider-aware edge/WAF limits for webhook routes without interfering with signed callback retries.

The additive schema migration is migrations/add_rate_limit_bucket.py.

- Approved staging migration: applied successfully.
- Staging idempotency check: second run reported no schema changes.
- Production migration: not run.

For production, take a database backup first, then run the migration from the production release environment with all production environment variables loaded:

~~~bash
APP_ENV=production ../.venv/bin/python scripts/apply_rate_limit_migration.py
~~~

Do not deploy with application rate limiting enabled until the table exists. Run cleanup daily:

~~~bash
APP_ENV=production ../.venv/bin/python scripts/cleanup_rate_limits.py
~~~

Cleanup removes hashed counters older than two days; it does not affect login failure records or customer/order data.

## Database backups

scripts/database_backup.py supports:

- SQLite online backups using SQLite's backup API and PRAGMA integrity_check.
- PostgreSQL custom-format backups using pg_dump.

Backups are written with mode 0600 into a mode 0700 directory. A JSON manifest stores the database name, size and SHA-256 checksum. The default retention is 14 days. The default output directory is backend/instance/backups/, which is ignored by Git.

Example scheduled backup command:

~~~bash
APP_ENV=production BACKUP_DIR=/var/backups/elyro \
  ../.venv/bin/python scripts/database_backup.py --retention-days 14
~~~

PostgreSQL backups require the PostgreSQL client tools (pg_dump). They use PGPASSWORD in the child process environment rather than placing the password in command-line arguments. The backup utility does not upload backups off-host. Production must additionally copy encrypted backups to a separate account/region or provider-managed backup store, alert on missed/failed backups, and retain access controls independent of the application host.

The current development PC does not have pg_dump or pg_restore installed. SQLite backup/restore behavior is tested here; PostgreSQL dump/restore has not been executed in this environment.

## Restore procedure

Restore is destructive and requires both an explicit --apply flag and an exact database-name confirmation. It verifies a generated backup's manifest/checksum when present and checks SQLite integrity. Before applying a restore it automatically takes a safety backup of the current target.

1. Stop all web and worker processes that use the target database.
2. Verify the backup file, manifest and intended target database.
3. Run a dry-run first.
4. Only after verifying the target name and backup, repeat with --apply.
5. Restart services and check /health/ready, login, tenant-scoped reads, order state and payment ledger consistency.

Example:

~~~bash
../.venv/bin/python scripts/database_restore.py /secure/path/backup.dump \
  --confirm-database YOUR_DATABASE_NAME

../.venv/bin/python scripts/database_restore.py /secure/path/backup.dump \
  --confirm-database YOUR_DATABASE_NAME --apply
~~~

For SQLite, --confirm-database is the target database filename. For PostgreSQL, it is the database name. PostgreSQL restore requires pg_restore and uses a single transaction with --clean --if-exists; test the procedure against a disposable restore target before relying on it for production recovery.

A backup is not considered production-ready until an off-host copy exists and a timed restore drill has succeeded.

## Staging and production boundary

- The rate-limit table was applied only to the approved staging PostgreSQL database (neondb) and the migration was re-run idempotently.
- No production database migration was run.
- No public server, DNS, reverse proxy, firewall, provider credential, payment setting, or WhatsApp setting was changed.
- No production Gunicorn process was started.
- Phase G remains responsible for CapRover/container deployment and its platform-specific proxy/network configuration.

## Phase F verification and remaining acceptance gates

- Persistent limiter tests cover atomic fixed-window counting, independent IP buckets, endpoint response limits and hashed identifiers.
- Health tests cover liveness, successful readiness and fail-closed database readiness.
- SQLite backup/restore tests cover online backup, checksum manifest, restrictive file permissions, dry-run, exact target confirmation, safety backup and restore round-trip.
- Gunicorn configuration syntax was validated with gunicorn --check-config.
- Production WSGI startup was checked to reject SQLite.
- PostgreSQL pg_dump/pg_restore, production proxy/header behavior, off-host encrypted backup, restore drills, edge/WAF policy and public HTTPS remain external acceptance gates.
