"""forget X sweep — topic-term deletion across the five Marisa stores.

Stores (numbered per the memory decision doc):
  1. session store      — state.db (sessions cascade via the repo's own delete)
  2. lcm-X              — lcm.db (summary leaves die; parents die with them; rebuild forced)
  3. Hindsight          — local Postgres bank (SQL cascade standing in for a real topic API)
  4. clips + wiki pages — files, plus a curator tombstone the promotion gate enforces
  5. snapshots          — NOT a store: a separate TrueNAS/ZFS horizon assertion

The false-negative bias is the product: every store reports what it deleted, what it
verified gone (SQL-level AND raw-byte), and what it could NOT verify. A clean proof
table means both gates passed; anything unverifiable is named, never silently skipped.
"""

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import ProofReport, StoreResult

__all__ = ["ProofReport", "StoreResult", "TermMatcher"]
