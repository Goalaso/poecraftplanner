"""Fossil crafting mechanics — reweighting the roll pool by whatever
fossils are socketed together, and searching for the cheapest
fossil+resonator combination that hits a set of required mods.

Standalone from the archetype/pipeline layer
(app/archetypes/fossil_combo.py) so it can be exercised directly via
scripts/fossil_calculator.py for sanity-checking before being wired into
the planner — both share this exact code, so there's no risk of the two
drifting apart after the calculator's been hand-verified.

Cross-checked against TWO independent sources on a real wand case
(Driftwood Wand, ilvl 86, Aberrant+Lucent+Shuddering+Faceted socketed):
this module's own Monte Carlo simulator, and poedb.tw's separate fossil
weight calculator. Both agree with this module's pool weights almost
exactly (baseline no-fossil prefix total: this module and poedb.tw both
79,466; reweighted: 63,784 vs poedb's 63,984 prefix, 88,792 vs poedb's
57,792+31,000-injected suffix). Craft of Exile's own calculator was
ALSO checked and found LESS reliable as a ground truth than initially
assumed: its baseline (no-fossil) prefix total for the same wand
(64,982) is fully explained by it silently halving every "attack"-tagged
mod's weight (79,466 total minus half of the 28,960 "attack"-tagged
portion = 64,986, matching Craft of Exile's 64,982 almost exactly) — a
rule neither RePoE's raw data nor poedb.tw's independently-implemented
calculator applies. So: trust this module's and poedb.tw's numbers over
Craft of Exile's for absolute weight comparisons; Craft of Exile is
still useful for probability/expected-attempts sanity (a different,
higher-level question) but its per-mod weight display has at least this
one confirmed, unexplained discrepancy.

Mechanics (poewiki "Fossil" page mechanics section, cross-checked
against RePoE's fossils.json — e.g. Scorched's fire weight of 1000
matches the wiki's "Fire x10", Prismatic's elemental weight of 600
matches "x6", Aetheric/Serrated's non-zero negative weight of 15
matches their "x0.15" fewer-multiplier):

- Each fossil's positive_mod_weights/negative_mod_weights entries
  ({"tag": ..., "weight": N}) give a multiplier of N/100 to the spawn
  weight of any pool mod carrying that tag in its own `implicit_tags`.
  A negative entry with weight 0 is an absolute block, not a reduction
  (the rare non-zero case, e.g. Aetheric/Serrated, is a "fewer" bonus).
- Multiple "more" (positive) bonuses from different fossils applying to
  the same mod stack ADDITIVELY as percentage increases (`1 +
  sum(mult_i - 1)`); "more" and "fewer" combine MULTIPLICATIVELY with
  each other. Each fossil counts once per mod even if several of its own
  tags match.
- Opulent Fossil's "no tagless modifiers" block isn't tag-based at all —
  it blocks any mod with an empty `implicit_tags` list. RePoE represents
  this fossil with an empty negative_mod_weights, so it needs a small
  dedicated rule rather than the generic tag-intersection check. Real
  mods do have zero tags (e.g. body armour's Stun/Block Recovery and
  Reduced Attribute Requirements suffixes), so this is enforced, not
  skipped.
- Sanctified Fossil is untagged — it applies `1 + 0.01 * (mod's own
  required_level - 40)` to *every* mod unconditionally (never blocks
  anything). Unlike the tag-based fossils' positive_mod_weights entries,
  this does NOT join their additive "more" pool — it's a standalone
  multiplicative factor on top of the combined tag-based result (same
  spirit as how "more" and "fewer" already multiply with each other in
  the general rule). Confirmed empirically: modeling it as another
  additive term made Dense+Sanctified(+Shuddering) land 2-5x off from
  Craft of Exile's own calculator; modeling it as multiplicative brought
  every case (including plain Dense alone, unaffected either way) to a
  consistent ~10-20% margin, matching this module's other known
  approximations rather than standing out. Its `rolls_lucky` flag (roll
  each numeric value twice, keep the better) affects which *value* lands
  within a mod's range, not which *mod* lands, so it's irrelevant to
  this module's weight-based search and isn't modeled.

- Faceted Fossil has a completely normal positive_mod_weights entry
  ("gem" x10) — it only got excluded by the blanket special-mechanic
  filter because it ALSO has an `added_mods` list (3 domain="delve"
  suffix mods — "+1 to Level of Socketed <Attribute> Gems" — that
  aren't normally in the reroll pool at all, since exclusive-domain mods
  are kept out of it, same as unveiled/mercenary/etc., but ARE rollable
  on ordinary bases including wands while Faceted is socketed —
  confirmed directly). Its plain "gem" x10 boost IS modeled, and matters
  a lot in practice: a target mod that's itself "gem"-tagged (e.g. "+1
  to Level of all Spell Skill Gems") gets Faceted's boost stacking
  ADDITIVELY with any other tag match rather than needing something else
  entirely — confirmed against Craft of Exile, whose top combos for a
  real wand gem-level case all used Faceted. `added_mods` are injected
  into the correct side's pool (weighted the normal way via
  `effective_spawn_weight` against the base's own tags) and go through
  the SAME reweighting as everything else — they carry "gem" too, so
  Faceted's own boost applies to them as well, which is the mechanically
  consistent reading of "boosts gem-tagged weight" (tested against the
  alternative — exempting them from reweighting — which is both less
  principled and didn't track Craft of Exile any better).

  This module's resulting pool weight TOTALS are independently confirmed
  correct on a real wand cross-check (Aberrant+Lucent+Shuddering+Faceted
  socketed): poedb.tw's own fossil weight calculator gives 63,984
  prefix / 57,792 suffix (before the 31,000 of injected Delve weight),
  matching this module's 63,784 / 88,792 (= 57,792 + 31,000) almost
  exactly — and per-tag-category mod COUNTS (not just totals) match
  Craft of Exile exactly too, including which groups get fully blocked
  (Lightning/Mana/Speed) and the exact injected-weight total.

  Two real, cross-cutting bugs (not specific to fossils) were found and
  fixed while chasing a large gap in expected ATTEMPTS on this same
  case:
  1. `repoe_data.effective_spawn_weight` now reads `generation_weights`,
     a second per-mod weighting layer RePoE exports that was previously
     ignored entirely. This is the actual data backing "Sceptres,
     Staves, Rune Daggers and Wands now roll Attack Modifiers less
     often" (official version history) — no hardcoded rule needed once
     this field is read the same way `spawn_weights` already is.
  2. `repoe_data.build_index`'s `base_items_by_name` was silently
     resolving 165 base item names (including "Driftwood Wand") to a
     leftover PoE-Royale-mode duplicate sharing the same display name
     but missing tags like `wand_can_roll_caster_modifiers` — a
     plain "last id wins" bug affecting every archetype's pool
     construction for any of those 165 names, not just fossils.

  Together these closed the wand case from ~2.3x off (1097 expected
  attempts vs Craft of Exile's 480) to ~1.5x (716.3). The body armour
  Energy Shield case (no attack-tagged competitors in its pool, so
  unaffected by bug #1 either way) already tracked Craft of Exile
  closely (~3%) before any of this — consistent with these two bugs
  being real and exactly what was missing on this wand case specifically.

  The remaining ~1.5x gap is NOT resolved by disabling added_mods
  injection, even though that alone gets closer (511.9 attempts, ~1.07x)
  — Craft of Exile's own weight table already includes the injected
  mods (confirmed: 31,000 exactly), so their own probability engine
  almost certainly accounts for them too, and disabling injection here
  would just be matching Craft of Exile's number by *not* matching what
  Craft of Exile is actually doing. The better-supported explanation:
  injecting ~31,000 more suffix weight pushes the raw prefix/suffix
  weight ratio to 0.449 (prefix-minority) vs 0.571 without it — and this
  is exactly the kind of skew that would most expose the pre-existing,
  already-documented `craft_sim.py` "true prefix ratio" gap (from an
  unrelated case, Craft of Exile's own dump showing it uses 0.6687
  instead of the raw 0.4316 combined-pool-weight ratio for the
  prefix/suffix split — see that module's docstring). A larger raw
  suffix skew means the raw ratio sits further from whatever adjusted
  ratio Craft of Exile actually uses, which would show up as exactly
  this pattern: bigger gap when injection makes the pool more
  suffix-heavy, smaller gap when it doesn't. This is left as an open
  problem in `craft_sim.py`, not one specific to this module.

Of the 25 tradeable fossils, 6 have real special mechanics not
representable here at all (Tangled adds random extra mods with a
randomized tag each use, Bloodstained/Hollow restrict item types or
force sockets, Glyphic/Tangled add corruption, Gilded only affects sell
price) — excluded via `_is_simple_fossil` below, same as
harvest/bench_multimod_finish are deferred elsewhere in this codebase.
Sanctified and Faceted are the two exceptions handled specially (see
above) rather than excluded, since both turned out to matter a lot for
real cases — confirmed each time by comparing against Craft of Exile's
own fossil calculator.

`candidate_fossils` tries every supported, priced, non-self-blocking
fossil — not just ones whose *positive* tag matches a required mod. A
fossil that only *blocks* a tag can still help indirectly by removing a
competing mod from the pool (e.g. Shuddering Fossil, whose positive tag
is "speed" and thus irrelevant to an Energy Shield target, still helps
by blocking "mana" and thereby removing the competing
LocalBaseEnergyShieldAndMana prefix from contention) — also confirmed
against Craft of Exile, whose top combo for a real Energy Shield case
included exactly this. With only 18 supported fossils total, trying
every one (rather than pre-filtering by tag relevance) keeps the search
complete without being expensive — combos up to size 4 is ~4,000, all
cheap dict/set operations.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass

from app.craft_sim import AFFIX_COUNT_DISTRIBUTION, exact_joint_hit_prob
from app.currency import RESONATOR_ID_BY_SOCKETS, cost_to_chaos, price_repoe_id
from app.pool import PoolEntry, expected_attempts
from app.repoe_data import RepoeIndex, effective_spawn_weight

MAX_RESONATOR_SOCKETS = max(RESONATOR_ID_BY_SOCKETS)

INJECT_ADDED_MODS = True
"""Whether Faceted Fossil's added_mods get injected into the roll pool —
see _inject_added_mods' docstring."""

_SPECIAL_MECHANIC_FIELDS = (
    "added_mods",
    "allowed_tags",
    "forbidden_tags",
    "forced_mods",
    "corrupted_essence_chance",
    "rolls_lucky",
    "sell_price_mods",
)

OPULENT_FOSSIL_NAME = "Opulent Fossil"
SANCTIFIED_FOSSIL_NAME = "Sanctified Fossil"
SANCTIFIED_REQUIRED_LEVEL_PIVOT = 40
"""Sanctified Fossil's multiplier is 1 at this required_level, "more"
above it and "fewer" below it — see module docstring."""


def _is_simple_fossil(fossil: dict) -> bool:
    """True for a fossil whose only effect is the positive/negative
    weight-multiplier model above — see module docstring for the 7
    tradeable fossils this excludes (Sanctified is handled separately,
    not excluded — see _is_sanctified/_is_supported_fossil) and why."""
    if any(fossil.get(k) for k in _SPECIAL_MECHANIC_FIELDS):
        return False
    return bool(fossil.get("positive_mod_weights") or fossil.get("negative_mod_weights"))


def _is_sanctified(fossil: dict) -> bool:
    return fossil.get("name") == SANCTIFIED_FOSSIL_NAME


FACETED_FOSSIL_NAME = "Faceted Fossil"


def _is_faceted(fossil: dict) -> bool:
    return fossil.get("name") == FACETED_FOSSIL_NAME


def _is_supported_fossil(fossil: dict) -> bool:
    return _is_simple_fossil(fossil) or _is_sanctified(fossil) or _is_faceted(fossil)


FORCED_MOD_FOSSILS = ("Hollow Fossil",)
"""Fossils modelled as ESSENCE-LIKE FORCERS rather than weight modifiers.

Hollow Fossil has no `positive_mod_weights`/`negative_mod_weights` at
all: its entire effect is to put "Has 1 Abyssal Socket" on the item.
That is an essence's mechanic — one guaranteed modifier, the rest of the
item rolled normally — with one difference that matters for pricing: an
essence IS the reroll currency and excludes every other, while a fossil
shares a resonator, so Hollow stacks with the ordinary weight-shifting
fossils instead of ruling them out.

So it is modelled as a slot that is guaranteed rather than rolled: the
forced mod never enters the pool (it has no weight to compete with), it
occupies one of the side's three slots via the caller's `*_forced` count,
and the fossil's price is paid on every reroll like any other fossil in
the resonator.

Named explicitly rather than inferred from "has forced_mods", because
Tangled Fossil also carries an injected-mod list and that list is the
pre-3.10 Vaal set it no longer grants."""


def fossil_applies_to_base(fossil: dict, base_tags: set[str]) -> bool:
    """Whether a fossil can be used on this base at all.

    `allowed_tags`/`forbidden_tags` are ITEM-type restrictions, not mod
    filters -- Hollow lists weapon/helmet/boots/gloves/body_armour (the
    things that can hold a socket) and Bloodstained forbids the heist
    item types. An empty `allowed_tags` means "no restriction", which is
    why it is checked for truthiness rather than membership."""
    allowed = fossil.get("allowed_tags") or []
    if allowed and not (base_tags & set(allowed)):
        return False
    forbidden = fossil.get("forbidden_tags") or []
    return not (base_tags & set(forbidden))


def forcing_fossil_for_mod(
    index: RepoeIndex, mod_id: str, base_tags: set[str]
) -> tuple[str, dict] | None:
    """The fossil that would force `mod_id` onto this base, if any."""
    for fossil_id, fossil in index.fossils.items():
        if fossil.get("name") not in FORCED_MOD_FOSSILS:
            continue
        if mod_id not in (fossil.get("forced_mods") or []):
            continue
        if not fossil_applies_to_base(fossil, base_tags):
            continue
        return fossil_id, fossil
    return None


FRACTURING_FOSSIL_NAME = "Fractured Fossil"
"""Rolls the item, then fractures ONE of its modifiers at random.

RePoE records no mechanical fields for it at all -- no weights, no tags,
just the description -- so like Hollow it is modelled here by name rather
than derived, and it is invisible to `_is_simple_fossil`.

It is what makes fracturing a fossil-only modifier affordable. The generic
way to obtain a fractured mod is a Fracturing Orb, priced at four of them
because the orb also picks at random out of a 4-modifier item. A Fractured
Fossil costs a fraction of one orb and rerolls the item at the same time,
so the same random pick is repeated far more cheaply -- but only when
something else in the resonator makes the wanted modifier land in the
first place, which is exactly the case for a fossil that FORCES one.
"""


def fracture_pick_probability(hit_prob_by_total: dict[int, float] | None = None) -> float:
    """Exact probability that the Fractured Fossil's random pick lands on
    the modifier we want.

    A rare rolls 4, 5 or 6 modifiers (AFFIX_COUNT_DISTRIBUTION), the
    fracture picks uniformly among them, and a forced modifier is one of
    that count -- the same accounting `exact_joint_hit_prob` uses when it
    subtracts `*_forced` from the total. So for a GUARANTEED modifier the
    answer is the expectation of 1/N:

        (2/3)(1/4) + (1/4)(1/5) + (1/12)(1/6) = 0.230556  ->  4.34 tries

    Fewer modifiers is better, which is why this is worth doing with a
    forcing fossil and not much else. `hit_prob_by_total` generalises it
    to a modifier that is merely LIKELY rather than guaranteed (Faceted's
    gem levels, say): pass P(target landed | N) per total and the two
    dependent events are combined term by term, which is exact because
    within a fixed N the pick is independent of which modifiers landed.
    """
    return sum(
        p_total
        * (1.0 if hit_prob_by_total is None else hit_prob_by_total.get(total, 0.0))
        / total
        for total, p_total in AFFIX_COUNT_DISTRIBUTION.items()
    )


@dataclass
class FossilFractureResult:
    """A priced route to an item that ALREADY has one modifier fractured."""
    fossil_ids: list[str]
    fossil_names: list[str]
    resonator_id: str
    probability: float
    expected_attempts: float
    per_attempt_cost_chaos: float
    total_cost_chaos: float
    unpriced: list[str]


def fossil_fracture_acquisition(
    index: RepoeIndex,
    base_tags: set[str],
    mod_id: str,
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> FossilFractureResult | None:
    """Price fracturing `mod_id` onto a base with a Fractured Fossil,
    using the fossil that forces it so that every roll carries it.

    Returns None when nothing forces this modifier on this base, or when
    either fossil has no market price -- an unpriced route would read as
    free and win every comparison it entered.
    """
    forcing = forcing_fossil_for_mod(index, mod_id, base_tags)
    if forcing is None:
        return None
    forcing_id, forcing_fossil = forcing
    fracturing = next(
        ((fid, f) for fid, f in index.fossils.items()
         if f.get("name") == FRACTURING_FOSSIL_NAME),
        None,
    )
    if fracturing is None:
        return None
    fracturing_id, fracturing_fossil = fracturing
    if not fossil_applies_to_base(fracturing_fossil, base_tags):
        return None

    probability = fracture_pick_probability()
    if probability <= 0:
        return None
    attempts = expected_attempts(probability)
    resonator_id = RESONATOR_ID_BY_SOCKETS[2]
    per_attempt_cost, unpriced = cost_to_chaos(
        {resonator_id: 1, forcing_id: 1, fracturing_id: 1}, rates, currency_names
    )
    if unpriced:
        return None
    return FossilFractureResult(
        fossil_ids=[forcing_id, fracturing_id],
        fossil_names=[forcing_fossil.get("name", forcing_id),
                      fracturing_fossil.get("name", fracturing_id)],
        resonator_id=resonator_id,
        probability=probability,
        expected_attempts=attempts,
        per_attempt_cost_chaos=per_attempt_cost,
        total_cost_chaos=attempts * per_attempt_cost,
        unpriced=unpriced,
    )


def craftable_injected_mod_ids(index: RepoeIndex) -> frozenset[str]:
    """Mods a fossil puts on an item that `search` can actually aim at:
    the added_mods of a fossil the weight model supports (Faceted's three
    gem-level mods), plus the forced_mods of a fossil modelled as a forcer
    (Hollow's Abyssal Socket). Tangled's legacy list qualifies under
    neither. Callers use this to refuse an unreachable target up front
    instead of returning "no pipelines found", which would read as "too
    expensive" rather than "not modelled".
    """
    return frozenset(
        mod_id
        for fossil in index.fossils.values()
        if _is_supported_fossil(fossil)
        for mod_id in (fossil.get("added_mods") or [])
    ) | frozenset(
        mod_id
        for fossil in index.fossils.values()
        if fossil.get("name") in FORCED_MOD_FOSSILS
        for mod_id in (fossil.get("forced_mods") or [])
    )


def _sanctified_multiplier(required_level: int) -> float:
    return 1 + 0.01 * (required_level - SANCTIFIED_REQUIRED_LEVEL_PIVOT)


def _blocks_tagless(fossil: dict) -> bool:
    return fossil.get("name") == OPULENT_FOSSIL_NAME


_FOSSIL_EFFECT_CACHE: dict[int, tuple[dict[str, float], dict[str, float], set[str]]] = {}


def _fossil_effect(fossil: dict) -> tuple[dict[str, float], dict[str, float], set[str]]:
    """One fossil's raw positive_mod_weights/negative_mod_weights split
    into (more: tag->multiplier, fewer: tag->multiplier, blocked: tags).

    Cached globally by `id(fossil)` — safe for the whole server process
    lifetime, not just one request: `fossil` always comes from
    `index.fossils.values()`, built once from static RePoE data at
    server startup and never mutated afterward, so the same ~18-70
    fossil dict objects (not thousands) recur across every combo of
    every `plan()` call. Profiled as a real hotspot: 3.4M calls
    re-parsing the SAME handful of dicts from scratch, ~6.6s of pure
    waste on one request alone."""
    key = id(fossil)
    cached = _FOSSIL_EFFECT_CACHE.get(key)
    if cached is not None:
        return cached
    more = {e["tag"]: e["weight"] / 100 for e in fossil.get("positive_mod_weights", [])}
    fewer: dict[str, float] = {}
    blocked: set[str] = set()
    for e in fossil.get("negative_mod_weights", []):
        if e["weight"] == 0:
            blocked.add(e["tag"])
        else:
            fewer[e["tag"]] = e["weight"] / 100
    result = (more, fewer, blocked)
    _FOSSIL_EFFECT_CACHE[key] = result
    return result


def combo_multiplier(
    mod_tags: set[str], required_level: int, fossils: list[dict]
) -> float | None:
    """The net spawn-weight multiplier `fossils` (socketed together)
    apply to a mod carrying `mod_tags` with the given `required_level` —
    None if any of them blocks it outright (a tag block, or Opulent's
    tagless block). Sanctified's required_level-based factor multiplies
    on top of the tag-based more/fewer result rather than joining the
    additive "more" pool — see module docstring for why."""
    more_total = 0.0
    fewer_total = 1.0
    sanctified_total = 1.0
    any_more = False
    for f in fossils:
        if _is_sanctified(f):
            sanctified_total *= _sanctified_multiplier(required_level)
            continue
        if not mod_tags and _blocks_tagless(f):
            return None
        more, fewer, blocked = _fossil_effect(f)
        if mod_tags & blocked:
            return None
        matching_more = [more[t] for t in mod_tags if t in more]
        if matching_more:
            more_total += max(matching_more)
            any_more = True
        matching_fewer = [fewer[t] for t in mod_tags if t in fewer]
        if matching_fewer:
            fewer_total *= max(matching_fewer)
    if not any_more:
        more_total = 1.0
    return more_total * fewer_total * sanctified_total


def _inject_added_mods(
    index: RepoeIndex,
    pool: list[PoolEntry],
    fossils: list[dict],
    base_tags: set[str],
    generation_type: str,
) -> list[PoolEntry]:
    """Faceted Fossil's `added_mods` (see module docstring) — normally-
    excluded exclusive-domain mods that become ordinary extra candidates
    on `generation_type`'s pool while it's socketed, weighted the normal
    way against `base_tags` via `effective_spawn_weight` (confirmed
    directly: these ARE rollable on ordinary bases, including wands,
    while Faceted is socketed — RePoE's own per-base spawn_weights for
    them are real, not stale).

    Injected entries go through the SAME reweighting as everything else
    in `reweight_pool` (they carry "gem", so Faceted's own boost applies
    to them too) — the mechanically consistent reading, and also the
    one that tracked Craft of Exile at least as well as the alternative
    (exempting them from reweighting) in a direct comparison, so there
    was no reason to special-case them out of it.

    Left as a real, open gap: even with this modeled, a wand cross-check
    (2 "gem"-tagged prefix targets, Aberrant+Faceted+Lucent+Shuddering
    socketed) still lands at roughly 2x Craft of Exile's reported
    expected attempts (1097 with injection vs their 480; 827.7 without
    injection at all, so injection isn't what's closing this gap either
    way). INJECT_ADDED_MODS exists as a quick way to switch it off again
    if that turns out to matter more than modeling error elsewhere once
    this gap is better understood.
    """
    if not INJECT_ADDED_MODS:
        return pool
    added_ids = {mid for f in fossils for mid in f.get("added_mods", [])}
    if not added_ids:
        return pool
    existing_ids = {e.mod_id for e in pool}
    extra: list[PoolEntry] = []
    for mod_id in added_ids:
        if mod_id in existing_ids:
            continue
        mod = index.mods.get(mod_id)
        if mod is None or mod.get("generation_type") != generation_type:
            continue
        weight = effective_spawn_weight(mod, base_tags)
        if weight <= 0:
            continue
        extra.append(
            PoolEntry(
                mod_id=mod_id,
                name=mod.get("name", ""),
                text=mod.get("text", ""),
                type=mod.get("type", ""),
                groups=mod.get("groups", []),
                weight=weight,
            )
        )
    return pool + extra if extra else pool


def reweight_pool(
    index: RepoeIndex,
    pool: list[PoolEntry],
    fossils: list[dict],
    base_tags: set[str],
    generation_type: str,
    cache: dict[tuple, list[PoolEntry]] | None = None,
) -> list[PoolEntry]:
    """The pool as it looks after rerolling with `fossils` socketed
    together — every entry's weight adjusted by combo_multiplier(),
    blocked/zero-weight entries dropped (mirrors pool.build_pool()'s own
    `weight <= 0: continue`). `groups` is preserved unchanged, so
    try_fracture()/pool_after_exclusion() keep working on the result
    unmodified. `base_tags`/`generation_type` (this pool's own side,
    "prefix" or "suffix") are only used for Faceted's added_mods
    injection — every other fossil ignores them.

    `cache`, when given, memoizes by (pool identity, fossil-combo
    identity, generation_type) — safe ONLY within a single top-level
    `plan()` call, where the exact same `pool` list object and the exact
    same `index.fossils` dict values (hence identical fossil dict object
    identities) can legitimately recur across multiple archetype
    candidates. Found to be real, measured redundant work via profiling:
    `planner.py`'s foundation loop searches the SAME side's pool with the
    SAME candidate fossil combinations once per "paired with
    eldritch_block_exalt" vs "paired with a fracture-lock" variant, and
    `reweight_pool` was redoing the full per-entry reweight from scratch
    both times. `None` (the default) disables caching entirely, so
    `scripts/fossil_calculator.py` and any other direct caller are
    unaffected."""
    if not fossils:
        return pool
    key = None
    if cache is not None:
        key = (id(pool), tuple(sorted(id(f) for f in fossils)), generation_type)
        cached = cache.get(key)
        if cached is not None:
            return cached
    working = _inject_added_mods(index, pool, fossils, base_tags, generation_type)
    result: list[PoolEntry] = []
    for e in working:
        mod = index.mods.get(e.mod_id, {})
        tags = set(mod.get("implicit_tags") or [])
        required_level = mod.get("required_level", 0)
        mult = combo_multiplier(tags, required_level, fossils)
        if mult is None:
            continue
        new_weight = round(e.weight * mult)
        if new_weight <= 0:
            continue
        # Direct construction instead of dataclasses.replace(e, ...) --
        # functionally identical here (PoolEntry has no __post_init__/
        # validation to preserve) but measurably cheaper per call:
        # dataclasses.replace() re-invokes __init__ via a generic
        # field-introspection path, while this skips straight to it.
        # Called once per surviving pool entry per fossil combo (854k+
        # times on a real request) — a real, measured hotspot.
        result.append(PoolEntry(
            mod_id=e.mod_id, name=e.name, text=e.text, type=e.type,
            groups=e.groups, weight=new_weight,
        ))
    if cache is not None:
        cache[key] = result
    return result


def candidate_fossils(
    index: RepoeIndex,
    rates: dict[str, float],
    currency_names: dict[str, str],
    required_tags_per_mod: list[set[str]],
) -> list[tuple[str, dict]]:
    """Supported, tradeable fossils worth trying given a set of required
    mods' own tag sets (one entry per required mod, so a per-mod block
    check is possible — e.g. Opulent is excluded whenever *any* required
    mod is itself tagless, even if others aren't). A fossil qualifies iff
    it (a) has a resolvable market price — this is what actually filters
    fossils.json's ~445 entries down to the real tradeable ones, since
    most of the rest are unreleased/hidden variants with no price data
    and would otherwise look spuriously free — and (b) doesn't block any
    required mod. Deliberately NOT filtered by whether a fossil's
    *positive* tag overlaps the required mods — a fossil that only
    blocks an irrelevant tag can still help by removing a competing mod
    from the pool (see module docstring's Shuddering/mana example), and
    Sanctified has no tags to match on at all. Only 18 fossils are
    supported in total, so trying all of them is cheap."""
    candidates: list[tuple[str, dict]] = []
    for fid, f in index.fossils.items():
        if not _is_supported_fossil(f):
            continue
        if price_repoe_id(rates, currency_names, fid) is None:
            continue
        _more, _fewer, blocked = _fossil_effect(f)
        blocks_any_required = any(
            (not tags and _blocks_tagless(f)) or (tags & blocked)
            for tags in required_tags_per_mod
        )
        if blocks_any_required:
            continue
        candidates.append((fid, f))
    return candidates


@dataclass
class FossilComboResult:
    fossil_ids: list[str]
    fossil_names: list[str]
    resonator_id: str
    probability: float
    expected_attempts: float
    per_attempt_cost_chaos: float
    total_cost_chaos: float
    unpriced: list[str]


def search(
    index: RepoeIndex,
    base_tags: set[str],
    prefix_pool: list[PoolEntry],
    suffix_pool: list[PoolEntry],
    prefix_accepted: list[set[str]],
    suffix_accepted: list[set[str]],
    required_tags_per_mod: list[set[str]],
    rates: dict[str, float],
    currency_names: dict[str, str],
    prefix_forced: int = 0,
    suffix_forced: int = 0,
    reweight_cache: dict[tuple, list[PoolEntry]] | None = None,
    forced_fossil_id: str | None = None,
) -> list[FossilComboResult]:
    """Every viable fossil combination (distinct simple fossils, sized to
    fit a 1-4 socket resonator) that can hit every target in
    `prefix_accepted`/`suffix_accepted` simultaneously on the same
    reroll, cheapest first — not just the best one, since a sanity-check
    calculator wants a ranked list the same way Craft of Exile shows one.

    `prefix_accepted`/`suffix_accepted` may leave one side empty (no
    requirements there) — `craft_sim.exact_joint_hit_prob` already
    degenerates cleanly to a single-side computation in that case, so no
    special-casing is needed here. `required_tags_per_mod` only decides
    which fossils are worth trying (candidate_fossils); the actual
    probability always comes from the real accepted-id sets, same as
    everywhere else in this codebase. `base_tags` is only used for
    Faceted's added_mods injection (see reweight_pool).

    `forced_fossil_id` pins one fossil into EVERY combination instead of
    letting the search choose it -- Hollow Fossil, socketed for the
    modifier it forces (see FORCED_MOD_FOSSILS). It costs a socket and
    its price on every attempt, so the free choice shrinks to the
    remaining sockets; the mod it guarantees is the CALLER's business,
    expressed by dropping that target from the accepted sets and raising
    the matching `*_forced` count, exactly as a fracture is handled.

    `reweight_cache`, when given, is passed straight through to every
    `reweight_pool` call — see that function's own docstring. Building
    one shared cache per top-level `plan()` call and passing it into
    every `fossil_combo.run()` invocation avoids redoing the SAME side's
    reweighting from scratch across archetype candidates that happen to
    search the identical (pool, fossil-combo) pairs.
    """
    # Fossils can only reweight a mod that's ALREADY a candidate entry in
    # the pool, or (Faceted Fossil only) inject its own specific
    # added_mods — they can never conjure weight for anything else (e.g.
    # an essence-only mod, which build_pool never includes at all, since
    # it has no real spawn/generation weight to reroll for). If any
    # required accepted-set has no representative in either, NO
    # combination in the exhaustive search below could ever help it, so
    # skip straight to an empty result instead of burning through
    # thousands of guaranteed-failing combinations first — a real,
    # measured cost (profiled: an essence-only target on one side made an
    # entire fossil_combo.run() call — the single most expensive
    # archetype in the whole planner — pure waste, ~44s for nothing).
    injectable_ids: dict[str, set[str]] = {"prefix": set(), "suffix": set()}
    for f in index.fossils.values():
        for mid in f.get("added_mods") or []:
            gen_type = (index.mods.get(mid) or {}).get("generation_type")
            if gen_type in injectable_ids:
                injectable_ids[gen_type].add(mid)
    reachable_prefix = {e.mod_id for e in prefix_pool} | injectable_ids["prefix"]
    reachable_suffix = {e.mod_id for e in suffix_pool} | injectable_ids["suffix"]
    if any(not (accepted & reachable_prefix) for accepted in prefix_accepted):
        return []
    if any(not (accepted & reachable_suffix) for accepted in suffix_accepted):
        return []

    candidates = candidate_fossils(index, rates, currency_names, required_tags_per_mod)
    forced_fossil = index.fossils.get(forced_fossil_id) if forced_fossil_id else None
    if forced_fossil_id is not None and forced_fossil is None:
        return []
    # A pinned fossil takes a socket, so the free choice has one fewer to
    # fill; it also makes the empty free combination legal, since Hollow
    # alone in a 1-socket resonator is a real (and often the cheapest)
    # craft.
    pinned = 1 if forced_fossil is not None else 0
    results: list[FossilComboResult] = []
    max_size = min(MAX_RESONATOR_SOCKETS - pinned, len(candidates))
    for size in range(1 - pinned, max_size + 1):
        for combo in itertools.combinations(candidates, size):
            fossil_ids = [fid for fid, _ in combo]
            fossils = [f for _, f in combo]
            if forced_fossil is not None:
                fossil_ids = [forced_fossil_id] + fossil_ids
                fossils = [forced_fossil] + fossils
            r_prefix_pool = reweight_pool(index, prefix_pool, fossils, base_tags, "prefix", cache=reweight_cache)
            r_suffix_pool = reweight_pool(index, suffix_pool, fossils, base_tags, "suffix", cache=reweight_cache)
            p = exact_joint_hit_prob(
                r_prefix_pool,
                r_suffix_pool,
                prefix_accepted,
                suffix_accepted,
                prefix_forced=prefix_forced,
                suffix_forced=suffix_forced,
            )
            if p <= 0:
                continue
            attempts = expected_attempts(p)
            resonator_id = RESONATOR_ID_BY_SOCKETS[size + pinned]
            cost_map: dict[str, float] = {resonator_id: 1}
            for fid in fossil_ids:
                cost_map[fid] = cost_map.get(fid, 0) + 1
            per_attempt_cost, unpriced = cost_to_chaos(cost_map, rates, currency_names)
            results.append(
                FossilComboResult(
                    fossil_ids=fossil_ids,
                    fossil_names=[
                        f.get("name", fid) for fid, f in zip(fossil_ids, fossils)
                    ],
                    resonator_id=resonator_id,
                    probability=p,
                    expected_attempts=attempts,
                    per_attempt_cost_chaos=per_attempt_cost,
                    total_cost_chaos=attempts * per_attempt_cost,
                    unpriced=unpriced,
                )
            )
    results.sort(key=lambda r: r.total_cost_chaos)
    return results
