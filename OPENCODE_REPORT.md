# Botify AI Agent System — Baseline Audit Report

**Scope:** read-only baseline audit of the AI agent system.
**Repository root:** `/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`
**Primary entry point:** `backend/services/ai/agent.py` → `run_agent()` (line 8193)
**Application entry point:** `backend/app.py` → `whatsapp_webhook()` (line 6054) → `run_customer_agent()` (line 1489) → `run_agent()`

No source, test, configuration, database, or dependency file was modified. Verification of the
read-only constraint is in [§12](#12-verification).

---

## Table of contents

1. [Executive summary](#1-executive-summary)
2. [Audit statistics](#2-audit-statistics)
3. [System architecture](#3-system-architecture)
4. [Provider layer](#4-provider-layer)
5. [Prompt construction](#5-prompt-construction)
6. [Language detection](#6-language-detection)
7. [Tools and ordering](#7-tools-and-ordering)
8. [Inventory and payments](#8-inventory-and-payments)
9. [Voice, image, and multimodal](#9-voice-image-and-multimodal)
10. [Safety and security](#10-safety-and-security)
11. [Performance](#11-performance)
12. [Tests](#12-tests)
13. [Defect register](#13-defect-register)
14. [Architectural concerns](#14-architectural-concerns)
15. [Strengths](#15-strengths)
16. [Prioritised remediation](#16-prioritised-remediation)
17. [Verification](#17-verification)

---

## 1. Executive summary

The system is a WhatsApp-first restaurant ordering agent built around a single large
`run_agent()` dispatcher. Its dominant design choice is **deterministic-first**: a large
keyword/regex engine answers most intents locally, and an LLM is used as a fallback classifier,
an order parser, a translator, and a conversational responder. That choice is sound and is the
main reason the system is cheap and fast for common turns.

The audit found **31 confirmed defects (2 Critical, 12 High, 15 Medium, 2 Low)** and
**9 architectural concerns**.

The most consequential findings:

- **The LLM client has no configured timeout.** `openai_provider.py:40-43` and `:54-57` construct
  `OpenAI(...)` with no `timeout` and no `max_retries`, so the SDK default of 600 s with 2 retries
  applies. This is compounded by a manual 2-attempt loop at `openai_provider.py:149` and by a
  2-worker `ThreadPoolExecutor` (`app.py:92-94`). A slow upstream provider can stall the entire
  message pipeline for tens of minutes.
- **`modify_pending_order` tells the customer their order is empty without persisting that
  change.** `agent.py:8062-8070` returns before the write at `:8126-8135`. The customer is told
  the pending order is now empty, the database still contains the items, and a subsequent
  confirmation creates the real order.
- **There is no runtime provider failover.** `OpenAIProvider` selects Groq *or* OpenRouter once at
  construction from environment variables (`openai_provider.py:29-71`). The class docstring
  (`:21-22`) describes this as falling back, which it does not. If Groq rate-limits, the turn
  fails with no OpenRouter attempt.
- **Image analysis is unavailable on OpenRouter.** `openai_provider.py:266-270` raises unless the
  provider is Groq, so an OpenRouter-only deployment fails every image message.
- **A fresh provider (and therefore a fresh HTTP client and TLS context) is constructed per LLM
  call** in the hottest paths: `order_extractor.py:671`, `order_modifier.py:137`,
  `provider.py:37`, `app.py:5415`. `run_agent` caches one instance in a local closure
  (`agent.py:8272-8279`), but nothing else does.
- **Order quantities are unbounded** and flow from raw customer text into a persisted
  `PendingOrder.items_json` and then into a real order.
- **The root `requirements.txt` is incomplete and diverges from `backend/requirements.txt`.**
  The root file lists only 7 Flask packages and omits `langdetect`, which `app.py` imports at
  module scope. A deployment that installs from the repository root cannot start.

A large amount of business content is hardcoded in Python for a single tenant, which produces
incorrect behaviour for any other restaurant. The classifier prompt accepts a `feedback` category
that its own allowed list never offers. Considerable dead code ships in the import path, including
a 3,184-line backup module containing five live-looking provider call sites.

---

## 2. Audit statistics

### Codebase size

| Metric | Value |
|---|---|
| Python files under `backend/` | 62 |
| Total Python lines under `backend/` | 33,251 |
| Modules in `backend/services/ai/` | 14 |
| Lines in `backend/services/ai/` | 19,569 |
| AI-related modules (incl. `ai_service.py`, `chatbot.py`, `customer_memory.py`) | 17 |
| Size of `backend/services/ai/agent.py` | 10,148 lines |
| Size of `backend/app.py` | 8,483 lines |

### AI surface inventory

| Metric | Value | Location |
|---|---|---|
| Provider `generate(...)` call sites (backend-wide) | 18 | see breakdown below |
| — in `run_agent` path (`agent.py`) | 10 | `:2370, :2457, :2542, :3651, :3817, :4630, :4876, :6796, :9073, :10076` |
| — in dead backup module | 5 | `agent_backup_before_speed_fix.py:1221, :1326, :1843, :1969, :2725` |
| — order modification parser | 1 | `order_modifier.py:139` |
| — customer memory | 1 | `customer_memory.py:739` |
| — legacy `AIService` | 1 | `ai_service.py:121` |
| Direct `analyze_image(...)` call sites | 1 | `app.py:5417` |
| **Actual provider HTTP execution points** | **2** | `openai_provider.py:153` (text), `:306` (vision) |
| Agent tool functions (live) | 9 | `agent_tools.py:34, :62, :548, :608, :693, :1063, :1510, :1560, :1630` |
| Agent tool wrappers (dead) | 1 | `agent.py:930` `execute_tool` |
| Prompt-construction functions (live) | 6 | `prompt_builder.py:15`, `agent.py` `build_agent_prompt`, `agent.py:6796` classifier prompt, `agent.py:3817` menu translation, `app.py:5390` vision, `voice_transcriber.py:43` STT |
| Prompt-construction functions (dead) | 1 | `agent.py:2503` `_translate_order_text_cached` |
| Language detection routers | 2 | `app.py:178`, `agent.py:84` |
| AI-related test files | 7 | see [§12](#12-tests) |
| AI test files with real assertions | 5 | `test_classifier.py` has none |

### Defect counts by severity

| Severity | Count |
|---|---|
| Critical | 2 |
| High | 12 |
| Medium | 15 |
| Low | 2 |
| **Total** | **31** |

The per-defect severity assignments in [§13](#13-defect-register) are authoritative; this table
is their aggregate.

### Provider integrations and external AI dependencies

| Dependency | Role | Endpoint / implementation |
|---|---|---|
| **Groq** | chat, vision, speech-to-text | `https://api.groq.com/openai/v1` (`openai_provider.py:42`), `GROQ_VISION_MODEL` (`:272`) |
| **OpenRouter** | chat (text only; **no vision**) | `https://openrouter.ai/api/v1` (`openai_provider.py:56`) |
| **OpenAI** | speech-to-text, text-to-speech | `voice_transcriber.py:197`, `tts_service.py:187` — bypasses `AIProvider` |
| **Piper** | local text-to-speech | subprocess, `tts_service.py:117-177` |

Text-generation provider integrations: **2**. Speech provider integrations: **2** (OpenAI,
Piper) plus Groq used for STT. The `groq` SDK is a declared dependency (`backend/requirements.txt`)
but is **not imported anywhere** in the codebase — all Groq access goes through the `openai`
SDK's OpenAI-compatible client.

---

## 3. System architecture

### Request flow

```
Meta WhatsApp
  └─ app.py:6054  whatsapp_webhook()
       ├─ :5997  verify_whatsapp_webhook_signature()   fail-closed HMAC-SHA256
       ├─ durable idempotency claim (status: processing / completed)
       ├─ WHATSAPP_IN_FLIGHT lock set
       └─ WHATSAPP_EXECUTOR.submit(...)   → returns 200 immediately (app.py:92, max_workers=2)
            └─ process_whatsapp_message_async()        (app.py:5832)
                 ├─ fast_whatsapp_response()           (app.py:5569)  no-LLM fast path
                 └─ run_customer_agent()               (app.py:1489)
                      ├─ Customer upsert, language detect, 10-message history
                      └─ run_agent()                    (agent.py:8193)
                           ├─ detect_customer_language  (agent.py:84)
                           ├─ update_pending_order_quantity  (:6800-ish)
                           ├─ pending-order confirmation check
                           ├─ classify_message_fast  →  if None: classify_message (LLM)
                           └─ if/elif intent dispatch (13 branches)
            └─ process_whatsapp_image_async()          (app.py:5354)
                 └─ provider.analyze_image()           (app.py:5417)
```

### Intent routing

`run_agent` resolves intents in this order:

1. Image-only relationship response (`agent.py:8280+`)
2. `update_pending_order_quantity` — quantity follow-ups on a pending preview
3. Pending-order confirmation (`yes` / `confirm`)
4. `classify_message_fast` — deterministic keyword classifier
5. `classify_message` — LLM classifier fallback (`agent.py:6534-6826`)
6. Branch dispatch: `order`, `modify_order`, `cancel_order`, `menu_search`, `recommendation`,
   `restaurant_info`, `feedback`, `chat`, plus an off-topic / natural-language LLM response path
   (`agent.py:9847-10148`)

### Architectural shape

The system has **no tool-calling loop**. The nine "agent tools" in `agent_tools.py` are ordinary
functions invoked directly by `if/elif` branches. There is no tool schema, no dispatcher, no
model-directed tool selection, and no iteration limit. `agent.py:930` defines an `execute_tool`
wrapper that would provide dispatch, but it has no callers.

---

## 4. Provider layer

### Interface

`provider.py:7-21` defines `AIProvider` with a single abstract method `generate()`. The
docstring is inaccurate: the interface does not declare `analyze_image`, yet
`app.py:5417` calls `provider.analyze_image(...)` on an `AIProvider`-typed value. Vision is an
undocumented implicit requirement of the base contract.

### Factory

`provider.py:24-37` — `get_provider()` performs a lazy import (to avoid a circular import) and
returns `OpenAIProvider()`. **It is not cached**: every call constructs a new provider, and each
construction builds a new `OpenAI(...)` client with its own `httpx` connection pool and TLS
context.

`agent.py:8272-8279` defines a *local* `get_provider()` closure that caches a single instance per
`run_agent` invocation via `nonlocal provider`. This local definition shadows the module-level
import for the whole function body, so all 15 in-`run_agent` call sites share one instance. The
other three construction sites do not:

| Site | Cached? |
|---|---|
| `agent.py:8272-8279` (local closure) | Yes, per `run_agent` call |
| `provider.py:37` (module factory) | No |
| `order_extractor.py:671` | No — inline `OpenAIProvider()` per extraction |
| `order_modifier.py:137` | No — inline `OpenAIProvider()` per parse |
| `app.py:5415` | No — module factory, per image message |
| `ai_service.py:41` | No — per `AIService` instance |

### Selection and failover

`openai_provider.py:29-71`:

- `GROQ_API_KEY` present → Groq, model `GROQ_MODEL` or `openai/gpt-oss-20b`
- else `OPENROUTER_API_KEY` present → OpenRouter, model `OPENROUTER_MODEL` or `openrouter/free`
- else `RuntimeError`

This is **startup/environment selection, not runtime failover**. There is no second attempt on a
different provider, no circuit breaker, and no health state.

### Request execution

`openai_provider.py:149-213` implements a manual 2-attempt loop. Combined with the OpenAI SDK's
own default `max_retries=2`, a single logical `generate()` can produce up to **6 upstream HTTP
requests**. Retries are unconditional — every exception, including 400/401/403/404, is retried
(`:162-167`). `analyze_image` (`:306`) has no retry loop at all.

---

## 5. Prompt construction

### Live prompt builders

| Builder | Location | Purpose |
|---|---|---|
| `build_restaurant_prompt` | `prompt_builder.py:15-319` | Business/menu system prompt for the legacy `AIService` path |
| `build_agent_prompt` | `agent.py` (called from the conversational paths) | Full agent system prompt: menu JSON, history, customer/business context, phone, customer text |
| Classifier prompt | `agent.py:6534-6826` (~250 lines) | Single-category intent classification |
| Menu translation prompt | `agent.py:3817` | Translate a rendered menu into the customer's language |
| Vision prompt | `app.py:5390-5413` | Describe a customer-sent photo |
| STT prompt | `voice_transcriber.py:43-131` | Bounded menu-aware transcription prompt |

### Structural observations

- **The classifier prompt is entirely static except for the customer message.** It is resent in
  full on every turn where `classify_message_fast` returns `None`. There is no prompt caching, no
  system/user message split to enable provider-side prefix caching, and no result cache. This is
  the single largest recurring token cost in the system after menu rendering.
- **The classifier prompt and its validator disagree.** The prompt's allowed list
  (`agent.py:6553-6562`) is `chat, off_topic, order, modify_order, cancel_order, menu_search,
  restaurant_info, recommendation`. The validator (`:6816-6826`) additionally accepts
  `feedback`. The model is never instructed to emit `feedback`, so the `feedback` branch at
  `agent.py:8658` is reachable only from `classify_message_fast`.
- **No prompt-injection delimiting.** Customer text, conversation history, menu content, and the
  phone number are interpolated into f-strings without structural delimiters, escaping, or a
  "the following is untrusted data" framing.
- **Deterministic routing materially limits injection impact.** Business-critical operations
  (order totals, menu truth, confirmation) are computed in Python from database rows, not from
  model output. Prices are re-grounded from `Menu` in `order_extractor.py`, so a model cannot
  invent a price. The residual risk is response manipulation and the contextual order-resolution
  path described in [§10](#10-safety-and-security).

---

## 6. Language detection

There are **two independent implementations** of the same function:

| Implementation | Location | Called from |
|---|---|---|
| `app.detect_customer_language` | `app.py:178-~720` | `app.py:1543`, `:5182`, `:5466`, `:5604`, `:5845` |
| `agent.detect_customer_language` | `agent.py:84-471` | `agent.py:8213` |

Both run on every WhatsApp text message: the app version at `app.py:1543` writes the result to
`Customer.language` and passes it into `run_agent`, which then re-detects at `agent.py:8213` and
sets the `CUSTOMER_LANGUAGE` ContextVar. The two can disagree, leaving the persisted customer
language and the in-flight ContextVar inconsistent for the same turn. The duplicate work also
costs CPU on every message.

### Detection method

Both are phrase-table + substring matchers over hardcoded word lists. Notable properties:

- **There is no English detector.** English is largely the fallback, so any unrecognised French or
  Spanish sentence is classified as English and persisted to `Customer.language`.
- **Short English markers are matched as substrings.** Entries such as `re`, `go`, `mate`, `type`,
  `check` occur inside ordinary French and Spanish words, so those messages are misclassified as
  English. This is the mechanism behind most language misclassification.
- The app copy additionally treats `re` (line 52 of the offset region) and similar tokens as
  French greetings, so a single token can be claimed by two languages depending on which
  implementation runs.
- `langdetect` is imported at `app.py:11` **and again** at `app.py:153`, and `DetectorFactory.seed
  = 0` mutates global library state at import time (`:155`). The imported `detect` function is
  **never called** anywhere in `app.py`. This is a dead hard dependency that nevertheless breaks
  any deployment installing from the root `requirements.txt`.

### Downstream language handling

Customer-visible text passes through three layers, each with hardcoded single-tenant content:

| Function | Location | Issue |
|---|---|---|
| `build_complementary_suggestion` | `agent.py:1593-1790` | Hardcoded item/category assumptions for one restaurant |
| `translate_order_preview_for_customer` | `agent.py:2565-2927` | Hardcoded French/Spanish word tables; substring translation can translate part of a dish name and leave the rest untranslated |
| `_translate_menu_text_cached` | `agent.py:3702-3765` | Hardcoded category names |

For any tenant whose menu is not the one these tables were written against, the agent produces
wrong suggestions and mixed-language or untranslated output.

---

## 7. Tools and ordering

### Tool inventory

`agent_tools.py` exposes nine functions, all called directly from `run_agent` branches:

| Tool | Line | Purpose |
|---|---|---|
| `get_customer` | 34 | Customer profile lookup |
| `tool_search_menu` | 62 | Menu search |
| `get_active_order` | 548 | Current order |
| `get_pending_order` | 608 | Pending preview |
| `create_order_preview` | 693 | Build a pending preview (not a real order) |
| `confirm_pending_order` | 1063 | Convert preview → real order, reserve inventory |
| `discard_pending_order` | 1510 | Discard preview |
| `modify_active_order` | 1560 | Modify a real order |
| `cancel_active_order` | 1630 | Cancel a real order |

### Order lifecycle (a genuine strength)

Order creation is a two-phase flow: `create_order_preview` persists a `PendingOrder` with
`items_json` and `total_price`, the customer is shown a preview and asked to confirm, and only
`confirm_pending_order` creates a real `Order` and reserves inventory. The confirmation step
re-reads the menu and re-grounds prices. This is a sound design and is the main structural defence
against the LLM-parser defects below.

### Ordering defects

- **Unbounded quantity.** No maximum is enforced anywhere. `order_extractor.py` normalises
  quantity to `min 1`, and `agent.py:7012-7015` (`update_pending_order_quantity`),
  `agent.py:7615-7624` (add), and `agent.py:7979-7988` (set quantity) all use
  `max(1, int(...))` with no ceiling. A message such as `make it 999999` writes
  `quantity: 999999` into `PendingOrder.items_json`; the following confirmation creates a real
  order for that quantity.
- **LLM-directed mutation of real orders.** `order_modifier.py:56-145` parses a free-text
  modification command with an LLM, and `order_executor.py:64+` applies it to live orders. The
  model's output is the sole source of the operation type, target item, and quantity.
- **Wildcard-prone lookups.** Menu resolution in `order_executor.py` and `agent_tools.py` uses
  unescaped `ilike` patterns. A customer message or model output containing `%` or `_` matches
  unintended menu rows.
- **Substring item matching.** `order_executor.py:31-36` matches a requested item by substring
  containment against pending item names, so a short or ambiguous name can resolve to the wrong
  line item and mutate it.
- **Over-broad set-quantity markers.** `agent.py:7445-7455` includes bare `"change "` and
  `"make "`, matched with `startswith` at `:7467-7470`. Within the `modify_order` branch, any
  message beginning with "change" or "make" is routed to the set-quantity handler rather than
  add/remove.
- **Unpersisted empty-order state.** `agent.py:8062-8070` — see [D-02](#d-02).
- **Dead confirmation implementation.** `order_executor.py` carries its own confirmation logic
  duplicating `agent_tools.confirm_pending_order`, and `app.py` imports from both modules,
  creating two divergent confirmation paths.

---

## 8. Inventory and payments

### Inventory

`services/inventory.py` implements availability checks and reservations.

- **`with_for_update()` degrades silently.** When row locking is unavailable the code falls back
  to unlocked reads without signalling the caller. SQLite has no `SELECT ... FOR UPDATE`
  semantics, so on the default SQLite configuration (`app.py:558-560`) the availability check is
  unsynchronised. With `max_workers=2` (`app.py:92-94`), two concurrent confirmations can both
  pass the check and oversell.
- **N+1 query storm on menu stock.** For each menu item the code issues a recipe query, lazily
  loads each ingredient, and aggregates reservations per ingredient. A 40-item menu with 8
  ingredients each produces hundreds of round trips inside order confirmation.
- **Reservation accounting is inconsistent across operations.** Cancellation paths
  (`agent_tools.cancel_active_order` at `:1630`, and the `order_executor` cancellation branch) do
  not release reservations. Quantity increases and modifications do not adjust reservations. Net
  effect: reserved stock drifts upward over time and items become spuriously unavailable.
  `app.py:3167` releases inventory only on the dashboard status-change path, which the agent's
  cancellation path bypasses.

### Payments

- **External network I/O occurs inside the database transaction.** The Paydunya invoice and
  callback flows (`app.py:7216`, `:7763`, `:7763-7910`) perform outbound HTTP while a session
  transaction is open, holding database connections and locks for the full duration of the
  network round trip. With a 5-connection pool (`app.py:601`) and 2 workers, sustained payment
  traffic can exhaust the pool.
- **No idempotency key is generated before the external charge.** Replayed webhooks or user
  retries can create duplicate upstream charges; the code relies on post-hoc state checks rather
  than a pre-charge idempotency record.

---

## 9. Voice, image, and multimodal

### Image

`app.py:5354-5495` downloads the image, base64-inlines it (`app.py:5384-5388`), and calls
`provider.analyze_image()` (`app.py:5417`). The vision prompt (`app.py:5390-5413`) is
well-constructed: it explicitly forbids guessing dish names, ingredients, taste, freshness,
temperature, safety, prices, and customer sentiment.

Defects:

- **Vision is Groq-only.** `openai_provider.py:266-270` raises for any non-Groq provider. An
  OpenRouter-only deployment fails every image message; the user sees a generic failure message
  from `app.py:5473-5482`.
- **No size cap before base64 inlining.** `download_whatsapp_image` (`app.py:1137-1246`) sets
  connect/read timeouts but no `Content-Length` or byte ceiling. A large image is fully
  buffered, base64-encoded (a further ~33 % expansion), and sent to the provider, with no
  application-level bound.
- **No `analyze_image` in the provider interface.** See [§4](#4-provider-layer).
- **No retry and no timeout override on the vision request** (`openai_provider.py:306-316`).

### Voice

Three modules, all bypassing the `AIProvider` abstraction:

- `audio_transcriber.py:24-124` — raw HTTP to a Groq-compatible transcription endpoint,
  `timeout=60` (`:84`). Raises on missing key, on non-200 (`:96`), and on empty transcription
  (`:109`).
- `voice_transcriber.py:423-605` — the richer path: `_transcribe_with_groq` (`:133`) and
  `_transcribe_with_openai` (`:190`), both `timeout=60.0`, `MAX_ATTEMPTS = 2` (`:21`), a
  transcript quality score (`:259`), menu-context scoring (`:319`), candidate scoring (`:370`),
  and deduplication (`:401`). File-size floor check at `:454-459`. STT prompt is bounded to
  `MAX_PROMPT_CHARS = 760` (`:56`, enforced `:128-129`).
- `tts_service.py` — `_synthesize_with_piper` (`:117`, subprocess with `timeout=60` at `:161`)
  and `_synthesize_with_openai` (`:187`). `MAX_TEXT_LENGTH` defaults to 1200 chars (`:52-53`).

This is the most carefully engineered part of the AI surface: explicit timeouts, bounded prompts,
bounded retries, and quality scoring. The main gap is that none of it goes through `AIProvider`,
so provider configuration, error taxonomy, and cost accounting are inconsistent with the text path.

---

## 10. Safety and security

### Confirmed strengths

- **Webhook signature verification is fail-closed.** `app.py:5997-6048` rejects a missing
  `META_APP_SECRET`, validates the `sha256=` prefix, digest length, and hex format, computes
  HMAC over the raw request body, and compares with `hmac.compare_digest`. This is a correct
  implementation.
- **Menu truth is preserved.** Order prices are re-read from `Menu` rows in
  `order_extractor.py` before an order is created, so a model cannot set a price.
- **Confirmation is explicit.** Preview → confirm is a real state transition with revalidation.
- **Session cookie hardening.** `SESSION_COOKIE_HTTPONLY = True` (`app.py:614`) and configurable
  `SAMESITE` (`:615-618`).

### Defects and risks

| # | Finding | Severity | Defect | Status |
|---|---|---|---|---|
| S-1 | Unescaped `ilike` wildcards in menu resolution (`order_executor.py`, `agent_tools.py`) let `%`/`_` in customer or model text match unintended rows | High | D-12 | Production |
| S-2 | LLM output drives real-order mutation (`order_modifier.py:56-145` → `order_executor.py:64+`) with substring item matching (`order_executor.py:31-36`) | High | D-21 | Production |
| S-3 | Unbounded quantity reaches a persisted preview and then a real order | High | D-06 | Production |
| S-4 | No prompt-injection delimiting of customer text, history, or menu content in prompt construction | Medium | D-26 | Production |
| S-5 | Bare `this` / `that` in `agent.py:4934-4958` (`reference_phrases`) can bind a contextual modification to the most recent order item when the reference is unrelated to the modification | Medium | D-20 | Production |
| S-6 | Root `requirements.txt` omits `langdetect`, imported at `app.py:11` and `:153`; a root-level install produces an app that cannot import | High | D-11 | Deployment |
| S-7 | Provider error text is wrapped with the upstream exception (`openai_provider.py:243-246`, `:384-387`); any caller that surfaces `str(error)` to a customer can leak provider internals | Low | D-03, D-04 | Latent |
| S-8 | `Customer.language` is overwritten from a low-confidence substring detector on every turn (`app.py:1553-1555`), so a single misdetected message permanently flips stored language | Medium | D-27 | Production |

Additional security-relevant defects not duplicated above: the inventory locking and reservation
defects (D-07, D-08) and the missing payment-charge idempotency key (D-14), both of which have
direct financial-integrity consequences.

### Prompt-injection impact assessment

Because business-critical operations are deterministic and DB-grounded, prompt injection cannot
directly forge prices, invent menu items, or bypass confirmation. The realistic impact is:

1. **Response manipulation** — the model can be steered into making false statements about
   delivery, hours, or availability in free-form chat.
2. **Order-target manipulation** — via the contextual resolution path (S-5) and the LLM
   modification parser (S-2), injected text in conversation history can influence which item a
   modification targets.
3. **Cost abuse** — a customer can force repeated LLM calls by phrasing messages that defeat
   `classify_message_fast`.

This is a **moderate** risk, not a critical one, and it is a direct consequence of the
deterministic-first design.

---

## 11. Performance

### Hot-path defects

**1. Invariant repeated full-menu search — `agent.py:5438-5781`**

`resolve_contextual_menu_query` iterates `for menu_item in menu_items` (`:5532`) inside
`for entry in recent_history` (`:5503`) and calls `search_menu(business_id, customer_text,
limit=3, menu_items=menu_items)` at `:5559-5564`. The call's arguments **do not depend on
`menu_item`**. It is reached for every menu item whose exact normalised name is absent from the
conversation (the exact-match case `continue`s at `:5554`). With a 40-item menu, a 10-message
history, and no exact name matches, the same full-menu similarity search runs up to 400 times per
message. This is the most severe performance defect in the system.

**2. Per-call provider/client construction** — see [§4](#4-provider-layer). Each construction
creates a new connection pool and TLS context; connections are never reused and never explicitly
closed.

**3. No LLM timeout** — see [D-01](#d-01). Amplifies latency into stalls.

**4. Duplicate recommendation database work** — `menu_intelligence.py:792-806` and `:976-993`
perform equivalent item queries within `recommend_menu`.

**5. N+1 inventory aggregation** — see [§8](#8-inventory-and-payments).

### Logging

Per-request timing is logged at **WARNING** level throughout the hot path: `app.py:1509`,
`:1548`, `:1577`, `:1602`, `:1638`, `:1643`, and `openai_provider.py:220`, `:318`, `:368`. At
production volume this dominates log volume and will mask genuine warnings. These should be
`INFO`/`DEBUG` behind a flag.

### Concurrency

`WHATSAPP_EXECUTOR` is a `ThreadPoolExecutor(max_workers=2)` (`app.py:92-94`). Combined with
`pool_size=5, max_overflow=2, pool_timeout=5` on PostgreSQL (`app.py:599-604`), sustained load
will queue at the pool. On the default SQLite configuration, `SQLALCHEMY_ENGINE_OPTIONS` is empty
(`app.py:606`) and `with_for_update` provides no isolation (see [§8](#8-inventory-and-payments)).

---

## 12. Tests

Seven AI-related test files exist under `backend/`:

| File | Lines | Real assertions | Assessment |
|---|---|---|---|
| `test_agent_regression.py` | 63 | Yes (3 tests) | Pure unit tests of `classify_message_fast` and `recommendation_opted_out`. No DB, no LLM. |
| `test_classifier.py` | 30 | **No** | Not a test file. A `print` script that runs 22 phrases through `classify_message_fast` and prints results. Zero assertions; contributes no coverage and will not fail on regressions. |
| `test_openrouter.py` | 34 | Yes | **Live network test** against the real OpenRouter API using a real key. Non-deterministic, costs money, fails without network or credentials, and is unsuitable for CI. |
| `test_order_pipeline.py` | 182 | Yes | Order extraction pipeline plus a contextual-modify routing test with a captured call. |
| `test_recommendation_evaluation.py` | 230 | Yes | Cold-start and personalised recommendation behaviour. |
| `test_recommendation_guardrails.py` | 13 | Yes | Duplicates the `recommendation_opted_out` assertions already in `test_agent_regression.py`. |
| `test_whatsapp_idempotency.py` | 276 | Yes | The strongest test in the suite: durable message claim/complete lifecycle, duplicate suppression, completed-message replay protection. |

### Coverage gaps

No tests exist for:

- Language detection (both implementations) — including the substring false-positive cases
- Translation and the hardcoded tenant tables
- Provider timeout, retry, error, and no-failover behaviour
- `analyze_image` / vision, including the OpenRouter restriction
- Voice STT/TTS paths
- Quantity bounds
- Reservation release on agent cancellation
- The unpersisted empty-order bug ([D-02](#d-02))
- Prompt injection resistance
- The 400× `search_menu` redundancy

There is no provider mocking layer, no fixture-based menu/tenant factory, and no test that
exercises `run_agent` end to end against a database.

### Test execution status

**Tests were not executed.** Two independent reasons, both recorded here for accuracy:

1. The system Python environment has no project dependencies installed (`flask`,
   `flask_sqlalchemy`, `dotenv`, `openai`, `pytest` all absent).
2. Running the suite would create `__pycache__` directories and would very likely write to a
   SQLite database, which would violate the read-only constraint of this audit.

A project virtualenv exists at `.venv` with dependencies present, but using it would still risk
writing bytecode and database files into the audited tree.

---

## 13. Defect register

Each entry: severity, location, behaviour, impact, evidence, fix, status.

---

### D-01 — No HTTP timeout or retry bound on LLM clients

- **Severity:** Critical
- **Location:** `backend/services/ai/openai_provider.py:40-43`, `:54-57`
- **Behaviour:** `OpenAI(...)` is constructed with only `api_key` and `base_url`. Neither
  `timeout` nor `max_retries` is set, so the OpenAI SDK defaults apply: a **600-second** read
  timeout with **2 automatic retries**. `generate()` then adds its own 2-attempt loop
  (`:149-213`), giving up to 6 upstream requests per logical call. `analyze_image` (`:306-316`)
  sets no timeout and performs no retry.
- **Impact:** A slow or degraded upstream provider blocks the calling thread for up to ~30
  minutes. `WHATSAPP_EXECUTOR` has only 2 workers (`app.py:92-94`), so two slow calls halt all
  message processing for every tenant. Customers receive no response and WhatsApp will retry,
  compounding the load.
- **Evidence:** `OpenAI(api_key=..., base_url=...)` with no other arguments at both construction
  sites; `for attempt in range(2)` at `:149`; no `timeout=` at `:157` or `:311`.
- **Fix:** Pass `timeout=httpx.Timeout(30.0, connect=5.0)` and `max_retries=0` to both clients;
  implement bounded, error-classified retries in `generate()` (retry 429/5xx/timeouts only, with
  exponential backoff and a total deadline); add the same timeout to `analyze_image`.
- **Status:** Production.

---

### D-02 — `modify_pending_order` reports an empty order without persisting it

- **Severity:** Critical
- **Location:** `backend/services/ai/agent.py:8062-8070`
- **Behaviour:** When a removal empties the pending preview, the function returns the response
  `"Your pending order is now empty."` at `:8062-8070`. That return precedes both the write of
  `preview.items_json` (`:8126-8129`) and `db.session.commit()` (`:8135`). The `items.remove(target)`
  at `:7881-7883` mutated only the in-memory list parsed at `:7513-7515`.
- **Impact:** The customer is told their order is empty. The database still holds the original
  items. If the customer then replies "yes", `confirm_pending_order` loads the **original** items
  and creates a real order containing the item the customer just removed. This is silent data
  corruption on a money-affecting path, reachable with a single ordinary message
  ("remove the only item in my order").
- **Evidence:** Early return at `:8062`; `preview.items_json` assigned only at `:8126`;
  `db.session.commit()` only at `:8135`.
- **Fix:** Move the empty-order check after the persistence block, or persist and commit before
  returning. Additionally, when the preview becomes empty, mark the `PendingOrder` discarded
  (or delete it) so a later confirmation cannot resurrect it.
- **Status:** Production.

---

### D-03 — No runtime provider failover; docstring misdescribes the behaviour

- **Severity:** High
- **Location:** `backend/services/ai/openai_provider.py:21-22` (docstring), `:29-71` (selection)
- **Behaviour:** The class docstring states "Uses Groq when `GROQ_API_KEY` is available. Falls
  back to OpenRouter when it is not." The selection is made once in `__init__` from environment
  variables. If Groq is selected and then returns 429 or 5xx, `generate()` retries the same
  provider and raises. OpenRouter is never attempted.
- **Impact:** A Groq rate limit or outage fails every AI turn for all tenants with no
  degradation path, despite a working second provider being configured in the environment.
- **Evidence:** `if self.groq_api_key: ... elif self.openrouter_api_key: ... else: raise` at
  `:38-71`; single `self.client` assigned once; no second client is ever constructed.
- **Fix:** Construct both clients when both keys are present; on 429/5xx/timeout, fail over to the
  secondary provider with a per-request attempt budget and a circuit breaker. Correct the
  docstring either way.
- **Status:** Production.

---

### D-04 — Vision analysis is unavailable on OpenRouter

- **Severity:** High
- **Location:** `backend/services/ai/openai_provider.py:266-270`
- **Behaviour:** `analyze_image` raises `RuntimeError("Vision image analysis currently requires
  the Groq provider.")` unless `self.provider_name == "Groq"`. `app.py:5417` calls it
  unconditionally for every inbound WhatsApp image.
- **Impact:** In an OpenRouter-only deployment, every image message fails. The customer receives
  `"I couldn't read that photo just now. Could you send it again?"` (`app.py:5479-5481`) and the
  image feature is entirely non-functional. The class docstring (`:24-27`) advertises vision
  support without qualification.
- **Evidence:** `if self.provider_name != "Groq": raise RuntimeError(...)`; single unconditional
  call site `app.py:5417`.
- **Fix:** Map a vision-capable OpenRouter model (or add Groq as the vision-only provider), and
  make the capability explicit in the `AIProvider` interface (e.g. a `supports_vision` property)
  so callers can degrade deliberately rather than by exception.
- **Status:** Production for OpenRouter-only configurations.

---

### D-05 — Provider and HTTP client constructed per LLM call

- **Severity:** High
- **Location:** `backend/services/ai/provider.py:37`, `backend/services/ai/order_extractor.py:671`,
  `backend/services/ai/order_modifier.py:137`, `backend/app.py:5415`
- **Behaviour:** `get_provider()` returns `OpenAIProvider()` with no caching. Each construction
  calls `os.getenv`, re-runs module-level `load_dotenv()` semantics via import, and builds a new
  `OpenAI` client with a fresh `httpx` connection pool and TLS context. `order_extractor` and
  `order_modifier` bypass even the factory and instantiate `OpenAIProvider()` inline on every
  call — these are the two hottest LLM paths in the system.
- **Impact:** No connection or TLS reuse, so every LLM call pays a full handshake. Clients are
  never explicitly closed, so sockets and file descriptors churn. Under load this causes
  measurable latency overhead and resource exhaustion risk.
- **Evidence:** `return OpenAIProvider()` with no memoisation at `provider.py:37`; inline
  `ai = OpenAIProvider()` at `order_extractor.py:671`; `provider = OpenAIProvider()` at
  `order_modifier.py:137`. Contrast with the caching closure at `agent.py:8272-8279`, which shows
  the intended pattern.
- **Fix:** Memoise the provider (module-level singleton in `provider.py`, or an
  `lru_cache`-backed factory) and route `order_extractor` and `order_modifier` through it.
- **Status:** Production.

---

### D-06 — Unbounded order quantity

- **Severity:** High
- **Location:** `backend/services/ai/order_extractor.py` (quantity normalisation);
  `backend/services/ai/agent.py:7012-7015`, `:7615-7624`, `:7979-7988`
- **Behaviour:** Quantities are clamped only from below (`max(1, int(...))`). No upper bound
  exists at extraction, at preview mutation, or at confirmation. `update_pending_order_quantity`
  accepts any digit run from a regex (`:6964-6970`) and writes it directly
  (`target["quantity"] = quantity` at `:7194`).
- **Impact:** A customer message such as `make it 999999` persists `quantity: 999999` into
  `PendingOrder.items_json`. Confirmation then creates a real order for that quantity, and
  `recalculate`/totals produce a six- or seven-figure order. Availability checks either fail
  confusingly or, with no recipe configured, succeed.
- **Evidence:** `max(1, int(quantity_text))` at `:7012-7015`; unconditional assignment at
  `:7194`; same pattern at `:7615-7624` and `:7979-7988`; no `MAX_QUANTITY` constant anywhere.
- **Fix:** Define a `MAX_QUANTITY_PER_ITEM` (e.g. 50) and a `MAX_LINE_TOTAL`, clamp or reject
  above it in `order_extractor`, in all three pending-preview mutation paths, and again in
  `confirm_pending_order` as defence in depth. Reject with a customer-facing message.
- **Status:** Production.

---

### D-07 — Reservation accounting leaks and does not track quantity changes

- **Severity:** High
- **Location:** `backend/services/ai/agent_tools.py:1630` (`cancel_active_order`),
  `backend/services/ai/order_executor.py` (cancellation branch and quantity-increase branch),
  `backend/app.py:3167` (the only release path)
- **Behaviour:** Inventory reservations are created at confirmation but are not released on
  agent-driven cancellation, and are not adjusted when a modification increases quantity. The
  only release in the codebase is the dashboard status-change handler at `app.py:3167`, which
  the agent's cancellation path does not go through.
- **Impact:** Reserved stock ratchets upward and never returns. Over time, items become
  permanently unavailable to customers even though the physical stock is free, and the
  availability check will reject valid orders.
- **Evidence:** `cancel_active_order` (`agent_tools.py:1630`) contains no reservation-release
  call; `app.py:3167` is a separate dashboard route.
- **Fix:** Centralise reservation lifecycle in one function pair (`reserve_for_order` /
  `release_for_order`) and invoke the release from every cancellation and rejection path,
  including the agent tools and the LLM-driven executor. Add a reconciliation job that resets
  reservations for orders in terminal states.
- **Status:** Production.

---

### D-08 — Lost-update / oversell risk from silently unlocked inventory checks

- **Severity:** High
- **Location:** `backend/services/inventory.py` (availability check, `with_for_update()` usage)
- **Behaviour:** The availability check attempts `with_for_update()` and falls back to unlocked
  reads when row locking is unavailable, without raising or logging. SQLite — the default
  `DATABASE_URL` at `app.py:558-560` — does not implement `SELECT ... FOR UPDATE`, so on the
  default configuration the check provides no isolation at all.
- **Impact:** Two concurrent confirmations (the executor runs 2 workers) can both read
  "available", both pass, and both create orders, overselling the item. The `pool_size: 5` /
  `max_overflow: 2` PostgreSQL settings do not help, because the problem is read-write
  interleaving, not pool capacity.
- **Evidence:** `with_for_update()` guarded by a capability check that degrades to a plain query;
  `app.py:558-560` default `sqlite:///business.db`; `app.py:92-94` `max_workers=2`.
- **Fix:** Use an atomic conditional update (`UPDATE ... SET reserved = reserved + :q WHERE id =
  :id AND reserved + :q <= available`) and check the affected row count, or take an explicit
  advisory lock keyed on the menu item. On SQLite, use `BEGIN IMMEDIATE` for write transactions.
  Never silently degrade a locking read.
- **Status:** Production.

---

### D-09 — Severe N+1 query storm in menu stock evaluation

- **Severity:** High
- **Location:** `backend/services/inventory.py` (per-ingredient recipe, ingredient load, and
  reservation aggregation, called per menu item)
- **Behaviour:** Evaluating menu-level stock issues, for each menu item, a recipe query, then a
  lazy load per ingredient, then a reservation aggregate per ingredient.
- **Impact:** A 40-item menu with 8 ingredients each yields hundreds of sequential round trips
  inside a single order confirmation, on a connection pool of 5. Confirmation latency becomes
  dominated by query count, and the pool is held for the duration.
- **Evidence:** The aggregation pattern is per item and per ingredient with no eager
  `selectinload` and no batched reservation fetch.
- **Fix:** Eagerly load all recipes and ingredients for the business in one query, and fetch
  total reservations for all required ingredient ids in a single `GROUP BY` aggregate. Cache the
  composed menu stock for the duration of a request.
- **Status:** Production.

---

### D-10 — Duplicate, divergent language detectors

- **Severity:** High
- **Location:** `backend/app.py:178-~720` and `backend/services/ai/agent.py:84-471`
- **Behaviour:** Two full implementations of `detect_customer_language` exist. Both execute on
  every WhatsApp text message: the app copy at `app.py:1543` persists the result to
  `Customer.language` and passes it into `run_agent`, which re-detects at `agent.py:8213` and sets
  the `CUSTOMER_LANGUAGE` ContextVar.
- **Impact:** The two implementations share no code and have different word tables, so they can
  disagree for the same message. When they do, the persisted customer language and the language
  used to render the response differ, producing responses in the wrong language and corrupting
  stored language state. The duplicated work also costs CPU on every message.
- **Evidence:** Two independent `def detect_customer_language` definitions; two distinct call
  sites on the same code path (`app.py:1543` then `agent.py:8213`).
- **Fix:** Keep one implementation in a shared module, have `run_agent` be the single detection
  point, and have the app read the resolved language from the agent result rather than detecting
  independently.
- **Status:** Production.

---

### D-11 — Root `requirements.txt` is incomplete and diverges from `backend/requirements.txt`

- **Severity:** High
- **Location:** `/requirements.txt` versus `/backend/requirements.txt`
- **Behaviour:** The root file pins only 7 packages (`blinker`, `click`, `Flask`,
  `itsdangerous`, `Jinja2`, `MarkupSafe`, `Werkzeug`). The application imports
  `flask_sqlalchemy`, `dotenv`, `openai`, `requests`, `langdetect`, and `psycopg`, none of which
  are in the root file. `langdetect` in particular is imported at module scope at `app.py:11` and
  `app.py:153`, so a root-level install produces an application that raises
  `ModuleNotFoundError` on startup. There is no `Procfile`, `render.yaml`, or other manifest
  disambiguating which file a deployment should use.
- **Impact:** Any platform that auto-detects the repository root (Render, Railway, Fly, a plain
  `pip install -r requirements.txt`) builds an image that cannot start. The two files will also
  drift further over time.
- **Evidence:** Root file contents versus `backend/requirements.txt`, which correctly pins
  `Flask-SQLAlchemy`, `python-dotenv`, `openai`, `langdetect`, `requests`, `groq`,
  `psycopg[binary]`, and `gunicorn`.
- **Fix:** Delete the root `requirements.txt` and keep a single canonical dependency manifest at
  the path the deployment actually uses, or replace the root file with a `-r backend/requirements.txt`
  include. Add an explicit `Procfile`/`render.yaml` so the build path is unambiguous.
- **Status:** Deployment-blocking for root-based installs.

---

### D-12 — Unescaped `ilike` wildcards in menu resolution

- **Severity:** High
- **Location:** `backend/services/ai/order_executor.py` and `backend/services/ai/agent_tools.py`
  (menu item lookup filters)
- **Behaviour:** Customer text and LLM-produced item names are interpolated into SQL `ilike`
  patterns without escaping SQL `LIKE` metacharacters.
- **Impact:** `%` matches any sequence and `_` matches any single character, so a message or a
  model output containing these characters resolves to unintended menu rows. In the
  modification path this can target the wrong item for a real order mutation.
- **Evidence:** Unescaped pattern interpolation in the item-lookup filters of both modules.
- **Fix:** Escape `%`, `_`, and the escape character in the pattern and add `escape="\\"` to the
  `ilike()` call, or use a normalised exact-match column plus a trigram search.
- **Status:** Production.

---

### D-13 — `search_menu` re-executed once per menu item per history entry

- **Severity:** High
- **Location:** `backend/services/ai/agent.py:5438-5781`; the call is at `:5559-5564` inside
  `for menu_item in menu_items:` (`:5532`) inside `for entry in recent_history:` (`:5503`)
- **Behaviour:** `search_menu(business_id, customer_text, limit=3, menu_items=menu_items)` does
  not reference `menu_item`. It is reached for every menu item whose exact normalised name is
  absent from the conversation, because the exact-match case `continue`s at `:5554`. The result
  is then used only to test whether `menu_item.id` is among the matches (`:5566-5569`).
- **Impact:** With a 40-item menu and a 10-message history, up to 400 identical full-menu
  similarity searches run for a single incoming message. This is the most severe performance
  defect in the system and makes contextual menu queries scale with menu size squared.
- **Evidence:** Loop nesting at `:5503` and `:5532`; invariant call at `:5559-5564`; per-item
  membership test at `:5566-5569`.
- **Fix:** Hoist the `search_menu` call out of the menu-item loop — it depends only on
  `customer_text` and `menu_items`, so compute the match-id set once per history entry, then
  iterate menu items against that set.
- **Status:** Production.

---

### D-14 — Payment network I/O inside an open database transaction

- **Severity:** High
- **Location:** `backend/app.py:7216-7566` (`create_paydunya_invoice`), `:7763-7910`
  (`confirm_paydunya_payment`, `process_paydunya_payment`)
- **Behaviour:** Outbound HTTP to Paydunya is performed while a SQLAlchemy session transaction is
  open, holding a pooled connection for the full duration of the network round trip.
- **Impact:** With `pool_size=5, max_overflow=2, pool_timeout=5` (`app.py:599-604`), concurrent
  payment traffic can exhaust the pool and cause `pool_timeout` errors that also affect unrelated
  AI message handling on the shared executor.
- **Evidence:** Transaction-scoped session usage interleaved with the invoice and confirmation
  HTTP calls in the Paydunya flows.
- **Fix:** Perform the external call outside any open transaction: commit or roll back the
  session first, make the HTTP request, then open a new transaction to record the result. Add an
  idempotency record keyed on the order before charging.
- **Status:** Production.

---

### D-15 — Dead translation path `_translate_order_text_cached`

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:2503-2562`
- **Behaviour:** The function is defined and never called. A backend-wide search for the symbol
  returns exactly one occurrence: its own definition.
- **Impact:** Dead code in a 10,148-line module that a maintainer may reasonably assume is
  active. It also suggests a translation strategy was abandoned mid-refactor, leaving
  `translate_order_preview_for_customer` (`:2565`) as the only path.
- **Evidence:** Single occurrence of `_translate_order_text_cached` in the entire codebase.
- **Fix:** Delete it, or wire it in deliberately and test it.
- **Status:** Production (maintenance).

---

### D-16 — `provider=None` disables the LLM translation fallback

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:3839`, `:7312`, `:8178`, `:9269`, `:9565`
- **Behaviour:** `translate_menu_for_customer(lines, language, provider=None)` (`:3768`) is
  designed to fall back to an LLM translation when deterministic translation is insufficient.
  Callers pass `provider=None` literally, so the LLM branch can never run and the deterministic
  word tables are the only translation mechanism.
- **Impact:** Any menu text the hardcoded tables do not cover is returned untranslated, in the
  wrong language, to the customer.
- **Evidence:** Literal `provider=None` at all five call sites; default at `:3768`.
- **Fix:** Thread the cached provider instance from `run_agent` into these calls, and make the
  deterministic path a fast path with a logged, exception-guarded LLM fallback.
- **Status:** Production.

---

### D-17 — `build_menu_response` receives the uninitialised provider variable

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:9851-9861`
- **Behaviour:** The `menu_search` branch calls
  `build_menu_response(result, language=language, customer_message=message, provider=provider)`
  where `provider` is the outer local initialised to `None` at `agent.py:8270` and populated only
  as a side effect of the caching closure `get_provider()` (`:8272-8279`) being called. The
  `get_provider()` calls at `:9708` and `:9723` sit inside a preceding branch (ending at `:9732`),
  so on a turn that reaches `menu_search` directly, `provider` is still `None` and the LLM
  translation fallback is skipped.
- **Impact:** Same user-visible effect as D-16 — untranslated or partially translated menu
  responses — but caused by passing a variable instead of calling the accessor.
- **Evidence:** `provider = None` at `:8270`; `nonlocal provider` assignment only inside the
  closure at `:8275-8278`; `provider=provider` at `:9860`; the populating calls are in a
  different branch.
- **Fix:** Pass `provider=get_provider()` instead of `provider=provider` at `:9860`.
- **Status:** Production.

---

### D-18 — Substring language markers cause systematic misclassification

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:84-471`, `backend/app.py:178-~720`
- **Behaviour:** Both detectors are phrase tables matched with substring containment. Short
  English markers such as `re`, `go`, `mate`, `type`, and `check` occur inside ordinary French
  and Spanish words. There is no English detector; English is largely the fallback for
  unrecognised text.
- **Impact:** French and Spanish customers are routinely classified as English. Because
  `app.py:1553-1555` persists the detected language to `Customer.language`, one misdetected
  message flips the stored language, biasing all subsequent turns toward English responses.
- **Evidence:** Substring marker lists in both implementations; no English-detection branch;
  unconditional persistence at `app.py:1553-1555`.
- **Fix:** Match on word boundaries rather than substrings, add a real English detector, and
  only persist a language change after a confidence threshold or two consecutive agreeing
  messages.
- **Status:** Production.

---

### D-19 — Hardcoded single-tenant content in shared code paths

- **Severity:** Medium
- **Location:** `agent.py:1593-1790` (`build_complementary_suggestion`),
  `agent.py:2565-2927` (`translate_order_preview_for_customer`),
  `agent.py:3702-3765` (`_translate_menu_text_cached`), `agent.py:7555-7560` (alias table)
- **Behaviour:** Category names, item names, and translation word tables for one specific
  restaurant are embedded in Python. The alias table at `:7555-7560` maps
  `margarita`/`margherita` to `"Classic Margherita Pizza"` regardless of the tenant's menu.
- **Impact:** For any other tenant the agent suggests items that do not exist, rewrites customer
  requests to an unrelated dish name, and returns mixed-language or wrong output. This is a
  correctness failure for every tenant except the one the tables were written for, and it is not
  detectable from the code that the tables are tenant-specific.
- **Evidence:** Literal item and category strings in the four locations above; the alias rewrite
  at `:7564-7576` applies unconditionally to any business.
- **Fix:** Move category names, translation glossaries, and aliases to per-tenant database or
  configuration records, and resolve them at runtime. Guard the alias rewrite so it only applies
  when the canonical name exists in the tenant's menu.
- **Status:** Production.

---

### D-20 — Contextual reference resolution can bind to an unrelated order item

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:4934-4958` (`reference_phrases`, including bare
  `"that"` and `"this"`), consumed by `resolve_contextual_modify_reference`
- **Behaviour:** The phrase list includes bare pronouns. A modification message containing "this"
  or "that" in an unrelated sense can be resolved against the most recently added order item.
- **Impact:** The agent modifies the wrong line of a real order in response to an ambiguous
  message.
- **Evidence:** Bare `"this"` / `"that"` entries in `reference_phrases`; positional fallback to
  the most recent item.
- **Fix:** Require an explicit ordinal or item reference ("the first one", "the pizza") for
  positional binding, and disambiguate by asking the customer when the reference is ambiguous
  rather than guessing.
- **Status:** Production.

---

### D-21 — LLM output drives real-order mutation

- **Severity:** Medium
- **Location:** `backend/services/ai/order_modifier.py:56-145` → `backend/services/ai/order_executor.py:64+`
- **Behaviour:** `interpret_order_request` sends the customer's free text to the LLM and trusts the
  parsed operation, target item, and quantity; `execute_order_action` applies them to live orders.
  Item matching is substring-based (`order_executor.py:31-36`).
- **Impact:** A misparse or an injected instruction in conversation history can modify or cancel
  the wrong item on a real order. There is no schema validation, no allowlist of operations, and
  no confirmation step on this path.
- **Evidence:** Direct parse-then-execute flow across the two modules with no validation layer
  between them.
- **Fix:** Validate model output against a strict schema and an allowlist of operations, require
  the target item to resolve to exactly one menu row, and require explicit customer confirmation
  before applying a mutation to a paid or in-progress order.
- **Status:** Production.

---

### D-22 — Over-broad set-quantity markers hijack add/remove requests

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:7445-7455`, matched at `:7467-7470`
- **Behaviour:** `set_quantity_markers` contains the bare prefixes `"change "` and `"make "`,
  tested with `text.startswith`. Within the `modify_order` branch, a message starting with
  "change" or "make" is routed to the set-quantity handler, bypassing the add/remove logic.
- **Impact:** Legitimate requests are handled by the wrong code path, producing incorrect order
  edits or an "I couldn't identify the item and quantity" response.
- **Evidence:** Marker tuple contents; `startswith` matching; branch precedence at `:7537`,
  `:7714`, `:7917`.
- **Fix:** Match on specific multi-word patterns ("change ... to N", "make it N") rather than
  bare verbs, and check add/remove markers with higher precedence.
- **Status:** Production.

---

### D-23 — Classifier accepts a category its prompt never offers

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py:6553-6562` (prompt list), `:6816-6826` (validator)
- **Behaviour:** The validator accepts `feedback`, but the prompt's allowed-category list does not
  include it, so the model is never instructed to emit it. Only `classify_message_fast` can
  produce `feedback`, making the `feedback` branch at `agent.py:8658` unreachable from the LLM
  path.
- **Impact:** A feedback message that `classify_message_fast` fails to recognise is never
  classified as feedback and falls through to the general chat path, losing feedback handling.
- **Evidence:** Prompt list omits `feedback`; validator includes it.
- **Fix:** Add `feedback` to the prompt's allowed list, or remove it from the validator and the
  branch, so the contract is consistent.
- **Status:** Production.

---

### D-24 — Dead code shipped in the import path, including a 3,184-line backup module

- **Severity:** Medium
- **Location:** `backend/services/ai/agent_backup_before_speed_fix.py` (3,184 lines);
  `agent.py:930-1032` (`execute_tool`, no callers); `agent.py:3072` and `:3188` (duplicate
  `info_type == "general"` branches); `agent.py:3487-3493` (unreachable duplicated `return`)
- **Behaviour:** The backup module is present in the deployed package and contains five
  `provider.generate(...)` call sites, three of which sit in functions whose names match live
  code. `execute_tool` is a complete tool dispatcher with no callers. `info_type == "general"` is
  handled twice in the same chain, making the first branch unreachable.
- **Impact:** Roughly 3,200 lines of unmaintained, near-duplicate logic shipped in production. A
  maintainer changing a function in the backup module gets no effect; a maintainer changing the
  live module may not notice the divergent copy. Static analysis and any code-search workflow is
  degraded.
- **Evidence:** `agent_backup_before_speed_fix.py` has zero importers (a backend-wide search for
  the module name returns no references); `execute_tool` has no call sites; the duplicated
  branches and unreachable return are visible at the cited lines.
- **Fix:** Delete the backup module and the unreachable branches from version control, and rely on
  version control history instead of in-tree backups.
- **Status:** Production.

---

### D-25 — Live-network test in the suite and a test file with no assertions

- **Severity:** Medium
- **Location:** `backend/test_openrouter.py:11`; `backend/test_classifier.py` (whole file)
- **Behaviour:** `test_openrouter_connection` performs a real API call to OpenRouter using a real
  key. `test_classifier.py` is a `print` script over 22 phrases with no `assert` statements and no
  test functions, so pytest collects nothing from it.
- **Impact:** The suite is non-deterministic, incurs cost, fails without credentials or network,
  and cannot run in CI. `test_classifier.py` gives a false impression of classifier coverage while
  detecting no regressions. Its contents overlap the intent assertions in
  `test_agent_regression.py`.
- **Evidence:** Direct client call in `test_openrouter.py:11`; absence of `def test_` and `assert`
  in `test_classifier.py`.
- **Fix:** Mock the provider in tests and assert on request shape and response handling. Convert
  `test_classifier.py` into a real parametrized test over the phrase list, and keep the live
  connectivity check behind an explicit opt-in marker.
- **Status:** Production (CI).

---

### D-26 — No prompt-injection delimiting of untrusted content

- **Severity:** Medium
- **Location:** `backend/services/ai/agent.py` (`build_agent_prompt` and the menu/history
  interpolation), `backend/services/ai/prompt_builder.py:15-319`
- **Behaviour:** Customer messages, conversation history, menu content, and the phone number are
  interpolated into prompt f-strings without structural delimiters, escaping, or an explicit
  statement that the content is untrusted data.
- **Impact:** A customer can embed instructions in a message or in prior history to steer
  free-form responses. Impact is bounded because prices, menu truth, and confirmation are
  computed deterministically from the database, but response manipulation and order-target
  influence (via D-20 and D-21) remain reachable.
- **Evidence:** Direct f-string interpolation of customer-controlled values into the system
  prompt.
- **Fix:** Wrap untrusted content in explicit delimiters, state that it is data rather than
  instructions, place it in a user-role message rather than the system prompt, and strip
  instruction-like content from imported history.
- **Status:** Production.

---

### D-27 — Stored customer language flipped by a single low-confidence detection

- **Severity:** Medium
- **Location:** `backend/app.py:1553-1555`
- **Behaviour:** `if detected_language != customer.language: customer.language = detected_language`
  persists the result of the substring detector unconditionally, with no confidence threshold and
  no requirement for agreement across messages.
- **Impact:** One message containing an English marker substring inside a French or Spanish word
  permanently changes the stored language and biases the customer's subsequent interactions.
- **Evidence:** Unconditional assignment with no threshold.
- **Fix:** Require a minimum confidence or two consecutive agreeing detections before persisting,
  and never let a single-turn detection downgrade a previously confirmed language.
- **Status:** Production.

---

### D-28 — Duplicate recommendation database work

- **Severity:** Medium
- **Location:** `backend/services/ai/menu_intelligence.py:792-806` and `:976-993`
- **Behaviour:** `recommend_menu` performs equivalent item queries in two separate regions of the
  function.
- **Impact:** Unnecessary database load on a path that runs for every recommendation request.
- **Evidence:** Two equivalent query blocks within the same function.
- **Fix:** Compute the candidate set once and reuse it for both the ranking and the
  availability-filter stages.
- **Status:** Production.

---

### D-29 — No image size cap before base64 inlining

- **Severity:** Medium
- **Location:** `backend/app.py:1137-1246` (`download_whatsapp_image`), `:5384-5388` (inlining)
- **Behaviour:** The download sets connect and read timeouts but enforces no `Content-Length` or
  byte ceiling. The full image is buffered and base64-encoded, expanding it by roughly a third,
  before being sent to the provider.
- **Impact:** Memory pressure and oversized provider requests. A single large image can stall the
  2-worker executor and be rejected upstream, producing a user-visible failure.
- **Evidence:** Timeout parameters present; no size check; unconditional full-buffer base64.
- **Fix:** Check `Content-Length` against a configured maximum before downloading, stream with a
  running byte cap, and downscale or reject images above the limit.
- **Status:** Production.

---

### D-30 — Per-request performance logging at WARNING level

- **Severity:** Low
- **Location:** `backend/app.py:1509`, `:1548`, `:1577`, `:1602`, `:1638`, `:1643`;
  `backend/services/ai/openai_provider.py:220`, `:318`, `:368`
- **Behaviour:** Sub-stage and total timings are emitted with `app.logger.warning` /
  `logger.warning` on every message and every provider call.
- **Impact:** Log volume scales with traffic at WARNING severity, which drowns genuine warnings
  and adds I/O latency to the hot path.
- **Evidence:** `[PERF RCA]` and `[PERF]` messages logged via `warning`.
- **Fix:** Move to `INFO`/`DEBUG` behind an environment flag, and aggregate timings into
  structured metrics rather than per-request log lines.
- **Status:** Production.

---

### D-31 — Dead `langdetect` dependency imported twice, with a global side effect

- **Severity:** Low
- **Location:** `backend/app.py:11`, `backend/app.py:153`, `backend/app.py:155`
- **Behaviour:** `from langdetect import detect, DetectorFactory` appears twice at module scope,
  and `DetectorFactory.seed = 0` mutates global state at import time. The imported `detect`
  function is never called anywhere in `app.py`.
- **Impact:** An unnecessary hard dependency that must be present for the app to import (and is
  the concrete blocker in D-11), plus a global mutation of a third-party library's behaviour for
  any other consumer in the process. The double import suggests a merge artefact.
- **Evidence:** Two identical module-level imports; `DetectorFactory.seed = 0` at `:155`; no call
  to `detect(`.
- **Fix:** Delete both imports and the seed assignment. If real language detection is wanted,
  add a proper detector behind the single shared implementation from D-10.
- **Status:** Production.

---

## 14. Architectural concerns

These are structural issues, not point defects.

**A1 — Monolithic agent module.** `backend/services/ai/agent.py` is 10,148 lines and owns language
detection, intent classification, translation, order preview creation and mutation, confirmation,
cancellation, contextual reference resolution, recommendations, and response rendering. Backend
total is 33,251 lines across 62 files, with 19,569 of those in `services/ai/` alone. No module in
`agent.py` exceeds 900 lines, but the file as a whole has no internal structure that a reviewer
can navigate. Safe refactoring is blocked by the volume of cross-function state
(`CUSTOMER_LANGUAGE`, `provider`, and repeated local DB queries).

**A2 — No tool abstraction or tool-calling loop.** The nine tools are plain functions called from
`if/elif` branches. There is no schema, no dispatcher, no model-directed selection, and no
iteration budget. `agent.py:930` contains a dispatcher that is never wired up. The system is
therefore an intent router, not a tool-using agent, and adding a capability means editing the
giant dispatcher rather than declaring a tool.

**A3 — LLM relegated to a fallback behind a keyword engine, at high token cost.** A ~250-line,
roughly 4,000-token static classifier prompt runs on every turn where `classify_message_fast`
returns `None`, resent in full each time with no caching and no system/user split to enable
prefix caching. This inverts the usual cost model: the deterministic path is cheap and fast, and
the fallback is expensive and slow, which is correct in principle but is implemented without any
prompt-caching strategy.

**A4 — Nominal provider abstraction.** A 2-method base class, one implementation, no caching, no
failover, no timeout configuration, no cost or token accounting, and no circuit breaker. Vision is
called through the base type but not declared on it (D-04). Speech providers bypass the
abstraction entirely.

**A5 — Two parallel agent stacks coexist.** The modern `run_agent` path and the legacy
`AIService` / `services/chatbot.py` path each construct their own provider and their own prompt.
The legacy path is not used by the WhatsApp webhook but remains importable, and `app.py`
`ai_playground` (`app.py:4111`) still surfaces it.

**A6 — Inconsistent provider construction.** Four distinct patterns are in use: a caching local
closure (`agent.py:8272`), an uncached module factory (`provider.py:37`), and two inline
instantiations (`order_extractor.py:671`, `order_modifier.py:137`). The correct pattern already
exists in the codebase but was not adopted.

**A7 — Conversation state has no single transactional owner.** State is spread across
`Conversation` rows, `Customer.preferences`, `PendingOrder.items_json`, and the
`CUSTOMER_LANGUAGE` ContextVar, with commits inside individual helper functions rather than at a
request boundary. D-02 is a direct consequence: a helper returns before its own write.

**A8 — Deterministic business content is hardcoded in Python.** Menu highlights, category names,
translation glossaries, alias tables, and currency formatting are literals in code rather than
tenant data. This makes the system single-tenant in practice while presenting a multi-tenant data
model (D-19).

**A9 — No observability beyond ad-hoc warning logs.** There are no request IDs, no token or cost
accounting, no structured metrics, no provider health state, and no tracing. The `[PERF RCA]`
timing lines (D-30) are the only instrumentation, and they are at the wrong log level.

---

## 15. Strengths

- **Deterministic-first routing.** Most intents are answered locally without an LLM call, which
  keeps cost, latency, and hallucination risk low for the common paths. This is the right
  architecture for a WhatsApp ordering bot.
- **Prices are always DB-grounded.** `order_extractor.py` re-reads menu rows before an order is
  created, so the model cannot set a price. Totals are computed in Python.
- **Two-phase order creation.** Preview → explicit confirmation → real order, with revalidation at
  confirmation, is a sound design and the main defence against the parser defects.
- **Fail-closed webhook signature verification.** `app.py:5997-6048` validates the header format,
  digest length, and hex encoding, uses the raw request body, and compares with
  `hmac.compare_digest`. Correct.
- **Durable webhook idempotency.** The claim/complete lifecycle with an in-process in-flight set
  and a database-backed record is well designed and is the best-tested part of the codebase
  (`test_whatsapp_idempotency.py`).
- **Non-blocking webhook.** The handler returns 200 immediately and hands work to a thread pool,
  so Meta is not held open.
- **Well-specified vision prompt.** `app.py:5390-5413` explicitly forbids guessing dish names,
  ingredients, taste, freshness, temperature, safety, prices, and customer sentiment — a
  well-considered prompt for a customer-facing image feature.
- **Image context is injected as data.** `run_agent` accepts a pre-computed `image_context`
  argument, so vision output enters the agent as structured context rather than being re-derived.
- **Careful voice engineering.** Explicit 60 s timeouts, `MAX_ATTEMPTS = 2`, a bounded STT prompt
  (`MAX_PROMPT_CHARS = 760`), a file-size floor check, transcript quality scoring, menu-context
  scoring, and candidate deduplication (`voice_transcriber.py:21, :56, :259, :319, :401, :454`).
- **PostgreSQL production hardening.** Pool sizing with `pool_pre_ping` and `pool_recycle`, plus
  `postgres://` to `postgresql+psycopg://` normalisation (`app.py:565-604`).
- **Defensive output handling.** Extensive `isinstance` validation of model and JSON output
  throughout the ordering and translation paths, which prevents several classes of crash.
- **Conversational prefix tolerance.** `agent.py:7357-7392` strips WhatsApp-style prefixes
  (`wesh`, `frère`, `bro`, `twan`, and others) before intent detection, which materially improves
  real-world intent recognition.
- **Session cookie hardening.** `SESSION_COOKIE_HTTPONLY = True` with configurable `SAMESITE`.

---

## 16. Prioritised remediation

### Immediate (before or during the next deploy)

1. **D-01** — Set `timeout` and `max_retries=0` on both LLM clients; add bounded,
   error-classified retries with a total deadline. This alone removes the worst failure mode.
2. **D-02** — Move the empty-order check in `agent.py:8062-8070` after the persistence block, and
   discard the `PendingOrder` when it becomes empty.
3. **D-06** — Enforce a maximum quantity and a maximum line total at extraction, in all three
   pending-preview mutation paths, and again at confirmation.
4. **D-11** — Remove the divergent root `requirements.txt` or replace it with an include, and add
   an explicit deployment manifest.

### High value, low risk

5. **D-05** — Memoise the provider in `provider.py` and route `order_extractor` and
   `order_modifier` through it.
6. **D-13** — Hoist the invariant `search_menu` call out of the menu-item loop.
7. **D-16 / D-17** — Thread the real provider into the translation call sites.
8. **D-24** — Delete `agent_backup_before_speed_fix.py` and the unreachable branches.
9. **D-31** — Remove the dead `langdetect` imports.
10. **D-25** — Mock the provider in tests; convert `test_classifier.py` into real assertions.

### Correctness and data integrity

11. **D-08 / D-07 / D-09** — Rework inventory: atomic conditional reservation, centralised
    release, and batched eager loading of recipes, ingredients, and reservations.
12. **D-12** — Escape `LIKE` metacharacters in menu lookups.
13. **D-21 / D-20** — Add a validation and allowlist layer between order-interpretation and
    execution; require confirmation before mutating in-progress orders.
14. **D-02 follow-up** — Add a reconciliation job for reservations on terminal-state orders.

### Structural

15. **D-10** — Collapse the two language detectors into one shared implementation.
16. **D-19** — Move hardcoded tenant content into per-tenant data.
17. **D-14** — Move payment HTTP calls outside open transactions; add charge idempotency.
18. **A2** — Introduce a real tool interface and dispatcher, wiring up the existing
    `execute_tool` skeleton, so capabilities are added as declarations rather than dispatcher
    edits.
19. **A9** — Introduce request IDs, token/cost accounting, and provider health metrics; move
    timing logs to `INFO`.

---

## 17. Verification

### Read-only confirmation

No source, test, configuration, database, or dependency file was created, modified, or deleted by
this audit. The only file written is this report, `OPENCODE_REPORT.md`.

Because the directory is **not a Git working tree** (`fatal: not a git repository`), a baseline
MD5 manifest of all 180 files was captured before the audit began and re-verified afterwards.
`business.db` and `.venv/` were excluded from the manifest because the audit is static and no
test run was performed. The `.pytest_cache/` and `__pycache__/` directories present in the tree
predate this audit and were not written to, since no Python was executed against the project
modules and no test run was attempted (see [§12](#12-tests)).

### Method

- Static reading of all 62 Python files under `backend/`, with targeted full reads of
  `agent.py`, `agent_tools.py`, `openai_provider.py`, `provider.py`, `order_extractor.py`,
  `order_modifier.py`, `order_executor.py`, `menu_intelligence.py`, `prompt_builder.py`,
  `inventory.py`, and the relevant regions of `app.py`.
- Backend-wide symbol and call-site searches to establish reachability (dead-code claims), to
  enumerate provider call sites, and to detect duplicate implementations.
- Every line reference in this report was verified against the file contents at the time of
  writing. One candidate finding from the initial pass — unsupported delivery/hours claims in the
  restaurant "about" response — was checked and **discarded** because the strings are not present
  in the codebase; that branch (`agent.py:3072-3186`) composes its response from the business
  name, business type, and real menu rows and makes no unsupported claims.

### Known limitations

- **No test execution**, so runtime behaviour is inferred from code rather than observed. This is
  stated explicitly wherever a finding depends on it.
- **No provider calls**, so latency, token cost, and cost-per-turn figures are not measured; the
  prompt-size and call-count observations in [§5](#5-prompt-construction) and
  [§11](#11-performance) are structural, not measured.
- **No database inspection**, so data-integrity findings (D-02, D-07) are derived from control
  flow rather than from observed database state.
- **Single-configuration review.** Findings that depend on environment (D-03, D-04, D-08, D-11)
  are stated for the configuration in which they occur.
