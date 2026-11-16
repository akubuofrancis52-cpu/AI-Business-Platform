# Phase 1.6A — Flask Dashboard Password Recovery

**Date:** 2026-10-17
**Repository:** `/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`
**Branch / HEAD at start:** `master` @ `e1fd8dc` (`feat: complete phase 1.5 order management`)
**Scope:** Flask web application authentication only. No WhatsApp password recovery.

This is a **new** report file, named to the repository's convention
(`PHASE_<PHASE>_<TOPIC>_<DATE>.md`). No Phase 1.6A artefact existed on
disk at the start of the session, so nothing was overwritten. The
Phase 1.5 report
(`PHASE_1_5_ORDER_MANAGEMENT_CONTINUATION_2026-10-17.md`) and the
baseline audit (`OPENCODE_REPORT.md`) are untouched.

---

## 1. Preservation of pre-existing work

The working tree already contained uncommitted Phase 1.5 work and
untracked files. Everything was left in place; no `git reset`, no
`git clean`, no checkout, no stash, no commit, no push, no database
migration against any real database.

- Modified files present at session start (`backend/app.py`,
  `services/order_management/csrf.py`, `services/order_management/query.py`,
  `templates/create_order.html`, `templates/orders.html`) were edited
  only additively and only in the regions this feature owns. No
  existing Phase 1.5 change was reverted.
- Untracked files present at session start
  (`OPENCODE_CRITICAL_VERIFICATION.md`, `OPENCODE_REPORT.md`,
  `OPENCODE_REPORTS/`, the diagnostic scripts,
  `backend/test_order_management_security.py`) were left alone.
- **A second session was editing this repository concurrently.** During
  this work the tree gained changes this session did not make: a global
  deny-by-default CSRF hook (`_csrf_protection`, with
  `CSRF_EXEMPT_ENDPOINTS` and `get_csrf_token` in `inject_globals`),
  CSRF fields across many templates, `upgrade_order_idempotency_schema.py`,
  and edits to `models/order.py`, `base.html`, `saas_frontend.css` and
  the menu/onboarding templates. Those were preserved and the new work
  was written to coexist with them — see §3 for the one place the two
  overlapped and how it was resolved.
- No database was reset, no user recreated, no demo account deleted or
  recreated. The migration was verified only against throwaway SQLite
  files under `/tmp/opencode/`, and the full test suite runs against
  `conftest.py`'s in-memory SQLite.

---

## 2. What was inspected before editing

| Area | Finding |
|------|---------|
| Login / logout routes | `app.py` `login()` (POST/GET, `email.strip().lower()`, `check_password_hash`, `session.clear()` then `session["user_id"]`), `register()`, `logout()` (pops `user_id`, redirects `/login`). All are module-level `@app.route` handlers on the single `app` object — **there are no blueprints in this application**, so the new routes follow the same module-level convention rather than introducing one. |
| Application factory | There is none: `app.py` builds `Flask(__name__)` at import, reads env vars into module constants, and `db.init_app(app)`. New config follows the same module-constant convention. |
| User model | `models/user.py` — `id`, `username`, `email`, `password`, `language`, `businesses` relationship, and `set_password()` / `check_password()` built on `werkzeug.security`. No token helper existed. |
| Password hashing | `User.set_password()` uses `generate_password_hash`. Reused as-is; no new hashing path. |
| Session management | Flask signed-cookie session, `SESSION_COOKIE_HTTPONLY=True`, `SAMESITE` and `SECURE` from env. |
| CSRF | `services/order_management/csrf.py` — `csrf_protect()`, `hidden_csrf_field()`, `get_csrf_token()`, session-bound signed token via `itsdangerous`, secret chosen from `ORDER_MGMT_CSRF_SECRET_KEY` → `SECRET_KEY` → per-process random. Reused unchanged. |
| Email / SMTP | `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS`, `SUPPORT_EMAIL`, `ADMIN_EMAIL`; one helper, `send_support_email()`, plaintext-only, returns `False` when unconfigured. |
| Existing password reset | **None.** `grep` for `reset_password`, `forgot`, `password_reset` found no implementation and no route. Nothing to reuse, so the token mechanism is new — built on the same primitives the pickup-code service already uses (`secrets`, salted PBKDF2, expiry column, clear-on-use) rather than a foreign pattern. |
| Closest existing analogue | `services/pickup/otp.py` — unguessable code, PBKDF2 at rest, expiry, digest cleared in the same commit as the state change, constant-time compare, attempt limiting. The reset token follows the same shape, deliberately. |
| Rate limiting | None for web requests (only AI-provider retries and pickup attempt caps). A small in-process sliding-window limiter was added inside the new service rather than pulling in a dependency. |
| Public URL config | **None existed.** No `PUBLIC_BASE_URL`, no Host-derived base URL anywhere. `PUBLIC_BASE_URL` is new and is the only source for a security-sensitive absolute link. |
| Templates | `login.html` and `register.html` share the `auth-page-premium` / `auth-register-shell` / `auth-card-modern` layout. The new templates reuse it verbatim. |
| Tests | `conftest.py` forces an isolated test database, runs the real migrations, and asserts every mapped table/column exists. Per-module `app`/`client` fixtures importing the app inside the fixture. `test_order_management_security.py` is the model for a focused security file. |
| Phase 1.5 report | Read in full. All completed order-management and security work preserved. |

### Implementation plan (written before the first edit)

1. New service `services/auth/password_reset.py`: token issue /
   validate / consume, purpose binding, expiry, single use, password
   policy, rate limiter, public-URL resolution, email content.
2. Four nullable columns on `user` — no new table.
3. One idempotent migration for both backends, registered in the shared
   migration list.
4. Two routes + `PUBLIC_BASE_URL` config + a shared `send_email()`
   helper that `send_support_email()` now delegates to.
5. `Forgot password?` on the login page; two new templates; four new
   CSS classes on the existing auth scale.
6. One focused test file covering all seventeen required properties.

---

## 3. Files changed, and why

### New

| File | Why |
|------|-----|
| `backend/services/auth/__init__.py` | Package marker, matching `services/orders/`, `services/pickup/`. |
| `backend/services/auth/password_reset.py` | The whole recovery mechanism: token issue/validate/consume, purpose binding, expiry, single use, password policy, sliding-window rate limiter, public-URL resolution, HTML + plain-text email content. |
| `backend/upgrade_password_recovery_schema.py` | Idempotent `ALTER TABLE user ADD COLUMN` for PostgreSQL and SQLite, following `upgrade_onboarding_schema.py` exactly. |
| `backend/templates/forgot_password.html` | The request screen. |
| `backend/templates/reset_password.html` | The reset screen; renders the form only for a valid token. |
| `backend/test_password_recovery.py` | 45 focused tests (§9). |

### Modified

| File | Change |
|------|--------|
| `backend/models/user.py` | Four nullable `password_reset_*` columns and a `has_outstanding_reset_token` property. No existing column, validator or method touched. |
| `backend/app.py` | `PUBLIC_BASE_URL` config; `send_email()` (HTML + text) with `send_support_email()` refactored to delegate to it; `forgot_password()` / `_issue_and_deliver_reset()` / `reset_password()`; the `AUTH_RECOVERY_CSRF_ENDPOINTS` before-request hook; the reset-page response-header hook. |
| `backend/run_production_migrations.py` | `upgrade_password_recovery_schema.py` appended to `SHARED_MIGRATIONS` (runs on both backends). |
| `backend/templates/login.html` | A `Forgot password?` link above the submit button. |
| `backend/static/css/auth.css` | `.auth-field-meta`, `.auth-meta-link`, `.auth-notice`, `.auth-hint`, built from existing variables. |

One incidental fix: `inject_globals()` referenced `get_csrf_token`
without importing it, which made **every** template render raise
`NameError`. The missing import was added. That defect came from the
concurrent session's CSRF rollout, not from this feature, but this
feature cannot be tested or demonstrated without it.

### Where this session and the concurrent session overlapped

The concurrent session replaced the scoped
`ORDER_MANAGEMENT_CSRF_ENDPOINTS` hook with a global hook that
**stands down when nobody is signed in**:

```python
if not session.get("user_id"):
    return None
return csrf_protect()
```

That reasoning is sound for the routes it covers, but it does not hold
for recovery, which is anonymous by definition:

- `/reset-password/<token>` takes a **plaintext new password** in a POST
  body. Left open, password entry is a cross-site surface that needs no
  credential at all.
- `/forgot-password` turns any visitor's browser into a mail trigger
  for an address of the attacker's choosing — a delivery amplifier
  aimed at a third party's inbox.

So recovery gets its own hook, `_password_recovery_csrf`, which
enforces `csrf_protect()` for those two endpoints **whether or not
anyone is signed in**, using the same helper and the same signed,
session-bound token as every other form. Neither endpoint is added to
`CSRF_EXEMPT_ENDPOINTS`. This is additive: the concurrent hook still
runs first and is a no-op for an anonymous visitor, and for a signed-in
one both checks pass or fail together.

---

## 4. Routes

| Route | Endpoint | CSRF | Rate limited | Auth |
|-------|----------|------|--------------|------|
| `GET /forgot-password` | `forgot_password` | n/a (safe method) | n/a | none |
| `POST /forgot-password` | `forgot_password` | **yes** | **yes** (per client + per account) | none |
| `GET /reset-password/<path:token>` | `reset_password` | n/a (safe method) | n/a | none |
| `POST /reset-password/<token>` | `reset_password` | **yes** | **yes** (per client, submissions only) | none |

Conventions followed: module-level `@app.route` on the single `app`
object (this codebase has no blueprints), `flash(...)` +
`render_template(...)` for form errors, `redirect(url_for(...))` for
success, `url_for` in every template, and `auth-*-` CSS classes from
`auth.css`.

**`GET /reset-password/<token>` changes nothing.** It validates the
token so an invalid link is reported before the user types a password,
and deliberately does not consume it: opening a link must not burn it.
Validation and consumption are separate code paths.

---

## 5. Token generation, expiry and single use

### Generation

```
secret = secrets.token_urlsafe(32)                 # CSPRNG, 256 bits
payload = {"uid": user.id, "purpose": "password-reset", "secret": secret}
token  = URLSafeTimedSerializer(key, salt="password-reset").dumps(payload)
digest, salt = PBKDF2-SHA256(token, per-token salt, 240_000 iterations)
```

The signing key is chosen once at import from
`PASSWORD_RESET_SECRET_KEY` → `SECRET_KEY` (the session-cookie key,
skipping the `dev-only-change-me` default) → a per-process random key.
This mirrors `services/order_management/csrf.py` exactly, so every
worker and every restart verifies against the same key.

### What is stored

**Only the PBKDF2 digest**, on the user's own row. The plaintext token
exists as a local variable and inside the email body, and nowhere else.
A stolen `user` row yields no usable reset link — the same property
`User.password` already has.

### Validation (`validate_reset_token`), in order

1. Shape: non-empty string, ≤ 512 characters — before any PBKDF2 work,
   so a huge URL cannot be used to burn CPU.
2. Signature and age (`itsdangerous`, `max_age` = TTL).
3. `purpose == "password-reset"` — a correctly signed token minted for
   another purpose is refused.
4. `uid` → `db.session.get(User, uid)`.
5. A digest must exist — its absence is what "already used" looks like.
6. The row's own `password_reset_expires_at`.
7. `hmac.compare_digest` against the stored digest.

Every failure raises one deliberately vague `PasswordResetError`
("INVALID OR EXPIRED RESET LINK"), because distinguishing *expired*
from *tampered* from *already used* tells an attacker something about
the token they are guessing.

### Expiry

30 minutes (`RESET_TTL_MINUTES = 30`), enforced **twice**: by the
signed timestamp inside the token, and by `password_reset_expires_at`
on the row. The second check is what survives a change to the TTL on a
deployment that already has links in flight. Overridable with
`PASSWORD_RESET_TTL_SECONDS`; the row check keeps holding regardless.

### Single use

`complete_reset()` writes the new password hash **and clears the digest
in one `db.session.commit()`**. There is no window in which the new
password is live and the same link still works, and nothing depends on
the signature alone — a merely signed token is replayable forever, so
the database row is the thing that makes it one-time. A second use
finds no digest and fails before it reaches the password write.

Invalidating every outstanding token after a password change is the
same write: exactly one link is ever outstanding per account (issuing
a new one replaces the previous digest), so clearing it invalidates all
of them.

### Why columns and not a table

Only one reset link is outstanding per account, so one row of state is
enough to give reliable single-use invalidation, cross-account
revocation, and no cleanup job. Adding a second table would have added
a second place a credential-related secret lives, for no extra
guarantee.

### Rate limiting

`services/auth/password_reset.py::SlidingWindowLimiter`, an in-process
sliding-window counter with a lock, charged *before* any work so a
refused request costs one dict lookup — no PBKDF2, no mail, no DB
write.

| Bucket | Default | Env override |
|--------|---------|--------------|
| Forgot-password, per client | 5 / 10 min | `PASSWORD_RESET_RATE_LIMIT`, `PASSWORD_RESET_RATE_LIMIT_WINDOW` |
| Forgot-password, per account | 5 / 10 min | as above |
| Reset submissions, per client | 10 / 10 min | `PASSWORD_RESET_ATTEMPT_LIMIT`, `PASSWORD_RESET_ATTEMPT_WINDOW` |

Two buckets are charged for a request because either alone is
insufficient: per-client alone lets a botnet spray one mailbox from
many addresses; per-account alone lets one address spray many
mailboxes. A refused attempt is **not** recorded, so hammering cannot
extend your own lockout. Reset submissions are charged on POST only —
mail clients and link scanners prefetch in a GET, and charging those
would lock out the real owner before they typed anything.

In-process is a deliberate, documented limit: with N workers the worst
case is N × the configured ceiling, not a hole. A deployment that needs
a shared budget puts a real limiter in front of the app.

---

## 6. Required configuration

### Already required by the application (unchanged)

| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | PostgreSQL or SQLite. |
| `SECRET_KEY` | Signs the session cookie, and the reset token unless a dedicated key is set. Must be a real secret, not the `dev-only-change-me` default. |

### New — required for password recovery to work

| Variable | Required? | Meaning |
|----------|-----------|---------|
| `PUBLIC_BASE_URL` | **Yes** | The trusted public origin, e.g. `https://app.example.com`. No trailing slash needed. Used to build the absolute reset link. Never the incoming `Host` header. |
| `SMTP_HOST` | **Yes** | SMTP server, e.g. `smtp.gmail.com`. |
| `SMTP_PORT` | Yes | Defaults to `587`. |
| `SMTP_USERNAME` | **Yes** | Also used as the `From:` address. |
| `SMTP_PASSWORD` | **Yes** | Never logged, never printed, never in an error message. |
| `SMTP_USE_TLS` | No | Defaults to `true`; `starttls()` is called when true. |
| `SUPPORT_EMAIL` | No | Included in the reset email as the contact address. |

### New — optional tuning

| Variable | Default | Meaning |
|----------|---------|---------|
| `PASSWORD_RESET_SECRET_KEY` | falls back to `SECRET_KEY` | Dedicated token-signing key, so rotating `SECRET_KEY` does not invalidate links in flight. |
| `PASSWORD_RESET_TTL_SECONDS` | `1800` | Token lifetime. |
| `PASSWORD_RESET_RATE_LIMIT` / `_WINDOW` | `5` / `600` | Forgot-password budget, per client and per account. |
| `PASSWORD_RESET_ATTEMPT_LIMIT` / `_WINDOW` | `10` / `600` | Reset-submission budget. |

### Failure behaviour when configuration is missing

Nothing is faked and nothing silently succeeds.

- **`PUBLIC_BASE_URL` unset** → `public_base_url()` raises
  `BaseUrlError`; no token is issued, nothing is emailed, and the
  event is logged at **ERROR** with the exact requirement named
  ("`PUBLIC_BASE_URL` is not configured…`"). The user still sees the
  neutral confirmation.
- **`PUBLIC_BASE_URL` is `http://` in production** → refused. Production
  is detected from `RAILWAY_ENVIRONMENT`, `FLASK_ENV` or `APP_ENV`
  being `production`/`prod`. `http://` is accepted outside production
  so local work is possible.
- **SMTP unset** → `send_email()` logs
  `"<label>: SMTP is not configured, nothing was sent."` at WARNING and
  returns `False`.
- **SMTP connect / TLS / auth / recipient-rejected failure** → logged at
  ERROR with the exception traceback (never a credential), returns
  `False`, and the just-issued token is **revoked** so the deployment is
  never holding a live link that nobody received.

Connection errors, authentication failures and SMTP rejections are all
`False`. `send_email()` returns `True` only when the server accepted
the message.

---

## 7. The SMTP failure / enumeration trade-off (stated, not hidden)

The brief requires two things that pull against each other:

1. a neutral response that does not reveal whether an address is
   registered, and
2. no false claim that an email was delivered.

The resolution:

- The rendered response is **byte-identical** whether the address is
  registered, unknown, rate-limited, or registered-but-undeliverable.
  The neutral text is phrased as a conditional, so it is not a success
  claim:
  > "If an account exists for that email address, a password reset link
  > has been sent to it. The link expires in 30 minutes."
- An SMTP outage is therefore **not** surfaced to the end user. Telling
  them "the mail failed" would confirm the address is registered, which
  is precisely the account-existence oracle the neutral response
  exists to prevent.
- Instead the failure is recorded at **ERROR** in the application log
  (with the exact SMTP variables to check and no secret value), and the
  undelivered token is destroyed.

**Operational consequence, stated plainly:** if SMTP breaks, legitimate
users see the neutral message and nothing else. The deployment must
therefore have SMTP configured before this feature is announced, and
someone must be watching the application log for
`"Password reset email was not delivered"`. This is a real residual
risk; it is a deliberate choice, not an oversight, and it is the only
one of the two requirements that can be met without leaking.

---

## 8. Database changes

**No new table.** Four nullable columns on `user`:

| Column | Type (PostgreSQL) | Type (SQLite) |
|--------|-------------------|---------------|
| `password_reset_token_hash` | `VARCHAR(255)` | `VARCHAR(255)` |
| `password_reset_token_salt` | `VARCHAR(255)` | `VARCHAR(255)` |
| `password_reset_issued_at` | `TIMESTAMP WITH TIME ZONE` | `DATETIME` |
| `password_reset_expires_at` | `TIMESTAMP WITH TIME ZONE` | `DATETIME` |

All nullable, so an existing account is unchanged and its four NULLs
are exactly the state that **refuses** a reset token — the correct
state for an account nobody has asked to recover. No row is seeded, no
row is rewritten, nothing is dropped or renamed.

Migration verification actually performed:

1. `db.create_all()` on a fresh SQLite file → columns present,
   migration reports "already has all columns".
2. A hand-built **pre-Phase-1.6A** `user` table with one existing row →
   migration added all four columns, the existing row survived
   byte-for-byte (`(1, 'demo', 'demo@botify.local', 'hash-here')`).
3. Re-ran the migration on the result → idempotent no-op.
4. Ran against a database with no `user` table → refuses with
   "Initialise the schema before running this migration" rather than
   creating it.
5. Full suite with the migration registered: `conftest.py`'s schema
   assertion (every mapped column present) passes.

On PostgreSQL the reserved word `user` is quoted through the dialect's
identifier preparer, exactly as `upgrade_onboarding_schema.py` does
for `order`.

---

## 9. Tests

`backend/test_password_recovery.py` — **45 tests, all passing.** SMTP is
faked at the `smtplib` boundary (`FakeSMTP`), so no test opens a socket
or reaches a mail server. No payment provider, no Meta, no model call.

### The seventeen required properties

| # | Requirement | Test(s) |
|---|-------------|---------|
| 1 | Forgot-password page renders | `test_forgot_password_page_renders`, `test_login_page_offers_the_forgot_password_link` |
| 2 | Registered email requests a reset | `test_registered_email_is_sent_a_real_reset_link`, `test_email_is_normalised_like_login_and_register` |
| 3 | Unknown email gets the same neutral response | `test_unknown_email_gets_the_same_neutral_response` (asserts the neutral text is present in **both** bodies, and that only one mail was sent) |
| 4 | Valid token allows a reset | `test_valid_token_resets_the_password_and_signs_the_user_in` |
| 5 | Expired token rejected | `test_expired_token_is_rejected` — twice: row expiry moved into the past, and the signed age |
| 6 | Tampered token rejected | `test_tampered_token_is_rejected` — flipped tail, truncated tail, 5 000-character value; the genuine token still works afterwards |
| 7 | Wrong-purpose token rejected | `test_wrong_purpose_token_is_rejected` — a token signed by this application's own key with `purpose="email-change"`, whose digest is stored and matches, so only the purpose check can refuse it |
| 8 | A used token cannot be reused | `test_consumed_token_is_single_use`, `test_used_token_cannot_be_reused_over_http`, `test_issuing_a_new_token_invalidates_the_previous_one` |
| 9 | Old password no longer works | `test_valid_token_resets_the_password_and_signs_the_user_in`, `test_wrong_old_password_still_rejected_after_a_reset` |
| 10 | New password works | `test_valid_token_resets_the_password_and_signs_the_user_in` (`/login` → 302 `/dashboard`) |
| 11 | Invalid confirmation rejected | `test_mismatched_confirmation_is_refused` (also: the link is not burned), `test_short_password_is_refused` |
| 12 | CSRF enforced | `test_csrf_is_enforced_on_the_forgot_password_post` (400), `test_csrf_is_enforced_on_the_reset_post` (no token, and a token from another session) |
| 13 | Rate limiting | `test_request_rate_limit_stops_mail_spray`, `test_attempt_rate_limit_blocks_reset_submissions`, `test_limiter_forgets_stale_buckets` |
| 14 | SMTP failure without false delivery claims | `test_smtp_failure_never_claims_delivery[connect\|login\|send]`, `test_unconfigured_smtp_is_reported_not_faked`, `test_smtp_credentials_are_never_logged`, `test_smtp_uses_tls_and_the_configured_port` |
| 15 | Login and logout intact | `test_login_and_logout_still_work` |
| 16 | Demo account and business data unchanged | `test_demo_account_and_business_data_survive_a_reset` (seeds via `seed_demo()`, snapshots id/email/username/language/business id/menu ids, asserts equality and that the demo password still works) |
| 17 | Tenant-isolation and order-management security tests still pass | Verified by running the existing suites — see below. Plus `test_reset_does_not_touch_another_accounts_password`, `test_reset_leaves_orders_and_prices_alone`, `test_token_is_bound_to_one_account` |

### Additional properties asserted

`test_issue_stores_only_a_digest` (the plaintext token is in neither the
hash nor the salt) · `test_opening_the_link_does_not_change_the_password`
(GET three times, then the link still works) ·
`test_password_is_never_stored_in_plaintext` ·
`test_reset_does_not_authenticate_and_keeps_the_same_account` (no
`user_id` in the session afterwards; same business, same owner id) ·
`test_invalid_token_page_never_offers_the_form` ·
`test_reset_page_does_not_leak_the_token_through_headers`
(`Referrer-Policy: no-referrer`, `Cache-Control: no-store`) ·
`test_the_token_is_not_copied_into_the_form_body` (the token appears
exactly once in the HTML — the form's action URL) ·
`test_public_base_url_is_configuration_not_the_host_header` ·
`test_public_base_url_must_be_https_in_production` ·
`test_missing_public_base_url_refuses_to_build_a_link` ·
`test_email_content_never_carries_a_password` (plain text **and** HTML,
same link in both) · `test_password_policy_matches_the_register_floor`.

### Test results — actual, this session

| Suite | Command | Result |
|-------|---------|--------|
| Focused password recovery | `pytest test_password_recovery.py` | **45 passed** |
| Recovery + order-management security | `pytest test_password_recovery.py test_order_management_security.py` | **91 passed** |
| Recovery + security + onboarding + menu + Phase 1 operations | `pytest test_order_management_security.py test_password_recovery.py test_restaurant_onboarding.py test_menu_management.py test_menu_import.py test_phase1_operations.py` | **620 passed** |
| Whole backend (excluding the manual `test_live_voice_check.py` voice harness, which needs live credentials) | `pytest --ignore=test_live_voice_check.py` | **1392 passed, 4 skipped, 1 failed** |

**The single failure is pre-existing and not mine:**

```
FAILED test_frontend_design_system.py::test_template_classes_are_defined
assert not gaps
  defaultdict({'orders.html': ['orders-filters', 'orders-pagination']})
```

`templates/orders.html` (uncommitted Phase 1.5 work, present at session
start) uses two classes no stylesheet defines. It reproduces on the
untouched tree, names nothing from this feature, and is owned by the
orders work — so it is reported rather than silently patched. Every
class this feature introduces **is** defined, which is why the same test
lists only `orders.html`.

Ordering robustness was checked: the focused file passes both with
`-p no:randomly` and under the default random ordering, and passes
alongside the security suite in either order.

No production database was touched. Nothing was committed, pushed or
deployed.

---

## 10. Manual verification

```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export DATABASE_URL="sqlite:///$(pwd)/instance/manual.db"
export SECRET_KEY="$(python -c 'import secrets;print(secrets.token_hex(32))')"
export PUBLIC_BASE_URL="http://127.0.0.1:5000"     # http is fine locally
export SMTP_HOST="smtp.example.com" SMTP_PORT=587
export SMTP_USERNAME="no-reply@example.com" SMTP_PASSWORD="…"
export SMTP_USE_TLS=true

# Apply the new columns (safe to re-run).
python run_production_migrations.py

python seed_demo.py          # optional: a demo account with a menu
python app.py
```

Then:

1. Open `http://127.0.0.1:5000/login` → a **Forgot password?** link sits
   above the Sign in button.
2. Click it → the recovery screen. Submit an address that is **not**
   registered → neutral confirmation, and the page looks identical to
   step 4.
3. Submit `demo@botify.local` → the same neutral confirmation, and an
   email arrives with a `…/reset-password/<token>` link.
4. Paste that link into a **private window** → the reset form. Set a new
   password with a matching confirmation → you land on `/login` with
   "Your password has been updated. Please sign in." and you are **not**
   signed in.
5. Sign in with the new password → `/dashboard`, same restaurant, same
   menus, same prices, same orders.
6. Try the **old** password → "Invalid email or password."
7. Press Back / re-open the **same** link → "This reset link is invalid
   or has expired."
8. Request a second link and use the first one → the first is refused
   (issuing replaced it).
9. Submit the reset form with `curl` and no `csrf_token` → **400**.
10. Submit the forgot form ten times in a row from one address → after
    five, no further mail is sent and the response is still neutral.
11. Unset `SMTP_HOST` and request a reset → neutral confirmation, nothing
    delivered, and an ERROR line in the log naming the SMTP variables.

---

## 11. Residual risks and deployment requirements

**Deployment requirements**

1. Run `python run_production_migrations.py` (or let the Railway
   `preDeployCommand` do it) before serving traffic: without the four
   columns, `db.session.get(User, ...)` on every login fails.
2. Set `PUBLIC_BASE_URL` to the real HTTPS origin. Until then, recovery
   issues no token and emails nothing.
3. Configure and verify SMTP **before** announcing the feature. The
   neutral response means an SMTP outage is invisible to users (§7);
   alert on the `"Password reset email was not delivered"` ERROR line.
4. Keep `SECRET_KEY` a real secret. It signs reset tokens by fallback,
   and rotating it invalidates links already in flight (or set
   `PASSWORD_RESET_SECRET_KEY` and rotate `SECRET_KEY` independently).
5. Set `SESSION_COOKIE_SECURE=true` alongside HTTPS. This feature adds
   no new cookie, but the reset link is a bearer secret for 30 minutes.

**Residual risks, ranked**

1. **SMTP outage is user-invisible** (§7). Deliberate; needs log alerting.
   *Mitigation in place:* the undelivered token is revoked, so nothing
   half-delivered can be redeemed later.
2. **The reset token lives in a URL.** URLs are written to browser
   history, and can reach a server access log. *Mitigation in place:*
   `Referrer-Policy: no-referrer` and `Cache-Control: no-store` on every
   `reset_password` response; the token is never copied into a hidden
   field, so it never appears in a request body; 30-minute lifetime and
   single use bound the exposure. *Not done:* the URL still reaches the
   web server's own access log — scrub or rotate those.
3. **Rate limiting is per process.** N workers ⇒ N × the configured
   ceiling. Acceptable for abuse control, not for billing-grade limits.
   Put a real limiter at the edge if that matters.
4. **Password policy unchanged at 6 characters**, because it is the
   application's existing floor (`/register`) and raising it on one path
   would make the two disagree while locking nothing out. The constant
   and the `/register` check are marked for a joint change.
5. **No session revocation elsewhere.** Resetting a password does not
   invalidate sessions established earlier with the old one; Flask's
   cookie session has no server-side session table to clear, and adding
   one is a separate architectural change. Every *outstanding reset
   token* is invalidated, which is the property this feature owns.
6. **No reset of a compromised mailbox.** Recovery proves control of the
   address, nothing more. If an address itself is taken over, the
   attacker resets the password themselves — as they could on any
   system with email-based recovery. Step-up verification (SMS, a second
   factor) would be the next hardening step.
7. **No audit row.** Issuance and completion are logged
   (`[PASSWORD-RESET] issued … user=<id>`, never the token or the
   address) rather than written to a table, matching how the rest of
   this application records security events.
8. **Email-only enumeration is closed; timing is not addressed.**
   An unknown address skips the PBKDF2 work that a registered one does.
   The response body and status are identical, and the gap is small, but
   a determined attacker with a stopwatch and an unlimited request budget
   could in principle distinguish them. Closing it fully means a fixed
   dummy hash comparison on the miss path.
9. **Concurrent resets.** `complete_reset` validates then commits
   without a row lock; two simultaneous submissions of the same valid
   token can both pass validation. The second commit overwrites the
   first's password and both succeed, so the outcome is still "a valid
   token produced a password change", and the token is dead afterwards.
   A `SELECT … FOR UPDATE` on the user row (as
   `services/orders/state.lock_order_for_update` does for orders) would
   make it strictly one-winner if that is ever wanted.
10. **Not fixed here (pre-existing, out of scope):**
    `templates/orders.html` references two undefined CSS classes
    (§9). Owner-scoped, unrelated to authentication.

**Explicitly untouched:** PayDunya integration and behaviour, WhatsApp
ordering workflows, tenant scoping on every business-owned query, the
menu/order/payment/onboarding services, the concurrent session's CSRF
rollout, and every completed Phase 1.5 change.
