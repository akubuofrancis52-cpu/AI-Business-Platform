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

Run from `backend/` against the explicitly configured target database:

```bash
../.venv/bin/python run_staging.py --migrate-login-throttle
```

The migration creates the `login_throttle` table and index and is idempotent. The staging database should be migrated before deploying the login code.

## Deployment requirements still outstanding

- Configure edge/WAF rate limits for login, registration, public demo endpoints, and API traffic. The application login throttle is not a substitute for network-level abuse protection.
- Rotate any Meta access token or provider credential that may have appeared in earlier development logs, screenshots, or external copies. The local repository scan is not proof that credentials were never exposed elsewhere.
- Password reset and email verification are not implemented because no SMTP host, username, or password is configured.

## Not yet available

Password reset and email verification are not implemented because no SMTP host, username, or password is configured. Do not build a reset flow that displays tokens in the browser or pretends an email was sent. Configure a transactional email provider first, then implement time-limited, single-use tokens and delivery tests.
