"""ALGORITHM_PLAN.md §5 — fossil_combo (foundation): reroll a rare item
via a fossil-loaded resonator until every required mod on one side lands
simultaneously, using whichever fossil combination (see app/fossils.py)
is cheapest for that side's specific requirements.

Thin wrapper over app/fossils.py's search() — the actual reweighting/
stacking math and combo enumeration live there, and are validated
independently via scripts/fossil_calculator.py (cross-checked against
Craft of Exile's own fossil calculator and poedb.tw's weight calculator
on real cases — see app/fossils.py's module docstring for the full
history). This module just adapts that into the same archetype
interface chaos_spam/essence_spam use, including the same optional
fracture precondition via the shared base.try_fracture helper — a
fossil reroll touches the whole item just like a Chaos Orb does, so the
same "try with/without fracture, keep whichever's cheaper" pattern
applies unchanged.

No run_joint in this pass — fossils.search() already supports hitting
targets on both sides at once (an empty accepted-set list on one side
degenerates cleanly, per craft_sim.exact_joint_hit_prob), so adding a
joint entry point later is a small follow-up, not a rewrite. Fossils are
only offered as a single-side foundation candidate here, same as the
module docstring in planner.py already scopes for this archetype.
"""
from __future__ import annotations

from app.archetypes.base import (
    ArchetypeResult,
    PlanStep,
    SideTarget,
    slot_display_text,
    not_applicable,
    resist_swap_accepted_sets,
    try_fracture,
)
from app.fossils import fossil_fracture_acquisition, forcing_fossil_for_mod, search
from app.mod_resolver import TargetModResolution
from app.pool import PoolEntry
from app.repoe_data import RepoeIndex

NAME = "fossil_combo"


def _required_tags_per_mod(
    index: RepoeIndex, mods_to_roll: list[TargetModResolution], accepted_sets: list[set[str]]
) -> list[set[str]]:
    """One tag set per required mod, unioned across every mod id that
    would satisfy it (a tier-ladder target can span several mod ids, not
    just its single `resolved.mod_id`) — this is what
    fossils.candidate_fossils uses to decide relevance/blocking, so it
    needs to reflect every mod that could actually land, not just the
    top pick."""
    result = []
    for accepted in accepted_sets:
        tags: set[str] = set()
        for mod_id in accepted:
            tags |= set(index.mods.get(mod_id, {}).get("implicit_tags") or [])
        result.append(tags)
    return result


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
    reweight_cache: dict[tuple, list[PoolEntry]] | None = None,
    broker=None,
    forced_fossil_id: str | None = None,
    forced_mod_text: str | None = None,
) -> ArchetypeResult | None:
    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    accepted_sets, swap_cost, swap_steps = resist_swap_accepted_sets(
        index, base_tags, own_pool, mods_to_roll, rates, currency_names
    )
    if any(not s for s in accepted_sets):
        return None

    required_tags_per_mod = _required_tags_per_mod(index, mods_to_roll, accepted_sets)
    prefix_accepted = accepted_sets if side.generation_type == "prefix" else []
    suffix_accepted = accepted_sets if side.generation_type == "suffix" else []

    # `broker` (app/fossil_jobs.FossilSearchBroker) is the seam that lets
    # this search run somewhere other than inline — see that module's
    # docstring. Its `.search()` matches `fossils.search()`'s signature
    # and return contract exactly, so with no broker supplied this is
    # unchanged from calling `search()` directly.
    run_search = broker.search if broker is not None else search
    results = run_search(
        index,
        base_tags,
        prefix_pool,
        suffix_pool,
        prefix_accepted,
        suffix_accepted,
        required_tags_per_mod,
        rates,
        currency_names,
        prefix_forced=prefix_forced,
        suffix_forced=suffix_forced,
        reweight_cache=reweight_cache,
        forced_fossil_id=forced_fossil_id,
    )
    if not results:
        return None
    best = results[0]  # fossils.search() already sorts cheapest-first

    names = ", ".join(slot_display_text(m) for m in mods_to_roll)
    fossil_names = " + ".join(best.fossil_names)
    resonator_name = currency_names.get(best.resonator_id, best.resonator_id)
    steps: list[PlanStep] = [s for s in (fracture_step,) if s is not None]
    if forced_mod_text is not None:
        # The forced mod is guaranteed on every single reroll, so it has
        # no probability of its own -- and no cost either, because the
        # fossil forcing it is already inside the per-attempt price of
        # the reroll step below. Listing it separately with a cost would
        # double-charge it.
        steps.append(
            PlanStep(
                description=(
                    f"Every reroll below is guaranteed to carry "
                    f"[{forced_mod_text}]: that is what the fossil forcing it does, "
                    f"and it takes one of the {side.generation_type} slots"
                ),
                probability=1.0,
                cost_chaos=0.0,
            )
        )
    if mods_to_roll:
        steps.append(
            PlanStep(
                description=(
                    f"Socket {fossil_names} into a {resonator_name} and reroll the "
                    f"{side.generation_type}es until [{names}] all hit on the same "
                    f"roll (p={best.probability:.4%} per roll, ~{best.expected_attempts:.1f} "
                    f"rolls expected)"
                ),
                probability=best.probability,
                cost_chaos=best.total_cost_chaos,
                unpriced=best.unpriced,
            )
        )
    else:
        # Nothing left to roll for: the forced mod WAS the whole
        # requirement, so one application is the entire craft.
        steps.append(
            PlanStep(
                description=(
                    f"Socket {fossil_names} into a {resonator_name} and use it once "
                    f"(the modifier is forced, so a single application is enough)"
                ),
                probability=1.0,
                cost_chaos=best.total_cost_chaos,
                unpriced=best.unpriced,
            )
        )
    steps.extend(swap_steps)
    # fracture_step.cost_chaos can now be a real, nonzero self-fracture
    # price (see base.try_fracture) rather than always 0.0 — must be
    # folded into the total, not just displayed among `steps`, or a
    # priced fracture would silently look free in cost comparisons.
    fracture_cost = fracture_step.cost_chaos if fracture_step is not None else 0.0
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=best.total_cost_chaos + swap_cost + fracture_cost,
        notes=[
            "Fossil combination chosen to minimize expected total cost "
            "(resonator + fossils, per attempt, times expected attempts) "
            "among every viable combination of simple fossils — not "
            "necessarily the highest-probability one.",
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
    reweight_cache: dict[tuple, list[PoolEntry]] | None = None,
    broker=None,
) -> ArchetypeResult:
    """`reweight_cache`, when given, is threaded straight through to
    `fossils.search()`/`reweight_pool()` — see `reweight_pool`'s own
    docstring. Build ONE shared cache per top-level `plan()` call and
    pass it into every `run()` call so archetype candidates that end up
    searching the identical (pool, fossil-combo) pairs don't redo that
    work from scratch."""
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")

    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool

    # A target a fossil FORCES (Hollow's Abyssal Socket) is guaranteed
    # rather than rolled, so it leaves the accepted sets entirely and
    # becomes a taken slot -- the same shape as a fracture, except it is
    # paid for on every attempt rather than once, which `search` handles
    # by pinning the fossil into every combination it prices.
    #
    # A slot with alternatives is left alone: the point of listing
    # several is that any one will do, and spending the guarantee there
    # would quietly decide it for the user (the same rule fracture and
    # essence-forcing already follow).
    forced_fossil_id: str | None = None
    forced_mod_id: str | None = None
    forced_mod_text: str | None = None
    rollable_mods = list(side.mods)
    for slot in side.mods:
        if len(slot.alternatives) != 1:
            continue
        resolved = slot.alternatives[0].resolved
        if resolved is None:
            continue
        found = forcing_fossil_for_mod(index, resolved.mod_id, base_tags)
        if found is None:
            continue
        forced_fossil_id = found[0]
        forced_mod_id = resolved.mod_id
        forced_mod_text = slot_display_text(slot)
        rollable_mods = [s for s in side.mods if s is not slot]
        break
    if forced_fossil_id is not None:
        if side.generation_type == "prefix":
            prefix_forced += 1
        else:
            suffix_forced += 1

    candidates: list[ArchetypeResult] = []

    no_fracture = _try_variant(
        index, base_tags, side, rollable_mods, prefix_pool, suffix_pool, rates, currency_names,
        prefix_forced, suffix_forced, fracture_step=None, reweight_cache=reweight_cache,
        broker=broker, forced_fossil_id=forced_fossil_id, forced_mod_text=forced_mod_text,
    )
    if no_fracture is not None:
        candidates.append(no_fracture)

    # Buy the guarantee ONCE instead of on every roll.
    #
    # Pinning the forcing fossil means paying for it on every attempt, and
    # it is by far the most expensive thing in the resonator (Hollow is
    # ~94% of a three-fossil attempt). Fracturing its modifier instead
    # makes it permanent, so the rest of the side rolls with ordinary
    # cheap fossils and the forcing fossil leaves the resonator entirely.
    # Whether that wins depends on how many rolls the remaining targets
    # need, so both are priced and the cheaper is kept.
    #
    # Only worth trying when something is actually left to roll: if the
    # forced modifier was the whole requirement, one application of the
    # forcing fossil already finishes the item and fracturing it is pure
    # overhead.
    #
    # `allow_fracture` gates it like every other fracture in the planner.
    # This route fractures via a Fractured Fossil rather than a Fracturing
    # Orb, which is why it was missed: it sits in the fossil archetype and
    # reads as "just another fossil combination", but it still consumes the
    # item's one and only fracture. Without the gate a caller that has
    # already committed the fracture elsewhere (a Delve target, via
    # `planner.split_delve`) could be handed a plan with two, and an
    # influenced item -- which cannot be fractured at all -- could be
    # handed one with any. Latent rather than live when found: the variant
    # existed unguarded but lost on cost in the reachable cases.
    if forced_fossil_id is not None and rollable_mods and allow_fracture:
        acquisition = fossil_fracture_acquisition(
            index, base_tags, forced_mod_id, rates, currency_names
        )
        if acquisition is not None:
            acq_step = PlanStep(
                description=(
                    f"Get [{forced_mod_text}] FRACTURED first: socket "
                    f"{' + '.join(acquisition.fossil_names)} into a "
                    f"{currency_names.get(acquisition.resonator_id, acquisition.resonator_id)}. "
                    f"Every roll carries the modifier, and the Fractured Fossil then fractures "
                    f"one of the item's 4-6 modifiers at random, so it lands on this one "
                    f"{acquisition.probability:.2%} of the time "
                    f"(~{acquisition.expected_attempts:.1f} tries). Once fractured it is "
                    f"permanent, so nothing below has to pay for the forcing fossil again. "
                    f"Make sure to check if it's cheaper on trade."
                ),
                probability=acquisition.probability,
                cost_chaos=acquisition.total_cost_chaos,
                unpriced=acquisition.unpriced,
                is_fracture=True,
            )
            # allow_fracture is already spent: an item holds ONE fracture.
            pre_fractured = _try_variant(
                index, base_tags, side, rollable_mods, prefix_pool, suffix_pool,
                rates, currency_names, prefix_forced, suffix_forced,
                fracture_step=acq_step, reweight_cache=reweight_cache, broker=broker,
                forced_fossil_id=None, forced_mod_text=None,
            )
            if pre_fractured is not None:
                candidates.append(pre_fractured)

    fracture = (
        try_fracture(index, base_tags, rollable_mods, own_pool, item_class, rates, currency_names)
        if allow_fracture and rollable_mods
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
            reweight_cache=reweight_cache, broker=broker,
            forced_fossil_id=forced_fossil_id, forced_mod_text=forced_mod_text,
        )
        if with_fracture is not None:
            candidates.append(with_fracture)

    if not candidates:
        return not_applicable(
            NAME, "no viable simple-fossil combination exists for this target on this base"
        )
    return min(candidates, key=lambda r: r.total_cost_chaos)
