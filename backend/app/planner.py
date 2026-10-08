"""ALGORITHM_PLAN.md §7 — composing archetype choices into ranked plans.

A rare item can only be crafted in two phases, never a flat combination of
independent per-side choices:

1. **Foundation** — a full-item reroll (Chaos Orb, essence) that touches
   the WHOLE item at once. There's no such thing as "chaos orb just the
   prefixes" — every foundation action risks re-randomizing anything
   already on the item (except a permanent fracture). So a pipeline has
   exactly one foundation action, and it either satisfies every required
   mod on both sides simultaneously (`chaos_spam.run_joint`) or commits
   one side to a locked state — optionally fractured, optionally
   essence-forced, independently. Fracturing isn't exclusive to essence
   crafting, and essence doesn't require a fracture either: fracturing is
   a single shared, optional precondition (`base.try_fracture`) that any
   single-side foundation technique — `chaos_spam.run` or
   `essence_spam.run` — can try alongside
   its no-fracture variant, keeping whichever's actually cheaper. Both
   leave the *other* side in an arbitrary, uncontrolled state as a side
   effect of "reforges like a chaos orb."
2. **Finishing** — an optional second phase, applied AFTER the foundation
   phase, that only ever touches the side the foundation phase didn't
   pin down. This is only safe with a *scoped* technique that can't
   disturb the already-locked side — currently just `eldritch_block_exalt`
   (Eldritch currency only touches one polarity). It is never valid to
   "finish" with another full-item reroll (chaos_spam, essence_spam
   again) — that would just undo the foundation phase.

Concretely: `chaos_spam.run_joint` (both sides at once, never fractures —
a single fracture could only ever help one of the two sides anyway) is
always tried when both sides have requirements. Separately, for each side
in turn, both `chaos_spam.run` and `essence_spam` are tried as a
single-side foundation (each internally deciding with/without fracture)
paired with `eldritch_block_exalt` finishing the other side. Only one
side ever gets a foundation action, so at most one fracture ever happens
per pipeline — no separate cross-side guard needed against fracturing
twice.

**Bench-craft-only ("crafted") required mods** are handled outside the
foundation/finishing archetypes entirely, per side: a mod resolved with
`source == "crafted"` (see mod_resolver.resolve_crafted_target_mod) isn't
something any archetype rolls for — it's always guaranteed via the
crafting bench, for a flat currency cost, occupying one real slot on its
side. Its group is excluded from that side's pool up front (so nothing
random can land a duplicate of the same group), and its slot is reserved
by passing its count as an extra "forced" slot to whichever archetype
handles the random mods on that side — same accounting as an
essence-forced or fractured mod. The bench-craft step itself is added at
the very end of the pipeline (safe regardless of which side it's on: a
foundation-side crafted mod isn't disturbed by anything that comes after
foundation, since finishing never touches that side; a finishing-side
crafted mod must come after finishing anyway, since finishing's own
chaos/annul steps would otherwise re-roll or annul it away).

bench_multimod_finish (a metamod-block alternative to
eldritch_block_exalt for non-armor items) is deferred. fossil_combo
(see app/archetypes/fossil_combo.py, wrapping app/fossils.py) is wired
in as a third single-side foundation candidate alongside chaos_spam and
essence_spam — it has no run_joint yet, so it only appears in the
per-side foundation_candidates lists below, not the both-sides-at-once
joint branch. harvest (see app/archetypes/harvest.py) is wired in the
same way, foundation-role only, for a side with 1-2 required mods. No
fracture support in harvest yet, in either role.

For a side with exactly 3 required mods, `_annul_cleanup_split_candidate`
is ALSO tried alongside the foundation candidates above (both here and
in the single-side branch below): essence-force 1 of the 3, hope a 2nd
lands on the same roll, Annul away anything extra
(`app/archetypes/annul_cleanup.py`), then bench-lock those 2 and
Harvest-reforge the 3rd into the side's remaining open slot — the two
phases are wrapped into one combined ArchetypeResult so they compose
with `_foundation_plus_eldritch` exactly like any other foundation
candidate. This is what actually wires harvest's finishing role
(`run_finishing`) into the live pipeline, matching the user's own worked
example (see the plan this was built from). Only essence_spam's
force-then-hope shape is tried as the "chase 2 together" half so far —
chaos_spam, fossil, or harvest-reforge guarantees playing that role are
real follow-ups, not this pass (see annul_cleanup.py's module
docstring).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace

from app.archetypes import (
    annul_cleanup,
    exalt_fill,
    chaos_spam,
    eldritch_block_exalt,
    essence_spam,
    fossil_combo,
    harvest,
)
from app.archetypes.base import (
    ArchetypeResult,
    FRACTURE_ATTEMPTS,
    PlanStep,
    SideTarget,
    TargetSlot,
    accepted_mod_ids_for_target,
    mod_display_text,
    multimod_step,
    not_applicable,
    slot_display_text,
    try_fracture,
    try_fracture_lock,
    unrollable_fracture_options,
)
from app.base_catalog import fossil_only_mod_ids, is_delve_drop_only, is_fossil_plannable
from app.influence import (
    DISPLAY_BY_INTERNAL,
    INFLUENCE_ORB_ID,
    INTERNAL_BY_DISPLAY,
    influence_of_mod,
    influence_tag,
    is_elevated_mod,
    is_rollable_influence_mod,
)
from app.currency import (
    ANNULMENT_ORB_ID,
    CHAOS_ORB_ID,
    FRACTURING_ORB_ID,
    cost_to_chaos,
    price_repoe_id,
)
from app.mod_resolver import TargetModResolution, essence_names_for_target, is_rare_applicable_essence
from app.archetypes.base import MULTIMOD_LIMIT
from app.craft_sim import MAX_PER_SIDE
from app.pool import build_pool
from app.archetypes import veiled as veiled_orbs
from app.unveil import is_veiled_resolution, veiled_pool
from app.repoe_data import RepoeIndex


@dataclass
class Pipeline:
    foundation: ArchetypeResult
    """The full-item-reroll phase — always present, always executed first."""
    finishing: ArchetypeResult | None
    """The optional scoped phase for whatever the foundation phase left
    uncontrolled, executed second. None if the foundation phase alone
    satisfies every requirement (or the untouched side had none)."""
    crafted_steps: list[PlanStep]
    """Deterministic bench-craft steps for any required "crafted"-source
    mods, executed last (see module docstring)."""
    total_cost_chaos: float
    foundation_side: str | None = None
    """"prefix"/"suffix" — the side the foundation phase targeted, for a
    single-side foundation technique. `None` for a joint technique
    (`chaos_spam.run_joint`) that settles BOTH sides in one pass — not
    "unknown", genuinely "both at once." Lets a frontend consumer know
    which of `resolved_mods` are already locked in once foundation's own
    steps are done, without parsing step description text."""
    finishing_side: str | None = None
    """"prefix"/"suffix" — the side the finishing phase targeted, when
    `finishing is not None`. Always the side `foundation_side` did NOT
    target (finishing only ever touches what foundation left
    uncontrolled — see this module's docstring). `None` whenever there's
    no finishing phase at all."""
    influence: str | None = None
    """Which influence this pipeline crafts the item as, as the INTERNAL
    name the data uses (`eyrie`, not `Redeemer`). `None` for a plain item.

    Stamped by `plan` on everything one `_plan_for_influence` pass
    returned, rather than threaded through all eight construction sites:
    the influence is fixed for a whole pass by construction, so one
    assignment at the boundary cannot disagree with the pipeline it
    labels the way eight hand-copied arguments could."""


def _format_bench_cost(cost: dict, currency_names: dict[str, str]) -> str | None:
    """A bench craft's price in the currency you actually hand over, e.g.
    "4x Exalted Orb". Returns None if the cost map is empty or names a
    currency this snapshot has no display name for — better to fall back
    to the chaos figure than to print a raw RePoE metadata path."""
    if not cost:
        return None
    parts = []
    for currency_id, amount in cost.items():
        name = currency_names.get(currency_id)
        if not name:
            return None
        parts.append(f"{amount}x {name}")
    return " + ".join(parts)


DELVE_ITEM_LEVEL_CAP = 83
"""Items carrying a drop-only Delve modifier come out of Azurite Mine
chests, which are capped at this item level -- so a plan that starts from
one cannot also rely on modifier tiers above it, short of recombinators."""


def _delve_steps(
    delve_mods: list[TargetModResolution],
    item_level: int,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> list[PlanStep]:
    """The precondition step for each Delve drop-only modifier.

    Nothing crafts these: the item has to be FOUND with the modifier
    already on it, and the modifier fractured so the rest of the item can
    be rerolled around it.

    Priced the same way every other non-essence-forceable fracture in
    this codebase is (see base._fracture_step): FRACTURE_ATTEMPTS
    Fracturing Orbs, because the orb takes a RANDOM modifier and a miss
    spends that item. A delve modifier can never be essence-forced, so
    that branch is the only one available. What the delve items
    themselves sell for is a market question and is deliberately not
    invented -- but the orbs are real currency with a real price, and
    leaving the whole step at zero understated these plans badly.
    """
    steps: list[PlanStep] = []
    orb_price = price_repoe_id(rates, currency_names, FRACTURING_ORB_ID)
    for m in delve_mods:
        note = ""
        if item_level > DELVE_ITEM_LEVEL_CAP:
            note = (
                f" Delve chest items cap at item level {DELVE_ITEM_LEVEL_CAP}, below the "
                f"{item_level} this plan assumes, so any tier needing a higher item level "
                "can't be on the same item without recombinators."
            )
        if orb_price is None:
            description = (
                f"Buy an item that already has '{mod_display_text(m)}' and fracture that "
                "modifier. It only drops in the Azurite Mine, so it can't be crafted on. "
                "Cost not modeled yet." + note
            )
            cost = 0.0
            unpriced = [FRACTURING_ORB_ID]
        else:
            description = (
                f"Buy items that already have '{mod_display_text(m)}' and Fracturing Orb "
                f"them until the orb takes THAT modifier (~{FRACTURE_ATTEMPTS} tries; it "
                "picks a random one, so a miss spends that item). This modifier only "
                "drops in the Azurite Mine and can't be crafted on, and pinning it is "
                "what lets everything else be rerolled around it -- it spends this "
                "item's one fracture. Priced as the orbs only; what the items themselves "
                "cost is a market question, so check trade." + note
            )
            cost = FRACTURE_ATTEMPTS * orb_price
            unpriced = []
        steps.append(
            PlanStep(
                description=description,
                probability=None,
                cost_chaos=cost,
                unpriced=unpriced,
                precondition=True,
                is_fracture=True,
                fractured_mod_text=m.resolved.text if m.resolved else None,
            )
        )
    return steps


def _crafted_steps_and_cost(
    index: RepoeIndex,
    item_class: str,
    crafted_mods: list[TargetModResolution],
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> tuple[list[PlanStep], float]:
    steps: list[PlanStep] = []
    total = 0.0
    for m in crafted_mods:
        mod_id = m.resolved.mod_id
        option = next(
            (
                o
                for o in index.bench_options_by_class.get(item_class, [])
                if o["actions"].get("add_explicit_mod") == mod_id
            ),
            None,
        )
        if option is None:
            steps.append(
                PlanStep(
                    description=(
                        f"Bench-craft '{mod_display_text(m)}'. Cost not modeled "
                        "(no matching bench option found)."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
            continue
        cost_chaos, unpriced = cost_to_chaos(option["cost"], rates, currency_names)
        # Shown INSTEAD of the chaos/divine figure -- a bench craft has a
        # fixed price list, and "4x Exalted Orb" is what you actually hand
        # over. `cost_chaos` still feeds the plan total and the ranking.
        cost_display = _format_bench_cost(option["cost"], currency_names)
        total += cost_chaos
        steps.append(
            PlanStep(
                description=f"Bench-craft '{mod_display_text(m)}' at the crafting bench",
                probability=None,
                cost_chaos=cost_chaos,
                cost_display=cost_display,
                unpriced=unpriced,
            )
        )
    return steps, total


def _foundation_plus_eldritch(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    foundation: ArchetypeResult,
    other_side: SideTarget,
    other_pool,
    other_crafted_forced: int,
    disable_fracture: bool,
    rates: dict[str, float],
    currency_names: dict[str, str],
    foundation_side_filled: int = 0,
    influenced: bool = False,
) -> tuple[ArchetypeResult, ArchetypeResult | None] | None:
    """Pairs an already-computed foundation result (essence_spam or
    chaos_spam) with eldritch_block_exalt finishing the other side, if
    that side has requirements — shared by every foundation technique
    that locks one side and leaves the other uncontrolled.

    The one fracture an item can ever have isn't always best spent on the
    foundation side — finishing is only allowed to try its own fracture
    when foundation didn't already use it (checked via the `is_fracture`
    flag on foundation's steps, the same signal main.py's title uses —
    deliberately NOT the more general `precondition` flag, which
    `harvest.run_finishing`'s bench-lock step also sets for an unrelated
    reason; a real bug from conflating the two once `annul_cleanup`'s
    combined foundation result started folding harvest's steps in)."""
    if not foundation.applicable:
        return None
    if not other_side.mods:
        return foundation, None
    foundation_used_fracture = any(s.is_fracture for s in foundation.steps)
    finishing = eldritch_block_exalt.run(
        index, base_tags, item_class, other_side, other_pool, rates, currency_names,
        crafted_forced=other_crafted_forced,
        influenced=influenced,
        allow_fracture=(not disable_fracture) and not foundation_used_fracture,
        # From eldritch's point of view the FOUNDATION side is "the other
        # side". Pass how many of its slots are guaranteed occupied, so it
        # only substitutes a cheaper plain Exalted Orb when that side is
        # genuinely full and the orb has nowhere else to land.
        other_side_filled=foundation_side_filled,
    )
    if not finishing.applicable:
        return None
    return foundation, finishing


def _other_side_fracture(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    other_side: SideTarget,
    other_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> list[tuple[PlanStep, list[PoolEntry], list[TargetSlot]]]:
    """Spend the item's one fracture on the side the FOUNDATION won't
    touch: (the fracture step, that side's pool with the fractured mod's
    group removed, the mods still left to obtain there).

    Nothing about a fracture cares how many mods the side needs -- it
    pins one mod permanently and the rest are obtained normally around
    it, which is why an item can end up with three natural prefixes and
    three natural suffixes. This used to be gated to sides needing
    EXACTLY one mod (`try_fracture_lock`, where the fracture alone
    finishes the side), which quietly forced every plan for a 2-mod
    finishing side to spend its fracture on the foundation side instead.
    On a user's 5-mod Amethyst Ring that was the difference between
    10211 div and 2265 div: unable to fracture the elemental-damage
    prefix, the finishing had to land BOTH prefixes on one reforge, at
    ~3758 metamod re-crafts.

    The one-mod case still routes through `try_fracture_lock`, which
    picks purely by which alternative is cheapest to obtain fractured --
    correct there, since no rolling follows it.

    Returns a LIST because there is more than one sensible answer. The
    rarity-ranked pick is one; an UNROLLABLE required mod here (an
    essence-only one, which has no spawn weight to rank) is another, and
    which wins is a cost question, not a ranking question -- locking the
    essence mod frees the side from needing that essence on every single
    attempt, but so does simply buying the essence every time, and the
    essence's price decides. Both are handed back and priced end to end.
    """
    if len(other_side.mods) == 1:
        lock = try_fracture_lock(index, item_class, other_side, rates, currency_names)
        if lock is None:
            return []
        reduced = [e for e in other_pool if not (set(e.groups) & lock.excluded_groups)]
        return [(lock.step, reduced, [])]
    options: list[tuple[PlanStep, list[PoolEntry], list[TargetSlot]]] = []
    fracture = try_fracture(
        index, base_tags, other_side.mods, other_pool, item_class, rates, currency_names
    )
    if fracture is not None:
        options.append((fracture.step, fracture.reduced_pool, list(fracture.remaining)))
    for alt in unrollable_fracture_options(
        index, base_tags, other_side.mods, other_pool, item_class, rates, currency_names
    ):
        options.append((alt.step, alt.reduced_pool, list(alt.remaining)))
    return options


def _influences_offering(index: RepoeIndex, mod: dict) -> set[str]:
    """Every influence that offers a modifier with this one's exact text.

    Nine of the 69 influence modifiers available on a pair of boots are
    byte-identical across two influences -- "Unaffected by Burning Ground"
    is both `ImmuneToBurningGroundUber1` (Shaper) and
    `UnaffectedByBurningGroundInfluence1` (Warlord), same family, same
    text. The resolver has to pick one, and picking by table order made
    the answer depend on nothing but the order of `INFLUENCE_ORDER`, which
    silently chose a 142c orb over a 474c one (or the reverse) for an
    identical stat.

    So the alternatives are recovered here by text, and the caller decides
    between them properly rather than arbitrarily.
    """
    text, family = mod.get("text"), mod.get("type")
    return {
        infl
        for candidate in index.mods_by_type.get(family, [])
        for other in (index.mods[candidate],)
        if other.get("text") == text
        and is_rollable_influence_mod(other)
        and (infl := influence_of_mod(other)) is not None
    }


def _retarget_to_influence(
    index: RepoeIndex, target: TargetModResolution, influence: str
) -> TargetModResolution:
    """`target` pointed at `influence`'s own version of the same stat.

    A no-op for anything that is not a rollable influence target, and for
    one that already belongs to `influence`. Otherwise it finds the mod in
    the same family with identical text under the requested influence and
    swaps it in, leaving the rest of the resolution alone -- the raw text,
    the tier ladders and the displayed name are all unchanged, because from
    the user's point of view it is the same stat.
    """
    if target.resolved is None:
        return target
    mod = index.mods.get(target.resolved.mod_id)
    if mod is None or not is_rollable_influence_mod(mod):
        return target
    if influence_of_mod(mod) == influence:
        return target
    swap = next(
        (
            index.mods[mid]
            for mid in index.mods_by_type.get(mod.get("type"), [])
            if index.mods[mid].get("text") == mod.get("text")
            and is_rollable_influence_mod(index.mods[mid])
            and influence_of_mod(index.mods[mid]) == influence
        ),
        None,
    )
    if swap is None:
        return target
    return replace(
        target, resolved=replace(target.resolved, mod_id=swap["id"], name=swap["name"])
    )


def _target_influence_candidates(
    index: RepoeIndex, resolved_mods: list[TargetModResolution]
) -> list[str]:
    """Which influences could satisfy every influence target at once.

    Inferred, not declared: an influence-exclusive modifier can only sit on
    an item of that influence, so selecting one settles the question. Two
    rules, both per the user:

    1. **Disambiguate against the other influence targets.** Each target
       contributes the set of influences that offer its exact stat, and the
       item must satisfy all of them, so the answer is the INTERSECTION. A
       second target that only exists as Warlord therefore pins an
       ambiguous "Unaffected by Burning Ground" to Warlord for free.
    2. **Otherwise let cost decide.** When more than one survives, `plan`
       runs the whole thing once per candidate and ranks the results
       together. Deliberately not a cheaper-orb heuristic: the influenced
       POOL differs per influence too, so it dilutes the other targets'
       odds by different amounts, and orb price alone can invert the real
       total. This session has already seen a rarity heuristic invert.

    Empty means the targets demand two influences at once, which no item
    can carry -- `slot_validation_errors` reports that.

    Only ROLLABLE influence mods count. The 256 carrying an influence affix
    name with no spawn weight anywhere are refused as targets instead,
    since influencing the item would not make them obtainable either.
    """
    candidates: set[str] | None = None
    for m in resolved_mods:
        if m.resolved is None:
            continue
        mod = index.mods.get(m.resolved.mod_id)
        if mod is None or not is_rollable_influence_mod(mod):
            continue
        offering = _influences_offering(index, mod)
        candidates = offering if candidates is None else (candidates & offering)
    if not candidates:
        return []
    # Sorted for determinism: the fossil broker's two-phase flow replays
    # this enumeration and the job ids must line up across both passes.
    return sorted(candidates)


def _influenced_base_step(
    influence: str,
    item_class: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> PlanStep:
    """Getting the item influenced in the first place, priced by the ORB.

    Two routes, and only one of them can honestly be costed:

    * Buy a base that already carries the influence. Market price has no
      reliable signal here (per the user: it would need a live trade-site
      lookup, which there is no API for), so it is surfaced as advice --
      the same treatment `_fracture_step` gives a traded fractured base.
    * Apply an influence Exalted Orb to a plain rare. This IS priceable,
      and it is exactly one orb: the orb works on any item with no
      influence yet, and the influence it confers survives every later
      modification -- scouring included -- so whatever the foundation
      technique does to the mods afterwards, the influence stays. The
      random modifier the orb adds needs no annul, because the foundation
      reroll wipes it anyway.

    So the step is priced at the orb, which is a genuine upper bound on
    what influence should cost, and the trade route is mentioned as the
    thing to check against it. That keeps the plan's total honest instead
    of leaving the whole precondition unpriced and reading as free.
    """
    display = DISPLAY_BY_INTERNAL[influence]
    orb_id = INFLUENCE_ORB_ID[influence]
    orb_name = currency_names.get(orb_id, f"{display}'s Exalted Orb")
    cost, unpriced = cost_to_chaos({orb_id: 1}, rates, currency_names)
    return PlanStep(
        description=(
            f"Get the item {display}-influenced. Cheapest reliable way: take a plain rare "
            f"{item_class} and apply one {orb_name}. The influence it grants survives "
            f"everything below (even a Scouring Orb), and the random {display} modifier it "
            f"adds is wiped by the reroll anyway, so it costs exactly one orb. A base that "
            f"already has the influence also works and may be cheaper -- make sure to check "
            f"if it's cheaper on trade. Either way the item can no longer be fractured, and "
            f"eldritch currency will not work on it."
        ),
        probability=None,
        cost_chaos=cost,
        cost_lines=[{"label": orb_name, "count": 1.0, "unit_chaos": cost}] if cost > 0 else [],
        unpriced=unpriced,
        precondition=True,
        is_influence_acquisition=True,
    )


def _scaled_with_total(
    steps: list[PlanStep], factor: float
) -> tuple[list[PlanStep], float]:
    """`_scale_for_restarts` plus the total the scaled steps actually sum
    to. Callers used to multiply their own running total by the same
    factor, which stopped matching the moment fracture steps were exempted
    from scaling -- deriving the total from the steps makes that class of
    drift impossible."""
    scaled = _scale_for_restarts(steps, factor)
    return scaled, sum(st.cost_chaos for st in scaled)


def _scale_for_restarts(steps: list[PlanStep], factor: float) -> list[PlanStep]:
    """Every step's cost multiplied by `factor`, EXCEPT fracture steps.

    A restart means the craft went wrong and has to be redone, so each
    repeated step's expected cost is its one-run cost times the expected
    number of runs. Scaling the steps rather than only the total also
    keeps the displayed costs summing to the total, which is the
    invariant the plan UI relies on.

    A fracture is the exception, and it is not a detail: a fractured
    modifier is permanent and cannot be removed by anything -- an Orb of
    Annulment cannot take it, a reforge cannot reroll it. So the item you
    fractured survives every restart and you never buy or fracture
    another one. Scaling those steps too (as this used to) charged a
    fresh fractured base for every retry, which on a Delve plan meant
    re-buying an item that was still sitting in your stash.

    Attempt counts inside the DESCRIPTIONS stay per-run: "~6 reforges" is
    what one run takes, and that is the number to act on while crafting.
    The `cost_lines` breakdown is the opposite: it sits next to the
    step's scaled price and has to add up to it, so its counts scale too.
    Leaving them unscaled made a step read "8.71 div" over a breakdown
    totalling 4.17 div -- caught the moment the breakdown was first shown.

    Those two conventions put two different counts in one step, which
    reads as a contradiction unless the step says so: a user hit exactly
    that, reading "~69.2 applications" directly above "376 x Deafening
    Essence of Anger". So a step that shows a breakdown gets one sentence
    reconciling them. The step text cannot say this for itself -- the
    archetype builds it long before any finishing technique is paired
    with it, and the repeat factor is a property of that pairing.
    """
    if factor == 1.0:
        return list(steps)

    reconcile = (
        f" The breakdown below counts ~{factor:.1f}x that, because a later step can "
        f"destroy this work and force the whole plan to repeat."
    )

    def scaled(st: PlanStep) -> PlanStep:
        return replace(
            st,
            cost_chaos=st.cost_chaos * factor,
            cost_lines=[{**line, "count": line["count"] * factor} for line in st.cost_lines],
            # Only where a count is actually on screen to disagree with.
            description=st.description + reconcile if st.cost_lines else st.description,
        )

    return [st if st.is_fracture else scaled(st) for st in steps]


def _foundation_plus_harvest_lock(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    foundation: ArchetypeResult,
    foundation_side: SideTarget,
    other_side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    other_crafted_forced: int,
    rates: dict[str, float],
    currency_names: dict[str, str],
    eldritch_annul_cost: float | None = None,
) -> tuple[ArchetypeResult, ArchetypeResult | None] | None:
    """Pairs a foundation with harvest's OTHER-side-locked finish: bench
    "Cannot Be Changed" on the side the foundation just completed, then
    Harvest-reforge the remaining side until its mods land.

    The sibling of `_foundation_plus_eldritch`, and the technique players
    reach for first on bases eldritch currency can't touch at all (rings,
    amulets, belts, jewellery, weapons -- see
    eldritch_block_exalt.ELDRITCH_CRAFTABLE_CLASSES). Before this, such a
    side could only be "finished" by fracturing it, which requires it to
    hold exactly one mod; found via a user's real Amethyst Ring whose
    cheapest quoted plan was fracturing the life prefix.

    Harvest's other finishing role (`harvest.run_finishing`) is the
    mirror case and is NOT interchangeable: there the locked side is the
    one being filled. See that function's docstring.
    """
    if not foundation.applicable:
        return None
    if not other_side.mods:
        return foundation, None
    finishing = harvest.run_finishing_other_locked(
        index, base_tags, item_class, other_side, list(foundation_side.mods),
        prefix_pool, suffix_pool, rates, currency_names,
        own_crafted_forced=other_crafted_forced,
        eldritch_annul_cost=eldritch_annul_cost,
    )
    if not finishing.applicable:
        return None
    return foundation, finishing


# One name per rolling technique rather than a single shared one: both
# are computed anyway, and reporting only the winner left the ranked list
# looking like the other had never been tried (a real "why isn't harvest
# reforge considered for this too?" from the user, when it had been and
# had lost by 18%).
ANY_TWO_NAMES = {
    "chaos_spam": "chaos_any_two",
    "harvest": "harvest_any_two",
}


def _chaos_any_two(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int,
    suffix_forced: int,
) -> tuple[float, float, tuple[float, float, float], float] | None:
    """(P(any 2 of 3 land), P(all 3 land), the three pair probabilities,
    cost per roll) for Chaos Orb spam.

    The chaos_spam counterpart of `harvest.any_two_roll`, and simpler
    because a Chaos Orb has no category to choose: every roll costs the
    same orb, so the three pair probabilities are directly comparable and
    combine with the same inclusion-exclusion.
    """
    if len(side.mods) != 3:
        return None
    per_roll, unpriced = cost_to_chaos({CHAOS_ORB_ID: 1}, rates, currency_names)
    if unpriced:
        return None

    def probability_of(targets: list[TargetSlot]) -> float | None:
        got = chaos_spam.run(
            index, base_tags, item_class, SideTarget(side.generation_type, targets),
            prefix_pool, suffix_pool, rates, currency_names,
            prefix_forced=prefix_forced, suffix_forced=suffix_forced,
            allow_fracture=False,
        )
        if not got.applicable or got.steps[0].probability is None:
            return None
        return got.steps[0].probability

    pair_probs: list[float] = []
    for i in range(3):
        p = probability_of([m for j, m in enumerate(side.mods) if j != i])
        if p is None:
            return None
        pair_probs.append(p)
    p_all = probability_of(list(side.mods)) or 0.0
    p_any_two = sum(pair_probs) - 2.0 * p_all
    if p_any_two <= 0:
        return None
    return p_any_two, p_all, (pair_probs[0], pair_probs[1], pair_probs[2]), per_roll


ROLL_ANNUL_NAMES = {
    "chaos_spam": "chaos_annul_finish",
    "harvest": "harvest_annul_finish",
}


def _any_two_candidates(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_crafted_forced: int,
    suffix_crafted_forced: int,
    eldritch_annul_cost: float | None = None,
) -> list[ArchetypeResult]:
    """Roll until ANY 2 of the side's 3 mods land, then bench-lock and
    reforge for whichever one is missing.

    The adaptive form of `_roll_annul_finish_candidates`, which commits
    up front to chasing one particular pair. A player doesn't: they roll,
    look at what stuck, and reforge for the gap. Three winning
    combinations count instead of one, and the finishing step is chosen
    after the fact, weighted by how often each mod is the one missing.
    Sometimes all three land and there is no finishing step at all.

    Deliberately fracture-free: a fractured mod is present from the first
    roll, so "any 2 of 3" collapses to "1 of the remaining 2" -- a
    different shape, and the fixed-pair candidates already cover the
    fractured case. Both are offered and ranked against each other.
    """
    if len(side.mods) != 3:
        return []

    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return []

    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    other_pool = suffix_pool if side.generation_type == "prefix" else prefix_pool
    own_forced = (
        prefix_crafted_forced if side.generation_type == "prefix" else suffix_crafted_forced
    )
    other_forced = (
        suffix_crafted_forced if side.generation_type == "prefix" else prefix_crafted_forced
    )

    rolls: list[tuple[str, float, float, tuple[float, float, float], float, list[PlanStep], str]] = []
    chaos = _chaos_any_two(
        index, base_tags, item_class, side, prefix_pool, suffix_pool, rates, currency_names,
        prefix_crafted_forced, suffix_crafted_forced,
    )
    if chaos is not None:
        p_any, p_all, p_pair, per_attempt = chaos
        rolls.append((
            ANY_TWO_NAMES["chaos_spam"], p_any, p_all, p_pair, per_attempt, [],
            f"Chaos Orb spam the {side.generation_type}es",
        ))
    harv = harvest.any_two_roll(
        index, base_tags, side, prefix_pool, suffix_pool, rates, currency_names,
        prefix_forced=prefix_crafted_forced, suffix_forced=suffix_crafted_forced,
    )
    if harv is not None:
        rolls.append((
            ANY_TWO_NAMES["harvest"], harv.p_any_two, harv.p_all_three, harv.p_pair,
            harv.per_attempt_cost, list(harv.swap_steps),
            f"Harvest-reforge the {side.generation_type}es, guaranteeing a {harv.category} modifier",
        ))

    out: list[ArchetypeResult] = []
    for name, p_any, p_all, p_pair, per_attempt, swap_steps, roll_text in rolls:
        attempts = 1.0 / p_any
        roll_cost = attempts * per_attempt

        p_excess, e_annuls, p_annul_restart = harvest.excess_annul_cleanup(
            own_pool, other_pool,
            own_forced=own_forced, other_forced=other_forced,
            protected_count=2,
        )

        # Which mod is missing is only known AFTER the roll lands, so the
        # finishing cost is the average over the three cases, weighted by
        # how often each is the gap. A run where all three landed skips
        # finishing entirely, which is why p_all contributes nothing.
        finish_cost = 0.0
        finish_restart = 0.0
        finish_steps: list[PlanStep] = []
        missing_shares: list[tuple[float, str]] = []
        viable = True
        for i, mod in enumerate(side.mods):
            share = (p_pair[i] - p_all) / p_any
            if share <= 0:
                continue
            keep = [m for j, m in enumerate(side.mods) if j != i]
            finish = harvest.run_finishing(
                index, base_tags, item_class, SideTarget(side.generation_type, [mod]), keep,
                prefix_pool, suffix_pool, rates, currency_names,
                other_prefix_forced=(
                    prefix_crafted_forced if side.generation_type == "suffix" else 0
                ),
                other_suffix_forced=(
                    suffix_crafted_forced if side.generation_type == "prefix" else 0
                ),
        eldritch_annul_cost=eldritch_annul_cost,
    )
            if not finish.applicable:
                viable = False
                break
            finish_cost += share * finish.total_cost_chaos
            finish_restart += share * finish.restart_probability
            missing_shares.append(
                (share, slot_display_text(mod).replace(chr(10), " / "))
            )
            if not finish_steps:
                finish_steps = list(finish.steps)
        if not viable or not missing_shares:
            continue

        p_restart = 1.0 - (1.0 - p_annul_restart) * (1.0 - finish_restart)
        if p_restart >= 1.0:
            continue
        repeats = 1.0 / (1.0 - p_restart)

        breakdown = ", ".join(f"{sh:.0%} {txt[:44]}" for sh, txt in sorted(missing_shares, reverse=True))
        steps: list[PlanStep] = [PlanStep(
            description=(
                f"{roll_text} until ANY 2 of the 3 land, whichever they turn out to be "
                f"(p={p_any:.4%} per roll, ~{attempts:.1f} rolls expected). "
                f"All 3 land together {p_all / p_any:.1%} of the time, finishing the side "
                f"outright. Otherwise the one still missing is: {breakdown}."
            ),
            probability=p_any,
            cost_chaos=roll_cost,
        )]
        steps.extend(swap_steps)
        if p_excess > 0 and e_annuls > 0:
            steps.append(PlanStep(
                description=(
                    f"A junk {side.generation_type} lands in the third slot {p_excess:.0%} of "
                    f"the time; Orb of Annulment it away (~{e_annuls:.1f} when it happens). It "
                    f"removes a RANDOM modifier, so {p_annul_restart:.0%} of the time it takes "
                    "one you wanted and you roll again."
                ),
                probability=None,
                cost_chaos=p_excess * e_annuls * annul_cost,
            ))
        # Shown for the most likely gap; the cost is the weighted average
        # across all three, since which one it is isn't known in advance.
        for st in finish_steps:
            steps.append(st)
        shown_finish = sum(st.cost_chaos for st in finish_steps)
        if shown_finish > 0:
            scale = finish_cost / shown_finish
            steps[-len(finish_steps):] = [
                replace(st, cost_chaos=st.cost_chaos * scale) for st in finish_steps
            ]

        # See the same note in `_roll_annul_finish_candidates`: the step
        # texts carry per-run counts while the costs are per-total.
        scaled_steps, scaled_total = _scaled_with_total(steps, repeats)
        notes = [
            "Which modifier the bench-locked reforge chases is decided after the roll, "
            "so its cost here is the average over the three possibilities, weighted by "
            "how often each is the one missing.",
        ]
        if repeats > 1.05:
            notes.append(
                f"Counts in the earlier steps are per attempt. The whole sequence runs about "
                f"{repeats:.1f}x on average once restarts are counted -- the costs shown "
                f"already include that, the counts do not."
            )
        out.append(ArchetypeResult(
            name=name,
            applicable=True,
            reason=None,
            steps=scaled_steps,
            total_cost_chaos=scaled_total,
            notes=notes,
        ))
    return out


def _roll_annul_finish_candidates(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_crafted_forced: int,
    suffix_crafted_forced: int,
    allow_fracture: bool,
    eldritch_annul_cost: float | None = None,
) -> list[ArchetypeResult]:
    """The non-essence sibling of `_annul_cleanup_split_candidate`: roll
    for 2 of this side's 3 mods, Annul away the junk that landed in the
    third slot, then bench-lock those 2 and Harvest-reforge the last one
    in.

    `annul_cleanup.run` can only chase 2 mods when an ESSENCE guarantees
    one of them, so a side whose mods no essence can force had to be
    rolled for in full -- all 3 landing on one roll. On a user's Amethyst
    Ring (chaos res + any elemental res + attack speed, none
    essence-forceable on a ring) that was 1733 div for the side, against
    ~10 div for rolling 2 and reforging the third.

    The rolling half is whichever of chaos_spam/harvest is cheaper, each
    already exact for "these 2 mods on this side" and each able to spend
    the item's fracture on one of them. What was missing is only the
    middle step: pricing the Annulment that clears the junk third mod,
    and the chance it takes one of the 2 you were keeping instead. That
    comes from `harvest.excess_annul_cleanup`.

    Every choice of which mod to defer is tried; they differ by orders of
    magnitude (deferring the rarest leaves the easiest pair to roll).
    """
    if len(side.mods) != 3:
        return []

    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return []

    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    other_pool = suffix_pool if side.generation_type == "prefix" else prefix_pool
    own_forced = (
        prefix_crafted_forced if side.generation_type == "prefix" else suffix_crafted_forced
    )
    other_forced = (
        suffix_crafted_forced if side.generation_type == "prefix" else prefix_crafted_forced
    )

    best_by_technique: dict[str, ArchetypeResult] = {}
    for deferred in side.mods:
        pair = [m for m in side.mods if m is not deferred]
        pair_side = SideTarget(side.generation_type, pair)

        rolls = [
            chaos_spam.run(
                index, base_tags, item_class, pair_side, prefix_pool, suffix_pool,
                rates, currency_names,
                prefix_forced=prefix_crafted_forced, suffix_forced=suffix_crafted_forced,
                allow_fracture=allow_fracture,
            ),
            harvest.run(
                index, base_tags, item_class, pair_side, prefix_pool, suffix_pool,
                rates, currency_names,
                prefix_forced=prefix_crafted_forced, suffix_forced=suffix_crafted_forced,
                allow_fracture=allow_fracture,
            ),
        ]
        # Both rolling techniques are kept, not just the winner: they
        # trade places depending on which mod is deferred (on a real
        # ring, chaos spam won the best split by 18% while harvest won
        # the other two), and reporting only one made the loser look
        # untried.
        for roll in rolls:
            if not roll.applicable:
                continue

            # A fractured mod of the pair is permanent, so it is not at
            # risk from the cleanup Annulment and needs no protecting.
            fractured_in_pair = sum(1 for st in roll.steps if st.is_fracture)
            p_excess, e_annuls, p_annul_restart = harvest.excess_annul_cleanup(
                own_pool, other_pool,
                own_forced=own_forced + fractured_in_pair,
                other_forced=other_forced,
                protected_count=len(pair) - fractured_in_pair,
                immune_count=fractured_in_pair,
            )

            finish = harvest.run_finishing(
                index, base_tags, item_class, SideTarget(side.generation_type, [deferred]), pair,
                prefix_pool, suffix_pool, rates, currency_names,
                immune_own=fractured_in_pair,
                other_prefix_forced=(
                    prefix_crafted_forced if side.generation_type == "suffix" else 0
                ),
                other_suffix_forced=(
                    suffix_crafted_forced if side.generation_type == "prefix" else 0
                ),
        eldritch_annul_cost=eldritch_annul_cost,
    )
            if not finish.applicable:
                continue

            # Either the cleanup Annulment or the finishing reforge can
            # wreck the work and send you back to the roll, so the whole
            # thing repeats 1/(1-p) times.
            p_restart = 1.0 - (1.0 - p_annul_restart) * (1.0 - finish.restart_probability)
            if p_restart >= 1.0:
                continue
            repeats = 1.0 / (1.0 - p_restart)

            steps = list(roll.steps)
            if p_excess > 0 and e_annuls > 0:
                steps.append(PlanStep(
                    description=(
                        f"A junk {side.generation_type} lands in the third slot "
                        f"{p_excess:.0%} of the time; Orb of Annulment it away to free the "
                        f"slot (~{e_annuls:.1f} when it happens). It removes a RANDOM "
                        f"modifier, so {p_annul_restart:.0%} of the time it takes one of the "
                        "two you wanted and you roll again."
                    ),
                    probability=None,
                    cost_chaos=p_excess * e_annuls * annul_cost,
                ))
            steps.extend(finish.steps)

            # The roll step's text was written by the archetype BEFORE
            # `_scaled_with_total` multiplied its cost, so its "~N rolls"
            # is the PER-RUN count while the cost charges the per-total
            # one. Same mismatch `harvest.run` fixed for itself via
            # `display_attempts`; here the counts live inside the
            # archetype's own f-strings, so the multiplier is stated
            # instead of rewritten. It matters most for Chaos Orb spam:
            # a Chaos Orb is exactly 1c, so the cost IS the application
            # count, and a plan reading "~693 rolls" while charging
            # 7,634c is quietly describing 7,634 applications.
            restart_note = (
                f"Counts in the earlier steps are per attempt. The cleanup Annulment or the "
                f"finishing reforge can undo the work, so the whole sequence runs about "
                f"{repeats:.1f}x on average -- the costs shown already include that, the "
                f"counts do not."
            ) if repeats > 1.05 else None
            scaled_steps, scaled_total = _scaled_with_total(steps, repeats)
            name = ROLL_ANNUL_NAMES[roll.name]
            combined = ArchetypeResult(
                name=name,
                applicable=True,
                reason=None,
                steps=scaled_steps,
                total_cost_chaos=scaled_total,
                notes=list(roll.notes) + list(finish.notes)
                + ([restart_note] if restart_note else []),
            )
            prior = best_by_technique.get(name)
            if prior is None or combined.total_cost_chaos < prior.total_cost_chaos:
                best_by_technique[name] = combined

    return list(best_by_technique.values())


def _annul_cleanup_split_candidate(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    prefix_pool,
    suffix_pool,
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_crafted_forced: int,
    suffix_crafted_forced: int,
    allow_fracture: bool = False,
    eldritch_annul_cost: float | None = None,
) -> ArchetypeResult:
    """A side with exactly 3 required mods, split into "essence-force 1
    and hope a 2nd lands on the same roll, Annul away any excess"
    (`annul_cleanup.run`) plus "bench-lock those 2 and Harvest-reforge
    the 3rd into the remaining open slot" (`harvest.run_finishing`) —
    matches the user's own worked example. Wraps both phases into ONE
    ArchetypeResult so it drops into this module's existing per-side
    foundation_candidates lists exactly like any other foundation
    technique, and pairs with eldritch_block_exalt finishing the OTHER
    side via the same `_foundation_plus_eldritch` every other candidate
    already goes through.

    Only essence_spam's own force-then-hope shape is tried here as the
    "chase 2 together" half — chaos_spam or a fossil/harvest-reforge
    guarantee as that half are real follow-ups (annul_cleanup.py's
    module docstring), not this pass. No fracture support in this split
    either, matching harvest.run/run_finishing's own current scope.

    Which of the 3 required mods gets deferred to the Harvest-reforge
    half is tried for ALL THREE, not just whichever has the lowest raw
    spawn weight — a mod's own random-roll weight has nothing to do with
    how competitive its Harvest reforge CATEGORY is (harvest.py's own
    "guaranteed slot draws from the WHOLE item's category-tagged pool"
    model means a broad category like "Attack" competes against far more
    mods than a narrow one like "Critical"). Found via a real report:
    with 3 required mods tied on weight, `min()`'s tie-break silently
    picked whichever happened to be first in `side.mods` — itself just
    UI click order — deferring an "Attack"-tagged mod (~1/80 per attempt)
    instead of a "Critical"-tagged one (~1/6) purely by accident of
    selection order, an ~11x cost difference for no principled reason.
    """
    NAME = "annul_cleanup"
    if len(side.mods) != 3:
        return not_applicable(NAME, "needs exactly 3 required mods on this side")

    own_crafted_forced = (
        prefix_crafted_forced if side.generation_type == "prefix" else suffix_crafted_forced
    )

    best: ArchetypeResult | None = None
    for deferred in side.mods:
        remaining_two = [t for t in side.mods if t is not deferred]
        split_side = SideTarget(side.generation_type, remaining_two)

        # One entry per (slot, essence-forceable ALTERNATIVE): the essence
        # forces one specific mod, but satisfies the whole slot.
        forceable_candidates = []
        for slot in remaining_two:
            for alt in slot.alternatives:
                if alt.resolved is None:
                    continue
                names = [
                    n for n in essence_names_for_target(index, item_class, alt)
                    if is_rare_applicable_essence(n)
                ]
                if names:
                    forceable_candidates.append((slot, alt, names))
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
        forceable_candidates.sort(key=lambda c: c[0].has_alternatives)
        if not forceable_candidates:
            continue

        for forced_slot, forced_alt, essence_names in forceable_candidates:
            essence_id = next(
                (eid for eid, e in index.essences.items() if e.get("name") == essence_names[0]),
                None,
            )
            if essence_id is None:
                continue
            # The essence's OWN result on this item_class, not necessarily
            # `forced_alt.resolved.mod_id` -- see
            # mod_resolver.essence_names_for_target's docstring: the essence
            # found can force a different, equal-or-better mod in the same
            # family than what `forced_alt` originally resolved to.
            real_forced_mod_id = index.essences.get(essence_id, {}).get("mods", {}).get(item_class)
            if real_forced_mod_id is None:
                continue
            own_forced = own_crafted_forced + 1  # +1: the essence's own forced slot
            prefix_forced, suffix_forced = (
                (own_forced, suffix_crafted_forced)
                if side.generation_type == "prefix"
                else (prefix_crafted_forced, own_forced)
            )
            annul_result = annul_cleanup.run(
                index, base_tags, split_side, remaining_two, prefix_pool, suffix_pool, rates,
                currency_names, essence_id, real_forced_mod_id, forced_slot,
                prefix_forced=prefix_forced, suffix_forced=suffix_forced,
            )
            if not annul_result.applicable:
                continue

            deferred_side = SideTarget(side.generation_type, [deferred])

            # Variant: FRACTURE the third mod instead of bench-locking and
            # reforging for it. A fracture is acquired up front, so that
            # mod is simply present from the first roll onward -- it costs
            # one of this side's slots during the essence phase (hence the
            # extra forced slot and the pool reduction) but removes the
            # whole lock-and-reforge phase, along with its ~2 divine per
            # attempt and its chance of stranding the item.
            #
            # This is the only sense in which the bench-locked finish can
            # "use a fracture": a Fracturing Orb hits a RANDOM modifier,
            # so you can never choose to fracture the last mod at the end.
            fracture = (
                try_fracture_lock(index, item_class, deferred_side, rates, currency_names)
                if allow_fracture
                else None
            )
            if fracture is not None:
                own_pool_here = (
                    prefix_pool if side.generation_type == "prefix" else suffix_pool
                )
                reduced_own = [
                    e for e in own_pool_here
                    if not (set(e.groups) & fracture.excluded_groups)
                ]
                f_prefix_pool, f_suffix_pool = (
                    (reduced_own, suffix_pool)
                    if side.generation_type == "prefix"
                    else (prefix_pool, reduced_own)
                )
                f_prefix_forced, f_suffix_forced = (
                    (prefix_forced + 1, suffix_forced)
                    if side.generation_type == "prefix"
                    else (prefix_forced, suffix_forced + 1)
                )
                fractured_annul = annul_cleanup.run(
                    index, base_tags, split_side, remaining_two, f_prefix_pool, f_suffix_pool,
                    rates, currency_names, essence_id, real_forced_mod_id, forced_slot,
                    prefix_forced=f_prefix_forced, suffix_forced=f_suffix_forced,
                )
                if fractured_annul.applicable:
                    candidate = ArchetypeResult(
                        name=NAME,
                        applicable=True,
                        reason=None,
                        steps=[fracture.step, *fractured_annul.steps],
                        total_cost_chaos=(
                            fracture.step.cost_chaos + fractured_annul.total_cost_chaos
                        ),
                        notes=list(fractured_annul.notes),
                    )
                    if best is None or candidate.total_cost_chaos < best.total_cost_chaos:
                        best = candidate

            finishing_result = harvest.run_finishing(
                index, base_tags, item_class, deferred_side, remaining_two, prefix_pool, suffix_pool,
                rates, currency_names,
                other_prefix_forced=prefix_crafted_forced, other_suffix_forced=suffix_crafted_forced,
        eldritch_annul_cost=eldritch_annul_cost,
    )
            if not finishing_result.applicable:
                continue

            # The harvest finish can strand the item and force an
            # Annulment that destroys one of the essence-landed mods (see
            # harvest._dead_end). Its own total is the cost of ONE run, so
            # the whole pipeline -- annul_cleanup's essence work included,
            # since that is what gets destroyed -- repeats 1/(1-p) times.
            restart_p = finishing_result.restart_probability
            if restart_p >= 1.0:
                continue
            repeats = 1.0 / (1.0 - restart_p)
            one_run = annul_result.total_cost_chaos + finishing_result.total_cost_chaos
            notes = list(annul_result.notes) + list(finishing_result.notes)
            if restart_p > 0:
                notes.append(
                    f"Includes a {restart_p:.0%} chance the finishing reforge strands the "
                    "item and the Annulment needed to free a slot takes one of the "
                    f"modifiers you already landed; cost is scaled by 1/(1-{restart_p:.2f}) "
                    "to cover starting over."
                )
            combined_steps, combined_total = _scaled_with_total(
                list(annul_result.steps) + list(finishing_result.steps), repeats
            )
            combined = ArchetypeResult(
                name=NAME,
                applicable=True,
                reason=None,
                steps=combined_steps,
                total_cost_chaos=combined_total,
                notes=notes,
            )
            if best is None or combined.total_cost_chaos < best.total_cost_chaos:
                best = combined

    return best if best is not None else not_applicable(
        NAME, "no essence-forceable candidate produced a viable split plan"
    )


def slot_validation_errors(
    resolved_mods: list[TargetModResolution],
    slot_ids: list[int] | None,
    index: RepoeIndex | None = None,
    base_item: str | None = None,
    item_level: int | None = None,
) -> list[str]:
    """Slot groupings this planner refuses to model, with the reason.

    Both rejections are deliberate: each describes a request that LOOKS
    answerable but whose number would be silently wrong, and a wrong
    number is worse than a refusal.

    1. **A slot mixing bench-crafted and random alternatives.** A crafted
       mod is guaranteed for a fixed price, so "roll it OR craft it" is a
       comparison between two TECHNIQUES, not a wider set of things to
       roll. Modelling it as a union is also numerically wrong: crafted
       mods never enter `build_pool`, so they contribute zero weight and
       the slot would price as if the crafted option didn't exist. The
       real feature this gestures at — "consider bench-crafting any target
       instead of rolling it" — applies to every target, not just OR
       slots, and belongs in its own pass.

    2. **Two slots sharing an accepted mod** (e.g. "Life OR ES" and
       "Armour OR ES"). The exact engine assumes one landed mod satisfies
       at most one slot: `craft_sim`'s per-group `accepted_total` would
       exceed the group's own weight, its `p_miss` would clamp at zero,
       and the branch probabilities for that group would sum above 1.
       Monte Carlo instead lets one mod satisfy both, so the two models
       disagree by ~7.6x on this shape. Expressing "any 2 of these 3"
       needs the engine to COUNT satisfied slots rather than match them
       one-to-one — a real feature, not a validation tweak.
    """
    errors: list[str] = []

    # VEILED modifiers. Each refusal here replaces a case that used to
    # resolve cleanly and then produce zero pipelines with no message at
    # all -- the failure this whole feature exists to kill, so silence is
    # never an acceptable outcome below.
    if index is not None:
        veiled = [m for m in resolved_mods if is_veiled_resolution(m)]
        if veiled:
            # Counted by SLOT, not by modifier: three boots movement-speed
            # hybrids listed as alternatives for one requirement is the
            # GOOD case (it is what takes the unveil from 31% to 94%), and
            # must not trip a "more than one" rule.
            veiled_slots = {
                sid for m, sid in zip(resolved_mods, slot_ids or [])
                if is_veiled_resolution(m) and sid is not None
            }
            distinct = len(veiled_slots) if slot_ids else len(veiled)
            if distinct > 1:
                errors.append(
                    f"{distinct} separate veiled modifiers were asked for. An item "
                    "carries at most ONE veiled modifier at a time, a fractured one "
                    "included, so only one requirement can come from unveiling. "
                    "Several alternatives for the SAME requirement are fine."
                )
            if base_item is not None:
                level = item_level if item_level is not None else 100
                pools = veiled_pool(index, base_item, level)
                for m in veiled:
                    side = m.generation_type or ""
                    reachable = {
                        v.mod_id for v in pools.get(side, ())
                    }
                    if m.resolved is not None and m.resolved.mod_id not in reachable:
                        text = (m.resolved.text or m.raw_text).split(chr(10))[0]
                        errors.append(
                            f"'{text}' is a veiled modifier that cannot be offered on "
                            f"{base_item}, so no Veiled orb can produce it here."
                        )
            # Capacity, counted in SLOTS because alternatives share one.
            # Without this each archetype declines for its own reason and
            # we are back to an empty list with nothing to show the user.
            for side in ("prefix", "suffix"):
                if not any(
                    is_veiled_resolution(m) and m.generation_type == side
                    for m in veiled
                ):
                    continue
                if slot_ids:
                    used = len({
                        sid for m, sid in zip(resolved_mods, slot_ids)
                        if m.generation_type == side and sid is not None
                    })
                else:
                    used = sum(1 for m in resolved_mods if m.generation_type == side)
                if used > MAX_PER_SIDE:
                    errors.append(
                        f"The {side} side asks for {used} modifiers including a veiled "
                        f"one, and an item has only {MAX_PER_SIDE} per side."
                    )

            # Shapes no veiled technique can build YET. Narrow on
            # purpose: it shrinks as stages land, and anything it does
            # not catch had better produce a real plan, because the
            # alternative is the zero-pipelines-no-message failure this
            # whole feature exists to kill.
            if not errors:
                v_side = veiled[0].generation_type
                o_side = "suffix" if v_side == "prefix" else "prefix"
                same_side_rollables = [
                    m for m in resolved_mods
                    if m.generation_type == v_side
                    and not is_veiled_resolution(m)
                    and (m.resolved is None or m.resolved.source != "crafted")
                ]
                other_side_count = sum(
                    1 for m in resolved_mods if m.generation_type == o_side
                )
                if same_side_rollables and len(same_side_rollables) != MAX_PER_SIDE - 1:
                    errors.append(
                        f"A veiled modifier alongside {len(same_side_rollables)} rolled "
                        f"{v_side}(es) is not modelled yet: the built case is exactly "
                        f"{MAX_PER_SIDE - 1} rolled plus the veiled one, which leaves it "
                        "the single open slot to land in."
                    )
                elif same_side_rollables:
                    pass  # stage 4 handles this
                elif other_side_count < MAX_PER_SIDE:
                    errors.append(
                        f"A Veiled Exalted Orb can only be aimed when the other side is "
                        f"full, so the added modifier has nowhere else to land. Ask for "
                        f"{MAX_PER_SIDE} {o_side}es (you have {other_side_count}), or "
                        "wait for the Veiled Chaos Orb route."
                    )

    # MULTIMOD. An item carries one bench craft, or three with "Can have
    # up to 3 Crafted Modifiers" -- and multimod counts as one of those
    # three itself, so it buys two more, not three.
    if index is not None:
        crafted = [
            m for m in resolved_mods
            if m.resolved is not None and m.resolved.source == "crafted"
        ]
        if len(crafted) > MULTIMOD_LIMIT:
            errors.append(
                f"{len(crafted)} bench-crafted modifiers were asked for. An item can "
                f"hold {MULTIMOD_LIMIT} at most, and only with 'Can have up to 3 Crafted "
                "Modifiers' (which is itself one of the three)."
            )
        elif len(crafted) > 1:
            # Multimod is a SUFFIX, so it is the suffix side that has to
            # find room for it however the crafts themselves are split.
            suffix_slots = len({
                sid for m, sid in zip(resolved_mods, slot_ids or [])
                if m.generation_type == "suffix" and sid is not None
            }) if slot_ids else sum(
                1 for m in resolved_mods if m.generation_type == "suffix"
            )
            if suffix_slots + 1 > MAX_PER_SIDE:
                errors.append(
                    f"More than one bench craft needs 'Can have up to 3 Crafted "
                    f"Modifiers', which is a suffix -- but the suffix side already asks "
                    f"for {suffix_slots} modifiers and an item has {MAX_PER_SIDE}."
                )

    # At most one Delve drop-only modifier per item. Each has to arrive on
    # a found item and be pinned with a fracture, and an item can only
    # ever hold one fracture -- so a second one could never be kept while
    # the rest of the item is rerolled.
    if index is not None:
        delve = [
            m for m in resolved_mods
            if m.resolved is not None and is_delve_drop_only(index, m.resolved.mod_id)
        ]
        if len(delve) > 1:
            names = ", ".join(f"'{mod_display_text(m)}'" for m in delve)
            errors.append(
                f"{len(delve)} Delve drop-only modifiers selected ({names}), but an item "
                "can only have one. They can't be crafted on, so each needs to be found "
                "already on an item and pinned with a fracture, and an item only ever "
                "gets one fracture."
            )

        # A fossil-only mod the fossil search cannot aim at. Refused here
        # rather than left to return zero pipelines, which would read as
        # "too expensive to be worth listing" instead of "not modelled".
        unreachable = [
            m for m in resolved_mods
            if m.resolved is not None
            and m.resolved.mod_id in fossil_only_mod_ids(index)
            and not is_fossil_plannable(index, m.resolved.mod_id)
        ]
        for m in unreachable:
            errors.append(
                f"'{mod_display_text(m)}' only exists while a fossil is socketed, and it "
                "comes from a fossil this planner can't aim at yet: that fossil forces the "
                "modifier outright instead of adding it to the roll pool, which is outside "
                "the weight model the fossil search uses."
            )

        # --- influence ---
        #
        # Three refusals, all of the same kind as the two above: a request
        # that LOOKS answerable but whose plan would describe something the
        # game or this planner cannot do.
        influence_targets: list[tuple[TargetModResolution, str]] = []
        for m in resolved_mods:
            if m.resolved is None:
                continue
            mod = index.mods.get(m.resolved.mod_id)
            if mod is None:
                continue
            if is_elevated_mod(mod):
                errors.append(
                    f"'{mod_display_text(m)}' is an ELEVATED modifier. Those come from an "
                    "Orb of Dominance, which isn't modelled yet, so there is no honest "
                    "plan for one. (It resolves at all only because such mods carry no "
                    "spawn weight and fall through to the text-match catch-all.)"
                )
                continue
            what = influence_of_mod(mod)
            if what is None:
                continue
            if not is_rollable_influence_mod(mod):
                errors.append(
                    f"'{mod_display_text(m)}' carries the "
                    f"{DISPLAY_BY_INTERNAL[what]} influence affix name but has no spawn "
                    "weight on any base, so no amount of rolling on an influenced item "
                    "produces it. Whatever mechanic grants it isn't modelled."
                )
                continue
            influence_targets.append((m, what))

        # Refuse on the INTERSECTION, not on which influence each target
        # happened to resolve to. Nine of the influence mods on a pair of
        # boots exist identically under two influences, so two targets can
        # resolve to different influences and still be perfectly craftable
        # as a third that offers both -- "Unaffected by Burning Ground"
        # (Shaper or Warlord) plus "chance to Avoid being Stunned" (Elder
        # or Warlord) is a Warlord item. Comparing resolved influences
        # refused exactly that case.
        if influence_targets and not _target_influence_candidates(index, resolved_mods):
            listed = ", ".join(
                f"'{mod_display_text(m)}'" for m, _what in influence_targets
            )
            errors.append(
                f"No single influence offers all of {listed}. An item can only carry one "
                "influence at a time, and two influences need an Awakener's Orb, which "
                "isn't modelled."
            )
        if influence_targets and delve:
            errors.append(
                f"'{mod_display_text(influence_targets[0][0])}' needs the item to be "
                f"influenced, and '{mod_display_text(delve[0])}' is a Delve drop-only "
                "modifier that has to be pinned with a fracture. An influenced item "
                "cannot be fractured and a fractured item cannot be given influence, so "
                "these two can never share an item."
            )

    if slot_ids is None:
        return errors

    by_slot: dict[int, list[TargetModResolution]] = {}
    for m, sid in zip(resolved_mods, slot_ids):
        if sid is not None:
            by_slot.setdefault(sid, []).append(m)

    for sid, alternatives in by_slot.items():
        if len(alternatives) < 2:
            continue
        # Three-way, not two: a veiled modifier is no more "another thing
        # that can roll" than a bench craft is. It carries zero spawn
        # weight, so a slot mixing one with rollables would price as if
        # the veiled alternative did not exist.
        def _kind(a: TargetModResolution) -> str:
            if is_veiled_resolution(a):
                return "unveiled"
            if a.resolved is not None and a.resolved.source == "crafted":
                return "crafted"
            return "random"

        kinds = {_kind(a) for a in alternatives}
        if len(kinds) > 1:
            # Ordered so the sentence reads naturally, not alphabetically:
            # "mixes randomly-rolled ones with an unveiled mod" is the
            # right way round, and sorted() gave the reverse.
            order = ["random", "crafted", "unveiled"]
            named = {
                "random": "randomly-rolled mods",
                "crafted": "a bench-crafted mod",
                "unveiled": "an unveiled mod",
            }
            listed = [named[k] for k in order if k in kinds]
            errors.append(
                f"Slot {sid} mixes " + " with ".join(listed)
                + ". Unveiling and bench crafting are guaranteed alternatives to "
                "rolling, not more things that can roll, so give each its own slot."
            )
        sides = {a.generation_type for a in alternatives if a.generation_type}
        if len(sides) > 1:
            errors.append(
                f"Slot {sid} mixes prefixes and suffixes. Alternatives for one slot "
                "must all be on the same side."
            )

    accepted_by_slot = {
        sid: set().union(*(accepted_mod_ids_for_target(a) for a in alts))
        for sid, alts in by_slot.items()
    }
    seen: list[tuple[int, set[str]]] = []
    for sid, accepted in accepted_by_slot.items():
        for other_sid, other in seen:
            shared = accepted & other
            if shared:
                errors.append(
                    f"Slots {other_sid} and {sid} both accept the same modifier "
                    f"({len(shared)} shared). A single rolled mod can't satisfy two "
                    "separate requirements, and 'any 2 of these 3' isn't supported yet."
                )
        seen.append((sid, accepted))

    # Two separate requirements drawn from the same mod GROUP describe an
    # item that cannot exist — a group is a mutual-exclusion set, so an
    # item carries at most one mod from it. craft_sim already returns 0 for
    # this (the group is removed once drawn, killing the second target),
    # but eldritch_block_exalt's simulator keys its `wanted` map by group
    # and would silently drop one of the two targets instead. Rejecting it
    # here keeps that unreachable and gives the player a real message
    # rather than a mysteriously impossible plan.
    groups_by_slot: dict[int, set[str]] = {}
    for sid, alts in by_slot.items():
        gs: set[str] = set()
        for a in alts:
            gs |= set(a.groups or [])
        groups_by_slot[sid] = gs
    seen_groups: list[tuple[int, set[str]]] = []
    for sid, gs in groups_by_slot.items():
        for other_sid, other in seen_groups:
            if gs & other:
                errors.append(
                    f"Slots {other_sid} and {sid} both need a modifier from the same "
                    f"group ({', '.join(sorted(gs & other))}). An item can only ever have "
                    "one modifier from a group, so both can never be on it at once."
                )
        seen_groups.append((sid, gs))
    return errors


def _plan_for_influence(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    item_level: int,
    resolved_mods: list[TargetModResolution],
    rates: dict[str, float],
    currency_names: dict[str, str],
    excluded_mod_tags: frozenset[str] = frozenset(),
    include_fossils: bool = False,
    fossil_broker=None,
    slot_ids: list[int] | None = None,
    influence: str | None = None,
) -> list[Pipeline]:
    """`include_fossils` gates the single most expensive thing this
    module does, by a wide margin: measured on a real request,
    `plan()` takes ~22.5s with fossil_combo and ~0.09s without it — a
    256x difference, i.e. fossil search is not *most* of the planner's
    cost, it's essentially all of it (every other archetype and every
    pipeline permutation combined runs in under a tenth of a second).
    Server-side pruning of that search was investigated and rejected on
    measured evidence (see the fossil_search_pruning_rejected memory), so
    it's opt-in instead: default plans return effectively instantly, and
    callers that actually want fossil pipelines ask for them explicitly.

    `fossil_broker` (app/fossil_jobs.FossilSearchBroker) optionally
    intercepts the fossil search so it can run off-server entirely — see
    that module's docstring. `None` keeps the search inline, which is
    what every existing caller gets.
    """
    # Temporary diagnostic toggle (not a real crafting rule) — set
    # DISABLE_FRACTURE=1 to see costs as if fracturing were never an
    # option at all: every foundation technique is forced to its
    # no-fracture variant.
    # FIRST, before anything derives side lists or slots from these:
    # swap each influence target onto THIS influence's own version of the
    # stat. The resolver had to pick one mod id and an identical stat
    # exists under several influences, so planning as Warlord while still
    # holding Shaper's `ImmuneToBurningGroundUber1` asks the Warlord pool
    # for a mod it does not contain -- which yields no pipelines at all
    # rather than the Warlord craft. Doing it after `split_crafted` was
    # exactly that bug: the swap never reached the slots.
    if influence is not None:
        resolved_mods = [
            _retarget_to_influence(index, m, influence) for m in resolved_mods
        ]

    disable_fracture = os.environ.get("DISABLE_FRACTURE") == "1"

    def split_crafted(
        mods: list[TargetModResolution],
    ) -> tuple[list[TargetModResolution], list[TargetModResolution]]:
        random_mods = [
            m for m in mods if m.resolved is None or m.resolved.source != "crafted"
        ]
        crafted_mods = [
            m for m in mods if m.resolved is not None and m.resolved.source == "crafted"
        ]
        return random_mods, crafted_mods

    def split_delve(
        mods: list[TargetModResolution],
    ) -> tuple[list[TargetModResolution], list[TargetModResolution]]:
        """Delve drop-only mods out of the rollable ones.

        Nothing can craft one onto an item, so it isn't a target any
        archetype can chase: it's a PRECONDITION. You find an item that
        already has it, fracture the mod to pin it, and craft the rest
        around it -- which is why it behaves here like a crafted mod
        (a reserved slot and a fixed step) rather than like a target,
        and why it spends the item's one fracture.
        """
        delve = [
            m for m in mods
            if m.resolved is not None and is_delve_drop_only(index, m.resolved.mod_id)
        ]
        rest = [m for m in mods if m not in delve]
        return rest, delve

    def split_veiled(
        mods: list[TargetModResolution],
    ) -> tuple[list[TargetModResolution], list[TargetModResolution]]:
        """Veiled modifiers out of the rollable ones.

        A veiled modifier cannot be ROLLED by anything: it lives in
        RePoE's `unveiled` domain, so `build_pool` never sees it and its
        spawn weight is zero on every tag. The only source is a Veiled
        Chaos Orb or a Veiled Exalted Orb, whose math is an OFFER model
        (see app/unveil.py), not a weight model.

        So it is split out rather than flagged in place, deliberately
        unlike the fossil-only mods at `:1760` below. Those stay in
        `side.mods` because a fossil-only mod is still rolled, consumed
        through the ordinary `accepted_mod_ids_for_slot` path, and
        excluding the other techniques is a matter of substituting
        `not_applicable` at each call site. A veiled modifier is consumed
        by nothing, so leaving it in would mean teaching every archetype
        to ignore it -- and any one of them missed reports a confidently
        wrong zero instead of declining. Splitting excludes them all
        structurally, with no call site to forget.

        Like a bench craft, this reserves a slot without shrinking the
        pool: the modifier is not on the item while you roll, so its
        group must stay rollable (see `:1636` below for the general
        rule).
        """
        veiled = [m for m in mods if is_veiled_resolution(m)]
        rest = [m for m in mods if m not in veiled]
        return rest, veiled

    prefix_mods, prefix_crafted = split_crafted(
        [m for m in resolved_mods if m.generation_type == "prefix"]
    )
    suffix_mods, suffix_crafted = split_crafted(
        [m for m in resolved_mods if m.generation_type == "suffix"]
    )
    prefix_mods, prefix_delve = split_delve(prefix_mods)
    suffix_mods, suffix_delve = split_delve(suffix_mods)
    prefix_mods, prefix_veiled = split_veiled(prefix_mods)
    suffix_mods, suffix_veiled = split_veiled(suffix_mods)
    veiled_mods = prefix_veiled + suffix_veiled
    delve_mods = prefix_delve + suffix_delve
    # A fractured delve mod IS the item's one fracture, so no technique
    # may spend another one.
    if delve_mods:
        disable_fracture = True

    # INFLUENCE, inferred rather than declared: if any target is an
    # influence-exclusive modifier then the item has to carry that
    # influence, so there is nothing for the caller to choose. Two hard
    # in-game rules follow, and neither is a cost:
    #
    #  * An influenced item cannot be FRACTURED, and a fractured item
    #    cannot be given influence -- so the ban holds whichever way the
    #    influence was obtained. It rides the existing `disable_fracture`
    #    rather than a new flag, which is what makes it reach all four
    #    fracture helpers and their seven call sites at once.
    #  * An influenced item cannot take ELDRITCH currency, which needs a
    #    real parameter because `eldritch_block_exalt.run` owns its own
    #    applicability check.
    #
    # Everything else stays available: chaos, essences, harvest, fossils,
    # bench crafts, annulments, exalts. On the items tested this is still
    # a large subtraction -- 94% of the pipelines for a real 6-mod body
    # armour used one or the other -- so influenced plans are legitimately
    # sparser and dearer than un-influenced ones, not comparable on cost.
    if influence is not None:
        disable_fracture = True
        # Eligibility is a synthesized tag; see influence.py on why it
        # cannot be read off the base. Everything downstream --
        # `build_pool`, `effective_spawn_weight`, `generation_weights` --
        # then works unchanged.
        base_tags = base_tags | {influence_tag(item_class, influence)}

    prefix_pool = build_pool(index, base_tags, item_level, "prefix", excluded_mod_tags)
    suffix_pool = build_pool(index, base_tags, item_level, "suffix", excluded_mod_tags)

    def exclude_groups(pool, crafted_mods):
        groups: set[str] = set()
        for m in crafted_mods:
            groups.update(m.groups or [])
        return [e for e in pool if not (set(e.groups) & groups)] if groups else pool

    # ONLY the delve mods. A delve target is bought already on the item and
    # fractured, so it occupies its slot and eats its group from the very
    # first roll onward -- excluding it is simply true.
    #
    # A BENCH CRAFT is the opposite and used to be lumped in here: it goes
    # on at the END, so while you are rolling it is not on the item and
    # its group is still in the pool, competing like anything else.
    # Excluding it made every share on that side bigger than it really is
    # and made every plan with a crafted target look cheaper than it is.
    # Per the user, stated as a general rule: a modifier that does not
    # exist on the item yet must not shrink the pool until it does.
    #
    # The slot it will need is still reserved (`crafted_forced`) -- that
    # part was always right, and is separate from what can roll.
    #
    # Known residue: if a roll DOES land in the crafted mod's group, the
    # bench craft becomes impossible and the item needs an annul. No
    # archetype checks for that yet, so such a roll is counted as ordinary
    # junk. That understates the cost, but by far less than pretending the
    # group cannot roll at all. `exalt_fill` is the one technique that
    # sidesteps it entirely, by crafting the bench modifier EARLY so it
    # really is on the item (and really does block its group) while the
    # slamming happens.
    prefix_pool = exclude_groups(prefix_pool, prefix_delve)
    suffix_pool = exclude_groups(suffix_pool, suffix_delve)

    # Group the required random mods into slots. `slot_ids` is parallel to
    # `resolved_mods`: mods sharing an id are ALTERNATIVES for one slot
    # ("T1 max Life OR T1 Energy Shield" — either satisfies it, and it
    # occupies one of the item's 3-per-side slots either way). `None`, or
    # an id of `None`, means "its own slot", which is what every caller
    # did before slots existed.
    #
    # Crafted mods are deliberately NOT grouped — they never reach an
    # archetype's accepted-set math, they're deterministic bench steps
    # plus a reserved slot count (see prefix_crafted_forced below), and a
    # slot mixing crafted with random alternatives is rejected upstream
    # (see `slot_validation_errors`).
    slot_id_by_mod: dict[int, int | None] = {}
    if slot_ids is not None:
        for m, sid in zip(resolved_mods, slot_ids):
            slot_id_by_mod[id(m)] = sid

    def build_slots(mods: list[TargetModResolution]) -> list[TargetSlot]:
        """Slots in first-appearance order; later alternatives join the
        slot their id already opened."""
        out: list[TargetSlot] = []
        position_of_slot: dict[int, int] = {}
        for m in mods:
            sid = slot_id_by_mod.get(id(m))
            if sid is not None and sid in position_of_slot:
                out[position_of_slot[sid]].alternatives.append(m)
                continue
            if sid is not None:
                position_of_slot[sid] = len(out)
            out.append(TargetSlot([m]))
        return out

    prefix_side = SideTarget("prefix", build_slots(prefix_mods))
    suffix_side = SideTarget("suffix", build_slots(suffix_mods))
    # All three kinds reserve a slot for the whole craft; the archetypes
    # only need the COUNT, not which kind it was. A veiled modifier
    # belongs here for the same reason a bench craft does: it arrives at
    # the end, so it owes a slot without shrinking the pool -- note it is
    # deliberately absent from the `exclude_groups` calls above, unlike
    # the delve mods, which ARE on the item from the first roll.
    #
    # Veiled reserves ONE slot however many modifiers are listed: several
    # veiled modifiers on a side are ALTERNATIVES for a single slot, and
    # `slot_validation_errors` has already refused a second veiled slot.
    # Counting them individually reserved 3 slots for the boots
    # movement-speed OR-slot and made every archetype decline on capacity.
    prefix_crafted_forced = (
        len(prefix_crafted) + len(prefix_delve) + (1 if prefix_veiled else 0)
    )
    suffix_crafted_forced = (
        len(suffix_crafted) + len(suffix_delve) + (1 if suffix_veiled else 0)
    )

    # Shared across every fossil_combo.run() call this plan() makes (see
    # fossils.reweight_pool's own docstring) — multiple archetype
    # candidates end up searching the identical (pool, fossil-combo)
    # pairs (e.g. the same side searched once paired with
    # eldritch_block_exalt and once paired with a fracture-lock), and
    # fossil reweighting is by far the most expensive part of the whole
    # planner (profiled: ~88% of total plan() time on a real case) — a
    # fresh dict per plan() call, never persisted beyond it, so there's
    # no cross-request memory growth or staleness risk.
    fossil_reweight_cache: dict[tuple, list] = {}

    # An Eldritch Orb of Annulment only touches one polarity, so it needs
    # no "Cannot Be Changed" metamod to keep it off the side you already
    # finished -- worth far more than its higher sticker price, since the
    # metamod is two divine every application. Gated exactly as
    # eldritch_block_exalt gates itself: the four armour classes, and
    # never on an item carrying one of the six influences (user's rule).
    _eldritch_annul_chaos, _eldritch_annul_unpriced = cost_to_chaos(
        {eldritch_block_exalt.ELDRITCH_ANNULMENT_ORB_ID: 1}, rates, currency_names
    )
    eldritch_annul_price = (
        None
        if _eldritch_annul_unpriced
        or item_class not in eldritch_block_exalt.ELDRITCH_CRAFTABLE_CLASSES
        or influence is not None
        else _eldritch_annul_chaos
    )

    prefix_crafted_steps, prefix_crafted_cost = _crafted_steps_and_cost(
        index, item_class, prefix_crafted, rates, currency_names
    )
    suffix_crafted_steps, suffix_crafted_cost = _crafted_steps_and_cost(
        index, item_class, suffix_crafted, rates, currency_names
    )
    # Prepended, not appended: acquiring the fractured base is where the
    # craft STARTS, and `crafted_steps` is what every pipeline carries.
    delve_steps = _delve_steps(delve_mods, item_level, rates, currency_names)
    # Prepended alongside the delve steps and for the same reason: this is
    # where the craft STARTS, not something done to a finished item.
    influence_steps = (
        [_influenced_base_step(influence, item_class, rates, currency_names)]
        if influence
        else []
    )
    # MULTIMOD. An item carries ONE bench craft; wanting more needs "Can
    # have up to 3 Crafted Modifiers", which is itself a crafted SUFFIX.
    # Decided once here at the ITEM level rather than inside the per-side
    # `_crafted_steps_and_cost`, because the limit is a property of the
    # item, not of either side.
    #
    # Gated on n > 1, so the overwhelming majority of requests -- one
    # bench craft or none -- are untouched.
    n_crafted = len(prefix_crafted) + len(suffix_crafted)
    multimod_steps: list[PlanStep] = []
    if n_crafted > 1:
        mm = multimod_step(index, item_class, rates, currency_names)
        if mm is None:
            # Nothing can craft this item as specified. An empty list beats
            # a plan that silently drops one of the bench crafts.
            return []
        mm_step, _mm_cost = mm
        multimod_steps = [mm_step]
        # Reserved for the whole craft, like any other bench craft. THIS
        # is the one line of this feature that can change an existing
        # plan, and it can only tighten: a request for 3 rolled suffixes
        # plus 2 bench crafts correctly becomes impossible.
        suffix_crafted_forced += 1

    all_crafted_steps = (
        influence_steps + delve_steps + multimod_steps
        + prefix_crafted_steps + suffix_crafted_steps
    )
    # Derived from the STEPS for the delve and influence preconditions
    # rather than tracked separately, because tracking them separately is
    # how a step's displayed cost and the pipeline total drift apart -- the
    # influence orb was briefly shown at 142c on its own step while the
    # total said 44.8c, having been added to `all_crafted_steps` but not
    # here.
    all_crafted_cost = (
        prefix_crafted_cost
        + suffix_crafted_cost
        + sum(st.cost_chaos for st in delve_steps)
        + sum(st.cost_chaos for st in influence_steps)
        + sum(st.cost_chaos for st in multimod_steps)
    )

    # A fossil-only mod is absent from `build_pool` entirely: it is
    # rollable ONLY while its fossil sits in the resonator. So every
    # technique that gets there by rerolling the ordinary pool -- chaos,
    # essence, harvest, annul-cleanup, eldritch -- is not merely a worse
    # bet for it, it cannot produce the item at all, and any number those
    # archetypes report for such a target is fiction. Measured before this
    # gate existed: "+1 to Level of Socketed Dexterity Gems" on boots
    # returned two non-fossil pipelines at ~2700c.
    #
    # So when one is targeted, the FOUNDATION must be the fossil craft,
    # and it must be the side the fossil mod is on -- the other side is
    # settled afterwards, by ordinary finishing, which is fine because it
    # holds no fossil-only mod (the orderings that would put one there are
    # skipped below).
    fossil_only_ids = fossil_only_mod_ids(index)
    fossil_only_targets = [
        m for m in resolved_mods
        if m.resolved is not None and m.resolved.mod_id in fossil_only_ids
    ]
    only_fossil = bool(fossil_only_targets)
    if only_fossil and not include_fossils:
        # Not an error: the caller asked for a plan that excludes the one
        # technique that could produce this. The frontend forces the flag
        # on and locks it, so reaching here means a direct API call.
        return []
    fossil_only_sides = {m.generation_type for m in fossil_only_targets}

    pipelines: list[Pipeline] = []

    # The UNION, not the rollable lists alone: a side holding nothing but
    # a veiled target reads as empty after `split_veiled`, and would fall
    # into the single-side branch below, which never pairs a finishing
    # technique -- silently dropping the veiled target. Routing it here
    # instead gives `other_side` no rollable mods, so all three existing
    # finishers decline on their own ("nothing left to finish on that
    # side") and only the veiled finisher survives.
    has_prefix_work = bool(prefix_mods) or bool(prefix_veiled)
    has_suffix_work = bool(suffix_mods) or bool(suffix_veiled)
    if has_prefix_work and has_suffix_work:
        # Both joint archetypes reroll the whole item against the
        # ordinary pool, so neither can ever land a fossil-only mod.
        joint = chaos_spam.run_joint(
            index, base_tags, prefix_side, suffix_side, prefix_pool, suffix_pool, rates, currency_names,
            prefix_forced=prefix_crafted_forced, suffix_forced=suffix_crafted_forced,
        ) if not only_fossil else not_applicable(
            "chaos_spam_joint", "a fossil-only modifier cannot be rolled without its fossil"
        )
        if joint.applicable:
            pipelines.append(
                Pipeline(
                    foundation=joint,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=joint.total_cost_chaos + all_crafted_cost,
                    foundation_side=None,  # joint settles both sides at once
                    finishing_side=None,
                )
            )

        # Covers the gap plain chaos_spam.run_joint can't: an essence-only
        # mod on one side (unreachable via any random-roll technique)
        # while the OTHER side ALSO has requirements no finishing
        # technique can pick up (eldritch_block_exalt can't essence-force
        # anything, and only supports 1-2 mods per side) — confirmed via
        # a real item that produced zero pipelines without this.
        essence_joint = essence_spam.run_joint(
            index, base_tags, item_class, prefix_side, suffix_side, prefix_pool, suffix_pool,
            rates, currency_names,
            prefix_forced=prefix_crafted_forced, suffix_forced=suffix_crafted_forced,
            allow_fracture=not disable_fracture,
        ) if not only_fossil else not_applicable(
            "essence_spam_joint", "a fossil-only modifier cannot be rolled without its fossil"
        )
        if essence_joint.applicable:
            pipelines.append(
                Pipeline(
                    foundation=essence_joint,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=essence_joint.total_cost_chaos + all_crafted_cost,
                    foundation_side=None,  # joint settles both sides at once
                    finishing_side=None,
                )
            )

        for foundation_side, other_side, foundation_pool, other_pool, f_forced, o_forced in (
            (suffix_side, prefix_side, suffix_pool, prefix_pool, suffix_crafted_forced, prefix_crafted_forced),
            (prefix_side, suffix_side, prefix_pool, suffix_pool, prefix_crafted_forced, suffix_crafted_forced),
        ):
            # The fossil craft only serves the FOUNDATION side, so an
            # ordering that leaves a fossil-only mod on the finishing side
            # has no way to produce it. (Fossil-only mods on BOTH sides
            # would skip both orderings and yield nothing -- honest, and
            # unreachable today since all four are suffixes.)
            if fossil_only_sides - {foundation_side.generation_type}:
                continue
            # Fracture-lock the other side as an ALTERNATIVE to
            # eldritch_block_exalt finishing it, whenever other_side has
            # exactly one required mod (see base.try_fracture_lock) — the
            # only way to "finish" a side needing an essence-only mod,
            # since eldritch_block_exalt can never essence-force anything.
            # Found via the user's own real crafting method for exactly
            # this shape: essence-force a fixed mod via annul_cleanup's
            # own split, permanently fracture-lock an essence-only OTHER
            # side instead of (impossibly) trying to eldritch-finish it.
            # Pairing with a lock needs other_side's OWN forced-slot count
            # bumped by 1 for the foundation computation itself — the
            # locked mod occupies a real slot on every one of foundation's
            # whole-item rerolls from the very first one onward (unlike
            # eldritch-finishing, which only touches other_side AFTER
            # foundation completes) — so it can't reuse the plain
            # eldritch-paired candidates; each variant needs its own pass.
            # Gated on disable_fracture like every other fracture: an
            # item has exactly one, and a Delve target has already spent
            # it (see split_delve). This path used to ignore the flag,
            # which produced plans with two fractured mods.
            lock_choices = (
                _other_side_fracture(
                    index, base_tags, item_class, other_side, other_pool, rates, currency_names,
                )
                if not disable_fracture
                else []
            )
            # None first: no fracture over here at all, the foundation may
            # spend it on its own side instead.
            for lock in [None, *lock_choices]:
                use_lock = lock is not None
                extra = 1 if use_lock else 0
                cur_prefix_forced = prefix_crafted_forced + (extra if other_side.generation_type == "prefix" else 0)
                cur_suffix_forced = suffix_crafted_forced + (extra if other_side.generation_type == "suffix" else 0)
                cur_o_forced = o_forced + extra
                # The pipeline's one-and-only fracture is already spent on
                # `lock` in the use_lock variant, so no foundation
                # candidate here is allowed to try its own fracture too.
                allow_own_fracture = (not disable_fracture) and not use_lock

                # The locked mod's group can no longer be (re)rolled into
                # an open slot on other_side, same reasoning as
                # essence_spam._try_candidate's own_pool_after_forced —
                # without this, the foundation probability computation
                # would still count that group's weight as available junk
                # on other_side, understating how "full" it really is.
                if use_lock:
                    lock_step, reduced_other_pool, remaining_other_mods = lock
                    cur_prefix_pool, cur_suffix_pool = (
                        (reduced_other_pool, suffix_pool)
                        if other_side.generation_type == "prefix"
                        else (prefix_pool, reduced_other_pool)
                    )
                else:
                    cur_prefix_pool, cur_suffix_pool = prefix_pool, suffix_pool

                # Computed ONCE per (side, lock variant): the bench-locked
                # reforge depends on the side being filled, the pools and
                # the forced counts -- never on which foundation technique
                # precedes it. Calling it inside the candidate loop
                # instead re-ran a 16-category search for every candidate
                # and took one real case from 5.7s to 32.5s.
                harvest_lock_side = SideTarget(
                    other_side.generation_type,
                    remaining_other_mods if use_lock else list(other_side.mods),
                )
                # Fractured mods are immune to the dead-end Annulment, so
                # the finish has to know how many sit on each side: the one
                # `lock` pins is on the side being FILLED, and a Delve
                # target is on whichever side the player put it.
                delve_on_filled = (
                    len(prefix_delve)
                    if harvest_lock_side.generation_type == "prefix"
                    else len(suffix_delve)
                )
                delve_on_protected = (
                    len(prefix_delve)
                    if foundation_side.generation_type == "prefix"
                    else len(suffix_delve)
                )
                # Ordinary-currency finishing: exalt the open slots with
                # the finished side protected by a metamod. It is the
                # answer to the same "a reroll usually gives this side ONE
                # modifier" problem eldritch_block_exalt solves, for the
                # items eldritch currency cannot touch -- which now
                # includes every influenced item. Reported by the user
                # against a real Hunter body armour whose plan spent
                # 179,552c re-crafting the metamod for ~246 reforges.
                # A veiled slot on the finishing side can ONLY be filled
                # by a veiled orb, so this is not a rival to rank against
                # the finishers below -- they cannot produce the item at
                # all. Stage 1 scope, and both clauses are load-bearing:
                # the veiled slot must be the only thing left on this side
                # (something has to land the rest first otherwise, which
                # is the next increment), and the foundation side must be
                # genuinely FULL, which is what leaves the added modifier
                # nowhere to go but here and removes the 50/50 side split.
                veiled_here = [
                    m for m in veiled_mods
                    if m.generation_type == other_side.generation_type
                ]
                veiled_finish = not_applicable(
                    veiled_orbs.NAME_EXALT, "no veiled modifier is wanted on this side"
                )
                # All of them, not one: several veiled modifiers on a
                # side are ALTERNATIVES for a single slot, and that is
                # the case worth having -- accepting all three boots
                # movement-speed hybrids takes the unveil from 31% to
                # 94%. `slot_validation_errors` has already refused a
                # second veiled SLOT, so treating them as one is safe.
                if veiled_here and not other_side.mods:
                    veiled_target = veiled_orbs.build_veiled_target(
                        index, base_tags, excluded_mod_tags, item_level,
                        TargetSlot(veiled_here),
                        [m for m in resolved_mods if m not in veiled_here],
                    )
                    if veiled_target is None:
                        veiled_finish = not_applicable(
                            veiled_orbs.NAME_EXALT,
                            "that veiled modifier cannot be offered on this base",
                        )
                    else:
                        # Both orbs, ranked against each other on the
                        # RESTART-INCLUSIVE cost. They fail in completely
                        # different ways -- the Chaos Orb can brick the
                        # craft outright, the Exalt can eat a modifier you
                        # already landed -- so per-run cost alone would
                        # pick the wrong one.
                        veiled_options = [
                            veiled_orbs.run_finishing_chaos_other_locked(
                                index, base_tags, item_class, veiled_target,
                                len(foundation_side.mods),
                                cur_prefix_pool, cur_suffix_pool, rates, currency_names,
                                eldritch_annul_cost=eldritch_annul_price,
                            ),
                            veiled_orbs.run_finishing_exalt(
                                index, base_tags, item_class, veiled_target, [],
                                len(foundation_side.mods), rates, currency_names,
                            ),
                        ]
                        live = [o for o in veiled_options if o.applicable]
                        veiled_finish = (
                            min(
                                live,
                                key=lambda o: o.total_cost_chaos
                                / max(1e-9, 1.0 - o.restart_probability),
                            )
                            if live
                            else veiled_options[0]
                        )

                exalt_finish = (
                    exalt_fill.run_finishing(
                        index, base_tags, item_class, harvest_lock_side,
                        cur_suffix_pool if harvest_lock_side.generation_type == "suffix"
                        else cur_prefix_pool,
                        rates, currency_names,
                        # What is PROVABLY on the foundation side. A
                        # reserved bench craft is not on the item yet, so
                        # it cannot count toward fullness -- the exalt
                        # would be free to land in that empty slot.
                        other_side_filled=len(foundation_side.mods),
                        crafted_forced=cur_o_forced,
                        own_pinned=(1 if use_lock else 0) + delve_on_filled,
                        # The bench craft this side owes is what holds the
                        # crafted slot while slamming (crafted early, not
                        # last), so the technique needs the modifier, not
                        # just the count.
                        own_crafted=(
                            suffix_crafted
                            if harvest_lock_side.generation_type == "suffix"
                            else prefix_crafted
                        ),
                        # An Eldritch Orb of Annulment is scoped to one
                        # polarity, so it needs no metamod to keep it off
                        # the finished side -- but only on the four
                        # eldritch-craftable classes, and never on an
                        # influenced item. Same gate eldritch_block_exalt
                        # applies (see eldritch_gating memory).
                        eldritch_annul_cost=eldritch_annul_price,
                    )
                    if harvest_lock_side.mods
                    else not_applicable("exalt_fill", "nothing left to finish on that side")
                )
                harvest_lock_finish = (
                    harvest.run_finishing_other_locked(
                        index, base_tags, item_class, harvest_lock_side,
                        list(foundation_side.mods), cur_prefix_pool, cur_suffix_pool,
                        rates, currency_names, own_crafted_forced=cur_o_forced,
                        immune_own=(1 if use_lock else 0) + delve_on_filled,
                        immune_other=delve_on_protected,
                        eldritch_annul_cost=eldritch_annul_price,
                    )
                    if harvest_lock_side.mods
                    else not_applicable("harvest", "nothing left to finish on that side")
                )

                # Same reasoning for eldritch in the fractured variant: it
                # can't fracture again (this pipeline's fracture is spent),
                # so nothing about it varies per foundation candidate. It
                # matters more here than for harvest because a fracture can
                # make eldritch newly APPLICABLE -- a 3-mod side is outside
                # its 1-2 mod range and bails instantly, while pinning one
                # mod brings the remaining 2 in range and runs its full
                # Monte Carlo. Re-running that per candidate took one real
                # case from 5.7s to 32s.
                eldritch_after_fracture = (
                    eldritch_block_exalt.run(
                        index, base_tags, item_class,
                        SideTarget(other_side.generation_type, remaining_other_mods),
                        reduced_other_pool, rates, currency_names,
                        # `extra` is the caller's FRACTURE on this side, not a
                        # bench craft: it is pinned for the whole craft and
                        # cannot lend its slot to a temporary block mod, so it
                        # goes to own_pinned. Folding it into crafted_forced
                        # (as this did) let the block-and-slam endgame borrow a
                        # slot that was never free.
                        crafted_forced=o_forced,
                        own_pinned=extra,
                        influenced=influence is not None,
                        allow_fracture=False,
                        # Mods actually ON the item when finishing runs, NOT
                        # `+ f_forced`. A bench craft is made at the END (that
                        # is what eldritch's own `crafted_forced` reserves a
                        # slot FOR), so counting it as already filling the
                        # foundation side claimed that side was full while it
                        # still had an open slot -- and a plain Exalted Orb,
                        # which the module then substitutes as the cheaper
                        # option, has no way to avoid landing in it. That is
                        # exactly the case the module's own guard warns about.
                        other_side_filled=len(foundation_side.mods),
                    )
                    if use_lock and remaining_other_mods
                    else not_applicable("eldritch_block_exalt", "no fractured variant here")
                )

                fossil_foundation = (
                    fossil_combo.run(
                        index, base_tags, item_class, foundation_side,
                        cur_prefix_pool, cur_suffix_pool, rates, currency_names,
                        prefix_forced=cur_prefix_forced, suffix_forced=cur_suffix_forced,
                        allow_fracture=allow_own_fracture,
                        reweight_cache=fossil_reweight_cache, broker=fossil_broker,
                    )
                    if include_fossils
                    else not_applicable("fossil_combo", "fossil crafting not included in this plan")
                )
                foundation_candidates = [fossil_foundation] if only_fossil else [
                    # `other_forced=cur_o_forced` is what lets this run in
                    # the fracture-lock variant at all. It used to be
                    # skipped there, because essence_spam assumed the other
                    # side had no pinned slots -- which silently ruled out
                    # "fracture one prefix, then essence-spam the suffixes
                    # and eldritch-finish the prefixes", a routine craft.
                    essence_spam.run(
                        index, base_tags, item_class, foundation_side, foundation_pool, other_pool,
                        rates, currency_names, crafted_forced=f_forced,
                        allow_fracture=allow_own_fracture, other_forced=cur_o_forced,
                    ),
                    chaos_spam.run(
                        index, base_tags, item_class, foundation_side, cur_prefix_pool, cur_suffix_pool, rates, currency_names,
                        prefix_forced=cur_prefix_forced, suffix_forced=cur_suffix_forced,
                        allow_fracture=allow_own_fracture,
                    ),
                    fossil_foundation,
                    harvest.run(
                        index, base_tags, item_class, foundation_side, cur_prefix_pool, cur_suffix_pool,
                        rates, currency_names,
                        prefix_forced=cur_prefix_forced, suffix_forced=cur_suffix_forced,
                        allow_fracture=allow_own_fracture,
                    ),
                    _annul_cleanup_split_candidate(
                        index, base_tags, item_class, foundation_side, cur_prefix_pool, cur_suffix_pool,
                        rates, currency_names, cur_prefix_forced, cur_suffix_forced,
                        allow_fracture=allow_own_fracture,
                        eldritch_annul_cost=eldritch_annul_price,
                    ),
                    *_roll_annul_finish_candidates(
                        index, base_tags, item_class, foundation_side, cur_prefix_pool, cur_suffix_pool,
                        rates, currency_names, cur_prefix_forced, cur_suffix_forced,
                        allow_fracture=allow_own_fracture,
                        eldritch_annul_cost=eldritch_annul_price,
                    ),
                    *_any_two_candidates(
                        index, base_tags, item_class, foundation_side, cur_prefix_pool, cur_suffix_pool,
                        rates, currency_names, cur_prefix_forced, cur_suffix_forced,
                        eldritch_annul_cost=eldritch_annul_price,
                    ),
                ]
                for foundation_candidate in foundation_candidates:
                    if use_lock:
                        if not foundation_candidate.applicable:
                            continue
                        if any(s.is_fracture for s in foundation_candidate.steps):
                            continue  # this pipeline's one fracture is already spent on `lock`
                        foundation = foundation_candidate
                        if not remaining_other_mods:
                            # The fracture finished that side by itself.
                            pairings = [(
                                foundation,
                                ArchetypeResult(
                                    name="fracture_lock",
                                    applicable=True,
                                    reason=None,
                                    steps=[lock_step],
                                    total_cost_chaos=lock_step.cost_chaos,
                                ),
                            )]
                        else:
                            # The fracture pinned ONE of that side's mods;
                            # a finishing technique still has to land the
                            # rest, around the fractured mod. Neither
                            # option may fracture again -- this pipeline's
                            # one fracture is already spent.
                            remaining_side = SideTarget(
                                other_side.generation_type, remaining_other_mods
                            )
                            pairings = []
                            for partial in (
                                eldritch_after_fracture, harvest_lock_finish, exalt_finish
                            ):
                                if not partial.applicable:
                                    continue
                                pairings.append((
                                    foundation,
                                    replace(
                                        partial,
                                        steps=[lock_step, *partial.steps],
                                        total_cost_chaos=(
                                            partial.total_cost_chaos + lock_step.cost_chaos
                                        ),
                                    ),
                                ))
                    else:
                        # Two ways to finish the other side, ranked
                        # against each other by cost like any other
                        # alternative: eldritch block+exalt, or a
                        # bench-locked Harvest reforge. Eldritch is
                        # unavailable on most base classes, so on those
                        # the harvest pairing is the only finish that
                        # doesn't require fracturing the side.
                        pairings = [
                            (
                                (foundation_candidate, veiled_finish)
                                if foundation_candidate.applicable and veiled_finish.applicable
                                else None
                            ),
                            _foundation_plus_eldritch(
                                index, base_tags, item_class, foundation_candidate, other_side,
                                other_pool, cur_o_forced, disable_fracture, rates, currency_names,
                                # See the note on the other eldritch call:
                                # a reserved bench-craft slot is empty until
                                # the very end, so it cannot count as filled.
                                foundation_side_filled=len(foundation_side.mods),
                                influenced=influence is not None,
                            ),
                            (
                                (foundation_candidate, harvest_lock_finish)
                                if foundation_candidate.applicable and harvest_lock_finish.applicable
                                else None
                            ),
                            (
                                (foundation_candidate, exalt_finish)
                                if foundation_candidate.applicable and exalt_finish.applicable
                                else None
                            ),
                        ]

                    for pairing in pairings:
                        if pairing is None:
                            continue
                        foundation, finishing = pairing
                        # A finishing technique that can destroy the
                        # foundation's own work makes the WHOLE pipeline
                        # repeat, not just itself -- except its fracture,
                        # which survives (see _scale_for_restarts).
                        restart_p = finishing.restart_probability if finishing else 0.0
                        if restart_p >= 1.0:
                            continue
                        repeats = 1.0 / (1.0 - restart_p)
                        f_steps, f_total = _scaled_with_total(foundation.steps, repeats)
                        foundation = replace(
                            foundation, steps=f_steps, total_cost_chaos=f_total
                        )
                        fin_total = 0.0
                        if finishing is not None:
                            fin_steps, fin_total = _scaled_with_total(
                                finishing.steps, repeats
                            )
                            finishing = replace(
                                finishing, steps=fin_steps, total_cost_chaos=fin_total
                            )
                        crafted_scaled, crafted_total = _scaled_with_total(
                            all_crafted_steps, repeats
                        )
                        total = f_total + fin_total + crafted_total
                        pipelines.append(
                            Pipeline(
                                foundation=foundation,
                                finishing=finishing,
                                crafted_steps=crafted_scaled,
                                total_cost_chaos=total,
                                foundation_side=foundation_side.generation_type,
                                finishing_side=(
                                    other_side.generation_type if finishing is not None else None
                                ),
                            )
                        )

    elif prefix_mods or suffix_mods:
        side, own_pool, other_pool, own_forced = (
            (prefix_side, prefix_pool, suffix_pool, prefix_crafted_forced)
            if prefix_mods
            else (suffix_side, suffix_pool, prefix_pool, suffix_crafted_forced)
        )
        prefix_forced, suffix_forced = (
            (own_forced, 0) if prefix_mods else (0, own_forced)
        )
        # Same rule as the two-side path above: with a fossil-only mod
        # targeted, the fossil craft is the only foundation that can
        # produce the item, so nothing else is offered.
        no_fossil_mod = not only_fossil
        chaos_result = chaos_spam.run(
            index, base_tags, item_class, side, prefix_pool, suffix_pool, rates, currency_names,
            prefix_forced=prefix_forced, suffix_forced=suffix_forced,
            allow_fracture=not disable_fracture,
        ) if no_fossil_mod else not_applicable(
            "chaos_spam", "a fossil-only modifier cannot be rolled without its fossil"
        )
        if chaos_result.applicable:
            pipelines.append(
                Pipeline(
                    foundation=chaos_result,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=chaos_result.total_cost_chaos + all_crafted_cost,
                    foundation_side=side.generation_type,
                    finishing_side=None,
                )
            )
        essence_result = essence_spam.run(
            index, base_tags, item_class, side, own_pool, other_pool, rates, currency_names,
            crafted_forced=own_forced, allow_fracture=not disable_fracture,
        ) if no_fossil_mod else not_applicable(
            "essence_spam", "a fossil-only modifier cannot be rolled without its fossil"
        )
        if essence_result.applicable:
            pipelines.append(
                Pipeline(
                    foundation=essence_result,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=essence_result.total_cost_chaos + all_crafted_cost,
                    foundation_side=side.generation_type,
                    finishing_side=None,
                )
            )
        fossil_result = (
            fossil_combo.run(
                index, base_tags, item_class, side, prefix_pool, suffix_pool, rates, currency_names,
                prefix_forced=prefix_forced, suffix_forced=suffix_forced,
                allow_fracture=not disable_fracture, reweight_cache=fossil_reweight_cache,
                broker=fossil_broker,
            )
            if include_fossils
            else not_applicable("fossil_combo", "fossil crafting not included in this plan")
        )
        if fossil_result.applicable:
            pipelines.append(
                Pipeline(
                    foundation=fossil_result,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=fossil_result.total_cost_chaos + all_crafted_cost,
                    foundation_side=side.generation_type,
                    finishing_side=None,
                )
            )
        harvest_result = harvest.run(
            index, base_tags, item_class, side, prefix_pool, suffix_pool, rates, currency_names,
            prefix_forced=prefix_forced, suffix_forced=suffix_forced,
            allow_fracture=not disable_fracture,
        ) if no_fossil_mod else not_applicable(
            "harvest", "a fossil-only modifier cannot be rolled without its fossil"
        )
        if harvest_result.applicable:
            pipelines.append(
                Pipeline(
                    foundation=harvest_result,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=harvest_result.total_cost_chaos + all_crafted_cost,
                    foundation_side=side.generation_type,
                    finishing_side=None,
                )
            )
        annul_split_result = _annul_cleanup_split_candidate(
            index, base_tags, item_class, side, prefix_pool, suffix_pool, rates, currency_names,
            prefix_crafted_forced, suffix_crafted_forced,
            eldritch_annul_cost=eldritch_annul_price,
        ) if no_fossil_mod else not_applicable(
            "annul_cleanup_split", "a fossil-only modifier cannot be rolled without its fossil"
        )
        if annul_split_result.applicable:
            pipelines.append(
                Pipeline(
                    foundation=annul_split_result,
                    finishing=None,
                    crafted_steps=all_crafted_steps,
                    total_cost_chaos=annul_split_result.total_cost_chaos + all_crafted_cost,
                    foundation_side=side.generation_type,
                    finishing_side=None,
                )
            )

    # A veiled slot on the side a FOUNDATION just finished. The four
    # composites that would normally fill a side's last slot all gate on
    # `len(side.mods) != 3` (`:703`, `:767`, `:954`, `:1126`), and after
    # `split_veiled` a side of "2 rolled + 1 veiled" reads as 2 -- so none
    # of them fire, and the single-side branch never pairs a finishing
    # technique at all. Attached here rather than at each of those five
    # append sites: one place to get right, and it composes with whatever
    # foundation won on its own merits.
    if veiled_mods:
        v_side = veiled_mods[0].generation_type
        v_rollables = prefix_mods if v_side == "prefix" else suffix_mods
        v_target = veiled_orbs.build_veiled_target(
            index, base_tags, excluded_mod_tags, item_level,
            TargetSlot(veiled_mods),
            [m for m in resolved_mods if m not in veiled_mods],
        )
        if v_target is not None:
            v_finish = veiled_orbs.run_finishing_chaos_own_locked(
                index, base_tags, item_class, v_target, len(v_rollables),
                prefix_pool, suffix_pool, rates, currency_names,
                other_forced=(
                    suffix_crafted_forced if v_side == "prefix" else prefix_crafted_forced
                ),
            )
            if v_finish.applicable and v_finish.restart_probability < 1.0:
                repeats = 1.0 / (1.0 - v_finish.restart_probability)
                attached: list[Pipeline] = []
                for pl in pipelines:
                    if pl.finishing is not None or pl.foundation_side != v_side:
                        continue
                    f_steps, f_total = _scaled_with_total(pl.foundation.steps, repeats)
                    fin_steps, fin_total = _scaled_with_total(v_finish.steps, repeats)
                    crafted_scaled, crafted_total = _scaled_with_total(
                        pl.crafted_steps, repeats
                    )
                    attached.append(replace(
                        pl,
                        foundation=replace(
                            pl.foundation, steps=f_steps, total_cost_chaos=f_total
                        ),
                        finishing=replace(
                            v_finish, steps=fin_steps, total_cost_chaos=fin_total
                        ),
                        crafted_steps=crafted_scaled,
                        total_cost_chaos=f_total + fin_total + crafted_total,
                        finishing_side=v_side,
                    ))
                pipelines.extend(attached)

    # THE VEILED INVARIANT. `split_veiled` takes veiled targets out of the
    # rollable lists so no rolling technique can pretend to chase one --
    # but that leaves the side's REMAINING mods perfectly finishable, so
    # the ordinary pairings will happily assemble a pipeline that never
    # unveils anything and silently omits the target. Rather than trust
    # every present and future pairing site to check, drop them here.
    #
    # Until the veiled techniques land this empties the list, which is the
    # correct answer: a refusal from `slot_validation_errors` is what the
    # user sees, instead of the zero-pipelines-no-message failure this
    # whole feature exists to kill.
    if veiled_mods:
        pipelines = [
            pl for pl in pipelines
            if any(
                st.is_veiled
                for st in (
                    list(pl.crafted_steps)
                    + list(pl.foundation.steps)
                    + list(pl.finishing.steps if pl.finishing else [])
                )
            )
        ]

    pipelines.sort(key=lambda pl: pl.total_cost_chaos)
    return pipelines


def plan(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    item_level: int,
    resolved_mods: list[TargetModResolution],
    rates: dict[str, float],
    currency_names: dict[str, str],
    excluded_mod_tags: frozenset[str] = frozenset(),
    include_fossils: bool = False,
    fossil_broker=None,
    slot_ids: list[int] | None = None,
    declared_influences: list[str] | None = None,
) -> list[Pipeline]:
    """Every viable pipeline for this item, cheapest first.

    A thin shell over `_plan_for_influence`, which does all the work. The
    only thing decided here is WHICH influence the item is crafted as, and
    it exists because that question can have more than one answer: nine of
    the influence modifiers on a pair of boots are byte-identical across
    two influences, so asking for one of those stats genuinely leaves the
    influence open.

    `_target_influence_candidates` narrows it as far as the targets allow
    (a second influence target usually pins it outright). Whatever
    survives is planned in full, once each, and the results ranked
    together -- so the choice is settled by the total cost of the finished
    craft rather than by a proxy. Orb price alone would be the obvious
    proxy and it is not safe: each influence adds its own modifiers to the
    rollable pool, diluting every OTHER target's odds by a different
    amount, so the cheaper orb can lose on the total.

    `declared_influences` (user-facing names, e.g. "Hunter", straight off
    a pasted item's footer or the picker's influence chips) only ever
    NARROWS that candidate list, and only when the two agree on at least
    one influence. It is a hint, not an instruction: the targets are
    concrete modifiers the user picked, whereas a declaration can be
    stale (edit the targets after pasting) or simply inconsistent with
    them (a paste claiming Shaper next to an Elder-only modifier
    describes an item that cannot exist). So where they conflict the
    targets win, and where the declaration says nothing the targets are
    unaffected. Names this module does not recognise -- including the two
    ELDRITCH lines the item parser also matches, "Searing Exarch Item"
    and "Eater of Worlds Item", which are not influence at all -- are
    ignored here rather than treated as a contradiction.

    With no influence target at all this is exactly one pass with
    `influence=None`, byte-identical to the behaviour before influence
    existed -- which is what the golden regression set pins. A declaration
    alone never triggers an influenced pass: nothing in the targets needs
    the influence, so paying for it would be strictly wasted.
    """
    candidates = _target_influence_candidates(index, resolved_mods)
    declared = {
        INTERNAL_BY_DISPLAY[name]
        for name in (declared_influences or [])
        if name in INTERNAL_BY_DISPLAY
    }
    if declared and (narrowed := [c for c in candidates if c in declared]):
        candidates = narrowed
    if not candidates:
        # Either nothing needs influence, or the targets demand two at once
        # and `slot_validation_errors` has already said so. Planning
        # un-influenced is the honest response to both: in the second case
        # the request was refused before reaching here.
        return _plan_for_influence(
            index, base_tags, item_class, item_level, resolved_mods, rates,
            currency_names, excluded_mod_tags, include_fossils, fossil_broker,
            slot_ids, influence=None,
        )

    pipelines: list[Pipeline] = []
    for influence in candidates:
        produced = _plan_for_influence(
            index, base_tags, item_class, item_level, resolved_mods, rates,
            currency_names, excluded_mod_tags, include_fossils, fossil_broker,
            slot_ids, influence=influence,
        )
        for pl in produced:
            pl.influence = influence
        pipelines.extend(produced)
    pipelines.sort(key=lambda pl: pl.total_cost_chaos)
    return pipelines
