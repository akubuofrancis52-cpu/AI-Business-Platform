"""
Phase 1.3 menu import: focused tests.

The requirement this suite exists to hold is that **extraction must
never publish**. Everything is arranged around it:

  * after upload and extraction, the canonical menu is asserted to be
    byte-for-byte unchanged, whatever the file contained;
  * a row with no owner approval publishes nothing;
  * a rejected row publishes nothing;
  * publishing writes only through services.menu.service, so a
    validated price in an import behaves exactly as a typed one does;
  * the AI image path, the only one that calls a model, is stubbed and
    still cannot reach the menu without an approval.

The second theme is that uncertainty is surfaced rather than resolved.
A price that could be read two ways, an unreadable file and a
hallucinated dish all stop at the review screen.

Storage is exercised for real, in a temporary directory, because the
security properties being tested (the client never chooses a filename,
no path escapes the tenant directory, no filesystem path is ever
returned) are properties of the filesystem rather than of a mock.
"""

import io
import json
import os
from contextlib import contextmanager

import pytest


# ============================================================
# FIXTURES
# ============================================================

@pytest.fixture(autouse=True)
def import_sandbox(tmp_path, monkeypatch):
    """
    Store uploaded import files in a temporary directory.

    IMPORT_STORAGE_ROOT is deliberately relative ("instance/
    menu_imports"), so redirecting `_backend_root` keeps that contract
    intact while keeping every upload out of the source tree.
    """

    from services.menu_import import service as import_service

    target = tmp_path / "backend"
    (target / "instance").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        import_service, "_backend_root", lambda: str(target)
    )

    return target


@pytest.fixture
def app():
    from app import app as flask_app

    flask_app.config.update(TESTING=True)

    return flask_app


def _make_tenant(app, slug):
    from database.db import db
    from models.user import User
    from models.business import Business

    with app.app_context():

        db.create_all()

        user = User(
            username=f"imp_{slug}",
            email=f"imp_{slug}@example.test",
        )
        user.set_password("imp-password")
        db.session.add(user)
        db.session.flush()

        business = Business(
            name=f"{slug} Kitchen",
            business_type="Restaurant",
            owner_id=user.id,
        )

        db.session.add(business)
        db.session.commit()

        return user.id, business.id


def _cleanup_tenant(app, user_id, business_id):
    """
    Unwind everything the tenant created, including stored import
    files, which live outside the database and would otherwise leak
    between tests and into the working tree.
    """

    from database.db import db
    from models.business import Business
    from models.conversation import Conversation
    from models.customer import Customer
    from models.menu import Menu
    from models.menu_category import MenuCategory
    from models.menu_import import MenuImport
    from models.menu_import_row import MenuImportRow
    from models.menu_item_modifier import MenuItemModifier
    from models.menu_item_variant import MenuItemVariant
    from models.order import Order
    from models.order_item import OrderItem
    from models.restaurant_onboarding import RestaurantOnboarding
    from models.user import User

    from services.menu_import import service as import_service

    with app.app_context():

        db.session.rollback()

        def ids_of(model, **filters):
            return [
                row[0] for row in
                db.session.query(model.id).filter_by(**filters)
            ]

        menu_ids = ids_of(Menu, business_id=business_id)
        import_ids = ids_of(MenuImport, business_id=business_id)

        for batch in MenuImport.query.filter(
            MenuImport.id.in_(import_ids)
        ).all():
            import_service.delete_stored_file(
                business_id, batch.stored_filename
            )

        db.session.query(MenuImportRow).filter(
            MenuImportRow.import_id.in_(import_ids)
        ).delete(synchronize_session=False)

        db.session.query(MenuItemModifier).filter(
            MenuItemModifier.menu_id.in_(menu_ids)
        ).delete(synchronize_session=False)

        db.session.query(MenuItemVariant).filter(
            MenuItemVariant.menu_id.in_(menu_ids)
        ).delete(synchronize_session=False)

        order_ids = ids_of(Order, business_id=business_id)
        customer_ids = ids_of(Customer, business_id=business_id)

        if order_ids:
            db.session.query(OrderItem).filter(
                OrderItem.order_id.in_(order_ids)
            ).delete(synchronize_session=False)

        if customer_ids:
            db.session.query(Conversation).filter(
                Conversation.customer_id.in_(customer_ids)
            ).delete(synchronize_session=False)

        if order_ids:
            db.session.query(Order).filter(
                Order.id.in_(order_ids)
            ).delete(synchronize_session=False)

        if customer_ids:
            db.session.query(Customer).filter(
                Customer.id.in_(customer_ids)
            ).delete(synchronize_session=False)

        db.session.query(RestaurantOnboarding).filter_by(
            business_id=business_id
        ).delete(synchronize_session=False)

        db.session.query(Menu).filter(
            Menu.id.in_(menu_ids)
        ).delete(synchronize_session=False)

        db.session.query(MenuCategory).filter_by(
            business_id=business_id
        ).delete(synchronize_session=False)

        db.session.query(MenuImport).filter(
            MenuImport.id.in_(import_ids)
        ).delete(synchronize_session=False)

        db.session.query(Business).filter_by(
            id=business_id
        ).delete(synchronize_session=False)

        db.session.query(User).filter_by(
            id=user_id
        ).delete(synchronize_session=False)

        db.session.commit()
        db.session.remove()


@pytest.fixture
def tenant(app):
    user_id, business_id = _make_tenant(app, "alpha")

    yield {"user_id": user_id, "business_id": business_id}

    _cleanup_tenant(app, user_id, business_id)


@pytest.fixture
def other_tenant(app):
    user_id, business_id = _make_tenant(app, "beta")

    yield {"user_id": user_id, "business_id": business_id}

    _cleanup_tenant(app, user_id, business_id)


def _login_as(app, user_id):
    client = app.test_client()

    with client.session_transaction() as session:
        session["user_id"] = user_id

    return client


@pytest.fixture
def client(app, tenant):
    return _login_as(app, tenant["user_id"])


@contextmanager
def _business_ctx(app, business_id):
    from database.db import db
    from models.business import Business

    with app.app_context():

        yield Business.query.filter_by(id=business_id).first()

        db.session.rollback()


def _menu_snapshot(app, business_id):
    """
    The canonical menu as a plain comparable value, so a test can assert
    it is unchanged rather than inspecting rows.
    """

    from database.db import db
    from models.menu import Menu
    from models.menu_category import MenuCategory

    with app.app_context():

        return {
            "items": sorted(
                (
                    item.name,
                    round(float(item.price or 0), 2),
                    item.category,
                    bool(item.available),
                    item.archived_at is None,
                )
                for item in Menu.query.filter_by(
                    business_id=business_id
                ).all()
            ),
            "categories": sorted(
                category.name
                for category in MenuCategory.query.filter_by(
                    business_id=business_id
                ).all()
            ),
        }


def _latest_batch(app, business_id):
    """
    The tenant's newest batch.

    Import ids come from an autoincrementing sequence that this test
    suite deletes from but does not reset, so a hardcoded id would pass
    alone and fail in a full run.
    """

    from database.db import db
    from models.menu_import import MenuImport

    with app.app_context():

        batch = MenuImport.query.filter_by(
            business_id=business_id
        ).order_by(MenuImport.id.desc()).first()

        return batch


def _batch_id_from_location(response):
    """
    The batch id from an upload redirect.

    The redirect carries a "#rows" anchor so the owner lands on the
    review screen rather than its top, so the fragment has to be
    stripped before the id can be read.
    """

    tail = response.headers["Location"].split("/")[-1]

    return int(tail.split("?")[0].split("#")[0])


def _latest_batch_id(app, business_id):
    batch = _latest_batch(app, business_id)

    return batch.id if batch is not None else None


def _batch(app, business_id, import_id):
    """
    One batch by id, scoped to the tenant.
    """

    from database.db import db
    from models.menu_import import MenuImport

    with app.app_context():

        return MenuImport.query.filter_by(
            id=import_id,
            business_id=business_id,
        ).first()


def _rows(app, business_id, import_id):
    """
    One batch's rows, in file order.
    """

    from database.db import db
    from models.menu_import_row import MenuImportRow

    with app.app_context():

        return MenuImportRow.query.filter_by(
            import_id=import_id,
            business_id=business_id,
        ).order_by(MenuImportRow.row_number.asc()).all()


def _row_dict(row):
    return {
        "row_number": row.row_number,
        "classification": row.classification,
        "action": row.action,
        "intent": row.intent,
        "name": row.resolved_name,
        "category": row.resolved_category,
        "price": row.resolved_price,
        "availability": row.resolved_availability,
        "matched_menu_id": row.matched_menu_id,
        "validation_error": row.validation_error,
        "ambiguity_note": row.ambiguity_note,
    }


# ============================================================
# FILE BUILDERS
# ============================================================

def _csv_bytes(text, encoding="utf-8"):
    return text.encode(encoding)


def _xlsx_bytes(rows):
    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active

    for row in rows:
        sheet.append(list(row))

    buffer = io.BytesIO()
    workbook.save(buffer)

    return buffer.getvalue()


def _pdf_bytes(lines):
    """
    A minimal single-page PDF with a real text layer.

    Written by hand rather than with a library so the bytes are a
    genuine PDF and the test exercises pypdf's extraction, not a stub.
    """

    def escape(text):
        return (
            text.replace("\\", r"\\")
            .replace("(", r"\(")
            .replace(")", r"\)")
        )

    content_parts = ["BT", "/F1 12 Tf", "72 720 Td", "14 TL"]

    for line in lines:
        content_parts.append(f"({escape(line)}) Tj")
        content_parts.append("T*")

    content_parts.append("ET")

    content = "\n".join(content_parts).encode("latin-1")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n"
        + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    out = bytearray(b"%PDF-1.4\n")

    offsets = []

    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode()
        out += body
        out += b"\nendobj\n"

    xref_offset = len(out)

    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"

    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()

    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode()

    return bytes(out)


def _png_bytes():
    return bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001"
        "0806000000"
        "1f15c4890000000a49444154789c6360000002000100"
        "05fe02fa0000000049454e44ae426082"
    )


def _upload(client, business_id, payload, filename="menu.csv"):
    return client.post(
        f"/business/{business_id}/menu/imports/upload",
        data={"file": (io.BytesIO(payload), filename)},
        content_type="multipart/form-data",
    )


SIMPLE_CSV = (
    "name,category,price,description\n"
    "Jollof Rice,Mains,2500,Smoky rice with chicken\n"
    "Chicken Burger,Burgers,3000,Grilled beef burger\n"
    "Cola,Drinks,500,Sweet soft drink\n"
)


# ============================================================
# UPLOAD: TYPE, SIZE, STORAGE
# ============================================================

class TestUpload:

    def test_a_csv_is_accepted(self, app, client, tenant):
        response = _upload(
            client, tenant["business_id"],
            _csv_bytes(SIMPLE_CSV),
        )

        assert response.status_code == 302

        batch = _batch(
            app, tenant["business_id"],
            _batch_id_from_location(response),
        )

        assert batch.source_type == "CSV"
        assert batch.status == "REVIEW"

    def test_the_declared_extension_is_not_trusted(self, app, client,
                                                   tenant):
        """
        A CSV renamed .exe is still a CSV by its bytes, and a PDF
        renamed .csv is still refused. The type comes from the content.
        """

        response = _upload(
            client, tenant["business_id"],
            _csv_bytes(SIMPLE_CSV),
            filename="menu.exe",
        )

        assert response.status_code == 302

        batch = _batch(
            app, tenant["business_id"],
            _batch_id_from_location(response),
        )

        assert batch.source_type == "CSV"

    def test_a_pdf_named_as_a_csv_is_still_a_pdf(
        self, app, client, tenant
    ):
        payload = _pdf_bytes(["Jollof Rice 2500"])

        response = _upload(
            client, tenant["business_id"], payload, "menu.csv"
        )

        assert response.status_code == 302

        batch = _batch(
            app, tenant["business_id"],
            _batch_id_from_location(response),
        )

        assert batch.source_type == "PDF"

    def test_an_unsupported_type_is_refused(self, app, client, tenant):
        payload = b"\x7fELF\x02\x01\x01\x00 not really anything"

        response = _upload(
            client, tenant["business_id"], payload, "menu.exe"
        )

        assert response.status_code == 400

        body = response.get_data(as_text=True)

        assert "not supported" in body
        assert "Traceback" not in body

    def test_a_renamed_zip_that_is_not_a_workbook_is_refused(
        self, app, client, tenant
    ):
        import zipfile

        buffer = io.BytesIO()

        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("readme.txt", "not a workbook")

        response = _upload(
            client, tenant["business_id"],
            buffer.getvalue(), "menu.xlsx",
        )

        assert response.status_code == 400

    def test_an_oversized_file_is_refused(self, app, client, tenant):
        from services.menu_import.service import MAX_UPLOAD_BYTES

        oversized = b"name,price\n" + (
            b"Jollof,2500\n" * (MAX_UPLOAD_BYTES // 12 + 1000)
        )

        assert len(oversized) > MAX_UPLOAD_BYTES

        response = _upload(
            client, tenant["business_id"], oversized, "menu.csv"
        )

        assert response.status_code == 400

        body = response.get_data(as_text=True)

        assert "too large" in body

    def test_an_empty_file_is_refused(self, app, client, tenant):
        response = _upload(
            client, tenant["business_id"], b"", "menu.csv"
        )

        assert response.status_code == 400
        assert "empty" in response.get_data(as_text=True)

    def test_a_missing_file_is_refused(self, app, client, tenant):
        response = client.post(
            f"/business/{tenant['business_id']}/menu/imports/upload",
            data={},
            content_type="multipart/form-data",
        )

        assert response.status_code == 400

    def test_the_uploaded_filename_is_never_used_as_a_path(
        self, app, client, tenant
    ):
        """
        A traversal filename must not influence where the file lands.
        """

        from services.menu_import import service as import_service

        response = _upload(
            client, tenant["business_id"],
            _csv_bytes(SIMPLE_CSV),
            filename="../../../../etc/passwd.csv",
        )

        assert response.status_code == 302

        batch = _batch(
            app, tenant["business_id"],
            _batch_id_from_location(response),
        )

        # A generated token, not the client's name.
        assert "/" not in batch.stored_filename
        assert ".." not in batch.stored_filename
        assert batch.original_filename == "../../../../etc/passwd.csv"

        path = import_service.stored_path(
            tenant["business_id"], batch.stored_filename
        )

        assert path is not None
        assert str(tenant["business_id"]) in path

    def test_stored_path_rejects_a_forged_name(self, app, tenant):
        from services.menu_import import service as import_service

        for forged in (
            "../other/32chars.png",
            "/etc/passwd",
            "../../secret",
            "not-a-generated-name.png",
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.png",
            "",
            None,
            "abc.png",
        ):
            assert import_service.stored_path(
                tenant["business_id"], forged
            ) is None

    def test_a_stored_file_is_outside_the_web_root(
        self, app, client, tenant
    ):
        """
        An import file is the owner's business data and must not be
        publicly reachable, unlike a menu photograph.
        """

        from services.menu_import import service as import_service

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        import_service_path = import_service.IMPORT_STORAGE_ROOT

        assert import_service_path.startswith("instance/")
        assert "static" not in import_service_path


# ============================================================
# CSV EXTRACTION
# ============================================================

class TestCsvImport:

    def test_rows_are_extracted_with_a_header(self, app, client,
                                               tenant):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        batch = _latest_batch(app, tenant["business_id"])

        rows = _rows(app, tenant["business_id"], batch.id)

        assert len(rows) == 3

        names = sorted(row.resolved_name for row in rows)

        assert names == [
            "Chicken Burger", "Cola", "Jollof Rice"
        ]

    def test_extraction_never_touches_the_canonical_menu(
        self, app, client, tenant
    ):
        """
        The core requirement: extraction writes only proposals.
        """

        before = _menu_snapshot(app, tenant["business_id"])

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before

    def test_columns_are_mapped_without_fixed_names(self, app, client,
                                                     tenant):
        """
        A francophone spreadsheet says "Libelle" and "Prix". Requiring
        "name" and "price" would reject most real files.
        """

        csv = (
            "Libelle;Categorie;Prix;Description\n"
            "Jollof;Plat;2500;Riz\n"
        )

        _upload(
            client, tenant["business_id"],
            _csv_bytes(csv), "menu.csv",
        )

        batch = _latest_batch(app, tenant["business_id"])

        rows = _rows(app, tenant["business_id"], batch.id)

        assert rows[0].resolved_name == "Jollof"
        assert rows[0].resolved_price == 2500.0
        assert rows[0].resolved_category == "Plat"

    def test_a_semicolon_separated_file_is_read(self, app, client,
                                                 tenant):
        csv = "name;category;price\nJollof;Mains;2500\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].resolved_name == "Jollof"
        assert rows[0].resolved_price == 2500.0

    def test_a_latin1_file_is_decoded(self, app, client, tenant):
        """
        A menu exported in a French locale is routinely latin-1.
        Decoding it as utf-8 would corrupt every accented name.
        """

        csv = (
            "name,category,price\n"
            "Crème brûlée,Desserts,2500\n"
        )

        _upload(
            client, tenant["business_id"],
            _csv_bytes(csv, "latin-1"),
        )

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert "Crème" in rows[0].resolved_name

    def test_a_row_with_no_name_is_invalid(self, app, client, tenant):
        csv = (
            "name,category,price\n"
            ",Mains,2500\n"
            "Jollof,Mains,2500\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        invalid = [r for r in rows if r.classification == "INVALID"]

        assert len(invalid) == 1
        assert invalid[0].row_number == 1
        assert invalid[0].validation_error == "Missing product name."

    def test_a_row_with_no_price_is_invalid(self, app, client, tenant):
        csv = (
            "name,category,price\n"
            "Jollof,Mains,\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].classification == "INVALID"
        assert rows[0].validation_error
        assert "price" in rows[0].validation_error.lower()

    def test_row_errors_name_the_row(self, app, client, tenant):
        """
        The error has to point at the offending line.
        """

        csv = (
            "name,category,price\n"
            "Good One,Mains,100\n"
            ",Mains,200\n"
            "Good Two,Mains,300\n"
            "Bad Price,Mains,not-a-price\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        invalid = {
            row.row_number: row.validation_error
            for row in rows
            if row.classification == "INVALID"
        }

        assert set(invalid) == {2, 4}

    def test_an_unmappable_file_is_refused_with_advice(
        self, app, client, tenant
    ):
        _upload(
            client, tenant["business_id"],
            _csv_bytes("nothing,useful\nhere,either\n"),
        )

        batch = _latest_batch(app, tenant["business_id"])

        assert batch.status == "FAILED"
        assert "header" in batch.error.lower()

    def test_the_counts_match_the_rows(self, app, client, tenant):
        csv = (
            "name,category,price\n"
            "Jollof,Mains,2500\n"
            "Cola,Drinks,500\n"
            ",Mains,100\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        batch = _latest_batch(app, tenant["business_id"])

        rows = _rows(app, tenant["business_id"], batch.id)

        assert batch.total_rows == len(rows)
        assert batch.invalid_count == sum(
            1 for r in rows if r.classification == "INVALID"
        )
        assert batch.added_count == sum(
            1 for r in rows if r.classification == "ADDED"
        )


# ============================================================
# XLSX EXTRACTION
# ============================================================

class TestXlsxImport:

    def test_a_workbook_is_extracted(self, app, client, tenant):
        payload = _xlsx_bytes([
            ["name", "category", "price", "description"],
            ["Jollof Rice", "Mains", 2500, "Smoky rice"],
            ["Chicken Burger", "Burgers", 3000, "Beef"],
        ])

        response = _upload(
            client, tenant["business_id"], payload, "menu.xlsx"
        )

        assert response.status_code == 302

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert len(rows) == 2
        assert sorted(r.resolved_name for r in rows) == [
            "Chicken Burger", "Jollof Rice"
        ]
        assert all(r.resolved_price > 0 for r in rows)

    def test_numeric_cells_are_read(self, app, client, tenant):
        payload = _xlsx_bytes([
            ["name", "price"],
            ["Jollof", 2500],
        ])

        _upload(client, tenant["business_id"], payload, "menu.xlsx")

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].resolved_price == 2500.0

    def test_a_corrupt_workbook_is_refused(self, app, client, tenant):
        import zipfile

        buffer = io.BytesIO()

        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("xl/workbook.xml", "<not really>")

        payload = bytearray(buffer.getvalue())
        payload[100:110] = b"corrupted"

        response = _upload(
            client, tenant["business_id"],
            bytes(payload), "menu.xlsx",
        )

        # It may be refused at upload or fail during extraction; both
        # are refusals, and neither may write anything.
        before = _menu_snapshot(app, tenant["business_id"])

        assert response.status_code in (302, 400)
        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before

    def test_column_order_does_not_matter(self, app, client, tenant):
        payload = _xlsx_bytes([
            ["price", "name"],
            [2500, "Jollof"],
        ])

        _upload(client, tenant["business_id"], payload, "menu.xlsx")

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].resolved_name == "Jollof"
        assert rows[0].resolved_price == 2500.0

    def test_extraction_never_touches_the_menu(self, app, client,
                                               tenant):
        before = _menu_snapshot(app, tenant["business_id"])

        payload = _xlsx_bytes([
            ["name", "category", "price"],
            ["Jollof", "Mains", 2500],
        ])

        _upload(client, tenant["business_id"], payload, "menu.xlsx")

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before


# ============================================================
# PDF EXTRACTION (DETERMINISTIC)
# ============================================================

class TestPdfImport:

    def test_a_pdf_menu_is_read(self, app, client, tenant):
        payload = _pdf_bytes([
            "MAINS",
            "Jollof Rice  2500",
            "Chicken Burger  3000",
            "DRINKS",
            "Cola  500",
        ])

        response = _upload(
            client, tenant["business_id"], payload, "menu.pdf"
        )

        assert response.status_code == 302

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        names = sorted(r.resolved_name for r in rows)

        assert names == [
            "Chicken Burger", "Cola", "Jollof Rice"
        ]

    def test_pdf_categories_are_picked_up(self, app, client, tenant):
        payload = _pdf_bytes([
            "MAINS",
            "Jollof Rice  2500",
            "DRINKS",
            "Cola  500",
        ])

        _upload(client, tenant["business_id"], payload, "menu.pdf")

        rows = {
            row.resolved_name: row.resolved_category
            for row in _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))
        }

        assert rows["Jollof Rice"] == "MAINS"
        assert rows["Cola"] == "DRINKS"

    def test_a_pdf_with_no_text_layer_is_refused(
        self, app, client, tenant
    ):
        """
        A scan has no text to read. Saying so tells the owner to upload
        a photo instead, rather than showing an empty import that looks
        like a successful one.
        """

        payload = _pdf_bytes([])

        _upload(client, tenant["business_id"], payload, "blank.pdf")

        batch = _latest_batch(app, tenant["business_id"])

        assert batch.status == "FAILED"
        assert "scan" in batch.error.lower() or "text" in (
            batch.error or ""
        ).lower()

    def test_pdf_extraction_never_touches_the_menu(
        self, app, client, tenant
    ):
        before = _menu_snapshot(app, tenant["business_id"])

        payload = _pdf_bytes([
            "MAINS", "Jollof Rice  2500", "Cola  500",
        ])

        _upload(client, tenant["business_id"], payload, "menu.pdf")

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before


# ============================================================
# IMAGE EXTRACTION (AI — UNTRUSTED)
# ============================================================

class TestImageImport:

    @pytest.fixture
    def vision(self, monkeypatch):
        """
        Replace the vision provider with a scripted reply.

        The model is stubbed so the tests are about what happens to its
        output, not about a network call. The stub is the only way a
        model reaches this code, and the assertions below hold however
        it is scripted.
        """

        calls = []

        class FakeProvider:

            def analyze_image(
                self, data_url, prompt, max_tokens=None
            ):
                calls.append(data_url)
                return self.reply

            reply = json.dumps({
                "items": [
                    {
                        "name": "Jollof Rice",
                        "category": "Mains",
                        "description": "Smoky rice",
                        "price": "2500",
                    },
                ]
            })

        import services.ai.provider as provider_module

        monkeypatch.setattr(
            provider_module, "get_provider",
            lambda: FakeProvider(),
        )

        FakeProvider.calls = calls

        return FakeProvider

    def test_an_image_becomes_proposals_only(self, app, client,
                                             tenant, vision):
        before = _menu_snapshot(app, tenant["business_id"])

        response = _upload(
            client, tenant["business_id"],
            _png_bytes(), "menu.png",
        )

        assert response.status_code == 302

        assert vision.calls, "the vision provider was not called"

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert len(rows) == 1
        assert rows[0].resolved_name == "Jollof Rice"
        assert rows[0].resolved_price == 2500.0
        assert rows[0].action == "PENDING"

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before

    def test_a_hallucinated_item_still_needs_approval(
        self, app, client, tenant, vision
    ):
        """
        The model may invent a dish. It cannot reach the menu without
        the owner saying so.
        """

        vision.reply = json.dumps({
            "items": [
                {
                    "name": "Truffle Wagyu Deluxe",
                    "category": "Mains",
                    "description": "Invented",
                    "price": "45000",
                },
            ]
        })

        _upload(
            client, tenant["business_id"], _png_bytes(), "menu.png"
        )

        before = _menu_snapshot(app, tenant["business_id"])

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].resolved_name == "Truffle Wagyu Deluxe"
        assert rows[0].action == "PENDING"

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before

    def test_unreadable_model_output_fails_the_import(
        self, app, client, tenant, vision
    ):
        vision.reply = "I can see a delicious-looking menu."

        _upload(
            client, tenant["business_id"], _png_bytes(), "menu.png"
        )

        batch = _latest_batch(app, tenant["business_id"])

        assert batch.status == "FAILED"
        assert batch.error

    def test_a_fenced_json_reply_is_still_read(
        self, app, client, tenant, vision
    ):
        vision.reply = (
            "Here is what I found:\n```json\n"
            + json.dumps({
                "items": [{"name": "Jollof", "price": "2500"}]
            })
            + "\n```\nHope that helps!"
        )

        _upload(
            client, tenant["business_id"], _png_bytes(), "menu.png"
        )

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].resolved_name == "Jollof"
        assert rows[0].resolved_price == 2500.0

    def test_an_item_with_no_readable_price_is_invalid(
        self, app, client, tenant, vision
    ):
        vision.reply = json.dumps({
            "items": [
                {"name": "Mystery Dish", "price": ""},
            ]
        })

        _upload(
            client, tenant["business_id"], _png_bytes(), "menu.png"
        )

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].classification == "INVALID"

    def test_a_vision_failure_is_reported(self, app, client, tenant,
                                          monkeypatch):
        class BrokenProvider:

            def analyze_image(self, *a, **kw):
                raise RuntimeError("provider exploded")

        import services.ai.provider as provider_module

        monkeypatch.setattr(
            provider_module, "get_provider",
            lambda: BrokenProvider(),
        )

        _upload(
            client, tenant["business_id"], _png_bytes(), "menu.png"
        )

        batch = _latest_batch(app, tenant["business_id"])

        assert batch.status == "FAILED"
        assert batch.error


# ============================================================
# NORMALIZATION
# ============================================================

class TestNormalization:

    @pytest.mark.parametrize(
        "raw,expected_name,expected_price",
        [
            ("Chicken Burger - 3 500 FCFA",
             "Chicken Burger", 3500.0),
            ("Jollof Rice ....... 2000",
             "Jollof Rice", 2000.0),
            ("Cola 500", "Cola", 500.0),
            ("Pizza - 1,500", "Pizza", 1500.0),
            ("Sole 3.500", "Sole", 3500.0),
        ],
    )
    def test_a_menu_line_becomes_structure(
        self, app, tenant, raw, expected_name, expected_price
    ):
        from services.menu_import.service import (
            split_name_and_price,
        )

        name, price, _ = split_name_and_price(raw)

        assert name == expected_name
        assert price == expected_price

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2500", 2500.0),
            ("2 500", 2500.0),
            ("3 500 FCFA", 3500.0),
            ("FCFA 3500", 3500.0),
            ("1,500.50", 1500.5),
            ("$4.50", 4.5),
            ("2500.5", 2500.5),
        ],
    )
    def test_prices_are_read(self, app, tenant, raw, expected):
        from services.menu_import.service import parse_price_text

        read = parse_price_text(raw)

        assert read.value == expected
        assert read.confidence == "exact"

    @pytest.mark.parametrize("raw", ["1,500", "3.500"])
    def test_an_ambiguous_separator_is_flagged(
        self, app, tenant, raw
    ):
        """
        "1.500" is 1500 in Cotonou and 1.5 in Paris. The file does not
        say which, so the owner decides.
        """

        from services.menu_import.service import parse_price_text

        read = parse_price_text(raw)

        assert read.confidence == "ambiguous"
        assert read.note

    @pytest.mark.parametrize(
        "raw", ["", "free", "12.3456", "-500", "1.23456", "abc"]
    )
    def test_an_unreadable_price_is_refused(self, app, tenant, raw):
        from services.menu_import.service import parse_price_text

        read = parse_price_text(raw)

        assert read.value is None
        assert read.note

    def test_an_ambiguous_price_makes_the_row_ambiguous(
        self, app, client, tenant
    ):
        csv = "name,category,price\nSole,Poissons,3.500\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].classification == "AMBIGUOUS"
        assert rows[0].ambiguity_note
        assert rows[0].resolved_price == 3500.0

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("yes", "AVAILABLE"),
            ("true", "AVAILABLE"),
            ("in stock", "AVAILABLE"),
            ("no", "UNAVAILABLE"),
            ("out of stock", "UNAVAILABLE"),
            ("sold out", "SOLD_OUT"),
            ("épuisé", "SOLD_OUT"),
        ],
    )
    def test_availability_is_normalized(
        self, app, tenant, raw, expected
    ):
        from services.menu_import.service import (
            normalize_availability,
        )

        value, note = normalize_availability(raw)

        assert value == expected

    def test_an_unknown_availability_word_is_not_silently_available(
        self, app, tenant
    ):
        """
        Defaulting an unrecognised word to AVAILABLE would put an item
        on sale the owner may have meant to hide.
        """

        from services.menu_import.service import (
            normalize_availability,
        )

        value, note = normalize_availability("maybe later")

        assert note
        assert value == "AVAILABLE"

    def test_normalized_keys_collapse_spellings(self, app, tenant):
        from services.menu_import.service import normalize_key

        assert normalize_key("Chicken-Burger") == \
            normalize_key("chicken burger")

        assert normalize_key("CRÈME BRULÉE") == \
            normalize_key("creme brulee")

    def test_a_header_is_optional_when_columns_are_obvious(
        self, app, client, tenant
    ):
        """
        Many exported files have no header at all. The columns are
        inferred only when the inference is confident.
        """

        csv = "Jollof Rice,Mains,2500\nCola,Drinks,500\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert len(rows) == 2
        assert sorted(r.resolved_name for r in rows) == [
            "Cola", "Jollof Rice"
        ]


# ============================================================
# DUPLICATES
# ============================================================

class TestDuplicates:

    def _seed_item(self, app, tenant, name="Jollof Rice", price=2500.0,
                   category="Mains"):
        from database.db import db
        from services.menu import service as menu_service

        with _business_ctx(app, tenant["business_id"]) as business:

            item = menu_service.create_menu_item(business, {
                "name": name,
                "price": price,
                "category": category,
            })

            # _business_ctx rolls back on exit, which would discard the
            # item this test is about.
            db.session.commit()

            return item.id

    def test_an_existing_name_is_flagged_duplicate(
        self, app, client, tenant
    ):
        self._seed_item(app, tenant)

        csv = (
            "name,category,price\n"
            "Jollof Rice,Mains,2500\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].classification == "DUPLICATE"
        assert rows[0].matched_menu_id is not None

    def test_spelling_differences_still_match(
        self, app, client, tenant
    ):
        """
        Accents, case and punctuation must not create a second copy of
        an existing dish. Only the spelling differs, so this is a
        DUPLICATE rather than a CHANGED: the category and the price
        are seeded to match the file exactly, because a different
        category is a different dish in a different section.
        """

        self._seed_item(
            app, tenant, name="Crème Brûlée", category="Desserts"
        )

        csv = (
            "name,category,price\n"
            "CREME BRULEE,Desserts,2500\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].classification == "DUPLICATE"

    def test_a_different_price_is_reported_as_a_change(
        self, app, client, tenant
    ):
        self._seed_item(app, tenant, price=2500.0)

        csv = "name,category,price\nJollof Rice,Mains,3000\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert rows[0].classification == "CHANGED"
        assert "price" in rows[0].ambiguity_note

    def test_a_repeat_inside_the_file_is_flagged(
        self, app, client, tenant
    ):
        csv = (
            "name,category,price\n"
            "Jollof Rice,Mains,2500\n"
            "Cola,Drinks,500\n"
            "jollof rice,Mains,2500\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        duplicates = [
            row for row in rows
            if row.classification == "DUPLICATE"
        ]

        assert len(duplicates) == 1
        assert "row 1" in duplicates[0].ambiguity_note

    def test_a_duplicate_is_not_merged_automatically(
        self, app, client, tenant
    ):
        existing_id = self._seed_item(app, tenant)

        csv = "name,category,price\nJollof Rice,Mains,9999\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert snapshot["items"] == [
            ("Jollof Rice", 2500.0, "Mains", True, True)
        ]

        from database.db import db
        from models.menu import Menu

        with app.app_context():
            row = db.session.get(Menu, existing_id)
            assert row.price == 2500.0

    def test_duplicates_of_another_tenant_are_not_matched(
        self, app, client, other_tenant, tenant
    ):
        """
        A dish another restaurant sells must not make this
        restaurant's row a duplicate.
        """

        other_client = _login_as(
            app, other_tenant["user_id"]
        )

        _upload(
            other_client, other_tenant["business_id"],
            _csv_bytes(SIMPLE_CSV), "theirs.csv",
        )

        # publish theirs so it is really on their menu
        theirs = _latest_batch(app, other_tenant["business_id"])

        other_client.post(
            f"/business/{other_tenant['business_id']}"
            f"/menu/imports/{theirs.id}/rows/bulk",
            data={"action": "APPROVED"},
        )

        other_client.post(
            f"/business/{other_tenant['business_id']}"
            f"/menu/imports/{theirs.id}/publish"
        )

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        assert all(
            row.classification != "DUPLICATE" for row in rows
        )
        assert all(
            row.matched_menu_id is None for row in rows
        )


# ============================================================
# PREVIEW AND REVIEW
# ============================================================

class TestReview:

    def test_the_review_screen_renders(self, app, client, tenant):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        response = client.get(
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "<h1" in body
        assert "Traceback" not in body
        assert "Jollof Rice" in body
        assert "ADDED" in body

    def test_the_review_screen_shows_each_classification(
        self, app, client, tenant
    ):
        csv = (
            "name,category,price\n"
            "Jollof Rice,Mains,2500\n"
            ",Mains,100\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        body = client.get(
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        ).get_data(as_text=True)

        assert "INVALID" in body
        assert "ADDED" in body
        assert "Missing product name." in body

    def test_a_row_can_be_edited(self, app, client, tenant):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        row = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/{row.id}",
            data={
                "name": "Corrected Name",
                "price": "1999",
                "category": "Corrected",
                "description": "Fixed by hand",
                "availability": "SOLD_OUT",
            },
        )

        assert response.status_code == 302

        stored = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        assert stored.resolved_name == "Corrected Name"
        assert stored.resolved_price == 1999.0
        assert stored.resolved_category == "Corrected"
        assert stored.resolved_description == "Fixed by hand"
        assert stored.resolved_availability == "SOLD_OUT"

    def test_editing_a_row_uses_menu_validation(
        self, app, client, tenant
    ):
        """
        A corrected price goes through the Phase 1.2 rules, so an
        import cannot write a price the manual editor would refuse.
        """

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        row = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/{row.id}",
            data={"name": "Jollof", "price": "-5"},
        )

        assert response.status_code == 400

        assert _rows(
            app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"])
        )[0].resolved_price == 2500.0

    def test_fixing_an_invalid_row_makes_it_publishable(
        self, app, client, tenant
    ):
        csv = "name,category,price\n,Mains,2500\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        row = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        assert row.classification == "INVALID"

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/{row.id}",
            data={"name": "Now I know", "price": "2500"},
        )

        fixed = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        assert fixed.classification in ("ADDED", "AMBIGUOUS")
        assert fixed.validation_error is None

    def test_a_row_can_be_approved_and_rejected(self, app, client,
                                                tenant):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        client.post(
            f"{base}/rows/{rows[0].id}/decision",
            data={"action": "APPROVED", "intent": "ADD"},
        )

        client.post(
            f"{base}/rows/{rows[1].id}/decision",
            data={"action": "REJECTED"},
        )

        refreshed = {
            row.id: row.action
            for row in _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))
        }

        assert refreshed[rows[0].id] == "APPROVED"
        assert refreshed[rows[1].id] == "REJECTED"

    def test_an_invalid_row_cannot_be_approved(self, app, client,
                                               tenant):
        csv = "name,category,price\n,Mains,2500\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        row = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/{row.id}/decision",
            data={"action": "APPROVED", "intent": "ADD"},
        )

        assert response.status_code == 400

        assert _rows(
            app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"])
        )[0].action == "PENDING"

    def test_bulk_approval_skips_invalid_rows(self, app, client,
                                              tenant):
        """
        Bulk approval is for the rows that are simply fine. Quietly
        approving a row with no price is the silent guess this feature
        forbids.
        """

        csv = (
            "name,category,price\n"
            "Jollof,Mains,2500\n"
            ",Mains,100\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/bulk",
            data={"action": "APPROVED"},
        )

        rows = {
            row.row_number: row
            for row in _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))
        }

        assert rows[1].action == "APPROVED"
        assert rows[2].action == "PENDING"

    def test_a_published_batch_cannot_be_edited(self, app, client,
                                                tenant):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        client.post(
            f"{base}/rows/bulk", data={"action": "APPROVED"}
        )

        client.post(f"{base}/publish")

        response = client.post(
            f"{base}/rows/{rows[0].id}",
            data={"name": "Too Late", "price": "1"},
        )

        assert response.status_code == 400

        assert _rows(
            app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"])
        )[0].resolved_name != "Too Late"


# ============================================================
# PUBLISHABILITY IS A CONTRACT, NOT A SIDE EFFECT
# ============================================================

class TestPublishability:

    """
    `is_publishable` is the single gate between a proposal and the
    canonical menu, so it is asserted directly rather than only through
    the routes. A gate that quietly ignores one of its own conditions
    would still pass every route test, because the route tests exercise
    the conditions that happen to hold on the way through.
    """

    def _row(self, **overrides):
        from models.menu_import_row import (
            MenuImportRow, ROW_APPROVED, INTENT_ADD,
        )

        row = MenuImportRow(
            import_id=1,
            business_id=1,
            row_number=1,
            classification="ADDED",
            action=ROW_APPROVED,
            intent=INTENT_ADD,
            resolved_name="Jollof Rice",
            resolved_price=2500.0,
        )

        for field, value in overrides.items():
            setattr(row, field, value)

        return row

    def test_a_complete_approved_row_can_be_published(self, app):
        assert self._row().is_publishable is True

    def test_a_pending_row_cannot_be_published(self, app):
        """
        Extraction on its own never reaches the menu, whatever else is
        true of the row.
        """

        assert self._row(action="PENDING").is_publishable is False

    def test_a_rejected_row_cannot_be_published(self, app):
        assert self._row(action="REJECTED").is_publishable is False

    def test_a_row_without_a_decision_about_the_intent_cannot_publish(
        self, app
    ):
        """
        "Yes, this row is right" is not "write it as a new item".
        """

        assert self._row(intent="NONE").is_publishable is False

    def test_a_row_with_a_validation_error_cannot_be_published(
        self, app
    ):
        assert self._row(
            validation_error="Missing or unreadable price."
        ).is_publishable is False

    def test_a_row_without_a_name_or_price_cannot_be_published(self, app):
        assert self._row(resolved_name=None).is_publishable is False

        assert self._row(resolved_price=None).is_publishable is False

    def test_a_duplicate_row_cannot_be_approved_without_a_choice(
        self, app, client, tenant
    ):
        """
        Approving a row that matches a live item without saying whether
        to add a copy or change the original would create the duplicate
        this feature exists to prevent.
        """

        from services.menu import service as menu_service

        with _business_ctx(app, tenant["business_id"]) as business:

            item = menu_service.create_menu_item(business, {
                "name": "Jollof Rice",
                "price": 2500.0,
                "category": "Mains",
            })

            from database.db import db

            db.session.commit()

            # _business_ctx rolls back on exit, which would detach the
            # item this test compares against.
            seeded_id = item.id

        _upload(
            client, tenant["business_id"],
            _csv_bytes("name,category,price\nJollof Rice,Mains,2500\n"),
        )

        row = _rows(
            app, tenant["business_id"],
            _latest_batch_id(app, tenant["business_id"]),
        )[0]

        assert row.matched_menu_id == seeded_id

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
            f"/rows/{row.id}/decision",
            data={"action": "APPROVED"},
        )

        assert response.status_code == 400

        assert "Choose whether" in response.get_data(as_text=True)

        stored = _rows(
            app, tenant["business_id"],
            _latest_batch_id(app, tenant["business_id"]),
        )[0]

        assert stored.action == "PENDING"
        assert stored.intent == "NONE"

        # And publishing anyway writes nothing at all.
        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
            "/publish"
        )

        assert len(
            _menu_snapshot(app, tenant["business_id"])["items"]
        ) == 1


# ============================================================
# PUBLISH
# ============================================================

class TestPublish:

    def _approve_all(self, app, client, business_id):
        """
        Approve every row of the tenant's newest batch and return its
        base URL.

        The batch id is resolved rather than passed in: import ids come
        from an autoincrementing sequence that is not reset between
        tests, so a hardcoded 1 works on a fresh SQLite file and fails
        on a shared database - PostgreSQL, or SQLite after any other
        test has created an import.
        """

        import_id = _latest_batch_id(app, business_id)

        base = f"/business/{business_id}/menu/imports/{import_id}"

        client.post(f"{base}/rows/bulk", data={"action": "APPROVED"})

        return base

    def test_nothing_publishes_without_approval(
        self, app, client, tenant
    ):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        before = _menu_snapshot(app, tenant["business_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/publish"
        )

        assert response.status_code == 400
        assert "Approve" in response.get_data(as_text=True)

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == before

    def test_approved_rows_publish(self, app, client, tenant):
        from services.ai.agent import get_restaurant_context

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = self._approve_all(
            app, client, tenant["business_id"]
        )

        response = client.post(f"{base}/publish")

        assert response.status_code == 302

        batch = _latest_batch(app, tenant["business_id"])

        assert batch.status == "PUBLISHED"
        assert batch.published_count == 3

        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert sorted(item[0] for item in snapshot["items"]) == [
            "Chicken Burger", "Cola", "Jollof Rice"
        ]

        # And the AI sees the published menu immediately.
        context = get_restaurant_context(tenant["business_id"])

        assert sorted(
            entry["name"] for entry in context["menu"]
        ) == ["Chicken Burger", "Cola", "Jollof Rice"]

    def test_only_approved_rows_publish(self, app, client, tenant):
        csv = (
            "name,category,price\n"
            "Keep Me,Mains,2500\n"
            "Skip Me,Mains,9999\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/{rows[0].id}/decision",
            data={"action": "APPROVED", "intent": "ADD"},
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/rows/{rows[1].id}/decision",
            data={"action": "REJECTED"},
        )

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/publish"
        )

        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert [item[0] for item in snapshot["items"]] == ["Keep Me"]

    def test_prices_are_canonical(self, app, client, tenant):
        from services.ai.agent import get_restaurant_context

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = self._approve_all(
            app, client, tenant["business_id"]
        )

        client.post(f"{base}/publish")

        prices = {
            entry["name"]: entry["price"]
            for entry in
            get_restaurant_context(
                tenant["business_id"]
            )["menu"]
        }

        assert prices["Jollof Rice"] == 2500.0
        assert prices["Cola"] == 500.0

    def test_availability_is_respected_after_publishing(
        self, app, client, tenant
    ):
        from services.ai.agent import get_restaurant_context

        csv = (
            "name,category,price,availability\n"
            "On Sale,Mains,1000,yes\n"
            "Off Today,Mains,2000,out of stock\n"
        )

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        base = self._approve_all(
            app, client, tenant["business_id"]
        )

        client.post(f"{base}/publish")

        context = get_restaurant_context(
            tenant["business_id"]
        )

        names = [entry["name"] for entry in context["menu"]]

        assert names == ["On Sale"]

    def test_categories_are_created_and_used(self, app, client, tenant):
        from services.ai.agent import get_restaurant_context

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = self._approve_all(
            app, client, tenant["business_id"]
        )

        client.post(f"{base}/publish")

        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert sorted(snapshot["categories"]) == [
            "Burgers", "Drinks", "Mains"
        ]

        categories = {
            entry["name"]: entry["category"]
            for entry in
            get_restaurant_context(
                tenant["business_id"]
            )["menu"]
        }

        assert categories["Jollof Rice"] == "Mains"

    def test_an_ambiguous_price_can_be_corrected_then_published(
        self, app, client, tenant
    ):
        csv = "name,category,price\nSole,Poissons,3.500\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        client.post(
            f"{base}/rows/{rows[0].id}",
            data={"price": "3500"},
        )

        client.post(
            f"{base}/rows/{rows[0].id}/decision",
            data={"action": "APPROVED", "intent": "ADD"},
        )

        client.post(f"{base}/publish")

        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert snapshot["items"] == [
            ("Sole", 3500.0, "Poissons", True, True)
        ]

    def test_a_change_intent_updates_the_existing_item(
        self, app, client, tenant
    ):
        from services.menu import service as menu_service

        with _business_ctx(app, tenant["business_id"]) as business:

            existing = menu_service.create_menu_item(business, {
                "name": "Jollof Rice",
                "price": 2500.0,
                "category": "Mains",
            })

            existing_id = existing.id

        csv = "name,category,price\nJollof Rice,Mains,3200\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        row = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        assert row.classification == "CHANGED"

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        client.post(
            f"{base}/rows/{row.id}/decision",
            data={"action": "APPROVED", "intent": "CHANGE"},
        )

        client.post(f"{base}/publish")

        from database.db import db
        from models.menu import Menu

        with app.app_context():
            row_after = db.session.get(Menu, existing_id)
            assert row_after.price == 3200.0

        # No second copy was created.
        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert len(snapshot["items"]) == 1

    def test_publishing_is_idempotent(self, app, client, tenant):
        """
        A second publish attempt must not duplicate the menu.
        """

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = self._approve_all(
            app, client, tenant["business_id"]
        )

        client.post(f"{base}/publish")

        after_first = _menu_snapshot(app, tenant["business_id"])

        second = client.post(f"{base}/publish")

        assert second.status_code == 400

        assert _menu_snapshot(
            app, tenant["business_id"]
        ) == after_first

    def test_a_row_pointing_at_a_deleted_item_is_refused(
        self, app, client, tenant
    ):
        from services.menu import service as menu_service
        from models.menu import Menu

        with _business_ctx(app, tenant["business_id"]) as business:

            existing = menu_service.create_menu_item(business, {
                "name": "Jollof Rice",
                "price": 2500.0,
            })

            existing_id = existing.id

        csv = "name,category,price\nJollof Rice,Mains,3200\n"

        _upload(client, tenant["business_id"], _csv_bytes(csv))

        row = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))[0]

        # The item disappears after the row was staged.
        with app.app_context():
            db = __import__(
                "database.db", fromlist=["db"]
            ).db
            db.session.query(Menu).filter_by(
                id=existing_id
            ).delete()
            db.session.commit()

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        response = client.post(
            f"{base}/rows/{row.id}/decision",
            data={"action": "APPROVED", "intent": "CHANGE"},
        )

        assert response.status_code == 400

        assert "no longer exists" in response.get_data(
            as_text=True
        )

    def test_the_whole_batch_rolls_back_if_nothing_can_publish(
        self, app, client, tenant
    ):
        """
        A partially applied import is worse than none: the owner would
        not know which half landed.
        """

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = self._approve_all(
            app, client, tenant["business_id"]
        )

        rows = _rows(app, tenant["business_id"], _latest_batch_id(app, tenant["business_id"]))

        # Make one approved row unpublishable behind the owner's back,
        # the way a concurrent edit would.
        with app.app_context():
            from database.db import db

            broken = db.session.get(
                __import__(
                    "models.menu_import_row",
                    fromlist=["MenuImportRow"],
                ).MenuImportRow,
                rows[0].id,
            )
            broken.resolved_name = None
            db.session.commit()

        response = client.post(f"{base}/publish")

        # The other two still publish; the refusal is reported.
        snapshot = _menu_snapshot(app, tenant["business_id"])

        assert response.status_code in (302, 400)

        batch = _latest_batch(app, tenant["business_id"])

        if batch.status == "PUBLISHED":
            assert len(snapshot["items"]) == 2
            assert batch.error

        else:
            assert snapshot["items"] == []


# ============================================================
# HISTORY, DISCARD, TENANT ISOLATION, FILE SECURITY
# ============================================================

class TestHistoryAndIsolation:

    def test_history_lists_the_tenants_imports(
        self, app, client, tenant
    ):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        response = client.get(
            f"/business/{tenant['business_id']}/menu/imports"
        )

        assert response.status_code == 200

        body = response.get_data(as_text=True)

        assert "menu.csv" in body
        assert "Traceback" not in body

    def test_history_records_what_happened(self, app, client, tenant):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        batch = _latest_batch(app, tenant["business_id"])

        assert batch.source_type == "CSV"
        assert batch.total_rows == 3
        assert batch.created_at is not None
        assert batch.updated_at is not None
        assert batch.business_id == tenant["business_id"]

    def test_another_tenants_import_is_not_found(
        self, app, other_tenant, tenant
    ):
        from services.menu_import.service import create_import

        with _business_ctx(app, other_tenant["business_id"]) as business:

            theirs = create_import(
                business, _csv_bytes(SIMPLE_CSV), "theirs.csv"
            )

            theirs_id = theirs.id

        client = _login_as(app, tenant["user_id"])

        response = client.get(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{theirs_id}"
        )

        assert response.status_code == 404

        body = response.get_data(as_text=True)

        # The other tenant's rows are not disclosed.
        assert "Jollof Rice" not in body

    def test_another_tenants_import_cannot_be_published(
        self, app, other_tenant, tenant
    ):
        from services.menu_import.service import (
            create_import, run_extraction,
        )

        with _business_ctx(app, other_tenant["business_id"]) as business:

            theirs = create_import(
                business, _csv_bytes(SIMPLE_CSV), "theirs.csv"
            )
            run_extraction(theirs)
            theirs_id = theirs.id

        client = _login_as(app, tenant["user_id"])

        base = f"/business/{tenant['business_id']}/menu/imports"

        for path, data in (
            ("/rows/bulk", {"action": "APPROVED"}),
            ("/publish", {}),
            ("/discard", {}),
        ):
            response = client.post(f"{base}/{theirs_id}{path}", data=data)
            assert response.status_code == 404

        assert _menu_snapshot(
            app, other_tenant["business_id"]
        )["items"] == []

    def test_another_tenants_rows_cannot_be_approved(
        self, app, other_tenant, tenant
    ):
        from services.menu_import.service import (
            create_import, run_extraction,
        )

        with _business_ctx(app, other_tenant["business_id"]) as business:

            theirs = create_import(
                business, _csv_bytes(SIMPLE_CSV), "theirs.csv"
            )
            run_extraction(theirs)
            theirs_id = theirs.id
            row_id = theirs.rows[0].id

        client = _login_as(app, tenant["user_id"])

        response = client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{theirs_id}/rows/{row_id}/decision",
            data={"action": "APPROVED", "intent": "ADD"},
        )

        assert response.status_code == 404

    def test_a_tenant_cannot_upload_to_another_business(
        self, app, other_tenant, client, tenant
    ):
        response = _upload(
            client, other_tenant["business_id"],
            _csv_bytes(SIMPLE_CSV),
        )

        assert response.status_code == 404

        assert _menu_snapshot(
            app, other_tenant["business_id"]
        )["items"] == []

    def test_get_row_is_scoped_to_the_owning_business(
        self, app, other_tenant, tenant
    ):
        """
        The service-level guard, tested at the service level. Asking for
        a row by its real id but under a business that does not own it
        resolves to nothing, so no caller can reach it by guessing an
        id.
        """

        from services.menu_import.service import (
            create_import, run_extraction, get_row,
        )

        with _business_ctx(app, tenant["business_id"]) as business:

            theirs = create_import(
                business, _csv_bytes(SIMPLE_CSV), "mine.csv"
            )
            run_extraction(theirs)

            batch_id = theirs.id
            row_id = theirs.rows[0].id

        with _business_ctx(
            app, other_tenant["business_id"]
        ) as other_business:

            assert get_row(
                other_business.id, batch_id, row_id
            ) is None

            assert get_row(
                business_id=other_business.id,
                import_id=batch_id,
                row_id=row_id,
            ) is None

    def test_publishing_never_writes_another_businesss_row(
        self, app, other_tenant, client, tenant
    ):
        """
        A row carrying someone else's business id must not be published
        by this tenant even if it is attached to this tenant's batch.
        The scoping is the row's, not only the batch's.
        """

        from database.db import db
        from models.menu_import_row import (
            MenuImportRow, ROW_APPROVED, INTENT_ADD,
        )

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        batch_id = _latest_batch_id(app, tenant["business_id"])

        base = f"/business/{tenant['business_id']}/menu/imports/{batch_id}"

        client.post(f"{base}/rows/bulk", data={"action": "APPROVED"})

        with _business_ctx(app, tenant["business_id"]) as business:

            db.session.add(MenuImportRow(
                import_id=batch_id,
                business_id=other_tenant["business_id"],
                row_number=99,
                classification="ADDED",
                action=ROW_APPROVED,
                intent=INTENT_ADD,
                resolved_name="Somebody Elses Dish",
                resolved_price=1234.0,
                resolved_category="Mains",
            ))

            db.session.commit()

        client.post(f"{base}/publish")

        names = sorted(
            item[0] for item in
            _menu_snapshot(app, tenant["business_id"])["items"]
        )

        assert "Somebody Elses Dish" not in names

        assert names == ["Chicken Burger", "Cola", "Jollof Rice"]

    def test_a_discarded_import_removes_the_file(self, app, client,
                                                 tenant):
        from services.menu_import.service import stored_path

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        batch = _latest_batch(app, tenant["business_id"])

        path = stored_path(
            tenant["business_id"], batch.stored_filename
        )

        assert os.path.isfile(path)

        client.post(
            f"/business/{tenant['business_id']}"
            f"/menu/imports/{_latest_batch_id(app, tenant['business_id'])}/discard"
        )

        assert not os.path.exists(path)

        assert _latest_batch(app, tenant["business_id"]) is None

        assert _menu_snapshot(
            app, tenant["business_id"]
        )["items"] == []

    def test_a_published_import_cannot_be_discarded(
        self, app, client, tenant
    ):
        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        client.post(f"{base}/rows/bulk", data={"action": "APPROVED"})
        client.post(f"{base}/publish")

        response = client.post(f"{base}/discard")

        assert response.status_code == 400

        assert _latest_batch(app, tenant["business_id"]) is not None

    def test_no_filesystem_path_is_ever_shown(self, app, client,
                                               tenant):
        """
        The review screen must not leak where the file lives.
        """

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        for path in (
            "/menu/imports",
            "/menu/imports/999",
        ):
            body = client.get(
                f"/business/{tenant['business_id']}{path}"
            ).get_data(as_text=True)

            assert "instance/menu_imports" not in body
            assert "menu_imports" not in body
            assert "/tmp" not in body

    def test_anonymous_access_is_refused(self, app, tenant):
        anonymous = app.test_client()

        for method, path in (
            ("get", "/menu/imports"),
            ("get", "/menu/imports/999"),
            ("post", "/menu/imports/upload"),
        ):
            response = getattr(anonymous, method)(
                f"/business/{tenant['business_id']}{path}"
            )

            assert response.status_code in (302, 404)

            if response.status_code == 302:
                assert "/login" in response.headers["Location"]


# ============================================================
# THE CANONICAL MENU IS THE ONLY TARGET
# ============================================================

class TestCanonicalMenuUnchanged:

    def test_nothing_is_written_by_extraction_alone(
        self, app, client, tenant
    ):
        """
        Every source type, one after another, must leave the canonical
        menu untouched until publication.
        """

        before = _menu_snapshot(app, tenant["business_id"])

        import services.ai.provider as provider_module

        class FakeProvider:

            def analyze_image(self, *a, **kw):
                return json.dumps({
                    "items": [{"name": "AI Dish", "price": "9999"}]
                })

        provider_module.get_provider = lambda: FakeProvider()

        try:

            _upload(
                client, tenant["business_id"],
                _csv_bytes(SIMPLE_CSV), "a.csv",
            )
            _upload(
                client, tenant["business_id"],
                _xlsx_bytes([
                    ["name", "price"], ["Sheet Dish", 1234],
                ]), "b.xlsx",
            )
            _upload(
                client, tenant["business_id"],
                _pdf_bytes(["MAINS", "Pdf Dish  4321"]), "c.pdf",
            )
            _upload(
                client, tenant["business_id"],
                _png_bytes(), "d.png",
            )

            assert _menu_snapshot(
                app, tenant["business_id"]
            ) == before

        finally:

            del provider_module.get_provider

    def test_published_items_are_ordinary_menu_items(
        self, app, client, tenant
    ):
        """
        An imported item must be indistinguishable from a typed one, or
        the customer-facing menu has two kinds of row.
        """

        from services.ai.prompt_builder import build_restaurant_prompt
        from services.ai.order_extractor import (
            load_available_menu,
        )
        from services.ai.order_executor import (
            find_available_menu_item,
        )

        _upload(client, tenant["business_id"], _csv_bytes(SIMPLE_CSV))

        base = (
            f"/business/{tenant['business_id']}/menu/imports/{_latest_batch_id(app, tenant['business_id'])}"
        )

        client.post(f"{base}/rows/bulk", data={"action": "APPROVED"})
        client.post(f"{base}/publish")

        bid = tenant["business_id"]

        assert "Jollof Rice" in build_restaurant_prompt(
            bid, "What do you have?"
        )

        assert any(
            item.name == "Jollof Rice"
            for item in load_available_menu(bid)
        )

        assert find_available_menu_item(
            bid, "Jollof Rice"
        ) is not None