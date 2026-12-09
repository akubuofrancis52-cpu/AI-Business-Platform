# Serva tenant-isolation security audit

**Date:** 2026-12-01  
**Scope:** Flask owner dashboard, restaurant APIs, customer/order/menu/conversation access, AI playground APIs, WhatsApp webhook routing, payment callbacks, support-ticket access, and database model relationships.

## Executive result

The reviewed owner-facing restaurant routes consistently authenticate the signed-in user and resolve the requested restaurant with both `business.id` and `business.owner_id == session user_id`. Child records are generally queried through the resolved tenant: orders by `(order_id, business_id)`, customers by `(customer_id, business_id)`, menu items through their parent business, and conversations through a tenant-scoped customer. The AI chat and playground APIs also validate business ownership before invoking the agent.

The existing suite already had a useful route-level tenant-isolation matrix. Its main weakness was that several order-mutation checks used nonexistent order IDs. This audit adds tests using real foreign-tenant order, order-item, customer, and conversation IDs against an otherwise valid owned business, plus cross-tenant AI API requests.

**Result:** the expanded targeted tenant-isolation tests pass. This is not a certification that Serva is production-ready; the remaining controls below still need attention.

## Controls observed

- Login clears pre-authentication session state before assigning the authenticated user and sets a bounded permanent session.
- Session cookies are HttpOnly and SameSite=Lax by default; the security configuration requires Secure cookies in production/staging and refuses to disable CSRF/rate limiting there.
- `SECRET_KEY` fails closed if absent or shorter than 32 characters.
- Global Flask-WTF CSRF protection applies to state-changing browser/API requests except the two provider webhooks.
- WhatsApp webhook POST requests verify Meta's `X-Hub-Signature-256` against the raw body before parsing or processing.
- PayDunya IPN/callback verifies the configured callback hash and then verifies payment state against PayDunya's confirmation API; it is intentionally CSRF-exempt for provider delivery.
- Tenant owner checks exist on the dashboard, orders, live-order APIs, order lifecycle/payment actions, menu CRUD, customers, customer profile, settings, allergens, AI playground, AI-order, human supervision inbox/replies, and PayDunya dashboard endpoints.
- Customer conversations are reached through the tenant-scoped customer record; the conversation model itself references `customer_id`, not a free-standing business ID.
- Support tickets are listed by `user_id`; admin support uses the configured `ADMIN_EMAIL` check.
- WhatsApp restaurant routing uses the exact Meta `phone_number_id`, stored uniquely on the business, and refuses missing/unknown mappings.
- Test fixture forces ordinary pytest runs onto a dedicated `/tmp` SQLite database and rejects the configured application database URLs.

## Changes made in this audit

- Expanded `test_route_tenant_isolation.py` to use real foreign order and order-item IDs against an owned business ID.
- Added cross-tenant customer-profile and conversation-reply attempts.
- Added cross-tenant `/api/agent/chat` and `/api/agent/playground` attempts.
- Verified foreign order status, payment state, and line-item quantity remain unchanged after rejected requests.

## Findings and remaining work

### High priority before public production

1. **HTTPS is mandatory for real customer/restaurant traffic.** The current development URL is plain HTTP on a LAN address. Production/staging configuration requires Secure cookies, but this local development session is not encrypted in transit. Do not expose the Flask development server or use real credentials/customer data over public networks without HTTPS termination and trusted-host configuration.
2. **Database-level row-level security is not present.** Tenant isolation currently depends on application query predicates and service invariants. Consider PostgreSQL RLS as defense-in-depth after designing transaction-scoped tenant context that works for web requests, webhook workers, background jobs, and provider callbacks. Do not enable RLS ad hoc; it can break legitimate asynchronous processing if context propagation is incomplete.
3. **Public demo is currently unavailable in the configured database.** `/demo` previously selected a restaurant by name. It now requires an explicit `DEMO_BUSINESS_ID` and `Business.is_demo=True`; a migration adds the flag with a false default for existing restaurants. The demo remains disabled until an operator explicitly configures a dedicated synthetic-data tenant.
4. **Email/SMS recovery delivery is not live.** SMTP and Twilio credentials are not configured. OTP schema exists in development; delivery must be tested end-to-end before enabling recovery for real users.

### Defense-in-depth improvements recommended

- Add explicit role/permission fields if staff accounts are introduced. Current business access is owner-only; do not infer a staff role from a user-supplied business ID.
- Consider requiring recent password re-authentication or MFA for high-impact actions such as changing payout/payment configuration, account email/phone, or deleting a restaurant.
- Review production proxy configuration (`ProxyFix`/trusted proxy count) before trusting forwarded IP/proto headers for rate limiting, HTTPS detection, or secure URL generation.
- Add audit events for sensitive owner actions (payment corrections, order cancellations, staff takeover, menu/settings changes) without logging customer message bodies, credentials, OTPs, or tokens.
- Review database backups, least-privilege DB credentials, rotation of provider secrets, and incident response before launch.
- Consider shortening the 12-hour session lifetime and adding server-side revocation if the product later needs forced logout across devices. Current Flask sessions are signed client-side cookies, not server-side session records.

## Explicitly not changed

- No data was deleted or modified by this audit.
- No PayDunya payment behavior was changed.
- No tenant-wide database RLS policy was applied.
- No public demo business was created or selected; demo remains disabled until an explicit tenant is configured.
- Added `Business.is_demo` with a false default, an idempotent migration, and explicit ID + flag lookup.
- Staging now uses HTTPS as its preferred URL scheme and emits HSTS when the request actually arrives over HTTPS.
- No deployment, commit, or production configuration change was made.

## Verification

The expanded route-isolation tests using real foreign-resource IDs passed. After the demo isolation changes, targeted tests passed: **20 passed** (demo routing, migration idempotency, route isolation, and security configuration). The earlier full backend suite (excluding live OpenRouter integration) passed **405 tests, 3 skipped** before these latest changes; a fresh full-suite run is still required.
