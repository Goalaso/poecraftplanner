"""ALGORITHM_PLAN.md §5 — chaos_spam (foundation): reroll a rare item
with Chaos Orbs until every required mod lands simultaneously.

A Chaos Orb rerolls the WHOLE item in one action — it can't land prefixes
on one attempt and suffixes on another. `run()` handles the case where
only one side has required mods (the other has none, so whatever lands
there doesn't matter); it also tries optionally fracturing the
lowest-weight required mod first (via the shared `try_fracture` helper —
fracturing isn't exclusive to essence crafting) and keeps whichever's
cheaper. When BOTH sides have required mods, use `run_joint()` instead —
it's one action requiring everything to land on the same roll, not two
independently-priced phases (which would each silently assume the
*other* side's progress survives to the next roll, which it doesn't).
`run_joint()` doesn't consider fracturing on either side, since a single
fracture could only ever help one of the two sides being satisfied
simultaneously — that trade-off belongs to the per-side foundation
techniques instead.
"""
from __future__ import annotations

from app.archetypes.base import (
    cost_lines,
    swap_note,
    ArchetypeResult,
    PlanStep,
    SideTarget,
    slot_display_text,
    not_applicable,
    resist_swap_accepted_sets,
    try_fracture,
)
from app.craft_sim import exact_hit_prob, exact_joint_hit_prob
from app.currency import CHAOS_ORB_ID, cost_to_chaos
from app.mod_resolver import TargetModResolution
from app.pool import PoolEntry, expected_attempts
from app.repoe_data import RepoeIndex

NAME = "chaos_spam"


def _try_variant(
    index: RepoeIndex,
    base_tags: set[str],
    side: SideTarget,
    mods_to_roll: list[TargetModResolution],
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int,
    suffix_forced: int,
    fracture_step: PlanStep | None,
) -> ArchetypeResult | None:
    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    accepted_sets, swap_cost, swap_steps = resist_swap_accepted_sets(
        index, base_tags, own_pool, mods_to_roll, rates, currency_names
    )
    if any(not s for s in accepted_sets):
        return None

    p = exact_hit_prob(
        prefix_pool,
        suffix_pool,
        side.generation_type,
        accepted_sets,
        prefix_forced=prefix_forced,
        suffix_forced=suffix_forced,
    )
    if p <= 0:
        return None

    attempts = expected_attempts(p)
    per_attempt_chaos, unpriced = cost_to_chaos({CHAOS_ORB_ID: 1}, rates, currency_names)
    reroll_cost = attempts * per_attempt_chaos
    # fracture_step.cost_chaos can now be a real, nonzero self-fracture
    # price (see base.try_fracture) rather than always 0.0 — must be
    # folded into the total, not just displayed among `steps`, or a
    # priced fracture would silently look free in cost comparisons.
    fracture_cost = fracture_step.cost_chaos if fracture_step is not None else 0.0
    total_cost = reroll_cost + swap_cost + fracture_cost

    names = ", ".join(slot_display_text(m) for m in mods_to_roll)
    steps: list[PlanStep] = [s for s in (fracture_step,) if s is not None]
    steps.append(
        PlanStep(
            description=(
                f"Chaos Orb spam on {side.generation_type}es until [{names}] all hit "
                f"on the same roll (p={p:.4%} per roll, ~{attempts:.1f} rolls expected)."
                + swap_note(swap_steps)
            ),
            probability=p,
            cost_chaos=reroll_cost,
            cost_lines=cost_lines(rates, currency_names, [(CHAOS_ORB_ID, attempts)]),
            unpriced=unpriced,
        )
    )
    steps.extend(swap_steps)
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=total_cost,
        notes=[
            "Probability accounts for the real total-item affix-count "
            "distribution and prefix/suffix split by combined weight "
            "(craft_sim.py), computed exactly rather than simulated, "
            "validated against Monte Carlo to within a few percent on "
            "real pool data."
        ],
    )


def run(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
    allow_fracture: bool = True,
) -> ArchetypeResult:
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")

    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool

    candidates: list[ArchetypeResult] = []

    no_fracture = _try_variant(
        index, base_tags, side, side.mods, prefix_pool, suffix_pool, rates, currency_names,
        prefix_forced, suffix_forced, fracture_step=None,
    )
    if no_fracture is not None:
        candidates.append(no_fracture)

    fracture = (
        try_fracture(index, base_tags, side.mods, own_pool, item_class, rates, currency_names)
        if allow_fracture
        else None
    )
    if fracture is not None:
        f_prefix_pool, f_suffix_pool, f_prefix_forced, f_suffix_forced = (
            (fracture.reduced_pool, suffix_pool, prefix_forced + 1, suffix_forced)
            if side.generation_type == "prefix"
            else (prefix_pool, fracture.reduced_pool, prefix_forced, suffix_forced + 1)
        )
        with_fracture = _try_variant(
            index, base_tags, side, fracture.remaining, f_prefix_pool, f_suffix_pool,
            rates, currency_names, f_prefix_forced, f_suffix_forced, fracture_step=fracture.step,
        )
        if with_fracture is not None:
            candidates.append(with_fracture)

    if not candidates:
        return not_applicable(NAME, "target mod combination has zero probability on this base")
    return min(candidates, key=lambda r: r.total_cost_chaos)


def run_joint(
    index: RepoeIndex,
    base_tags: set[str],
    prefix_side: SideTarget,
    suffix_side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> ArchetypeResult:
    """Chaos Orb spam as a single foundation phase satisfying every
    required mod on BOTH sides on the same roll — the correct model when
    both sides have requirements (see module docstring)."""
    prefix_accepted, prefix_swap_cost, prefix_swap_steps = resist_swap_accepted_sets(
        index, base_tags, prefix_pool, prefix_side.mods, rates, currency_names
    )
    suffix_accepted, suffix_swap_cost, suffix_swap_steps = resist_swap_accepted_sets(
        index, base_tags, suffix_pool, suffix_side.mods, rates, currency_names
    )
    if any(not s for s in prefix_accepted) or any(not s for s in suffix_accepted):
        return not_applicable(
            NAME,
            "a required mod isn't reachable via random rolling "
            "(essence-only/exclusive-domain mod)",
        )

    p = exact_joint_hit_prob(
        prefix_pool,
        suffix_pool,
        prefix_accepted,
        suffix_accepted,
        prefix_forced=prefix_forced,
        suffix_forced=suffix_forced,
    )
    if p <= 0:
        return not_applicable(NAME, "target mod combination has zero probability on this base")

    attempts = expected_attempts(p)
    per_attempt_chaos, unpriced = cost_to_chaos({CHAOS_ORB_ID: 1}, rates, currency_names)
    total_cost = attempts * per_attempt_chaos + prefix_swap_cost + suffix_swap_cost

    prefix_names = ", ".join(slot_display_text(m) for m in prefix_side.mods)
    suffix_names = ", ".join(slot_display_text(m) for m in suffix_side.mods)
    step = PlanStep(
        description=(
            f"Chaos Orb spam the whole item until prefixes [{prefix_names}] AND "
            f"suffixes [{suffix_names}] all hit on the same roll "
            f"(p={p:.4%} per roll, ~{attempts:.1f} rolls expected)."
            + swap_note(prefix_swap_steps + suffix_swap_steps)
        ),
        probability=p,
        cost_chaos=attempts * per_attempt_chaos,
        cost_lines=cost_lines(rates, currency_names, [(CHAOS_ORB_ID, attempts)]),
        unpriced=unpriced,
    )
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=[step, *prefix_swap_steps, *suffix_swap_steps],
        total_cost_chaos=total_cost,
        notes=[
            "One reroll must satisfy both sides at once, because a Chaos Orb "
            "can't touch just one polarity, so this is priced as a single "
            "joint action, not two independent per-side phases.",
        ],
    )
