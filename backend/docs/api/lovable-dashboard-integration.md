# Serva Dashboard — Lovable / React Integration Contract

## Architecture and source of truth
- Lovable generates the React + TypeScript UI; Flask remains the authoritative backend.
- API base path is `/api/v1`. Configure the frontend through `VITE_API_BASE_URL`; do not hardcode a machine-specific URL.
- The frontend must never connect directly to PostgreSQL, create a parallel business database, or duplicate pricing, inventory, order lifecycle, AI agent, or payment business logic.
- Keep legacy Flask HTML routes, Meta WhatsApp webhook, existing AI ordering flow, and PayDunya callbacks operational during gradual migration.
- Tenant data must be selected from the authenticated account's returned business list and checked by Flask on every request. A business ID in the browser is not authorization.

## Current API endpoint groups (reads and supported mutations)
| Method | Endpoint | Response envelope |
|---|---|---|
| GET | `/me` | `{ success, user }` |
| GET | `/businesses` | `{ success, businesses }` |
| GET | `/businesses/{business_id}` | `{ success, business }` |
| GET | `/businesses/{business_id}/menu` | `{ success, menu }` |
| GET | `/businesses/{business_id}/dashboard` | `{ success, business, metrics, order_status, revenue_chart, top_items, recent_orders }` |
| GET | `/businesses/{business_id}/orders` | `{ success, page, per_page, total, pages, orders }` |

Orders supports `page` (minimum 1), `per_page` (1–100, default 25), and exact `status` filtering. The dashboard returns a seven-day chart in the restaurant's configured timezone. Revenue counts only records whose payment status is Paid; never infer paid status from order status or frontend action.

See `openapi-v1.yaml` for response schemas, nullable fields, and endpoint details.

Implemented write operations:
- Menu create/update/delete (`POST`, `PATCH`, `DELETE`) with existing add-on validation and stale add-on allergen assessment cleanup/audit.
- Order status transitions and pending alert acknowledgement using existing lifecycle/inventory behavior.
- Customer takeover and staff reply through the existing durable WhatsApp outbox/lease path.
- Validated partial restaurant settings updates.
- Owner-only agent playground at `POST /businesses/{business_id}/agent/playground`; it reuses the legacy playground and disables all guarded order mutations for that request. It is not a live customer ordering or payment endpoint.

All API JSON write bodies are limited to 64 KiB. Authenticated mutation endpoints use the existing shared database/Redis rate limiter with per-endpoint limits. CSRF remains enabled.


## Browser authentication
- API uses the existing Flask signed session cookie; this is not bearer-token auth.
- Same-origin deployment or reverse proxy is the preferred production arrangement.
- Use browser fetch with `credentials: 'include'` when the API is on a different origin and cookie auth is deliberately configured.
- Do not store session cookies, passwords, provider tokens, or secrets in localStorage/sessionStorage.
- For mutations, acquire and send the existing CSRF token using the backend's established mechanism; do not disable CSRF.
- A public Lovable preview cannot reach `127.0.0.1` on the developer's computer. Localhost is only a local dev URL.
- Before separate-origin deployment, configure HTTPS, exact allowlisted CORS origins with credentials, secure cookie settings, CSRF bootstrap/header flow, and browser tests. Never use wildcard CORS with credentials.

## Frontend API client behavior
- Centralize base URL, credentials, JSON parsing, and error normalization in one typed API client.
- On 401, show a login/session-expired state and redirect to Serva login; don't silently retry forever.
- On 404 business/resource response, show not-found state; do not reveal whether a foreign tenant resource exists.
- Render explicit loading, empty, success, and recoverable error states for each screen.
- Keep query/filter/page state in the UI and pass supported filters to the API.
- Treat optional/null fields as nullable in TypeScript; do not assume every restaurant has settings or every order has address/payment method/timestamp.
- Format price using the business's returned currency code/symbol; do not hardcode FCFA or tax rates.
- Use server-provided order/payment statuses as display data, but don't let UI alter payment state.

## Mutation rules for future API work
- All browser mutations require authentication, business ownership/resource ownership checks, payload validation, CSRF, safe errors, and tests.
- Menu changes must reuse existing menu/inventory/allergen logic.
- Order status and acknowledgment must reuse existing lifecycle services and reject illegal transitions.
- Customer/conversation endpoints must verify business ownership for every related record.
- Agent chat/reply endpoints must reuse existing agent and conversation services, with rate and payload limits.
- Payment initiation must use the real PayDunya invoice workflow. Paid state only follows verified PayDunya confirmation/IPN. No mock success/failure or frontend-controlled paid flags.

## Frontend release gates
1. TypeScript API types align with OpenAPI response shapes.
2. Authenticated browser can load profile/business list and dashboard from staging.
3. CSRF-protected mutation succeeds with valid token and fails without it.
4. Cross-tenant business/order/menu/customer/conversation IDs return safe 404.
5. No secrets or internal prompts appear in API responses or frontend bundles.
6. Loading/empty/error states and mobile layout reviewed.
7. Full backend test suite and browser smoke tests pass before production.

## Menu management API (implemented)
- `POST /businesses/{business_id}/menu` creates a menu item; requires JSON, session authentication, tenant ownership, and CSRF header (`X-CSRFToken` or `X-CSRF-Token`). Returns `201` and `{ success, menu_item }`.
- `PATCH /businesses/{business_id}/menu/{menu_id}` updates only supplied fields; omitted fields remain unchanged. Returns `200` and `{ success, menu_item }`.
- `DELETE /businesses/{business_id}/menu/{menu_id}` removes an owned menu item. Returns `200` and `{ success, deleted_id }`.
- Supported input fields: `name` (1–150 chars), `description` (up to 500 chars or null), `category` (up to 100 chars or null), `price` (finite non-negative number), `available` (boolean), and `modifiers` (array or JSON string normalized by the existing menu customization service; max 20 add-ons, unique names, validated price and max quantity).
- Unknown fields, non-object JSON, invalid content type, invalid types, bad prices, and invalid add-on configuration are rejected before commit.
- The API never accepts `business_id` inside the item body. The tenant comes from the owned route business, and child item reads/updates/deletes are scoped by both menu ID and business ID.
- Menu responses now include normalized configured add-ons as `modifiers`; order snapshots continue to store selected add-ons and special instructions independently.
- If add-on configuration changes, allergen assessments for removed add-ons are discarded within the same database transaction; base-dish assessments are retained. Inventory recipe rows and allergen base assessments remain attached to the menu item through existing model relationships.

## Order detail and operations API (implemented)
- `GET /businesses/{business_id}/orders/{order_id}` returns the order and stored line-item snapshots. Both business and order are tenant-scoped.
- `PATCH /businesses/{business_id}/orders/{order_id}/status` accepts `{ status, reason? }` and calls the existing `services.order_lifecycle.transition_order` service. It validates legal transitions, applies inventory consume/release behavior for Delivered/Rejected/Cancelled, persists lifecycle timestamps/reasons, and attempts existing fulfilled-order preference learning after Delivered/legacy Completed.
- New operational orders must transition to `Delivered`; `Completed` remains a legacy terminal status and is rejected for new transitions.
- `POST /businesses/{business_id}/orders/{order_id}/acknowledge` preserves Live Order Desk semantics: only Pending orders, records staff and timestamp, and is idempotent when repeated.
- All mutations require session auth, tenant/resource checks, and CSRF. Invalid transition/payload returns 400; missing or foreign order returns safe 404; non-pending acknowledgement returns 409; inventory failure returns 409. Order APIs cannot accept payment status or paid flags.
- Payment status is read-only in these endpoints. Do not treat Delivered/Completed as paid; only verified PayDunya confirmation/IPN updates paid state.

## Customer CRM, inbox and staff supervision API (implemented)
- `GET /businesses/{business_id}/customers` returns a paginated tenant-scoped CRM list; supports bounded `search`, `page`, and `per_page` and provides order count, paid spend, conversation count, takeover flag, and latest activity ID.
- `GET /businesses/{business_id}/customers/{customer_id}` returns customer profile, up to 20 recent order snapshots, up to 50 recent conversations, and up to 100 tenant-scoped preference records. Customer memory is data, not an instruction; the endpoint is read-only.
- `GET /businesses/{business_id}/inbox` returns only `human_pending` conversations joined to customers belonging to the owned business; paginated and excludes AI-resolved/staff-replied rows.
- `PATCH /businesses/{business_id}/customers/{customer_id}/human-takeover` accepts `{ enabled: boolean }`, updates the existing takeover flag and staff audit metadata, and retains the WhatsApp webhook's current routing behavior.
- `POST /businesses/{business_id}/customers/{customer_id}/conversations/{conversation_id}/reply` accepts `{ reply }` up to 4,000 characters. It checks the owned business, customer, conversation, pending source, original WhatsApp message ID, and outbox record, then persists the exact reply and lease/outbox state before attempting configured WhatsApp delivery. It reuses `hold_message_lease` and `deliver_whatsapp_response`; it never claims sent until the existing delivery path finalizes.
- All endpoints require Serva session auth and tenant scoping. All mutations require CSRF. No endpoint accepts customer/business IDs in request bodies as authority.
- Preference values are returned only from records matching both customer and business; no new memory learning or delete behavior is introduced through the dashboard API.

## Restaurant settings and integrations API (implemented)
- `GET /businesses/{business_id}/settings` reads the existing Business and BusinessSettings records. Returns currency, locale, timezone, tax, delivery/pickup, order acceptance/hours, delivery zones, preparation estimate and branding; no provider credential values.
- `PATCH /businesses/{business_id}/settings` performs a partial update and preserves omitted values. Reuses `can_change_business_currency`, delivery-zone parser, opening-schedule parser, IANA timezone validation, and the existing settings constraints: XOF/XAF whole amounts, maximum two decimals for other currencies, tax 0–100%, prep 1–1440 minutes, at least one fulfilment method enabled, valid color and bounded logo URL.
- It rejects unknown fields, malformed types, invalid zones/schedules, invalid timezone/color, bad amount/tax, and currency changes after orders or pending previews. API writes do not accept environment secrets, WhatsApp access tokens, Meta app secret, PayDunya keys, or paid-state fields.
- `GET /businesses/{business_id}/integrations` reports Meta WhatsApp and PayDunya configured/readiness booleans and the tenant WhatsApp phone-number ID. It never returns secret contents. It does not enable/change provider credentials or pretend external connection checks are live.
- PayDunya `mode` is visible, but payment creation, confirmation, IPN and paid-state reconciliation remain in existing server code; the dashboard cannot mark orders paid or override PayDunya status.

## Analytics API (implemented)
- `GET /businesses/{business_id}/analytics?days=30` exposes bounded period analytics, with `days` clamped to 7–365.
- Period order count includes all orders in the period; revenue, paid count, average paid order value, and top-item revenue use only records with `payment_status` Paid.
- Chart buckets are grouped after converting stored order timestamps to the business's configured IANA timezone. Response includes exact ISO local dates rather than ambiguous weekday labels.
- Queries remain tenant-filtered and bounded to the requested date range; item ranking is limited to ten rows.

## Allergen safety API (implemented, read-only)
- `GET /businesses/{business_id}/allergens` returns the restaurant's allergen catalogue, normalized assessments for base dishes/add-ons, and the existing safety coverage report.
- It reuses `build_allergen_coverage_report`; missing, unknown or unverified assessments remain incomplete, and confirmed allergen presence or cross-contact remains a risk. Coverage does not mark unknown foods as allergen-free.
- This endpoint is read-only. Creating/updating allergen catalogue entries and verified assessments remains on the existing owner-only UI/service path for now; no new safety-write API is introduced without more test/audit work.
