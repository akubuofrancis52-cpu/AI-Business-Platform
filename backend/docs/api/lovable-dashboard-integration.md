# Serva Dashboard — Lovable / React Integration Contract

## Architecture and source of truth
- Lovable generates the React + TypeScript UI; Flask remains the authoritative backend.
- API base path is `/api/v1`. Configure the frontend through `VITE_API_BASE_URL`; do not hardcode a machine-specific URL.
- The frontend must never connect directly to PostgreSQL, create a parallel business database, or duplicate pricing, inventory, order lifecycle, AI agent, or payment business logic.
- Keep legacy Flask HTML routes, Meta WhatsApp webhook, existing AI ordering flow, and PayDunya callbacks operational during gradual migration.
- Tenant data must be selected from the authenticated account's returned business list and checked by Flask on every request. A business ID in the browser is not authorization.

## Current read-only endpoints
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
