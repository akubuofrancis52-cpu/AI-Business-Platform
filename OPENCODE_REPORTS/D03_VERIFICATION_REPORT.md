# D-03 Verification Report

# Scope

**Read-only verification.** No production code, test, configuration, dependency, or database file
was modified. The only file written inside the repository is this report. The reproduction harness
lives outside the repository at `/tmp/opencode/d03_repro.py`.

Finding under verification, as stated in the baseline audit (`OPENCODE_REPORT.md:638-654`):

> **D-03 — No runtime provider failover.** `OpenAIProvider` selects Groq *or* OpenRouter once at
> construction from environment variables. If the selected provider returns 429 or 5xx, the request
> fails; the other provider is never attempted.

In scope (read-only inspection):

- `backend/services/ai/openai_provider.py` (provider selection, request execution, `analyze_image`)
- `backend/services/ai/provider.py` (the `get_provider()` factory)
- every call site that reaches an LLM (listed under *Call-site impact*)
- all provider-related tests

Explicitly out of scope and not touched: D-01 (fixed, `D01_IMPLEMENTATION_REPORT.md`), D-02 (fixed,
`D02_IMPLEMENTATION_REPORT.md`), D-04 and D-05 — although those two are *referenced* where D-03's
evidence overlaps them, because they are the direct constraints on any future failover work.

Environment: `.venv/bin/python` — Python 3.14.4, `openai` 2.50.0, `httpx` 0.28.1, pytest 9.1.1.
This directory is **not** a git repository; no VCS operation was performed or is possible.

Line numbers in this report refer to the **current** post-D-01/post-D-02 tree. The baseline audit
cites pre-fix line numbers (e.g. `openai_provider.py:29-71`); those have shifted and are mapped in
*Documentation mismatch* and *Failover evidence*.

# Current provider-selection behavior

## How the primary provider is selected

`backend/services/ai/openai_provider.py:312-372` — `OpenAIProvider.__init__`:

| Location | Behavior |
|---|---|
| `:313-318` | `self.groq_api_key = os.getenv("GROQ_API_KEY")` |
| `:319-322` | `self.openrouter_api_key = os.getenv("OPENROUTER_API_KEY")` |
| `:334-350` | `if self.groq_api_key:` → build **one** Groq client, `provider_name = "Groq"` (`:343`) |
| `:351-365` | `elif self.openrouter_api_key:` → build **one** OpenRouter client, `provider_name = "OpenRouter"` (`:359`) |
| `:367-372` | `else:` → `raise RuntimeError("Neither GROQ_API_KEY nor OPENROUTER_API_KEY is configured.")` |

Selection is a plain `if/elif` on two environment variables. **Proven** by reading `:312-372` and
confirmed at runtime by the reproduction (Case F: same code, only env changed, different primary).

## Is the selection made once at construction?

**Yes — proven.** `self.client` is assigned in exactly two places in the entire module, both inside
`__init__`:

```
$ grep -n "self.client" backend/services/ai/openai_provider.py
336:            self.client = OpenAI(
352:            self.client = OpenAI(
452:                    self.client          <- read, not assignment
```

`self.provider_name` is likewise assigned only at `:343` and `:359`, both in `__init__`. There is no
re-assignment on any code path, including the error path. Confirmed at runtime in reproduction
Cases A–D: after a raised failure, `provider.provider_name` is still `Groq` and
`provider.client.base_url` is still `https://api.groq.com/openai/v1/`.

## Can one `OpenAIProvider` instance contain both Groq and OpenRouter clients?

**No — proven.** The instance attribute set observed at runtime is exactly:

```
instance attrs : client, groq_api_key, model, openrouter_api_key, provider_name
```

There is one `client` attribute and it is singular (`openai_provider.py:336` **or** `:352`, never
both). A secondary/secondary-client/health/failure-counter attribute does not exist — the
reproduction explicitly probed for `secondary_client`, `openrouter_client`, `clients`,
`fallback_client`, `health`, `failure_count`, `cooldown_until` and found none.

Note a subtlety that is easy to misread: `self.openrouter_api_key` **is** stored on a Groq-primary
instance (`openai_provider.py:319-322`). The key is retained, but no OpenRouter client is ever
constructed from it, so it is not a "usable secondary provider" — it is an unused string.

## Does the current implementation retain any usable secondary provider?

**No — proven.** Retained: the *credential string* only. Not retained: a second client, a second
model choice, or any per-provider state. Reproduction Case A ran with both keys set and Groq
returning 429 while the fake OpenRouter was configured to return 200; the observed request count to
`openrouter.ai` was **0**.

# Runtime failure behavior

`generate()` (`openai_provider.py:610-729`) delegates to `_create_with_bounded_retries()`
(`:373-571`). `analyze_image()` (`:731-859`) delegates to the same helper with the vision policy.

The helper's control flow, mapped to the question's categories:

| Injected condition | Classification | Observed behavior | Category |
|---|---|---|---|
| HTTP 408 | transient (`TRANSIENT_STATUS_CODES`, `:79-84`) | retried against the **same** client, then raises | **A** |
| HTTP 409 | transient (`TRANSIENT_STATUS_CODES`) | retried same client, then raises | **A** |
| HTTP 429 | transient (`TRANSIENT_STATUS_CODES`) | retried same client, then raises | **A** |
| HTTP 500 / 502 / 503 / 504 | transient (`status_code >= 500`, `:283`) | retried same client, then raises | **A** |
| connection read timeout | transient (`APITimeoutError` / `httpx.TimeoutException`, `:271-281`) | retried same client, then raises | **A** |
| connection failure | transient (`APIConnectionError` / `httpx.TransportError`) | retried same client, then raises | **A** |
| HTTP 400/401/403/404/422 | permanent (`:285-287`) | **not** retried, raises on the first attempt | **C** |
| malformed / unparseable response | permanent | **not** retried, raises | **C** |
| HTTP 200 with no `choices` | recoverable, not an exception | retried same client, then raises | **A** |
| HTTP 200 with empty content | recoverable, not an exception | retried same client, then raises | **A** |

Answer to "does the code A/B/C/D": it is **A** for every transient/upstream condition and **C** for
permanent conditions. It is **never B** — there is no code path in which a different provider is
tried. The single exception to "A or C" is the think-tag post-processing check in `analyze_image`
(`:825-836`), which raises immediately without a retry; that is **C** and is pre-existing behavior,
not a provider decision.

Every failure is re-wrapped by the caller into
`RuntimeError(f"{self.provider_name} request failed: {exc}")` (`generate`, `:718-723`) or
`RuntimeError(f"{self.provider_name} vision request failed: {exc}")` (`analyze_image`, `:851-856`).
Observed verbatim in the reproduction:

```
RuntimeError: Groq request failed: Error code: 429 - {...}          [cause: RateLimitError]
RuntimeError: Groq request failed: Error code: 500 - {...}          [cause: InternalServerError]
RuntimeError: Groq request failed: Request timed out.               [cause: APITimeoutError]
RuntimeError: Groq request failed: Connection error.                [cause: APIConnectionError]
RuntimeError: OpenRouter request failed: Error code: 429 - {...}
```

All four were observed; **proven**, not inferred.

# Failover evidence

| Question | Answer | Proof | Status |
|---|---|---|---|
| Any runtime Groq → OpenRouter transition? | **No** | `:336` vs `:352` are mutually exclusive branches in `__init__`; Case A: Groq 429 + OpenRouter would return 200 → 0 OpenRouter requests | proven |
| Any runtime OpenRouter → Groq transition? | **No, and structurally impossible** | OpenRouter becomes primary only when `GROQ_API_KEY` is absent, in which case `self.groq_api_key is None` and no Groq client can be built. Case H proved `groq_api_key` is `None` on an OpenRouter-primary instance. | proven |
| Any circuit breaker? | **No** | No matching symbol anywhere: `grep -rniE "circuit[_ ]?breaker\|cooldown\|health_?check\|is_healthy"` over `backend/` returns no provider-circuit-breaker hit | proven (negative grep) |
| Any health state? | **No** | Instance attribute set contains no health field (reproduction output) | proven |
| Any cooldown? | **No** | No `cooldown` symbol; no timestamp/gating logic in the module | proven |
| Any provider failure counter? | **No** | No `failure_count`/counter attribute; the loop counter at `:389-392` is local to one call and discarded | proven |
| Is provider health shared across requests or instances? | **No — no health exists to share** | Case E: 3 sequential `generate()` calls on one instance after 429 produced 6 Groq requests and 0 OpenRouter requests, with byte-identical behavior on every call — no degradation, no skip, no remembered state | proven |

The D-01 fix did **not** change any of this; it added the bounded retry loop that D-03 observes
above. The D-01 report's own test
`backend/test_provider_resilience.py:1163-1179 test_no_runtime_failover_is_attempted_after_a_failure`
asserts `len(constructor_calls) == 1` and that the single client targets Groq — the repository now
has an explicit regression test *pinning the absence* of failover.

# Call-site impact

## Every LLM call site and how it obtains a provider

| Call site | How the provider is obtained | Consequence for failover |
|---|---|---|
| `backend/services/ai/provider.py:37` | `return OpenAIProvider()` — **a brand-new instance on every call** | `get_provider()` is a factory, not a registry; nothing is shared between calls |
| `backend/app.py:58` imports `get_provider`; `app.py:5415` | `get_provider()` then `analyze_image(...)` | new instance per image message |
| `backend/services/ai/agent.py:8296-8305` | local `provider = None` + `nonlocal provider` cache, so **one instance per `run_agent()` invocation**, all LLM calls in that turn share it | within a turn, one client forever |
| `backend/services/ai/agent.py:9` + `:2511` | `_translate_order_text_cached` constructs `OpenAIProvider()`; the function is `@lru_cache(maxsize=256)` | provider built once per distinct (text, language) pair and cached |
| `backend/services/ai/agent.py:9099`, `:10102` | `get_provider().generate(...)` inline | new instance per call |
| `backend/services/ai/agent.py:8352, 8527, 8561, 8643, 8711, 8747, 8890, 8950, 9734, 9749, 9845, 10161` | `provider=get_provider()` passed into helper calls | all share the one per-turn instance |
| `backend/services/ai/order_extractor.py:671` | `ai = OpenAIProvider()` | fresh instance per extraction |
| `backend/services/ai/order_modifier.py:137` | `provider = OpenAIProvider()` | fresh instance per modification |
| `backend/services/ai_service.py:41`, `:121` | `self.provider = provider or OpenAIProvider()`, held for the `AIService` lifetime; `get_ai_service()` caches a module-level singleton (`ai_service.py:159-166`) | one instance, long-lived |
| `backend/services/chatbot.py:33` | `AIService(provider=provider)` | inherits the above |
| `backend/services/ai/agent_backup_before_speed_fix.py:1296, 1944, 2801` | `OpenAIProvider()` | backup file, not imported at runtime (verified: no importer references it) |

## Would failover be possible without changing callers?

**Inferred, not proven, because no failover was implemented and no prototype was written.**
Reasoning from the traced code: failover requires an `OpenAIProvider` instance to hold a second
client and a selection step inside the request path. Both belong inside
`openai_provider.py`, whose public surface is `generate(...)` and `analyze_image(...)` with
unchanged signatures. No caller in the table above passes a provider, selects a provider, or
inspects `provider_name` for text generation. Therefore a change confined to
`openai_provider.py` would reach all call sites without caller edits. This is a design inference
from the call graph, and per the task's rules it is labelled as such rather than asserted as fact.

## Would construction patterns interfere with failover?

**Partly — one real constraint, proven.** Because `provider.py:37` builds a fresh
`OpenAIProvider()` on every `get_provider()` call, any failover state that is per-instance and
non-static (a "primary is currently unhealthy" flag) would be discarded immediately, and the
rebuild would reselect from the unchanged environment — i.e. straight back to the same failing
provider. A cross-request breaker would therefore have to be module-level or class-level state, or
the call sites would have to be changed to reuse instances. Both are observations about the current
code, not design recommendations.

Case F proves the reselection behavior: with `GROQ_API_KEY` set the instance is Groq; after removing
that variable a newly constructed instance is OpenRouter. Selection is a pure function of the
environment at construction time — nothing else influences it.

# Reproduction setup

- **Harness**: `/tmp/opencode/d03_repro.py` (outside the repository; not imported by any repo code).
- **Fully offline.** Every HTTP response is produced by an in-process `httpx.MockTransport`
  installed at the exact seam the module uses: the script rebinds
  `services.ai.openai_provider.OpenAI` to a factory that injects
  `httpx.Client(transport=httpx.MockTransport(handler))`. No socket is opened. Groq, OpenRouter,
  OpenAI, Meta and PayDunya were never contacted.
- **Host-aware fake network**: the handler answers by `request.url.host`, so `api.groq.com` and
  `openrouter.ai` can be scripted independently. This is what makes the result meaningful: the
  secondary provider is *configured to succeed*, so a single failover request would be observable.
- **Both keys set** by default (fake values) so OpenRouter is genuinely available and unused.
- **Backoff zeroed** via `AI_PROVIDER_RETRY_BACKOFF_SECONDS=0` so the run is fast and deterministic;
  retry count itself is the thing under test.
- **Recorded per case**: number of `OpenAI(...)` constructions and their `base_url`, the instance
  attribute set, `provider_name`, the returned value or the exception with its `__cause__`, the
  ordered host list of every request, and whether any secondary/health attribute exists.
- **Results artifact**: `/tmp/opencode/d03_repro_results.json`.
- **Command**:
  `.venv/bin/python /tmp/opencode/d03_repro.py` (run from the repository root, exit 0).

# Reproduction results

| Case | Injected | Primary | Requests to primary | Requests to secondary | Outcome |
|---|---|---|---|---|---|
| A | Groq 429, OpenRouter would return 200 | Groq | 2 | **0** | `RuntimeError` (cause `RateLimitError`) |
| B | Groq 500, OpenRouter would return 200 | Groq | 2 | **0** | `RuntimeError` (cause `InternalServerError`) |
| C | Groq 200 | Groq | 1 | **0** | returned `'SUCCESS FROM api.groq.com'` |
| D | Groq 500, OpenRouter 500 | Groq | 2 | **0** | `RuntimeError` (cause `InternalServerError`) |
| D2 | Groq read timeout, OpenRouter 200 | Groq | 2 | **0** | `RuntimeError` (cause `APITimeoutError`) |
| D3 | Groq connection refused, OpenRouter 200 | Groq | 2 | **0** | `RuntimeError` (cause `APIConnectionError`) |
| E | Groq 429, three sequential calls on **one** instance | Groq | 6 | **0** | all three raised; identical behavior every call |
| F | same env → new instance with `GROQ_API_KEY` removed | — | — | — | instance 1 `Groq`, instance 2 `OpenRouter` (env-time selection only) |
| G | `analyze_image` on an OpenRouter-primary instance | OpenRouter | 0 | — | `RuntimeError("Vision image analysis currently requires the Groq provider.")`, **no HTTP request issued** |
| H | OpenRouter primary 429 (no Groq key present) | OpenRouter | 2 | **0** (Groq) | `RuntimeError` (cause `RateLimitError`); `groq_api_key` is `None` |

Machine summary emitted by the harness:

```
cases with a measurable primary : 9
TOTAL requests to the NON-primary provider: 0
D-03 VERDICT SIGNAL: no failover observed (0 requests to any secondary)
```

Interpretation, stated as inference from the measurements above: in 9 measurable cases — including
cases where the primary failed with 429, 500, a read timeout, and a refused connection, while a
working secondary was configured and scripted to succeed — the implementation issued **zero**
requests to any non-primary provider and raised instead. The finding is therefore reproducible
offline and deterministic.

# Vision/provider capability analysis

`analyze_image()` (`openai_provider.py:731-859`):

- `:749-753` — `if self.provider_name != "Groq": raise RuntimeError("Vision image analysis
  currently requires the Groq provider.")`. The guard runs **before** any HTTP call.
- `:755-759` — the vision model is read from `GROQ_VISION_MODEL` (default `qwen/qwen3.8-27b`).
  `grep -rn "VISION_MODEL" --include=*.py backend/` returns only that line; there is **no**
  `OPENROUTER_VISION_MODEL` and no OpenRouter vision model mapping anywhere.
- Reproduction Case G confirms the guard is pre-network: `requests seen : []`.

Consequences, all **proven** unless marked:

- Vision cannot fail over in either direction, because it cannot run on the only provider it is not
  currently bound to. If a text call failed over to OpenRouter, a subsequent vision call would hit
  the `:749` guard and raise.
- Any future failover must treat vision as a **capability-aware** decision, not a transparent
  transport concern: a text-only failover to OpenRouter silently disables the image feature for that
  request path. The one vision call site, `backend/app.py:5415-5420`, calls `analyze_image`
  unconditionally for every inbound WhatsApp image.
- This is the same defect the baseline audit already recorded as **D-04**
  (`OPENCODE_REPORT.md:657-680`), which is out of scope here and was not re-litigated. D-03 and D-04
  must be designed together; fixing D-03 alone would push a new failure mode into the image path.

# Existing test coverage

Searched all `backend/test_*.py` for provider/failover/fallback/switch/secondary assertions.

**No test proves runtime failover, because runtime failover does not exist.** Proven by the negative
grep and by the reproduction.

What exists:

| Test | Location | What it actually proves |
|---|---|---|
| `test_groq_is_still_preferred_when_both_keys_exist` | `backend/test_provider_resilience.py:1116-1132` | **selection** at construction: with both keys set, exactly 1 client is built and it targets Groq. Not failover. |
| `test_openrouter_is_used_when_groq_is_absent` | `:1135-1147` | **selection** at construction when the Groq key is missing. Not failover. |
| `test_missing_keys_still_raise_at_construction` | `:1150-1160` | neither key → `RuntimeError`. Not failover. |
| `test_no_runtime_failover_is_attempted_after_a_failure` | `:1163-1179` | **pins the absence** of failover: after a 500, exactly 1 client was ever built, it targets Groq, and the request count equals the attempt limit. This is the closest thing to a failover test, and it asserts the *negative*. |
| `test_openrouter_client_receives_the_same_bounds` | `:450-...` | timeout/retry bounds on the OpenRouter branch. Not failover. |
| `test_openrouter_connection` | `backend/test_openrouter.py:11` | live-network smoke test, asserts only `response.choices` and non-`None` content. No timeout/retry/failover assertion; skipped in this environment. |

Per the task's instruction, the first three are **selection** tests and are explicitly not counted as
failover tests. The genuine coverage gap: there is no test that (a) fails the primary and asserts
the secondary is contacted, nor (b) asserts a bounded attempt budget *across* providers. Any future
failover implementation must add both, offline, via `httpx.MockTransport` as in the D-01 suite.

Current state of the suite, run read-only for this report:
`.venv/bin/python -m pytest backend/test_provider_resilience.py -q` → **47 passed**.

# Documentation mismatch

| # | Location | Text | Reality | Assessment |
|---|---|---|---|---|
| M-1 | `backend/services/ai/openai_provider.py:301-302` (class docstring) | "Uses Groq when `GROQ_API_KEY` is available. **Falls back to OpenRouter when it is not.**" | "when it is not" = when the variable is *not set at construction time*. There is no runtime fallback. | **Mild mismatch, misleading wording.** The baseline audit called this out (`OPENCODE_REPORT.md:640-643`). A reader scanning for the word "Falls back" will reasonably infer a runtime failover that does not exist. **Proven** by the reproduction. |
| M-2 | `backend/services/ai/provider.py:28-31` | "OpenAIProvider internally selects: 1. Groq when `GROQ_API_KEY` is configured. 2. OpenRouter when `GROQ_API_KEY` is unavailable." | accurate | **No mismatch.** This docstring correctly describes env-time selection and avoids the word "fallback". Useful contrast with M-1. |
| M-3 | `backend/services/ai/openai_provider.py:304-306` | "Supports: - Normal text generation - Vision/image analysis" | text works on both providers; **vision raises on OpenRouter** (`:749-753`) | **Mismatch.** Vision is advertised without qualification, on a class whose vision path only works on one of its two providers. Same defect as D-04; recorded here because it is a documentation defect visible from the same docstring. **Proven** by Case G. |
| M-4 | `backend/services/ai/openai_provider.py:24-46` (module header) | describes the bounded timeout/attempt/deadline policy and `max_retries=0` | accurate | **No mismatch.** It says nothing about failover, so it neither promises nor denies it. |
| M-5 | `OPENCODE_REPORT.md:220-231` | "This is startup/environment selection, not runtime failover. There is no second attempt on a different provider, no circuit breaker, and no health state." | accurate | **No mismatch.** The baseline audit was correct; this verification independently reproduces its claim. |

Only the class docstring (M-1) uses failover language. Note that M-1's line numbers shifted from the
audit's `:21-22` to `:301-302` because of the D-01 change; the text is unchanged.

# Verdict

## CONFIRMED

D-03 is **CONFIRMED**: there is no runtime provider failover in the LLM chat/vision path.

Basis, in order of strength:

1. **Structural (strongest).** `self.client` is assigned in exactly two mutually exclusive branches
   of `__init__` (`openai_provider.py:336`, `:352`) and never reassigned; `provider_name` likewise
   (`:343`, `:359`). A single instance therefore cannot hold or reach two providers.
2. **Reproduction.** 9 measurable offline cases, including 429 / 500 / read-timeout /
   connection-refused on the primary while a scripted-to-succeed secondary was configured:
   **0 requests to any non-primary provider**, every case raised instead.
3. **Negative search.** No circuit breaker, cooldown, health state, failure counter, or
   secondary-provider symbol anywhere under `backend/`.
4. **Behavioral persistence.** Case E: three sequential calls on one instance after a 429 produced
   byte-identical behavior every time — no remembered degradation, no skip, no switch.

The finding's *mechanism* is proven by code and reproduction. As with D-01, no real production
Groq outage or rate-limit event was observed in this session (that would require a live upstream);
what is proven is that **if** such an event occurs, the current code has no recovery path other than
its bounded retry against the same provider.

# Recommended design options

Presented as options, not as verified facts. Nothing below was implemented or prototyped, and no
claim is made about how any option performs in production.

**Option 1 — Secondary client inside `OpenAIProvider` (smallest surface change).**
Construct both clients when both keys are present, keep the existing public signatures, and on a
transient exhaustion of the primary's attempt budget, try the secondary. Reach every call site
without caller edits (inferred from the call graph, see *Call-site impact*). Open question: the
existing per-call deadline is already partly consumed by the primary's retries, so the failover
attempt needs an explicit remaining-budget rule.

**Option 2 — Provider-list loop, mirroring the pattern already in this subsystem.**
`backend/services/ai/tts_service.py:246-290` already implements exactly this shape for TTS: build a
list of configured providers (`:246-252`), iterate (`:258`), try each, collect failures
(`:276`), continue to the next on any exception (`:275`), and raise an aggregated error naming
every provider (`:291-295`). Reusing that proven in-repo idiom for chat would keep the two
subsystems consistent. This is the lowest-risk option by the repository's own precedent, though it
is still a behavior change to the LLM path.

**Option 3 — Process-level health/breaker shared across instances.**
Needed if the breaker must survive `provider.py:37`'s per-call construction; otherwise a breaker
would be discarded on every `get_provider()`. Requires deciding where the state lives (module-level
vs class-level) and how it is reset. Higher blast radius because it introduces shared mutable state
into a 2-thread executor.

**For all options — the vision constraint is not optional.** `analyze_image`'s `:749` guard and the
absence of any OpenRouter vision model mean a naive text failover would break the image path
(`app.py:5415`). Any design must make capability explicit (e.g. a `supports_vision` property on
`AIProvider`, as D-04 already suggests) so callers degrade deliberately rather than by exception.

**Documentation:** M-1 and M-3 should be corrected in the same change, whichever option is chosen.

# Risks / unresolved questions

- **Unverified: real provider behaviour.** No live Groq/OpenRouter call was made. Whether OpenRouter
  is actually available as a secondary depends on the deployed environment (`OPENROUTER_API_KEY`
  present, model availability, rate limits) — none of which is observable from this repository.
  There is no `.env` in the repo, so no credential is committed or readable here.
- **Unverified: which key is set in production.** Every selection statement in this report is
  conditional. In a Groq-key-only deployment, OpenRouter is not merely unused, it is unconfigured.
- **Unverified: latency budget.** A failover attempt adds a second provider's cold-start latency on
  the failure path. With a 2-thread pool and the D-01 deadline of 45 s (text) / 90 s (vision), a
  failover that respects the same deadline may have very little room. Not measured.
- **Unverified: `lru_cache` interaction.** `agent.py:2511` builds a provider inside an
  `@lru_cache(maxsize=256)`-decorated function, so that provider instance is cached for the process
  lifetime. Any per-instance health state would be cached with it — noted, not analyzed.
- **Uncertain: idempotency/cost implications.** Failing over a text request that the primary may
  have actually processed (e.g. a read timeout after the upstream committed) would double-charge
  tokens on the secondary. Whether the current call sites are safe to retry across providers was
  **not** analyzed and should be settled before any implementation.
- **Uncertain: `agent_backup_before_speed_fix.py`** also constructs providers (`:1296, 1944,
  2801`). No importer references it, so it appears dead, but it was not deleted or analyzed — if it
  is ever restored, it would need the same treatment.
- **Not assessed:** the ordering/payment consequences of a partially-failed turn (a failover after
  `agent_tools` has already mutated state). Out of scope for D-03 and untouched.

# Verification that repository source was not modified

Integrity was verified by content hash across all 64 `backend/**/*.py` files, snapshotted before
the reproduction ran and compared after:

```
files before: 64  files after: 64
CHANGED: none
ADDED  : none
REMOVED: none
```

No test was added, edited, or removed — `backend/` still contains exactly the same 9 `test_*.py`
files as before this task:

```
test_agent_regression.py   test_openrouter.py               test_recommendation_guardrails.py
test_classifier.py         test_order_pipeline.py           test_whatsapp_idempotency.py
test_pending_order_empty_modify.py                          test_provider_resilience.py
test_recommendation_evaluation.py
```

Explicit confirmations:

- **No production code modified.** `openai_provider.py`, `provider.py`, `agent.py`, `app.py`,
  `ai_service.py`, `chatbot.py`, `order_extractor.py`, `order_modifier.py` are byte-identical to
  their pre-task state.
- **No failover implemented.** No new client, no secondary attribute, no breaker, no health state —
  the implementation is exactly what it was before this task.
- **No permanent test added.** The only file created inside the repository is this report. The
  reproduction harness and its results are outside the repository at `/tmp/opencode/`.
- **No external service contacted.** Groq, OpenRouter, OpenAI, Meta and PayDunya were never
  reached. Every observed HTTP interaction was served by an in-process `httpx.MockTransport`; the
  only way to know this is a genuine proof is that no socket is created by `MockTransport`.
- **No dependency, configuration, or database change.** No `pip install`, no `.env`, no migration,
  no settings file touched.
- **No existing report overwritten.** `WORKFLOW_RULES.md`, `CRITICAL_FINDINGS_VERIFICATION.md`,
  `D01_IMPLEMENTATION_REPORT.md`, and `D02_IMPLEMENTATION_REPORT.md` retain their prior content and
  timestamps. This is a new file at a previously unused path.
- **Byproduct disclosed.** Importing the module and running pytest created/refreshed
  `__pycache__/` byte-code directories under `backend/`. These are not source files, are excluded
  from the hash comparison, and are the normal artifact of running any test in this repository (the
  same category was already recorded as F-4 in `OPENCODE_REPORTS/WORKFLOW_RULES.md`). If a pristine
  tree is required, `__pycache__/` can be deleted — no source depends on it.

Commands executed in this task, for the record:

```
grep / sed / awk    read-only inspection of provider.py, openai_provider.py, agent.py, app.py,
                    ai_service.py, chatbot.py, order_extractor.py, order_modifier.py, tts_service.py,
                    and all backend/test_*.py
.venv/bin/python -m compileall -q backend          (pre-existing byproduct; exit 0)
.venv/bin/python /tmp/opencode/d03_repro.py        (offline reproduction; exit 0)
.venv/bin/python -m pytest backend/test_provider_resilience.py -q     (read-only run; 47 passed)
```

Artifacts retained outside the repository for audit:
`/tmp/opencode/d03_repro.py`, `/tmp/opencode/d03_repro_results.json`,
`/tmp/opencode/d03_pre_repro_hashes.txt`.
