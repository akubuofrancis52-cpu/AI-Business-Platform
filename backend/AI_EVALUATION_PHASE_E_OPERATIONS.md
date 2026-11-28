# Phase E — AI evaluation and monitoring operations

## Offline evaluation

The committed dataset is `backend/evaluation/intent_dataset_v1.json` (version 1). It exercises English, French, and code-switched fast-intent routing. `llm_required` is an intentional expected result: it means the deterministic classifier must defer rather than guess. The evaluator never calls Groq, OpenRouter, WhatsApp, PayDunya, or any other external provider.

From `backend/`:

```bash
/home/kamsi/AI-Business-Platform/.venv/bin/python scripts/evaluate_ai_intents.py
/home/kamsi/AI-Business-Platform/.venv/bin/python scripts/evaluate_ai_intents.py --output evaluation/intent_report.json
/home/kamsi/AI-Business-Platform/.venv/bin/pytest -q test_ai_evaluation_dataset.py test_ai_observability.py test_ai_provider_failover.py
```

Update the dataset deliberately when routing behavior changes. Keep each case stable with a unique ID, message, and expected intent. Do not use real customer messages or personal data in committed fixtures. Add a regression test for every newly discovered routing defect. For provider/model quality evaluation, use a separately approved sandbox dataset and explicit credentials; do not turn ordinary pytest into a live-provider test.

## Structured operational events

The AI observability logger emits JSON events with operational metadata only:

- `agent_execution_started`, `agent_execution_completed`, `agent_execution_failed` — existing lifecycle events.
- `ai_intent_classified` — fast intent label or `llm_required` defer outcome.
- `ai_escalation_detected` — deterministic escalation reason and human-routing outcome, without the triggering message.
- `ai_provider_request_completed`, `ai_provider_request_failed` — provider, model, elapsed milliseconds, outcome, and attempts.
- `ai_provider_failover_started` — primary and configured fallback provider names.
- `ai_tool_execution_completed`, `ai_tool_execution_failed` — tenant ID, tool name, duration, and exception class where applicable.

Events intentionally exclude customer names/phones, message text, prompts, model completions, tool arguments/results, credentials, provider response bodies, and exception messages. Provider failure events expose exception class only. Do not add payload data to these events.

## Monitoring/alerting handoff

These are structured log events, not a configured metrics backend or active alerting system. Production log aggregation should parse JSON and aggregate by provider/model/tool/escalation reason/tenant, with access controls and bounded retention. Suggested initial alert thresholds (tune with real traffic):

- Provider request failure rate above 2% over 5 minutes.
- Provider fallback rate above 10% over 15 minutes.
- Provider p95 latency above 4 seconds over 10 minutes.
- Tool exception rate above 1% over 5 minutes.
- Agent execution failures above 1% over 5 minutes.
- Intent evaluation accuracy below 98% on the committed regression corpus.

Do not alert on raw message content. Add a dashboard/alert route only after a production log sink and ownership/on-call policy are selected. No external monitoring account or credentials were configured in this phase.

## Scope and limitations

- Dataset v1 evaluates deterministic fast-intent routing, not the semantic quality of live model responses.
- Existing deterministic tests cover grounded menu recommendations, menu-backed prices, order extraction/modification, payment confirmation guards, and escalation rules; live-provider response scoring still requires an isolated sandbox.
- Event logs are operational telemetry, not a durable time-series metrics store. Multi-process aggregation and alert delivery remain production infrastructure work.
- Real Groq/OpenRouter evaluation was not run; normal test configuration intentionally blanks provider credentials.
