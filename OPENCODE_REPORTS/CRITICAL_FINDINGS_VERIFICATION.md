# CRITICAL FINDINGS VERIFICATION — Second, Independent, Read-Only Pass

# Date
2026-09-26

# Repository / project path
`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI (Python 3.14 / Flask backend, SQLAlchemy, PostgreSQL in production,
WhatsApp Cloud API + LLM agent ordering pipeline)

Python interpreter used for all verification:
`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main/.venv/bin/python`
(`openai 2.50.0`, `httpx 0.28.1`, pinned identically in `backend/requirements.txt:12,18`)

# Scope
Verification of exactly two findings carried over from a previous AI-agent audit:

- **D-01** — "No HTTP timeout / retry bound in `openai_provider.py`"
- **D-02** — "`modify_pending_order` returns 'empty' before persisting the change"

Nothing else was assessed. No third-party findings, no new findings, no remediation.

# Objective
Independently confirm, disprove, or mark uncertain each of D-01 and D-02 by reading the actual
source, tracing real call paths, and — where possible — executing reproductions **outside the
repository**, then classify each as exactly one of `CONFIRMED` / `DISPROVEN` / `UNCERTAIN`.

# Methodology
1. Full read of the file under test (`backend/services/ai/openai_provider.py`, 388 lines).
2. Full read of the installed SDK internals that actually govern the behaviour
   (`openai/_constants.py`, `openai/_client.py`, `openai/_base_client.py`, `httpx/_config.py`),
   because the effective timeout/retries are set there, not in this repository.
3. Instantiation of the repository's own `OpenAIProvider` and read-back of the *effective*
   client attributes, to replace assumption with observation.
4. Instrumented reproduction using `httpx.MockTransport` (raises `httpx.ReadTimeout`
   instantly) to count real upstream HTTP attempts per logical call without any network I/O
   and without any real 600-second wait.
5. Empirical probe of `httpx` read-timeout semantics against a local trickling HTTP server, to
   determine whether the 600s value is a hard cap or an idle timeout.
6. Full read of `modify_pending_order` and both `confirm_pending_order` implementations, plus
   their three call sites, to trace the persistence boundary.
7. End-to-end reproduction of `modify_pending_order` → `confirm_pending_order` against a
   throwaway in-memory SQLite database, using the **real** functions and the extractor's own
   local fast path (no network, no LLM call).
8. Full existing test-suite execution to establish the coverage baseline.
9. Byte-level before/after snapshot of all 65 repository source files to prove read-only conduct.

All reproduction and probe scripts were written to `/tmp/opencode/`, **outside** the repository.

---

# Findings

| ID | Finding (as stated) | Classification | Confidence |
|----|---------------------|----------------|------------|
| D-01 | No HTTP timeout / retry bound in `openai_provider.py` | **CONFIRMED** | High — proven by code, by live client introspection, and by instrumented attempt counting |
| D-02 | `modify_pending_order` returns "empty" before persisting the change | **CONFIRMED** | High — proven by code trace and by an end-to-end reproduction that created a real `Order` row for the removed item |

Neither finding was disproven. Neither required an "uncertain" classification on its core claim.
Uncertainty is recorded separately, per sub-claim, in the *Uncertain issues* section.

---

# Evidence

## D-01 — evidence

### E-01.1 Client construction passes no timeout and no max_retries (repository-proven)

`backend/services/ai/openai_provider.py:38-57`

```
38:        if self.groq_api_key:
39:
40:            self.client = OpenAI(
41:                api_key=self.groq_api_key,
42:                base_url="https://api.groq.com/openai/v1",
43:            )
...
54:            self.client = OpenAI(
55:                api_key=self.openrouter_api_key,
56:                base_url="https://openrouter.ai/api/v1",
57:            )
```

Complete list of keyword arguments actually passed: `api_key`, `base_url`. Nothing else.
There is no `timeout=`, no `max_retries=`, and no `http_client=` on either branch.

The per-request payload also carries no bound:
`backend/services/ai/openai_provider.py:129-144`

```
129:            request_kwargs = {
130:                "model": self.model,
131:                "messages": messages,
132:                "temperature": temperature,
133:                "max_tokens": max_tokens,
134:            }
...
142:                request_kwargs[
143:                    "reasoning_effort"
144:                ] = "low"
```

Keys present: `model`, `messages`, `temperature`, `max_tokens` (+ `reasoning_effort` for one
model family). No `timeout`, no `max_retries` at request level either. This exhausts every place
in the file where a bound could have been set: **none is set anywhere.**

### E-01.2 What the SDK substitutes (installed-SDK-proven, not repository code)

`.venv/lib/python3.14/site-packages/openai/_constants.py:9-10`

```
 9: DEFAULT_TIMEOUT = httpx.Timeout(timeout=600, connect=5.0)
10: DEFAULT_MAX_RETRIES = 2
```

`.venv/lib/python3.14/site-packages/openai/_client.py:138-139`

```
138:        timeout: float | Timeout | None | NotGiven = not_given,
139:        max_retries: int = DEFAULT_MAX_RETRIES,
```

`.venv/lib/python3.14/site-packages/openai/_base_client.py:901-913` — when `timeout` is
`not_given` and no custom `http_client` is supplied, the client falls back to `DEFAULT_TIMEOUT`:

```
901:        if not is_given(timeout):
...
909:            client_timeout = normalize_httpx_timeout(http_client.timeout) if http_client else None
910:            if http_client and client_timeout != HTTPX_DEFAULT_TIMEOUT:
911:                timeout = client_timeout
912:            else:
913:                timeout = DEFAULT_TIMEOUT
```

**Observed, not assumed.** Constructing the repository's own `OpenAIProvider()` and reading the
resulting client attributes:

```
[generate] provider_name      = Groq
[generate] client.timeout     = Timeout(connect=5.0, read=600, write=600, pool=600)
[generate] client.max_retries = 2
[generate] read timeout secs  = 600
[generate] connect timeout s  = 5.0
```

**Answer to requested item 2 ("Confirm every timeout and max_retries value actually passed"):**
no timeout value is passed at all; no `max_retries` value is passed at all. The effective values
are inherited SDK defaults: `read/write/pool = 600 s`, `connect = 5 s`, `max_retries = 2`.

### E-01.3 The manual retry loop (requested item 3)

`backend/services/ai/openai_provider.py:149` — `for attempt in range(2):`, i.e. **2 iterations**.

Three independent retry triggers inside that loop, each of which can consume the second
iteration:

- `openai_provider.py:162-167` — any `Exception` from `.create()`; re-raise on `attempt == 1`.
- `openai_provider.py:169-183` — response with no `choices`; `continue` on `attempt == 0`,
  `raise RuntimeError` on `attempt == 1`.
- `openai_provider.py:200-213` — empty/whitespace `content`; `continue` on `attempt == 0`,
  `raise RuntimeError` on `attempt == 1`.

`openai_provider.py:236-246` wraps everything into `RuntimeError(f"{provider} request failed: {exc}")`.

### E-01.4 One complete `generate()` execution, traced

`generate()` at `openai_provider.py:73`:
1. `:84-89` build `messages` with a single `system` entry from `prompt`.
2. `:91-123` append `user`/`assistant` history entries; non-dict, unknown-role, and empty-content
   entries are silently dropped.
3. `:127` `ai_start = time.perf_counter()`.
4. `:129-144` build `request_kwargs`; add `reasoning_effort="low"` when provider is Groq and the
   model name starts with `openai/gpt-oss`.
5. `:149` enter `for attempt in range(2)`.
6. `:153-160` one `.create(**request_kwargs)` call.
7. On success with choices and non-empty content (`:185-198`) → `break`.
8. `:215-225` log `[PERF] <provider> <elapsed>s model=<model>`.
9. `:227-232` raise if `content` is still empty.
10. `:234` return `content`; otherwise `:236-246` wrap and re-raise as `RuntimeError`.

Critically, step 6 is where the SDK's *own* retry loop runs, nested inside step 5. The two loops
multiply.

### E-01.5 Maximum upstream HTTP attempts for one logical call (requested item 5)

`.venv/.../openai/_base_client.py:1043` — the SDK's per-request loop is
`for retries_taken in range(max_retries + 1)`, i.e. **`max_retries + 1 = 3` HTTP requests**.

`.venv/.../openai/_base_client.py:1070-1083` — read/connect timeouts are inside the retried set:

```
1070:            except timeout_exceptions() as err:
1071:                log.debug("Encountered a timeout exception", exc_info=True)
1072:
1073:                if remaining_retries > 0:
1074:                    self._sleep_for_retry(...)
1080:                    continue
1082:                log.debug("Raising timeout error")
1083:                raise APITimeoutError(request=request) from err
```

`.venv/.../openai/_base_client.py:1117` + `_should_retry` — 408, 409, 429 and all `>= 500`
responses are also retried.

Arithmetic: `2` manual iterations × `3` SDK attempts = **6 upstream HTTP requests per logical
`generate()` call.**

Measured, not calculated, with an `httpx.MockTransport` that raises `httpx.ReadTimeout`
immediately on every request:

```
generate() raised: RuntimeError
  -> Groq request failed: Request timed out.
UPSTREAM HTTP ATTEMPTS for one logical generate() = 6
SDK backoff sleeps recorded (seconds)            = [0.4549, 0.7569, 0.4225, 0.7709]
  cumulative backoff sleep = 2.405s
```

The four recorded sleeps are the SDK's exponential backoff
(`_calculate_retry_timeout`, `INITIAL_RETRY_DELAY * 2**n` with jitter), two per `.create()` call.
Sleep time is negligible; **stall time is the problem, not retry count.**

### E-01.6 Worst-case wall clock

`600 s read timeout × 3 SDK attempts × 2 manual iterations = 3600 s = 60 minutes`
(plus ~2.4 s of backoff).

This is a **lower bound, not a cap.** `httpx`'s `read` timeout is a per-read (idle) timeout, not a
total request deadline. Proven empirically with a local trickling server
(`/tmp/opencode/probe_read_timeout_semantics.py`, `read` timeout 1.0 s, server trickles for 4 s):

```
[client] httpx read timeout = 1.0s
[server] trickled for 4.40s (read_timeout is 1.0s)
[client] SUCCESS  status=200 wall_clock=4.49s  bytes=11

CONCLUSION: the read timeout is a PER-READ (idle) timeout.
```

So an upstream that dribbles bytes can hold a worker thread **indefinitely**. The practical
worst case is unbounded, not 60 minutes.

### E-01.7 `analyze_image()` inspected separately (requested item 6)

`backend/services/ai/openai_provider.py:248-387`

- `:261-264` rejects an empty data URL.
- `:266-270` hard-requires `provider_name == "Groq"`; raises otherwise.
- `:272-275` vision model from `GROQ_VISION_MODEL`, default `"qwen/qwen3.8-27b"`.
- `:306-316` **exactly one** `.create()` call — there is **no manual retry loop** here.
- `:323-361` raises on no choices / empty text / empty post-`<think>`-strip text.
- `:377-387` wraps failures in `RuntimeError`.

It therefore has no *doubled* retry, but it inherits the same unbounded timeout and the same
SDK-level 3-attempt retry. Measured:

```
[vision] client.timeout     = Timeout(connect=5.0, read=600, write=600, pool=600)
[vision] client.max_retries = 2
analyze_image() raised: RuntimeError
  -> Groq vision request failed: Request timed out.
UPSTREAM HTTP ATTEMPTS for one analyze_image() = 3
SDK backoff sleeps recorded (seconds)          = [0.4146, 0.8062]
```

Worst case for one image analysis: `600 × 3 = 1800 s` = 30 minutes, unbounded if trickling.
`analyze_image()` is invoked from the WhatsApp image path at
`backend/app.py:5415-5419` inside `process_whatsapp_image_async`, submitted to the same
2-thread executor at `backend/app.py:6533`.

### E-01.8 Repository-proven facts vs installed-SDK-inferred behaviour (requested item 7)

| Claim | Proven by repository code? | Proven by installed SDK? | How established |
|---|---|---|---|
| No `timeout=` is passed to `OpenAI(...)` | **Yes** | n/a | `openai_provider.py:40-43, 54-57` read directly |
| No `max_retries=` is passed | **Yes** | n/a | same |
| No per-request `timeout`/`max_retries` | **Yes** | n/a | `openai_provider.py:129-144` |
| A manual 2-iteration retry loop exists | **Yes** | n/a | `openai_provider.py:149` |
| `analyze_image()` has no manual retry | **Yes** | n/a | `openai_provider.py:306-316` |
| Effective read timeout is 600 s | No | **Yes** | `_constants.py:9`; `_base_client.py:901-913`; **plus live introspection of the real client** |
| Effective `max_retries` is 2 | No | **Yes** | `_constants.py:10`; `_client.py:139`; **plus live introspection** |
| SDK makes 3 requests per `.create()` | No | **Yes** | `_base_client.py:1043`; **plus instrumented count = 6 and 3** |
| Timeouts are retried | No | **Yes** | `_base_client.py:1070-1083` |
| 5xx/429/408/409 are retried | No | **Yes** | `_base_client.py:1117` + `_should_retry` |
| `read` timeout is idle, not deadline | No | **Yes** | **empirical probe**, 1.0 s timeout vs 4.49 s successful request |

The 600 s / 2-retry figures are properties of the **pinned** `openai==2.50.0` in
`backend/requirements.txt:18`, not of this repository. They are *currently* proven by direct
introspection of the installed package, so they are facts about this deployment — but they are
not facts the repository pins, and would change silently on an SDK upgrade. That distinction is
itself a finding.

### E-01.9 Is the long stall proven or theoretical? (requested item 8)

**Split verdict — this is the most important nuance in D-01.**

- **PROVEN (configuration):** the repository sets no timeout and no retry bound; the effective
  bounds are 600 s read / 2 SDK retries; one logical `generate()` can issue 6 upstream requests;
  measured, not estimated.
- **PROVEN (bound behaviour):** a read timeout of 600 s with 3 attempts and 2 manual iterations
  yields a 3600 s lower bound, and the empirical probe shows the true worst case is unbounded.
- **NOT PROVEN (occurrence):** no real 30- or 60-minute stall was observed in production, in logs,
  or in a live test during this session. Reproducing one would require an actual upstream stall.
  The mechanism is proven; the occurrence is **conditional on upstream behaviour** (Groq or
  OpenRouter degrading, network partition, DNS blackhole, or a slow-trickling response).

So: the *vulnerability* is confirmed and the *duration arithmetic* is confirmed; the *incident*
is theoretical. Any prior report wording that asserts customers have already waited an hour
overstates the evidence.

### E-01.10 Blast radius — repository-proven

`backend/app.py:92-94`

```
92: WHATSAPP_EXECUTOR = ThreadPoolExecutor(
93:     max_workers=2
94: )
```

All WhatsApp processing is dispatched to this **2-worker** pool:
`backend/app.py:6422` (audio), `:6533` (image), `:6620`, `:6664`.
The webhook route itself is `backend/app.py:6054` (`/webhook/whatsapp`).

`provider.generate(...)` call sites inside the agent, all synchronous and unbounded:
`backend/services/ai/agent.py:2370, 2457, 2542, 3651, 3817, 4630, 4876, 6796, 9073, 10076`
(plus `services/ai/ai_service.py:121`, `order_extractor.py:673`, `order_modifier.py:139`,
`customer_memory.py:739`).

A repository-wide search for an outer time bound around these calls found **none**:

```
$ grep -rn "\.result(timeout\|wait(timeout\|ThreadPoolExecutor\|asyncio.wait_for\|signal.alarm" \
      backend/services/ backend/app.py
backend/app.py:14:from concurrent.futures import ThreadPoolExecutor
backend/app.py:92:WHATSAPP_EXECUTOR = ThreadPoolExecutor(
```

The only `ThreadPoolExecutor` in the codebase is the unbounded-work one above. There is no
`signal.alarm`, no `asyncio.wait_for`, no `future.result(timeout=...)` guarding any LLM call.

**Consequence:** two concurrent slow LLM calls occupy both worker threads and the entire WhatsApp
pipeline stops queueing — not just those two conversations. There is no third dimension of
defence in the repository.

### E-01.11 The same repository already does this correctly elsewhere (contrast evidence)

```
backend/services/ai/tts_service.py:198-200      OpenAI(..., timeout=60.0)
backend/services/ai/voice_transcriber.py:204-206 OpenAI(..., timeout=60.0)
backend/services/ai/tts_service.py:161          timeout=60
backend/services/ai/voice_transcriber.py:151    timeout=60.0
backend/services/payments/paydunya.py:247       timeout=PAYDUNYA_TIMEOUT
backend/services/payments/paydunya.py:379       timeout=PAYDUNYA_TIMEOUT
```

and `backend/app.py` sets `timeout=` on ~14 outbound calls (`:122, :770, :870, :921, :973, :1057,
:1096, :1170, :1212, :1365, :3418, :7421, :7612`).

`openai_provider.py` is the **only** outbound-integration module in the repository that omits a
timeout. This is an inconsistency and a regression against the codebase's own established
convention, not a missing-capability situation.

### E-01.12 Existing test coverage for D-01 (requested item 9)

**None.** Full-suite grep:

```
$ grep -rn "timeout\|retry\|retries\|analyze_image\|openai_provider" --include="test_*.py" backend/
backend/test_whatsapp_idempotency.py:138:def test_failed_message_can_retry(whatsapp_lifecycle):
```

One match, and it is an unrelated WhatsApp-message-retry test — not an LLM timeout/retry test.

`backend/test_openrouter.py` is the only file that touches the OpenAI client, and it is
(a) a live-network smoke test, (b) skipped in this environment, and (c) itself omits a timeout:

```
backend/test_openrouter.py:17-20
    client = OpenAI(
        api_key=api_key,
        base_url="https://openrouter.ai/api/v1",
    )
```

It asserts only `response.choices` and non-`None` content. It makes **no assertion about timeout,
retry count, or elapsed time**, so it cannot fail because of D-01.

There is no test that mocks a stalling upstream, no assertion on `client.timeout`, no assertion
on `client.max_retries`, and no test of `analyze_image()` at all.

---

## D-02 — evidence

### E-02.1 Complete control flow of `modify_pending_order`

`backend/services/ai/agent.py:7323-8187`

| Step | Lines | Action |
|---|---|---|
| 1 | `:7341-7343` | `text = normalize_text(message)` |
| 2 | `:7357-7392` | strip conversational prefixes (`frère`, `bro`, `wesh`, …) in a loop |
| 3 | `:7398-7470` | classify: `is_add` / `is_remove` / `is_set_quantity` via `startswith` markers |
| 4 | `:7472-7473` | no marker matched → `return None` |
| 5 | `:7479-7485` | find `Customer`; not found → `return None` |
| 6 | `:7491-7505` | find newest `PendingOrder` with `status="pending"`; not found → `return None` |
| 7 | `:7511-7528` | `items = json.loads(preview.items_json)`; decode error → apologetic response |
| 8 | `:7530-7531` | non-list → coerce to `[]` |
| 9 | `:7537-7708` | **ADD** branch — appends / increments in the in-memory `items` list |
| 10 | `:7714-7911` | **REMOVE** branch — decrements or `items.remove(target)` (`:7879-7883`) |
| 11 | `:7917-8056` | **SET QUANTITY** branch — mutates `target` dicts in memory |
| 12 | **`:8062-8070`** | **`if not items:` → early `return` the response "Your pending order is now empty."** |
| 13 | `:8076-8120` | recompute per-item `subtotal` and `total` |
| 14 | **`:8126-8129`** | **`preview.items_json = json.dumps(items, ensure_ascii=False)`** |
| 15 | **`:8131-8133`** | **`preview.total_price = float(total)`** |
| 16 | **`:8135`** | **`db.session.commit()`** |
| 17 | `:8141-8187` | build and return the "Your updated order" response |

### E-02.2 Where the in-memory order list changes (requested item 2)

Three places, all operating on the **local Python list** produced by `json.loads` at `:7513`:

- `:7686-7696` — `existing["quantity"] += new_quantity` (add branch)
- `:7700-7708` — `items.append({...})` (add branch)
- **`:7879-7883` — `items.remove(target)` (remove branch, the D-02 trigger)**
- `:7887-7911` — `target["quantity"] = remaining_quantity` (remove branch, partial)
- `:8049-8056` — `target["quantity"] = ...` (set-quantity branch)

`items` is a plain `list` of `dict`. It is **never** written back to `preview.items_json` except
at `:8126`.

### E-02.3 Where `items_json` is persisted (requested item 3)

`backend/services/ai/agent.py:8126-8129` — the **only** assignment of `preview.items_json` in the
entire function.

### E-02.4 Where commit occurs (requested item 4)

`backend/services/ai/agent.py:8135` — the **only** `db.session.commit()` in the entire function.

### E-02.5 Ordering defect (the core of D-02)

```
7881:                items.remove(          # in-memory list emptied
7882:                    target
7883:                )
...
8062:    if not items:                      # <-- EARLY RETURN, fires here
8063:
8064:        return {
8065:            "type": "response",
8066:            "message": customer_response(
8067:                "Your pending order is now empty.",
8068:                message,
8069:            ),
8070:        }
...
8126:    preview.items_json = json.dumps(   # <-- NEVER REACHED
8135:    db.session.commit()                # <-- NEVER REACHED
```

The empty-order guard at `:8062` is positioned **upstream of** both the persistence assignment
(`:8126`) and the commit (`:8135`).

SQLAlchemy autoflush does not rescue this: the only mutation is to the local `items` list.
`preview` is never marked dirty in the empty case, so there is nothing for a flush to write.
Additionally, there is no `db.session.rollback()` and no `db.session.remove()` on this path, so the
session is left in a consistent state — the bug is silent, not a crash.

**Trigger condition (precise):** the defect fires only when the modification *empties* the list.
Verified by control scenario below: removing one of two items, or decrementing a quantity from 2
to 1, both persist correctly.

### E-02.6 What `confirm_pending_order` subsequently reads (requested item 5)

`confirm_pending_order` is imported into the agent from `agent_tools`, not `order_executor`:

```
backend/services/ai/agent.py:30:        confirm_pending_order,
```

`backend/services/ai/agent_tools.py:1063` — signature is `(business_id, phone)`. It takes **no**
draft items from the caller. It therefore has no way to know what the customer just changed and
must re-read the database:

```
1080:    preview = PendingOrder.query.filter_by(
1081:        business_id=business_id,
1082:        customer_id=customer.id,
1083:        status="pending"
1084:    ).order_by(
1085:        PendingOrder.id.desc()
1086:    ).first()
...
1100:        items = json.loads(
1101:            preview.items_json          # <-- STALE VALUE, never rewritten by D-02 path
1102:        )
...
1116:    if not items:                      # <-- guard that can never fire, because
1117:                                     #     items_json was never emptied
1118:        return {
1119:            "success": False,
1120:            "message": (
1121:                "The pending order is empty."
1122:            )
1123:        }
```

Then it builds and persists a real order from those stale items:
`:1230-1257` (`Order` + `db.session.flush()`), `:1263-1275` (`OrderItem` rows),
`:1344` (`db.session.commit()` on the demo path) or the PayDunya path at `:1379+`.

**The two functions are consistent with each other in isolation but inconsistent in sequence:**
`modify_pending_order` promised the customer "your order is now empty" while leaving the row
intact; `confirm_pending_order` faithfully trusts the row. Neither validates against the
conversation.

### E-02.7 Can the removed item actually be resurrected? (requested item 6) — YES, reproduced

Production entry points that reach the defective return value, both of which hand the reply
straight to the customer:

```
backend/services/ai/agent.py:9638-9646
9638:        pending_modification = modify_pending_order(
...
9645:        if pending_modification is not None:
9646:            return pending_modification        # "Your pending order is now empty."

backend/app.py:5677-5683
5677:        result = modify_pending_order(
...
5682:        if result is not None:
5683:            return result                        # same, via the fast path
```

Confirmation on the next inbound message:

```
backend/services/ai/agent.py:8476    if confirmation or rejection:
backend/services/ai/agent.py:8495            result = confirm_pending_order(
backend/services/ai/agent.py:8496                business_id,
backend/services/ai/agent.py:8497                phone,
```

Reproduction — `/tmp/opencode/repro_d02.py`, real functions, in-memory SQLite, extractor's own
local fast path (no LLM, no network). `DEMO-` phone prefix routes confirmation through the
demo-payment branch (`agent_tools.py:1312-1316`) which **commits**, so the end state is observable.

**Scenario A — remove the only item (the D-02 trigger):**

```
[seed:before] PendingOrder id=1 items_json=[{"name": "Lemonade", "quantity": 1, "price": 900.0, "subtotal": 900.0}]

CUSTOMER SAYS: 'frere enleve lemonade'
[bot  ] returned type = response
[bot  ] message       = Your pending order is now empty.
[db   :after-modify] items_json=[{"name": "Lemonade", "quantity": 1, "price": 900.0, "subtotal": 900.0}]
[db   :after-modify] total_price=900.0
[db   ] item count    = 1
[db   ] item names    = ['Lemonade']

CUSTOMER SAYS: 'yes'  (confirm)
[confirm] success  = True
[confirm] message  = Demo order #1 has been confirmed successfully. ...
[confirm] items    = [{'name': 'Lemonade', 'quantity': 1, 'price': 900.0, 'subtotal': 900.0}]
[confirm] Order rows created = 1
[confirm] REAL Order #1 total=900.0 status=Completed payment=Paid
[confirm]   OrderItem -> name='Lemonade' qty=1 subtotal=900.0
```

The database read-back is a genuine fresh read: the script calls
`db.session.expire_all()` and `db.session.remove()` before re-querying, so this is persisted
state, not the identity map.

**Scenario B — control, list stays non-empty (persists correctly):**

```
[seed:before] items_json=[{"name": "Lemonade", "quantity": 2, ...}]
CUSTOMER SAYS: 'frere enleve 1 lemonade'
[bot  ] message = Your updated order:  • *Lemonade* × 1   Total: 900 FCFA
[db   :after-modify] items_json=[{"name": "Lemonade", "quantity": 1, ...}]
```

**Scenario C — control, remove one of two distinct items (persists correctly):**

```
[seed:before] items_json=[Lemonade, Fries]
CUSTOMER SAYS: 'frere enleve fries'
[bot  ] message = Your updated order:  • *Lemonade* × 1   Total: 900 FCFA
[db   :after-modify] items_json=[{"name": "Lemonade", ...}]
```

**Verdict matrix:**

```
A  remove only item      -> db still holds ['Lemonade']   order created=True   <-- DEFECT
B  reduce qty 2->1       -> db holds [('Lemonade', 1)]    order created=True   (correct)
C  remove one of two     -> db still holds ['Lemonade']   order created=True   (correct)
```

Scenario A is the only case where the bot's words and the database diverge. In A the customer is
told the order is empty, and then a **paid, `Completed` order is created for the item they
removed.**

### E-02.8 Existing test coverage for D-02 (requested item 7)

**None.** The single test that exercises the modify path deliberately mocks the function under
test:

`backend/test_order_pipeline.py:98-181`, `test_contextual_modify_reaches_real_agent_path`

```
130:        def fake_modify_pending_order(
131:            business_id,
132:            phone,
133:            message,
134:            language,
135:        ):
136:            captured["business_id"] = business_id
...
141:            return {
142:                "type": "response",
143:                "message": (
144:                    "Your order has been updated.\n\n"
145:                    "Total: 3,300 FCFA"
146:                ),
147:            }
149:        with patch(
150:            "services.ai.agent.modify_pending_order",
151:            side_effect=fake_modify_pending_order,
152:        ):
```

The real `modify_pending_order` body — including the empty-order guard at `:8062` — never
executes in any test. Its assertions (`:168-181`) check only the contextual-reference rewrite and
that the result is a response. The DB-mutation mocking is even documented as deliberate
(`:108-109`).

No test anywhere constructs a `PendingOrder`, calls `modify_pending_order`, or asserts on
`preview.items_json` after a modification. Grep for `items_json` in tests returns nothing.

---

# Severity

| ID | Severity | Justification |
|----|----------|---------------|
| **D-01** | **HIGH** | Unbounded blocking call on the critical path of a customer-facing ordering system, with a 2-thread global executor and no outer bound anywhere in the repository. Two slow calls halt all message processing. Cheap to fix, and the repository already has the correct pattern in two sibling modules. |
| **D-02** | **HIGH** | Silent data-integrity failure on the money path. The system tells the customer one thing and charges/records another, and the divergence is invisible to both customer and staff. Produces a wrong, `Completed`, `Paid` order with no error and no log line. |

D-01 and D-02 are independent; neither causes the other. Both are reachable from the same
WhatsApp entry point (`backend/app.py:6422/6533/6620/6664`).

# Production impact

## D-01
- **User-visible:** a customer whose message triggers a slow upstream call waits with no reply.
  With both executor threads occupied, *every other* customer's message stops being processed
  too. WhatsApp-side, the webhook still returns quickly, so Meta does not retry — the messages are
  accepted and then silently dropped into a queue that never drains.
- **Operational:** gunicorn (`backend/requirements.txt:29`) is the declared app server, but
  **no gunicorn/uwsgi/systemd configuration exists in this repository**, so the deployed
  `--timeout` value could not be verified here (see *Uncertain issues*). Gunicorn's default
  worker timeout is 30 s, which if unchanged would abort the worker mid-request and surface as
  502s to Meta plus lost in-flight work — a different failure mode with the same root cause.
- **Financial:** indirect. A stalled confirmation path can cause abandoned carts and, where a
  payment link was already issued, orphaned PayDunya invoices.
- **Scope:** one botify deployment. The two-thread executor is a **process-level** constant
  (`backend/app.py:92-94`), so the ceiling is 2 per worker process.

## D-02
- **User-visible and financial:** the customer removes their only item, is told the order is
  empty, then says "yes" — and an order is created and marked `Paid`/`Completed` for the removed
  item. Demonstrated end-to-end in Scenario A.
- **Data integrity:** `PendingOrder.items_json` and `total_price` disagree with what the customer
  was told. No exception is raised, so nothing appears in logs or error monitoring.
- **Detection:** the customer must notice, or staff must reconcile manually. There is no
  compensating control anywhere in the traced path — `confirm_pending_order` has no
  conversation-aware validation (`agent_tools.py:1063-1212`).
- **Blast radius:** limited to the "modification empties the order" case. All other modify paths
  (add, partial remove, set quantity, remove-one-of-many) persist correctly, as Scenarios B and C
  demonstrate.

# Tests performed

All commands executed in this session, verbatim, with exact results.

| # | Command | Result |
|---|---------|--------|
| T-1 | `cd backend && ../.venv/bin/python -m pytest -q -p no:cacheprovider` | **41 passed, 1 skipped in 2.54s** |
| T-2 | `cd backend && ../.venv/bin/python -m pytest -q -p no:cacheprovider -rs` | **41 passed, 1 skipped in 2.58s**; skip reason: `test_openrouter.py:15: OPENROUTER_API_KEY is not configured` |
| T-3 | `cd /tmp/opencode && <venv>/bin/python repro_d01.py` | `client.timeout = Timeout(connect=5.0, read=600, write=600, pool=600)`; `client.max_retries = 2`; **`UPSTREAM HTTP ATTEMPTS for one logical generate() = 6`**; backoff `[0.4549, 0.7569, 0.4225, 0.7709]`; `analyze_image()` attempts **= 3**, backoff `[0.4146, 0.8062]` |
| T-4 | `cd /tmp/opencode && <venv>/bin/python repro_d02.py` | Scenario A: bot "Your pending order is now empty." → DB still `[Lemonade]` → confirm → `Order #1 total=900.0 status=Completed payment=Paid`, `OrderItem name='Lemonade' qty=1`. Scenarios B and C persisted correctly. |
| T-5 | `cd /tmp/opencode && <venv>/bin/python probe_read_timeout_semantics.py` | `read=1.0s`, server trickled 4.40 s, request **succeeded at 4.49 s** → read timeout is per-read idle, not a total deadline |
| T-6 | `grep -rn "timeout\|retry\|retries\|analyze_image\|openai_provider" --include="test_*.py" backend/` | 1 match: `test_whatsapp_idempotency.py:138` — unrelated |
| T-7 | `grep -rn "\.result(timeout\|wait(timeout\|ThreadPoolExecutor\|asyncio.wait_for\|signal.alarm" backend/services/ backend/app.py` | Only `app.py:14` and `app.py:92` — no outer bound on any LLM call |
| T-8 | `find backend -type f \( -name "*.py" -o -name "*.txt" -o -name "*.json" \) ... \| sort` before/after, then `diff` | **No differences.** All 65 files identical in mtime and size |
| T-9 | `find . -newermt "-30 minutes" -not -path "./.venv/*" -not -path "*__pycache__*" -not -path "./.pytest_cache/*" -type f` | Only `OPENCODE_REPORTS/WORKFLOW_RULES.md` (this session's earlier task), plus the two pre-existing root reports whose mtimes (23:06, 23:16) predate all work in this session — unchanged, sizes 77456 / 22996 |

Environment note: T-1/T-2 were run with `-p no:cacheprovider` specifically to avoid writing
`.pytest_cache` into the repository.

# Results

- **T-1/T-2 — the full existing suite is green: 41 passed, 1 skipped.** Both defects are present,
  reproducible, and reachable while the suite is fully green. This is the clearest possible
  statement that current coverage does not touch either defect.
- **T-3 — D-01 confirmed by measurement.** 6 upstream HTTP attempts per logical `generate()`,
  3 per `analyze_image()`, with a 600 s read timeout on every one.
- **T-4 — D-02 confirmed by end-to-end reproduction.** A real, committed, `Completed`, `Paid`
  order was created for an item the customer had explicitly removed and been told was gone.
- **T-5 — the 60-minute figure is a lower bound, not a cap.** Proven empirically.
- **T-8/T-9 — read-only conduct verified.** No production source file was modified.

# Confirmed issues

**D-01 — CONFIRMED.** `backend/services/ai/openai_provider.py:40-43, 54-57, 129-144`.
No `timeout` and no `max_retries` are set at client construction or per request, on either the
Groq or the OpenRouter branch. Effective inherited values: `read/write/pool = 600 s`,
`connect = 5 s`, `max_retries = 2`. A manual `for attempt in range(2)` loop at `:149` sits
*outside* the SDK's own `max_retries + 1 = 3` loop, giving **6 upstream HTTP attempts and a
3600 s lower-bound stall per logical `generate()` call**, and 3 attempts / 1800 s for
`analyze_image()`. There is no outer time bound anywhere in the repository, and the WhatsApp
executor has only 2 workers (`backend/app.py:92-94`).

**D-02 — CONFIRMED.** `backend/services/ai/agent.py:8062-8070` returns before
`preview.items_json = json.dumps(items)` (`:8126-8129`), `preview.total_price = float(total)`
(`:8131-8133`) and `db.session.commit()` (`:8135`). The only list mutation that triggers it is
`items.remove(target)` at `:7879-7883`. `confirm_pending_order`
(`backend/services/ai/agent_tools.py:1063`, re-reading `preview.items_json` at `:1100-1102`)
subsequently creates a real `Order` (`:1230-1257`) and `OrderItem` rows (`:1263-1275`) from the
stale value, and commits (`:1344`). Reproduced end-to-end: a `Completed`/`Paid` order for the
removed item.

# Uncertain issues

These do not change either classification but are recorded honestly as unverified.

1. **D-01 — deployed gunicorn `--timeout` is unknown.** `gunicorn==26.2.0` is declared at
   `backend/requirements.txt:29`, but no gunicorn/uwsgi/systemd/deployment configuration file
   exists anywhere in the repository. Whether a 30 s worker timeout masks the stall as 502s, or
   whether a longer/absent timeout lets the 60-minute stall run to completion, **could not be
   verified from this repository.** Any prior report asserting a specific observed stall duration
   is therefore unsupported by repository evidence.
2. **D-01 — real-world occurrence is unverified.** No production log, incident record, or live
   stall was available. The mechanism is proven; that customers have already experienced it is
   not.
3. **D-02 — multi-worker / race interaction is unverified.** With gunicorn multiple workers or
   multiple processes, a `PendingOrder` row could in principle be modified and confirmed
   concurrently. `agent_tools.py:1080-1086` has no row lock, no `with_for_update`, and no
   idempotency key. The single-threaded reproduction confirms the sequential defect; the
   concurrent variant is **unverified** and was not tested.
4. **D-02 — `PaymentStatus`/inventory side effects were observed only on the demo path.** The
   PayDunya path could not be exercised (no credentials:
   `PAYDUNYA CHECKOUT ERROR: PayDunya credentials are not configured.`, which rolls back at
   `agent_tools.py:1394`). Production behaviour with a live payment provider is unverified,
   though the stale-item read at `:1100-1102` precedes the payment branch and is unaffected.
5. **D-01 — whether `OpenRouter` behaves identically is unverified for the vision path.**
   `analyze_image()` hard-requires Groq (`openai_provider.py:266-270`), so the OpenRouter branch
   has no vision path at all; the default `GROQ_VISION_MODEL` value `"qwen/qwen3.8-27b"`
   (`:274`) could not be validated against the live Groq catalogue and may itself be invalid.
6. **SQLAlchemy autoflush behaviour** was reasoned from the code (only a local list is mutated,
   so nothing is dirty) and then **empirically corroborated** by the reproduction showing an
   unchanged `items_json` after a fresh session read. Considered verified.

# Architectural concerns

1. **Retry multiplication is invisible and unmanaged.** `openai_provider.py` adds a manual retry
   layer on top of an SDK that already retries, with no shared budget and no awareness of elapsed
   time. Neither layer can see the other's attempt count, so total attempts are a product of two
   independently-defaulted numbers. This will silently worsen if the SDK raises its default
   `max_retries`.
2. **Timeouts are per-module folklore, not policy.** The repository has at least three different
   outbound-timeout conventions (60 s in the AI media services, `PAYDUNYA_TIMEOUT` in payments,
   SDK defaults in the LLM provider). There is no shared HTTP client factory, no config-driven
   default, and no lint rule or test enforcing a bound. D-01 is the predictable result.
3. **A 2-thread global executor is a single point of failure for the whole product.**
   `backend/app.py:92-94` applies one concurrency ceiling to audio, image, text and payment work
   with no per-workload isolation, no queue depth limit, and no rejection policy. Any slow
   dependency — not just the LLM — can halt message processing platform-wide.
4. **Conversation state is not cross-validated at commit time.** `modify_pending_order` and
   `confirm_pending_order` are independent, DB-only functions with no shared invariant and no
   reconciliation against recent history. Any future divergence between what the bot says and
   what the row holds will be equally invisible. D-02 is a symptom, not an isolated bug.
5. **`modify_pending_order` is 465 lines in a 10,148-line `agent.py` with an
   `agent_backup_before_speed_fix.py` sibling still present.** A backup copy of production logic
   is checked into the tree; it is not imported (verified: no import of `agent_backup*` outside
   itself) but it doubles the surface for grep-based audits and can be mistaken for live code.
6. **Guard-clause-before-persist is a repeating hazard.** D-02's shape — an early `return`
   inserted above the save block — is exactly the kind of change that is invisible in review and
   uncovered by tests, and it will recur as branches are added to this function.
7. **Test strategy mocks the unit that holds the logic.** `test_order_pipeline.py:149-152`
   patches `modify_pending_order` itself, so the suite can be fully green while the function is
   broken. The suite verifies routing, not behaviour.

# Existing strengths

1. **The correct pattern already exists twice in the same package.**
   `backend/services/ai/tts_service.py:198-200` and
   `backend/services/ai/voice_transcriber.py:204-206` both pass `timeout=60.0` to `OpenAI(...)`.
   The D-01 fix is a two-line change copying a sibling module, not new design work.
2. **`~14 explicit outbound timeouts already exist in `backend/app.py`** (`:122, :770, :870, :921,
   :973, :1057, :1096, :1170, :1212, :1365, :3418, :7421, :7612`) plus
   `PAYDUNYA_TIMEOUT` in `services/payments/paydunya.py:247,379`. Timeouts are an established
   norm here; the LLM provider is the outlier.
3. **The empty-order guard at `agent.py:8062` shows the author *did* think about the empty
   state** — the intent was right, the placement was wrong. This is a placement bug, not a
   missing concept, which makes the fix low-risk.
4. **`analyze_image()` is materially better than `generate()`**: no manual retry loop, an
   explicit provider guard (`:266-270`), explicit empty-input validation (`:261-264`), and
   defensive `<think>` stripping (`:344-354`). It inherits the timeout problem but not the retry
   multiplication.
5. **The LLM payload is well-validated before use** — `agent.py:795-813` re-normalises every
   `quantity`/`price` and recomputes `subtotal` rather than trusting the model's arithmetic.
6. **`confirm_pending_order` revalidates against the live menu**
   (`agent_tools.py:1134-1195`), repricing every item from `Menu.price` and rejecting items that
   are no longer available. The defect is a *staleness* problem, not a validation problem — the
   validation layer is sound.
7. **Strong test-safety harness.** `backend/conftest.py` forces `sqlite:///:memory:`, stashes
   any real `DATABASE_URL` into `BOTIFY_PRODUCTION_DATABASE_URL`, and hard-fails
   (`pytest_configure`, `:33-47`) if the session URL ever equals the production URL or is not
   SQLite/PostgreSQL. Test runs cannot touch production data.
8. **Idempotency and inventory discipline are real, not aspirational** — `WHATSAPP_IN_FLIGHT`,
   `test_whatsapp_idempotency.py`, `reserve_inventory_for_order`, and
   `consume_inventory_for_order` (`agent_tools.py:1281, 1327`) show the codebase does model
   ordering/duplicate-delivery hazards elsewhere. Both defects are gaps in an otherwise
   careful system.
9. **Provider selection fails loudly and explicitly** at `openai_provider.py:66-71` rather than
   silently degrading — correct behaviour that makes configuration mistakes obvious.

# Recommended next steps

Ordered by risk-reduction per unit of effort. **Nothing below has been implemented; all require
explicit approval per the project workflow.**

### D-01 (do first — smallest diff, largest risk reduction)
1. In `backend/services/ai/openai_provider.py:40-43` and `:54-57`, add an explicit `timeout=`
   and `max_retries=` to both `OpenAI(...)` constructions, mirroring
   `backend/services/ai/tts_service.py:198-200`. Suggested starting values: `timeout=60.0`
   (matching the sibling AI services) and `max_retries=1` (halve the SDK's default 3 attempts).
   Consider reading them from env with these as defaults, consistent with how
   `GROQ_MODEL`/`GROQ_VISION_MODEL` are already handled at `:47-50, 272-275`.
2. Decide explicitly whether to keep the manual `for attempt in range(2)` loop at `:149` **or**
   rely on the SDK's retry. Recommended: keep exactly one retry layer. If the manual loop stays,
   set `max_retries=0` so the total is a known, documented number rather than a product of two
   defaults. Also add an elapsed-time budget check inside the loop so the second attempt cannot
   start after the caller has effectively timed out.
3. Add `timeout=` to the `analyze_image()` `.create()` call at `:306-316` (per-request override)
   and give it a shorter bound than `generate()` — image payloads are larger and it runs on the
   2-thread executor via `app.py:6533`.
4. Separately, raise `WHATSAPP_EXECUTOR.max_workers` at `backend/app.py:92-94`, or split it into
   per-workload pools. **This is a capacity decision, not a bug fix** — it needs load data and
   should be treated as its own task.
5. Document the deployed gunicorn `--timeout` in the repository (a `gunicorn.conf.py` or a
   deployment README) so this becomes verifiable rather than uncertain.

### D-02
6. **Preferred minimal fix:** in `backend/services/ai/agent.py`, move the empty-order guard at
   `:8062-8070` to *after* the persistence block. Concretely: persist first
   (`preview.items_json` at `:8126`, `preview.total_price` at `:8131`, `db.session.commit()` at
   `:8135`), then return the "now empty" message. This makes the row and the reply agree.
   Decide deliberately between persisting an empty `items_json` and marking the `PendingOrder` as
   `status="cancelled"`/discarded — the latter is cleaner, because `confirm_pending_order` at
   `agent_tools.py:1080-1086` only ever selects `status="pending"`, so a status change
   automatically makes the resurrection unreachable and needs no change to the confirm path.
7. If instead the intent is "an order cannot be emptied", reject the removal *before* mutating
   `items` and return a message telling the customer to discard the order instead. Either
   behaviour is defensible; what is not defensible is the current silent divergence.
8. **Defence in depth, independent of the fix:** have `confirm_pending_order`
   (`agent_tools.py:1063`) re-check the recent conversation, or at minimum add a monotonic
   `version`/`updated_at` guard so a stale preview cannot be confirmed after a modification.
9. Add row locking (`with_for_update`) around the modify/confirm pair at
   `agent_tools.py:1080-1086` to close the concurrency gap listed under *Uncertain issues*.

### Tests to add (both currently at zero coverage)
10. `test_openai_provider_timeout.py` — construct `OpenAIProvider` with a dummy key and assert
    `client.timeout.read` and `client.max_retries` equal the intended values. Cheap, no network,
    and it makes any future SDK-default drift fail loudly.
11. `test_openai_provider_retry_budget.py` — inject an `httpx.MockTransport` that always raises
    `httpx.ReadTimeout` and assert the **exact** number of upstream attempts (today: 6). This
    locks the total attempt count and would have caught D-01.
12. `test_modify_pending_order_persists.py` — seed a one-item `PendingOrder`, call the **real**
    `modify_pending_order` with a removal message, then assert `preview.items_json` reflects the
    removal, and assert `confirm_pending_order` does not create an `Order` containing the
    removed item. Follow the `DEMO-` pattern in `agent_tools.py:1312-1316` to observe the
    committed result without payment credentials. The `repro_d02.py` Scenario A/B/C sequence is a
    directly reusable template.
13. Stop mocking the function under test in `test_order_pipeline.py:149-152` for at least one
    case, so routing and behaviour are covered together.

### Process
14. Move the two root-level reports (`OPENCODE_REPORT.md`, `OPENCODE_CRITICAL_VERIFICATION.md`)
    into `OPENCODE_REPORTS/` as archived originals, per the standing workflow rule that the
    canonical report location is `OPENCODE_REPORTS/`. Copy, do not move, until approved.
15. Initialise git so the read-only and git-safety rules have history to protect.

# Files affected

**Production code modified: NONE.** This was a read-only verification pass.

Files **read** (unmodified):
- `backend/services/ai/openai_provider.py` (388 lines, read in full)
- `backend/services/ai/agent.py` (targeted reads: `:7300-8187`, `:8470-8540`, `:9055-9090`, `:9600-9720`, `:980-1010`)
- `backend/services/ai/agent_tools.py` (targeted reads: `:1063-1412`)
- `backend/services/ai/order_executor.py` (`:486-613`)
- `backend/services/ai/order_extractor.py` (`:89-330`, `:549-700`)
- `backend/services/ai/provider.py` (read in full)
- `backend/services/ai/tts_service.py` (`:161`, `:198-200`)
- `backend/services/ai/voice_transcriber.py` (`:151`, `:204-206`)
- `backend/services/payments/paydunya.py` (`:247`, `:379`)
- `backend/models/pending_order.py` (read in full)
- `backend/app.py` (targeted reads: `:14`, `:60-140`, `:6040-6075`, `:5395-5430`, `:5660-5700`, `:6410-6440`, `:6525-6545`)
- `backend/conftest.py` (read in full)
- `backend/test_order_pipeline.py` (read in full)
- `backend/test_openrouter.py` (read in full)
- `backend/requirements.txt` (lines 12, 18, 29)
- `.venv/.../openai/_constants.py`, `_client.py`, `_base_client.py`, `.venv/.../httpx/_config.py`

Files **created** (all outside the repository except this report):
- `/tmp/opencode/repro_d01.py` — D-01 instrumented reproduction
- `/tmp/opencode/repro_d02.py` — D-02 end-to-end reproduction
- `/tmp/opencode/probe_read_timeout_semantics.py` — httpx read-timeout semantics probe
- `OPENCODE_REPORTS/CRITICAL_FINDINGS_VERIFICATION.md` — this report

Files **modified: none.**
Files **deleted: none.**
Files **moved: none.**

# Verification

**Read-only conduct verified by byte-level comparison.** A snapshot of every `.py`, `.txt` and
`.json` file under `backend/` (65 files, excluding `.venv` and `__pycache__`) recording mtime and
size was taken before any verification work and again after all tests and reproductions:

```
$ diff /tmp/opencode/baseline_before.txt /tmp/opencode/baseline_after.txt
NO PRODUCTION SOURCE FILE MODIFIED (mtime+size identical for all 65 files)
```

A recency sweep of the whole repository confirms only expected entries:

```
$ find . -newermt "-30 minutes" -not -path "./.venv/*" -not -path "*__pycache__*" \
       -not -path "./.pytest_cache/*" -type f
./OPENCODE_REPORTS/WORKFLOW_RULES.md
./OPENCODE_CRITICAL_VERIFICATION.md
./OPENCODE_REPORT.md
```

The latter two are pre-existing reports whose timestamps predate this session's work and whose
sizes are unchanged — confirmed with `stat`:

```
OPENCODE_REPORT.md               mtime=2026-09-26 23:06:24  size=77456
OPENCODE_CRITICAL_VERIFICATION.md mtime=2026-09-26 23:16:39  size=22996
```

They were **not** read-modified, overwritten, or moved. `pytest` was run with
`-p no:cacheprovider` so the suite wrote nothing into the repository; all three reproduction
scripts live in `/tmp/opencode/`. Only `__pycache__/` bytecode was touched, as an unavoidable
side effect of importing the application, and it is not source.

**No existing report was overwritten.** `OPENCODE_REPORTS/CRITICAL_FINDINGS_VERIFICATION.md` did
not exist before this task; it is a new file. `OPENCODE_REPORTS/WORKFLOW_RULES.md` and both
root-level reports are intact.

**No defect is claimed as fixed.** Both D-01 and D-02 remain open in production code, exactly as
found. No fix was implemented, and no regression test for either was run, because none exists.

# Final status

**VERIFICATION COMPLETE — READ-ONLY. NO PRODUCTION CODE MODIFIED.**

- **D-01: CONFIRMED.** No timeout and no retry bound in
  `backend/services/ai/openai_provider.py`; effective 600 s read timeout, `max_retries=2`;
  **6** upstream HTTP attempts and a **3600 s lower-bound** stall per logical `generate()`, **3**
  attempts / 1800 s per `analyze_image()`; no outer bound anywhere; 2-thread global executor.
  Zero test coverage.
- **D-02: CONFIRMED.** `backend/services/ai/agent.py:8062-8070` returns before persisting at
  `:8126-8135`; `confirm_pending_order` (`agent_tools.py:1100-1102`) re-reads the stale row and
  creates a real order — reproduced end-to-end as a `Completed`/`Paid` order for the item the
  customer removed. Zero test coverage.

Both findings survive independent re-verification and are stronger than first reported: D-01's
attempt count and timeout were *measured* rather than estimated, and D-02's "resurrection" was
*executed* rather than reasoned about. One prior-report claim is hereby corrected: the stall
duration is a **computed lower bound, not an observed incident**, and is in practice unbounded.

**Awaiting approval before any implementation.**
