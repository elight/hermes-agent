"""Seed staging smoke suite for the `main` track (card t_0f0c3c1c).

Seed coverage: the signed-in dashboard renders and its two plugin surfaces the
fleet relies on (Kanban board, Sessions) navigate without an app crash. These
three prove the pipeline end to end (browser -> dashboard -> junit ->
direwolf). Plan-driven cases from the PM smoke-test plan (docs/smoke-test-plan.md,
fold PR #138) land on the smoke-suite card t_af0e689d and join this directory.

Read-only: nothing here creates data, so nothing needs the smoke-run labeling
the authoring skill requires for mutations.
"""

from __future__ import annotations

import pytest

from smoke_common import smoke_enabled

pytestmark = pytest.mark.skipif(
    not smoke_enabled(),
    reason="staging smoke suite runs only via deploy/staging/staging-smoke.sh (SMOKE_RUN=1)",
)


def test_dashboard_login(logged_in_page):
    """Seed: sign in with the staging test user reaches the dashboard shell."""
    from playwright.sync_api import expect

    expect(logged_in_page.get_by_role("navigation", name="Navigation")).to_be_visible()
    assert "login" not in logged_in_page.url


def test_kanban_page_renders(logged_in_page):
    """Seed: the Kanban plugin page opens without crashing the app."""
    from playwright.sync_api import expect

    logged_in_page.get_by_role("link", name="Kanban", exact=True).click()
    logged_in_page.wait_for_url("**/kanban**", wait_until="networkidle")
    expect(logged_in_page.get_by_role("navigation", name="Navigation")).to_be_visible()


def test_sessions_page_renders(logged_in_page):
    """Seed: the Sessions page opens and lists (possibly zero) sessions."""
    from playwright.sync_api import expect

    # exact=True: the sidebar "Sessions" link vs the "Gateway Status: ...
    # Active Sessions: 0" status link both substring-match (live aria tree).
    logged_in_page.get_by_role("link", name="Sessions", exact=True).click()
    logged_in_page.wait_for_url("**/sessions**", wait_until="networkidle")
    expect(logged_in_page.get_by_role("navigation", name="Navigation")).to_be_visible()
