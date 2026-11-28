# Phase G — CapRover container deployment

## Scope and safety boundary

The repository now has a root-level Dockerfile and CapRover `captain-definition`. The image runs the Phase F production WSGI entrypoint under Gunicorn. It does not run Flask's development server, seed demo data, create tables automatically, or run migrations during container startup.

This is deployment preparation, not authorization to deploy publicly. Production database migrations, DNS changes, provider credentials, public routing, and live payment/WhatsApp traffic require an explicit release approval.

## Image contract

- Build context: repository root.
- Dockerfile: `./Dockerfile`.
- CapRover definition: `./captain-definition`.
- Runtime working directory: `/app` (the backend source root).
- Internal HTTP port: `80` (CapRover app HTTP port must also be 80).
- Entrypoint: `gunicorn --config gunicorn.conf.py wsgi:app`.
- Runtime user: non-root `app`.
- Health check: `GET /health/ready` (includes PostgreSQL readiness).
- Persistent local path: `/app/instance`; production business data must remain in PostgreSQL, not SQLite.
- PostgreSQL client tools are included for the documented database backup/restore commands.

The build context excludes Git metadata, local virtual environments, all environment files, SQLite databases, backups, tests, audit bundles, and the duplicate project directories. Do not weaken these exclusions to make a build pass.

## CapRover app configuration

1. Create a dedicated CapRover app for the production web service.
2. Deploy the repository using its root `captain-definition` (Dockerfile build).
3. Set the app's container HTTP port to `80`.
4. Enable HTTPS and force HTTPS only after DNS points to CapRover and certificate issuance succeeds.
5. Do not publish PostgreSQL directly to the public internet. Use a managed PostgreSQL endpoint or a private network.
6. Keep the app container reachable only through CapRover's reverse proxy. Do not add an alternate public port.

## Required application environment

Set these in CapRover's app environment panel or secret store; never put real values in Git or the Docker image:

| Variable | Required value / guidance |
|---|---|
| `APP_ENV` | `production` |
| `SECRET_KEY` | Unique cryptographically random value, at least 32 characters |
| `DATABASE_URL` | Production PostgreSQL URL using `postgresql+psycopg://`, TLS required |
| `TRUSTED_HOSTS` | Exact public hostname(s), comma-separated, without scheme |
| `TRUSTED_PROXY_HOPS` | Exact trusted proxy count. Use `1` only when the request reaches the app through one CapRover proxy hop; account for any upstream proxy separately |
| `PROXY_ALLOW_IPS` | Exact source IP(s)/CIDR(s) of the trusted proxy as seen by Gunicorn. Do not assume loopback. Do not use `*` unless the app is network-isolated and only the trusted proxy can connect |
| `SESSION_COOKIE_SECURE` | `true` |
| `WTF_CSRF_ENABLED` | `true` |
| `RATE_LIMITS_ENABLED` | `true` |
| `WEB_CONCURRENCY` | Start at `2`; do not increase without recalculating the PostgreSQL pool budget |
| `GUNICORN_THREADS` | Start at `4` |
| `DB_POOL_SIZE` | `3` per worker |
| `DB_MAX_OVERFLOW` | `1` per worker |
| `DB_POOL_TIMEOUT` | `5` |
| `DB_POOL_RECYCLE` | `1800` |
| `DB_CONNECT_TIMEOUT` | `10` |

The default application pool footprint is 8 connections (2 workers × (3 pool + 1 overflow)), excluding migrations, backup jobs, and other services. Confirm the managed database connection budget before increasing concurrency.

Add the real provider and AI credentials only through the secret store, after a separately approved provider acceptance test. Do not copy staging credentials into production. PayDunya paid-state rules remain unchanged: an order is paid only after the existing authentic IPN plus authoritative confirmation/reconciliation checks pass.

## Reverse proxy trust is a release gate

CapRover's proxy topology and source addresses depend on the actual installation. Before setting proxy variables, inspect the live CapRover network and request path. Configure `TRUSTED_PROXY_HOPS` to the actual number of trusted hops and `PROXY_ALLOW_IPS` to the exact proxy source addresses. A guessed value can break HTTPS detection, client-IP rate limiting, or allow spoofed forwarding headers.

The proxy must forward the original HTTPS scheme and host. Verify the response has secure cookies and HSTS when accessed through public HTTPS. Do not enable HSTS until HTTPS and certificate renewal are confirmed.

## Database schema and first release

The container deliberately does not create or migrate the production schema automatically. This avoids multiple Gunicorn workers racing migrations and prevents an image restart from silently changing the production database.

Before the first release:

1. Verify the production database identity and connection budget without printing credentials.
2. Take a verified backup and ensure an encrypted off-host copy exists.
3. Review every pending additive migration in `backend/migrations/` against the production schema.
4. Apply the approved migrations once from a controlled one-off release environment, with `APP_ENV=production` and the production database secret loaded. Include the Phase F rate-limit migration before serving traffic.
5. Confirm `/health/ready` succeeds against the migrated database.
6. Perform owner login, tenant-isolated read checks, order creation/reconciliation checks, and payment-ledger consistency checks before routing customers.

Do not run `init_db.py`, `seed_demo.py`, or the local staging launcher against production. Do not assume staging migrations imply production has the same schema.

## Scheduled operations (separate process, not Gunicorn workers)

These scripts are one-shot jobs and must be scheduled outside the web worker pool:

- `APP_ENV=production python scripts/cleanup_rate_limits.py` — daily expired limiter cleanup.
- `APP_ENV=production BACKUP_DIR=/secure/path python scripts/database_backup.py --retention-days 14` — scheduled PostgreSQL backup; then encrypt and copy off-host to a separate account/region.
- `APP_ENV=production BOTIFY_ENABLE_WHATSAPP_DELIVERY_RETRY_WORKER=1 WHATSAPP_TOKEN=... python retry_whatsapp_deliveries.py` — only when WhatsApp retry processing is deliberately enabled and real provider credentials are configured.

Use a scheduler/one-off job mechanism with a single active instance. Do not run these loops inside every Gunicorn worker. Alert on failed/missed backups, failed restore drills, repeated delivery failures, and readiness failures. Test PostgreSQL backup and restore against a disposable restore target before relying on recovery.

## Health and rollout

- Liveness: `GET /health/live` (process-only).
- Readiness: `GET /health/ready` (PostgreSQL-backed; HTTP 503 until schema/connectivity is ready).
- CapRover/Docker health check uses readiness with a 90-second startup grace period.
- After deployment, check the container logs for startup/configuration errors; never print environment values.
- Verify HTTPS, secure cookies, CSRF-protected forms, tenant boundaries, and webhook callback reachability.
- Run provider sandbox acceptance separately. Do not use production PayDunya credentials for smoke tests.

## Rollback

Keep the previous known-good image/release available. Roll back the application image through CapRover if health checks fail. Database migrations are not automatically rolled back; use additive, backward-compatible schema changes and a separately reviewed database restore plan. Stop web and worker processes before a destructive restore.

## Phase G verification limitations

The development PC has no Docker Engine/CLI or CapRover CLI/access. Podman 5.4.2 is installed, but rootless Podman cannot initialize because `newuidmap` is missing; the build therefore could not start. No image was built or run, and no CapRover deployment, network inspection, proxy test, or public HTTPS check was performed. The deployment files and operational contract are prepared, but Phase G is not considered fully acceptance-tested until an actual image build and isolated CapRover staging deployment succeed.
