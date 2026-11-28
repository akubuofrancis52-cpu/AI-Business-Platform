# AI-Business-Platform — Consolidated Development & Audit Bundle

**Audit date:** 27 November 2026
**Repository:** `/home/kamsi/AI-Business-Platform`
**Active roadmap:** Five phases — reliability, conversation state, recommendations, ordering journey, bilingual/media/production hardening.
**Status:** Code phases implemented and regression-tested; staging schema migrated and staging server restarted. Live WhatsApp activation remains intentionally pending.

---

## 1. Executive summary

The five-phase agent-hardening roadmap has been implemented in the working tree. The final local verification run completed with **114 passed, 1 skipped, 21 warnings**. Python compilation passed and `git diff --check` passed.

The approved staging database was verified by endpoint, database name, and database role before migration. Six guarded, additive migrations completed. The staging app was restarted and returned **HTTP 200** on port 5001. A POST to the WhatsApp webhook returned **HTTP 401**, which is the expected fail-closed result while the backend App Secret is absent from the staging/local environment files.

The old WhatsApp token and phone-number ID were blanked in both local `.env` files so the old credentials cannot be used accidentally by local development. This does **not** revoke the token at Meta and does not remove historical copies from Git history.

No production database was migrated. No real PayDunya payment was simulated. No commit, push, or Git history rewrite was performed.

## 2. Guardrails preserved

- Multi-tenant restaurant configuration remains data-driven; menu items, prices, currency, tax, branding, and WhatsApp business settings are not hardcoded per restaurant.
- Tenant boundaries are enforced for customer identity, preferences, menu lookup, recommendations, and order operations.
- PayDunya remains a real payment integration. An order is not considered paid merely because an invoice was created or a customer returned from checkout; provider confirmation/IPN remains authoritative.
- Staging blocks live PayDunya, WhatsApp, and n8n credentials.
- Test execution is fail-closed and isolated from production/staging databases.
- Existing dirty worktree changes and backups were preserved. Nothing was reset or bulk-staged.

## 3. Phase-by-phase audit

### Phase 1 — Reliability, webhook security, message lifecycle

**Implemented**
- WhatsApp webhook GET verification has no insecure default verify token.
- POST webhook requests validate `X-Hub-Signature-256` using the Meta App Secret and constant-time comparison.
- Missing App Secret or invalid signature is rejected before processing.
- Raw webhook payloads and customer media/transcript content are not written to routine logs.
- Contact names are resolved per incoming message; missing Meta contact profiles use a safe fallback.
- Unsupported message types are recorded as ignored.
- Queue submission and database claim failures are surfaced as retryable failures.
- WhatsApp responses are persisted before delivery. Duplicate webhook retries use the saved response rather than rerunning the AI agent.
- Delivery uses a database lease, bounded retries, and explicit `delivery_pending`, `delivering`, `completed`, and `needs_review` states.
- Ambiguous processing failures are not blindly replayed where an order mutation may already have occurred.
- Media downloads validate trusted Meta hosts, MIME types, content length, and streamed size. Audio temporary files are cleaned up.
- Customer creation uses `get_or_create_customer`, tenant-scoped identity, a database uniqueness constraint on `(business_id, phone)`, and savepoint recovery for concurrent creators.

**Tests / evidence**
- Webhook signature, routing, duplicate processing, delivery retry, lease recovery, media security, temp-file cleanup, and customer tenant-isolation tests are present.
- The dedicated customer service regression test verifies idempotent creation within a restaurant and separate identities across restaurants.

**Staging**
- Customer unique index and WhatsApp outbox columns were applied to the approved staging DB.
- The one-shot retry worker is present and is gated to production with an explicit enable flag; it is not running in staging.

**Remaining external dependency**
- No live Meta end-to-end message was sent because the WhatsApp phone number is not ready. The old token is treated as unusable.

### Phase 2 — Conversation state and reference resolution

**Implemented**
- Short acceptance phrases such as “ok je prends” and “I'll take that” are recognized only as explicit contextual acceptance.
- Generic acknowledgements such as “ok”, “yes”, and “ça marche” do not silently select a recommended item.
- A recent assistant offer is resolved only when exactly one available menu item matches. Multiple candidate items are not guessed.
- Contextual acceptance is routed through the normal order-preview path; existing pending-order confirmation is handled earlier.
- Offer quantity parsing uses the same 1–1000 bound as order extraction and execution. Zero and excessive quantities are rejected instead of silently becoming quantity one.
- Customer memory and preferences are scoped by both customer and business.

**Tests / evidence**
- Regression coverage checks explicit acceptance, ambiguous offers, generic acknowledgements, quantity retention, quantity rejection, and tenant-scoped memory.

### Phase 3 — Grounded recommendations and menu intelligence

**Implemented**
- Menu search and recommendation retrieval are scoped to the current business.
- Recommendations filter manually unavailable items and inventory-unavailable items.
- Customer preferences can influence ranking, while explicit dislikes exclude items from unsolicited recommendations.
- A direct customer query retains priority over preference memory.
- Customer-facing recommendation responses are built from returned menu facts only.
- The agent does not invent popularity or best-seller claims without verified sales data.
- Recommendation prices use the restaurant's configured currency.

**Tests / evidence**
- Recommendation evaluation checks customer preference ranking, explicit dislikes, live stock filtering, and tenant-safe preference handling.
- Regression tests check category search routing, grounded popularity wording, and tenant currency.

### Phase 4 — Ordering journey and order integrity

**Implemented**
- Menu add-ons/modifiers are tenant-configured and validated against that restaurant's menu item configuration.
- Order lines persist base price, modifier details, and kitchen instructions.
- Different customized versions of the same menu item remain distinct order lines.
- Ambiguous edits to multiple customized variants are rejected rather than applied to the wrong line.
- Quantity validation is consistent across fast extraction, LLM extraction, pending-order edits, active-order actions, and confirmation paths; accepted range is 1–1000.
- Invalid prices and unconfigured modifiers are rejected safely.
- Order confirmation is protected by pending-order identity/idempotency constraints.
- Order pricing snapshots preserve tax and currency context so later restaurant setting changes do not silently reprice historical orders.
- Inventory reservation/consumption/release is integrated with order lifecycle handling.
- PayDunya payment integrity remains separate from order fulfillment; provider confirmation/IPN is required before an order is treated as paid.

**Tests / evidence**
- Modifier tests cover configured add-ons, invalid add-ons, customized line variants, tenant-scoped modifier prompts, and quantity validation.
- Order confirmation tests cover duplicate confirmation and uniqueness-conflict recovery.
- Pricing, currency, inventory, and PayDunya integrity tests are included.

### Phase 5 — Bilingual behavior, voice/image media, production hardening

**Implemented**
- French and English are first-class response languages, with conservative short-message handling and language switching for meaningful text.
- Mixed Francophone/English slang is handled without letting a single borrowed greeting override a clearly English sentence.
- Isolated menu vocabulary does not force an unintended language switch.
- WhatsApp audio uses the existing Groq transcription path. Temporary audio files are removed even after failures.
- WhatsApp image handling passes bounded visual context to the agent and instructs the vision provider not to guess ingredients, price, freshness, safety, or customer emotion.
- Media host, MIME, size, and streaming validation is in place.
- A shadowed unused OpenAI transcription import was removed; the active Groq path remains unchanged.

**Tests / evidence**
- New language-routing tests cover French/English switching, mixed-language slang, ambiguous acknowledgements, and menu-only text.
- Media tests cover trusted Meta media URLs, rejection of untrusted hosts, streamed size limits, and temporary-file cleanup.

**External validation still pending**
- No real WhatsApp phone-number test, live audio transcription, or live image-provider call was performed in this run. Those require a ready phone number and provider credentials.

## 4. Test and static-check results

| Check | Result |
|---|---:|
| Full pytest suite | **114 passed, 1 skipped** |
| Warnings | 21 |
| Python compileall | Passed |
| `git diff --check` | Passed |
| Staging home route | HTTP 200 |
| Staging WhatsApp POST without configured App Secret | HTTP 401 (expected fail-closed behavior) |

The single skipped test is an external-provider integration test. The 21 warnings are primarily SQLAlchemy deprecations (`Query.get()` and `datetime.utcnow()`); they did not fail the suite.

## 5. Staging database migrations

Before writing, the staging database was checked using its exact approved endpoint, database, and role. The customer table had **zero duplicate (business_id, phone) groups**, so the unique identity index could be applied without deleting or merging customer data.

The following guarded migrations completed successfully:

1. `add_menu_customizations` — added `menu.modifiers_json` and `order_item.base_price`, `order_item.modifiers_json`, `order_item.special_instructions`.
2. `add_customer_business_phone_unique` — created `uq_customer_business_phone`.
3. `add_order_pricing_snapshot` — added tax/currency snapshot columns to `order` and `pending_order`.
4. `add_payment_checkout_url` — added `payment.checkout_url`.
5. `add_pending_order_id` — verified the column and unique index already existed; migration completed idempotently.
6. `add_whatsapp_message_outbox` — added `response_text`, `delivery_attempts`, `last_error`, and `processing_started_at`.

The staging launcher now exposes guarded flags for payment checkout URL and pending-order ID migrations as well.

After migration, the old staging server was stopped and the updated staging server was started. It reported the expected staging database identity, with PayDunya, WhatsApp, and n8n outbound credentials unavailable. The local staging root returned HTTP 200.

## 6. Credential and WhatsApp activation status

- The previous WhatsApp token is blanked in local `.env` and `.env.staging`. The phone-number ID is also blanked.
- Staging additionally blanks outbound WhatsApp and PayDunya credentials before importing the app.
- This is a local safety measure, **not proof that Meta revoked the old token**. The token was previously found in historical Git commits. Rotation/revocation at Meta is still required before any real deployment.
- The backend `.env` and `.env.staging` files did **not** contain `WHATSAPP_APP_SECRET` when checked. If the App Secret was entered only in Meta's dashboard, the backend cannot use it. Add it to the appropriate local/deployment secret store when activating the webhook; do not paste it into chat.
- Because the App Secret is absent in the current staging environment, the observed HTTP 401 for POST webhook is expected and correct.
- The WhatsApp phone number is not connected yet. No live Meta message test is claimed.

## 7. Historical audits retained

The bundle retains the original audit/source artifacts that were already in the project root:
- `agent_audit.txt` and its six `agent_audit_part_*` chunks.
- `agent_router_audit.txt` and its three `agent_router_audit_part_*` chunks.
- `agent_hardening_source.txt`.
- `agent_core_only.txt`, `critical_agent_code.txt`, and `critical_core.txt`.

Historical project audit notes recovered from earlier work:
- An earlier 47-order benchmark improved from 5.4374 seconds to 0.6085 seconds (88.8% faster).
- A dashboard audit recorded 736 customers, 47 orders, and 11 menu items; SQL aggregate optimization was applied and compilation passed, but the follow-up benchmark was not completed in that audit.
- A separate October staging migration verification recorded PostgreSQL 18, five migration checks, an idempotent legacy upgrade, 750 full-suite tests passing with three skipped, and no production DB writes. This is historical evidence, not the current test count.

## 8. Deferred backlog and remaining risks

These are not represented as completed:

1. **Meta credential lifecycle:** revoke/rotate the exposed token at Meta and remove historical copies through a separately approved Git-history rewrite. No history rewrite or force-push was done.
2. **App Secret deployment:** add `WHATSAPP_APP_SECRET` to the backend's staging/production secret stores. Keep it out of chat and source control.
3. **Phone-number onboarding:** connect and verify the restaurant's WhatsApp phone number, then run signed webhook and real delivery tests.
4. **Delivery operations:** schedule the one-shot reply retry worker in production after credentials and deployment policy are ready.
5. **Provider E2E:** perform real Groq transcription and image-provider tests with approved credentials.
6. **Warning cleanup:** replace legacy SQLAlchemy `Query.get()` calls and `datetime.utcnow()` defaults with current APIs/timezone-aware timestamps.
7. **Large-file maintainability:** `services/ai/agent.py` remains a large module; split it incrementally only with regression coverage.
8. **Broader SaaS roadmap:** older planning also listed onboarding/operations dashboard, CRM and analytics/copilot, campaigns/reorder, multichannel expansion, roles/locations/subscriptions, and a command center. Those are a separate platform expansion backlog, not part of the current five-phase agent-hardening scope.

## 9. Git and deployment state

- Working tree contains substantial pre-existing user changes and backup/source artifacts. They were preserved.
- No reset, clean, bulk stage, commit, push, or force-push was performed.
- Production database and production server were not changed.
- Staging database migrations were applied only after identity validation and duplicate checks.
- Staging server is running locally at `http://127.0.0.1:5001`.

## 10. Included original artifacts

The ZIP contains this report plus the existing audit/source files listed in Section 7. Treat the consolidated report as the current findings summary and the retained source artifacts as supporting historical material; some are code snapshots rather than standalone audit conclusions.
