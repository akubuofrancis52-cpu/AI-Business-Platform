# Human supervision operations

Human takeover is configured per customer from the authenticated customer profile:

`/business/<business_id>/customer/<customer_id>`

## Behaviour

- **Take over conversation** switches that tenant/customer pair to staff mode.
- New inbound text messages are saved as pending staff conversations. The AI fast path and full agent are not invoked.
- Inbound voice notes and images are also queued without AI transcription/vision. The current dashboard shows a voice-note/photo placeholder (and image caption, if present); staff may need to open the original WhatsApp conversation to inspect the attachment.
- Staff replies are saved to the existing WhatsApp message outbox before delivery. A failed Meta send remains `delivery_pending` for the existing delivery retry worker; the UI does not pretend it was delivered.
- A conversation is labelled as a team reply only after the outbox confirms delivery.
- **Return new messages to AI** resumes AI handling for future inbound messages. Existing human-pending messages remain available for staff to answer.
- The current control is owner-only. The business dashboard now links to an owner-only central inbox at `/business/<business_id>/inbox`; it lists up to 100 pending inbound messages for that business, oldest first, and links to the existing customer conversation/reply workflow. Rule-based automatic escalation is included for explicit human requests, allergy/intolerance concerns, payment/refund disputes, and clear complaints in English/French. Those messages switch the customer to staff mode and are queued before the AI/order tools run; the inbox displays the detected reason. This is deliberately conservative and does not claim to infer model confidence. Staff accounts/roles, assignment, and broader escalation rules remain. Focused coverage verifies English/French human requests, allergy concerns, payment/refund disputes, complaints, ordinary ordering messages, and that an escalated inbound message is queued without invoking the AI agent.

## Migration

The migration adds customer takeover state and conversation response-source/message references. Existing customers default to AI mode; existing conversation rows default to AI responses.

Run from `backend/` against the explicitly configured target database:

```bash
../.venv/bin/python run_staging.py --migrate-human-supervision
```

The migration is idempotent. The staging migration has been applied and re-run with no additional changes.

## WhatsApp configuration requirement

The inbound webhook requires a valid `WHATSAPP_APP_SECRET` to verify Meta's signature. Actual staff replies require `WHATSAPP_TOKEN`, the business's `whatsapp_phone_number_id`, and a connected Meta WhatsApp number. These values are not present in the current backend `.env`; configure them through the deployment secret store. Never paste them into source control or chat.
