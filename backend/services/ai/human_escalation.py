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
        "privacy_or_data_request",
        re.compile(
            r"\b(?:delete (?:all )?my data|erase (?:all )?my data|remove all my data|delete (?:all )?my personal data|erase (?:all )?my personal data|delete my personal information|erase my personal information|forget everything about me|forget everything you know about me|delete my account|remove my account|right to erasure|"
            r"supprime(?:r)? mes donn(?:ees|ées)|efface(?:r)? mes donn(?:ees|ées)|supprime(?:r)? mes informations personnelles|efface(?:r)? mes informations personnelles|oublie tout ce que tu sais sur moi|supprime(?:r)? mon compte|efface(?:r)? mon compte)\b",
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
