# D-02 IMPLEMENTATION REPORT

# Date

2026-09-26

# Repository / project path

`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI (Python / Flask backend, WhatsApp + AI ordering agent).
Environment: `.venv/bin/python` — Python 3.14.4, pytest 9.1.1, Flask 3.1.3, SQLAlchemy 2.0.51.

# Scope

Authorized change: **D-02 only** —

> `modify_pending_order` returns "Your pending order is now empty" before persisting the removal.

Explicitly out of scope and untouched: **D-01** (`openai_provider.py` unbounded HTTP timeout /
retries), and every other finding from the audit. No provider logic, no payment logic (PayDunya), no
language detection, and no unrelated tests were changed.

# Original defect

Pre-fix control flow inside `backend/services/ai/agent.py::modify_pending_order` (function spans
`:7323`–`:8187` pre-fix):

| Step | Pre-fix line | Action |
|---|---|---|
| 1 | `:7879-7883` | REMOVE branch: `items.remove(target)` empties the **local Python list** |
| 2 | `:8062` | `if not items:` guard — **fires here** |
| 3 | `:8064-8070` | returns the customer message `"Your pending order is now empty."` |
| 4 | `:8126-8129` | `preview.items_json = json.dumps(items, ...)` — **never reached** |
| 5 | `:8131-8133` | `preview.total_price = float(total)` — **never reached** |
| 6 | `:8135` | `db.session.commit()` — **never reached** |

`preview.items_json` is assigned exactly once in the function (`:8126`) and `db.session.commit()`
is called exactly once (`:8135`), both **downstream** of the empty-order guard. The only mutation
on the empty path is to the in-memory list, so SQLAlchemy has nothing dirty to flush and the early
return is silent: the `PendingOrder` row keeps the removed items and stays `status="pending"`.

Consequence: `services.ai.agent_tools.confirm_pending_order` (`:1063`) takes **no** draft items from
the caller, so it re-reads the stale row (`status="pending"`, un-emptied `items_json`), revalidates
the removed menu item, and creates a real `Order` + `OrderItem` for it. The customer is told the
order is empty and is then charged/recorded for exactly that item.

Confirmed live before the fix (real functions, in-memory SQLite, local extractor fast path, no
network — full output in *Non-vacuity verification*):

```
SCENARIO A (D-02 trigger): remove the only item
[seed:before] items_json=[{"name": "Lemonade", "quantity": 1, "price": 900.0, "subtotal": 900.0}]
[bot  ] message = 'Your pending order is now empty.'
[db   :after  ] status      = pending
[db   :after  ] items_json  = [{"name": "Lemonade", "quantity": 1, "price": 900.0, "subtotal": 900.0}]
[db   :after  ] total_price = 900.0
[confirm] success = True
[confirm] message = Demo order #1 has been confirmed successfully. Payment was simulated ...
[confirm] Order rows created = 1
[confirm] REAL Order #1 total=900.0 status=Completed payment=Paid
[confirm]   OrderItem -> name='Lemonade' qty=1 subtotal=900.0
```

This independently reproduces the finding recorded in
`OPENCODE_REPORTS/CRITICAL_FINDINGS_VERIFICATION.md` (section `E-02.5`, `E-02.7`).

# Root cause

An ordering mistake in the persistence pipeline, not a missing feature:

1. The modification branches (ADD / REMOVE / SET QUANTITY) mutate a **detached** Python list
   produced by `json.loads(preview.items_json)` (`:7513`).
2. The single write-back point for that list sits **after** the empty-order early return, so the
   "now empty" path is the one path that can never write anything.
3. The empty-order guard therefore converted a data mutation into a **message-only** outcome, and
   the message asserted a state the database never had.
4. The `PendingOrder` lifecycle has no terminal "emptied" transition, and the function never
   attempted one — so the row remained in the only state the rest of the system treats as
   confirmable, `status="pending"`.

The lifecycle state that *does* already exist for "this preview is no longer confirmable" is
`"cancelled"`, written by `discard_pending_order` at
`backend/services/ai/agent_tools.py:1544-1546`. Every pending-order reader filters on
`status="pending"`:

- `agent_tools.get_pending_order` → `agent_tools.py:646`
- `agent_tools.confirm_pending_order` → `agent_tools.py:1083`
- `agent_tools.discard_pending_order` → `agent_tools.py:1530`
- `agent_tools.create_order_preview` merge branch → `agent_tools.py:816-823`
- `agent.update_pending_order_quantity` → `agent.py:7054-7061`
- `agent.resolve_contextual_modify_reference` → `agent.py:5084-5093`
- WhatsApp fast path gate → `backend/app.py:5670-5683` (calls the modifier only when a pending
  preview exists)

so a single status transition to `"cancelled"` is sufficient and sufficient-by-construction to make
the emptied preview unreachable for confirmation.

# Implementation

One hunk, inside the existing `if not items:` guard of `modify_pending_order`. The guard is no
longer a bare early return: it now writes the empty state and commits **before** answering.

```python
    if not items:

        preview.items_json = json.dumps(
            items,
            ensure_ascii=False,
        )

        preview.total_price = 0.0

        preview.status = "cancelled"

        db.session.commit()

        return {
            "type": "response",
            "message": customer_response(
                "Your pending order is now empty.",
                message,
            ),
        }
```

Post-fix location: `backend/services/ai/agent.py:8058-8096` (comment block `:8058-8076`, code
`:8077-8096`).

Requirement-by-requirement:

| # | Requirement | How it is met |
|---|---|---|
| 1 | Persist before returning on the empty case | `preview.items_json` / `total_price` / `status` are assigned, then the function returns |
| 2 | `db.session.commit()` only after the correct state is assigned | `status = "cancelled"` at `:8086` precedes `db.session.commit()` at `:8088` |
| 3 | A later `confirm_pending_order` lookup cannot confirm the emptied preview | `confirm_pending_order` filters `status="pending"` (`agent_tools.py:1083`); the row is now `"cancelled"`, so it returns `success=False` and no `Order` is created |
| 4 | Preserve partial removals, adds, set-quantity, confirmation, inventory | Those paths return before the guard and are byte-identical; proven by control tests |
| 5-6 | Narrowly scoped, no unrelated refactors | Single hunk, 4 statements; verified by SHA-256 sweep of all 61 `.py` files |
| 7 | No provider logic change | `services/ai/openai_provider.py`, `provider.py`, `openai_provider.py` untouched (D-01 untouched) |
| 8 | No payment logic change | `services/payments/*` untouched; `agent_tools.create_checkout_invoice` untouched |
| 9 | No language-detection change | `detect_customer_language` untouched; the response string is unchanged |
| 10 | No unrelated test changes | Existing test files byte-identical; a new dedicated file was added instead |

Lifecycle reuse (no new state invented): the transition uses `"cancelled"`, the state already
written by `discard_pending_order()` (`agent_tools.py:1544`). `PendingOrder.status` is a free-form
`db.String(30)` (`backend/models/pending_order.py:38-43`) and its only non-`"pending"` values in the
codebase are `"confirmed"` (`agent_tools.py:1342`, `:1457`) and `"cancelled"`
(`agent_tools.py:1544`). No schema change, no migration, no new status value.

Customer-facing wording is unchanged (`"Your pending order is now empty."`), and it is now true with
respect to persisted state.

# Files changed

Exactly two files differ from the pre-change snapshot (SHA-256 over all 61 non-venv `.py` files):

### 1. `backend/services/ai/agent.py` — MODIFIED

- **What changed:** the `if not items:` branch of `modify_pending_order` (post-fix `:8058-8096`)
  now persists `items_json` (`"[]"`), `total_price` (`0.0`), and `status` (`"cancelled"`) and
  commits before returning the existing message. The section comment was expanded to record the
  invariant and the reused lifecycle state. Section header renamed from `EMPTY ORDER CHECK` to
  `EMPTY ORDER`.
- **Why:** the empty state is now the persisted state, the row leaves the only status the rest of
  the system treats as confirmable, and the commit happens strictly after the state assignment.
- **Exact diff size:** 1 hunk, 4 added statements, 1 modified comment header, 0 removed statements.
  Everything before the guard (ADD / REMOVE / SET QUANTITY branches) and everything after it
  (recalculate → save → build response) is byte-identical.

```
--- agent.py.d02_original
+++ backend/services/ai/agent.py
@@ -8056,11 +8056,37 @@
     # --------------------------------------------------------
-    # EMPTY ORDER CHECK
+    # EMPTY ORDER
     # --------------------------------------------------------
+    #  (13 comment lines explaining the invariant and the reused
+    #   "cancelled" lifecycle state)
 
     if not items:
 
+        preview.items_json = json.dumps(items, ensure_ascii=False,)
+        preview.total_price = 0.0
+        preview.status = "cancelled"
+        db.session.commit()
+
         return {
             "type": "response",
             "message": customer_response(
```

### 2. `backend/test_pending_order_empty_modify.py` — CREATED

- **What changed:** new test module with 9 tests. It calls the **real**
  `services.ai.agent.modify_pending_order`, `services.ai.agent_tools.get_pending_order`, and
  `services.ai.agent_tools.confirm_pending_order` against the real app context and real database.
- **Why:** the pre-fix suite had zero coverage of this code path — the only existing modify test
  (`backend/test_order_pipeline.py:98-181`) deliberately patches
  `services.ai.agent.modify_pending_order` with a fake, so the defective guard never executed.
  Without this module the D-02 defect could silently return.

No other file was created, modified, moved, or deleted. `__pycache__`/`.pytest_cache` bytecode is
regenerated by the test runner and is not a source change.

# Tests added

All in `backend/test_pending_order_empty_modify.py`. Phone numbers use the `DEMO-` prefix, which
routes confirmation through the demo-payment branch of `confirm_pending_order`
(`agent_tools.py:1312-1344`) so the confirmation result is committed and observable **without any
payment provider being contacted**.

| Test | Line | Covers |
|---|---|---|
| `test_removing_the_only_item_persists_empty_state` | `:280` | **A** — single item, qty 1 removed. Asserts the reply says empty, then reads the row back from a dropped session: `items_json == []`, removed name absent, `total_price == 0.0`, `status != "pending"` and `== "cancelled"` |
| `test_emptied_preview_is_not_reported_as_pending` | `:310` | **A** — the real `get_pending_order` lookup used by `run_agent` (`agent.py:8478-8489`) must return `success=False` |
| `test_emptied_preview_cannot_be_confirmed` | `:332` | **A** — a later "yes" through the real `confirm_pending_order` returns `success=False`; **zero** `Order` rows and **zero** `OrderItem` rows exist for that phone |
| `test_removing_every_unit_in_one_request_persists_empty_state` | `:364` | **B** — qty 2 removed as `enleve 2 lemonade`. Same invariant, plus no order on confirmation |
| `test_removing_every_distinct_item_persists_empty_state` | `:397` | **B (multi-line variant)** — `enleve lemonade et fries` empties a two-line order through the multi-target loop. Same invariant, plus no order |
| `test_partial_removal_keeps_remaining_quantity` | `:432` | **C** — qty 2 minus 1. Asserts persisted qty 1, `subtotal` 900, `total_price` 900, `status == "pending"`, and that confirmation still yields exactly **one** `OrderItem` (Lemonade, qty 1) with order total 900 |
| `test_removing_one_line_keeps_the_other_line` | `:485` | **D** — Lemonade + Fries, `enleve fries`. Asserts only Lemonade persists (qty 1), `FRIES` absent from stored JSON, `status == "pending"`, and confirmation produces exactly one `OrderItem` = Lemonade |
| `test_adding_an_item_still_persists_and_stays_confirmable` | `:533` | preserved behaviour — `ajoute 1 fries` yields 2 lines, total 1900, still confirmable, 2 order items |
| `test_setting_a_quantity_still_persists` | `:577` | preserved behaviour — `mets 2 lemonade` yields qty 2, total 1800, still `pending` |

Test-harness properties:

- Real production functions. `modify_pending_order` is never patched; neither is
  `confirm_pending_order`, `get_pending_order`, the extractor, or inventory
  (`reserve_inventory_for_order` / `consume_inventory_for_order` run for real in the confirm tests).
- Real database path. Reads back through `_read_preview()`, which calls
  `db.session.expire_all()` **and** `db.session.remove()` before re-querying, so assertions observe
  persisted state and not the identity map of the writer.
- The extractor's **local fast path** resolves every test message, so no LLM is involved. The only
  stubs are two offline guards installed by the autouse `forbid_external_services` fixture:
  `order_extractor.OpenAIProvider.generate` and `agent_tools.create_checkout_invoice` both raise
  `AssertionError`. If a message ever stopped resolving locally, the test would fail loudly rather
  than reach Groq/OpenRouter/PayDunya. No external service is contacted by the suite.
- Isolation: each test seeds its own customer/phone; the autouse `clean_test_rows` fixture deletes
  the module's `OrderItem`/`Order`/`PendingOrder`/`Customer` rows afterwards.

# Non-vacuity verification

Practical, not argued: the pre-fix file was preserved at `/tmp/opencode/agent.py.d02_original`
(SHA-256 `97747f9c11ab1b6d175fa71b2b320a300bcec8437180e5ce460ffbf8aa58940b`) and restored **in
place** over the fixed file, then the new module was re-run unmodified.

```
$ cp /tmp/opencode/agent.py.d02_original backend/services/ai/agent.py
$ sha256sum backend/services/ai/agent.py
97747f9c11ab1b6d175fa71b2b320a300bcec8437180e5ce460ffbf8aa58940b
$ .venv/bin/python -m pytest backend/test_pending_order_empty_modify.py -q
...
FAILED ...::test_removing_the_only_item_persists_empty_state
FAILED ...::test_emptied_preview_is_not_reported_as_pending
FAILED ...::test_emptied_preview_cannot_be_confirmed
FAILED ...::test_removing_every_unit_in_one_request_persists_empty_state
FAILED ...::test_removing_every_distinct_item_persists_empty_state
5 failed, 4 passed
```

Each failure is a defect-specific assertion, not an incidental error:

| Failing test | Assertion that failed (verbatim) |
|---|---|
| `test_removing_the_only_item_persists_empty_state` | `assert json.loads(stored.items_json) == []` → `AssertionError: assert [{'name': 'Le...otal': 900.0}] == []` |
| `test_emptied_preview_is_not_reported_as_pending` | `assert pending.get("success") is False` → `assert True is False` where `where ... = {'success': True, 'preview': {'items': [{'name': 'Lemonade', 'quantity': 1, ...}], 'status': 'pending'}}` |
| `test_emptied_preview_cannot_be_confirmed` | `assert confirmation.get("success") is False` → `assert True is False` (old behavior: confirmation **succeeds** and creates a real paid order) |
| `test_removing_every_unit_in_one_request_persists_empty_state` | `assert json.loads(stored.items_json) == []` → `assert [{'name': 'Le...tal': 1800.0}] == []` |
| `test_removing_every_distinct_item_persists_empty_state` | `assert json.loads(stored.items_json) == []` → `assert [{'name': 'Le...tal': 1000.0}] == []` |

Note that the "empty" response-message assertion **passes under the old code** — that is precisely
the defect (the bot claims empty while the row is not). The tests are therefore written so the
database-state, lookup-visibility, and confirmation assertions are the load-bearing ones; the
message assertion only pins the customer-facing contract.

The 4 control tests (`partial removal`, `multi-line control`, `add`, `set quantity`) pass under
**both** versions, which demonstrates they are not merely detecting "some change happened".

Independent reproduction (outside the repository, `/tmp/opencode/repro_d02.py`, real functions,
in-memory SQLite, `OpenAIProvider.generate` stubbed to raise):

- before fix — Scenario A: `status=pending`, `items_json=[Lemonade]`, confirmation `success=True`,
  `Order` created `total=900.0 status=Completed payment=Paid`, `OrderItem name='Lemonade' qty=1`.
- after fix — Scenario A: `status=cancelled`, `items_json=[]`, `total_price=0.0`, confirmation
  `success=False` ("There is no order waiting for confirmation."), `Order rows created = 0`.
  Scenarios B (qty 2→1) and C (remove one of two) are byte-for-byte unchanged before and after.

# Test results

All commands run from the repository root with `.venv/bin/python -m pytest` (pytest 9.1.1).

1. New D-02 regression module (post-fix):

```
$ .venv/bin/python -m pytest backend/test_pending_order_empty_modify.py -v
test_removing_the_only_item_persists_empty_state PASSED
test_emptied_preview_is_not_reported_as_pending PASSED
test_emptied_preview_cannot_be_confirmed PASSED
test_removing_every_unit_in_one_request_persists_empty_state PASSED
test_removing_every_distinct_item_persists_empty_state PASSED
test_partial_removal_keeps_remaining_quantity PASSED
test_removing_one_line_keeps_the_other_line PASSED
test_adding_an_item_still_persists_and_stays_confirmable PASSED
test_setting_a_quantity_still_persists PASSED
9 passed
```

2. Existing relevant order-pipeline / agent-routing tests:

```
$ .venv/bin/python -m pytest backend/test_order_pipeline.py backend/test_agent_regression.py -q
28 passed
```

3. Combined targeted run (new + existing order pipeline + agent regression):

```
$ .venv/bin/python -m pytest backend/test_pending_order_empty_modify.py \
    backend/test_order_pipeline.py backend/test_agent_regression.py -q
37 passed
```

Warnings in every run are pre-existing and unrelated: SQLAlchemy 2.0
`LegacyAPIWarning: The Query.get() method is considered legacy` raised from
`agent_tools.py:1213` (`Business.query.get`), which this task did not touch.

# Full-suite result

Baseline before any change: `41 passed, 1 skipped` (`.venv/bin/python -m pytest backend -q`).
After the change:

```
$ .venv/bin/python -m pytest backend -q
50 passed, 1 skipped, 3 warnings in 2.92s
```

`50 = 41 pre-existing + 9 new`. Zero failures, zero errors. The single skip is pre-existing.
No previously passing test changed state.

# Compile result

```
$ .venv/bin/python -m compileall -q backend
exit_code=0
```

No syntax errors. (`compileall` refreshed `__pycache__` bytecode only; no source file other than the
two listed above differs.)

# Regression prevention

- The four empty-state invariants are now asserted at the database level, not inferred from the
  reply: empty `items_json`, zero `total_price`, non-confirmable `status`, and no `Order`/
  `OrderItem` after a subsequent confirmation.
- The suite is structural rather than textual: it drives the real functions, so any future
  reordering of the write-back relative to the empty guard (the D-02 shape) fails immediately.
- Reads are made through a dropped session, so a regression that only dirties the ORM object — the
  exact failure mode of D-02 — is still caught.
- The offline guards make an accidental external call a test failure, so the tests can be run in CI
  without credentials and without contacting a provider.
- The control cases pin the unchanged behaviour of the three other modification branches, so a
  future "fix" that over-corrects (e.g. discarding the preview on a partial removal) fails the same
  module.

# Remaining risks

1. **After emptying, an "add item" request no longer revives the old preview.**
   `modify_pending_order` looks up the preview with `status="pending"`
   (`agent.py:7491-7502`); the emptied row is now `"cancelled"`, so the add returns `None` and
   `run_agent` falls through to `modify_active_order` (`agent.py:9650`), which reports
   "No active order found." if no real order is active. Previously the stale pending preview absorbed
   the add. This is the correct trade-off (the stale preview is what caused the paid-order bug), and
   a fresh start of ordering creates a new `PendingOrder` normally, but the wording for that
   specific turn is now less helpful. It is a UX follow-up, deliberately **not** changed here
   because it is outside D-02 and would widen the diff.
2. **A later "yes" after emptying** now falls through `run_agent`'s confirmation branch
   (`agent.py:8476-8489`, `get_pending_order` returns `success=False`) into normal chat
   classification, which may reach the LLM provider for a natural reply. No order can be created —
   the data-integrity risk is closed — but the customer does not receive an explicit
   "there is nothing to confirm" message from the fast path. Out of D-02 scope; worth a follow-up
   finding.
3. **`status` is a free-form `String(30)`** (`backend/models/pending_order.py:38-43`) with no
   enum/check constraint. `"cancelled"` is the pre-existing vocabulary value, so no new
   inconsistency is introduced, but the model still permits typos. Untouched (schema change would
   be out of scope).
4. **Rows accumulate in the `"cancelled"` state.** They are ignored by every reader (all filter
   `status="pending"`), and `PendingOrder` has no TTL/expiry job in the codebase. This was already
   true for `"confirmed"` rows created by every successful order, so the fix does not introduce a
   new class of growth — it does make cancellation reachable from a second code path. No cleanup
   policy was added (out of scope).
5. **Not verified:** behaviour under PostgreSQL. Tests run on the conftest-mandated in-memory SQLite
   (`backend/conftest.py:20-31`); `BOTIFY_TEST_DATABASE_URL` was not set, so the dedicated
   PostgreSQL test path (`backend/conftest.py:10`, `backend/migrate_to_postgres.py`) was not
   exercised. The change is dialect-independent (a `String` status column, `Text` JSON, `Float`
   total, plain `commit()`), but that is reasoning, not a test result.
6. **Not verified:** end-to-end WhatsApp delivery. The entry points that reach the fixed branch
   (`agent.py:9638-9646` and the fast path at `backend/app.py:5670-5683`) were read and traced, but
   no live Meta webhook was exercised, by instruction.

# Verification

VCS state: this working directory is **not** a git repository.

```
$ git status
fatal: not a git repository (or any of the parent directories): .git
$ git log --oneline -5
fatal: not a git repository (or any of the parent directories): .git
```

No commit, stage, push, stash, or history operation was performed or is possible here. Change
integrity was therefore verified by content hash instead. Baseline snapshot (61 `.py` files, taken
before editing) versus post-change snapshot:

```
$ diff /tmp/opencode/baseline_py_hashes.txt /tmp/opencode/after_py_hashes.txt
27c27
< 97747f9c11ab1b6d175fa71b2b320a300bcec8437180e5ce460ffbf8aa58940b  ./backend/services/ai/agent.py
---
> ced32b56b8fe58010448a452c59bfb3a7bd22242d0f3eef314ddcf91fc4d3bf4  ./backend/services/ai/agent.py
56a57
> 597dde7cba514b0d9236b4bff228bd56b4b165f8e11d1619b92c5b441c6ea80c  ./backend/test_pending_order_empty_modify.py
```

The file set is otherwise byte-identical: 60 of 61 files unchanged, 1 modified, 1 added.

Files modified in this task — exactly one source file:

- `backend/services/ai/agent.py` (4 statements + comment in the empty-order guard of
  `modify_pending_order`)

Files created in this task:

- `backend/test_pending_order_empty_modify.py` (9 regression tests)
- `OPENCODE_REPORTS/D02_IMPLEMENTATION_REPORT.md` (this report)

Not touched, confirmed by unchanged hash: `backend/services/ai/openai_provider.py` (**D-01**),
`backend/services/ai/provider.py`, `backend/services/ai/agent_tools.py`,
`backend/services/ai/order_extractor.py`, `backend/services/ai/order_executor.py`,
`backend/services/ai/order_modifier.py`, `backend/services/ai/prompt_builder.py`,
`backend/services/ai/menu_intelligence.py`, `backend/services/payments/*` (**no PayDunya change**),
`backend/services/inventory.py`, `backend/models/pending_order.py` (**no schema change**),
`backend/models/*` (all others), `backend/app.py`, `backend/conftest.py`, `requirements.txt`,
`backend/requirements.txt`, and every pre-existing test file (`test_order_pipeline.py`,
`test_agent_regression.py`, `test_classifier.py`, `test_openrouter.py`,
`test_recommendation_evaluation.py`, `test_recommendation_guardrails.py`,
`test_whatsapp_idempotency.py`).

Explicit confirmations:

- **No D-01 work.** `openai_provider.py` is byte-identical to its pre-change hash. No timeout,
  retry, or client-construction change was made anywhere.
- **No unrelated fixes.** The only behavioural change in the repository is the empty-order branch of
  `modify_pending_order`. The 41 pre-existing tests pass unchanged; the diff outside the new test
  file is one hunk.
- **No external contact.** PayDunya, Meta, Groq, and OpenRouter were never called. Every code path
  used by the tests resolves locally, and `create_checkout_invoice` /
  `OpenAIProvider.generate` are hard-stubbed to raise within the test module.

# Final status

**COMPLETE — D-02 fixed, regression-covered, and verified.**

- Defect: `modify_pending_order` returned "Your pending order is now empty." before persisting the
  removal (empty-order guard at pre-fix `agent.py:8062` sat above the sole write-back at `:8126` and
  the sole commit at `:8135`).
- Fix: the guard now persists the empty state (`items_json = "[]"`, `total_price = 0.0`),
  transitions the `PendingOrder` to the pre-existing non-confirmable state `"cancelled"`, and
  commits — in that order — before returning the (unchanged) customer message.
  Location: `backend/services/ai/agent.py:8058-8096`. 1 hunk, 4 statements.
- Tests: 9 new real-function tests in `backend/test_pending_order_empty_modify.py`; 5 of them fail
  against the preserved pre-fix file and pass against the fix; 4 control tests pass against both.
- Verification: 9/9 new tests pass, 28/28 existing order-pipeline and agent-routing tests pass,
  full suite `50 passed, 1 skipped` (baseline `41 passed, 1 skipped`), `compileall` exit code 0,
  SHA-256 sweep shows 1 modified + 1 added file and nothing else.
- D-01 and all other findings remain open and untouched.
