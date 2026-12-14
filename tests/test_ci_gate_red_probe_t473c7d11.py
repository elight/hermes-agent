"""Deliberate RED probe for the CI gate (card t_473c7d11, PR elight/hermes-agent#417).

This file exists ONLY to prove the Woodpecker gate fires red on a real violation
at the exact head under review. It carries a UTF-8 BOM and CRLF line endings,
which the repo footguns guard refuses. A revert commit follows immediately;
nothing here is meant to survive.
"""


def test_ci_gate_red_probe() -> None:
    assert False, "deliberate red probe: the gate must report this head red"
