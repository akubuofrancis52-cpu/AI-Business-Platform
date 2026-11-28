# WhatsApp Phase 1 — Operations

## Required Meta configuration

Configure these values in the backend environment and deployment secret store:

- `WHATSAPP_APP_SECRET`: Meta App Secret used to validate `X-Hub-Signature-256`.
- `WHATSAPP_VERIFY_TOKEN`: a strong random value used only for the webhook GET verification challenge.
- `WHATSAPP_TOKEN`: the rotated WhatsApp Cloud API access token.
- `WHATSAPP_PHONE_NUMBER_ID`: only needed by the legacy single-number sender; the active multi-tenant sender reads the phone-number ID from each Business record.

The webhook deliberately rejects POST requests when `WHATSAPP_APP_SECRET` is missing. It rejects GET verification when `WHATSAPP_VERIFY_TOKEN` is missing. There are no development fallback tokens.

Rotate the previously exposed Meta access token before deploying. Removing it from the current source file does not revoke it or erase copies from Git history.

## Staging database migration

The WhatsApp message table needs these additive columns before deploying the updated application:

- Outbox: `response_text`, `delivery_attempts`, `last_error`, `processing_started_at`.
- Worker lease: `owner_token`, `lease_expires_at`.
- Turn idempotency: `turn_effects` ledger and unique `conversation.whatsapp_message_id` index.
- Delivery receipts: `provider_message_id`, `delivery_status`, `delivery_status_at`, `delivery_error_code`, and `delivery_error_title`.

Run the migration using the guarded staging launcher:

```bash
cd backend
python run_staging.py --migrate-whatsapp-message-outbox
python run_staging.py --migrate-whatsapp-message-leases
python run_staging.py --migrate-whatsapp-turn-effects
python run_staging.py --migrate-whatsapp-delivery-status
```

Run all four migrations before deploying the current lease-, turn-idempotency-, and delivery-receipt-aware worker code. They are idempotent and additive; neither rewrites existing message rows.

The launcher validates the approved staging database identity and blocks real outbound payment and WhatsApp credentials. Do not run this migration against production without a separately reviewed production migration procedure.

## Delivery retry worker

The application saves the generated reply before calling Meta. If delivery fails, the message remains in `delivery_pending`; retrying it sends the saved reply and does not invoke the AI agent again.

For production scheduling, configure:

- `APP_ENV=production`
- `BOTIFY_ENABLE_WHATSAPP_DELIVERY_RETRY_WORKER=1`
- `WHATSAPP_TOKEN` in the production secret store.

Then run the one-shot worker once per minute using cron or the deployment scheduler:

```bash
cd /path/to/backend
python retry_whatsapp_deliveries.py
```

The worker only retries persisted replies. A database-backed owner token and expiring lease prevent concurrent app instances from claiming the same active delivery. Long-running AI/media workers refresh their lease and validate ownership synchronously before running; stale owners cannot persist replies or finalize a reclaimed turn. Synchronous webhook rejection paths fail a claimed row using its exact owner token. Legacy processing rows without a lease are sent to manual review rather than automatically replayed. Turn-effect reservations commit atomically with order preview creation, active-order add/remove/set-quantity/replace/cancel actions, pending-preview discard, and a unique conversation message ID prevents duplicate history rows. Customer-row locking serializes concurrent pending-preview replacement on PostgreSQL. Dashboard order edits lock the order/line and reconcile ingredient reservations in the same transaction.

## Message statuses

- `processing`: a worker owns the incoming message; `owner_token` and `lease_expires_at` fence stale workers and allow heartbeat refresh.
- `delivery_pending`: the reply is saved but has not been confirmed delivered.
- `delivering`: a worker holds the delivery lease.
- `completed`: a reply was accepted by Meta's API.
- `ignored`: an unsupported message type was deliberately ignored.
- `failed`: queue submission failed before a worker started; safe for provider redelivery.
- `needs_review`: processing failed before a reply was saved, or a worker expired with an uncertain outcome. Do not automatically replay it because an order mutation may already have occurred.

A Meta API success means Meta accepted the outbound request; it is not a guarantee that the recipient's device displayed the message. The send request includes the inbound message ID as `biz_opaque_callback_data`; the returned outbound WAMID is persisted. Signed `statuses[]` callbacks update `sent`, `delivered`, `read`, or `failed` state, correlate by the opaque callback ID (or WAMID), retain provider error details, and ignore stale status downgrades. These delivery receipts are operational evidence, not proof that a customer read or acted on the message. If a signed `sent`/`delivered`/`read` receipt arrives after a worker crash but before retry, the retry claimant finalizes the already-accepted outbox row instead of sending it again.

**Exactly-once delivery limitation:** if Meta accepts a send but the network response is lost before the application receives its WAMID, a retry may send the saved reply again. The durable outbox prevents AI/order re-execution, but it cannot guarantee exactly-once external message delivery across an ambiguous provider timeout. Validate this behavior with the real Meta sandbox/phone before launch.
