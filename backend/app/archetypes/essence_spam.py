"""ALGORITHM_PLAN.md §5 — essence_spam: force one required mod via
essence (deterministic), then re-apply essence until any remaining
required mods also land. Optionally, ALSO fracture the lowest-weight
*other* required mod on this side first (locked, not re-rolled — cost of
acquiring the fractured base isn't priced yet).

Fracturing is NOT exclusive to essence crafting, and essence doesn't
require a fracture either — they're independent techniques that happen
to combine well (confirmed directly by the user, who'd previously seen
them conflated into one archetype). So for each essence-forceable
candidate, both variants are tried — force-only, and force-plus-fracture
(via the shared `try_fracture` helper, also used by `chaos_spam` for the
same reason) — and whichever is actually cheaper wins.

No Scouring Orb needed between applications: Wailing-tier essences and
above can be applied directly to a Rare item (they reforge it in place,
same as a Chaos Orb but with one guaranteed mod) — only the sub-Wailing
tiers (Whispering/Muttering/Weeping) are Magic-only and can't touch a
Rare item at all, so they're excluded from consideration entirely rather
than priced with a scour step that isn't needed.

Corrected per user domain knowledge (see conversation): essence-
forceability is checked directly against essences.json for *every*
required mod on this side (`essence_forcers_by_class`), not by whether a
mod's resolution happened to come from the essence track — a mod can be
reachable both by normal rerolling and by essence, and essence can still
be the better choice for a *different* mod on the same side. The fracture
target is simply the lowest-weight mod among this side's *other* required
mods (not compared to the general pool) — e.g. on a real test item, a
500-weight suffix got fractured even though nothing on that side was
literally unreachable.

If more than one required mod on the side is essence-forceable, every
candidate is tried as "the one to force" and the cheapest result wins.
"""
from __future__ import annotations

from app.archetypes.base import (
    cost_lines,
    swap_note,
    ArchetypeResult,
    PlanStep,
    SideTarget,
    TargetSlot,
    mod_display_text,
    slot_display_text,
    not_applicable,
    resist_swap_accepted_sets,
    try_fracture,
)
from app.craft_sim import exact_hit_prob, exact_joint_hit_prob
from app.currency import cost_to_chaos
from app.mod_resolver import TargetModResolution, essence_names_for_target, is_rare_applicable_essence
from app.pool import PoolEntry, expected_attempts
from app.repoe_data import RepoeIndex

NAME = "essence_spam"


def _try_candidate(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    own_pool: list[PoolEntry],
    other_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    candidate_slot: TargetSlot,
    forced_alt: TargetModResolution,
    essence_names: list[str],
    *,
    use_fracture: bool,
    crafted_forced: int = 0,
    other_forced: int = 0,
) -> ArchetypeResult:
    essence_name = essence_names[0]
    essence_id = next(
        (eid for eid, e in index.essences.items() if e.get("name") == essence_name), None
    )
    if essence_id is None:
        return not_applicable(NAME, f"couldn't find essence data for {essence_name!r}")

    # The essence's OWN result on this item_class, not necessarily
    # `candidate.resolved.mod_id` — `essence_names_for_target` (see its
    # docstring) can match a candidate to an essence that forces a
    # DIFFERENT, equal-or-better mod in the same family (e.g. the target
    # is the T1 reroll tier, but the essence's own roll is strictly
    # better and has its own distinct mod id). The essence's own `mods`
    # mapping is the authoritative source for what it actually produces.
    real_forced_mod_id = index.essences.get(essence_id, {}).get("mods", {}).get(item_class)
    # Two different things, deliberately: the essence forces one specific
    # ALTERNATIVE (so the mod id and its groups come from `forced_alt`),
    # but it satisfies the whole SLOT, so the slot is what drops out of
    # the still-to-roll list.
    forced_mod = index.mods.get(real_forced_mod_id) or index.mods[forced_alt.resolved.mod_id]
    remaining = [t for t in side.mods if t is not candidate_slot]

    # Only this side's pool loses the forced/fractured groups — those
    # mods aren't randomly re-rolled, but the OTHER side's full pool still
    # competes for the "extra" slots on this same reroll (see craft_sim.py:
    # essence "reforges like a chaos orb," rolling a total-item count and
    # splitting it by combined weight, not a per-side count).
    forced_groups = set(forced_mod.get("groups", []))
    own_pool_after_forced = [e for e in own_pool if not (set(e.groups) & forced_groups)]

    fracture = (
        try_fracture(index, base_tags, remaining, own_pool_after_forced, item_class, rates, currency_names)
        if use_fracture
        else None
    )
    still_random = fracture.remaining if fracture is not None else remaining
    reduced_own_pool = fracture.reduced_pool if fracture is not None else own_pool_after_forced

    accepted_sets, swap_cost, swap_steps = resist_swap_accepted_sets(
        index, base_tags, reduced_own_pool, still_random, rates, currency_names
    )
    if any(not s for s in accepted_sets):
        return not_applicable(
            NAME,
            "a required mod on this side isn't reachable via random rolling, "
            "essence, or fracture",
        )

    # Both the essence-FORCED mod and the fractured mod occupy a real
    # slot on this side — each consumes one slot of the normal rolled-
    # total budget and one slot of the 3-cap (craft_sim.py), same as any
    # other mod. Confirmed directly by the user: with a suffix already
    # fractured and a second suffix essence-forced, only one more suffix
    # slot remains open, not two. `crafted_forced` is the same idea for a
    # required bench-craft-only mod on this side (it'll be crafted into
    # the reroll's leftover slot afterward, so that slot can't be spent on
    # a random draw here either) — reserved by the caller, not decided here.
    #
    # `other_forced` is the same accounting for the side this archetype is
    # NOT filling: a mod already pinned over there (a bench craft reserved
    # for it, or a mod fractured on it before this foundation starts) takes
    # one of the item's slots on every reroll here too. It used to be
    # hardcoded to 0, which is why planner.py skipped essence_spam whenever
    # it had fracture-locked the other side -- and that skip is exactly what
    # made "fracture a prefix, then essence-spam the suffixes" unplannable,
    # despite being a routine way to craft.
    own_forced = (2 if fracture is not None else 1) + crafted_forced
    prefix_pool, suffix_pool, prefix_forced, suffix_forced = (
        (reduced_own_pool, other_pool, own_forced, other_forced)
        if side.generation_type == "prefix"
        else (other_pool, reduced_own_pool, other_forced, own_forced)
    )
    p = (
        exact_hit_prob(
            prefix_pool,
            suffix_pool,
            side.generation_type,
            accepted_sets,
            prefix_forced=prefix_forced,
            suffix_forced=suffix_forced,
        )
        if accepted_sets
        else 1.0
    )
    if p <= 0:
        return not_applicable(
            NAME, "remaining required mods have zero probability given essence+fracture"
        )

    attempts = expected_attempts(p)
    per_attempt_chaos, unpriced = cost_to_chaos({essence_id: 1}, rates, currency_names)
    reroll_cost = attempts * per_attempt_chaos

    steps: list[PlanStep] = []
    if fracture is not None:
        steps.append(fracture.step)
    other_names = ", ".join(slot_display_text(t) for t in still_random) or "(nothing else required)"
    steps.append(
        PlanStep(
            description=(
                f"Apply {essence_name} on the Rare item. It guarantees the "
                f"{side.generation_type} '{forced_mod.get('text', '?')}'. Repeat until "
                f"[{other_names}] also hit (p={p:.4%} per attempt, ~{attempts:.1f} attempts)."
                + swap_note(swap_steps)
            ),
            probability=p,
            cost_chaos=reroll_cost,
            cost_lines=cost_lines(rates, currency_names, [(essence_id, attempts)]),
            unpriced=unpriced,
        )
    )
    steps.extend(swap_steps)
    # fracture.step.cost_chaos can now be a real, nonzero self-fracture
    # price (see base.try_fracture) rather than always 0.0 — must be
    # folded into the total, not just displayed among `steps`, or a
    # priced fracture would silently look free in cost comparisons.
    fracture_cost = fracture.step.cost_chaos if fracture is not None else 0.0
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=reroll_cost + swap_cost + fracture_cost,
    )


def run(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    own_pool: list[PoolEntry],
    other_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    crafted_forced: int = 0,
    allow_fracture: bool = True,
    other_forced: int = 0,
) -> ArchetypeResult:
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")

    # One entry per (slot, essence-forceable ALTERNATIVE): an essence
    # forces exactly one mod, so a slot the player left open to several
    # mods offers several distinct ways to be forced.
    candidates = []
    for slot in side.mods:
        for alt in slot.alternatives:
            if alt.resolved is None:
                continue
            names = [
                n for n in essence_names_for_target(index, item_class, alt)
                if is_rare_applicable_essence(n)
            ]
            if names:
                candidates.append((slot, alt, names))
    # PREFERENCE, not a filter — deliberately weaker than `try_fracture`'s
    # rule. An essence force isn't permanent: the next essence rerolls it,
    # and forcing one alternative of an open slot just means that slot gets
    # satisfied by that alternative, which the player already said is
    # acceptable. Nothing is foreclosed, so there's no reason to discard a
    # cheaper plan. (A FRACTURE is forever, and only one target is ever
    # tried, so that one stays a hard tier in `try_fracture`.)
    #
    # Be honest about what this ordering achieves: combined with the strict
    # `<` below it only decides EXACT cost ties, and those are rare — even
    # the most symmetric case (three elemental resistances, identical mod
    # weights) has differently-priced essences (6.65 / 4.25 / 4.66c), so
    # cost decides and the ordering never binds. It binds mainly when two
    # candidates are both UNPRICED and score 0.0. In practice essence
    # forcing is therefore cheapest-wins; the ordering is here so that when
    # costs DO coincide the winner is principled rather than whatever order
    # the player happened to click mods in — the same accident that once
    # picked fracture targets by click order.
    #
    # Hard-FILTERING here (committed only) was tried and rejected: it cost a
    # real plan, 2612.62c -> 9088.38c on a Boot Blade, because the only
    # committed slot with any essence at all was a poor one to force.
    candidates.sort(key=lambda c: c[0].has_alternatives)
    if not candidates:
        return not_applicable(
            NAME, "no required mod on this side is essence-forceable on a Rare item"
        )

    fracture_options = (False, True) if allow_fracture else (False,)
    best: ArchetypeResult | None = None
    for candidate_slot, forced_alt, essence_names in candidates:
        for use_fracture in fracture_options:
            result = _try_candidate(
                index, base_tags, item_class, side, own_pool, other_pool, rates, currency_names,
                candidate_slot, forced_alt, essence_names,
                use_fracture=use_fracture, crafted_forced=crafted_forced,
                other_forced=other_forced,
            )
            if result.applicable and (best is None or result.total_cost_chaos < best.total_cost_chaos):
                best = result

    return best if best is not None else not_applicable(
        NAME, "no essence-forceable candidate on this side produced a viable plan"
    )


def _try_candidate_joint(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    other_side: SideTarget,
    own_pool: list[PoolEntry],
    other_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    candidate_slot: TargetSlot,
    forced_alt: TargetModResolution,
    essence_names: list[str],
    *,
    fracture_side: str | None,
    own_crafted_forced: int = 0,
    other_crafted_forced: int = 0,
) -> ArchetypeResult:
    """Same shape as `_try_candidate`, except EVERY required mod on
    `other_side` must ALSO land on the same reroll — see `run_joint`.

    `fracture_side`: `None` (no fracture), `"own"` (fracture one of
    `side`'s OTHER required mods — only ever viable if there IS another
    one, since the essence-forced mod itself can't also be the fracture
    target), or `"other"` (fracture one of `other_side`'s required mods
    instead). Trying `"other"` matters a lot here specifically: when
    `side` has only the one essence-forced mod (nothing left to fracture
    on its own side at all), fracturing one of `other_side`'s mods is
    still a real, often large win — it's one less mod that has to land
    on the same open roll as everything else (found via a real report:
    without this, an item needing an essence-only prefix plus 3 ordinary
    suffixes had no fracture option at all, since `side` had nothing left
    to offer `try_fracture`)."""
    essence_name = essence_names[0]
    essence_id = next(
        (eid for eid, e in index.essences.items() if e.get("name") == essence_name), None
    )
    if essence_id is None:
        return not_applicable(NAME, f"couldn't find essence data for {essence_name!r}")

    real_forced_mod_id = index.essences.get(essence_id, {}).get("mods", {}).get(item_class)
    forced_mod = index.mods.get(real_forced_mod_id) or index.mods[forced_alt.resolved.mod_id]
    remaining_own = [t for t in side.mods if t is not candidate_slot]

    forced_groups = set(forced_mod.get("groups", []))
    own_pool_after_forced = [e for e in own_pool if not (set(e.groups) & forced_groups)]

    own_fracture = (
        try_fracture(
            index, base_tags, remaining_own, own_pool_after_forced,
            item_class, rates, currency_names,
        )
        if fracture_side == "own"
        else None
    )
    other_fracture = (
        try_fracture(index, base_tags, other_side.mods, other_pool, item_class, rates, currency_names)
        if fracture_side == "other"
        else None
    )
    still_random_own = own_fracture.remaining if own_fracture is not None else remaining_own
    reduced_own_pool = own_fracture.reduced_pool if own_fracture is not None else own_pool_after_forced
    still_random_other = other_fracture.remaining if other_fracture is not None else other_side.mods
    reduced_other_pool = other_fracture.reduced_pool if other_fracture is not None else other_pool

    own_accepted, own_swap_cost, own_swap_steps = resist_swap_accepted_sets(
        index, base_tags, reduced_own_pool, still_random_own, rates, currency_names
    )
    other_accepted, other_swap_cost, other_swap_steps = resist_swap_accepted_sets(
        index, base_tags, reduced_other_pool, still_random_other, rates, currency_names
    )
    if any(not s for s in own_accepted) or any(not s for s in other_accepted):
        return not_applicable(
            NAME,
            "a required mod isn't reachable via random rolling, essence, or fracture",
        )

    own_forced = (2 if own_fracture is not None else 1) + own_crafted_forced
    other_forced = (1 if other_fracture is not None else 0) + other_crafted_forced
    prefix_pool, suffix_pool, prefix_accepted, suffix_accepted, prefix_forced, suffix_forced = (
        (reduced_own_pool, reduced_other_pool, own_accepted, other_accepted, own_forced, other_forced)
        if side.generation_type == "prefix"
        else (reduced_other_pool, reduced_own_pool, other_accepted, own_accepted, other_forced, own_forced)
    )
    p = exact_joint_hit_prob(
        prefix_pool, suffix_pool, prefix_accepted, suffix_accepted,
        prefix_forced=prefix_forced, suffix_forced=suffix_forced,
    )
    if p <= 0:
        return not_applicable(
            NAME, "target mod combination has zero probability given essence+fracture"
        )

    attempts = expected_attempts(p)
    per_attempt_chaos, unpriced = cost_to_chaos({essence_id: 1}, rates, currency_names)
    reroll_cost = attempts * per_attempt_chaos

    steps: list[PlanStep] = []
    fracture = own_fracture or other_fracture
    if fracture is not None:
        steps.append(fracture.step)
    own_names = ", ".join(slot_display_text(t) for t in still_random_own) or "(nothing else required)"
    other_names = ", ".join(slot_display_text(t) for t in still_random_other) or "(nothing required)"
    steps.append(
        PlanStep(
            description=(
                f"Apply {essence_name} on the Rare item. It guarantees the "
                f"{side.generation_type} '{forced_mod.get('text', '?')}', repeat until "
                f"[{own_names}] on the {side.generation_type}es AND [{other_names}] on the "
                f"{other_side.generation_type}es ALL hit on the same roll (p={p:.4%} per "
                f"attempt, ~{attempts:.1f} attempts expected)"
            ),
            probability=p,
            cost_chaos=reroll_cost,
            cost_lines=cost_lines(rates, currency_names, [(essence_id, attempts)]),
            unpriced=unpriced,
        )
    )
    steps.extend(own_swap_steps)
    steps.extend(other_swap_steps)
    # fracture.step.cost_chaos can now be a real, nonzero self-fracture
    # price (see base.try_fracture) rather than always 0.0 — must be
    # folded into the total, not just displayed among `steps`, or a
    # priced fracture would silently look free in cost comparisons.
    fracture_cost = fracture.step.cost_chaos if fracture is not None else 0.0
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=reroll_cost + own_swap_cost + other_swap_cost + fracture_cost,
    )


def run_joint(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    prefix_side: SideTarget,
    suffix_side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
    allow_fracture: bool = True,
) -> ArchetypeResult:
    """Force one essence-forceable mod on EITHER side, requiring every
    OTHER required mod on BOTH sides to also land on that same reroll —
    the gap `chaos_spam.run_joint`/`essence_spam.run`/a foundation+
    finishing split all leave uncovered: a real case (confirmed via a
    live plan producing zero pipelines) is one side needing an
    essence-only mod while the OTHER side ALSO has requirements —
    `chaos_spam.run_joint` can't reach an essence-only mod at all, plain
    `essence_spam.run` only ever satisfies requirements on its OWN side,
    and `eldritch_block_exalt` (the only finishing technique) can neither
    essence-force anything nor handle more than 2 mods on a side. This is
    the same "whole-item reroll" shape as `chaos_spam.run_joint`, just
    with one deterministic forced slot instead of everything random —
    mirrors that function's own signature so `planner.py` can try it the
    same way.
    """
    if not prefix_side.mods or not suffix_side.mods:
        return not_applicable(NAME, "both sides need requirements for a joint roll")

    candidates: list[tuple] = []
    for side, other_side, own_pool, other_pool, own_forced_base, other_forced_base in (
        (prefix_side, suffix_side, prefix_pool, suffix_pool, prefix_forced, suffix_forced),
        (suffix_side, prefix_side, suffix_pool, prefix_pool, suffix_forced, prefix_forced),
    ):
        # One entry per (slot, essence-forceable ALTERNATIVE) -- see run().
        for slot in side.mods:
            for t in slot.alternatives:
                if t.resolved is None:
                    continue
                names = [
                    n for n in essence_names_for_target(index, item_class, t)
                    if is_rare_applicable_essence(n)
                ]
                if not names:
                    continue
                candidates.append(
                    (side, other_side, own_pool, other_pool, slot, t, names,
                     own_forced_base, other_forced_base)
                )

    # PREFERENCE, not a filter — deliberately weaker than `try_fracture`'s
    # rule. An essence force isn't permanent: the next essence rerolls it,
    # and forcing one alternative of an open slot just means that slot gets
    # satisfied by that alternative, which the player already said is
    # acceptable. Nothing is foreclosed, so there's no reason to discard a
    # cheaper plan. (A FRACTURE is forever, and only one target is ever
    # tried, so that one stays a hard tier in `try_fracture`.)
    #
    # Be honest about what this ordering achieves: combined with the strict
    # `<` below it only decides EXACT cost ties, and those are rare — even
    # the most symmetric case (three elemental resistances, identical mod
    # weights) has differently-priced essences (6.65 / 4.25 / 4.66c), so
    # cost decides and the ordering never binds. It binds mainly when two
    # candidates are both UNPRICED and score 0.0. In practice essence
    # forcing is therefore cheapest-wins; the ordering is here so that when
    # costs DO coincide the winner is principled rather than whatever order
    # the player happened to click mods in — the same accident that once
    # picked fracture targets by click order.
    #
    # Hard-FILTERING here (committed only) was tried and rejected: it cost a
    # real plan, 2612.62c -> 9088.38c on a Boot Blade, because the only
    # committed slot with any essence at all was a poor one to force.
    candidates.sort(key=lambda c: c[4].has_alternatives)
    if not candidates:
        return not_applicable(
            NAME, "no required mod on either side is essence-forceable on a Rare item"
        )

    # "own" and "other" are both tried, not just "own" -- the essence-
    # forcing side may have nothing left to offer a fracture at all (e.g.
    # exactly one required mod total, now spent on the essence force),
    # in which case fracturing one of the OTHER side's mods instead is
    # still a real, often large win (see _try_candidate_joint's own
    # docstring) and must not be skipped just because it isn't the side
    # doing the forcing.
    fracture_options: tuple[str | None, ...] = (None, "own", "other") if allow_fracture else (None,)
    best: ArchetypeResult | None = None
    for side, other_side, own_pool, other_pool, candidate_slot, forced_alt, essence_names, own_forced_base, other_forced_base in candidates:
        for fracture_side in fracture_options:
            result = _try_candidate_joint(
                index, base_tags, item_class, side, other_side, own_pool, other_pool,
                rates, currency_names, candidate_slot, forced_alt, essence_names,
                fracture_side=fracture_side,
                own_crafted_forced=own_forced_base, other_crafted_forced=other_forced_base,
            )
            if result.applicable and (best is None or result.total_cost_chaos < best.total_cost_chaos):
                best = result

    return best if best is not None else not_applicable(
        NAME, "no essence-forceable candidate produced a viable joint plan"
    )
