# Live Order Desk operations

The Live Order Desk is displayed on the authenticated business dashboard. It is intentionally dashboard-only; it does not send order alerts through WhatsApp, SMS, or email.

## Behaviour

- The dashboard polls the tenant-scoped live-order endpoint every 5 seconds.
- Only orders with status `Pending` and no staff acknowledgement are returned.
- Each alert produces a three-ping sound sequence, then repeats no more frequently than every 15 seconds while an unacknowledged order remains.
- Browsers require a user gesture before audio playback. Staff must select **Enable alert sound** once per browser session.
- Acknowledgement is stored on the order in the database. It survives refreshes, reconnects, and server restarts.
- Acknowledgement is idempotent. Acknowledging an order removes it from the alert feed; it does not accept the order or change its status.
- The endpoint verifies business ownership. The acknowledgement POST is protected by CSRF.

## Schema migration

The migration adds nullable acknowledgement timestamp/user columns and a query index. Existing orders are not modified; old pending orders remain visible until acknowledged.

For the dedicated staging database, run from `backend/`:

```bash
../.venv/bin/python run_staging.py --migrate-order-staff-acknowledgement
```

The migration is idempotent. Verify the schema before starting the staging server. For production, take a database backup and run the same migration against the explicitly configured production database before deploying code that expects these columns.

## Endpoints

- `GET /api/business/<business_id>/live-order-alerts`
- `POST /api/business/<business_id>/orders/<order_id>/acknowledge`

The API returns only pending, unacknowledged orders belonging to the authenticated owner's business.

## Local staging

`run_staging.py` binds to `127.0.0.1:5001` and disables real WhatsApp/PayDunya outbound credentials. Its HTTP-only cookie exception is restricted to this loopback launcher. A public HTTPS staging deployment must use secure cookies and must not use that exception.
