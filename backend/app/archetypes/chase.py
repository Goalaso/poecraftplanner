"""The exact cost of an EXALT-LED CHASE: fill this side's open slots one
modifier at a time, clear a slot when it comes out wrong, and reroll the
whole side when nothing wanted has landed.

Currency-agnostic on purpose. The moves are the same whichever orbs pay
for them, so `eldritch_block_exalt` (Eldritch Exalted / Chaos /
Annulment, armour only, never on an influenced item) and `exalt_fill`
(plain Exalted Orb + Orb of Annulment behind a Cannot Be Changed metamod,
which is all that is left once eldritch currency is off the table) hand
the same solver three different prices and read the answer the same way.

Extracted from eldritch_block_exalt with no change in behaviour beyond
one added option: `chaos_cost=None`, for a craft with no way to reroll
just this side, where being stuck means annulling instead.
"""
from __future__ import annotations

import itertools

from app.craft_sim import AFFIX_COUNT_DISTRIBUTION, MAX_PER_SIDE
from app.pool import PoolEntry


def build_wanted_and_junk(
    own_pool: list[PoolEntry], accepted_sets: list[set[str]]
) -> tuple[dict[str, tuple[float, float, str, int]], float, int, dict[str, float]]:
    """Splits `own_pool`'s groups into the handful relevant to a target vs.
    everything else. Returns:
    - wanted: group -> (total_weight, accepted_weight, a representative
      accepted mod_id, target index) — a draw landing this group resolves
      to a hit with probability accepted_weight/total_weight, same
      within-group math as craft_sim.py's exact calculator. Which
      specific accepted mod_id gets returned on a hit doesn't matter
      beyond membership in the right accepted set, so one representative
      is enough.
    - junk_total, junk_count: aggregate of every other group, for the
      shrink-by-running-average approximation.
    - group_weight: every group's total weight, precomputed once so the
      exalt step can look up wanted/block group weights in O(1) instead
      of rescanning the pool on every attempt.
    """
    group_weight: dict[str, float] = {}
    for e in own_pool:
        for g in e.groups:
            group_weight[g] = group_weight.get(g, 0.0) + e.weight

    wanted: dict[str, tuple[float, float, str, int]] = {}
    for idx, accepted in enumerate(accepted_sets):
        accepted_weight_by_group: dict[str, float] = {}
        rep_mod_id_by_group: dict[str, str] = {}
        for e in own_pool:
            if e.mod_id in accepted:
                for g in e.groups:
                    accepted_weight_by_group[g] = accepted_weight_by_group.get(g, 0.0) + e.weight
                    rep_mod_id_by_group.setdefault(g, e.mod_id)
        for g, aw in accepted_weight_by_group.items():
            # Keyed by GROUP, so two different target slots drawing from
            # the same group would overwrite each other and silently lose
            # one. That stays unreachable by construction rather than by
            # luck: `planner.slot_validation_errors` rejects two slots
            # sharing a group, because an item can hold at most one mod
            # from a group and such a request is unsatisfiable anyway.
            #
            # The case this DOES have to handle — one slot whose
            # alternatives span several groups ("Life OR Energy Shield") —
            # is fine: each group gets its own entry pointing at the same
            # `idx`, `_scoped_reroll` pops only the group it drew, and the
            # slot's other groups stay live. Verified directly.
            wanted[g] = (group_weight[g], aw, rep_mod_id_by_group[g], idx)

    junk_total = sum(w for g, w in group_weight.items() if g not in wanted)
    junk_count = sum(1 for g in group_weight if g not in wanted)
    return wanted, junk_total, junk_count, group_weight



def exact_chase_cost(
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    pinned: int,
    exalt_cost: float,
    chaos_cost: float | None,
    annul_cost: float,
    reroll_dist: dict[tuple[tuple[int, ...], int], float] | None = None,
    optimize: bool = False,
    annul_sinks: int = 0,
    sink_recost: float = 0.0,
    allow_annul: bool = True,
    metamod_cost: float | None = None,
    block_cost: float = 0.0,
    block_weight: float = 0.0,
    annul_needs_metamod: bool = True,
    policy_out: dict | None = None,
) -> dict[str, float] | None:
    """Exact expected cost of the exalt-led chase, as an absorbing Markov
    chain. No sampling: one linear solve per currency.

    THE STATE is what makes this worth doing. Each wanted group is
    `absent`, `accepted` (the tier we want landed) or `blocked` (the group
    landed at a tier we don't want -- it still occupies a slot and still
    stops that group rolling again, which is why it cannot be lumped in
    with junk). Plus `j`, how many junk mods sit in the workable slots.
    `pinned` slots (a fracture, a reserved bench craft) are outside all of
    it, and in particular outside the annul, which cannot touch a
    fractured mod.

    THE MOVES are the ones a player actually makes:
      * a slot is open -> Exalted Orb, which adds exactly one modifier for
        a fraction of a reroll's price and never wastes an application
      * every workable slot full and nothing wanted yet -> a reroll of
        this side, clearing them all at once. `chaos_cost=None` says no
        such reroll exists for this craft -- with eldritch currency ruled
        out, nothing but a Harvest reforge rerolls one side, and that is
        not always available -- and then being stuck means annulling, one
        slot at a time, exactly as the "something wanted has landed" case
        already does.
      * full but something wanted HAS landed -> Eldritch Annul, uniform
        over the non-pinned mods, so it can take the thing you wanted

    The simulation this replaces threaded that state imperatively and
    restarted with `continue`, which is how a restart could silently
    forget the junk mod the annul left behind. Here losing a target is
    just an edge back to a state that still records the junk, so the whole
    class of mistake is gone -- along with the 2000-trial noise.

    `reroll_dist` replaces the built-in Eldritch Chaos outcome with a
    reroll of this side that is distributed differently -- a Harvest
    reforge, which guarantees one modifier of a chosen category. Build it
    with `reroll_distribution` below.

    `optimize` picks the CHEAPEST move in every state (policy iteration on
    the real prices) instead of following the fixed rule above. The fixed
    rule is right whenever a reroll is cheap relative to an annul, which
    is the eldritch case it was written for. It is badly wrong once a
    reroll costs two divine: with two workable slots, "full and something
    wanted has landed -> annul" throws away the modifier you were waiting
    for half the time, and a player would reforge, or wait, instead. The
    optimal policy is what a crafter actually does, so it is what a plan
    should be priced at.

    `annul_sinks` are slots on this side that the annul can also take but
    that cost nothing to lose beyond putting them back -- in practice the
    "Cannot Be Changed" metamod itself, which an Orb of Annulment is free
    to remove. Reported by the user from their own crafting: with the
    metamod, the modifier you wanted, and one junk modifier on the side,
    the annul is a THREE-way draw, not a two-way one, so the chance of
    losing your good modifier is a third rather than a half. Each such hit
    costs `sink_recost` (re-crafting the metamod) and leaves the state
    alone.

    `metamod_cost` turns on the CRAFTED SLOT as part of the state, which
    is the whole game once ordinary currency is doing the work. The item
    has one crafted modifier, and what sits in it decides what you can do
    next:

      * the "Cannot Be Changed" metamod -- the only thing that makes an
        Orb of Annulment safe, and the only thing that lets a Harvest
        reforge touch one side. Costs `metamod_cost` (~2 divine) and is
        stripped by every reforge.
      * a BLOCK -- a cheap bench craft occupying the slot so its whole
        modifier group (`block_weight`) cannot roll, which makes a slam
        likelier. Costs `block_cost`.

    Making it a state rather than a fixed choice is what lets the answer
    be "block first, and only pay for the metamod once you have actually
    missed" -- exactly the user's objection to paying two divine before
    knowing whether the slam was any good, and a play no per-variant
    model can express. Leave it None and the chain behaves as it always
    did, which is what `eldritch_block_exalt` still wants.

    `annul_needs_metamod=False` is for an ELDRITCH Orb of Annulment.
    Eldritch currency only ever touches one polarity, so it cannot reach
    the side you already finished -- no metamod is needed to make it
    safe, and the crafted slot stays free for the block. It costs about
    twice a plain Annulment and saves the two divine the metamod would
    have cost, which on these crafts is most of the price. (It needs the
    right Horror dominant to point it at this side; see
    `eldritch_block_exalt`, whose dominance step text is flagged as
    unverified.)

    `allow_annul=False` takes the Orb of Annulment off the table
    entirely, for the craft where nothing on the item is protecting the
    other side -- with no metamod on, an annul is as likely to take a
    finished modifier from over there as the junk here, so a player who
    has chosen not to craft the metamod simply does not annul: they
    reroll instead. Every "full" state then has to reroll, and if there
    is no reroll either the craft is a dead end and this returns None.

    `policy_out`, if given, is filled with the move chosen in every state
    -- the ONLY way to check these numbers against a simulation, since
    simulating a hand-written policy just measures the hand-written
    policy. See scratchpad validate_slot.py.

    Returns expected counts and total, or None when no state can ever
    reach the goal.
    """
    groups = list(wanted)
    free = MAX_PER_SIDE - pinned
    if free <= 0 or not groups:
        return None

    ABSENT, ACCEPTED, BLOCKED = 0, 1, 2

    def used(status: tuple[int, ...], j: int) -> int:
        return sum(1 for s in status if s != ABSENT) + j

    # The crafted slot, when it is being modelled: EMPTY (a reforge just
    # stripped it), BLOCK, or METAMOD.
    EMPTY, HAS_BLOCK, HAS_METAMOD = 0, 1, 2
    slot_states = (EMPTY, HAS_BLOCK, HAS_METAMOD) if metamod_cost is not None else (EMPTY,)
    if metamod_cost is not None and block_cost <= 0:
        slot_states = (EMPTY, HAS_METAMOD)

    states: list[tuple[tuple[int, ...], int, int]] = []
    for status in itertools.product((ABSENT, ACCEPTED, BLOCKED), repeat=len(groups)):
        for j in range(free + 1):
            if used(status, j) <= free:
                for slot in slot_states:
                    states.append((status, j, slot))
    index_of = {s: i for i, s in enumerate(states)}
    n = len(states)
    # A SLOT is satisfied when ANY of its groups is accepted, not when all
    # of them are. `wanted` is keyed by group and a slot whose
    # alternatives span several groups ("T2 cold OR fire OR lightning
    # resistance") contributes one entry per group, all carrying the same
    # slot index -- so requiring every group to be ACCEPTED asked for
    # three resistances on an item that only ever needed one, and priced
    # a craft nobody would attempt. Caught on a real request.
    slot_positions: dict[int, list[int]] = {}
    for pos, g in enumerate(groups):
        slot_positions.setdefault(wanted[g][3], []).append(pos)

    def is_goal(status: tuple[int, ...]) -> bool:
        return all(
            any(status[pos] == ACCEPTED for pos in positions)
            for positions in slot_positions.values()
        )

    def draw(
        status: tuple[int, ...], j: int, blocked: bool = False
    ) -> list[tuple[float, tuple[int, ...], int]]:
        """One weighted draw: (probability, new status, new junk count).

        Junk weight shrinks as junk groups get used up, the same average
        -weight approximation `_scoped_reroll` already makes, so the two
        models stay comparable."""
        avail = [(i, g) for i, g in enumerate(groups) if status[i] == ABSENT]
        pool_junk = max(0.0, junk_total - (block_weight if blocked else 0.0))
        pool_count = junk_count - (1 if blocked else 0)
        junk_left = pool_junk * ((pool_count - j) / pool_count) if pool_count > 0 else 0.0
        junk_left = max(0.0, junk_left)
        total = sum(wanted[g][0] for _i, g in avail) + junk_left
        if total <= 0:
            return []
        out = []
        for i, g in avail:
            group_w, accepted_w = wanted[g][0], wanted[g][1]
            hit = tuple(ACCEPTED if k == i else s for k, s in enumerate(status))
            miss = tuple(BLOCKED if k == i else s for k, s in enumerate(status))
            out.append((accepted_w / total, hit, j))
            if group_w > accepted_w:
                out.append(((group_w - accepted_w) / total, miss, j))
        if junk_left > 0:
            out.append((junk_left / total, status, j + 1))
        return out

    # One Eldritch Chaos: a fresh {4,5,6} total-count draw, minus what the
    # other side and the pinned slots already hold, capped by this side.
    chaos: dict[tuple[tuple[int, ...], int], float] = dict(reroll_dist or {})
    for total_mods, p_total in (
        AFFIX_COUNT_DISTRIBUTION.items()
        if chaos_cost is not None and reroll_dist is None
        else ()
    ):
        k = min(max(0, total_mods - other_side_count - pinned), free)
        dist = {(tuple(ABSENT for _ in groups), 0): 1.0}
        for _ in range(k):
            nxt: dict[tuple[tuple[int, ...], int], float] = {}
            for (st, jj), p in dist.items():
                steps = draw(st, jj)
                if not steps:
                    nxt[(st, jj)] = nxt.get((st, jj), 0.0) + p
                    continue
                for q, st2, j2 in steps:
                    nxt[(st2, j2)] = nxt.get((st2, j2), 0.0) + p * q
            dist = nxt
        for key, p in dist.items():
            chaos[key] = chaos.get(key, 0.0) + p_total * p

    # The moves, as transition lists, so the solver can price any policy
    # over them instead of hard-coding one. A state is (status, junk,
    # crafted slot); when the crafted slot is not being modelled it is
    # pinned at EMPTY and the two craft moves never appear.
    EXALT, ANNUL, REROLL = "exalt", "annul", "reroll"
    CRAFT_METAMOD, CRAFT_BLOCK = "craft_metamod", "craft_block"
    modelling_slot = metamod_cost is not None

    def transitions(action: str, status: tuple[int, ...], j: int, slot: int):
        if action == EXALT:
            steps = draw(status, j, blocked=slot == HAS_BLOCK)
            return [(q, st2, j2, slot) for q, st2, j2 in steps]
        if action == REROLL:
            # A reforge stops at nothing on this side, the metamod
            # included -- which is why the slot comes back EMPTY.
            return [(q, st2, j2, EMPTY) for (st2, j2), q in chaos.items()]
        if action == CRAFT_METAMOD:
            return [(1.0, status, j, HAS_METAMOD)]
        if action == CRAFT_BLOCK:
            return [(1.0, status, j, HAS_BLOCK)]
        # ANNUL. `annul_sinks` is the pre-crafted-slot way of saying the
        # metamod can be taken too; with the slot modelled, the metamod
        # IS a state and taking it empties the slot.
        sinks = annul_sinks + (1 if slot == HAS_METAMOD and modelling_slot else 0)
        removable = used(status, j) + sinks
        if not removable or used(status, j) == 0:
            return []
        out = [(j / removable, status, j - 1, slot)] if j else []
        for k, s in enumerate(status):
            if s == ABSENT:
                continue
            cleared = tuple(ABSENT if m == k else v for m, v in enumerate(status))
            out.append((1 / removable, cleared, j, slot))
        if sinks:
            out.append((
                sinks / removable, status, j,
                EMPTY if (modelling_slot and slot == HAS_METAMOD) else slot,
            ))
        return out

    def available(status: tuple[int, ...], j: int, slot: int) -> list[str]:
        moves = []
        if modelling_slot:
            # Slamming with the reserved slot EMPTY would let the Exalted
            # Orb land in the slot the final bench craft needs, so
            # something is always crafted into it first.
            if used(status, j) < free and slot != EMPTY:
                moves.append(EXALT)
            # An Orb of Annulment is only safe behind the metamod; without
            # it the orb is as likely to take a finished modifier off the
            # other side, which is not a craft anyone runs.
            if allow_annul and used(status, j) > 0 and (
                slot == HAS_METAMOD or not annul_needs_metamod
            ):
                moves.append(ANNUL)
            # A reforge needs the metamod too: it is what confines the
            # reroll to this side.
            if chaos and slot == HAS_METAMOD:
                moves.append(REROLL)
            if slot != HAS_METAMOD:
                moves.append(CRAFT_METAMOD)
            if slot != HAS_BLOCK and HAS_BLOCK in slot_states:
                moves.append(CRAFT_BLOCK)
            return moves
        if used(status, j) < free:
            moves.append(EXALT)
        if allow_annul and used(status, j) > 0:
            moves.append(ANNUL)
        if chaos:
            moves.append(REROLL)
        return moves

    def fixed_policy() -> dict[tuple[tuple[int, ...], int, int], str]:
        """A policy that always terminates, used as the starting point for
        policy iteration (and as the answer when `optimize` is off)."""
        policy = {}
        for (status, j, slot) in states:
            if is_goal(status):
                continue
            moves = available(status, j, slot)
            if not moves:
                return {}
            if modelling_slot:
                # Get protected, then behave like the old rule.
                if slot != HAS_METAMOD and annul_needs_metamod and (
                    used(status, j) >= free or not chaos
                ):
                    policy[(status, j, slot)] = CRAFT_METAMOD
                elif EXALT in moves:
                    policy[(status, j, slot)] = EXALT
                elif REROLL in moves and ACCEPTED not in status:
                    policy[(status, j, slot)] = REROLL
                elif ANNUL in moves:
                    policy[(status, j, slot)] = ANNUL
                elif REROLL in moves:
                    policy[(status, j, slot)] = REROLL
                else:
                    policy[(status, j, slot)] = CRAFT_METAMOD
                continue
            if used(status, j) < free:
                policy[(status, j, slot)] = EXALT
            elif not allow_annul:
                if not chaos:
                    return {}
                policy[(status, j, slot)] = REROLL
            elif ACCEPTED not in status and chaos:
                policy[(status, j, slot)] = REROLL
            else:
                policy[(status, j, slot)] = ANNUL
        return policy

    def sink_share(status: tuple[int, ...], j: int, slot: int) -> float:
        """Chance one annul here takes a sink slot rather than a roll."""
        sinks = annul_sinks + (1 if slot == HAS_METAMOD and modelling_slot else 0)
        removable = used(status, j) + sinks
        return (sinks / removable) if removable else 0.0

    def evaluate(
        policy: dict[tuple[tuple[int, ...], int, int], str],
        costs: dict[str, float],
        sink_price: float = 0.0,
    ) -> list[float] | None:
        """Expected cost-to-go from every state under `policy`, as one
        linear solve. `costs` is what each move is charged, so a unit cost
        on one move and zero on the others reads off the expected COUNT of
        that move instead of a price."""
        a = [[0.0] * n for _ in range(n)]
        b = [0.0] * n
        for (status, j, slot) in states:
            i = index_of[(status, j, slot)]
            a[i][i] = 1.0
            if is_goal(status):
                continue
            action = policy[(status, j, slot)]
            steps = transitions(action, status, j, slot)
            if not steps:
                return None
            b[i] = costs[action]
            if action == ANNUL and sink_price:
                b[i] += sink_price * sink_share(status, j, slot)
            for q, st2, j2, slot2 in steps:
                a[i][index_of[(st2, j2, slot2)]] -= q
        # Gauss-Jordan with partial pivoting; n stays small (a few dozen
        # states even with the crafted slot), so this is free.
        for c in range(n):
            piv = max(range(c, n), key=lambda r: abs(a[r][c]))
            if abs(a[piv][c]) < 1e-12:
                return None
            a[c], a[piv] = a[piv], a[c]
            b[c], b[piv] = b[piv], b[c]
            d = a[c][c]
            a[c] = [v / d for v in a[c]]
            b[c] /= d
            for r in range(n):
                if r != c and a[r][c]:
                    f = a[r][c]
                    a[r] = [v - f * w for v, w in zip(a[r], a[c])]
                    b[r] -= f * b[c]
        return b

    real_costs = {
        EXALT: exalt_cost,
        ANNUL: annul_cost,
        REROLL: chaos_cost if chaos_cost is not None else 0.0,
        CRAFT_METAMOD: metamod_cost if metamod_cost is not None else 0.0,
        CRAFT_BLOCK: block_cost,
    }

    policy = fixed_policy()
    # Empty means `fixed_policy` hit a state with no legal move -- full,
    # no annul, no reroll. The craft cannot finish from there, so there is
    # no cost to report.
    if not policy:
        return None
    if optimize:
        # Policy iteration. Starts from the fixed rule, which always
        # reaches the goal, so every evaluation below is finite; each
        # round can only lower the expected cost, and with a few dozen
        # states it settles in a handful of rounds.
        for _ in range(60):
            values = evaluate(policy, real_costs, sink_recost)
            if values is None:
                return None
            changed = False
            for (status, j, slot) in states:
                if is_goal(status):
                    continue
                best_move, best_cost = policy[(status, j, slot)], None
                for action in available(status, j, slot):
                    steps = transitions(action, status, j, slot)
                    if not steps:
                        continue
                    cost = real_costs[action] + sum(
                        q * values[index_of[(st2, j2, slot2)]] for q, st2, j2, slot2 in steps
                    )
                    if action == ANNUL:
                        cost += sink_recost * sink_share(status, j, slot)
                    if best_cost is None or cost < best_cost - 1e-9:
                        best_move, best_cost = action, cost
                if best_move != policy[(status, j, slot)]:
                    policy[(status, j, slot)] = best_move
                    changed = True
            if not changed:
                break

    if policy_out is not None:
        policy_out.clear()
        policy_out.update(policy)

    start_state = (tuple(ABSENT for _ in groups), 0, EMPTY)

    def solve(**unit: float) -> float | None:
        costs = {k: 0.0 for k in real_costs}
        costs.update({k: v for k, v in unit.items() if k != "sink_price"})
        values = evaluate(policy, costs, unit.get("sink_price", 0.0))
        if values is None:
            return None
        return values[index_of[start_state]]

    # Unit costs give the expected COUNT of each currency exactly, so the
    # per-step figures the plan prints come from the same solve as the
    # total instead of being apportioned after the fact.
    exalts = solve(exalt=1.0)
    chaoses = solve(reroll=1.0)
    annuls = solve(annul=1.0)
    # How many times the metamod goes on: as an explicit craft when the
    # slot is modelled, or (in the older shape) as the annuls that took it.
    metamods = solve(craft_metamod=1.0) if metamod_cost is not None else 0.0
    blocks = solve(craft_block=1.0) if metamod_cost is not None else 0.0
    sinks = solve(sink_price=1.0) if (annul_sinks or metamod_cost is not None) else 0.0
    if None in (exalts, chaoses, annuls, metamods, blocks, sinks):
        return None
    return {
        "sink": sinks,
        "exalt": exalts,
        "chaos": chaoses,
        "annul": annuls,
        "metamod": metamods,
        "block": blocks,
        "cost": (
            exalts * exalt_cost
            + chaoses * (chaos_cost or 0.0)
            + annuls * annul_cost
            + metamods * (metamod_cost or 0.0)
            + blocks * block_cost
            + (sinks * sink_recost if metamod_cost is None else 0.0)
        ),
    }


def guaranteed_reroll_distribution(
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    free: int,
    own_count_distribution: dict[int, float],
    guaranteed: dict[str, tuple[float, float]],
    guaranteed_junk: float,
) -> dict[tuple[tuple[int, ...], int], float]:
    """The state a HARVEST REFORGE leaves this side in, as a distribution
    over (status, junk count) in `exact_chase_cost`'s own state space.

    A reforge differs from an Eldritch Chaos Orb in two ways that matter,
    and this is where both live:

    * it GUARANTEES one modifier carrying the chosen category's tag, so
      the first modifier this side receives is drawn from the
      category-tagged part of the pool (`guaranteed`: group -> (weight in
      that group carrying the tag, weight of that which is also accepted);
      `guaranteed_junk` is the tagged weight in no wanted group). With the
      other side full there is nowhere else for it to land, so it always
      lands here.
    * this side's modifier count comes from `own_count_distribution`,
      which the caller derives from the whole item's 4/5/6 draw minus what
      the other side holds -- the reason a reforge so rarely delivers two
      specific modifiers at once.

    The remaining modifiers are ordinary weighted draws, same as an
    exalt's.
    """
    groups = list(wanted)
    ABSENT, ACCEPTED, BLOCKED = 0, 1, 2
    empty = tuple(ABSENT for _ in groups)

    def used(status: tuple[int, ...], j: int) -> int:
        return sum(1 for s in status if s != ABSENT) + j

    def ordinary(status: tuple[int, ...], j: int):
        avail = [(i, g) for i, g in enumerate(groups) if status[i] == ABSENT]
        junk_left = junk_total * ((junk_count - j) / junk_count) if junk_count else 0.0
        junk_left = max(0.0, junk_left)
        total = sum(wanted[g][0] for _i, g in avail) + junk_left
        if total <= 0:
            return []
        out = []
        for i, g in avail:
            group_w, accepted_w = wanted[g][0], wanted[g][1]
            out.append((
                accepted_w / total,
                tuple(ACCEPTED if k == i else s for k, s in enumerate(status)),
                j,
            ))
            if group_w > accepted_w:
                out.append((
                    (group_w - accepted_w) / total,
                    tuple(BLOCKED if k == i else s for k, s in enumerate(status)),
                    j,
                ))
        if junk_left > 0:
            out.append((junk_left / total, status, j + 1))
        return out

    def guaranteed_draw():
        total = sum(w for w, _a in guaranteed.values()) + guaranteed_junk
        if total <= 0:
            return []
        out = []
        for i, g in enumerate(groups):
            if g not in guaranteed:
                continue
            group_w, accepted_w = guaranteed[g]
            out.append((
                accepted_w / total,
                tuple(ACCEPTED if k == i else s for k, s in enumerate(empty)),
                0,
            ))
            if group_w > accepted_w:
                out.append((
                    (group_w - accepted_w) / total,
                    tuple(BLOCKED if k == i else s for k, s in enumerate(empty)),
                    0,
                ))
        if guaranteed_junk > 0:
            out.append((guaranteed_junk / total, empty, 1))
        return out

    dist: dict[tuple[tuple[int, ...], int], float] = {}
    for k, p_k in own_count_distribution.items():
        if p_k <= 0:
            continue
        if k <= 0:
            dist[(empty, 0)] = dist.get((empty, 0), 0.0) + p_k
            continue
        cur: dict[tuple[tuple[int, ...], int], float] = {}
        for q, st, j in guaranteed_draw():
            cur[(st, j)] = cur.get((st, j), 0.0) + q
        if not cur:
            dist[(empty, 0)] = dist.get((empty, 0), 0.0) + p_k
            continue
        for _ in range(k - 1):
            nxt: dict[tuple[tuple[int, ...], int], float] = {}
            for (st, jj), q in cur.items():
                if used(st, jj) >= free:
                    nxt[(st, jj)] = nxt.get((st, jj), 0.0) + q
                    continue
                steps = ordinary(st, jj)
                if not steps:
                    nxt[(st, jj)] = nxt.get((st, jj), 0.0) + q
                    continue
                for q2, st2, j2 in steps:
                    nxt[(st2, j2)] = nxt.get((st2, j2), 0.0) + q * q2
            cur = nxt
        for key, q in cur.items():
            dist[key] = dist.get(key, 0.0) + p_k * q
    return dist
