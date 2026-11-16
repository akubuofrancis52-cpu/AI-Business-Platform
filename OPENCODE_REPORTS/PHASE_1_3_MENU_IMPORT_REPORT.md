# Phase 1.3 — Menu Import: verification report

Resumed at STEP 13. Everything before it — extraction, normalisation,
preview, review, duplicates, publish, history, tenant isolation and file
security — was already in the tree and was not rebuilt. This report
covers what STEP 13 found and changed.

    focused suite        114 passed   (SQLite and PostgreSQL)
    mutation verification 20 mutations, 19 caught, 1 unreachable
    migration            44 checks    (fresh + upgrade, both backends)
    full suite          1241 passed, 4 skipped, 0 failed

Nothing was deployed. Nothing was committed. Phase 1.1 and Phase 1.2 are
untouched except for the additive Phase 1.3 entries that were already
present in `conftest.py`, `run_production_migrations.py` and
`test_production_migration_fresh_db.py`.

---

## STEP 13a — focused tests

`test_menu_import.py` was at 105 tests with 5 failures. Three were
implementation gaps and two were defects in the tests themselves.

### 1. A headerless file could not be read at all (implementation)

`guess_mapping_from_rows` scored every column against every field and
accepted a field only when exactly one column claimed it. A file with
no header and the columns `name, category, price` failed that test for
both `name` and `category`, because both columns look like labels — so
nothing was mapped, and a perfectly ordinary export was refused with
"the columns in that file could not be identified".

The function is now two stages, and the stages answer different
questions:

  * What does this column *contain*? A column whose cells are mostly
    prices is the price. A column whose cells are availability words is
    the availability. A column whose cells are prose is the
    description. These are decided by the data.
  * What are the columns that are left? They are labels, and order
    decides: the first remaining label column is the name, the second
    is the category.

That ordering is an assumption about a file that declared nothing, so
it is written down in the docstring rather than left implicit: a menu
puts the product before its category and its price after both, and
everything it produces is a proposal the owner reads before anything is
written. A file with no price column, no label column, or a first row
that is really a heading is still refused, and the owner is asked for a
header row.

The rewrite also removed a dead statement that could never have done
anything: the old tail loop popped *column indexes* out of a dict keyed
by *field names*.

### 2. Correcting an invalid row left it invalid forever (implementation)

`_revalidate_row` passed the row's current classification into
`classify_against_menu`, which returns the proposal unchanged when it
finds no match. A row that had been INVALID for a missing name was
given a name, validated, and then handed straight back to itself still
marked INVALID — so it could never be approved, and the owner's fix
appeared to do nothing.

The classification is now recomputed from the same base
`build_proposal` derives (AMBIGUOUS if something is still uncertain,
otherwise ADDED) and refined against the menu from there.
`matched_menu_id` also starts empty, so a rename that no longer matches
anything stops pointing at the item it used to match.

### 3. An approved row that stopped publishing was dropped silently
(implementation)

`publish_import` published the rows that qualified and said nothing
about the ones that did not. A row approved and then invalidated behind
the owner's back — a concurrent edit, for instance — vanished from the
result with no error anywhere, and the batch reported success.

Approved rows that no longer qualify are now reported with the reason,
in `batch.error` and in the returned `refused` list. If *nothing* can
publish because every approved row has fallen out, the refusal names
them instead of the generic "approve at least one row".

### 4. Two tests were wrong, not the code

  * `test_an_unmappable_file_is_refused_with_advice` passed **bytes**
    into `_csv_bytes`, which encodes text. It raised `AttributeError`
    inside the test and never exercised the refusal.
  * `test_spelling_differences_still_match` seeded "Crème Brûlée" in
    category `Mains` and then imported it into `Desserts`. That is a
    different dish in a different section, and the implementation
    correctly reported CHANGED — `test_a_different_price_is_reported_as_a_change`
    depends on exactly that distinction. The seed now matches the
    file, so the only difference is the spelling and the test measures
    what its docstring says.

**114 passed** after the fixes (105 + 9 new tests, below).

---

## STEP 13b — mutation and security verification

Passing tests prove nothing unless they would have failed. Twenty
deliberate defects were injected one at a time into `service.py`,
`app.py` and `models/menu_import_row.py`, the focused suite was run,
and the originals were restored and checksummed after every run. The
harness lives outside the repository: it is a verification tool, not
product code.

| # | mutation | result |
|---|----------|--------|
| 1 | generated-filename guard removed from `stored_path` | caught |
| 2 | path-containment check removed from `stored_path` | **survived** |
| 3 | client filename trusted for storage | caught (53 failures) |
| 4 | import storage moved under `static/` | caught |
| 5 | declared extension trusted for type | caught |
| 6 | upload size limit disabled | caught |
| 7 | tenant scope removed from `get_row` | caught (after test 1 below) |
| 8 | `is_publishable` ignores approval | caught (after test 2 below) |
| 9 | `is_publishable` ignores `validation_error` | caught (after test 3) |
| 10 | `is_publishable` ignores `intent` | caught (after test 4) |
| 11 | tenant scope removed from the batch lookup | caught |
| 12 | publish ignores approval entirely | caught |
| 13 | tenant scope removed from publish's row query | caught (after test 5) |
| 14 | refused rows silently skipped | caught |
| 15 | publish bypasses the menu service | caught (10 failures) |
| 16 | duplicate key stops folding accents | caught |
| 17 | duplicate matching disabled | caught |
| 18 | ambiguous price resolved silently | caught |
| 19 | stale classification kept after an edit | caught |
| 20 | intent refusal removed from approval | caught |

19 of 20 caught. Eight were caught only after the tests below were
written; they were genuine holes, not artefacts.

### The one survivor

Mutation 2 removes the second guard in `stored_path`:

    if os.path.dirname(candidate) != directory:
        return None

It survives because it is unreachable, not because it is untested: the
first guard accepts only `[0-9a-f]{32}\.[a-z0-9]{2,5}`, a name with no
separator and no dot segment, so the candidate's parent is always the
tenant directory. There is no name that reaches the containment check
and fails it. It is kept because it is cheap and it is the guard that
would still hold if the filename format ever loosened — and mutation 1
proves that removing *that* one is caught immediately.

### Nine tests added

  1–6. `is_publishable` asserted directly, rather than only through the
     routes. A complete approved row publishes; a pending row, a
     rejected row, a row with no intent, a row with a validation error,
     and a row missing a name or a price do not. The route tests only
     ever exercise the conditions that happen to hold on the way
     through, so a gate that quietly ignored one of its own conditions
     passed all of them.
  7. A duplicate row cannot be approved without the owner saying
     whether to add a copy or change the live item — and publishing
     afterwards writes nothing. (Approving such a row with no intent
     already refused, on the `intent not in (ADD, CHANGE)` check; the
     comment in `set_row_action` now says where the refusal actually
     lives, and mutation 20 proves the test bites.)
  8. `get_row` for a row that exists, under a business that does not own
     it, resolves to nothing — the service-level guard tested at the
     service level.
  9. A row carrying another business's id, attached to this tenant's
     batch, is not published by this tenant. The scoping is the row's,
     not only the batch's.

### One latent fragility removed

`TestPublish._approve_all` was called with a hardcoded `import_id=1`.
That passes on a fresh SQLite file and fails on any database where the
sequence has moved — which is exactly what happened when the suite was
run against PostgreSQL: six publish tests failed with 404s because they
were addressing a batch that did not exist. The helper now resolves the
tenant's newest batch. The suite is database-agnostic as a result.

---

## STEP 13c — migration, fresh and upgrade

Verified against a real PostgreSQL 18.6 (throwaway cluster) and against
SQLite, not by reading the script. 44 checks, all passing.

**Fresh, both backends.** The whole migration plan was run twice against
an empty database — the shape Railway provisions. Both tables exist,
every mapped column is present, both indexes exist, and each row
belongs to its batch (`menu_imports(id)`) and to a business
(`business(id)`).

**Upgrade, both backends.** A pre-1.3 deployment was built by running
every earlier migration, dropping the two import tables, and then
seeding real legacy rows through the application's own models: a user, a
business, two menu items, a category, an order and an order line. The
Phase 1.3 migration was then run, and run again.

  * the legacy `menu` rows are unchanged, value for value
  * the legacy `order_items` rows are unchanged
  * both tables and both indexes appear
  * the second run reports "already exists" and changes nothing
  * no column was added to `menu`

That last point is the design of Phase 1.3 stated as a check: an import
stages proposals, and only an approved publish through
`services.menu.service` writes to `menu`, so the migration has no
reason to touch it.

The repository's own deployment-path test also passes against a real
PostgreSQL: `test_production_migration_fresh_db.py`, 6 passed.

---

## STEP 13d–13f — regressions

| group | result |
|-------|--------|
| Phase 1.2 menu management, request parity, Phase 1 operations | 353 passed, 2 skipped |
| agent, grounding, order pipeline, order contract, ordering reliability, order concurrency, menu import | 294 passed |
| **full suite (SQLite)** | **1241 passed, 4 skipped, 0 failed** |
| focused menu-import suite (PostgreSQL) | 114 passed |

1127 + 114 = 1241, so nothing that passed before Phase 1.3 stopped
passing, and the 4 skips are the pre-existing ones.

### A note on PostgreSQL and the wider suite

The whole suite was also run against PostgreSQL, where unrelated files
fail — WhatsApp voice and lease handling, customer memory, frontend
render, turn-level idempotency. That is **pre-existing and not caused by
Phase 1.3**: the identical failures were reproduced on a clean worktree
of the Phase 1.2 commit (6 failed, 58 passed over the three files
sampled). The cause is that those suites assume a clean per-run
database — the default is SQLite in memory — and a shared PostgreSQL
database carries rows between tests into unique constraints. The Phase
1.3 suite is clean on both backends, which is the part that was in
scope here.

---

## What changed in the tree

  backend/services/menu_import/service.py
      * `guess_mapping_from_rows` rewritten (two-stage, documented
        assumption, dead statement removed)
      * `_revalidate_row` recomputes classification and match
      * `publish_import` reports approved rows that no longer publish
      * `set_row_action` comment corrected to name the guard that
        actually refuses an approval with no intent (behaviour
        unchanged, proven by mutation)

  backend/test_menu_import.py
      * two test defects fixed (bytes into a text encoder; a
        contradictory duplicate fixture)
      * nine tests added (publishability contract, tenant scoping of
        `get_row` and of publish, approval without a decision)
      * `_approve_all` resolves the batch id instead of assuming 1

No production behaviour outside those four points changed, and Phase
1.1 and Phase 1.2 work is intact.

One incidental deletion: `backend/test.db`, an untracked, git-ignored
SQLite file with no reference anywhere in the code (the application
uses `business.db`, the tests use in-memory SQLite). It was removed
while clearing local artefacts; no test depends on it.