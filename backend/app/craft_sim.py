"""Universal affix-count rule, applied to every full-item reroll (chaos
orb, essence application, and — once built — eldritch chaos orb scoped to
one side).

1. The distribution is over the item's TOTAL mod count (both sides
   combined) — 4 mods 2/3 of the time, 5 mods 1/4, 6 mods 1/12 — not a
   per-side count. An essence application "reforges like a chaos orb
   would": it rolls this same total, then fills slots.
2. The prefix/suffix split isn't a separate decision layered on top —
   it falls out of filling the rolled total by drawing, one at a time,
   from a single weighted pool spanning both sides (real group-based
   exclusion between draws), capped at 3 mods per side.
3. A FRACTURED mod occupies a real slot on its side, same as any other
   mod — items cap at 3 prefixes/3 suffixes *including* a fractured one,
   it's just locked (can't be rerolled/removed) rather than random. An
   essence-FORCED mod is mechanically the same: predetermined rather
   than drawn, but it still occupies a slot. So BOTH a fracture and an
   essence-force consume one slot of the item's total rolled-count
   budget (the {4,5,6} distribution already counts them) and one slot
   of the 3-per-side cap — confirmed directly by the user: with a
   suffix already fractured and a second suffix essence-forced, only
   ONE more suffix slot remains open, not two.

   (An earlier version of this model treated fracture as a "pure bonus"
   consuming neither the budget nor the cap, reverse-engineered from a
   Craft of Exile diagnostic dump — that was wrong; it came from
   misreading which terms in the dump corresponded to what. Cross-check
   against the real target (Hydrascale Boots, fracture+essence-force 2
   suffixes, roll for a 3rd): this corrected model gives ~51.4 expected
   attempts vs Craft of Exile's ~58.3. Closer than the wrong version's
   27.2, but there's still an unexplained ~12% gap — Craft of Exile's
   dump shows a "True prefix ratio" (0.6687) it uses instead of the raw
   combined-pool-weight ratio (0.4316) for the prefix/suffix split,
   derived from "Prefix/Suffix averages" fields neither we nor the user
   have been able to reconstruct. This sim uses the raw weight ratio
   (matches the actual mechanic as we understand it) rather than
   guessing at that adjustment.)

Two ways to answer "what's the probability of hitting these targets on
one reroll" live here:

- `exact_hit_prob`/`exact_joint_hit_prob` — an exact recursion over the
  {4,5,6} total-count distribution and the weighted draw-without-
  replacement-of-groups process, used by `chaos_spam` and `essence_spam`
  (the archetypes where this "single hit-probability" question is the
  whole calculation). It branches precisely over the handful of groups
  that can actually satisfy a target (each conditionally splitting into
  "hit" vs. "group used up, wrong tier"), and collapses every other,
  target-irrelevant group into one "junk" bucket per side that shrinks
  by its own running average per draw — full exact branching over every
  group in the pool would blow up combinatorially at 6 draws deep, but
  collapsing the *irrelevant* groups is safe here specifically because
  it was cross-checked against Monte Carlo on real pool data and found
  accurate to within a few percent (see the conversation this was
  derived in) — real PoE mod pools don't have the pathologically skewed
  weight distributions that would break this approximation.
- `monte_carlo_hit_prob`/`monte_carlo_joint_hit_prob` (simulate the roll
  many times, take the hit rate) — kept for `eldritch_block_exalt`, whose
  actual question isn't a single hit-probability at all but a multi-round
  process with branching restarts (chaos → annul-cleanup → block → exalt
  → retry). That's a Markov chain, not a single draw-sequence question,
  and simulating it end-to-end is far simpler and safer than deriving a
  closed form for the whole retry structure.
"""
from __future__ import annotations

import os
import random

from app.pool import PoolEntry

# Verification hook, not a feature flag. The dead-target short-circuit in
# `_exact_roll_hit_prob_given_total` is PURE PRUNING — with it disabled the
# recursion still returns exactly the same numbers, just slower, because a
# removed group is skipped when building `candidates` and so can never
# satisfy anything again. That makes "run it with the pruning off" an exact
# oracle for "is the pruning correct", which is the only way to check it
# without a test suite. Set CRAFT_SIM_NO_DEAD_MASK=1 and every probability
# must come back bit-identical; any difference is a pruning bug.
_DEAD_MASK_DISABLED = os.environ.get("CRAFT_SIM_NO_DEAD_MASK") == "1"

AFFIX_COUNT_DISTRIBUTION: dict[int, float] = {4: 2 / 3, 5: 1 / 4, 6: 1 / 12}
MAX_PER_SIDE = 3

DEFAULT_TRIALS = 20_000
DEFAULT_SEED = 42  # fixed seed: repeated identical requests return identical numbers


def _sample_total(rng: random.Random) -> int:
    r = rng.random()
    cumulative = 0.0
    for n, p in sorted(AFFIX_COUNT_DISTRIBUTION.items()):
        cumulative += p
        if r <= cumulative:
            return n
    return max(AFFIX_COUNT_DISTRIBUTION)


def _weighted_choice(
    candidates: list[tuple[PoolEntry, str]], rng: random.Random
) -> tuple[PoolEntry, str] | None:
    total_weight = sum(e.weight for e, _ in candidates)
    if total_weight <= 0:
        return None
    r = rng.uniform(0, total_weight)
    cumulative = 0.0
    for e, gt in candidates:
        cumulative += e.weight
        if r <= cumulative:
            return e, gt
    return candidates[-1]


def simulate_full_roll(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    rng: random.Random,
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> tuple[list[str], list[str]]:
    """One simulated full reroll spanning both sides together. Returns
    (landed_prefix_mod_ids, landed_suffix_mod_ids) — the *additional*
    randomly-drawn mods only, not the forced ones.

    `prefix_pool`/`suffix_pool` should already have any forced *and*
    fractured mods' groups excluded by the caller (so a duplicate from
    the same group can't also roll) — fracture does not otherwise appear
    in this function at all, per the module docstring: it consumes
    neither the rolled-total budget nor a cap slot.

    `*_forced`: essence-forced mods, which DO consume both the
    rolled-total budget and a cap slot (they're just predetermined
    rather than drawn here).
    """
    total = _sample_total(rng)
    counts = {"prefix": prefix_forced, "suffix": suffix_forced}
    landed: dict[str, list[str]] = {"prefix": [], "suffix": []}
    combined: list[tuple[PoolEntry, str]] = [(e, "prefix") for e in prefix_pool] + [
        (e, "suffix") for e in suffix_pool
    ]

    remaining_draws = max(0, total - prefix_forced - suffix_forced)
    for _ in range(remaining_draws):
        available = [(e, gt) for e, gt in combined if counts[gt] < MAX_PER_SIDE]
        if not available:
            break
        chosen = _weighted_choice(available, rng)
        if chosen is None:
            break
        entry, gt = chosen
        counts[gt] += 1
        landed[gt].append(entry.mod_id)
        excluded_groups = set(entry.groups)
        combined = [
            (e2, gt2) for e2, gt2 in combined if not (set(e2.groups) & excluded_groups)
        ]

    return landed["prefix"], landed["suffix"]


def monte_carlo_hit_prob(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    target_side: str,
    target_accepted_sets: list[set[str]],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
    trials: int = DEFAULT_TRIALS,
    seed: int = DEFAULT_SEED,
) -> float:
    """Probability that every target set in `target_accepted_sets` has at
    least one representative land among `target_side`'s additional random
    mods on a single full-item reroll.
    """
    if not target_accepted_sets:
        return 1.0
    rng = random.Random(seed)
    hits = 0
    for _ in range(trials):
        landed_prefix, landed_suffix = simulate_full_roll(
            prefix_pool, suffix_pool, rng, prefix_forced, suffix_forced
        )
        landed = set(landed_prefix if target_side == "prefix" else landed_suffix)
        if all(landed & accepted for accepted in target_accepted_sets):
            hits += 1
    return hits / trials


def _build_side_groups(
    pool: list[PoolEntry], side: str, target_specs: list[tuple[str, set[str]]]
) -> tuple[dict[str, tuple[float, dict[int, float]]], float, float]:
    """Splits one side's pool into groups relevant to `target_specs` (this
    side's targets only) vs. everything else ("junk"). Returns:
    - target_groups: group -> (total_weight, {target_index: accepted_weight})
    - junk_total: combined weight of every other group on this side
    - junk_sum_sq: sum of each of those other groups' *own* weight
      squared — used (instead of a plain group count) to shrink the junk
      bucket by its correctly weighted per-draw expectation as groups get
      drawn down; see _exact_roll_hit_prob_given_total's docstring for why
      a plain count-based average is the wrong thing to shrink by.
    """
    group_weight: dict[str, float] = {}
    for e in pool:
        for g in e.groups:
            group_weight[g] = group_weight.get(g, 0.0) + e.weight

    target_groups: dict[str, dict[int, float]] = {}
    for idx, (t_side, accepted) in enumerate(target_specs):
        if t_side != side:
            continue
        for e in pool:
            if e.mod_id in accepted:
                for g in e.groups:
                    target_groups.setdefault(g, {})
                    target_groups[g][idx] = target_groups[g].get(idx, 0.0) + e.weight

    relevant = set(target_groups)
    junk_total = sum(w for g, w in group_weight.items() if g not in relevant)
    junk_sum_sq = sum(w * w for g, w in group_weight.items() if g not in relevant)
    result = {g: (group_weight[g], accs) for g, accs in target_groups.items()}
    return result, junk_total, junk_sum_sq


def _exact_roll_hit_prob_given_total(
    remaining_draws: int,
    prefix_count: int,
    suffix_count: int,
    prefix_target_groups: dict[str, tuple[float, dict[int, float]]],
    suffix_target_groups: dict[str, tuple[float, dict[int, float]]],
    prefix_junk_total: float,
    prefix_junk_sq: float,
    suffix_junk_total: float,
    suffix_junk_sq: float,
    full_mask: int,
) -> float:
    """Exact recursive expectation over one full-item reroll's draw
    sequence, GIVEN the total mod count already fixed. Branches exactly
    over the handful of groups that can satisfy a target (each splitting
    further into "hit" vs "group used up, wrong tier"); every other group
    is aggregated into a single "junk" bucket per side that shrinks each
    junk draw by its correctly weighted expectation:
    `sum(w_i^2) / sum(w_i)` over the junk groups' own weights `w_i`, NOT
    a plain `total / count` average.

    Why: a draw from the junk bucket is itself weighted by each group's
    own weight, so bigger groups get removed disproportionately often —
    `sum(w_i^2)/sum(w_i)` is the correct expectation of the removed
    group's weight under that sampling, while `total/count` implicitly
    assumes every junk group is the same size. The two formulas agree
    exactly when they *are* all the same size (a useful sanity check),
    but diverge badly once fossils create a skewed junk mix (some groups
    boosted 10x, others untouched) — found via a real cross-check
    against both Craft of Exile and this module's own Monte Carlo
    simulator on a fossil-reweighted pool, where the plain-average
    version was ~26% off and this version brought it back in line (see
    the conversation this was derived in).

    After a junk group is (notionally) removed, `junk_sq` is updated by
    subtracting the square of that *same* expected weight — an
    approximation in its own right (the fully exact update needs the
    *third* moment, which would need the next moment after that, and so
    on), but self-consistent: for a perfectly uniform junk mix it
    reduces to exactly the old plain-average formula (checked directly),
    so this is a strict refinement, not a different model.
    """
    # Combine both sides' remaining target groups into one dict keyed by
    # (side, group) so hit/dead bookkeeping is uniform. This mapping is
    # FIXED for the lifetime of this call — which groups are still "in
    # play" at any recursion depth is tracked purely via a frozenset of
    # REMOVED keys (see `removed_keys` below) rather than by copying/
    # shrinking the dict itself, which is what makes memoizing `recurse`
    # below possible (a dict isn't hashable; a frozenset of its
    # untouched keys is, and this one never gets rebuilt).
    all_groups: dict[tuple[str, str], tuple[float, dict[int, float]]] = {}
    for g, v in prefix_target_groups.items():
        all_groups[("prefix", g)] = v
    for g, v in suffix_target_groups.items():
        all_groups[("suffix", g)] = v

    # Which (side, group) keys can still satisfy each target index. A
    # target's accepted mods CAN span several groups —
    # `resist_swap_accepted_sets` (archetypes/base.py) already broadens a
    # resistance target across all three elemental families, and an
    # OR-alternative slot ("T1 Life OR T1 Energy Shield") makes it routine —
    # so a target only becomes unreachable once EVERY group serving it has
    # been drawn, not the first time one of them is drawn and missed.
    groups_for_target: dict[int, frozenset[tuple[str, str]]] = {}
    _acc: dict[int, set[tuple[str, str]]] = {}
    for _key, (_tw, _accs) in all_groups.items():
        for _idx in _accs:
            _acc.setdefault(_idx, set()).add(_key)
    groups_for_target = {i: frozenset(keys) for i, keys in _acc.items()}
    # A target with no group at all on either pool can never be satisfied;
    # fold it in once here rather than rediscovering it every recursion.
    unreachable_mask = 0
    for _i in range(full_mask.bit_length()):
        if (full_mask >> _i) & 1 and _i not in groups_for_target:
            unreachable_mask |= 1 << _i

    # Memo for `dead_mask_for`: the same (satisfied_mask, removed_keys)
    # pair is reached over and over by different draw ORDERS, and
    # recomputing the per-target subset tests at every node measurably
    # slowed the planner versus the single integer compare this replaced.
    dead_memo: dict[tuple[int, frozenset], int] = {}

    def dead_mask_for(satisfied_mask: int, removed_keys: frozenset) -> int:
        """Targets that are neither satisfied nor still reachable.

        Derived, not threaded: it's a pure function of `satisfied_mask` and
        `removed_keys`, BOTH of which are already in `recurse`'s memo key,
        so carrying it as its own parameter only ever risked the two
        disagreeing. It previously did disagree — the miss branch marked
        every target a drawn group served as dead (over-marking a target
        that still had other groups, which made `recurse` return 0.0 early
        and UNDERSTATE the probability), while the hit branch never marked
        anything (under-marking, harmless but inconsistent). Purely an
        early-exit optimisation either way: without it the recursion still
        reaches 0.0, because a removed group is skipped when building
        `candidates` below and so can never satisfy anything again."""
        if _DEAD_MASK_DISABLED:
            return 0
        if not removed_keys:
            # Nothing drawn yet, so nothing can have become unreachable —
            # skip the per-target subset tests entirely. This is the most
            # common single state in the tree.
            return unreachable_mask
        cached = dead_memo.get((satisfied_mask, removed_keys))
        if cached is not None:
            return cached
        dead = unreachable_mask
        for idx, keys in groups_for_target.items():
            if not (satisfied_mask >> idx) & 1 and keys <= removed_keys:
                dead |= 1 << idx
        dead_memo[(satisfied_mask, removed_keys)] = dead
        return dead

    # prefix_junk_remaining/prefix_junk_sq (and the suffix equivalents)
    # turn out to be a PURE function of how many junk draws have happened
    # on that side so far: each additional junk draw applies `q = sq /
    # remaining; remaining -= q; sq -= q*q` using only the CURRENT
    # remaining/sq values — never anything else about the recursion path
    # taken to reach them. Precomputed here as a lookup table indexed by
    # draw count (0..remaining_draws, an upper bound that's always
    # sufficient since a junk draw count can never exceed the total
    # draws taken) instead of threading the floats themselves through
    # every recursive call, turning them into two small integers
    # (`prefix_junk_draws`/`suffix_junk_draws`) that CAN go in a memo
    # key — unlike floats threaded through a recursion, which can't be
    # meaningfully memoized against (and previously weren't).
    def _junk_table(total: float, sq: float) -> list[tuple[float, float]]:
        table = [(total, sq)]
        r, s = total, sq
        for _ in range(remaining_draws):
            q = s / r if r > 0 else 0.0
            r = max(0.0, r - q)
            s = max(0.0, s - q * q)
            table.append((r, s))
        return table

    prefix_junk_table = _junk_table(prefix_junk_total, prefix_junk_sq)
    suffix_junk_table = _junk_table(suffix_junk_total, suffix_junk_sq)

    # `recurse`'s true state space is small (bounded by MAX_PER_SIDE^2 *
    # remaining_draws * 2^len(target_specs) * 2^len(target_specs) *
    # 2^len(all_groups) * remaining_draws^2 at the absolute worst, and in
    # practice far smaller) — but without memoization the same states get
    # re-derived from scratch every time a different draw ORDER reaches
    # them, which is most of the tree. Profiled on a real case: ~2,600-
    # 3,800 recursive calls per top-level probability check for what
    # turned out to be a state space of a few hundred to low thousands of
    # DISTINCT states — this memo dict is what actually collapses that
    # gap. `memo` is local to this one `_exact_roll_hit_prob_given_total`
    # call (fresh every time), so there's no risk of stale results
    # leaking between calls with different `all_groups`/`full_mask`.
    memo: dict[tuple, float] = {}

    def recurse(
        prefix_count: int,
        suffix_count: int,
        remaining_draws: int,
        satisfied_mask: int,
        removed_keys: frozenset[tuple[str, str]],
        prefix_junk_draws: int,
        suffix_junk_draws: int,
    ) -> float:
        if satisfied_mask == full_mask:
            return 1.0
        if (satisfied_mask | dead_mask_for(satisfied_mask, removed_keys)) == full_mask:
            return 0.0
        if remaining_draws <= 0:
            return 0.0

        prefix_open = prefix_count < MAX_PER_SIDE
        suffix_open = suffix_count < MAX_PER_SIDE
        if not prefix_open and not suffix_open:
            return 0.0

        # No `dead_mask` here: it's derived from `satisfied_mask` +
        # `removed_keys`, both already present, so including it would only
        # fragment the memo across states that are actually identical.
        memo_key = (
            prefix_count, suffix_count, remaining_draws, satisfied_mask,
            removed_keys, prefix_junk_draws, suffix_junk_draws,
        )
        cached = memo.get(memo_key)
        if cached is not None:
            return cached

        prefix_junk_remaining, prefix_junk_sq = prefix_junk_table[prefix_junk_draws]
        suffix_junk_remaining, suffix_junk_sq = suffix_junk_table[suffix_junk_draws]

        candidates: list[tuple[str, tuple[str, str] | None, float, dict[int, float] | None]] = []
        for key, (total_w, accs) in all_groups.items():
            if key in removed_keys:
                continue
            side = key[0]
            if (side == "prefix" and prefix_open) or (side == "suffix" and suffix_open):
                candidates.append(("target", key, total_w, accs))
        if prefix_open and prefix_junk_remaining > 0:
            candidates.append(("prefix_junk", None, prefix_junk_remaining, None))
        if suffix_open and suffix_junk_remaining > 0:
            candidates.append(("suffix_junk", None, suffix_junk_remaining, None))

        total_weight = sum(c[2] for c in candidates)
        if total_weight <= 0:
            memo[memo_key] = 0.0
            return 0.0

        result = 0.0
        for kind, key, w, accs in candidates:
            p = w / total_weight
            if kind == "target":
                side, group = key
                new_removed = removed_keys | {key}
                new_prefix_count = prefix_count + 1 if side == "prefix" else prefix_count
                new_suffix_count = suffix_count + 1 if side == "suffix" else suffix_count
                accepted_total = sum(accs.values())
                p_miss = max(0.0, 1.0 - accepted_total / w)
                for idx, accepted_w in accs.items():
                    p_hit_idx = accepted_w / w
                    result += p * p_hit_idx * recurse(
                        new_prefix_count, new_suffix_count, remaining_draws - 1,
                        satisfied_mask | (1 << idx), new_removed,
                        prefix_junk_draws, suffix_junk_draws,
                    )
                if p_miss > 0:
                    # This group is spent, but a target it served may have
                    # OTHER groups still in play, so nothing is marked dead
                    # here — `dead_mask_for` works that out from
                    # `new_removed` at the top of the next call.
                    result += p * p_miss * recurse(
                        new_prefix_count, new_suffix_count, remaining_draws - 1,
                        satisfied_mask, new_removed,
                        prefix_junk_draws, suffix_junk_draws,
                    )
            elif kind == "prefix_junk":
                # Correctly-weighted expectation of the removed group's own
                # weight (sum_sq/total), not a plain count-based average —
                # see the docstring above. The actual q/update math now
                # lives in `_junk_table`; this just advances the draw
                # counter that indexes into it.
                result += p * recurse(
                    prefix_count + 1, suffix_count, remaining_draws - 1,
                    satisfied_mask, removed_keys,
                    prefix_junk_draws + 1, suffix_junk_draws,
                )
            elif kind == "suffix_junk":
                result += p * recurse(
                    prefix_count, suffix_count + 1, remaining_draws - 1,
                    satisfied_mask, removed_keys,
                    prefix_junk_draws, suffix_junk_draws + 1,
                )
        memo[memo_key] = result
        return result

    return recurse(
        prefix_count, suffix_count, remaining_draws, 0, frozenset(), 0, 0,
    )


def _exact_full_roll_hit_prob(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    target_specs: list[tuple[str, set[str]]],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> float:
    """Shared engine for exact_hit_prob and exact_joint_hit_prob —
    `target_specs` is a list of (side, accepted_mod_ids), one per required
    mod, on either side. Sums over the {4,5,6} total-count distribution,
    exact within each total (see _exact_roll_hit_prob_given_total)."""
    if not target_specs:
        return 1.0
    full_mask = (1 << len(target_specs)) - 1

    prefix_target_groups, prefix_junk_total, prefix_junk_sq = _build_side_groups(
        prefix_pool, "prefix", target_specs
    )
    suffix_target_groups, suffix_junk_total, suffix_junk_sq = _build_side_groups(
        suffix_pool, "suffix", target_specs
    )

    total_p = 0.0
    for total, p_total in AFFIX_COUNT_DISTRIBUTION.items():
        remaining_draws = max(0, total - prefix_forced - suffix_forced)
        total_p += p_total * _exact_roll_hit_prob_given_total(
            remaining_draws, prefix_forced, suffix_forced,
            prefix_target_groups, suffix_target_groups,
            prefix_junk_total, prefix_junk_sq, suffix_junk_total, suffix_junk_sq,
            full_mask,
        )
    return total_p


def exact_hit_prob(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    target_side: str,
    target_accepted_sets: list[set[str]],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> float:
    """Exact (not simulated) probability that every target set in
    `target_accepted_sets` has at least one representative land among
    `target_side`'s additional random mods on a single full-item reroll —
    drop-in replacement for monte_carlo_hit_prob."""
    target_specs = [(target_side, accepted) for accepted in target_accepted_sets]
    return _exact_full_roll_hit_prob(prefix_pool, suffix_pool, target_specs, prefix_forced, suffix_forced)


def exact_joint_hit_prob(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    prefix_accepted_sets: list[set[str]],
    suffix_accepted_sets: list[set[str]],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
) -> float:
    """Exact (not simulated) version of monte_carlo_joint_hit_prob — every
    target on BOTH sides must land on the same single reroll."""
    target_specs = [("prefix", a) for a in prefix_accepted_sets] + [
        ("suffix", a) for a in suffix_accepted_sets
    ]
    return _exact_full_roll_hit_prob(prefix_pool, suffix_pool, target_specs, prefix_forced, suffix_forced)


def monte_carlo_joint_hit_prob(
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    prefix_accepted_sets: list[set[str]],
    suffix_accepted_sets: list[set[str]],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
    trials: int = DEFAULT_TRIALS,
    seed: int = DEFAULT_SEED,
) -> float:
    """Probability that a SINGLE full-item reroll satisfies every target on
    BOTH sides simultaneously — the real question for "chaos orb until this
    rare is done," since a reroll can't land prefixes on one attempt and
    suffixes on another; it's one action touching the whole item at once.

    `*_forced`: slots already reserved by something deterministic (e.g. a
    required bench-craft-only mod that will occupy one slot on that side
    after this reroll) — reduces how much of the rolled-total budget is
    actually available for random draws on that side, same meaning as
    everywhere else in this module.
    """
    if not prefix_accepted_sets and not suffix_accepted_sets:
        return 1.0
    rng = random.Random(seed)
    hits = 0
    for _ in range(trials):
        landed_prefix, landed_suffix = simulate_full_roll(
            prefix_pool, suffix_pool, rng, prefix_forced, suffix_forced
        )
        lp, ls = set(landed_prefix), set(landed_suffix)
        if all(lp & accepted for accepted in prefix_accepted_sets) and all(
            ls & accepted for accepted in suffix_accepted_sets
        ):
            hits += 1
    return hits / trials
