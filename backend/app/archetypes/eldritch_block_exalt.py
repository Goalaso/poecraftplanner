"""ALGORITHM_PLAN.md §5 — eldritch_block_exalt (finishing): the technique
for a side with 1-2 required mods, given the OTHER side is already locked
at its full cap (3 mods) — e.g. paired with essence_spam, which fills
the other side to 3 whenever it succeeds. Reverse-engineered from the
user's own step-by-step walkthrough for the Hydrascale Boots prefix side,
not guessed:

1. Eldritch Chaos Orb rerolls ONLY this side (the dominant-influence
   polarity) — it "acts like a regular chaos orb except the other side
   stays as it is." Reuses craft_sim's total-item {4,5,6} draw, with the
   other side pinned at its already-full count (assumed 3 — see below),
   so remaining budget goes entirely to this side, capped at 3 slots.
   Repeat until at least one of the required targets lands.
2. Eldritch Orb of Annulment (scoped the same way) clears any other junk
   mods that landed alongside — removes one present mod uniformly at
   random each time. If it removes a *wanted* mod instead of junk, the
   whole attempt restarts from step 1 (lost progress).
3. If both required targets happened to land in the same reroll, done. If
   only one did (the common case, since acceptance is OR across up to 2
   targets and only one slot is asked to be flexible), bench-craft the
   highest-*weight* mod GROUP that doesn't share a group with either the
   already-landed mod or the still-needed target (weight, not currency
   cost, is what's optimized — the point is removing the biggest
   competing chunk of the pool before the slam, not saving a scrap of
   currency on the block itself).
4. Exalted Orb slam the last slot, targeting only the still-needed mod.
   On a miss: bench-remove the crafted block mod (free), then Eldritch
   Annul — with only the wanted mod and the bad exalt result present,
   this is a genuine 50/50. Losing the wanted mod restarts the whole
   attempt from step 1; losing the bad mod re-blocks and re-slams.

Simplifying assumptions, called out because they're not strictly always
true: (a) the other side is treated as exactly 3 filled slots — matches
essence_spam's normal/expected outcome and the user's own framing
("suffixes are now done") but isn't literally guaranteed every time; (b)
eldritch dominance (which Horror's currency targets which polarity) is
assumed already correctly set up for `side.generation_type` — the
Ember/Ichor dominance-flip investment itself isn't priced yet.

No closed form for this — it's a genuinely stateful retry process (chaos
loop -> annul-cleanup loop with restart -> block -> exalt -> annul-retry
loop), so the whole procedure is Monte Carlo simulated end-to-end many
times and the costs averaged, rather than composed from independent
per-step probabilities like the other archetypes.

That said, each individual simulated draw doesn't need to track every
one of the 20-30 real pool entries — only the 1-2 groups that can
actually satisfy a target need exact tracking (each with its own
hit-vs-miss-within-the-group split). Everything else is aggregated into
one "junk" bucket per the same averaging approach validated for
craft_sim.py's exact calculator: it doesn't matter WHICH specific
irrelevant group a chaos reroll or exalt slam happened to land, only
that it wasn't the target — so junk is tracked as a single shrinking
total+count instead of a real entry list rebuilt on every draw. This
cut the dominant simulation cost (rebuilding a filtered pool list on
every one of ~100k+ per-trial draws) without changing the *shape* of
the calculation — it's still full Monte Carlo over the retry structure,
just with a faster inner draw.
"""
from __future__ import annotations

import functools
import itertools
import random

from app.archetypes.base import (
    ArchetypeResult,
    PlanStep,
    SideTarget,
    accepted_mod_ids_for_slot,
    slot_display_text,
    not_applicable,
    try_fracture,
)
from app.archetypes.base import (
    build_bench_by_group as _build_bench_by_group,
    find_highest_weight_block as _find_highest_weight_block,
)
from app.archetypes.chase import (
    build_wanted_and_junk as _build_wanted_and_junk,
    exact_chase_cost as _exact_chase_cost,
)
from app.craft_sim import AFFIX_COUNT_DISTRIBUTION, MAX_PER_SIDE, _sample_total
from app.currency import (
    ELDRITCH_ANNULMENT_ORB_ID,
    ELDRITCH_CHAOS_ORB_ID,
    ELDRITCH_EXALTED_ORB_ID,
    EXALTED_ORB_ID,
    cost_to_chaos,
)
from app.pool import PoolEntry
from app.repoe_data import RepoeIndex

NAME = "eldritch_block_exalt"

# The only item classes that can take an eldritch implicit (via Eldritch
# Ember/Ichor), and therefore the only ones ANY eldritch currency works on.
# Hard-coded because RePoE's snapshot carries no eldritch-implicit data at
# all — there is no domain to derive this from (checked: all 40 mod domains
# present, none of them eldritch).
#
# This constraint used to exist only as PROSE inside this module's own step
# text ("eldritch currency only works on armour") while the code happily
# offered the technique for anything, so a Rune Dagger got an eldritch
# finish ranked #1 at 15,736c — a plan that cannot be executed at all.
#
# This is only the CLASS half of the rule. The other half -- that an item
# carrying a non-eldritch influence (Shaper/Elder/Crusader/Redeemer/Hunter/
# Warlord) can't be eldritch crafted even when it IS one of these classes --
# is now implemented too, via `run`'s `influenced` parameter, which the
# planner sets when a target implies the item must be influenced.
ELDRITCH_CRAFTABLE_CLASSES = frozenset({"Body Armour", "Helmet", "Gloves", "Boots"})

OTHER_SIDE_LOCKED_COUNT = 3
"""Default for `run`'s `other_side_filled` only -- the assumption that the
OTHER side is already full, which is the usual shape when this technique
finishes an item.

It is NOT a constant to compute with. How many mods sit on the other side
decides how many NEW ones a polarity-scoped reroll can draw here
(`_scoped_reroll`: total - other_side_count - own_forced), so hardcoding 3
where the real count is 2 removed a whole draw from every reroll: with a
fracture also holding a slot, two thirds of rerolls came back with NOTHING
on this side, and a chase that takes tens of orbs was priced at 746. Pass
the caller's real figure down instead."""
DEFAULT_TRIALS = 2000
DEFAULT_SEED = 42
MAX_INNER_LOOPS = 20_000  # per-trial safety cap, in case of a near-zero-probability setup


def _scoped_reroll(
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    own_forced: int,
    rng: random.Random,
) -> list[PoolEntry]:
    """One Eldritch Chaos Orb attempt scoped to this side only. Draws from
    {each still-available wanted group, one aggregated junk bucket} —
    small and O(1)-ish per draw — instead of the full real pool. A landed
    entry is a lightweight stand-in (real mod_id/group on a hit, a unique
    synthetic id/group otherwise) — see module docstring.

    `own_forced`: a mod already fractured on THIS side before the chaos
    loop starts (see run()'s allow_fracture) — occupies one real slot on
    this side too, same accounting as everywhere else in this codebase.
    """
    total = _sample_total(rng)
    remaining = max(0, total - other_side_count - own_forced)
    own_count = own_forced
    remaining_wanted = dict(wanted)
    cur_junk_total = junk_total
    cur_junk_count = junk_count
    landed: list[PoolEntry] = []
    synthetic_seq = 0

    for _ in range(remaining):
        if own_count >= MAX_PER_SIDE:
            break
        total_weight = sum(tw for tw, _aw, _rid, _idx in remaining_wanted.values()) + cur_junk_total
        if total_weight <= 0:
            break
        r = rng.uniform(0, total_weight)
        cumulative = 0.0
        picked_group = None
        for g, (tw, _aw, _rid, _idx) in remaining_wanted.items():
            cumulative += tw
            if r <= cumulative:
                picked_group = g
                break
        own_count += 1
        synthetic_seq += 1
        if picked_group is not None:
            total_w, accepted_w, rep_mod_id, _idx = remaining_wanted.pop(picked_group)
            if rng.uniform(0, total_w) <= accepted_w:
                landed.append(
                    PoolEntry(mod_id=rep_mod_id, name="", text="", type="", groups=[picked_group], weight=0)
                )
            else:
                landed.append(
                    PoolEntry(
                        mod_id=f"__miss_{synthetic_seq}__", name="", text="", type="",
                        groups=[f"__miss_group_{synthetic_seq}__"], weight=0,
                    )
                )
        else:
            landed.append(
                PoolEntry(
                    mod_id=f"__junk_{synthetic_seq}__", name="", text="", type="",
                    groups=[f"__junk_group_{synthetic_seq}__"], weight=0,
                )
            )
            avg = cur_junk_total / cur_junk_count if cur_junk_count > 0 else 0.0
            cur_junk_total = max(0.0, cur_junk_total - avg)
            cur_junk_count = max(0, cur_junk_count - 1)

    return landed


def _chaos_until_clean_or_win(
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    own_forced: int,
    crafted_forced: int,
    rep_mod_id: str,
    rng: random.Random,
) -> tuple[bool, float]:
    """Repeatedly Eldritch-Chaos-reroll from
    whatever state until EITHER the single wanted mod appears, or the
    side comes back fully clean (nothing landed besides `own_forced`).
    Returns (won, chaos_applications_used). Shared "reset" phase for the
    exalt-fill (B) and block+exalt (C) variants below — both can only
    proceed from a clean state (see their own docstrings for why), so
    both funnel any miss back through this same loop rather than each
    reimplementing it. Confirmed by the user this is how they actually
    craft this scenario themselves: chaos until clean or lucky, THEN
    block/exalt, chaos again on a miss — not bench-remove-block +
    Eldritch Annulment (this plan's earlier iteration), which is both
    less convenient in practice and unnecessary given the slot math
    (with only 2 non-fracture slots, block+exalt can only ever run from
    a clean state to begin with).

    `crafted_forced` (a required bench-craft-only mod also needing a
    slot here, same accounting as run()'s own docstring): passed to
    `_scoped_reroll` folded into its own `own_forced` parameter, since
    that's exactly what that count controls (how many slots are already
    spoken for before random draws start) — reserves the room without
    needing a real placeholder entry, same trick `_simulate_exalt_fill`
    uses for its own deliberate fill count.
    """
    # Closed form rather than looped -- see `_chaos_race_sampler`. This
    # was the other of the two geometric reroll loops that dominated the
    # simulation's runtime.
    wanted_key = tuple(
        (g, tw, aw, rid, ix) for g, (tw, aw, rid, ix) in sorted(wanted.items())
    )
    race = _chaos_race_sampler(
        wanted_key, junk_total, junk_count, other_side_count,
        own_forced + crafted_forced, rep_mod_id,
    )
    if race is None:
        # Neither outcome is reachable: the loop would spin forever.
        return False, float(MAX_INNER_LOOPS + 1)
    p_win, p_clean = race
    p_stop = p_win + p_clean
    won = rng.random() < p_win / p_stop
    return won, 1.0 / p_stop


def _simulate_exalt_fill(
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    own_forced: int,
    crafted_forced: int,
    chaos_cost: float,
    exalt_cost: float,
    rng: random.Random,
) -> dict[str, float] | None:
    """Variant (B): a plain/Eldritch Exalted Orb (whichever's cheaper —
    `exalt_cost` is already resolved by the caller) deterministically
    adds one mod to one open slot, no `{4,5,6}` total-count draw at all
    (unlike chaos-style currencies) — so it's never a wasted application
    the way Eldritch Chaos can be when the other side is already capped
    (see module docstring). Exalts every open slot from a clean state;
    if none of them is the wanted mod, `_chaos_until_clean_or_win`
    resets (or occasionally wins outright) before trying again.

    `crafted_forced`: a required bench-craft-only mod also needs a slot
    on this side (see run()'s own docstring for the same accounting
    elsewhere) — reserved upfront by shrinking how many slots get
    exalted, rather than over-filling and cleaning up after (unlike
    `_simulate_one`'s chaos loop, which can't control its own draw count
    the same way an exalt-fill deliberately can).
    """
    counts = {"cost": 0.0, "chaos": 0.0, "exalt": 0.0, "block_cost": 0.0, "chaos_cost": 0.0, "annul_cost": 0.0, "exalt_cost": 0.0}
    guard = 0
    rep_mod_id = next(iter(wanted.values()))[2]
    free_slots = MAX_PER_SIDE - own_forced - crafted_forced
    if free_slots <= 0:
        return None

    while True:
        guard += 1
        if guard > MAX_INNER_LOOPS:
            return None

        cur_wanted = dict(wanted)
        cur_junk_total, cur_junk_count = junk_total, junk_count
        hit = False
        for _ in range(free_slots):
            total_weight = sum(tw for tw, _aw, _rid, _idx in cur_wanted.values()) + cur_junk_total
            if total_weight <= 0:
                break
            r = rng.uniform(0, total_weight)
            cumulative = 0.0
            picked_group = None
            for g, (tw, _aw, _rid, _idx) in cur_wanted.items():
                cumulative += tw
                if r <= cumulative:
                    picked_group = g
                    break
            counts["exalt"] += 1
            counts["cost"] += exalt_cost
            counts["exalt_cost"] += exalt_cost
            if picked_group is not None:
                tw, aw, _rid, _idx = cur_wanted.pop(picked_group)
                if rng.uniform(0, tw) <= aw:
                    hit = True
                    break
            else:
                avg = cur_junk_total / cur_junk_count if cur_junk_count > 0 else 0.0
                cur_junk_total = max(0.0, cur_junk_total - avg)
                cur_junk_count = max(0, cur_junk_count - 1)
        if hit:
            return counts

        won, chaos_used = _chaos_until_clean_or_win(
            wanted, junk_total, junk_count, other_side_count, own_forced,
            crafted_forced, rep_mod_id, rng
        )
        counts["chaos"] += chaos_used
        counts["cost"] += chaos_used * chaos_cost
        counts["chaos_cost"] += chaos_used * chaos_cost
        guard += chaos_used
        if guard > MAX_INNER_LOOPS:
            return None
        if won:
            return counts
        # else: clean again, loop back to exalt-fill


def _simulate_block_chaos_exalt(
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    group_weight: dict[str, float],
    own_pool_total_weight: float,
    bench_by_group: dict[str, tuple[float, dict]],
    own_pool: list[PoolEntry],
    other_side_count: int,
    own_forced: int,
    crafted_forced: int,
    chaos_cost: float,
    exalt_cost: float,
    rng: random.Random,
) -> dict[str, float] | None:
    """Variant (C): bench-craft-block the single biggest competing group
    into one of the two non-fracture slots, Exalt-slam the other. Only
    ever runs from a clean state — with `MAX_PER_SIDE - own_forced == 2`
    free slots (own_forced=1 from a fracture is the only case this and
    (B) are tried for — see run()), block+exalt needs BOTH of them at
    once, so a miss (both slots now full: the block mod + a bad exalt
    result) has nowhere to retry from until `_chaos_until_clean_or_win`
    clears it. Unlike the existing 2-target block+exalt loop
    (`_simulate_one`), a miss here is NEVER a 50/50 restart risk: the
    only two mods extra-Chaos-reroll-clean-up hits before this side's
    own_forced count fails-safe is a scoped reroll (which never touches
    the fracture at all, by construction of `_scoped_reroll`'s own
    `own_forced` accounting) — the fracture simply cannot be lost, so
    there is no restart branch to model here at all.

    `crafted_forced`: a required bench-craft-only mod also needs a slot
    here. Block+exalt needs BOTH non-fracture slots simultaneously, so
    unlike `_simulate_exalt_fill` (which can just shrink how much it
    fills), there's no room for this play at all once `crafted_forced`
    eats into the same 2 slots — return None (not applicable) rather
    than pretend it fits.
    """
    if MAX_PER_SIDE - own_forced - crafted_forced < 2:
        return None
    counts = {"cost": 0.0, "chaos": 0.0, "exalt": 0.0, "block": 0.0, "block_cost": 0.0, "chaos_cost": 0.0, "annul_cost": 0.0, "exalt_cost": 0.0}
    guard = 0
    wanted_group = next(iter(wanted))
    _wanted_total_w, wanted_accepted_w, rep_mod_id, _idx = wanted[wanted_group]

    while True:
        guard += 1
        if guard > MAX_INNER_LOOPS:
            return None

        block = _find_highest_weight_block(bench_by_group, group_weight, {wanted_group})
        if block is None:
            return None
        block_cost, _block_mod, block_groups, _native = block
        counts["block"] += 1
        counts["cost"] += block_cost
        counts["block_cost"] += block_cost

        excluded_weight = sum(group_weight.get(g, 0.0) for g in ({wanted_group} | block_groups))
        exalt_total = own_pool_total_weight - excluded_weight
        counts["exalt"] += 1
        counts["cost"] += exalt_cost
        counts["exalt_cost"] += exalt_cost
        if exalt_total <= 0:
            return None
        if rng.uniform(0, exalt_total) <= wanted_accepted_w:
            return counts

        won, chaos_used = _chaos_until_clean_or_win(
            wanted, junk_total, junk_count, other_side_count, own_forced,
            crafted_forced, rep_mod_id, rng
        )
        counts["chaos"] += chaos_used
        counts["cost"] += chaos_used * chaos_cost
        counts["chaos_cost"] += chaos_used * chaos_cost
        guard += chaos_used
        if guard > MAX_INNER_LOOPS:
            return None
        if won:
            return counts
        # else: clean again, loop back to block+exalt


def _simulate_one(
    own_pool: list[PoolEntry],
    accepted_sets: list[set[str]],
    bench_by_group: dict[str, tuple[float, dict]],
    wanted: dict[str, tuple[float, float, str, int]],
    junk_total: float,
    junk_count: int,
    group_weight: dict[str, float],
    own_pool_total_weight: float,
    idx_to_group_info: dict[int, tuple[str, float, float]],
    chaos_cost: float,
    annul_cost: float,
    exalt_cost: float,
    crafted_forced: int,
    other_side_count: int,
    own_forced: int,
    rng: random.Random,
) -> dict[str, float] | None:
    union_accepted: set[str] = set().union(*accepted_sets)
    # Hashable form of `wanted` for the cached reroll sampler.
    wanted_key = tuple(
        (g, tw, aw, rid, ix) for g, (tw, aw, rid, ix) in sorted(wanted.items())
    )
    synthetic = 0
    counts = {"cost": 0.0, "chaos": 0, "annul": 0, "exalt": 0, "block": 0, "block_cost": 0.0, "chaos_cost": 0.0, "annul_cost": 0.0, "exalt_cost": 0.0}
    guard = 0

    while True:
        guard += 1
        if guard > MAX_INNER_LOOPS:
            return None

        # Step 1: eldritch chaos until at least one required target lands.
        # Settled in closed form rather than looped -- see
        # `_reroll_hit_sampler`. The rerolls are iid, so their count is
        # geometric with mean 1/p_hit and is independent of the state the
        # loop exits in; charging the mean while sampling that state is
        # exact for the expected cost.
        sampler = _reroll_hit_sampler(
            wanted_key, junk_total, junk_count, other_side_count, own_forced
        )
        if sampler is None:
            return None  # no reroll can ever land a wanted mod
        p_hit, cumulative = sampler
        expected_rerolls = 1.0 / p_hit
        counts["cost"] += expected_rerolls * chaos_cost
        counts["chaos"] += expected_rerolls
        counts["chaos_cost"] += expected_rerolls * chaos_cost

        roll = rng.random()
        mask, others = cumulative[-1][1], cumulative[-1][2]
        for threshold, m, o in cumulative:
            if roll <= threshold:
                mask, others = m, o
                break
        current = [
            PoolEntry(
                mod_id=rep_id, name="", text="", type="", groups=[group], weight=0
            )
            for i, (group, _tw, _aw, rep_id, _ix) in enumerate(wanted_key)
            if mask >> i & 1
        ]
        for n in range(others):
            synthetic += 1
            current.append(PoolEntry(
                mod_id=f"__other_{synthetic}__", name="", text="", type="",
                groups=[f"__other_group_{synthetic}__"], weight=0,
            ))

        satisfied = [t for t in accepted_sets if any(e.mod_id in t for e in current)]

        if len(satisfied) == len(accepted_sets):
            # Already have everything required — extra junk that happened
            # to land alongside it is harmless and not worth touching
            # UNLESS there's a required bench-craft-only mod that also
            # needs an open slot on this side; only remove the minimum
            # necessary to fit that, rather than stripping every non-
            # wanted mod down to nothing (there's no reason to care what,
            # if anything, the leftover slot ends up with).
            restart = False
            available = MAX_PER_SIDE - crafted_forced - own_forced
            while len(current) > available:
                removed = current.pop(rng.randrange(len(current)))
                counts["cost"] += annul_cost
                counts["annul"] += 1
                counts["annul_cost"] += annul_cost
                if removed.mod_id in union_accepted:
                    restart = True
                    break
            if restart:
                continue
            return counts

        # Step 2: not everything landed yet — clean any junk down to just
        # the satisfied wanted mod(s), to make room for the temporary
        # block+exalt slots below (up to MAX_PER_SIDE simultaneously
        # during the attempt itself; the block mod is removed again
        # before a crafted mod is ever added, so crafted_forced doesn't
        # factor in here). Losing a wanted mod restarts.
        restart = False
        while True:
            junk = [e for e in current if e.mod_id not in union_accepted]
            if not junk:
                break
            removed = current.pop(rng.randrange(len(current)))
            counts["cost"] += annul_cost
            counts["annul"] += 1
            counts["annul_cost"] += annul_cost
            if removed.mod_id in union_accepted:
                restart = True
                break
        if restart:
            continue

        # Exactly one target satisfied, one remaining (only reachable when
        # len(accepted_sets) == 2).
        remaining_idx = next(i for i, t in enumerate(accepted_sets) if t not in satisfied)
        remaining_target = accepted_sets[remaining_idx]
        wanted_entry = current[0]
        wanted_groups = set(wanted_entry.groups)
        remaining_group, _remaining_total_w, remaining_accepted_w = idx_to_group_info[remaining_idx]
        remaining_target_groups = {remaining_group}

        # Blocking borrows a THIRD slot on this side (the mod that
        # landed, the temporary bench craft, and the one being slammed
        # into), so it is only available when nothing here is permanently
        # pinned. With a fractured mod present the same craft is still
        # possible, just without the pool-shrinking trick: slam the last
        # slot as-is and annul on a miss. That is the version a player
        # actually performs on a fractured base, and modelling it is what
        # keeps this technique available there instead of being refused.
        can_block = own_forced == 0
        restart = False
        while True:
            block_groups: set[str] = set()
            if can_block:
                block = _find_highest_weight_block(
                    bench_by_group,
                    group_weight,
                    wanted_groups | remaining_target_groups,
                )
                if block is None:
                    return None
                block_cost, _block_mod, block_groups, _native = block
                counts["cost"] += block_cost
                counts["block"] += 1
                counts["block_cost"] += block_cost

            # Same aggregation trick as the chaos step: we only need the
            # TOTAL weight excluded (wanted's group + the block group) and
            # the remaining target's own accepted weight (both precomputed
            # via group_weight/idx_to_group_info) to sample a hit/miss —
            # no need to rebuild the pool list on every attempt.
            excluded_weight = sum(group_weight.get(g, 0.0) for g in (wanted_groups | block_groups))
            exalt_total = own_pool_total_weight - excluded_weight
            counts["cost"] += exalt_cost
            counts["exalt"] += 1
            counts["exalt_cost"] += exalt_cost
            if exalt_total <= 0:
                return None
            if rng.uniform(0, exalt_total) <= remaining_accepted_w:
                return counts

            # Miss: bench-remove the block mod if there was one (free),
            # then eldritch annul (50/50).
            counts["cost"] += annul_cost
            counts["annul"] += 1
            counts["annul_cost"] += annul_cost
            if rng.random() < 0.5:
                restart = True  # lost the wanted mod -> full restart
                break
            # else: lost the bad exalt result, wanted mod still there -> re-block + re-slam
            guard += 1
            if guard > MAX_INNER_LOOPS:
                return None

        if restart:
            continue


def run(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    side: SideTarget,
    own_pool: list[PoolEntry],
    rates: dict[str, float],
    currency_names: dict[str, str],
    crafted_forced: int = 0,
    allow_fracture: bool = False,
    other_side_filled: int = OTHER_SIDE_LOCKED_COUNT,
    own_pinned: int = 0,
    influenced: bool = False,
    trials: int = DEFAULT_TRIALS,
    seed: int = DEFAULT_SEED,
) -> ArchetypeResult:
    """`own_pinned`: slots on THIS side already occupied by something the
    caller fixed in place before this technique starts — in practice a mod
    the caller fractured here (planner._other_side_fracture). It is NOT the
    same thing as `crafted_forced` and must not be folded into it: a bench
    craft is added at the END, so its slot may be borrowed during the
    attempt, while a fractured mod is on the item throughout and cannot be
    moved. Conflating the two let a 2-mod chase on a side with a fractured
    mod claim "two open slots" and plan a block+exalt endgame that needs
    three, understating the cost of a craft that cannot be performed at
    all. Caught from a real plan on a user's own item.

    `crafted_forced`: required bench-craft-only mods also needed on this
    side (see planner.py) — reserves that many slots for the caller to add
    afterward as a separate deterministic step. Doesn't change this
    method's own math: the wanted mod(s) + a temporary block mod already
    fit within the 3-cap during the attempt, and the block mod is free to
    remove afterward regardless (bench-craft removal has no cost) — it
    just means that free removal is now load-bearing (frees the slot the
    crafted mod needs) rather than merely cosmetic. Only the total-fit
    check changes: reserved slots must still leave room for every wanted
    mod once the temporary block mod is gone.

    `allow_fracture`: the ONE fracture an item can ever have isn't always
    best spent on the foundation side — sometimes the genuinely
    lowest-weight required mod is over here instead, and locking it in
    makes THIS side's chase cheaper at the cost of the foundation side
    not getting that help. When True (and there are exactly 2 required
    mods here), also tries fracturing the lower-weight of the two via the
    same shared `try_fracture` helper `chaos_spam`/`essence_spam` use,
    reducing this to a 1-mod chase, and keeps whichever variant (fracture
    or no-fracture) is actually cheaper — planner.py only ever passes
    True here when the foundation side didn't already use the fracture."""
    if item_class not in ELDRITCH_CRAFTABLE_CLASSES:
        return not_applicable(
            NAME,
            f"eldritch currency only works on {', '.join(sorted(ELDRITCH_CRAFTABLE_CLASSES))} "
            f"but this is a {item_class}.",
        )
    # The other half of the in-game rule, previously left unimplemented
    # because there was no influenced-base path to gate. Eldritch currency
    # cannot touch an item carrying a Shaper/Elder/Crusader/Redeemer/
    # Hunter/Warlord influence at all -- not expensively, not at all -- and
    # an item with eldritch implicits can never be given one, so the two
    # are disjoint rather than competing.
    if influenced:
        return not_applicable(
            NAME,
            "eldritch currency cannot be used on an influenced item, and this plan needs "
            "the item influenced to reach one of the required modifiers.",
        )
    if not side.mods or len(side.mods) > 2:
        return not_applicable(
            NAME, "this technique only models 1-2 required random mods on this side"
        )

    all_accepted_sets = [accepted_mod_ids_for_slot(t) for t in side.mods]
    own_mod_ids = {e.mod_id for e in own_pool}
    if any(not (s & own_mod_ids) for s in all_accepted_sets):
        return not_applicable(
            NAME, "a required mod isn't reachable via random rolling on this side"
        )

    chaos_cost, chaos_unpriced = cost_to_chaos({ELDRITCH_CHAOS_ORB_ID: 1}, rates, currency_names)
    annul_cost, annul_unpriced = cost_to_chaos(
        {ELDRITCH_ANNULMENT_ORB_ID: 1}, rates, currency_names
    )
    exalt_cost, exalt_unpriced = cost_to_chaos(
        {ELDRITCH_EXALTED_ORB_ID: 1}, rates, currency_names
    )
    # Placeholder: recomputed below once `fill_exalt_*` picks which exalt
    # currency is actually used, so an unpriced warning names the orb the
    # plan really spends rather than the one it decided against.
    unpriced = chaos_unpriced + annul_unpriced + exalt_unpriced

    # Once the other side is capped, a PLAIN Exalted Orb is just as
    # guaranteed-same-side as the Eldritch one (there's nowhere else for
    # it to go) -- no reason to pay the Eldritch tax for either the
    # exalt-fill (B) or block+exalt (C) variants below, so price both
    # and let the cheaper one win rather than hardcoding "plain"
    # (confirmed with the user: plain is usually cheaper but not
    # always). `cost_to_chaos` returns 0.0 for an unpriced currency
    # (it just skips it, contributing nothing to the total) -- so a
    # naive `<=` comparison would treat "we don't know Exalted Orb's
    # price" as "Exalted Orb is free" and always "win". Only prefer
    # plain when it's actually priced.
    #
    # GUARDED on the other side actually being full. If it still has an
    # open slot — say only 2 suffixes while this technique is exalting a
    # prefix — a plain Exalted Orb can land THERE instead, which is not
    # the craft being described. The Eldritch one is scoped to this
    # polarity and stays correct either way, so it's what gets used
    # whenever fullness isn't guaranteed. `other_side_filled` is what the
    # caller can actually PROVE (the foundation side's required slots),
    # not what it hopes for.
    plain_exalt_cost, plain_exalt_unpriced = cost_to_chaos({EXALTED_ORB_ID: 1}, rates, currency_names)
    other_side_is_full = other_side_filled >= MAX_PER_SIDE
    if (
        other_side_is_full
        and not plain_exalt_unpriced
        and (exalt_unpriced or plain_exalt_cost <= exalt_cost)
    ):
        fill_exalt_cost, fill_exalt_unpriced, fill_exalt_name = plain_exalt_cost, plain_exalt_unpriced, "Exalted Orb"
    else:
        fill_exalt_cost, fill_exalt_name = exalt_cost, "Eldritch Exalted Orb"
        fill_exalt_unpriced = exalt_unpriced

    bench_by_group = _build_bench_by_group(
        index, item_class, side.generation_type, rates, currency_names
    )

    def try_variant(
        mods: list, pool: list[PoolEntry], own_forced: int, fracture_step: PlanStep | None
    ) -> dict | None:
        if len(mods) + crafted_forced + own_forced > MAX_PER_SIDE:
            return None
        accepted_sets = [accepted_mod_ids_for_slot(t) for t in mods]
        wanted, junk_total, junk_count, group_weight = _build_wanted_and_junk(pool, accepted_sets)
        own_pool_total_weight = sum(group_weight.values())
        idx_to_group_info = {
            idx: (group, total_w, accepted_w)
            for group, (total_w, accepted_w, _rep_id, idx) in wanted.items()
        }
        rng = random.Random(seed)
        results: list[dict[str, float]] = []
        for _ in range(trials):
            result = _simulate_one(
                pool, accepted_sets, bench_by_group, wanted, junk_total, junk_count,
                group_weight, own_pool_total_weight, idx_to_group_info,
                chaos_cost, annul_cost, fill_exalt_cost, crafted_forced,
                other_side_filled, own_forced, rng,
            )
            if result is None:
                return None
            results.append(result)
        n = len(results)
        return {
            "mods": mods,
            "pool": pool,
            "accepted_sets": accepted_sets,
            "fracture_step": fracture_step,
            "own_forced": own_forced,
            "strategy": "chaos_only",
            "avg_cost": sum(r["cost"] for r in results) / n,
            "avg_chaos": sum(r["chaos"] for r in results) / n,
            "avg_annul": sum(r["annul"] for r in results) / n,
            "avg_exalt": sum(r["exalt"] for r in results) / n,
            "avg_block": sum(r["block"] for r in results) / n,
            "avg_block_cost": sum(r.get("block_cost", 0.0) for r in results) / n,
            "avg_chaos_cost": sum(r.get("chaos_cost", 0.0) for r in results) / n,
            "avg_annul_cost": sum(r.get("annul_cost", 0.0) for r in results) / n,
            "avg_exalt_cost": sum(r.get("exalt_cost", 0.0) for r in results) / n,
        }

    # Variants (B) and (C): only relevant once a SINGLE wanted mod
    # remains with at least one slot already forced (e.g. a fracture) --
    # that's specifically when `_scoped_reroll`'s own {4,5,6} draw can
    # come up with zero room for a new same-side mod at all (see module
    # docstring), making the plain chaos-loop above (variant A) wasteful.
    # With own_forced=0 there's always room for at least one new draw,
    # so chaos-loop alone already behaves reasonably and these extra
    # (non-free) simulations aren't worth running -- confirmed
    # worthwhile to skip via the user's own performance concern.
    def try_exalt_fill_variant(
        mods: list, pool: list[PoolEntry], own_forced: int, fracture_step: PlanStep | None
    ) -> dict | None:
        accepted_sets = [accepted_mod_ids_for_slot(t) for t in mods]
        wanted, junk_total, junk_count, group_weight = _build_wanted_and_junk(pool, accepted_sets)
        if not wanted:
            return None
        rng = random.Random(seed)
        results: list[dict[str, float]] = []
        for _ in range(trials):
            result = _simulate_exalt_fill(
                wanted, junk_total, junk_count, other_side_filled, own_forced, crafted_forced,
                chaos_cost, fill_exalt_cost, rng,
            )
            if result is None:
                return None
            results.append(result)
        n = len(results)
        return {
            "mods": mods, "pool": pool, "accepted_sets": accepted_sets,
            "fracture_step": fracture_step, "own_forced": own_forced, "strategy": "exalt_fill",
            "avg_cost": sum(r["cost"] for r in results) / n,
            "avg_chaos": sum(r["chaos"] for r in results) / n,
            "avg_annul": 0.0,
            "avg_exalt": sum(r["exalt"] for r in results) / n,
            "avg_block": 0.0,
            "avg_block_cost": 0.0,
            "avg_chaos_cost": 0.0,
            "avg_annul_cost": 0.0,
            "avg_exalt_cost": 0.0,
        }

    def try_block_chaos_variant(
        mods: list, pool: list[PoolEntry], own_forced: int, fracture_step: PlanStep | None
    ) -> dict | None:
        accepted_sets = [accepted_mod_ids_for_slot(t) for t in mods]
        wanted, junk_total, junk_count, group_weight = _build_wanted_and_junk(pool, accepted_sets)
        if not wanted:
            return None
        own_pool_total_weight = sum(group_weight.values())
        rng = random.Random(seed)
        results: list[dict[str, float]] = []
        for _ in range(trials):
            result = _simulate_block_chaos_exalt(
                wanted, junk_total, junk_count, group_weight, own_pool_total_weight,
                bench_by_group, pool, other_side_filled, own_forced, crafted_forced,
                chaos_cost, fill_exalt_cost, rng,
            )
            if result is None:
                return None
            results.append(result)
        n = len(results)
        return {
            "mods": mods, "pool": pool, "accepted_sets": accepted_sets,
            "fracture_step": fracture_step, "own_forced": own_forced, "strategy": "block_chaos_exalt",
            "avg_cost": sum(r["cost"] for r in results) / n,
            "avg_chaos": sum(r["chaos"] for r in results) / n,
            "avg_annul": 0.0,
            "avg_exalt": sum(r["exalt"] for r in results) / n,
            "avg_block": sum(r["block"] for r in results) / n,
            "avg_block_cost": sum(r.get("block_cost", 0.0) for r in results) / n,
            "avg_chaos_cost": sum(r.get("chaos_cost", 0.0) for r in results) / n,
            "avg_annul_cost": sum(r.get("annul_cost", 0.0) for r in results) / n,
            "avg_exalt_cost": sum(r.get("exalt_cost", 0.0) for r in results) / n,
        }

    def try_exalt_chase_variant(
        mods: list, pool: list[PoolEntry], own_forced: int, fracture_step: PlanStep | None
    ) -> dict | None:
        """Exalt open slots, reroll only when they are all junk -- solved
        exactly rather than sampled (see `_exact_chase_cost`). Offered
        alongside the chaos-only chase and the block plays; the cheapest
        wins, so this never displaces them, it just stops them being the
        only options."""
        if len(mods) + crafted_forced + own_forced > MAX_PER_SIDE:
            return None
        accepted_sets = [accepted_mod_ids_for_slot(t) for t in mods]
        wanted, junk_total, junk_count, group_weight = _build_wanted_and_junk(pool, accepted_sets)
        if not wanted:
            return None
        exact = _exact_chase_cost(
            wanted, junk_total, junk_count, other_side_filled,
            own_forced + crafted_forced, fill_exalt_cost, chaos_cost, annul_cost,
        )
        if exact is None:
            return None
        return {
            "mods": mods, "pool": pool, "accepted_sets": accepted_sets,
            "fracture_step": fracture_step, "own_forced": own_forced,
            "strategy": "exalt_chase",
            "avg_cost": exact["cost"],
            "avg_chaos": exact["chaos"],
            "avg_annul": exact["annul"],
            "avg_exalt": exact["exalt"],
            "avg_block": 0.0,
            "avg_block_cost": 0.0,
            "avg_chaos_cost": exact["chaos"] * chaos_cost,
            "avg_annul_cost": exact["annul"] * annul_cost,
            "avg_exalt_cost": exact["exalt"] * fill_exalt_cost,
        }

    def try_all_variants(
        mods: list, pool: list[PoolEntry], own_forced: int, fracture_step: PlanStep | None
    ) -> list[dict]:
        found = []
        chaos_only = try_variant(mods, pool, own_forced, fracture_step)
        if chaos_only is not None:
            found.append(chaos_only)
        exalt_chase = try_exalt_chase_variant(mods, pool, own_forced, fracture_step)
        if exalt_chase is not None:
            found.append(exalt_chase)
        if len(mods) == 1 and own_forced >= 1:
            exalt_fill = try_exalt_fill_variant(mods, pool, own_forced, fracture_step)
            if exalt_fill is not None:
                found.append(exalt_fill)
            block_chaos = try_block_chaos_variant(mods, pool, own_forced, fracture_step)
            if block_chaos is not None:
                found.append(block_chaos)
        return found

    candidates = []
    if len(side.mods) + crafted_forced + own_pinned <= MAX_PER_SIDE:
        candidates += try_all_variants(side.mods, own_pool, own_pinned, None)
    if allow_fracture and len(side.mods) == 2:
        fracture = try_fracture(index, base_tags, side.mods, own_pool, item_class, rates, currency_names)
        if (
            fracture is not None
            and len(fracture.remaining) + crafted_forced + own_pinned + 1 <= MAX_PER_SIDE
        ):
            candidates += try_all_variants(
                fracture.remaining, fracture.reduced_pool, own_pinned + 1, fracture.step
            )

    if not candidates:
        return not_applicable(
            NAME,
            "no viable block option, or the target combination is too unlikely to "
            "simulate reliably",
        )
    # Compare candidates on TOTAL cost, not just avg_cost — a fracture
    # variant's fracture_step can now carry a real, nonzero self-fracture
    # price (see base.try_fracture), so picking purely on avg_cost could
    # choose a fracture variant that looks cheaper in isolation but is
    # actually pricier once its real acquisition cost is added.
    chosen = min(
        candidates,
        key=lambda c: c["avg_cost"] + (c["fracture_step"].cost_chaos if c["fracture_step"] is not None else 0.0),
    )

    mods = chosen["mods"]
    own_pool = chosen["pool"]
    accepted_sets = chosen["accepted_sets"]
    avg_cost = chosen["avg_cost"]
    avg_chaos = chosen["avg_chaos"]
    avg_annul = chosen["avg_annul"]
    avg_exalt = chosen["avg_exalt"]
    avg_block = chosen["avg_block"]

    # Per-step costs, so the wizard stops showing "0.00c" on steps that
    # genuinely consume currency. Chaos/annul/exalt are uniform per unit,
    # so `count x unit price` reconstructs each one's spend EXACTLY from
    # the same averages the total came from -- this re-attributes the
    # existing total, it does not add to it. Whatever isn't claimed by a
    # step below stays on the summary step as a remainder, so the
    # displayed steps always sum to the plan total no matter which
    # strategy's step list was built.
    chaos_step_cost = chosen.get("avg_chaos_cost", 0.0)
    annul_step_cost = chosen.get("avg_annul_cost", 0.0)
    exalt_step_cost = chosen.get("avg_exalt_cost", 0.0)
    block_step_cost = chosen.get("avg_block_cost", 0.0)
    attributed = 0.0

    names = [slot_display_text(m) for m in mods]
    same_polarity = "prefixes" if side.generation_type == "prefix" else "suffixes"
    other_polarity = "suffixes" if side.generation_type == "prefix" else "prefixes"
    # !! UNVERIFIED MECHANIC -- do not trust the dominance step below. !!
    # Both this polarity mapping (Searing Exarch => prefixes, Eater of
    # Worlds => suffixes) and the step text's "compare the two implicits'
    # tiers, invest Embers/Ichors until one out-tiers the other" rule are
    # ASSUMPTIONS made when this archetype was written, never checked
    # against the game. The user has since confirmed the real dominance
    # mechanic is not what was assumed here, and the (equally wrong)
    # sketch of it that used to sit in ALGORITHM_PLAN.md has been deleted
    # for that reason. What is NOT in doubt is the rest of the archetype:
    # the block/exalt/chaos math below is exact and validated, and
    # eldritch currency really is armour-only and really does touch one
    # polarity at a time. Only the instruction for how to point it at the
    # side you want is suspect, and it is priced at 0 regardless, so a
    # plan's total does not depend on it. Correcting it is a separate
    # task; the user will supply the wiki page.
    horror = "Searing Exarch" if side.generation_type == "prefix" else "Eater of Worlds"

    steps: list[PlanStep] = []
    if chosen["fracture_step"] is not None:
        steps.append(chosen["fracture_step"])
    steps += [
        PlanStep(
            description=(
                f"This step needs {horror} to be your DOMINANT eldritch influence on this "
                f"item. Eldritch currency only works on armour, and only touches "
                f"{same_polarity} when {horror} is dominant (compare the tier of "
                f"your two eldritch implicits; higher tier wins). If it isn't dominant yet, "
                f"invest Eldritch Embers/Ichors into it until it out-tiers the other Horror "
                f"(cost not modeled yet -- and check this against the game, the exact rule "
                f"for which Horror ends up dominant is not verified here). Once it is, "
                f"eldritch currency will only ever touch your {same_polarity}, never your "
                f"{other_polarity}."
            ),
            probability=None,
            cost_chaos=0.0,
        ),
    ]

    strategy = chosen["strategy"]

    if strategy == "chaos_only":
        # Mirrors `_simulate_one`'s own `can_block`: borrowing a slot for a
        # temporary blocker needs a THIRD free slot on this side, so a mod
        # pinned here (a fracture) rules it out. Derived from the same
        # condition rather than restated, because the two drifting apart is
        # exactly how this text came to promise "two open slots" on a side
        # that had one -- a step a user correctly reported as impossible.
        can_block = chosen["own_forced"] == 0
        # Today's original technique, unchanged: chase via Eldritch
        # Chaos Orb rerolls of the whole side. Correct and often cheapest
        # when own_forced==0 (there's always room for a new draw), or
        # simply wins the cost comparison anyway in some configurations
        # — see module docstring for why it stops being reliably cheapest
        # once own_forced>=1 (e.g. a fracture) leaves too little room.
        steps.append(
            PlanStep(
                description=(
                    f"Eldritch Chaos Orb until AT LEAST ONE of [{' or '.join(names)}] lands "
                    f"(~{avg_chaos:.1f} orbs to get through this step once). It rerolls only "
                    f"your "
                    f"{same_polarity}, leaving your {other_polarity} untouched."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        if len(mods) == 2:
            steps.append(
                PlanStep(
                    description=(
                        f"Eldritch Orb of Annulment any OTHER {side.generation_type} that landed, "
                        f"one at a time, until only your wanted mod is left. The next steps need "
                        f"those slots open. It removes a RANDOM one of your {same_polarity}, so if "
                        f"it takes the wanted mod, go back to the previous step."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
        elif crafted_forced:
            steps.append(
                PlanStep(
                    description=(
                        f"Leave any OTHER {side.generation_type} that landed, it doesn't "
                        f"matter. Only exception: if it leaves no room for the bench-craft mod "
                        f"you still need, Eldritch-Annul just enough to open one slot."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
        else:
            steps.append(
                PlanStep(
                    description=(
                        f"Done. Leave any OTHER {side.generation_type} that landed, it "
                        f"doesn't matter."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )

        if len(mods) == 2 and can_block:
            block_hints = []
            block_picks: list[tuple[str, str, str]] = []  # (mod_id, phrase, native cost)
            # Built here rather than reused from the simulation: this is
            # the step-text branch, run once per plan, and the simulation's
            # own mapping lives in a narrower scope.
            report_group_weight: dict[str, float] = {}
            for e in own_pool:
                for g in e.groups:
                    report_group_weight[g] = report_group_weight.get(g, 0.0) + e.weight
            for i in (0, 1):
                wanted_groups: set[str] = set()
                remaining_groups: set[str] = set()
                for e in own_pool:
                    if e.mod_id in accepted_sets[i]:
                        wanted_groups.update(e.groups)
                    if e.mod_id in accepted_sets[1 - i]:
                        remaining_groups.update(e.groups)
                block = _find_highest_weight_block(
                    bench_by_group, report_group_weight, wanted_groups | remaining_groups
                )
                if block is not None:
                    _cost, block_mod, _groups, block_native = block
                    block_picks.append((
                        block_mod.get("id", ""),
                        f"{block_mod.get('name', '?')!r} "
                        f"('{block_mod.get('text', '?')}', {block_native})",
                        block_native,
                    ))

            # Both branches usually land on the SAME block mod: the biggest
            # competing group is normally the same one whichever target
            # happened to land. Saying "if A landed craft X; if B landed
            # craft X" is then pure noise — two conditionals that resolve
            # to one unconditional instruction. Collapse it, and only spell
            # out the branches when the answer genuinely differs.
            distinct = {mod_id for mod_id, _phrase, _native in block_picks}
            if len(distinct) == 1:
                _mod_id, phrase, _native = block_picks[0]
                block_hint_text = f"craft {phrase}"
            elif block_picks:
                block_hint_text = "; ".join(
                    f"if {names[i]!r} is the one that landed, craft {phrase}"
                    for i, (_mod_id, phrase, _native) in enumerate(block_picks)
                )
            else:
                block_hint_text = (
                    "check which group has the most total weight among everything else "
                    "that could roll here"
                )
            steps.append(
                PlanStep(
                    description=(
                        f"Once you have exactly ONE of [{' or '.join(names)}] and two open "
                        f"{side.generation_type} slots left: bench-craft the single biggest "
                        f"*other* modifier group into one of those open slots: {block_hint_text}. "
                        f"This removes that whole group from competition before you gamble on "
                        f"the last slot."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
            steps.append(
                PlanStep(
                    description=(
                        f"{fill_exalt_name} your last {side.generation_type} slot for whichever "
                        f"of [{' or '.join(names)}] you don't have yet (~{avg_exalt:.1f} orbs, "
                        f"~{avg_block:.1f} block cycles). On a miss: bench-remove the block mod "
                        f"(free) and Eldritch-Annul, a 50/50 between clearing the bad mod (retry "
                        f"this step) and losing your wanted one (start over)."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
        elif len(mods) == 2:
            # No third slot to borrow, so no blocker: the same chase,
            # slammed straight into the one remaining slot.
            open_after = MAX_PER_SIDE - chosen["own_forced"] - 1
            steps.append(
                PlanStep(
                    description=(
                        f"Once you have exactly ONE of [{' or '.join(names)}] you have "
                        f"{open_after} open {side.generation_type} slot left. A fixed modifier "
                        f"holds a slot here for good, so there is no room to bench-craft a "
                        f"temporary blocker first; slam the remaining slot as it is."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
            steps.append(
                PlanStep(
                    description=(
                        f"{fill_exalt_name} that slot for whichever of "
                        f"[{' or '.join(names)}] you don't have yet (~{avg_exalt:.1f} orbs). "
                        f"On a miss: Eldritch-Annul, a 50/50 between clearing the bad mod "
                        f"(retry this step) and losing your wanted one (start over)."
                    ),
                    probability=None,
                    cost_chaos=0.0,
                )
            )
        summary = (
            f"Overall, averaged across every restart (Monte Carlo "
            f"simulated over {trials} full attempts): about {avg_chaos:.1f} Eldritch "
            f"Chaos Orbs, {avg_annul:.1f} Eldritch Orbs of Annulment"
            + (f", {avg_exalt:.1f} {fill_exalt_name}s" if len(mods) == 2 else "")
            + f". Roughly {avg_cost:.1f}c total."
        )
        unpriced = chaos_unpriced + annul_unpriced + fill_exalt_unpriced

    elif strategy == "exalt_chase":
        # Solved exactly (`_exact_chase_cost`), so these counts are the
        # chain's real expectations rather than a 2000-trial average --
        # including every restart caused by an annul taking the mod you
        # wanted, which is an ordinary edge of the chain rather than
        # something the loop has to remember to charge for.
        free_slots = MAX_PER_SIDE - chosen["own_forced"] - crafted_forced
        steps.append(
            PlanStep(
                description=(
                    f"{fill_exalt_name} an open {side.generation_type} slot (~{avg_exalt:.1f} "
                    f"orbs across the whole craft). One orb adds exactly one modifier, so "
                    f"nothing is wasted the way a reroll is when this side has few slots to "
                    f"fill. You have {free_slots} slot(s) here that are not fixed in place."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        steps.append(
            PlanStep(
                description=(
                    f"When those slots are all full and NONE of [{' or '.join(names)}] has "
                    f"landed, Eldritch Chaos Orb to reroll them all (~{avg_chaos:.1f} orbs). "
                    f"Rerolling beats annulling here: annulling costs nearly as much per "
                    f"use and clears only one modifier."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        steps.append(
            PlanStep(
                description=(
                    f"Once one of [{' or '.join(names)}] HAS landed, stop rerolling -- a reroll "
                    f"would take it. Eldritch Orb of Annulment the junk beside it instead "
                    f"(~{avg_annul:.1f} orbs), then exalt the freed slot again. The annul picks "
                    f"at random among the modifiers that are not fixed in place, so it can take "
                    f"the one you wanted and send you back to rerolling; that is already priced "
                    f"in below."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        summary = (
            f"Exact expected totals (absorbing Markov chain, not simulated): "
            f"{avg_exalt:.1f} {fill_exalt_name}s, {avg_chaos:.1f} Eldritch Chaos Orbs, "
            f"{avg_annul:.1f} Eldritch Orbs of Annulment. Roughly {avg_cost:.1f}c total."
        )
        unpriced = chaos_unpriced + annul_unpriced + fill_exalt_unpriced

    elif strategy == "exalt_fill":
        # Variant (B): confirmed cheaper than chaos-only whenever
        # own_forced>=1 leaves too little room for chaos to reliably add
        # anything (see module docstring) — a plain/Eldritch Exalted Orb
        # (whichever's actually cheaper) never wastes an application the
        # way Eldritch Chaos can here.
        steps.append(
            PlanStep(
                description=(
                    f"Fill every open {side.generation_type} slot with a {fill_exalt_name}, "
                    f"guaranteed to land on your {same_polarity} since your {other_polarity} are "
                    f"already full, there's nowhere else for it to go. Check after each one "
                    f"whether it's [{' or '.join(names)}]."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        steps.append(
            PlanStep(
                description=(
                    f"If none of them are: Eldritch Chaos Orb reroll your {same_polarity} "
                    f"repeatedly (your fracture stays put, your {other_polarity} stay exactly "
                    f"as they are) until EITHER [{' or '.join(names)}] shows up directly, or your "
                    f"{same_polarity} come back down to just the fracture, then fill the open "
                    f"slots again from the top. No Annulment of any kind is needed anywhere in "
                    f"this method, and there's no risk of losing progress: the fracture can never "
                    f"be touched by a scoped Eldritch Chaos reroll."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        summary = (
            f"Overall, averaged across every restart (Monte Carlo "
            f"simulated over {trials} full attempts): about {avg_exalt:.1f} "
            f"{fill_exalt_name}s and {avg_chaos:.1f} Eldritch Chaos Orbs, "
            f"roughly {avg_cost:.1f}c total."
        )
        # No Annulment of any kind in this variant -- only chaos + whichever
        # exalt currency actually got used.
        unpriced = chaos_unpriced + fill_exalt_unpriced

    else:  # "block_chaos_exalt"
        wanted_groups = {g for e in own_pool for g in e.groups if e.mod_id in accepted_sets[0]}
        block = _find_highest_weight_block(bench_by_group, group_weight, wanted_groups)
        block_hint_text = (
            f"craft {block[1].get('name', '?')!r} "
            f"('{block[1].get('text', '?')}', {block[3]})"
            if block is not None
            else "check which group has the most total weight among everything else "
            "that could roll here"
        )
        steps.append(
            PlanStep(
                description=(
                    f"Bench-craft the single biggest *other* modifier group into one of your "
                    f"two open {side.generation_type} slots: {block_hint_text}. This removes "
                    f"that whole group from competition. Then use a {fill_exalt_name} on "
                    f"your last {side.generation_type} slot, hoping for [{' or '.join(names)}]. "
                    f"If it lands, you're done."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        steps.append(
            PlanStep(
                description=(
                    f"If it misses: Eldritch Chaos Orb reroll your {same_polarity} repeatedly "
                    f"(your fracture stays put) until EITHER [{' or '.join(names)}] shows up "
                    f"directly, or your {same_polarity} come back down to just the fracture "
                    f"(this also clears the block mod and the bad exalt result together), then "
                    f"re-block and re-slam. Unlike a similar-looking technique for chasing 2 "
                    f"mods at once, a miss here is NEVER a 50/50 gamble with your progress: the "
                    f"fracture can't be touched by a scoped Eldritch Chaos reroll, so nothing "
                    f"you've already locked in can be lost."
                ),
                probability=None,
                cost_chaos=0.0,
            )
        )
        summary = (
            f"Overall, averaged across every restart (Monte Carlo "
            f"simulated over {trials} full attempts): about {avg_block:.1f} bench-craft "
            f"blocks, {avg_exalt:.1f} {fill_exalt_name}s, and {avg_chaos:.1f} Eldritch "
            f"Chaos Orbs. Roughly {avg_cost:.1f}c total."
        )
        # No Annulment of any kind in this variant either -- only chaos +
        # whichever exalt currency actually got used.
        unpriced = chaos_unpriced + fill_exalt_unpriced

    # Re-attribute the simulated total across the steps that actually
    # spend it. This does NOT add cost: `avg_cost` is split up, not
    # supplemented. Every component is matched to the FIRST step naming
    # its currency, and whatever nothing claims stays on the summary, so
    # the steps always sum back to `avg_cost` no matter which strategy's
    # step list got built above.
    #
    # Why it was worth doing: this archetype simulates the whole retry
    # process end to end, so it only ever knew one number — the average
    # total — and hung it on the final step, leaving every real action
    # ("apply an Eldritch Chaos Orb ~89.6 times") reading as 0.00c. The
    # per-currency averages needed to split it were already being
    # computed for the summary text; they just weren't being used.
    for marker, amount in (
        ("Eldritch Chaos Orb", chaos_step_cost),
        ("Eldritch Orb of Annulment", annul_step_cost),
        ("Exalted Orb", exalt_step_cost),
        ("bench-craft", block_step_cost),
    ):
        if amount <= 0:
            continue
        for st in steps:
            if marker in st.description:
                st.cost_chaos += amount
                attributed += amount
                break

    remainder = max(0.0, avg_cost - attributed)
    steps.append(
        PlanStep(
            description=summary,
            probability=None,
            cost_chaos=remainder,
            unpriced=unpriced,
        )
    )

    notes = [
        f"Assumes the other side holds {other_side_filled} mods when this starts "
        "(e.g. paired with essence_spam) and that eldritch dominance already "
        "targets this side. The dominance-flip investment itself isn't priced yet.",
    ]
    if crafted_forced and strategy == "chaos_only" and len(mods) == 2:
        notes.append(
            "This side also needs a required bench-craft-only mod. Once the Exalted "
            "Orb slam above lands, bench-remove the crafted block mod (free) to open "
            "the last slot for it, rather than leaving the block mod in place."
        )

    # chosen["fracture_step"].cost_chaos can now be a real, nonzero
    # self-fracture price (see base.try_fracture) rather than always
    # 0.0 — must be folded into the total, not just displayed among
    # `steps`, or a priced fracture would silently look free in cost
    # comparisons.
    fracture_step = chosen["fracture_step"]
    fracture_cost = fracture_step.cost_chaos if fracture_step is not None else 0.0
    return ArchetypeResult(
        name=NAME,
        applicable=True,
        reason=None,
        steps=steps,
        total_cost_chaos=avg_cost + fracture_cost,
        notes=notes,
    )


def _junk_after(junk_total: float, junk_count: int, drawn: int) -> tuple[float, int]:
    """The junk bucket after `drawn` junk mods have been taken out of it,
    shrinking by the running average each time exactly as
    `_scoped_reroll` does."""
    total, count = junk_total, junk_count
    for _ in range(drawn):
        avg = total / count if count > 0 else 0.0
        total = max(0.0, total - avg)
        count = max(0, count - 1)
    return total, count


def reroll_outcome_distribution(
    wanted_items: tuple[tuple[str, float, float, str, int], ...],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    own_forced: int,
) -> dict[tuple[int, int], float]:
    """The EXACT distribution of one Eldritch Chaos Orb reroll, as
    {(accepted_bitmask, count_of_other_mods): probability}.

    `_scoped_reroll` samples this same distribution one draw at a time,
    and the chaos step then repeats until at least one wanted mod lands.
    That retry loop was 5.1 million rerolls in a single plan and ~80% of
    its runtime, all of it re-deriving a distribution that never changes
    between trials: the pool, the junk bucket and the slot counts are all
    fixed for a given `run()`.

    Enumerated rather than sampled because the space is tiny: at most 2
    wanted groups (each landed-accepted, landed-missed or absent) and at
    most 3 slots. `accepted_bitmask` marks which wanted groups landed on
    a mod that actually satisfies their target; `count_of_other_mods` is
    everything else present afterwards (a wanted group that landed on a
    non-accepted tier, plus junk), which is what the annul-cleanup step
    then has to clear.

    Mirrors `_scoped_reroll` exactly, including that a drawn wanted group
    leaves the pool (mutual exclusion) and that the junk bucket shrinks
    by its own running average per junk draw.
    """
    full_mask = (1 << len(wanted_items)) - 1
    out: dict[tuple[int, int], float] = {}
    for total, p_total in AFFIX_COUNT_DISTRIBUTION.items():
        draws = max(0, total - other_side_count - own_forced)
        states: dict[tuple[int, int, int, int, int], float] = {
            (full_mask, 0, own_forced, 0, 0): 1.0
        }
        for _ in range(draws):
            nxt: dict[tuple[int, int, int, int, int], float] = {}

            def add(key, p):
                nxt[key] = nxt.get(key, 0.0) + p

            for (remaining, junk_drawn, own_count, accepted, others), p in states.items():
                if own_count >= MAX_PER_SIDE:
                    add((remaining, junk_drawn, own_count, accepted, others), p)
                    continue
                cur_junk_total, _cur_junk_count = _junk_after(
                    junk_total, junk_count, junk_drawn
                )
                wanted_weight = sum(
                    tw for i, (_g, tw, _aw, _rid, _ix) in enumerate(wanted_items)
                    if remaining >> i & 1
                )
                total_weight = wanted_weight + cur_junk_total
                if total_weight <= 0:
                    add((remaining, junk_drawn, own_count, accepted, others), p)
                    continue
                for i, (_g, tw, aw, _rid, _ix) in enumerate(wanted_items):
                    if not (remaining >> i & 1):
                        continue
                    p_group = p * tw / total_weight
                    p_accept = (aw / tw) if tw > 0 else 0.0
                    rest = remaining & ~(1 << i)
                    add((rest, junk_drawn, own_count + 1, accepted | (1 << i), others),
                        p_group * p_accept)
                    add((rest, junk_drawn, own_count + 1, accepted, others + 1),
                        p_group * (1.0 - p_accept))
                if cur_junk_total > 0:
                    add((remaining, junk_drawn + 1, own_count + 1, accepted, others + 1),
                        p * cur_junk_total / total_weight)
            states = nxt
        for (_rem, _jd, _oc, accepted, others), p in states.items():
            key = (accepted, others)
            out[key] = out.get(key, 0.0) + p_total * p
    return out




@functools.lru_cache(maxsize=256)
def _reroll_hit_sampler(
    wanted_items: tuple[tuple[str, float, float, str, int], ...],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    own_forced: int,
) -> tuple[float, tuple[tuple[float, int, int], ...]] | None:
    """(P(one reroll lands at least one wanted mod), cumulative table of
    the outcome distribution CONDITIONAL on that happening).

    Lets the chaos step be settled in closed form instead of looped:
    rerolls are iid, so the number needed is geometric with mean 1/p_hit,
    and -- given that it hit -- the state the loop exits in is exactly
    this conditional distribution, independent of how many rerolls it
    took. Sampling the state while charging the mean cost is therefore
    exact for the expected cost, and removes ~5.1 million rerolls from a
    single plan.

    Cached because every trial of every variant asks the same question:
    the pool, junk bucket and slot counts are fixed for one `run()`.
    """
    distribution = reroll_outcome_distribution(
        wanted_items, junk_total, junk_count, other_side_count, own_forced
    )
    p_hit = sum(p for (mask, _others), p in distribution.items() if mask)
    if p_hit <= 0:
        return None
    cumulative: list[tuple[float, int, int]] = []
    running = 0.0
    for (mask, others), p in sorted(distribution.items()):
        if not mask:
            continue
        running += p / p_hit
        cumulative.append((running, mask, others))
    return p_hit, tuple(cumulative)




@functools.lru_cache(maxsize=256)
def _chaos_race_sampler(
    wanted_items: tuple[tuple[str, float, float, str, int], ...],
    junk_total: float,
    junk_count: int,
    other_side_count: int,
    own_forced: int,
    rep_mod_id: str,
) -> tuple[float, float] | None:
    """(P(`rep_mod_id` lands), P(the side comes back completely empty))
    for one reroll -- the two absorbing outcomes of
    `_chaos_until_clean_or_win`.

    That loop is a race between them in iid rerolls, so the number of
    rerolls it takes is geometric with p = p_win + p_clean AND is
    independent of which outcome ended it. Charging the mean while
    sampling the winner is therefore exact for the expected cost, the
    same argument as `_reroll_hit_sampler`.
    """
    distribution = reroll_outcome_distribution(
        wanted_items, junk_total, junk_count, other_side_count, own_forced
    )
    bit = next(
        (1 << i for i, (_g, _tw, _aw, rid, _ix) in enumerate(wanted_items) if rid == rep_mod_id),
        None,
    )
    if bit is None:
        return None
    p_win = sum(p for (mask, _others), p in distribution.items() if mask & bit)
    p_clean = distribution.get((0, 0), 0.0)
    if p_win + p_clean <= 0:
        return None
    return p_win, p_clean
