# ELYRO architecture and roadmap status

**Checked:** 2026-11-28
**Active checkout:** `/home/kamsi/AI-Business-Platform`
**Branch:** `main`
**Important:** this checkout contains extensive pre-existing uncommitted work. No reset, cleanup, commit, push, rebase, or duplicate-folder deletion was performed.

## Current architecture map

| Area | Current source of truth | Notes |
|---|---|---|
| Flask entrypoint and web routes | `backend/app.py` | Large monolithic Flask application; keep as the active entrypoint until incremental route extraction is tested |
| ORM models | `backend/models/` | SQLAlchemy models, including tenant, order, payment, customer, conversation, inventory, and WhatsApp message state |
| AI orchestration | `backend/services/ai/agent.py` | Central agent and intent routing |
| AI provider | `backend/services/ai/openai_provider.py` | Groq primary, OpenRouter fallback when both are configured |
| Order execution and pricing | `backend/services/ai/order_executor.py`, `backend/services/ai/agent_tools.py`, `backend/services/order_pricing.py`, `backend/services/order_lifecycle.py` | Deterministic order mutation, tenant pricing snapshots, lifecycle transitions |
| Inventory | `backend/services/inventory.py` | Reservation/consume/release workflow |
| Payments | `backend/services/payments/` and `backend/app.py` | PayDunya invoice, callback/IPN verification, payment-state integrity |
| WhatsApp | `backend/app.py`, `backend/services/whatsapp.py`, `backend/models/whatsapp_message.py` | Signed webhook, idempotent processing, durable reply outbox and retry worker |
| Web UI | `backend/templates/`, `backend/static/` | Active Flask/Jinja UI |
| Schema changes | `backend/migrations/` and `backend/run_staging.py` | Explicit idempotent migration scripts; no Alembic configuration found |

The following directories are currently empty: root `frontend/`, `backend/app/`, and `backend/routes/`. No Dockerfile, CapRover `captain-definition`, Procfile, WSGI module, package manifest, or Vite configuration was found in the active checkout. The `AI-Business-Platform-main/` directory is a separate duplicate copy and `G0DM0D3/` is a separate project; neither was merged or deleted.

## Roadmap status

| Phase | Status on 2026-11-28 | Remaining work / constraint |
|---|---|---|
| 0. Architecture consolidation | **Durable lease and turn-effect recovery integrated** | A read-only audit found 99 shared backend paths (50 identical, 49 different). The durable WhatsApp lease was adapted to the active singular `whatsapp_message` table. The turn-effect ledger was independently adapted to active order paths; duplicate preview creation/additive item mutations are fenced, and conversation history is unique per inbound message. Code-switch language and TTS remain deferred. No duplicate code was blindly copied |
| 1. Authentication | **Core sign-in hardening implemented; Phase A audit pass completed** | Required secret, secure cookie policy, CSRF, POST-only full-session logout, 12-character minimum for new passwords, hashed email/IP login throttling (5 failures per 15-minute window), and a 12-hour sliding authenticated-session lifetime are in place. Password reset and email verification remain blocked by missing SMTP configuration; edge-level limits and external credential rotation remain operational gates |
| 2. Agent intelligence | **Core reliability improved** | Classifier failures/invalid labels remain unresolved rather than being mislabeled as chat; Groq retries then fails over to OpenRouter. Full real-provider evaluation and fallback monitoring remain |
| 3. Persistent memory | **Core memory safeguards improved** | French explicit likes/dislikes/preferences are now extracted; order-derived memory rejects mismatched customer/business ownership; explicit like/dislike conflict resolution and tenant scoping are tested. Retention, correction UI, and customer-data deletion/export remain |
| 4. WhatsApp | **Durable outbox, fenced worker leases, turn idempotency, and delivery receipts integrated** | Lease columns/indexes, `turn_effects`, unique conversation-message index, and outbound provider delivery-receipt columns are applied to approved staging. Signed `statuses[]` callbacks persist sent/delivered/read/failed and provider errors. Synthetic signed callback tests pass; persisted acceptance receipts prevent retry sends after a known provider acceptance. Real Meta E2E remains blocked because staging intentionally blanks outbound credentials |
| 5. Ordering and fulfilment | **Phase D tenant-configurable fulfilment and manual order lines implemented** | Restaurants can configure delivery/pickup availability, min order, base and zone fees, delivery-fee taxability, preparation estimates, order pause, timezone-aware weekly hours, and schedule enforcement. WhatsApp preview and confirmation revalidate policy and delivery zone; customers can switch fulfilment before confirmation. Order snapshots preserve fee/zone/prep/tax rules. Manual dashboard orders now create real menu-backed OrderItem rows and reserve inventory atomically. Address-zone matching is text-based, not geocoding; real provider E2E and PostgreSQL concurrency acceptance remain external gates |
| 6. Live Order Desk | **Implemented and staged** | Pending-order feed, three-ping alert, 15-second repeat, durable staff acknowledgement, tenant-scoped API, and CSRF-protected acknowledgement |
| 7. Human supervision | **Initial flow implemented and staged** | Owner can switch a customer to staff takeover; text, voice-note, and image inbound messages are queued; human replies use the durable WhatsApp outbox. An owner-only central inbox now lists pending messages oldest-first and links to the customer conversation. Voice/image items currently appear as placeholders in the dashboard; staff may need to view the original attachment in WhatsApp. Rule-based automatic escalation now routes explicit human requests, allergy/intolerance concerns, payment/refund disputes, and clear complaints into staff mode before the AI or order tools run. The inbox displays the detected reason. Staff accounts/roles/assignment and broader low-confidence escalation remain |
| 8. Voice notes | **Existing transcription pipeline** | Human takeover deliberately bypasses AI transcription and queues a voice-note placeholder; review attachment access in the staff UI |
| 9. Real-time voice calls | **Not implemented** | Requires a telephony/voice provider and separate product/security design |
| 10. Payments | **Phase C PayDunya integrity hardening implemented; external acceptance pending** | Both dashboard and WhatsApp checkout paths retain real PayDunya confirmation. IPN and confirmation-response hashes, exact invoice token, completed status, tenant/order custom data, XOF currency, Decimal amount, and transaction uniqueness are checked. Failed/cancelled invoices are recorded and can be retried; a completed payment for a cancelled order is flagged `NeedsReview` without reactivating or marking the order paid. Provider response bodies are redacted from logs. Real sandbox E2E and PostgreSQL concurrency acceptance remain blocked/pending |
| 11. Dashboard redesign | **Existing Flask UI** | Root React frontend is empty; a redesign requires a separate frontend build and migration plan |
| 12. Multi-tenant audit | **Route-level owner isolation coverage expanded** | Cross-tenant route tests now cover dashboard, menu search/edit/delete, orders, customers, settings, AI, inbox, customer profile, live-order APIs, payment status, and representative mutations. Query, file, and background-worker isolation review remains |
| 13. Observability and evaluation | **Phase E core instrumentation and offline intent evaluation implemented** | Privacy-safe structured HTTP/agent lifecycle, fast-intent, provider retry/failover, and deterministic tool outcome events are emitted. Versioned bilingual/code-switched intent dataset and offline evaluator added. Live model quality scoring, durable metrics aggregation, dashboards, distributed tracing, and active alert delivery remain production gates |
| 14. Production hardening | **Phase F core infrastructure implemented; external launch gates remain** | Production WSGI/Gunicorn, fail-closed production config, health/readiness, persistent endpoint limits, and backup/restore tooling are in place. PostgreSQL backup/restore drill, off-host encrypted backups, edge/WAF, production proxy/HTTPS, SMTP recovery and operational alerting remain |
| 15. CapRover deployment | **Deployment artifacts implemented; runtime acceptance pending** | Root Dockerfile, CapRover captain-definition, secret-safe Docker build context, non-root Gunicorn image, readiness health check, and CapRover operations runbook added. Docker Engine/CLI and CapRover access are unavailable; Podman 5.4.2 cannot initialize rootless mode because `newuidmap` is missing |

## Phase A checkpoint — security and tenant isolation (2026-11-28)

- Confirmed the active checkout still has extensive pre-existing uncommitted work; preserved it and created timestamped pre-change copies for the two code/test files changed in this checkpoint.
- Added a 12-hour sliding lifetime for authenticated browser sessions. Successful login clears pre-authentication session state and marks the new signed session permanent; logout still clears the entire session.
- Expanded cross-tenant route regression coverage for customer profiles, menu search, payment status, order modification/cancellation/status/payment, PayDunya initiation, AI order modification, and anonymous access to protected business/API routes.
- Reviewed the fail-closed `SECRET_KEY` startup requirement, Secure/HttpOnly/SameSite cookie settings, CSRF enforcement and provider-specific webhook exemptions, password policy, database-backed login throttling, logout, and the owner-scoped business route patterns.
- Local working-tree and locally available Git-history scans found no matches for common Meta, OpenAI, GitHub, AWS key, or private-key patterns. No dedicated `gitleaks`/`trufflehog` scanner is installed; this is not proof that secrets were never exposed in other copies, logs, screenshots, or remote history.
- Focused security/tenant suite: **37 passed**. Full backend regression: **209 passed, 1 skipped**. `git diff --check` and Python compilation are included in the final checkpoint verification.
- **External launch gates, not code-complete:** configure edge/WAF rate limits; rotate any Meta/provider credentials that may have been exposed outside this local scan; configure SMTP before password reset/email verification; review production session settings behind HTTPS. No live provider credentials were requested or changed.
- **Scope boundary:** this completes the first Phase A code-review/hardening pass, not a formal penetration test or complete proof of isolation for every query, file, and background worker. The remaining deeper isolation review stays in the roadmap and must be completed before production approval.

## Phase B checkpoint — order and WhatsApp reliability (2026-11-28)

- Extended turn-effect fencing from preview creation and additive item changes to active-order remove, set quantity, replace, cancel, active-order cancellation, and pending-preview discard. Effect keys are stable and scoped to the order, target line, action, and relevant payload; effect claims share the mutation transaction so inventory rollback also rolls back the claim.
- Serialized concurrent pending-preview replacement by locking the tenant-scoped customer row. Active-order lookup/modification and pending-order confirmation already use row locks; confirmation also remains protected by the unique `Order.pending_order_id` index and duplicate-conflict recovery.
- Added synchronous WhatsApp lease validation before an AI/media worker starts. A worker whose ownership token is no longer current cannot begin side effects. Completion, failure, response persistence, and delivery now reject a missing or stale owner token when a durable lease exists.
- Fixed synchronous webhook rejection handling to fail a just-claimed row using its exact database owner token; unsupported message types now clear their lease fields when marked ignored.
- Added outbound Meta WAMID persistence and `biz_opaque_callback_data` correlation. Signed status callbacks now persist `sent`, `delivered`, `read`, and `failed`, provider error code/title, and event timestamp. Out-of-order/stale statuses cannot downgrade a later state; a persisted provider acceptance receipt prevents a retry worker from resending after a crash.
- Added an additive, idempotent staging migration for delivery receipt fields and unique provider WAMID indexing. Applied to the approved staging database; a second run added no columns, confirming idempotence. Staging continues to block real Meta and PayDunya credentials.
- Dashboard order quantity/removal edits now lock order and line records and reconcile ingredient reservations in the same transaction; insufficient stock returns HTTP 409 and rolls back the edit.
- Focused reliability tests cover replayed order actions, pending previews, worker lease fencing, synchronous webhook failures, saved-reply delivery-only retries, signed delivery receipts, provider WAMID correlation, and inventory rollback.
- Full backend regression after Phase B changes: **228 passed, 1 skipped**. Python compilation and `git diff --check` passed.
- **External acceptance gates remain:** real Meta sandbox/phone E2E for inbound/outbound, media, status callbacks, and provider timeouts; PostgreSQL multi-worker contention tests; monitoring/alerting for failed or undelivered replies. An ambiguous network timeout after Meta accepts a send can still cause a duplicate outbound reply on retry; AI/order mutations remain protected from replay.

## Staging state

- Local staging server: `http://127.0.0.1:5001` (loopback only; Flask development server, not production hosting).
- Dedicated staging database identity was verified against the approved Neon staging endpoint without printing its URL or credentials.
- The live database matched all 17 SQLAlchemy model tables and columns after the migrations below. WhatsApp outbox migration re-ran with no changes; lease migration added `owner_token` and `lease_expires_at` plus both indexes. Turn-effect migration added `turn_effects` and the unique conversation-message index after a read-only duplicate check found 12 conversation rows, 0 tagged rows, and 0 duplicate keys. Direct schema query passed.
- Applied and re-ran idempotently: `add_order_staff_acknowledgement`, `add_human_supervision`, and `add_login_throttle`.
- Smoke checks: `/login` returned 200 with `X-Request-ID`; unauthenticated live-order API returned 401; unauthenticated human-takeover/reply POSTs were stopped by CSRF with 400. A real local staging login test produced five invalid-login responses (200) followed by the expected 429 and `Retry-After`; its test throttle row was deleted afterwards.
- Staging intentionally has no PayDunya or WhatsApp outbound credentials. The local launcher binds to loopback and uses an explicit HTTP-only cookie exception; public HTTPS staging/production must not use that exception.

## Verification

Latest complete backend run after Phase D fulfilment implementation: **263 passed** (`--ignore=test_openrouter.py`; the external live-provider test was intentionally excluded). Phase A focused security/tenant suite: **37 passed**. Phase B focused reliability suites and Python compilation passed; `git diff --check` passed. Staging `/` and `/login` both returned HTTP 200; `/health` is not a configured route (404).

Git is `main`, 26 commits ahead and 1 behind its upstream at the time of inspection. The working tree had 235 modified/untracked paths at the latest inspection (including pre-existing user work, newly added tests/docs, and safety backups created during this session). This state is intentionally preserved; no Git history or uncommitted work was changed beyond the code and test additions described in this audit.

## Next safe sequence

1. Extend turn-effect coverage to any remaining non-idempotent order/fulfilment mutations and verify crash/retry boundaries; current guards cover preview replacement, additive item changes, and conversation persistence.
2. Finish staff accounts, role permissions, conversation assignment, and broader human-escalation rules.
3. Implement tenant-configurable delivery availability, delivery fees, minimum-order rules, and address/zone handling with immutable order snapshots.
4. Complete the route/query/file/background-worker tenant audit and customer-memory retention/export/delete controls.
5. Add password recovery and email verification once SMTP is configured; add edge-level rate limiting and production WSGI/HTTPS/backup monitoring.
6. Run real-provider model evaluation and PayDunya/Meta staging E2E only when isolated sandbox credentials and the WhatsApp phone number are ready. Then prepare CapRover deployment.


## Phase C checkpoint — PayDunya and payment-provider reliability (2026-11-28)

- Audited both active checkout paths: the dashboard invoice route in `backend/app.py` and the WhatsApp order path through `services/ai/agent_tools.py` → `services/payments/paydunya.py`. Both persist the provider invoice token and use the same server-side reconciliation path.
- IPN authenticity remains mandatory using PayDunya's documented SHA-512 Master Key hash. The authoritative confirmation API response hash is now verified as well; a valid IPN alone does not set paid state.
- Reconciliation now requires the returned invoice token to match the requested token, and completed invoices must carry provider-persisted `custom_data` matching both `order_id` and `business_id`. Only PayDunya's documented `completed` status is accepted; undocumented success aliases fail closed.
- Amount comparison now uses `Decimal`, checks the immutable order currency remains XOF, and rejects fractional XOF totals instead of silently truncating/rounding the checkout amount. Transaction identifiers are bounded and cannot be reused across orders. The Payment ledger's tenant is checked before mutation.
- Failed/cancelled invoices are recorded as terminal Payment ledger states while orders remain Unpaid; the terminal token is cleared so active orders can retry. Delayed callbacks for the old token are acknowledged as unmatched. A completed provider payment after order cancellation is recorded as `NeedsReview`, leaves the order cancelled/unpaid, and returns explicit reconciliation messaging.
- Removed raw PayDunya response-body/data logging from both invoice-creation paths. Live/production mode aliases now require `APP_ENV=production`; sandbox remains the default.
- Added `backend/test_paydunya_confirmation_integrity.py` and expanded PayDunya currency/IPN tests. Final focused PayDunya suite: **29 passed**. Full backend regression (excluding the external OpenRouter live-provider test): **240 passed**. Python compilation and `git diff --check` passed. No database migration was needed.
- **External acceptance gates:** staging intentionally blanks PayDunya credentials, so no real sandbox/production payment or IPN E2E was performed. PostgreSQL multi-worker invoice/callback contention remains unverified. An ambiguous invoice-create timeout or post-provider local commit failure can leave an orphan provider invoice; the create API flow used here has no verified idempotency key. Confirm public HTTPS callback configuration and the production environment pair before launch, and test timeout reconciliation in sandbox.
- Operations detail: `backend/PAYDUNYA_PHASE_C_OPERATIONS.md`.


## Phase D checkpoint — restaurant fulfilment capabilities (2026-11-28)

- Added tenant settings for delivery/pickup enablement, minimum order subtotal, base delivery fee, per-zone delivery fees, configurable delivery-fee taxability, estimated preparation minutes, customer-order pause, weekly opening schedule enforcement, and IANA timezone. Defaults preserve legacy behavior: both fulfilment methods enabled, no minimum/fee/zones, 30-minute prep estimate, accepting orders, and opening-hours enforcement disabled.
- Added deterministic delivery-zone parsing and address matching. Configured zones are tenant-isolated; the longest matching zone name wins. XOF/XAF fulfilment amounts must be whole numbers; all supported currencies reject amounts with more than two decimal places.
- Added timezone-aware opening-hours validation with overnight windows and English/French weekday names. Customer WhatsApp order preview and final confirmation both check the current order-acceptance window. Existing idempotent confirmation recovery is evaluated before the pause/closed gate.
- WhatsApp fulfilment now checks method availability and minimum order, validates address/zone, snapshots delivery fee and preparation estimate, and permits switching delivery/pickup before confirmation. Final confirmation revalidates current zone, fee, minimum and taxability before creating the order.
- Delivery fees are separate pricing/invoice lines. Taxability is tenant-configurable; inclusive menu tax remains embedded in menu prices while tax on a taxable delivery fee is separately itemized. Repricing existing unpaid orders preserves the fee and tax snapshots. PayDunya invoice lines reconcile to the complete saved total.
- Rebuilt manual dashboard order creation around available menu items and quantities. Server-side menu prices are authoritative; line items are saved, ingredient stock is checked, reservations are created in the same transaction, and optional n8n notification happens only after commit. Manual owner-created orders remain an explicit override of customer order pause/opening hours.
- Added tests for fulfilment policy/configuration, bilingual weekday parsing, overnight hours, tenant zone isolation, paused order gates, delivery/pickup switching, order confirmation fee snapshots, fee taxability, PayDunya invoice reconciliation, manual order items, and inventory reservations. Focused Phase D suite: **42 passed** at the checkpoint. Full backend regression after all Phase D changes: **263 passed** (`--ignore=test_openrouter.py`). Python compilation and `git diff --check` passed.
- Applied `--migrate-fulfillment-policy` to the approved staging PostgreSQL database. Re-ran it idempotently: **no schema changes**. Production DB untouched.
- Operations: `backend/FULFILLMENT_PHASE_D_OPERATIONS.md`.
- **Limitations:** address-zone validation is substring text matching, not geocoding/polygon/distance validation. Real Meta/PayDunya E2E and PostgreSQL multi-worker inventory/order contention remain acceptance gates.


## Phase E checkpoint — AI evaluation and monitoring (2026-11-28)

- Added allow-listed structured AI telemetry in `services/ai/observability.py`. Provider calls now emit success/failure, model/provider, latency, retry count, and failover-start events. Deterministic menu/customer/order tools emit completion/failure events with tenant, tool, duration, and result-success metadata. The existing agent lifecycle telemetry now also emits the fast intent label or explicit `llm_required` defer outcome. Deterministic human-escalation rules emit the matched escalation reason and human-routing outcome without logging the triggering message.
- Telemetry is privacy-safe by construction: prompts, customer message text, phone numbers, names, model completions, tool arguments/results, credentials, provider response bodies, and exception messages are excluded. Exception class names only are included in failure events.
- Added versioned `backend/evaluation/intent_dataset_v1.json` and offline evaluator `backend/scripts/evaluate_ai_intents.py`. The dataset covers English, French, and code-switched messages, including order, modification, cancellation, menu, restaurant info, recommendation, feedback, chat, off-topic, and intentional LLM deferrals.
- Evaluation exposed French fast-routing gaps. Added targeted French cancel/order-info/recommendation/feedback patterns and explicit off-topic routing. Kept the existing mixed French menu/availability behavior as an order rather than forcing an incorrect modification label.
- Added privacy/event tests and dataset accuracy regression tests. Focused AI/language/recommendation regression suite: **46 passed**; full backend regression (excluding the intentionally external `test_openrouter.py`): **269 passed**. Offline intent dataset: **39/39 correct (100%)**. Python compilation and `git diff --check` passed.
- Operational runbook: `backend/AI_EVALUATION_PHASE_E_OPERATIONS.md`. It documents offline commands, event contracts, privacy rules, and proposed alert thresholds.
- **Limitations:** live Groq/OpenRouter semantic scoring was not run because ordinary tests intentionally disable provider credentials. Events are structured logs, not a durable metrics backend; dashboards, distributed tracing, production log aggregation, and alert delivery remain Phase F/production infrastructure work. No external provider credentials or production configuration changed.


## Phase F checkpoint — production infrastructure (2026-11-28)

- Added production WSGI entrypoint backend/wsgi.py and bounded Gunicorn configuration backend/gunicorn.conf.py. Production refuses to start without APP_ENV=production, a 32+ character secret, PostgreSQL, secure session cookies, CSRF, and explicit trusted hostnames. Production DB pool defaults are sized for two workers: 3 connections + 1 overflow each (8 maximum app connections total).
- Added database-independent liveness (/health/live, /health) and DB-backed readiness (/health/ready). Production responses add baseline security headers and HSTS when HTTPS is correctly detected.
- Added a persistent PostgreSQL/SQLite fixed-window limiter shared across workers. Limits cover login requests, registration, demo links, demo chat and demo reset. HMAC bucket identifiers avoid storing raw IPs. Meta/PayDunya callbacks are deliberately not throttled at this layer to avoid breaking provider retries; edge/WAF policy remains required.
- Added rate_limit_bucket model and idempotent migration. Applied the migration to the approved staging PostgreSQL database and re-ran it: first run created the table/index, second run reported no schema changes. Production database untouched.
- Added SQLite online backup and gated restore scripts plus PostgreSQL pg_dump/pg_restore support, SHA-256 manifests, restrictive file permissions, retention pruning and automatic safety backup before restore. Added daily expired rate-limit bucket cleanup.
- Added .env.production.example with variable names only and backend/PHASE_F_PRODUCTION_OPERATIONS.md documenting runtime, proxy trust, pool budget, health checks, limits, migration, backup and restore procedures. Gunicorn access logs omit paths/query strings to avoid recording signed demo tokens or callback parameters.
- Focused Phase F infrastructure tests: 8 passed; combined auth/login/request observability tests: 16 passed; full backend regression excluding the intentionally external test_openrouter.py: **277 passed**. Python compilation, git diff --check, and Gunicorn config check passed; production WSGI correctly rejected SQLite. A temporary loopback staging process returned 200 for both liveness and readiness, then was stopped.
- Limitations / acceptance gates: this PC lacks pg_dump and pg_restore, so PostgreSQL backup/restore was not executed. SQLite backup/restore was tested. No off-host encrypted backup destination, restore drill, production proxy, edge/WAF policy, public HTTPS, production migration or production process was configured. CapRover deployment remains Phase G.
- No production database or production service was changed. No commits or pushes were made.


## Phase G checkpoint — CapRover/container deployment (2026-11-28)

- Added a repository-root Dockerfile using Python 3.13, the active backend requirements, PostgreSQL client utilities, a non-root runtime user, port 80, and the Phase F Gunicorn/WSGI production entrypoint. The image health check calls the DB-backed `/health/ready` endpoint.
- Added a CapRover schema-v2 `captain-definition` pointing to the root Dockerfile and a `.dockerignore` that excludes Git metadata, local environments, all environment files, local databases, backups, tests, audit bundles, and duplicate project directories.
- Added `backend/PHASE_G_CAPROVER_OPERATIONS.md` covering CapRover port/HTTPS settings, production secret variables, trusted proxy-hop/source-IP configuration, PostgreSQL connection budgeting, manual pre-release migration/backup gates, scheduled one-shot jobs, health checks, rollback, and the production PayDunya confirmation-only paid-state boundary.
- The image does not run database migrations, seed data, the development server, or scheduled jobs at startup. WhatsApp delivery retries, rate-limit cleanup, and database backups must run as separately scheduled single-instance jobs.
- Confirmed the app exposes `/health/live` and `/health/ready` as expected. CapRover JSON parsing and Docker artifact assertions passed; Python compilation passed; Gunicorn production configuration/import validation passed using the placeholder-only environment example; full backend regression (excluding the intentionally external `test_openrouter.py`) passed: **277 passed**. `git diff --check` passed.
- **Acceptance limitation:** Docker Engine/CLI and CapRover CLI/access are unavailable on the connected PC. Podman 5.4.2 is present but rootless execution is blocked by the missing `newuidmap` helper, so no image build or container run could start. No CapRover staging deployment, proxy-network inspection, public HTTPS test, production migration, or production launch was performed. Phase G artifacts are prepared, but the phase remains pending runtime acceptance in an environment with a working container engine and an isolated CapRover staging app.
- No production database, public service, provider credential, or Git history was changed; no commits or pushes were made.
