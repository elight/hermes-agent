"""hermes-modeld: a warm-RAM model-list daemon (kanban card t_2e2779ad).

Polls each configured upstream's ``/v1/models`` on a fixed cadence using
conditional GETs, keeps the last good list in RAM, and serves it with
ETag/304 semantics so model-list reads never pay cold-start upstream
latency. Stdlib-only by design: boot and idle cost must stay minimal.
"""

__all__ = ["__version__"]

__version__ = "1.0.0"
