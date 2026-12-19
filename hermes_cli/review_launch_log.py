"""Review-launch provenance seam (kanban card t_80a878f7).

Every fixed pipeline prompt is a git-managed file under
``docs/pipeline-prompts/`` and is referenced by path from
``docs/reviewer-roles.yaml``. When the review fan-out launcher (child card
t_1f2a243c, "Reviewer fan-out and review auditor") starts a seat, it logs one
line of the shape::

    review_launch task=<task> role=<role> profile=<profile> attempt=<n> pid=<pid> prompt=<file>@<git sha> ts=<epoch>

so every verdict on a card traces to the exact prompt text that produced it.
This module owns that line's shape and the one provenance question the launcher
must never improvise: which commit last touched the prompt file.

The ``ts`` field (added in t_1f2a243c review round 1, MF5) is the launcher's
clock at the moment of spawn. The review auditor uses it as the lower bound of
the comment-attribution window for that (role, attempt): a comment can only
satisfy the attempt it was posted inside, so a pre-planted or stale comment
under a seat's author column can never satisfy a seat that has not run yet.

Design rules (from the card):

- A prompt file with no git history (untracked, or a path that has never been
  committed) raises :class:`LookupError` instead of logging an unauditable
  ``@unknown``. An unlogged prompt must stop the launch, not slip through.
- The sha is the commit that last touched the file (``git log -1``), not the
  HEAD of the branch: two prompt files edited in different commits keep
  different provenance under the same HEAD.
- This module formats and parses only. It does not launch processes, does not
  read the mapping YAML, and does not post anywhere.
"""

from __future__ import annotations

import re
import subprocess

__all__ = [
    "LAUNCH_LINE_RE",
    "format_launch_line",
    "parse_launch_line",
    "prompt_version_ref",
]

# One line, one launch. `prompt` is a repo-root-relative path and a full
# lowercase hex sha; `ts` is the launcher's wall-clock seconds at spawn (the
# auditor's comment-window anchor). Anything else fails the parse.
LAUNCH_LINE_RE = re.compile(
    r"^review_launch "
    r"task=(?P<task>\S+) "
    r"role=(?P<role>\S+) "
    r"profile=(?P<profile>\S+) "
    r"attempt=(?P<attempt>\d+) "
    r"pid=(?P<pid>\d+) "
    r"prompt=(?P<prompt>[A-Za-z0-9][A-Za-z0-9._/-]*)@(?P<sha>[0-9a-f]{40}) "
    r"ts=(?P<ts>\d+)$"
)

# A hung git must stop the launch (LookupError), not hang the launcher forever.
GIT_LOG_TIMEOUT_SECONDS = 30


def prompt_version_ref(repo_root: str, prompt_relpath: str) -> str:
    """Return the full sha of the commit that last touched *prompt_relpath*.

    Raises :class:`LookupError` when the file has no committed history in
    *repo_root* (untracked file, not a git repository, or a path git has never
    seen), or when the git query times out. A launcher must treat that as a
    hard stop: an unlogged prompt version is an unauditable verdict.
    """
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "log", "-1", "--format=%H", "--", prompt_relpath],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=GIT_LOG_TIMEOUT_SECONDS,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise LookupError(
            f"cannot read git history in {repo_root!r} for {prompt_relpath!r}: {exc}"
        ) from exc
    if not re.fullmatch(r"[0-9a-f]{40}", out or ""):
        raise LookupError(
            f"prompt file {prompt_relpath!r} has no committed git history in "
            f"{repo_root!r}; refusing to launch a seat from an untraceable prompt"
        )
    return out


def format_launch_line(
    *,
    task: str,
    role: str,
    profile: str,
    attempt: int,
    pid: int,
    prompt_relpath: str,
    prompt_sha: str,
    ts: int,
) -> str:
    """Render the one-line launch record. Values must be single tokens."""
    for name, value in (
        ("task", task), ("role", role), ("profile", profile),
        ("prompt", prompt_relpath), ("sha", prompt_sha),
    ):
        if not value or re.search(r"\s", value):
            raise ValueError(f"{name} must be a non-empty single token, got {value!r}")
    if not re.fullmatch(r"[0-9a-f]{40}", prompt_sha):
        raise ValueError(f"prompt_sha must be a full lowercase hex sha, got {prompt_sha!r}")
    if attempt < 1 or pid < 1 or int(ts) < 1:
        raise ValueError("attempt, pid and ts must be positive")
    return (
        f"review_launch task={task} role={role} profile={profile} "
        f"attempt={attempt} pid={pid} prompt={prompt_relpath}@{prompt_sha} ts={int(ts)}"
    )


def parse_launch_line(line: str) -> dict[str, str] | None:
    """Parse one launch line; ``None`` when the line is not a launch record."""
    m = LAUNCH_LINE_RE.match(line.strip())
    return dict(m.groupdict()) if m else None
