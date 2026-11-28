"""
Execution permissions for AI agent request contexts.

Production operations remain enabled by default.
Developer playground requests can disable order mutations
without changing permissions for concurrent requests.
"""

from contextvars import ContextVar


ORDER_MUTATIONS_ALLOWED = ContextVar(
    "botify_order_mutations_allowed",
    default=True,
)


def order_mutations_enabled():
    return ORDER_MUTATIONS_ALLOWED.get()


def order_mutations_blocked_result():
    return {
        "success": False,
        "blocked": True,
        "reason": "playground_order_actions_disabled",
        "message": (
            "Order actions are disabled in this developer "
            "playground. I can still help with menu questions "
            "and recommendations."
        ),
    }
