"""
Phase 1.2 schema migration: menu management.

Adds, idempotently:

  `menu`                 availability, archived_at, sort_order,
                         category_id, category_sort_order, image_url,
                         created_at, updated_at
  `order_items`          variant_name, modifiers
  `menu_categories`      (new table) tenant-owned, ordered, archivable
                         categories
  `menu_item_variants`   (new table) size/style choices on one item
  `menu_item_modifiers`  (new table) extras attached to one item

Nothing is dropped, nothing is renamed, and no existing row is
rewritten.

BACKFILLING EXISTING ROWS

Every column added here is either nullable or carries a default, so an
existing menu keeps working untouched. Two of them are not neutral,
and are set explicitly rather than left to their default:

  `availability`   AVAILABLE, because that is what an existing
                  `available = true` row already meant. Leaving it
                  NULL would make the derived flag disagree with the
                  flag the AI already reads.

  `category_sort_order`
                  NULL, meaning "no ordered category". NULL sorts
                  last, so pre-existing items keep the order they had
                  instead of being gathered into an arbitrary bucket.

`menu.available` is NOT rewritten. It is already the customer-visible
switch and already correct for every existing row.

`menu_categories.id` is left to the sequence rather than being
backfilled, so the first category a restaurant creates is id 1 and no
existing item is silently claimed by a category nobody created.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


MENU_COLUMNS = {
    "availability": {
        "postgresql": "VARCHAR(20) NOT NULL DEFAULT 'AVAILABLE'",
        "sqlite": "VARCHAR(20) NOT NULL DEFAULT 'AVAILABLE'",
    },
    "archived_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "sort_order": {
        "postgresql": "INTEGER NOT NULL DEFAULT 0",
        "sqlite": "INTEGER NOT NULL DEFAULT 0",
    },
    "category_sort_order": {
        "postgresql": "INTEGER",
        "sqlite": "INTEGER",
    },
    "category_id": {
        "postgresql": "INTEGER REFERENCES menu_categories(id)",
        "sqlite": "INTEGER REFERENCES menu_categories(id)",
    },
    "image_url": {
        "postgresql": "VARCHAR(500)",
        "sqlite": "VARCHAR(500)",
    },
    "created_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
    "updated_at": {
        "postgresql": "TIMESTAMP WITH TIME ZONE",
        "sqlite": "DATETIME",
    },
}


ORDER_ITEM_COLUMNS = {
    "variant_name": {
        "postgresql": "VARCHAR(100)",
        "sqlite": "VARCHAR(100)",
    },
    "modifiers": {
        "postgresql": "TEXT",
        "sqlite": "TEXT",
    },
}


MENU_CATEGORIES_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES business(id),
    name VARCHAR(100) NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""


MENU_CATEGORIES_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES business(id),
    name VARCHAR(100) NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
)
"""


MENU_ITEM_VARIANTS_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    menu_id INTEGER NOT NULL REFERENCES menu(id),
    name VARCHAR(100) NOT NULL,
    price_adjustment DOUBLE PRECISION NOT NULL DEFAULT 0,
    available BOOLEAN NOT NULL DEFAULT true,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""


MENU_ITEM_VARIANTS_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    menu_id INTEGER NOT NULL REFERENCES menu(id),
    name VARCHAR(100) NOT NULL,
    price_adjustment FLOAT NOT NULL DEFAULT 0,
    available BOOLEAN NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived_at DATETIME,
    created_at DATETIME NOT NULL
)
"""


MENU_ITEM_MODIFIERS_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    menu_id INTEGER NOT NULL REFERENCES menu(id),
    name VARCHAR(100) NOT NULL,
    price DOUBLE PRECISION NOT NULL DEFAULT 0,
    available BOOLEAN NOT NULL DEFAULT true,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""


MENU_ITEM_MODIFIERS_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    menu_id INTEGER NOT NULL REFERENCES menu(id),
    name VARCHAR(100) NOT NULL,
    price FLOAT NOT NULL DEFAULT 0,
    available BOOLEAN NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    archived_at DATETIME,
    created_at DATETIME NOT NULL
)
"""


NEW_TABLES = {
    "menu_categories": (
        MENU_CATEGORIES_TABLE,
        MENU_CATEGORIES_TABLE_SQLITE,
    ),
    "menu_item_variants": (
        MENU_ITEM_VARIANTS_TABLE,
        MENU_ITEM_VARIANTS_TABLE_SQLITE,
    ),
    "menu_item_modifiers": (
        MENU_ITEM_MODIFIERS_TABLE,
        MENU_ITEM_MODIFIERS_TABLE_SQLITE,
    ),
}


INDEXES = (
    # The AI's menu reads are "this tenant's sellable items, in the
    # owner's order". Without these it is a scan plus a sort on every
    # turn of every conversation.
    ("idx_menu_business_available", "menu",
     "business_id, available"),
    ("idx_menu_business_category", "menu",
     "business_id, category_sort_order"),
    ("idx_menu_categories_business", "menu_categories",
     "business_id, archived_at"),
)


def get_database_url():
    url = os.environ.get("DATABASE_URL")

    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Refusing to run migration."
        )

    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]

    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]

    return url


def is_postgres(database_url):
    return database_url.startswith(
        ("postgresql://", "postgresql+")
    )


def _quote(conn, identifier):
    return conn.dialect.identifier_preparer.quote(identifier)


def _add_columns(conn, table, definitions, backend, inspector):
    existing = {
        column["name"]
        for column in inspector.get_columns(table)
    }

    missing = [
        name
        for name in definitions
        if name not in existing
    ]

    if not missing:
        print(f"✓ {table} already has all columns.")
        return 0

    print(
        f"Adding {len(missing)} column(s) to {table}: "
        + ", ".join(missing)
    )

    quoted_table = _quote(conn, table)

    for name in missing:
        conn.execute(
            text(
                f"ALTER TABLE {quoted_table} "
                f"ADD COLUMN {_quote(conn, name)} "
                f"{definitions[name][backend]}"
            )
        )
        print(f"  ✓ {name}")

    return len(missing)


def migrate():
    database_url = get_database_url()

    if is_postgres(database_url):
        backend = "postgresql"
    elif database_url.startswith("sqlite"):
        backend = "sqlite"
    else:
        raise RuntimeError(
            "Refusing to run this migration against an "
            f"unrecognised database: "
            f"{database_url.split(':', 1)[0]}"
        )

    print("=" * 64)
    print("BOTIFY AI — PHASE 1.2 MENU MANAGEMENT MIGRATION")
    print("=" * 64)
    print()
    print(f"Backend: {backend}")
    print()

    engine = create_engine(
        database_url,
        pool_pre_ping=True,
    )

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    if "business" not in tables:
        raise RuntimeError(
            'The "business" table does not exist. Initialise the '
            "schema before running this migration."
        )

    if "menu" not in tables:
        raise RuntimeError(
            'The "menu" table does not exist. Initialise the schema '
            "before running this migration."
        )

    # ----------------------------------------------------
    # new tables first: menu.category_id references one of them
    # ----------------------------------------------------

    with engine.begin() as conn:

        for name, (pg_ddl, sqlite_ddl) in NEW_TABLES.items():

            if name in tables:
                print(f"✓ table {name} already exists.")
                continue

            ddl = pg_ddl if backend == "postgresql" else sqlite_ddl

            conn.execute(text(ddl.format(name=name)))
            print(f"  ✓ table {name} created")

    # ----------------------------------------------------
    # columns
    # ----------------------------------------------------

    inspector = inspect(engine)

    with engine.begin() as conn:

        _add_columns(
            conn,
            "menu",
            MENU_COLUMNS,
            backend,
            inspector,
        )

        if "order_items" in tables:
            _add_columns(
                conn,
                "order_items",
                ORDER_ITEM_COLUMNS,
                backend,
                inspector,
            )
        else:
            print(
                "! table order_items does not exist; skipping its "
                "Phase 1.2 columns."
            )

    # ----------------------------------------------------
    # backfill
    #
    # NOT NULL with a DEFAULT is satisfied by the default, so this is
    # belt and braces for a table whose rows predate the column.
    # ----------------------------------------------------

    with engine.begin() as conn:

        result = conn.execute(text(
            "UPDATE menu SET availability = 'AVAILABLE' "
            "WHERE availability IS NULL"
        ))

        if result.rowcount:
            print(
                f"  ✓ backfilled availability on "
                f"{result.rowcount} menu row(s)"
            )
        else:
            print("  ✓ availability backfill: nothing to do")

    # ----------------------------------------------------
    # indexes
    # ----------------------------------------------------

    inspector = inspect(engine)
    existing_indexes = {
        index["name"]
        for table in ("menu", "menu_categories")
        if table in set(inspector.get_table_names())
        for index in inspector.get_indexes(table)
    }

    with engine.begin() as conn:

        for index_name, table, columns in INDEXES:

            if index_name in existing_indexes:
                print(f"✓ index {index_name} already exists.")
                continue

            conn.execute(text(
                f"CREATE INDEX {_quote(conn, index_name)} "
                f"ON {_quote(conn, table)} ({columns})"
            ))

            print(f"  ✓ index {index_name} created")

    # ----------------------------------------------------
    # verify
    # ----------------------------------------------------

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)

    menu_columns = {
        column["name"]
        for column in inspector.get_columns("menu")
    }

    missing = [
        name for name in MENU_COLUMNS
        if name not in menu_columns
    ]

    if missing:
        raise RuntimeError(
            "Verification failed: menu is still missing "
            + ", ".join(missing)
        )

    print(f"✓ menu has all {len(MENU_COLUMNS)} new columns.")

    if "order_items" in set(inspector.get_table_names()):

        order_item_columns = {
            column["name"]
            for column in inspector.get_columns("order_items")
        }

        missing = [
            name for name in ORDER_ITEM_COLUMNS
            if name not in order_item_columns
        ]

        if missing:
            raise RuntimeError(
                "Verification failed: order_items is still missing "
                + ", ".join(missing)
            )

        print(
            f"✓ order_items has all "
            f"{len(ORDER_ITEM_COLUMNS)} new columns."
        )

    expected = {
        "menu_categories": {
            "id", "business_id", "name", "sort_order",
            "archived_at", "created_at", "updated_at",
        },
        "menu_item_variants": {
            "id", "menu_id", "name", "price_adjustment",
            "available", "sort_order", "archived_at", "created_at",
        },
        "menu_item_modifiers": {
            "id", "menu_id", "name", "price", "available",
            "sort_order", "archived_at", "created_at",
        },
    }

    present_tables = set(inspector.get_table_names())

    for name, columns in expected.items():

        if name not in present_tables:
            raise RuntimeError(
                f"Verification failed: table {name} is missing."
            )

        actual = {
            column["name"]
            for column in inspector.get_columns(name)
        }

        still_missing = columns - actual

        if still_missing:
            raise RuntimeError(
                f"Verification failed: table {name} is missing "
                + ", ".join(sorted(still_missing))
            )

        print(f"✓ table {name} present with all columns.")

    # No row may be left with a NULL availability: it would make the
    # derived customer-visible flag disagree with what the AI reads.
    with engine.begin() as conn:

        null_availability = conn.execute(text(
            "SELECT COUNT(*) FROM menu WHERE availability IS NULL"
        )).scalar()

    if null_availability:
        raise RuntimeError(
            f"Verification failed: {null_availability} menu row(s) "
            "still have a NULL availability."
        )

    print("✓ every menu row has an availability.")

    print()
    print("Phase 1.2 menu management migration completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)