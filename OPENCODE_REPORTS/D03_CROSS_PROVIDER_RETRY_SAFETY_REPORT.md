# D-03 Cross-Provider Retry Safety Report

# Date

2026-09-27

# Repository / project path

`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI — Python / Flask backend, WhatsApp ordering agent for restaurants in Côte d'Ivoire.
Related reports preserved and untouched: `D03_IMPLEMENTATION_REPORT.md`,
`D03_VERIFICATION_REPORT.md`, `D01_IMPLEMENTATION_REPORT.md`, `D02_IMPLEMENTATION_REPORT.md`,
`CRITICAL_FINDINGS_VERIFICATION.md`, `WORKFLOW_RULES.md`.

# Scope

**Read-only investigation.** No production code, test, configuration, dependency, or database file
was created, modified, or deleted. Verified by hash after the analysis — see *Read-only proof*.

Question investigated: a primary provider may fully process a request while the client experiences a
read timeout, connection reset, or other transport failure before the response arrives. D-03 then
sends the same logical request to the secondary provider. Does that create any **correctness**,
**duplicate-side-effect**, or **cost** risk in the real Botify call paths?

Method: every live `generate()` call site was enumerated, its prompt purpose and downstream
consumers traced to the point of persistence or outbound send, and each classified. Nothing was
inferred from the fact that the call is "technically a completion call"; the returned value was
followed into the database and into WhatsApp.

# Executive verdict

**Cross-provider retry is SAFE for every caller *at the provider layer*.** The D-03 failover is
fully contained inside one `generate()` call: the application receives exactly one return value,
from exactly one provider, and consumes it exactly once. There is no path by which D-03 alone
executes a business mutation twice, sends a customer two messages, or charges twice.

**The real duplicate-side-effect risk is one layer out — turn-level retry — and D-03 increases its
exposure.** Two non-idempotent mutations in the order path (`existing.quantity += quantity`) are
driven by LLM output, and the application re-runs an entire inbound turn when a message is
redelivered (`app.py:6298`) or when a `processing` record goes stale for 10 minutes
(`app.py:6265`). D-03 makes a failing turn take longer to fail, which widens that window.

| Verdict | Callers | Meaning |
|---|---:|---|
| **SAFE TO RETRY** | 7 | Retrying at any level changes nothing externally visible. No cost concern worth acting on. |
| **COST ONLY** | 2 | Retrying burns extra provider tokens. No application state change. |
| **COST ONLY — routing-sensitive** | 1 | Burns extra tokens, and its output steers which business path runs, so cross-provider drift can change *which* action is taken. Not duplicating. |
| **BUSINESS SIDE EFFECT RISK** | 4 | The returned value causes a DB write or an outbound customer message, and at least one consuming mutation is additive. Duplication requires a turn-level re-execution, which exists. |
| **UNCERTAIN** | 0 | — |
| **Total live callers** | **14** | |

# Part 1 — The controlling fact: what D-03 failover actually does

Before classifying callers, the mechanism itself was pinned down, because the answer determines
whether any caller can be duplicated by D-03.

`backend/services/ai/openai_provider.py:819-1019` — `_text_request_with_failover()`:

```
primary candidate
  └─ _create_with_bounded_retries(...)      # D-01 loop, unchanged
       ├─ success  ────────────────────────► return ONE string
       ├─ permanent  ─────────────────────► raise, no failover
       └─ transient ──────────────────────► next candidate with remaining budget
```

Three properties, each verified by reading the implementation and by the 38 tests in
`backend/test_provider_failover.py`:

1. **One call in, one string out.** The driver returns a single `str` from the first candidate that
   succeeds. It never returns a list, never merges, and never re-enters a caller loop.
2. **No provider-side side effects are possible.** The request is a plain `chat.completions` call
   (`openai_provider.py:644`). The module passes **no** `tools`, `functions`, `tool_choice`, or
   `response_format` — verified by grep, zero matches. The model cannot call a tool, cannot reach
   the database, and cannot cause an outbound message. Whatever the primary produced is text that
   is discarded.
3. **No application-level retry wraps the failover.** No caller catches a failure and calls
   `generate()` again. Verified: grep for retry loops across `agent.py`, `ai_service.py`,
   `customer_memory.py`, `app.py` finds none. The only retry-shaped comment in the codebase is
   `app.py:5334`, and that is about the *inbound message* lifecycle, not the provider.

**Consequence:** repeating a request *across providers* can never apply a result twice, because
there is only ever one applied result. The discarded primary response cannot leak into application
state — it is a local variable that goes out of scope when the exception unwinds.

So the risk that remains splits cleanly into two, and they must not be conflated:

| Level | What repeats | Caused by D-03? |
|---|---|---|
| **L1 — provider level** | The HTTP request, inside one `generate()` call | Yes. This is D-03. **Cost only.** |
| **L2 — turn level** | The entire inbound turn: classify → extract → mutate DB → render reply | No, pre-existing. But **D-03 lengthens it**, widening L2 exposure. |

This report classifies every caller on both axes.

# Part 2 — Caller inventory

Enumeration method: `grep -rn "\.generate("` across `backend/`, then an AST pass to resolve each call
line to its enclosing function, then a trace of the returned value to its persistence or send.

- 14 live call sites (table below).
- 5 call sites in `backend/services/ai/agent_backup_before_speed_fix.py`
  (`:1221, :1326, :1843, :1969, :2725`) are **dead code**: grep for `agent_backup` across the whole
  repository returns no importer. Classified separately in *Excluded code*.
- Indirect invocation was ruled out: no `getattr(..., "generate")`, no stored callable, no
  `__getattr__` shim. `AIService` and the agent always hold a concrete `OpenAIProvider`.

Reachability of the three `run_agent` callers matters and was checked:

| `run_agent` caller | Live? |
|---|---|
| `app.py:1593` inside `run_customer_agent` | **Yes** — the production WhatsApp path, reached from `process_whatsapp_message_async` (`app.py:5943`) and from `demo_chat` (`app.py:1993`) |
| `app.py:4224` inside `ai_playground` | Dev/UI route only |
| `app.py:5225` inside `agent_chat` | **Broken** — passes `customer=customer`, but `run_agent` (`agent.py:8219-8226`) has no such parameter and no `**kwargs`, so it raises `TypeError` into the `except Exception` at `app.py:5239` and never reaches any `generate()`. Pre-existing bug, unrelated to D-03, noted for accuracy. |

# Part 3 — Per-caller classification

Legend for *Repeat safe*: whether re-executing this call — at L1 or L2 — can change externally
visible application state.

---

## 3.1 SAFE TO RETRY (7)

### 1. `backend/services/ai/agent.py:2370` — image-only natural reply

- **Enclosing:** `generate_image_only_response` (`agent.py:2300`)
- **Purpose:** write a short, natural customer reply to a photo the customer sent, using a
  vision-derived text description as context. The prompt explicitly forbids describing the image
  (`:2339-2341`).
- **Persisted?** No. Returns a `str`; the caller returns it as the turn's reply.
- **Mutates DB?** No.
- **Idempotency key / request identity?** None.
- **Can a cross-provider retry change behavior?** Only the wording. The prompt is the same; the
  reply is a courtesy message.
- **Can the call itself trigger side effects?** No. Text-only completion, no tools.
- **Failure handling:** `except Exception` at `:2381` returns a fixed bilingual string, so a total
  failure degrades rather than propagating.
- **Classification: SAFE TO RETRY.** No persistence, no send inside this function, no state.

### 2. `backend/services/ai/agent.py:2457` — conversational natural response

- **Enclosing:** `generate_natural_response` (`agent.py:2395`)
- **Purpose:** the main conversational reply when no deterministic response applies. Prompt built by
  `build_agent_prompt`, optionally augmented with image context (`:2425-2435`).
- **Persisted?** Not here. Returns `{"type": "response", "message": ...}`; the outer webhook path
  persists it once, at `app.py:1625-1637`, after `run_agent` returns.
- **Mutates DB?** No.
- **Idempotency key?** None at this layer.
- **Can a cross-provider retry change behavior?** Wording only.
- **Side effects from the call?** None — the prompt has no tool access and cannot create an order.
- **Classification: SAFE TO RETRY.** Returns text; a single outer persistence.

### 3. `backend/services/ai/agent.py:3651` — tool-result rendering (incl. payment link)

- **Enclosing:** `build_tool_response` (`agent.py:2805`)
- **Purpose:** turn an already-executed tool result into customer-facing text. This is the call
  that renders a PayDunya `checkout_url` (`:3401`, `:3449-3452`, `:3477-3480`).
- **Persisted?** No. Returns a `str` for the reply.
- **Mutates DB?** No.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** No payment behavior. The checkout URL is produced
  by the tool (`agent_tools.py:confirm_pending_order`, `agent.py:1063`), **before** this LLM call.
  Verified: `confirm_pending_order` (`agent_tools.py:1063-1509`) contains **no** `generate(`,
  `OpenAIProvider`, or `get_provider` reference. The LLM only *renders* an already-created URL, and
  the prompt orders it to include that exact URL unchanged (`:3638-3640`).
- **Side effects from the call?** It cannot create, cancel, or re-issue a payment. At most it could
  paraphrase a URL, which the prompt forbids.
- **Classification: SAFE TO RETRY.** This is the call nearest to money, and it is still pure — the
  payment boundary is a tool, not the model.

### 4. `backend/services/ai/agent.py:3817` — menu translation

- **Enclosing:** `translate_menu_for_customer` (`agent.py:3768`)
- **Purpose:** translate menu text into a non-English language. French is handled deterministically
  by `_translate_menu_text_cached` (`:3701-3765`), so this LLM path only runs for other languages
  and only when a `provider` was supplied.
- **Persisted?** No.
- **Mutates DB?** No.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** Translation wording only. Prompt hard-constrains
  prices, FCFA, emojis, and item count (`:3800-3810`).
- **Failure handling:** `except Exception: pass` at `:3822` falls back to the deterministic
  translation.
- **Classification: SAFE TO RETRY.**

### 5. `backend/services/ai/agent.py:4876` — feedback reply

- **Enclosing:** `generate_feedback_response` (`agent.py:4794`)
- **Purpose:** acknowledge customer feedback sentiment. Prompt forbids inventing compensation,
  refunds, or staff actions (`:4856-4857`).
- **Persisted?** No. Returns a `str`.
- **Mutates DB?** No.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** Tone only.
- **Note:** this function has **no** `try/except` around the `generate()` call, so a total provider
  failure propagates to the caller. That is a robustness observation, not a retry-safety one.
- **Classification: SAFE TO RETRY.**

### 6. `backend/services/ai/agent.py:10102` — recommendation reply

- **Enclosing:** `run_agent` (`agent.py:8219`), recommendation branch
- **Purpose:** a natural recommendation reply, grounded in `recommendation_context` and
  `customer_preference_context`. Prompt forbids claiming an order was placed or changed (`:10094`).
- **Persisted?** No.
- **Mutates DB?** No.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** Which items are mentioned. The **data** behind the
  recommendation is deterministic — `menu_intelligence.recommend_menu` (`menu_intelligence.py:749`)
  contains **no** LLM call at all (verified: grep for `provider|generate|openai|http` in that file
  returns zero matches). The model only narrates a fixed list.
- **Classification: SAFE TO RETRY.** Worth noting for the record: the task brief anticipated
  recommendations as a risk area, but `menu_intelligence.py` — including `recommend_menu` — is
  entirely deterministic and contains **zero** `generate()` call sites. Only the narration is an
  LLM call.

### 7. `backend/services/ai_service.py:121` — generic restaurant response

- **Enclosing:** `AIService.generate_response` (`ai_service.py:43`)
- **Purpose:** generic customer-facing response using `build_restaurant_prompt`. Long-lived
  provider via the `get_ai_service()` singleton (`ai_service.py:159-168`).
- **Persisted?** No. Returns a `str`.
- **Mutates DB?** No.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** Wording only.
- **Note:** `except Exception` re-raises (`:140-145`) so the Flask route decides. `conversation_history`
  is accepted and forwarded, so this service *does* have a natural per-conversation identity, but it
  is not an idempotency key — see *Part 5*.
- **Classification: SAFE TO RETRY.**

---

## 3.2 COST ONLY (2)

### 8. `backend/services/ai/agent.py:2542` — order-preview translation

- **Enclosing:** `_translate_order_text_cached` (`agent.py:2503`)
- **Purpose:** translate a structured order preview. Prompt hard-constrains quantities, prices,
  FCFA, order numbers, and WhatsApp Markdown (`:2524-2532`).
- **Persisted?** No.
- **Mutates DB?** No.
- **Idempotency key?** The cache key is `(order_text, language_name)` via
  `@lru_cache(maxsize=256)` (`:2502`).
- **Can a cross-provider retry change behavior?** It changes *which* translation is cached. Two
  observations worth flagging:
  - A **failure is cached as `""`**. The `except` at `:2555-2560` returns `""`, and `lru_cache`
    memoizes that return value. So the first failure poisons the cache for that
    `(text, language)` pair until eviction. This is a **pre-existing** D-03-independent wart, but
    D-03 makes it *more likely* to trigger, because a total provider failure is now reached only
    after the full shared deadline.
  - Two providers can produce different translations of identical input; the one that answers first
    is cached. Only wording is affected.
- **Cost:** `max_tokens=120`. Small. Bounded by the cache.
- **Classification: COST ONLY.** No application state. Cache-poisoning noted as a secondary
  robustness issue, not a side effect.

### 9. `backend/services/ai/agent.py:4630` — feedback sentiment classification

- **Enclosing:** `classify_customer_feedback_ai` (`agent.py:4589`)
- **Purpose:** return exactly one of `positive` / `negative` / `neutral`. Runs only when the
  deterministic `classify_customer_feedback` (`:4567`) cannot decide.
- **Persisted?** No.
- **Mutates DB?** No.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** The label feeds `generate_feedback_response` to
  pick a tone (`:4841-4857`). A drift changes tone, never business state.
- **Failure handling:** `except Exception` returns `"neutral"` (`:4649-4655`) — a safe default.
- **Cost:** `max_tokens=20`, `temperature=0`. Negligible.
- **Classification: COST ONLY.**

---

## 3.3 COST ONLY — ROUTING-SENSITIVE (1)

### 10. `backend/services/ai/agent.py:6796` — intent classification

- **Enclosing:** `classify_message` (`agent.py:6538`)
- **Purpose:** return one routing category from `chat, off_topic, order, modify_order,
  cancel_order, menu_search, restaurant_info, recommendation, feedback` (`:6814-6824`).
- **Persisted?** No.
- **Mutates DB?** No — not directly. This is the important nuance.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** **Yes, materially.** The returned category decides
  which branch of `run_agent` executes. A cross-provider drift from `chat` to `order` — or from
  `recommendation` to `cancel_order` — changes which *business action the turn attempts*.
- **Does that make it a side-effect risk?** Not on its own, and the distinction is worth being exact
  about. `classify_message` is a pure function: it returns a label and mutates nothing. If the
  secondary returns `order` where the primary would have returned `chat`, the application performs
  one order attempt built on the secondary's label. There is still exactly one attempt and exactly
  one mutation. This is a **semantic-drift** risk — the business outcome can differ from what the
  primary would have produced — not a **duplicate-application** risk.
- **Cost:** `max_tokens=50`, `temperature=0`. Negligible.
- **Failure handling:** returns `"chat"` (the most conservative category) on both exception
  (`:6836-6842`) and unexpected output (`:6829-6834`).
- **Classification: COST ONLY — ROUTING-SENSITIVE.** Not duplicating. But it is the hinge through
  which provider choice can steer the business path, so it deserves explicit mention alongside the
  three order-path callers.

---

## 3.4 BUSINESS SIDE EFFECT RISK (4)

These are the callers whose return value causes a database write or an outbound customer message.
**In every case, D-03's L1 retry alone cannot duplicate the effect** — one return value, one
consumption. The risk is that the consuming mutation is **additive rather than idempotent**, so a
turn-level re-execution (L2) does duplicate. The L2 mechanism is documented in *Part 4* and does
exist.

### 11. `backend/services/ai/agent.py:9099` — contextual order reference → PendingOrder write

- **Enclosing:** `run_agent` (`agent.py:8219`), contextual-reference branch (`:9037-9311`)
- **Purpose:** resolve a vague reference like "I'll take that one" to an exact menu item and
  quantity. Prompt requires an exact menu name or `{"item": null, "quantity": 0}` (`:9084-9096`).
- **Persisted?** **Yes.** The resolved name and quantity are formatted into
  `f"order {resolved_quantity} {matched_menu_item}"` (`:9194-9198`) and passed to
  `create_order_preview(...)` (`:9200-9204`).
- **Mutates DB?** **Yes** — `create_order_preview` (`agent_tools.py:693`) merges into the customer's
  existing `PendingOrder` and **commits**.
- **The mutation is additive and NOT idempotent.** `agent_tools.py:923-926`:
  ```python
  existing_item["quantity"] = (current_quantity + new_quantity)
  ```
  A second execution of the same turn against the same pending preview **doubles the quantity**.
- **Idempotency key / request identity?** **None.** No wamid, no turn id, no dedup token reaches
  this code.
- **Can a cross-provider retry change behavior?** The item and quantity chosen can differ from what
  the primary would have chosen. That changes *what* is written, not *how many times*.
- **Can the call itself trigger side effects?** No — the LLM cannot write. The write is performed by
  `create_order_preview` afterwards.
- **Why this is the top-ranked risk:** it is the shortest distance from an LLM string to an
  additive, committed, non-idempotent business write, with no identity guard anywhere in the chain.
- **Classification: BUSINESS SIDE EFFECT RISK** (duplication requires L2; semantic drift is possible
  at L1).

### 12. `backend/services/ai/order_extractor.py:673` — order extraction → PendingOrder write

- **Enclosing:** `extract_order` (`order_extractor.py:549`)
- **Purpose:** extract `{items: [{name, quantity}], unmatched}` from the customer's message, then
  validate every name against the real menu via `resolve_menu_object` (`:775-779`) and price it from
  the database (`:793-795`).
- **Persisted?** Not directly — `extract_order` returns a dict (`order_extractor.py:842-848`) with
  `status: "pending"`. But it is the *sole source of the item/quantity data* that
  `create_order_preview` merges.
- **Mutates DB?** Not itself. Its output is written by the caller.
- **Callers:** `agent_tools.py:734` (inside `create_order_preview`), `app.py:4434` (`ai_order`
  route), and `agent.py:7116` (`update_pending_order_quantity`).
- **The mutation is additive and NOT idempotent** when reached via `create_order_preview` — the same
  `+=` at `agent_tools.py:923-926`. A duplicate extraction feeding a second merge doubles quantities.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** Yes, in a way that matters: `temperature=0`
  (`:675`) does **not** make a different model deterministic. A secondary that resolves a different
  menu item or quantity produces a different order. The `temperature=0, max_tokens=120` settings and
  the "use ONLY exact items" rules make the primary reliable; a failover to a different model family
  weakens that guarantee, and the request may even exceed `max_tokens=120` on the secondary and be
  truncated into unparseable JSON (`_extract_json` returns `None` → `ValueError` at `:695-697`).
- **Can the call itself trigger side effects?** No.
- **Note on the sibling path:** `agent.py:7116` feeds `update_pending_order_quantity`
  (`agent.py:6848`), which assigns `target["quantity"] = quantity` (`:7194`) — an **absolute**
  assignment, therefore **idempotent**. So the same `extract_order` result is safe on the
  quantity-follow-up path and unsafe on the `create_order_preview` path.
- **Classification: BUSINESS SIDE EFFECT RISK** (duplication requires L2; model-dependent extraction
  quality is an L1 concern).

### 13. `backend/services/ai/order_modifier.py:139` — order-change intent → OrderItem mutation

- **Enclosing:** `interpret_order_request` (`order_modifier.py:56`)
- **Purpose:** parse a change request into one of `cancel`, `remove_item`, `set_quantity`,
  `add_item`, `replace_item`, `unknown` (`order_modifier.py:104-111`).
- **Persisted?** Not itself. Returns a command dict (`:155-169`).
- **Mutates DB?** Via its callers. `interpret_order_request` has exactly two call sites, and both
  apply the command with `execute_order_action` (`order_executor.py:63`):
  - `agent_tools.py:1598-1619` (`modify_active_order`)
  - `app.py:4955-4999` (`ai_order_modify` route)
- **Idempotency profile of each action** — this is the crux, and it is not uniform:

  | Action | Mutation | Re-run safe? |
  |---|---|---|
  | `cancel` | `order.status = "Cancelled"` + commit (`order_executor.py:106-108`) | **Yes** — guarded at `:91-105`, rejects an already `Completed`/`Cancelled` order |
  | `remove_item` | `db.session.delete(item)` + commit (`:161-181`) | **Yes** — guarded at `:146-157`, returns failure if the item is absent |
  | `set_quantity` | `item.quantity = quantity` (`:239`) — **absolute** | **Yes** |
  | `replace_item` | `old_item.name/price/quantity/subtotal = ...` (`:450-455`) — **absolute** | **Yes** — guarded at `:381-390` |
  | **`add_item`** | **`existing.quantity += quantity`** (`:336`) + commit (`:360`) | **NO** — additive, no guard whatsoever |

- **So 4 of 5 actions are idempotent; `add_item` is not.** A duplicate execution of an `add_item`
  command silently doubles the line quantity on a real `Order` row and commits.
- **Idempotency key?** None.
- **Can a cross-provider retry change behavior?** Yes. The returned `action` can differ from what
  the primary would have chosen — including `unknown` vs a real action, or `add_item` vs
  `set_quantity`. The prompt repeats "Do not invent items / If the request is unclear, use unknown"
  twice (`:132-134`), which signals this is a known weak spot. A cross-provider drift here changes
  *which* order mutation is applied, applied exactly once.
- **Can the call itself trigger side effects?** No. `interpret_order_request` calls no tool and
  touches no DB session.
- **Classification: BUSINESS SIDE EFFECT RISK** — the most consequential of the four, because its
  consuming mutation writes to a real `Order` (not a draft preview) and because `add_item` is
  unguarded. Duplication still requires L2.

### 14. `backend/services/customer_memory.py:739` — re-engagement message → WhatsApp send

- **Enclosing:** `generate_reengagement_message` (`customer_memory.py:672`)
- **Purpose:** write one short WhatsApp re-engagement message for a lapsed customer. Prompt forbids
  inventing discounts, promotions, or claiming the restaurant was waiting (`:718-734`).
- **Persisted?** **Yes, indirectly — and it triggers an outbound message.** The caller
  `send_customer_reengagement` (`customer_memory.py:787`) does, in order:
  1. `send_function(candidate["phone"], message)` — a **real outbound WhatsApp message**
     (`:843-848`).
  2. Only **after** a successful send, insert a `CustomerInteraction` row with
     `interaction_type="reengagement"` and commit (`:867-878`).
- **Mutates DB?** Yes — `CustomerInteraction` insert.
- **This is the only call site whose output reaches a real customer's phone.** Every other caller
  produces text that is persisted or displayed, not transmitted as a direct result of *that*
  function's return value.
- **The dedup mechanism is the DB row, and it is written after the send.** `has_recent_reengagement`
  (`:755-784`) is the 14-day cooldown, backed by the `CustomerInteraction` insert. Consequences:
  - A duplicate execution sends a **second WhatsApp message** — externally visible to a human, and
    the most embarrassing possible failure for a restaurant bot.
  - If the send succeeds but the insert fails, `:880-890` returns
    `success: False, sent: True, reason: "interaction_record_failed"` — the customer **has** been
    messaged and **no** cooldown row exists, so a re-run will message them again. This is a
    pre-existing ordering bug, independent of D-03.
- **Idempotency key?** No per-send key. The cooldown row is the only guard, and it is written
  after the irreversible action.
- **Can a cross-provider retry change behavior?** Only the message wording. The send happens once,
  downstream of one returned string.
- **REACHABILITY — the decisive fact:** `send_customer_reengagement`, `preview_reengagement_message`,
  and `preview_all_reengagements` have **no callers anywhere** in the repository. Verified: grep for
  those three names across `backend/` returns only their own definitions and internal use. There is
  no Flask route, no scheduler, no APScheduler/cron registration, and no CLI entry point.
  **This path is dormant code.**
- **Classification: BUSINESS SIDE EFFECT RISK — DORMANT.** As written this is the most dangerous
  caller in the codebase: an LLM string flowing into a real customer message, with the only dedup
  guard written *after* the irreversible step, and an unhandled post-send failure mode. It is not
  currently reachable. **It must be treated as high risk the moment anyone wires it up** — a
  re-engagement campaign is precisely the kind of feature that gets switched on later, and it would
  be activated without re-reviewing this.
- **Scope correction for the record:** the task brief asked about "customer memory". The
  memory-*learning* functions — `learn_customer_preferences_from_order` (`:42`),
  `learn_explicit_customer_preference` (`:283`), `build_reengagement_candidate` (`:530`),
  `find_reengagement_candidates` (`:641`) — are **fully deterministic** and make no LLM call.
  `customer_memory.py` contains exactly **one** `generate()` site, the message generator.

---

## 3.5 UNCERTAIN (0)

No caller was left unclassified. Where evidence was incomplete it was resolved by direct
inspection rather than assumption:

- Whether the re-engagement path was live → resolved by proving it has no callers (dormant).
- Whether payment could be duplicated by a provider retry → resolved by proving
  `confirm_pending_order` contains no LLM call, so the payment boundary is a tool, not the model.
- Whether `menu_intelligence.recommend_menu` was an LLM caller → resolved by proving the file has
  zero provider references.
- Whether the provider call itself could cause side effects → resolved by proving no `tools` /
  `functions` / `tool_choice` / `response_format` is ever sent.

# Part 4 — The actual duplicate mechanism (why D-03 is not innocent)

D-03's L1 retry cannot duplicate a mutation. But the application has an **L2 turn-level retry**, and
two of the mutations in Part 3.4 are additive. Connecting them is the whole finding.

**The L2 mechanism exists, in two forms, in `backend/app.py`:**

1. **Failed messages are explicitly retryable** — `app.py:6298-6307`:
   ```python
   # Failed messages are allowed to retry.
   durable_message.status = "processing"
   durable_message.attempts = (durable_message.attempts or 0) + 1
   ```
   `_mark_whatsapp_message_failed` (`app.py:5333-5351`) sets `status="failed"` when the async worker
   raises. The next delivery of that webhook re-runs the **entire** turn.

2. **Stale `processing` reclaim** — `app.py:6265-6296`. A record left in `processing` for more than
   **10 minutes** is reclaimed (`"Reclaiming stale WhatsApp message"`) and re-run through the normal
   dispatch path. The worker does **not** refresh `updated_at` while processing, so the clock runs
   from submission to completion.

**The worker does have the identity and drops it.** `process_whatsapp_message_async`
(`app.py:5832-5839`) **accepts `message_id` as a parameter**. Inside its body, `message_id` is used
for exactly three things — `_mark_whatsapp_message_failed` (`:5974`), `_mark_whatsapp_message_completed`
(`:5993`), and `WHATSAPP_IN_FLIGHT.discard` (`:5999`). It is **never** passed to
`run_customer_agent` at `app.py:5943-5949`, whose signature
(`app.py:1489`) likewise has no identity parameter. From there `run_agent` (`agent.py:8219-8226`) has
no identity parameter either, and neither does `generate()`. The chain loses the wamid three
functions before it reaches the provider.

**How D-03 widens the window.** Both L2 paths key off *time* or *failure*, and D-03 changes both:

- On the failure path, D-03 spends the **entire shared 45 s deadline** before giving up, where
  pre-D-03 code failed fast after the first provider. A turn containing several sequential text
  calls (`classify_message` → `extract_order` → `build_tool_response`, and up to 5-6 calls in the
  longest paths) therefore takes materially longer to reach a terminal state.
- More of those slow failures now land in the `failed` state, which is precisely the state L2
  path 1 treats as retryable.
- The executor is `ThreadPoolExecutor(max_workers=2)` (`app.py:92-93`). With only 2 workers, queue
  wait adds to per-turn wall time, and a queued turn's `processing` timestamp is already ageing.
- If total turn time crosses 10 minutes, L2 path 2 reclaims and re-runs the whole turn even though
  the original worker is still alive — and then **both** workers are mutating the same pending
  preview concurrently.

**The duplicate, concretely:** customer sends "I'll take that one" (or any message whose
`create_order_preview` merge runs). Turn executes `agent.py:9099` → resolves 2 × Pizza →
`create_order_preview` merges `quantity = 0 + 2 = 2` and commits. A later LLM call in the same turn
fails on all providers; the turn is marked `failed`. The webhook is redelivered; `app.py:6298`
allows the retry; the turn re-runs; `create_order_preview` merges again →
`quantity = 2 + 2 = 4`. **The customer is quoted double what they asked for**, and for
`add_item` (`order_executor.py:336`) the same arithmetic applies to a committed `Order` line.

**Verdict on causation, stated precisely:** this bug is **pre-existing** — the additive merge and
the L2 retry both predate D-03, and D-03 is not required to trigger it. D-03's contribution is to
make the failure path slower and more likely to be recorded as retryable, thereby **increasing
frequency**. D-03 did not create the hazard; it increases its rate.

# Part 5 — Request/message identity available for propagation

The task asked whether an identity already exists that could be propagated into provider calls.
**It does, and the plumbing is already 80% built.**

| Layer | Identity | Evidence |
|---|---|---|
| Inbound webhook | Meta `wamid`, from `wa_message["id"]` | `app.py:6205-6209`; rejected if absent (`:6211-6217`) |
| Durable store | `WhatsAppMessage.message_id` — `unique=True`, `index=True`, tenant-scoped by `business_id` | `models/whatsapp_message.py:18-29` |
| Lifecycle | `status` (`processing` / `completed` / `failed`), `attempts`, `completed_at`, `error` | `whatsapp_message.py:36-81`; `claim` at `app.py:6230-6335` |
| In-process guard | `WHATSAPP_IN_FLIGHT` set + `WHATSAPP_IN_FLIGHT_LOCK` | `app.py:6337-6351`, released at `:5998-6000` |
| Concurrency guard | `IntegrityError` on the unique insert is caught and treated as "concurrently claimed" | `app.py:6325-6335` |
| Already threaded to the worker | `process_whatsapp_message_async(..., message_id, ...)` | `app.py:5832-5839`; passed at `app.py:5440`, `5531`, `6665` |

Properties that make it suitable: globally unique, durable across workers and restarts, already
tenant-scoped, already carrying an attempt counter, and already the authority for
skip/reclaim decisions.

**The gap is exactly three signatures.** `message_id` is present in the worker's scope and is used
only for lifecycle marking; it is not threaded into `run_customer_agent` → `run_agent` →
`generate()`. A propagation change would therefore need to touch `app.py:5943` (pass),
`app.py:1489` (`run_customer_agent` signature), `agent.py:8219` (`run_agent` signature), and the
`generate()` entry point — **and `generate()`'s signature is currently contractually frozen** by
`backend/test_provider_failover.py` (`test_generate_signature_is_unchanged`). Any such change is
therefore a **new task with an explicit D-01/D-03 contract amendment**, not a D-03 fix.

**Important caveat on what a wamid can and cannot achieve.** Propagating the wamid would let the
application *record* which provider answered a turn and *detect* a re-run. It would **not** by
itself make the additive merge idempotent — that requires a dedup check keyed on
`(wamid, action)` at the merge site in `agent_tools.py:923-926` and `order_executor.py:336`. Two
separate problems, two separate remedies.

# Part 6 — Non-idempotency inventory (the actionable list)

Every DB mutation reachable from an LLM return value, with its re-run profile:

| # | Site | Mutation | Re-run safe? | Guard |
|---|---|---|---|---|
| 1 | `agent_tools.py:923-926` | `existing_item["quantity"] = current + new` (PendingOrder merge) | **NO** | none |
| 2 | `order_executor.py:336` | `existing.quantity += quantity` (OrderItem, `add_item`) | **NO** | none |
| 3 | `order_executor.py:106-108` | `order.status = "Cancelled"` | Yes | status check `:91-105` |
| 4 | `order_executor.py:161-181` | `db.session.delete(item)` | Yes | not-found check `:146-157` |
| 5 | `order_executor.py:239` | `item.quantity = quantity` (absolute) | Yes | absolute assignment |
| 6 | `order_executor.py:450-455` | `old_item.* = ...` (absolute) | Yes | not-found check `:381-390` |
| 7 | `agent.py:7194` | `target["quantity"] = quantity` (absolute) | Yes | absolute assignment |
| 8 | `customer_memory.py:877-878` | `CustomerInteraction` insert | **NO** — duplicate rows | cooldown by query, written *after* the send |
| 9 | `app.py:1625-1637` | `Conversation` insert | **NO** — `models/conversation.py` has **no** unique key on `(customer_id, message)` and no wamid column | none |
| 10 | `order_executor.py:360`, `agent_tools.py` commit paths | `db.session.commit()` | n/a | — |
| 11 | `Payment.transaction_id` — `unique=True` | payment dedup | **Yes** | DB unique constraint, `models/payment.py:42-45` |
| 12 | `InventoryReservation` | stock reservation | **Yes** | "Idempotent for an already-reserved order", `services/inventory.py:173-185` |

Rows 11 and 12 are the reason payment and inventory are **not** on the risk list: those layers
already carry their own database-level idempotency, independent of the LLM and independent of D-03.
Row 9 is a quieter duplicate — a duplicated `Conversation` row is re-read by `format_history` and
shown to the model as a repeated exchange, degrading every subsequent prompt for that customer.

# Part 7 — Excluded code

`backend/services/ai/agent_backup_before_speed_fix.py` contains 5 `generate()` call sites
(`:1221, :1326, :1843, :1969, :2725`) that are line-for-line predecessors of
`agent.py:2457, :2542, :3651, :3817, :6796`. Excluded from the count: grep for `agent_backup` across
the entire repository returns **no importer**, so the module is unreachable. It would need the same
review if it were ever restored.

# Part 8 — Limitations of this investigation

1. **Static analysis only.** Every conclusion is from reading code and resolving call graphs with
   an AST pass. No request was executed and no provider was contacted, so dynamic behavior —
   middleware ordering, session/transaction timing under real concurrency, `expire_on_commit`
   effects — was not observed.
2. **Concurrency was reasoned about, not reproduced.** The claim that a reclaimed stale record can
   race a still-running worker is derived from reading `app.py:6249-6296` against
   `process_whatsapp_message_async`. It was not reproduced, because reproducing it requires a live
   database, a running Flask app, and a slow provider.
3. **No Git history was available** (not a repository), so "pre-existing" means "present in the
   pre-D-03 hash snapshot" (`/tmp/opencode/d03_pre_repro_hashes.txt`), not "predates the project".
4. **Token costs were not measured.** Cost statements are structural (`max_tokens`, `temperature`,
   call frequency), not billed figures. No pricing data is in the repository.
5. **Provider-side semantics were assumed from the wire format.** The claim that a timed-out
   request may still have been processed and billed is inherent to any HTTP API without
   server-side idempotency; it was not verified against Groq or OpenRouter billing, because no live
   call was permitted.
6. **The 10-minute stale window was not load-tested.** Whether a real turn actually reaches it
   depends on production latency and queue depth, neither of which is observable here.

# Read-only proof

No file in the repository was created, modified, or deleted during this investigation. All commands
were `grep`, `sed -n` (print-only), `cat`, and a read-only `ast.parse` over existing sources. The
only file written is this report.

Post-analysis hashes match the D-03 implementation end state exactly:

| File | SHA-256 | State |
|---|---|---|
| `backend/services/ai/openai_provider.py` | `f5a9adebf4a602fa70c8eb0ea470613911e42babf039d69b5aaad52e1915ff68` | unchanged — matches `D03_IMPLEMENTATION_REPORT.md` |
| `backend/test_provider_failover.py` | `69b725e67db4cbf6a99698afce7e8a4c362ea89576f39532ab7895c47df95f7f` | unchanged |
| `backend/services/ai/agent.py` (D-02) | `ced32b56b8fe58010448a452c59bfb3a7bd22242d0f3eef314ddcf91fc4d3bf4` | unchanged — matches the D-02 report |
| `backend/services/ai/order_executor.py` | `0f7be002cb761c3e19dc2fd2f80457356b11f3b6d9d35165ed8e582987fc06cf` | unchanged |
| `backend/services/ai/agent_tools.py` | `99c7b940e25a29f0346f65ad40e5fb7d5cacae6c42d5a8f87db805afbdd893` | unchanged |
| `backend/services/ai/order_extractor.py` | `c783bf760581d4df2684d4b4b5aa2a5b65b20d8924e9b7c2bd48d9e550d61351` | unchanged |
| `backend/services/ai/order_modifier.py` | `985f7d0ebf31674f9b3548b910f03d289977c44b8cdbe7904b6cc8361159b97c` | unchanged |
| `backend/services/customer_memory.py` | `92c66efd451df28067f4222c8621d21019fa220cecd59ed2c95e2396952ce080` | unchanged |
| `backend/services/ai/menu_intelligence.py` | `ac6fbd136cdc172a00b9a7d7da4dad45d8bd46e5dd3585979bfc100a0161d05f` | unchanged |
| `backend/app.py` | `25414fd8ef6e11b7c572b8ccf237f1eda87dbf5d363c0ea2f61554749225dc4d` | unchanged |
| `backend/services/ai_service.py` | `4c43af8b8f216a9cafc421502ea596b9a191eb8747cf2f492e629d1714cc1e9c` | unchanged |

No test was run, no database was touched, no dependency was resolved, no network request was made.
No external service was contacted.

# Recommended next steps, by category

### SAFE TO RETRY (7 callers) — no action

`agent.py:2370, 2457, 3651, 3817, 4876, 10102` and `ai_service.py:121`. Verified pure at both the
provider and turn level. **Do not spend further effort here.** Re-testing these on every future
provider change would be wasted work; they are structurally incapable of duplicating state.

One optional hardening, not a safety issue: `agent.py:4876` (`generate_feedback_response`) is the
only one of the seven without a `try/except`, so a total provider failure propagates instead of
degrading to a canned message. Worth a one-line fix in a future cleanup task.

### COST ONLY (3 callers) — cap the spend, do not change behavior

`agent.py:2542` (order translation), `agent.py:4630` (sentiment), `agent.py:6796` (intent).

The intent caller deserves one small change despite being cost-only, because of the routing
sensitivity: **log which provider answered** every classification. The failover is currently
invisible in the logs, so a silent shift in routing quality after a Groq outage would be
undiagnosable. `openai_provider.py` already raises a provider-naming error on total failure, but a
*successful* failover leaves no trace. One log line at `classify_message` and `extract_order` would
close that gap for negligible cost. Recommended as part of a future observability task, not a
correctness fix.

Separately, the `lru_cache` failure-poisoning at `agent.py:2502-2562` (a failure caches `""`) is
worth fixing in the same observability/robustness task: do not memoize the failure path.

### BUSINESS SIDE EFFECT RISK (4 callers) — treat as the real work

Ordered by severity:

1. **`order_modifier.py:139` → `order_executor.py:336` (`add_item`, `+=`) and
   `agent_tools.py:923-926` (preview merge, `+=`).** These are the only two unguarded additive
   mutations, and they write to real order state. **Recommendation:** make the merge idempotent by
   keying it on the inbound `wamid` (Part 5) rather than on arithmetic. Concretely, add a
   `processed_turns` / applied-action record keyed `(business_id, message_id, action)` and short-
   circuit a repeat, or convert the two `+=` sites to set-absolute-value semantics where the
   business rule allows it. This is a **new task**, and it should be scheduled **before D-04**,
   because D-04 will not change it and the exposure only grows as more features are enabled.
2. **`agent.py:9099` → `create_order_preview`.** Same root cause as (1); fix it in the same task.
   No separate work needed beyond the merge guard.
3. **`order_extractor.py:673`.** Same root cause via the caller. Its independent concern is
   **extraction quality across models**: `temperature=0` does not make a different model
   deterministic, and `max_tokens=120` may truncate a secondary's JSON into
   `ValueError("AI returned invalid order JSON.")` (`:695-697`). Recommended: validate that the
   secondary model can reliably satisfy the 120-token budget, and consider a
   parse-failure-specific retry that stays on the **same** provider rather than failing over —
   a truncated response is not a transient upstream fault.
4. **`customer_memory.py:739` (dormant).** **Do not wire this up until it is fixed.** The
   required fix is to write the dedup/cooldown record **before** the send, or to introduce a
   per-send idempotency key, and to handle the `sent: True, reason: "interaction_record_failed"`
   state (`:880-890`) so a failed record cannot cause a repeat message. Until then, treat
   `send_customer_reengagement` as a landmine: any feature request that reaches for
   "customer re-engagement" must trip this review first.

### Cross-cutting, and the one genuine D-03 follow-up

The identity plumbing in Part 5 is the enabling change for all of the above, and it is worth doing
once, properly:

- Thread the already-available `message_id` from `process_whatsapp_message_async` (`app.py:5832`)
  down to the provider layer. This requires amending the frozen `generate()` contract, so it needs
  its own task and explicit sign-off.
- Once available, use it for (a) dedup at the two additive merge sites, (b) recording which
  provider answered, and (c) distinguishing "this turn genuinely failed" from "this turn was
  already done" in the L2 retry decision at `app.py:6298`.

Until then, the cheapest meaningful mitigation — **and the one recommended before D-04 starts** — is
to make the L2 retry decision time-bounded and conservative, so a slow-but-already-mutated turn is
not re-executed: for example, do not permit a `failed` record older than the point at which a
mutation may have committed to be re-run without re-verifying that no `PendingOrder`/`Order` change
landed for that `wamid`.

# Final status

**Cross-provider retry as implemented in D-03 is SAFE TO RETRY for 10 of 14 callers, COST ONLY for
3, and carries a latent duplicate-side-effect risk for 4 — none of which D-03's provider-level
failover can trigger on its own.**

The specific worry that motivated this investigation — *"a primary that processed the request but
whose response was lost can cause the secondary to duplicate the work"* — **is not realized in this
codebase.** The provider call cannot itself mutate state, cannot send a message, and has no
duplicate-application path, because it is a tool-free chat completion whose single return value is
consumed once. The tokens are spent twice; the work is not done twice.

The genuine hazard is adjacent and pre-existing: two unguarded additive order mutations plus an
application that is willing to re-run a whole inbound turn. D-03 makes that turn slower, so it
raises the frequency of an existing bug rather than creating a new one.

**Verdict: D-03 is fit to ship. Proceed to D-04. Open a separate, higher-priority task for turn-level
idempotency (Part 5 + the two `+=` sites) and do not activate customer re-engagement until its
send-ordering defect is fixed.**
