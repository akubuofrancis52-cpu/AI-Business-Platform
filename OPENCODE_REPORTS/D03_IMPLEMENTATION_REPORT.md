# D-03 Implementation Report

# Date

2026-09-26

# Repository / project path

`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI (Python / Flask backend, WhatsApp + AI ordering agent).
Environment: `.venv/bin/python` — Python 3.14.4, `openai` 2.50.0, `httpx` 0.28.1, pytest 9.1.1,
Flask 3.1.3, SQLAlchemy 2.0.51.
Preceding report: `OPENCODE_REPORTS/D03_VERIFICATION_REPORT.md` (verdict: CONFIRMED).
Earlier reports preserved and untouched: `D01_IMPLEMENTATION_REPORT.md`, `D02_IMPLEMENTATION_REPORT.md`,
`CRITICAL_FINDINGS_VERIFICATION.md`, `WORKFLOW_RULES.md`.

# Scope

Authorized change: **D-03 only** — implement runtime provider failover for **text generation**.

Implemented:

- Every configured text provider is built once per `OpenAIProvider` instance, in preference order.
- When the primary fails with a transient error and its bounded retry policy is exhausted, the
  next configured provider is attempted, within the remaining total deadline.
- Permanent errors (400 / 401 / 403 / 404 / 422, malformed) never reach another provider.
- A deterministic error when all configured providers are exhausted.

Explicitly **not** implemented, as instructed:

| Excluded | Status |
|---|---|
| D-04 — OpenRouter vision support / vision capability expansion | **Not implemented.** `analyze_image` still refuses unless a vision-capable (Groq) candidate exists, and is never routed to OpenRouter nor downgraded to a text-only call. |
| Global circuit breaker / provider health system | **Not implemented.** No breaker, cooldown, health flag, or failure counter was added. |
| D-01 timeout/retry policy | **Unchanged** — same constants, same values, same loop, 47/47 D-01 tests pass without modification. |
| D-02 | **Unchanged** — byte-identical. |
| Ordering, inventory, payments (PayDunya), language detection, voice, unrelated code | **Unchanged** — byte-identical. |

# Original defect

Pre-fix `OpenAIProvider.__init__` (`/tmp/opencode/openai_provider.py.d03_original:312-372`)
assigned `self.client` in two **mutually exclusive** branches:

```
334:        if self.groq_api_key:          ->  self.client = OpenAI(... groq ...)      # :336
351:        elif self.openrouter_api_key:  ->  self.client = OpenAI(... openrouter ...) # :352
```

`self.client` was assigned in exactly two places in the whole module and never reassigned, so one
instance held one provider for its entire lifetime. Consequences, measured in the verification
report:

- A transient Groq failure (429 / 5xx / timeout / refused connection) retried Groq, then raised.
- `OPENROUTER_API_KEY` was read and stored (`:319-322`) but never turned into a client, so a
  configured and healthy secondary provider was unreachable.
- Worst case: every AI turn for every tenant failed with no degradation path.
- The class docstring claimed "Falls back to OpenRouter when it is not", which no code implemented.

# Design decision

Chosen: **a provider-candidate list inside `OpenAIProvider`, reusing the existing bounded-retry
helper unchanged.**

`backend/services/ai/tts_service.py:246-295` already solves exactly this problem for text-to-speech
in the same subsystem: build a list of configured providers, iterate, try each, collect failures,
continue to the next on error, raise an aggregated error naming every provider. D-03 follows that
in-repo precedent rather than inventing a new shape, so chat and voice stay consistent.

The alternatives considered and why they were not chosen:

- **A global breaker / health system** — explicitly excluded by the task, and it would introduce
  shared mutable state into a 2-thread executor while `provider.py:37` rebuilds the provider on
  every call, discarding per-instance state.
- **Duplicating `generate()` per provider** — rejected: it would fork the request construction and
  the D-01 policy into two copies that could drift.
- **Changing callers** — rejected: unnecessary. `generate()` and `analyze_image()` keep their
  signatures (asserted by a test), and no call site selects or inspects a provider for text.

Key structural decisions:

1. `generate()` no longer builds the request itself. It delegates to
   `_text_request_with_failover()` (`:819`), which owns the provider loop.
2. `_create_with_bounded_retries()` (`:554`) — the D-01 loop — was **not rewritten**. It gained two
   parameters, `client` and `provider_name`, and nothing else. The identical policy is now applied
   to whichever candidate is being tried. Diff of that function against the pre-fix version is only
   those two parameters plus the log labels; no policy statement changed.
3. With a single configured provider, the new code path reduces exactly to the pre-fix path,
   including the error message (see *Provider selection behavior*).

# Provider selection behavior

Preference is unchanged and still decided **once, at construction, from the environment**
(`openai_provider.py:419-513`):

| Condition | Candidates built, in order |
|---|---|
| `GROQ_API_KEY` set | `[Groq]` (+ `[OpenRouter]` if `OPENROUTER_API_KEY` also set) |
| only `OPENROUTER_API_KEY` set | `[OpenRouter]` |
| neither set | `raise RuntimeError("Neither GROQ_API_KEY nor OPENROUTER_API_KEY is configured.")` |

- `self.provider_name`, `self.model`, and `self.client` still describe the **primary**, so the
  existing error-message format and any caller reading those attributes is unaffected (`:499-501`).
- Each candidate carries `name`, `client`, `model`, `supports_vision`, `reasoning_effort`
  (`_ProviderCandidate`, `:106`).
- `reasoning_effort` is now computed **per candidate** by `_text_reasoning_effort()` (`:328`), with
  the original rule preserved exactly: only Groq's `openai/gpt-oss*` family receives `"low"`. A
  secondary provider is never sent a parameter meant for another model (test:
  `test_secondary_request_uses_its_own_model_and_params`).
- No caller change was required anywhere. Every call site reaches the new behaviour through
  `generate()` unchanged.

# Failover behavior

`_text_request_with_failover()` (`:819-1019`):

```
primary candidate
  └─ _create_with_bounded_retries(policy = text policy unchanged)
       ├─ success ......................................... return
       ├─ permanent error ................................ raise immediately, NO failover
       └─ transient / exhausted ........................... next candidate, if any
```

| Condition on the primary | Failover? | Evidence |
|---|---|---|
| 429, 408, 409, 5xx, read timeout, refused connection | **Yes**, after the primary's own attempts are exhausted | 6 parameterized tests |
| 200 with no choices / empty content | **Yes**, after the primary's own retries | `test_empty_choices_on_primary_fall_over` |
| 400, 401, 403, 404, 422 | **No** | `test_permanent_status_never_fails_over` (5 params) — 1 Groq request, 0 OpenRouter |
| malformed / unparseable 200 | **No** | `test_malformed_response_never_fails_over` |
| only one provider configured | **No** — there is no secondary | `test_openrouter_primary_has_no_secondary` |

Measured request pattern (in-process `httpx.MockTransport`, both keys set, Groq primary):

| Injected | Groq requests | OpenRouter requests | Result |
|---|---|---|---|
| Groq 200 | 1 | 0 | `'REPLY FROM api.groq.com'` |
| Groq 429 | 2 | 1 | `'REPLY FROM openrouter.ai'` |
| Groq 500 | 2 | 1 | `'REPLY FROM openrouter.ai'` |
| Groq read timeout | 2 | 1 | `'REPLY FROM openrouter.ai'` |
| Groq 401 | 1 | 0 | `RuntimeError: Groq request failed: ... 401 ...` |
| Groq 500 + OpenRouter 500 | 2 | 1 | `RuntimeError: All configured AI text providers failed ... exhausted its provider options (tried: Groq, OpenRouter; last failure from OpenRouter): ...` |

Before this change every "failover" row above read `openrouter=0` and raised (see *Non-vacuity
verification*).

# Deadline/attempt budget

**Rule: the text policy's `deadline_seconds` covers the whole logical request, not one provider.**

- The **primary** receives the text policy completely unchanged — same `max_attempts` (2), same
  `read_timeout_seconds` (30), same `deadline_seconds` (45), same `backoff_seconds` (0.5). The
  D-01 loop is untouched, so the primary behaves exactly as before.
- Each **later** provider receives a policy with `deadline_seconds` set to *what is left of the
  total at the moment it is reached*, computed at `:876-882`. Because the D-01 loop already clamps
  each attempt's read timeout to its own remaining budget, the secondary's per-attempt timeout is
  automatically bounded by the leftover time.
- A secondary is **skipped entirely** when the remaining budget is `<= 0` (`:884-901`). This
  check lives in the failover driver, not the loop, precisely so the pre-existing rule that the
  primary always gets a first attempt is preserved bit for bit.
- Failover therefore **cannot** extend the D-01 total deadline. A hard upper bound still exists for
  one logical text request.

Proof from the suite, using a deterministic fake clock
(`test_secondary_receives_only_the_remaining_budget`, deadline 0.5 s, each Groq attempt costs 0.2 s):

```
Groq attempt 1 wire read timeout  = 0.5s   (full budget)
Groq attempt 2 wire read timeout  = 0.3s   (0.5 - 0.2)
OpenRouter wire read timeout      = 0.1s   (0.5 - 0.4, i.e. only what was left)
```

And when the primary overspends the whole budget
(`test_failover_cannot_outlive_the_total_deadline`, deadline 0.3 s, 0.2 s per attempt, 5 attempts
allowed for both providers):

```
Groq requests = 2, OpenRouter requests = 0, RuntimeError raised
```

Attempt budget for the secondary:

- New constant `DEFAULT_SECONDARY_MAX_ATTEMPTS = 1` (`:70-74`) with env override
  `AI_PROVIDER_SECONDARY_MAX_ATTEMPTS`.
- It is **clamped to the primary's own budget** in `_secondary_max_attempts()` (`:799-817`), so an
  operator can never widen the D-01 policy through the secondary knob. Test
  `test_secondary_attempts_never_exceed_the_primary_budget` sets the override to 9 and asserts the
  secondary still gets only 2.
- Default 1 was chosen because by the time failover happens the primary has already spent its own
  attempt budget and part of the shared deadline. Total upstream requests per logical text request
  are therefore `2 + 1 = 3` by default, against D-01's 2. Test
  `test_total_upstream_requests_stay_bounded` pins the general bound.

**No D-01 constant changed value.** Verified directly:

```
OPENAI_CLIENT_MAX_RETRIES        = 0        (unchanged)
DEFAULT_CONNECT_TIMEOUT_SECONDS  = 5.0      (unchanged)
DEFAULT_TIMEOUT_SECONDS          = 30.0     (unchanged)
DEFAULT_MAX_ATTEMPTS             = 2        (unchanged)
DEFAULT_DEADLINE_SECONDS         = 45.0     (unchanged)
DEFAULT_RETRY_BACKOFF_SECONDS    = 0.5      (unchanged)
DEFAULT_VISION_TIMEOUT_SECONDS   = 60.0     (unchanged)
DEFAULT_VISION_MAX_ATTEMPTS      = 2        (unchanged)
DEFAULT_VISION_DEADLINE_SECONDS  = 90.0     (unchanged)
DEFAULT_SECONDARY_MAX_ATTEMPTS   = 1        (new — secondary only, clamped)
```

# Vision handling

Vision is **unchanged in behavior** and was deliberately not extended (D-04 remains open).

- `analyze_image()` still requires a vision-capable provider and otherwise raises the identical
  error: `"Vision image analysis currently requires the Groq provider."` The guard is now expressed
  through the candidate's `supports_vision` capability (`:1146-1160`) instead of comparing
  `provider_name` to a literal, so the capability is explicit data on the candidate rather than a
  hard-coded name check.
- The vision request is sent to the **vision candidate's** client and model, which is Groq whenever
  Groq is configured. When Groq is absent, `_vision_candidate` is `None` and the same error is
  raised before any HTTP call — identical to pre-fix behavior.
- **Vision never fails over and is never downgraded.** `analyze_image` does not use the failover
  driver at all. Pinned by `test_vision_does_not_fail_over_when_groq_fails` (Groq 500 → 2 Groq
  requests, **0 OpenRouter requests**, `RuntimeError` mentioning "vision request failed"),
  `test_vision_is_never_routed_to_openrouter`, and `test_vision_still_requires_groq`.
- `test_candidates_declare_their_capabilities` asserts `Groq.supports_vision is True`,
  `OpenRouter.supports_vision is False`, and that `_vision_candidate` is the Groq candidate — which
  also documents the seam D-04 will use.

# Files changed

Modified — exactly one source file:

| File | Purpose |
|---|---|
| `backend/services/ai/openai_provider.py` | Builds every configured text-provider client once per instance as an ordered candidate list; adds the failover driver that hands a transiently-failed request to the next candidate within the remaining total deadline; expresses the vision guard through the candidate's `supports_vision` capability. SHA-256 before `fb3a71be284b6566bf3e944f4ec49ee93b6cbf67453e316cb636a3d2d0d09b03` → after `f5a9adebf4a602fa70c8eb0ea470613911e42babf039d69b5aaad52e1915ff68`. 859 → 1266 lines. |

Created:

| File | Purpose |
|---|---|
| `backend/test_provider_failover.py` | 38 offline regression tests for D-03 (A–H plus the public-contract, capability, and preserved-behavior checks). Fully in-process `httpx.MockTransport`, no live traffic. |
| `OPENCODE_REPORTS/D03_IMPLEMENTATION_REPORT.md` | This report. |

Not touched — verified byte-identical by hash: `backend/services/ai/agent.py` (**D-02**),
`backend/test_pending_order_empty_modify.py` (**D-02**), `backend/test_provider_resilience.py`
(**D-01**), `backend/services/ai/provider.py`, `backend/app.py`, `backend/services/ai_service.py`,
`backend/services/chatbot.py`, `backend/services/ai/order_extractor.py`,
`backend/services/ai/order_modifier.py`, `backend/services/ai/agent_tools.py`,
`backend/services/ai/tts_service.py`, `backend/services/ai/order_executor.py`,
`backend/services/payments/*` (**no PayDunya change**), `backend/models/*` (**no schema change**),
and every other pre-existing test file.

Whole-repository `.py` diff against the pre-D-03 snapshot (64 files):

```
CHANGED: ['backend/services/ai/openai_provider.py']
ADDED  : ['backend/test_provider_failover.py']
REMOVED: none
```

# Tests added

`backend/test_provider_failover.py` — 38 tests, all offline, in-process `httpx.MockTransport`
routing by host so the two providers are genuinely independent and any contact with the secondary
is observable.

| Group | Tests | Coverage |
|---|---|---|
| Public contract | 2 | `generate()` / `analyze_image()` signatures unchanged (proves no caller change needed); both clients built once at construction in preference order with the D-01 bounds |
| **A. Groq succeeds** | 1 | 1 Groq request, **0** OpenRouter requests |
| **B. Groq 429** | 4 | bounded D-01 retries then OpenRouter, result from OpenRouter; per-candidate `model` and `reasoning_effort`; secondary retry when budget remains; secondary budget clamped to the primary's |
| **C. Groq 500/502/503/504/408/409** | 6 | same failover behavior for every transient status |
| **D. Groq timeout / connect failure** | 2 | same failover behavior; wire read timeout still 30 s and never the 600 s SDK default |
| **E. Permanent errors** | 3 | 400/401/403/404/422 (5 params), malformed response, and a large attempt budget: **1 Groq request, 0 OpenRouter requests**, existing error contract kept |
| **F. OpenRouter primary** | 2 | no Groq key → only 1 client built, no invented fallback, exact pre-fix error contract; Groq key present → Groq still primary |
| **G. Both fail transiently** | 3 | both attempted, deterministic `(2, 1)` pattern repeated 3×, error names both providers and says options were exhausted, last upstream error preserved as `__cause__`, no key leaked, total requests bounded |
| **H. Deadline** | 3 | failover cannot outlive the total deadline (secondary never contacted when the primary overspends); secondary receives only the remainder (0.5 / 0.3 / 0.1 s on the wire); zero remaining budget → 0 secondary requests |
| D-04 not implemented | 4 | vision never routed to OpenRouter, does not fail over, still requires Groq, candidates declare capabilities |
| Preserved behavior | 4 | missing keys still raise; Groq still preferred; history filtering identical on both providers; empty-choices on primary falls over |

# Non-vacuity verification

The pre-D-03 implementation was preserved outside the repository at
`/tmp/opencode/openai_provider.py.d03_original`
(SHA-256 `fb3a71be284b6566bf3e944f4ec49ee93b6cbf67453e316cb636a3d2d0d09b03`) and the fixed version
at `/tmp/opencode/openai_provider.py.d03_fixed`. The new suite was run against the **pre-fix**
implementation, then the fix was restored and re-verified by hash. No permanent repository test was
modified during the experiment.

```
$ .venv/bin/python -m pytest backend/test_provider_failover.py -q     # against pre-D-03
21 failed, 17 passed in 5.97s
```

Every core failover test fails, and it fails for the right reason — the old implementation makes
**zero** secondary-provider requests:

| Test | Pre-fix failure |
|---|---|
| `test_groq_429_fails_over_to_openrouter` | `RuntimeError: Groq request failed: Error code: 429 ...` raised instead of failing over |
| `test_groq_transient_status_fails_over[500]` | `RuntimeError: Groq request failed: Error code: 500 ...` |
| `test_both_providers_failing_is_deterministic_and_bounded` | `assert 0 == 1` — `openrouter.count` |
| `test_secondary_receives_only_the_remaining_budget` | OpenRouter never contacted |
| `test_both_clients_are_built_once_at_construction` | only 1 client built, not 2 |
| `test_candidates_declare_their_capabilities` | `_text_candidates` does not exist |

The 17 tests that pass against both versions are the preserved-behavior ones (public signatures,
permanent-error handling, single-provider path, missing keys, vision guard, capability-free paths) —
correct in both, and their passing pre-fix is the evidence that D-03 changed nothing else.

After restoring the fix:

```
$ sha256sum backend/services/ai/openai_provider.py
f5a9adebf4a602fa70c8eb0ea470613911e42babf039d69b5aaad52e1915ff68
$ .venv/bin/python -m pytest backend/test_provider_failover.py -q
38 passed
```

No experimental state remains in the repository.

# Targeted test results

Runner: `.venv/bin/python -m pytest` (pytest 9.1.1). No network access; no live provider called.

| # | Command | Result |
|---|---|---|
| 1 | `.venv/bin/python -m pytest backend/test_provider_failover.py -q --no-header` | **38 passed** |
| 2 | `.venv/bin/python -m pytest backend/test_provider_resilience.py -q --no-header` | **47 passed** (D-01, file unmodified) |
| 3 | `.venv/bin/python -m pytest backend/test_pending_order_empty_modify.py -q --no-header` | **9 passed, 3 warnings** (D-02, file unmodified) |
| 4 | `.venv/bin/python -m pytest backend/test_agent_regression.py backend/test_classifier.py backend/test_order_pipeline.py -q --no-header` | **28 passed** |

The 3 warnings in row 3 are the pre-existing SQLAlchemy `LegacyAPIWarning` from
`backend/services/ai/agent_tools.py:1213`, unrelated to D-03.

# Full-suite result

```
$ .venv/bin/python -m pytest backend -q --no-header --ignore=backend/test_openrouter.py
135 passed, 3 warnings in 4.21s
```

- 97 pre-existing passing tests (unchanged) + 38 new D-03 tests = 135.
- Zero failures. Zero pre-existing test was modified.
- `backend/test_openrouter.py` is the live-network smoke test and was excluded, per instructions.
  It remains unmodified.
- Warnings are the same 3 pre-existing SQLAlchemy ones.

# Compile result

```
$ .venv/bin/python -m compileall -q backend
exit: 0        (no output)
```

# External services contacted

**None.** No request left the process during this task.

- Every provider interaction in the new suite and in the before/after probe is served by an
  in-process `httpx.MockTransport`, which creates no socket.
- Groq, OpenRouter, OpenAI, Meta and PayDunya were never called.
- The before/after probe used for the table in *Failover behavior*
  (`/tmp/opencode/d03_impl_probe.py`, outside the repository) is likewise fully local.
- No dependency, configuration, `.env`, or database file was created or changed. There is no `.env`
  in the repository, and only fake key values were used.

# Remaining risks

1. **Cross-provider retry is not free of double-spend risk.** If the primary actually processed a
   request that timed out on the way back, the secondary will process it too. Token cost may double
   on the failure path. Not analyzable from this module; the call sites' idempotency was **not**
   reviewed in this task and should be settled before enabling failover broadly.
2. **Latency on the failure path grows.** A failed request now costs the primary's budget *plus* a
   secondary attempt, still within the 45 s total but closer to it than before. On a 2-thread
   WhatsApp pool this is a real change in worst-case customer wait. The D-01 default of 45 s was
   **not** changed, per instruction; if this proves too slow in production, the correct lever is
   `AI_PROVIDER_DEADLINE_SECONDS`, not removing the bound.
3. **`get_provider()` rebuilds the provider per call** (`provider.py:37`), so every `generate()`
   builds both clients from scratch. That is pre-existing (baseline audit D-05) and unchanged here,
   but failover makes it slightly more expensive: two clients instead of one per call. Not
   addressed, out of scope.
4. **`AIService` holds a long-lived provider** (`ai_service.py:41`, `get_ai_service()` singleton at
   `:159-166`), so failover works there too, but its candidates are built once per process. Fine
   for correctness; noted for the same per-call-construction cleanup.
5. **No cross-request memory.** By design there is no breaker: every request independently starts
   with Groq. A provider that is down will therefore be re-tried (and burn its budget) on every
   single turn until it recovers. This is the accepted cost of excluding a health system, and it is
   the natural follow-up task.
6. **Non-determinism of a real secondary.** `OPENROUTER_MODEL` defaults to `openrouter/free`, a
   free-tier route whose availability and rate limits are outside this repository's control.
   Failover to it is only as good as that route. Not verified — no live call was made.
7. **Error message surface.** The aggregated failure names every provider tried and appends the last
   upstream message. Tested to contain no API key. It is raised as a `RuntimeError`, and customer-
   facing text is produced by existing callers, so no stack trace reaches a customer; the
   full traceback goes to `logger.exception` as before. Verified by inspection, not by an end-to-end
   WhatsApp message test.
8. **`AGENTS`/`agent_backup_before_speed_fix.py`** also constructs providers (`:1296, 1944, 2801`).
   It is not imported at runtime and was left untouched; if restored it would need the same review.

# Final status

**COMPLETE — D-03 implemented, regression-covered, and verified. D-01, D-02 and D-04 unchanged.**

- **Defect**: a single provider was bound per instance, so a transient failure of that provider
  failed the request outright despite a healthy secondary being configured.
- **Fix**: ordered provider candidates built once per instance; the D-01 bounded loop is reused
  unchanged per candidate; a transiently-exhausted request is handed to the next candidate with
  only the remaining total deadline; permanent errors are never handed over; all-exhausted raises a
  provider-naming `RuntimeError` with the last upstream error as `__cause__`.
  Location: `backend/services/ai/openai_provider.py:106-177` (candidates, classifier),
  `:419-552` (construction), `:799-1019` (failover driver), `:1021-1127` (`generate`).
- **Evidence**: `openrouter=0` before → `openrouter=1` after for 429 / 500 / timeout;
  21 of 38 new tests fail against the preserved pre-fix implementation.
- **Deadline**: total 45 s budget is shared, never extended; proven on the wire (0.5 / 0.3 / 0.1 s).

Explicit verification of the required confirmations:

| Confirmation | Evidence |
|---|---|
| **D-01 remains unchanged** | All 9 D-01 constants identical; the bounded loop differs only by two added parameters; `backend/test_provider_resilience.py` SHA-256 `e27af93b1693ab2b6f10dca3de3f582831d7c449ab5d75bd3029bf14e5449873` — identical to the D-01 report; 47/47 pass. |
| **D-02 remains unchanged** | `agent.py` `ced32b56b8fe58010448a452c59bfb3a7bd22242d0f3eef314ddcf91fc4d3bf4` and `test_pending_order_empty_modify.py` `597dde7cba514b0d9236b4bff228bd56b4b165f8e11d1619b92c5b441c6ea80c` — both match the D-02 report; 9/9 pass. |
| **D-04 is not implemented** | No `OPENROUTER_VISION_MODEL`, no OpenRouter vision mapping; `analyze_image` refuses without a vision-capable candidate; 4 tests assert vision never reaches OpenRouter and never falls over. |
| **No runtime circuit breaker was added** | No breaker / cooldown / health / failure-counter symbol in the module; per-request behavior is stateless (verified by `test_both_providers_failing_is_repeatable`). |
| **No payment / inventory / order logic changed** | Hash drift across `backend/services/payments/*` (4 files), `backend/models/*` (18 files), `backend/app.py`: **none**. Only `openai_provider.py` changed; the sole other addition is the new test module. |

**D-03 is closed. Recommended next task: D-04 (vision provider capability), and only after the
double-spend question in *Remaining risks* item 1 is settled.**
