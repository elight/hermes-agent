"""Structured gateway boot event: one logfmt line on stderr, exactly once per start.

WHY THIS EXISTS. The llmbox journal shipper (llmbox ``tools/hermes_log_ship.py``) is
fail-closed on payload: banners and raw prints are DROPPED WHOLE ("unrecognised text is
payload"), so the box-art banner in ``hermes_cli/gateway.py`` can never reach Loki and
"did the gateway boot?" was not a queryable fact (measured 2026-12-19: the boot banner
lands in journald and the shipper's content gate counts it in ``payload_dropped``). The
shipper's documented forward door is logfmt -- a line that parses as key=value through
and through ships when its field values are compact identifiers or numbers. This module
walks through that door exactly once per boot: ``event=gateway_start``.

THE FIELD SET IS A CONTRACT with that gate -- read the gate before changing a byte:
  * ``level=info`` is FIXED. Boot events must not touch warn/error dashboards. (The
    shipper takes the MAX severity of journald PRIORITY and the line's own ``level``;
    on this fleet stderr entries arrive at PRIORITY 6 -- measured 2026-12-19 against
    the live unit -- so the record ships as info.)
  * No ``msg=`` field: the gate replaces it with ``msg_len``/``msg_sha``. No paths, no
    prose, no user content -- a prose-valued field makes the gate drop the whole line.
  * ``commit=`` carries a 12-hex short sha ON PURPOSE: the shipper's secret redactor
    drops any line with a hex run of 40+ chars (a full git sha is exactly 40), and 12
    hex is git's own standard display width.
  * ``version=`` is ``VersionInfo.base_version`` because ``+`` (present in derived and
    display versions past a tag) is not a shipper-safe field character and would
    silently drop the field at the gate.
  * stderr with ``flush=True``: stdout is block-buffered until
    ``hermes_logging.setup_logging`` flips it, which is traffic-dependent; stderr is
    line-buffered, so the record is in journald the instant boot reaches it.

BOOT MUST NEVER FAIL OVER OBSERVABILITY: every identity lookup is fail-soft -- a field
that cannot be resolved is omitted; only ``event``, ``level`` and ``pid`` are
unconditional. VOLUME: exactly one line per boot per account per host; never periodic.
"""

from __future__ import annotations

import contextlib
import os
import sys

#: Compact-sha width for ``commit=`` -- see the shape contract in the module docstring.
_COMMIT_WIDTH = 12


def _identity_fields() -> list[str]:
    """``version=``/``commit=`` from the checkout actually running, omitting either on failure.

    ``get_version_info`` is the repo's canonical runtime identity (install stamp, else
    live git, else unknown), cached process-wide, and reads the checkout this process
    booted from. Imported late: this module stays import-light for every path that
    imports the ``gateway`` package.
    """
    try:
        from hermes_cli.version_info import get_version_info

        info = get_version_info()
    except (ImportError, OSError, ValueError):
        return []
    fields: list[str] = []
    base = str(info.base_version or "")
    if base:
        fields.append(f"version={base}")
    commit = str(info.commit or "")
    if commit:
        fields.append(f"commit={commit[:_COMMIT_WIDTH]}")
    return fields


def emit_gateway_start_event() -> None:
    """Write the one boot record to stderr; fail-soft by contract (see module docstring).

    The suppressed class is deliberately broad: a broken stderr, an unexpected identity
    shape, anything -- the boot path must never die for an observability line.
    """
    fields = ["event=gateway_start", "level=info", *_identity_fields(), f"pid={os.getpid()}"]
    with contextlib.suppress(Exception):
        print(" ".join(fields), file=sys.stderr, flush=True)
