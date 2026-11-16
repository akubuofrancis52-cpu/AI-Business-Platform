# D-04 — PostgreSQL Deployment Verification

**Scope:** verify the completed D-04 message-lease implementation against a
real PostgreSQL server, per `D04_MESSAGE_LEASE_IMPLEMENTATION.md`.

**Final status: PARTIAL**

Every technical check passed against a genuine PostgreSQL 18.6 server, with
one exception that is a **pre-existing test-fixture defect, unrelated to
D-04** (section 8). The status is PARTIAL rather than VERIFIED for a single
reason, stated up front in section 1: **this environment has no deployment
database and no `DATABASE_URL`**, so nothing could be verified against the
actual production instance or its credentials.

**Read-only compliance.** No source file, test, or migration was modified.
`find -newermt` over the repository returns **zero** files changed during
this session. No git command was run. The only file written inside the
repository is this report. All provisioning and scratch work lived in
`/tmp/opencode/pg/`.

---

## 1. PostgreSQL connection — the reason for PARTIAL

Requirement 1 asked me to confirm `DATABASE_URL` points at the intended
PostgreSQL environment. It cannot, because there is no such environment
here. Measured, not assumed:

| Probe | Result |
|---|---|
| `DATABASE_URL` | **unset** |
| `BOTIFY_TEST_DATABASE_URL`, `BOTIFY_PRODUCTION_DATABASE_URL`, `POSTGRES_URL` | unset |
| `PGHOST` / `PGPORT` / `PGDATABASE` / `PGUSER` | unset |
| `.env` / `*.env` anywhere in the repo | none |
| `docker-compose*.yml`, `Dockerfile`, CI yml, `Procfile` | none |
| `psql`, `postgres`, `pg_isready`, `initdb`, `pg_ctl` on PATH | absent |
| `/usr/lib/postgresql`, `/var/lib/postgresql` | absent |
| TCP listener on 5432 / 5433 | none |
| `/var/run/postgresql`, `/tmp/.s.PGSQL.*` | absent |

There is no deployment database to point at, and no credentials for one.
Rather than stop at that, I provisioned a **real** PostgreSQL server so the
implementation could be genuinely exercised instead of merely re-asserted.

### What was provisioned (throwaway, local, disposable)

System packages were unavailable (not root, `apt` lists unwritable), so the
official Ubuntu `postgresql-18` Debian packages were downloaded and
extracted into `/tmp`, and the four missing shared libraries
(`libnuma1`, `libicu78`, `liburing2`, `libpq5`) with them. The server runs
unprivileged on `127.0.0.1:55432` from a scratch data directory. It is a
**genuine PostgreSQL server**, not an emulator, shim, or PGlite/WASM
substitute — `pglite` was explicitly rejected for this reason, since it
offers no TCP, no multi-connection MVCC, and so cannot host the races under
test.

```
PostgreSQL 18.6 (Ubuntu 18.6-0ubuntu0.26.04.1), x86_64-pc-linux-gnu, gcc 15.2.0
```

Two databases, deliberately separated:

| Database | Role |
|---|---|
| `d04verify` | **production-shaped**: the real migration target, holding a genuine pre-D-04 schema plus seeded live rows |
| `d04_pg_test` | **disposable**: pytest target, wiped by `conftest.py` teardown |

The separation is not cosmetic. `backend/conftest.py:90` calls `db.drop_all()`
at session teardown, so pointing the test suite at `d04verify` would have
destroyed the very schema under verification.

Credentials: a dedicated least-privilege role `d04verify` with a
24-character random password generated from `/dev/urandom`, stored `0600` and
passed only via environment / `PGPASSWORD` — never as a command-line
argument, never echoed. It was confirmed to hold **no** `CREATEDB` privilege,
and `ALTER SYSTEM` / `pg_reload_conf()` were correctly **denied** to it. The
D-04 migration therefore succeeded without superuser rights, which is a
positive deployment finding. The password appears in no log, no report, and
no repository file.

**What this does not establish:** that the schema, migration, or lease logic
behave correctly against the *real* production database, with production
data volume, production extensions, production locale/collation, production
timezone, and production connection limits. Those remain unverified.

---

## 2. Migration result

`python backend/run_production_migrations.py` — **exit 0**.

The full documented chain ran in order against real PostgreSQL, each step
reporting `postgresql` as the backend:

```
>>> Running upgrade_payment_schema.py            ✓
>>> Running upgrade_whatsapp_message_schema.py   ✓
>>> Running upgrade_turn_effect_schema.py        ✓
>>> Running upgrade_whatsapp_message_lease_schema.py  ✓
✓ ALL PRODUCTION MIGRATIONS COMPLETED
```

The D-04 step, verbatim from its own output:

```
Adding 2 column(s) to whatsapp_messages: owner_token, lease_expires_at
  ✓ owner_token added
  ✓ lease_expires_at added
Creating owner_token index...
  ✓ ix_whatsapp_messages_owner_token created
Rows left in status='processing': 1 (with lease: 0, with owner: 0)
```

### Prerequisite finding

The first attempt failed, and the reason is worth recording:

```
upgrade_payment_schema.py     -> ERROR: payment table does not exist.
upgrade_turn_effect_schema.py -> ERROR: conversation table does not exist.
```

These migrations are **incremental upgrades, not bootstrap scripts**. They
assume the base schema already exists. A genuinely fresh database must be
initialised with `backend/init_db.py` (`db.create_all()`, 4 lines) first.
`run_production_migrations.py` run against a completely empty database will
abort at step 1. On an existing production database, where the tables are
already present, this is a non-issue — but it is a sharp edge for anyone
reconstructing an environment from scratch, and it is undocumented in the
D-04 report.

### Idempotency, proven on real PostgreSQL

The command was run **three times** against the same database:

| Run | Result | Lease columns | Index |
|---|---|---|---|
| 1 | exit 0 — added both columns + index | created | created |
| 2 | exit 0 — `Lease columns already present` / `ix_... already exists` | unchanged | unchanged |
| 3 | exit 0 — same, from a pristine row baseline | unchanged | unchanged |

No `ADD COLUMN` or `CREATE INDEX` was issued on runs 2 and 3, and the row
checksum was identical before and after run 3. The idempotency claim in the
D-04 report is now confirmed against a real engine rather than inferred from
SQLite.

---

## 3. Schema verification

Verified with `information_schema` and `pg_indexes` directly, independently
of the migration's own self-reporting.

| Requirement | Result |
|---|---|
| `owner_token` exists | **YES** |
| `lease_expires_at` exists | **YES** |
| `ix_whatsapp_messages_owner_token` exists | **YES** |

Exact PostgreSQL types:

```
lease_expires_at | timestamp with time zone | nullable=YES
owner_token      | character varying(64)   | nullable=YES

ix_whatsapp_messages_owner_token :: CREATE INDEX ix_whatsapp_messages_owner_token
    ON public.whatsapp_messages USING btree (owner_token)
```

These match the D-04 report's claimed DDL exactly. The column is
nullable and carries no default, so the migration was metadata-only — no
table rewrite, no row locking on a live table. `lease_expires_at` is a true
`timestamptz`; its stored value renders with a real offset
(`+01:00`, session `TimeZone=Africa/Lagos`), confirming timezone-aware
storage rather than naive timestamps.

### Existing rows remain intact

Three rows were seeded representing the three statuses the D-04 reclaim rule
treats differently (`completed`, `failed`, `processing`), then a full
9-column snapshot was taken before the migration and compared after.

```
md5 before : 5e58273b918575e722b8971052c5c503
md5 after  : 5e58273b918575e722b8971052c5c503
diff       : empty (byte-for-byte identical)
```

All 3 rows, all 9 original columns, unchanged. Both new columns are `NULL`
on all 3 rows — nothing was backfilled, consistent with the report's claim
that the migration only ever issues `ADD COLUMN` and `CREATE INDEX`.

**One honest caveat on this number.** Later in the run (section 6, check 8)
my behavioural script deliberately claimed the `processing` row to prove
pre-D-04 rows are reclaimable, which legitimately moved that row's
`attempts` from 1 to 2 and touched `updated_at`; the checksum moved from
`5e58…` to `e1af…`. That was my test action, not the migration. I restored
the row to its seeded values, re-took the baseline, and re-ran the migration
a third time: `5e58…` before and `5e58…` after. The `completed` and `failed`
rows were never touched at any point.

---

## 4. Concurrency tests against PostgreSQL

### A trap worth documenting

The D-04 suite's `lease_app` fixture already supports PostgreSQL — it uses
the real application database whenever `DATABASE_URL` is not `sqlite`. So
the obvious approach, setting `DATABASE_URL` to PostgreSQL, **does not work**,
and fails silently:

`backend/conftest.py:20-31` overwrites `DATABASE_URL` with
`BOTIFY_TEST_DATABASE_URL`, defaulting to `sqlite:///:memory:`. Setting
`DATABASE_URL` alone left the fixture on SQLite. The suite reported
**30 passed** — green, and entirely fictional as PostgreSQL evidence.

I caught this only because I checked the server's own statement log and
found **zero** lease statements. Had I trusted the green run, this report
would have claimed PostgreSQL verification that never happened. The correct
variable is `BOTIFY_TEST_DATABASE_URL`, pointing at a dedicated database.

### Proof the suite really used PostgreSQL

With `log_statement=all` on the server, one D-04 run produced **9,200 log
lines**. Bucketing every `UPDATE whatsapp_messages` statement that reached
PostgreSQL, by its WHERE clause:

| n | Statement | Ownership predicate |
|---|---|---|
| 61 | `SET status=…, attempts=(whatsapp_messages.attempts + 1), owner_token=…, lease_expires_at=…` | `status != 'completed' AND (status != 'processing' OR lease_expires_at IS NULL OR lease_expires_at < now())` |
| 12 | `SET status=…, completed_at=…, error=…, owner_token=…, lease_expires_at=…` | `status = $ AND owner_token = $` |
| 9 | `SET updated_at=…, lease_expires_at=…` | `status = $ AND owner_token = $` |
| 16 | `SET updated_at=…` (test row setup) | no lease predicate |
| 84 | `INSERT INTO whatsapp_messages (…, owner_token, lease_expires_at)` | first-delivery claim |
| 0 | WHERE-less full-row updates | — |

Also: 224 distinct 32-hex `owner_token` bindings, 385 `::TIMESTAMP WITH TIME
ZONE` casts, **0** SQLite artifacts, **0** `ERROR` entries, **0** deadlocks,
**0** duplicate-key errors.

The atomic compare-and-set, exactly as PostgreSQL received it:

```sql
UPDATE whatsapp_messages
   SET status=$1, attempts=(whatsapp_messages.attempts + $2::INTEGER),
       updated_at=$3::TIMESTAMP WITH TIME ZONE, error=$4,
       owner_token=$5, lease_expires_at=$6::TIMESTAMP WITH TIME ZONE
 WHERE message_id = $7
   AND status != $8
   AND (status != $9
        OR lease_expires_at IS NULL
        OR lease_expires_at < now())
```

Bind parameters from a real execution — note the reclaim decision is the
**server's** `now()`, and the 600-second window is exact:

```
$1='processing'  $2='1'  $3='2026-09-27 19:21:39.055186+01'
$5='870958a94a5a4260a1902b3cb0a62749'
$6='2026-09-27 19:31:39.055186+01'      → window = 600.000000s
$7='wamid-live-same'  $8='completed'  $9='processing'
```

The ownership-fenced terminal write — note it **clears** `owner_token` and
`lease_expires_at`, exactly as reported:

```sql
UPDATE whatsapp_messages
   SET status=$1, updated_at=$2, completed_at=$3, error=$4,
       owner_token=$5, lease_expires_at=$6
 WHERE message_id=$7 AND status=$8 AND owner_token=$9
```

### Suite results on PostgreSQL

```
backend/test_whatsapp_message_lease.py   30 passed   7.85s
```

### Behavioural verification of the six required scenarios

Beyond the suite, a standalone script exercised the six required behaviours
directly against the **migrated** `d04verify` database, asserting the durable
row through a fresh session each time so no identity-map copy could hide a
write:

```
TOTAL: 43 checks, 43 passed, 0 failed
```

| # | Required behaviour | Result | Evidence |
|---|---|---|---|
| 1 | live lease **cannot** be reclaimed | **PASS** | 2nd claim `rejected_live_lease`; still refused after a successful heartbeat; `owner_token` and `attempts=1` unchanged |
| 2 | expired lease **can** be reclaimed | **PASS** | `reclaimed_expired_lease`; new token ≠ old; `attempts` 1→2 |
| 3 | competing reclaimers yield **one** owner | **PASS** | **12 threads** on one expired row: 1 winner, 11 refused; `attempts`=2, *not* 13 |
| 4 | old owner **cannot** heartbeat | **PASS** | old token → `False`; new token → `True` |
| 5 | old owner **cannot** complete/fail the newer owner | **PASS** | old `complete_message` → `False`, old `fail_message` → `False`; row stayed `processing`/owned by the new owner; new owner's completion accepted; repeat completion a no-op |
| 6 | `attempts` increments **once** | **PASS** | 1 delivery → 1; 5 further live-lease deliveries → still 1; 1 expired redelivery → 2 exactly |

Check 3 is the one that matters most and it deserves emphasis. The old
implementation's signature defect was that a single expired redelivery drove
`attempts` from 1 to 3. Under **12 concurrent** reclaimers on real PostgreSQL
MVCC at `READ COMMITTED`, the count reached **2** — one increment for one
delivery, with the other 11 racers costing nothing. The old code reached
1 + 12 under the same race.

Two PostgreSQL-specific properties were confirmed directly, since they are
the ones SQLite cannot speak to:

```
pg_typeof(lease_expires_at)          = timestamp with time zone
PostgreSQL's own now() sees lease live = true
server-measured lease window          = 600.005s
session TimeZone                      = Africa/Lagos   (non-UTC, so tz-awareness is real)
isolation level                       = read committed
```

Finally, upgrade safety: the pre-migration `processing` row with
`lease_expires_at IS NULL` **is** reclaimable
(`reclaimed_expired_lease`), confirming a row orphaned by the previous build
is not locked forever, then released back to `NULL` for repeat inspection.

---

## 5. Regression results

All run against real PostgreSQL 18.6.

| Suite | SQLite | PostgreSQL 18.6 |
|---|---|---|
| D-04 lease/concurrency | 30 passed | **30 passed** |
| TurnEffect + idempotency | 53 passed | **53 passed** |
| D-02 `test_pending_order_empty_modify.py` | 9 passed | **9 passed** |
| D-03 failover + resilience | 85 passed | **85 passed** |
| **Full suite** (excl. `test_openrouter.py`) | **207 passed** | **206 passed, 1 failed** |

Every D-04, TurnEffect, D-02 and D-03 test is green on PostgreSQL. The
single full-suite failure is dissected in section 8.

---

## 6. Row-integrity statement, restated

Final state of the migrated database:

```
tables = 17
whatsapp_messages rows = 3   (exactly the 3 seeded rows; no test residue)
lease columns = 2
owner index = 1
pristine row md5 = 5e58273b918575e722b8971052c5c503   (== pre-migration baseline)
```

`wamid_PGVERIFY_*` rows created by the behavioural script: **0** left behind.
The test suite's own rows were confined to the disposable `d04_pg_test`
database, which `conftest.py` drops at teardown by design.

---

## 7. No secrets disclosed

Requirement 7. Verified, not just intended:

* The 24-char role password appears in **no** log, **no** report, and **no**
  repository file (`grep -rl` over the repo excluding `.venv` → empty).
* It was passed only via `PGPASSWORD` / environment, never as an argv
  element, so it is absent from the process table and the server log.
* All `DATABASE_URL` renderings printed anywhere in this session went
  through `urlsplit`, which prints `password: SET (redacted)`.
* The throwaway server logs were grep-checked for the literal secret and
  found clean; `pg.log` was deleted outright.
* It survives in exactly one place by design: the `0600` credentials file
  inside `/tmp/opencode/pg/`, which is outside the repository and disposable.
* Host, port, database and role name are **not** secret and are reported.

---

## 8. The one failure — pre-existing, and not D-04

```
FAILED backend/test_turn_level_idempotency.py::test_first_delivery_applies_the_quantity_once
psycopg.errors.UniqueViolation: duplicate key value violates unique constraint "business_pkey"
DETAIL:  Key (id)=(2) already exists.
```

Deterministic: reproduced on 3 of 3 full-suite runs. The same test passes
in isolation (1 passed) and with its own file (42 passed).

**It is not D-04.** Three independent proofs:

1. The full suite with the entire D-04 file excluded still fails identically
   — `1 failed, 176 passed`.
2. The failing statement is `INSERT INTO business (...)` — the migration
   never touches the `business` table, and D-04 owns no `business` code.
3. D-04's own 30 tests, plus TurnEffect (53), D-02 (9) and D-03 (85), are
   all green on PostgreSQL.

**Root cause.** `test_order_pipeline.py:29` and
`test_recommendation_evaluation.py:36` (with `BUSINESS_ID = 2` at line 14)
insert `Business` rows with **hard-coded explicit primary keys**. Explicit
ids bypass the sequence, so `business_id_seq` falls behind `max(business.id)`.
`test_turn_level_idempotency.py`'s `_seed_business_and_menu()` then inserts a
`Business` *without* an explicit id, the sequence hands out `2`, and
`Key (id)=(2) already exists` fires. Alphabetical file order places both
offending files before `test_turn_level_idempotency.py`, so the collision is
the default outcome.

Confirmed by causation: excluding just those two files makes the full suite
**199 passed, 0 failed** on PostgreSQL.

**Why SQLite never showed it.** A SQLite `INTEGER PRIMARY KEY` without
`AUTOINCREMENT` picks `max(rowid)+1` at insert time and is fully
transactional, so it self-heals after explicit-id inserts. A PostgreSQL
sequence does neither: it is independent of table contents and does not roll
back. This is a genuine engine-semantics difference, and the SQLite suite
was structurally incapable of exposing it.

**Production impact: none.** Both production `Business()` call sites
(`app.py:2377`, `seed_demo.py:112`) omit `id` and rely on the sequence, so
the production sequence stays consistent. This is a test-fixture defect only.

**Not fixed, deliberately.** The task is read-only. The fix is a one-line
change to those two test files — drop the explicit `id=` and read the
generated one back, or `setval()` the sequence after seeding. It should not
be worked around by editing production code.

---

## 9. Limitations

1. **No deployment database, no credentials.** The single reason for PARTIAL.
   Nothing here proves behaviour against the real production instance, its
   data volume, its extensions, its locale/collation, its timezone, or its
   connection limits. To close this, re-run section 4's script and section 5
   with `BOTIFY_TEST_DATABASE_URL` pointed at a PostgreSQL staging mirror.
2. **Not the production PostgreSQL version.** Verified on 18.6. If production
   is older, the `ADD COLUMN` and `CREATE INDEX IF NOT EXISTS` paths are
   long-stable, but the version has not been observed on the real target.
3. **A fresh server is not a restored backup.** No production row volume, no
   long-lived transactions, no autovacuum pressure, no replication, and no
   concurrent real traffic. `ALTER TABLE` took sub-millisecond timings here;
   on a large live table it will block, and the migration's "metadata-only"
   claim is reasoned, not measured at scale.
4. **One full-suite test fails on PostgreSQL** for the pre-existing fixture
   reason in section 8. D-04 is not implicated, but the suite is not fully
   green on PostgreSQL until that fixture is corrected.
5. **Bootstrap ordering is undocumented.** `run_production_migrations.py`
   cannot initialise an empty database (section 2).
6. **The 12-thread race is one run.** It passed decisively (1 winner, 11
   refusals, exactly one increment), but a single trial of one shape is not
   a substitute for a sustained soak.
7. **Throwaway infrastructure.** The server, role and databases live in
   `/tmp` and are gone on reboot. Nothing was provisioned outside `/tmp`;
   the system package database was left untouched (no root, no successful
   `apt` install).

---

## 10. Recommendation

D-04's PostgreSQL verification is **substantively complete**: the migration
runs clean and is idempotent on a real engine, the schema and index match the
specification exactly, existing rows are provably untouched, the lease
decisions are made by the database's own clock on a true `timestamptz`
column, and all six required concurrency behaviours — including a 12-way
contested reclaim — hold under real MVCC. The `attempts` defect is confirmed
fixed at the database level.

Before production, two things are worth doing, neither blocking D-04:

1. Re-run this verification against a PostgreSQL mirror of production, at
   the production version, to convert PARTIAL to VERIFIED.
2. Fix the explicit-`id` seed in `test_order_pipeline.py` and
   `test_recommendation_evaluation.py` so the suite is green on PostgreSQL.

---

## 11. Evidence index

| Section | Evidence |
|---|---|
| 1 | environment probes; PostgreSQL 18.6 banner; role/database inventory |
| 2 | `run_production_migrations.py` output, 3 runs, exit 0 |
| 3 | `information_schema` / `pg_indexes`; md5 `5e58…` → `5e58…` |
| 4 | 9,200-line server statement log; bucketed statement census; bind parameters; `43/43` checks |
| 5 | per-suite pass counts on SQLite and PostgreSQL |
| 6 | final database state |
| 7 | `grep -rl` secret sweep |
| 8 | `UniqueViolation` traceback; `Key (id)=(2)`; explicit-`id` sources; 199-passed control run |
| 9 | limitations |

**Final status: PARTIAL** — all technical verification passed against real
PostgreSQL 18.6; the deployment database and its credentials were not
available in this environment, and one pre-existing, non-D-04 test-fixture
defect leaves the full suite at 206/207 on PostgreSQL.
