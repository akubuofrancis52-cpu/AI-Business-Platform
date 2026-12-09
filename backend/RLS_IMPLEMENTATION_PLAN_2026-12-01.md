# PostgreSQL row-level security implementation plan

**Status: design only — no RLS policy is enabled.**

## Why this is not a one-file change

Serva accesses tenant data from browser requests, Meta webhook requests, PayDunya callbacks, worker threads, durable outbox/lease processing, and direct service calls in tests. PostgreSQL RLS based on `current_setting('app.business_id', true)` is safe only when every transaction establishes the correct tenant before its first tenant-table query and clears it at transaction end. A session-level `SET` is not acceptable with SQLAlchemy connection pooling because the next request may reuse that connection.

## Required context contract

1. Resolve the restaurant from a trusted source first:
   - browser: authenticated owner + `Business.owner_id` check;
   - WhatsApp: exact verified Meta `phone_number_id` mapping;
   - PayDunya: validated invoice/order/payment record, then its stored business ID;
   - demo: configured `DEMO_BUSINESS_ID` and `Business.is_demo=True`;
   - background job: durable job/message/order row loaded through a narrowly scoped bootstrap query, then verify its business relationship.
2. Begin a database transaction and set `app.business_id` with `SELECT set_config('app.business_id', :business_id, true)` (transaction-local third argument `true`).
3. All tenant queries and writes happen inside that same transaction/connection.
4. Never accept the RLS business ID directly from JSON, headers, query parameters, or an unverified queue payload.
5. Use `FORCE ROW LEVEL SECURITY` where appropriate and run the application as a non-owner role without `BYPASSRLS`. Migration/maintenance jobs use a separate explicitly privileged role.
6. Missing context must fail closed: tenant policies compare against `NULLIF(current_setting('app.business_id', true), '')::bigint`; absent context matches no tenant rows.
7. Test pool reuse: tenant A transaction, commit/rollback, then tenant B on the same pooled connection; verify no context bleed.

## Candidate table classification

### Direct tenant key (`business_id`)

- `business`
- `business_settings`
- `menu`
- `customer`
- `order`
- `pending_order`
- `payment`
- `ingredients`
- `allergens`
- `menu_allergen_assessments`
- `allergen_safety_audit_events`
- `customer_interactions`
- `customer_preferences`
- `whatsapp_message`

### Tenant ownership derived through a parent

- `conversation` → `customer.business_id`
- `order_item` → `order.business_id`
- `inventory_reservations` → `order.business_id` (also validate ingredient tenant)
- `menu_ingredients` → `menu.business_id` (also validate ingredient tenant)
- `turn_effects` → `whatsapp_message.business_id` via inbound `message_id`; this mapping needs confirmation because effect keys are not themselves tenant IDs.

### Not restaurant-tenant tables (separate policies / access model)

- `user`: account-level; do not apply restaurant business policy.
- `auth_otp`: user-owned; policy should bind to authenticated user ID only if application role and connection context are designed for it.
- `support_tickets`: user/admin support access model, not restaurant business data.
- `login_throttle`, `rate_limit_bucket`: global security infrastructure, not tenant data.

## Important relationship integrity gaps to address before RLS

Several child tables carry both a tenant key and a parent foreign key (`customer_interactions`, `customer_preferences`, `menu_allergen_assessments`, `inventory_reservations`, `menu_ingredients`). Current independent foreign keys do not always prove that both references belong to the same business. Before enabling RLS, add composite unique keys and composite foreign keys where practical, or enforce equivalent constraints in validated write services. Otherwise an inconsistent cross-tenant pair can be inserted even when individual rows are tenant-visible.

`WhatsAppMessage.business_id` currently has no declared FK to `business`; validate and add it after checking existing rows. `TurnEffect` is keyed by WhatsApp message ID and needs an explicit parent relation or a business_id column before a robust independent tenant policy can be written.

## Rollout stages

1. Add transaction-scoped tenant context helpers and instrument every request/worker entry point while RLS is still disabled.
2. Add integration tests for browser, webhook, PayDunya, demo, workers, retries, rollbacks, and pooled-connection reuse.
3. Add composite tenant-consistency constraints and validate all existing data; report violations, do not silently repair/delete.
4. Create a dedicated runtime database role without table ownership or `BYPASSRLS`; keep migration credentials separate.
5. Enable RLS first in a disposable PostgreSQL integration database, then staging. Run the full suite plus targeted tenant probes.
6. Enable `FORCE ROW LEVEL SECURITY` only after confirming every legitimate maintenance/bootstrap path has a narrowly scoped policy.
7. Promote to production only after backups, rollback plan, and staging soak test.

## Explicit non-goals

- Do not use SQLite as proof of PostgreSQL RLS correctness.
- Do not apply policies to the live Neon/staging database during this design phase.
- Do not use a broad `USING (true)` policy for webhook or worker bypass.
- Do not trust a tenant ID supplied by an LLM tool call or customer message.
