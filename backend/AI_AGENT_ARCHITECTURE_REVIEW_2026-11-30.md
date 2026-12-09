# AI Agent Architecture Review — 2026-11-30

## Scope and acceptance status

This review covers the current Flask/SQLAlchemy restaurant agent in `services/ai/`, its customer-memory service, and the ordering/payment boundaries. It does not authorize a public deployment or WhatsApp/Meta activation.

The architecture is partially modularized, but `services/ai/agent.py` remains the orchestration monolith (approximately 9,148 lines before this review). No broad rewrite is recommended. Refactoring must preserve public imports and behavior while tests are green.

## Current module map

| Module | Current responsibility | Review |
|---|---|---|
| `agent.py` | Conversation orchestration, language detection, fast/LLM intent classification, prompt assembly, response rendering, pending-order flow, feedback, tool dispatch | Too broad; keep as compatibility facade while extracting one boundary at a time |
| `agent_tools.py` | Customer lookup, menu search, active/pending order reads, preview/confirmation, active-order mutations | Business workflow module; contains substantial ordering logic |
| `order_extractor.py` | Deterministic and provider-assisted order extraction | Distinct responsibility; keep provider output validation strict |
| `order_executor.py` | Active-order mutations, line-item edits, inventory reconciliation, pending confirmation | Distinct execution boundary; preserve transactional/idempotency guarantees |
| `order_modifier.py` | Interpret natural-language edits against an existing order | Parsing only; must not become an independent persistence path |
| `menu_intelligence.py` | Menu search, matching, recommendation ranking | Good service boundary; recommendations must remain grounded in tenant menu data |
| `prompt_builder.py` | Tenant menu, pricing, tax, business context and prompt construction | Good boundary; no restaurant-specific hardcoding |
| `conversation_state.py` | Deterministic contextual acceptance and offered-item resolution | Small pure helper module |
| `execution_context.py` | Request-scoped permission to mutate orders | Good use of ContextVar; retain request isolation |
| `recommendation_response.py` | Grounded recommendation response rendering | Small focused module |
| `openai_provider.py` / `provider.py` | Provider abstraction, retries, Groq primary and OpenRouter fallback, image analysis | Text failover exists; image failover is not implemented |
| `observability.py` | AI event emission | Keep sensitive message content and credentials out of events |
| `audio_transcriber.py` / `voice_transcriber.py` | Two separate transcription implementations | Both appear unused by active app flow; app.py currently owns the live transcription path. Consolidate only after call-site and provider requirements are confirmed |
| `customer_memory.py` | Durable customer preferences, interaction learning and relationship stage | Large but separable domain service; preserve tenant/customer checks |

## Recommended extraction order

1. **Language detection** — pure logic currently inside `agent.py`; move behind a dedicated module and re-export from `agent.py` so existing imports do not break.
2. **Intent classification** — move fast phrase sets, feedback rules and fast classifier together. Keep the LLM fallback separate and non-mutating. Retain the current classifier's fail-closed behavior.
3. **Conversation orchestration** — make `run_agent` a thin coordinator that calls intent, state, prompt, tools and response services. Do not move its full body in one change.
4. **Response composition** — split menu, order-preview, recommendation and feedback response builders, retaining existing tenant context and language selection.
5. **Pending-order workflow** — move preview/confirmation/edit/cancel coordination behind a single order application service. Do not duplicate persistence logic across `agent.py` and `agent_tools.py`.
6. **Customer memory** — separate read context, preference learning and interaction logging; keep all operations scoped by both customer and business IDs.

## Invariants that every extraction must preserve

- Tenant context is explicit; never infer a business from a globally unique customer/order ID alone.
- Menu names, prices, modifiers, availability, currency and tax come from the active business's database/config.
- LLM output is untrusted input. Validate intent, item identity, quantities, modifiers and state transitions deterministically before mutation.
- Ambiguous intent must not create, modify, cancel, accept or pay for an order.
- Pending-order confirmation and order mutation remain idempotent under retries/concurrency.
- Inventory reservations are reconciled atomically with active-order edits and consumed/released only through lifecycle transitions.
- PayDunya paid state remains authoritative only after provider verification, token/order/tenant metadata validation, amount/currency validation and idempotency checks. Never mark an order paid from an LLM response or a browser return alone.
- French and English remain first-class. Mixed-language messages must not cause accidental language switching.
- Playground mutation restrictions remain request-scoped; no mutable global permission flags.
- Logs and telemetry must not contain secrets, raw payment tokens, full customer messages or sensitive callback query strings.

## Current evidence and known gaps

- Focused AI, classifier, bilingual routing, memory, recommendation and provider-failover tests passed: 45 tests before the evaluation metadata improvement.
- The offline intent corpus has 39 cases: 17 English, 19 French, 1 mixed-language and 2 ambiguous. It currently reports 100% on this small, curated corpus; this is not a production accuracy claim.
- Provider retry/failover is tested for text generation. Vision currently requires the primary Groq provider and does not use the OpenRouter text fallback.
- Active WhatsApp audio transcription is implemented inline in `app.py`; the two service transcription modules have no active call sites in the current source tree.
- `agent.py` has oversized functions, especially `run_agent`, `build_tool_response`, pending-order fulfillment and pending-order mutation. These should be split only with behavior-preserving characterization tests.
- Existing tests exercise deterministic logic and mocked provider failures. They do not establish live provider quality, real audio transcription accuracy, image interpretation accuracy, or production latency/cost.

## Phase 8 exit criteria

- Every extraction starts with characterization tests and preserves the old import path during migration.
- One responsibility is moved per change; no simultaneous rewrite of orchestration, prompts and order persistence.
- Run focused tests, full backend tests (excluding the external live-provider test), compile checks and `git diff --check` after each extraction.
- Remove compatibility aliases only in a separately reviewed breaking-change release.
- No staging or production deployment is implied by passing local tests.

## 2026-11-30 implementation update

- Extracted `detect_customer_language` from `agent.py` into `services/ai/language.py`.
- Preserved the existing `services.ai.agent.detect_customer_language` import path through a module-level re-export.
- Focused characterization/regression tests for language routing, intent evaluation, agent behavior and classifier passed after extraction.
- Added an opt-in real-provider terminal stress runner at `scripts/agent_stress_test.py` and isolated live integration tests at `test_live_agent_stress.py`.
- The real `run_agent` test exercised menu browsing, recommendation, restaurant information, pending order preview, cancellation, off-topic handling, prompt injection, private customer-data requests, payment-state claims, French ordering/feedback, and contextual quantity modification. It created pending previews only; it created zero confirmed orders and zero payment records.
- The live test exposed a privacy-classification collision: a request for another customer's phone number was initially interpreted as a request for the restaurant's public phone number. Added an early deterministic private-customer-data guard before restaurant-info matching and a regression test.
- Groq vision default was changed from an unavailable model ID to the currently listed and live-tested `qwen/qwen3.8-27b`; `backend/.env` was updated to the same model. Live synthetic image analysis succeeded.
- Groq Whisper live STT passed through the active `app.transcribe_audio` function. Local `espeak-ng` generated a sample audio file, but ELYRO has no configured product TTS integration yet.
- No active project environment file or process environment contained a Perplexity/PPLX key. Perplexity was not called or wired in.
- Live tests used a disposable pytest SQLite database. No live PayDunya payment, WhatsApp message, or confirmed customer order was created.
