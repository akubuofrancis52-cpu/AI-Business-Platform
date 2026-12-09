# Authentication security operations

## Sign-in protections

- New registrations require a password of at least 12 characters. Existing accounts are not forced to change their password just because of this minimum.
- Failed sign-ins are throttled per normalized email + remote IP pair: 5 failed attempts in a 15-minute window, followed by HTTP 429 and `Retry-After`.
- Throttle identifiers are HMAC-SHA256 hashes keyed by the application secret. The database does not store the raw email or IP address in the throttle table.
- A successful login clears that email/IP pair's failure bucket.
- The throttle is database-backed, so it works across multiple Flask workers. It does not replace edge/WAF limits for distributed password-spraying attacks.
- CSRF protection applies to browser forms and state-changing dashboard routes. WhatsApp and PayDunya callbacks retain their provider-specific signature/verification checks.
- Successful sign-in clears pre-authentication session state and issues a permanent signed session with a 12-hour inactivity lifetime; activity refreshes the expiry.
- Logout is POST-only and clears the complete signed session.

## Migration

The auth OTP migration has been applied and verified on the configured development PostgreSQL database (`neondb`). It added `user.phone_number`, `user.phone_verified_at`, `auth_otp`, and the required indexes. No existing user records were changed.

For the separately configured staging database, run from `backend/` against the approved staging target:

```bash
../.venv/bin/python run_staging.py --migrate-login-throttle
```

The migration creates the `login_throttle` table and index and is idempotent. The staging database should be migrated before deploying the login code.

## Deployment requirements still outstanding

- Configure edge/WAF rate limits for login, registration, public demo endpoints, and API traffic. The application login throttle is not a substitute for network-level abuse protection.
- Rotate any Meta access token or provider credential that may have appeared in earlier development logs, screenshots, or external copies. The local repository scan is not proof that credentials were never exposed elsewhere.
- Password recovery is implemented with email OTP and optional SMS OTP through Twilio. Configure SMTP and Twilio credentials before enabling live recovery delivery.

## Password recovery and verified phone numbers

- Recovery codes are six digits, stored only as keyed SHA-256 digests, expire after 10 minutes, allow at most five verification attempts, and are single-use.
- A 60-second resend cooldown applies per user, purpose, and channel. Public recovery endpoints also have persistent IP-based rate limits.
- Responses do not disclose whether an email address exists. SMS recovery is available only after the user verifies their phone under **Dashboard → Account security**.
- Email delivery uses the existing SMTP sender. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and optionally `SMTP_USE_TLS`.
- SMS delivery uses Twilio Messaging. Configure `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and either `TWILIO_MESSAGING_SERVICE_SID` or `TWILIO_FROM_NUMBER`.
- Phone numbers must be entered in E.164 format, for example `+229XXXXXXXX`.
- Additive schema migration: `../.venv/bin/python run_staging.py --migrate-auth-otp` from `backend/`. This launcher verifies the approved staging database and keeps outbound integrations disabled while migrating.
- Do not enable the recovery UI in a live environment until the migration has been applied and both selected delivery channels have been verified end-to-end.

## Rate-limit configuration

- Public endpoint rate limiting defaults to enabled.
- RATE_LIMITS_ENABLED accepts only explicit boolean values (true/false, 1/0, yes/no, on/off).
- Invalid values fail application startup rather than silently disabling protection.
- Production and staging refuse to start when rate limiting is disabled. The test environment may explicitly disable it.
- The application limiter is database-backed and uses HMAC-derived bucket identifiers. Configure edge/WAF limits as a separate outer layer, especially for distributed abuse and reverse-proxy deployments.
