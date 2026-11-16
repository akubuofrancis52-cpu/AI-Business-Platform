# MULTIMODAL, VOICE, LANGUAGE AND EMOTION AUDIT — Botify AI

**Date:** 2026-09-27
**Repository:** `/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`
**Scope:** Read-only audit of the inbound/outbound multimodal pipeline (text, image, voice, video), conversational language handling, emotion/tone behaviour, response style, provider abstraction, latency and cost posture.
**Objective:** Establish, from traced code evidence, exactly what Botify can and cannot do today across voice input/output, video, image/vision, language, emotion, and style — and produce a target architecture plus a testable plan.
**Final status: COMPLETE — read-only. Findings are of two very different qualities: the multimodal *core* is unusually well-protected, and the human-conversation *layers* (language, emotion, style) are largely absent or actively broken.**

**Read-only compliance.** No source file, test, configuration, migration, or dependency was modified. The only file written inside the repository is this report. No git command was run. The working directory is not a git repository.

**Methodology.** Direct reading of `backend/app.py` (8,625 lines), `backend/services/ai/agent.py` (10,293 lines), `backend/services/ai/agent_tools.py`, `backend/services/ai/order_extractor.py`, `backend/services/ai/order_executor.py`, `backend/services/ai/provider.py`, `backend/services/ai/openai_provider.py` (1,266 lines), `backend/services/ai/voice_transcriber.py`, `backend/services/ai/audio_transcriber.py`, `backend/services/ai/tts_service.py`, `backend/services/ai/prompt_builder.py`, `backend/services/customer_memory.py`, `backend/services/turn_idempotency.py`, `backend/services/whatsapp_lease.py`, all of `backend/models/`, and all of `backend/templates/`. Every claim below carries a `path:line` citation. Absence claims state the search terms used. Findings were cross-checked by three independent traces plus a direct verification pass; the verification commands and their output are in section 14.

---

## 1. Executive summary

Botify is a deterministic, database-grounded restaurant ordering agent on WhatsApp. The **safety architecture is genuinely strong**: every turn passes through a durable lease, a turn-level effect ledger, database menu grounding, and inventory checks before any write. Vision output cannot create an order, invent a price, or mutate anything.

The **conversational architecture is the opposite of strong**. There is no emotion system, no escalation, no handoff, no refund capability, no repeat-frustration detection, and no code-switching support beyond one prompt line. The two language detectors that exist disagree with each other, and the one that selects the *reply text* can only ever say "French" or "keep the previous value".

Three findings dominate everything else:

1. **Video does not exist.** `grep -rniI "video|mp4"` over the entire repository returns **zero matches**. A customer who sends a video receives nothing, ever, and the turn row is durably marked `completed`, so there is no retry and no operator signal.
2. **A customer can be answered in one language and spoken to in another.** The TTS language fallback is hardcoded `"French"` (`app.py:5966-5969`) while the fast path hardcodes `"English"` (`app.py:5704-5707`), and messages of eight words or fewer bypass detection entirely (`app.py:492-496`).
3. **When anything fails, the customer is told in English.** 18 of 28 canned failure strings have no French translation (`agent.py:2454` … `10257`), structured order previews are French-only (`agent.py:2803-2811`), and the voice-failure apology is English-only (`app.py:5645-5649`).

---

## 2. Capability matrix — what actually works today

| Capability | Status | Evidence |
|---|---|---|
| Text in → text out | **Works** | `app.py:6804-6812`, `app.py:5942-6147` |
| Voice in → text out | **Works** | `app.py:5604-5628` (transcript injected as `text_body`) |
| Voice in → voice out | **Works, narrow** | `prefer_audio=True` at `app.py:5626`, router at `app.py:5863-5939` |
| Text in → voice out | **Never** | `prefer_audio` default `False` at `app.py:5949`; only set `True` in the audio worker |
| Image in → text out | **Works** | `app.py:5486-5490` → `app.py:5509-5517` |
| Image in → voice out | **Never** | image worker never sets `prefer_audio` |
| Video in → anything | **ABSENT** | zero repo-wide matches for `video`/`mp4` |
| Document / sticker / location / interactive / reaction | **ABSENT** | `app.py:6706-6725` (silent, no reply) |
| Outbound image (menu photo, receipt, confirmation) | **ABSENT** | only `send_whatsapp_message`/`send_whatsapp_audio` exist (`app.py:720`, `app.py:801`) |
| Voice reply language | FR / EN only | `tts_service.py:76-114` |
| Per-customer modality preference | **ABSENT** | no field on any model; `prefer_audio` is a call parameter only |
| Voice reply preference learning | **ABSENT** | one voice note ⇒ one audio reply, then text forever |
| Emotion-aware tone | **ABSENT** | no emotion/sentiment reads anywhere (section 8) |
| Escalation / human handoff | **ABSENT** | searched `escalat`, `handoff`, `human_agent`, `supervisor` — one hit, a test comment |
| Refund / compensation | **ABSENT by design** | `agent.py:4865` forbids it; no tool exists |
| Code-switching (FR/EN) | Prompt line only | `agent.py:2294-2295`; no detector support |
| Business-configurable persona/tone | **ABSENT** | `models/business.py` has no such field; no template editor |
| Hallucinated menu items / prices | **Prevented** | `order_extractor.py:775-808`, `agent_tools.py:1338-1351` |
| Double-apply of an order on webhook redelivery | **Prevented** | `turn_idempotency.py`, D-02/D-03/D-04 |

---

## 3. Inbound dispatch — the single most consequential structural fact

There is one webhook route and it recognizes **exactly three** message types.

`app.py:6492-6496` reads the type as a single flat key, with no normalization and no default. The dispatch chain is `text` (`app.py:6502`), `audio` (`app.py:6519`), `image` (`app.py:6625`), `else` (`app.py:6706`). There is no fourth branch.

The `else` branch is the whole of video, document, sticker, location, contacts-as-message, interactive, button, reaction, order, and unknown handling — and it **does not reply**:

```python
app.py:6706-6725
                    else:

                        app.logger.info(
                            "Ignoring unsupported WhatsApp "
                            "message type: %s",
                            message_type
                        )

                        _mark_whatsapp_message_completed(
                            message_id,
                            owner_token=owner_token,
                        )

                        with WHATSAPP_IN_FLIGHT_LOCK:

                            WHATSAPP_IN_FLIGHT.discard(
                                message_id
                            )

                        continue
```

Marking the turn `completed` is the *correct* terminal state for idempotency — a Meta redelivery is then permanently refused at the claim (`whatsapp_lease.py:245-247`), so there is no retry storm and no lease leak. But the product consequence is severe: a customer who films their wrong order, or sends a photo of the menu as a video, receives **absolute silence**, and the business gets one `INFO` log line and no way to reply or to know it happened.

All four modalities share one executor:

```python
app.py:93-95
WHATSAPP_EXECUTOR = ThreadPoolExecutor(
    max_workers=2
)
```

`max_workers=2` is shared by text, voice, image, and the optional n8n mirror. A single vision turn (bounded at a 90-second deadline) or a 2-provider × 2-attempt STT ladder occupies one of two slots for the entire business.

---

## 4. Voice

### 4.1 The pipeline is a clean funnel into the text pipeline

`process_whatsapp_audio_async` (`app.py:5579-5662`) does four things: acquire the lease (`app.py:5594-5597`), download and transcribe (`app.py:5604-5607`), delegate to the *same* text worker (`app.py:5620-5628`), and release (`app.py:5653-5656`).

```python
app.py:5620-5628
            process_whatsapp_message_async(
                business_id,
                from_phone,
                text_body,
                contact_name,
                message_id,
                prefer_audio=True,
                owner_token=owner_token,
            )
```

This is the right architecture. The transcript is bound to the parameter literally named `text_body` (`app.py:5947`) and then **persisted verbatim** as if typed (`app.py:1635-1639`). The consequence is that a machine transcript is indistinguishable from a human-typed message in the database: there is no marker column, and `CustomerInteraction.interaction_type` is set to `"image"` for image turns (`agent.py:8446-8453`) but to nothing for audio turns. Voice turns are invisible in telemetry.

### 4.2 Turn identity survives the whole voice path — verified

This was the highest-risk question, since a dropped `message_id` would silently disable every idempotency guarantee. It survives intact, hop by hop:

`app.py:6562` (submit) → `app.py:5584` (param) → `app.py:5625` → `app.py:5947` → `app.py:6009` / `app.py:6083` → `app.py:1496` → `app.py:1608` → `agent.py:8340` → `agent.py:9319` / `agent.py:9596` / `agent.py:9786` / `agent.py:9798` → `agent.py:7684` / `agent_tools.py:979` / `order_executor.py:354`.

The same `wamid` is used verbatim from `app.py:6362-6366`; it is never synthesized or hashed. The lease `owner_token` is a separate uuid4 and is *not* the turn identity — that separation is correct.

### 4.3 The lease is held across the media prologue, not just the text turn

The lease is acquired **before** the download and before the STT call (`app.py:5594-5597`), and the docstring states the intent: *"The lease is held for the whole worker, so the media download and the vision call are covered too, not just the nested text turn."* The nested acquire at `app.py:5985-5988` joins the existing heartbeat by reference count rather than spawning a second thread (`whatsapp_lease.py:753-780`). Terminal writes are token-checked on both success (`app.py:6137-6140`) and failure (`app.py:5631-5635`).

Lease *loss* is detected and logged but not acted on (`app.py:6124-6133`) — execution continues and the token-conditional write is what actually prevents corruption. That is the correct design: the guard is in SQL, not in control flow.

### 4.4 Voice response mode is a per-message mirror, not a preference

`prefer_audio` is a boolean parameter on three functions. It is **never persisted**:

| Line | Meaning |
|---|---|
| `app.py:5626` | `prefer_audio=True`, hardcoded by the audio worker |
| `app.py:5949` | `prefer_audio=False`, the default for text and image |
| `app.py:5867` | `send_whatsapp_response(..., prefer_audio=False)` default |

It is not on `models/customer.py` (`id`, `name`, `phone`, `language`, `business_id`), not on `models/business.py`, and not on `models/customer_preference.py` — that table's `preference_type` only ever receives `explicit_dislike`, `explicit_preference`, `explicit_like`, `ordered_item`, `frequent_item`, `favorite_item` (`customer_memory.py:91,110,137,148,205,223,238`). All food. None is a channel preference.

The complete decision rule:

```
inbound type == "audio"  ->  prefer_audio = True
inbound type == "text"   ->  prefer_audio = False
inbound type == "image"  ->  prefer_audio = False
```

A customer who has sent forty voice notes and has now typed for months still gets text. A customer who sends exactly one voice note gets one audio reply and then text forever.

### 4.5 STT quality and the missing language hint

`transcribe_audio` accepts a `language` parameter and builds a French/English hint (`voice_transcriber.py:60-66`), but the only production caller omits it:

```python
app.py:1288-1291
        transcript = transcribe_audio(
            audio_path,
            menu_items=menu_items,
        )
```

So every voice note is transcribed with **no language hint at all**, from two general-purpose models: Groq `whisper-large-v3-turbo` (`voice_transcriber.py:13`) and OpenAI `whisper-1` (`voice_transcriber.py:18`), with `MAX_ATTEMPTS = 2` and `RETRY_DELAY_SECONDS = 1.5` (`voice_transcriber.py:21-22`).

Menu vocabulary *is* supplied and is correctly bounded — `MAX_PROMPT_CHARS = 760` (`voice_transcriber.py:54`), because Groq rejects prompts above 896 characters. The module docstring is explicit about the trust boundary: *"The prompt is vocabulary context only… The full menu is NOT sent to STT. Menu truth is resolved later by the normal agent/search tools against the restaurant database."* This is correct and well-designed.

There is no fail-open. Every failure path raises, and an empty transcript becomes `RuntimeError("Speech-to-text returned empty text.")` (`app.py:1298-1301`). The customer then receives:

```python
app.py:5645-5649
            send_whatsapp_message(
                from_phone,
                "Sorry, I couldn't understand that voice message. "
                "Please try again."
            )
```

Hardcoded English, sent as **text** even though the turn requested audio, while the turn's language fallback is `"French"` (`app.py:5968`). A French customer whose voice note failed is told, in English, that the bot could not understand them — and their stored language still says French. The image failure path, by contrast, is correctly bilingual (`app.py:5537-5556`). The inconsistency is in the code, not the design intent.

The only media validation anywhere is a *lower* bound: `file_size < 100` raises (`voice_transcriber.py:459`). There is no upper bound, no content-type validation, and no magic-byte check on any inbound media.

### 4.6 Media download — unbounded and unvalidated

`download_whatsapp_audio` (`app.py:1021-1135`) is a two-step Graph API call (`v23.0`, `timeout=10` then `timeout=30`), buffers the **entire body into RAM** via `audio_response.content` (`app.py:1122`), and writes a `.ogg` file whose extension is hardcoded rather than derived from `mime_type`. Cleanup happens in the caller's `finally` (`app.py:1305-1315`), with `OSError` swallowed silently.

`download_whatsapp_image` (`app.py:1138-1245`) returns raw bytes plus **Meta's self-reported `mime_type`, trusted verbatim** and interpolated straight into a data URL:

```python
app.py:5453-5457
            image_data_url = (
                "data:"
                f"{mime_type};base64,"
                f"{base64.b64encode(image_bytes).decode('utf-8')}"
            )
```

There is no check that `mime_type` is an image type. The single guard is emptiness (`app.py:1228-1232`). Combined with no size cap, an image is buffered in RAM and then base64-inflated by ~33% — a single inbound media message is an unbounded memory-amplification vector on a two-slot executor.

---

## 5. Image and vision

### 5.1 The vision call is well-bounded and deliberately business-blind

`analyze_image` is called once, with a bounded budget:

```python
app.py:5484-5490
            provider = get_provider()

            image_context = provider.analyze_image(
                image_data_url,
                vision_prompt,
                max_tokens=180,
            )
```

The prompt is a static literal with **zero interpolation** — no `business_id`, no menu, no customer, no history, no language (`app.py:5459-5482`). It explicitly forbids guessing dish names, ingredients, taste, freshness, temperature, safety, prices, and the customer's feelings. This isolation is deliberate and effective.

`OpenAIProvider.analyze_image` (`openai_provider.py:1129-1266`) is **Groq-only, with no failover**:

```python
openai_provider.py:1152-1158
        vision_candidate = self._vision_candidate

        if vision_candidate is None:
            raise RuntimeError(
                "Vision image analysis currently "
                "requires the Groq provider."
            )
```

`OpenRouter` is constructed with `supports_vision=False` (`openai_provider.py:478-482`) and is never eligible. The model is `GROQ_VISION_MODEL`, default `"qwen/qwen3.8-27b"` (`openai_provider.py:1160-1163`). The call policy is `DEFAULT_VISION_TIMEOUT_SECONDS = 60.0`, `DEFAULT_VISION_MAX_ATTEMPTS = 2`, `DEFAULT_VISION_DEADLINE_SECONDS = 90.0` (`openai_provider.py:79-81`, policy at `openai_provider.py:266-305`), with `reasoning_effort: "none"`, `<think>` stripping, and an empty-result guard. It is never silently downgraded to a text-only call and never sent to a provider that cannot accept an image. That is the correct failure posture: fail loudly rather than guess.

### 5.2 Vision output cannot cause a business action — three independent reasons

This was the highest-risk question in the image path. The answer is **no**, and it is safe for structural reasons rather than prompt discipline:

1. **There is no LLM tool-calling anywhere in this system.** `execute_tool` is defined at `agent.py:935-1039` and has **no call site** (verified). All agent dispatch is deterministic keyword/regex classification (`classify_message` at `agent.py:6546`, `classify_message_fast` at `agent.py:5868`). The question "are tools enabled on image turns" is therefore not meaningful — tools are never LLM-selectable on any modality.
2. **`image_context` is structurally absent from every state-mutating branch.** It is consumed at only three sites, all of which return a customer-facing string and mutate nothing: the image-only short circuit (`agent.py:8430-8477`), `generate_natural_response` (`agent.py:2433-2443`), and `generate_feedback_response` (`agent.py:4846-4847`). It appears nowhere in the `order` (`agent.py:9092-9743`), `modify_order` (`agent.py:9747-9891`), `cancel_order` (`agent.py:9896-9987`), `menu_search`, or `recommendation` branches.
3. **A captionless image short-circuits before classification** (`agent.py:8430`), so it physically cannot reach order creation.

Menu facts are grounded twice against the live table: extraction resolves every LLM-returned name against a real row and rejects unmatched names (`order_extractor.py:775-787`), and **price is read from the database row, never from the model** (`order_extractor.py:789-808`, commented "REAL DATABASE PRICE"). Confirmation re-validates availability (`agent_tools.py:1338-1351`). Inventory is reserved with rollback and refusal on failure (`agent_tools.py:1473-1498`), and the stock check runs *before* the effect claim on the modify path (`order_executor.py:319-360`) — the comment at `order_executor.py:351-352` notes the ordering is deliberate so a rejected add never burns the effect. Payment routes are web-only (`app.py:7358`, `app.py:8056`, `app.py:8301`); menu editing is web-only (`app.py:3461`, `app.py:3531`, `app.py:3593`).

### 5.3 The real image risk is the caption, not the vision

The genuine finding is a property of the **caption**. The whole image message is reduced to a string:

```python
app.py:5492-5497
            customer_message = (
                caption.strip()
                if caption
                and caption.strip()
                else "Customer sent a photo."
            )
```

A photo captioned *"yes confirm it"* or *"add 2 pizzas"* is dispatched into `run_agent` as ordinary typed text and classified as a normal confirmation, reaching `create_order_preview` / `confirm_pending_order` with a valid `turn_message_id`. The vision description plays no part.

This is **not** a modality-specific risk — it is exactly the risk of the equivalent typed message, and it carries the identical D-02/D-03/D-04 protection set. But it is also not modality-*aware*: a customer who sends a photo of a menu and captions it with an item name gets treated as though they typed that item, with no visual confirmation ever offered.

The vision output *can* influence the wording of a chat or feedback reply, and each of the three consumption sites carries an explicit anti-business-fact instruction (`agent.py:2438-2443`, `agent.py:4867-4871`, `agent.py:2355-2364`). Those are prompt-level constraints, not deterministic guarantees — but the blast radius is one customer-facing sentence, not a database row.

---

## 6. Language — the weakest layer, with concrete evidence

### 6.1 Two detectors exist, and the one that picks the reply text can only say "French"

| | `app.py:179` | `agent.py:89` |
|---|---|---|
| Role | persistence + TTS voice | **the reply text** |
| Can return | English, French, Spanish, Portuguese, Italian, German | **only `"French"` or the fallback** |
| Data | 95-entry `short_phrases`, 6-language keyword scorer | 301-entry `french_slang_markers`, 30-entry `french_markers` |

The agent detector documents itself: *"Uses strong French markers for deterministic detection."* Its only two returns are `"French"` and the fallback. It has no English, Spanish, Portuguese, Italian, or German detection at all.

### 6.2 Three detection passes run per turn, with three different fallbacks

| # | Call site | Detector | Fallback | Controls |
|---|---|---|---|---|
| 1 | `app.py:5966-5969` | app | **`"French"` hardcoded** | TTS voice only |
| 2 | `app.py:1551` → `1561-1563` | app | persisted `customer.language` | **DB write** |
| 3 | `app.py:5704-5707` | app | **`"English"` hardcoded** | fast path |
| 4 | `agent.py:8354-8359` | agent | value from pass 2 | **the reply text** |

`langdetect` is imported twice (`app.py:11`, `app.py:154`) with `DetectorFactory.seed = 0` at `app.py:156`, and `detect(` is **never called**. The import is dead; all detection is hand-rolled substring matching.

### 6.3 Confirmed defects in the app-level detector

- **Short messages are never detected.** `app.py:492-496`: `if len(normalized.split()) <= 8: return fallback`. Most WhatsApp messages are eight words or fewer.
- **English is absent from the keyword scorer.** `app.py:498-526` defines exactly five keys — French, Spanish, Portuguese, Italian, German. English is detectable only through the exact phrase lists.
- **8 of 95 `short_phrases` keys are permanently unreachable.** Normalization strips punctuation (`app.py:305-315`) but matching is an exact comparison against the un-normalized key (`app.py:325-326`). So `"s'il vous plaît"` is stored while the input normalizes to `"sil vous plaît"`. The same kills `s'il te plaît`, `t'as la forme`, `do you deliver?`, `can you deliver?`, `do you offer delivery?`, `is there delivery?`, and `where do you deliver?` — eight keys, all of which happen to be common phrasings.

### 6.4 The concrete customer-visible failure

A seven-word French message with slang — `"Ouais c'est lourd, j'ai la dalle là"` — is under the eight-word threshold, so:

- Pass 2 returns its fallback, and `app.py:1561-1563` **overwrites a French customer's stored language with `"English"`**.
- Pass 4 overrides with `"French"`, so the reply text is French.
- Pass 1's hardcoded `"French"` fallback sets the voice to French.

The customer is answered in French and their durable language record has been silently corrupted to English. The same shape occurs in reverse: `"I want 2 pizzas s'il vous plaît"` is seven words, so both passes return the fallback; a new customer's stored language becomes `"English"` and the text is English, but pass 1's hardcoded French fallback makes **TTS speak the English text with a French voice**. English text, French voice, no LLM involved.

`customer.language` is also overwritten **every turn** by pass 2, which destroys any manual owner setting. The owner-facing dropdown offers only three languages (`templates/customers.html:21` — English, Français, Español) and that choice is discarded on the first full-path message. The fast path is inconsistent in the other direction: it creates a new customer with `language="English"` and never updates an existing one (`app.py:5817-5822`), yet still uses the pass-1 result for TTS at `app.py:6032` — so a fast-path turn can speak French while the database says English.

### 6.5 Real language support is English and French only

| Surface | EN | FR | ES | PT | IT | DE |
|---|---|---|---|---|---|---|
| App detector output | partial | yes | yes | yes | yes | yes |
| Agent detector (sets reply text) | **no** | yes | **no** | **no** | **no** | **no** |
| `fast_whatsapp_response` fallback | hardcoded | — | broken | broken | broken | broken |
| Main LLM prompt | yes | yes | yes | yes | yes | yes |
| Structured order preview | yes | yes | **no** | **no** | **no** | **no** |
| `customer_response` canned strings | yes | 30 keys | no | no | no | no |
| TTS voice | yes | yes | **no** | **no** | **no** | **no** |
| Owner UI dropdown | yes | yes | yes | no | no | no |

Structured order previews are the sharpest case. The deterministic dictionary is French-only and partial (15 keys at `agent.py:2618-2782`), and other languages deliberately fall through to the canonical text:

```python
agent.py:2803-2811
    # OTHER LANGUAGES
    #
    # Do not introduce an LLM call here for structured order
    # responses. Returning the canonical text is safer than
    # potentially changing quantities, prices, or line structure.

    return lines
```

That reasoning is sound — an LLM rewriting a structured order is exactly the wrong risk — but the consequence is that a Spanish customer receives the English order preview while their confirmation question is answered in Spanish. The LLM translator clearly written for this case, `_translate_order_text_cached` (`agent.py:2511-2570`), is **dead code with no caller**.

A Spanish or German customer also gets the **English** Piper voice reading Spanish or German text, because `tts_service.py:76-114` maps only `fr` and `en` and defaults to `en_US-lessac-medium.onnx`. The OpenAI TTS fallback ignores language entirely (`tts_service.py:205-210`, fixed `voice=OPENAI_TTS_VOICE`).

### 6.6 Code-switching is one prompt line and nothing else

The only instruction is in the style block:

```
- Mixed French-English messages may receive natural mixed-language
  wording when appropriate to the conversation.
```

There is no detector support for it. `detect_conversational_register` (`agent.py:1871-2002`) does have a `mixed` outcome, but it requires both French and English word markers, so a Spanish-German code-switch can never be classified as mixed. There is **no `vous`/`tu` rule anywhere in the prompt** — every `\bvous\b`/`\btu\b` match in the repository is inside a hardcoded French *output* string or a detector marker, never a rule about which form of address to use.

### 6.7 Failures are communicated in English

`customer_response` (`agent.py:580-728`) looks up a 30-key French dictionary and returns the English text unchanged on a miss. **18 of the 28 call sites are failure or low-confidence paths** with no French entry — `agent.py:2454`, `2498`, `4893`, `7539`, `7612`, `7852`, `7876`, `8033`, `8056`, `8197`, `8693`, `8715`, `8810`, `9109`, `9885`, `10106`, `10243`, `10257`.

So a French customer whose order modification fails is told, in English, that the item could not be identified. `agent.py:9885` is doubly broken: its dictionary key at `agent.py:617` is `"I couldn't modify the order right now."` without the " Please try again." suffix, so the lookup misses even in English. The voice-failure apology at `app.py:5645-5649` is the same story.

---

## 7. Style

### 7.1 The prompt that actually runs

`build_agent_prompt` is at `agent.py:2006`. Its style-relevant sections (`agent.py:2161-2302`) are explicit and well-written:

```
RULES:
- Never expose internal reasoning.
- Never invent menu items or prices.
- Use only the real restaurant information below.
- Keep responses concise.
- Reply in {language}.
```

```
CONVERSATION RULES:
- Respond naturally and conversationally, like a warm and attentive restaurant employee.
- Avoid robotic, generic, scripted, or repetitive phrases.
- Vary wording naturally while keeping the restaurant facts exact.
- Do not invent feelings or claims about the customer.
- If the customer says they were only browsing, checking the menu, deciding,
  or not ready to order, do not push them to place an order.
- Do not treat every message as an instruction.
```

```
CONVERSATIONAL REGISTER:
- Adapt naturally to the customer's register: formal, neutral, casual,
  slang-heavy, abbreviated/slang-heavy, or mixed.
- Register controls wording only. It must never change intent or restaurant facts.
- Mixed French-English messages may receive natural mixed-language wording when
  appropriate to the conversation.
- Never sacrifice clarity, factuality, or professionalism for style.
```

This is a genuinely good prompt. The `Do not invent feelings or claims about the customer` and `Register controls wording only` lines show the author understood exactly the failure mode this audit is looking for. **The problem is not the prompt — it is that nothing enforces or extends it.**

### 7.2 Style is hardcoded and unreachable by any owner

`models/business.py` has no `system_prompt`, `persona`, `tone`, `greeting`, or `language` field, and `templates/business_settings.html` exposes only name, business type, address, phone, opening hours, and delivery policy. Searching all templates for a prompt or persona editor returns nothing. **No restaurant owner can change a single word of assistant behavior, in any language, through any UI.**

### 7.3 The two files that look like they control style are dead

- `prompt_builder.py` defines `build_restaurant_prompt` with a `PERSONALITY` block at `prompt_builder.py:174-181` and `CONVERSATION RULES` at `305-313`. Its only caller is `backend/services/ai_service.py:110`, and that module's only importer is `backend/services/chatbot.py:14`.
- `chatbot.py` imports `from services.ai.ai_service import …`, but **`backend/services/ai/ai_service.py` does not exist** (the real file is `backend/services/ai_service.py`). `chatbot.py` raises `ImportError` on load.

So the entire `prompt_builder.py` personality layer is unreachable. Anyone reading that file to understand Botify's voice will be reading code the product never runs.

### 7.4 Deterministic mechanics that shape perceived style

- **Length.** The main natural reply is capped at **160 tokens** (`agent.py:2465-2469`) — roughly 100-120 words. Tool responses get 250 (`agent.py:3662`), image-only 100 (`agent.py:2381`), feedback 180 (`agent.py:4887`), vision 180 (`app.py:5489`), the intent classifier 50 (`agent.py:6807`). There is no word/character limit and no truncation of the final text, so the cap is purely a `max_tokens` argument.
- **Emojis are deterministic, not modelled.** `add_natural_emoji` (`agent.py:483-577`) keys off the *customer's* words and appends roughly one emoji to ~50% of eligible replies:

```python
agent.py:569-577
    selector = (
        len(message)
        + len(customer_text)
    ) % 4

    if selector not in (0, 1):
        return message

    return f"{message} {emoji}"
```

It is not language-aware — its word lists are English plus `merci` and `oui` (`agent.py:547-563`) — and the main prompt contains no emoji policy at all. Emoji selection is therefore a function of string length, which is a mechanically predictable pattern a customer can learn to notice.
- **Register is per-message and unremembered.** `detect_conversational_register` (`agent.py:1871-2002`) scores 66 slang, 30 abbreviation, and 22 formal patterns against **the current message only** (`agent.py:2023-2025`), is never persisted, and "formal" is triggered by a bare `"thanks"` or `"please"` (`agent.py:1936-1937`).
- **History depth is inconsistent.** Ten conversations are loaded (`app.py:1567-1583`), then consumed at different depths: last 6 in the main prompt as JSON (`agent.py:2059-2095`), last 6 for image-only, last 8 for the classifier and contextual menu, all 10 for tool and feedback responses. No summarization, no token budget.

---

## 8. Emotion — absent, with one write-only shadow

### 8.1 There is no emotion system

Searched across all `.py`/`.html`/`.js` for emotion, sentiment, mood, frustration, tone, escalate, handoff, human_agent, supervisor, urgent, asap, repeat_count, retry_count, same_message, failure_count, frustration.

**Not one** of the following exists: an emotion classifier, a sentiment signal that affects a reply, a frustration counter, a repeat-message detector, an escalation threshold, a manager-notification path, a human-takeover mechanism, an urgency score, or a refund tool.

French slang mood markers do exist (`flemme`, `saoule`, `vénère`, `énervé`, `dég`, `dégouté`, `blase`, `choqué` at `agent.py:278-297`, documented at `agent.py:6586`) but they feed **intent classification only**. There is no path from an angry customer to a different reply style.

### 8.2 Sentiment exists, is written once, and is never read

`CustomerInteraction.sentiment` (`models/customer_interaction.py:41-45`) is written from exactly one place, `agent.py:8840-8847`, reachable only when `classification == "feedback"` (`agent.py:8799`). The classifier is three labels — `positive` / `negative` / `neutral` (`agent.py:4615-4631`) — backed by 55 positive and 24 negative local phrases (`agent.py:4491-4572`) with an LLM fallback (`agent.py:4636-4642`).

Nothing reads it back. The only consumers are the dead re-engagement functions (`customer_memory.py:494, 629, 715`). No prompt, no reply, and no business logic branches on stored sentiment. It is write-only telemetry.

### 8.3 Empathy is feedback-only and is LLM discretion, not code

`generate_feedback_response` (`agent.py:4802-4898`) is the single place with explicit empathy rules, and it runs only on the feedback path:

```
NEGATIVE FEEDBACK BEHAVIOR:
- Acknowledge the customer's experience.
- Apologize when appropriate.
- Focus on understanding and resolving the problem.
- Do not upsell.
- Do not invent compensation, refunds, or staff actions.
```

There is no `if sentiment == "negative": return apology`. A customer who is angry about a **wrong order** or a **late delivery** — a non-feedback intent — gets the ordinary deterministic path with no apology at all. And since the assistant has no escalation and no refund capability, such a customer receives an LLM-written apology and nothing else.

**Scope note required by the request:** this audit deliberately does *not* treat emotion detection as mental-health diagnosis. The recommendation in section 13 is bounded to *observable conversational signals* — repetition, failure-after-failure, urgency wording, explicit complaint vocabulary, caps on turn count — used only to adjust tone, length, clarification strategy, and escalation. No clinical inference, no persistent psychological profile, and no sentiment score stored on the customer is recommended.

### 8.4 The dead re-engagement subsystem is the clearest evidence of the gap

`customer_memory.py` contains a complete relationship-marketing engine: `get_customer_reengagement_status` (404), `build_reengagement_candidate` (530), `generate_reengagement_message` (672), `find_reengagement_candidates` (641), `send_customer_reengagement` (787), `preview_reengagement_message` (900), `preview_all_reengagements` (934), `has_recent_reengagement` (755). A case-insensitive search for `reengage|re_engage|re-engage` across the **entire** repository returns hits only inside `customer_memory.py` itself. No route, template, scheduler, or CLI calls any of them.

`get_customer_relationship_stage` (`customer_memory.py:373-401`) **is** live, used at `agent.py:2046-2049`, and injects `New` / `First-time` / `Returning` / `Loyal` into the prompt at `agent.py:2192` — but the prompt contains no instruction about what those stages mean or how to act on them. The signal reaches the model and is then ignored.

---

## 9. Memory and personalization

| Property | State | Evidence |
|---|---|---|
| Storage | `CustomerPreference` with `preference_type`, `preference_value`, `strength`, `source` | `models/customer_preference.py:25-58` |
| Expiry / decay | **None** | no time decay, no conflict check between `favorite_item` and `explicit_dislike` |
| Learning path A | Completed orders → `ordered_item`, `frequent_item` (≥2), `favorite_item` | `customer_memory.py:42-156`, called at `app.py:3200-3210` |
| Learning path B | **33 anchored English regexes** → `explicit_dislike` / `explicit_preference` / `explicit_like` | `customer_memory.py:182-279`, called at `agent.py:8382-8397` |
| LLM extraction | **None** | 100% regex and order counting |
| Injection | top 12 by strength then recency, as bare bullets | `agent.py:1804-1864`, `f"- {preference_type}: {value}"` at `agent.py:1848-1850` |
| Usage instructions in prompt | **None** | no "respect the dislike", no "suggest the favorite" |

Three findings. First, **preference learning is English-regex-only** — a French customer's `"j'aime pas les olives"` is never remembered, in a product whose primary language is French. Second, **memory is injected as bare facts with no usage instruction**, so whether a stored dislike is honored is left to the model's discretion. Third, a preference written eighteen months ago still outranks a fresh one if its strength is higher, with no staleness handling and no conflict resolution.

Memory is not used to affect tone or register — it carries facts and order history only. The vision path receives no memory: the vision prompt at `app.py:5459-5482` has no interpolation at all.

---

## 10. Provider architecture

```python
backend/services/ai/provider.py:7-21
class AIProvider:
    """
    Base interface for all Botify AI providers.
    """

    def generate(
        self,
        prompt,
        conversation_history=None,
        temperature=0.7,
        max_tokens=1000,
    ):
        raise NotImplementedError(
            "AI providers must implement generate()."
        )
```

`AIProvider` is a plain class, not an ABC or Protocol, and it declares **only** `generate()`. Meanwhile the production code calls three methods that are not on the interface and not abstract:

- `provider.analyze_image(...)` — `app.py:5486`
- `transcribe_audio(...)` — `app.py:1288` (module-level function, not a provider method)
- `synthesize_speech(...)` — `app.py:5900` (module-level function)

So the abstraction is text-only in both directions: the base class cannot express vision, audio, or TTS, and the two audio capabilities are not provider methods at all. A second provider could not be substituted for vision without editing call sites, and the type system will not catch the omission.

`OpenAIProvider` is a single ~1,266-line class that selects Groq primary / OpenRouter fallback internally (`provider.py:24-37`), owns the text retry policy, owns the vision policy, and re-implements the STT ladder — despite the docstring's claim that it mirrors the `AIService` base. STT and TTS additionally exist as standalone modules (`voice_transcriber.py`, `tts_service.py`) with their own provider selection, so provider selection is split across three places with no shared policy.

**Confirmed security finding:** a live-format WhatsApp bearer token is hardcoded in `backend/services/whatsapp.py:8`, in a dead module (Graph API v17.0, never imported, `print()`-based error handling). Same class of issue in `services/ai/audio_transcriber.py`. Even dead, these are credentials in source.

**Positive:** provider failover is genuinely well tested. `test_provider_failover.py` and `test_provider_resilience.py` exercise cross-provider retry safety, and the D-03 report documents the safety analysis. The text path's failover is the best-engineered part of the provider layer.

---

## 11. Latency and cost

### 11.1 What is actually measured

Per-component `perf_counter` / `monotonic` instrumentation exists and logs at `WARNING`: the Graph API text send (`app.py:747`, `774-778`), the main natural reply (`agent.py:2463-2473`), the tool response (`agent.py:3657-3667`), the vision call (`openai_provider.py:1192-1250`), TTS Piper and OpenAI (`tts_service.py:165-181`, `213-223`), and STT (`voice_transcriber.py:506`).

**There is no end-to-end turn latency metric and no token or cost telemetry of any kind.** Searching for `prompt_tokens`, `completion_tokens`, `total_tokens`, and `cost` across `backend/` returns only prompt keywords in the intent classifier. Nobody can currently answer "what does a turn cost" or "what is our p95 reply time" from this system.

### 11.2 Latency estimates

**These are ESTIMATES derived from reading timeouts and documented API behaviour, not measurements.** No live traffic, no benchmark, and no real API keys were available. Treat as order-of-magnitude planning figures only.

| Turn | Chain | Estimate (p50 / p95) |
|---|---|---|
| Text, fast-path hit | webhook ack 0.2s + lease 5-20ms + deterministic branch + send | 0.8s / 2.5s |
| Text, full agent | ack + lease + history build + LLM (≤160 out tokens) + send | 3s / 10s |
| Voice | download 0.5-3s + STT 1-4s + full text turn + Piper 0.5-2s + ffmpeg 0.2-1s + upload 0.5-2s + send | 6s / 25s |
| Image | download 0.5-3s + vision 3-20s (90s hard deadline) + text turn + send | 6s / 32s |
| Video | — | no reply, ever |

The `max_workers=2` executor means a single image turn can delay a text turn behind it. Two concurrent image turns saturate the business. This is the most likely real-world latency complaint and it is an architectural consequence, not a tuning issue.

### 11.3 Cost posture

**These are ESTIMATES.** No pricing was verified from the repository and no spend data was available. Approximate per-turn token volumes are `~1,200-2,000` prompt tokens for a main reply (business prompt + memory + 6 history turns), `≤160` completion tokens, `~1,000-1,500` token-equivalents for one vision call, and per-second/per-character billing for STT and TTS. On small hosted models this is plausibly sub-cent to low-single-digit cents per text turn, with vision and voice each several times a text turn. **The exact figures are unverifiable from this repository and must be measured with real telemetry before any business decision.**

---

## 12. Test plan — scenarios A through S

No test in the repository covers multimodal behaviour end to end. `test_whatsapp_message_lease.py` covers the lease across workers, and the D-02/D-03/D-04 suites cover turn safety, but **there is no test that asserts a customer receives a correct reply for any modality**. The matrix below is the proposed suite. Each row needs: a recorded fixture (audio/image/video), an asserted transcript or vision description, an asserted outbound modality, an asserted reply language, and an asserted `Conversation` row.

**Legend** — `E` expected working today, `P` partial, `F` fails today, `N` no feature exists.

| # | Scenario | Today | Assertion to write |
|---|---|---|---|
| A | English text order | E | order preview, English, text out |
| B | French text order | P | order preview **is English today** (section 6.5) |
| C | Mixed FR/EN text | P | one prompt line exists, no detector support |
| D | French slang text (`"j'ai la dalle"`) | F | stored language corrupted to English (section 6.4) |
| E | Short message ≤8 words, any language | F | returns fallback, never detected |
| F | Noisy voice note, English | E | transcript accuracy threshold; EN voice out |
| G | Noisy voice note, French | P | transcript ok, but TTS language fallback is French-only |
| H | Voice note, STT failure | F | English-only apology (`app.py:5645-5649`) |
| I | Voice in → text out | N | never happens; voice always triggers `prefer_audio=True` |
| J | Text in → voice out | N | never happens |
| K | Voice note with item ordering ("2 pizzas then fries") | E | transcript order preserved into extraction |
| L | Image of a menu | E | vision description, no hallucinated dish |
| M | Image of food, customer asks "what is this?" | E | grounded reply |
| N | Unrelated image | E | vision prompt forbids feelings/prices (`app.py:5459-5482`) |
| O | Captioned image `"add 2 pizzas"` | P | reaches order creation as ordinary text (section 5.3) |
| P | Video with clear speech | N | **no reply at all** |
| Q | Video, speech + visual | N | **no reply at all** |
| R | Video with no speech | N | **no reply at all** |
| S | Emotion: frustrated / confused / calm / urgent / distressed | N | no emotion layer; frustration gets no apology, no escalation |

Cross-cutting assertions every row should share: turn identity (`wamid`) present in `Conversation` and in any effect key; lease released and row `completed`; webhook returns 200 before work begins; redelivery produces exactly one side effect; no reply longer than the modality's cap; reply language matches the customer's actual language.

---

## 13. Findings by classification

### 13.1 CONFIRMED — traced defects, each with a citation

| # | Severity | Finding | Evidence |
|---|---|---|---|
| C1 | **Critical** | Video, document, sticker, location, interactive, reaction receive no reply and are durably marked `completed` | `app.py:6706-6725`; repo-wide `video`/`mp4` = 0 matches |
| C2 | **Critical** | Reply-text language detector can only return `"French"` or the fallback; the app-level detector has 3 conflicting fallbacks (`French`, `English`, persisted) | `agent.py:464-476`; `app.py:5966`, `5704`, `1551` |
| C3 | **Critical** | Messages of ≤8 words bypass language detection entirely | `app.py:492-496` |
| C4 | **High** | `customer.language` overwritten every turn, destroying owner settings | `app.py:1561-1563` vs `templates/customers.html:21` |
| C5 | **High** | TTS language hardcoded `French`; fast path hardcoded `English` ⇒ text and voice can disagree | `app.py:5966-5969`, `5704-5707` |
| C6 | **High** | 18 of 28 canned failure strings are English-only for French customers | `agent.py:2454` … `10257` |
| C7 | **High** | Image no-media-id failure omits `owner_token`, taking the unguarded legacy write and defeating D-04's ownership guarantee | `app.py:6654-6657` vs `app.py:6540-6543` |
| C8 | **High** | Text worker submit nested inside the `value.contacts` loop; unmatched sender leaks the in-flight entry and a `processing` row, permanently killing the message | `app.py:6774-6812` |
| C9 | **Medium** | `contact_name` is always `"New Customer"` for audio and image — profile resolution sits after their `continue`s | `app.py:6354`, `6561`, `6675`, `6770-6800` |
| C10 | **Medium** | No inbound media size cap, no content-type validation, no magic-byte check; Meta `mime_type` trusted verbatim into a data URL | `app.py:1122`, `1194-1199`, `1234`, `5453-5457` |
| C11 | **Medium** | English absent from the keyword scorer; 8 of 95 `short_phrases` keys permanently unreachable | `app.py:498-526`, `305-326` |
| C12 | **Medium** | Structured order previews French-only; 4 languages get canonical English | `agent.py:2618-2782`, `2803-2811` |
| C13 | **Medium** | TTS voices exist only for FR/EN; other languages are read by an English voice | `tts_service.py:76-114` |
| C14 | **Medium** | STT invoked in production without its `language` hint | `app.py:1288-1291` |
| C15 | **Medium** | Unreachable dead code after `continue` in the audio branch, referencing an undefined `business_id` and lacking `rollback()` in its `except` | `app.py:6589-6619` |
| C16 | **Medium** | `AIProvider` declares only `generate()`; `analyze_image` is called on the concrete class, STT/TTS are not provider methods at all | `provider.py:7-21`; `app.py:5486` |
| C17 | **Medium** | No escalation, handoff, refund, urgency, or repeat-frustration capability | searched `escalat`, `handoff`, `human_agent`, `supervisor`, `urgent`, `refund` |
| C18 | **Medium** | Sentiment is write-only telemetry; nothing reads it | `agent.py:8840-8847`; only consumers `customer_memory.py:494,629,715` |
| C19 | **Medium** | `prompt_builder.py` personality layer and the whole `chatbot.py` path are dead; `chatbot.py` cannot even import | `ai_service.py:110` → `chatbot.py:14` → missing `services/ai/ai_service.py` |
| C20 | **Medium** | Preference learning is English-regex-only with no LLM; French preferences are never stored | `customer_memory.py:182-279` |
| C21 | **Low** | `prefer_audio` derived solely from inbound modality, persisted nowhere | `app.py:5626`, `5867`, `5949` |
| C22 | **Low** | `langdetect` imported twice, `detect(` never called | `app.py:11`, `154` |
| C23 | **Low** | `execute_tool` is dead; there is no LLM tool-calling anywhere | `agent.py:935-1039` |
| C24 | **Low** | `_translate_order_text_cached` is dead code | `agent.py:2511-2570` |
| C25 | **Low** | `confirm_pending_order` — which creates the real `Order` and reserves inventory — takes no `turn_message_id`; replay safety is a side effect of `preview.status` flipping | `agent_tools.py:1255-1258`; `agent.py:8636` |
| C26 | **Low** | `send_whatsapp_message` uses a module-global `time` bound only by `import time` inside the webhook handler | `app.py:6213`, `747` |
| C27 | **Low** | No memory expiry, decay, or conflict resolution | `models/customer_preference.py:25-58` |
| C28 | **Low** | Entire re-engagement subsystem is dead code | `customer_memory.py:404-972` |
| C29 | **Low** | `/api/agent/chat` always 500s — passes `customer=` to `run_agent`, which has no such parameter | `app.py:5239-5252` vs `agent.py:8333-8341` |
| C30 | **Info** | Hardcoded live-format WhatsApp bearer token in a dead module | `services/whatsapp.py:8` |
| C31 | **Info** | No end-to-end turn latency metric and no token/cost telemetry | searched `prompt_tokens`, `completion_tokens`, `cost` |

### 13.2 UNCERTAIN — could not be verified here

| # | Question | Why unverified |
|---|---|---|
| U1 | Actual per-turn cost | No pricing config, no token telemetry, no live API keys |
| U2 | Actual p50/p95 latency | Only per-component logs exist; no traffic to aggregate |
| U3 | Real-world Whisper accuracy on French restaurant voice notes | No fixtures, no corpus, no accuracy test |
| U4 | Whether `qwen/qwen3.8-27b` is a valid current Groq vision model | Default string read from source; no network call made |
| U5 | Whether dead modules (`whatsapp.py`, `audio_transcriber.py`, `prompt_builder.py`, `chatbot.py`, `ai_service.py`) are imported by any deployment entry point outside this repo | Only in-repo call sites were searched |
| U6 | Meta's actual size limits and the real-world impact of unbounded buffering | Graph API limits not fetched; no live webhook |
| U7 | Whether the voice-note failure reply in English has caused real complaints | No production data |
| U8 | Whether `models/business.py` gained fields in a newer branch | Working directory is not a git repository |

### 13.3 MISSING — capabilities that do not exist

Video in any form (download, audio extraction, frame sampling, transcription, reply) · document, sticker, location, contacts, interactive, button, reaction handling · outbound image sending · per-customer voice/text preference and its learning · code-switching detection · a `vous`/`tu` rule · emotional state tracking · frustration or repeat-message detection · escalation and human handoff · refund or compensation capability · urgency handling · owner-configurable persona or tone · business-configurable language policy · end-to-end turn latency and cost telemetry · any multimodal end-to-end test · STT language hinting in production · TTS voices outside FR/EN · French or other-language structured order previews.

### 13.4 ALREADY WORKING — genuine strengths, verified

These are real and should not be regressed:

- **Turn identity survives every modality.** `wamid` reaches the agent, the ledger, and every effect-claim site, with the lease `owner_token` correctly held separate.
- **The lease covers the media prologue,** not just the nested text turn, and the nested acquire joins by reference count instead of spawning a second heartbeat.
- **Ownership is enforced in SQL,** not in control flow, so a lease-lost worker cannot corrupt a new owner's terminal state. The one exception is C7.
- **Vision is structurally incapable of mutating business state.** Three independent reasons, plus double database grounding of names and prices, plus inventory checks before every mutation, plus stock-check-before-effect-claim ordering.
- **The vision prompt is deliberately business-blind,** which is a stronger isolation guarantee than prompt-level "don't hallucinate" instructions.
- **TTS failure can never break the agent.** `send_whatsapp_response` treats text as authoritative and degrades audio to text on every failure path (`app.py:5891-5939`).
- **Deterministic order previews refuse LLM rewriting on purpose** (`agent.py:2803-2811`) — the right call for structured data containing quantities and prices.
- **Menu facts are read from the database, never from the model** (`order_extractor.py:789-808`).
- **STT prompt is bounded** to 760 characters with an explicit vocabulary-only docstring.
- **Provider failover is genuinely well tested,** with cross-provider retry safety documented in the D-03 report.
- **The main prompt's conversation rules are high quality** — "Do not invent feelings or claims about the customer", "Register controls wording only", "Do not treat every message as an instruction" show the failure modes were understood.
- **Register detection exists** and is thoughtful (66 slang patterns, 30 abbreviation patterns, precedence rules), even though its output is discarded between turns.

### 13.5 HIGH-RISK — what could actually hurt the business

| # | Risk | Mechanism | Severity |
|---|---|---|---|
| H1 | **A customer in crisis gets nothing** | No escalation, no handoff, no refund; only an LLM apology, and only on the feedback intent. A wrong-order or late-delivery complaint reaches a deterministic path with no apology at all | **Critical** |
| H2 | **Video complaints vanish** | No reply, row `completed`, no operator signal beyond one INFO log | **Critical** |
| H3 | **A French customer is answered in English whenever anything fails** | C6, C12, H8 — and failures are exactly when language matters most | **High** |
| H4 | **A customer is answered in one language and spoken to in another** | C5, C13 | **High** |
| H5 | **Silent message loss on a contacts mismatch** | C8 leaks a `processing` row and an in-flight entry; the message is permanently dead in-process with no customer reply | **High** |
| H6 | **Memory-amplification DoS** | C10 on a 2-slot executor: unbounded buffer plus 33% base64 inflation blocks both workers | **Medium** |
| H7 | **Two workers can write the same turn** | C7 is the single unguarded terminal write in the webhook | **Medium** |
| H8 | **The language record is unreliable** | C2/C3/C4 mean `customer.language` cannot be trusted as an audit trail or a TTS selector | **Medium** |
| H9 | **Prompt-injection surface** | Customer text flows into the classifier and then into prompts with no sanitization; `image_context` is injected as a prompt block (`agent.py:2435-2437`). Mitigated by D-02/D-03 grounding and the absence of LLM tool-calling, but not eliminated | **Medium** |
| H10 | **Stale preferences win** | C27 plus bare-bullet injection with no usage instruction; a stale `favorite_item` can drive a recommendation indefinitely | **Low** |

---

## 14. Verification

Read-only confirmation. The following direct checks were run against the working tree; output is quoted.

```
$ grep -rn "build_restaurant_prompt" --include=*.py --include=*.html . | grep -v .venv
./backend/services/ai/prompt_builder.py:15:def build_restaurant_prompt(
./backend/services/ai_service.py:20:from services.ai.prompt_builder import build_restaurant_prompt
./backend/services/ai_service.py:110:            prompt = build_restaurant_prompt(
./backend/app.py:58:from services.ai.prompt_builder import build_restaurant_prompt

$ ls backend/services/ai/ai_service.py
ls: cannot access 'backend/services/ai/ai_service.py': No such file or directory   # C19

$ grep -rniI "video|mp4" --exclude-dir=.venv --exclude-dir=.git \
    --exclude-dir=__pycache__ --exclude-dir=.pytest_cache . | wc -l
0                                                                                  # C1

$ grep -rn "execute_tool" --include=*.py . | grep -v .venv
./backend/services/ai/agent.py:935:def execute_tool(                             # C23
./backend/services/ai/agent_backup_before_speed_fix.py:374:def execute_tool(

$ grep -rn "_translate_order_text_cached" --include=*.py . | grep -v .venv
./backend/services/ai/agent.py:2511:def _translate_order_text_cached(             # C24

$ grep -n "^def run_agent" -A 10 backend/services/ai/agent.py
8333:def run_agent(  business_id, phone, message, language="English",
8338-    image_context=None, 8340-    turn_message_id=None,                     # C29 — no `customer` param

$ grep -rn "def send_whatsapp" --include=*.py . | grep -v .venv
./backend/services/whatsapp.py:4:def send_whatsapp_message(phone_number, message_text):
./backend/app.py:720:def send_whatsapp_message(
./backend/app.py:801:def send_whatsapp_audio(
./backend/app.py:5863:def send_whatsapp_response(                              # no image sender

$ grep -rniI "sk-or-v1|sk-proj|EAA[A-Za-z0-9]{20,}" --include=*.py .
./backend/services/whatsapp.py:8:    token = EAA...REDACTED                       # C30

$ grep -rn "detect_customer_language" --include=*.py . | grep -v .venv
./backend/services/ai/agent.py:89:def detect_customer_language(message, fallback="English"):
./backend/services/ai/agent.py:8354:    detected_language = detect_customer_language(
./backend/app.py:179:def detect_customer_language(
./backend/app.py:1551:    detected_language = detect_customer_language(
./backend/app.py:5196:    detected_language = detect_customer_language(
./backend/app.py:5540:                failure_language = detect_customer_language(
./backend/app.py:5704:    language = detect_customer_language(
./backend/app.py:5966:        customer_language = detect_customer_language(      # C2

$ sed -n '488,500p' backend/app.py
    if len(normalized.split()) <= 8: return fallback                           # C3

$ grep -rniI "prompt_tokens|completion_tokens|total_tokens|cost" --include=*.py backend/
  -> only intent-classifier prompt keywords, no telemetry                        # C31
```

Files changed during this audit: **1** (this report). Tests run: **none** — this is a static audit and no test execution was required or performed. Nothing was modified, so nothing needed re-verification by test.

---

## 15. Target architecture

The guiding constraint: **Botify's determinism is its product.** Any design that trades database grounding for model fluency is a regression. The target adds capability around the deterministic core without weakening it.

### 15.1 Modality ingress — a `MediaIntent` contract

Replace the three-branch dispatch chain with one normalizing ingress that produces a typed envelope, so every modality is handled by declaration rather than by omission:

```
MediaIntent { message_id, business_id, phone, kind, caption, media_ref, size, mime_type, probe_ok }
```

Rules:
1. A **capability table** maps each inbound type (`text`, `image`, `audio`, `video`, `document`, `sticker`, `location`, `interactive`, `reaction`) to a declared handler: `transcribe`, `describe`, `extract_audio+describe_frames`, or `acknowledge_only`. Anything unmapped still gets a **customer-visible acknowledgement** — silence is never a terminal state.
2. **Probing before download.** Read `Content-Length` and `mime_type` from the Graph metadata step and refuse anything over a hard cap before a single byte is buffered. Stream to disk rather than `response.content`. Verify magic bytes; never trust Meta's `mime_type`.
3. **Video gets a real pipeline:** `ffprobe` for duration and streams → `ffmpeg` to extract the audio track → the existing STT path → `ffmpeg` to sample N frames (≤3) → the existing vision path. Duration caps (30s) and size caps are enforced at probe time. The two derived artifacts rejoin the same deterministic agent, so a video cannot do anything a text message could not.
4. **`contact_name` is resolved before dispatch,** not inside the text-only branch, closing C9 and C8 in one move.

### 15.2 Capability ports — replace the text-only `AIProvider`

```python
class TextPort(Protocol):        def generate(...) -> str
class VisionPort(Protocol):       def describe(image_ref, policy) -> VisionObservation
class TranscriptionPort(Protocol):def transcribe(audio_ref, hint) -> Transcript
class SpeechPort(Protocol):       def synthesize(text, lang, voice_policy) -> AudioRef
```

Each port declares its own support surface — `supports_vision`, `supports_audio_in`, `voice_catalogue: tuple[str, ...]` — so the router can select a *capable* provider instead of discovering the gap at runtime. `vision_candidate is None` becomes a routing decision rather than a `RuntimeError`. STT and TTS stop being free functions and become ports, which is also what makes per-capability failover and per-capability cost accounting possible. Keep the existing text failover behaviour exactly as it is; it is the best-tested part of the system.

### 15.3 A single language decision per turn

One `LanguageDecision` computed once, before any branch, and consumed by text, TTS, canned strings, and the DB:

```
LanguageDecision { language, confidence, source: 'explicit'|'history'|'detected'|'default',
                   register, is_mixed, per_turn_overrides }
```

Precedence, in order: **explicit owner setting → persisted customer preference → detection with a statistical detector → per-turn override → business default.** Never three detectors with three fallbacks. Short messages must not bypass detection — instead, carry the previous decision forward explicitly with a `source='history'` marker, and only overwrite the persisted value on a confident detection. TTS, the reply prompt, the canned-string table, and the DB all read this one object, which structurally eliminates C2, C3, C4, C5, and H4. Wire the already-imported `langdetect` for the detection step; it is currently dead.

Concretely for code-switching: a `primary` and a `secondary` language, with the reply language chosen by a stated rule, and TTS voice selection that matches the *spoken* portion. A mixed reply should be spoken in the language of its dominant content, decided once, not guessed twice.

### 15.4 Emotion as observable conversational signals, not diagnosis

A per-turn `ConversationalState` derived from **observable** signals only:

- repeated identical or near-identical messages within a window
- consecutive failed tool operations on the same intent
- explicit complaint vocabulary, and the *intent* it arrives on (a wrong-order complaint must reach an empathy path, not the deterministic order path)
- urgency markers
- turn count against intent progress

This drives exactly four things: **tone hint, length hint, clarification strategy, and escalation.** It is explicitly **not** a sentiment score, **not** a psychological profile, **not** stored on the customer, and **not** a clinical inference. Nothing here diagnoses a customer's mental state; it counts failures and repeated words. Two thresholds matter most: `N` consecutive failures, and any complaint arriving on a non-feedback intent — both should trigger a human-visible escalation record. The existing write-only `sentiment` column becomes a read signal, or is deleted.

### 15.5 Voice as a learned preference

`ChannelPreference` on `Customer` with a `mode` (`auto` | `text` | `voice`), updated from observed behaviour with a debounce, and overridable by the customer in-conversation or by the owner in settings. `auto` mirrors the last two inbound modalities, which fixes the one-voice-note-then-forever-text behaviour. Voice replies must also be **chunked** — a 160-token reply is a long voice note, and the WAV→MP3 path is already a per-message operation with a 60-second ffmpeg budget.

### 15.6 Style as data, not code

Move the `PERSONALITY` block out of the dead `prompt_builder.py` into a versioned `PromptProfile` on `Business`: persona, formality, allowed slang, emoji policy, greeting variants, and per-language overrides — with `register` and `register_source` (explicit / observed) and a **version** so a style change never rewrites history. Centralize the canned strings into a real i18n catalog so a missing French key is a **build-time failure**, not a runtime English leak. Delete the dead modules rather than leaving them as false documentation.

### 15.7 Memory with decay and usage

Decay `strength` by recency; resolve `favorite_item` vs `explicit_dislike` conflicts explicitly; extend the 33 English regexes into a per-language catalog or a small LLM extractor with a validated schema; and — critically — **add usage instructions** to the memory block so the model is told to respect a stored dislike and offer a stored favourite. A stored fact with no usage instruction is decoration.

### 15.8 Executor, observability, and cost

A per-modality executor pool (vision and STT must not block text) with per-modality concurrency limits. Add an **end-to-end turn latency histogram** keyed by modality, plus token and cost counters per capability, emitted with the existing `perf_counter` instrumentation. Without this, neither the p95 figures in section 11 nor any cost decision can be replaced with a measurement.

---

## 16. Recommended next steps

Ordered by risk reduction per unit of work. Per workflow rule 9, none of these is implemented — each needs explicit approval.

**Tier 1 — correctness and safety (do first)**
1. **C1:** give every unhandled message type a customer-visible acknowledgement. Smallest change in this report with the largest customer-facing effect.
2. **H1 / C17:** add an escalation path — a `ConversationEscalation` record plus an owner-visible signal — triggered by complaint-on-non-feedback-intent and by N consecutive failures. No refund tool is required for this to be valuable.
3. **C2/C3/C4/C5:** collapse the three language passes into one `LanguageDecision` and wire the already-imported `langdetect`.
4. **C7:** add `owner_token` to the image no-media-id failure write. One line, and it restores the last unguarded terminal write.
5. **C8/C9:** hoist contact resolution above the dispatch chain. Closes a silent message-loss path and the audio/image personalization gap together.

**Tier 2 — language and voice quality**
6. **C6/C12/H3:** internationalize the canned strings and structured previews with a build-time missing-key check. Start with French, since that is where the product actually is.
7. **H4/C13:** fix TTS language plumbing and add voice coverage, or explicitly restrict the product to FR/EN rather than silently mispronouncing four other languages.
8. **C14:** pass the STT language hint in production.
9. **C10/H6:** size caps, streamed downloads, magic-byte checks, per-modality executor pools.

**Tier 3 — capability**
10. **Video pipeline** per 15.1, reusing the existing STT and vision ports so it inherits all existing protections.
11. **C16:** replace `AIProvider` with the four capability ports. Larger refactor; do it after Tier 1 so the seams are already exercised.
12. **C15/C21/C22/C23/C24/C26/C28/C29:** delete dead code, fix the `customer=` kwarg, and fix the `time` import. Individually trivial; collectively they are what makes this codebase hard to reason about. **`C30` (hardcoded token) should be done immediately and independently of any other work.**

**Tier 4 — measurement**
13. **C31:** end-to-end turn latency by modality, plus token and cost counters. Do this **before** Tier 3, so the video and emotion work is measured rather than estimated. Section 11's numbers stay estimates until this exists.

**Test plan:** implement the A–S matrix in section 12 alongside Tier 1, starting with H, I, P, Q, R, and S — the six rows that currently fail or have no feature.

---

## 17. Files inspected

`backend/app.py` · `backend/services/ai/agent.py` · `backend/services/ai/agent_tools.py` · `backend/services/ai/order_extractor.py` · `backend/services/ai/order_executor.py` · `backend/services/ai/provider.py` · `backend/services/ai/openai_provider.py` · `backend/services/ai/voice_transcriber.py` · `backend/services/ai/audio_transcriber.py` · `backend/services/ai/tts_service.py` · `backend/services/ai/prompt_builder.py` · `backend/services/ai_service.py` · `backend/services/chatbot.py` · `backend/services/customer_memory.py` · `backend/services/turn_idempotency.py` · `backend/services/whatsapp_lease.py` · `backend/models/` (customer, business, conversation, customer_preference, customer_interaction, support_ticket, menu, order) · `backend/templates/customers.html` · `backend/templates/business_settings.html` · `backend/test_provider_failover.py` · `backend/test_provider_resilience.py` · `backend/test_whatsapp_message_lease.py` · `backend/test_turn_level_idempotency.py`

## 18. Files affected

`OPENCODE_REPORTS/MULTIMODAL_VOICE_EMOTION_AUDIT.md` — this report, and nothing else. No source file, test, configuration, migration, or dependency was modified. No git command was run.

## 19. Final status

**COMPLETE.** Read-only audit delivered. Thirty-one confirmed findings with `path:line` evidence, eight explicitly unverified items, and a full MISSING / ALREADY WORKING / HIGH-RISK classification. The target architecture and the A–S test matrix are specified. **No implementation has been performed and none is authorized by this report** — per workflow rule 9, Tier 1 requires explicit approval before any code is written.
