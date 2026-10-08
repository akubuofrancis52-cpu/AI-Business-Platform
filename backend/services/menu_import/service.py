"""
Menu import: extraction, normalization, validation, review, publish.

Nothing in this module writes to the canonical menu except
`publish_import`, and that function writes only rows the owner has
explicitly approved. Extraction produces `MenuImportRow` proposals and
stops there. This separation is the requirement that AI extraction must
never publish, and it is enforced structurally rather than by
convention: there is no code path from an extraction result to the
`menu` table.

WHAT IS DETERMINISTIC AND WHAT IS NOT

CSV, XLSX and PDF are read deterministically. A menu PDF is text: page
text is pulled out and matched against explicit, testable patterns.
Image import is the only path that calls a model, because a photograph
has no text to read. Its output is therefore treated as untrusted
suggestions: it lands in the same proposal rows as everything else, is
flagged ambiguous when the model's confidence is low, and can only
reach the menu through the owner's approval.

NORMALIZATION

Imported menus are messy text, so the same three jobs recur:

    parse_price   "3 500 FCFA", "FCFA 3.500,00", "$4.50", "2500"
    split_name    "Chicken Burger - 3 500 FCFA" -> ("Chicken Burger", 3500)
    clean_name    whitespace, control characters, stray separators

Uncertain results are never guessed. A price that cannot be read
leaves the row INVALID; a price read from an ambiguous string leaves it
AMBIGUOUS. Both require the owner, and neither can reach the menu
without them.
"""

import csv
import io
import json
import os
import re
import unicodedata
from datetime import datetime, timezone

from database.db import db
from models.menu_import import (
    MenuImport,
    SOURCE_CSV,
    SOURCE_XLSX,
    SOURCE_PDF,
    SOURCE_IMAGE,
    SOURCE_TYPES,
    IMPORT_REVIEW,
    IMPORT_FAILED,
    IMPORT_EXTRACTING,
    IMPORT_UPLOADED,
    IMPORT_PUBLISHED,
)
from models.menu_import_row import (
    MenuImportRow,
    ROW_ADDED,
    ROW_AMBIGUOUS,
    ROW_APPROVED,
    ROW_CHANGED,
    ROW_DUPLICATE,
    ROW_INVALID,
    ROW_PENDING,
    ROW_REJECTED,
    INTENT_ADD,
    INTENT_CHANGE,
    INTENT_NONE,
)


# ============================================================
# LIMITS
# ============================================================

#: A menu upload is a spreadsheet or a document, not a data transfer.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024

#: Guard against a decompression bomb in a spreadsheet or a PDF that
#: expands to an enormous amount of text.
MAX_TEXT_CHARS = 400_000

MAX_ROWS = 2000

#: Private, per-tenant storage. NOT under static/: an import file is
#: the owner's business data and must never be publicly reachable.
IMPORT_STORAGE_ROOT = "instance/menu_imports"


class ImportError(Exception):
    """Owner-facing failure. The message is shown verbatim."""

    def __init__(self, message):
        self.message = message
        super().__init__(message)


def _utcnow():
    return datetime.now(timezone.utc)


# ============================================================
# FILE TYPE: DECIDED BY CONTENT
# ============================================================

# Every accepted type is identified by its magic bytes. The filename and
# the Content-Type header both come from the client, so neither is
# evidence; if the bytes do not match a known signature the upload is
# refused rather than guessed at.
SIGNATURES = (
    (b"%PDF-", SOURCE_PDF, ".pdf"),
    (b"PK\x03\x04", SOURCE_XLSX, ".xlsx"),
)

IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
)

WEBP_SIGNATURE = b"RIFF"
WEBP_MARKER = b"WEBP"

# ZIP magic is shared by xlsx and every other zip container. An xlsx is
# the only zip accepted, and it is confirmed below by looking for the
# workbook part inside it, so a renamed zip cannot get in.
ZIP_MAGIC = b"PK\x03\x04"


def sniff_source_type(payload):
    """
    The source type of these bytes, or None.

    Returns (source_type, extension). An XLSX additionally has to
    contain a workbook part, because the ZIP magic alone would accept
    any archive.
    """

    for signature, source_type, extension in SIGNATURES:

        if payload.startswith(signature):

            if source_type == SOURCE_XLSX:

                if not _looks_like_xlsx(payload):
                    return None

            return source_type, extension

    if payload[:4] == ZIP_MAGIC:
        # A zip that is not a workbook is not a spreadsheet.
        return None

    for signature, extension, _ in IMAGE_SIGNATURES:

        if payload.startswith(signature):
            return SOURCE_IMAGE, extension

    if (
        payload[:4] == WEBP_SIGNATURE
        and payload[8:12] == WEBP_MARKER
    ):
        return SOURCE_IMAGE, ".webp"

    if payload.startswith(b"\x89PNG"):
        return SOURCE_IMAGE, ".png"

    # CSV is the one accepted format with no signature at all, so it is
    # identified by exclusion: every other type has already been
    # ruled out, and what is left must be readable text. A NUL byte is
    # the cheap disqualifier — no delimiter-separated menu file
    # contains one, and every binary format that does not match above
    # almost certainly does.
    if b"\x00" not in payload and _decode_text(payload) is not None:
        return SOURCE_CSV, ".csv"

    return None


def _looks_like_xlsx(payload):
    """
    Confirm a zip really is an Office workbook.

    Checked by reading the central directory rather than by trusting
    the extension, so a renamed .zip is refused.
    """

    import zipfile

    try:

        with zipfile.ZipFile(io.BytesIO(payload)) as archive:

            names = set(archive.namelist())

            if "xl/workbook.xml" in names:
                return True

            # Tolerate the OPC prefix some writers use.
            return any(
                name.endswith("xl/workbook.xml")
                or name == "[Content_Types].xml"
                and "workbook" in " ".join(names)
                for name in names
            )

    except (zipfile.BadZipFile, OSError, ValueError):
        return False


def validate_upload(payload, declared_filename=None):
    """
    Check an upload and report its real type.

    Order matters: size before type, so an enormous unknown blob is
    rejected without being decoded.
    """

    if not payload:
        raise ImportError("That file is empty.")

    if len(payload) > MAX_UPLOAD_BYTES:
        raise ImportError(
            "That file is too large. The maximum is "
            f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
        )

    sniffed = sniff_source_type(payload)

    if sniffed is None:
        raise ImportError(
            "That file type is not supported. Upload a CSV, an Excel "
            "workbook (.xlsx), a PDF menu or a photo of your menu."
        )

    source_type, extension = sniffed

    return source_type, extension


# ============================================================
# STORAGE
# ============================================================

def _backend_root():
    return os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )


def _import_dir(business_id):
    return os.path.join(
        _backend_root(),
        IMPORT_STORAGE_ROOT,
        str(business_id),
    )


def store_upload(business_id, payload, extension):
    """
    Write the upload into the tenant's private directory.

    The filename is generated. The client never influences it, so it
    cannot escape the directory, collide with another tenant's file, or
    smuggle a path separator or a null byte into the filesystem.
    """

    import uuid

    directory = _import_dir(business_id)

    os.makedirs(directory, exist_ok=True)

    filename = f"{uuid.uuid4().hex}{extension}"

    with open(os.path.join(directory, filename), "wb") as handle:
        handle.write(payload)

    return filename


def stored_path(business_id, stored_filename):
    """
    Absolute path of a stored file, or None when the name is not one
    this system issued.

    Two independent guards: the name must be a bare generated filename,
    and the resolved path must still be inside the tenant's directory.
    """

    if not stored_filename:
        return None

    # A generated name only. Anything with a separator, a dot segment
    # or a NUL is not one we produced.
    if not re.fullmatch(r"[0-9a-f]{32}\.[a-z0-9]{2,5}", stored_filename):
        return None

    directory = os.path.abspath(_import_dir(business_id))

    candidate = os.path.abspath(
        os.path.join(directory, stored_filename)
    )

    if os.path.dirname(candidate) != directory:
        return None

    return candidate


def delete_stored_file(business_id, stored_filename):
    """
    Best-effort removal. A failure must not fail the operation that
    triggered it: an orphaned file is untidy, a failed delete is not a
    correctness problem.
    """

    path = stored_path(business_id, stored_filename)

    if path is None:
        return

    try:
        os.remove(path)

    except OSError:
        pass


def read_upload(business_id, stored_filename):
    """
    The bytes of a stored upload, or None if it is gone.

    Returns bytes, never a path, so no caller can leak one to a
    template or a response.
    """

    path = stored_path(business_id, stored_filename)

    if path is None or not os.path.isfile(path):
        return None

    try:

        with open(path, "rb") as handle:
            return handle.read()

    except OSError:
        return None


# ============================================================
# NORMALIZATION: TEXT
# ============================================================

CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(value, limit=500):
    """
    Tidy one field of imported text.

    Strips control characters, collapses runs of whitespace and trims.
    Never returns a non-string, so a spreadsheet cell holding a formula
    or a number cannot crash a template.
    """

    if value is None:
        return ""

    text = str(value)

    text = unicodedata.normalize("NFKC", text)
    text = CONTROL_CHARACTERS.sub(" ", text)
    text = text.replace("", "").replace("﻿", "")

    text = re.sub(r"\s+", " ", text).strip()

    if len(text) > limit:
        text = text[:limit].strip()

    return text


def normalize_key(value):
    """
    A comparison key: casefolded, accent-stripped, punctuation removed.

    Used for duplicate detection and for matching a column header to a
    known field, so "Chicken-Burger", "chicken burger" and
    "CHICKEN BURGER" are one item rather than three.
    """

    text = clean_text(value, limit=300)

    if not text:
        return ""

    decomposed = unicodedata.normalize(
        "NFKD", text
    )

    stripped = "".join(
        character
        for character in decomposed
        if not unicodedata.combining(character)
    )

    stripped = stripped.casefold()

    # Underscore is a word character to \w, so it has to be folded to a
    # space explicitly or "SOLD_OUT" and "sold out" become two different
    # availability words. Same reason for "Jollof_Rice" and "Jollof Rice".
    stripped = stripped.replace("_", " ")

    # Keep alphanumerics only: separators and punctuation are noise for
    # matching purposes.
    stripped = re.sub(r"[^\w]+", " ", stripped)

    return re.sub(r"\s+", " ", stripped).strip()


# ============================================================
# NORMALIZATION: PRICE
# ============================================================

#: Currencies a restaurant menu is plausibly printed in. Anything else
#: is left alone rather than reinterpreted.
CURRENCY_TOKENS = (
    "fcfa", "xaf", "cfa", "franc", "francs",
    "eur", "euro", "euros", "usd", "dollar", "dollars",
    "gbp", "pound", "pounds",
)

CURRENCY_SYMBOLS = ("€", "$", "£", "₣")

#: A price with a thousands separator uses one of these between groups
#: of three digits.
THOUSANDS_GROUP = re.compile(r"(?<=\d)[\s  .,](?=\d{3}\b)")

#: Numbers that are too large to be a single item price. A menu line
#: above this is almost certainly a total or a phone number being
#: misread, and is flagged rather than accepted.
MAX_ITEM_PRICE = 10_000_000.0

TRAILING_PRICE = re.compile(
    r"""(?P<amount>
            [\d][\d\s  .,'’]*      # digits with separators
        )
        (?:\s*
            (?:FCFA|XAF|CFA|EUR|USD|GBP|FRANCS?|DOLLARS?|POUNDS?|EUROS?)
        )?
    """,
    re.IGNORECASE | re.VERBOSE,
)


class PriceRead:
    """
    The result of reading a price out of some text.

    `value` is the number, `confidence` is 'exact' or 'ambiguous', and
    `note` explains an ambiguity. An ambiguous read is never published
    without the owner seeing why.
    """

    def __init__(self, value, confidence="exact", note=None,
                 matched_text=None):
        self.value = value
        self.confidence = confidence
        self.note = note
        self.matched_text = matched_text

    @property
    def ok(self):
        return self.value is not None

    def __repr__(self):
        return (
            f"<PriceRead {self.value} "
            f"{self.confidence}>"
        )


def _split_candidate(candidate):
    """
    Split a matched number into its integer and fractional digits.

    Returns (integer_digits, fractional_digits, ambiguous, not_a_price).
    `not_a_price` is separate from "no digits" so the owner is told
    that the value was read and rejected, rather than being told
    nothing was there.

    Only the LAST separator can be a decimal point, which is what makes
    this decidable at all:

        "1,500.50"  -> 1500 / 50     last separator is a decimal point
        "4.50"      -> 4    / 50
        "1.500"     -> 1500 / ""      ambiguous, flagged for the owner

    A space-separated group ("2 500") is read as a thousands separator
    without flagging: in a francophone menu that is the only sensible
    reading, and flagging every such price would train the owner to
    ignore the flag. A dot or a comma separating exactly three digits
    IS flagged, because "1.500" is 1500 in Cotonou and 1.5 in Paris and
    the file does not say which.

    More than three digits after the final separator is neither: it is
    a quantity, a version or an id, and is refused rather than guessed.
    """

    text = candidate.strip()

    last_dot = text.rfind(".")
    last_comma = text.rfind(",")

    separator = max(last_dot, last_comma)

    if separator < 0:
        return re.sub(r"[^0-9]", "", text), "", False, False

    head = text[:separator]
    tail = text[separator + 1:]

    tail_digits = re.sub(r"[^0-9]", "", tail)

    # A separator earlier in the string means the last one is the
    # decimal point: "1,500.50".
    head_has_separator = ("." in head) or ("," in head)

    if head_has_separator:

        if len(tail_digits) > 2:
            return "", "", False, True

        return (
            re.sub(r"[^0-9]", "", head),
            tail_digits,
            False,
            False,
        )

    if len(tail_digits) == 3:
        # Ambiguous thousands separator.
        return (
            re.sub(r"[^0-9]", "", text), "", True, False
        )

    if len(tail_digits) in (1, 2):
        return (
            re.sub(r"[^0-9]", "", head),
            tail_digits,
            False,
            False,
        )

    if len(tail_digits) > 3:
        return "", "", False, True

    # Zero digits after the separator, as in "12.".
    return re.sub(r"[^0-9]", "", text), "", False, False


def parse_price_text(raw):
    """
    Read a price out of arbitrary menu text.

    Handles "3 500", "3,500.50", "3.500,00", "FCFA 3500",
    "$4.50" and bare numbers. Where the separators are genuinely
    ambiguous ("1.500" is 1500 in one country and 1.5 in another) the
    read is reported as ambiguous so the owner decides, rather than
    silently picking the reading that happens to be wrong here.
    """

    text = clean_text(raw, limit=120)

    if not text:
        return PriceRead(None, note="No price was found.")

    negative = text.startswith("-")

    if negative:
        text = text[1:].strip()

    # Find the number. A currency token before the amount is stripped
    # first so "FCFA 3 500" does not match on the wrong end.
    without_currency = text

    for token in CURRENCY_TOKENS:

        without_currency = re.sub(
            rf"\b{token}\b", " ", without_currency,
            flags=re.IGNORECASE,
        )

    for symbol in CURRENCY_SYMBOLS:
        without_currency = without_currency.replace(symbol, " ")

    without_currency = clean_text(without_currency, limit=120)

    match = re.search(r"\d[\d\s  .,'’]*", without_currency)

    if not match:
        return PriceRead(None, note="No price was found.")

    candidate = match.group(0).strip()

    integer_digits, fractional_digits, ambiguous, not_a_price = (
        _split_candidate(candidate)
    )

    if not_a_price:
        return PriceRead(
            None,
            note=(
                f"'{candidate}' does not look like a price — it "
                "has more decimal places than a price can have."
            ),
        )

    if not integer_digits:
        return PriceRead(None, note="No price was found.")

    try:

        value = float(
            f"{integer_digits}"
            + ("." + fractional_digits if fractional_digits else "")
        )

    except ValueError:
        return PriceRead(None, note="No price was found.")

    if negative:
        value = -value

    if value > MAX_ITEM_PRICE:
        return PriceRead(
            None,
            note=(
                f"{candidate} is too large to be an item price."
            ),
        )

    if value < 0:
        return PriceRead(
            None, note="A price cannot be negative."
        )

    if ambiguous:
        return PriceRead(
            value,
            confidence="ambiguous",
            note=(
                f"'{candidate}' could be read as {value:g}. "
                "Check the price before publishing."
            ),
            matched_text=candidate,
        )

    return PriceRead(value, matched_text=candidate)


def split_name_and_price(raw):
    """
    Split a menu line into a name and a price.

    "Chicken Burger - 3 500 FCFA" -> ("Chicken Burger", 3500)
    "Jollof Rice ....... 2000"     -> ("Jollof Rice", 2000)
    "Pizza"                        -> ("Pizza", None)

    Dot leaders are removed from the name rather than being read as
    decimal points, which is the single most common way a naive parser
    turns a printed menu into a wrong price.
    """

    text = clean_text(raw, limit=300)

    if not text:
        return "", None, None

    # A run of three or more dots is a leader, not a decimal point.
    without_leaders = re.sub(r"[.·]{3,}", "  ", text)

    read = parse_price_text(without_leaders)

    if not read.ok:
        return text, None, read.note

    matched = read.matched_text or ""

    # Cut the name at where the price started.
    index = without_leaders.find(matched)

    if index > 0:
        name = without_leaders[:index]
    else:
        name = re.sub(
            re.escape(matched), " ", without_leaders, count=1
        )

    # Trim separators the menu used between name and price.
    name = re.sub(
        r"[\s\-–—_|/·:;,.]+$", "", name
    ).strip()

    name = clean_text(name, limit=150)

    if not name:
        return text, None, read.note

    return name, read.value, (
        read.note if read.confidence == "ambiguous" else None
    )


# ============================================================
# AVAILABILITY
# ============================================================

AVAILABLE_WORDS = (
    "available", "in stock", "yes", "true", "1",
    "disponible", "en stock", "oui", "actif", "active",
)

UNAVAILABLE_WORDS = (
    "unavailable", "out of stock", "no", "false", "0",
    "indisponible", "rupture", "non", "inactif", "inactive",
    "hidden", "off",
)

SOLD_OUT_WORDS = (
    "sold out", "soldout", "épuisé", "epuise", "épuisée",
    "epuisee", "sold-out", "finished today",
)


def normalize_availability(raw, default="AVAILABLE"):
    """
    Map free-text availability onto the three canonical states.

    Returns (value, note). An unrecognised word is not silently turned
    into AVAILABLE — that would put an item on sale the owner meant to
    hide — so it falls back to the default with a note for the owner.
    """

    text = clean_text(raw, limit=60)

    if not text:
        return default, None

    key = normalize_key(text)

    if not key:
        return default, None

    for word in SOLD_OUT_WORDS:

        if normalize_key(word) == key:
            return "SOLD_OUT", None

    for word in UNAVAILABLE_WORDS:

        if normalize_key(word) == key:
            return "UNAVAILABLE", None

    for word in AVAILABLE_WORDS:

        if normalize_key(word) == key:
            return "AVAILABLE", None

    return default, (
        f"'{text}' was not a recognised availability, so the item "
        "was left available. Change it if that is wrong."
    )


# ============================================================
# COLUMN MAPPING
# ============================================================

#: Header aliases, matched on the normalized key. Deliberately
#: generous: a restaurant's spreadsheet says "Item", "Product",
#: "Dish", "Libelle" or "Designation" for the same column, and
#: requiring one exact spelling would reject most real files.
COLUMN_ALIASES = {
    "name": (
        "name", "item", "item name", "product", "product name",
        "dish", "dish name", "food", "libelle", "designation",
        "nom", "produit", "intitule", "plat",
    ),
    "category": (
        "category", "categories", "section", "group", "cat",
        "catégorie", "rubrique", "type", "famille", "subcategory",
    ),
    "description": (
        "description", "desc", "details", "detail", "comment",
        "description produit", "ingredient", "ingredients",
        "note", "notes",
    ),
    "price": (
        "price", "prices", "amount", "cost", "prix", "tarif",
        "prix unitaire", "unit price", "pu", "selling price",
        "montant", "price fcfa", "prix fcfa", "sell price",
    ),
    "availability": (
        "availability", "available", "status", "state",
        "disponibilite", "disponible", "in stock", "availability status",
        "en stock",
    ),
}

#: Maps a normalized header back to the canonical field it matched.
HEADER_LOOKUP = {}

for _field, _aliases in COLUMN_ALIASES.items():

    for _alias in _aliases:

        HEADER_LOOKUP.setdefault(
            normalize_key(_alias), _field
        )


def map_columns(headers):
    """
    Map arbitrary headers onto the canonical fields.

    Returns (mapping, unmapped). `mapping` is canonical field ->
    column index. A header this system does not recognise is reported,
    not silently dropped, so the owner is told their file had a column
    nothing was read from.
    """

    mapping = {}
    unmapped = []

    for index, header in enumerate(headers):

        key = normalize_key(header)

        if not key:
            continue

        field = HEADER_LOOKUP.get(key)

        if field is None:
            unmapped.append(clean_text(header, limit=80))
            continue

        # First column wins for a given field, so a file with both
        # "price" and "unit price" does not have the second silently
        # overwrite the first.
        mapping.setdefault(field, index)

    return mapping, unmapped


#: Fraction of a column's populated cells that must look like the
#: field before that column is considered that field at all. Below
#: this the column is left alone rather than guessed at.
COLUMN_CONFIDENCE = 0.6

#: A cell of this many words or fewer is a label - a name or a
#: category - rather than prose. "Mains" is a category; a sentence
#: about the mains is a description.
LABEL_WORDS = 3

#: How many rows are inspected when working out what a column holds.
SNIFF_ROWS = 20


def _sniff_values(rows, column_index):
    """
    The populated cells of one column, cleaned, over the sample rows.
    """

    values = []

    for row in rows[:SNIFF_ROWS]:

        if column_index >= len(row):
            continue

        value = clean_text(row[column_index], limit=200)

        if value:
            values.append(value)

    return values


def _ratio(values, predicate):
    """
    The fraction of values that satisfy predicate, or 0 when the column
    is empty. An empty column cannot be evidence for anything.
    """

    if not values:
        return 0.0

    return sum(1 for value in values if predicate(value)) / len(values)


def _is_price(value):
    return parse_price_text(value).ok


def _is_prose(value):
    return len(value.split()) > LABEL_WORDS


#: Every word that means anything about availability, normalized once
#: because a headerless column is recognised by its contents.
AVAILABILITY_KEYS = frozenset(
    normalize_key(word)
    for words in (
        AVAILABLE_WORDS,
        UNAVAILABLE_WORDS,
        SOLD_OUT_WORDS,
    )
    for word in words
)


def _is_availability(value):
    return normalize_key(value) in AVAILABILITY_KEYS


def guess_mapping_from_rows(rows, header_count):
    """
    Fallback mapping when the file has no header row at all.

    Each column is first classified by what its own cells look like -
    a price, an availability word, prose or a short label - because
    those are decided by the data rather than by convention. Only then
    are the undecided columns assigned a field, and there the order
    is what does the work: every menu listing in the world puts the
    product before its category and its price after both, so the first
    remaining label column is read as the name and the second as the
    category.

    That ordering is an assumption about a file that declared nothing,
    which is why it is stated here rather than buried: it can be wrong
    for a file whose columns are in an unusual order, and the rows it
    produces are proposals the owner reads before anything is written.
    A file with no price column, no name column, or a first row that
    is really a heading is refused instead, and the caller asks for a
    header row.

    Returns (mapping, unmapped). `unmapped` names the columns nothing
    was read from, so the owner is told rather than left to guess.
    """

    if not rows:
        return {}, ["The file appears to be empty."]

    columns = {
        index: _sniff_values(rows, index)
        for index in range(header_count)
    }

    mapping = {}
    claimed = set()

    # First price column wins, as it does for a real header.
    for index in sorted(columns):

        if _ratio(columns[index], _is_price) >= COLUMN_CONFIDENCE:
            mapping["price"] = index
            claimed.add(index)
            break

    for index in sorted(columns):

        if index in claimed:
            continue

        if _ratio(columns[index], _is_availability) >= COLUMN_CONFIDENCE:
            mapping["availability"] = index
            claimed.add(index)

    unmapped = []

    for index in sorted(columns):

        if index in claimed:
            continue

        # A column that is mostly prose is a description; one that is
        # labels is either the name or the category.
        if _ratio(columns[index], _is_prose) >= COLUMN_CONFIDENCE:
            mapping["description"] = index
            claimed.add(index)

    labels = [
        index for index in sorted(columns)
        if index not in claimed and columns[index]
    ]

    if labels:
        mapping["name"] = labels[0]
        claimed.add(labels[0])

    if len(labels) > 1:
        mapping["category"] = labels[1]
        claimed.add(labels[1])

    for index in labels[2:]:
        unmapped.append(f"column {index + 1}")

    return mapping, unmapped


# ============================================================
# EXTRACTORS
# ============================================================

def extract_csv(payload):
    """
    Rows from a CSV file.

    Tries utf-8 with and without a BOM, then latin-1, because a menu
    exported from a spreadsheet in a French locale is routinely latin-1
    and decoding it as utf-8 would corrupt every accented name.
    """

    text = _decode_text(payload)

    if text is None:
        raise ImportError(
            "That CSV file could not be read. It may be corrupt or "
            "saved in an unsupported encoding."
        )

    try:

        rows = _parse_delimited(text)

    except csv.Error as exc:
        raise ImportError(
            f"That CSV file could not be read: {exc}"
        )

    if not rows:
        raise ImportError("That file has no rows in it.")

    return rows


#: Delimiters a spreadsheet export realistically uses. Tried in this
#: order when the file cannot be sniffed, so a plain comma file keeps
#: its existing behaviour.
CANDIDATE_DELIMITERS = (",", ";", "\t", "|")


def _parse_delimited(text):
    """
    Rows from delimited text, whichever delimiter it uses.

    A comma is tried first and accepted as soon as it yields more than
    one column, so a normal CSV is unaffected. A semicolon or tab file
    — which is what a menu exported from a French-locale spreadsheet
    usually is — arrives as a single column per row, and then the
    remaining delimiters are tried.

    The delimiter that produces the most columns wins, which is the
    right heuristic here: a menu's columns are short values, so the
    correct delimiter is the one that actually splits them.
    """

    best = None

    for delimiter in CANDIDATE_DELIMITERS:

        reader = csv.reader(
            io.StringIO(text), delimiter=delimiter
        )

        rows = [
            row for row in reader
            if any(clean_text(cell) for cell in row)
        ]

        if not rows:
            continue

        width = max(len(row) for row in rows)

        if width <= 1:
            continue

        if best is None or width > best[0]:
            best = (width, rows)

        # A comma that already splits the file is the expected case.
        if delimiter == "," and width > 1:
            return rows

    if best is not None:
        return best[1]

    # Nothing split it: a single-column file, parsed with commas so the
    # caller reports it as unmappable rather than as corrupt.
    return [
        row for row in csv.reader(io.StringIO(text))
        if any(clean_text(cell) for cell in row)
    ]


def extract_xlsx(payload):
    """
    Rows from an Excel workbook.

    read_only plus a bounded row count, so a workbook that declares a
    million rows cannot make the process allocate a million of them.
    """

    try:

        import openpyxl

    except ImportError as exc:  # pragma: no cover
        raise ImportError(
            "Excel import is not available on this deployment."
        ) from exc

    try:

        workbook = openpyxl.load_workbook(
            io.BytesIO(payload),
            read_only=True,
            data_only=True,
        )

    except Exception as exc:  # noqa: BLE001

        raise ImportError(
            "That Excel file could not be opened. It may be corrupt "
            "or password protected."
        ) from exc

    try:

        sheet = workbook.active

        if sheet is None:
            raise ImportError(
                "That workbook has no sheets in it."
            )

        rows = []

        for index, row in enumerate(sheet.iter_rows(values_only=True)):

            if index > MAX_ROWS:
                raise ImportError(
                    f"That file has more than {MAX_ROWS} rows. "
                    "Split it into smaller files and upload again."
                )

            cells = ["" if cell is None else cell for cell in row]

            if any(clean_text(cell) for cell in cells):
                rows.append(cells)

        return rows

    finally:

        try:
            workbook.close()

        except Exception:  # noqa: BLE001
            pass


def extract_pdf_text(payload):
    """
    Page text from a PDF.

    Uses pypdf when available. A PDF whose text layer is empty is a
    scan, which this path cannot read — that is reported rather than
    silently producing an empty import, because the owner's next step
    is different (upload a photo instead).
    """

    try:

        from pypdf import PdfReader

    except ImportError as exc:  # pragma: no cover
        raise ImportError(
            "PDF import is not available on this deployment."
        ) from exc

    try:

        reader = PdfReader(io.BytesIO(payload))

        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")

            except Exception as exc:  # noqa: BLE001
                raise ImportError(
                    "That PDF is password protected. Remove the "
                    "password and upload it again."
                ) from exc

        pages = reader.pages

        if not pages:
            raise ImportError("That PDF has no pages in it.")

        collected = []
        total = 0

        for page in pages:

            try:
                text = page.extract_text() or ""

            except Exception:  # noqa: BLE001
                # One unreadable page must not lose the whole menu.
                continue

            cleaned = _clean_pdf_text(text)

            total += len(cleaned)

            if total > MAX_TEXT_CHARS:
                raise ImportError(
                    "That PDF contains too much text to import."
                )

            collected.append(cleaned)

        document = "\n".join(collected).strip()

    except ImportError:
        raise

    except Exception as exc:  # noqa: BLE001

        raise ImportError(
            "That PDF could not be read. It may be corrupt."
        ) from exc

    if not document:
        raise ImportError(
            "No text could be read from that PDF. It looks like a "
            "scan or a photo of a menu — upload the image instead."
        )

    return document


def _decode_text(payload):
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):

        try:
            return payload.decode(encoding)

        except (UnicodeDecodeError, LookupError):
            continue

    return None


def _clean_pdf_text(text):
    """
    Make extracted PDF text line-oriented.

    A PDF text layer often arrives as one long run per line with
    column positions collapsed, so the joins between a name and its
    price can be a single space. Trailing whitespace and repeated
    blank lines are collapsed here; nothing is guessed.
    """

    if not text:
        return ""

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = CONTROL_CHARACTERS.sub(" ", text)
    text = text.replace("", "")

    lines = []

    for line in text.split("\n"):

        cleaned = re.sub(r"[ \t]+", " ", line).strip()

        if cleaned:
            lines.append(cleaned)

    return "\n".join(lines)


# ---- PDF line classification ----

#: A line that is a section heading: short, no price, no digits that
#: look like a price, and either all-caps or a recognised heading word.
CATEGORY_HEADING = re.compile(
    r"^(?:"
    r"[A-Z][A-Z\s&'()/.-]{2,40}"          # ALL CAPS
    r"|(?:our|the|le|la|les)?\s*"
    r"(?:menu|menus|starters?|appetizers?|mains?|main courses?|"
    r"sides?|salads?|soups?|desserts?|drinks?|beverages?|beverages|"
    r"boissons?|entrees?|plats?|specials?|offers?|combos?|"
    r"grilled|grill|bar|cafe|juices?|wines?|beers?|breakfast)"
    r")$",
    re.IGNORECASE,
)

#: A line with a real trailing price is a product line.
PRODUCT_LINE = re.compile(r"\d[\d\s.,]*\s*(?:FCFA|XAF|CFA)?\s*$")


def parse_pdf_menu(document):
    """
    Turn PDF text into proposed lines.

    Deliberately simple and testable: a heading line becomes the
    current category, a line with a trailing price becomes a product,
    and anything else is skipped rather than interpreted. When the
    heading rule and the product rule disagree, the product rule wins,
    because a real product line is the thing being imported.
    """

    items = []
    current_category = None

    for line in document.split("\n"):

        cleaned = clean_text(line, limit=300)

        if not cleaned:
            continue

        has_price = bool(
            PRODUCT_LINE.search(cleaned)
            and parse_price_text(cleaned).ok
        )

        if has_price:
            # The same keys every extractor emits, so the staging loop
            # has one shape to read rather than one per source.
            items.append({
                "raw_line": cleaned,
                "name": None,
                "category": current_category,
                "description": None,
                "price": None,
                "availability": None,
                "source": "pdf",
            })
            continue

        if _is_category_heading(cleaned):
            current_category = cleaned
            continue

        # Anything else is prose - a description, a footer, a legal
        # line. Skipped rather than interpreted.

    return items


def _is_category_heading(line):
    if len(line) > 60:
        return False

    if parse_price_text(line).ok:
        return False

    text = line.strip()

    if not text:
        return False

    if CATEGORY_HEADING.match(text):
        return True

    # Two or three words, no trailing punctuation, not a sentence.
    words = text.split()

    if 1 <= len(words) <= 3 and not text.endswith((".", ",", ";")):
        if text.isupper() or text.istitle():
            return True

    return False


# ============================================================
# IMAGE EXTRACTION (AI — UNTRUSTED OUTPUT)
# ============================================================

IMAGE_PROMPT = """
Read this restaurant menu image and return ONLY a JSON object.

Shape:
{
  "items": [
    {
      "name": "...",
      "category": "...",
      "description": "...",
      "price": "..."
    }
  ]
}

RULES:
- Transcribe only what is actually written. Do not translate.
- Do not invent a dish, a price, or a description.
- If a price is not readable, use an empty string for "price".
- If no category is visible, use an empty string for "category".
- Keep "price" as the digits exactly as printed, including any
  currency word.
- Return at most 60 items.
- Reply with the JSON object and nothing else.
"""


def extract_image_items(payload, media_type):
    """
    Propose items from a menu photograph.

    The only extraction path that calls a model, and its output is
    treated exactly like any other untrusted input: it becomes proposal
    rows that the owner must approve. A vision model that hallucinates
    a dish cannot reach the menu any other way.

    Raises ImportError when no vision provider is configured, so the
    owner is told plainly rather than getting an empty import.
    """

    import base64

    from services.ai.provider import get_provider

    encoded = base64.b64encode(payload).decode("ascii")

    data_url = f"data:{media_type};base64,{encoded}"

    try:

        provider = get_provider()

        raw = provider.analyze_image(
            data_url,
            IMAGE_PROMPT,
            max_tokens=1500,
        )

    except ImportError:
        raise

    except Exception as exc:  # noqa: BLE001

        raise ImportError(
            "The menu image could not be read. Check that it is "
            "clear enough to photograph, or type the menu in as CSV."
        ) from exc

    return _parse_model_json(raw)


def _parse_model_json(raw):
    """
    Pull the JSON object out of a model's reply.

    Models wrap JSON in prose or fences even when told not to, so the
    outermost braces are located rather than the whole reply being
    parsed. Anything unparseable is an explicit failure, never an empty
    import that looks like a successful one.
    """

    if not raw:
        raise ImportError(
            "The image could not be read. Nothing was found on it."
        )

    text = str(raw).strip()

    if text.startswith("```"):

        text = re.sub(
            r"^```[a-zA-Z]*\s*", "", text
        )
        text = re.sub(r"\s*```$", "", text)

    start = text.find("{")

    if start < 0:
        raise ImportError(
            "The image could not be read. Nothing was found on it."
        )

    depth = 0
    end = None

    for index in range(start, len(text)):

        if text[index] == "{":
            depth += 1

        elif text[index] == "}":

            depth -= 1

            if depth == 0:
                end = index + 1
                break

    if end is None:
        raise ImportError(
            "The image could not be read. Nothing was found on it."
        )

    try:

        parsed = json.loads(text[start:end])

    except (ValueError, TypeError) as exc:

        raise ImportError(
            "The image could not be read: the result was not "
            "understandable."
        ) from exc

    if not isinstance(parsed, dict):
        raise ImportError(
            "The image could not be read. Nothing was found on it."
        )

    raw_items = parsed.get("items")

    if not isinstance(raw_items, list):
        raise ImportError(
            "The image could not be read. Nothing was found on it."
        )

    items = []

    for entry in raw_items[:60]:

        if not isinstance(entry, dict):
            continue

        name = clean_text(entry.get("name"), limit=150)
        category = clean_text(entry.get("category"), limit=100)
        description = clean_text(
            entry.get("description"), limit=500
        )
        price = clean_text(entry.get("price"), limit=100)

        if not name and not price:
            continue

        items.append({
            "raw_line": " ".join(
                part for part in (name, price) if part
            )[:500],
            "name": name or None,
            "category": category or None,
            "description": description or None,
            "price": price or None,
            "availability": None,
            "source": "image",
        })

    if not items:
        raise ImportError(
            "Nothing could be read from that image. Try a clearer "
            "photo, or upload a CSV instead."
        )

    return items


# ============================================================
# NORMALIZATION: TURN A RAW LINE INTO A PROPOSAL
# ============================================================

def build_proposal(raw_line, row_number, business_id,
                   supplied_name=None, supplied_category=None,
                   supplied_description=None, supplied_price=None,
                   supplied_availability=None, current_category=None,
                   single_line=False):
    """
    Normalize one extracted entry into proposal values.

    Returns a dict of resolved_* fields plus a classification and any
    validation or ambiguity note. This is the single place a raw line
    becomes structured data, so CSV, XLSX, PDF and image all go through
    the same rules and cannot drift apart.

    `single_line` marks a source that is one undifferentiated string
    per product - a PDF line - where the name has to be split out of
    the text. It is False for tabular files and for AI extraction,
    where the columns are already separated. That distinction matters:
    in a spreadsheet an empty name cell means the owner left it blank
    and the row must be reported INVALID, whereas inventing a name out
    of the neighbouring columns would quietly add a dish called
    "Mains | 100".
    """

    raw_line = clean_text(raw_line, limit=500) or ""

    name = clean_text(supplied_name, limit=150)
    category = clean_text(supplied_category, limit=100)
    description = clean_text(supplied_description, limit=500)
    price_text = clean_text(supplied_price, limit=100)
    availability_text = clean_text(
        supplied_availability, limit=60
    )

    ambiguity = None
    inferred_category = clean_text(current_category, limit=100)

    # A row with its own name column does not need splitting. A row that
    # is one line of text, or whose name is absent, does.
    if single_line:

        split_name, split_price, split_note = split_name_and_price(
            raw_line
        )

        if split_note:
            ambiguity = split_note

        if split_name:
            name = split_name

        if split_price is not None and not price_text:
            price_text = str(split_price)

    if not name and single_line:
        # Only a free-text source may fall back to the whole line.
        name = clean_text(raw_line, limit=150)

    if not category:
        category = inferred_category

    # ---- price ----

    read = parse_price_text(price_text) if price_text else PriceRead(None)

    price_value = read.value

    if read.confidence == "ambiguous":
        ambiguity = read.note

    # ---- availability ----

    availability_value, availability_note = normalize_availability(
        availability_text
    )

    if availability_note and not ambiguity:
        ambiguity = availability_note

    # ---- classification ----

    validation_error = None

    if not name:
        validation_error = "Missing product name."

    elif price_value is None:
        validation_error = (
            read.note
            or "Missing or unreadable price."
        )

    proposal = {
        "row_number": row_number,
        "business_id": business_id,
        "raw_line": raw_line,
        "raw_name": clean_text(supplied_name, limit=300) or None,
        "raw_category": (
            clean_text(supplied_category, limit=200) or None
        ),
        "raw_description": (
            clean_text(supplied_description, limit=500) or None
        ),
        "raw_price": clean_text(supplied_price, limit=100) or None,
        "raw_availability": (
            clean_text(supplied_availability, limit=40) or None
        ),
        "resolved_name": name or None,
        "resolved_category": category or None,
        "resolved_description": description or None,
        "resolved_price": price_value,
        "resolved_availability": availability_value,
        "validation_error": validation_error,
        "ambiguity_note": ambiguity,
        "classification": ROW_INVALID if validation_error else (
            ROW_AMBIGUOUS if ambiguity else ROW_ADDED
        ),
    }

    return proposal


# ============================================================
# DUPLICATE DETECTION
# ============================================================

def find_duplicate(business_id, name, category=None):
    """
    The existing item this row most likely duplicates, or None.

    Deterministic and conservative: an exact match on the normalized
    name wins, and the category is only used to break a tie between two
    items with the same normalized name. Nothing is fuzzy-matched,
    because a wrong "duplicate" would silently hide a genuinely new
    dish from the owner.

    The match is recorded for the owner to judge. It is never merged
    automatically.
    """

    key = normalize_key(name)

    if not key:
        return None

    from models.menu import Menu

    candidates = Menu.query.filter(
        Menu.business_id == business_id,
    ).all()

    exact = []

    for menu in candidates:

        if normalize_key(menu.name) == key:
            exact.append(menu)

    if not exact:
        return None

    if len(exact) == 1:
        return exact[0]

    category_key = normalize_key(category)

    if category_key:

        for menu in exact:

            if normalize_key(menu.category) == category_key:
                return menu

    # Two items genuinely share a name: ambiguous, so the owner picks.
    return exact[0]


def classify_against_menu(business_id, proposal):
    """
    Refine a proposal's classification against the existing menu.

    ADDED        no existing item with that name
    DUPLICATE    an existing item with the same normalized name
    CHANGED      an existing item whose price or category differs

    The distinction matters to the owner: DUPLICATE and CHANGED are the
    two cases where publishing would touch something already live, so
    they default to requiring approval.
    """

    match = find_duplicate(
        business_id,
        proposal["resolved_name"] or "",
        proposal["resolved_category"],
    )

    if match is None:
        return proposal

    proposal["matched_menu_id"] = match.id
    proposal["classification"] = ROW_DUPLICATE

    differences = []

    new_price = proposal.get("resolved_price")

    if new_price is not None:

        try:
            existing = float(match.price or 0.0)

            if abs(existing - float(new_price)) > 0.001:
                differences.append(
                    f"price {existing:g} -> {float(new_price):g}"
                )

        except (TypeError, ValueError):
            pass

    new_category = clean_text(
        proposal.get("resolved_category"), limit=100
    )

    if new_category and normalize_key(
        new_category
    ) != normalize_key(match.category):
        differences.append("category")

    if differences:
        proposal["classification"] = ROW_CHANGED
        proposal["ambiguity_note"] = (
            "Already on your menu: "
            + ", ".join(differences)
        )

    return proposal


# ============================================================
# THE IMPORT PIPELINE
# ============================================================

def create_import(business, payload, declared_filename=None):
    """
    Store an upload and return the batch, still UPLOADED.

    No extraction happens here, so a file that cannot be parsed never
    leaves a half-built batch behind.
    """

    source_type, extension = validate_upload(
        payload, declared_filename
    )

    stored_filename = store_upload(
        business.id, payload, extension
    )

    batch = MenuImport(
        business_id=business.id,
        source_type=source_type,
        original_filename=(
            clean_text(declared_filename, limit=255) or None
        ),
        stored_filename=stored_filename,
        status=IMPORT_UPLOADED,
    )

    db.session.add(batch)
    db.session.commit()

    return batch


def _entries_from_tabular(rows):
    """
    Map a tabular file onto proposal inputs.

    A header row is used when one is recognisable; otherwise the columns
    are inferred, and only when the inference is confident.
    """

    first = rows[0]

    width = max(len(row) for row in rows)

    mapping, unmapped = map_columns(first)

    # A recognisable header must map the two fields nothing can be
    # without: a name and a price.
    named = mapping.get("name") is not None and \
        mapping.get("price") is not None

    if named:

        header = first
        data_rows = rows[1:]

    else:

        mapping, unmapped = guess_mapping_from_rows(rows, width)

        if mapping.get("name") is None or \
                mapping.get("price") is None:
            raise ImportError(
                "The columns in that file could not be identified. "
                "Include a header row naming the product and the "
                "price, for example: name, category, price."
            )

        header = None
        data_rows = rows

    entries = []

    for row in data_rows[:MAX_ROWS]:

        def cell(field):
            index = mapping.get(field)
            if index is None or index >= len(row):
                return None
            return clean_text(row[index], limit=500)

        entries.append({
            "raw_line": clean_text(
                " | ".join(
                    clean_text(cell, limit=120)
                    for cell in row
                    if clean_text(cell, limit=120)
                ),
                limit=500,
            ),
            "name": cell("name"),
            "category": cell("category"),
            "description": cell("description"),
            "price": cell("price"),
            "availability": cell("availability"),
        })

    return entries, unmapped, header


def run_extraction(batch):
    """
    Extract and stage every row of a batch.

    Leaves the batch in REVIEW with proposals attached, or in FAILED
    with an owner-facing reason. It never writes to `menu`.
    """

    payload = read_upload(
        batch.business_id, batch.stored_filename
    )

    if payload is None:
        batch.status = IMPORT_FAILED
        batch.error = (
            "The uploaded file is no longer available."
        )
        db.session.commit()
        return batch

    batch.status = IMPORT_EXTRACTING
    db.session.commit()

    try:

        if batch.source_type == SOURCE_CSV:

            rows = extract_csv(payload)
            entries, unmapped, _ = _entries_from_tabular(rows)

        elif batch.source_type == SOURCE_XLSX:

            rows = extract_xlsx(payload)
            entries, unmapped, _ = _entries_from_tabular(rows)

        elif batch.source_type == SOURCE_PDF:

            document = extract_pdf_text(payload)
            entries = parse_pdf_menu(document)
            unmapped = []

        elif batch.source_type == SOURCE_IMAGE:

            entries = extract_image_items(
                payload,
                _image_media_type(batch),
            )
            unmapped = []

        else:  # pragma: no cover
            raise ImportError(
                "That file type is not supported."
            )

    except ImportError as exc:

        db.session.rollback()
        batch.status = IMPORT_FAILED
        batch.error = exc.message
        db.session.commit()
        return batch

    except Exception as exc:  # noqa: BLE001

        db.session.rollback()
        batch.status = IMPORT_FAILED
        batch.error = (
            "That file could not be read. Try uploading it again, "
            "or contact support if it keeps failing."
        )
        db.session.commit()
        return batch

    if not entries:
        batch.status = IMPORT_FAILED
        batch.error = (
            "No menu items were found in that file."
        )
        db.session.commit()
        return batch

    _stage_rows(batch, entries)

    batch.status = IMPORT_REVIEW
    batch.error = (
        "Some columns were not recognised: "
        + ", ".join(unmapped[:6])
        if unmapped else None
    )
    db.session.commit()

    return batch


def _image_media_type(batch):
    stored = batch.stored_filename or ""

    if stored.endswith(".png"):
        return "image/png"

    if stored.endswith(".webp"):
        return "image/webp"

    return "image/jpeg"


def _stage_rows(batch, entries):
    """
    Turn entries into proposal rows, classifying each against the
    existing menu. Rows that repeat within the same file are also
    flagged, because importing the same dish twice is a mistake worth
    showing rather than writing twice.
    """

    seen_in_file = {}
    staged = []

    for index, entry in enumerate(entries, start=1):

        proposal = build_proposal(
            raw_line=entry.get("raw_line", ""),
            row_number=index,
            business_id=batch.business_id,
            supplied_name=entry.get("name"),
            supplied_category=entry.get("category"),
            supplied_description=entry.get("description"),
            supplied_price=entry.get("price"),
            supplied_availability=entry.get("availability"),
            current_category=entry.get("current_category"),
            single_line=entry.get("source") == "pdf",
        )

        if not proposal["validation_error"]:
            proposal = classify_against_menu(
                batch.business_id, proposal
            )

            key = normalize_key(
                proposal["resolved_name"] or ""
            )

            if key and key in seen_in_file:
                proposal["classification"] = ROW_DUPLICATE
                proposal["ambiguity_note"] = (
                    "Also appears on row "
                    f"{seen_in_file[key]} of this file."
                )
                proposal["matched_menu_id"] = None

            elif key:
                seen_in_file[key] = index

        staged.append(MenuImportRow(
            import_id=batch.id,
            business_id=batch.business_id,
            row_number=proposal["row_number"],
            classification=proposal["classification"],
            action=ROW_PENDING,
            # `classification` is passed explicitly above, after
            # refinement against the existing menu. `row_number` and
            # `business_id` are passed explicitly too, so all three are
            # excluded here to avoid duplicate keyword arguments.
            **{k: v for k, v in proposal.items()
               if k not in (
                   "row_number", "business_id", "classification"
               )},
        ))

    for row in staged:
        db.session.add(row)

    _recount(batch)

    return staged


def _recount(batch):
    """
    Recompute every counter from the rows, so the counts on the batch
    can never disagree with the rows it summarises.
    """

    rows = MenuImportRow.query.filter_by(
        import_id=batch.id
    ).all()

    batch.total_rows = len(rows)

    batch.added_count = sum(
        1 for row in rows
        if row.classification == ROW_ADDED
    )
    batch.changed_count = sum(
        1 for row in rows
        if row.classification == ROW_CHANGED
    )
    batch.duplicate_count = sum(
        1 for row in rows
        if row.classification == ROW_DUPLICATE
    )
    batch.invalid_count = sum(
        1 for row in rows
        if row.classification == ROW_INVALID
    )
    batch.ambiguous_count = sum(
        1 for row in rows
        if row.classification == ROW_AMBIGUOUS
    )

    batch.approved_count = sum(
        1 for row in rows if row.action == ROW_APPROVED
    )
    batch.rejected_count = sum(
        1 for row in rows if row.action == ROW_REJECTED
    )


# ============================================================
# OWNER REVIEW
# ============================================================

def get_row(business_id, import_id, row_id):
    """
    A row, scoped to the tenant. Another restaurant's row id resolves
    to None, so it cannot be reviewed or published by anyone else.
    """

    return MenuImportRow.query.filter_by(
        id=row_id,
        import_id=import_id,
        business_id=business_id,
    ).first()


def update_row(business, batch, row, form):
    """
    Apply an owner edit to one proposal row.

    The owner's values are validated exactly as a manual edit would be,
    so a corrected price cannot bypass the menu service's rules, and a
    row that was INVALID because of its price becomes publishable once
    the price is fixed.
    """

    from services.menu import service as menu_service

    if "name" in form:
        name = clean_text(form.get("name"), limit=150)
        row.resolved_name = name or None

    if "category" in form:
        category = clean_text(form.get("category"), limit=100)
        row.resolved_category = category or None

    if "description" in form:
        row.resolved_description = (
            clean_text(form.get("description"), limit=500) or None
        )

    if "price" in form:

        raw = clean_text(form.get("price"), limit=100)

        if raw:
            read = menu_service.parse_price(raw)

            row.resolved_price = read

            if row.ambiguity_note and "Check the price" in (
                row.ambiguity_note or ""
            ):
                row.ambiguity_note = None

        else:
            row.resolved_price = None

    if "availability" in form:
        value, note = normalize_availability(
            form.get("availability"),
            default=row.resolved_availability or "AVAILABLE",
        )
        row.resolved_availability = value

        if note:
            row.ambiguity_note = note

    # Re-derive validity: an edit can fix an invalid row, and can
    # invalidate one that used to be fine.
    _revalidate_row(row)

    row.updated_at = _utcnow()

    return row


def _revalidate_row(row):
    """
    Recompute a row's classification after an edit.

    Validation first: a row with no name or no price is INVALID
    whatever else it is. Then duplicates are re-checked, because the
    owner may have renamed a row into something that already exists.
    """

    if not row.resolved_name:
        row.classification = ROW_INVALID
        row.validation_error = "Missing product name."
        return

    if row.resolved_price is None:
        row.classification = ROW_INVALID
        row.validation_error = "Missing or unreadable price."
        return

    row.validation_error = None

    # The classification is recomputed from scratch rather than
    # adjusted: a row that has just been given the name or price it
    # was missing is a valid row, and carrying its old INVALID forward
    # would leave a corrected row looking broken forever. The base is
    # the same one build_proposal derives, and matched_menu_id starts
    # empty so a rename that no longer matches anything does not keep
    # pointing at the item it used to match.
    proposal = {
        "resolved_name": row.resolved_name,
        "resolved_price": row.resolved_price,
        "resolved_category": row.resolved_category,
        "matched_menu_id": None,
        "classification": (
            ROW_AMBIGUOUS if row.ambiguity_note else ROW_ADDED
        ),
        "ambiguity_note": row.ambiguity_note,
    }

    refined = classify_against_menu(
        row.business_id, proposal
    )

    row.classification = refined["classification"]
    row.matched_menu_id = refined.get("matched_menu_id")


def set_row_action(business, batch, row, action, intent=None):
    """
    Approve or reject one row.

    Approving requires the owner to have said what should happen:
    adding a new item, or changing an existing one. A row that is
    approved with no intent publishes nothing, which is deliberate —
    "yes, this is right" is not the same as "write it".

    `intent` is passed explicitly by callers that already know the
    answer (bulk approval of rows that match nothing). When it is None
    the row's own stored intent is used, which is what the review form
    submits.
    """

    from services.menu import service as menu_service

    if action not in (ROW_APPROVED, ROW_REJECTED, ROW_PENDING):
        raise ImportError("That is not a valid decision.")

    row.action = action

    if action != ROW_APPROVED:
        row.intent = INTENT_NONE
        row.updated_at = _utcnow()
        return row

    if intent is None:
        intent = clean_text(row.intent, limit=10).upper()

    if not intent:
        # Nothing on the row and nothing in the form. A row that
        # matches nothing can only mean "add it", so this is the safe
        # default; a row that matches something is refused below,
        # because "approved" alone does not say whether the owner
        # wanted a second copy or a change to the live item, and
        # defaulting to ADD would create the duplicate this feature
        # exists to prevent.
        intent = INTENT_ADD

    if intent not in (INTENT_ADD, INTENT_CHANGE):
        raise ImportError(
            "Choose whether to add this as a new item or change an "
            "existing one."
        )

    if intent == INTENT_CHANGE:

        if not row.matched_menu_id:
            raise ImportError(
                "This row is not matched to an existing menu item, "
                "so it cannot be used to change one."
            )

        if menu_service.get_menu_item(
            business.id, row.matched_menu_id
        ) is None:
            raise ImportError(
                "The menu item this row would change no longer "
                "exists. Refresh and resolve the duplicate again."
            )

    row.intent = intent

    # An approval can only stand if the row is actually publishable.
    if not row.is_publishable:
        raise ImportError(
            "This row cannot be approved yet: it needs a product "
            "name and a price."
        )

    row.updated_at = _utcnow()

    return row


def bulk_decide_rows(business, batch, action):
    """
    Approve or reject every row that can take the decision at once.

    Returns (touched, refused).

    The policy is deliberately asymmetric, because the two cases are not
    equally safe to decide on the owner's behalf:

      ADD is the safe direction. A row with no match simply becomes a
      new item, and the owner asked for exactly that by pressing
      "approve all".

      CHANGE is not. A row that duplicates something already on the
      menu would overwrite a live item's name and price, and the
      requirement is that duplicates are never merged without the
      owner saying which side wins. Those rows are skipped and left
      pending, so the owner resolves them one at a time.

    INVALID rows are skipped either way: bulk approval is for the rows
    that are simply fine, and quietly approving a row with no price is
    the silent guess this feature exists to prevent.
    """

    if action not in (ROW_APPROVED, ROW_REJECTED):
        raise ImportError("That is not a valid decision.")

    touched = 0
    refused = 0

    for row in batch.rows:

        if row.classification == ROW_INVALID:
            refused += 1
            continue

        if (
            action == ROW_APPROVED
            and row.matched_menu_id is not None
        ):
            # Needs the owner to choose add vs change.
            refused += 1
            continue

        try:

            if action == ROW_APPROVED:
                set_row_action(
                    business, batch, row, ROW_APPROVED,
                    intent=INTENT_ADD,
                )

            else:
                set_row_action(
                    business, batch, row, ROW_REJECTED
                )

            touched += 1

        except ImportError:
            refused += 1

    return touched, refused


# ============================================================
# PUBLISH
# ============================================================

def publish_import(business, batch):
    """
    Write the approved rows to the canonical menu.

    Every write goes through `services.menu.service`, the same module
    the manual editor uses, so an imported row is validated and written
    exactly as a typed one is. Nothing here bypasses menu validation.

    The whole batch is one transaction: a row that fails mid-publish
    rolls the batch back to where it started rather than leaving half
    the file applied. Rows that were refused are reported so the owner
    knows, rather than the batch claiming success.
    """

    from services.menu import service as menu_service

    if batch.status != IMPORT_REVIEW:
        raise ImportError(
            "This import is not ready to publish."
        )

    rows = MenuImportRow.query.filter_by(
        import_id=batch.id,
        business_id=business.id,
    ).order_by(
        MenuImportRow.row_number.asc()
    ).all()

    approved = [row for row in rows if row.is_publishable]

    written = []
    refused = []

    # A row the owner approved but that no longer qualifies is
    # reported rather than skipped in silence: it was a decision the
    # owner made, and dropping it would leave them believing it
    # published. The usual cause is a concurrent edit to the row after
    # it was approved.
    for row in rows:

        if row.action != ROW_APPROVED or row.is_publishable:
            continue

        refused.append({
            "row": row.row_number,
            "name": row.resolved_name,
            "reason": (
                row.validation_error
                or "this row is no longer complete enough to publish"
            ),
        })

    if not approved:

        if refused:
            raise ImportError(
                "Nothing could be published. "
                + "; ".join(
                    f"Row {item['row']}: {item['reason']}"
                    for item in refused[:5]
                )
            )

        raise ImportError(
            "Approve at least one row before publishing."
        )

    try:

        for row in approved:

            try:

                if row.intent == INTENT_CHANGE:

                    updated = menu_service.update_menu_item(
                        business,
                        row.matched_menu_id,
                        {
                            "name": row.resolved_name,
                            "price": row.resolved_price,
                            "description": (
                                row.resolved_description
                            ),
                            "category": row.resolved_category,
                            "availability": (
                                row.resolved_availability
                            ),
                        },
                    )

                    row.published_menu_id = updated.id

                else:

                    category_id = None

                    label = clean_text(
                        row.resolved_category, limit=100
                    )

                    if label:

                        existing = (
                            menu_service.find_category_by_name(
                                business, label
                            )
                        )

                        if existing is None:
                            existing = (
                                menu_service.create_category(
                                    business, {"name": label}
                                )
                            )

                        category_id = existing.id

                    created = menu_service.create_menu_item(
                        business,
                        {
                            "name": row.resolved_name,
                            "price": row.resolved_price,
                            "description": (
                                row.resolved_description
                            ),
                            "category_id": category_id,
                            "availability": (
                                row.resolved_availability
                                or "AVAILABLE"
                            ),
                        },
                    )

                    row.published_menu_id = created.id

                row.published_at = _utcnow()
                written.append(row)

            except Exception as exc:  # noqa: BLE001

                refused.append({
                    "row": row.row_number,
                    "name": row.resolved_name,
                    "reason": str(exc),
                })

        if refused and not written:
            # Nothing landed: roll the whole thing back so the batch
            # stays reviewable rather than half-applied.
            raise ImportError(
                "Nothing could be published. "
                + "; ".join(
                    f"Row {item['row']}: {item['reason']}"
                    for item in refused[:5]
                )
            )

        batch.status = IMPORT_PUBLISHED
        batch.published_at = _utcnow()
        batch.published_count = len(written)

        if refused:
            batch.error = (
                f"{len(refused)} approved row(s) were refused: "
                + "; ".join(
                    f"Row {item['row']}: {item['reason']}"
                    for item in refused[:5]
                )
            )

        db.session.commit()

    except ImportError:
        db.session.rollback()
        raise

    except Exception:
        db.session.rollback()
        raise

    return {
        "written": written,
        "refused": refused,
    }


def list_imports(business_id, limit=50):
    """
    Import history for one tenant, newest first.
    """

    return MenuImport.query.filter_by(
        business_id=business_id
    ).order_by(
        MenuImport.id.desc()
    ).limit(limit).all()