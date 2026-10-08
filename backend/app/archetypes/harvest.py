"""ALGORITHM_PLAN.md §5 — harvest (foundation role only, for now): reroll
a rare item with a Harvest "Reforge... including a [category] modifier"
craft until every required mod on one side lands simultaneously.

Ground truth for the craft-category list, costs, and the category ->
implicit_tags mapping: see the reference_harvest_crafts memory (the full
craft table, pasted by the user, cross-checked against RePoE — every
category name turned out to be an exact 1:1 match to an implicit_tags
value already used throughout app/fossils.py, e.g. "Fire" -> "fire",
"Defence" -> "defences" being the one spelling difference). Verified live
that every category tag has real mod coverage in index.normal_mods (20
to 1145 mods per tag, none empty).

Mechanic model (a documented approximation — NOT independently verified
against Craft of Exile/poedb the way app/fossils.py was): a reforge
guarantees ONE random mod tagged with the chosen category lands
somewhere among the rolled mods. It does NOT guarantee which specific
category member, or which side (prefix/suffix) it lands on.

An earlier version of this module simplified the "which side" question
by only ever considering category members on the SAME side as
`side.generation_type`, treating the guaranteed slot as certain to help
this side. Confirmed wrong by the user against a real planner result:
that inflated the reported probability, since the real mechanic draws
the guaranteed slot from the WHOLE item's category-tagged pool (both
sides combined) — some fraction of the time it lands on the OTHER side
instead, contributing nothing to this side and leaving one of its slots
to be filled by ordinary, unassisted (possibly wrong) rolling. Now
modeled as two exact-probability branches, weighted by
`category_weight_<own side>/category_weight_total`:

- **Guarantee lands on `side.generation_type`** (this is what the
  original single-branch version always assumed): the guaranteed slot
  is an ADDITIONAL forced slot (same accounting as essence's own forced
  mod or a fractured mod elsewhere in this codebase) whose OUTCOME is a
  weighted random draw over this side's category-tagged pool members —
  unlike essence, where the forced mod is a single deterministic target.
  With probability (sum of weight of THIS side's required mods that are
  also category-tagged) / (category-tagged weight on this side), it
  lands on one of our own required mods directly; otherwise it lands on
  some other category member — still consumes a slot, doesn't directly
  satisfy anything of ours (its own group is NOT excluded from the
  remaining pool in this sub-branch, since which specific mod it hit is
  unknown — a small, conservative simplification, same spirit as
  craft_sim.py's junk-bucket approximation), and every required mod must
  still be hit via the remaining ordinary rolling.
- **Guarantee lands on the other side** (the branch that was missing
  entirely before): no forced assist for `side` at all this attempt —
  every required mod must be hit by fully ordinary, unassisted rolling,
  while the other polarity gets an extra (irrelevant-to-us) forced
  filler slot instead. This naturally reduces the branch-weighting to
  the old always-own-side behavior whenever the category genuinely has
  zero presence on the other side (a strict generalization, not a
  replacement, of the original model).

No fracture support in this pass (v1 scope, matches "starter foundation
role" — fracture could combine with harvest the same way it does with
chaos_spam/fossil_combo, but that's follow-up work, not this pass).

Finishing role (`run_finishing`): the real "Add a new [category]
modifier and remove another random modifier" craft turned out NOT to be
a clean augment-into-an-open-slot the way ALGORITHM_PLAN.md's original
sketch assumed (it removes an existing mod as part of the same action,
exact conditions still unconfirmed — see reference_harvest_crafts
memory), so it's not used here. Instead: bench-craft the universal
"Prefixes/Suffixes Cannot Be Changed" metamod (see
`base.bench_lock_step`) on the SAME side being finished, protecting its
already-good mods, then run the same per-category reforge search as the
foundation role to fill the side's own remaining open slot(s) — "Cannot
Be Changed" only protects EXISTING mods of that polarity, it doesn't
block a new one from landing in a slot that's still open. Wired into
planner.py via annul_cleanup's essence+harvest-finish split (see
annul_cleanup_wiring memory) for the 3-required-mod case; not yet used
as a finishing option for any other foundation technique.

The reforge is a genuine whole-item reroll (removes and regenerates
EVERY mod on the item, not just the side being reforged — see "Mechanic
model" above), which also strips the "Cannot Be Changed" crafted mod
itself each time it's used, even on the attempt that respects it for
that one reroll. So the lock isn't a one-time cost: it must be paid for
and re-applied before every single reforge attempt the search needs on
average — confirmed by the user against their own real crafting
experience, after an earlier version of this function priced it only
once and silently undercounted the total cost.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from app.archetypes.base import (
    SLOT_ALTERNATIVE_SEPARATOR,
    mod_display_text,
    accepted_mod_ids_for_target,
    accepted_mod_ids_for_slot,
    cost_lines,
    swap_note,
    ArchetypeResult,
    PlanStep,
    SideTarget,
    bench_lock_step,
    try_fracture,
    slot_display_text,
    not_applicable,
    resist_swap_accepted_sets,
)
from app.craft_sim import AFFIX_COUNT_DISTRIBUTION, MAX_PER_SIDE, exact_hit_prob
from app.archetypes.eldritch_block_exalt import ELDRITCH_ANNULMENT_ORB_ID
from app.currency import (
    ANNULMENT_ORB_ID,
    HARVEST_LIFEFORCE_CRYSTALLISED_ID,
    HARVEST_LIFEFORCE_PRIMAL_ID,
    HARVEST_LIFEFORCE_VIVID_ID,
    HARVEST_LIFEFORCE_WILD_ID,
    cost_to_chaos,
)
from app.mod_resolver import TargetModResolution
from app.pool import PoolEntry, expected_attempts
from app.repoe_data import RepoeIndex

NAME = "harvest"

# Craft-category display name -> implicit_tags value (verified 1:1 —
# see module docstring). "Defence" is the one case where the craft's own
# label differs from RePoE's tag spelling ("defences").
CATEGORY_TAGS: dict[str, str] = {
    "Fire": "fire",
    "Cold": "cold",
    "Lightning": "lightning",
    "Physical": "physical",
    "Life": "life",
    "Defence": "defences",
    "Chaos": "chaos",
    "Attack": "attack",
    "Caster": "caster",
    "Speed": "speed",
    "Critical": "critical",
    "Minion": "minion",
    "Elemental": "elemental",
    "Attribute": "attribute",
    "Mana": "mana",
    "Drop": "drop",
}

# category -> {lifeforce currency id: amount} per attempt (reference_harvest_crafts memory).
CATEGORY_COST: dict[str, dict[str, int]] = {
    "Fire": {HARVEST_LIFEFORCE_WILD_ID: 50},
    "Cold": {HARVEST_LIFEFORCE_VIVID_ID: 50},
    "Lightning": {HARVEST_LIFEFORCE_PRIMAL_ID: 50},
    "Physical": {HARVEST_LIFEFORCE_VIVID_ID: 50},
    "Life": {HARVEST_LIFEFORCE_WILD_ID: 75},
    "Defence": {HARVEST_LIFEFORCE_PRIMAL_ID: 75},
    "Chaos": {HARVEST_LIFEFORCE_VIVID_ID: 100},
    "Attack": {HARVEST_LIFEFORCE_WILD_ID: 75},
    "Caster": {HARVEST_LIFEFORCE_PRIMAL_ID: 75},
    "Speed": {HARVEST_LIFEFORCE_VIVID_ID: 150},
    "Critical": {HARVEST_LIFEFORCE_PRIMAL_ID: 150},
    "Minion": {HARVEST_LIFEFORCE_PRIMAL_ID: 200, HARVEST_LIFEFORCE_CRYSTALLISED_ID: 3},
    "Elemental": {HARVEST_LIFEFORCE_WILD_ID: 200, HARVEST_LIFEFORCE_CRYSTALLISED_ID: 1},
    "Attribute": {HARVEST_LIFEFORCE_VIVID_ID: 200, HARVEST_LIFEFORCE_CRYSTALLISED_ID: 2},
    "Mana": {HARVEST_LIFEFORCE_PRIMAL_ID: 200, HARVEST_LIFEFORCE_CRYSTALLISED_ID: 2},
    "Drop": {HARVEST_LIFEFORCE_VIVID_ID: 200, HARVEST_LIFEFORCE_CRYSTALLISED_ID: 1},
}


@dataclass(frozen=True)
class LockContext:
    """What the dead-end model needs about a bench-locked reforge.

    `locked_side` is the polarity protected by "Cannot Be Changed": its
    mods survive every reforge. `metamod_side` is the polarity the
    metamod ITSELF occupies, always the opposite one, because "Suffixes
    Cannot Be Changed" is a prefix and "Prefixes Cannot Be Changed" is a
    suffix. That makes `metamod_side` the side which must have a free
    slot for the lock to be craftable at all -- the thing that can
    strand the whole technique (see `_dead_end`).

    `protected_count` is how many mods on the item an Annulment must not
    destroy: the ones an earlier phase already landed and this phase is
    preserving.
    """

    locked_side: str
    metamod_side: str
    protected_count: int
    lock_cost_per_application: float
    annul_cost: float
    eldritch_annul_cost: float | None = None
    """An ELDRITCH Orb of Annulment's price, when the item can take one:
    one of the four eldritch-craftable armour classes, carrying none of
    the six influences (planner gates this exactly as
    `eldritch_block_exalt` does). `None` means it cannot.

    It matters for ONE of the two ways a reforge strands the item, and
    there it is decisive. When the metamod's own side comes out full, the
    slot has to be freed on THAT side -- which holds no protected
    modifier, because everything being protected is on the other one. A
    plain Annulment draws from the whole item and so can destroy the work
    instead (a restart); an eldritch one is scoped to a single polarity,
    cannot reach the protected side at all, and frees the slot in exactly
    one orb with nothing at risk.

    Deliberately NOT used for the other mode, where the junk sits in the
    slot you needed on the PROTECTED side: scoping the orb to that side
    would concentrate it on the very modifiers being preserved, where a
    plain orb's wider draw dilutes the danger. Two different accidents,
    two different right answers."""
    immune_own: int = 0
    """Fractured modifiers on the side being FILLED."""
    immune_other: int = 0
    """Fractured modifiers on the opposite side.

    A fractured modifier cannot be removed by anything -- an Orb of
    Annulment can't take it -- so it is invisible to the annul that
    clears a dead end: it never frees a slot, it is never the protected
    mod destroyed, and it isn't in the pool the orb draws from. It does
    still occupy its slot, which is why it counts toward a side being
    full and is NOT removed from the count distribution.

    Leaving it in the orb's pool overstated the restart risk on every
    plan that fractures anything."""


def _side_count_distribution(
    own_pool: list[PoolEntry],
    other_pool: list[PoolEntry],
    own_forced: int,
    other_forced: int,
    guaranteed_own_p: float | None = None,
) -> dict[tuple[int, int], float]:
    """P(own side ends with i mods, other side with j) after one reforge.

    Needed to answer "did this attempt leave a free slot for the
    metamod?", which a single hit probability cannot say. Each draw is
    assigned to a side in proportion to that side's total pool weight,
    capped at MAX_PER_SIDE -- the junk-bucket approximation this codebase
    already uses elsewhere (craft_sim's own docstring), ignoring how one
    draw's group exclusion shifts the REMAINING side weights. That
    second-order effect moves the side split by a few percent at most,
    while the quantity being derived from it is itself a coarse
    "is this side full" indicator.

    `guaranteed_own_p` is the exception to the weight split, and it is
    not second-order: a Harvest reforge FORCES one modifier of the chosen
    category, and that modifier lands where the category exists, which is
    often one side only. Reforge Fire on boots is the clean case -- every
    fire-tagged modifier on boots is a tier of Fire Resistance, a SUFFIX,
    so the guaranteed draw always lands on the suffixes and never on the
    prefixes. Splitting it by pool weight instead had the model believing
    a Fire reforge might fill the prefix side, which it cannot, and the
    stranding probabilities built on top were wrong in both directions.
    Reported by the user, who knew the boots fire pool by heart.

    Pass `_try_category`'s own `p_land_own`; `None` keeps the old
    unguaranteed behaviour (which is what `run`, the foundation role,
    wants).
    """
    w_own = sum(e.weight for e in own_pool)
    w_other = sum(e.weight for e in other_pool)
    dist: dict[tuple[int, int], float] = {}
    for total, p_total in AFFIX_COUNT_DISTRIBUTION.items():
        draws = max(0, total - own_forced - other_forced)
        states = {(min(own_forced, MAX_PER_SIDE), min(other_forced, MAX_PER_SIDE)): 1.0}
        if guaranteed_own_p is not None and draws > 0:
            nxt: dict[tuple[int, int], float] = {}
            for (o, t_), p in states.items():
                own_room, other_room = o < MAX_PER_SIDE, t_ < MAX_PER_SIDE
                # Where the category actually exists, unless that side is
                # already full -- then it has to go to the other one, and
                # if neither has room the draw simply does not happen.
                p_own = guaranteed_own_p if own_room else 0.0
                p_other = (1.0 - guaranteed_own_p) if other_room else 0.0
                if p_own + p_other <= 0:
                    nxt[(o, t_)] = nxt.get((o, t_), 0.0) + p
                    continue
                scale = p / (p_own + p_other)
                if p_own > 0:
                    nxt[(o + 1, t_)] = nxt.get((o + 1, t_), 0.0) + p_own * scale
                if p_other > 0:
                    nxt[(o, t_ + 1)] = nxt.get((o, t_ + 1), 0.0) + p_other * scale
            states = nxt
            draws -= 1
        for _ in range(draws):
            nxt: dict[tuple[int, int], float] = {}
            for (o, t), p in states.items():
                ow = w_own if o < MAX_PER_SIDE else 0.0
                tw = w_other if t < MAX_PER_SIDE else 0.0
                if ow + tw <= 0:
                    nxt[(o, t)] = nxt.get((o, t), 0.0) + p
                    continue
                if ow > 0:
                    nxt[(o + 1, t)] = nxt.get((o + 1, t), 0.0) + p * ow / (ow + tw)
                if tw > 0:
                    nxt[(o, t + 1)] = nxt.get((o, t + 1), 0.0) + p * tw / (ow + tw)
            states = nxt
        for k, p in states.items():
            dist[k] = dist.get(k, 0.0) + p_total * p
    return dist


def _annul_free_slot(freeable: int, protected: int, neutral: int) -> tuple[float, float]:
    """(expected Annulments, P(a protected mod is destroyed)) to open one
    slot on a side that has filled up.

    An Annulment removes a uniformly random mod from the WHOLE item (the
    same mechanic annul_cleanup.py models), and at this point the metamod
    is already gone -- the reforge stripped it -- so nothing is shielded.
    `freeable` mods unstick us, `protected` ones are the mods an earlier
    phase landed and losing one means starting over, `neutral` ones waste
    the orb and leave us still stuck.
    """
    total = freeable + protected + neutral
    if total <= 0 or freeable <= 0:
        return 0.0, 1.0  # nothing can unstick this item
    p_lose = protected / total
    p_waste = neutral / total
    if neutral <= 0:
        return 1.0, p_lose
    sub_expected, sub_restart = _annul_free_slot(freeable, protected, neutral - 1)
    return 1.0 + p_waste * sub_expected, p_lose + p_waste * sub_restart


def _dead_end(
    lock: LockContext,
    side_generation_type: str,
    counts: dict[tuple[int, int], float],
) -> tuple[float, float, float, float, float]:
    """(expected PLAIN Annulments per FAILED attempt, expected ELDRITCH
    Annulments, P(restart) per failed attempt, P(the attempt strands the
    item at all), and of that last one the share that is mode 1 below)
    for a bench-locked reforge.

    The two modes are reported separately because they are different
    accidents and a plan that describes one while quoting the total of
    both is simply wrong: on a prefix-filling craft the quoted figure was
    61.7%, which is nearly all mode 2, under a sentence describing mode 1
    ("a reforge fills the suffixes completely 61.7% of the time") -- and a
    reforge cannot fill the suffixes anywhere near that often. Caught by
    the user.

    Two ways a failed attempt strands the item, both flagged by the user:

    1. The metamod's own side came out full, so "Cannot Be Changed"
       cannot be re-crafted for the next attempt.
    2. Only when the locked side is the side being FILLED (the
       annul_cleanup shape): junk landed in the open slot we needed.
       Because that side is protected, the junk now survives every
       subsequent reforge, so the slot is gone for good.

    Either way the only way forward is an Annulment, which may take one
    of the mods being protected.
    """
    expected_annuls = 0.0
    expected_eldritch = 0.0
    p_restart = 0.0
    p_stuck = 0.0
    p_metamod_blocked = 0.0
    own_is_locked = lock.locked_side == side_generation_type
    for (own_count, other_count), p in counts.items():
        own_full = own_count >= MAX_PER_SIDE
        other_full = other_count >= MAX_PER_SIDE
        metamod_blocked = own_full if lock.metamod_side == side_generation_type else other_full
        slot_lost = own_is_locked and own_full
        if not (metamod_blocked or slot_lost):
            continue
        if metamod_blocked:
            p_metamod_blocked += p
        # Removing a mod from a full, unprotected side is what unsticks
        # the item; the protected mods are the ones we must not hit.
        # Fractured mods sit in neither group and outside the orb's pool
        # entirely (see LockContext.immune_own).
        immune_protected = lock.immune_own if own_is_locked else lock.immune_other
        protected = max(0, lock.protected_count - immune_protected)
        freeable = 0
        if lock.metamod_side == side_generation_type:
            freeable += own_count - (lock.protected_count if own_is_locked else 0)
            if not own_is_locked:
                freeable -= lock.immune_own
        elif other_full:
            freeable += other_count - (0 if own_is_locked else lock.protected_count)
            if own_is_locked:
                freeable -= lock.immune_other
        if slot_lost:
            freeable = max(freeable, own_count - lock.protected_count - lock.immune_own)
        freeable = max(0, freeable)
        total_mods = max(0, own_count + other_count - lock.immune_own - lock.immune_other)
        neutral = max(0, total_mods - freeable - protected)
        # Mode 1 with an eldritch orb: the slot has to open on the
        # metamod's own side, which holds nothing protected, so one
        # scoped orb does it and nothing can be lost.
        if metamod_blocked and not slot_lost and lock.eldritch_annul_cost is not None:
            expected_eldritch += p
            p_stuck += p
            continue
        e_annuls, restart = _annul_free_slot(freeable, protected, neutral)
        expected_annuls += p * e_annuls
        p_restart += p * restart
        p_stuck += p
    return expected_annuls, expected_eldritch, p_restart, p_stuck, p_metamod_blocked


# --- public aliases -------------------------------------------------
#
# `app/archetypes/veiled.py` models a Veiled Chaos Orb, which is the same
# shape as a bench-locked Harvest reforge: lock one side, reroll the
# whole item, repay the lock because the reroll strips it. Rather than
# fork this machinery (and fork its bugs -- both of the errors the user
# caught in it were in exactly these two functions), it imports them.
# Aliases rather than renames so every existing call site is untouched.
side_count_distribution = _side_count_distribution
dead_end = _dead_end
annul_free_slot = _annul_free_slot


def _try_category(
    index: RepoeIndex,
    base_tags: set[str],
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int,
    suffix_forced: int,
    category: str,
    lock: LockContext | None = None,
) -> ArchetypeResult | None:
    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    other_pool = suffix_pool if side.generation_type == "prefix" else prefix_pool
    accepted_sets, swap_cost, swap_steps = resist_swap_accepted_sets(
        index, base_tags, own_pool, side.mods, rates, currency_names
    )
    if any(not s for s in accepted_sets):
        return None

    tag = CATEGORY_TAGS[category]

    def category_weight_of(pool: list[PoolEntry]) -> float:
        return sum(
            e.weight for e in pool if tag in (index.mods.get(e.mod_id, {}).get("implicit_tags") or [])
        )

    category_entries = [
        e for e in own_pool if tag in (index.mods.get(e.mod_id, {}).get("implicit_tags") or [])
    ]
    category_weight_own = sum(e.weight for e in category_entries)
    if category_weight_own <= 0:
        return None  # no eligible mod for this category on this side/base at all -- never helps

    # The guaranteed slot is a draw over the WHOLE item's category-tagged
    # pool, not just this side's (see module docstring) -- p_land_own
    # naturally reduces to 1.0 when the category has zero presence on
    # the other side, so this is a strict generalization of the old
    # always-own-side assumption, not a behavior change for that case.
    category_weight_other = category_weight_of(other_pool)

    # ...but a side with NO OPEN SLOT is out of the draw entirely. The
    # guaranteed mod has to physically land somewhere, so when one side
    # is full every category member on it is ineligible and the whole
    # guarantee is forced onto the side that still has room.
    #
    # This is the mechanic behind the standard lock-and-reforge trick,
    # confirmed by the user: with 3 prefixes on the item and "Prefixes
    # Cannot Be Changed" crafted, a Reforge Life can only produce a life
    # SUFFIX (life regen rate / life regen per second), because no new
    # prefix can land anywhere. Weighting by category weight alone
    # reported that as a partial assist -- on a real Amethyst Ring it
    # handed 63.6% of a Life guarantee to life-regen suffixes while the
    # suffix side was locked and full, pricing a certainty as roughly a
    # one-in-three chance.
    #
    # Both sides are tested rather than just the other one: run() can be
    # called with a fully crafted-forced own side too, and a guarantee
    # cannot land there either.
    own_forced_here = prefix_forced if side.generation_type == "prefix" else suffix_forced
    other_forced_here = suffix_forced if side.generation_type == "prefix" else prefix_forced
    eligible_own = category_weight_own if own_forced_here < MAX_PER_SIDE else 0.0
    eligible_other = category_weight_other if other_forced_here < MAX_PER_SIDE else 0.0
    eligible_total = eligible_own + eligible_other
    if eligible_total <= 0:
        return None  # the guaranteed mod has nowhere to land on this item
    p_land_own = eligible_own / eligible_total
    p_land_other = 1.0 - p_land_own

    # Can the elemental widening actually happen on this attempt? The
    # note that explains it must not appear when it cannot.
    #
    # Reforge CHAOS with one slot to fill is the case that exposed this:
    # the guaranteed modifier is chaos-tagged, so it is a Chaos
    # Resistance, and the slot is full once it lands -- an elemental
    # resistance has no way in, and telling the reader "any of the three
    # elemental resistances counts" is simply false there. It IS true for
    # Reforge Fire, whose guarantee is itself one of the widened
    # modifiers. Reported by the user after adding chaos resistance as an
    # alternative. The widening can also fire through the ORDINARY draws,
    # but only when this side has more than one slot to fill -- with one
    # slot the guarantee takes it.
    original_accepted: set[str] = set()
    for m in side.mods:
        original_accepted |= accepted_mod_ids_for_slot(m)
    widened_ids = set().union(*accepted_sets) - original_accepted if accepted_sets else set()
    widening_live = bool(widened_ids & {e.mod_id for e in category_entries}) or len(side.mods) > 1
    if not widening_live:
        # Undo it completely, not just hide the sentence: a swap that
        # cannot happen must not widen the accepted set, must not add its
        # expected cost, and must not get a step of its own telling the
        # reader to do it.
        accepted_sets = [accepted_mod_ids_for_slot(m) for m in side.mods]
        swap_cost, swap_steps = 0.0, []

    per_target_hit_weight = [
        sum(e.weight for e in category_entries if e.mod_id in accepted) for accepted in accepted_sets
    ]
    p_direct_hit = sum(per_target_hit_weight) / category_weight_own

    guaranteed_prefix_forced = prefix_forced + (1 if side.generation_type == "prefix" else 0)
    guaranteed_suffix_forced = suffix_forced + (1 if side.generation_type == "suffix" else 0)

    p_given_own = 0.0
    for i, w in enumerate(per_target_hit_weight):
        if w <= 0:
            continue
        remaining = [s for j, s in enumerate(accepted_sets) if j != i]
        p_rest = (
            exact_hit_prob(
                prefix_pool, suffix_pool, side.generation_type, remaining,
                prefix_forced=guaranteed_prefix_forced, suffix_forced=guaranteed_suffix_forced,
            )
            if remaining
            else 1.0
        )
        p_given_own += (w / category_weight_own) * p_rest

    # The guarantee landed on our side but not on a mod we wanted. Split
    # that mass by whether the mod it hit BLOCKS one of our targets.
    #
    # A rolled mod consumes its whole mutual-exclusion group, so if the
    # guarantee lands on another tier of a family we still need, that
    # family can never roll this attempt and the attempt is already dead.
    # The previous version let the ordinary rolls try for it anyway,
    # granting a second chance that does not exist. On an Amethyst Ring
    # every one of the 8 life prefixes is in the single IncreasedLife
    # group, so "Reforge Life with the suffixes full" is exactly 1/8 to
    # deliver T1 life; the unblocked model reported 13.11% instead of
    # 12.50% (+4.8%), caught by the user doing the arithmetic by hand.
    #
    # Entries whose groups miss every target keep the old treatment (no
    # group exclusion for the ordinary rolls) -- the documented
    # conservative simplification -- so they still share ONE
    # exact_hit_prob call instead of needing one per group.
    groups_by_mod = {e.mod_id: set(e.groups) for e in own_pool}

    def kills_a_target(entry_groups: set[str]) -> bool:
        """True when this guaranteed mod leaves some target with no
        reachable accepted mod at all, making the attempt unwinnable."""
        for accepted in accepted_sets:
            if not any(not (groups_by_mod.get(m, set()) & entry_groups) for m in accepted):
                return True
        return False

    blocked_weight = 0.0
    neutral_weight = 0.0
    for e in category_entries:
        if any(e.mod_id in accepted for accepted in accepted_sets):
            continue  # direct-hit mass, already accounted for above
        if kills_a_target(set(e.groups)):
            blocked_weight += e.weight  # contributes exactly zero
        else:
            neutral_weight += e.weight

    if neutral_weight > 0:
        p_rest_all = exact_hit_prob(
            prefix_pool, suffix_pool, side.generation_type, accepted_sets,
            prefix_forced=guaranteed_prefix_forced, suffix_forced=guaranteed_suffix_forced,
        )
        p_given_own += (neutral_weight / category_weight_own) * p_rest_all

    # Guarantee landed on the OTHER side instead: no forced assist at all
    # for `side` this attempt (the +1 goes to the other polarity, an
    # extra filler mod there that's irrelevant to us) -- every required
    # mod on `side` must be hit by ordinary, unassisted rolling. This is
    # the branch the pre-fix model didn't have at all, and it's what
    # actually captures a random (possibly wrong) mod filling a slot the
    # old model assumed was a guaranteed hit.
    other_branch_prefix_forced = prefix_forced + (1 if side.generation_type == "suffix" else 0)
    other_branch_suffix_forced = suffix_forced + (1 if side.generation_type == "prefix" else 0)
    p_given_other = exact_hit_prob(
        prefix_pool, suffix_pool, side.generation_type, accepted_sets,
        prefix_forced=other_branch_prefix_forced, suffix_forced=other_branch_suffix_forced,
    )

    p_total = p_land_own * p_given_own + p_land_other * p_given_other
    if p_total <= 0:
        return None

    per_attempt_cost, unpriced = cost_to_chaos(CATEGORY_COST[category], rates, currency_names)

    # A bench-locked reforge can END BADLY rather than merely failing: if
    # the side the metamod needs comes out full (or, when the locked side
    # is the one being filled, junk lands in the slot we needed and is
    # then protected forever), the only way onward is an Annulment that
    # may destroy a mod an earlier phase landed. So success is a RACE
    # between hitting and being stranded, not a plain geometric wait.
    #
    # This is charged inside the per-category search for the same reason
    # the lock cost is: a category needing many more attempts runs the
    # stranding risk many more times, so ranking categories without it
    # picks the wrong one.
    dead_end_annuls = 0.0
    dead_end_eldritch = 0.0
    p_strand = 0.0
    p_fill = 0.0
    p_metamod_blocked = 0.0
    if lock is not None:
        # PHYSICAL modifiers only -- what is actually on the item while
        # the reforge happens. `*_forced_here` also counts slots merely
        # RESERVED for a bench craft made at the end, and a reserved slot
        # does not stop the reforge putting something there: the modifier
        # is not on the item yet (the user's own rule, applied to slots
        # rather than the pool). Counting it as occupied made the reforge
        # appear to add NOTHING two thirds of the time -- so no junk
        # landed, no annul was needed, and the whole stranding model was
        # far too cheap. On the boots that prompted this, a Fire reforge
        # always fills the open suffix slot, so a miss ALWAYS leaves junk
        # in it; the model said that happened a third of the time.
        own_is_locked_here = lock.locked_side == side.generation_type
        physical_own = (lock.protected_count if own_is_locked_here else 0) + lock.immune_own
        physical_other = (
            (0 if own_is_locked_here else lock.protected_count) + lock.immune_other
        )
        counts = _side_count_distribution(
            own_pool, other_pool,
            own_forced=physical_own,
            other_forced=physical_other,
            # The guaranteed modifier lands where the category exists,
            # which `p_land_own` already works out above.
            guaranteed_own_p=p_land_own,
        )
        dead_end_annuls, dead_end_eldritch, p_restart_given_stuck, p_fill, p_metamod_blocked = (
            _dead_end(lock, side.generation_type, counts)
        )
        p_strand = (1.0 - p_total) * p_restart_given_stuck

    p_stop = p_total + p_strand
    # Attempts until this run ENDS, by hitting or by being stranded. This
    # is the right basis for one run's cost, but it is NOT the number to
    # show a crafter: it counts runs that died early.
    attempts = expected_attempts(p_total) if p_stop <= 0 else 1.0 / p_stop
    restart_probability = (p_strand / p_stop) if p_stop > 0 else 0.0

    # What to DISPLAY: total reforges across every run, restarts
    # included. That is exactly 1/p_hit, since
    #   (1/p_stop) x 1/(1 - restart) = (1/p_stop) x (p_stop/p_total)
    # and it is also the basis the displayed costs end up on, because
    # callers scale this result's step costs by that same 1/(1 - restart)
    # (see planner._scale_for_restarts). So the shown attempt count and
    # the shown cost describe the same thing, and "~8 reforges at 12.5%
    # each" reads the way a crafter would work it out by hand.
    display_attempts = expected_attempts(p_total)

    reroll_cost = attempts * per_attempt_cost
    annul_cost_total = (
        attempts * (1.0 - p_total) * (
            dead_end_annuls * lock.annul_cost
            + dead_end_eldritch * (lock.eldritch_annul_cost or 0.0)
        )
        if lock is not None
        else 0.0
    )

    # Re-applying "Cannot Be Changed" before EVERY attempt has to be part
    # of THIS candidate's own total, not bolted on after a category was
    # already chosen by lifeforce cost alone: the lock's per-application
    # cost (often ~2 divine) dwarfs any lifeforce difference between
    # categories, so a category needing far MORE expected attempts (hence
    # far more lock re-applications) can otherwise look artificially
    # cheaper than one needing far fewer. `run()` (the foundation role,
    # no lock involved) passes no lock, leaving all of this a no-op.
    lock_cost = (lock.lock_cost_per_application if lock is not None else 0.0) * attempts

    # Built here, not in the run_finishing wrappers, so the attempt count
    # shown is the same one the costs were computed from. The wrappers
    # used to recompute it as 1/p_hit, which stopped matching once the
    # stranding race made the effective count lower.
    lock_steps: list[PlanStep] = []
    if lock is not None:
        polarity = "Prefixes" if lock.locked_side == "prefix" else "Suffixes"
        protects = (
            f"{lock.locked_side}es already on the item; open slots can still be filled"
            if lock.locked_side == side.generation_type
            else f"{lock.locked_side}es you already finished while this side rerolls freely"
        )
        lock_steps.append(PlanStep(
            description=(
                f"Bench-craft '{polarity} Cannot Be Changed' before EVERY reforge attempt "
                f"(~{display_attempts:.1f} times); the reforge strips it each time. It protects the "
                f"{protects}."
            ),
            probability=None,
            cost_chaos=lock_cost,
            # `attempts`, NOT `display_attempts`: the cost this line sits
            # next to is the per-RUN cost, which planner._scale_for_restarts
            # then multiplies by 1/(1-restart) -- exactly the factor that
            # turns `attempts` into `display_attempts`. Using the displayed
            # figure here applied that factor twice and showed 12.51 div of
            # metamods beside a 7.22 div step.
            cost_lines=[{
                "label": f"'{polarity} Cannot Be Changed' bench craft",
                "count": attempts,
                "unit_chaos": lock.lock_cost_per_application,
            }] if lock.lock_cost_per_application > 0 else [],
            precondition=True,
        ))

    annul_steps: list[PlanStep] = []
    if annul_cost_total > 0:
        # Spelled out because the failure mode isn't visible in the cost:
        # a reforge can fill the item, and a full item has nowhere to put
        # the metamod back.
        p_fill_per_failed = (1.0 - p_total) * p_fill
        p_fill_first = (
            p_fill_per_failed / (p_total + p_fill_per_failed)
            if p_total + p_fill_per_failed > 0
            else 0.0
        )
        locked_polarity = "Prefixes" if lock.locked_side == "prefix" else "Suffixes"
        own_polarity_name = f"{side.generation_type}es"
        # The two accidents, each with its OWN probability. Quoting the
        # combined figure under one of the descriptions was how this came
        # to claim a reforge fills the suffixes 61.7% of the time.
        p_slot_lost = max(0.0, p_fill - p_metamod_blocked)
        causes = []
        # SHARES of the stranding, not independent probabilities: the two
        # accidents can happen on the same roll (both sides full), and
        # that overlap is counted once, under the metamod cause. Quoting
        # them as probabilities said "the suffixes come out full 25%"
        # when the true marginal was 33.3%.
        if p_metamod_blocked > 0:
            causes.append(
                f"{p_metamod_blocked / p_fill:.0%} of that is the {lock.metamod_side}es coming "
                f"out full, leaving '{locked_polarity} Cannot Be Changed' no slot to go back into"
            )
        if p_slot_lost > 0:
            causes.append(
                f"the other {p_slot_lost / p_fill:.0%} is the {own_polarity_name} coming out "
                f"full with junk in the slot you needed -- and that side is protected, so the "
                f"junk now survives every later reforge"
            )
        total_plain = display_attempts * (1.0 - p_total) * dead_end_annuls
        total_eldritch = display_attempts * (1.0 - p_total) * dead_end_eldritch
        how = []
        if total_eldritch > 0:
            how.append(
                f"an ELDRITCH Orb of Annulment (~{total_eldritch:.1f} expected) where the slot "
                f"has to open on the {lock.metamod_side}es -- scoped to that one polarity, so it "
                f"cannot reach the {lock.locked_side}es you are protecting, and one orb always "
                f"does it"
            )
        if total_plain > 0:
            how.append(
                f"a plain Orb of Annulment (~{total_plain:.1f} expected) where the junk is in the "
                f"slot you needed on the protected side: the metamod is gone by then, so it draws "
                f"from the whole item"
            )
        annul_steps.append(PlanStep(
            description=(
                f"A reforge can strand the item {p_fill:.1%} of the time: "
                + "; ".join(causes)
                + f". Either way it happens before your modifier lands {p_fill_first:.0%} of the "
                f"time. Free a slot with: "
                + "; and with ".join(how)
                + f". Across the whole craft {restart_probability:.0%} of the time an annul takes "
                f"one you were protecting and you start over. Costs here already include those "
                f"restarts."
            ),
            probability=None,
            cost_chaos=annul_cost_total,
            # Counts, not a total divided by one price: this step can
            # spend two different orbs and dividing by either would
            # misreport both.
            cost_lines=cost_lines(rates, currency_names, [
                (ANNULMENT_ORB_ID, attempts * (1.0 - p_total) * dead_end_annuls),
                (ELDRITCH_ANNULMENT_ORB_ID, attempts * (1.0 - p_total) * dead_end_eldritch),
            ]),
        ))

    # Name only what THIS reforge can actually produce. A slot the player
    # left open to several modifiers ("T2 lightning resistance OR T2
    # chaos resistance") is filled here by the GUARANTEED modifier, and
    # the guarantee is category-tagged -- Reforge Chaos can only ever
    # deliver the chaos one. Listing both made the step promise an
    # outcome that roll cannot give, which is what the user saw.
    #
    # Only when the guaranteed modifier always lands on this side AND
    # there is a single slot to fill is the guarantee the sole source;
    # otherwise ordinary draws can supply the others and the full list is
    # right.
    only_guarantee = len(side.mods) == 1 and p_land_own >= 0.999
    category_ids = {e.mod_id for e in category_entries}

    def _reachable_text(slot) -> str:
        if not only_guarantee:
            return slot_display_text(slot)
        alts = [a for a in slot.alternatives if accepted_mod_ids_for_target(a) & category_ids]
        if not alts or len(alts) == len(slot.alternatives):
            return slot_display_text(slot)
        return SLOT_ALTERNATIVE_SEPARATOR.join(mod_display_text(a) for a in alts)

    names = ", ".join(_reachable_text(m) for m in side.mods)
    step = PlanStep(
        description=(
            f"Harvest-reforge the {side.generation_type}es, guaranteeing a {category} "
            f"modifier, until [{names}] all hit on the same roll (p={p_total:.4%} per "
            f"attempt, ~{display_attempts:.1f} attempts expected)."
            + (swap_note(swap_steps) if widening_live else "")
        ),
        probability=p_total,
        cost_chaos=reroll_cost,
        cost_lines=cost_lines(rates, currency_names, [
            (cid, amount * attempts) for cid, amount in CATEGORY_COST[category].items()
        ]),
        unpriced=unpriced,
    )
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=[*lock_steps, step, *swap_steps, *annul_steps],
        total_cost_chaos=reroll_cost + swap_cost + lock_cost + annul_cost_total,
        restart_probability=restart_probability,
        notes=[
            f"Modeled as a guaranteed {category}-tagged modifier landing somewhere on "
            f"the WHOLE item, restricted to sides with an open slot (p={p_land_own:.2%} it lands "
            f"on the {side.generation_type}es being reforged here, {p_land_other:.2%} it "
            "lands on the other side instead and this side gets no assist that attempt) "
            "plus ordinary weighted rolling for everything else. See "
            "app/archetypes/harvest.py's module docstring for the remaining documented "
            "simplification (no group-exclusion when the guaranteed slot misses within "
            "its own side).",
        ],
    )


def _search_categories(
    index: RepoeIndex,
    base_tags: set[str],
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int,
    suffix_forced: int,
    lock: LockContext | None = None,
) -> list[ArchetypeResult]:
    """Every category (see CATEGORY_TAGS) that produces a viable
    ArchetypeResult, shared by both run() and run_finishing(). Pass
    `lock` is set only by the run_finishing variants (see
    `_try_category`'s own comment) so each candidate's `total_cost_chaos`
    already reflects the full true cost — lets both callers keep using a
    plain `min(candidates, key=lambda r: r.total_cost_chaos)` without
    needing their own separate cost-adjustment logic."""
    candidates: list[ArchetypeResult] = []
    for category in CATEGORY_TAGS:
        result = _try_category(
            index, base_tags, side, prefix_pool, suffix_pool, rates, currency_names,
            prefix_forced, suffix_forced, category,
            lock=lock,
        )
        if result is not None:
            candidates.append(result)
    return candidates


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
    """Reforge one side until every mod it needs lands together,
    optionally locking the hardest of them in with a fracture first.

    The fracture half works exactly as it does for chaos_spam and
    fossil_combo -- the shared `try_fracture` helper, both variants
    priced, cheapest kept -- and was missing here purely as v1 scope.
    Its absence was doing real damage: on a user's Amethyst Ring the
    fracture-less harvest foundation priced at 1020 div where fracturing
    the chaos resistance first brings the same route to ~34 div, because
    one guaranteed suffix removes a factor of ~30 from the odds of the
    other two landing together.
    """
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")

    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool

    def best_for(
        target_side: SideTarget,
        pp: list[PoolEntry],
        sp: list[PoolEntry],
        pf: int,
        sf: int,
        fracture_step: PlanStep | None,
    ) -> ArchetypeResult | None:
        found = _search_categories(
            index, base_tags, target_side, pp, sp, rates, currency_names, pf, sf,
        )
        if not found:
            return None
        best = min(found, key=lambda r: r.total_cost_chaos)
        if fracture_step is None:
            return best
        # A self-fractured base has a real price (base.try_fracture), so
        # it has to be in the total or the fractured variant would look
        # free next to the plain one.
        return replace(
            best,
            steps=[fracture_step, *best.steps],
            total_cost_chaos=best.total_cost_chaos + fracture_step.cost_chaos,
        )

    variants = [
        best_for(side, prefix_pool, suffix_pool, prefix_forced, suffix_forced, None)
    ]

    # None when there is nothing worth fracturing (a single required mod
    # -- fracturing it would leave nothing to roll for).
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
        variants.append(best_for(
            SideTarget(side.generation_type, fracture.remaining),
            f_prefix_pool, f_suffix_pool, f_prefix_forced, f_suffix_forced,
            fracture.step,
        ))

    live = [v for v in variants if v is not None]
    if not live:
        return not_applicable(NAME, "no Harvest reforge category helps this side's targets")
    return min(live, key=lambda r: r.total_cost_chaos)


def run_finishing(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    already_locked: list[TargetModResolution],
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    other_prefix_forced: int = 0,
    other_suffix_forced: int = 0,
    immune_own: int = 0,
    immune_other: int = 0,
    eldritch_annul_cost: float | None = None,
) -> ArchetypeResult:
    """Fill `side`'s own remaining open slot(s) with `side.mods` via a
    bench-locked Harvest reforge, without disturbing `already_locked` —
    real mods a prior technique already landed on this SAME side (e.g. 2
    suffixes from essence_spam). `other_prefix_forced`/
    `other_suffix_forced` are whatever's already fixed on the OTHER
    polarity (e.g. a fracture there) — passed straight through, this
    function doesn't lock or otherwise touch that side. See module
    docstring for the mechanic and planner.py for why this isn't wired
    into the live pipeline yet.
    """
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")
    if len(already_locked) + len(side.mods) > MAX_PER_SIDE:
        return not_applicable(
            NAME, "already-locked mods plus required mods don't fit on this side"
        )

    lock = bench_lock_step(index, item_class, side.generation_type, rates, currency_names)
    if lock is None:
        return not_applicable(
            NAME, "no priced 'Cannot Be Changed' bench option for this item class"
        )
    _lock_step_template, lock_cost_per_application = lock
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return not_applicable(NAME, "Orb of Annulment isn't priced for this league")

    locked_groups: set[str] = set()
    for t in already_locked:
        for a in t.alternatives:
            if a.resolved is not None:
                locked_groups |= set(index.mods.get(a.resolved.mod_id, {}).get("groups", []))
    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    reduced_own_pool = [e for e in own_pool if not (set(e.groups) & locked_groups)]
    reduced_prefix_pool, reduced_suffix_pool = (
        (reduced_own_pool, suffix_pool)
        if side.generation_type == "prefix"
        else (prefix_pool, reduced_own_pool)
    )

    own_forced = len(already_locked)
    prefix_forced = other_prefix_forced + (own_forced if side.generation_type == "prefix" else 0)
    suffix_forced = other_suffix_forced + (own_forced if side.generation_type == "suffix" else 0)

    # The reforge is a genuine whole-item reroll (see module docstring) --
    # it removes the "Cannot Be Changed" crafted mod along with everything
    # else each time it's used, even on the attempt that respects it for
    # THAT reroll. So it isn't a one-time cost: it must be re-applied
    # before every single reforge attempt, confirmed by the user against
    # their own real crafting experience (previously modeled as paid
    # once, silently undercounting the total cost by however many retries
    # the reforge search needed). Passed into `_search_categories` so
    # each candidate's own `total_cost_chaos` already reflects the full
    # true cost — picking a category on lifeforce cost alone (as this
    # used to) compares the wrong number: the lock's per-application cost
    # (often ~2 divine) dwarfs any lifeforce difference between
    # categories, so a category needing far MORE expected attempts (hence
    # far more lock re-applications) could look artificially cheaper than
    # one needing far fewer. Confirmed via a real example: a broad
    # "Attack" category needing ~58-80 attempts was being chosen over a
    # narrow "Speed"/"Critical" category needing ~6-8, because only the
    # lifeforce cost (a few chaos either way) was being compared while
    # the lock cost was added only after the category had already been
    # picked.
    candidates = _search_categories(
        index, base_tags, side, reduced_prefix_pool, reduced_suffix_pool, rates, currency_names,
        prefix_forced, suffix_forced,
        lock=LockContext(
            # The side being FILLED is the one protected here: its
            # already-good mods must survive, and an open slot on it can
            # still take the mod we want (the confirmed mechanic). The
            # metamod itself therefore sits on the OTHER polarity.
            locked_side=side.generation_type,
            metamod_side="suffix" if side.generation_type == "prefix" else "prefix",
            protected_count=len(already_locked),
            immune_own=immune_own,
            immune_other=immune_other,
            lock_cost_per_application=lock_cost_per_application,
            annul_cost=annul_cost,
            eldritch_annul_cost=eldritch_annul_cost,
        ),
    )
    if not candidates:
        return not_applicable(
            NAME, "no Harvest reforge category helps this side's remaining targets"
        )

    best = min(candidates, key=lambda r: r.total_cost_chaos)
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=list(best.steps),
        # `best.total_cost_chaos` already includes its own share of the
        # lock cost (folded in by `_try_category` above) — NOT added
        # again here, or it would be double-counted.
        total_cost_chaos=best.total_cost_chaos,
        notes=best.notes,
        restart_probability=best.restart_probability,
    )


def run_finishing_other_locked(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    other_locked: list[TargetModResolution],
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    own_crafted_forced: int = 0,
    immune_own: int = 0,
    immune_other: int = 0,
    eldritch_annul_cost: float | None = None,
) -> ArchetypeResult:
    """Fill `side` by rerolling it freely, with the OPPOSITE side's
    finished mods protected by "Cannot Be Changed".

    The other of the two bench-lock techniques, and the one players
    actually use most: the earlier phase completed the other polarity, so
    you lock THAT and Harvest-reforge this one until your mod lands. The
    user's worked example is an Amethyst Ring whose 3 suffixes are done,
    then "Suffixes Cannot Be Changed" plus Reforge Life until the maximum
    Life prefix appears.

    `run_finishing` is the mirror case: there the side being filled is
    itself the protected one, because its already-good mods and the open
    slot share a polarity (2 wanted suffixes plus a 3rd to find). Both
    are real; they differ in which mods survive a reforge and therefore
    in every probability downstream, so they can't share one entry point.

    Two consequences specific to THIS variant:

    - The other side is protected and, once finished, usually full, so
      the reforge guarantee has nowhere to go but the side being filled.
      That is what turns "Reforge Life with 3 suffixes locked" into a
      flat 1/8 for T1 maximum Life on a ring rather than a fraction of
      it (see `_try_category`'s open-slot handling).
    - Nothing junk that lands here is permanent, because this side is
      rerolled wholesale every attempt. The only dead end is the metamod
      needing a free slot on THIS side to be re-crafted (see `_dead_end`).
    """
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")
    other_count = len(other_locked) + 0
    if len(side.mods) + own_crafted_forced > MAX_PER_SIDE:
        return not_applicable(NAME, "required mods don't fit on this side")

    other_side = "suffix" if side.generation_type == "prefix" else "prefix"
    lock = bench_lock_step(index, item_class, other_side, rates, currency_names)
    if lock is None:
        return not_applicable(
            NAME, "no priced 'Cannot Be Changed' bench option for this item class"
        )
    _lock_step_template, lock_cost_per_application = lock
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return not_applicable(NAME, "Orb of Annulment isn't priced for this league")

    # The protected side's mods can't be re-rolled, so their groups are
    # out of the pool for this side's rolls too (a group already on the
    # item can't produce a second mod).
    locked_groups: set[str] = set()
    for t in other_locked:
        for a in t.alternatives:
            if a.resolved is not None:
                locked_groups |= set(index.mods.get(a.resolved.mod_id, {}).get("groups", []))
    own_pool = prefix_pool if side.generation_type == "prefix" else suffix_pool
    other_pool = suffix_pool if side.generation_type == "prefix" else prefix_pool
    reduced_own_pool = [e for e in own_pool if not (set(e.groups) & locked_groups)]
    reduced_other_pool = [e for e in other_pool if not (set(e.groups) & locked_groups)]
    reduced_prefix_pool, reduced_suffix_pool = (
        (reduced_own_pool, reduced_other_pool)
        if side.generation_type == "prefix"
        else (reduced_other_pool, reduced_own_pool)
    )

    # This side is rerolled from scratch, so only its own crafted mods
    # are fixed here; the other side's finished mods are all fixed.
    prefix_forced, suffix_forced = (
        (own_crafted_forced, other_count)
        if side.generation_type == "prefix"
        else (other_count, own_crafted_forced)
    )

    candidates = _search_categories(
        index, base_tags, side, reduced_prefix_pool, reduced_suffix_pool, rates, currency_names,
        prefix_forced, suffix_forced,
        lock=LockContext(
            locked_side=other_side,
            # "Suffixes Cannot Be Changed" is itself a PREFIX (and vice
            # versa), so the metamod occupies a slot on the side being
            # filled -- which is why filling it completely is what
            # strands the technique.
            metamod_side=side.generation_type,
            protected_count=other_count,
            immune_own=immune_own,
            immune_other=immune_other,
            lock_cost_per_application=lock_cost_per_application,
            annul_cost=annul_cost,
            eldritch_annul_cost=eldritch_annul_cost,
        ),
    )
    if not candidates:
        return not_applicable(
            NAME, "no Harvest reforge category helps this side's remaining targets"
        )

    best = min(candidates, key=lambda r: r.total_cost_chaos)
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=list(best.steps),
        # best.total_cost_chaos already carries its share of the lock and
        # Annulment costs (folded in by _try_category) -- not re-added.
        total_cost_chaos=best.total_cost_chaos,
        notes=best.notes,
        restart_probability=best.restart_probability,
    )


def excess_annul_cleanup(
    own_pool: list[PoolEntry],
    other_pool: list[PoolEntry],
    own_forced: int,
    other_forced: int,
    protected_count: int,
    immune_count: int = 0,
) -> tuple[float, float, float]:
    """(P(a junk mod filled this side), expected Annulments to clear it,
    P(the Annulment destroys a mod you wanted)) for a side that has just
    been rolled.

    A whole-item roll fills 4-6 slots, so a side you only wanted two mods
    on frequently comes out with a third, unwanted one. That junk mod
    occupies the slot a later bench-locked reforge needs, and the only way
    to remove it is an Annulment over the whole item -- which can just as
    easily take one of the mods you were keeping.

    Exposed rather than kept private because the planner composes this
    with a rolling technique and a bench-locked finish to build the
    "roll for two, annul the extra, reforge for the third" pipeline, the
    non-essence sibling of annul_cleanup. Shares
    `_side_count_distribution`'s junk-bucket approximation and
    `_annul_free_slot`'s exact recursion, both documented there.
    """
    counts = _side_count_distribution(own_pool, other_pool, own_forced, other_forced)
    p_excess = 0.0
    expected_annuls = 0.0
    p_restart = 0.0
    for (own_count, other_count), p in counts.items():
        if own_count < MAX_PER_SIDE:
            continue  # room left: nothing to clear
        # A fractured mod holds a slot but can never be annulled, so it
        # is neither junk to clear nor a mod at risk.
        junk = own_count - protected_count - immune_count
        if junk <= 0:
            continue
        p_excess += p
        e_annuls, restart = _annul_free_slot(
            freeable=junk, protected=protected_count, neutral=other_count
        )
        expected_annuls += p * e_annuls
        p_restart += p * restart
    return p_excess, expected_annuls, p_restart


@dataclass(frozen=True)
class AnyTwoRoll:
    """One reforge judged by "did ANY 2 of the 3 wanted mods land"."""

    category: str
    p_any_two: float
    """P(at least 2 of the 3 land on a single reforge)."""
    p_all_three: float
    """P(all 3 land) -- those runs need no finishing step at all."""
    p_pair: tuple[float, float, float]
    """Per index i: P(both mods OTHER than i land), the third irrelevant."""
    per_attempt_cost: float
    unpriced: list[str]
    swap_steps: list[PlanStep]


def any_two_roll(
    index: RepoeIndex,
    base_tags: set[str],
    side: SideTarget,
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> AnyTwoRoll | None:
    """The cheapest Harvest category for "roll until any 2 of these 3
    land", rather than for one predetermined pair.

    A player rolling three wanted mods does not commit in advance to
    which two they are chasing: they roll, see what stuck, and reforge
    for whatever is missing. Three winning combinations therefore count
    instead of one, and on a real Amethyst Ring that is 1.56x the
    per-roll odds (0.0963% against 0.0617%).

    The category has to be chosen for the UNION, not for the best single
    pair -- a reforge guarantees ONE category, so mixing probabilities
    measured under different categories would describe a craft nobody can
    perform. Hence the per-category loop here rather than three calls to
    `run()`, which would each pick their own category independently.

    P(any 2) = sum of the three pair probabilities - 2 x P(all three):
    each pair event already contains the all-three case, so summing
    counts it three times where it belongs once.
    """
    if len(side.mods) != 3:
        return None

    best: AnyTwoRoll | None = None
    for category in CATEGORY_TAGS:
        pair_probs: list[float] = []
        swap_steps: list[PlanStep] = []
        for i in range(3):
            subset = SideTarget(
                side.generation_type, [m for j, m in enumerate(side.mods) if j != i]
            )
            got = _try_category(
                index, base_tags, subset, prefix_pool, suffix_pool, rates, currency_names,
                prefix_forced, suffix_forced, category,
            )
            if got is None or got.steps[0].probability is None:
                break
            pair_probs.append(got.steps[0].probability)
            if not swap_steps:
                swap_steps = [st for st in got.steps[1:]]
        if len(pair_probs) != 3:
            continue

        all_three = _try_category(
            index, base_tags, side, prefix_pool, suffix_pool, rates, currency_names,
            prefix_forced, suffix_forced, category,
        )
        p_all = (
            all_three.steps[0].probability
            if all_three is not None and all_three.steps[0].probability is not None
            else 0.0
        )
        p_any_two = sum(pair_probs) - 2.0 * p_all
        if p_any_two <= 0:
            continue

        per_attempt, unpriced = cost_to_chaos(CATEGORY_COST[category], rates, currency_names)
        candidate = AnyTwoRoll(
            category=category,
            p_any_two=p_any_two,
            p_all_three=p_all,
            p_pair=(pair_probs[0], pair_probs[1], pair_probs[2]),
            per_attempt_cost=per_attempt,
            unpriced=unpriced,
            swap_steps=swap_steps,
        )
        if best is None or (
            candidate.per_attempt_cost / candidate.p_any_two
            < best.per_attempt_cost / best.p_any_two
        ):
            best = candidate
    return best
