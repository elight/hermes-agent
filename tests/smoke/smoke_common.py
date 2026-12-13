"""Shared helpers for the staging smoke suite (t_0f0c3c1c). Plain module so CI
can import it without the playwright plugin installed."""

from __future__ import annotations

import os


def smoke_enabled() -> bool:
    return os.environ.get("SMOKE_RUN") == "1"
