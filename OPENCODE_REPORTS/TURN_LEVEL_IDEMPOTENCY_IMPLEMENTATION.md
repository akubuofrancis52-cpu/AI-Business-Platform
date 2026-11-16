# TURN-LEVEL IDEMPOTENCY IMPLEMENTATION REPORT

# Date

2026-09-27

# Repository / project path

`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI (Python / Flask backend, WhatsApp + AI ordering agent).
Environment: `.venv/bin/python` — Python 3.14.4, pytest 9.1.1, Flask 3.1.3, SQLAlchemy 2.0.51,
psycopg 3.3.4.

Authoritative defect report read before any change:
`OPENCODE_REPORTS/TURN_LEVEL_IDEMPOTENCY_VERIFICATION.md`. That file was **not** modified.

# Scope

Authorized change: **Stage 1 + Stage 2 of the verified defect only.**

- **Stage 1 — thread the turn identity.** Carry the raw Meta `message_id` (wamid) from the
  WhatsApp ingress to every business state mutation it can reach.
- **Stage 2 — durable effect guard.** Add a database-authoritative effect ledger so a replayed
  delivery of the same inbound message cannot re-apply an additive business effect, plus turn
  identity on conversation history.

Protected effects, exactly as verified:

| # | Site | Post-fix location |
|---|---|---|
| M-A | `create_order_preview` additive merge | `backend/services/ai/agent_tools.py:1104-1252` |
| M-B | `execute_order_action(action="add_item")` | `backend/services/ai/order_executor.py:334-360` |
| M-C | Conversation persistence (full path) | `backend/app.py` via `services/turn_idempotency.py:360` |
| M-D | Conversation persistence (fast path) | same helper, fast-path call site |

Explicitly **out of scope and untouched**: D-04 (stale lease / heartbeat), every outbound-send
behavior, PayDunya / Stripe payment semantics, `services/inventory.py`, the ordering architecture
(no row locks, no service extraction, no redesign), and the pre-existing provider timeouts
(D-01/D-03 code left byte-identical).

# Root cause

The WhatsApp ingress already had a durable, database-authoritative idempotency guard at the
*message* level (`whatsapp_messages.message_id`, `backend/app.py:6227-6400`). It guarantees a
message row is claimed once and that a `completed` message is never dispatched again.

It does **not** stop a second execution of the same message, because that is a legal, intended
recovery path: a message left in `status="failed"` or a stale `status="processing"` is
re-dispatched by design (see the "Failed messages are allowed to retry" block at
`backend/app.py:6317-6327`). The two guards are at different layers:

```
webhook  ->  WhatsAppMessage claim      (per delivery)
turn     ->  business effect            (per business action)   <-- nothing guarded this
```

Everything below the message claim mutates state additively, and none of it knew which inbound
message it was executing on behalf of, so a retry re-applied the same delta:

| Path | Mutation | Pre-fix replay result |
|---|---|---|
| M-A | `existing["quantity"] += new_quantity` on the `PendingOrder` JSON blob | 2 → 4 → 6 |
| M-B | `existing.quantity += quantity` / append a new `OrderItem` | 2 → 4 → 6, or a duplicate line |
| M-C/M-D | `db.session.add(Conversation(...))` | a second identical history row |

Confirmed defect, reproduced live before the fix with the real functions and a real database
(quantity 2 seeded, three deliveries of one wamid):

```
[seed:before]  items_json = [{"name": "Lemonade", "quantity": 2, "price": 900.0, "subtotal": 1800.0}]
delivery #1  ->  quantity 2      (correct)
delivery #2  ->  quantity 4      (defect: same message applied twice)
delivery #3  ->  quantity 6      (defect)
```

# Fix

## Stage 1 — thread the raw turn identity

One new optional keyword, `turn_message_id=None`, threaded end to end. It is the **raw** Meta
`wamid`, unmodified, and it is the same value the ingress already stores on
`WhatsAppMessage.message_id`, so the message-level and turn-level guards key on one identity.

```
/webhook/whatsapp
  process_whatsapp_message_async(business_id, from_phone, text, contact_name, message_id)
  process_whatsapp_image_async (..., message_id)      # already converged
  process_whatsapp_audio_async(..., message_id)      # already converged
    -> run_customer_agent(..., turn_message_id=message_id)
        -> run_agent(..., turn_message_id=turn_message_id)
            -> create_order_preview(..., turn_message_id=...)     # M-A
            -> modify_active_order(..., turn_message_id=...)     # -> execute_order_action
            -> execute_tool(..., turn_message_id=...)            # dead wrapper, kept consistent
  save_fast_whatsapp_conversation(..., turn_message_id=message_id)   # M-D
```

Image and audio workers already funneled into `process_whatsapp_message_async` with
`message_id`, so no edit was needed there — verified by reading both workers.

Non-WhatsApp call sites (HTTP routes, the n8n path, the dead `execute_tool`, the web UI) pass no
identity and therefore keep the exact pre-fix arithmetic. This is asserted by a signature test and
by a non-vacuity control test.

## Stage 2 — durable effect ledger

New table, `backend/models/turn_effect.py`:

| Column | Type | Notes |
|---|---|---|
| `id` | integer PK | |
| `message_id` | `varchar(255)` | raw wamid, not null |
| `effect_key` | `varchar(255)` | the business action, not null |
| `created_at` | timestamptz | server default `CURRENT_TIMESTAMP` |

`UNIQUE(message_id, effect_key)` is named **`uq_turn_effects_message_id_effect_key`** so the model
and the production migration converge on the same schema.

New service, `backend/services/turn_idempotency.py`:

- `build_order_preview_item_effect_key(name)` → `create_order_preview.item:{normalized name}`
- `build_add_item_effect_key(order_id, name)` → `order_action.add_item:{order_id}:{normalized name}`
- `claim_turn_effect(message_id, effect_key)` → `True` only for the delivery that wins the unique
  constraint.
- `add_conversation_once(conversation, turn_message_id)` → dedupes on a new
  `Conversation.whatsapp_message_id` unique constraint.

Three properties make this safe rather than merely effective:

1. **The database decides, not a read.** A `SELECT` pre-check makes the common case cheap; the
   authority is the `INSERT ... flush()` hitting `UNIQUE(message_id, effect_key)`. Exactly one
   concurrent delivery can win, on PostgreSQL and in-process alike.
2. **The claim is in the mutation's transaction.** `claim_turn_effect` only `flush()`es; the
   caller commits. The effect and its ledger row therefore become durable together or not at all
   (`test_ledger_row_and_mutation_are_committed_together` asserts both directions).
3. **A lost claim is contained and specific.** The `INSERT` runs inside a `SAVEPOINT`
   (`db.session.begin_nested()`), so the losing session's outer transaction stays usable, and only
   the expected constraint name is absorbed. Any other `IntegrityError` is re-raised after the
   savepoint is rolled back, so an unrelated constraint violation can never be mistaken for
   "already applied" (`test_unrelated_integrity_error_is_not_swallowed`).

### M-A — `create_order_preview`

Restructured so the ledger claim happens **once, before any write, for both branches**:

```python
contributions = [
    candidate
    for candidate in _collapse_requested_items(items)
    if claim_turn_effect(turn_message_id,
                         build_order_preview_item_effect_key(candidate["name"]))
]

if not contributions:
    return _already_applied_order_preview(business_id, customer)
```

This placement matters. An earlier iteration of this fix claimed only inside the "merge into an
existing preview" branch, and the new test
`test_first_delivery_applies_the_quantity_once` caught the resulting hole: the very first delivery
of a message created the preview with no ledger row, so the *second* delivery found no fresh
claim, entered the merge branch, claimed successfully and turned 2 into 4 — the original defect,
exactly. Claiming up front closes it for the create branch and the merge branch with one rule, and
it also means the delivery that writes reads the freshest committed state.

- A delivery that wins at least one line merges only those lines and commits with them.
- A delivery that wins none writes **nothing at all** and returns the authoritative current
  state, so a full-replay loser can never overwrite the winner's write with a stale read.
- `_collapse_requested_items` was added to normalize and coalesce repeated lines *within one
  message*, which is what makes one effect key per line sufficient. For a single non-duplicated
  request the persisted JSON is identical in shape to the pre-fix extractor output, including
  `subtotal` (verified in the live transcript below).
- `_already_applied_order_preview` reads the pending preview after the lost claim, so a replay
  reports the winner's state. If the customer already moved on (the preview was confirmed), it
  reports an empty preview and creates nothing — a replay must never resurrect state
  (`test_replay_after_the_preview_was_consumed_creates_nothing`).

The additive merge was **not** replaced with `max()`: that would silently drop a legitimate second
"one more lemonade" from a genuinely new message. The arithmetic is untouched; only the duplicate
is suppressed.

### M-B — `execute_order_action(action="add_item")`

One claim immediately after the stock check and before either mutation form
(`existing.quantity += quantity` or appending a new `OrderItem`). Placing it after the stock check
means a rejected add never burns the effect. The losing branch returns
`success=True, idempotent_replay=True` with the current total, so the customer-facing turn behaves
as a no-op rather than an error.

### M-C / M-D — conversation persistence

`Conversation.whatsapp_message_id` (nullable, `UNIQUE` named
`uq_conversations_whatsapp_message_id`) plus `add_conversation_once()`. Both the full
`run_customer_agent` path and the fast path use it. `NULL` is never equal to `NULL` in a unique
index, so every conversation row written outside an inbound WhatsApp turn is unaffected.

# Migration

`backend/upgrade_turn_effect_schema.py` (new), registered in
`backend/run_production_migrations.py` after the WhatsApp-message migration.

- Idempotent: safe to run repeatedly; every step inspects first and no-ops when already present.
- Adds `turn_effects`, `conversation.whatsapp_message_id`, and both named unique constraints.
- Refuses to run against a non-PostgreSQL database, exactly like
  `backend/upgrade_whatsapp_message_schema.py:60-64`. `ALTER TABLE ... ADD CONSTRAINT` is not
  portable DDL, and the deployed database is PostgreSQL. SQLite is only ever used for tests, where
  the same schema comes from `db.create_all()` through the models — asserted by the schema tests.
- Refuses to create `uq_conversations_whatsapp_message_id` if duplicate non-null identities
  already exist, rather than silently failing the `ALTER`.

Verification performed without a live server (no PostgreSQL available here — see *Limitations*):
every statement the migration issues was compiled through the SQLAlchemy **PostgreSQL** dialect,
and the table-creation path plus the enforcement behavior were executed against a real database:

```
[pg-ok] ALTER TABLE turn_effects ADD CONSTRAINT uq_turn_effects_message_id_effect_key UNIQUE (message_id, effect_key)
[pg-ok] ALTER TABLE conversation ADD COLUMN whatsapp_message_id VARCHAR(255)
[pg-ok] ALTER TABLE conversation ADD CONSTRAINT uq_conversations_whatsapp_message_id UNIQUE (whatsapp_message_id)
[pg-ok] duplicate probe SELECT ... HAVING COUNT(*) > 1
[real-db] duplicate (message_id, effect_key) INSERT -> rejected by the database
[real-db] rerunning every step on the migrated schema -> no-op, no error
```

# Non-vacuity verification

The guard only means something if the delta it suppresses is real. Live run of the real
`create_order_preview` against a real database, after the fix:

```
delivery #1 (same wamid)  preview=[{'name': 'Lemonade', 'quantity': 2, 'price': 900.0, 'subtotal': 1800.0}]  ledger=[('wamid.DEMO-1', 'create_order_preview.item:lemonade')]
delivery #2 (same wamid)  preview=[{'name': 'Lemonade', 'quantity': 2, 'price': 900.0, 'subtotal': 1800.0}]  ledger=[('wamid.DEMO-1', 'create_order_preview.item:lemonade')]
delivery #3 (same wamid)  preview=[{'name': 'Lemonade', 'quantity': 2, 'price': 900.0, 'subtotal': 1800.0}]  ledger=[('wamid.DEMO-1', 'create_order_preview.item:lemonade')]

genuinely new wamid       preview=[{'name': 'Lemonade', 'quantity': 4, 'price': 900.0, 'subtotal': 3600.0}]  ledger=[('wamid.DEMO-1', ...), ('wamid.DEMO-2', 'create_order_preview.item:lemonade')]
```

Same message three times → quantity stays 2. A different message → quantity 4. The
no-identity control (`test_without_a_turn_identity_the_pre_fix_arithmetic_is_unchanged`) still
walks 2 → 4 → 6, proving the merge itself was not neutered.

Concurrency, two real competing connections (file-backed SQLite, one connection per thread):

```
both workers report success=True
PendingOrder quantity == 4   (not 6)
exactly one turn_effects row for the wamid
exactly one of two racing claim_turn_effect() calls returned False, and the losing session
remained usable (it committed unrelated work afterwards)
```

# Tests

New: `backend/test_turn_level_idempotency.py` — 28 tests, real functions, real database, no
external contact (`OpenAIProvider.generate` / `analyze_image`, `create_checkout_invoice` and the
outbound senders are hard-stubbed to raise). Order extraction resolves through the local fast path.

| Group | Coverage |
|---|---|
| A. Schema / authority | table + named constraint exist; conversation column + constraint exist; a duplicate ledger row is rejected by the database |
| B. `create_order_preview` | first delivery applies the delta once; same-wamid replay is a no-op; a different message still adds; merge into an existing preview is guarded; no-identity arithmetic unchanged; replay after the preview was consumed creates nothing |
| C. Concurrency | two workers / one wamid apply the delta at most once; only one of two racing claims wins and the loser stays usable |
| D. `add_item` | guarded per inbound message; no second line on replay; no identity is unchanged; `modify_active_order` threads the identity through the public path |
| E. Conversation | recorded once per inbound message; a different message records its own; rows without an identity are never blocked; the fast path uses the same guard |
| F. Unchanged behavior | completed-message short-circuit still short-circuits; a failed message is still retried; payment uniqueness and inventory reservation unchanged; all non-WhatsApp call sites keep their previous optional signature; the 3-positional-arg HTTP route call still double-applies |

Two test-harness defects were found and fixed while writing these, not production defects:

- A webhook payload without a `contacts` entry never dispatches (`backend/app.py:6660-6680` only
  submits a text turn for a contact whose `wa_id` matches the sender). The payload helper now
  includes one.
- Read-back helpers deliberately drop the session, so any `Order` captured earlier is detached.
  Calls now re-fetch through `_load_order`.

# Validation

```
$ .venv/bin/python -m compileall -q backend
(exit 0, no output)

$ .venv/bin/python -m pytest backend/test_turn_level_idempotency.py -q
28 passed in 7.5s

$ .venv/bin/python -m pytest backend/test_pending_order_empty_modify.py \
      backend/test_provider_failover.py backend/test_provider_resilience.py \
      backend/test_whatsapp_idempotency.py -q
105 passed, 3 warnings in 9.5s        # D-02, D-03, and the existing message-level guard

$ .venv/bin/python -m pytest backend -q --ignore=backend/test_openrouter.py
163 passed, 3 warnings in 13.8s       # baseline 135 + 28 new; no test was modified
```

`backend/test_openrouter.py` is excluded as in the prior reports: it contacts a live provider.
The 3 warnings are the pre-existing SQLAlchemy `Query.get()` `LegacyAPIWarning` from
`services/ai/agent_tools.py:1387`, unrelated to this change.

# Files touched

Modified:

- `backend/app.py` — identity parameter, forwarding, guarded conversation writes
- `backend/conftest.py` — register `models.turn_effect` before `db.create_all()`
- `backend/models/conversation.py` — `whatsapp_message_id` + named unique constraint
- `backend/run_production_migrations.py` — register the new migration
- `backend/services/ai/agent.py` — `run_agent` / `execute_tool` plumbing
- `backend/services/ai/agent_tools.py` — ledger-guarded preview merge, `modify_active_order` plumbing
- `backend/services/ai/order_executor.py` — guarded `add_item`

Created:

- `backend/models/turn_effect.py`
- `backend/services/turn_idempotency.py`
- `backend/upgrade_turn_effect_schema.py`
- `backend/test_turn_level_idempotency.py`
- `OPENCODE_REPORTS/TURN_LEVEL_IDEMPOTENCY_IMPLEMENTATION.md` (this report)

Confirmed untouched (SHA-256 recorded, no mtime in this change window):
`services/ai/openai_provider.py`, `services/inventory.py`, `services/payments/*` (PayDunya,
Stripe, mobile money), `test_pending_order_empty_modify.py`, `test_provider_failover.py`,
`test_provider_resilience.py`, `test_whatsapp_idempotency.py`,
`upgrade_whatsapp_message_schema.py`, and every other model.

No existing report was overwritten. `OPENCODE_REPORTS/TURN_LEVEL_IDEMPOTENCY_VERIFICATION.md`,
`D02_IMPLEMENTATION_REPORT.md`, `D03_IMPLEMENTATION_REPORT.md` and
`D03_CROSS_PROVIDER_RETRY_SAFETY_REPORT.md` are byte-unchanged.

## Git

`git status` / `git diff` were attempted as required and **failed**:

```
fatal: not a git repository (or any of the parent directories): .git
```

This matches the workflow note for this path. The changed-file set above was therefore established
by file mtime window and SHA-256 rather than by a diff, and no commit was made.

# Limitations and remaining risks

1. **Not executed against live PostgreSQL.** No server is reachable in this environment
   (`pg_isready` absent, no listener on 5432; `psycopg` 3.3.4 is installed but unused). The
   migration DDL was dialect-compiled and its enforcement semantics were executed on a real
   database, but `run_production_migrations.py` should be run once against the deployment before
   the code ships. Until the ledger table exists, `claim_turn_effect` will fail loudly on a real
   WhatsApp turn rather than silently skip the guard.
2. **`modify_pending_order` remains unguarded** — the one knowingly open hole of the same class.
   `backend/services/ai/agent.py:7689-7692` (`existing["quantity"] = current_quantity +
   new_quantity`, and `:7694` which also overwrites the grounded price) is an additive merge on the
   same `PendingOrder.items_json` blob that `create_order_preview` now protects, and it is
   reachable from the WhatsApp full and fast paths. It was left unmodified because it is outside
   the authorized Stage 1/Stage 2 site list. It needs its own authorized change
   (`create_order_preview.item:{name}` reuse is the natural key); until then, a replayed
   "add 2 lemonade" that lands in that branch instead of `create_order_preview` can still double
   the quantity.
3. **JSON-blob lost update under interleaved different turns.** Two *different* messages that add
   different items to the same pending preview concurrently can still lose one merge, because
   `items_json` is a single JSON column read-modify-written without a row lock. The turn ledger
   fixes duplicate application of *one* message; it does not make concurrent different messages
   serializable. Closing that needs `SELECT ... FOR UPDATE` on the pending preview, which is the
   ordering-architecture work that is out of scope here.
4. **Ledger growth.** `turn_effects` is append-only and unbounded; each inbound turn that mutates
   state adds one row per claimed effect. A retention policy was not in scope, but production will
   need one.
5. **Scope of the conversation guard.** `Conversation.whatsapp_message_id` is set only by the two
   WhatsApp write paths. Other conversation writers (web UI, n8n, recommendations) leave it `NULL`
   and are unaffected.

# Final status

**COMPLETE for the authorized Stage 1 + Stage 2 scope, with one knowingly open site of the same
class reported in Limitations item 2.**

- Defect: a replayed WhatsApp delivery re-applied additive business effects (M-A 2 → 4 → 6, M-B
  duplicate `OrderItem`, M-C/M-D duplicate history row) because nothing below the durable
  `whatsapp_messages` message claim knew which inbound message it was executing for.
- Fix: the raw wamid is threaded to every mutation, and a `UNIQUE(message_id, effect_key)` ledger
  claimed inside the mutation's own transaction — database-authoritative, savepoint-contained,
  and specific to the expected constraint — makes a replay a no-op while a genuinely new message
  behaves exactly as before.
- Tests: 28 new real-function tests; full suite `163 passed, 3 warnings` (baseline 135, no test
  modified), `compileall` clean, D-02/D-03/message-level guards all green.
- Schema: new `turn_effects` table and `conversation.whatsapp_message_id`, delivered by an
  idempotent PostgreSQL production migration registered in the migration runner.
- Untouched: D-04, outbound sending, payments, inventory, provider timeouts, and every pre-existing
  report. D-01/D-03 code and the D-02 regression tests are byte-identical.
