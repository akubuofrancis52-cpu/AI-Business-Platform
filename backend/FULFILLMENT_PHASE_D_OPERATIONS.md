# Restaurant fulfilment operations — Phase D

**Checkpoint:** 2026-11-28
**Scope:** tenant-configurable ordering policy, fulfilment validation, immutable pricing snapshots, and manual dashboard order line items.

## Restaurant settings

Open **Business Settings → Ordering and fulfilment** for each restaurant.

- **Accept new customer orders:** global pause switch for customer-created WhatsApp order previews and final confirmation. Existing idempotent confirmation retries still return the existing order. Owners can still create a manual dashboard order while paused/closed as an explicit staff override.
- **Delivery / pickup:** each method can be enabled independently; at least one must remain enabled.
- **Minimum order:** checked against menu-item subtotal before tax and delivery fee.
- **Base delivery fee:** used when no delivery zones are configured.
- **Delivery zones:** one line per zone in `Zone name|Fee` format, e.g. `Cadjehoun|1000`. When zones exist, the supplied delivery address must contain one configured zone name. The longest matching zone wins. Zone fees override the base fee. With no zones configured, the base fee applies without a zone boundary check.
- **Delivery fee taxable:** when enabled, the configured tax rate is applied to the delivery fee as a separate taxable line. When disabled, delivery fee is not taxed. This is independent of whether menu prices are tax-inclusive.
- **Preparation time:** estimate in minutes; copied onto the confirmed order as a snapshot.
- **Order pause and opening hours:** optional enforcement uses the restaurant's IANA timezone and a seven-day schedule. Use `Mon|09:00|18:00` or `Sun|closed`; French weekday names are also accepted. Overnight hours are supported. When schedule enforcement is enabled, all seven days must be defined.

## Customer order flow

- WhatsApp order preview creation checks the order pause/opening-hours gate before menu extraction.
- Delivery/pickup selection checks availability and the minimum basket value.
- Delivery addresses must contain at least five characters and fit the saved address field. If zones are configured, a zone must match before the address is saved.
- Customers can switch between delivery and pickup before confirmation. Switching to pickup clears delivery address, zone and fee.
- Final confirmation rechecks the current opening/order-acceptance policy, minimum basket, fulfilment method and delivery zone. The current fee and fee-tax policy are copied to the preview and order.
- Delivery fee, zone, preparation estimate, currency, tax rules and fee-tax amount are stored on the order. Later settings changes do not rewrite historical orders.
- Tax calculations keep menu subtotal separate from delivery fee. The delivery fee tax amount is recorded separately so PayDunya invoice lines reconcile for both tax-inclusive and tax-exclusive menu pricing.
- PayDunya remains the real payment provider. The order remains Unpaid until the existing authenticated provider confirmation/IPN reconciliation succeeds.

## Manual dashboard orders

The manual order form now accepts one or more actual available menu items and quantities. The server reloads tenant-owned menu prices, checks configured ingredient stock, creates `OrderItem` rows, reserves inventory in the same transaction, applies the restaurant's fulfilment and pricing settings, and commits before sending the optional n8n notification. The form no longer accepts an arbitrary subtotal as the source of an order.

Manual dashboard order creation is a staff override and is not blocked by the customer order pause or opening-hours gate. It still validates delivery/pickup availability, minimum order, address and zone.

## Address validation limitation

Delivery-zone matching is deterministic text matching against the address supplied by the customer. It is not geocoding, map routing, or proof of a physical address. Configure distinctive neighbourhood/area names and ask customers to include the neighbourhood in their address. A future geocoding integration would be required for polygon boundaries or distance-based pricing.

## Migration and verification

Run from `backend/` against the explicitly selected database:

```bash
../.venv/bin/python run_staging.py --migrate-fulfillment-policy
```

The additive migration adds tenant fulfilment settings and delivery fee/zone/preparation/tax snapshots to `business_settings`, `pending_order`, and `order`. It was applied to the approved staging PostgreSQL database on 2026-11-28. A second run returned **no schema changes**. Production was not touched.

Focused coverage includes tenant isolation, zone parsing/matching, currency precision, min-order and method enforcement, opening hours/timezones/overnight windows, order pause at preview and confirmation, customer fulfilment switching, delivery-fee tax snapshots, PayDunya invoice reconciliation, settings form validation, and manual order line/inventory reservation.

## Acceptance gates

- Configure and review the real delivery zones, fees, minimum order, hours, timezone, and fee taxability for each restaurant before enabling enforcement.
- Text matching cannot prove a customer's actual physical location; staff must review ambiguous addresses.
- Real WhatsApp/PayDunya end-to-end testing remains separately gated because staging deliberately has no provider credentials.
- PostgreSQL multi-worker contention tests for concurrent inventory reservation and order confirmation remain separate production-acceptance work.
