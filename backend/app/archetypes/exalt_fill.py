"""Finishing with ORDINARY currency: bench-craft "Cannot Be Changed" over
the side you already finished, then work this side with Exalted Orbs,
Orbs of Annulment and (when it is worth it) Harvest reforges, choosing
whichever move is cheapest from wherever the item currently is.

WHY THIS EXISTS. A whole-side reroll -- a Harvest reforge, an Eldritch
Chaos Orb -- draws a fresh 4/5/6 modifier count for the item every time
(`craft_sim.AFFIX_COUNT_DISTRIBUTION`). With the other side already
holding three modifiers, two thirds of those rolls give this side exactly
ONE modifier, so "reforge until BOTH of the modifiers I want land
together" is waiting on an outcome that needs a 5-modifier item to even
be possible. `harvest.run_finishing` priced exactly that wait, and on a
real Hunter body armour it came to ~246 reforges -- each one re-paying
the ~2 divine metamod, because a reforge strips it -- for 179,552c of
bench crafts inside a 256,335c plan.

An Exalted Orb does not draw a count at all: it adds exactly one modifier
to an open slot, so what you have already landed is never at risk. The
cheap craft interleaves the two -- reforge for the modifier that is rare
enough to need the category guarantee, exalt for the ones that are not --
which is the same insight `eldritch_block_exalt` applies to Eldritch
Chaos Orbs, reported here by the user against an item where eldritch
currency is not allowed and so that archetype could not step in.

Rather than hard-code that order, the solver is given all three moves and
picks the cheapest from every state (`chase.exact_chase_cost(optimize=
True)`). On the item that prompted this it reproduces, unprompted, the
sequence the user wrote out by hand.

THE MECHANICS THIS PRICES, and what each costs:

* An Exalted Orb adds a modifier to whichever side has room, so it is
  only a targeted craft when the OTHER side is full -- which is exactly
  the finishing position. Required here rather than assumed.

* An Orb of Annulment removes a modifier at random from the WHOLE item,
  so without protection roughly half of them would eat the finished side.
  "Prefixes Cannot Be Changed" (or "Suffixes") confines it to this side.
  Crafted ONCE for the exalt/annul phase: neither of those strips it.

* The metamod is cross-assigned -- "Prefixes Cannot Be Changed" IS a
  suffix -- so protecting the prefixes while filling the suffixes puts it
  in one of the slots being filled. Not lost, only borrowed: removing a
  crafted modifier is free, so it comes back at the end for the bench
  craft the plan was going to make there anyway.

* The annul can take the METAMOD itself, which is a third outcome, not a
  failure: you re-craft it and annul again. It is what keeps the odds of
  losing the modifier you wanted at a third rather than a half (user,
  from their own crafting). `chase`'s `annul_sinks` is this.

* A Harvest reforge strips the metamod, so each one pays for it again --
  which is why the solver only reaches for a reforge when the guarantee
  is worth two divine, i.e. for a modifier too rare to exalt for.

KNOWN SIMPLIFICATION. A reforge that fills this side completely leaves
the metamod nowhere to go, and the annul that frees a slot is then
unprotected and can take a finished modifier off the other side. That is
1 roll in 12 (the 6-modifier case), and `harvest._dead_end` models it for
the reforge-only technique. Here the overfill is charged as one extra
annul and its risk to the other side is NOT modelled, so a reforge-heavy
answer is slightly optimistic. Where the solver picks few reforges -- the
case this was written for -- the difference is small.

BLOCKING is priced, as a second variant, because the two crafts compete
for one slot. An item carries one crafted modifier without multimod, so
you cannot hold the block AND the metamod: you craft the block to slam
(its group leaves the pool, so the slam is likelier), then swap it for the
metamod when you need to annul, and the metamod is ~2 divine EVERY time it
goes back on. That buys better odds at a real price per cycle, and which
way it lands depends on how big the blocked group is against how dear the
metamod is -- so both are solved in full and the cheaper is kept, with the
margin reported either way rather than the choice being asserted.
"""
from __future__ import annotations

from app.archetypes.base import (
    cost_lines,
    resist_swap_accepted_sets,
    ArchetypeResult,
    PlanStep,
    SideTarget,
    accepted_mod_ids_for_slot,
    bench_lock_step,
    build_bench_by_group,
    find_highest_weight_block,
    not_applicable,
    slot_display_text,
)
from app.archetypes.chase import (
    build_wanted_and_junk,
    exact_chase_cost,
    guaranteed_reroll_distribution,
)
from app.archetypes.harvest import CATEGORY_COST, CATEGORY_TAGS
from app.craft_sim import AFFIX_COUNT_DISTRIBUTION, MAX_PER_SIDE
from app.archetypes.eldritch_block_exalt import ELDRITCH_ANNULMENT_ORB_ID
from app.currency import ANNULMENT_ORB_ID, EXALTED_ORB_ID, cost_to_chaos
from app.pool import PoolEntry
from app.repoe_data import RepoeIndex

NAME = "exalt_fill"


def _own_count_distribution(other_side_filled: int, free: int) -> tuple[dict[int, float], float]:
    """How many modifiers a reforge leaves on THIS side, and how often it
    overfills it.

    The metamod is stripped by the reforge itself, so the whole side is
    open while the roll happens -- which is why a 6-modifier roll can take
    the slot the metamod has to go back into. Counts above `free` are
    folded into `free` and their mass reported separately, for the caller
    to charge as the extra annul that frees a slot again.
    """
    dist: dict[int, float] = {}
    overfill = 0.0
    for total, p in AFFIX_COUNT_DISTRIBUTION.items():
        k = max(0, total - other_side_filled)
        if k > free:
            overfill += p
            k = free
        dist[k] = dist.get(k, 0.0) + p
    return dist, overfill


def run_finishing(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    own_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    other_side_filled: int,
    crafted_forced: int = 0,
    own_pinned: int = 0,
    own_crafted: list | None = None,
    eldritch_annul_cost: float | None = None,
) -> ArchetypeResult:
    """Fill `side`'s open slots with `side.mods`, with the other side
    protected by a metamod.

    `other_side_filled` is what the caller can PROVE is on the other side,
    not what it hopes for: the whole technique rests on that side being
    full, so an optimistic count would price a craft that cannot be aimed.
    `crafted_forced` reserves slots for bench crafts made at the end --
    the metamod borrows one of them, which is why a craft that needs one
    costs no extra slot. `own_pinned` is a slot occupied for the whole
    craft (a fractured modifier), which the metamod cannot borrow.

    `eldritch_annul_cost`, when given, says an ELDRITCH Orb of Annulment
    may be used instead of a plain one: the item is one of the four
    eldritch-craftable classes and carries none of the six influences.
    That orb only touches one polarity, so it needs no metamod to be
    safe -- which on these crafts is worth far more than its higher
    sticker price, because the metamod is two divine every time it goes
    back on. Both are solved and the cheaper kept.

    `own_crafted` is the resolved bench-craft target(s) this side owes.
    They are what the crafted slot holds while slamming -- made EARLY
    rather than last, which is both what a player does and what makes
    their group genuinely unavailable to the Exalted Orb. Without it the
    block would have to be some other modifier, and an item cannot carry
    two crafted modifiers.
    """
    if not side.mods:
        return not_applicable(NAME, "no required mods on this side")
    if other_side_filled < MAX_PER_SIDE:
        return not_applicable(
            NAME,
            f"needs the other side full so an Exalted Orb can only land here, but only "
            f"{other_side_filled} of {MAX_PER_SIDE} slots there are accounted for.",
        )

    # An elemental resistance target is not really one element. Harvest
    # will swap a landed resistance to a different element for ~500
    # lifeforce, keeping the tier, so a slam that lands the WRONG element
    # at the right tier is a win that costs a few chaos to collect. Every
    # rolling archetype already knew this (chaos_spam, essence_spam,
    # harvest); this one did not, so it priced "cold at T2" as 2,000
    # weight when the player will happily take any of the three at 6,000 --
    # a 3x error in the slam odds, and the plan's whole cost scales with
    # it. Reported by the user, who does exactly this swap.
    all_accepted_sets, swap_cost, swap_steps = resist_swap_accepted_sets(
        index, base_tags, own_pool, side.mods, rates, currency_names
    )
    if any(not s for s in all_accepted_sets):
        return not_applicable(NAME, "a required mod has no accepted modifier on this side")
    own_mod_ids = {e.mod_id for e in own_pool}
    if any(not (s & own_mod_ids) for s in all_accepted_sets):
        return not_applicable(
            NAME, "a required mod isn't reachable via random rolling on this side"
        )

    exalt_cost, exalt_unpriced = cost_to_chaos({EXALTED_ORB_ID: 1}, rates, currency_names)
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    if exalt_unpriced or annul_unpriced:
        return not_applicable(
            NAME, "Exalted Orb or Orb of Annulment isn't priced for this league"
        )

    protected = "suffix" if side.generation_type == "prefix" else "prefix"
    lock = bench_lock_step(index, item_class, protected, rates, currency_names)
    if lock is None:
        return not_applicable(
            NAME, "no priced 'Cannot Be Changed' bench option for this item class"
        )
    _lock_template, lock_cost = lock

    def metamod_line(count: float) -> list[dict]:
        polarity = "Prefixes" if protected == "prefix" else "Suffixes"
        return [{
            "label": f"'{polarity} Cannot Be Changed' bench craft",
            "count": count,
            "unit_chaos": lock_cost,
        }] if count > 0 and lock_cost > 0 else []

    wanted, junk_total, junk_count, group_weight = build_wanted_and_junk(
        own_pool, all_accepted_sets
    )
    if not wanted:
        return not_applicable(NAME, "no required mod on this side has any spawn weight")

    # The metamod sits in one of THIS side's slots throughout. Where a
    # bench craft is already reserved here it is the same slot -- the
    # metamod comes off (free) and the bench craft goes in -- so the
    # reservation is `max`, not a sum.
    pinned = own_pinned + max(crafted_forced, 1)
    free = MAX_PER_SIDE - pinned
    # SLOTS, not groups: one slot satisfied by "cold OR fire OR lightning"
    # needs one slot on the item, not three (see chase.is_goal).
    if free < len(side.mods):
        return not_applicable(
            NAME,
            "no room to work: the metamod needs a slot on this side alongside the modifiers "
            "being rolled and anything already pinned here.",
        )

    count_dist, overfill = _own_count_distribution(other_side_filled, free)

    # WHAT GOES IN THE CRAFTED SLOT while slamming, when it isn't the
    # metamod. An item carries ONE crafted modifier, so this is not a
    # second craft alongside the bench craft the plan already promises --
    # it is the same slot, and which modifier sits in it decides what the
    # Exalted Orb can roll.
    #
    # Two cases, and conflating them double-counts:
    #
    # * The plan already owes a bench craft on this side
    #   (`crafted_forced`). Then THAT is the block -- craft it early and
    #   it holds the slot while you slam. Its group is already out of
    #   `own_pool` (the planner strips it, since an item cannot carry two
    #   modifiers of one group), so blocking buys no FURTHER odds: the
    #   weight is already gone from the denominator. Charging a second
    #   block's worth of weight reduction here would count that twice,
    #   and picking a DIFFERENT modifier to block with would be a second
    #   crafted modifier the item cannot have -- and would quietly make
    #   the stripped pool wrong, because the group it stripped could then
    #   roll after all. Caught by the user.
    # * No bench craft owed. Then the block is a genuine extra: pick the
    #   heaviest group that a priced bench option can occupy, and its
    #   weight really does leave the pool.
    bench_by_group = build_bench_by_group(
        index, item_class, side.generation_type, rates, currency_names
    )
    owed = [c for c in (own_crafted or []) if c.resolved is not None]
    if owed:
        # The block IS the bench craft this side already owes, made early
        # instead of last: same one crafted modifier, doing two jobs. Its
        # group really does leave the pool while it sits there, which is
        # the whole reason a player crafts it before slamming.
        mod = owed[0].resolved
        groups = set(
            getattr(mod, "groups", None) or index.mods.get(mod.mod_id, {}).get("groups", [])
        )
        # THIS craft's own bench price, found by the modifier it adds --
        # not the cheapest option in the class. Several bench options cost
        # nothing at all, so a "cheapest" fallback silently priced every
        # re-craft at zero.
        price, native = 0.0, ""
        for option in index.bench_options_by_class.get(item_class, []):
            if option["actions"].get("add_explicit_mod") != mod.mod_id:
                continue
            price, unpriced = cost_to_chaos(option["cost"], rates, currency_names)
            if unpriced:
                price = 0.0
                break
            native = " + ".join(
                f"{amount}x {currency_names.get(cid, cid)}"
                for cid, amount in option["cost"].items()
            )
            break
        block = (price, {"text": mod.text}, groups, native)
    else:
        block = find_highest_weight_block(bench_by_group, group_weight, set(wanted))

    # One candidate per Harvest category, plus the no-reforge craft. Every
    # one is solved in full and the cheapest kept, for the same reason
    # `harvest._search_categories` does it: the guarantee a category buys
    # is worth wildly different amounts depending on which modifier is the
    # rare one, and there is no proxy for that short of costing it.
    # One solve per Harvest category (plus no-reforge-at-all), and the
    # cheapest wins. What is NOT enumerated here any more is how to play:
    # the crafted slot is part of the chain's state, so crafting the
    # metamod, crafting the block, slamming, annulling and reforging are
    # all moves it chooses between from wherever the item actually is.
    #
    # That is what lets it find "block, slam, and only pay the two divine
    # for the metamod once you have actually missed" -- the user's own
    # objection to paying for protection before knowing whether the slam
    # was any good. A per-variant model could not express it: it had to
    # commit to one occupant of the crafted slot for the whole craft.
    candidates: list[tuple[float, dict, str | None, float, bool]] = []
    spend_by_category: dict[str, dict] = {}
    block_weight = 0.0
    block_price = 0.0
    if block is not None:
        block_price, block_mod, block_groups, block_native = block
        block_weight = sum(group_weight.get(g, 0.0) for g in block_groups)
        # A block whose group nothing rolls is still worth crafting -- it
        # stops the slam landing in the slot the bench craft needs -- so
        # only a block that cannot be afforded at all is dropped.
        if junk_count <= 1:
            block, block_weight, block_price = None, 0.0, 0.0

    def solve_for(chaos_cost: float | None, dist, category: str | None) -> None:
        for eldritch in (False, True):
            if eldritch and eldritch_annul_cost is None:
                continue
            result = exact_chase_cost(
                wanted, junk_total, junk_count,
                other_side_count=other_side_filled, pinned=pinned,
                exalt_cost=exalt_cost, chaos_cost=chaos_cost,
                annul_cost=eldritch_annul_cost if eldritch else annul_cost,
                reroll_dist=dist, optimize=True,
                metamod_cost=lock_cost, block_cost=block_price, block_weight=block_weight,
                annul_needs_metamod=not eldritch,
            )
            if result is not None:
                candidates.append((result["cost"], result, category, chaos_cost or 0.0, eldritch))

    solve_for(None, None, None)

    for category, tag in CATEGORY_TAGS.items():
        tagged = [
            e for e in own_pool
            if tag in (index.mods.get(e.mod_id, {}).get("implicit_tags") or [])
        ]
        if not tagged:
            continue
        guaranteed: dict[str, tuple[float, float]] = {}
        guaranteed_junk = 0.0
        for e in tagged:
            hit = any(e.mod_id in accepted for accepted in all_accepted_sets)
            in_wanted = [g for g in e.groups if g in wanted]
            if in_wanted:
                g = in_wanted[0]
                gw, aw = guaranteed.get(g, (0.0, 0.0))
                guaranteed[g] = (gw + e.weight, aw + (e.weight if hit else 0.0))
            else:
                guaranteed_junk += e.weight
        reforge_cost, reforge_unpriced = cost_to_chaos(
            CATEGORY_COST[category], rates, currency_names
        )
        if reforge_unpriced:
            continue
        # The metamod a reforge needs is no longer folded in here: it is a
        # move the chain makes for itself, and the reforge strips it, so
        # the chain pays for it again the next time it needs one. What
        # stays folded in is the annul an overfilling reforge forces.
        per_reforge = reforge_cost + overfill * annul_cost
        dist = guaranteed_reroll_distribution(
            wanted, junk_total, junk_count, free, count_dist, guaranteed, guaranteed_junk,
        )
        solve_for(per_reforge, dist, category)
        spend_by_category[category] = CATEGORY_COST[category]

    if not candidates:
        return not_applicable(
            NAME, "this side's required mods can't be reached by exalting into the open slots"
        )

    _best_cost, result, category, per_reforge, eldritch_annuls = min(
        candidates, key=lambda c: c[0]
    )

    protected_polarity = "Prefixes" if protected == "prefix" else "Suffixes"
    own_polarity = f"{side.generation_type}es"
    exalts, annuls, reforges, sinks = (
        result["exalt"], result["annul"], result["chaos"], result["sink"]
    )

    # WHICH modifier each phase is for. The reforge is worth its metamod
    # only for the requirements the category guarantee can actually
    # deliver; everything else is what the Exalted Orbs are chasing. A
    # step that just says "reforge the suffixes" without naming the
    # modifier is not something a player can follow -- reported by the
    # user against this archetype's first version.
    slots_by_index = {i: m for i, m in enumerate(side.mods)}
    reforge_slot_ids: set[int] = set()
    if category is not None:
        tag = CATEGORY_TAGS[category]
        for e in own_pool:
            if tag not in (index.mods.get(e.mod_id, {}).get("implicit_tags") or []):
                continue
            for i, accepted in enumerate(all_accepted_sets):
                if e.mod_id in accepted:
                    reforge_slot_ids.add(i)
    reforge_names = ", ".join(
        slot_display_text(slots_by_index[i]) for i in sorted(reforge_slot_ids)
    )
    exalt_names = ", ".join(
        slot_display_text(m) for i, m in slots_by_index.items() if i not in reforge_slot_ids
    ) or ", ".join(slot_display_text(m) for m in side.mods)

    reforge_spend = spend_by_category.get(category or "", {})
    metamods, blocks = result["metamod"], result["block"]
    total = result["cost"]

    steps: list[PlanStep] = []
    if reforges > 0 and reforge_names and category is not None:
        steps.append(PlanStep(
            description=(
                f"Bench-craft '{protected_polarity} Cannot Be Changed', then Harvest-reforge "
                f"the {own_polarity} guaranteeing a {category} modifier, until "
                f"[{reforge_names}] lands (~{reforges:.1f} reforges). The metamod is what keeps "
                f"the reroll off your {protected}es, and the reforge strips it every time, so "
                f"it goes back on before each one. The guarantee is what makes this modifier "
                f"reachable at all: it is too rare to slam for."
            ),
            probability=None,
            cost_chaos=reforges * (per_reforge + lock_cost),
            cost_lines=(
                cost_lines(
                    rates, currency_names,
                    [(cid, amount * reforges) for cid, amount in reforge_spend.items()],
                )
                + metamod_line(reforges)
            ),
            precondition=True,
        ))
    elif reforges > 0:
        steps.append(PlanStep(
            description=(
                f"Bench-craft '{protected_polarity} Cannot Be Changed', then Harvest-reforge "
                f"the {own_polarity} (~{reforges:.1f} reforges) to clear the side and start "
                f"over. Worth it only while nothing you want is on it."
            ),
            probability=None,
            cost_chaos=reforges * (per_reforge + lock_cost),
            cost_lines=(
                cost_lines(
                    rates, currency_names,
                    [(cid, amount * reforges) for cid, amount in reforge_spend.items()],
                )
                + metamod_line(reforges)
            ),
            precondition=True,
        ))
    if blocks > 0 and block is not None:
        _bc, block_mod, _bg, block_native = block
        if block_mod is None:
            what = (
                f"the bench modifier this side already needs (the plan's last step) "
                f"-- make it NOW rather than at the end"
            )
            why = (
                "It holds the crafted slot so the slam cannot land in it, and its group is "
                "already out of the pool these odds are measured against. It is the same one "
                "crafted modifier, not a second one: the metamod goes over it when you need to "
                "annul, and it goes back on afterwards."
            )
        else:
            share = block_weight / sum(group_weight.values()) if group_weight else 0.0
            what = (
                f"'{block_mod.get('text', '?')}'"
                + (f" ({block_native})" if block_native else "")
            )
            why = (
                f"It takes its whole group out of what an Exalted Orb can roll here "
                f"({block_weight:,.0f} weight, {share:.1%} of this side)."
            )
        steps.append(PlanStep(
            description=(
                f"With [{reforge_names or 'the modifier from before'}] on the item, bench-craft "
                f"{what} into the free crafted slot before slamming (~{blocks:.1f} times). "
                f"{why} Do this INSTEAD of putting the metamod back: the reforge already "
                f"stripped it, and protection is only worth paying for once a slam has actually "
                f"missed."
            ),
            probability=None,
            cost_chaos=blocks * block_price,
            cost_lines=[{
                "label": (block_mod or {}).get("text", "bench craft"),
                "count": blocks,
                "unit_chaos": block_price,
            }] if block_price > 0 else [],
        ))
    steps.append(PlanStep(
        description=(
            f"Exalted Orb an open {side.generation_type} slot for [{exalt_names}] "
            f"(~{exalts:.1f} orbs). The {protected}es are full, so the orb can only add a "
            f"{side.generation_type}, and it adds exactly ONE modifier: what you already landed "
            f"is never at risk."
        ),
        probability=None,
        cost_chaos=exalts * exalt_cost,
        cost_lines=cost_lines(rates, currency_names, [(EXALTED_ORB_ID, exalts)]),
    ))
    if annuls > 0 and eldritch_annuls:
        steps.append(PlanStep(
            description=(
                f"Missed, and the {own_polarity} are full: ELDRITCH Orb of Annulment to clear a "
                f"slot (~{annuls:.1f} orbs), then go again. Eldritch currency only ever touches "
                f"one polarity, so it cannot reach the {protected}es you already finished: no "
                f"metamod needed, which is why it wins here despite costing more per orb. It "
                f"does need the right Horror dominant to point it at your {own_polarity} (see "
                f"the eldritch technique's own dominance note, flagged as unverified). It is "
                f"still random WITHIN this side, so it can take a modifier you wanted; that is "
                f"priced in."
            ),
            probability=None,
            cost_chaos=annuls * (eldritch_annul_cost or 0.0),
            cost_lines=cost_lines(
                rates, currency_names, [(ELDRITCH_ANNULMENT_ORB_ID, annuls)]
            ),
        ))
    elif annuls > 0:
        steps.append(PlanStep(
            description=(
                f"Missed, and the {own_polarity} are full: bench-craft "
                f"'{protected_polarity} Cannot Be Changed' over the block "
                f"(~{metamods - reforges:.1f} more, on top of the ones the reforges already paid for) and Orb of Annulment "
                f"to clear a slot (~{annuls:.1f} orbs), then go again. Three things can go: the "
                f"junk, a modifier you wanted, or the metamod itself. The metamod is what keeps "
                f"the annul off your {protected}es."
            ),
            probability=None,
            cost_chaos=annuls * annul_cost + max(0.0, metamods - reforges) * lock_cost,
            cost_lines=(
                cost_lines(rates, currency_names, [(ANNULMENT_ORB_ID, annuls)])
                + metamod_line(max(0.0, metamods - reforges))
            ),
        ))

    notes = [
        ("An ELDRITCH Orb of Annulment does the clearing here: it is scoped to one polarity, so "
         "no metamod is needed to keep it off the side you already finished. Only available "
         "because this is one of the four eldritch-craftable armour classes and the item carries "
         "none of the six influences."
         if eldritch_annuls else
         "A plain Orb of Annulment does the clearing here, behind the metamod. An Eldritch "
         "Annulment would need no metamod, but this item cannot take eldritch currency."),
        "Exact expected totals (absorbing Markov chain over the whole craft, including which "
        "modifier is crafted into the one crafted slot at each point, with the cheapest move "
        f"chosen in every state): {exalts:.1f} Exalted Orbs, {annuls:.1f} Orbs of Annulment, "
        f"{reforges:.1f} Harvest reforges, {metamods:.1f} metamod crafts, {blocks:.1f} blocks."
    ]
    if block is None:
        notes.append(
            "No blockable junk group here: nothing this side rolls has a priced bench craft "
            "that could occupy the crafted slot without also being something you need."
        )

    steps.extend(swap_steps)
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=total + swap_cost,
        notes=notes,
        # The metamod is what makes this safe for the other side, and it
        # is a precondition of the technique rather than a risk it runs.
        restart_probability=0.0,
    )
