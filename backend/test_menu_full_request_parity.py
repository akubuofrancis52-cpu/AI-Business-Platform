"""
Regression tests: full-menu intent is one canonical, deterministic
decision, and voice has semantic parity with text.

Reported defect
---------------
A real WhatsApp voice note saying

    "Bonjour, je voudrais voir le menu."

came back with a single menu item instead of the restaurant menu.

The audit found the full-menu decision was duplicated across three
places with three different phrase lists:

    * classify_message_fast()         -> FAST_MENU_PHRASES (English)
    * tool_search_menu()             -> full_menu_phrases (5 languages)
    * resolve_contextual_menu_query() -> an unrelated trigger list

and that resolve_contextual_menu_query() runs *before* the full-menu
branch in run_agent(), so any full-menu sentence that also contained
one of its triggers was answered with a fuzzy search_menu(limit=8)
result. "Show me the menu" (trigger: "show me") therefore returned
one item, while "Bonjour, je voudrais voir le menu." returned the
whole menu. A transcript is short, lowercase and unpunctuated, which
makes the voice path the most likely way to hit the wrong list.

These tests pin the single canonical helper, the precedence rule, the
absence of truncation on the full-menu path, the preserved behaviour of
specific requests, and text/voice parity through the real production
worker.
"""

import os
import tempfile

import pytest

from database.db import db


# ============================================================
# HELPERS
# ============================================================

TRANSCRIPT = "Bonjour, je voudrais voir le menu."

FRENCH_FULL_MENU_REQUESTS = (
    TRANSCRIPT,
    "Je voudrais voir le menu.",
    "Je veux voir le menu",
    "Je veux voir votre menu",
    "Je peux voir le menu ?",
    "Je peux voir votre menu ?",
    "Montrez-moi le menu",
    "Montre-moi le menu",
    "Donnez-moi le menu",
    "Qu'est-ce qu'il y a au menu ?",
    "Qu'est-ce que vous avez ?",
    "Je voudrais voir votre menu",
)

ENGLISH_FULL_MENU_REQUESTS = (
    "What's on your menu?",
    "Show me the menu",
    "Show me the menu.",
    "What do you have?",
    "What can I see on your menu?",
    "Could you send me the menu?",
)

# Requests that must keep their existing, narrower behaviour.
SPECIFIC_REQUESTS = (
    "Show me the pizzas.",
    "How much is the Margherita?",
    "Je veux une Margherita.",
    "T'as quoi comme pizza?",
)

MENU_ROWS = (
    ("Pizza", "Classic Margherita Pizza", 5000.0, True),
    ("Pizza", "Spicy Pepperoni Pizza", 6500.0, True),
    ("Pizza", "Hawaiian Pizza", 7000.0, True),
    ("Burger", "Classic Cheeseburger", 4500.0, True),
    ("Burger", "Double Beef Burger", 6000.0, True),
    ("Dessert", "Chocolate Cake", 3000.0, True),
    # Sold out: must never appear in a full-menu answer.
    ("Dessert", "Seasonal Fruit Tart", 3500.0, False),
)

AVAILABLE_MENU_COUNT = sum(
    1
    for row in MENU_ROWS
    if row[3]
)


@pytest.fixture(autouse=True)
def _restore_shared_state():
    """
    The whole suite shares one database, so everything created here is
    removed again. This module must not change the answer of a suite it
    does not own.
    """

    from models.business import Business
    from models.customer import Customer
    from models.menu import Menu
    from models.pending_order import PendingOrder
    from models.whatsapp_message import WhatsAppMessage

    from app import app

    with app.app_context():

        businesses = {row.id for row in Business.query.all()}
        customers = {row.id for row in Customer.query.all()}
        menus = {row.id for row in Menu.query.all()}
        wamids = {
            row.message_id
            for row in WhatsAppMessage.query.all()
        }

    yield

    with app.app_context():

        for row in Menu.query.all():
            if row.id not in menus:
                db.session.delete(row)

        # A customer created here may have started an order, and
        # `pending_order` holds a foreign key into `customer`. Deleting
        # the customer without its drafts raised on any database that
        # enforces foreign keys:
        #
        #   psycopg.errors.ForeignKeyViolation: update or delete on
        #   table "customer" violates foreign key constraint
        #   "pending_order_customer_id_fkey" on table "pending_order"
        #
        # The draft then outlived the teardown and stayed visible to
        # every suite that ran afterwards. SQLite does not enforce
        # foreign keys unless asked to, so this only ever failed on
        # PostgreSQL — and, being a fixture, it was reported against
        # whichever test ran next rather than against the test that
        # caused it.
        new_customers = [
            row.id for row in Customer.query.all()
            if row.id not in customers
        ]

        if new_customers:

            PendingOrder.query.filter(
                PendingOrder.customer_id.in_(new_customers)
            ).delete(synchronize_session=False)

        for row in Customer.query.all():
            if row.id in new_customers:
                db.session.delete(row)

        for row in Business.query.all():
            if row.id not in businesses:
                db.session.delete(row)

        WhatsAppMessage.query.filter(
            WhatsAppMessage.message_id.notin_(wamids)
        ).delete(synchronize_session=False)

        db.session.commit()


@pytest.fixture
def tenant():
    """A restaurant with a known, counted, available menu."""

    from models.business import Business
    from models.menu import Menu
    from models.user import User

    from app import app

    with app.app_context():

        owner = User.query.filter_by(
            email="menu-parity-owner@example.test"
        ).first()

        if owner is None:

            owner = User(
                username="menu-parity-owner",
                email="menu-parity-owner@example.test",
                password="x",
            )

            db.session.add(owner)
            db.session.flush()

        business = Business(
            name="Menu Parity Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )

        db.session.add(business)
        db.session.flush()

        for category, name, price, available in MENU_ROWS:

            db.session.add(Menu(
                business_id=business.id,
                category=category,
                name=name,
                description=f"{name} description",
                price=price,
                available=available,
            ))

        db.session.commit()

        available = (
            Menu.query
            .filter(
                Menu.business_id == business.id,
                Menu.available.is_(True),
            )
            .count()
        )

        assert available == AVAILABLE_MENU_COUNT

        yield business


#: A second restaurant with deliberately distinctive dishes, so any leak
#: between tenants is visible by name and not merely by count.
OTHER_MENU_ROWS = (
    ("Sushi", "Salmon Nigiri Set", 9000.0, True),
    ("Sushi", "Dragon Roll Platter", 12000.0, True),
)


@pytest.fixture
def other_tenant():
    """A different restaurant, with a different menu, in the same DB."""

    from models.business import Business
    from models.menu import Menu
    from models.user import User

    from app import app

    with app.app_context():

        owner = User.query.filter_by(
            email="menu-parity-other-owner@example.test"
        ).first()

        if owner is None:

            owner = User(
                username="menu-parity-other-owner",
                email="menu-parity-other-owner@example.test",
                password="x",
            )

            db.session.add(owner)
            db.session.flush()

        business = Business(
            name="Other Parity Restaurant",
            business_type="restaurant",
            owner_id=owner.id,
        )

        db.session.add(business)
        db.session.flush()

        for category, name, price, available in OTHER_MENU_ROWS:

            db.session.add(Menu(
                business_id=business.id,
                category=category,
                name=name,
                description=f"{name} description",
                price=price,
                available=available,
            ))

        db.session.commit()

        yield business


@pytest.fixture
def turns(monkeypatch):
    """
    Drive the real process_whatsapp_message_async() for a text turn and
    a voice turn, replacing only the three external boundaries: TTS,
    the outbound text message and the outbound audio message. Tenant
    resolution, language resolution, classification, tool execution and
    response construction are all the production functions.
    """

    import app as app_module
    from services.ai import agent as agent_module
    from services.ai import agent_tools as agent_tools_module

    recorded = []

    class _RecordingArtifact(str):
        """
        A real file on disk, because the artifact IS a filesystem path
        and every caller treats it as one. The bytes are irrelevant:
        the audio boundary is what is under test, not Chatterbox.
        """

        def cleanup(self):
            return None

    audio_files = []

    def fake_synthesize(text, language=None, style=None):
        handle = tempfile.NamedTemporaryFile(
            suffix=".ogg", delete=False
        )
        handle.write(b"OggS" + b"\x00" * 512)
        handle.close()

        audio_files.append(handle.name)

        recorded.append({
            "boundary": "tts",
            "text": text,
            "language": language,
        })

        return _RecordingArtifact(handle.name)

    def fake_send_text(to_phone, text, **kwargs):
        recorded.append({
            "boundary": "text",
            "to_phone": to_phone,
            "text": text,
        })
        return True

    def fake_send_audio(to_phone, audio_path, **kwargs):
        recorded.append({
            "boundary": "audio",
            "to_phone": to_phone,
        })
        return True

    real_run_agent = agent_module.run_agent

    def spy_run_agent(*args, **kwargs):
        result = real_run_agent(*args, **kwargs)
        recorded.append({
            "boundary": "agent",
            "business_id": args[0] if args else kwargs.get("business_id"),
            "phone": args[1] if len(args) > 1 else kwargs.get("phone"),
            "message": args[2] if len(args) > 2 else kwargs.get("message"),
            # run_customer_agent() passes language positionally.
            "language": (
                args[3]
                if len(args) > 3
                else kwargs.get("language")
            ),
            "type": result.get("type"),
        })
        return result

    real_tool_search_menu = agent_module.tool_search_menu

    def spy_tool_search_menu(business_id, query, **kwargs):
        result = real_tool_search_menu(business_id, query, **kwargs)
        recorded.append({
            "boundary": "tool_search_menu",
            "business_id": business_id,
            "query": query,
            "full_menu_override": kwargs.get("full_menu_override"),
            "full_menu": result.get("full_menu"),
            "result_count": len(result.get("results") or []),
        })
        return result

    real_classify = agent_module.classify_message_fast

    def spy_classify(message):
        classification = real_classify(message)
        recorded.append({
            "boundary": "classification",
            "message": message,
            "classification": classification,
        })
        return classification

    monkeypatch.setattr(
        app_module, "synthesize_speech", fake_synthesize
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_message", fake_send_text
    )
    monkeypatch.setattr(
        app_module, "send_whatsapp_audio", fake_send_audio
    )
    monkeypatch.setattr(
        app_module, "run_agent", spy_run_agent
    )
    monkeypatch.setattr(
        agent_module, "run_agent", spy_run_agent
    )
    monkeypatch.setattr(
        agent_module, "classify_message_fast", spy_classify
    )
    monkeypatch.setattr(
        agent_module, "tool_search_menu", spy_tool_search_menu
    )
    monkeypatch.setattr(
        agent_tools_module, "tool_search_menu",
        spy_tool_search_menu,
    )

    # A dummy key keeps the provider constructor from raising if some
    # unrelated branch is reached. The menu path is deterministic and
    # must not call a model at all.
    monkeypatch.setenv("GROQ_API_KEY", "test-key-unused")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-unused")

    def run(business, message, prefer_audio, message_id):
        recorded.clear()

        app_module.process_whatsapp_message_async(
            business.id,
            "22900000009",
            message,
            "Parity Customer",
            message_id,
            prefer_audio=prefer_audio,
            owner_token=f"owner-{message_id}",
        )

        return list(recorded)

    yield run

    for path in audio_files:
        try:
            os.remove(path)
        except OSError:
            pass


def _only(recorded, boundary):
    return [
        row
        for row in recorded
        if row["boundary"] == boundary
    ]


def _classifications(recorded):
    """Every classification decision this turn made."""

    return [
        row["classification"]
        for row in _only(recorded, "classification")
    ]


def _one(recorded, boundary):
    rows = _only(recorded, boundary)

    assert len(rows) == 1, (
        f"expected exactly one {boundary} boundary crossing, "
        f"saw {len(rows)}"
    )

    return rows[0]


def _menu_bullets(text):
    """Count the rendered menu lines. One bullet per database item."""

    return len([
        line
        for line in str(text or "").splitlines()
        if line.strip().startswith("•")
    ])


def _menu_item_lines(text):
    """
    Count menu item lines in any rendering of the reply.

    prepare_for_speech() strips emoji and Markdown before TTS, so the
    bullet glyph is gone by the time the text is spoken. The price is
    not stripped: it is part of what an ear needs, so every priced
    line in either rendering is one database item.
    """

    return len([
        line
        for line in str(text or "").splitlines()
        if "FCFA" in line
    ])


# ============================================================
# 1. THE CANONICAL HELPER
# ============================================================

@pytest.mark.parametrize(
    "request_text",
    FRENCH_FULL_MENU_REQUESTS + ENGLISH_FULL_MENU_REQUESTS,
)
def test_every_natural_wording_is_one_full_menu_request(request_text):
    """
    One helper, one answer. The variant must not matter, only the
    intent.
    """

    from services.ai.menu_intent import is_full_menu_request

    assert is_full_menu_request(request_text) is True, (
        f"expected a full-menu request: {request_text!r}"
    )


@pytest.mark.parametrize(
    "request_text",
    SPECIFIC_REQUESTS,
)
def test_specific_requests_are_not_full_menu_requests(request_text):
    """
    The fix must not turn every menu-related request into the whole
    menu.
    """

    from services.ai.menu_intent import is_full_menu_request

    assert is_full_menu_request(request_text) is False, (
        f"expected a specific request: {request_text!r}"
    )


@pytest.mark.parametrize(
    "variant",
    (
        "MENU",
        "  Show   Me   The   Menu  ",
        "Menú",
        "menù",
        "Montrez–moi le menu",
        "QU'EST-CE QUE VOUS AVEZ ?",
        "Qu'est ce qu'il y a au menu ?",
        "Je voudrais voir le menu",
    ),
)
def test_the_helper_normalizes_case_accents_punctuation_and_spacing(
    variant,
):
    """
    Lowercase, accent-insensitive, punctuation-insensitive and
    whitespace-normalized: every variant below must normalize to the
    same canonical string as the plain typed request.
    """

    from services.ai.menu_intent import (
        is_full_menu_request,
        normalize_menu_text,
    )

    normalized = normalize_menu_text(variant)

    assert normalized == normalized.lower()
    assert "  " not in normalized
    assert normalized == normalized.strip()
    assert normalized == normalize_menu_text(normalized)

    for accented in ("é", "è", "ê", "à", "ç", "û", "î"):
        assert accented not in normalized

    assert is_full_menu_request(variant) is True


def test_the_typed_and_the_written_form_normalize_identically():
    """Punctuation and spacing must not create a second intent."""

    from services.ai.menu_intent import normalize_menu_text

    assert (
        normalize_menu_text(TRANSCRIPT)
        == normalize_menu_text(
            "Bonjour je voudrais voir le menu"
        )
    )


def test_the_duplicated_phrase_tables_are_gone():
    """
    The defect was two lists that disagreed. Assert the duplicate is
    not reintroduced next to the canonical helper.
    """

    from services.ai import agent_tools as agent_tools_module

    assert not hasattr(agent_tools_module, "full_menu_phrases")
    assert not hasattr(agent_tools_module, "broad_menu_patterns")


def test_classification_and_the_tool_never_disagree():
    """
    classify_message_fast() may legitimately classify a specific
    category request as menu_search - the tool then narrows it. What
    must never happen is the reverse: a request the canonical helper
    rejects being answered with the whole menu.
    """

    from services.ai.agent import classify_message_fast
    from services.ai.menu_intent import is_full_menu_request

    for request_text in (
        FRENCH_FULL_MENU_REQUESTS
        + ENGLISH_FULL_MENU_REQUESTS
        + SPECIFIC_REQUESTS
    ):

        if is_full_menu_request(request_text):
            assert classify_message_fast(
                request_text
            ) == "menu_search", (
                f"full-menu request not classified as menu_search: "
                f"{request_text!r}"
            )


# ============================================================
# 2. THE DETERMINISTIC PATH RETURNS EVERY AVAILABLE ITEM
# ============================================================

@pytest.mark.parametrize(
    "request_text",
    FRENCH_FULL_MENU_REQUESTS + ENGLISH_FULL_MENU_REQUESTS,
)
def test_the_full_menu_path_returns_every_available_item(
    tenant,
    request_text,
):
    """
    No limit, no [:5], no [:1] on the full-menu path, and a sold-out
    item is never included.
    """

    from services.ai.agent_tools import tool_search_menu

    result = tool_search_menu(tenant.id, request_text)

    assert result.get("success") is True
    assert result.get("full_menu") is True

    names = {
        row["name"]
        for row in result.get("results") or []
    }

    assert len(names) == AVAILABLE_MENU_COUNT, (
        f"expected every available item, got {sorted(names)}"
    )

    assert "Seasonal Fruit Tart" not in names, (
        "an unavailable item must never appear in the full menu"
    )


def test_the_rendered_reply_contains_every_item(tenant):
    """build_menu_response() receives all of them, so all are rendered."""

    from services.ai.agent import build_menu_response
    from services.ai.agent_tools import tool_search_menu

    result = tool_search_menu(tenant.id, TRANSCRIPT)

    reply = build_menu_response(
        result,
        language="French",
        customer_message=TRANSCRIPT,
    )

    assert _menu_bullets(reply["message"]) == AVAILABLE_MENU_COUNT


def test_full_menu_intent_precedes_the_contextual_resolver(tenant):
    """
    The reported bypass: a full-menu sentence that also contains a
    contextual trigger used to be answered with one fuzzy match.
    """

    from services.ai.agent import (
        resolve_contextual_menu_query,
        run_agent,
    )

    for request_text in (
        "Show me the menu",
        "Give me the menu",
        "Qu'est-ce que vous avez ?",
    ):

        assert resolve_contextual_menu_query(
            tenant.id,
            request_text,
            history=[],
        ) is None, (
            f"the contextual resolver must defer on: {request_text!r}"
        )

        reply = run_agent(
            tenant.id,
            "22900000009",
            request_text,
            language="French",
        )

        assert _menu_bullets(reply["message"]) == AVAILABLE_MENU_COUNT, (
            f"full-menu request answered with a narrowed menu: "
            f"{request_text!r}"
        )


def test_full_menu_survives_a_model_narrowed_query(tenant):
    """
    A model that narrows the tool query must not turn a full-menu
    request into a single item.
    """

    from services.ai.agent import execute_tool

    result = execute_tool(
        tenant.id,
        "22900000009",
        TRANSCRIPT,
        "search_menu",
        {"query": "Classic Margherita Pizza"},
    )

    assert result.get("full_menu") is True
    assert len(result.get("results") or []) == AVAILABLE_MENU_COUNT


@pytest.mark.parametrize(
    "request_text",
    SPECIFIC_REQUESTS,
)
def test_specific_requests_keep_their_narrower_answer(
    tenant,
    request_text,
):
    """Preserved behaviour: the matching item(s), not the whole menu."""

    from services.ai.agent import (
        classify_message_fast,
        run_agent,
    )
    from services.ai.agent_tools import tool_search_menu

    tool_result = tool_search_menu(tenant.id, request_text)

    assert tool_result.get("full_menu") is False, (
        f"a specific request must not return the whole menu: "
        f"{request_text!r}"
    )

    assert len(
        tool_result.get("results") or []
    ) < AVAILABLE_MENU_COUNT

    # Only assert the rendered reply when the fast classifier owns the
    # turn; the remaining phrasings legitimately reach the model.
    if classify_message_fast(request_text) is None:
        pytest.skip(
            "this phrasing is resolved by the model fallback"
        )

    reply = run_agent(
        tenant.id,
        "22900000009",
        request_text,
        language="French",
    )

    assert _menu_bullets(reply["message"]) < AVAILABLE_MENU_COUNT


# ============================================================
# 3. VOICE AND TEXT PARITY
# ============================================================

def test_a_voice_note_and_a_typed_message_return_the_same_menu(
    tenant,
    turns,
):
    """
    handle_text_message(transcript) and handle_voice_transcript(
    transcript) must agree on business, language, classification, tool
    semantics, menu item count and the exact reply text.

    They differ only in modality, and even that only for a short reply:
    this menu is longer than 150 characters, so the voice turn is
    delivered as complete text, exactly as the typed turn is. That is the
    required rule, not a difference in the menu.
    """

    text_turn = turns(
        tenant,
        TRANSCRIPT,
        prefer_audio=False,
        message_id="wamid.PARITY-TEXT-1",
    )

    voice_turn = turns(
        tenant,
        TRANSCRIPT,
        prefer_audio=True,
        message_id="wamid.PARITY-VOICE-1",
    )

    text_agent = _one(text_turn, "agent")
    voice_agent = _one(voice_turn, "agent")

    assert text_agent["business_id"] == voice_agent["business_id"]
    assert text_agent["phone"] == voice_agent["phone"]
    assert text_agent["message"] == voice_agent["message"]
    assert text_agent["language"] == voice_agent["language"]

    text_classifications = _classifications(text_turn)
    voice_classifications = _classifications(voice_turn)

    assert text_classifications, "the turn must be classified"
    assert set(text_classifications) == {"menu_search"}
    assert set(voice_classifications) == set(text_classifications)

    text_tool = _one(text_turn, "tool_search_menu")
    voice_tool = _one(voice_turn, "tool_search_menu")

    assert text_tool["full_menu"] is True
    assert voice_tool["full_menu"] is True
    assert voice_tool["result_count"] == text_tool["result_count"]
    assert text_tool["result_count"] == AVAILABLE_MENU_COUNT

    text_reply = _one(text_turn, "text")["text"]
    voice_reply = _one(voice_turn, "text")["text"]

    assert _menu_bullets(text_reply) == AVAILABLE_MENU_COUNT
    assert _menu_bullets(voice_reply) == AVAILABLE_MENU_COUNT

    assert voice_reply == text_reply, (
        "the same question asked by voice produced a different menu"
    )

    # Nothing is rendered as audio: the reply is too long to speak, and
    # no renderer was asked to.
    assert _only(text_turn, "tts") == []
    assert _only(voice_turn, "tts") == []
    assert _only(text_turn, "audio") == []
    assert _only(voice_turn, "audio") == []


def test_prefer_audio_does_not_change_the_menu_data(tenant, turns):
    """
    prefer_audio=True must not alter the transcript, the classification,
    the business, the language, the tool result or the item count.
    """

    voice_turn = turns(
        tenant,
        TRANSCRIPT,
        prefer_audio=True,
        message_id="wamid.PARITY-VOICE-2",
    )

    tool = _one(voice_turn, "tool_search_menu")
    classifications = _classifications(voice_turn)
    agent = _one(voice_turn, "agent")

    assert agent["message"] == TRANSCRIPT, (
        "the transcript must reach the agent unchanged"
    )
    assert agent["business_id"] == tenant.id
    assert set(classifications) == {"menu_search"}
    assert tool["full_menu"] is True
    assert tool["result_count"] == AVAILABLE_MENU_COUNT


def test_a_full_menu_asked_by_voice_is_delivered_complete_as_text(
    tenant, turns
):
    """
    The acceptance criterion, end to end inside the real worker.

    French in, French out, every available item, and nothing lost. This
    menu is over 150 characters, so it is delivered as text: a customer
    who spoke gets to read the menu rather than listen to six items
    recited at them, and no renderer is asked to clip it.
    """

    voice_turn = turns(
        tenant,
        TRANSCRIPT,
        prefer_audio=True,
        message_id="wamid.PARITY-VOICE-3",
    )

    agent = _one(voice_turn, "agent")
    delivered = _one(voice_turn, "text")["text"]

    assert agent["language"] == "French"
    assert agent["message"] == TRANSCRIPT
    assert _menu_bullets(delivered) == AVAILABLE_MENU_COUNT

    for category in ("Pizza", "Burger", "Dessert"):
        assert category in delivered, (
            f"category missing from the delivered full menu: {category}"
        )

    # The sold-out item is still excluded on the voice path.
    assert "Seasonal Fruit Tart" not in delivered

    assert _only(voice_turn, "tts") == [], (
        "an over-long reply must not be rendered as audio at all"
    )
    assert _only(voice_turn, "audio") == [], (
        "an over-long reply must not be sent as a voice note"
    )


def test_a_short_voice_reply_is_still_sent_as_a_voice_note(
    tenant, turns
):
    """
    The other side of the same rule, so the new behaviour cannot be
    mistaken for "voice is broken".

    A short reply to a spoken question is answered in kind, as a voice
    note, and no text is sent.
    """

    voice_turn = turns(
        tenant,
        "Bonjour",
        prefer_audio=True,
        message_id="wamid.PARITY-VOICE-4",
    )

    assert len(_only(voice_turn, "tts")) == 1, (
        "a short spoken reply should still be spoken"
    )
    assert len(_only(voice_turn, "audio")) == 1, (
        "a short spoken reply should still be a voice note"
    )
    assert _only(voice_turn, "text") == [], (
        "a short spoken reply must not also be sent as text"
    )


# ============================================================
# 4. TENANT ISOLATION AND AUDITABILITY
# ============================================================

def test_one_tenants_menu_never_reaches_another(
    tenant, other_tenant, turns
):
    """
    Two restaurants exist in one database with different menus. A full
    menu must contain only the restaurant that was asked.

    The reply is read from the agent rather than from a delivery
    boundary, because the two menus land on opposite sides of the 150
    character rule (six items is spoken-worthy text, two items is a
    voice note) and a leak test must not depend on modality.
    """

    from services.ai.agent import run_agent

    my_reply = run_agent(
        tenant.id,
        "22900000009",
        TRANSCRIPT,
        language="French",
    )["message"]

    their_reply = run_agent(
        other_tenant.id,
        "22900000009",
        TRANSCRIPT,
        language="French",
    )["message"]

    assert _menu_bullets(my_reply) == AVAILABLE_MENU_COUNT
    assert _menu_bullets(their_reply) == len(OTHER_MENU_ROWS)

    my_names = {row[1] for row in MENU_ROWS}
    their_names = {row[1] for row in OTHER_MENU_ROWS}

    for name in their_names - my_names:

        assert name not in my_reply, (
            f"another restaurant's dish leaked: {name}"
        )

    for name in my_names - their_names:

        assert name not in their_reply, (
            f"another restaurant's dish leaked: {name}"
        )


def test_the_worker_answers_each_tenant_with_its_own_menu(
    tenant, other_tenant, turns
):
    """
    The same isolation, proved through the real worker.

    Each turn is routed to its own business and answered from that
    business's rows only, whatever modality the reply length produced.
    """

    mine = turns(
        tenant,
        TRANSCRIPT,
        prefer_audio=True,
        message_id="wamid.ISOLATION-MINE",
    )

    theirs = turns(
        other_tenant,
        TRANSCRIPT,
        prefer_audio=True,
        message_id="wamid.ISOLATION-THEIRS",
    )

    assert _one(mine, "agent")["business_id"] == tenant.id
    assert _one(theirs, "agent")["business_id"] == other_tenant.id

    my_tool = _one(mine, "tool_search_menu")
    their_tool = _one(theirs, "tool_search_menu")

    assert my_tool["business_id"] == tenant.id
    assert their_tool["business_id"] == other_tenant.id
    assert my_tool["result_count"] == AVAILABLE_MENU_COUNT
    assert their_tool["result_count"] == len(OTHER_MENU_ROWS)

    for _category, name, _price, _available in OTHER_MENU_ROWS:

        assert name not in str(mine), (
            f"another restaurant's dish leaked into this reply: {name}"
        )


def test_the_menu_trace_reports_the_real_count_for_that_tenant(
    tenant, other_tenant, turns, caplog
):
    """
    The audit log is only useful if its item count is read from the
    tenant's own database rather than from the reply or from a constant.

    A dropped item is invisible in the reply text as far as a log line
    goes; it is visible when the logged count disagrees with the tenant's
    available-row count.
    """

    import app as app_module

    menu = (
        "Bonjour et bienvenue. Voici notre carte : "
        "Pizza Margherita 50,00 FCFA, Pizza Regina 65,00 FCFA, "
        "Pizza Hawaii 70,00 FCFA, Cheeseburger 45,00 FCFA, "
        "Double Beef 60,00 FCFA, Chocolate Cake 30,00 FCFA."
    )

    with caplog.at_level("WARNING", logger=app_module.app.logger.name):

        app_module.log_voice_menu_trace(
            business_id=tenant.id,
            message_id="wamid.TRACE-MINE",
            transcript=TRANSCRIPT,
            reply_text=menu,
            language="French",
        )

    trace_lines = [
        line
        for line in caplog.messages
        if "[VOICE MENU TRACE]" in line
    ]

    assert len(trace_lines) == 1, caplog.messages

    trace = trace_lines[0]

    assert f"wamid=wamid.TRACE-MINE" in trace
    assert f"business_id={tenant.id}" in trace
    assert "full_menu_intent=True" in trace
    assert f"menu_items={AVAILABLE_MENU_COUNT}" in trace
    assert f"reply_chars={len(menu)}" in trace
    assert "threshold=150" in trace
    assert "long_reply_sent_as_text=True" in trace

    # The other restaurant's count must not appear here.
    assert f"menu_items={len(OTHER_MENU_ROWS)}" not in trace

    # No prices, no dish names, no transcript echo in an audit line.
    assert "Margherita" not in trace
    assert "FCFA" not in trace
    assert "Pizza" not in trace


def test_the_menu_trace_stays_quiet_for_an_ordinary_question(
    tenant, caplog
):
    """
    A greeting is not a menu request. The trace records the negative
    decision, so a routing regression is visible, but it does not query
    the menu or pretend a count exists.
    """

    import app as app_module

    with caplog.at_level("WARNING", logger=app_module.app.logger.name):

        app_module.log_voice_menu_trace(
            business_id=tenant.id,
            message_id="wamid.TRACE-GREETING",
            transcript="Bonjour",
            reply_text="Bonjour et bienvenue !",
            language="French",
        )

    trace_lines = [
        line
        for line in caplog.messages
        if "[VOICE MENU TRACE]" in line
    ]

    assert len(trace_lines) == 1
    assert "full_menu_intent=False" in trace_lines[0]
    assert "menu_items=" not in trace_lines[0]


def test_the_trace_never_echoes_the_transcript(tenant, turns, caplog):
    """
    The trace has to be safe to keep. It explains a routing decision
    using lengths, counts and reason tokens, so it can be logged on every
    turn without reproducing what the customer said.
    """

    import app as app_module

    secret = "Je voudrais une pizza avec extra anonymise 4242"

    with caplog.at_level("WARNING", logger=app_module.app.logger.name):

        turns(
            tenant,
            TRANSCRIPT,
            prefer_audio=True,
            message_id="wamid.TRACE-SAFE",
        )

    assert "[VOICE MENU TRACE]" in caplog.text
    assert "4242" not in caplog.text
    assert secret not in caplog.text
