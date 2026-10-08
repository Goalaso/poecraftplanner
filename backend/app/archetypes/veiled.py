"""Veiled modifiers: the two orbs that put one on an item.

A veiled modifier cannot be ROLLED. It lives in RePoE's `unveiled`
domain, so `build_pool` never sees it and its spawn weight is zero on
every tag. Two currencies produce one, and they are the only route:

* **Veiled Chaos Orb** rerolls the item and guarantees one veiled
  modifier. (Not this module yet -- stages 3-4.)
* **Veiled Exalted Orb** REMOVES a random modifier, then ADDS a random
  veiled one. Modelled here.

Both respect "Prefixes/Suffixes Cannot Be Changed", which is what makes
them steerable, and both are governed by one hard rule from the user:
**an item carries at most one veiled modifier while crafting**, a
fractured one included. Stated as a rule about outcomes -- *if an orb's
outcome could result in two unveiled modifiers, the orb will not work* --
which gives the predicate this module is built on:

    an orb is usable iff every unveiled modifier currently on the item
    would be destroyed by it.

A Veiled Exalt destroys nothing except the one modifier it removes, and
that modifier is chosen at random, so it simply **cannot be applied** to
an item that already carries an unveiled modifier. A failed unveil
therefore has to be annulled away before the next attempt, and that
annul is itself random. That loop is the whole cost model below.

## The technique this models (the user's own)

    3 perfect prefixes and the 1 suffix you want. Craft multimod, then
    "Prefixes Cannot Be Changed". Veiled Exalt for a 2/3 chance to
    remove a CRAFTED modifier rather than the suffix you want.

Read it again and it is not "add a veiled modifier" at all -- it is a
**steered annul that happens to leave a veiled modifier behind**. Three
things are doing work at once:

* "Prefixes Cannot Be Changed" is itself a SUFFIX
  (`DexMasterItemGenerationCannotChangeSuffixes` is the prefix; the
  prefix-locking one is the suffix), so it protects the finished side
  while sitting on the side being worked -- where it is removable, i.e.
  it is fodder.
* Multimod is a suffix too, so it is a second piece of fodder. Two safe
  removals out of three is where the 2/3 comes from. (Stage 2.)
* The other side being FULL is what removes the prefix/suffix coin flip:
  the removal frees a slot on the veiled side and the added modifier has
  nowhere else to go.

## What is exact here and what is approximated

The attempt loop is a genuine absorbing Markov chain over
`(metamod present, multimod present, junk unveiled present)` and is
solved exactly by linear algebra rather than by a geometric
approximation -- the states are few and the recovery annul feeds back
into them, so a closed form would be guesswork.

ONE deliberate simplification: a removal that destroys a wanted modifier
is treated as a full pipeline restart, even though the unveil in that
same application might still have landed something good. That matches
what `harvest._dead_end` calls `p_restart` and what
`ArchetypeResult.restart_probability` means, and it errs high rather
than low.
"""

from __future__ import annotations

import dataclasses

from app.archetypes.base import (
    ArchetypeResult,
    PlanStep,
    TargetSlot,
    accepted_mod_ids_for_slot,
    MULTIMOD_MOD_ID,
    bench_lock_step,
    cost_lines,
    not_applicable,
)
from app.archetypes import harvest
from app.craft_sim import MAX_PER_SIDE
from app.currency import ANNULMENT_ORB_ID, cost_to_chaos
from app.mod_resolver import TargetModResolution
from app.pool import expected_attempts
from app.repoe_data import RepoeIndex
from app.unveil import VeiledMod, claimed_groups_of, p_offered, veiled_pool_for_tags

NAME_EXALT = "veiled_exalt"
NAME_CHAOS = "veiled_chaos"

VEILED_CHAOS_ORB_ID = "Metadata/Items/Currency/CurrencyRerollRareVeiledChaos"
VEILED_EXALTED_ORB_ID = "Metadata/Items/Currency/CurrencyRerollRareVeiled"


@dataclasses.dataclass(frozen=True)
class VeiledTarget:
    """A slot to be satisfied by unveiling, with its odds already priced.

    `p_offer` is the whole reason OR-slots matter here. Jun offers three
    modifiers and you keep one, at most one per mod group, so accepting
    every member of a group is free probability: one specific boots
    movement-speed hybrid is 31.4%, all three together are 94.2%.
    """

    slot: TargetSlot
    generation_type: str
    chosen: frozenset[str]
    pool: tuple[VeiledMod, ...]
    p_offer: float


def build_veiled_target(
    index: RepoeIndex,
    base_tags: set[str] | frozenset[str],
    excluded_mod_tags: frozenset[str],
    item_level: int,
    slot: TargetSlot,
    other_targets: list[TargetModResolution],
) -> VeiledTarget | None:
    """The unveil odds for one slot, given what else the item will carry.

    Groups claimed by the item's OTHER targets are dropped from the pool
    first, because Jun never offers a modifier conflicting with one the
    item has. Claims are collected across BOTH sides: two modifiers
    sharing any group are mutually exclusive wherever they sit.

    Conservative in one direction on purpose: junk that happens to be on
    the item at unveil time is unknowable here, so its group is NOT
    excluded. That leaves more groups competing and makes `p_offer` come
    out low rather than high.
    """
    side = slot.generation_type
    pool = veiled_pool_for_tags(
        index, base_tags, excluded_mod_tags, item_level
    ).get(side, [])
    if not pool:
        return None
    claimed = claimed_groups_of(other_targets)
    live = [m for m in pool if not (set(m.groups) & claimed)]
    chosen = frozenset(accepted_mod_ids_for_slot(slot))
    if not chosen or not live:
        return None
    p = p_offered(live, chosen)
    if p <= 0:
        return None
    return VeiledTarget(
        slot=slot,
        generation_type=side,
        chosen=chosen,
        pool=tuple(live),
        p_offer=p,
    )


# --- the attempt loop ------------------------------------------------
#
# State is (metamod present, multimod present, junk unveiled present).
# The wanted modifiers already landed on this side are a COUNT, not part
# of the state, because losing one ends the run (see the module
# docstring), so it is never anything but its starting value while the
# run is alive.

_ACT_LOCK = "lock"
_ACT_EXALT = "exalt"
_ACT_ANNUL = "annul"


def _solve_exalt_chain(
    wanted: int,
    p_offer: float,
    use_multimod: bool,
    other_count: int,
) -> tuple[dict[str, float], float] | None:
    """Expected action counts for ONE run, and P(the run ends in a lost
    modifier).

    Returns `({action: expected count}, p_restart)`, or None when the
    technique cannot get started at all.

    Solved as a linear system over the reachable states rather than as
    nested geometrics: the recovery annul can remove the metamod and send
    the chain backwards, so the expectations are mutually recursive.

    `other_count` is how many modifiers sit on the FINISHED side. It only
    matters in one state, and that state is the nasty one: junk stuck on
    a full side with the metamod already gone. There is no room to
    re-craft the lock, so the only way forward is an UNSCOPED Orb of
    Annulment drawing from the whole item -- which can take one of the
    finished modifiers. Without `other_count` that branch would be priced
    as though the finished side were not at risk.
    """
    # state -> index
    states = [
        (m, x, j)
        for m in (0, 1)
        for x in ((0, 1) if use_multimod else (0,))
        for j in (0, 1)
    ]
    idx = {s: i for i, s in enumerate(states)}
    n = len(states)

    # E[count of action a] and P(restart), both as linear functions of
    # the successor states: solved with one matrix per quantity would be
    # wasteful, so accumulate a single transition matrix and per-state
    # action tallies, then solve once per quantity.
    trans = [[0.0] * n for _ in range(n)]
    restart_now = [0.0] * n
    act_now: list[dict[str, float]] = [{} for _ in range(n)]

    for s in states:
        m, x, j = s
        i = idx[s]
        occupied = wanted + m + x + j
        free = MAX_PER_SIDE - occupied

        if m == 0 and free >= 1:
            # Re-lock before acting whenever there is room: without the
            # metamod both the orb and the annul draw from the WHOLE
            # item, putting the finished side at risk for no benefit.
            act_now[i][_ACT_LOCK] = 1.0
            trans[i][idx[(1, x, j)]] = 1.0
            continue

        if m == 0:
            # No metamod and no room to craft one. Only reachable with
            # junk present (otherwise the side is wanted + fodder with
            # nothing to gain), and the only move left is an unscoped
            # annul over the entire item.
            if j == 0:
                return None
            removable = wanted + x + 1 + other_count
            act_now[i][_ACT_ANNUL] = 1.0
            # A hit on our own wanted mods OR on the finished side ends
            # the run either way -- both are work that has to be redone.
            restart_now[i] = (wanted + other_count) / removable
            if use_multimod:
                trans[i][idx[(0, 0, 1)]] += x / removable
            trans[i][idx[(0, x, 0)]] += 1.0 / removable
            continue

        if j == 1:
            # The orb is blocked while an unveiled modifier is on the
            # item, so the junk must go first.
            removable = wanted + m + x + 1
            act_now[i][_ACT_ANNUL] = 1.0
            restart_now[i] = wanted / removable
            trans[i][idx[(0, x, 1)]] += m / removable
            if use_multimod:
                trans[i][idx[(m, 0, 1)]] += x / removable
            trans[i][idx[(m, x, 0)]] += 1.0 / removable
            continue

        # m == 1, j == 0: the orb can be applied.
        removable = wanted + m + x
        act_now[i][_ACT_EXALT] = 1.0
        restart_now[i] = wanted / removable
        # The removal picks a piece of fodder, then the add + unveil
        # resolves. A good offer ends the run; a bad one leaves junk.
        for after_m, after_x, share in (
            (0, x, m / removable),
            (m, 0, (x / removable) if use_multimod else 0.0),
        ):
            if share <= 0:
                continue
            trans[i][idx[(after_m, after_x, 1)]] += share * (1.0 - p_offer)
            # share * p_offer is absorbed into SUCCESS: no row needed.

    # The state every run begins in. Multimod is already ON the item when
    # present -- it is crafted once up front as fodder, and its price is
    # charged separately by the caller rather than through the action
    # counts. The metamod is NOT: it is re-crafted inside the loop every
    # time the orb eats it, which is most of the time.
    #
    # Multimod is deliberately never re-crafted once removed. It is pure
    # fodder, so spending it is the point; whether buying a second one
    # beats continuing without is a policy question, and the caller
    # already answers it by solving the with- and without- variants and
    # taking the cheaper.
    start = idx[(0, 1 if use_multimod else 0, 0)]

    def solve(immediate: list[float]) -> list[float]:
        """v = immediate + trans @ v, by Gaussian elimination."""
        a = [[(1.0 if i == k else 0.0) - trans[i][k] for k in range(n)] for i in range(n)]
        b = list(immediate)
        for col in range(n):
            pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
            if abs(a[pivot][col]) < 1e-14:
                continue
            a[col], a[pivot] = a[pivot], a[col]
            b[col], b[pivot] = b[pivot], b[col]
            inv = 1.0 / a[col][col]
            for k in range(col, n):
                a[col][k] *= inv
            b[col] *= inv
            for r in range(n):
                if r == col or abs(a[r][col]) < 1e-15:
                    continue
                f = a[r][col]
                for k in range(col, n):
                    a[r][k] -= f * a[col][k]
                b[r] -= f * b[col]
        return b

    counts = {
        action: solve([act_now[i].get(action, 0.0) for i in range(n)])[start]
        for action in (_ACT_LOCK, _ACT_EXALT, _ACT_ANNUL)
    }
    p_restart = solve(restart_now)[start]
    return counts, p_restart


def _bench_price(
    index: RepoeIndex,
    item_class: str,
    mod_id: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> float | None:
    """Price one bench recipe by mod id, or None if this class cannot
    craft it or its currency is unpriced. Same lookup `bench_lock_step`
    does; kept local until stage 5 gives it a home in base.py."""
    for option in index.bench_options_by_class.get(item_class, []):
        if option.get("actions", {}).get("add_explicit_mod") != mod_id:
            continue
        cost, unpriced = cost_to_chaos(option.get("cost", {}), rates, currency_names)
        return None if unpriced else cost
    return None


def run_finishing_exalt(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    target: VeiledTarget,
    own_landed: list[TargetModResolution],
    other_side_filled: int,
    rates: dict[str, float],
    currency_names: dict[str, str],
    allow_multimod: bool = True,
) -> ArchetypeResult:
    """Finish a veiled slot with a Veiled Exalted Orb.

    Preconditions, all of them load-bearing rather than convenience:

    * the OTHER side is complete and FULL. That is what makes the added
      modifier land where you want it: the removal frees a slot on this
      side and the full side has nowhere to put it, so the prefix/suffix
      coin flip disappears entirely.
    * the metamod protects that finished side, which means it is crafted
      on THIS side (metamods are cross-assigned), where the orb can eat
      it. Being eaten is a feature -- every removal it absorbs is one
      your wanted modifiers did not.

    Both the with-multimod and without-multimod variants are solved and
    the cheaper wins. No break-even heuristic: the interaction between
    the loss rate, the re-craft schedule and the junk-clearing annul is
    not something a threshold captures, and this codebase has been bitten
    before by choosing on one cost component in isolation
    (`harvest.py:1014-1024`).
    """
    if other_side_filled < MAX_PER_SIDE:
        return not_applicable(
            NAME_EXALT,
            "the other side has an open slot, so the veiled modifier could land "
            "there instead -- this technique needs it full",
        )

    wanted = len(own_landed)
    if wanted + 1 > MAX_PER_SIDE:
        return not_applicable(
            NAME_EXALT,
            f"{wanted} modifiers plus a veiled one will not fit on one side",
        )

    orb_cost, orb_unpriced = cost_to_chaos({VEILED_EXALTED_ORB_ID: 1}, rates, currency_names)
    if orb_unpriced:
        return not_applicable(NAME_EXALT, "Veiled Exalted Orb is unpriced in this league")
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return not_applicable(NAME_EXALT, "Orb of Annulment is unpriced in this league")

    protects = "prefix" if target.generation_type == "suffix" else "suffix"
    lock = bench_lock_step(index, item_class, protects, rates, currency_names)
    if lock is None:
        return not_applicable(
            NAME_EXALT, f"'{protects.title()}es Cannot Be Changed' is unavailable here"
        )
    _template, lock_cost = lock

    # Multimod is a SUFFIX. It can only act as fodder on the side the orb
    # is drawing from, so it is useless (and homeless) whenever the veiled
    # target is a prefix -- the suffix side is the protected, full one.
    # The metamod has no such problem: it is cross-assigned, so the one
    # that protects the OTHER side always lands on THIS side.
    multimod_usable = allow_multimod and target.generation_type == "suffix"
    multimod_cost = (
        _bench_price(index, item_class, MULTIMOD_MOD_ID, rates, currency_names)
        if multimod_usable
        else None
    )

    candidates: list[tuple[float, bool, dict[str, float], float]] = []
    for use_multimod in (False, True):
        if use_multimod and multimod_cost is None:
            continue
        # Multimod occupies a slot of its own while it waits to be eaten.
        if wanted + 1 + (1 if use_multimod else 0) > MAX_PER_SIDE:
            continue
        solved = _solve_exalt_chain(wanted, target.p_offer, use_multimod, other_side_filled)
        if solved is None:
            continue
        counts, p_restart = solved
        if p_restart >= 1.0:
            continue
        total = (
            counts[_ACT_EXALT] * orb_cost
            + counts[_ACT_LOCK] * lock_cost
            + counts[_ACT_ANNUL] * annul_cost
            + (multimod_cost if use_multimod else 0.0)
        )
        candidates.append((total, use_multimod, counts, p_restart))

    if not candidates:
        return not_applicable(
            NAME_EXALT, "no workable Veiled Exalt sequence fits on this item"
        )

    # Ranked on the RESTART-INCLUSIVE cost, not the per-run cost. Multimod
    # buys almost nothing per run -- it is one more bench craft to pay for
    # -- and everything it is worth shows up in a lower restart rate, so
    # comparing per-run totals hides the entire benefit and multimod never
    # wins. This is precisely the mistake the module docstring cites
    # harvest for: choosing on one cost component in isolation.
    #
    # The caller then divides the winner's per-run cost by (1 - restart)
    # itself, which is why `total_cost_chaos` below stays per-run.
    total_cost, use_multimod, counts, p_restart = min(
        candidates, key=lambda c: c[0] / max(1e-9, 1.0 - c[3])
    )
    return ArchetypeResult(
        name=NAME_EXALT,
        applicable=True,
        reason=None,
        steps=_exalt_steps(
            target, protects, counts, p_restart, use_multimod,
            orb_cost, lock_cost, annul_cost, multimod_cost,
            rates, currency_names, wanted,
        ),
        total_cost_chaos=total_cost,
        notes=_exalt_notes(target, wanted, use_multimod, p_restart),
        restart_probability=p_restart,
    )


def _slot_text(target: VeiledTarget) -> str:
    """The accepted modifiers, one line each, joined for a step.

    Veiled modifier text is multi-line (a hybrid), and the frontend
    substring-tests step descriptions against resolved mod text to mark
    which are live at a step -- so the text has to appear verbatim, with
    its newline, rather than flattened.
    """
    return " OR ".join(
        a.resolved.text for a in target.slot.alternatives if a.resolved is not None
    )


def _exalt_steps(
    target: VeiledTarget,
    protects: str,
    counts: dict[str, float],
    p_restart: float,
    use_multimod: bool,
    orb_cost: float,
    lock_cost: float,
    annul_cost: float,
    multimod_cost: float | None,
    rates: dict[str, float],
    currency_names: dict[str, str],
    wanted: int,
) -> list[PlanStep]:
    """One step per distinct action, priced from the chain's own expected
    counts so the parts always sum to the whole.

    Counts here are PER RUN, matching `cost_chaos`, because
    `planner._scale_for_restarts` multiplies both by 1/(1-restart)
    afterwards. Descriptions quote the restart-inclusive figure instead,
    since that is the number you actually live through at the bench --
    the same split harvest uses, and the one a double-count has been
    caught in twice.
    """
    live = 1.0 / (1.0 - p_restart) if p_restart < 1.0 else float("inf")
    fodder = 1 + (1 if use_multimod else 0)
    safe = fodder / (wanted + fodder) if (wanted + fodder) else 1.0
    steps: list[PlanStep] = []

    if use_multimod and multimod_cost is not None:
        steps.append(PlanStep(
            description=(
                "Bench-craft 'Can have up to 3 Crafted Modifiers'. It is a suffix, so "
                f"it sits on the {target.generation_type} side as a second modifier the "
                "orb can eat instead of one you want."
            ),
            probability=None,
            cost_chaos=multimod_cost,
            cost_lines=[],
            precondition=True,
        ))

    steps.append(PlanStep(
        description=(
            f"Bench-craft '{protects.title()}es Cannot Be Changed' before every orb "
            f"(~{counts[_ACT_LOCK] * live:.1f} times). It protects your finished "
            f"{protects}es, and because the metamod is itself a "
            f"{target.generation_type} it also stands in the way of the removal: "
            f"{safe:.0%} of removals take a crafted modifier rather than one you want."
        ),
        probability=None,
        cost_chaos=counts[_ACT_LOCK] * lock_cost,
        cost_lines=[{
            "label": f"'{protects.title()}es Cannot Be Changed' bench craft",
            "count": counts[_ACT_LOCK],
            "unit_chaos": lock_cost,
        }],
        precondition=True,
    ))

    steps.append(PlanStep(
        description=(
            f"Apply a Veiled Exalted Orb (~{counts[_ACT_EXALT] * live:.1f} expected). It "
            f"removes one random {target.generation_type}, then adds a veiled one. "
            f"Unveil it and take [{_slot_text(target)}] if offered "
            f"(p={target.p_offer:.2%} per unveil)."
        ),
        probability=target.p_offer,
        cost_chaos=counts[_ACT_EXALT] * orb_cost,
        cost_lines=cost_lines(rates, currency_names, [
            (VEILED_EXALTED_ORB_ID, counts[_ACT_EXALT]),
        ]),
        is_veiled=True,
    ))

    if counts[_ACT_ANNUL] > 0:
        steps.append(PlanStep(
            description=(
                f"When the unveil offers nothing you want, Orb of Annulment the junk "
                f"modifier off before the next orb (~{counts[_ACT_ANNUL] * live:.1f} "
                "expected). A Veiled Exalted Orb cannot be used at all while an "
                "unveiled modifier is on the item, so this is not optional, and the "
                "annul can take one of your own modifiers instead."
            ),
            probability=None,
            cost_chaos=counts[_ACT_ANNUL] * annul_cost,
            cost_lines=cost_lines(rates, currency_names, [
                (ANNULMENT_ORB_ID, counts[_ACT_ANNUL]),
            ]),
        ))
    return steps


def _exalt_notes(
    target: VeiledTarget, wanted: int, use_multimod: bool, p_restart: float
) -> list[str]:
    notes = [
        f"The unveil offers 3 modifiers and never two from one mod group, so accepting "
        f"{len(target.chosen)} of them is worth {target.p_offer:.1%} per unveil.",
    ]
    if wanted:
        fodder = 1 + (1 if use_multimod else 0)
        notes.append(
            f"{p_restart:.0%} of runs end with the orb (or the clean-up annul) taking "
            f"one of the {wanted} modifier(s) already landed on this side, which means "
            f"re-rolling them. {fodder} crafted modifier(s) stand in the way; the cost "
            "below already includes starting over."
        )
    if not use_multimod and target.generation_type == "suffix":
        notes.append(
            "Multimod was considered as extra fodder and lost on cost here."
        )
    elif not use_multimod:
        notes.append(
            "Multimod cannot help here: it is a suffix, and the orb is drawing from "
            "the prefixes."
        )
    notes.append(
        "The Veiled Chaos Orb route is not modelled yet and is often cheaper."
    )
    return notes


def run_finishing_chaos_other_locked(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    target: VeiledTarget,
    #: How many modifiers sit on the locked side. A COUNT, not the
    #: resolutions: nothing here needs their groups (the reroll cannot
    #: touch them) and the planner holds them as slots, not resolutions.
    other_locked_count: int,
    prefix_pool: list,
    suffix_pool: list,
    rates: dict[str, float],
    currency_names: dict[str, str],
    immune_own: int = 0,
    immune_other: int = 0,
    eldritch_annul_cost: float | None = None,
) -> ArchetypeResult:
    """Finish a veiled slot with a Veiled Chaos Orb, the finished side
    locked.

    Structurally this is a bench-locked Harvest reforge and it reuses
    that machinery outright: lock the completed side, reroll the whole
    item, and repay the lock because the reroll strips it every single
    time (confirmed by the user). The metamod is cross-assigned, so the
    one protecting the finished side is itself a modifier of the side
    being rerolled -- which is exactly why it cannot survive.

    Two things differ from a Harvest reforge, and they pull in opposite
    directions:

    * **The guarantee is a whole unveil, not a modifier.** Landing the
      veiled affix is only half of it; the three offers then have to
      contain something you accept, which is `target.p_offer`. That is
      where accepting every member of a mod group pays -- one boots
      movement-speed hybrid is 31%, all three are 94%.
    * **A miss is usually FREE.** A junk unveiled modifier lands on the
      unprotected side, so the next orb rerolls it away and the orb is
      still usable (every unveiled modifier on the item would be
      destroyed by it, which is the rule). Compare the Veiled Exalt,
      where a junk unveil blocks the orb outright and has to be annulled
      off first.

    The exception is the one the user asked to have modelled rather than
    refused: if the protected side has an open slot, the veiled affix can
    land THERE, where it is permanent. The orb can then never be used
    again -- it would leave two unveiled modifiers -- and the craft is
    bricked. That is a full restart, and it is unconditional at ~50% per
    attempt whenever the protected side is not full, which is why a full
    protected side is worth a great deal here.
    """
    own_side = target.generation_type
    other_side = "suffix" if own_side == "prefix" else "prefix"
    own_pool = prefix_pool if own_side == "prefix" else suffix_pool
    other_pool = suffix_pool if own_side == "prefix" else prefix_pool

    other_count = other_locked_count + immune_other
    if other_count > MAX_PER_SIDE:
        return not_applicable(NAME_CHAOS, "the locked side is over capacity")

    orb_cost, orb_unpriced = cost_to_chaos({VEILED_CHAOS_ORB_ID: 1}, rates, currency_names)
    if orb_unpriced:
        return not_applicable(NAME_CHAOS, "Veiled Chaos Orb is unpriced in this league")
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return not_applicable(NAME_CHAOS, "Orb of Annulment is unpriced in this league")

    lock = bench_lock_step(index, item_class, other_side, rates, currency_names)
    if lock is None:
        return not_applicable(
            NAME_CHAOS, f"'{other_side.title()}es Cannot Be Changed' is unavailable here"
        )
    _template, lock_cost_per_application = lock

    # Where the guaranteed veiled affix goes. A full protected side has
    # nowhere to put it, which forces it onto the side being rerolled and
    # removes the coin flip entirely -- the user's own "fill one side and
    # lock it to guarantee the other".
    protected_full = other_count >= MAX_PER_SIDE
    p_land_own = 1.0 if protected_full else 0.5

    counts = harvest.side_count_distribution(
        own_pool, other_pool,
        own_forced=immune_own,
        other_forced=other_count,
        guaranteed_own_p=p_land_own,
    )
    lock_ctx = harvest.LockContext(
        locked_side=other_side,
        # Cross-assigned: the metamod protecting the OTHER side is a
        # modifier of THIS one, so this side is where it needs room.
        metamod_side=own_side,
        protected_count=other_locked_count,
        lock_cost_per_application=lock_cost_per_application,
        annul_cost=annul_cost,
        eldritch_annul_cost=eldritch_annul_cost,
        immune_own=immune_own,
        immune_other=immune_other,
    )
    # `_p_stuck` and `_p_meta` are narrative-only in harvest and unused
    # here; named with a leading underscore so nobody reintroduces the
    # double-count they caused above.
    dead_annuls, dead_eldritch, p_annul_restart, _p_stuck, _p_meta = harvest.dead_end(
        lock_ctx, own_side, counts
    )

    p_hit = p_land_own * target.p_offer
    p_brick = 1.0 - p_land_own
    # NOTE the missing `* p_stuck`. `dead_end` already returns its annul
    # counts and its restart chance PER FAILED ATTEMPT, with the
    # probability of actually being stuck folded in -- harvest multiplies
    # by (1 - p_total) and nothing else (`harvest.py:628`, `:768`).
    # Multiplying by p_stuck again here understated both by ~12x, which
    # on this item hid the whole annul step behind a 0c rounding.
    p_strand_restart = (1.0 - p_hit - p_brick) * p_annul_restart
    p_restart_total = p_brick + p_strand_restart
    p_stop = p_hit + p_restart_total
    if p_stop <= 0:
        return not_applicable(NAME_CHAOS, "this can never land the veiled modifier")

    attempts = 1.0 / p_stop
    restart_probability = p_restart_total / p_stop
    display = expected_attempts(p_hit)

    annul_count = attempts * (1.0 - p_hit - p_brick) * dead_annuls
    eldritch_count = attempts * (1.0 - p_hit - p_brick) * dead_eldritch
    eldritch_price = eldritch_annul_cost or 0.0
    total = (
        attempts * orb_cost
        + attempts * lock_cost_per_application
        + annul_count * annul_cost
        + eldritch_count * eldritch_price
    )
    return ArchetypeResult(
        name=NAME_CHAOS,
        applicable=True,
        reason=None,
        steps=_chaos_steps(
            target, other_side, attempts, display, p_hit, p_land_own,
            orb_cost, lock_cost_per_application, annul_count, eldritch_count,
            annul_cost, eldritch_price, rates, currency_names,
        ),
        total_cost_chaos=total,
        notes=_chaos_notes(target, p_land_own, protected_full, p_brick, other_side),
        restart_probability=restart_probability,
    )


def _chaos_steps(
    target: VeiledTarget,
    other_side: str,
    attempts: float,
    display: float,
    p_hit: float,
    p_land_own: float,
    orb_cost: float,
    lock_cost_per_application: float,
    annul_count: float,
    eldritch_count: float,
    annul_cost: float,
    eldritch_price: float,
    rates: dict[str, float],
    currency_names: dict[str, str],
    own_locked: bool = False,
) -> list[PlanStep]:
    """Counts follow harvest's convention exactly, because getting it
    wrong here is the bug the user has caught twice by hand: the step
    DESCRIPTIONS quote `display` (per-run, restart-inclusive is what the
    planner adds later), while `cost_chaos` and `cost_lines["count"]` use
    `attempts`, which `planner._scale_for_restarts` then multiplies by
    1/(1-restart). Using the displayed figure in a cost line applies that
    factor twice."""
    steps = [
        PlanStep(
            description=(
                f"Bench-craft '{other_side.title()}es Cannot Be Changed' before EVERY orb "
                f"(~{display:.1f} times); the orb is a whole-item reroll and strips it each "
                + (
                    f"time. It protects the {other_side}es you have already landed"
                    if own_locked
                    else f"time. It protects your finished {other_side}es"
                )
                + (
                    (
                        " and, because the other side is full, forces the veiled "
                        "modifier into the slot you are saving."
                        if own_locked
                        else " and, because that side is full, forces the veiled "
                        f"modifier onto the {target.generation_type}es."
                    )
                    if p_land_own >= 1.0
                    else "."
                )
            ),
            probability=None,
            cost_chaos=attempts * lock_cost_per_application,
            cost_lines=[{
                "label": f"'{other_side.title()}es Cannot Be Changed' bench craft",
                "count": attempts,
                "unit_chaos": lock_cost_per_application,
            }],
            precondition=True,
        ),
        PlanStep(
            description=(
                f"Veiled Chaos Orb until the unveil offers one of "
                f"[{_slot_text(target)}] (~{display:.1f} orbs). Each orb rerolls your "
                f"{target.generation_type}es and guarantees a veiled modifier"
                + (
                    f"; {p_land_own:.0%} of the time it lands on this side, and the unveil "
                    f"then offers something you want {target.p_offer:.1%} of the time "
                    f"(p={p_hit:.2%} per orb)."
                )
            ),
            probability=p_hit,
            cost_chaos=attempts * orb_cost,
            cost_lines=cost_lines(rates, currency_names, [
                (VEILED_CHAOS_ORB_ID, attempts),
            ]),
            is_veiled=True,
        ),
    ]
    if annul_count > 0 or eldritch_count > 0:
        steps.append(PlanStep(
            description=(
                (
                    "When the slot you are saving fills with junk -- a bad unveil, or an "
                    "ordinary modifier rolling into it -- the lock protects that junk, so "
                    "an Orb of Annulment has to clear it before the next orb"
                    if own_locked
                    else "When a reroll fills this side completely there is no room left "
                    "to re-craft the metamod, so an Orb of Annulment has to free a slot "
                    "before the next orb"
                )
                + f" (~{annul_count / max(attempts, 1e-9):.2f} per attempt). The metamod "
                "is already stripped at that point, so the annul draws from the whole "
                "item and can take one of your own modifiers instead."
            ),
            probability=None,
            cost_chaos=annul_count * annul_cost + eldritch_count * eldritch_price,
            cost_lines=cost_lines(rates, currency_names, [
                (ANNULMENT_ORB_ID, annul_count),
            ]),
        ))
    return steps


def _chaos_notes(
    target: VeiledTarget,
    p_land_own: float,
    protected_full: bool,
    p_brick: float,
    other_side: str,
) -> list[str]:
    notes = [
        f"The unveil offers 3 modifiers and never two from one mod group, so accepting "
        f"{len(target.chosen)} of them is worth {target.p_offer:.1%} per unveil.",
        "A bad unveil costs nothing extra here: the junk lands on the side the next orb "
        "rerolls anyway, unlike a Veiled Exalted Orb, which the junk would block outright.",
    ]
    if protected_full:
        notes.append(
            f"Your {other_side} side is full, so the veiled modifier cannot land there "
            "and every orb aims at the side you want."
        )
    else:
        notes.append(
            f"WARNING: your {other_side} side has an open slot, so {p_brick:.0%} of orbs "
            f"put the veiled modifier THERE, where it is permanent and blocks every "
            "further veiled orb. That is a total restart, and it is why filling and "
            "locking the other side first is worth so much. The cost below includes it."
        )
    return notes


def run_finishing_chaos_own_locked(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    target: VeiledTarget,
    already_landed: int,
    prefix_pool: list,
    suffix_pool: list,
    rates: dict[str, float],
    currency_names: dict[str, str],
    other_forced: int = 0,
    immune_own: int = 0,
    immune_other: int = 0,
) -> ArchetypeResult:
    """Fill the LAST slot on a side with a Veiled Chaos Orb, that side
    locked. The user's own example:

        two wanted suffixes plus a third you want unveiled: roll the two
        by any technique, then "Suffixes Cannot Be Changed" + Veiled
        Chaos and hope for a suffix.

    `already_landed` is how many wanted modifiers a foundation already
    put on the VEILED side; the lock protects them through every reroll.

    This is `harvest.run_finishing` with the guarantee swapped, and the
    difference from the other-locked shape is worth stating because it
    inverts which miss hurts:

    * **other-locked**: junk lands on the side the next orb rerolls, so a
      miss is free, and the danger is the veiled affix landing on the
      PROTECTED side where it is permanent.
    * **own-locked** (here): the veiled affix landing on the other side
      is the FREE outcome, rerolled away next orb. The danger is it
      landing here and unveiling badly, because the lock then protects
      the junk and no orb can shift it.

    And the lock does not stop a new modifier arriving: "Cannot Be
    Changed" protects modifiers that EXIST, so an ordinary roll can drop
    junk straight into the slot being saved. Both routes to a
    filled-with-junk slot are counted below.
    """
    own_side = target.generation_type
    other_side = "suffix" if own_side == "prefix" else "prefix"
    own_pool = prefix_pool if own_side == "prefix" else suffix_pool
    other_pool = suffix_pool if own_side == "prefix" else prefix_pool

    own_forced = already_landed + immune_own
    other_total = other_forced + immune_other
    if own_forced != MAX_PER_SIDE - 1:
        return not_applicable(
            NAME_CHAOS,
            f"this fills exactly one open slot; that side has "
            f"{MAX_PER_SIDE - own_forced} open",
        )

    orb_cost, orb_unpriced = cost_to_chaos({VEILED_CHAOS_ORB_ID: 1}, rates, currency_names)
    if orb_unpriced:
        return not_applicable(NAME_CHAOS, "Veiled Chaos Orb is unpriced in this league")
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if annul_unpriced:
        return not_applicable(NAME_CHAOS, "Orb of Annulment is unpriced in this league")

    lock = bench_lock_step(index, item_class, own_side, rates, currency_names)
    if lock is None:
        return not_applicable(
            NAME_CHAOS, f"'{own_side.title()}es Cannot Be Changed' is unavailable here"
        )
    _template, lock_cost_per_application = lock

    other_has_room = other_total < MAX_PER_SIDE
    p_land_own = 0.5 if other_has_room else 1.0

    # Two CONDITIONAL distributions rather than one mixed: which side the
    # guarantee took decides whether the open slot is already spoken for,
    # and a mixed distribution cannot be un-mixed afterwards.
    counts_own = harvest.side_count_distribution(
        own_pool, other_pool, own_forced, other_total, guaranteed_own_p=1.0
    )
    counts_other = harvest.side_count_distribution(
        own_pool, other_pool, own_forced, other_total, guaranteed_own_p=0.0
    )

    def _stuck(counts: dict, always_filled: bool) -> tuple[float, float, float]:
        """(P(slot filled), E[annuls to clear it], P(clearing costs a
        wanted mod)), resolved per outcome so the wasted-orb count
        reflects how full the other side actually came out."""
        p_filled = annuls = restart = 0.0
        for (own_count, other_count), p in counts.items():
            if not (always_filled or own_count > own_forced):
                continue
            p_filled += p
            exp, p_lose = harvest.annul_free_slot(
                freeable=1, protected=own_forced, neutral=other_count
            )
            annuls += p * exp
            restart += p * p_lose
        return p_filled, annuls, restart

    _all, annul_own, restart_own = _stuck(counts_own, always_filled=True)
    p_junk_fill, annul_other, restart_other = _stuck(counts_other, always_filled=False)

    p_bad_unveil = p_land_own * (1.0 - target.p_offer)
    p_hit = p_land_own * target.p_offer
    p_stranded = p_bad_unveil + (1.0 - p_land_own) * p_junk_fill
    p_restart = (
        p_bad_unveil * (restart_own / max(_all, 1e-12))
        + (1.0 - p_land_own) * restart_other
    )
    expected_annuls = (
        p_bad_unveil * (annul_own / max(_all, 1e-12))
        + (1.0 - p_land_own) * annul_other
    )

    p_stop = p_hit + p_restart
    if p_stop <= 0:
        return not_applicable(NAME_CHAOS, "this can never land the veiled modifier")
    attempts = 1.0 / p_stop
    annul_count = attempts * expected_annuls
    return ArchetypeResult(
        name=NAME_CHAOS,
        applicable=True,
        reason=None,
        steps=_chaos_steps(
            target, own_side, attempts, expected_attempts(p_hit), p_hit, p_land_own,
            orb_cost, lock_cost_per_application, annul_count, 0.0,
            annul_cost, 0.0, rates, currency_names, own_locked=True,
        ),
        total_cost_chaos=(
            attempts * orb_cost
            + attempts * lock_cost_per_application
            + annul_count * annul_cost
        ),
        notes=[
            f"The unveil offers 3 modifiers and never two from one mod group, so "
            f"accepting {len(target.chosen)} of them is worth {target.p_offer:.1%}.",
            f"{p_stranded:.0%} of orbs leave junk in the slot you are saving -- either a "
            f"bad unveil or an ordinary modifier rolling into it -- and the lock then "
            f"protects that junk, so an Annulment has to clear it before the next orb.",
        ],
        restart_probability=p_restart / p_stop,
    )
