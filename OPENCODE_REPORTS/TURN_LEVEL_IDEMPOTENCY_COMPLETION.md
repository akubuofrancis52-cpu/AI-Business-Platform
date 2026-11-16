# Turn-Level Idempotency — Completion Report

**Scope:** close the last known replay hole — the additive
`modify_pending_order()` path — and make the shared `TurnEffect`
helper safe on every supported dialect.

**Status:** complete and verified locally.

**Not in scope, untouched:** D-04 / stale lease / heartbeat, outbound
sending, PayDunya and all other payment behaviour, inventory,
pending-order architecture, and the existing price-overwrite line in
the modify path.

---

## 1. The hole that was closed

`TURN_LEVEL_IDEMPOTENCY_IMPLEMENTATION.md` left one item open:
`modify_pending_order()` added to a pending preview in two additive
ways —

    existing line  ->  quantity += new_quantity
    missing line   ->  item is appended

— and neither was guarded by the turn ledger. A Meta redelivery of
the same `wamid` therefore re-applied the delta.

The same turn also could not reach the guard at all, because the
raw inbound message id was not passed into the function on either
inbound path.

---

## 2. Source changes

### 2.1 `backend/services/ai/agent.py`

| Location | Change |
|---|---|
| `services/ai/agent.py:37` | imports `build_order_preview_item_effect_key` and `claim_turn_effect` from `services.turn_idempotency` |
| `services/ai/agent.py:7336` | `modify_pending_order(..., turn_message_id=None)` — optional, so every existing 4-argument caller is unchanged |
| `services/ai/agent.py:7620-7700` | the ADD branch claims one effect per extracted line before mutating; a lost claim `continue`s and adds nothing; `add_contributed` records whether this turn contributed anything |
| `services/ai/agent.py:7768-7810` | when no line was contributed, `should_write` becomes `False` and the stored row is re-read for the reply only |
| `services/ai/agent.py:8182` | the D-02 empty-order write is now `if not items and should_write:` |
| `services/ai/agent.py:8264` | the save/commit is now `if should_write:` |
| `services/ai/agent.py:9781` | `run_agent()` forwards `turn_message_id` |

Only the ADD branch is guarded. `is_remove` is subtractive,
set-quantity is an absolute assignment, and
`update_pending_order_quantity()` is also absolute, so a repeat
reaches the same result without a ledger write.

The effect key is the one `create_order_preview()` already uses for
this same business effect:

    create_order_preview.item:{normalized item name}

so the two entry points can never both apply one turn's
contribution, even if a retry is routed to the other one. No random
execution UUID was introduced.

**Why a turn that loses every claim must not write.** The loser's
in-memory `items` came from its own earlier read. Re-serializing
that would silently discard whatever the winning delivery
committed. So a losing turn writes nothing at all and re-reads the
row purely to answer the customer.

**Hardening added.** The re-read can legitimately find nothing, if
the pending order was cancelled or deleted while the duplicate
delivery was in flight. That is treated as an empty order instead of
an `AttributeError`; nothing is written either way.

### 2.2 `backend/app.py`

| Location | Change |
|---|---|
| `backend/app.py:5588` | `fast_whatsapp_response(..., turn_message_id=None)` |
| `backend/app.py:5698` | the fast path forwards the identity to `modify_pending_order()` |
| `backend/app.py:5903` | `process_whatsapp_message_async()` passes `turn_message_id=message_id` |

`message_id` is the raw inbound Meta wamid, not a generated
execution id, so it is stable across redeliveries.

### 2.3 `backend/services/turn_idempotency.py`

`claim_turn_effect()` gained one statement before it opens its
SAVEPOINT: a no-op `UPDATE ... WHERE id < 0`.

This fixes a real defect, not a test artifact.

**What was wrong.** A SAVEPOINT can only be *released* when it is
genuinely nested inside a real transaction. pysqlite does not open a
transaction for a `SELECT`, so on SQLite the claim's SAVEPOINT was
the outermost transaction and releasing it **committed the ledger
row immediately**, while the mutation it was supposed to be tied to
had not been committed yet.

Measured on the failure path, before the fix:

    ledger after failure: 1        # durable
    state after failure: {'Lemonade': 2}   # mutation rolled back

That is the worst possible outcome. A turn that failed and was
retried would find its own ledger row, decide the effect was
already applied, and silently drop the customer's request. A retry
must be able to apply a turn that never committed.

After the fix, the same simulation:

    ledger after failure: 0
    state after failure: {'Lemonade': 2}

Both now survive a successful commit and neither survives a
rollback, on SQLite. PostgreSQL was never exposed to this, because
psycopg opens a real transaction before its first statement, so the
SAVEPOINT was already properly nested there.

The same defect was hiding a second problem: the pre-existing
`test_only_one_of_two_racing_claims_wins` never committed the
winning claim, and only passed on SQLite *because* of the early
commit. That worker now commits like every real caller does, and the
test asserts the documented contract.

No other helper behaviour changed: `claim_turn_effect()` still
returns `True` for `turn_message_id=None`, still flushes only, and
still absorbs only the expected unique-constraint conflict.

---

## 3. Tests

14 tests added to `backend/test_turn_level_idempotency.py`
(28 → 42).

| Test | What it pins down |
|---|---|
| `..._add_applies_the_delta_once` | 2 → 4, exactly one ledger row |
| `..._replay_does_not_add_again` | same wamid stays at 4 |
| `..._different_message_can_add_again` | a genuinely new message still adds; no over-dedupe |
| `..._replay_does_not_append_a_second_line` | the append form of the additive hole |
| `..._without_a_turn_identity_is_unchanged` | `None` keeps the legacy path and writes no ledger row |
| `..._replay_does_not_clobber_a_later_change` | a losing turn does not re-serialize stale state over a later committed change |
| `..._replay_survives_a_deleted_preview` | a preview deleted mid-turn does not raise |
| `..._remove_branch_is_unchanged` | subtractive branch untouched |
| `..._set_quantity_branch_is_unchanged` | absolute branch untouched |
| `..._ledger_row_commits_with_the_mutation` | both directions of the transaction boundary |
| `..._concurrent_deliveries_apply_the_delta_once` | two workers, two real connections, same wamid → 4, not 6 |
| `test_run_agent_threads_the_turn_identity_into_pending_modification` | full-path propagation |
| `test_fast_whatsapp_response_threads_the_turn_identity` | fast-path propagation |
| `test_the_fast_path_signature_keeps_the_identity_optional` | old 3-argument callers still bind |

`backend/test_order_pipeline.py` had one test double for
`modify_pending_order` that did not accept the new keyword. It was
updated to mirror the real signature, and it now also asserts the
identity is `None` on that non-WhatsApp path. No assertion was
weakened. The D-02 suite was not modified.

### Results

| Command | Result |
|---|---|
| `pytest backend/test_turn_level_idempotency.py -q` | **42 passed** |
| `pytest backend -q --ignore=backend/test_openrouter.py` | **177 passed, 3 warnings** (baseline was 163) |
| `pytest backend/test_pending_order_empty_modify.py backend/test_whatsapp_idempotency.py -q` | **20 passed** |
| `python -m compileall -q backend` | **COMPILE_OK** |

The 3 warnings are pre-existing `LegacyAPIWarning`s from
`Query.get()` in `services/ai/agent_tools.py:1405`.

### Non-vacuity

The guards were verified to be load-bearing, not decorative.

With the ledger claim stubbed to always succeed
(`agent.claim_turn_effect -> True`, i.e. the pre-fix code):

    7 failed, 4 passed, 31 deselected

Failing: the delta-once test, the replay test, the
different-message test, the second-line append test, the
clobber test, the deleted-preview test, and the concurrency test
(quantity 6 instead of 4).

With the `preview is None` hardening removed, its test fails with
`AttributeError` at `services/ai/agent.py:7795`.

With the no-op `UPDATE` removed, the transaction-boundary test fails
with the ledger row still present after the rollback.

---

## 4. Limitations

- **PostgreSQL is not available in this environment.** The existing
  migration `backend/upgrade_turn_effect_schema.py`, registered in
  `backend/run_production_migrations.py`, has still never been
  executed against a live PostgreSQL server. It must be run during
  deployment before this code serves traffic.
- All local evidence is SQLite plus a real two-thread, two-connection
  race. The claim relies on the `UNIQUE(message_id, effect_key)`
  index being present, which is what the migration creates.
- The turn ledger does not cover the price-overwrite line
  (`existing["price"] = new_price`) in the modify path. That is a
  separate, non-additive concern and was left alone deliberately.

---

## 5. Files changed

    backend/services/ai/agent.py              guard + identity
    backend/app.py                            fast-path identity
    backend/services/turn_idempotency.py      real-BEGIN before SAVEPOINT
    backend/test_turn_level_idempotency.py    +14 tests
    backend/test_order_pipeline.py            test double signature

No migration was added, no D-04 work was started, and no outbound,
payment or inventory code was modified.
