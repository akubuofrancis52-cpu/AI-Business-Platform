"""
Phase 1.5 — order management.

The restaurant-facing order list, order detail and the staff actions
that can be taken from them.

The read side is in `query`, token handling in `csrf`. Neither writes
to an order: every state change goes through
`services.orders.staff_actions`, which validates the move against the
canonical lifecycle and owns the inventory side effects.
"""