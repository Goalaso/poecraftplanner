"""ALGORITHM_PLAN.md §5 — exalt_slam_bench_block (finishing): bench-craft
a common, non-conflicting mod into one open slot first (removing its
group's weight from the pool), then Exalted Orb slam the last open slot.

Scope note: this implementation treats every mod on `side` as an
OR-acceptable outcome for a single remaining slot (matches
CRAFTING_PLANNER_DESIGN.md's own worked example — "life OR movement
speed" on one open prefix). It does not yet handle a finishing side that
genuinely needs several *separate* slots filled with different specific
mods each (that needs a multi-step sequential model — deferred, along
with bench_multimod_finish).
"""
from __future__ import annotations

from app.archetypes.base import (
    ArchetypeResult,
    PlanStep,
    SideTarget,
    accepted_mod_ids_for_slot,
    slot_display_text,
    not_applicable,
)
from app.currency import EXALTED_ORB_ID, cost_to_chaos
from app.pool import PoolEntry, expected_attempts, hit_prob
from app.repoe_data import RepoeIndex

NAME = "exalt_slam_bench_block"


def _find_filler(
    index: RepoeIndex,
    item_class: str,
    generation_type: str,
    exclude_groups: set[str],
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> tuple[float, dict, dict] | None:
    """Cheapest bench-craft option for this item_class/generation_type
    whose mod doesn't share a group with any target mod (so it's a
    genuinely different slot, not a competitor for the target's own
    group)."""
    best: tuple[float, dict, dict] | None = None
    for option in index.bench_options_by_class.get(item_class, []):
        mod_id = option["actions"].get("add_explicit_mod")
        if not mod_id:
            continue
        mod = index.mods.get(mod_id)
        if not mod or mod.get("generation_type") != generation_type:
            continue
        if set(mod.get("groups", [])) & exclude_groups:
            continue
        cost_chaos, unpriced = cost_to_chaos(option["cost"], rates, currency_names)
        if unpriced:
            continue
        if best is None or cost_chaos < best[0]:
            best = (cost_chaos, mod, option)
    return best


def run(
    index: RepoeIndex,
    item_class: str,
    side: SideTarget,
    pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> ArchetypeResult:
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")

    accepted_sets = [accepted_mod_ids_for_slot(t) for t in side.mods]
    accepted: set[str] = set().union(*accepted_sets) if accepted_sets else set()
    if not accepted:
        return not_applicable(
            NAME, "no accepted mod on this side is reachable via random rolling"
        )

    target_groups: set[str] = set()
    for t in side.mods:
        for a in t.alternatives:
            if a.resolved is None:
                continue
            mod = index.mods.get(a.resolved.mod_id)
            if mod:
                target_groups.update(mod.get("groups", []))

    filler = _find_filler(index, item_class, side.generation_type, target_groups, rates, currency_names)
    if filler is None:
        return not_applicable(
            NAME, "no non-conflicting bench-craft filler found for this item class"
        )
    filler_cost, filler_mod, filler_option = filler

    filler_groups = set(filler_mod.get("groups", []))
    reduced_pool = [e for e in pool if not (set(e.groups) & filler_groups)]

    p = hit_prob(reduced_pool, accepted)
    if p <= 0:
        return not_applicable(NAME, "target mods have zero probability after bench-blocking")

    attempts = expected_attempts(p)
    per_attempt_chaos, unpriced = cost_to_chaos({EXALTED_ORB_ID: 1}, rates, currency_names)
    slam_cost = attempts * per_attempt_chaos
    total_cost = filler_cost + slam_cost

    names = " OR ".join(slot_display_text(m) for m in side.mods)
    steps = [
        PlanStep(
            description=(
                f"Bench-craft {filler_mod.get('name', '?')!r} ({filler_mod['text']}) into "
                f"one open {side.generation_type} slot to remove its group from the pool"
            ),
            probability=None,
            cost_chaos=filler_cost,
        ),
        PlanStep(
            description=(
                f"Exalted Orb slam the last open {side.generation_type} slot, accepting "
                f"[{names}] (p={p:.4%} per slam, ~{attempts:.1f} slams expected)"
            ),
            probability=p,
            cost_chaos=slam_cost,
            unpriced=unpriced,
        ),
    ]
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=total_cost,
        notes=[
            "Treats every mod on this side as an OR-acceptable outcome for one "
            "slot — see this module's docstring for the multi-slot limitation."
        ],
    )
