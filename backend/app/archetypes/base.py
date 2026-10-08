"""ALGORITHM_PLAN.md §5 — the archetype interface, and the target-side
model every archetype consumes.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.currency import (
    FRACTURING_ORB_ID,
    HARVEST_LIFEFORCE_PRIMAL_ID,
    HARVEST_LIFEFORCE_VIVID_ID,
    HARVEST_LIFEFORCE_WILD_ID,
    cost_to_chaos,
    price_repoe_id,
)
from app.mod_resolver import TargetModResolution, essence_names_for_target, is_rare_applicable_essence
from app.pool import PoolEntry
from app.repoe_data import RepoeIndex, effective_spawn_weight, tier_ladder


# Expected Fracturing Orbs (and essences, and bases) per successfully
# fractured target. A Fracturing Orb fractures a RANDOM modifier on the
# item and needs at least 4 of them, so optimal play is to fracture at
# exactly the 4-modifier minimum: a 1-in-4 shot, hence 4 tries on average.
#
# The essence is multiplied by this too, not just the orb: a miss leaves
# the WRONG mod permanently fractured, and an item can only ever hold one
# fractured mod, so that base is spent and the next try starts over with a
# fresh base and a fresh essence application. (Base cost itself stays
# unmodeled, same as everywhere else.)
FRACTURE_ATTEMPTS = 4


@dataclass
class FractureChoice:
    target: TargetSlot
    """The SLOT being locked via fracture — the one least likely to be
    satisfied by random rolling, measured across every tier and every
    alternative that would SATISFY it (a "T2 or better" target is as
    common as T1+T2 combined). See `try_fracture`'s `_weight`."""
    fractured_alternative: TargetModResolution
    """Which single alternative of `target` actually gets fractured. A
    fracture locks ONE mod, so an open slot collapses here — and every
    downstream single-mod question (which groups leave the pool, what text
    the step prints) must use THIS, not the slot."""
    remaining: list[TargetSlot]
    """The candidates list minus `target` — whatever the foundation
    technique still needs to roll for."""
    reduced_pool: list[PoolEntry]
    """The pool with `fractured_alternative`'s group excluded, so a
    duplicate of the same group can't also randomly roll. Deliberately
    NOT the whole slot's groups: the slot's other alternatives are no
    longer wanted once it's satisfied, so they revert to being ordinary
    competitors and must keep their weight in the pool."""
    step: PlanStep
    """The "acquire a base with X fractured" precondition step."""


@dataclass
class TargetSlot:
    """ONE requirement on the item, satisfiable by ANY of `alternatives`.

    A slot occupies exactly one of the item's 3-per-side mod slots no
    matter how many alternatives it lists — "T1 max Life OR T1 Energy
    Shield" is one thing the player wants, not two. That's why
    `SideTarget.mods` stays a list of SLOTS and `len(side.mods)` remains
    the slot count every archetype's capacity gate already assumes.

    Deliberately exposes NO `.resolved`, `.type_family` or `.groups`.
    Those are properties of a single mod, and a multi-alternative slot has
    no single answer for them. Silently returning `alternatives[0]` would
    let every existing caller keep compiling while quietly planning for
    one arbitrary alternative — the same silent-wrongness that made the
    craft_sim dead-target bug survive so long. Omitting them turns each
    such caller into a loud AttributeError instead, which is what makes
    the migration exhaustive rather than hopeful.

    `generation_type` IS exposed, because alternatives are required to be
    same-side (prefix or suffix, never mixed), so it genuinely has one
    answer.
    """

    alternatives: list[TargetModResolution]

    def __post_init__(self) -> None:
        if not self.alternatives:
            raise ValueError("a TargetSlot needs at least one alternative")

    @property
    def generation_type(self) -> str | None:
        return self.alternatives[0].generation_type

    @property
    def has_alternatives(self) -> bool:
        """True when the player left this slot open to several mods.

        Load-bearing for technique selection, not just display: a slot
        with ONE alternative is a mod the player definitely wants, so
        anything that can GUARANTEE a mod (a fracture, an essence force)
        should spend that guarantee here rather than on an open slot,
        where locking one alternative forecloses the others they
        deliberately left available.
        """
        return len(self.alternatives) > 1


@dataclass
class SideTarget:
    generation_type: str  # "prefix" | "suffix"
    mods: list[TargetSlot]
    """Every SLOT required on this side. A foundation archetype must
    satisfy all of them simultaneously (§4's joint_hit_prob). A finishing
    archetype (this implementation's exalt_slam_bench_block) instead
    treats them as OR-acceptable alternatives for a single remaining
    slot — see that archetype's docstring for why."""


def mod_display_text(resolution: TargetModResolution) -> str:
    """The stat text a player would actually recognize on their item (e.g.
    "+# to maximum Life") — used in step descriptions instead of RePoE's
    internal `type_family` id (e.g. "IncreasedLife"), which nobody
    playing the game would recognize."""
    if resolution.resolved is not None and resolution.resolved.text:
        return resolution.resolved.text
    return resolution.type_family or "?"


SLOT_ALTERNATIVE_SEPARATOR = " OR "


def slot_display_text(slot: TargetSlot) -> str:
    """Player-facing label for a whole slot, e.g. "+# to maximum Life OR
    +# to maximum Energy Shield".

    The separator must stay a plain infix with each alternative's exact
    text intact: the frontend's step wizard decides whether a mod is on
    the item yet by substring-testing each resolved mod's text against the
    concatenated step descriptions (PlannerView.tsx `modsAtStep`), so
    joining with anything that rewrites the alternatives' own text would
    silently stop those mods from ever showing up. " OR " matches the
    convention exalt_slam_bench_block already prints.
    """
    return SLOT_ALTERNATIVE_SEPARATOR.join(mod_display_text(a) for a in slot.alternatives)


def accepted_mod_ids_for_slot(slot: TargetSlot) -> set[str]:
    """Every reroll-pool mod id that would SATISFY this slot — the union
    over its alternatives.

    This one function is what makes OR-slots work across most of the
    engine: craft_sim, pool, fossils, chaos_spam, fossil_combo,
    eldritch_block_exalt and exalt_slam_bench_block all consume accepted
    sets rather than single mods, so widening the set here widens them
    all. Note the union may span several mutual-exclusion GROUPS, which
    craft_sim handles (see its `dead_mask_for`) but a few archetypes
    historically assumed away — see annul_cleanup.
    """
    ids: set[str] = set()
    for alternative in slot.alternatives:
        ids |= accepted_mod_ids_for_target(alternative)
    return ids


def accepted_mod_ids_for_target(resolution: TargetModResolution) -> set[str]:
    """Reroll-pool mod ids that satisfy `resolution` — the requested tier
    or any better (lower-numbered) tier in the same family. For a target
    that isn't in the reroll ladder at all (essence-only/exclusive-domain
    mod, or no tier requested), falls back to exactly the resolved mod id.
    """
    if resolution.requested_tier is not None and resolution.tier_ladder:
        return {
            e.mod_id
            for e in resolution.tier_ladder
            if e.tier is not None and e.tier <= resolution.requested_tier
        }
    if resolution.resolved is not None:
        return {resolution.resolved.mod_id}
    return set()


def _essence_forceable_names(
    index: RepoeIndex, item_class: str, target: TargetModResolution
) -> list[str]:
    """Rare-item-applicable essence names that can force `target` — the
    same check `essence_spam` uses (`essence_names_for_target` filtered by
    `is_rare_applicable_essence`), factored out here so `try_fracture` can
    use it both to price its chosen target AND to tie-break which target
    to choose in the first place (see `try_fracture`'s docstring)."""
    return [
        n for n in essence_names_for_target(index, item_class, target)
        if is_rare_applicable_essence(n)
    ]


def _best_priced_essence(
    index: RepoeIndex,
    rates: dict[str, float],
    currency_names: dict[str, str],
    essence_names: list[str],
) -> tuple[float, str] | None:
    """(price, name) of the HIGHEST-tier essence in `essence_names` that
    actually has a poe.ninja rate in this snapshot, or None if none do.

    Highest tier, not cheapest, and only because this is the FRACTURE path
    (its sole caller is `_fracture_step`). A fracture locks the roll
    permanently, so the better roll is worth having — and the tier premium
    is noise here: the essence is a few chaos against a Fracturing Orb at
    several hundred, repeated FRACTURE_ATTEMPTS times. Essence SPAM makes
    the opposite trade (many applications, roll rerolled every time) and
    picks its own essence separately, so it is unaffected.

    Tiers come from `level` in essences.json (Wailing 4, Screaming 5,
    Shrieking 6, Deafening 7). Falls back down the tiers when the top one
    is untracked, which is a real observed case: low tiers are often
    unpriced, but so occasionally is a high one.
    """
    priced = []
    for name in essence_names:
        entry = next(
            ((eid, e) for eid, e in index.essences.items() if e.get("name") == name), None
        )
        if entry is None:
            continue
        essence_id, essence = entry
        price = price_repoe_id(rates, currency_names, essence_id)
        if price is not None:
            priced.append((essence.get("level") or 0, price, name))
    if not priced:
        return None
    # Highest tier wins; a price tie-break only matters if two tiers
    # somehow share a level.
    level, price, name = max(priced, key=lambda p: (p[0], -p[1]))
    return price, name


def _fracture_step(
    index: RepoeIndex,
    item_class: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
    target: TargetModResolution,
) -> PlanStep:
    """The "acquire a base with X fractured" step for `target`, always
    priced as ~`FRACTURE_ATTEMPTS` self-fracture tries whenever the
    Fracturing Orb's own price is known — shared by `try_fracture` and
    `try_fracture_lock`, which differ only in what they do with the
    remaining, non-fractured mods (if any).

    Two ways to get `target` onto a base to fracture in the first place,
    and the cheaper-to-model one is picked by whether an essence exists:

    * **Essence-forceable** — apply the cheapest eligible essence, then
      the orb. Costs (essence + orb) per try.
    * **Not essence-forceable** — buy rare bases that already rolled
      `target` and fracture those. Per the user: bases like this are
      usually trivially cheap on trade, so the base price isn't worth
      modeling and the try costs just the orb. This is why a
      non-forceable target is NOT left unpriced — it used to fall through
      to "cost not modeled yet" at 0.00c, which silently under-reported
      any plan whose fracture target had no essence (e.g. Movement Speed
      on boots).

    Only a missing Fracturing Orb price leaves the step genuinely
    unpriced — nothing here ever fabricates a currency price.
    """
    cost_chaos = 0.0
    unpriced: list[str] = []
    label = mod_display_text(target)
    orb_price = price_repoe_id(rates, currency_names, FRACTURING_ORB_ID)
    essence_names = _essence_forceable_names(index, item_class, target)
    priced_essence = (
        _best_priced_essence(index, rates, currency_names, essence_names)
        if essence_names
        else None
    )

    if orb_price is None:
        unpriced = [FRACTURING_ORB_ID]
        description = f"Get a base with '{label}' fractured (trade, or self-fracture). Cost not modeled yet."
    else:
        # Deliberately terse: this is an instruction, not an explanation.
        # Prices are omitted because the step already displays its cost,
        # and the per-try figure is just that over FRACTURE_ATTEMPTS. The
        # two things a player can't infer — keep the item at 4 mods, and a
        # miss burns the base — are kept, because they change what you do.
        if priced_essence is not None:
            _essence_price, essence_name = priced_essence
            per_try = _essence_price + orb_price
            how = f"{essence_name}, then a Fracturing Orb"
        else:
            per_try = orb_price
            how = "buy cheap rares that already rolled it, then a Fracturing Orb"
        cost_chaos = per_try * FRACTURE_ATTEMPTS
        description = (
            f"Get a base with '{label}' fractured. Self-fracture: {how}, on a 4-modifier "
            f"item. The orb hits a RANDOM mod, so expect ~{FRACTURE_ATTEMPTS} tries and a "
            f"miss spends that base. Make sure to check if it's cheaper on trade."
        )

    return PlanStep(
        description=description,
        probability=None,
        cost_chaos=cost_chaos,
        unpriced=unpriced,
        precondition=True,
        is_fracture=True,
        fractured_generation_type=target.generation_type,
        fractured_mod_text=mod_display_text(target),
    )


def try_fracture(
    index: RepoeIndex,
    base_tags: set[str],
    candidates: list[TargetSlot],
    pool: list[PoolEntry],
    item_class: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> FractureChoice | None:
    """Shared fracture logic for any foundation technique — an item can
    only ever have one fractured mod, and it isn't exclusive to essence
    crafting (confirmed by the user): any foundation technique can
    optionally fracture the lowest-weight of its required mods first,
    locking it in permanently before rolling for the rest. The caller
    decides which mods are even eligible to be fractured (e.g. essence_spam
    excludes whichever candidate it's essence-forcing, since that one's
    already handled separately) and is expected to try both fracturing
    and not fracturing, keeping whichever's actually cheaper — fracturing
    isn't automatically the right call, since acquiring the fractured
    base has a real cost of its own (priced below when knowable).

    Returns None if there's nothing to fracture (fewer than 2 candidates
    — fracturing the only required mod would leave nothing left to roll
    for, which isn't what this models; that degenerate case belongs to
    whatever archetype wants to guarantee a single mod outright).

    Tie-break among equal-weight candidates: weight comparison still ties
    exactly (many T1 mods across unrelated families share the same round
    weight, e.g. 1000) — found via a real pasted item where 3 required
    suffixes all tied at weight 1000 — and an arbitrary pick then falls to
    encounter order, i.e. UI click order. Among exact ties the CHEAPEST
    `_fracture_step` wins, with a genuinely unpriced step sorted last: its
    0.00c means "unknown", not "free", so treating it as cheap would hide
    cost rather than reveal it.

    (This replaces an earlier "prefer a candidate with a priced essence"
    tie-break, which became actively wrong once a non-essence-forceable
    target started being priced too — the essence path costs
    essence+orb per try where the market path costs just the orb, so
    preferring the essence one among ties reliably picked the MORE
    expensive option.)

    Acquiring the fractured base: trading for one someone else already
    fractured is always possible but has no reliable market-rate signal,
    so it's surfaced as advice in the step text rather than priced.
    Self-fracture is what gets costed, via whichever path applies — see
    `_fracture_step`.
    """
    if len(candidates) < 2:
        return None

    # `pool` is already filtered to what this item level can roll, so it
    # is the authority on what could be on a base to fracture in the
    # first place. A mod the level can't produce can't be bought
    # already-rolled on such a base either -- you'd be buying a HIGHER
    # item level item, which is a different item than the one being
    # planned. Without this, asking for T1 Movement Speed (item level 86)
    # on an item level 83 base produced a confident plan whose first step
    # was "buy a base that already has it".
    rollable_here = {e.mod_id for e in pool}

    def _weight(t: TargetModResolution) -> float:
        """How hard this target is to ROLL — the combined weight of every
        tier that satisfies it, not just the one tier it resolved to.

        Asking for "T2 life" accepts T1 life as well, so the chance of
        rolling it is T1+T2's weight (2000), not T2's alone (1000). Using
        the resolved tier's weight made a T2 target look exactly as rare
        as a genuinely-T1-only one, and since many T1 mods share the same
        round weight the two then TIED and fell to `tied[0]` — i.e. list
        order. Caught on a real Hydrascale Boots plan: T2 max Life
        (accepts T1+T2 = 2000) was fractured instead of T1 Movement Speed
        (T1 only = 1000), purely because Life was clicked first, even
        though Movement Speed is the genuinely rarer roll and therefore
        the better thing to lock in."""
        return sum(
            effective_spawn_weight(index.mods[mod_id], base_tags)
            for mod_id in accepted_mod_ids_for_slot(t)
            if mod_id in index.mods and mod_id in rollable_here
        )

    # `_fracture_step` walks every essence in the game to price its target,
    # and this function asks for the same alternative's step more than once
    # (to rank candidates, then again for the step actually emitted). Cache
    # per call: computing it twice measurably slowed the whole planner
    # (~1.8x on real requests) purely on re-derived work.
    step_cache: dict[int, PlanStep] = {}

    def _alt_step(a: TargetModResolution) -> PlanStep:
        step = step_cache.get(id(a))
        if step is None:
            step = _fracture_step(index, item_class, rates, currency_names, a)
            step_cache[id(a)] = step
        return step

    def _alt_cost_key(a: TargetModResolution) -> tuple[int, float]:
        """Cheapest self-fracture wins; an UNPRICED step sorts last. Its
        `cost_chaos` is 0.00 meaning "unknown", not "free" — ranking that
        as cheapest would pick precisely the candidate whose cost can't be
        seen."""
        step = _alt_step(a)
        return (1, 0.0) if step.unpriced else (0, step.cost_chaos)

    def _fracture_cost_key(t: TargetSlot) -> tuple[int, float]:
        return min(_alt_cost_key(a) for a in t.alternatives)

    # A fracture is a PERMANENT guarantee, so it goes to a slot the player
    # is committed to. A single-alternative slot is a mod they definitely
    # want; a multi-option slot is one they deliberately left open, and
    # locking one of its alternatives forecloses the others. So committed
    # slots outrank EVERY open slot outright — this is an intent signal,
    # and it deliberately overrides the rarity ordering below rather than
    # merely breaking its ties. (Rarity can invert: three rare
    # alternatives can union to less weight than one common single mod,
    # which would otherwise hand the fracture to the open slot.) Open
    # slots are only considered when there's nothing committed to lock.
    # A slot with nothing rollable at this item level can't be fractured:
    # there is no base to buy. Dropping it here rather than letting it
    # score 0 weight (which would make it look like the RAREST, i.e. the
    # best thing to lock) is the difference between "no plan" and a
    # confidently wrong one.
    fracturable = [t for t in candidates if _weight(t) > 0]
    if len(fracturable) < 2:
        return None

    committed = [t for t in fracturable if not t.has_alternatives]
    eligible = committed or fracturable

    min_weight = min(_weight(t) for t in eligible)
    tied = [t for t in eligible if _weight(t) == min_weight]
    # `min` keeps the first of equal keys, so a genuine all-round tie still
    # falls back to encounter order — deterministic, just no longer able to
    # silently pick a costlier or unpriced target over a cheaper one.
    target = tied[0] if len(tied) == 1 else min(tied, key=_fracture_cost_key)

    # A fracture locks exactly ONE mod, so it collapses the chosen slot to
    # a single alternative — the cheapest one to actually obtain fractured.
    # The slot's OTHER alternatives are deliberately left in the pool: the
    # slot is satisfied, so from here they're ordinary competitors for the
    # remaining open slots and their weight genuinely belongs there.
    fractured_alt = (
        target.alternatives[0]
        if len(target.alternatives) == 1
        else min(target.alternatives, key=_alt_cost_key)
    )
    remaining = [t for t in candidates if t is not target]
    excluded_groups: set[str] = set()
    if fractured_alt.resolved is not None:
        excluded_groups = set(index.mods[fractured_alt.resolved.mod_id].get("groups", []))
    reduced_pool = [e for e in pool if not (set(e.groups) & excluded_groups)]

    step = _alt_step(fractured_alt)
    return FractureChoice(
        target=target, fractured_alternative=fractured_alt,
        remaining=remaining, reduced_pool=reduced_pool, step=step,
    )


@dataclass
class FractureLock:
    step: PlanStep
    """The "acquire a base with X fractured" precondition step — once
    this happens, `side` is FULLY solved, permanently, with no further
    rerolling of it ever needed."""
    excluded_groups: set[str]
    """The fractured mod's RePoE `groups` — the caller must exclude these
    from `side`'s own pool before computing hit probabilities for the
    OTHER side's foundation technique (mirrors `essence_spam._try_candidate`'s
    `own_pool_after_forced`), since this mod's weight can no longer be
    (re)rolled into an open slot on this side."""


def unrollable_fracture_options(
    index: RepoeIndex,
    base_tags: set[str],
    candidates: list[TargetSlot],
    pool: list[PoolEntry],
    item_class: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> list[FractureChoice]:
    """Fractures worth trying on a mod that CANNOT be rolled at all.

    `try_fracture` ranks candidates by how rare they are to roll, and
    drops anything with zero weight -- correct for a tier the item level
    cannot reach (there is no base to buy), but wrong for an essence-only
    mod, which has no spawn weight by design and yet is perfectly
    obtainable: force it with its essence, then fracture. That exclusion
    is what made "fracture the essence mod, then craft the other side
    freely" unplannable, even though it is a routine way to build an item.

    Returned as ALTERNATIVES rather than folded into the rarity ranking,
    which is the user's own framing: an unrollable mod has no rarity to
    compare, and whether locking it beats simply re-applying its essence
    every attempt depends on what that essence costs. Only the caller,
    which prices both, can settle that -- so this hands back options and
    lets the cost comparison decide.

    Each option collapses one slot; the rest stay to be obtained normally.
    A slot that is the ONLY requirement here is skipped: fracturing it
    would finish the side outright, which is `try_fracture_lock`'s job.
    """
    if len(candidates) < 2:
        return []
    rollable_here = {e.mod_id for e in pool}
    options: list[FractureChoice] = []
    for slot in candidates:
        accepted = accepted_mod_ids_for_slot(slot)
        if any(mod_id in rollable_here for mod_id in accepted):
            continue  # rollable: try_fracture's rarity ranking owns it
        for alt in slot.alternatives:
            if alt.resolved is None:
                continue
            # Only if something can actually put it on a base to fracture.
            # It must be the ESSENCE route specifically: `_fracture_step`
            # otherwise falls back to "buy rares that already rolled it",
            # and for a mod with no spawn weight no such rare exists.
            if not _essence_forceable_names(index, item_class, alt):
                continue
            step = _fracture_step(index, item_class, rates, currency_names, alt)
            if step.unpriced:
                continue
            groups = set(index.mods[alt.resolved.mod_id].get("groups", []))
            options.append(FractureChoice(
                target=slot,
                fractured_alternative=alt,
                remaining=[t for t in candidates if t is not slot],
                reduced_pool=[e for e in pool if not (set(e.groups) & groups)],
                step=step,
            ))
            break  # one option per slot: the first alternative that works
    return options


def try_fracture_lock(
    index: RepoeIndex,
    item_class: str,
    side: SideTarget,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> FractureLock | None:
    """When `side` has EXACTLY ONE required mod, permanently fixing it via
    fracture (trade, or self-fracture when essence-forceable — priced the
    same way `try_fracture` prices its own chosen target) fully solves
    this side with NO further rerolling ever needed. That frees the OTHER
    side to use ANY full single-side foundation technique with no 2-mod
    cap (unlike `eldritch_block_exalt`'s scoped finishing role) — a
    fundamentally different, often far cheaper shape than
    `chaos_spam.run_joint`/`essence_spam.run_joint`'s "everything on one
    open roll," where only THIS one mod ever needs to be forced at all,
    permanently, while the other side can be rerolled/re-essenced/
    re-fossiled as many times as needed without disturbing it (confirmed
    directly by the user: fracturing only needs the mod to already be
    present, and other crafting techniques still work normally around an
    already-fractured mod).

    Distinct from `try_fracture` (which picks the best of 2+ candidates
    to *additionally* lock alongside further rerolling of whatever's
    left on that side) — here there IS nothing left: the side's one and
    only requirement becomes fully satisfied by this step alone. Returns
    None if `side` doesn't have exactly one required mod, or that mod has
    no resolved mod id to fracture.
    """
    if len(side.mods) != 1:
        return None
    slot = side.mods[0]
    # A fracture locks one mod, so an open slot collapses to whichever
    # alternative is cheapest to obtain already-fractured. There's no slot
    # CHOICE to make here (the gate above means there's only one), unlike
    # `try_fracture` where preferring a committed slot matters.
    def _alt_key(a):
        st = _fracture_step(index, item_class, rates, currency_names, a)
        return (1, 0.0) if st.unpriced else (0, st.cost_chaos)

    usable = [a for a in slot.alternatives if a.resolved is not None]
    if not usable:
        return None
    target = min(usable, key=_alt_key)
    excluded_groups = set(index.mods[target.resolved.mod_id].get("groups", []))
    step = _fracture_step(index, item_class, rates, currency_names, target)
    return FractureLock(step=step, excluded_groups=excluded_groups)


# The universal "Prefixes/Suffixes Cannot Be Changed" bench metamod —
# confirmed live in crafting_bench_options.json to cover all 24 standard
# gear item classes (weapons, armour pieces, jewelry) under these two
# ids specifically, so a direct id lookup is reliable (no need to
# text-match "Prefixes Cannot Be Changed"/"Suffixes Cannot Be Changed").
# Protects the EXISTING mods of that polarity from being altered by any
# subsequent full-item reroll — it does NOT prevent a new mod of that
# same polarity from being added into a slot that's still open (see
# harvest.run_finishing, the first user of this).
_CANNOT_BE_CHANGED_MOD_ID = {
    "prefix": "StrMasterItemGenerationCannotChangePrefixes",
    "suffix": "DexMasterItemGenerationCannotChangeSuffixes",
}


def bench_lock_step(
    index: RepoeIndex,
    item_class: str,
    locked_generation_type: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> tuple[PlanStep, float] | None:
    """The bench-craft step (and its priced cost) for locking
    `locked_generation_type` ("prefix" or "suffix") on `item_class` via
    the universal Cannot Be Changed metamod. Returns None if this
    item_class has no such option (not expected for any of the 24 real
    gear classes) or it isn't priced."""
    mod_id = _CANNOT_BE_CHANGED_MOD_ID[locked_generation_type]
    option = next(
        (
            o
            for o in index.bench_options_by_class.get(item_class, [])
            if o["actions"].get("add_explicit_mod") == mod_id
        ),
        None,
    )
    if option is None:
        return None
    cost_chaos, unpriced = cost_to_chaos(option["cost"], rates, currency_names)
    if unpriced:
        return None
    polarity = "Prefixes" if locked_generation_type == "prefix" else "Suffixes"
    step = PlanStep(
        description=(
            f"Bench-craft '{polarity} Cannot Be Changed'. It protects your existing "
            f"{locked_generation_type}es from any further reroll (an open "
            f"{locked_generation_type} slot can still be filled by one, this only "
            f"protects mods already there)."
        ),
        probability=None,
        cost_chaos=cost_chaos,
        precondition=True,
    )
    return step, cost_chaos


# Harvest's "Change a modifier that grants (Element) Resistance into a
# similar-tier modifier that grants (Different Element) Resistance" reforge
# preserves tier, so rolling for ANY of the three elemental resistances and
# swapping to the specific one wanted is usually cheaper than holding out
# for that one directly on the random roll. Cost confirmed by the user:
# 500 lifeforce of the DESTINATION element's type.
ELEMENTAL_RESIST_SWAP_LIFEFORCE: dict[str, str] = {
    "FireResistance": HARVEST_LIFEFORCE_WILD_ID,
    "ColdResistance": HARVEST_LIFEFORCE_VIVID_ID,
    "LightningResistance": HARVEST_LIFEFORCE_PRIMAL_ID,
}
HARVEST_RESIST_SWAP_LIFEFORCE_AMOUNT = 500


def _sibling_accepted_ids(
    index: RepoeIndex, base_tags: set[str], resolution: TargetModResolution, sibling_family: str
) -> set[str]:
    ladder = tier_ladder(index, sibling_family, base_tags)
    if resolution.requested_tier is not None:
        max_tier = resolution.requested_tier
    elif resolution.resolved is not None and resolution.resolved.tier is not None:
        max_tier = resolution.resolved.tier
    else:
        return set()
    return {m["id"] for i, m in enumerate(ladder, start=1) if i <= max_tier}


def resist_swap_accepted_sets(
    index: RepoeIndex,
    base_tags: set[str],
    pool: list[PoolEntry],
    mods: list[TargetSlot],
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> tuple[list[set[str]], float, list[PlanStep]]:
    """Drop-in replacement for `[accepted_mod_ids_for_slot(t) for t in
    mods]` that also broadens any elemental-resistance target across its
    two sibling elements, per ELEMENTAL_RESIST_SWAP_LIFEFORCE's docstring.
    Returns the (possibly broadened) accepted sets, the extra *expected*
    cost of the Harvest swap (probability-weighted by how often the roll
    actually lands a sibling element rather than the wanted one directly
    — using this side's own pool weights, exact under the same weighted-
    draw model used everywhere else in this codebase, not an
    approximation), and descriptive steps for whichever targets actually
    got broadened.
    """
    # A sibling element that's ALSO independently required elsewhere on
    # this same side isn't available to borrow — it's a separate, distinct
    # requirement, not a substitute for this one. Without this check, two
    # separately-required resistances (e.g. both Fire AND Cold required)
    # would each broaden into the other's family, and a single landed
    # mod could get counted as satisfying both requirements at once,
    # which overstates the true probability (found via user review).
    # Scanned across every ALTERNATIVE of every slot: a family the player
    # named anywhere on this side is spoken for, whether they named it as
    # a slot's only mod or as one option among several.
    required_resist_families = {
        a.type_family
        for slot in mods
        for a in slot.alternatives
        if a.type_family in ELEMENTAL_RESIST_SWAP_LIFEFORCE
    }

    accepted_sets: list[set[str]] = []
    extra_cost = 0.0
    extra_steps: list[PlanStep] = []
    for slot in mods:
        base_set = accepted_mod_ids_for_slot(slot)

        # Every swappable resistance family this slot would accept. A slot
        # left open across several mods gets broadened too: "Cold OR
        # Lightning OR all-Elemental" still accepts a rolled FIRE
        # resistance, because you swap it into one of them, and a slot
        # that also lists Fire outright should therefore cost the same to
        # roll for. An earlier version skipped multi-alternative slots
        # entirely on the grounds that a swap cost would be invented --
        # true of the COST, but it also dropped those siblings from the
        # accepted set, so deleting one option from an OR slot made the
        # roll look measurably harder when it isn't (user's own report,
        # 0.0617% vs 0.0465% per roll on an Amethyst Ring).
        swappable = {
            a.type_family
            for a in slot.alternatives
            if a.type_family in ELEMENTAL_RESIST_SWAP_LIFEFORCE and a.resolved is not None
        }
        if not swappable:
            accepted_sets.append(base_set)
            continue

        # A family required by some OTHER slot is spoken for -- it's a
        # separate requirement, not a substitute for this one.
        required_elsewhere = {
            a.type_family
            for other in mods
            if other is not slot
            for a in other.alternatives
            if a.type_family in ELEMENTAL_RESIST_SWAP_LIFEFORCE
        }

        broadened = set(base_set)
        for alt in slot.alternatives:
            if alt.type_family not in swappable:
                continue
            for sibling in ELEMENTAL_RESIST_SWAP_LIFEFORCE:
                if sibling not in swappable and sibling not in required_elsewhere:
                    broadened |= _sibling_accepted_ids(index, base_tags, alt, sibling)

        own_weight = sum(e.weight for e in pool if e.mod_id in base_set)
        total_weight = sum(e.weight for e in pool if e.mod_id in broadened)
        sibling_weight = total_weight - own_weight
        if sibling_weight <= 0 or total_weight <= 0:
            accepted_sets.append(base_set)
            continue

        # Only the borrowed fraction pays for a swap; anything the slot
        # already accepts is done the moment it lands. With several
        # acceptable destinations, you would convert into the cheapest.
        p_swap = sibling_weight / total_weight
        dest_id = min(
            (ELEMENTAL_RESIST_SWAP_LIFEFORCE[f] for f in swappable),
            key=lambda cid: cost_to_chaos(
                {cid: HARVEST_RESIST_SWAP_LIFEFORCE_AMOUNT}, rates, currency_names
            )[0],
        )
        swap_cost, unpriced = cost_to_chaos(
            {dest_id: HARVEST_RESIST_SWAP_LIFEFORCE_AMOUNT}, rates, currency_names
        )
        extra_cost += p_swap * swap_cost
        wanted = " or ".join(
            sorted(mod_display_text(a) for a in slot.alternatives if a.type_family in swappable)
        )
        extra_steps.append(
            PlanStep(
                description=(
                    f"Roll for ANY elemental resistance, not just '{wanted}'. If an element "
                    f"you don't want lands, Harvest-reforge to swap it over "
                    f"({HARVEST_RESIST_SWAP_LIFEFORCE_AMOUNT} lifeforce of the destination "
                    f"element; tier is preserved, the roll within it isn't). "
                    f"Needed ~{p_swap:.1%} of the time."
                ),
                probability=None,
                cost_chaos=p_swap * swap_cost,
                unpriced=unpriced,
            )
        )
        accepted_sets.append(broadened)

    return accepted_sets, extra_cost, extra_steps


@dataclass
class PlanStep:
    description: str
    probability: float | None
    cost_chaos: float
    unpriced: list[str] = field(default_factory=list)
    """RePoE currency ids referenced in this step that couldn't be priced
    against the poe.ninja snapshot."""
    cost_display: str | None = None
    """What to SHOW for this step's price instead of a chaos/divine
    figure, when the step is paid in a fixed, named currency rather than
    an amount of value — a bench craft costs "4x Exalted Orb", full stop,
    and that's what you hand the bench. Converting it to chaos (or worse,
    to divines) turns a thing you can go and buy into an abstract number
    that also drifts with the market. `cost_chaos` is still set, so plan
    TOTALS and ranking are unaffected; this only changes the display."""
    precondition: bool = False
    """True for a step that must happen before any crafting on either side
    (e.g. "acquire a base with X fractured", or harvest.run_finishing's
    bench-lock) — a pipeline combines one side's steps after the other's,
    so without this flag a precondition that happens to belong to the
    second side in that ordering would be displayed out of order, after
    crafting steps it actually precedes."""
    is_fracture: bool = False
    """True ONLY for `try_fracture`'s own "acquire a base with X
    fractured" step — deliberately separate from `precondition` (which
    `harvest.run_finishing`'s bench-lock step also sets, for its own
    unrelated ordering reason). Confirmed as a real bug via a live
    planner result: `annul_cleanup`'s combined foundation result folds
    in `harvest.run_finishing`'s steps, so checking the shared
    `precondition` flag alone made `_foundation_plus_eldritch` (planner.py)
    think a fracture had already been spent whenever harvest's bench-lock
    step was merely present, wrongly forbidding `eldritch_block_exalt`'s
    own (often cheaper) fracture variant on the other side — and
    separately made `_method_name` (main.py) mislabel the whole pipeline
    "Fractured base + ..." even when no fracture ever happened. This
    field is the one and only correct signal for "a fracture was used
    somewhere in this pipeline"."""
    fractured_generation_type: str | None = None
    """"prefix" or "suffix" — set ONLY alongside `is_fracture=True`, so
    `_method_name` (main.py) can say "Fractured prefix"/"Fractured
    suffix" instead of the generic (and less useful) "Fractured base"."""
    fractured_mod_text: str | None = None
    """The exact display text of the fractured mod — set ONLY alongside
    `is_fracture=True`. `fractured_generation_type` alone only says which
    SIDE was fractured, not which of that side's (possibly 2-3) required
    mods it was; the frontend's step-by-step item preview needs to know
    exactly which one to mark as fractured (vs. crafted/normal)."""
    cost_lines: list[dict] = field(default_factory=list)
    """What this step's price is MADE OF: one entry per currency, as
    `{"label", "count", "unit_chaos"}`. A step that says "~74.4 attempts"
    and then "1.67 div" leaves the reader to trust the arithmetic; with
    this the UI can show "74.4 x Deafening Essence of Woe @ 2.40c = 1.67
    div" and the number becomes checkable. Requested by the user, who
    could not eyeball whether the totals were sane.

    Empty means the step's cost has no simple decomposition (or nobody
    has filled it in yet) -- the UI just shows the total, as before."""
    is_influence_acquisition: bool = False
    """True ONLY for `planner._influenced_base_step` — getting the
    influence onto the item in the first place. Like `is_fracture` and for
    the same display reason: it rides in `crafted_steps` (which a pipeline
    shows LAST) while actually being the very first thing you do, since
    every roll afterwards comes out of the influenced pool. So both the
    API's flattened step list and the frontend wizard hoist it to the
    front. A separate field rather than reusing `precondition`, which
    `harvest.run_finishing`'s bench-lock also sets and which genuinely
    belongs mid-sequence — the exact trap `is_fracture` was split out to
    avoid. It never has to be ordered against `is_fracture`: an influenced
    item cannot be fractured, so no pipeline carries both."""
    is_veiled: bool = False
    """True for the step that actually puts a VEILED modifier on the item
    and unveils it (a Veiled Chaos Orb or a Veiled Exalted Orb).

    A third flag rather than another use of `precondition`, for the same
    reason `is_fracture` and `is_influence_acquisition` are their own
    fields. Two jobs here:

    * the frontend must show that modifier as UNVEILED rather than
      rolled, and it cannot tell from the pool -- a veiled modifier has
      zero spawn weight everywhere, so every weight-based display would
      read it as impossible;
    * `planner` uses it as an INVARIANT. Veiled targets are split out of
      the rollable lists, which means the remaining mods on that side are
      finishable by the ordinary techniques, which means a pipeline can
      be assembled that quietly never unveils anything. Any pipeline
      carrying a veiled target and no step with this flag is dropped."""


@dataclass
class ArchetypeResult:
    name: str
    applicable: bool
    reason: str | None
    steps: list[PlanStep]
    total_cost_chaos: float
    notes: list[str] = field(default_factory=list)
    restart_probability: float = 0.0
    """Chance this phase ends by DESTROYING work an earlier phase did,
    forcing the whole pipeline to start over, rather than by succeeding.

    Nonzero only for techniques that can be forced into an Orb of
    Annulment on a finished item (see harvest's bench-locked reforge:
    when the side the 'Cannot Be Changed' metamod needs fills up, the
    only way forward is an annul that may take a mod you were
    protecting). `total_cost_chaos` is the cost of ONE run, so a caller
    combining phases must divide the combined total by
    (1 - restart_probability) to account for the repeats."""


def swap_note(swap_steps: list[PlanStep]) -> str:
    """The clause to add to a step whose accepted set was widened across
    the elemental resistances by `resist_swap_accepted_sets`.

    Empty when nothing was widened. The probability such a step quotes
    counts ALL THREE elements, so without this the step names one element
    beside a number computed from three, which reads as an error -- and
    the reader cannot tell whether the plan or the number is wrong."""
    if not swap_steps:
        return ""
    return (
        " ANY of the three elemental resistances counts here, which is what the "
        "probability above is measured against -- the swap step below turns "
        "whichever one lands into the element you asked for, keeping its tier."
    )


def cost_lines(
    rates: dict[str, float],
    currency_names: dict[str, str],
    spend: list[tuple[str, float]],
) -> list[dict]:
    """`[(currency_id, count), ...]` -> the per-step breakdown. Prices
    each currency ONCE, at the same rates the total came from, so the
    lines always add up to the step's own cost rather than being a
    re-derivation that can drift from it."""
    out: list[dict] = []
    for currency_id, count in spend:
        if count <= 0:
            continue
        unit, unpriced = cost_to_chaos({currency_id: 1}, rates, currency_names)
        if unpriced or unit <= 0:
            continue
        out.append({
            "label": currency_names.get(currency_id, currency_id),
            "count": count,
            "unit_chaos": unit,
        })
    return out


def not_applicable(name: str, reason: str) -> ArchetypeResult:
    return ArchetypeResult(
        name=name, applicable=False, reason=reason, steps=[], total_cost_chaos=0.0
    )


def build_bench_by_group(
    index: RepoeIndex,
    item_class: str,
    generation_type: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> dict[str, tuple[float, dict, str]]:
    """Cheapest priced bench-craft option per modifier group, for this
    item_class/generation_type. Computed ONCE per `run()` call and reused
    across every trial and every retry within a trial — the bench options
    and their prices never change between attempts, only which groups are
    excluded does (handled per-call in `_find_highest_weight_block`).
    Rebuilding this per-call was previously the dominant cost of the whole
    simulation (millions of redundant `cost_to_chaos` calls)."""
    bench_by_group: dict[str, tuple[float, dict, str]] = {}
    for option in index.bench_options_by_class.get(item_class, []):
        mod_id = option["actions"].get("add_explicit_mod")
        if not mod_id:
            continue
        mod = index.mods.get(mod_id)
        if not mod or mod.get("generation_type") != generation_type:
            continue
        cost_chaos, unpriced = cost_to_chaos(option["cost"], rates, currency_names)
        if unpriced:
            continue
        # The price in the currency you actually hand the bench ("4x
        # Exalted Orb"). Carried alongside the chaos figure because the
        # chaos value of a bench craft is close to meaningless to act on —
        # 4 Exalted Orbs price at ~8c, which tells a player nothing about
        # what to go and buy.
        native = " + ".join(
            f"{amount}x {currency_names.get(cid, cid)}" for cid, amount in option["cost"].items()
        )
        for g in mod.get("groups", []):
            if g not in bench_by_group or cost_chaos < bench_by_group[g][0]:
                bench_by_group[g] = (cost_chaos, mod, native)
    return bench_by_group


def find_highest_weight_block(
    bench_by_group: dict[str, tuple[float, dict, str]],
    group_weight: dict[str, float],
    exclude_groups: set[str],
) -> tuple[float, dict, set[str], str] | None:
    """The highest-*weight* group in `own_pool` (excluding `exclude_groups`)
    that also has a priced bench-craft option — the real technique blocks
    whatever removes the most competing weight, not whatever's cheapest to
    craft."""
    # `group_weight` is built once per run() and handed in: a group's own
    # weight never depends on which OTHER groups are excluded, so
    # excluding one only removes it from consideration. Rebuilding the
    # whole mapping from `own_pool` on every call (334,591 times in one
    # real plan, 5.1s of pure re-summing) computed the identical numbers
    # each time.
    candidates = [
        g
        for g in group_weight
        if g not in exclude_groups
        and g in bench_by_group
        and not (set(bench_by_group[g][1].get("groups", [])) & exclude_groups)
    ]
    if not candidates:
        return None
    best_group = max(candidates, key=lambda g: group_weight[g])
    cost_chaos, mod, native_cost = bench_by_group[best_group]
    return cost_chaos, mod, set(mod.get("groups", [])), native_cost


#: "Can have up to 3 Crafted Modifiers". A SUFFIX, so it always costs a
#: suffix slot no matter which side the extra bench crafts go on.
MULTIMOD_MOD_ID = "StrIntMasterItemGenerationCanHaveMultipleCraftedMods"

#: What multimod raises the crafted-modifier limit to. It counts as one
#: of the three itself, so it buys TWO more, not three.
MULTIMOD_LIMIT = 3


def multimod_step(
    index: RepoeIndex,
    item_class: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> tuple[PlanStep, float] | None:
    """The bench-craft step (and priced cost) for multimod, or None when
    this class cannot craft it or its currency is unpriced.

    Deliberately the same shape as `bench_lock_step`, because it is the
    same lookup: an `add_explicit_mod` bench option matched by mod id and
    priced through `cost_to_chaos`.

    An item carries ONE crafted modifier without this. Nothing in the
    planner enforced that before -- two bench-crafted targets reserved
    two slots, paid two bench prices, and described an item that cannot
    exist -- so wiring this in is a latent-bug fix as much as a feature.
    """
    option = next(
        (
            o
            for o in index.bench_options_by_class.get(item_class, [])
            if o["actions"].get("add_explicit_mod") == MULTIMOD_MOD_ID
        ),
        None,
    )
    if option is None:
        return None
    cost_chaos, unpriced = cost_to_chaos(option["cost"], rates, currency_names)
    if unpriced:
        return None
    step = PlanStep(
        description=(
            "Bench-craft 'Can have up to 3 Crafted Modifiers'. An item carries only one "
            "bench craft without it, and this plan needs more than one. It is a suffix, "
            "so it costs a suffix slot as well as its price."
        ),
        probability=None,
        cost_chaos=cost_chaos,
        precondition=True,
    )
    return step, cost_chaos
