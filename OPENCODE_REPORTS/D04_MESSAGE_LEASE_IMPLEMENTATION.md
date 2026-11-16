# D-04 — Database-Backed Message Lease: Implementation Report

**Scope:** D-04 only. Replace the process-local stale-ownership
assumption with durable, database-backed ownership of an inbound
WhatsApp message.

**Status: COMPLETE**, with one deployment precondition that cannot be
satisfied in this environment (PostgreSQL migration, section 11).

**Explicitly not touched:** `TurnEffect` semantics,
`create_order_preview` idempotency, `modify_pending_order`
idempotency, `add_item` idempotency, outbound send behaviour,
PayDunya/payment behaviour, inventory behaviour, D-01/D-03 provider
behaviour, general ordering architecture. No D-05 work was started.

---

## 1. The exact old race

Confirmed by `OPENCODE_REPORTS/TURN_LEVEL_IDEMPOTENCY_VERIFICATION.md`
(`CONFIRMED-2`, `CONFIRMED-6`, `CONFIRMED-4`).

Ownership was tracked in `WHATSAPP_IN_FLIGHT` (`backend/app.py:146`), a
plain `set()` guarded by a `Lock`. It is per-process. The only
cross-process signal was `updated_at` on the `whatsapp_messages` row,
and nothing wrote that column after the claim. The old claim logic:

```python
if durable_message.status == "processing":
    processing_age = now - durable_message.updated_at
    if processing_age <= timedelta(minutes=10):
        continue                      # refuse
    # ... else reclaim
```

`updated_at` was frozen at claim time, so:

1. **Cross-process steal.** Process A claims the wamid and is still
   mid-turn. Process B receives a redelivery, sees a row older than 10
   minutes, reclaims it and dispatches. Two workers, one message, both
   running the same turn concurrently.

2. **Queue wait burned the budget.** The timestamp was written *before*
   `WHATSAPP_EXECUTOR.submit(...)`, and the executor has only two
   workers (`backend/app.py:92-93`). A turn that merely sat in the queue
   could be declared stale before it started, so the "10 minutes"
   measured queue wait plus execution, not execution.

3. **No heartbeat.** A worker running for 11 real minutes was
   indistinguishable from a worker that had died. Nothing was tracking
   liveness at all.

4. **`attempts` double-counted.** The stale branch committed
   `attempts += 1`, then deliberately "continue[d] through the normal
   dispatch path" into the failed-retry block, which incremented
   again. One redelivery cost two attempts: `1 -> 3`.

The completed short-circuit and the failed-retry path both worked and
had to keep working.

---

## 2. The new ownership model

The existing `whatsapp_messages` row **is** the lease. No second
ownership table was added, because the row already exists, is already
unique on `message_id`, and is already consulted on every delivery.
Ownership and the message record must be able to change in the same
statement, and they cannot disagree if they are the same row.

```
status              processing | completed | failed
owner_token         unique per successful claim, NULL otherwise
lease_expires_at    now() + LEASE_DURATION, refreshed by heartbeat
```

`lease_expires_at` is a **deadline**, not a "last seen" stamp. The
reclaim rule is therefore one comparison with no arithmetic, and the
column stays indexable.

The reclaim rule, in full:

```
reclaim  <=>  status <> 'completed'
          AND ( status <> 'processing'
                OR lease_expires_at IS NULL
                OR lease_expires_at < now() )
```

`WHATSAPP_IN_FLIGHT` is kept as a best-effort same-process short
circuit that avoids one extra UPDATE. It is explicitly no longer the
authority, and the code says so.

---

## 3. Schema changes

Two nullable columns on the existing table:

| Column | Type | Null | Purpose |
|---|---|---|---|
| `owner_token` | `VARCHAR(64)` | yes | credential for the current worker |
| `owner_token` index | `ix_whatsapp_messages_owner_token` | — | keeps the conditional writes cheap |

`lease_expires_at` | `TIMESTAMP WITH TIME ZONE` | yes | durable lease deadline

PostgreSQL DDL implied by the model, verified against
`sqlalchemy.dialects.postgresql`:

```sql
owner_token VARCHAR(64),
lease_expires_at TIMESTAMP WITH TIME ZONE
```

`mark_completed()` and `mark_failed()` now clear `owner_token` and
`lease_expires_at`, so a terminal row carries no ownership and no
lease, and cannot be resurrected by a late heartbeat.

`is_lease_expired()` was added to the model for logging and tests. It
is **not** used by the claim, which decides in SQL, and a test asserts
the two agree.

---

## 4. Claim algorithm

`backend/services/whatsapp_lease.py` → `claim_whatsapp_message()`.

A single atomic compare-and-set, not a read-then-write:

```sql
UPDATE whatsapp_messages
   SET status        = 'processing',
       owner_token   = :new_token,
       lease_expires_at = :now + 600s,
       attempts      = attempts + 1,
       updated_at    = :now,
       error         = NULL
 WHERE message_id   = :id
   AND status      <> 'completed'
   AND ( status    <> 'processing'
         OR lease_expires_at IS NULL
         OR lease_expires_at < now() )
```

* `rowcount == 1` → this caller owns the message. Dispatch.
* `rowcount == 0` → the row is completed or live. Refuse. Re-read the
  status only to produce an accurate log line.
* Row absent → `INSERT` with `attempts = 1`. A concurrent insert that
  loses the unique constraint is refused, not retried.

**Why this closes the race.** The ownership decision and the write that
records it are one statement, so there is no window between "I checked"
and "I claimed". The row lock the UPDATE takes serialises competing
claimers. The reclaim decision uses the **server's** `now()` in the
WHERE clause, so app clock skew cannot cause a premature steal.

**Where the clock comes from.** The decision is the database's. The
deadline *value* is a bound parameter computed by the claiming app, and
a heartbeat rewrites it every 60 seconds, so bounded skew is absorbed
many times over. The old code was strictly worse: it compared an
app-side `now()` against a timestamp it had also written, and never
refreshed either.

**`attempts` fix.** The increment is part of the same statement, so it
happens exactly once per successful claim. A refused claim costs
nothing. The double-increment path is gone entirely: there is no longer
a stale branch that can fall through into a failed-retry block, because
both are now the same atomic statement.

---

## 5. Heartbeat algorithm

A daemon thread per active turn, started **inside the worker**, not in
the webhook.

```python
while not stop_event.wait(60):
    with app_context():
        if not heartbeat_lease(message_id, owner_token):
            ownership_lost = True
            return                      # nothing left to refresh
```

`heartbeat_lease()` is the same conditional UPDATE used by the terminal
writes:

```sql
UPDATE whatsapp_messages
   SET lease_expires_at = :now + 600s,
       updated_at       = :now
 WHERE message_id   = :id
   AND status      = 'processing'
   AND owner_token = :token
```

It returns `False` when the caller no longer owns the message. That is
the signal to stop, and the thread exits rather than hammering a row
somebody else now owns.

### Values, and why

| Value | Chosen | Reason |
|---|---|---|
| `LEASE_DURATION_SECONDS` | `600` | unchanged from the pre-existing 10 minute window, so the operational boundary does not move |
| `HEARTBEAT_INTERVAL_SECONDS` | `60` | nine consecutive missed beats are survivable before a live worker can be judged expired |

A turn is never assumed to finish inside 10 minutes. The lease is
refreshed for as long as the worker runs, however long that is. A test
asserts both constants, so a future edit cannot quietly shorten the
safety margin.

### No leak, no double heartbeat

One lease is held by a *chain* of nested helpers: the image worker
downloads and analyses, then calls the text worker, which calls the
agent. A registry keyed by `(message_id, owner_token)` with a reference
count gives exactly one thread for the whole chain:

* outermost worker → refcount 0→1, thread started
* nested text worker → refcount 1→2, joins the existing thread
* text worker finishes → refcount 2→1, thread keeps running
* outermost worker finishes → refcount 1→0, thread stopped and joined

The thread is a daemon, its `join` is bounded
(`max(5, interval)`), and the registry entry is removed on the way out.
`release_message_lease()` is idempotent and inert without a token, so
callers that never had one cannot crash.

`app_context_factory` is a parameter defaulting to the real app, so the
heartbeat thread can be pointed at a specific app in tests instead of
reaching for a hidden global.

---

## 6. Owner-token behaviour

`uuid4().hex`, regenerated on **every** successful claim.

* Two owners of the same wamid can never collide.
* An old token can never match a newer one, so ownership transfer is
  automatic: the token *is* the proof of tenure.

The token is minted by the claim and passed into the submitted worker,
so it is bound to one specific dispatch rather than looked up later.
The webhook passes it positionally to the image and audio workers and
as a keyword to the text worker; a test asserts the worker actually
receives the value that owns the row.

---

## 7. Reclaim behaviour

| Situation | Outcome |
|---|---|
| first delivery | `INSERT`, `attempts = 1` |
| `completed` | refused, `attempts` untouched |
| `processing`, lease fresh | refused, `attempts` untouched |
| `processing`, lease expired | reclaimed, `attempts += 1` |
| `processing`, `lease_expires_at IS NULL` | reclaimed, `attempts += 1` |
| `failed` | retried, `attempts += 1` |
| concurrent insert lost the unique constraint | refused, no dispatch |

`lease_expires_at IS NULL` on a `processing` row means a pre-D-04 build
wrote it, so no worker is refreshing any lease. Treating it as
reclaimable is the safe direction: it cannot lock a message forever.

Each outcome carries a reason string, so the webhook logs what actually
happened instead of guessing from a boolean.

`release_claim()` exists for one path: the claim succeeded, then the
same-process short circuit decided not to dispatch. Handing the claim
back clears the lease, so the refusal cannot block a genuine retry for
the rest of the lease window. It is ownership-checked like everything
else.

---

## 8. Completion and failure ownership checks

Both terminal writes are the same conditional UPDATE, with
`owner_token` and `status = 'processing'` in the WHERE clause:

```sql
UPDATE whatsapp_messages
   SET status = 'completed' | 'failed', ...
 WHERE message_id   = :id
   AND status      = 'processing'
   AND owner_token = :token
```

This is what makes the required sequence safe:

```
A claims the message
A starts processing
A stalls
B reclaims once the lease expires
B completes
A wakes up
```

A's late `complete_message()` / `fail_message()` match zero rows and
are refused. B's state is untouched. Requiring
`status = 'processing'` also makes terminal states final: a repeated
completion is a no-op, not a rewrite.

`WHATSAPP_IN_FLIGHT` is discarded **after** the terminal write, and the
heartbeat is released after that, so nothing is still refreshing a row
that is already done.

When a worker notices it lost its lease it logs a warning and says so
explicitly — the business turn is not aborted mid-flight, because
turn-level effects are already idempotent and killing a live LLM call is
the more dangerous failure.

---

## 9. Concurrency tests

`backend/test_whatsapp_message_lease.py` — 30 tests, all passing.

| # | Requirement | Test |
|---|---|---|
| 1 | same-process active worker cannot be reclaimed | `test_same_process_active_worker_cannot_be_reclaimed` |
| 2 | second process cannot reclaim a live heartbeat | `test_second_process_cannot_reclaim_a_live_heartbeat`, `test_webhook_does_not_redispatch_a_live_turn_to_a_second_process` |
| 3 | expired lease CAN be reclaimed | `test_expired_lease_can_be_reclaimed` |
| 4 | old owner cannot heartbeat after losing ownership | `test_old_owner_cannot_heartbeat_after_being_reclaimed`, `test_completed_row_rejects_a_heartbeat` |
| 5 | old owner cannot complete/fail a newer owner's turn | `test_old_owner_cannot_fail_a_new_owners_turn`, `test_old_owner_cannot_complete_a_new_owners_turn`, `test_failed_owner_cannot_overwrite_a_completed_turn`, `test_release_claim_cannot_clear_a_new_owners_lease` |
| 6 | attempts increments once per delivery | `test_attempts_increment_once_per_delivery`, `test_refused_deliveries_never_cost_an_attempt`, `test_racing_reclaims_of_one_expired_row_cost_one_attempt` |
| 7 | completed message remains a no-op | `test_completed_message_remains_a_no_op_on_redelivery`, `test_completed_message_survives_a_lease_expiry`, `test_webhook_does_not_redispatch_a_completed_message` |
| 8 | failed message remains retryable | `test_failed_message_remains_retryable`, `test_webhook_retries_a_failed_message` |
| 9 | heartbeat stops after terminal state, no leak | `test_heartbeat_refreshes_then_stops_without_leaking`, `test_heartbeat_thread_exits_when_ownership_is_lost`, `test_nested_holders_share_one_heartbeat`, `test_lease_helpers_are_inert_without_an_owner` |
| 10 | TurnEffect idempotency green | `test_turn_level_idempotency.py` — 42 passed |
| 11 | D-02 and D-03 green | `test_pending_order_empty_modify.py` — 9 passed; D-03 — 85 passed |
| 12 | genuine abandoned message recovers | `test_abandoned_worker_recovers_and_the_new_owner_completes`, `test_legacy_processing_row_without_a_lease_is_reclaimable`, `test_webhook_redelivers_once_the_lease_really_expires` |

Five of these drive the **real webhook handler**
(`app.whatsapp_webhook()`) with a recording executor, so they observe
which turns actually get dispatched — the same boundary at which the
old defect was visible. `simulate_new_process()` clears
`WHATSAPP_IN_FLIGHT` for a cross-process delivery, which is exactly
what a separate OS process gets and exactly why the durable lease was
necessary.

### Cross-worker test strategy, stated plainly

The default test database is SQLite **in-memory**, which SQLAlchemy
gives each thread its own private copy of. That cannot represent two
workers, and the task forbids faking a cross-process test with one
in-memory connection. The `lease_app` fixture therefore uses a
temporary **file-backed** SQLite database: one real database, one real
connection per thread, every competing worker a real OS thread. It
follows the existing `racing_app` pattern from
`test_turn_level_idempotency.py`.

The heartbeat tests inject the app context explicitly rather than
letting the thread reach for a global.

### Non-vacuity

The pre-D-04 claim algorithm was reimplemented in a throwaway pytest
plugin and the D-04 suite re-run against it:

| Build | Result |
|---|---|
| D-04 lease | **30 passed** |
| pre-D-04 claim restored | **24 failed, 6 passed** |

The headline case, `test_webhook_does_not_redispatch_a_live_turn_to_a_second_process`,
fails against the old algorithm with:

```
AssertionError: a live lease must survive a cross-process redelivery
```

That test ages the claim timestamp past the old 10 minute window while
the worker is still heartbeating, which is precisely the moment the old
build stole a live turn. `test_attempts_increment_once_per_delivery`
also fails against the old algorithm, reproducing the `1 -> 3` defect.

Separately, `test_webhook_redelivers_once_the_lease_really_expires`
asserts `attempts == 2` for one reclaimed delivery, and fails against
the old algorithm, which reached 3.

---

## 10. Migration

`backend/upgrade_whatsapp_message_lease_schema.py`, registered last in
`backend/run_production_migrations.py`.

**Idempotent.** Detects the columns with `information_schema`
inspection and only issues `ALTER TABLE ... ADD COLUMN` for what is
missing, so a second run is a no-op. `CREATE INDEX IF NOT EXISTS` for
the owner index. Verified by running the column-detection and DDL logic
twice against a copy of the pre-D-04 schema: pass 1 added both columns,
pass 2 added nothing.

**Non-destructive.** The migration only ever issues
`ALTER TABLE ADD COLUMN` and `CREATE INDEX`. It never deletes, updates
or rewrites a `whatsapp_messages` row. Verified against a pre-D-04
schema seeded with `processing`, `completed` and `failed` rows:

```
rows before: [('wamid-done','completed',1), ('wamid-fail','failed',2), ('wamid-live','processing',1)]
rows after:  [('wamid-done','completed',1), ('wamid-fail','failed',2), ('wamid-live','processing',1)]
```

It refuses to run against anything but PostgreSQL, refuses to run
without `DATABASE_URL`, and refuses to run if `whatsapp_messages` is
absent (pointing at `upgrade_whatsapp_message_schema.py`). All three
guards were exercised; each exits 1.

It ends by reporting how many `processing` rows carry a lease, so the
operator can see the pre-migration population explicitly.

### Deployment procedure

1. `python backend/run_production_migrations.py` — adds the two
   nullable columns and the index. No data is touched. Safe on a live
   database: `ADD COLUMN` with no default is a metadata-only change on
   PostgreSQL.
2. Deploy the new code. The new columns are already there, so no code
   path can fail on a missing column.
3. Expect any turn that was in flight at the moment of the swap to be
   redelivered once. A worker from the previous build holds no
   `owner_token`, so it cannot heartbeat and cannot write a terminal
   state; its row stays reclaimable and the redelivery is picked up.
   That is safe by construction: turn-level business effects are
   idempotent (see `TURN_LEVEL_IDEMPOTENCY_COMPLETION.md`).
4. Order matters only in the sense above. Running the migration first is
   recommended; the code does not require it, because the previous build
   simply ignores the new columns.

`init_db.py` and `migrate_to_postgres.py` use `db.create_all()` /
`metadata.create_all()`, so a **fresh** install gets the new columns
with no manual step.

---

## 11. PostgreSQL limitation

**No PostgreSQL server exists in this environment** (`pg_isready` and
`psql` are both absent; connecting to a PostgreSQL URL fails with
connection refused). Consequences, stated explicitly:

* The migration has **never been executed against a live PostgreSQL
  server.** Its guards, its column detection and its DDL were verified
  on the engine available here; the PostgreSQL path itself is unverified.
* The cross-worker tests run on file-backed SQLite, not PostgreSQL.

What is *not* in doubt, and why the local evidence transfers:

* The lease logic is a single conditional `UPDATE` whose `WHERE` clause
  decides ownership. That is atomic on both engines, and no SQLite-only
  construct is used — no `INSERT OR REPLACE`, no `PRAGMA`, no reliance
  on `sqlite3` locking.
* The reclaim comparison uses `now()` **server-side** in SQL, so on
  PostgreSQL it is `timestamptz` against `now()`: a genuine
  timestamptz comparison, with no Python-side string or tz
  normalisation involved.
* The model's PostgreSQL DDL was rendered and checked to match the
  migration's column types and index name exactly.

What would need re-verification against real PostgreSQL: the migration
end to end, and the four-thread claim race under genuine MVCC
concurrency rather than SQLite's file locking. Neither is expected to
behave differently, but neither has been observed.

**This migration is a hard deployment precondition.** The new code
reads and writes `owner_token` and `lease_expires_at` on every inbound
message; running it before the migration would fail those statements.

---

## 12. Validation

| Command | Result |
|---|---|
| `python -m compileall -q backend` | **COMPILE_OK** |
| `pytest backend/test_whatsapp_message_lease.py -q` (D-04) | **30 passed** |
| `pytest backend/test_turn_level_idempotency.py backend/test_whatsapp_idempotency.py -q` | **53 passed** |
| `pytest backend/test_pending_order_empty_modify.py -q` (D-02) | **9 passed**, 3 warnings |
| `pytest backend/test_provider_failover.py backend/test_provider_resilience.py -q` (D-03) | **85 passed** |
| `pytest backend -q --ignore=backend/test_openrouter.py` | **207 passed, 3 warnings** |

Full-suite baseline before D-04 was 177 passed; 177 + 30 new = 207.
The 3 warnings are the pre-existing `LegacyAPIWarning` from
`Query.get()` at `backend/services/ai/agent_tools.py:1405`.
`test_openrouter.py` remains excluded, per repository convention.

Every changed source file was read in full after editing:
`backend/app.py` (imports, both terminal-mark helpers, all three
workers, the webhook claim and dispatch block),
`backend/models/whatsapp_message.py`, the new
`backend/services/whatsapp_lease.py`, the new
`backend/upgrade_whatsapp_message_lease_schema.py`,
`backend/run_production_migrations.py`, and the new test file.

One incidental cleanup: `IntegrityError` became an unused import in
`app.py` when the old claim block was replaced, and was removed.

---

## 13. Remaining risks

1. **PostgreSQL is unverified** (section 11). The highest-value
   follow-up is running the migration and the four-thread race against
   a real server before production traffic.
2. **A stalled worker inside a live lease blocks its message for up to
   10 minutes after it dies.** The heartbeat cannot distinguish a hung
   process from a live one, so recovery still costs one lease window.
   This is strictly better than the old behaviour, which reclaimed
   live turns and never reclaimed reliably, but it is not instant.
   Shortening the window trades that against heartbeat tolerance.
3. **`heartbeat_lease()` returns `False` on a database error**, not only
   on genuine ownership loss. The worker stops refreshing and logs. It
   is the conservative direction (stop pretending to hold a lease you
   cannot prove), and the loss is logged as a warning.
4. **The app's clock still sets the deadline value**, even though the
   database decides reclaimability. A worker whose clock is far off
   writes a skewed deadline. The 60 s heartbeat and 600 s window absorb
   ordinary skew; a badly wrong clock would not be caught.
5. **Turn-level double execution is still possible in principle.** If a
   lease expires while a worker is genuinely alive (a long GC pause, a
   suspended VM, a database stall), B may reclaim and run the same
   turn. The lease makes that rare and bounded, and turn-level effects
   are idempotent, so the business consequence is a duplicated
   provider call rather than a corrupted order. Killing the old worker
   on observed lease loss would close it further, at the cost of
   aborting mid-flight; that was judged the more dangerous change and
   was not made.
6. **`attempts` has no retry limit and is not used for control flow.**
   No arbitrary cap was introduced, as required. It is now a reliable
   duplicate-delivery signal, which is worth alerting on.

---

## 14. Files changed

```
backend/models/whatsapp_message.py                  lease columns, ownership-aware terminal states
backend/services/whatsapp_lease.py                  NEW: claim / heartbeat / complete / fail
backend/app.py                                      claim, token threading, heartbeat, ownership checks
backend/upgrade_whatsapp_message_lease_schema.py    NEW: idempotent PostgreSQL migration
backend/run_production_migrations.py                register the new migration
backend/test_whatsapp_message_lease.py              NEW: 30 tests
```

No previous `OPENCODE_REPORTS` file was modified. No git command was
run.

**Final status: COMPLETE** — pending the PostgreSQL migration being run
during deployment, which is stated above as a hard precondition rather
than a caveat.
