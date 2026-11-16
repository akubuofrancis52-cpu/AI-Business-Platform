# PostgreSQL Test Sequence Defect — Fix Report

**Status: COMPLETE.** The complete backend suite now reaches
**207 passed, 0 failures** on PostgreSQL 18.6, up from 206/207.

**Scope:** test fixtures only. No production source was modified, and D-04
lease logic, TurnEffect/idempotency logic, payment, inventory, WhatsApp,
provider, and ordering code are all untouched.

**Authoritative context:** `OPENCODE_REPORTS/D04_POSTGRES_VERIFICATION.md`
section 8.

---

## 1. The defect

`test_turn_level_idempotency.py::test_first_delivery_applies_the_quantity_once`
failed on PostgreSQL with:

```
psycopg.errors.UniqueViolation: duplicate key value violates unique constraint "business_pkey"
DETAIL:  Key (id)=(2) already exists.
```

Two fixtures inserted `Business` rows with **hard-coded explicit primary
keys**:

| File | Old code |
|---|---|
| `test_order_pipeline.py:25-35` | `db.session.get(Business, 2)` … `Business(id=2, name="Test Restaurant", …)` |
| `test_recommendation_evaluation.py:14,32-42` | `BUSINESS_ID = 2` … `Business(id=BUSINESS_ID, name="Pytest Restaurant", …)` |

A whole-repository scan confirmed these were the **only** two such sites in
the test suite — no other model fixture anywhere assigns an explicit
primary key, and no other module-level `*_ID = <int>` constant exists.

### Why PostgreSQL exposed it and SQLite did not

An explicit primary key bypasses the sequence entirely, so
`business_id_seq.last_value` stops tracking `max(business.id)`:

```
=== OLD BEHAVIOUR (forced primary key) ===
  after Business(id=2)  [what the fixture used to do]   seq=1   max_id=2   DESYNCED
```

A later fixture that inserts `Business()` **without** an id asks the
sequence for the next value. The sequence is authoritative on PostgreSQL
and is non-transactional, so it hands back a number that already exists:

```
Key (id)=(2) already exists.
```

SQLite's `INTEGER PRIMARY KEY` — without `AUTOINCREMENT` — does not use a
sequence at all. It computes `max(rowid)+1` from the table contents at
insert time, so it **self-heals** after an explicit-id insert. The
identical fixture code is therefore correct under SQLite and broken under
PostgreSQL, which is why the defect survived a fully green SQLite suite.

After the fix the invariant `seq.last_value >= max(business.id)` holds at
every step, with the database allocating ids naturally:

```
  empty table                                  seq=1   max_id=0   in sync
  after test_order_pipeline   (id=1)           seq=1   max_id=1   in sync
  after test_recommendation   (id=2)           seq=2   max_id=2   in sync
  after a plain Business() insert (id=3)       seq=3   max_id=3   in sync
```

Alphabetical collection order placed both offending files before
`test_turn_level_idempotency.py`, which made the collision the default
outcome of a full-suite run rather than an intermittent flake.

---

## 2. Exact fixture changes

Two files changed. Both now let the database allocate the primary key and
capture the generated value.

### `backend/test_order_pipeline.py`

The `2` here was **load-bearing** — three sites consumed it — so it was
threaded through rather than merely deleted.

| # | Change |
|---|---|
| 1 | Added `BUSINESS_NAME = "Test Restaurant"` module constant, so the fixture can identify its row without a primary key. |
| 2 | `seed_order_pipeline_database()`: lookup changed from `db.session.get(Business, 2)` to `Business.query.filter_by(name=BUSINESS_NAME).first()`. Lookup by primary key is precisely what breaks once the id is not known in advance. |
| 3 | **Removed `id=2,`** from the `Business(...)` constructor. |
| 4 | `seed_order_pipeline_database()` now **returns `business.id`**. |
| 5 | Docstring extended to record why an explicit id must not be reintroduced. |
| 6 | The `setup_order_pipeline_database` autouse fixture now captures the id and `yield`s it, so tests can request it by name. Yield happens **after** the app context closes, preserving the previous setup-only lifecycle exactly. |
| 7 | `test_order_extraction_pipeline(message)` → `test_order_extraction_pipeline(message, setup_order_pipeline_database)`; `extract_order(business_id=2)` → `business_id=business_id`. |
| 8 | `test_contextual_modify_reaches_real_agent_path()` → takes the fixture parameter; `run_agent(business_id=2)` → `business_id=business_id`. |
| 9 | `assert captured["business_id"] == 2` → `== business_id`. The assertion is preserved in strength: it still verifies `run_agent` forwarded the intended business id, it just compares against the real id. |

Semantics preserved: the same business is reused across tests (now matched
by name), the same menu items are seeded, and every assertion still checks
the same property.

### `backend/test_recommendation_evaluation.py`

`BUSINESS_ID` is referenced **21 times**, so the surgical approach was to
keep the name and make it a binding that the seeder fills in.

| # | Change |
|---|---|
| 1 | `BUSINESS_ID = 2` → `BUSINESS_ID = None`, with a comment recording the original defect so it is not reintroduced. |
| 2 | Added `BUSINESS_NAME = "Pytest Restaurant"`. |
| 3 | `seed_recommendation_database()`: added `global BUSINESS_ID`. |
| 4 | Lookup changed from `Business.query.filter_by(id=BUSINESS_ID).first()` to `filter_by(name=BUSINESS_NAME).first()`. |
| 5 | **Removed `id=BUSINESS_ID,`** from the `Business(...)` constructor. |
| 6 | Added `BUSINESS_ID = business.id` immediately after the flush, **before** any menu/customer seeding, so all downstream reads resolve to the generated id. |

All 21 downstream `business_id=BUSINESS_ID` call sites are **unchanged** —
they read the module global, which now holds the real id. Verified that
`seed_recommendation_database()` is invoked at the top of
`test_recommendation_system()` before the first read.

### What was deliberately *not* done

* **No global sequence reset.** No `setval()`, no `ALTER SEQUENCE`, no
  `RESET IDENTITY`. The task asked to prefer letting PostgreSQL allocate
  ids naturally, and there is no existing fixture reason for a reset — the
  fixtures were the sole cause. A reset would have masked the defect rather
  than removed it, and would have to be re-applied every run.
* **No production code touched** to accommodate the tests.
* **No changes to** `conftest.py`, `test_turn_level_idempotency.py`,
  `test_whatsapp_message_lease.py`, or any other test.

---

## 3. Test results

All PostgreSQL runs used **`BOTIFY_TEST_DATABASE_URL`**, pointing at a
disposable PostgreSQL database. `DATABASE_URL` alone was deliberately not
relied on, because `backend/conftest.py:20-31` overwrites it — the exact
trap documented in `D04_POSTGRES_VERIFICATION.md` section 4A.

Server: PostgreSQL 18.6, `BOTIFY_TEST_DATABASE_URL` → database
`d04_pg_test`, freshly created for the final run.

### Focused (item 7)

| Suite | Result |
|---|---|
| `test_order_pipeline.py` | **7 passed** |
| `test_recommendation_evaluation.py` | **1 passed** |
| `test_turn_level_idempotency.py` | **42 passed** |

The third file is unmodified and passes standalone; its earlier full-suite
failure was pure ordering contamination.

### Complete backend suite on PostgreSQL (item 8)

```
207 passed, 3 warnings in 8.49s      exit 0
```

Run **5 times** end to end, all green — the fix is deterministic, not a
lucky ordering:

| Run | Result |
|---|---|
| 1 | 207 passed |
| 2 | 207 passed |
| 3 | 207 passed |
| 4 | 207 passed |
| 5 (authoritative, fresh database) | **207 passed** |

**Before: 206 passed, 1 failed. After: 207 passed, 0 failures.**

The 3 warnings are pre-existing and unrelated: `LegacyAPIWarning` from
`Query.get()` at `backend/services/ai/agent_tools.py:1405`.
`test_openrouter.py` remains excluded, as it is a live-network test.

### No SQLite regression

```
207 passed, 3 warnings in 9.87s
```

The default in-memory SQLite run is unchanged, confirming the fix is
engine-neutral and did not trade a PostgreSQL failure for a SQLite one.

### D-04 regression (item 10)

```
backend/test_whatsapp_message_lease.py    30 passed
```

D-04's lease/concurrency suite is unaffected.

### D-02 and D-03 (item 11)

| Suite | Result |
|---|---|
| D-02 `test_pending_order_empty_modify.py` | **9 passed** |
| D-03 `test_provider_failover.py` + `test_provider_resilience.py` | **85 passed** |

### TurnEffect / idempotency

```
test_turn_level_idempotency.py + test_whatsapp_idempotency.py    53 passed
```

### Compile (item 9)

```
python -m compileall -q backend        COMPILE_OK
```

---

## 4. Did production source change?

**No.** Verified by mtime, not by assertion:

| File | mtime | In this session? |
|---|---|---|
| `backend/app.py` | 18:56 | no |
| `backend/models/business.py` | 00:07 | no |
| `backend/models/whatsapp_message.py` | 18:44 | no |
| `backend/services/whatsapp_lease.py` | 18:51 | no |
| `backend/services/turn_idempotency.py` | 18:23 | no |
| `backend/upgrade_whatsapp_message_lease_schema.py` | 18:49 | no |
| `backend/run_production_migrations.py` | 18:49 | no |
| `backend/conftest.py` | 17:32 | no |
| `backend/seed_demo.py` | 00:07 | no |
| **`backend/test_order_pipeline.py`** | **19:36** | **yes — edited** |
| **`backend/test_recommendation_evaluation.py`** | **19:36** | **yes — edited** |

Every production file predates this session. Exactly two files were
modified, both tests. D-04 lease logic, TurnEffect/idempotency logic,
payment, inventory, WhatsApp, provider, and ordering code are all
byte-identical to their pre-task state.

This is also the right outcome on the merits: the defect was in the tests,
and production never assigned explicit `Business` ids — both production
`Business()` call sites (`app.py:2377`, `seed_demo.py:112`) omit `id` and
rely on the sequence, so the production sequence cannot desync this way.
Working around it in production code would have been wrong.

No git command was run: no `add` (and specifically no `git add -A` or
`git add .`), `commit`, `push`, `merge`, `rebase`, `cherry-pick`, `reset`,
`clean`, or `stash`.

---

## 5. Scope note

The fix was deliberately narrow — the two reported sites, plus a
repository-wide scan that confirmed no third site exists. It does not
address the broader class of engine-sensitive test fixtures, such as
assertions that depend on row ids being small or contiguous. Those are not
currently failing, and inventing fixes for them would be scope creep. Worth
knowing about, not worth changing under this task.

Also unaddressed, and still valid from the D-04 report:
`run_production_migrations.py` cannot bootstrap an empty database
(it requires `init_db.py` first). Unrelated to this defect, and no code was
changed for it.

---

## 6. Files changed

```
backend/test_order_pipeline.py              let the DB allocate Business.id; thread it to the tests
backend/test_recommendation_evaluation.py   let the DB allocate Business.id; fill BUSINESS_ID from it
```

Nothing else. No production source. No migrations. No conftest.

**Final result: the complete backend suite reaches 207 passed / 0 failures
on PostgreSQL 18.6, with D-04, D-02, D-03 and TurnEffect all green, SQLite
unchanged, and compileall clean.**
