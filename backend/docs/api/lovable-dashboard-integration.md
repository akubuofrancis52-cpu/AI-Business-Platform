# Lovable dashboard integration contract

Serva's Flask application remains the source of truth for tenant ownership, order state, menu data, revenue calculations, AI workflows, and PayDunya payment confirmation. Lovable should implement the UI and call these API endpoints; it must not connect directly to the database or duplicate payment/order business rules.

## Current API endpoints

All endpoints use the existing Serva login session cookie and require an authenticated account. For same-origin use, browser requests should include credentials and mutating requests must continue to use Serva's CSRF protection.

- `GET /api/v1/me`: current safe account profile.
- `GET /api/v1/businesses`: only the businesses owned by the signed-in user.
- `GET /api/v1/businesses/{business_id}`: safe restaurant details and settings.
- `GET /api/v1/businesses/{business_id}/menu`: tenant menu list.
- `GET /api/v1/businesses/{business_id}/dashboard`: KPIs, order status counts, 7-day paid-revenue chart, top menu items, recent orders.
- `GET /api/v1/businesses/{business_id}/orders?page=1&per_page=25&status=Pending`: paginated order list; status is optional.

See `openapi-v1.yaml` for the OpenAPI 3.1 outline.

## Dashboard data fields

Dashboard summary returns:
- `business`: id, name, currency code/symbol, timezone.
- `metrics`: total orders, orders today, paid orders, total revenue, paid revenue today, customers, menu counts, average paid order value, active orders, pending orders awaiting staff acknowledgement.
- `order_status`: count keyed by the existing order status names.
- `revenue_chart`: seven local-calendar days with weekday, date label, and paid revenue.
- `top_items`: top five items aggregated from confirmed-paid orders.
- `recent_orders`: up to eight latest orders, with customer contact/delivery details, items, order state, and payment state.

Revenue includes only records whose payment status is `Paid`. The frontend must never infer or set payment success. PayDunya confirmation/IPN and the existing backend remain authoritative.

## Frontend integration guardrails

1. Start with the existing Flask same-origin session. Do not introduce a new auth system unless we explicitly decide on a separate origin.
2. Send API calls with browser credentials; handle `401` by returning the user to Serva login.
3. Treat `404` for a business as not owned/not found; never use it to reveal another tenant.
4. Keep order-status mutations, payment actions, AI chat/order creation, WhatsApp webhooks, and PayDunya IPN on existing backend routes until individually migrated and reviewed.
5. Do not create mock order/payment records or fake payment callbacks.
6. Keep dashboard responsive, keyboard-accessible, and consistent with the Serva brand; use these endpoints as live data, not hardcoded dashboard fixtures.
7. If Lovable uses a separate domain, pause and add an exact-origin CORS + credential + CSRF strategy and browser tests before shipping. Do not use wildcard credentialed CORS.
