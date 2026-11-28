# Recovery audit: `AI-Business-Platform-main`

Date: 2026-11-28
Active project: `/home/kamsi/AI-Business-Platform`
Comparison source: `/home/kamsi/AI-Business-Platform/AI-Business-Platform-main`

## Executive result

The active repository remains the only working source. The duplicate folder is not safe to merge wholesale: the two copies have materially different application, model, payment, and WhatsApp implementations.

A read-only file comparison found:

- Active backend tree: 235 files in the comparison scan.
- Duplicate backend tree: 123 files.
- Shared relative paths: 99.
- Byte-identical shared files: 50.
- Different shared files: 49.
- The duplicate also contains unique services and tests not present in the active backend.

These are filesystem counts, not counts of production Python modules; the active tree includes environment files, backups, reports, and historical artifacts.

## High-value recovery candidates

### 1. Durable WhatsApp processing leases

Candidate files:

- `AI-Business-Platform-main/backend/services/whatsapp_lease.py`
- `AI-Business-Platform-main/backend/test_whatsapp_message_lease.py`
- `AI-Business-Platform-main/backend/upgrade_whatsapp_message_lease_schema.py`

The duplicate implements database-backed ownership tokens, expiring leases, heartbeat refresh, atomic compare-and-set claims, and conditional terminal writes. Its tests cover competing processes, expired leases, stale owners, attempt counting, and webhook redispatch.

**Compatibility blocker:** the duplicate model and migration target a table named `whatsapp_messages`; the active application uses `whatsapp_message` and already has a separate persisted-reply/outbox lifecycle. The lease service cannot be copied or its migration run unchanged. Porting requires adapting the schema and making owner tokens flow through the active worker, retry, completion, and failure paths.

**Recommendation:** high-value Phase 1 recovery candidate. Port only after a design pass against the active outbox lifecycle and after tests prove that an old worker cannot overwrite a newer owner or mark a failed delivery complete.

### 2. Turn-level business-effect idempotency

Candidate files:

- `AI-Business-Platform-main/backend/models/turn_effect.py`
- `AI-Business-Platform-main/backend/services/turn_idempotency.py`
- `AI-Business-Platform-main/backend/test_turn_level_idempotency.py`
- `AI-Business-Platform-main/backend/upgrade_turn_effect_schema.py`

The duplicate implements a unique `(message_id, effect_key)` ledger so additive order-preview and order-item effects can be committed atomically with their idempotency record. Its test suite covers replayed messages, distinct messages, concurrent claims, pending-order modifications, conversation deduplication, and preservation of non-WhatsApp call sites.

**Compatibility blocker:** the active `Conversation` model has an indexed but non-unique `whatsapp_message_id`; the duplicate migration adds a unique constraint after adding that column. Existing duplicate conversation rows must be audited and reconciled before such a constraint can be introduced. The active order tools also do not yet carry an inbound turn identity through every mutation boundary.

**Recommendation:** high-value Phase 1/4 candidate. First map every additive mutation and its transaction boundary; then port the ledger with a guarded migration and tests on the active schema. Do not add the unique conversation constraint until existing rows have been checked for duplicates.

### 3. Authoritative French/English turn-language state

Candidate files:

- `AI-Business-Platform-main/backend/services/language_state.py`
- `AI-Business-Platform-main/backend/services/voice_style.py`
- Related language and voice-style tests in the duplicate tree.

The duplicate separates persisted customer preference from per-turn language and response language, and represents French/English code-switching as a first-class state. This is more expressive than the active backend's single-language `detect_customer_language()` result.

**Compatibility blocker:** active prompt building, classification, transcription, response translation, and customer preference persistence currently consume the active language representation. Replacing only the detector would create mismatched interfaces and could change existing customer-facing behavior.

**Recommendation:** evaluate as a Phase 2/5 improvement using a bilingual conversation corpus. Port as a coordinated interface change, not as a file copy.

### 4. Text-to-speech pipeline

Candidate files:

- `AI-Business-Platform-main/backend/services/ai/tts_service.py`
- `AI-Business-Platform-main/backend/services/voice_style.py`
- `AI-Business-Platform-main/backend/test_voice_chatterbox.py`

The duplicate contains provider-independent TTS with Chatterbox/Piper/OpenAI fallback, code-switch segmentation, and conversion to WhatsApp-compatible OGG/Opus using ffmpeg. It also explicitly avoids cloning a customer's voice.

**Compatibility blocker:** the active application currently has inbound audio transcription, not a complete outbound voice-note feature. TTS model dependencies, reference voice assets, ffmpeg/libopus, storage, cleanup, and delivery integration are not configured in the active project.

**Recommendation:** retain as a Phase 8/9 candidate. Do not add heavyweight model dependencies or ship voice output until the product flow, consent, hosting resources, and WhatsApp media requirements are verified.

### 5. Other duplicate-only modules

The duplicate also contains additional multimodal, provider-resilience, turn-idempotency, and migration tests. These should be reviewed individually against active functionality. A filename alone is not evidence that its implementation is newer or safer.

## Active backend findings relevant to the comparison

- Active WhatsApp messages use a singular `whatsapp_message` table and persist response text before delivery.
- Failed outbound sends retain `delivery_pending` and retry the saved response without rerunning the AI agent.
- A worker abandoned before persisting a response is moved to `needs_review` rather than automatically replayed, to avoid repeating an uncertain order mutation.
- The active code does not currently use the duplicate's heartbeat lease or per-turn effect ledger.
- The active language layer is single-language per response; a full mixed-language turn model is not integrated.
- The active voice-note path receives/transcribes audio; the duplicate TTS pipeline is not wired into outbound WhatsApp.

## Decision log

- No duplicate files were copied into the active source tree.
- No duplicate migration was run.
- No database schema or data was changed by this comparison.
- No branch was merged, reset, or force-pushed.
- The duplicate remains preserved until each recovery candidate has a compatibility plan and active-tree regression coverage.

## Next review order

1. Port/adapt durable WhatsApp lease ownership if it can coexist cleanly with the active response outbox.
2. Map and port turn-effect idempotency for additive order mutations.
3. Evaluate the language-state module against realistic French/English code-switching conversations.
4. Treat outbound TTS as a separate later voice feature, not as part of inbound voice-note readiness.
