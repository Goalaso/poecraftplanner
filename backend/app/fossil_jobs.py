"""Lets `fossils.search()` be intercepted so the expensive fossil combo
search can run somewhere other than inline on the server.

Why this exists: fossil search dominates `planner.plan()` by a wide
margin — measured ~22.5s with it vs ~0.09s without, a 256x difference
(see `planner.plan`'s own docstring). Server-side pruning of that search
was investigated and rejected on measured evidence (see the
`fossil_search_pruning_rejected` memory), so the remaining lever is to
move the search off the server entirely, to a Web Worker in the browser.

The client deliberately never decides WHAT to search for. All pipeline
reasoning — which side is the foundation, whether to fracture and which
mod, how the other side is finished, forced-slot accounting — stays here,
where it already works and costs ~0.09s. A `FossilJob` is a fully
specified search: pools, accepted mod-id sets, required tags, forced
counts. The client only answers "given exactly this, which fossil
combination is cheapest", which is precisely `fossils.search()`'s own
contract and nothing more.

Three modes, all going through the same `search()` seam in
`fossil_combo._try_variant`:

- `compute` — run the search inline (today's behaviour; the default, so
  nothing changes for callers that don't opt in, including
  `scripts/fossil_calculator.py`).
- `collect` — record the fully-specified job and return no result, so the
  fossil variant simply doesn't produce a pipeline this pass. Used for
  phase 1 of the two-phase request.
- `consume` — return a result the client computed, looked up by job id.
  Used for phase 2, where `plan()` is re-run identically and reassembles
  the real pipelines (finishing phases, fracture steps, crafted steps,
  ranking) using its own existing logic.

Job ids are sequential because job generation is deterministic: phase 2
re-runs the same `plan()` over the same inputs, so it walks the same
enumeration in the same order. `input_hash` guards that assumption — if
anything did shift between the two calls (currency rates refreshed
mid-session, say), the hash won't match and the broker falls back to
computing that job inline rather than silently pairing a result with the
wrong job.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from app.fossils import FossilComboResult, search
from app.pool import PoolEntry
from app.repoe_data import RepoeIndex


def _job_input_hash(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    prefix_accepted: list[set[str]],
    suffix_accepted: list[set[str]],
    required_tags_per_mod: list[set[str]],
    prefix_forced: int,
    suffix_forced: int,
) -> str:
    """Stable fingerprint of everything that determines a search's result.
    Sorted throughout so it doesn't depend on set/dict iteration order."""
    payload = {
        "pp": sorted((e.mod_id, e.weight) for e in prefix_pool),
        "sp": sorted((e.mod_id, e.weight) for e in suffix_pool),
        "pa": [sorted(s) for s in prefix_accepted],
        "sa": [sorted(s) for s in suffix_accepted],
        "rt": [sorted(s) for s in required_tags_per_mod],
        "pf": prefix_forced,
        "sf": suffix_forced,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


@dataclass
class FossilJob:
    """One fully-specified fossil search, ready to hand to a client."""

    job_id: int
    input_hash: str
    prefix_pool: list[PoolEntry]
    suffix_pool: list[PoolEntry]
    prefix_accepted: list[set[str]]
    suffix_accepted: list[set[str]]
    required_tags_per_mod: list[set[str]]
    prefix_forced: int
    suffix_forced: int


@dataclass
class FossilSearchBroker:
    """Sits between `fossil_combo._try_variant` and `fossils.search()` —
    see this module's docstring for the three modes."""

    mode: str = "compute"  # "compute" | "collect" | "consume"
    jobs: list[FossilJob] = field(default_factory=list)
    results: dict[int, FossilComboResult | None] = field(default_factory=dict)
    """`consume` mode only: client-computed results, keyed by job id. A
    `None` VALUE means "the client ran this search and found no viable
    combination" — semantically different from the job id being ABSENT,
    which means the client never reported on it at all. Membership, not
    truthiness, is what's checked: conflating the two would make the
    server silently redo the one thing this whole mechanism exists to
    avoid (caught by the round-trip test, which showed a legitimately
    empty search being recomputed inline)."""
    result_hashes: dict[int, str] = field(default_factory=dict)
    """The `input_hash` each supplied result was computed against, so a
    mismatch can fall back to computing inline instead of pairing a
    result with the wrong job."""
    fallback_computes: int = 0
    """How many `consume`-mode jobs had to be computed inline anyway
    (missing or hash-mismatched result) — surfaced so a caller can tell
    whether the client actually did the work it claimed."""

    def search(
        self,
        index: RepoeIndex,
        base_tags: set[str],
        prefix_pool: list[PoolEntry],
        suffix_pool: list[PoolEntry],
        prefix_accepted: list[set[str]],
        suffix_accepted: list[set[str]],
        required_tags_per_mod: list[set[str]],
        rates: dict[str, float],
        currency_names: dict[str, str],
        prefix_forced: int = 0,
        suffix_forced: int = 0,
        reweight_cache: dict[tuple, list[PoolEntry]] | None = None,
        forced_fossil_id: str | None = None,
    ) -> list[FossilComboResult]:
        """Same signature and return contract as `fossils.search()`, so
        `fossil_combo._try_variant` can call this instead without caring
        which mode is active.

        `forced_fossil_id` (a fossil pinned into every combination -- see
        `fossils.search`) is NEVER deferred to the client. The browser's
        port of the search knows nothing about pinning, so it would answer
        the UNPINNED question, and `input_hash` cannot catch that: the hash
        is computed server-side from server inputs in both phases, so it
        detects an enumeration that shifted between them, not a client that
        computed something else. Rather than pair a result with a different
        question, these run inline -- they are rare (only a target a fossil
        FORCES reaches this) and the job numbering stays aligned because
        the decision is a pure function of the inputs, taken identically in
        both phases."""
        if self.mode == "compute" or forced_fossil_id is not None:
            return self._compute(
                index, base_tags, prefix_pool, suffix_pool, prefix_accepted,
                suffix_accepted, required_tags_per_mod, rates, currency_names,
                prefix_forced, suffix_forced, reweight_cache, forced_fossil_id,
            )

        job_id = len(self.jobs)
        input_hash = _job_input_hash(
            prefix_pool, suffix_pool, prefix_accepted, suffix_accepted,
            required_tags_per_mod, prefix_forced, suffix_forced,
        )
        self.jobs.append(
            FossilJob(
                job_id=job_id,
                input_hash=input_hash,
                prefix_pool=prefix_pool,
                suffix_pool=suffix_pool,
                prefix_accepted=prefix_accepted,
                suffix_accepted=suffix_accepted,
                required_tags_per_mod=required_tags_per_mod,
                prefix_forced=prefix_forced,
                suffix_forced=suffix_forced,
            )
        )

        if self.mode == "collect":
            # No result this pass -- the fossil variant simply doesn't
            # produce a pipeline in phase 1.
            return []

        # consume
        if job_id not in self.results or self.result_hashes.get(job_id) != input_hash:
            # Never reported, or the enumeration shifted since phase 1 --
            # do it inline rather than pair a result with the wrong job.
            self.fallback_computes += 1
            return self._compute(
                index, base_tags, prefix_pool, suffix_pool, prefix_accepted,
                suffix_accepted, required_tags_per_mod, rates, currency_names,
                prefix_forced, suffix_forced, reweight_cache, forced_fossil_id,
            )
        result = self.results[job_id]
        # An explicit None means the client searched and found nothing --
        # a real answer, not a missing one.
        return [] if result is None else [result]

    def _compute(
        self, index, base_tags, prefix_pool, suffix_pool, prefix_accepted,
        suffix_accepted, required_tags_per_mod, rates, currency_names,
        prefix_forced, suffix_forced, reweight_cache, forced_fossil_id=None,
    ) -> list[FossilComboResult]:
        return search(
            index, base_tags, prefix_pool, suffix_pool, prefix_accepted,
            suffix_accepted, required_tags_per_mod, rates, currency_names,
            prefix_forced=prefix_forced, suffix_forced=suffix_forced,
            reweight_cache=reweight_cache, forced_fossil_id=forced_fossil_id,
        )
