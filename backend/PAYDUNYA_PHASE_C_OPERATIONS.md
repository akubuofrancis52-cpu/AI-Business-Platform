# PayDunya payment operations — Phase C

**Checkpoint:** 2026-11-28
**Scope:** the existing Flask dashboard checkout and WhatsApp ordering checkout. No production credentials were read, changed, or added.

## Payment authority

- Creating a checkout invoice leaves the order unpaid.
- The browser return URL and the IPN callback both call the same server-side PayDunya confirmation flow. A redirect by itself never marks an order paid.
- IPN requests must include the documented SHA-512 hash of the configured PayDunya Master Key. The server then calls PayDunya's invoice-confirm endpoint and also validates the hash in that confirmation response.
- Only the documented `completed` status is accepted as successful. Unknown aliases, pending, failed, cancelled, and malformed states cannot mark an order paid.
- The confirmed invoice token must exactly match the token being reconciled. For a completed invoice, provider-persisted `custom_data.order_id` and `custom_data.business_id` must match the local order and tenant.
- The confirmed amount is parsed with `Decimal` and must exactly equal the saved order total. The order must still be XOF; fractional XOF totals are rejected. No currency conversion is performed.
- A transaction identifier cannot be attached to another order. The Payment ledger is locked and checked against the order's tenant before state changes.

## Failure, cancellation, and review

- Provider-confirmed `failed`/`cancelled` invoices are recorded in the Payment ledger as `Failed`/`Cancelled`; the order remains `Unpaid` and the terminal token is cleared so an active order can request a replacement invoice.
- A delayed callback for a superseded terminal token is acknowledged as unmatched and cannot mutate another order.
- If PayDunya confirms payment after the restaurant has already cancelled/rejected the order, the order remains cancelled and unpaid. The Payment ledger is set to `NeedsReview`, the transaction identifier is retained where supplied, and the return page tells the customer to contact the restaurant. This is a manual reconciliation case, not an automatic order reactivation.
- A provider status that conflicts with an order already recorded as paid is not allowed to reverse that paid state; it is returned as a reconciliation error.

## Configuration and secrets

- Required environment variables: `PAYDUNYA_MASTER_KEY`, `PAYDUNYA_PRIVATE_KEY`, `PAYDUNYA_TOKEN`, and `PAYDUNYA_MODE`.
- `PAYDUNYA_MODE=sandbox` selects the sandbox endpoint. `live` and `production` are accepted aliases for the live endpoint and are rejected unless `APP_ENV=production`.
- Callback/return URLs are configured through `PAYDUNYA_CALLBACK_URL` and `PAYDUNYA_RETURN_URL`; the service module also supports `PAYDUNYA_CANCEL_URL`.
- Credentials remain environment-only. Provider response bodies, invoice URLs, customer details, and transaction identifiers are not written to application logs.
- PayDunya checkout is XOF-only in this application. XAF is not treated as interchangeable with XOF.

## Verification performed

- Added regression coverage for provider response hash verification, invoice-token matching, tenant/order metadata matching, amount mismatch, non-XOF orders, undocumented status aliases, duplicate completed callbacks, failed/cancelled states, delayed callbacks for terminal invoices, replacement checkout creation, and completed payment after order cancellation.
- Focused PayDunya suites passed after the Phase C changes. Full backend regression is recorded in the execution status document.
- No database schema migration was required; the existing Payment and Order fields support these state transitions.

## External acceptance gates

- Staging intentionally blanks PayDunya credentials. No real sandbox checkout, mobile-money/card payment, provider IPN delivery, provider retry, or live-mode test was performed.
- Before production, run an isolated PayDunya sandbox E2E with the restaurant's real callback URL, including delayed confirmation, duplicate IPN, failed/cancelled payment, amount mismatch, and payment-after-order-cancellation handling.
- Invoice creation is still an external side effect before the local transaction can be guaranteed committed. If PayDunya accepts invoice creation but the response times out or the subsequent local database commit fails, the provider can retain an orphan invoice; a retry may create another invoice because the documented checkout-create flow does not expose an idempotency key in this integration. This must be covered by operational reconciliation and a real sandbox timeout test.
- Confirm the PayDunya dashboard is configured with the exact public HTTPS callback URL and that the deployed `APP_ENV`/`PAYDUNYA_MODE` pair selects the intended environment.
- Exercise concurrent callback/invoice paths on PostgreSQL. The normal pytest suite deliberately uses isolated SQLite and is not proof of cross-worker row-lock behavior.
