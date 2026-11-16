# Turn-Level Idempotency Verification

Read-only investigation. No production source, permanent test, configuration,
dependency, or database file was modified. All dynamic evidence was produced by
throwaway scripts under `/tmp/opencode/`, each against a temporary SQLite
database outside the repository tree.

---

## Scope

### Question

Before starting D-04, establish whether a single inbound WhatsApp message can
cause its business effects to be applied more than once, and if so under which
conditions.

Specifically:

1. Trace the full lifecycle of a WhatsApp message identity
   (`wa_message["id"]`) from webhook receipt through claim, asynchronous
   execution, business mutation, completion/failure marking, redelivery, and
   stale-processing reclaim.
2. Determine what causes the next delivery of the same message to re-run the
   turn.
3. Determine whether the 10-minute stale-processing reclaim can overlap a
   still-live worker.
4. Enumerate the non-idempotent business mutations reachable from a WhatsApp
   turn and classify each as reachable or dormant.
5. Determine whether the existing mechanisms (unique constraints, row locks,
   in-flight guards) prevent duplicate effects.
6. Classify every finding as `CONFIRMED`, `DISPROVEN`, or `UNCERTAIN`, with
   dynamic evidence where possible.

### Out of scope

- Implementing any fix.
- Any live network call, real WhatsApp/PayDunya call, or production database.
- Provider-level (D-03) failover, which was already verified separately. See
  `OPENCODE_REPORTS/D03_CROSS_PROVIDER_RETRY_SAFETY_REPORT.md`.

### Headline verdict

**A single WhatsApp message can permanently corrupt order state.**

`CONFIRMED` by dynamic reproduction on both of the two independent
redelivery paths. One inbound message asking for 2 pizzas produced a pending
order of quantity **2** on the first run and **4** after exactly one redelivery
of the same message identity.

The D-03 provider failover layer is not the cause. The cause is that turn-level
execution has **no durable identity**, so any re-dispatch of the same message
re-executes additive business mutations from scratch.

---

## Message identity lifecycle

### Where identity enters

| Step | Location | Identity present? |
|---|---|---|
| Route | `backend/app.py:6049-6054` (`/webhook/whatsapp`, `GET`/`POST`) | n/a |
| Meta payload unwrap | `backend/app.py:6190-6210` | n/a |
| `message_id` extraction | `backend/app.py:6205-6209` (`wa_message["id"]`) | **YES — born here** |
| Durable claim | `backend/app.py:6230-6335` | **YES** |
| Queue dispatch | `backend/app.py:6337-6351` | YES (process-local only) |
| Worker entry | `backend/app.py:5832-5995` | YES |
| `run_customer_agent` call | `backend/app.py:5943-5950` | **NO — dropped** |
| `run_agent` | `backend/services/ai/agent.py:8219-8226` | **NO — never had it** |
| All business mutations | `agent_tools.py`, `order_executor.py`, `app.py:1625-1637` | **NO** |

### The durable record

`backend/models/whatsapp_message.py`:

```
id, message_id, business_id, from_phone, status, attempts,
created_at, updated_at, completed_at, error
```

- `UNIQUE(message_id)` — confirmed, with a unique index
  `ix_whatsapp_messages_message_id`.
- Non-unique indexes on `status` and `business_id`.
- `updated_at` is a plain `onupdate`-style column. Nothing in the processing
  path writes to the row after the claim, so it is a **claim timestamp, not a
  heartbeat**.

### The identity break (root cause)

`process_whatsapp_message_async` has the identity in hand:

```python
def process_whatsapp_message_async(
    business_id, from_phone, text_body, contact_name,
    message_id, image_context=None, prefer_audio=False,
):                                        # backend/app.py:5832-5839
```

but then calls:

```python
    business, reply_text, agent_result, customer = run_customer_agent(
        business, from_phone, text_body, contact_name,
        image_context=image_context,
    )                                       # backend/app.py:5943-5950
```

and `run_customer_agent` accepts no identity parameter at all:

```python
def run_customer_agent(
    business, phone, message, customer_name=None, image_context=None,
):                                        # backend/app.py:1489-1495
```

`message_id` is therefore used **only** for lifecycle bookkeeping
(`_mark_whatsapp_message_failed` / `_mark_whatsapp_message_completed`) and
in-flight cleanup. It is never visible to any code that mutates business
state. **No mutation site in the codebase can consult the wamid even if it
wanted to.**

The same break exists in the media workers
(`process_whatsapp_image_async` at `backend/app.py:5354`,
`process_whatsapp_audio_async` at `backend/app.py:5498`), which also accept
`message_id` and also drop it.

---

## Failed-message retry analysis

### Mechanism

1. The worker runs the turn. A business mutation may **commit its own
   transaction** mid-turn (e.g. `create_order_preview` calls
   `db.session.commit()`).
2. A later step in the same turn raises — most plausibly a subsequent LLM call
   failing after all providers are exhausted.
3. The worker's `except` calls `_mark_whatsapp_message_failed`
   (`backend/app.py:5333-5351`), which sets `status="failed"`, records
   `error`, and commits. Its own docstring states this is deliberate: *"so a
   retry can reclaim it."*
4. The worker's `finally` discards the wamid from the process-local
   `WHATSAPP_IN_FLIGHT` set.
5. Meta redelivers the message. The claim block sees `status == "failed"` and
   takes the branch at `backend/app.py:6298-6307`:
   *"Failed messages are allowed to retry."* It resets to `processing`,
   increments `attempts`, clears `error`, commits, and falls through to the
   normal dispatch path.
6. The **entire turn re-runs**, including every additive mutation.

### Critical detail: the earlier commit is not undone

The worker's `except` block calls `db.session.rollback()`
(`backend/app.py:5972`). This is a no-op for the damage, because the
mutations committed their own transactions *earlier*, and
`PendingOrder` / `OrderItem` / `Conversation` rows are already durable.

### What actually triggers the next run

**A later HTTP delivery of the same message is required.**

- The webhook submits to `WHATSAPP_EXECUTOR` and immediately returns
  `"OK", 200` (`backend/app.py:6700`). A worker failure therefore does **not**
  produce a non-2xx that would make Meta retry on its own.
- No internal sweeper, cron, or background retry loop references
  `WhatsAppMessage` for recovery. The only code that ever writes this table is
  `backend/app.py`.

So the duplicate is driven purely by Meta's own redelivery behaviour, which is
external and not exercised in this read-only environment
(see `UNCERTAIN-3`). The window is nonetheless long: a failed message stays
`failed` and reclaimable **indefinitely**.

### Verdict

`CONFIRMED-1` — Failed-message redelivery re-executes the whole turn and
re-applies committed additive mutations.

---

## Stale-processing reclaim analysis

### Mechanism

`backend/app.py:6265-6296`. When a claim finds `status == "processing"`, it
computes:

```python
processing_age = now - durable_message.updated_at
if processing_age <= timedelta(minutes=10):
    ...  # leave it alone
else:
    durable_message.status = "processing"
    durable_message.attempts = (durable_message.attempts or 0) + 1
    durable_message.updated_at = now
    durable_message.error = None
    db.session.commit()
    # Continue through the normal dispatch path.
```

### The staleness clock is submission time, not run time

`CONFIRMED` by dynamic observation. The claim writes `updated_at` at
`backend/app.py:6311-6323` **before** the executor submit at
`backend/app.py:6337-6351`. No code refreshes the row during execution.
Observed across a 1.5 s mid-turn window:

```
T0 read (right after claim):
   status=processing attempts=1
   created_at=2026-09-26 23:55:32.403040
   updated_at=2026-09-26 23:55:32.403048
T1 read (1.5s later, mid-turn):
   status=processing attempts=1
   created_at=2026-09-26 23:55:32.403040
   updated_at=2026-09-26 23:55:32.403048
```

`updated_at` is frozen at claim time. Therefore the 10-minute budget is
consumed by **queue wait plus execution**, and `WHATSAPP_EXECUTOR` has only
two workers (`backend/app.py:92-93`). A turn that merely sits behind two
long-running turns can be declared stale before it has meaningfully started.

### Same-process overlap: no

`DISPROVEN-1` — A live worker in the **same** process blocks a stale
redelivery. `WHATSAPP_IN_FLIGHT` (`backend/app.py:144`, guarded by
`WHATSAPP_IN_FLIGHT_LOCK` at `backend/app.py:146`) is checked at
`backend/app.py:6337-6351`. Dynamic result:

```
claim1: status=processing attempts=1 submits=['process_whatsapp_message_async']
   wamid in this process WHATSAPP_IN_FLIGHT: True
   claim2 (stale): status=processing attempts=3
   claim2 new submits: []
   RE-DISPATCHED: NO
```

Note the row was still mutated (see `CONFIRMED-4`) even though dispatch was
correctly blocked.

### Cross-process overlap: yes

`CONFIRMED-2` — The in-flight guard is **process-local state**. There is no
database row lock, no advisory lock, and no owner token on the claim. The only
`with_for_update` in the codebase is on the payment/invoice path
(`backend/app.py:7267`), which is unrelated.

A second OS process handling the redelivery has an empty
`WHATSAPP_IN_FLIGHT` set, sees an aged row, and re-dispatches. Dynamic result:

```
2c - DIFFERENT PROCESS: can a reclaim overlap a live worker?
   A: claim status=processing attempts=1
   A: in_flight=True
   [process A] worker is ALIVE and mid-turn (sleeping 3600s). pid=47745 alive=True
   [process A] holds the wamid in its own WHATSAPP_IN_FLIGHT set
   aged updated_at to now-11m
   --- redelivery arrives at a SECOND, independent process ---
   in_flight_at_startup=False
   after_claim status=processing attempts=3
   submits=['process_whatsapp_message_async']
   process A still alive after the second process claimed it: True
```

Two independent workers, same wamid, simultaneously.

### Business consequence of the cross-process overlap

`CONFIRMED-1` — The overlap is not merely a wasted LLM call. Two concurrent
workers both execute the additive merge:

```
2d - DOES CROSS-PROCESS RECLAIM CORRUPT BUSINESS STATE?
  business_id=1 customer_id=1
   [worker 1] DISPATCHED=['process_whatsapp_message_async']
   after worker 1 only            -> QTY=2
   (claim row aged past 10 min; worker 1 never marked it completed)
   [worker 2] DISPATCHED=['process_whatsapp_message_async']
   after worker 2 (SAME wamid)    -> QTY=4

   customer asked for 2 pizzas in ONE message.
   ONE WhatsApp message identity produced the value above.
```

### Bonus defect: double `attempts` increment

`CONFIRMED-4` — The stale branch commits its increment at `backend/app.py:6289`
and then deliberately "continue[s] through the normal dispatch path" into the
failed-retry block at `6298-6307`, which increments again. One stale
redelivery costs **two** attempts (`attempts=1` → `3`, seen in both 2b and
2c).

Impact is observability only — `attempts` is never read for control flow — but
it makes `attempts` unusable as a duplicate-delivery signal, which is exactly
what a future fix would want to alert on.

### Single-process deployments

`UNCERTAIN-2` — No deployment configuration (gunicorn/uwsgi/systemd/Procfile/
Dockerfile) was found in the repository, so the production process count is
unknown. If production is genuinely single-process with no restarts,
`CONFIRMED-2` is latent rather than continuously live. The fix must not depend
on that assumption, since a process restart during a long turn is enough to
leave `processing` rows that a *new* process will reclaim, and a rolling
deploy or `gunicorn -w N` is a routine change.

---

## Non-idempotent mutation inventory

| ID | Location | Operation | Idempotent? | Reachable from WhatsApp |
|---|---|---|---|---|
| **M-A** | `backend/services/ai/agent_tools.py:923-926` | `existing_item["quantity"] = current_quantity + new_quantity` inside `create_order_preview` | **NO** — `+=` merge, then `db.session.commit()` | **YES** |
| **M-B** | `backend/services/ai/order_executor.py:336` | `existing.quantity += quantity` in `execute_order_action(action="add_item")`, commit at `:360` | **NO** — `+=` | **YES** |
| **M-C** | `backend/services/customer_memory.py:843-848`, `:877-878` | Sends re-engagement text, then `db.session.add(CustomerInteraction(...)); db.session.commit()` | **NO** — side effect precedes the record | **NO** — dormant |
| **M-D** | `backend/app.py:1625-1637` | `db.session.add(Conversation(...)); db.session.commit()` | **NO** — no unique key exists | **YES** |

### Reachability chains

**M-A** — `create_order_preview` is defined at
`backend/services/ai/agent_tools.py:693` and invoked from `run_agent` at:

- `backend/services/ai/agent.py:987` (tool dispatch)
- `backend/services/ai/agent.py:9200` (agentic order tool)
- `backend/services/ai/agent.py:9476` (fallback order path)

plus `backend/app.py:4434` (non-WhatsApp `ai/order` route, not relevant to
turn retries). All three `run_agent` sites are downstream of
`run_customer_agent`, so the WhatsApp path reaches M-A.

**M-B** — `modify_active_order` (`backend/services/ai/agent_tools.py:1560`)
calls `execute_order_action` at `backend/services/ai/agent_tools.py:1615`.
`modify_active_order` is invoked from `run_agent` at
`backend/services/ai/agent.py:9676` and `backend/services/ai/agent.py:1015`.
There is also a direct HTTP route at `backend/app.py:4992`, which is *not*
subject to turn retry. The WhatsApp-reachable path is
`run_agent:9676` → `modify_active_order:1560` → `execute_order_action:1615` →
`order_executor.py:336`.

**M-C** — `generate_reengagement_message` is at
`backend/services/customer_memory.py:739`; `send_customer_reengagement` at
`:787`. Repo-wide search finds **no route, no scheduler, no CLI, and no
caller**. It is dead code. If it is ever wired up it becomes high risk,
because the outbound send at `:843-848` happens *before* the
`CustomerInteraction` insert at `:877-878`, so a crash between them allows an
unbounded retry loop with no ledger at all.

**M-D** — `Conversation` is written unconditionally at the end of
`run_customer_agent` for every AI turn. Schema
(`backend/models/conversation.py`) is `id, message, response, created_at,
customer_id` with **no unique constraints and no indexes whatsoever**
(verified by reflection). Nothing prevents duplicate history rows, and the
wamid is not stored, so duplicates are also undetectable after the fact.

---

## Per-mutation reachability

| Mutation | Reached by the duplicate-dispatch path? | Evidence | Classification |
|---|---|---|---|
| M-A `agent_tools.py:923-926` | **YES** | Dynamic 2→4 via the real webhook claim + real `create_order_preview` | `CONFIRMED` |
| M-B `order_executor.py:336` | **YES** | Static chain `run_agent:9676 → modify_active_order:1560 → execute_order_action:1615 → order_executor:336`; same `+=` semantics as M-A with the same absent-identity root cause | `CONFIRMED` (static) |
| M-C `customer_memory.py:877-878` | **NO** | Zero callers repo-wide | `DISPROVEN` for current code; latent risk if activated |
| M-D `app.py:1625-1637` | **YES** | Unconditional in `run_customer_agent`; `Conversation` has no unique constraint or index | `CONFIRMED` (static) |

### Is the identity available at each mutation site?

**No, at every one of them.** The wamid exists in
`process_whatsapp_message_async` and is discarded at the
`run_customer_agent` boundary (`backend/app.py:5943-5950`). None of
`create_order_preview`, `execute_order_action`, or the `Conversation` insert
receives it. This is the single upstream defect that makes M-A, M-B, and M-D
unfixable-in-place without plumbing.

---

## Existing dedup mechanisms

### Mechanisms that DO work

| Mechanism | Location | Result |
|---|---|---|
| `UNIQUE(WhatsAppMessage.message_id)` | `backend/models/whatsapp_message.py` | `CONFIRMED` enforced by the DB (duplicate insert rejected). Prevents duplicate *claim rows*. |
| Process-local in-flight set | `backend/app.py:144`, checked `:6337-6351` | `CONFIRMED` effective **within one process only** (`DISPROVEN-1` / `CONFIRMED-2`). |
| Completed short-circuit | `backend/app.py:6237-6245` | `CONFIRMED` effective — a redelivery of a completed message submits nothing. |
| `UNIQUE(Payment.order_id)` **and** `UNIQUE(Payment.transaction_id)` | `backend/models/payment.py` | `CONFIRMED` enforced. Stronger than previously documented. |
| `InventoryReservation` pre-check | `backend/services/inventory.py` | `CONFIRMED` idempotent — returns `{"success": True, "already_reserved": True, "reservations": []}` with no writes. |

Dynamic verification of the payment and inventory guards:

```
3 - DO Payment.transaction_id / InventoryReservation DEDUPE?
   UNIQUE columns on Payment: ['order_id', 'transaction_id']
   seeded Payment TX-DUPLICATE-1 for order 1
   duplicate transaction_id REJECTED by DB -> DEDUPED
   Payment rows with that tx id: 1

   InventoryReservation idempotency (real service function):
   - Idempotent for an already-reserved order.
      existing = (
          InventoryReservation.query
          .filter_by(order_id=order.id, status="reserved")
          .first()
      )
      if existing:
          return {
              "success": True,
              "already_reserved": True,
              "reservations": [],
          }
```

### What the unique constraint does NOT do

`CONFIRMED-3` — `UNIQUE(message_id)` is frequently mistaken for turn-level
idempotency. It is not. It guards the **insert** of a claim row; a redelivery
reuses and *updates* the existing row rather than inserting a second one, so
the constraint is never violated. It provides zero protection against a second
turn.

```
4 - IS message_id UNIQUE A TURN-LEVEL DEDUP GUARD?
   inserted wamid.same
   2nd INSERT rejected -> UNIQUE(message_id) enforced
   rows for wamid.same: 1
   -> the claim is protected; the TURN (dispatch) is not guarded by it.
```

### Mechanisms that do NOT exist

- No effect ledger keyed on message identity.
- No database-level claim lock (no `SELECT ... FOR UPDATE` on the claim, no
  advisory lock, no owner/lease token).
- No heartbeat on the claim row.
- No unique constraint on `Conversation`.
- No dedup on outbound WhatsApp sends.
- `backend/test_whatsapp_idempotency.py` is a **local reimplementation** of the
  claim algorithm, not an exercise of the real `backend/app.py` code. Its
  passing status provides no evidence about the shipped claim block.

### Outbound send path — a finding in the opposite direction

`DISPROVEN-2` — I specifically tested whether a *send* failure could cause a
duplicate reply. It cannot, because both senders swallow every exception:

- `send_whatsapp_message` (`backend/app.py:719-796`) wraps its entire body in
  `try/except Exception` and returns `False`; there are zero `raise`
  statements.
- `send_whatsapp_audio` (`backend/app.py:800-1014`) likewise has zero `raise`
  statements and returns `False` on every failure path.

The worker's call at `backend/app.py:5958` **discards the return value**, so a
failed send falls through to the `else` branch, which sets
`whatsapp_processing_succeeded = True` and marks the message **completed**.

Net effect: a failed WhatsApp delivery marks the message complete, so the
customer receives nothing and the message is never reprocessed. That is a
**silent reply-loss reliability defect**, not a duplication risk — but it means
the current design has *no* duplicate-send exposure only by accident. Any
future change that makes the send raise would immediately introduce one.

---

## Dynamic reproduction

### Environment

- Harness scripts (all under `/tmp/opencode/`, never in the repository):
  - `repro_failed_retry.py` — failed-message retry via the real webhook claim
    and the real `create_order_preview`.
  - `repro_stale_reclaim.py` — staleness clock, same-process guard, and
    cross-process reclaim using genuinely separate OS processes.
  - `repro_crossprocess_and_guards.py` — concurrent business-state corruption
    plus payment/inventory/unique-constraint verification.
- Real code exercised: the real `/webhook/whatsapp` route, the real claim
  block, the real `process_whatsapp_message_async` dispatch, the real
  `_mark_whatsapp_message_failed` / `_mark_whatsapp_message_completed`, and
  the real `create_order_preview`.
- Stubbed, and therefore *not* covered: webhook signature verification, the
  executor (replaced with a recording double so dispatch can be observed
  without running the turn), outbound WhatsApp HTTP calls, and the LLM
  (replaced with a fixed extraction payload).
- Storage: temporary SQLite files created outside the repository and deleted
  on exit. No production or shared database was touched.

### Result 1 — failed-message retry inflates an order

```
delivery 1 HTTP 200 claim
status=processing attempts=1
executor submits ['process_whatsapp_message_async']
turn 1 create_order_preview success=True -> PendingOrder qty=2 <-- committed
worker raised -> status=failed attempts=1
delivery 2 HTTP 200 claim -> status=processing attempts=2
new submit process...
turn 2 create_order_preview -> qty=4
RESULT non-idempotent inflated +2 from one message
control completed same wamid redelivered -> new submits []; BLOCKED
```

The control case is important: the completed short-circuit genuinely works.
The defect is specific to `failed` and `stale` rows.

### Result 2 — staleness clock has no heartbeat

```
   T0 read (right after claim):
status=processing attempts=1
     created_at=2026-09-26 23:55:32.403040
     updated_at=2026-09-26 23:55:32.403048
     ... worker's turn now 'runs'; no further write to the claim row ...
   T1 read (1.5s later, mid-turn):
status=processing attempts=1
     created_at=2026-09-26 23:55:32.403040
     updated_at=2026-09-26 23:55:32.403048
```

### Result 3 — same-process guard holds

```
claim1: status=processing attempts=1 submits=['process_whatsapp_message_async']
   wamid in this process WHATSAPP_IN_FLIGHT: True
   claim2 (stale): status=processing attempts=3
   claim2 new submits: []
   RE-DISPATCHED: NO
```

### Result 4 — cross-process guard fails and state is corrupted

```
2c - DIFFERENT PROCESS
   [process A] worker is ALIVE and mid-turn. pid=47745 alive=True
   in_flight_at_startup=False
   after_claim status=processing attempts=3
   submits=['process_whatsapp_message_async']
   process A still alive after the second process claimed it: True

2d - BUSINESS CONSEQUENCE
   [worker 1] DISPATCHED=['process_whatsapp_message_async']
   after worker 1 only            -> QTY=2
   [worker 2] DISPATCHED=['process_whatsapp_message_async']
   after worker 2 (SAME wamid)    -> QTY=4
```

---

## Confirmed findings

| ID | Finding | Class |
|---|---|---|
| `CONFIRMED-1` | A single WhatsApp message can permanently corrupt order state. Failed-message redelivery and cross-process stale reclaim both re-execute the turn and re-apply additive `quantity` merges. Reproduced 2 → 4 twice, via two independent paths. | **CONFIRMED** |
| `CONFIRMED-2` | The 10-minute stale reclaim **can** overlap a still-live worker. `WHATSAPP_IN_FLIGHT` is process-local and the claim has no DB lock or lease. | **CONFIRMED** |
| `CONFIRMED-3` | `UNIQUE(WhatsAppMessage.message_id)` is not turn-level idempotency. It guards the claim row insert only; redelivery updates that row and is never constrained. | **CONFIRMED** |
| `CONFIRMED-4` | Stale reclaim falls through into the failed-retry block, double-incrementing `attempts` (`1 → 3` in one redelivery). | **CONFIRMED** |
| `CONFIRMED-5` | The wamid never reaches any mutation site. It is dropped at `backend/app.py:5943-5950` when calling `run_customer_agent`, so M-A, M-B, and M-D are structurally unable to dedup. | **CONFIRMED** |
| `CONFIRMED-6` | The staleness clock is claim/submission time with no heartbeat, and `WHATSAPP_EXECUTOR` has only 2 workers, so queue wait can exhaust the 10-minute budget before a turn starts. | **CONFIRMED** |
| `CONFIRMED-7` | `Conversation` has no unique constraint and no index; every re-run appends an undetectable duplicate history row. | **CONFIRMED** |
| `CONFIRMED-8` | Payment and inventory duplicates *are* prevented: `Payment` is unique on **both** `order_id` and `transaction_id`, and `InventoryReservation` short-circuits with `already_reserved: True`. | **CONFIRMED** |
| `CONFIRMED-9` | A failed outbound WhatsApp send marks the message `completed` (the worker's `else` branch runs because both senders swallow exceptions), causing silent reply loss. | **CONFIRMED** |
| `CONFIRMED-10` | `backend/test_whatsapp_idempotency.py` tests a copy of the claim algorithm, not the real `backend/app.py` block, so it cannot detect any of the above. | **CONFIRMED** |

---

## Disproven findings

| ID | Finding | Class |
|---|---|---|
| `DISPROVEN-1` | A stale reclaim **cannot** overlap a live worker **in the same process**. `WHATSAPP_IN_FLIGHT` blocks the re-dispatch. The guard works; it is merely not cross-process. | **DISPROVEN** |
| `DISPROVEN-2` | A failed send **cannot** produce a duplicate customer-visible reply. `send_whatsapp_message` and `send_whatsapp_audio` both return `False` instead of raising, so the worker never marks the message failed for a delivery problem. | **DISPROVEN** |
| `DISPROVEN-3` | M-C (`customer_memory.py:877-878`) is **not** reachable from the WhatsApp path — `send_customer_reengagement` has no caller anywhere in the repository. | **DISPROVEN** (dormant) |
| `DISPROVEN-4` | Duplicate `Payment` rows and duplicate `InventoryReservation` rows **are** blocked by the database. | **DISPROVEN** (of risk) |
| `DISPROVEN-5` | D-03 provider-level failover is **not** the duplication source. It issues a single tool-free `chat.completions` call returning one string and performs no database or outbound side effects. | **DISPROVEN** (of causation) |

---

## Uncertain findings

| ID | Finding | Why uncertain |
|---|---|---|
| `UNCERTAIN-1` | Whether a crash **after** PayDunya accepts a charge but **before** the local `Payment` commit produces a duplicate external charge. | The local `UNIQUE` constraints only protect local rows. The provider-side call is outside the transaction and was not exercised (no live calls permitted). |
| `UNCERTAIN-2` | How often the cross-process race is live in production. | No deployment configuration was found in the repository, so the worker process count and restart behaviour are unknown. The race is real whenever more than one process serves webhooks. |
| `UNCERTAIN-3` | How frequently Meta redelivers a message, and with what delay. | External platform behaviour; no live traffic and no network access were permitted. This sets the practical frequency of `CONFIRMED-1` but not its validity. |
| `UNCERTAIN-4` | Whether the reported M-B WhatsApp path is hit as often as M-A in practice. | The call chain is confirmed statically, but M-B requires the modify-order intent to be selected by the model, whereas M-A also fires on plain ordering. Not dynamically exercised. |
| `UNCERTAIN-5` | Whether the 2-worker executor plus a 10-minute clock is reachable in production with real turn durations. | Depends on real LLM latency, which was stubbed here. The mechanism is confirmed; the production hit rate is not. |

---

## Recommended fix boundaries

Not implemented. Scope only, ordered so that each step is independently
deployable and no step depends on a later one.

### Step 1 — Plumb identity to the mutation boundary

Thread `message_id` from `process_whatsapp_message_async` /
`process_whatsapp_image_async` / `process_whatsapp_audio_async` into
`run_customer_agent` and on into `run_agent` and every tool it dispatches.
Touch: `backend/app.py:1489`, `5943`, `5354`, `5498`;
`backend/services/ai/agent.py:8219` and its call sites. Without this, nothing
below is expressible.

### Step 2 — Durable per-turn effect ledger (the actual fix)

Add a `TurnEffect` table with `UNIQUE(message_id, effect_key)`. Apply each
business effect in the **same transaction** as its ledger row, so a crash
either applies both or neither. Then guard each site:

- M-A `agent_tools.py:923-926` — an identical item on a retried message should
  be a no-op, not a sum. Prefer ledger-guarded merge over changing `+` to
  `max()`, because a genuine second message legitimately *does* add.
- M-B `order_executor.py:336` — record the applied delta against
  `message_id`; a repeat of the same message must not re-apply it.
- M-D `app.py:1625-1637` — store the inbound wamid on `Conversation` and make
  it unique. This also makes existing duplicate history detectable.

### Step 3 — Replace the process-local guard with a database lease

Add an owner token and a heartbeat that refreshes `updated_at` on an interval,
and take the claim row under `SELECT ... FOR UPDATE`. Change the staleness
test to use the heartbeat, not the claim timestamp, and size the timeout
against real worst-case turn latency plus queue depth. This closes
`CONFIRMED-2` and `CONFIRMED-6` together, and also removes the dependence on
the unknown process count (`UNCERTAIN-2`).

### Step 4 — Repair the claim block

- Make the stale branch `elif`-exclusive with the failed branch so `attempts`
  increments once per delivery (`CONFIRMED-4`). Consider surfacing
  `attempts >= N` as a duplicate-delivery alert, which requires this fix
  first.
- Keep the completed short-circuit as-is; it works.

### Step 5 — Correct the send/complete coupling

Decide explicitly what "completed" means. If a send failure should be
retried, the worker must honour the return value instead of discarding it —
but that must land **after** Step 2, or it will convert today's silent
reply-loss (`CONFIRMED-9`) into duplicate business effects. Prefer tracking
`effects_applied` and `reply_sent` as separate durable facts.

### Step 6 — Test against the real claim block

Replace or supplement `backend/test_whatsapp_idempotency.py` with tests that
invoke the actual `backend/app.py` claim code, including a genuine
two-process reclaim case, so `CONFIRMED-10` cannot recur.

### Explicitly not recommended

- Do not rely on `UNIQUE(WhatsAppMessage.message_id)` as a turn-level guard;
  `CONFIRMED-3` shows it cannot work.
- Do not rely on `WHATSAPP_IN_FLIGHT` alone; it is process-local by
  construction.
- Do not "fix" the send path in isolation from Step 2.

---

## Read-only verification

### Statement

No production source file, permanent test file, configuration file,
dependency manifest, or database was created, modified, or deleted. All
dynamic work ran from throwaway scripts in `/tmp/opencode/` against temporary
SQLite files outside the repository. The only artifact added by this task is
this report.

### Hashes of every file inspected

Recorded after the investigation to evidence that nothing was altered:

```
25414fd8ef6e11b7c572b8ccf237f1eda87dbf5d363c0ea2f61554749225dc4d  backend/app.py
aab9e418a38e8ffee3f4a2d463ae844996a38353926ca5882c940eaf8030a192  backend/models/whatsapp_message.py
2c2611eeac4441c74f7a93cae8d389a2e67f6641c10d90b6186fff73050ceff3  backend/models/conversation.py
c7560308fcb64e7daea2b12e328fb1a36d12f7155df76f3ae4d5660faf1e8e78  backend/models/payment.py
d772f95d7c63b7662618466c4eb73fd4849c994ef0c067076e58b1af6eacd6b1  backend/services/inventory.py
ced32b56b8fe58010448a452c59bfb3a7bd22242d0f3eef314ddcf91fc4d3bf4  backend/services/ai/agent.py
99c7b940e25a29f0346f65ad40e5fb7d5cacae6c42d5a8f87dbdb805afbdd893  backend/services/ai/agent_tools.py
0f7be002cb761c3e19dc2fd2f80457356b11f3b6d9d35165ed8e582987fc06cf  backend/services/ai/order_executor.py
985f7d0ebf31674f9b3548b910f03d289977c44b8cdbe7904b6cc8361159b97c  backend/services/ai/order_modifier.py
92c66efd451df28067f4222c8621d21019fa220cecd59ed2c95e2396952ce080  backend/services/customer_memory.py
f5a9adebf4a602fa70c8eb0ea470613911e42babf039d69b5aaad52e1915ff68  backend/services/ai/openai_provider.py
e73e377b7b86eb3058e5074442fefee602e596b6882e1c9f3523eb54126e185d  backend/test_whatsapp_idempotency.py
```

`backend/services/ai/agent.py` and `backend/services/ai/openai_provider.py`
match the D-02 and D-03 recorded baselines exactly, confirming that this
investigation did not disturb the completed D-03 work.

### Pre-existing report collision check

`OPENCODE_REPORTS/` was listed before writing; this report did not already
exist and no existing report was overwritten.

### Limitations of this verification

- Signatures, the executor, outbound HTTP, and the LLM were stubbed, so the
  reproductions exercise the real claim, lifecycle, and merge code but not the
  real network or model calls.
- The cross-process result uses separate OS processes against a shared SQLite
  file. The finding is structural — a process-local set cannot guard another
  process — and does not depend on SQLite-specific locking behaviour.
- Reclaim was forced by aging `updated_at` directly, which is precisely what
  the code does when a turn exceeds 10 minutes, rather than by waiting 10
  minutes of wall clock.
