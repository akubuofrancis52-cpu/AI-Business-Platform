# D-01 IMPLEMENTATION REPORT

# Date

2026-09-26

# Repository / project path

`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI (Python / Flask backend, WhatsApp + AI ordering agent).
Environment: `.venv/bin/python` — Python 3.14.4, `openai` 2.50.0, `httpx` 0.28.1, pytest 9.1.1,
Flask 3.1.3, SQLAlchemy 2.0.51.
Prior report for this finding: `OPENCODE_REPORTS/CRITICAL_FINDINGS_VERIFICATION.md` (§ D-01).

# Scope

Authorized change: **D-01 only** —

> `openai_provider.py` sets no HTTP timeout and no retry bound, so one logical AI call can block a
> worker thread for up to an hour and issue 6 upstream requests.

Implemented:

- Explicit per-attempt HTTP timeout on every provider call (text and vision).
- Explicit attempt count and explicit total wall-clock deadline.
- `max_retries=0` on the OpenAI client, with one bounded, error-aware retry loop in this module.
- Error-aware transient/permanent classification (permanent failures are never retried).
- A deterministic, offline regression suite.

Explicitly out of scope and untouched: **D-02** (already fixed and reported in
`OPENCODE_REPORTS/D02_IMPLEMENTATION_REPORT.md`), and every other audit finding. No provider
*selection* change, no runtime failover, no payment (PayDunya), ordering, language, inventory, or
voice changes. No change to any pre-existing test file.

# Objective

Give every LLM call leaving `backend/services/ai/openai_provider.py` a finite, explicit, and
independently verifiable bound on three axes — per-attempt idle timeout, attempt count, and total
wall-clock deadline — so that one degraded or stalling upstream can no longer occupy a
2-thread WhatsApp worker for tens of minutes, and so that the bound itself is protected by tests
that fail if it is ever removed.

# Methodology

Followed the repository workflow (`OPENCODE_REPORTS/WORKFLOW_RULES.md`): INSPECT → VERIFY →
IMPLEMENT → TEST → REPORT.

1. Read the pre-fix file end to end and traced the real call path into the installed SDK
   (`openai` 2.50.0) rather than trusting the audit's summary.
2. Confirmed the effective SDK defaults by live client introspection, and confirmed the actual
   upstream request count with an instrumented `httpx.MockTransport` probe.
3. Preserved the pre-fix file byte-for-byte at `/tmp/opencode/openai_provider.py.d01_original`
   (SHA-256 `2a2bae9c91e966af89feb65e1edefa96572cf948dc7fb8d280cd510411f98184`) so the fix could be
   proven non-vacuous by re-running the new tests against the original.
4. Implemented the bound as one shared, private helper used by both `generate()` and
   `analyze_image()`.
5. Wrote a regression suite that drives the **real** `OpenAIProvider` through the **real** OpenAI
   SDK over an in-process `httpx.MockTransport` (no socket, no live provider), so SDK error
   mapping, SDK retry behaviour, and the provider's own loop are all genuinely executed.
6. Re-ran the new suite against the preserved original to prove the tests actually detect the
   defect, then restored the fix and re-verified by hash.
7. Ran the relevant tests, the full suite, and `compileall`.

# Findings

| # | Finding | Severity | Status |
|---|---------|----------|--------|
| F-1 | Clients built with no `timeout` → SDK default read/write/pool = **600 s**; no outer bound anywhere | High | Fixed |
| F-2 | Clients built with no `max_retries` → SDK default **2 hidden retries**, multiplying the module's own 2-iteration loop to **6 upstream requests per logical call** | High | Fixed |
| F-3 | The manual loop retried **every** `Exception`, so permanent errors (400/401/403/404/422, malformed response, bad credentials) were re-sent | High | Fixed |
| F-4 | `analyze_image()` (vision) had no bound of its own and is on the same worker pool | High | Fixed |
| F-5 | No total wall-clock deadline, so N attempts × long timeout was still unbounded in aggregate | High | Fixed |
| F-6 | No test anywhere asserted timeout, retry count, elapsed time, or `analyze_image()` at all | High | Fixed |
| F-7 | Pre-existing unused `import inspect` at `openai_provider.py:4` | Info | **Deliberately left** (pre-existing, unrelated) |
| F-8 | Orphaned duplicate model file `backend/models/nano customer.py` (a truncated older draft of `backend/models/customer.py`, mtime 6 days before this task, imported by nothing) | Low | **Not touched** — unrelated to D-01; flagged for owner decision |

# Evidence

## E-01.1 Pre-fix client had no timeout and no retry bound

`/tmp/opencode/openai_provider.py.d01_original:38` and `:57` — the two client constructions passed
only `api_key` and `base_url`:

```
provider, constructor_calls = _build_provider(...)   # instrumented capture of the real kwargs
```

Measured against the pre-fix file:

```
client timeout  : Timeout(connect=5.0, read=600, write=600, pool=600)
client retries  : 2
upstream requests for one generate(): 6
wire timeouts   : [{'connect': 5.0, 'read': 600, 'write': 600, 'pool': 600}]
```

The 600 s / 2-retry values are the installed SDK defaults
(`openai._constants.DEFAULT_TIMEOUT`, `DEFAULT_MAX_RETRIES`), confirmed by the suite's own
assertion that the observed value differs from `SDK_DEFAULT_TIMEOUT.read`.

## E-01.2 Six upstream requests for one logical call

Pre-fix `generate()` looped twice (`for attempt in range(2)`) and each iteration went through the
SDK's own 2-retry loop → 2 × 3 = 6 HTTP requests, measured above (not estimated).

## E-01.3 Permanent errors were retried

Pre-fix the loop caught bare `Exception` and retried. Observed against the pre-fix file:
`test_permanent_status_is_not_retried[400|401|403|404|422]` each reported `assert 2 == 1` — the
permanent 4xx was sent twice.

## E-01.4 Blast radius is 2 threads

`backend/app.py:92-94`

```
WHATSAPP_EXECUTOR = ThreadPoolExecutor(
    max_workers=2
)
```

This is why a 600 s bound is a production problem rather than a code-style issue: two stalled
upstream calls stop all WhatsApp message processing.

## E-01.5 Post-fix measurement, same probe

```
Groq chat attempt 1/2 failed with a transient error; retrying: Error code: 500 ...
Groq chat attempt 2/2 failed and the attempt limit is reached: Error code: 500 ...
client timeout  : Timeout(connect=5.0, read=30.0, write=30.0, pool=30.0)
client retries  : 0
upstream requests for one generate(): 2
wire timeouts   : [{'connect': 5.0, 'read': 30.0, 'write': 30.0, 'pool': 30.0}]
```

| Axis | Pre-fix | Post-fix |
|---|---|---|
| Client read/write/pool timeout | 600 s | 30 s (text) / 60 s (vision) |
| Client connect timeout | 5 s (SDK default) | 5 s (explicit) |
| Client SDK retries | 2 | 0 |
| Upstream requests per `generate()` on persistent 5xx | 6 | 2 |
| Total wall-clock ceiling | unbounded (3600 s lower bound) | 45 s (text) / 90 s (vision) |
| Permanent 4xx retried? | yes | no |

# Production impact

Pre-fix, a single degraded or stalling Groq/OpenRouter response could hold a WhatsApp worker for
up to 600 s per attempt and issue up to 6 requests, with 2 such calls halting all inbound message
processing. Post-fix the worst case for one customer message is bounded by 45 s (text) or 90 s
(vision) of wall clock and 2 upstream requests, and permanent errors now fail on the first attempt
instead of after two.

The *mechanism* and the *duration arithmetic* are proven. Per the prior audit's own split verdict,
no real 30–60 minute production stall was observed in this session (that would require an actual
upstream stall); occurrence remains conditional on upstream behaviour.

# Tests performed

Runner: `.venv/bin/python -m pytest` (pytest 9.1.1). No network access; no live provider called.
`backend/test_openrouter.py` (live-network smoke test) was **not** used as verification and was
excluded from the full-suite run.

| # | Command (verbatim) | Result |
|---|---|---|
| T-1 | `.venv/bin/python -m pytest backend/test_provider_resilience.py -q --no-header` | **47 passed** |
| T-2 | non-vacuity: same suite against the preserved original | **23 failed, 24 passed** (expected) |
| T-3 | `.venv/bin/python -m pytest backend/test_provider_resilience.py backend/test_pending_order_empty_modify.py backend/test_agent_regression.py backend/test_classifier.py -q --no-header` | **77 passed, 3 warnings** |
| T-4 | `.venv/bin/python -m pytest backend -q --no-header --ignore=backend/test_openrouter.py` | **97 passed, 3 warnings** |
| T-5 | `.venv/bin/python -m compileall -q backend` | **exit 0**, no output |

Instrumented before/after probe (`/tmp/opencode/d01_attempt_probe.py`, in-process
`httpx.MockTransport`): 6 → 2 upstream requests, `read=600` → `read=30`. Output in E-01.1 / E-01.5.

# Results

- Full suite: **97 passed, 0 failed, 1 module skipped by exclusion** (`test_openrouter.py`, live
  network). No pre-existing test was modified; the 3 warnings are the pre-existing SQLAlchemy
  `LegacyAPIWarning` from `backend/services/ai/agent_tools.py:1213`, unrelated to D-01.
- D-01 suite: **47 tests, all passing**, all offline.
- `compileall`: clean.

# Confirmed issues

All of F-1 … F-6 are fixed and covered. Evidence for each is in *Evidence* and *Tests performed*.

## Non-vacuity proof

The 47-test suite was re-run against the preserved pre-fix file:

```
23 failed, 24 passed in 31.90s     # against openai_provider.py.d01_original
47 passed in 2.90s                 # against the fix
```

Representative pre-fix failures:

| Test | Pre-fix failure message |
|---|---|
| `test_chat_client_receives_an_explicit_timeout` | `DEFAULT_TIMEOUT_SECONDS is missing, so the provider has no explicit bound` |
| `test_chat_client_receives_an_explicit_max_retries` | `assert 'max_retries' in {'api_key': ..., 'base_url': ...}` |
| `test_permanent_status_is_not_retried[400..422]` | `assert 2 == 1` (permanent 4xx sent twice) |
| `test_malformed_request_error_is_not_retried` | `assert 2 == 1` |
| `test_generation_sends_the_explicit_timeout_on_the_wire` | `read=600` reached the wire |

The 24 tests that pass against **both** versions are the parity tests (request shape, message
filtering, `reasoning_effort` rules, provider selection, think-tag stripping, success paths) — they
are supposed to pass before and after, and their passing on the original is the evidence that the
fix changed nothing else. The suite's own runtime also drops from 31.90 s to 2.90 s, because the
original performs 6 requests with real backoff sleeps.

Policy constants are read through a lazy `_policy(...)` helper rather than imported at module level,
precisely so the suite still *collects* against a provider that has no bounds and reports each
missing bound as an individual test failure instead of one opaque collection error.

# Uncertain issues

- Real upstream timing behaviour for Groq/OpenRouter under degradation was not observed (no live
  call was made, by design). The chosen 30 s / 60 s values are engineering defaults derived from
  the 2-thread pool constraint, not from measured p99 latency of these providers. If real p99
  first-token latency exceeds 30 s for the configured model, the correct response is to raise
  `AI_PROVIDER_TIMEOUT_SECONDS` (an env override exists for exactly this), not to remove the bound.
- Whether an operator will ever set the `AI_*` overrides in production is unverified; no deployment
  configuration was changed.

# Architectural concerns

- **The bound is per-request, not per-conversation.** A very long `conversation_history` is sent
  in one request; the timeout bounds response latency, not prompt size or token throughput. Out of
  scope for D-01.
- **Two retry layers used to exist by accident** (module loop × SDK loop). This is now impossible
  by construction (`max_retries=0`), but the same double-retry trap remains possible in
  `backend/test_openrouter.py`, which constructs its own client with no `timeout` and no
  `max_retries`. That is a live-network smoke test, not production code, and it was deliberately
  left untouched.
- **Errors are classified from exception types, not from response bodies.** A provider that returns
  HTTP 200 with an error payload is treated as success and handled by the pre-existing
  empty-response retry. Unchanged from pre-fix behaviour.
- **The pre-existing unused `import inspect`** (F-7) remains. Removing it would be an unrelated
  cleanup.

# Existing strengths

- `services/ai/provider.py` already abstracted provider selection behind `get_provider()`, so the
  timeout/retry bound had a single, natural home and no call site outside
  `openai_provider.py` needed to change.
- The pre-fix module already had correct request construction (system prompt + filtered history,
  `reasoning_effort` only for the `openai/gpt-oss*` family, `reasoning_effort="none"` for
  vision), correct Groq/OpenRouter selection, and correct defensive think-tag cleanup. All of it
  is preserved and now pinned by parity tests.
- The pre-fix error contract (`RuntimeError` wrapping with the provider name) is preserved exactly,
  so no caller needed updating.
- `backend/conftest.py` already provides an isolated in-memory database for tests, which is why
  the new suite needs no fixtures or cleanup.

# Recommended next steps

1. Set `AI_PROVIDER_TIMEOUT_SECONDS` (and the vision equivalent) in the production environment if
   measured p99 latency for the configured model exceeds the 30 s / 60 s defaults.
2. Decide the disposition of the orphaned `backend/models/nano customer.py` (F-8) — it is imported
   by nothing and is a truncated duplicate of `backend/models/customer.py`; deleting it is a
   separate, authorized task.
3. Give `backend/test_openrouter.py` an explicit `timeout=`/`max_retries=` and a skip guard so it
   cannot hang a future CI run (optional, test-only).
4. Consider a per-conversation request-size cap as a separate finding; D-01 bounds latency, not
   payload.

# Files affected

Modified — exactly one source file:

- `backend/services/ai/openai_provider.py` (SHA-256 after fix
  `fb3a71be284b6566bf3e944f4ec49ee93b6cbf67453e316cb636a3d2d0d09b03`; before fix
  `2a2bae9c91e966af89feb65e1edefa96572cf948dc7fb8d280cd510411f98184`)

Created:

- `backend/test_provider_resilience.py` (47 tests, 1179 lines; SHA-256
  `e27af93b1693ab2b6f10dca3de3f582831d7c449ab5d75bd3029bf14e5449873`)
- `OPENCODE_REPORTS/D01_IMPLEMENTATION_REPORT.md` (this report)

Not touched, confirmed by unchanged hash: `backend/services/ai/agent.py` (**D-02**, see
Verification), `backend/services/ai/provider.py`, `backend/app.py`, `backend/conftest.py`, and every
pre-existing test file.

## Implementation map — `backend/services/ai/openai_provider.py`

| Location | Change |
|---|---|
| `:49` | `OPENAI_CLIENT_MAX_RETRIES = 0` — the SDK's own retry loop is disabled |
| `:53-74` | Explicit policy defaults (text 5/30 s, 2 attempts, 45 s deadline, 0.5 s backoff; vision 60 s, 2 attempts, 90 s deadline) |
| `:79` | `TRANSIENT_STATUS_CODES = {408, 409, 429}` (all 5xx handled separately) |
| `:86` | `_CallPolicy` — one bounded policy per provider operation |
| `:99` | `_env_number()` — env override parsing that falls back to the documented default on any invalid or out-of-range value |
| `:143` / `:185` | `_text_call_policy()` / `_vision_call_policy()` — the two policies, each reading its own env keys |
| `:227` | `_build_httpx_timeout()` — every httpx timeout component set explicitly; no default inherited |
| `:247` | `_is_transient_provider_error()` — transient = `APITimeoutError`/`APIConnectionError`, 408/409/429, any 5xx, raw `httpx` timeout/transport errors; everything else permanent |
| `:312-360` | `__init__` — both clients now receive `timeout=client_timeout` and `max_retries=OPENAI_CLIENT_MAX_RETRIES`; selection logic untouched |
| `:373-571` | `_create_with_bounded_retries()` — the single bounded loop: deadline check at each attempt boundary, per-attempt timeout clamped to the remaining budget, transient-only retry, preserved no-choices/empty-response retry and messages |
| `:573-608` | `_sleep_before_retry()` — bounded exponential backoff, clamped to the remaining deadline |
| `:610-729` | `generate()` — same request construction and success path; now delegates to the helper |
| `:731-859` | `analyze_image()` — same request shape, model, `reasoning_effort="none"`, and think-tag cleanup; now delegates to the helper with the vision policy |

Environment overrides (all optional, all fall back to the defaults above on invalid input):

`AI_PROVIDER_CONNECT_TIMEOUT_SECONDS`, `AI_PROVIDER_TIMEOUT_SECONDS`, `AI_PROVIDER_MAX_ATTEMPTS`,
`AI_PROVIDER_DEADLINE_SECONDS`, `AI_PROVIDER_RETRY_BACKOFF_SECONDS`, `AI_VISION_TIMEOUT_SECONDS`,
`AI_VISION_MAX_ATTEMPTS`, `AI_VISION_DEADLINE_SECONDS`.

# Verification

VCS state: this working directory is **not** a git repository.

```
$ git status
fatal: not a git repository (or any of the parent directories): .git
```

No commit, stage, push, stash, or history operation was performed or is possible. Change integrity
was verified by content hash instead, against the 61-file baseline snapshot taken before D-02
(`/tmp/opencode/baseline_py_hashes.txt`):

```
baseline files : 61
current files  : 64

CHANGED since baseline (2):
   backend/services/ai/agent.py            <- D-02, verified unchanged by D-01
   backend/services/ai/openai_provider.py  <- D-01
ADDED since baseline (3):
   backend/test_pending_order_empty_modify.py  <- D-02
   backend/test_provider_resilience.py         <- D-01
   backend/models/nano customer.py             <- pre-existing orphan, NOT created by this task
REMOVED since baseline (0)
```

(The stray `nano customer.py` is absent from the baseline snapshot only because its embedded space
broke the snapshot command's filename handling; its mtime is 2026-09-20, six days before this task.
It is flagged as F-8 and was not modified.)

## D-02 integrity

Both D-02 files are byte-identical to their post-D-02 state, confirmed by hash:

```
$ sha256sum backend/services/ai/agent.py backend/test_pending_order_empty_modify.py
ced32b56b8fe58010448a452c59bfb3a7bd22242d0f3eef314ddcf91fc4d3bf4  backend/services/ai/agent.py
597dde7cba514b0d9236b4bff228bd56b4b165f8e11d1619b92c5b441c6ea80c  backend/test_pending_order_empty_modify.py
```

Both match the values recorded in `OPENCODE_REPORTS/D02_IMPLEMENTATION_REPORT.md`. The full-suite
run (T-4) also re-ran all 9 D-02 regression tests successfully.

## D-01 file hashes

```
fb3a71be284b6566bf3e944f4ec49ee93b6cbf67453e316cb636a3d2d0d09b03  backend/services/ai/openai_provider.py
e27af93b1693ab2b6f10dca3de3f582831d7c449ab5d75bd3029bf14e5449873  backend/test_provider_resilience.py
2a2bae9c91e966af89feb65e1edefa96572cf948dc7fb8d280cd510411f98184  /tmp/opencode/openai_provider.py.d01_original
fb3a71be284b6566bf3e944f4ec49ee93b6cbf67453e316cb636a3d2d0d09b03  /tmp/opencode/openai_provider.py.d01_fixed
```

The third line proves the pre-fix file was restored back to the exact fixed version after the
non-vacuity experiment; no experimental state remains in the repository.

Explicit confirmations:

- **No external contact.** Groq, OpenRouter, OpenAI, PayDunya, and Meta were never called. Every
  test drives an in-process `httpx.MockTransport`; no socket is opened.
- **No D-02 regression.** `agent.py` and its regression suite are byte-identical (above).
- **No unrelated fixes.** The only behavioural change in the repository is the timeout/attempt/
  deadline bound in `openai_provider.py`. The 41 pre-existing tests pass unchanged.
- **No report overwritten.** `D02_IMPLEMENTATION_REPORT.md`, `CRITICAL_FINDINGS_VERIFICATION.md`,
  and `WORKFLOW_RULES.md` are untouched; this is a new file.

# Final status

**COMPLETE — D-01 fixed, regression-covered, and verified.**

- Defect: clients built with no `timeout` and no `max_retries` (600 s read, 2 SDK retries), a manual
  loop that retried every exception including permanent 4xx, and no aggregate deadline — 6 upstream
  requests and up to an hour of blocked wall clock for one customer message on a 2-thread pool.
- Fix: explicit `timeout` + `max_retries=0` on both clients, one bounded retry loop shared by
  `generate()` and `analyze_image()` with per-attempt timeout, attempt count, total deadline,
  transient-only classification, and deadline-clamped backoff.
  Location: `backend/services/ai/openai_provider.py:49-608` (policy and loop), `:312-360` (clients).
- Evidence: 6 → 2 upstream requests and `read=600` → `read=30` measured on the same probe; 23 of
  47 new tests fail against the preserved original.
- Tests: 47 new tests pass offline; 77 relevant pass; full suite 97 passed; `compileall` exit 0.
