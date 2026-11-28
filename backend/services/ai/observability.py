"""Privacy-safe structured telemetry for AI provider and tool execution."""
from __future__ import annotations

import json
import logging
import time
from functools import wraps

logger = logging.getLogger("services.ai.observability")


def emit_ai_event(event: str, **fields) -> None:
    """Log allow-listed operational metadata only; never prompt/customer data."""
    allowed = {
        "business_id", "provider", "model", "duration_ms", "outcome",
        "attempt_count", "error_type", "tool_name", "result_success",
        "fallback_provider", "stage", "intent", "reason",
    }
    payload = {"event": str(event)}
    for key, value in fields.items():
        if key not in allowed or value is None:
            continue
        if key == "business_id":
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
        if key in {"duration_ms"}:
            try:
                value = round(max(0.0, float(value)), 2)
            except (TypeError, ValueError):
                continue
        if key in {"attempt_count"}:
            try:
                value = max(0, int(value))
            except (TypeError, ValueError):
                continue
        if isinstance(value, (str, int, float, bool)):
            payload[key] = value
    logger.info(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def observe_tool(tool_name: str):
    """Decorate a tenant-scoped AI tool without logging arguments or results."""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            business_id = kwargs.get("business_id")
            if business_id is None and args:
                business_id = args[0]
            started = time.perf_counter()
            try:
                result = function(*args, **kwargs)
            except Exception as exc:
                emit_ai_event(
                    "ai_tool_execution_failed",
                    business_id=business_id,
                    tool_name=tool_name,
                    duration_ms=(time.perf_counter() - started) * 1000,
                    outcome="error",
                    error_type=type(exc).__name__,
                )
                raise
            result_success = result.get("success") if isinstance(result, dict) and "success" in result else None
            emit_ai_event(
                "ai_tool_execution_completed",
                business_id=business_id,
                tool_name=tool_name,
                duration_ms=(time.perf_counter() - started) * 1000,
                outcome="completed",
                result_success=result_success,
            )
            return result
        return wrapped
    return decorate
