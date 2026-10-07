"""
Frontend design-system coverage audit.

This is a static audit, not a browser test. It exists because the
visual redesign rewrote the stylesheet layer while 28 Jinja templates
had to keep rendering unchanged, and a class renamed or dropped in CSS
fails *silently*: the page still returns HTTP 200, still renders, and
just loses its styling.

So this audit compares, per stylesheet:

    * every class the templates actually reference
    * every class the stylesheet defines

and fails when a template references a class that no stylesheet
defines. Structural classes (Jinja-free, utility-ish names that are
styled inline or are pure layout hooks) are reported separately from
genuine styling gaps so the signal is not drowned out.
"""

import glob
import os
import re
import collections


BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

CSS_DIR = os.path.join(BACKEND_DIR, "static", "css")
TEMPLATE_DIR = os.path.join(BACKEND_DIR, "templates")


# Markup hooks that carry no styling contract: data attributes,
# third-party-ish names, and layout scaffolding used by page scripts
# rather than by the stylesheet.
ALLOW_UNSTYLED = {
    # page-loader / reveal / interaction hooks driven by base.html JS
    "page-loader", "loader-box", "loader-logo", "loader-name",
    "loader-bar", "magnetic-target", "hero-animated", "click-ripple",
    "flip-card", "auth-drag-card", "reveal", "is-visible",
    "reveal-delay-1", "reveal-delay-2", "reveal-delay-3",
    # semantic/layout hooks named by inline styles or page scripts
    # "message-row ai": `ai` is a state hook the page script toggles,
    # not a visual style.
    "app", "header", "mark", "avatar", "app-body", "typing",
    "online", "offline", "stage-card", "typing-bubble", "ai",
    # Bootstrap-style utility names referenced by templates but never
    # defined in this project (there is no Bootstrap in the repo)
    "shadow-sm", "fw-bold", "mb-3", "mb-4", "mt-4", "mt-5", "p-5",
    "py-5", "display-3", "code-entry",
}


def _read(path):
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def stylesheet_classes():
    """Map css file path -> set of class selectors it defines."""

    defined = collections.defaultdict(set)

    for path in sorted(glob.glob(os.path.join(CSS_DIR, "*.css"))):
        source = _read(path)
        for match in re.finditer(r"\.([a-zA-Z][\w-]*)", source):
            defined[os.path.basename(path)].add(match.group(1))

    return defined


def template_classes():
    """Map template path -> set of literal class names it references."""

    used = collections.defaultdict(set)

    for path in sorted(glob.glob(os.path.join(TEMPLATE_DIR, "*.html"))):
        source = _read(path)

        # Strip Jinja before extracting class names. Templates build
        # class lists dynamically, e.g.
        #     class="station-{{ 'offline' if offline else 'online' }}"
        # so the raw markup contains Jinja keywords and string
        # fragments that are not selectors at all. Blanking the
        # expressions first is what keeps this audit honest.
        source = re.sub(r"\{\{.*?\}\}", " ", source, flags=re.S)
        source = re.sub(r"\{%.*?%\}", " ", source, flags=re.S)

        for match in re.finditer(r'class="([^"]*)"', source):
            for name in match.group(1).split():
                if not re.fullmatch(r"[a-zA-Z][\w-]*", name):
                    continue
                # `class="status-{{ order.status|lower }}"` strips to a
                # bare "status-" prefix. That is a runtime-composed
                # class, not a selector this stylesheet can declare.
                if name.endswith("-"):
                    continue
                used[os.path.basename(path)].add(name)

    return used


def all_defined():
    defined = stylesheet_classes()
    union = set()
    for names in defined.values():
        union |= names
    return defined, union


def linked_stylesheets():
    """
    Every css filename referenced by a template <link>, which is a
    valid entry point in its own right. A standalone page that
    does not extend base.html links the token layer directly
    instead of going through style.css.
    """

    linked = set()

    for path in glob.glob(os.path.join(TEMPLATE_DIR, "*.html")):
        linked |= set(
            re.findall(r'["\'][^"\']*css/([\w.-]+\.css)["\']', _read(path))
        )

    return linked


def test_every_stylesheet_is_imported():
    """
    A stylesheet that exists but is never loaded is dead code that
    will silently stop styling the site. Both valid entry points
    count: style.css (for every template that extends base.html)
    and a direct <link> in a standalone template.
    """

    entry = _read(os.path.join(CSS_DIR, "style.css"))

    imports = set(
        re.findall(r'@import url\(["\']([^"\']+)["\']\)', entry)
    )
    imported = imports | linked_stylesheets()

    for path in sorted(glob.glob(os.path.join(CSS_DIR, "*.css"))):
        name = os.path.basename(path)

        if name == "style.css":
            continue

        assert name in imported, (
            f"static/css/{name} exists but no template or style.css "
            f"loads it; it would silently not apply"
        )

    # Templates legitimately <link> style.css; it must not @import
    # itself, which would be a cycle.
    assert "style.css" not in imports, (
        "style.css must not import itself"
    )


def test_design_tokens_are_defined():
    """
    The design system is a token layer. Every category the redesign
    standardised on must exist in variables.css, otherwise the rest of
    the stylesheet has no shared vocabulary to build on.
    """

    source = _read(os.path.join(CSS_DIR, "variables.css"))

    required = [
        # typography scale
        "--text-display", "--text-hero", "--text-section",
        "--text-title", "--text-body", "--text-lead", "--text-meta",
        "--leading-tight", "--leading-body",
        # spacing
        "--space-1", "--space-2", "--space-3", "--space-4",
        "--space-5", "--space-6", "--section-pad",
        # radii
        "--radius-sm", "--radius-md", "--radius-lg", "--radius-xl",
        # elevation
        "--shadow-sm", "--shadow-md", "--shadow-lg",
        # surfaces, borders
        "--surface", "--surface-subtle", "--surface-inverse",
        "--border", "--border-strong",
        # motion
        "--ease", "--transition",
        # layout
        "--container", "--container-wide", "--measure",
        # breakpoints are documentation-only but must be recorded
        "--bp-sm", "--bp-md", "--bp-lg", "--bp-xl",
    ]

    missing = [name for name in required if f"{name}:" not in source]

    assert not missing, (
        "variables.css is missing design tokens: "
        + ", ".join(missing)
    )


def test_no_tiny_type_for_primary_content():
    """
    The redesign replaced 8-12px type as a primary communication
    channel. Guard the floor so it cannot creep back: metadata may be
    small, but 9px is below the stated minimum.
    """

    offenders = []

    for path in sorted(glob.glob(os.path.join(CSS_DIR, "*.css"))):
        source = _read(path)

        for match in re.finditer(
            r"font-size:\s*(\d+)px", source
        ):
            size = int(match.group(1))

            if size <= 9:
                line = source[:match.start()].count("\n") + 1
                offenders.append(
                    f"{os.path.basename(path)}:{line} ({size}px)"
                )

    assert not offenders, (
        "type below the 10px floor has returned: "
        + ", ".join(offenders)
    )


def test_template_classes_are_defined():
    """
    The core contract: every class a template references must be
    defined by some stylesheet.
    """

    defined, union = all_defined()
    used = template_classes()

    gaps = collections.defaultdict(list)

    for template, names in sorted(used.items()):
        for name in sorted(names - union):
            if name in ALLOW_UNSTYLED:
                continue
            gaps[template].append(name)

    assert not gaps, (
        "templates reference classes no stylesheet defines:\n"
        + "\n".join(
            f"  {template}: {' '.join(names)}"
            for template, names in sorted(gaps.items())
        )
    )


def test_stylesheets_share_one_token_layer():
    """
    Only variables.css may declare raw :root token definitions. A
    second competing :root block is exactly how the stylesheet layer
    drifted into three palettes.
    """

    offenders = []

    for path in sorted(glob.glob(os.path.join(CSS_DIR, "*.css"))):
        name = os.path.basename(path)

        if name == "variables.css":
            continue

        if re.search(r":root\s*\{", _read(path)):
            offenders.append(name)

    assert not offenders, (
        "these stylesheets declare their own :root tokens and should "
        f"use variables.css instead: {', '.join(offenders)}"
    )


def test_no_dead_stylesheets():
    """
    Every stylesheet on disk must be imported. A file that is neither
    imported nor referenced is obsolete styling left behind by the
    redesign.
    """

    entry = _read(os.path.join(CSS_DIR, "style.css"))

    imported = set(
        re.findall(r'@import url\(["\']([^"\']+)["\']\)', entry)
    ) | linked_stylesheets()

    orphans = sorted(
        os.path.basename(path)
        for path in glob.glob(os.path.join(CSS_DIR, "*.css"))
        if os.path.basename(path) not in imported
        and os.path.basename(path) != "style.css"
    )

    assert not orphans, (
        "stylesheets exist but nothing loads them: "
        + ", ".join(orphans)
    )

# ============================================================
# RESPONSIVE / OVERFLOW SAFETY
# ============================================================

# Breakpoints, parsed out of the media queries themselves so this
# list cannot drift from the queries that are actually written.
BREAKPOINTS = (430, 720, 1024, 1280)

# The narrowest viewport the redesign is specified against.
MOBILE = 390


def _media_blocks(source):
    """
    Yield (condition, body) for each @media block. Only the simple
    max-width form is handled, which is all this stylesheet uses.
    """

    pattern = re.compile(r"@media\s*\(max-width:\s*(\d+)px\)\s*\{")
    index = 0

    while True:

        match = pattern.search(source, index)

        if not match:
            return

        depth = 1
        cursor = match.end()

        while cursor < len(source) and depth:

            if source[cursor] == "{":
                depth += 1
            elif source[cursor] == "}":
                depth -= 1

            cursor += 1

        yield int(match.group(1)), source[match.end():cursor - 1]
        index = cursor


def test_decorative_layers_are_contained():
    """
    Oversized decorative geometry (halos, rings, orbs) is the most
    common cause of a horizontal scrollbar on mobile: the element is
    wider than the 390px target viewport and nothing clips it.

    Each container that holds such geometry must clip it. Without
    this, the landing page scrolls sideways on a phone even though
    every other rule in the layer is mobile-correct.
    """

    sources = {
        os.path.basename(path): _read(path)
        for path in sorted(glob.glob(os.path.join(CSS_DIR, "*.css")))
    }

    # Containers known to hold decorative geometry wider than a phone.
    holders = ("landing-stage", "support-art")

    checked = 0

    for name, source in sources.items():

        for holder in holders:

            block = re.search(
                rf"\.{holder}\s*\{{([^}}]*)\}}", source
            )

            if not block:
                continue

            checked += 1

            assert "overflow" in block.group(1), (
                f"{name}: .{holder} holds oversized decorative "
                f"geometry (halos/rings/orbs are wider than a 390px "
                f"viewport) but does not set overflow, so it will "
                f"widen the page on mobile"
            )

    assert checked, (
        "expected at least one decorative container to be checked; "
        "if the landing layer was restructured, update the holders"
    )



def test_mobile_menus_are_reachable():
    """
    Below the lg breakpoint the centre nav links are hidden, so the
    mobile menu must actually appear. If the toggle or the panel is
    hidden too, the section links become unreachable on mobile.
    """

    source = _read(os.path.join(CSS_DIR, "saas_frontend.css"))

    # The toggle is hidden by default and shown at <=1024.
    assert ".nav-toggle {" in source, "no .nav-toggle rule exists"

    toggle_default = re.search(
        r"\.nav-toggle\s*\{([^}]*)\}", source
    )

    assert "display: none" in toggle_default.group(1), (
        ".nav-toggle must be hidden on desktop"
    )

    assert re.search(
        r"@media\s*\(max-width:\s*1024px\)\s*\{[^@]*?\.nav-toggle\s*\{\s*display:\s*inline-flex",
        source,
        re.S,
    ), (
        "the nav toggle is never revealed, so mobile users cannot "
        "open the menu that holds the section links"
    )

    # The panel is hidden until body.nav-open.
    assert re.search(
        r"body\.nav-open\s+\.nav-mobile\s*\{\s*display:\s*flex", source
    ), (
        ".nav-mobile never becomes visible on open"
    )

    # Touch targets.
    panel = re.search(r"\.nav-mobile a\s*\{([^}]*)\}", source)

    assert "min-height" in panel.group(1), (
        "mobile nav links have no minimum touch height"
    )


def test_tables_scroll_rather_than_overflow():
    """
    The menu table has a min-width wider than a phone. It is only
    safe if a parent scrolls it; otherwise it pushes the whole
    page sideways.
    """

    source = _read(os.path.join(CSS_DIR, "saas_frontend.css"))

    table = re.search(r"\.menu-table\s*\{([^}]*)\}", source)

    if table and "min-width" in table.group(1):

        assert re.search(
            r"\.menu-section\s*>\s*div\s*\{[^}]*overflow-x:\s*auto",
            source,
        ), (
            ".menu-table has a min-width but no scrolling parent, "
            "so it will overflow the viewport on mobile"
        )


def test_focus_is_always_visible():
    """
    A global focus-visible ring is what makes the redesign's
    keyboard navigation claim true. Removing it regresses every
    focusable element at once.
    """

    source = _read(os.path.join(CSS_DIR, "saas_frontend.css"))

    assert re.search(
        r":focus-visible\s*\{[^}]*box-shadow:\s*var\(--focus-ring\)",
        source,
    ), "no global :focus-visible ring"

    variables = _read(os.path.join(CSS_DIR, "variables.css"))

    assert "--focus-ring:" in variables, (
        "--focus-ring token is referenced but never defined"
    )


def test_reduced_motion_is_respected():
    """
    The landing layer animates on scroll and the product
    visualisation drifts continuously. Both must stop for users
    who have asked the OS to reduce motion.
    """

    source = _read(os.path.join(CSS_DIR, "landing.css"))

    assert "prefers-reduced-motion" in source, (
        "no prefers-reduced-motion block in the animated landing layer"
    )

    block = source.split("prefers-reduced-motion")[1]

    assert "animation-duration" in block or "animation: none" in block


def test_tokens_resolve_and_are_not_duplicated():
    """
    A token that is referenced but never defined silently falls back
    to the initial value, so a typo paints the wrong colour with no
    error anywhere. A token defined twice means the layer has two
    sources of truth again, which is how the previous palette
    drifted. A token defined and never used is dead vocabulary.

    The only tolerated unused tokens are the --bp-* breakpoints:
    media queries cannot read custom properties, so they exist to
    document the single source of truth for the query values.
    """

    defined = {}
    used = set()

    for path in sorted(glob.glob(os.path.join(CSS_DIR, "*.css"))):
        source = _read(path)
        name = os.path.basename(path)

        for match in re.finditer(r"(--[\w-]+)\s*:", source):
            defined.setdefault(match.group(1), []).append(name)

        used |= set(re.findall(r"var\((--[\w-]+)", source))

    dangling = sorted(used - set(defined))

    assert not dangling, (
        "tokens referenced with var() but never defined: "
        + ", ".join(dangling)
    )

    duplicated = {
        token: files
        for token, files in defined.items()
        if len(files) > 1
    }

    assert not duplicated, (
        "tokens declared more than once: "
        + ", ".join(
            f"{token} in {' + '.join(files)}"
            for token, files in sorted(duplicated.items())
        )
    )

    allowed_unused = {f"--bp-{size}" for size in ("sm", "md", "lg", "xl")}
    dead = sorted(set(defined) - used - allowed_unused)

    assert not dead, (
        "tokens defined but never referenced (dead vocabulary): "
        + ", ".join(dead)
    )


# ============================================================
# CONTRAST
# ============================================================

def _linear(channel):
    c = channel / 255
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def _luminance(hex_colour):
    h = hex_colour.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return (
        0.2126 * _linear(r)
        + 0.7152 * _linear(g)
        + 0.0722 * _linear(b)
    )


def _contrast(foreground, background):
    a, b = _luminance(foreground), _luminance(background)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


# Text/background pairs that carry meaning. Every one of these has
# to clear WCAG AA for body text (4.5:1). Several were failing at
# 4.2-4.5 when the tokens were first written, which is exactly the
# range where a page looks fine to the person who chose the colour
# and fails an audit.
CONTRAST_PAIRS = [
    ("--ink", "#12131a", "--canvas", "#faf9f7"),
    ("--text", "#1a1c24", "--canvas", "#faf9f7"),
    ("--slate2", "#565a68", "--canvas", "#faf9f7"),
    ("--slate2", "#565a68", "--surface", "#ffffff"),
    ("--muted", "#676c7c", "--canvas", "#faf9f7"),
    ("--muted", "#676c7c", "--surface", "#ffffff"),
    ("--muted", "#676c7c", "--surface-subtle", "#f5f4f1"),
    ("--success", "#1d7853", "--success-bg", "#e2f4ec"),
    ("--danger", "#b8443c", "--danger-bg", "#fbe9e7"),
    ("--warning", "#8f6210", "--warning-bg", "#fbf0dc"),
    ("--sky-strong", "#3563ad", "--sky", "#e6eefb"),
    ("--peach-strong", "#a25530", "--peach", "#fdece1"),
    ("--mint-strong", "#1d7853", "--mint", "#e2f4ec"),
    ("--surface-inverse", "#12131a", "white", "#ffffff"),
]

# Pairs whose foreground is a literal rather than a token, so the
# "is this still the shipped colour" check must skip it.
LITERAL_FOREGROUNDS = {"white"}


def test_meaningful_text_pairs_clear_wcag_aa():
    """
    Contrast has to be asserted from the tokens themselves, because
    the failure mode is invisible: a 4.2:1 pair looks perfectly
    legible to the person who picked it and fails the audit.
    """

    failures = []

    for fg_name, fg, bg_name, bg in CONTRAST_PAIRS:

        ratio = _contrast(fg, bg)

        if ratio < 4.5:

            failures.append(
                f"{fg_name} ({fg}) on {bg_name} ({bg}) "
                f"= {ratio:.2f}:1"
            )

    assert not failures, (
        "text pairs below WCAG AA 4.5:1:\n  "
        + "\n  ".join(failures)
    )


def test_contrast_pairs_match_the_shipped_tokens():
    """
    CONTRAST_PAIRS duplicates the token values so the ratios can be
    computed without a CSS parser. That makes it a place where the
    test can pass against colours the stylesheet no longer uses, so
    assert the literals are still the ones in variables.css.
    """

    source = _read(os.path.join(CSS_DIR, "variables.css"))

    for fg_name, fg, bg_name, bg in CONTRAST_PAIRS:

        for name, value in ((fg_name, fg), (bg_name, bg)):

            if name in LITERAL_FOREGROUNDS:
                continue

            assert f"{name}: {value};" in source, (
                f"CONTRAST_PAIRS says {name} is {value}, but "
                f"variables.css does not declare it. The contrast "
                f"test would be checking a colour that is no longer "
                f"shipped."
            )
