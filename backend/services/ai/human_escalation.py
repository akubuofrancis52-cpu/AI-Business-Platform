"""Conservative, deterministic escalation rules for high-risk support messages."""

from __future__ import annotations

import re
import unicodedata

from services.ai.observability import emit_ai_event


_RULES = (
    (
        "explicit_human_request",
        re.compile(
            r"\b(?:speak to (?:a )?(?:human|person|someone|staff|manager|representative)|talk to (?:a )?(?:human|person|someone|staff|manager|representative)|speak with someone|talk with someone|real person|human support|customer service|someone from (?:the )?team|"
            r"parler à (?:un |une )?(?:humain|personne|responsable|conseiller)|parler à quelqu['’]un|parler avec quelqu['’]un|parler avec (?:un |une )?(?:humain|responsable)|je (?:veux|voudrais|souhaite) parler à (?:un |une )?(?:humain|personne|responsable|conseiller|quelqu['’]un)|service client)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "allergy_or_intolerance",
        re.compile(
            r"\b(?:allerg(?:y|ies|ic)|allergie|allergique|intoleran(?:t|ce)|intolérance|intolerance)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "payment_dispute_or_refund",
        re.compile(
            r"\b(?:charged twice|double charged|payment dispute|refund|chargeback|remboursement|rembours(?:e|er|é)|paiement en double|débité|débitée|debit twice)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "customer_complaint",
        re.compile(
            r"\b(?:complaint|complain|not satisfied|unacceptable|réclamation|reclamation|plainte|pas satisfait|pas satisfaite|mécontent|mecontent|insatisfait|insatisfaite)\b",
            re.IGNORECASE,
        ),
    ),
)


def detect_human_escalation(message: str | None) -> str | None:
    """Return a stable escalation reason for explicit/high-risk signals only.

    This deliberately avoids guessing model confidence. Ambiguous cases remain
    with the agent; clear human requests, allergy concerns, payment disputes,
    and complaints are routed to staff before any automated business action.
    """
    if not message:
        return None
    normalized = unicodedata.normalize("NFKC", str(message)).strip()
    if not normalized:
        return None
    for reason, pattern in _RULES:
        if pattern.search(normalized):
            emit_ai_event(
                "ai_escalation_detected",
                outcome="routed_to_human",
                reason=reason,
            )
            return reason
    return None
