"""ALGORITHM_PLAN.md §5 — annul_cleanup: chase 2 required mods on one
side together (1 essence-forced, 1 hoped-for on the same roll — the
essence math itself is the same shape `essence_spam` already uses), then
clean up any extra mod that also landed via a regular Orb of Annulment,
so the side ends up with EXACTLY those 2 mods plus open slot(s) — the
clean starting state `harvest.run_finishing` needs.

Confirmed directly by the user (not guessed, and specifically corrected
mid-design — see the conversation this was derived in):
- Regular (non-Eldritch) Orb of Annulment removes ONE random mod from
  **anywhere on the item**, prefix or suffix — NOT scoped to one side
  the way Eldritch Annulment is (already modeled correctly in
  `eldritch_block_exalt.py`). A fractured mod is exempt; nothing else
  is, including the essence-forced mod itself once it's actually landed
  — "forced" only means guaranteed to land, not protected afterward.
- It DOES respect an active "Cannot Be Changed" bench-lock — but this
  module deliberately never locks anything: the OTHER side is still
  fully undetermined at this point regardless (a later, separate
  finishing phase handles it no matter what's currently there), so a
  stray Annulment hit landing there costs nothing extra. Locking it
  preemptively would only add "might have to re-pay to re-lock it" risk
  (Annulment can strip the lock craft itself, since it's its own affix
  slot) for zero benefit — so it's simply left open.

Computed via EXACT closed-form math, not simulation — an earlier version
of this module Monte Carlo simulated the whole reroll-then-annul process
end to end, on the theory that "reroll -> maybe annul -> restart-on-bad-
luck" is a genuinely stateful retry process with no closed form. That
theory turned out to be wrong, per the user's own correction: the same
"junk bucket" weighted-averaging idea already used here (track only the
ONE group we care about — the hoped-for mod's — exactly, and collapse
every OTHER group per side into a running-average-shrinking total+count,
since it doesn't matter WHICH irrelevant group a draw happened to land,
only that it wasn't the target) is exactly what makes `craft_sim.py`'s
exact recursion and `harvest.py`'s `_try_category` closed-form instead of
simulated, and it applies here too. The specific insight that makes the
annul-restart step tractable: a side caps at `MAX_PER_SIDE` (3) and this
module only ever targets exactly 2 wanted mods, so there is NEVER more
than 1 excess mod to clean up — annul-restart isn't a general Markov
chain, it's a small, bounded recursion over how many mods remain on the
OTHER side (also capped at 3). See `_exact_hit_distribution` and
`_annul_expected_and_restart` below for the two pieces this splits into.

Per-draw modeling uses the SAME junk-bucket-aggregation technique
`eldritch_block_exalt.py` validated (track one wanted group exactly,
collapse every other group per side into a running-average-shrinking
total+count) — a first version of this module reused
`craft_sim.simulate_full_roll` directly instead (simpler, since that
already does "one whole-item reroll respecting forced slots"), but that
scans the real pool lists on every draw and measured at ~13s for 1000
trials on a real case — unacceptably slow, same anti-pattern the
fossil_combo work already fixed once. Deliberately uses its OWN
total/count junk-shrinking formula (not `craft_sim.py`'s more refined
sum-of-squares one) to stay faithful to what this module already modeled
before going exact — upgrading the underlying approximation quality
would be a separate, unrequested decision.

Scope: exactly 2 wanted mods on one side (1 essence-forced, 1 hoped-for)
— matches how `planner.py` uses this (the 3rd of 3 required mods on a
side is deferred to `harvest.run_finishing` separately, not handled
here). The hoped-for mod IS broadened across the elemental resistances, the
same way `essence_spam`/`chaos_spam` do it (`base.resist_swap_accepted_
sets`): Harvest will swap a landed resistance to another element for
~500 lifeforce with the tier preserved, so a roll that lands the "wrong"
element at the right tier is a win costing a few chaos to collect.
Leaving it out made this technique quote three times the applications it
really needs whenever the hoped-for mod was a resistance -- the user
spotted an essence step repeating 217 times for a cold resistance that
any element would have satisfied.

The "annul away whatever landed beyond the wanted count" cleanup shape
here isn't inherently essence-specific (confirmed by the user) — it's
just the most common case, and the one `planner.py` wires up first.
Harvest's "Reforge including a [category]" foundation (see harvest.py's
module docstring) could pair with the same cleanup loop, but its
guarantee is a *weighted random category member*, not one deterministic
`forced_mod_id` — generalizing would need the "what's guaranteed to
land, and with what distribution" half of this module factored out from
the "annul until clean" half, not just a parameter swap. A fossil-based
foundation is a different shape again: fossils reweight the pool rather
than guaranteeing anything, so there's no single forced mod to protect
from Annulment at all, and pairing that with this cleanup pattern would
need its own design pass. Both are real, deferred generalizations, not
implemented here.
"""
from __future__ import annotations

from app.archetypes.base import (
    cost_lines,
    ArchetypeResult,
    PlanStep,
    SideTarget,
    TargetSlot,
    accepted_mod_ids_for_slot,
    resist_swap_accepted_sets,
    swap_note,
    slot_display_text,
    not_applicable,
)
from app.craft_sim import AFFIX_COUNT_DISTRIBUTION, MAX_PER_SIDE
from app.currency import ANNULMENT_ORB_ID, cost_to_chaos
from app.mod_resolver import TargetModResolution
from app.pool import PoolEntry, expected_attempts
from app.repoe_data import RepoeIndex

NAME = "annul_cleanup"


def _build_junk(pool: list[PoolEntry], excluded_groups: set[str]) -> tuple[float, int]:
    """(total_weight, group_count) of every group in `pool` NOT in
    `excluded_groups` — the running-average-shrinking junk bucket."""
    group_weight: dict[str, float] = {}
    for e in pool:
        for g in e.groups:
            group_weight[g] = group_weight.get(g, 0.0) + e.weight
    junk_total = sum(w for g, w in group_weight.items() if g not in excluded_groups)
    junk_count = sum(1 for g in group_weight if g not in excluded_groups)
    return junk_total, junk_count


def _build_hoped_groups(
    pool: list[PoolEntry], hoped_accepted: set[str]
) -> tuple[tuple[float, float], ...]:
    """One `(group_total_weight, accepted_weight)` pair per mod GROUP that
    can satisfy the hoped-for slot.

    Usually one pair: a single-family target's accepted ids all come from
    the same tier ladder, hence the same group. A slot the player left
    open across families ("Life OR Energy Shield") produces one pair per
    family, and they are genuinely independent — an item can hold a Life
    mod AND an Energy Shield mod, so drawing one group does not remove the
    other. That independence is why the caller can't just sum them into a
    single pseudo-group: doing so would forbid the item from ever carrying
    both, deleting a real competitor for the remaining slots.
    """
    group_weight: dict[str, float] = {}
    accepted_weight: dict[str, float] = {}
    for e in pool:
        for g in e.groups:
            group_weight[g] = group_weight.get(g, 0.0) + e.weight
            if e.mod_id in hoped_accepted:
                accepted_weight[g] = accepted_weight.get(g, 0.0) + e.weight
    return tuple(
        (group_weight[g], aw) for g, aw in sorted(accepted_weight.items()) if aw > 0
    )


def _junk_shrink_table(total: float, count: int, max_draws: int) -> list[tuple[float, int]]:
    """table[k] = (total, count) after k draws from this junk bucket,
    each draw removing the bucket's own CURRENT average-sized group
    (total/count, then count -= 1) — the same formula the old simulation
    applied per-draw, precomputed here since it's a pure function of
    "how many draws so far" and nothing else about the recursion path
    (what actually makes `_exact_hit_distribution` below memoizable:
    floats threaded through a recursion can't be reliably used as a memo
    key, but the small int index into this table can — same trick used
    for `craft_sim.py`'s own recursion this session)."""
    table = [(total, count)]
    t, c = total, count
    for _ in range(max_draws):
        avg = t / c if c > 0 else 0.0
        t = max(0.0, t - avg)
        c = max(0, c - 1)
        table.append((t, c))
    return table


def _exact_hit_distribution(
    remaining_draws: int,
    own_forced: int,
    other_forced: int,
    hoped_groups: tuple[tuple[float, float], ...],
    own_junk_total: float,
    own_junk_count: int,
    other_junk_total: float,
    other_junk_count: int,
) -> dict[tuple[int, int], float]:
    """Exact joint P(the hoped-for mod's group is drawn AND hits its
    accepted tier, AND the reroll ends with (own_count, other_count)
    mods on the two sides) — restricted to hit-paths only (a miss, or
    the group never coming up at all, contributes 0 here; summing every
    value this returns gives exactly `p1`, the probability the hoped-for
    mod lands at all on one reroll).

    Mirrors `craft_sim.py`'s own exact recursion's shape (weighted draw
    among live candidates each step, junk buckets shrunk via a
    precomputed lookup table instead of threaded floats so the whole
    thing is memoizable) but is deliberately its own, separate
    computation: the junk-shrink formula is this module's own total/count
    average (see module docstring), not `craft_sim.py`'s sum-of-squares
    one.

    `hoped_groups` carries one (group_total, accepted_within_group) pair
    per group that can satisfy the hoped slot -- several when the player
    left that slot open across families. Which groups are still undrawn is
    tracked as a BITMASK rather than the single boolean this used to
    thread, because the groups are INDEPENDENT: drawing one (even hitting
    it) leaves the others in the pool, still able to roll and still
    consuming a slot if they do. Summing them into one pseudo-group would
    be wrong for exactly that reason -- it would forbid the item from ever
    carrying two of them.

    Landing the hoped-for mod does NOT stop the reroll — the total affix
    count for this attempt still needs filling, so drawing continues
    (now purely junk-vs-junk) until `remaining_draws` is exhausted or
    both sides hit `MAX_PER_SIDE`. That's why the state has to carry
    `hit_so_far` all the way to the base case rather than returning the
    moment a hit occurs.
    """
    own_table = _junk_shrink_table(own_junk_total, own_junk_count, remaining_draws)
    other_table = _junk_shrink_table(other_junk_total, other_junk_count, remaining_draws)

    all_available = (1 << len(hoped_groups)) - 1

    memo: dict[tuple, dict[tuple[int, int], float]] = {}

    def recurse(
        own_count: int,
        other_count: int,
        available_mask: int,
        hit_so_far: bool,
        own_junk_draws: int,
        other_junk_draws: int,
        draws_left: int,
    ) -> dict[tuple[int, int], float]:
        if draws_left <= 0 or (own_count >= MAX_PER_SIDE and other_count >= MAX_PER_SIDE):
            return {(own_count, other_count): 1.0} if hit_so_far else {}

        key = (own_count, other_count, available_mask, hit_so_far, own_junk_draws, other_junk_draws, draws_left)
        cached = memo.get(key)
        if cached is not None:
            return cached

        own_junk_rem, _ = own_table[own_junk_draws]
        other_junk_rem, _ = other_table[other_junk_draws]
        own_open = own_count < MAX_PER_SIDE
        other_open = other_count < MAX_PER_SIDE

        live: list[tuple[int, float, float]] = []
        if own_open:
            for i, (group_total, group_accepted) in enumerate(hoped_groups):
                if (available_mask >> i) & 1 and group_total > 0:
                    live.append((i, group_total, group_accepted))
        w_own_junk = own_junk_rem if (own_open and own_junk_rem > 0) else 0.0
        w_other_junk = other_junk_rem if (other_open and other_junk_rem > 0) else 0.0
        total_w = sum(t for _i, t, _a in live) + w_own_junk + w_other_junk

        result: dict[tuple[int, int], float] = {}
        if total_w <= 0:
            memo[key] = result
            return result

        def _merge(sub: dict[tuple[int, int], float], p: float) -> None:
            for k, v in sub.items():
                result[k] = result.get(k, 0.0) + p * v

        for i, group_total, group_accepted in live:
            p_slot = group_total / total_w
            p_hit_within = group_accepted / group_total
            # Only THIS group leaves the pool. The slot's other groups stay
            # live even after a hit -- they are separate mods that can still
            # roll, and still take a slot if they do.
            next_mask = available_mask & ~(1 << i)
            if p_hit_within > 0:
                _merge(
                    recurse(own_count + 1, other_count, next_mask, True,
                            own_junk_draws, other_junk_draws, draws_left - 1),
                    p_slot * p_hit_within,
                )
            if p_hit_within < 1.0:
                _merge(
                    recurse(own_count + 1, other_count, next_mask, hit_so_far,
                            own_junk_draws, other_junk_draws, draws_left - 1),
                    p_slot * (1.0 - p_hit_within),
                )
        if w_own_junk > 0:
            _merge(
                recurse(own_count + 1, other_count, available_mask, hit_so_far,
                        own_junk_draws + 1, other_junk_draws, draws_left - 1),
                w_own_junk / total_w,
            )
        if w_other_junk > 0:
            _merge(
                recurse(own_count, other_count + 1, available_mask, hit_so_far,
                        own_junk_draws, other_junk_draws + 1, draws_left - 1),
                w_other_junk / total_w,
            )

        memo[key] = result
        return result

    return recurse(own_forced, other_forced, all_available, False, 0, 0, remaining_draws)


def _annul_expected_and_restart(own_count: int, other_count: int, target_count: int) -> tuple[float, float]:
    """(expected number of Annulment draws, probability the process
    eventually restarts) to clean `own_count` down to `target_count` on
    the wanted side, given `other_count` mods currently on the other
    side. Only ever called with `own_count > target_count`.

    Each Annulment draw is uniform among every mod currently on the
    WHOLE item (confirmed mechanic — see module docstring): with
    `target_count` wanted mods, `excess = own_count - target_count`
    excess mods on this side, and `other_count` mods on the other side,
    a draw hits a wanted mod (restart) with probability
    `target_count / total`, hits an excess mod (done, success) with
    probability `excess / total`, or hits an other-side mod (wasted,
    `other_count -= 1`, try again) with probability `other_count /
    total`. `excess` is asserted to be exactly 1 — this module only ever
    targets 2 wanted mods on a side capped at `MAX_PER_SIDE` (3), so
    there is never more than one excess mod to remove; a general
    `excess` would need a fuller recursion, not needed for this module's
    actual scope.
    """
    excess = own_count - target_count
    assert excess == 1, f"unexpected excess count {excess} for a 2-wanted-mod side"
    total = target_count + excess + other_count
    p_restart_here = target_count / total
    p_waste_here = other_count / total
    if other_count == 0:
        return 1.0, p_restart_here
    sub_expected, sub_restart = _annul_expected_and_restart(own_count, other_count - 1, target_count)
    expected = 1.0 + p_waste_here * sub_expected
    restart = p_restart_here + p_waste_here * sub_restart
    return expected, restart


def run(
    index: RepoeIndex,
    base_tags: set[str],
    side: SideTarget,
    wanted: list[TargetModResolution],
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    essence_id: str,
    forced_mod_id: str,
    forced_slot: TargetSlot,
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> ArchetypeResult:
    """Chase `wanted` (exactly 2 required mods on `side`, one of them —
    `forced_slot`, a member of `wanted` by identity — guaranteed via
    `essence_id`, whose actual result is `forced_mod_id`) down to a clean
    state — those 2 mods and nothing else extra on this side — via
    essence re-application plus Annulment cleanup. `prefix_forced`/
    `suffix_forced` must already include the essence's own forced slot
    (same convention as `essence_spam`'s `own_forced`), not just
    crafted-mod counts. `prefix_pool`/`suffix_pool` should be the RAW
    (not yet forced-mod-excluded) pools — this function excludes the
    forced mod's own group itself, same as `essence_spam` does.

    `forced_mod_id` is NOT always `forced_slot.resolved.mod_id` — see
    `mod_resolver.essence_names_for_target`'s docstring: the essence
    actually forced can be a different, equal-or-better mod in the same
    family than whatever `forced_slot` originally resolved to (e.g. an
    essence-only mod that out-rolls the T1 reroll tier it shares a family
    with). `forced_slot` identifies WHICH of the 2 wanted mods this
    essence is standing in for (by object identity, not mod id
    comparison — the two can legitimately differ); `forced_mod_id` is
    what the essence actually produces, used for its own display text/
    group-exclusion.
    """
    if len(wanted) != 2:
        return not_applicable(NAME, "this technique models exactly 2 wanted mods on this side")

    hoped = [t for t in wanted if t is not forced_slot]
    if len(hoped) != 1:
        return not_applicable(NAME, "expected exactly one non-forced wanted mod")
    own_pool_for_swap = prefix_pool if side.generation_type == "prefix" else suffix_pool
    # Broadened across the sibling elements where that applies; the
    # helper refuses to borrow a family that is independently required on
    # this same side (e.g. the essence itself forcing lightning), so the
    # forced modifier's own element is never double-counted.
    swap_sets, swap_cost, swap_steps = resist_swap_accepted_sets(
        index, base_tags, own_pool_for_swap, hoped, rates, currency_names
    )
    hoped_accepted = swap_sets[0] if swap_sets else set()
    if not hoped_accepted:
        return not_applicable(NAME, "the hoped-for mod isn't reachable via random rolling")

    forced_mod = index.mods.get(forced_mod_id, {})
    forced_groups = set(forced_mod.get("groups", []))
    own_pool = own_pool_for_swap
    own_pool_after_forced = [e for e in own_pool if not (set(e.groups) & forced_groups)]
    reduced_prefix_pool, reduced_suffix_pool = (
        (own_pool_after_forced, suffix_pool)
        if side.generation_type == "prefix"
        else (prefix_pool, own_pool_after_forced)
    )

    # One entry per group that can satisfy the hoped slot — several when
    # the player left it open across families. The HOPED role is the
    # luck-based one, so it's exactly where several acceptable outcomes
    # help most, which is why this is modelled properly rather than
    # refused (an earlier pass gated it off while the distribution below
    # still assumed a single group).
    hoped_groups = _build_hoped_groups(own_pool_after_forced, hoped_accepted)
    if not hoped_groups:
        return not_applicable(NAME, "the hoped-for mod's group has no weight on this base")

    # The NAMES of those same groups, so they're kept out of the junk
    # bucket — every group that can satisfy the hoped slot is tracked
    # exactly by `hoped_groups` above, so counting it as junk too would
    # double-count its weight. Named separately from `hoped_groups` on
    # purpose: that one holds the (total, accepted) pairs the recursion
    # needs, this one is just a set of group ids for exclusion.
    hoped_group_names = {
        g
        for e in own_pool_after_forced
        if e.mod_id in hoped_accepted
        for g in e.groups
    }

    if side.generation_type == "prefix":
        own_junk_total, own_junk_count = _build_junk(reduced_prefix_pool, hoped_group_names)
        other_junk_total, other_junk_count = _build_junk(reduced_suffix_pool, set())
        own_forced, other_forced = prefix_forced, suffix_forced
    else:
        own_junk_total, own_junk_count = _build_junk(reduced_suffix_pool, hoped_group_names)
        other_junk_total, other_junk_count = _build_junk(reduced_prefix_pool, set())
        own_forced, other_forced = suffix_forced, prefix_forced

    essence_cost, essence_unpriced = cost_to_chaos({essence_id: 1}, rates, currency_names)
    annul_cost, annul_unpriced = cost_to_chaos({ANNULMENT_ORB_ID: 1}, rates, currency_names)
    unpriced = essence_unpriced + annul_unpriced

    # Exact joint P(hit AND final (own_count, other_count)), summed over
    # the real total-affix-count distribution — see
    # `_exact_hit_distribution`'s own docstring.
    combined: dict[tuple[int, int], float] = {}
    for total, p_total in AFFIX_COUNT_DISTRIBUTION.items():
        remaining_draws = max(0, total - own_forced - other_forced)
        sub = _exact_hit_distribution(
            remaining_draws, own_forced, other_forced, hoped_groups,
            own_junk_total, own_junk_count, other_junk_total, other_junk_count,
        )
        for k, v in sub.items():
            combined[k] = combined.get(k, 0.0) + p_total * v

    p1 = sum(combined.values())
    if p1 <= 0:
        return not_applicable(NAME, "target combination has zero probability on this base")

    target_count = len(wanted)  # == 2, enforced above
    e_annuls_per_attempt = 0.0
    p_restart = 0.0
    for (own_count, other_count), joint_p in combined.items():
        if own_count <= target_count:
            continue  # nothing extra landed on this side -- no annul needed, no restart risk
        cond_p = joint_p / p1
        e_annuls, restart_p = _annul_expected_and_restart(own_count, other_count, target_count)
        e_annuls_per_attempt += cond_p * e_annuls
        p_restart += cond_p * restart_p

    p_overall_success = 1.0 - p_restart
    if p_overall_success <= 0:
        return not_applicable(
            NAME, "annul-cleanup restarts with certainty here -- not a viable technique"
        )

    # A restart re-enters the essence-retry step from scratch, so essence
    # applications AND Annulments accumulate across every outer attempt,
    # including ones that end in a restart -- standard compound-
    # expectation identity (Wald's), since the number of outer attempts,
    # the essence-retries-per-attempt, and the annuls-per-attempt are all
    # independent of each other:
    #   E[total essence apps] = E[outer attempts] * E[essence apps | one attempt]
    #   E[total annuls]       = E[outer attempts] * E[annuls | one attempt]
    avg_essence = expected_attempts(p_overall_success) * expected_attempts(p1)
    avg_annul = expected_attempts(p_overall_success) * e_annuls_per_attempt

    total_cost = avg_essence * essence_cost + avg_annul * annul_cost

    # Always the essence's own actual result, not `forced_slot`'s
    # originally-requested text — they can legitimately differ (see this
    # function's docstring), and the step below describes what applying
    # the essence really produces.
    forced_text = forced_mod.get("text", "?")
    hoped_text = slot_display_text(hoped[0])
    essence_name = index.essences.get(essence_id, {}).get("name", "the essence")
    other_polarity = "suffixes" if side.generation_type == "prefix" else "prefixes"
    steps = [
        PlanStep(
            description=(
                f"Apply {essence_name} on your {side.generation_type}es. It guarantees "
                f"'{forced_text}'. Repeat until '{hoped_text}' ALSO lands on the same roll "
                f"(~{avg_essence:.1f} applications to get through this step once, redos "
                f"after a bad Annulment included)."
                + swap_note(swap_steps)
            ),
            probability=None,
            cost_chaos=avg_essence * essence_cost,
            cost_lines=cost_lines(rates, currency_names, [(essence_id, avg_essence)]),
            unpriced=essence_unpriced,
        ),
        PlanStep(
            description=(
                f"Annul any extra modifier that landed alongside your 2 wanted "
                f"{side.generation_type}es (~{avg_annul:.1f} expected). It can hit ANY mod on "
                f"the item, not just this side. Losing junk is fine, but if it takes a wanted "
                f"{side.generation_type}, go back to the previous step."
            ),
            probability=None,
            cost_chaos=avg_annul * annul_cost,
            cost_lines=cost_lines(rates, currency_names, [(ANNULMENT_ORB_ID, avg_annul)]),
            unpriced=annul_unpriced,
        ),
        *swap_steps,
    ]
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=total_cost + swap_cost,
        notes=[
            "Computed exactly (closed-form junk-bucket recursion, no simulation). "
            "see app/archetypes/annul_cleanup.py's module docstring for the confirmed "
            "Annulment mechanics and the exact derivation this relies on.",
        ],
    )
