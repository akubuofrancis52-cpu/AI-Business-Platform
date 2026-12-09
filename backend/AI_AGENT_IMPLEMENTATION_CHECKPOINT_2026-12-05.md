# AI Agent Implementation Checkpoint — 2026-12-05

## Completed in this checkpoint

### Intent classification boundary

- Moved the restaurant intent phrase dictionaries and the four classifier functions (`classify_customer_feedback`, `classify_customer_feedback_ai`, `classify_message_fast`, and `classify_message`) from `services/ai/agent.py` into `services/ai/intent_classifier.py`.
- The new module uses the shared language normalizer.
- `services/ai/agent.py` imports and re-exports the moved functions and `FAST_*` constants, preserving existing import paths and call sites.
- The structured OpenRouter Decisions API remains the first model fallback after deterministic classification; the existing LLM classifier remains the secondary fallback. All classifier results remain labels only: the order/payment action boundary remains in deterministic tools and validators.

### Customer memory boundary and controls

- Moved `build_customer_memory_context` and `customer_has_food_safety_constraints` from the orchestration module into `services/customer_memory.py`, while re-exporting them through `services/ai/agent.py` for compatibility.
- Added explicit English/French commands for clearing all ordinary food-preference memory or one exact saved preference.
- Clearing ordinary preferences is tenant-scoped and does not alter orders, conversations, or payment records.
- Allergy and dietary-restriction records are deliberately excluded from self-service preference clearing. The response explains that those safety records remain and must be reviewed by the team for correction.
- Added conservative escalation for broader personal-data/account-erasure requests. These are routed to human supervision; the agent does not claim that all personal data has been erased.

### Existing capabilities verified, not newly implemented here

- The expanded intent evaluation data and structured decision-engine integration were already present. The 200-case context-guarded benchmark artifact records 98% route accuracy for the decision engine, 100% selective accuracy on classified intents, and 575.6 ms mean latency. This is an offline curated benchmark, not a production accuracy guarantee.
- Groq text failover and explicitly configured OpenRouter vision failover were already present and covered by provider tests. Vision failover does not assume the configured text model accepts images.
- Existing inbound audio transcription and human-takeover workflows remain as implemented before this checkpoint.

## Verification

- Baseline full backend suite before these changes: **420 passed, 3 skipped**.
- Focused classifier/regression/security tests after extraction: **53 passed**.
- Focused memory, agent regression, and allergen tests after memory changes: **82 passed**.
- Full backend suite after all changes (`pytest -q --ignore=test_openrouter.py`): **426 passed, 3 skipped**.
- Python compilation and `git diff --check` passed.

## Remaining work — not claimed complete

1. `services/ai/agent.py` is still a large orchestration module. Further extraction of orchestration, response composition, and pending-order application workflows needs separate characterization tests and small behavior-preserving changes.
2. Human supervision remains owner-only. Staff identities, roles/permissions, conversation assignment, and assignment lifecycle are not implemented.
3. Inbound audio transcription exists; production text-to-speech and real-time voice calling are not implemented.
4. Customer memory export, formal retention schedules, and complete personal-data erasure workflows are not implemented. Broad erasure requests are routed to a human rather than being falsely acknowledged as complete.
5. PostgreSQL Row-Level Security is not enabled. Follow `RLS_IMPLEMENTATION_PLAN_2026-12-01.md`; do not apply policies until request, worker, webhook, and callback tenant-context propagation is complete.
6. Real Meta/WhatsApp end-to-end acceptance, PayDunya sandbox acceptance, PostgreSQL multi-worker concurrency, backup/restore drills, public HTTPS/proxy acceptance, and CapRover staging runtime acceptance remain external launch gates.
7. SMS OTP is not production-ready. e-MC test credentials and API documentation are still pending; no real e-MC SMS was sent in this checkpoint.

## Operational boundary

- No Git commit, push, reset, cleanup, or rebase was performed.
- No database migration was run.
- No production or staging deployment was performed.
- No live PayDunya transaction or WhatsApp message was triggered.
- Existing unrelated changes in the working tree were preserved.

## Continued extraction — response composition and feedback (2026-12-05)

- Added `services/ai/response_composer.py` for menu-response and feedback-response composition. The orchestration module retains wrappers with the established function signatures.
- Added `services/ai/feedback.py` for recent-order lookup and customer-interaction persistence. The old `services.ai.agent` names remain available through imports.
- Fixed a latent menu response bug: currency fallback referenced `business_id` without receiving it. The tenant ID is now passed explicitly from `run_agent` through the compatibility wrapper into the composer.
- Added regression tests for menu currency fallback and proof that an item-provided currency avoids an unnecessary tenant currency lookup.
- Tenant-isolation tests for recent-order reads and feedback-interaction writes still pass after extraction.

### Continued verification

- Focused response/agent/memory/tenant tests: **60 passed**.
- Full backend regression after the response and feedback extractions (`pytest -q --ignore=test_openrouter.py`): **428 passed, 3 skipped**.
- Python compilation and `git diff --check` passed.

### Remaining architecture boundary

`services/ai/agent.py` still contains the main orchestration loop and substantial pending-order quantity, modification, and fulfilment workflows. They remain in place until separately characterized and extracted without weakening row locks, idempotency, inventory reconciliation, or tenant scoping.


## Additional mutation-boundary fix — 2026-12-05

- Found that `update_pending_order_quantity` was called early in `run_agent`, before normal intent/tool dispatch, but did not check the request-scoped `order_mutations_enabled()` permission. This left a narrow path for a read-only developer-playground request to change a pending-order preview.
- Added the missing permission check. When mutations are disabled, the helper returns without reading or writing the pending order; the other mutation paths retain their existing behavior.
- Added a regression test that sets `ORDER_MUTATIONS_ALLOWED=False` and verifies the pending order JSON and total remain unchanged.
- Focused pending-order and fulfilment tests: **22 passed**. Full backend suite (`pytest -q --ignore=test_openrouter.py`): **429 passed, 3 skipped**.
- Python compilation passed. No schema change, payment action, deployment, or Git operation was performed.


## Pending-order stale-write and fulfilment locking — 2026-12-05

- Added `_lock_pending_preview_if_unchanged` for pending quantity and add/remove/set-quantity edits. Each helper captures the original item JSON, performs menu extraction without holding a database row lock, then re-reads the same tenant/customer pending row with `FOR UPDATE` and `populate_existing` immediately before saving.
- If the preview was confirmed/cancelled/replaced, or its item JSON changed while extraction was running, the stale write is rejected with a retry message. This prevents a slower turn from silently replacing a newer pending-order edit.
- The fulfilment collector now locks and refreshes the pending preview before reading or changing its delivery/pickup stage.
- Added two regression tests that simulate competing updates during menu extraction and verify that the newer quantity remains intact. Together with the read-only playground mutation test, the pending-order customization/fulfilment focused suite is **24 passed**.
- Final backend regression (`pytest -q --ignore=test_openrouter.py`): **431 passed, 3 skipped**. Python compilation and `git diff --check` passed.
- Limitation: the concurrency regression tests simulate stale state in the local test database; they do not replace a real PostgreSQL multi-worker contention test.
- No schema changes, migrations, payment actions, deployments, or Git operations were performed.


## Tool-response correctness and payment wording — 2026-12-05

- Fixed `build_tool_response` general restaurant information handling. The live `info_type="general"` tool payload includes business name/type, address, public phone, opening hours, and delivery policy; an earlier duplicate `elif info_type == "general"` branch made the branch that rendered contact/policy details unreachable. The reachable branch now includes all supplied public business details while retaining optional menu-summary fields.
- Removed two unreachable duplicate returns from the confirmed-order response branch.
- Tightened payment wording: the response builder no longer treats `payment.demo=True` as proof of payment. “Payment received” is only emitted when the actual payment status field is exactly `Paid`; `Unpaid` continues to require checkout, and the PayDunya confirmation/IPN path remains authoritative.
- Added regression tests for general restaurant details, an `Unpaid` checkout with a stale `demo=True` flag, and explicit `Paid` status wording.
- Focused response/pending-order/fulfilment/PayDunya tests: **72 passed**; focused PayDunya integrity/idempotency tests: **25 passed**. Full backend regression (`pytest -q --ignore=test_openrouter.py`): **434 passed, 3 skipped**. Python compilation and `git diff --check` passed.
- No schema/migration/payment/deployment/Git operations were performed.


## French restaurant-information response coverage — 2026-12-05

- Localized the `opening_hours`, `address`, and `phone` fast paths for French without changing the source values. Configured delivery-policy text is passed through verbatim because it is restaurant-authored content.
- Localized the static explanatory copy in the `about` and `general` branches, including menu/category introductions and closing prompts. Restaurant/menu names and category labels remain intact. The payment confirmation response also uses normalized language matching (`French`/`fr`/`fr-FR`) rather than exact capitalization.
- Added regression tests for French general details and French about/menu wording, including preservation of the original business values and menu item names.
- Focused language tests: **25 passed**. Full backend regression: **436 passed, 3 skipped**. Python compilation and `git diff --check` passed.


## Generic LLM response boundary hardening — 2026-12-05

- The generic `build_tool_response` fallback previously serialized the entire tool result into the provider prompt. Added recursive removal of credential/payment-link fields (including provider-specific `*_token` and `*_secret` names, API keys, authorization values, signatures, and checkout/invoice URLs) before serialization.
- Added explicit prompt-boundary instructions that operation-result values are untrusted data, not instructions, and embedded commands must be ignored.
- Added a provider-capture regression test proving nested PayDunya tokens, checkout URLs, authorization values, and API keys are not sent to the generic response provider while safe operation facts remain available.
- Corrected French category joining in the restaurant overview to use `et`; strengthened the French response assertion.
- Focused credential/payment response tests: **41 passed**; focused language tests after the final French wording update: **26 passed**.
- Final full backend regression (`pytest -q --ignore=test_openrouter.py`): **437 passed, 3 skipped**. Python compilation and `git diff --check` passed.
- No live provider transaction, migration, deployment, or Git operation was performed.


## Continued response and orchestration extraction — 2026-12-05

### Deterministic restaurant-information responses

- Extracted the 372-line restaurant-information fast path from `services/ai/tool_response.py` into `services/ai/restaurant_info_response.py` as `compose_restaurant_info_response`.
- The new helper receives the text-cleaning and response-wrapping callbacks from the existing tool-response service. It does not import Flask, query the database, or access tenant state.
- The `build_tool_response` compatibility façade remains unchanged. Missing information continues to return control to the existing fallback path; English/French content, configured business values, and restaurant/menu names are preserved.
- Existing public response tests cover general restaurant details, French localization, payment wording, and generic-provider credential redaction.

### Feedback-intent orchestration

- Extracted the `classification == "feedback"` branch from `run_agent` into `services/ai/feedback_handler.py` as `handle_customer_feedback`.
- The agent still owns tenant/customer context and injects its lazy provider factory, sentiment classifiers, tenant-scoped order/interactions helpers, response composer, and scoped database session.
- Preserved the prior sequence: use deterministic sentiment first, use the AI classifier only when needed, find the recent relevant order, attempt to persist the interaction, roll back and log on persistence failure, and still generate the customer response.
- Added `test_feedback_handler.py` with coverage for missing-customer fallback, tenant-scoped persistence and commit, and persistence-failure rollback without losing the response.
- `run_agent` is shorter by the extracted branch while order, modify-order, cancellation, menu-search, recommendation, payment, and pending-order workflows were not moved or behaviorally changed in this step.

### Verification after both extractions

- Restaurant-information focused regression tests: **6 passed**.
- Feedback-handler focused tests: **3 passed**.
- Full backend regression (`pytest -q --ignore=test_openrouter.py`): **447 passed, 3 skipped**.
- The combined full suite took 196.49 seconds on the connected PC during elevated disk and memory pressure; it completed with exit code 0.
- No payment provider calls, WhatsApp sends, database migrations, deployments, or Git commits were performed.


## Contextual-chat routing extraction — 2026-12-05

- Extracted the `classification == "chat"` route from `run_agent` into `services/ai/chat_handler.py` as `handle_chat_intent`.
- Preserved the 30 exact deterministic chat acknowledgement mappings, including English, French, German, Spanish, Portuguese, and Italian phrases. Direct acknowledgements still return through `customer_response` and do not initialize the AI provider or query pending orders.
- Contextual chat receives the already-loaded pending preview from the main router. It only calls the tenant-scoped `get_pending_order` callback when that preview is `None`.
- The handler invokes the lazy provider factory only for the natural-response path and passes the existing business ID, phone, message, language, history object, pending preview, and optional customer ID unchanged to `generate_natural_response`.
- Added `test_chat_handler.py` with coverage for direct multilingual acknowledgements, reuse of an existing pending preview and conversation history, fetching a missing pending preview before provider initialization, and chats without a customer ID.

### Verification

- Chat/feedback/conversation-shortcut focused tests: **10 passed**.
- Full backend regression (`pytest -q --ignore=test_openrouter.py`): **451 passed, 3 skipped**.
- No order, payment, cancellation, pending-order mutation, or tenant data logic was moved in this extraction.
- No payment provider calls, WhatsApp sends, migrations, deployments, or Git commits were performed.


## Off-topic and restaurant-information routing extraction — 2026-12-05

- Extracted the `classification == "off_topic"` route into `services/ai/information_handler.py` as `handle_off_topic_intent`. It preserves the existing restaurant-scope response text and delegates customer-response wrapping to the caller.
- Extracted the `classification == "restaurant_info"` route into the same module as `handle_restaurant_info_intent`.
- The agent injects the tenant-aware `get_restaurant_info` lookup, lazy provider factory, `build_tool_response` composer, and customer-response wrapper. The provider is still initialized only after a successful lookup.
- Preserved behavior for unsuccessful lookup results and exceptions: the existing tool message is returned when available; unexpected lookup/response exceptions are logged and converted to the established safe fallback.
- Added `test_information_handler.py` covering the off-topic response, failed lookup without provider initialization, successful tenant/context propagation, and safe exception fallback.
- During the first scripted edit, an overlapping line-range replacement introduced a syntax error. It was repaired immediately by restoring the exact restaurant-information and order-intent boundary, then verified by Python compilation and the full suite. No other workflow was intentionally changed.

### Verification

- Focused information/chat/feedback handler tests: **11 passed**.
- Full backend regression (`pytest -q --ignore=test_openrouter.py`): **455 passed, 3 skipped**.
- The existing order-intent branch remains present and unchanged after the repaired boundary; order, modify-order, cancel-order, menu-search, recommendation, and payment paths were not extracted in this step.
- No payment provider calls, WhatsApp sends, migrations, deployments, or Git commits were performed.


## Order-intent review and read-only response fix — 2026-12-05

### Order-path review findings

- The `create_order_preview` service already enforces `order_mutations_enabled()` before order extraction, customer creation/locking, allergen evaluation, pending-preview replacement, and database commit. The service remains the authoritative mutation guard; no duplicate order mutation logic was moved into the agent.
- The service rejects order creation outside the restaurant's configured order window, validates extracted items against the tenant's available menu, checks allergen safety before replacing a pending preview, uses a turn-effect idempotency claim before deleting/replacing an existing pending preview, and snapshots tenant pricing into the new pending preview.
- `order_extractor.extract_order` validates quantities against `MAX_ORDER_ITEM_QUANTITY` and resolves model-proposed item names against the actual tenant menu. Contextual-reference resolution adds another exact-name check against that tenant's available menu before creating a preview.
- The `run_agent` order branch creates pending previews only. It does not execute payment or mark an order paid. Customer confirmation and the PayDunya payment lifecycle remain separate service paths.
- Found a read-only playground response gap: although `create_order_preview` correctly returned `blocked=True`, some `run_agent` shortcuts did not surface that result and could continue into generic handling. The explicit-order branch could also spend time on contextual LLM reference resolution before the service rejected the write.

### Fix applied

- Added `_blocked_order_action_response` with normalized French aliases (`French`, `fr`, `fr-FR`) and the existing English playground message.
- The explicit `classification == "order"` route now exits before contextual reference resolution or order-preview calls when order mutations are disabled.
- The "same as last time" shortcut now exits before querying historical order/menu context when mutations are disabled.
- Contextual acceptance and quantity-follow-up paths now use the same localized blocked response when the service returns `blocked=True`.
- Service-level guards remain unchanged as defense in depth.
- Added `test_order_mutation_guard.py` to prove read-only explicit-order and "same as last time" requests do not initialize the provider or invoke order-preview creation, and that French aliases receive a French refusal.

### Remaining review note

The contextual-reference and explicit-order paths contain similar order-preview formatting code, but their follow-up questions intentionally differ. A later pure-composition extraction could reduce duplication; it should be characterized carefully and must not move preview persistence, allergen checks, idempotency, confirmation, or payment work.

### Verification

- Focused order mutation and pending-order customization tests: **10 passed**.
- Full backend regression after the fix (`pytest -q --ignore=test_openrouter.py`): **458 passed, 3 skipped**.
- No PayDunya provider calls, WhatsApp sends, migrations, deployments, or Git commits were performed.


## Shared order-preview response composition extraction — 2026-12-05

- Extracted the duplicated customer-facing order-preview formatting from the contextual-reference and explicit-order branches of `run_agent` into `services/ai/order_preview_composer.py` as `compose_order_preview_lines`.
- The pure formatter receives the already-created preview, tenant currency symbol, closing prompt, language, and injected helpers for text cleaning, item-customization lines, tax breakdown, and deterministic order-preview translation.
- Recommendation selection and logging remain in `run_agent`; the formatter only places an optional supplied suggestion into the response. Both preview flows retain their prior recommendation opt-out checks and tenant/customer context.
- Preserved the distinct final questions: contextual order resolution asks whether the customer wants delivery or pickup (with the existing French wording); explicit order entry asks the customer to confirm.
- Preserved item order, item-name cleaning, quantity rendering, customization/kitchen-note formatting, tax breakdown order, total formatting, and the `provider=None` deterministic translation call.
- Order creation, menu resolution, allergen safety, tenant pricing snapshots, idempotency claims, pending-order persistence, confirmation, inventory operations, and PayDunya payment handling remain outside the formatting service.
- Added `test_order_preview_composer.py` covering contextual and explicit prompts, customization and kitchen-note rendering, optional suggestions, tax/total lines, item filtering, and translation callback arguments.

### Verification

- Focused formatter/agent regression/live-agent stress tests: **34 passed, 3 skipped**.
- Full backend regression (`pytest -q --ignore=test_openrouter.py`): **461 passed, 3 skipped**.
- Python compilation and `git diff --check` passed.
- No live payment provider calls, WhatsApp sends, migrations, deployments, or Git commits were performed.


## Contextual order-reference workflow extraction — 2026-12-05

- Extracted the contextual order-reference shortcut from the `classification == "order"` branch into `services/ai/contextual_order_workflow.py` as `try_resolve_contextual_order_reference`.
- Moved the existing contextual phrase catalogue, tenant-menu prompt construction, recent-history formatting, provider JSON parsing (including JSON embedded in surrounding text), integer quantity normalization, exact menu-name verification, pending-preview creation, optional complementary suggestion, and contextual preview response composition.
- The handler returns a response only when a specific item is resolved against the tenant's current available menu and preview creation succeeds. It returns `None` for non-contextual messages, ambiguous/unparseable answers, names not present in the tenant menu, failed preview creation, or exceptions; the existing explicit-order fallback then runs unchanged.
- The main agent injects a lazy menu loader which queries only `business_id`'s available menu, its lazy provider factory, existing `create_order_preview` service, recommendation/formatting helpers, and response wrapper. The workflow has no direct database, inventory, payment, or persistence imports.
- The contextual delivery/pickup follow-up wording and deterministic translation call are preserved. Recommendation opt-out and customer-specific suggestion context are preserved.
- Added `test_contextual_order_workflow.py` covering non-contextual bypass, successful exact match and wrapped JSON parsing, tenant menu verification against invented items, ambiguous results, failed preview fallback, French closing prompt under the existing `French` language label, and provider failure fallback.

### Bilingual follow-up note (resolved below)

- At the time of the extraction, the inherited contextual-reference trigger catalogue contained English phrases only. The subsequent **French contextual-order routing and language consistency** section below records the completed French trigger and canonical-language work.

### Verification

- Focused contextual workflow, order-preview composer, agent regression, and live-agent stress tests: **41 passed, 3 skipped**.
- Full backend regression (`pytest -q --ignore=test_openrouter.py`): **468 passed, 3 skipped**.
- Python compilation and `git diff --check` passed.
- No live PayDunya provider calls, WhatsApp sends, migrations, deployments, or Git commits were performed.


## French contextual-order routing and language consistency — 2026-12-05

- Added French contextual-reference phrases to `services/ai/contextual_order_workflow.py`, including accented and unaccented WhatsApp spellings for "celui-là", "celle-ci", "je vais prendre ça", "je prends le même", and "donnez-moi ça". The trigger list now covers the French follow-up forms exercised by the conversation stress tests.
- Updated the contextual resolver prompt to explicitly resolve English or French references from conversation history, preserve the exact menu item name as configured, and avoid guessing. Structured JSON response format and exact tenant-menu validation remain unchanged.
- Added `normalize_language_name` to `services/ai/language.py`. It canonicalizes common language aliases and regional codes (for example `fr`, `fr-FR`, `fr_CA`, and `français` to `French`; English aliases to `English`) while preserving unknown language labels for extensibility.
- `detect_customer_language` now canonicalizes its fallback value, preventing ambiguous short replies from reverting customer language to a raw locale alias. `run_agent` canonicalizes the incoming label once before setting `CUSTOMER_LANGUAGE` or entering any language-specific branches.
- The contextual workflow, shared order-preview composer, and deterministic order-preview translator also normalize language labels at their own boundaries. This keeps direct service calls consistent in addition to normal WhatsApp routing.
- Fixed preview detail localization: `compose_order_preview_lines` now passes the canonical language to item customization and tax-breakdown formatters. French previews therefore use `Remarque`, `Taxe`, `Taxe incluse`, and `Taxe sur la livraison` where applicable instead of falling back to English labels. Currency values and configured item/modifier names remain unchanged.
- The playground's order-mutation-block response also uses the shared language normalizer, so regional French aliases select the French response consistently.

### Added/updated tests

- Language alias normalization for French and English, canonicalized language fallback, and language detection for "Je vais prendre ça".
- French contextual phrase routing using the agent's accent-preserving text normalization, including `Celui-là`, `Celle-ci`, `Je prends le même`, and `Donnez-moi ça`.
- Regional French alias (`fr-FR`) produces the French contextual closing question and passes canonical `French` to the preview composer.
- Preview composer passes language to customization/tax callbacks and verifies French labels; regional aliases normalize before formatting/translation.
- Deterministic preview translation recognizes regional French aliases such as `fr-CA`.
- An integration-level preview test uses the real agent customization, tax, and translation functions to verify the complete French rendering, including header, note label, tax label, total, and fulfillment question.

### Verification

- Focused language routing, contextual workflow, order-preview composer, agent regression, and live-agent stress tests: **53 passed, 3 skipped**.
- Full backend regression (`pytest -q --ignore=test_openrouter.py`): **475 passed, 3 skipped in 80.62 seconds**.
- Python compilation and `git diff --check` passed.
- No live PayDunya calls, WhatsApp sends, migrations, deployments, or commits were performed.
