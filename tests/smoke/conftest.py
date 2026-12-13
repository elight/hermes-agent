"""Staging browser-smoke fixtures (card t_0f0c3c1c).

Authoring rules come from
optional-skills/software-development/smoke-test-authoring/SKILL.md: address UI
only by role/label/text a screen reader would see — never CSS/XPath, never
HTML dumps, never coordinates. Locator names below were read from the live
accessibility tree of the staging dashboard (user-visible by definition).

The whole directory runs only when SMOKE_RUN=1, which just the staging runner
(deploy/staging/staging-smoke.sh) sets. CI never executes these against a live
VM; tests carry a module-level skipif so CI can collect them without the
playwright plugin even installed.
"""

from __future__ import annotations

import os
import re

import pytest

from smoke_common import smoke_enabled  # re-export for tests


def _credentials() -> tuple[str, str]:
    """Read the staging dashboard test user from the VM's credentials file.

    The file lives only on the staging VM (mode 600, created by provisioning);
    it is never copied into the repo, a card, or a report.
    """
    path = os.path.expanduser(os.environ.get("SMOKE_CRED_FILE", "~/TESTING-CREDENTIALS.txt"))
    text = open(path).read()
    m = re.search(r"dashboard \S+ user (\S+) password: (\S+)", text)
    if not m:
        pytest.fail(f"no dashboard credentials line in {path}")
    return m.group(1), m.group(2)


@pytest.fixture()
def logged_in_page(page):
    """Dashboard page with the staging test user signed in."""
    from playwright.sync_api import expect

    user, password = _credentials()
    page.goto("/", wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")
    if "login" in page.url:
        expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
        page.get_by_role("textbox", name="Username").fill(user)
        page.get_by_role("textbox", name="Password").fill(password)
        with page.expect_navigation(wait_until="networkidle"):
            page.get_by_role("button", name="Sign in").click()
    return page
