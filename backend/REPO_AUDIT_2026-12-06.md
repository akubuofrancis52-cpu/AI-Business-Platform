# ELYRO / Serva Repository Audit — 2026-12-06

## Scope and method

Review performed against the live working tree in `/home/kamsi/AI-Business-Platform`. Existing dirty and untracked work was preserved. This was a code/static review plus the local automated test suite; it was not a live Meta, PayDunya, PostgreSQL multi-worker, public HTTPS, or production deployment acceptance.

Reviewed:
- Flask route/configuration surface and startup security guards
- WhatsApp webhook signature verification, Meta phone-number tenant routing, durable message claim/lease/outbox and worker fencing
- PayDunya IPN hash validation, provider invoice confirmation, order/payment ledger reconciliation and payment-state transition guards
- Agent intent/decision boundary, order preview/mutation guards, pending-order concurrency controls, language normalization, menu/price grounding, allergen safety, customer memory, human escalation and response composition
- tenant-scoped customer/order reads, dashboard CRUD/auth/CSRF test areas, demo isolation and database-target safeguards
- migrations, staging launcher, Docker/Gunicorn config, health checks, backup/restore operations docs and dependency consistency
- repository inventory, secret/database file tracking, Python compilation and whitespace/diff checks

## Verified safeguards

- Meta POST webhook validates `X-Hub-Signature-256` against the exact raw body with HMAC-SHA256 before parsing or processing.
- Incoming messages route strictly by Meta `phone_number_id` to a configured business; no fallback tenant routing was found.
- Durable WhatsApp message ID uniqueness plus database leases, owner tokens, heartbeat and fenced persistence/finalization protect against duplicate delivery and stale workers. Saved replies retry delivery without rerunning the agent/order mutation. Ambiguous legacy processing rows are sent to review rather than blindly replayed.
- PayDunya IPN callback hash is checked before provider confirmation; payment is then confirmed through PayDunya, invoice token/status, order/tenant metadata, XOF currency, amount, and ledger association are verified before paid state is applied.
- Order creation remains preview-first. Menu names, tenant prices, allergen checks, mutation permissions, turn effects/idempotency, row locking and inventory reconciliation stay in deterministic service boundaries rather than being delegated to LLM prose.
- Agent language aliases are normalized and French/English response paths have regression coverage.
- Development PostgreSQL targets are allowlisted; production refuses SQLite fallback and requires a configured secret and trusted host list.
- CSRF exemptions are limited to the external WhatsApp and PayDunya callback endpoints, each with provider-level authentication.
- No tracked .env, database, private key, or PEM file was found in Git's tracked file list.
- Python dependency check returned no broken requirements; Python compileall and `git diff --check` passed.

## Fix applied during this audit

### Staging preferred URL scheme

Previously, `APP_ENV=staging` defaulted `PREFERRED_URL_SCHEME` to HTTP despite the staging security defaults requiring secure cookies and the deployment checklist treating public staging as HTTPS. This could generate incorrect absolute links when the staging app is deployed behind HTTPS.

- App default now selects HTTPS for production, prod, and staging.
- The dedicated local staging launcher explicitly overrides the scheme to HTTP because it binds only to `127.0.0.1`.
- Added a regression assertion that the local staging launcher binds loopback and explicitly sets HTTP.
- No database or provider behavior changed.

## Remaining issues / launch gates

### Critical before public launch
1. Complete a real Meta webhook acceptance against the configured tenant phone-number IDs, including text, image/audio, duplicate delivery, provider status receipts and retries.
2. Complete PayDunya sandbox acceptance with actual invoice creation, callback/IPN, provider confirmation, failure/pending states, duplicate callbacks and canceled-order reconciliation. Do not mark paid from browser return alone.
3. Run PostgreSQL multi-worker concurrency tests for WhatsApp leases, turn effects, pending previews, order confirmation, inventory reservation and payment callback locks. SQLite tests do not prove PostgreSQL lock semantics.
4. Verify public HTTPS, reverse-proxy hop/source configuration, trusted host handling, cookie flags and callback URLs on the actual staging topology.
5. Run backup and restore drills against a disposable PostgreSQL instance and confirm migration order/rollback procedure before production.

### Product/security completeness
- PostgreSQL RLS remains planned, not enabled. Do not turn it on until tenant context is propagated through request handlers, webhook workers, scheduled/retry workers and payment callbacks.
- Staff roles, per-conversation assignment and granular supervision permissions are not complete; supervision is currently owner-centric.
- Customer data export, retention policy and verified complete erasure workflow remain incomplete. Broad erasure requests are escalated rather than falsely confirmed.
- SMS/OTP provider integration is not production accepted; credentials/provider contract remain outstanding.
- Production voice scope is incomplete: inbound audio transcription exists, but production TTS and live voice calling are not implemented.
- `app.py` remains a large Flask route/orchestration module (~10.6k lines); `services/ai/agent.py` remains a large agent orchestrator (~5.9k lines). Further extraction is maintainability work and must be characterized by tests before moving order/payment/state code.
- The root contains a separate `G0DM0D3/` AI chat/experimental application alongside ELYRO backend. It is not part of the restaurant WhatsApp flow; audit its API/auth/deployment independently before exposing it publicly.
- A local passing suite does not certify provider acceptance, staging schema parity, production secrets, deployment topology, or operational recovery.

## Verification

- Baseline backend suite before the audit fix: **475 passed, 3 skipped** (`pytest -q --ignore=test_openrouter.py`).
- Security configuration focused suite after fix: **16 passed**.
- Python `compileall`, `pip check`, and `git diff --check`: passed.
- Final backend suite after the staging scheme fix: **476 passed, 3 skipped** (`pytest -q --ignore=test_openrouter.py`).

## Operational boundary

No Git commit, push, reset, rebase, cleanup, migration, deployment, real WhatsApp send, or live PayDunya transaction was performed.


## Additional account recovery OTP transaction hardening — 2026-12-06

A deeper review of the account recovery / phone verification feature found that a valid OTP was marked consumed and committed inside the verification helper before the caller changed the password or phone number. If the subsequent update failed, the user could lose the valid code without completing the requested operation. The lookup also did not explicitly serialize concurrent valid attempts on PostgreSQL.

- Valid OTP consumption now remains in the caller's transaction. Password reset commits code consumption and password change together; phone verification commits code consumption and verified-number update together.
- The OTP lookup now requests a row lock (FOR UPDATE) to serialize concurrent verification on databases that support row-level locking.
- A verified OTP that encounters an already-registered phone destination is explicitly committed as consumed, rather than leaving an uncommitted state.
- Added a regression test proving that rolling back the caller transaction also rolls back successful OTP consumption.
- Focused account recovery, registration and auth tests after the new rollback test: **34 passed**. Final backend suite after both audit fixes: **477 passed, 3 skipped** (`pytest -q --ignore=test_openrouter.py`). Python compilation and `git diff --check` passed.
