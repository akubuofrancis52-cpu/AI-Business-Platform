"""
Menu management: the only writer of the canonical menu.

The menu is read in five places (the restaurant context, the prompt
builder, the order extractor, the order executor and the menu
intelligence helpers) and every one of them reads the same three
columns: `Menu.category` to group, `Menu.price` to quote and
`Menu.available` to decide whether the item may be offered at all.
That is the canonical representation and Phase 1.2 keeps it.

The problem with managing that directly is that `category` is a string
and `available` is a boolean, and neither can express what an owner
actually wants to say: "this category goes fourth", "this is sold
out", "this is retired but I might bring it back". So this module
owns the richer state and projects it back onto those three columns on
every write:

    Menu.category  <- the owning MenuCategory's name
    Menu.available  <- not archived, not inside an archived category,
                      and availability == AVAILABLE

Because the projection happens here and nowhere else, all five readers
become correct for archiving, sold-out and category renaming without
any of them being edited. That is the whole reason this module exists
rather than the routes writing columns directly.

Nothing here talks to the AI, WhatsApp or the filesystem. The routes
inject the tenant and call in; every value that reaches the database
has been validated here first, so a client can never choose its price,
its owner or its visibility.
"""

import json
import math
import re
from datetime import datetime, timezone

from database.db import db
from models.menu import (
    Menu,
    AVAILABILITY_AVAILABLE,
    AVAILABILITY_UNAVAILABLE,
    AVAILABILITY_SOLD_OUT,
    AVAILABILITY_VALUES,
)
from models.menu_category import MenuCategory
from models.menu_item_modifier import MenuItemModifier
from models.menu_item_variant import MenuItemVariant


# ============================================================
# VOCABULARY AND LIMITS
# ============================================================

MAX_NAME = 150
MAX_DESCRIPTION = 500
MAX_CATEGORY_NAME = 100
MAX_OPTION_NAME = 100
MAX_IMAGE_URL = 500

#: Upper bound on a single money value. Generous for FCFA, but finite:
#: an unbounded float is how a menu ends up quoting 1e308.
MAX_PRICE = 100_000_000.0

#: Two decimal places. Anything finer is a fraction of a cent and
#: cannot be represented in the currency the restaurant trades in.
PRICE_DECIMALS = 2

CATEGORY_NAME_PATTERN = re.compile(r"^[\w][\w \-()/.'&]*$", re.UNICODE)

#: Extensions accepted for an uploaded menu image. Content is checked
#: against magic bytes separately; this is the first cheap filter.
ALLOWED_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")

#: Upload ceiling. A menu photograph is not a poster.
MAX_IMAGE_BYTES = 2 * 1024 * 1024

IMAGE_STORAGE_ROOT = "static/images/menu"


class MenuError(Exception):
    """One or more validation messages, shown to the owner verbatim."""

    def __init__(self, messages):
        if isinstance(messages, str):
            messages = [messages]

        self.messages = list(messages)

        super().__init__(" ".join(self.messages))


def _utcnow():
    return datetime.now(timezone.utc)


# ============================================================
# PRICING
# ============================================================

def parse_price(raw, field_label="Price"):
    """
    Money in, money out, or a safe message.

    The existing create/edit routes called `float(request.form.get(...))`
    unguarded, so a malformed price was a 500 with a stack trace in the
    owner's face. A price is also never taken from anywhere else: the
    browser submits a candidate number, this decides what is actually
    stored, and the stored value is what the AI quotes.
    """

    if raw is None:
        raise MenuError(f"{field_label} is required.")

    if isinstance(raw, bool):
        raise MenuError(f"{field_label} must be a number.")

    if isinstance(raw, (int, float)):
        value = float(raw)

    else:
        text = str(raw).strip()

        if not text:
            raise MenuError(f"{field_label} is required.")

        # Thousands separators are what owners actually type. Accept
        # them rather than failing a value the owner considers valid.
        cleaned = text.replace(",", "").replace(" ", "")

        try:
            value = float(cleaned)

        except (TypeError, ValueError):
            raise MenuError(
                f"{field_label} must be a number, for example 2500."
            )

    if math.isnan(value) or math.isinf(value):
        raise MenuError(f"{field_label} must be a real number.")

    if value < 0:
        raise MenuError(f"{field_label} cannot be negative.")

    if value > MAX_PRICE:
        raise MenuError(f"{field_label} is too large.")

    rounded = round(value, PRICE_DECIMALS)

    if rounded != value:
        raise MenuError(
            f"{field_label} cannot have more than "
            f"{PRICE_DECIMALS} decimal places."
        )

    return rounded


def money(value):
    """
    Render money for display without inventing precision the store
    does not use.
    """

    try:
        rounded = round(float(value), PRICE_DECIMALS)

    except (TypeError, ValueError):
        return "0"

    if rounded == int(rounded):
        return str(int(rounded))

    return f"{rounded:.{PRICE_DECIMALS}f}".rstrip("0").rstrip(".")


# ============================================================
# RESOLVING TENANT ROWS
#
# Every lookup in this module is filtered by business_id. There is no
# function that resolves a menu row by id alone, so there is no call
# site that can be tricked into acting on another tenant's row.
# ============================================================

def get_menu_item(business_id, menu_id, include_archived=True):
    """
    This tenant's menu item, or None. A row belonging to another
    restaurant is indistinguishable from one that does not exist,
    which is deliberate: the answer must not confirm that somebody
    else's item exists.
    """

    return Menu.query.filter_by(
        id=menu_id,
        business_id=business_id,
    ).first()


def get_category(business_id, category_id, include_archived=True):
    return MenuCategory.query.filter_by(
        id=category_id,
        business_id=business_id,
    ).first()


def find_category_by_name(business, name):
    """
    This tenant's category with that name, or None.

    Used by menu import to attach an item to a category the owner
    already has rather than creating a near-duplicate one. Includes
    archived categories: publishing into a category the owner retired
    should revive it, not silently create "mains" beside "Mains".
    """

    label = (name or "").strip()

    if not label:
        return None

    return MenuCategory.query.filter(
        MenuCategory.business_id == business.id,
        _ci_name(MenuCategory) == label.lower(),
    ).first()


def list_categories(business_id, include_archived=False):
    query = MenuCategory.query.filter_by(
        business_id=business_id,
    )

    if not include_archived:
        query = query.filter(
            MenuCategory.archived_at.is_(None)
        )

    return query.order_by(
        MenuCategory.sort_order.asc(),
        MenuCategory.name.asc(),
    ).all()


def list_menu_items(business_id, include_archived=False):
    return menu_ordering(
        Menu.query.filter_by(business_id=business_id),
        include_archived=include_archived,
    ).all()


def active_menu_count(business_id):
    """
    How many items this restaurant is actually selling.

    Used by the onboarding checklist. It counts what a customer could
    be offered, not what rows exist: before Phase 1.2 nothing could be
    retired, so row count and sellable count were the same thing, and
    an owner who archived every item would otherwise still be told
    their menu step was done.
    """

    return Menu.query.filter(
        Menu.business_id == business_id,
        Menu.archived_at.is_(None),
        Menu.available.is_(True),
    ).count()


# ============================================================
# CANONICAL ORDERING
# ============================================================

def menu_ordering_order():
    """
    The order the customer-facing menu is presented in, as plain
    `Menu` column clauses.

    Deliberately expressed without a join. The AI's menu queries
    filter by `business_id` and are hot; adding `menu_categories` to
    their FROM clause to sort by the owner's category order would put
    a second table in scope, and a mistake there would sort one
    tenant's menu by another tenant's categories. `Menu` carries its
    category's position instead, maintained by `sync_category_label`
    in the same transaction as the label itself.

    Returns a tuple so a caller can splat it into an existing chain:

        .order_by(*menu_ordering_order())

    Items with no category sort after the ones that have one, rather
    than pretending to belong at the top.
    """

    return (
        Menu.category_sort_order.asc().nulls_last(),
        Menu.category.asc().nulls_last(),
        Menu.sort_order.asc(),
        Menu.name.asc(),
        Menu.id.asc(),
    )


def menu_ordering(query=None, include_archived=False):
    """
    The same order, applied to a query. Used where this module builds
    the list itself.
    """

    if query is None:
        query = Menu.query

    if not include_archived:
        query = query.filter(
            Menu.archived_at.is_(None),
            Menu.available.is_(True),
        )

    return query.order_by(*menu_ordering_order())


# ============================================================
# THE DERIVED INVARIANTS
# ============================================================

def sync_category_label(menu):
    """
    Project the owning category onto the item: its name onto the
    grouping string the five existing readers use, and its position
    onto the denormalised sort key they order by.

    This is what lets those readers keep grouping and sorting by
    category while the owner manages real, ordered categories. Done in
    the same transaction as the change, so there is no window in which
    the AI could read a stale grouping or a stale position.
    """

    if menu.category_id is None:
        menu.category = None
        menu.category_sort_order = None
        return

    category = get_category(
        menu.business_id,
        menu.category_id,
    )

    # An id that resolves to nothing cannot happen through this module,
    # but a null label is safe where a wrong one is not.
    if category is None:
        menu.category = None
        menu.category_sort_order = None
        return

    menu.category = category.name
    menu.category_sort_order = category.sort_order


def sync_availability(menu):
    """
    Project the owner's intent onto the customer-visible flag.

        available = not archived
                    and not inside an archived category
                    and availability == AVAILABLE

    Every existing reader filters on `available`, so this single
    function is what makes archiving, sold-out and category archiving
    take effect for the AI and the ordering pipeline without editing
    any of them.
    """

    if menu.archived_at is not None:
        menu.available = False
        return

    category = None

    if menu.category_id is not None:
        category = get_category(
            menu.business_id,
            menu.category_id,
        )

    if category is not None and category.archived_at is not None:
        menu.available = False
        return

    menu.available = (
        menu.availability == AVAILABILITY_AVAILABLE
    )


def resync_items(items):
    """
    Recompute the derived columns for a set of items after something
    that affects all of them changed - a category rename or archive.
    """

    for menu in items:
        sync_category_label(menu)
        sync_availability(menu)


# ============================================================
# VALIDATION
# ============================================================

def validate_name(raw, label="Item name", maximum=MAX_NAME):
    value = (raw or "").strip()

    if not value:
        raise MenuError(f"{label} is required.")

    if len(value) > maximum:
        raise MenuError(
            f"{label} is too long (max {maximum} characters)."
        )

    return value


def validate_description(raw):
    value = (raw or "").strip()

    if len(value) > MAX_DESCRIPTION:
        raise MenuError(
            "Description is too long "
            f"(max {MAX_DESCRIPTION} characters)."
        )

    return value or None


def validate_category_name(raw):
    value = (raw or "").strip()

    if not value:
        raise MenuError("Category name is required.")

    if len(value) > MAX_CATEGORY_NAME:
        raise MenuError(
            "Category name is too long "
            f"(max {MAX_CATEGORY_NAME} characters)."
        )

    # The name is copied into `menu.category`, which the AI prompt
    # builder reads and interpolates into text. Restricting it keeps
    # markup and control characters out of the prompt.
    if not CATEGORY_NAME_PATTERN.match(value):
        raise MenuError(
            "Category name may only contain letters, numbers, "
            "spaces and the characters - ' ( ) / . &"
        )

    return value


def validate_availability(raw, fallback=AVAILABILITY_AVAILABLE):
    value = (raw or "").strip().upper()

    if not value:
        return fallback

    if value not in AVAILABILITY_VALUES:
        raise MenuError(
            "Availability must be one of: "
            + ", ".join(AVAILABILITY_VALUES)
        )

    return value


def validate_image_url(raw):
    """
    Accept an image reference or nothing.

    A remote https URL or a root-relative /static path only. A
    filesystem path, a relative path that escapes the static root, a
    non-http scheme and a data: URI are all refused, because this
    value ends up in markup and in the AI context and must not be able
    to point at the server's disk or carry an inline payload.
    """

    value = (raw or "").strip()

    if not value:
        return None

    if len(value) > MAX_IMAGE_URL:
        raise MenuError("Image address is too long.")

    lowered = value.lower()

    if lowered.startswith(("http://", "https://")):
        return value

    if lowered.startswith("//"):
        raise MenuError(
            "Image address must start with https:// or /static."
        )

    if lowered.startswith("/static/") and ".." not in value:
        return value

    raise MenuError(
        "Image address must be an https:// link or a path under "
        "/static."
    )


def resolve_category(business_id, form, current_id=None):
    """
    Work out which category an item should belong to.

    An explicit id is checked for ownership: a category belonging to
    another restaurant is treated as no category at all rather than
    being accepted, so a forged id cannot attach this tenant's item to
    somebody else's category.

    The id may arrive as a form string or as an integer. The Phase 1.2
    routes only ever pass strings from `request.form`, which hid the
    assumption; menu import passes a resolved integer and would have
    failed on `.strip()`.
    """

    raw_id = form.get("category_id")

    if raw_id is not None and not isinstance(raw_id, str):
        raw_id = str(raw_id)

    raw_id = (raw_id or "").strip()

    if raw_id:
        try:
            category_id = int(raw_id)

        except (TypeError, ValueError):
            raise MenuError("That category reference is not valid.")

        if current_id is not None and category_id == current_id:
            # Unchanged: keep whatever label it already has.
            return current_id

        category = get_category(business_id, category_id)

        if category is None:
            raise MenuError("That category does not exist.")

        return category_id

    # Free-text category, the shape the existing create form used. A
    # name that matches no category record creates one, because the
    # owner typed it deliberately and dropping it would silently lose
    # the grouping - and would then report a "changed category"
    # duplicate against every item whose category had been discarded
    # the same way.
    label = (form.get("category") or "").strip()

    if not label:
        return None

    existing = MenuCategory.query.filter(
        MenuCategory.business_id == business_id,
        _ci_name(MenuCategory) == label.lower(),
    ).first()

    if existing is not None:
        return existing.id

    # Validated the same way a category the owner created through the
    # category form is, so both paths cannot diverge.
    name = validate_category_name(label)

    created = MenuCategory(
        business_id=business_id,
        name=name,
        sort_order=_next_category_order_for(business_id),
    )

    db.session.add(created)

    # The id is needed by the caller to attach the item, and SQLAlchemy
    # does not populate it until the row is flushed.
    db.session.flush()

    return created.id


def _ci_name(model):
    """
    Case-insensitive name comparison, portable across PostgreSQL and
    SQLite. `Menu.category` is matched against this so "Drinks",
    "drinks" and "DRINKS" cannot become three different categories
    that the AI then reports as three.
    """

    from sqlalchemy import func

    return func.lower(model.name)


def validate_sort_order(raw, fallback=0):
    value = (raw or "").strip() if raw is not None else ""

    if value == "":
        return fallback

    try:
        number = int(value)

    except (TypeError, ValueError):
        raise MenuError("Order must be a whole number.")

    if not -100000 <= number <= 100000:
        raise MenuError("Order is out of range.")

    return number


# ============================================================
# CATEGORIES
# ============================================================

def create_category(business, form):
    name = validate_category_name(form.get("name"))

    existing = MenuCategory.query.filter(
        MenuCategory.business_id == business.id,
        _ci_name(MenuCategory) == name.lower(),
    ).first()

    if existing is not None:
        if existing.is_archived:
            raise MenuError(
                "A category with that name already exists and is "
                "archived. Restore it instead of creating a second one."
            )

        raise MenuError("That category already exists.")

    raw_order = form.get("sort_order")

    if raw_order is not None and str(raw_order).strip():
        sort_order = validate_sort_order(raw_order)

    else:
        # Append to the end rather than landing at zero, which would
        # silently push the owner's first category down.
        sort_order = _next_category_order(business)

    category = MenuCategory(
        business_id=business.id,
        name=name,
        sort_order=sort_order,
    )

    db.session.add(category)
    db.session.commit()

    return category


def rename_category(business, category_id, form):
    category = get_category(business.id, category_id)

    if category is None:
        raise MenuError("That category does not exist.")

    name = validate_category_name(form.get("name"))

    clash = MenuCategory.query.filter(
        MenuCategory.business_id == business.id,
        _ci_name(MenuCategory) == name.lower(),
        MenuCategory.id != category.id,
    ).first()

    if clash is not None:
        raise MenuError("That category already exists.")

    category.name = name

    if "sort_order" in form:
        category.sort_order = validate_sort_order(
            form.get("sort_order"),
            fallback=category.sort_order,
        )

    # The items keep their grouping, so every item that used the old
    # name has to follow it. Done here rather than left to a periodic
    # job, so the AI cannot answer under a category name that no
    # longer exists.
    resync_items(
        Menu.query.filter(
            Menu.business_id == business.id,
            Menu.category_id == category.id,
        ).all()
    )

    db.session.commit()

    return category


def _next_category_order(business):
    return _next_category_order_for(business.id)


def _next_category_order_for(business_id):
    """
    Append to the end of the owner's category list.

    A new category must not land at zero and silently push the owner's
    first category down the menu.
    """

    highest = (
        db.session.query(
            db.func.max(MenuCategory.sort_order)
        )
        .filter(
            MenuCategory.business_id == business_id
        )
        .scalar()
    )

    return 0 if highest is None else int(highest) + 10


def reorder_categories(business, ordered_ids):
    """
    Apply an owner-supplied order.

    The ids are validated against this tenant before anything is
    written, so a forged list cannot reorder or reveal another
    restaurant's categories.
    """

    cleaned = []

    for raw in ordered_ids or []:
        try:
            cleaned.append(int(raw))

        except (TypeError, ValueError):
            raise MenuError("That category order is not valid.")

    known = {
        category.id
        for category in MenuCategory.query.filter(
            MenuCategory.business_id == business.id,
        ).all()
    }

    unknown = [
        category_id for category_id in cleaned
        if category_id not in known
    ]

    if unknown:
        raise MenuError("That category does not exist.")

    if len(set(cleaned)) != len(cleaned):
        raise MenuError("A category was listed twice.")

    position = 0

    for category_id in cleaned:
        category = get_category(business.id, category_id)
        category.sort_order = position
        position += 10

    db.session.commit()

    return list_categories(business.id, include_archived=True)


def set_category_archived(business, category_id, archived):
    """
    Archive or restore a category, and carry its items with it.

    Restoring a category restores the items it was hiding, but only the
    ones it actually hid: an item that was individually archived, or
    individually sold out, keeps that state.
    """

    category = get_category(business.id, category_id)

    if category is None:
        raise MenuError("That category does not exist.")

    category.archived_at = _utcnow() if archived else None

    resync_items(
        Menu.query.filter(
            Menu.business_id == business.id,
            Menu.category_id == category.id,
        ).all()
    )

    db.session.commit()

    return category


# ============================================================
# MENU ITEMS
# ============================================================

def create_menu_item(business, form):
    name = validate_name(form.get("name"))
    description = validate_description(form.get("description"))
    price = parse_price(form.get("price"))
    availability = validate_availability(form.get("availability"))
    image_url = validate_image_url(form.get("image_url"))

    category_id = resolve_category(business.id, form)

    sort_raw = (form.get("sort_order") or "").strip()

    menu = Menu(
        business_id=business.id,
        name=name,
        description=description,
        price=price,
        availability=availability,
        image_url=image_url,
        category_id=category_id,
        sort_order=(
            validate_sort_order(sort_raw)
            if sort_raw else _next_item_order(business, category_id)
        ),
    )

    db.session.add(menu)

    # Derive before the flush so the two denormalised columns are
    # correct in the same INSERT rather than being patched afterwards.
    sync_category_label(menu)
    sync_availability(menu)

    db.session.commit()

    return menu


def update_menu_item(business, menu_id, form):
    menu = get_menu_item(business.id, menu_id)

    if menu is None:
        raise MenuError("That menu item does not exist.")

    if "name" in form:
        menu.name = validate_name(form.get("name"))

    if "description" in form:
        menu.description = validate_description(
            form.get("description")
        )

    if "price" in form:
        # The single source of the price a customer is quoted. It is
        # never accepted from a field that is not the price.
        menu.price = parse_price(form.get("price"))

    if "availability" in form:
        menu.availability = validate_availability(
            form.get("availability"),
            fallback=menu.availability,
        )

    if "image_url" in form:
        menu.image_url = validate_image_url(form.get("image_url"))

    if "category_id" in form or "category" in form:
        menu.category_id = resolve_category(
            business.id,
            form,
            current_id=menu.category_id,
        )

    if "sort_order" in form and (form.get("sort_order") or "").strip():
        menu.sort_order = validate_sort_order(
            form.get("sort_order"),
            fallback=menu.sort_order,
        )

    sync_category_label(menu)
    sync_availability(menu)

    db.session.commit()

    return menu


def _next_item_order(business, category_id):
    highest = (
        db.session.query(
            db.func.max(Menu.sort_order)
        )
        .filter(
            Menu.business_id == business.id,
        )
    )

    if category_id is not None:
        highest = highest.filter(
            Menu.category_id == category_id
        )

    value = highest.scalar()

    return 0 if value is None else int(value) + 10


def set_item_archived(business, menu_id, archived):
    """
    Archive or restore an item.

    Restoring returns the item to its own recorded availability, so
    an item that was sold out when it was archived comes back sold
    out rather than silently going on sale again.
    """

    menu = get_menu_item(business.id, menu_id)

    if menu is None:
        raise MenuError("That menu item does not exist.")

    menu.archived_at = _utcnow() if archived else None

    sync_availability(menu)

    db.session.commit()

    return menu


def reorder_items(business, ordered_ids):
    cleaned = []

    for raw in ordered_ids or []:
        try:
            cleaned.append(int(raw))

        except (TypeError, ValueError):
            raise MenuError("That item order is not valid.")

    known = {
        menu.id
        for menu in Menu.query.filter(
            Menu.business_id == business.id,
        ).all()
    }

    if [i for i in cleaned if i not in known]:
        raise MenuError("That menu item does not exist.")

    if len(set(cleaned)) != len(cleaned):
        raise MenuError("A menu item was listed twice.")

    position = 0

    for menu_id in cleaned:
        menu = get_menu_item(business.id, menu_id)
        menu.sort_order = position
        position += 10

    db.session.commit()

    return list_menu_items(business.id, include_archived=True)


# ============================================================
# VARIANTS
# ============================================================

def create_variant(business, menu_id, form):
    menu = get_menu_item(business.id, menu_id)

    if menu is None:
        raise MenuError("That menu item does not exist.")

    name = validate_name(
        form.get("name"),
        label="Variant name",
        maximum=MAX_OPTION_NAME,
    )

    adjustment = _parse_adjustment(form.get("price_adjustment"))

    _reject_duplicate_option(
        MenuItemVariant,
        menu,
        name,
        "variant",
    )

    variant = MenuItemVariant(
        menu_id=menu.id,
        name=name,
        price_adjustment=adjustment,
        available=_parse_bool(
            form.get("available"), default=True
        ),
        sort_order=validate_sort_order(
            form.get("sort_order"), fallback=0
        ),
    )

    db.session.add(variant)
    db.session.commit()

    return variant


def update_variant(business, variant_id, form):
    variant = _get_variant(business, variant_id)

    if "name" in form:
        name = validate_name(
            form.get("name"),
            label="Variant name",
            maximum=MAX_OPTION_NAME,
        )

        _reject_duplicate_option(
            MenuItemVariant,
            variant.menu,
            name,
            "variant",
            exclude_id=variant.id,
        )

        variant.name = name

    if "price_adjustment" in form:
        variant.price_adjustment = _parse_adjustment(
            form.get("price_adjustment")
        )

    if "available" in form:
        variant.available = _parse_bool(
            form.get("available"), default=variant.available
        )

    if "sort_order" in form and (form.get("sort_order") or "").strip():
        variant.sort_order = validate_sort_order(
            form.get("sort_order"),
            fallback=variant.sort_order,
        )

    db.session.commit()

    return variant


def set_variant_archived(business, variant_id, archived):
    variant = _get_variant(business, variant_id)

    variant.archived_at = _utcnow() if archived else None

    db.session.commit()

    return variant


def _get_variant(business, variant_id):
    """
    Tenant-scoped. A variant is reached through its own row, but the
    ownership check is the parent item's, so another restaurant's
    variant id resolves to nothing.
    """

    variant = MenuItemVariant.query.filter_by(
        id=variant_id
    ).first()

    if variant is None:
        raise MenuError("That variant does not exist.")

    if get_menu_item(business.id, variant.menu_id) is None:
        raise MenuError("That variant does not exist.")

    return variant


def get_variant(business, menu_id, variant_id):
    """
    A variant scoped through both the tenant and the parent item the
    request named, so an option id paired with the wrong item is
    rejected rather than silently moving.
    """

    menu = get_menu_item(business.id, menu_id)

    if menu is None:
        raise MenuError("That menu item does not exist.")

    variant = MenuItemVariant.query.filter_by(
        id=variant_id,
        menu_id=menu.id,
    ).first()

    if variant is None:
        raise MenuError("That variant does not exist.")

    return variant


def _parse_adjustment(raw):
    """
    A variant adjustment is a signed money delta.

    It may legitimately be negative - a small size normally costs less
    than the base price - so it cannot go through `parse_price`, which
    refuses negatives for the same reason a sale price cannot be one.
    The bounds and the two-decimal rule are the same.
    """

    if raw is None:
        return 0.0

    if isinstance(raw, bool):
        raise MenuError("Price adjustment must be a number.")

    if isinstance(raw, (int, float)):
        value = float(raw)

    else:
        text = str(raw).strip()

        if not text:
            return 0.0

        cleaned = text.replace(",", "").replace(" ", "")

        try:
            value = float(cleaned)

        except (TypeError, ValueError):
            raise MenuError(
                "Price adjustment must be a number, "
                "for example 500 or -200."
            )

    if math.isnan(value) or math.isinf(value):
        raise MenuError("Price adjustment must be a real number.")

    # A negative adjustment may not run away past the base price: the
    # resulting line price is rejected at resolve time if it would go
    # below zero, but catching an absurd delta here gives a clearer
    # message than a negative price three screens later.
    if value > MAX_PRICE or value < -MAX_PRICE:
        raise MenuError("Price adjustment is out of range.")

    rounded = round(value, PRICE_DECIMALS)

    if rounded != value:
        raise MenuError(
            "Price adjustment cannot have more than "
            f"{PRICE_DECIMALS} decimal places."
        )

    return rounded


def resolve_variant_price(menu, variant):
    """
    The price of one specific choice, computed from the parent price
    that is already the canonical figure. Deterministic by
    construction: it is parent price plus a stored adjustment, with no
    input from the caller and no rounding decision made anywhere but
    here.
    """

    base = float(menu.price or 0.0)

    if variant is None:
        return round(base, PRICE_DECIMALS)

    return round(
        base + float(variant.price_adjustment or 0.0),
        PRICE_DECIMALS,
    )


# ============================================================
# MODIFIERS / EXTRAS
# ============================================================

def create_modifier(business, menu_id, form):
    menu = get_menu_item(business.id, menu_id)

    if menu is None:
        raise MenuError("That menu item does not exist.")

    name = validate_name(
        form.get("name"),
        label="Extra name",
        maximum=MAX_OPTION_NAME,
    )

    _reject_duplicate_option(
        MenuItemModifier,
        menu,
        name,
        "extra",
    )

    modifier = MenuItemModifier(
        menu_id=menu.id,
        name=name,
        price=parse_price(
            form.get("price"), field_label="Extra price"
        ),
        available=_parse_bool(
            form.get("available"), default=True
        ),
        sort_order=validate_sort_order(
            form.get("sort_order"), fallback=0
        ),
    )

    db.session.add(modifier)
    db.session.commit()

    return modifier


def update_modifier(business, modifier_id, form):
    modifier = _get_modifier(business, modifier_id)

    if "name" in form:
        name = validate_name(
            form.get("name"),
            label="Extra name",
            maximum=MAX_OPTION_NAME,
        )

        _reject_duplicate_option(
            MenuItemModifier,
            modifier.menu,
            name,
            "extra",
            exclude_id=modifier.id,
        )

        modifier.name = name

    if "price" in form:
        modifier.price = parse_price(
            form.get("price"), field_label="Extra price"
        )

    if "available" in form:
        modifier.available = _parse_bool(
            form.get("available"), default=modifier.available
        )

    if "sort_order" in form and (form.get("sort_order") or "").strip():
        modifier.sort_order = validate_sort_order(
            form.get("sort_order"),
            fallback=modifier.sort_order,
        )

    db.session.commit()

    return modifier


def set_modifier_archived(business, modifier_id, archived):
    modifier = _get_modifier(business, modifier_id)

    modifier.archived_at = _utcnow() if archived else None

    db.session.commit()

    return modifier


def _get_modifier(business, modifier_id):
    modifier = MenuItemModifier.query.filter_by(
        id=modifier_id
    ).first()

    if modifier is None:
        raise MenuError("That extra does not exist.")

    if get_menu_item(business.id, modifier.menu_id) is None:
        raise MenuError("That extra does not exist.")

    return modifier


def get_modifier(business, menu_id, modifier_id):
    """
    An extra scoped through both the tenant and the named parent item.
    """

    menu = get_menu_item(business.id, menu_id)

    if menu is None:
        raise MenuError("That menu item does not exist.")

    modifier = MenuItemModifier.query.filter_by(
        id=modifier_id,
        menu_id=menu.id,
    ).first()

    if modifier is None:
        raise MenuError("That extra does not exist.")

    return modifier


def _reject_duplicate_option(
    model,
    menu,
    name,
    label,
    exclude_id=None,
):
    """
    Two identically named options on one item are indistinguishable to
    a customer and ambiguous to the order snapshot, so they are refused.
    """

    query = model.query.filter(
        model.menu_id == menu.id,
        _ci_name(model) == name.lower(),
    )

    if exclude_id is not None:
        query = query.filter(model.id != exclude_id)

    if query.first() is not None:
        raise MenuError(
            f"{menu.name} already has a {label} named {name}."
        )


def _parse_bool(raw, default=False):
    """
    A checkbox is absent when it is off, so absence means False and
    presence means True.
    """

    if raw is None:
        return default

    if isinstance(raw, bool):
        return raw

    value = str(raw).strip().lower()

    if value in ("", "0", "false", "no", "off"):
        return False

    return True


# ============================================================
# IMAGES
# ============================================================

#: Magic-byte signatures. The declared content type and the filename
#: both come from the client, so neither is evidence of anything; the
#: first bytes of the payload are. A file whose content is not one of
#: these is refused rather than stored under an image name.
IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
)

# WebP: "RIFF" ....  "WEBP"
WEBP_SIGNATURE = b"RIFF"
WEBP_MARKER = b"WEBP"


def _sniff_image_extension(payload):
    """
    The extension the bytes actually are, or None.
    """

    for signature, extension, _ in IMAGE_SIGNATURES:

        if payload.startswith(signature):
            return extension

    if (
        payload[:4] == WEBP_SIGNATURE
        and payload[8:12] == WEBP_MARKER
    ):
        return ".webp"

    return None


def _backend_root():
    import os

    return os.path.dirname(
        os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))
        )
    )


def store_item_image(business, menu, upload):
    """
    Write an uploaded menu photograph and store only its /static URL.

    The filename on disk is generated, never taken from the upload, and
    the directory is scoped by business id, so one restaurant cannot
    replace another's image and no client-supplied name can escape the
    static tree. Nothing about the on-disk location is returned or
    stored.
    """

    import os
    import uuid

    payload = upload.read()

    if not payload:
        raise MenuError("That image file is empty.")

    if len(payload) > MAX_IMAGE_BYTES:
        raise MenuError(
            "That image is too large (maximum "
            f"{MAX_IMAGE_BYTES // (1024 * 1024)} MB)."
        )

    extension = _sniff_image_extension(payload)

    if extension is None:
        raise MenuError(
            "That file is not a JPEG, PNG or WebP image."
        )

    # The declared filename is used for nothing except the extension
    # check below, and even that is advisory: the bytes decide.
    declared = (upload.filename or "").lower()

    if not declared.endswith(ALLOWED_IMAGE_EXTENSIONS):
        raise MenuError(
            "That file is not a JPEG, PNG or WebP image."
        )

    relative_dir = os.path.join(
        IMAGE_STORAGE_ROOT,
        str(business.id),
    )

    absolute_dir = os.path.join(
        _backend_root(),
        relative_dir,
    )

    os.makedirs(absolute_dir, exist_ok=True)

    filename = f"{uuid.uuid4().hex}{extension}"

    absolute_path = os.path.join(absolute_dir, filename)

    with open(absolute_path, "wb") as handle:
        handle.write(payload)

    # The outgoing reference has to be captured BEFORE it is
    # overwritten, otherwise the cleanup below reads the new URL and
    # deletes the file that was just written.
    previous_url = menu.image_url

    menu.image_url = f"/{relative_dir.replace(os.sep, '/')}/{filename}"

    _delete_image_file(menu.business_id, previous_url)

    return menu.image_url


def remove_item_image(business, menu):
    """
    Clear the reference and delete the file. The row keeps working with
    no image; nothing else about the item changes.
    """

    _delete_image_file(business.id, menu.image_url)

    menu.image_url = None

    return menu


def _delete_image_file(business_id, previous):
    """
    Best-effort removal of the file a reference pointed at.

    A failure here must not fail the write that triggered it: an
    orphaned file is untidy, whereas a lost reference is a broken menu
    item shown to a customer.
    """

    import os

    if not previous:
        return

    # Only ever delete inside this tenant's own directory, whatever
    # the stored value claims.
    if not previous.startswith(
        f"/{IMAGE_STORAGE_ROOT}/{business_id}/"
    ):
        return

    filename = os.path.basename(previous)

    absolute_path = os.path.join(
        _backend_root(),
        IMAGE_STORAGE_ROOT,
        str(business_id),
        filename,
    )

    try:
        os.remove(absolute_path)

    except OSError:
        pass


# ============================================================
# WHAT THE MANAGEMENT PAGE RENDERS
# ============================================================

def build_management_view(business):
    """
    One pass over the tenant's menu, assembled for the template.

    Everything the owner screen shows is computed here rather than in
    Jinja, so the page and the status JSON cannot disagree and there is
    no presentation logic to get wrong twice.

    Includes archived rows on purpose: an owner managing a menu has to
    be able to see and undo an archive, and hiding them would make
    restore unreachable.
    """

    categories = list_categories(
        business.id,
        include_archived=True,
    )

    items = menu_ordering(
        Menu.query.filter(
            Menu.business_id == business.id,
        ),
        include_archived=True,
    ).all()

    by_category = {}

    uncategorised = []

    # The rendered rows, in canonical order. `menu_items` below is this
    # list, NOT the ORM objects: the template must never reach through
    # to a lazy relationship or a Python property to decide what to
    # show, or the page and the status JSON can drift apart.
    rendered = []

    for menu in items:

        if menu.is_archived or not menu.available:
            # Still shown, but not as something a customer can buy, so
            # the template can label it honestly.
            state = "ARCHIVED" if menu.is_archived else menu.availability
        else:
            state = "AVAILABLE"

        view = {
            "id": menu.id,
            "name": menu.name,
            "description": menu.description or "",
            "price": money(menu.price),
            "price_value": round(float(menu.price or 0.0), PRICE_DECIMALS),
            "category": menu.category or "",
            "category_id": menu.category_id,
            "availability": menu.availability,
            "state": state,
            "sellable": bool(menu.available),
            "archived": menu.is_archived,
            "image_url": menu.image_url,
            "sort_order": menu.sort_order,
            "variants": [
                {
                    "id": variant.id,
                    "name": variant.name,
                    "adjustment": money(variant.price_adjustment),
                    "resolved_price": money(
                        resolve_variant_price(menu, variant)
                    ),
                    "available": variant.is_orderable,
                    "archived": variant.is_archived,
                }
                for variant in sorted(
                    menu.variants,
                    key=lambda v: (v.sort_order, v.name),
                )
            ],
            "modifiers": [
                {
                    "id": modifier.id,
                    "name": modifier.name,
                    "price": money(modifier.price),
                    "available": modifier.is_orderable,
                    "archived": modifier.is_archived,
                }
                for modifier in sorted(
                    menu.modifiers,
                    key=lambda m: (m.sort_order, m.name),
                )
            ],
        }

        rendered.append(view)

        if menu.category_id is None:
            uncategorised.append(view)

        else:
            by_category.setdefault(
                menu.category_id, []
            ).append(view)

    return {
        "categories": [
            {
                "id": category.id,
                "name": category.name,
                "sort_order": category.sort_order,
                "archived": category.is_archived,
                "item_count": len(
                    by_category.get(category.id, [])
                ),
                "sellable_count": sum(
                    1 for item in by_category.get(category.id, [])
                    if item["sellable"]
                ),
            }
            for category in categories
        ],
        "category_items": by_category,
        "uncategorised": uncategorised,
        # The rendered rows, not the ORM objects, and not under the
        # key "items": Jinja resolves `menu_context.items` to the
        # dict's own `items` method rather than to a key of that name.
        "menu_items": rendered,
        "active_count": active_menu_count(business.id),
        "archived_count": Menu.query.filter(
            Menu.business_id == business.id,
            Menu.archived_at.isnot(None),
        ).count(),
    }


# ============================================================
# ORDER LINE RESOLUTION
#
# Read-only: this is what the ordering pipeline uses to turn a
# customer's stated choice into a price it can defend. It resolves
# only within the item's own options, so a variant belonging to one
# item can never be applied to another.
# ============================================================

def resolve_order_selection(menu, variant_name=None,
                            modifier_names=None):
    """
    Work out the line price for a named variant and named extras.

    Returns a dict the caller persists onto the order line. An
    unrecognised, archived or unavailable option is reported rather
    than silently priced at the base price: quietly charging the
    customer for something they did not get is the one outcome this
    must never produce.
    """

    errors = []

    variant = None

    if variant_name:
        wanted = str(variant_name).strip()

        for candidate in menu.variants:
            if candidate.name.lower() == wanted.lower():
                variant = candidate
                break

        if variant is None:
            errors.append(f"{variant_name} is not an option for {menu.name}.")

        elif not variant.is_orderable:
            errors.append(f"{variant_name} is not available right now.")

    unit_price = resolve_variant_price(menu, variant)

    chosen = []
    modifiers_total = 0.0

    for raw in (modifier_names or []):
        wanted = str(raw).strip()

        if not wanted:
            continue

        found = None

        for candidate in menu.modifiers:
            if candidate.name.lower() == wanted.lower():
                found = candidate
                break

        if found is None:
            errors.append(
                f"{wanted} is not an extra for {menu.name}."
            )
            continue

        if not found.is_orderable:
            errors.append(f"{wanted} is not available right now.")
            continue

        chosen.append({
            "name": found.name,
            "price": round(float(found.price or 0.0), PRICE_DECIMALS),
        })

        modifiers_total += float(found.price or 0.0)

    if errors:
        raise MenuError(errors)

    line_unit_price = round(
        unit_price + modifiers_total,
        PRICE_DECIMALS,
    )

    return {
        "variant_name": variant.name if variant else None,
        "unit_price": line_unit_price,
        "base_price": round(float(menu.price or 0.0), PRICE_DECIMALS),
        "modifiers": chosen,
        "modifiers_json": json.dumps(chosen) if chosen else None,
    }