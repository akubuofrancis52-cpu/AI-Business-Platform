# Verification of D-01 and D-02 — Second Read-Only Pass

**Target:** `OPENCODE_REPORT.md` findings **D-01** and **D-02** only.
**Method:** static re-reading of the cited lines, inspection of the installed pinned SDK, and
dynamic reproduction executed entirely from `/tmp` against an in-memory SQLite database.
**Project files modified:** none. Verified by MD5 re-check of all 180 baseline files — all still
byte-identical. No `.pyc` and no `.db` was created (bytecode writing was disabled via
`PYTHONDONTWRITEBYTECODE=1`; the database was `sqlite:///:memory:`). No fix was applied.

## Verdicts

| Finding | Verdict | Note |
|---|---|---|
| **D-01** — no HTTP timeout / retry bound | **CONFIRMED** (defect) | Impact figure was **understated**; see [§1.7](#17-is-the-tens-of-minutes-impact-proven-or-theoretical) |
| **D-02** — "empty" returned before persisting | **CONFIRMED** | Reproduced end-to-end with a passing control case |

Neither finding is disproven. One quantitative claim in the original report is corrected, and one
trigger description is refined.

---

## 1. D-01 — No HTTP timeout / retry bound

### 1.1 Exact client construction

`backend/services/ai/openai_provider.py`, `OpenAIProvider.__init__`, lines 29-71. Two construction
sites, both identical in the respect that matters:

```python
# openai_provider.py:38-43
if self.groq_api_key:
    self.client = OpenAI(
        api_key=self.groq_api_key,
        base_url="https://api.groq.com/openai/v1",
    )

# openai_provider.py:52-57
elif self.openrouter_api_key:
    self.client = OpenAI(
        api_key=self.openrouter_api_key,
        base_url="https://openrouter.ai/api/v1",
    )
```

**Parameters actually passed: `api_key` and `base_url`. That is all.** Verified by reading the
full `__init__` body (lines 29-71) and by a repo-wide search for every other client construction
and every timeout/retry setting:

| Location | Client | Timeout passed? |
|---|---|---|
| `openai_provider.py:40` | `OpenAI(...)` (chat) | **No** |
| `openai_provider.py:54` | `OpenAI(...)` (chat) | **No** |
| `voice_transcriber.py:204-206` | `OpenAI(...)` (STT) | Yes — `timeout=60.0` |
| `tts_service.py:198-200` | `OpenAI(...)` (TTS) | Yes — `timeout=60.0` |

The two *speech* clients in the same codebase do set a timeout. Their omission here is an
oversight, not a deliberate policy.

### 1.2 No configuration exists anywhere else

Checked and ruled out as alternative sources of a bound:

- **No `sitecustomize.py` / `usercustomize.py`** in the repository.
- **`backend/conftest.py`** only rewrites `DATABASE_URL`; it makes no SDK or HTTP configuration.
- **No environment variable can supply the bound.** The installed SDK exposes no env var for
  timeout or retries: `openai/_client.py:139` and `openai/_base_client.py:392-393` bind
  `max_retries: int = DEFAULT_MAX_RETRIES` and `timeout = DEFAULT_TIMEOUT` as Python defaults, and
  `openai/_base_client.py:856` does `kwargs.setdefault("timeout", DEFAULT_TIMEOUT)` — an
  unconditional fallback to the constant, not an env lookup.
- **No `max_retries` argument anywhere** in the repository.

**Confirmed.** The only way a bound could exist is the SDK default.

### 1.3 The manual retry loop

`openai_provider.py:146-213`:

```python
response = None
content = ""

for attempt in range(2):          # :149
    try:
        response = (self.client.chat.completions.create(**request_kwargs))   # :153-160
    except Exception:              # :162  <-- unconditional
        if attempt == 1:
            raise                  # :165
        continue                   # :167
```

`except Exception` is unqualified. Any failure — including a non-retryable `400`, `401`, `403`,
or `404` — is retried once. The loop also re-tries the "no choices" (`:169-183`) and "empty
content" (`:191-213`) cases.

**Confirmed.**

### 1.4 One logical `generate()` — maximum upstream attempts

Two independent retry layers multiply.

**SDK layer** (`openai 2.50.0`, `openai/_base_client.py:1044-1050`):

```python
for retries_taken in range(max_retries + 1):   # :1045
```

With `max_retries = 2` this is **3 HTTP requests** per `.create()` call. `_should_retry`
(`_base_client.py:815-849`) returns `True` only for connection errors, `408`, `409`, `429`, and
`>= 500`. `APITimeoutError` subclasses `APIConnectionError` (`_exceptions.py:112`), so timeouts
*are* retried.

**Manual layer:** 2 `.create()` calls.

**Maximum = 2 × 3 = 6 upstream requests** per logical `generate()`.

Measured, not merely derived — a probe instantiated the repository's own `OpenAIProvider`, read
back the live client config, then pointed the already-constructed client at a local HTTP server and
counted the requests that actually arrived:

```
provider_name      : Groq
client.timeout     : Timeout(connect=5.0, read=600, write=600, pool=600)
client.max_retries : 2
timeout is SDK dflt: True
retries is SDK dflt: True

One logical generate() vs. 500-returning endpoint : 6 upstream HTTP requests received
One logical generate() vs. 401 (not SDK-retryable): 2 upstream HTTP requests received
analyze_image() vs. 500 (no manual loop)         : 3 upstream HTTP requests received
```

So the retryable-failure ceiling of **6** is **proven**, and the non-retryable-`401` case is
**2** (the SDK declines to retry, the manual loop retries anyway — itself a defect, since an
invalid API key is retried).

### 1.5 The image-analysis path, checked separately

`openai_provider.py:248-387`, `analyze_image`:

- **No manual retry loop** — a single `.create()` at `:306-316`.
- **No `timeout` override** — the call passes only `model`, `messages`, `max_tokens`, and
  `reasoning_effort` (`:311-314`). It therefore inherits the same 600 s / 2 retries.
- Measured ceiling: **3 upstream requests**, i.e. 3 × 600 s = **1800 s = 30 minutes** worst case.

The chat path and the vision path therefore differ: `generate()` can reach 6 attempts,
`analyze_image()` is capped at 3. Both are unbounded from the application's point of view.

**Confirmed.**

### 1.6 Repository facts vs. behaviour inferred from the installed SDK

**Established directly from this repository (fact):**

| Fact | Evidence |
|---|---|
| `OpenAI(...)` receives exactly two kwargs | `openai_provider.py:40-43`, `:54-57` |
| No `timeout` on the chat client | same lines; repo-wide grep |
| No `max_retries` on the chat client | same lines; repo-wide grep |
| No `timeout` on the vision call | `openai_provider.py:306-316` |
| A manual 2-attempt loop wraps `generate()` | `openai_provider.py:149-167` |
| That loop retries *every* exception | `openai_provider.py:162` (`except Exception`) |
| No `sitecustomize`, no env override, no other config | repo-wide search |
| No application-level deadline, cancellation, or circuit breaker | full read of `openai_provider.py` |

**Established from the installed SDK (`openai==2.50.0`):**

| Fact | Evidence |
|---|---|
| `DEFAULT_TIMEOUT = httpx.Timeout(timeout=600, connect=5.0)` — source comment: *"default timeout is 10 minutes"* | `openai/_constants.py` |
| `DEFAULT_MAX_RETRIES = 2` | `openai/_constants.py` |
| Total attempts = `max_retries + 1` | `openai/_base_client.py:1045` |
| Retried: connection errors, 408, 409, 429, ≥500. Not retried: 4xx otherwise | `openai/_base_client.py:815-849` |
| `APITimeoutError` is a connection error, hence retried | `openai/_exceptions.py:112` |

The installed version (`2.50.0`) is byte-for-byte the version pinned at
`backend/requirements.txt` (`openai==2.50.0`), so these defaults are what a deployment built from
the committed manifest will use. This is a strong link, but it remains a statement about a
dependency rather than about repository code.

**Inferred, not observed:** that any real request actually consumes 600 seconds. See below.

### 1.7 Is the "tens of minutes" impact proven or only theoretical?

**Split verdict, and the original figure needs correcting.**

**Proven:**
- The effective client configuration is `Timeout(connect=5.0, read=600, write=600, pool=600)` and
  `max_retries=2` — read back from the live client object, not assumed.
- **No application-level deadline exists.** Demonstrated: against a server that accepts the TCP
  connection and then never replies, `generate()` was still blocked when checked at 25 seconds.
  Nothing in `openai_provider.py` can end the call earlier; only the SDK's 600 s read timeout can.
- The retry multiplication (6, 2, and 3 requests) is measured.

**Theoretical only:**
- Actually burning 600 s requires an upstream that **accepts the connection and then goes silent**.
  That was not observed and is not reproducible without a deliberately hanging endpoint. Groq and
  OpenRouter impose their own server-side timeouts, so a real stall of this length is unlikely
  though not impossible (overloaded or black-holed upstream).
- Note the asymmetry that makes it *less* severe than it first appears: the **connect** timeout is
  **5.0 s**, so refused connections and connect-level stalls fail fast. The 600 s applies only to
  read/write/pool — a server that has already accepted the request.

**Correction to `OPENCODE_REPORT.md`.** The report states "up to ~30 minutes" and "tens of
minutes" for one logical `generate()`. The arithmetic from the measured 6 attempts is:

```
6 requests x 600 s = 3600 s = 60 minutes
```

The report **understated `generate()` by a factor of two**. Its 30-minute figure is correct for
`analyze_image` (3 × 600 s), not for `generate()`. The finding stands and its true worst case is
worse than reported; the qualitative claim ("tens of minutes") remains directionally right.

**One further correction of emphasis.** The report implies the webhook stalls. It does not. The
handler returns `200` immediately and hands work to `WHATSAPP_EXECUTOR`
(`app.py:92-94`, `max_workers=2`). A stalled call does not block Meta — it consumes one of two
worker threads. The consequence is that after **two** such stalls, message processing for all
tenants stops entirely and inbound messages queue, with customers receiving no reply and WhatsApp
retrying, which compounds the load. That is the accurate failure mode.

### 1.8 D-01 verdict

**CONFIRMED** as a defect: no timeout and no retry bound is configured by the repository, the
effective values are the SDK's 600 s / 2 retries, and one logical `generate()` can issue 6 upstream
requests with no application-level deadline anywhere in the path. The correction is that the
worst case is ~60 minutes, not ~30, and the multi-minute stall itself remains theoretical pending
an upstream that stalls.

---

## 2. D-02 — "empty" returned before persisting the change

### 2.1 Complete control flow of `modify_pending_order`

`backend/services/ai/agent.py:7323-8187`. Reached from `run_agent:9638` inside the
`modify_order` classification branch, and from `app.py:5677` in the fast WhatsApp path.

```
7323  def modify_pending_order(business_id, phone, message, language)
7341      text = normalize_text(message)
7357-7392  strip conversational prefixes ("wesh", "frère", "bro", …) in a while-loop
7398-7470  classify by prefix: is_add / is_remove / is_set_quantity
7479-7485  customer = Customer.query.filter_by(business_id, phone).first()
7491-7505  preview = PendingOrder.query.filter_by(status="pending").order_by(id.desc()).first()
7513-7515  items = json.loads(preview.items_json)        <-- ONLY source of the item list
7530-7531  if not isinstance(items, list): items = []
7537-7708  ADD branch    -> mutate `items` in memory
7714-7911  REMOVE branch  -> mutate `items` in memory
7917-8056  SET branch     -> mutate `items` in memory
8062-8070  if not items:  return {...}                    <-- EARLY RETURN, no write
8076-8120  recompute per-item quantity/price/subtotal and total
8126-8129  preview.items_json = json.dumps(items, ...)     <-- ONLY persist
8131-8133  preview.total_price = float(total)
8135       db.session.commit()                            <-- ONLY commit
8141-8187  build and return the response
```

### 2.2 Where the in-memory list changes

All mutation is on the local Python list produced by `json.loads` at **7513-7515**. `preview`
is never touched in these branches:

| Branch | Line | Mutation |
|---|---|---|
| add (existing item) | `7686-7696` | `existing["quantity"] = current + new`; `existing["price"]`; `existing["subtotal"]` |
| add (new item) | `7700-7708` | `items.append({...})` |
| remove | `7874-7877` | `remaining_quantity = current_quantity - remove_quantity` |
| remove (exhausted) | `7881-7883` | `items.remove(target)` |
| remove (partial) | `7887-7889` | `target["quantity"] = remaining_quantity` |
| set quantity | `8049-8056` | `target["quantity"]`, `target["price"]`, `target["subtotal"]` |

`items` is a detached object. `json.loads` at 7513-7515 produces a fresh list with no
back-reference to `preview`, so mutating it cannot reach the ORM instance.

### 2.3 Where `items_json` is persisted

Exactly one place: **`agent.py:8126-8129`**

```python
preview.items_json = json.dumps(items, ensure_ascii=False)
```

Repo-wide, `preview.items_json` is assigned in only two functions in `agent.py` — 8126 here and
1002 in `create_order_preview` — plus 1022 at construction.

### 2.4 Where commit occurs

Exactly one place in this function: **`agent.py:8135`**, `db.session.commit()`.

Note that SQLAlchemy autoflush cannot rescue the early return: `preview.items_json` is never
assigned before 8126, so there is no pending change on the `PendingOrder` instance for a flush to
write. The only mutation is to a detached list.

### 2.5 The gap

```
7881        items.remove(target)        # in-memory list becomes empty
   ...
8062        if not items:                # True
8064            return {                # <-- function exits here
8065                "type": "response",
8066                "message": "Your pending order is now empty.",
             }
             ...
8126        preview.items_json = ...    # NEVER REACHED
8135        db.session.commit()         # NEVER REACHED
```

The response asserts a state change that was never persisted, and there is no compensating
`discard` of the `PendingOrder`.

### 2.6 What `confirm_pending_order` loads afterwards

`backend/services/ai/agent_tools.py:1063-1509`:

| Line | Action |
|---|---|
| `1080-1084` | **Fresh query** — `PendingOrder.query.filter_by(business_id, customer_id, status="pending").order_by(id.desc()).first()` |
| `1100-1101` | `items = json.loads(preview.items_json)` — re-read from the database |
| `1116-1123` | Guard: `if not items: return {"success": False, "message": "The pending order is empty."}` |
| `1146-1150` | Revalidate each item against `Menu` |
| `1230-1257` | `Order(...)` created and flushed |
| `1263-1275` | `OrderItem` rows created |
| `1281` | `reserve_inventory_for_order(order)` |
| `1457` / `1464` | Production: `preview.status = "confirmed"`, then `db.session.commit()` |
| `1312-1344` | Demo path (`phone` starts with `DEMO-`): marked paid, inventory consumed, committed |

The guard at `1116-1123` is exactly the safety net that should have caught this — but it reads
`items` from `preview.items_json`, which still holds the original item, so it does not fire.

The confirm branch is reached on the **next** message: `run_agent:8468` calls
`is_confirmation(message)`, and `agent.py:8491-8498` calls `confirm_pending_order`. `CONFIRMATION_
PHRASES` contains `"yes"`. `modify_pending_order` is only reached at `run_agent:9638`, far later
in the same function, so confirmation is evaluated first and the two never collide within a turn.

### 2.7 Is the reported "resurrection" sequence actually possible?

**Yes.** Reproduced end-to-end. Script: `/tmp/opencode/verify/d02_repro.py` and
`d02_repro_v2.py`, run from `/tmp` against `sqlite:///:memory:` with
`PYTHONDONTWRITEBYTECODE=1`. The customer's phone begins `DEMO-` so that
`confirm_pending_order` takes the branch at `agent_tools.py:1312-1344` and needs no payment
gateway. The real repository functions were called unmodified.

**Case A — control, partial removal (`remove the lemonade` on a ×2 line).** The list does not
empty, so control flow reaches 8126 and 8135:

```
pending preview = Lemonade x2
agent reply : 'Your updated order:\n\n• *Lemonade* × 1\n\nTotal: 500 FCFA\n\nPlease confirm your order.'
DB items_json=[{"name":"Lemonade","quantity":1,...}] total=500.0     <-- PERSISTED
then "yes"  -> OrderItem: Lemonade x1 @ 500.0                        <-- CORRECT
RESURRECTED: False
```

This proves the persistence path itself is sound and isolates the fault to the early return.

**Case B — defect, list emptied (`remove the lemonade` on a ×1 line):**

```
pending preview = Lemonade x1
STEP 1  customer: 'remove the lemonade'
  agent reply : 'Your pending order is now empty.'
  DB items_json=[{"name":"Lemonade","quantity":1,...}] total=500.0   <-- UNCHANGED
  is_confirmation('yes') = True
STEP 2  customer: 'yes'  -> run_agent:8468 -> confirm_pending_order()
  result: {"success": true, "order": {"status":"Completed","payment_status":"Paid",
                                      "total":500.0,"items":[{"name":"Lemonade","quantity":1}]}}
  DB items_json status=confirmed  real_orders=1
  OrderItem: Lemonade x1 @ 500.0
RESURRECTED: True
```

**Case C — same defect via explicit quantity (`remove 2 lemonade` on a ×2 line):** identical
outcome, `Lemonade x2` in a real order.

### 2.8 Trigger description — refined

The original report cited "remove the only item in my order" as a single ordinary message. That is
accurate but understates how broad the trigger is. The defect fires whenever a **single call**
empties the list, which covers at least three ordinary phrasings:

1. A ×1 line and `"remove the lemonade"` (Case B) — the most common real-world case.
2. A ×2 line and `"remove 2 lemonade"` (Case C).
3. Any multi-line order reduced to one line, then a final removal of that line — the penultimate
   removal persists, the last one empties and is lost.

The precondition is simply that the removal exhausts the list within one call. It is not an edge
case.

### 2.9 Production impact

The reproduction used the demo branch for determinism. The production branch behaves the same way
when the payment gateway is reachable: `Order` and `OrderItem` rows are created at
`agent_tools.py:1230-1275`, inventory is reserved at `:1281`, and on a successful PayDunya
checkout the transaction commits at `:1464` with `preview.status = "confirmed"` at `:1457`. The
customer is sent a checkout URL for an order containing the item they removed.

One accurate qualification: if the PayDunya call raises or returns no token, the code rolls back
at `:1394` / `:1409` / `:1433` and **no** order is persisted. So the defect manifests as a
persisted, money-affecting order only when the payment gateway is configured and reachable — which
is the normal production state for a functioning deployment. An earlier run of the reproduction
with a non-`DEMO` phone and no credentials confirmed exactly this rollback behaviour
(`success: false`, `real_orders=0`), so the qualification is observed rather than assumed.

### 2.10 D-02 verdict

**CONFIRMED.** The early return at `agent.py:8062-8070` precedes the sole persist (`:8126`) and
sole commit (`:8135`); `confirm_pending_order` re-reads `items_json` from the database
(`agent_tools.py:1080-1101`) and its empty-order guard does not fire. Reproduced with a passing
control that isolates the fault to the early return.

---

## 3. Do existing tests cover either defect?

**No. Neither defect is covered.**

### D-02

`backend/test_order_pipeline.py:98-182`, `test_contextual_modify_reaches_real_agent_path`, is the
only test that touches this function — and it **replaces it**:

```python
# test_order_pipeline.py:149-152
with patch(
    "services.ai.agent.modify_pending_order",
    side_effect=fake_modify_pending_order,
):
```

The replacement `fake_modify_pending_order` (`:130-147`) records its arguments and returns a
canned response. The real function is never executed, so the early-return-before-persist path is
never reached. The test's own docstring (`:108-109`) says it "deliberately mocks only the final DB
mutation function" — accurate as to intent, but the function mocked *is* the entire unit under
discussion, so the defect is invisible to it. Its assertions (`:168-181`) check only that
`run_agent` rewrote "make it two" into "change the quantity of 2 Signature Lebanese Shawarma".

A repo-wide search of all seven test files for `modify_pending_order`, `confirm_pending_order`,
`update_pending_order_quantity`, `"now empty"`, and `"remove 2"` returns only the three
`test_order_pipeline.py` lines above. No test asserts on `PendingOrder.items_json` after a
modification, and no test asserts that an agent message matches persisted state.

### D-01

No test references `timeout`, `max_retries`, or retry behaviour.
`backend/test_openrouter.py:11` (`test_openrouter_connection`) makes a **live** call to OpenRouter
but asserts only `response.choices` and non-`None` content — it exercises a success path, so it
can never observe a timeout, a retry count, or a stall. It is also unsuitable for CI: it needs
live credentials and network, and it would pass even if the client had no bound at all.

There is no fake or mock provider in the suite, so the provider layer has no test seam. A test
that asserted "a 500 produces at most N upstream requests" or "a hanging endpoint is abandoned
within T seconds" would fail today and is exactly what is missing.

---

## 4. Summary of corrections to the original report

| # | Original claim | Verified position |
|---|---|---|
| 1 | D-01 worst case "up to ~30 minutes" / "tens of minutes" for one `generate()` | **Understated.** Measured 6 attempts × 600 s = **~60 minutes**. The 30-minute figure is correct for `analyze_image` (3 × 600 s). |
| 2 | D-01 implies the webhook stalls | **Imprecise.** The webhook returns `200` immediately (`app.py:92-94`); the stall consumes one of two worker threads, and the pipeline halts after two. |
| 3 | D-01 "up to 6 upstream requests" | **Confirmed by measurement** (6 for 500/429/timeout; 2 for 401; 3 for `analyze_image`). |
| 4 | D-01 impact framed as reachable | **Qualified.** The absent bound is proven; actually consuming 600 s is theoretical and requires an upstream that accepts then stalls. Connect failures are capped at 5 s. |
| 5 | D-02 trigger "a single ordinary message" | **Confirmed and if anything broader** — fires whenever one removal call empties the list, including the very common ×1 line case. |
| 6 | D-02 described as reaching a real order | **Confirmed**, with the qualification that the production path rolls back if the payment gateway is unreachable; it persists when PayDunya is configured, i.e. in normal production. |

No finding was disproven. Both Critical findings survive verification; D-01 is worse than
reported, and D-02 is confirmed by direct reproduction.
