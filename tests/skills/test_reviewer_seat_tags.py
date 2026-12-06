"""Reviewer seat-tag guard (kanban card t_dd916d85; defect found on PR #131).

The auditor counts a review comment only when its signed tag equals the
authoring profile (``hermes_cli/review_format_check.py``: E_AUTHOR). So every
reviewer prompt must sign with the LIVE profile its seat routes to. Live
reviewer profiles (Evan ruling 2026-12-04, re-confirmed on this card):
``architect-a``, ``architect-b``, ``correctness``, ``test-viewer``. Levi's
``principal-engineer`` is the decider, never a reviewer seat.

Gates:
  1. the seat set is fixed (two architects, correctness, test, decider,
     deployer) so no future seat dodges these rules;
  2. reviewer-seat profiles are exactly the four live profiles, each routed
     once, and no reviewer seat routes to ``principal-engineer``;
  3. every signed tag in a reviewer prompt equals that seat's profile. Three
     machine-checkable tag conventions are read: the title line
     ``(signs `[X]`)``, the checker argument ``--author X``, and the tag on
     every fenced ``review-comment`` example.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAPPING = ROOT / "docs" / "reviewer-roles.yaml"

LIVE_REVIEWER_PROFILES = {"architect-a", "architect-b", "correctness", "test-viewer"}
REVIEWER_SEATS = {"architect1", "architect2", "correctness", "test"}
NON_REVIEWER_SEATS = {"decider", "deployer"}
NON_REVIEWER_PROFILES = {"decider": "principal-engineer", "deployer": "ops"}

PROFILE_CHARS = r"[a-z0-9][a-z0-9_-]*"
TITLE_RE = re.compile(
    rf"^# Reviewer seat:.*\(signs `\[(?P<tag>{PROFILE_CHARS})\]`\)$", re.MULTILINE
)
AUTHOR_RE = re.compile(rf"--author (?P<tag>{PROFILE_CHARS})\b")
COMMENT_BLOCK_RE = re.compile(r"^```review-comment\n(.*?)^```", re.MULTILINE | re.DOTALL)
EXAMPLE_TAG_RE = re.compile(rf"^\[(?P<tag>{PROFILE_CHARS})\]")


def _mapping() -> dict:
    yaml_mod = pytest.importorskip("ruamel.yaml")
    return yaml_mod.YAML(typ="safe", pure=True).load(MAPPING.read_text(encoding="utf-8"))


def _tag_claims(text: str) -> list[tuple[str, str]]:
    """Every (convention, tag) pair the prompt asserts about its signed tag."""
    claims = [("title", m["tag"]) for m in TITLE_RE.finditer(text)]
    claims += [("author-arg", m["tag"]) for m in AUTHOR_RE.finditer(text)]
    for block in COMMENT_BLOCK_RE.findall(text):
        first_line = block.split("\n", 1)[0]
        m = EXAMPLE_TAG_RE.match(first_line)
        if m:
            claims.append(("example", m["tag"]))
    return claims


def test_seat_set_is_fixed() -> None:
    roles = _mapping()["roles"]
    assert set(roles) == REVIEWER_SEATS | NON_REVIEWER_SEATS, (
        "reviewer-roles.yaml gained or lost a seat; this guard's rules must be "
        "extended deliberately, not silently"
    )


def test_reviewer_seat_profiles_are_the_live_profiles() -> None:
    roles = _mapping()["roles"]
    routed = {roles[seat]["profile"] for seat in REVIEWER_SEATS}
    assert routed == LIVE_REVIEWER_PROFILES, (
        f"reviewer seats route to {sorted(routed)}; the live reviewer profiles "
        f"are {sorted(LIVE_REVIEWER_PROFILES)} (a report tagged for any other "
        "profile dies E_AUTHOR at the auditor)"
    )
    for seat in REVIEWER_SEATS:
        assert roles[seat]["profile"] != "principal-engineer", (
            f"seat {seat} routes to principal-engineer: Levi is the decider, "
            "not a reviewer (Evan ruling 2026-12-04)"
        )
    assert len([roles[seat]["profile"] for seat in REVIEWER_SEATS]) == 4


def test_non_reviewer_seats_route_to_decider_and_deployer() -> None:
    roles = _mapping()["roles"]
    for seat, profile in NON_REVIEWER_PROFILES.items():
        assert roles[seat]["profile"] == profile


@pytest.mark.parametrize("seat", sorted(REVIEWER_SEATS))
def test_prompt_signed_tags_match_the_seat_profile(seat: str) -> None:
    row = _mapping()["roles"][seat]
    profile = row["profile"]
    prompt_file = ROOT / str(row["prompt_file"])
    assert prompt_file.is_file(), f"seat {seat}: missing prompt file {row['prompt_file']}"
    claims = _tag_claims(prompt_file.read_text(encoding="utf-8"))
    assert claims, f"seat {seat}: prompt carries no checkable signed-tag convention"
    wrong = [c for c, tag in claims if tag != profile]
    assert not wrong, (
        f"{prompt_file.name} signs as {sorted({t for _, t in claims if t != profile})} "
        f"at conventions {wrong}, but seat {seat} routes to profile '{profile}'; "
        "such reports are rejected E_AUTHOR and count as dead reviews"
    )
