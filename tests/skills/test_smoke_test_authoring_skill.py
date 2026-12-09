"""Lint gate for the smoke-test-authoring skill (fork program, card t_d8da3367).

The skill teaches user-facing browser smoke tests written from the spec and the
PM's numbered test plan only. Its whole value is that the agent never reaches
for a code-visible handle (CSS class, XPath, page source) — so the skill body
itself must model that: no selector examples, and the three user-facing locators
(get_by_role / get_by_label / get_by_text) must be present and taught.

Everything here is mechanical; judgment stays with review.
"""
import re
from pathlib import Path

import hermes_yaml as yaml

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "optional-skills" / "software-development" / "smoke-test-authoring" / "SKILL.md"

# Forbidden code-facing idioms. The prose may name the concept (banning CSS is
# how the skill warns agents away from it); it must never SHOW one, because a
# shown example is a copy-paste target.
FORBIDDEN_PATTERNS = [
    ("page.locator(", "CSS/XPath escape-hatch locator API"),
    ("querySelector", "DOM query API"),
    ("page.content(", "page-source read API"),
    ("set_content(", "page-source write API"),
    ("innerHTML", "raw HTML access"),
    (":has-text(", "Playwright CSS pseudo-selector"),
    ("xpath=", "explicit XPath engine prefix"),
    ("css=", "explicit CSS engine prefix"),
    ('"//', "string starting with an XPath path"),
    ("'//", "string starting with an XPath path"),
    ('":visible', "CSS pseudo-class selector string"),
    ("':visible", "CSS pseudo-class selector string"),
    (">>", "Playwright chained CSS selector syntax"),
]

REQUIRED_MENTIONS = [
    "get_by_role",
    "get_by_label",
    "get_by_text",
]


def _body() -> tuple[dict, str]:
    assert SKILL.is_file(), f"missing skill file: {SKILL.relative_to(REPO)}"
    content = SKILL.read_text(encoding="utf-8")
    assert content.startswith("---"), "SKILL.md must start with frontmatter ---"
    m = re.search(r"\n---\s*\n", content[3:])
    assert m, "unclosed frontmatter"
    fm = yaml.safe_load(content[3 : m.start() + 3])
    assert isinstance(fm, dict), "frontmatter must be a YAML mapping"
    return fm, content[m.end() :]


def test_frontmatter_required_fields():
    fm, _ = _body()
    missing = [
        f
        for f in ("name", "description", "version", "author", "license", "platforms")
        if f not in fm
    ]
    assert not missing, f"missing frontmatter fields: {missing}"
    hermes = (fm.get("metadata") or {}).get("hermes") or {}
    assert hermes.get("tags") or fm.get("tags"), "no tags"


def test_frontmatter_name_matches_directory():
    fm, _ = _body()
    assert fm["name"] == SKILL.parent.name


def test_description_hardline():
    fm, _ = _body()
    desc = str(fm.get("description") or "")
    assert desc.endswith("."), "description must end with a period"
    assert len(desc) <= 60, f"description {len(desc)} chars (hardline 60)"


def test_body_contains_no_css_or_xpath_selector_examples():
    _, body = _body()
    hits = []
    for needle, why in FORBIDDEN_PATTERNS:
        for i, line in enumerate(body.splitlines(), start=1):
            if needle in line:
                hits.append(f"line {i}: {needle!r} ({why})")
    assert not hits, "skill body shows a code-facing selector idiom:\n" + "\n".join(hits)


def test_body_teaches_the_three_user_facing_locators():
    _, body = _body()
    missing = [m for m in REQUIRED_MENTIONS if m not in body]
    assert not missing, f"skill must teach: {missing}"


def test_body_teaches_the_feature_defect_verdict():
    _, body = _body()
    assert "feature defect:" in body, (
        "the skill must state the exact verdict phrase an unfounded element gets"
    )
