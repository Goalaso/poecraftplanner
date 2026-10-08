"""ALGORITHM_PLAN.md §3/§4 — the weighted roll pool for a base+ilvl, and
the probability primitives every archetype's cost math sits on top of.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.repoe_data import RepoeIndex, effective_spawn_weight


@dataclass
class PoolEntry:
    mod_id: str
    name: str
    text: str
    type: str
    groups: list[str]
    weight: int


def build_pool(
    index: RepoeIndex,
    base_tags: set[str],
    item_level: int,
    generation_type: str,
    excluded_tags: frozenset[str] = frozenset(),
) -> list[PoolEntry]:
    """The full eligible weighted pool for random-roll archetypes (chaos
    spam / fossil / exalt-slam) — §3: normal_mods (excludes essence-only),
    filtered to this generation_type, ilvl-reachable, nonzero weight.

    `excluded_tags`: a base's own `excluded_mod_tags` (see
    `effective_spawn_weight`'s docstring) — some bases' own implicit
    forbids whole categories of modifier outright regardless of weight
    (e.g. Blasting Wand can never roll a caster mod). Every archetype
    that consumes this pool (chaos_spam/fossil_combo/eldritch_block_exalt/
    etc.) automatically respects this just by using the pool as given —
    they never need their own awareness of it.
    """
    entries = []
    for mod_id, m in index.normal_mods.items():
        if m["generation_type"] != generation_type:
            continue
        if m["required_level"] > item_level:
            continue
        weight = effective_spawn_weight(m, base_tags, excluded_tags)
        if weight <= 0:
            continue
        entries.append(
            PoolEntry(
                mod_id=mod_id,
                name=m.get("name", ""),
                text=m["text"],
                type=m["type"],
                groups=m.get("groups", []),
                weight=weight,
            )
        )
    return entries


def pool_weight_sum(pool: list[PoolEntry]) -> int:
    return sum(e.weight for e in pool)


def hit_prob(pool: list[PoolEntry], accepted_mod_ids: set[str]) -> float:
    """Probability a single roll lands on any of `accepted_mod_ids`."""
    total = pool_weight_sum(pool)
    if total == 0:
        return 0.0
    accepted_weight = sum(e.weight for e in pool if e.mod_id in accepted_mod_ids)
    return accepted_weight / total


def expected_attempts(p: float) -> float:
    """Geometric-distribution expected number of tries to first success."""
    if p <= 0:
        return float("inf")
    return 1.0 / p


def pool_after_exclusion(pool: list[PoolEntry], filled_mod_id: str) -> list[PoolEntry]:
    """Remove `filled_mod_id` and every mod sharing any of its `groups`
    from the pool — used for bench-block-then-slam and for reasoning about
    a mod that's already locked into a slot.
    """
    filled = next((e for e in pool if e.mod_id == filled_mod_id), None)
    if filled is None or not filled.groups:
        return [e for e in pool if e.mod_id != filled_mod_id]
    excluded_groups = set(filled.groups)
    return [e for e in pool if not (set(e.groups) & excluded_groups)]


def joint_hit_prob(pool: list[PoolEntry], target_accepted_sets: list[set[str]]) -> float:
    """Approximate probability that a distinct target lands in each of
    `len(target_accepted_sets)` slots on the same craft, one target per
    slot. Treats each slot as an independent draw from the pool minus
    prior slots' groups — an approximation of PoE's real without-
    replacement sampling, flagged as such in ALGORITHM_PLAN.md §4.
    """
    p = 1.0
    current_pool = pool
    for accepted in target_accepted_sets:
        prob = hit_prob(current_pool, accepted)
        if prob <= 0:
            return 0.0
        p *= prob
        excluded_groups: set[str] = set()
        for e in current_pool:
            if e.mod_id in accepted:
                excluded_groups.update(e.groups)
        if excluded_groups:
            current_pool = [e for e in current_pool if not (set(e.groups) & excluded_groups)]
    return p
