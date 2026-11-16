# MULTIMODAL FOUNDATION HARDENING — Implementation Report

**Date:** 2026-09-27
**Repository:** `/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`
**Scope:** Fix the two already-confirmed multimodal foundation defects that would interfere with planned voice/vision work, per `OPENCODE_REPORTS/MULTIMODAL_VOICE_EMOTION_AUDIT.md` findings **C29** and **C7**.
**Explicitly NOT in scope:** Chatterbox/TTS, transcription provider, vision provider, video, emotion, language architecture, restaurant ordering behaviour.
**Final status: COMPLETE — both defects fixed, 11/11 terminal writes now ownership-enforced, 214/214 backend tests green.**

**Method.** The audit was written first, so both defects were known before any code was touched. This task followed INSPECT → VERIFY → IMPLEMENT → TEST → REPORT. Tests were written **before** the fixes and run against unmodified source to capture genuine failing evidence, then re-run after. A mutation check confirmed the tests actually detect the defects.

---

## 1. The two defects

### Defect 1 — C29: `/api/agent/chat` always returned HTTP 500

`backend/app.py:5239-5252` called:

```python
result = run_agent(
    business.id,
    customer.phone,
    message,
    language,
    history,
    customer=customer,      # <-- no such parameter
)
```

`run_agent` is defined at `backend/services/ai/agent.py:8333-8341`:

```python
def run_agent(
    business_id,
    phone,
    message,
    language="English",
    history=None,
    image_context=None,
    turn_message_id=None,
):
```

There is no `customer` parameter, so **every** request raised `TypeError`, which the route's `except Exception` converted into a 500 with the body `{'success': False, 'error': 'The AI agent could not process the request.'}` and the log line `Unified AI agent failed.` The route had no frontend caller, so it failed silently.

Note the six positional arguments already matched the first six parameters exactly. The seventh, invalid keyword was the entire defect.

### Defect 2 — C7: the image no-media-id failure write skipped the D-04 owner token

`backend/app.py:6654-6657` called:

```python
_mark_whatsapp_message_failed(
    message_id,
    "Image message has no media ID.",
)
```

Both helpers take `owner_token` and branch on it (`backend/app.py:5340`, `5379`). With a token, the write routes through `services.whatsapp_lease.complete_message` / `fail_message`, whose conditional UPDATE refuses a writer that no longer owns the row. **Without** a token, the helper falls into a legacy read-then-unconditional-write branch (`app.py:5389-5396`) that has no ownership check at all.

The audio branch immediately above it already did this correctly (`app.py:6540-6543`), which is what made the image omission a defect rather than a design choice.

**Consequence:** worker A claims a wamid and stalls; worker B reclaims the expired lease and is now mid-turn; A wakes up on the no-media-id branch and marks the message `failed` with A's error. B's live `processing` row is destroyed and its turn becomes spuriously retryable. This was the **only** unguarded terminal write left in the entire webhook.

---

## 2. The fixes

Two source edits, both in `backend/app.py`. No behavioural change beyond the defect.

### Fix 1 — remove the invalid keyword (`app.py:5239-5250`)

```diff
         result = run_agent(
 
             business.id,
 
             customer.phone,
 
             message,
 
             language,
 
             history,
-
-            customer=customer,
         )
```

The route keeps using `customer` for everything it legitimately owns — creating the customer if absent (`app.py:5173-5190`), persisting the detected language (`app.py:5203-5207`), reading conversation history (`app.py:5209-5235`), and writing the `Conversation` row plus the response payload (`app.py:5293-5322`). Only the unsupported keyword was removed.

`turn_message_id` is deliberately left at its default of `None`: this is an owner-facing web chat route, not a WhatsApp delivery, so there is no `wamid` and it must not be given a synthetic turn identity that could collide with the TurnEffect ledger.

### Fix 2 — pass the owner token (`app.py:6652-6656`)

```diff
                             _mark_whatsapp_message_failed(
                                 message_id,
                                 "Image message has no media ID.",
+                                owner_token=owner_token,
                             )
```

This makes the image branch byte-for-byte consistent with the audio no-media-id branch at `app.py:6538-6543`, which the audit had already confirmed as correct.

---

## 3. Requirement 4 — audit of every image/voice terminal write

The task asked me to identify whether any **other** media path bypasses owner-token enforcement, and not to broaden scope without evidence. I enumerated every terminal write by AST rather than by eye, so the answer is exhaustive rather than sampled.

**Result: 11 terminal writes, 11 enforced, 0 bypassed.** (Before the fix: 11 writes, 10 enforced, 1 bypassed.)

| Line | Enclosing function | Write | `owner_token` | Status |
|---|---|---|---|---|
| 5518 | `process_whatsapp_image_async` | failed | yes | ENFORCED |
| 5629 | `process_whatsapp_audio_async` | failed | yes | ENFORCED |
| 6106 | `process_whatsapp_message_async` | failed | yes | ENFORCED |
| 6135 | `process_whatsapp_message_async` | completed | yes | ENFORCED |
| 6538 | `whatsapp_webhook` (audio, no media id) | failed | yes | ENFORCED |
| 6566 | `whatsapp_webhook` (audio, submit failure) | failed | yes | ENFORCED |
| **6652** | **`whatsapp_webhook` (image, no media id)** | **failed** | **yes (was no)** | **ENFORCED — was the sole bypass** |
| 6681 | `whatsapp_webhook` (image, submit failure) | failed | yes | ENFORCED |
| 6713 | `whatsapp_webhook` (unsupported type) | completed | yes | ENFORCED |
| 6728 | `whatsapp_webhook` (text, missing sender/body) | failed | yes | ENFORCED |
| 6815 | `whatsapp_webhook` (text, submit failure) | failed | yes | ENFORCED |

**No other media path bypassed enforcement.** The audit's claim that `app.py:6654-6657` was the only unguarded terminal write is confirmed and now remediated.

I also audited the **non-terminal** lifecycle calls, because a lease that is acquired or released without a token is the same class of defect:

| Line | Call | Token source |
|---|---|---|
| 5433 | `acquire_message_lease` (image worker) | positional `owner_token` |
| 5565 | `release_message_lease` (image worker) | positional `owner_token` |
| 5592 | `acquire_message_lease` (audio worker) | positional `owner_token` |
| 5651 | `release_message_lease` (audio worker) | positional `owner_token` |
| 5983 | `acquire_message_lease` (text worker) | positional `owner_token` |
| 6142 | `release_message_lease` (text worker) | positional `owner_token` |
| 6393 | `claim_whatsapp_message` | mints the token (authority) |
| 6473 | `release_claim` | positional `owner_token` |

All eight are token-carrying. Independently, every lifecycle function in `services/whatsapp_lease.py` refuses to act without one — `heartbeat_lease` (`whatsapp_lease.py:373`), `release_claim` (`:512`), and `release_message_lease` (`:825`) all begin with `if not message_id or not owner_token: return False`. So a future caller that forgets the token fails closed rather than open.

**Scope discipline:** I did not add, remove, or refactor any protection. I found one bypass and closed it. No other change was justified by evidence.

---

## 4. D-04 ownership semantics — requirement 3

Preserved and now complete. The invariant is that **a previous worker must not be able to mark a newer owner's turn completed or failed.**

- The mechanism is unchanged: the conditional `UPDATE ... WHERE message_id = :id AND owner_token = :token AND status = 'processing'` in `_conditional_terminal_update` (`whatsapp_lease.py:335-362`). Ownership is decided by the database, not by control flow, which is why it is correct even when a worker resumes after being reclaimed.
- The lease `owner_token` remains strictly separate from the turn identity `wamid`. Turn identity is passed through unchanged for idempotency; the token authorises lifecycle writes. My change did not conflate them.
- The legacy unguarded branch inside both helpers was **left in place deliberately**, because its docstring documents a legitimate purpose: callers that act before any worker owns the row (`app.py:5330-5335`). Removing it would have been a behaviour change beyond the two confirmed defects. Instead, I added a test that forbids any *call site* from selecting it, so the branch can no longer be reached by accident.

---

## 5. Files changed

| File | Change | Lines |
|---|---|---|
| `backend/app.py` | Fix 1: removed the invalid `customer=` keyword | 1 line removed |
| `backend/app.py` | Fix 2: added `owner_token=owner_token` to the image no-media-id write | 1 line added |
| `backend/test_multimodal_foundation.py` | **New file** — 7 regression tests | 735 lines |

That is the complete change set. Verified by mtime against the whole out-of-scope list:

| Out-of-scope area | File | mtime (predates this session) |
|---|---|---|
| TTS | `services/ai/tts_service.py` | 2026-09-20 00:07 |
| Transcription | `services/ai/voice_transcriber.py` | 2026-09-20 00:07 |
| Transcription (legacy) | `services/ai/audio_transcriber.py` | 2026-09-20 00:07 |
| Vision provider | `services/ai/openai_provider.py` | 2026-09-27 00:33 |
| Provider abstraction | `services/ai/provider.py` | 2026-09-20 00:07 |
| Prompts | `services/ai/prompt_builder.py` | 2026-09-20 00:07 |
| Agent | `services/ai/agent.py` | 2026-09-27 18:31 |
| Agent tools | `services/ai/agent_tools.py` | 2026-09-27 17:53 |
| Order extraction | `services/ai/order_extractor.py` | 2026-09-20 00:07 |
| Order execution | `services/ai/order_executor.py` | 2026-09-27 17:30 |
| Customer memory | `services/customer_memory.py` | 2026-09-20 00:07 |
| Lease service | `services/whatsapp_lease.py` | 2026-09-27 18:51 |
| Turn idempotency | `services/turn_idempotency.py` | 2026-09-27 18:23 |
| Lease model | `models/whatsapp_message.py` | 2026-09-27 18:44 |

**Nothing in Chatterbox/TTS, transcription, vision, video, emotion, language architecture, or ordering behaviour was touched.** No migration, no configuration, no dependency, no `requirements.txt` change. No test other than the new file was modified.

**No git command was run.** The working directory is not a git repository (`git status` returns `fatal: not a git repository`). No commit, push, merge, rebase, cherry-pick, reset, clean, or stash. No `git add -A` and no `git add .`.

---

## 6. Tests

### New file: `backend/test_multimodal_foundation.py` — 7 tests

| Test | Pins down | Before fix | After fix |
|---|---|---|---|
| `test_run_agent_has_no_customer_parameter` | root cause of C29 | PASS | PASS |
| `test_no_call_site_passes_an_unknown_keyword_to_run_agent` | C29, every call site | **FAIL** | PASS |
| `test_agent_chat_reaches_the_agent_instead_of_returning_500` | C29 symptom, end to end | **FAIL** | PASS |
| `test_image_without_media_id_marks_the_message_failed_for_its_owner` | C7 positive case | PASS | PASS |
| `test_image_without_media_id_cannot_clobber_a_newer_owner` | C7 race, end to end | **FAIL** | PASS |
| `test_image_without_media_id_never_dispatches_a_worker` | branch pinning | PASS | PASS |
| `test_every_terminal_write_passes_the_owner_token` | C7 audit guard, all sites | **FAIL** | PASS |

Three tests pass both before and after by design. They are invariants that must not regress: the legitimate owner can still fail its own turn, the branch still fails rather than submits, and `run_agent` still has the signature every caller assumes.

Three design points worth stating, because a weaker test would have passed while the bug remained:

- **The `run_agent` stand-in carries the real signature**, not `*args, **kwargs`. A permissive fake would have hidden the defect entirely.
- **The ownership test does not race.** It fabricates the exact state D-04 exists to prevent — the handler believes it owns the row while the durable row belongs to someone else — by patching the claim result. This is deterministic, and it is the real hazard, because the legacy write is unconditional rather than merely slow.
- **The audit guard parses `app.py` with `ast`**, so it covers every call site now and in future, not just the one that was broken. It also asserts it found at least 10 guarded writes, so it cannot become vacuous if the helpers are renamed.

### Before/after evidence

Tests were written first and run against **unmodified** source, so the failures below are real reproductions, not post-hoc illustrations.

**BEFORE — 4 failed, 3 passed:**

```
=== BEFORE FIX — test_multimodal_foundation.py ===
FAILED test_multimodal_foundation.py::test_no_call_site_passes_an_unknown_keyword_to_run_agent
FAILED test_multimodal_foundation.py::test_agent_chat_reaches_the_agent_instead_of_returning_500
FAILED test_multimodal_foundation.py::test_image_without_media_id_cannot_clobber_a_newer_owner
FAILED test_multimodal_foundation.py::test_every_terminal_write_passes_the_owner_token
4 failed, 3 passed in 3.47s

--- D1: /api/agent/chat returns 500 ---
E  AssertionError: /api/agent/chat returned 500 with body {'success': False,
   'error': 'The AI agent could not process the request.'}; the agent call was rejected.
E  assert 500 == 200
ERROR app:app.py:5258 Unified AI agent failed.

--- D1: unknown kwarg call site ---
E  AssertionError: these run_agent call sites pass keywords the function does not
   accept, which makes every request through them fail: [(5239, 'customer')]

--- D2: previous owner clobbers newer owner ---
E  AssertionError: a previous owner marked a newer owner's live turn as failed
   (status='failed', error='Image message has no media ID.'); the terminal write
   was not ownership checked.
E  assert 'failed' == 'processing'

--- D2: unguarded terminal write call sites ---
E  AssertionError: these terminal writes omit owner_token, so they use the legacy
   unconditional write and can clobber a newer owner: [(6654, '_mark_whatsapp_message_failed')]
```

**AFTER — 7 passed:**

```
test_multimodal_foundation.py::test_run_agent_has_no_customer_parameter PASSED
test_multimodal_foundation.py::test_no_call_site_passes_an_unknown_keyword_to_run_agent PASSED
test_multimodal_foundation.py::test_agent_chat_reaches_the_agent_instead_of_returning_500 PASSED
test_multimodal_foundation.py::test_image_without_media_id_marks_the_message_failed_for_its_owner PASSED
test_multimodal_foundation.py::test_image_without_media_id_cannot_clobber_a_newer_owner PASSED
test_multimodal_foundation.py::test_image_without_media_id_never_dispatches_a_worker PASSED
test_multimodal_foundation.py::test_every_terminal_write_passes_the_owner_token PASSED
7 passed in 3.30s
```

**Mutation check.** To prove the tests genuinely detect the defects rather than merely passing, Fix 2 was temporarily reverted and the suite re-run. Exactly the two D-04 tests failed again (`2 failed, 5 passed`, reporting `status='failed'` and the offender at line 6652), and restoring the fix returned `7 passed`. The tests bite.

---

## 7. Complete suite result

Runner: `../.venv/bin/python -m pytest` — Python 3.14.4, pytest 9.1.1, run from `backend/`.

| Suite | Command | Baseline (before this task) | After this task | Result |
|---|---|---|---|---|
| D-04 message lease | `pytest -q test_whatsapp_message_lease.py` | 30 passed | **30 passed** | unchanged, green |
| TurnEffect turn-level idempotency | `pytest -q test_turn_level_idempotency.py` | 42 passed | **42 passed** | unchanged, green |
| D-02 order create/modify idempotency | `pytest -q test_pending_order_empty_modify.py` | 9 passed | **9 passed** | unchanged, green |
| D-03 cross-provider retry safety | `pytest -q test_provider_failover.py test_provider_resilience.py` | 85 passed | **85 passed** | unchanged, green |
| New multimodal foundation | `pytest -q test_multimodal_foundation.py` | n/a (new) | **7 passed** | new |
| **Full backend suite** | `pytest -q --deselect test_openrouter.py` | 207 passed, 1 deselected | **214 passed, 1 deselected** | green, +7 |
| Byte-compile | `python -m compileall -q .` | ok | **COMPILE_OK** | green |

**207 → 214 is exactly the 7 new tests.** No previously passing test was lost, skipped, or weakened.

**Stability.** The new tests exercise the lease and thread lifecycle, so flakiness was checked rather than assumed. Full suite run 3× consecutively: `214 passed` every time. New suite alone run 5×: `7 passed` every time.

**`test_openrouter.py` remains deselected**, as in every prior report. It makes a live paid provider call and is not a unit test; excluding it is the established convention for this repository, and it is unrelated to both defects.

---

## 8. What was deliberately not done

Per the task's explicit exclusions, none of the following was touched, and none should be inferred as started:

- **Chatterbox / TTS** — untouched. Note for whoever picks this up: the audit found the TTS language fallback is hardcoded `"French"` (`app.py:5966-5969`) while the fast path hardcodes `"English"` (`app.py:5704-5707`), and that voices exist only for FR/EN (`tts_service.py:76-114`). That is C5/C13 and still open.
- **Transcription provider** — untouched. The missing STT language hint (C14, `app.py:1288-1291`) is still open.
- **Vision provider** — untouched. It remains Groq-only with no failover (`openai_provider.py:1152-1158`), which is by design and was not judged a defect.
- **Video** — not implemented. Still zero matches for `video`/`mp4` repository-wide. C1 remains open.
- **Emotion** — not implemented. No escalation, handoff, refund, urgency, or frustration detection. C17/C18 remain open.
- **Language architecture** — untouched. The two disagreeing detectors (C2), the ≤8-word bypass (C3), the per-turn overwrite of `customer.language` (C4), and the 18 untranslated failure strings (C6) all remain open. `/api/agent/chat` still calls the same two detectors it always did; I only removed a keyword that made the route unreachable.
- **Restaurant ordering behaviour** — untouched. No pricing, extraction, inventory, or confirmation path was modified. D-02 and D-03 remain green as proof.

**Two of the audit's Tier 1 items are also still open**, because the task scoped this to the two named defects: the silent `else` branch that gives unsupported message types no reply (C1/H2), and the text worker submit nested inside the `value.contacts` loop that can leak a `processing` row (C8/H5). The `contact_name` divergence for audio and image (C9) is likewise untouched. None of these was in scope, and none was changed.

---

## 9. Remaining multimodal work

Ordered as the audit's Tier 1 → Tier 4, with this task's two items now closed.

**Closed by this task:** C29 (`/api/agent/chat` 500), C7 (unguarded image terminal write).

**Still open — Tier 1, correctness and safety:**

1. **C1 / H2** — every unhandled message type (video, document, sticker, location, interactive, reaction) gets no reply and is durably marked `completed`. This is the single largest customer-facing gap in the multimodal surface.
2. **C17 / H1** — no escalation, handoff, or refund capability. A customer with a genuinely bad experience gets an LLM apology and nothing else. Highest business risk in the audit.
3. **C2 / C3 / C4 / C5** — collapse the three language passes into one decision and wire the already-imported but dead `langdetect`.
4. **C8 / C9** — hoist contact resolution above the dispatch chain; closes a silent message-loss path and the audio/image personalization gap together.
5. **C30** — the hardcoded WhatsApp bearer token at `services/whatsapp.py:8` in a dead module. One line to remove, and it is a credential in source.

**Still open — Tier 2, language and voice quality:** C6 and C12/H3 (internationalize the canned strings and order previews), C13 (TTS voices or an honest FR/EN-only product claim), C14 (pass the STT language hint), C10/H6 (media size caps, streamed downloads, magic-byte checks, per-modality executor pools).

**Still open — Tier 3, capability:** the video pipeline, reusing the existing STT and vision ports so it inherits all current protections; and C16, replacing the text-only `AIProvider` with capability ports.

**Still open — Tier 4, measurement:** C31, end-to-end turn latency by modality plus token and cost counters. The audit's latency and cost figures remain **estimates** until this exists, and it should be built before Tier 3 so the video and emotion work is measured rather than estimated.

**Test debt:** there is still no end-to-end multimodal test asserting that a customer receives a correct reply for any modality. The A–S matrix in the audit section 12 remains unimplemented; six of those rows (H, I, P, Q, R, S) currently fail or have no feature.

---

## 10. Files affected

- `backend/app.py` — 1 line removed, 1 line added
- `backend/test_multimodal_foundation.py` — new, 735 lines
- `OPENCODE_REPORTS/MULTIMODAL_FOUNDATION_FIX_REPORT.md` — this report

## 11. Verification summary

| Check | Result |
|---|---|
| Both defects reproduced before the fix | Yes — 4 tests failing on unmodified source |
| Defect 1 fixed | Yes — route returns 200 and reaches the agent |
| Defect 2 fixed | Yes — stale owner refused, new owner survives |
| Terminal-write audit | 11 writes, 11 enforced, 0 bypassed |
| Non-terminal lifecycle audit | 8 calls, all token-carrying; lease functions fail closed |
| D-04 | 30 passed |
| TurnEffect | 42 passed |
| D-02 | 9 passed |
| D-03 | 85 passed |
| New regression suite | 7 passed |
| Full backend suite | 214 passed, 1 deselected (from 207) |
| Byte-compile | COMPILE_OK |
| Flakiness | 3× full suite, 5× new suite, all green |
| Mutation check | Reverting Fix 2 re-fails exactly the 2 D-04 tests |
| Out-of-scope files touched | None — verified by mtime |
| Git commands run | None |

**Final status: COMPLETE.** Both confirmed defects are fixed, the D-04 ownership guarantee now covers every terminal write in the webhook, all four required suites plus the full backend suite are green with no regression, and no out-of-scope area was modified. Remaining multimodal work is listed in section 9 and awaits separate approval.
