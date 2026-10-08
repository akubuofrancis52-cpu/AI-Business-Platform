"""
Phase 1.3 schema migration: menu import.

Adds, idempotently:

  `menu_imports`       (new table) one staged import: source type,
                       owner-facing filename, the generated stored
                       filename, status, per-classification counts,
                       approved/rejected/published counts, and the
                       failure reason.
  `menu_import_rows`   (new table) one proposed menu line per row:
                       what the source said (`raw_*`), what would be
                       published (`resolved_*`), how it was classified,
                       what the owner decided, and which existing menu
                       item it duplicates.

Nothing is dropped and nothing is renamed. No existing row is
rewritten, and neither table touches `menu`: an import stages proposals
and only the owner's approval, followed by publishing through
`services.menu.service`, ever writes there. That separation is why
this migration adds no column to `menu`.

TWO INDEXES BEYOND THE USUAL ONES

  idx_menu_imports_business_created
      the history list is always "this tenant's imports, newest first".

  idx_menu_import_rows_import_action
      publishing loads one batch's approved rows. Without the action
      column in the index that becomes a full scan of the table once a
      deployment has imported a few thousand rows.
"""

import os
import sys

from sqlalchemy import create_engine, inspect, text


MENU_IMPORTS_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    business_id INTEGER NOT NULL REFERENCES business(id),
    source_type VARCHAR(20) NOT NULL,
    original_filename VARCHAR(255),
    stored_filename VARCHAR(255) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'UPLOADED',
    error TEXT,
    total_rows INTEGER NOT NULL DEFAULT 0,
    added_count INTEGER NOT NULL DEFAULT 0,
    changed_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    invalid_count INTEGER NOT NULL DEFAULT 0,
    ambiguous_count INTEGER NOT NULL DEFAULT 0,
    approved_count INTEGER NOT NULL DEFAULT 0,
    rejected_count INTEGER NOT NULL DEFAULT 0,
    published_count INTEGER NOT NULL DEFAULT 0,
    published_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""


MENU_IMPORTS_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL REFERENCES business(id),
    source_type VARCHAR(20) NOT NULL,
    original_filename VARCHAR(255),
    stored_filename VARCHAR(255) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'UPLOADED',
    error TEXT,
    total_rows INTEGER NOT NULL DEFAULT 0,
    added_count INTEGER NOT NULL DEFAULT 0,
    changed_count INTEGER NOT NULL DEFAULT 0,
    duplicate_count INTEGER NOT NULL DEFAULT 0,
    invalid_count INTEGER NOT NULL DEFAULT 0,
    ambiguous_count INTEGER NOT NULL DEFAULT 0,
    approved_count INTEGER NOT NULL DEFAULT 0,
    rejected_count INTEGER NOT NULL DEFAULT 0,
    published_count INTEGER NOT NULL DEFAULT 0,
    published_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
)
"""


MENU_IMPORT_ROWS_TABLE = """
CREATE TABLE {name} (
    id SERIAL PRIMARY KEY,
    import_id INTEGER NOT NULL REFERENCES menu_imports(id) ON DELETE CASCADE,
    business_id INTEGER NOT NULL REFERENCES business(id),
    row_number INTEGER NOT NULL,
    classification VARCHAR(20) NOT NULL DEFAULT 'ADDED',
    action VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    intent VARCHAR(10) NOT NULL DEFAULT 'NONE',
    raw_name VARCHAR(300),
    raw_category VARCHAR(200),
    raw_description VARCHAR(500),
    raw_price VARCHAR(100),
    raw_availability VARCHAR(40),
    raw_line VARCHAR(500),
    resolved_name VARCHAR(150),
    resolved_category VARCHAR(100),
    resolved_description VARCHAR(500),
    resolved_price DOUBLE PRECISION,
    resolved_availability VARCHAR(20),
    matched_menu_id INTEGER,
    validation_error VARCHAR(300),
    ambiguity_note VARCHAR(300),
    published_menu_id INTEGER,
    published_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
)
"""


MENU_IMPORT_ROWS_TABLE_SQLITE = """
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id INTEGER NOT NULL REFERENCES menu_imports(id) ON DELETE CASCADE,
    business_id INTEGER NOT NULL REFERENCES business(id),
    row_number INTEGER NOT NULL,
    classification VARCHAR(20) NOT NULL DEFAULT 'ADDED',
    action VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    intent VARCHAR(10) NOT NULL DEFAULT 'NONE',
    raw_name VARCHAR(300),
    raw_category VARCHAR(200),
    raw_description VARCHAR(500),
    raw_price VARCHAR(100),
    raw_availability VARCHAR(40),
    raw_line VARCHAR(500),
    resolved_name VARCHAR(150),
    resolved_category VARCHAR(100),
    resolved_description VARCHAR(500),
    resolved_price FLOAT,
    resolved_availability VARCHAR(20),
    matched_menu_id INTEGER,
    validation_error VARCHAR(300),
    ambiguity_note VARCHAR(300),
    published_menu_id INTEGER,
    published_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL
)
"""


NEW_TABLES = {
    "menu_imports": (
        MENU_IMPORTS_TABLE,
        MENU_IMPORTS_TABLE_SQLITE,
    ),
    "menu_import_rows": (
        MENU_IMPORT_ROWS_TABLE,
        MENU_IMPORT_ROWS_TABLE_SQLITE,
    ),
}


INDEXES = (
    ("idx_menu_imports_business_created", "menu_imports",
     "business_id, created_at"),
    ("idx_menu_import_rows_import_action", "menu_import_rows",
     "import_id, action"),
)


EXPECTED_COLUMNS = {
    "menu_imports": {
        "id", "business_id", "source_type", "original_filename",
        "stored_filename", "status", "error", "total_rows",
        "added_count", "changed_count", "duplicate_count",
        "invalid_count", "ambiguous_count", "approved_count",
        "rejected_count", "published_count", "published_at",
        "created_at", "updated_at",
    },
    "menu_import_rows": {
        "id", "import_id", "business_id", "row_number",
        "classification", "action", "intent", "raw_name",
        "raw_category", "raw_description", "raw_price",
        "raw_availability", "raw_line", "resolved_name",
        "resolved_category", "resolved_description",
        "resolved_price", "resolved_availability",
        "matched_menu_id", "validation_error", "ambiguity_note",
        "published_menu_id", "published_at", "created_at",
        "updated_at",
    },
}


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
    return database_url.startswith(("postgresql://", "postgresql+"))


def _quote(conn, identifier):
    return conn.dialect.identifier_preparer.quote(identifier)


def migrate():
    database_url = get_database_url()

    if is_postgres(database_url):
        backend = "postgresql"
    elif database_url.startswith("sqlite"):
        backend = "sqlite"
    else:
        raise RuntimeError(
            "Refusing to run this migration against an "
            f"unrecognised database: {database_url.split(':', 1)[0]}"
        )

    print("=" * 64)
    print("BOTIFY AI — PHASE 1.3 MENU IMPORT MIGRATION")
    print("=" * 64)
    print()
    print(f"Backend: {backend}")
    print()

    engine = create_engine(database_url, pool_pre_ping=True)

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    if "business" not in tables:
        raise RuntimeError(
            'The "business" table does not exist. Initialise the '
            "schema before running this migration."
        )

    with engine.begin() as conn:

        for name, (pg_ddl, sqlite_ddl) in NEW_TABLES.items():

            if name in tables:
                print(f"✓ table {name} already exists.")
                continue

            ddl = pg_ddl if backend == "postgresql" else sqlite_ddl

            conn.execute(text(ddl.format(name=name)))
            print(f"  ✓ table {name} created")

    inspector = inspect(engine)
    existing_indexes = {
        index["name"]
        for table in NEW_TABLES
        if table in set(inspector.get_table_names())
        for index in inspector.get_indexes(table)
    }

    with engine.begin() as conn:

        for name, table, columns in INDEXES:

            if name in existing_indexes:
                print(f"✓ index {name} already exists.")
                continue

            conn.execute(text(
                f"CREATE INDEX {_quote(conn, name)} "
                f"ON {_quote(conn, table)} ({columns})"
            ))

            print(f"  ✓ index {name} created")

    print()
    print("=== VERIFYING SCHEMA ===")

    inspector = inspect(engine)
    present = set(inspector.get_table_names())

    for name, expected in EXPECTED_COLUMNS.items():

        if name not in present:
            raise RuntimeError(
                f"Verification failed: table {name} is missing."
            )

        actual = {
            column["name"]
            for column in inspector.get_columns(name)
        }

        missing = expected - actual

        if missing:
            raise RuntimeError(
                f"Verification failed: table {name} is missing "
                + ", ".join(sorted(missing))
            )

        print(f"✓ table {name} present with all columns.")

    print()
    print("Phase 1.3 menu import migration completed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(migrate())
    except Exception as exc:  # noqa: BLE001
        print()
        print(f"MIGRATION FAILED: {exc}")
        sys.exit(1)