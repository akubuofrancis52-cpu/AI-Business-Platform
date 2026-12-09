# Serva API v1 — Lovable frontend integration plan

## Migration rule
Keep the existing Flask server-rendered dashboard, login, WhatsApp webhook, and PayDunya callback routes operational. Add /api/v1 endpoints in parallel; migrate the Lovable UI screen-by-screen. Do not convert existing HTML routes wholesale or duplicate AI ordering/payment business logic.

## Audited baseline
- Flask app currently registers 55 non-static routes and has 4 legacy /api routes.
- Existing authentication uses Flask's signed session cookie with session["user_id"].
- Current security settings include HttpOnly, SameSite=Lax, CSRF protection, 12-hour bounded permanent sessions, rate-limit hooks, request IDs, security headers, and private/no-store response caching for authenticated/API routes.
- Dashboard and legacy API handlers check business ownership; child resources must also be scoped to the owned tenant.
- Existing CSRF tests require protection for browser/session-authenticated POST routes.
- No blueprints existed before the initial v1 layer.

## Implemented foundation endpoints

| Method | Endpoint | Purpose | Auth | Mutation |
|---|---|---|---|
| GET | /api/v1/me | Current safe user profile | Serva session | No |
| GET | /api/v1/businesses | List only current user's restaurants and safe settings | Serva session | No |

These endpoints omit password hashes, Meta tokens, PayDunya credentials, and other secrets.

## Proposed endpoint groups

### Business and dashboard
- GET /api/v1/businesses/{business_id} — restaurant profile, branding, locale, currency, timezone, order acceptance settings.
- GET /api/v1/businesses/{business_id}/dashboard-summary — KPIs based on current dashboard calculations.

### Menu
- GET /api/v1/businesses/{business_id}/menu — paginated menu list and availability.
- POST /api/v1/businesses/{business_id}/menu — validated create.
- PATCH /api/v1/businesses/{business_id}/menu/{menu_id} — tenant-owned update.
- DELETE /api/v1/businesses/{business_id}/menu/{menu_id} — tenant-owned delete.

### Orders
- GET /api/v1/businesses/{business_id}/orders — filters, pagination, safe order snapshots.
- GET /api/v1/businesses/{business_id}/orders/{order_id} — tenant-scoped detail.
- PATCH /api/v1/businesses/{business_id}/orders/{order_id}/status — existing lifecycle transition service.
- POST /api/v1/businesses/{business_id}/orders/{order_id}/acknowledge — reuse live-order semantics.
- POST /api/v1/businesses/{business_id}/orders/{order_id}/paydunya — real PayDunya invoice creation only.

### Customers and inbox
- GET /api/v1/businesses/{business_id}/customers — paginated tenant customers.
- GET /api/v1/businesses/{business_id}/customers/{customer_id} — tenant profile and history.
- GET /api/v1/businesses/{business_id}/inbox — reuse human supervision data.
- POST /api/v1/businesses/{business_id}/customers/{customer_id}/takeover — CSRF protected.
- POST /api/v1/businesses/{business_id}/conversations/{conversation_id}/reply — CSRF protected; validate conversation/customer/business ownership.

### AI and provider integrations
- POST /api/v1/businesses/{business_id}/agent/chat — adapt existing run_agent/customer history flow; no second agent implementation.
- Keep Meta webhook at /webhook/whatsapp with Meta signature verification, separate from browser session auth.
- Keep PayDunya IPN signature validation and CSRF exemption separate from dashboard API auth.

## Authentication and deployment
### Phase 1: same-origin/reverse proxy (recommended)
Serve Lovable-built assets separately but proxy /api/v1/* through the same public origin as Flask. Retain Serva session cookies and CSRF tokens; avoid cross-origin credential complexity while API matures.

### Phase 2: separate origins (only if necessary)
Decide and implement auth deliberately. If retaining session cookies, use exact allowlisted origins, credentialed CORS, secure cookie attributes, CSRF bootstrap/header flow, and browser preflight/cookie tests. Never wildcard origins with credentials. CORS is not authentication.

## API conventions
- Success: {"success": true, ...}
- Error: {"success": false, "error": "...", "request_id": "..."} where safe.
- 401 unauthenticated, 404 missing/foreign tenant/resource, 400 invalid payload, 409 invalid lifecycle state, 429 rate limit, 500/503 safe server/provider errors.
- Validate JSON type, payload size, required fields, numeric bounds, pagination limits, and enums.
- Scope every query and mutation by authenticated owner and tenant. Never trust client-supplied business/customer/order IDs without ownership checks.
- Use existing services for menu, lifecycle, inventory, allergen, AI, and payment logic.
- Keep session-authenticated mutations CSRF protected; provider callbacks use provider-specific signature/authentication.
- Add idempotency to side-effecting endpoints where retries could duplicate orders or invoices.
- Never return stack traces, prompts, tokens, or provider secrets.

## Implementation order
1. Initial v1 blueprint and /me, /businesses, with isolated tests. (Foundation added; tests being run.)
2. Business detail + dashboard summary, extracting safe serializers.
3. Menu reads then validated writes.
4. Order list/detail then lifecycle mutations through existing services.
5. Customer/inbox endpoints with resource-level tenant tests.
6. Agent chat and payment initiation adapters.
7. OpenAPI 3.1 and generated Lovable/TypeScript client types.
8. Lovable UI against staging: auth, CSRF, tenant isolation, error/loading, browser network tests.
9. Deploy same-origin reverse proxy first; separate origins only if requirements demand it.

## Exclusions
- No frontend direct database or Lovable-managed replacement database.
- No frontend payment-state changes; paid status requires actual PayDunya confirmation/IPN.
- No mock payment success/failure.
- No wildcard CORS.
- No destructive migration or existing HTML route replacement in the initial API foundation.
