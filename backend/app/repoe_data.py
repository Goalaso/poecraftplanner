"""Loads RePoE data files and builds the indices described in
ALGORITHM_PLAN.md §1.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.influence import influence_tag, is_influence_mod

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "repoe"

# ALGORITHM_PLAN.md §0: the normal weighted-roll pool is exactly
# domain == "item" AND generation_type in {"prefix", "suffix"} AND not
# is_essence_only, plus nonzero spawn_weight for one of the base's tags
# (checked later, per-base). This excludes uniques/implicits, Hellscape,
# eldritch implicits, bench-craftable ("crafted" domain) mods, and ~30
# other league-mechanic-specific generation_types, all without guessing
# at naming conventions.
NORMAL_GENERATION_TYPES = {"prefix", "suffix"}

# Residual gap (documented in ALGORITHM_PLAN.md §0): a handful of mods
# from defunct one-off game modes (e.g. PoE Royale) keep normal-looking
# domain/generation_type/weight with no clean field to exclude them by.
# Denylist by id substring as they're found; not a general solution.
NON_NORMAL_ID_SUBSTRINGS = ("Royale",)

# A base item's own implicit can forbid whole categories of random
# modifier outright (e.g. the 3 Kinetic-line wands' "Cannot roll Caster
# Modifiers", the 5 Breachlord unique rings' "Cannot roll Modifiers of
# Non-X Damage Types") -- found via a real user report about Blasting
# Wand, then confirmed via a full scan of every mod whose own text
# starts with "Cannot roll" and cross-referencing which base items
# actually carry one as an implicit (exactly these 8: Somatic/Blasting/
# Kinetic Wand share KineticWandImplicit; the 5 Breachlord rings each
# carry their own single-element one).
#
# Crucially, this is NOT expressed anywhere in spawn_weights/
# generation_weights at all -- confirmed directly: a real caster mod
# (SpellDamageOnWeapon1) still computes a nonzero effective_spawn_weight
# on Blasting Wand today (weight 1500, via the ordinary "wand" tag it
# still carries) with nothing in this codebase to stop it. The
# `wand_can_roll_caster_modifiers` tag mentioned elsewhere in this file
# is a red herring for this specific restriction -- it gates the
# UNRELATED "Attack mods roll at reduced weight on wands/staves/etc."
# generation_weights penalty (see effective_spawn_weight's own
# docstring), not caster-modifier eligibility; normal wands (Prophecy,
# Profane, ...) carry it too and can still roll caster mods fine.
#
# Scope: only applied to the normal domain=="item" random-roll pool
# (tier_ladder/build_pool), matching what these implicits' own text
# actually says ("cannot ROLL") -- essence-forcing and fossil-injected
# exclusive-domain mods are separate mechanisms this doesn't touch,
# since it isn't independently confirmed whether either bypasses this
# restriction the way plain random rolling clearly cannot.
_CANNOT_ROLL_IMPLICIT_EXCLUDED_TAGS: dict[str, frozenset[str]] = {
    "KineticWandImplicit": frozenset({"caster"}),
    "TulBreachRingImplicit": frozenset({"fire", "lightning", "chaos", "physical"}),
    "XophBreachRingImplicit": frozenset({"cold", "lightning", "chaos", "physical"}),
    "EshBreachRingImplicit": frozenset({"fire", "cold", "chaos", "physical"}),
    "UulNetolBreachRingImplicit": frozenset({"fire", "cold", "lightning", "chaos"}),
    "ChayulaBreachRingImplicit": frozenset({"fire", "cold", "lightning", "physical"}),
}


def _excluded_mod_tags_for_base(item: dict) -> frozenset[str]:
    excluded: set[str] = set()
    for implicit_id in item.get("implicits") or []:
        excluded |= _CANNOT_ROLL_IMPLICIT_EXCLUDED_TAGS.get(implicit_id, frozenset())
    return frozenset(excluded)

# Every `domain` value (besides "item", the reroll+essence pool, and
# "crafted", handled separately via crafting_bench_options.json) that
# actually produces prefix/suffix mods, per a full scan of mods.json. Each
# still uses the same eligibility mechanism as the reroll ladder (real
# per-tag spawn_weights) — they're just never reached by random rolling,
# only by their own mechanic. Harmless to include broadly: a domain whose
# mods only carry weight for tags no gear item has (e.g. "watchstone")
# simply never matches a gear base, so this doesn't produce false
# positives — it just means whatever item type genuinely uses that domain
# resolves correctly when someone pastes one.
EXCLUSIVE_DOMAINS = (
    "unveiled", "delve", "mercenary", "area", "map_relic", "brequel_graft",
    "affliction_jewel", "abyss_jewel", "watchstone", "heist_npc", "heist_area",
    "flask", "affliction_charm", "leaguestone", "misc", "sentinel",
    "sanctum_relic", "atlas", "heist_trinket", "expedition_relic", "monster",
    "templar_relic", "crucible_remnant", "chest", "deepwater_chart", "tincture",
    "veiled", "memory_lines", "ducat_crafted",
)


@dataclass
class RepoeData:
    mods: dict[str, Any]
    essences: dict[str, Any]
    fossils: dict[str, Any]
    bench_options: list[Any]
    base_items: dict[str, Any]
    version: str


def _load_json(name: str) -> Any:
    path = DATA_DIR / name
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found — run `python scripts/fetch_repoe_data.py` "
            "from the repo root first."
        )
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def load() -> RepoeData:
    return RepoeData(
        mods=_load_json("mods.json"),
        essences=_load_json("essences.json"),
        fossils=_load_json("fossils.json"),
        bench_options=_load_json("crafting_bench_options.json"),
        base_items=_load_json("base_items.json"),
        version=(DATA_DIR / "VERSION").read_text().strip(),
    )


@dataclass
class BaseItemInfo:
    name: str
    item_class: str
    tags: set[str]
    excluded_mod_tags: frozenset[str] = frozenset()
    """implicit_tags this base's own implicit(s) forbid from ever rolling
    at all (e.g. the 3 Kinetic-line wands' "Cannot roll Caster
    Modifiers", the 5 Breachlord unique rings' "Cannot roll Modifiers of
    Non-X Damage Types") -- see _CANNOT_ROLL_IMPLICIT_EXCLUDED_TAGS."""


@dataclass
class RepoeIndex:
    mods: dict[str, dict]
    """All mods, keyed by RePoE id, each with an 'id' key added."""

    explicit_mods: dict[str, dict]
    """Every normal prefix/suffix mod (domain == "item", generation_type
    in {"prefix","suffix"}), INCLUDING essence-only ones. This is the pool
    §2 resolves target-mod text against and builds tier ladders from —
    essence-only mods have real, fixed tiers within their family, they're
    just not reachable via random weighted rolling."""

    normal_mods: dict[str, dict]
    """Subset of `explicit_mods` reachable via *random* weighted-roll
    crafting (chaos spam / fossil / exalt-slam pools) — i.e. not
    essence-only. Not yet used by §2; reserved for §3/§4's pool math."""

    exclusive_mods: dict[str, dict[str, dict]]
    """domain -> {mod_id -> mod}, one entry per EXCLUSIVE_DOMAINS value.
    Real, targetable mods — obtained by unveiling/delving/mercenary
    contracts, not random rolling or essence — resolvable but kept out of
    `normal_mods`/`tier_ladder()`'s numbered sequence, same reasoning as
    essence-only mods. See exclusive_tier_ladder()."""

    mods_by_type: dict[str, list[str]]
    """type family -> mod ids (explicit_mods + every exclusive_mods
    domain), sorted by required_level descending (index 0 = the base's
    eventual Tier 1 among reroll-eligible entries, once tag/essence-
    filtered — see tier_ladder()). Exclusive-domain mods almost always
    have their own distinct `type` per stat combination, so they don't
    collide with reroll/essence family keys here."""

    mods_by_group: dict[str, list[str]]
    """group name -> mod ids (drawn from `mods`, not just `explicit_mods`,
    since bench-crafted mods can still belong to an exclusion group)."""

    base_items_by_name: dict[str, BaseItemInfo]
    """Base item display name -> tags/item_class, from base_items.json.
    A name can be ambiguous across leagues/reprints; last one wins, EXCEPT
    a defunct PoE Royale-mode duplicate (id containing "Royale") never
    overwrites a real item sharing its name — see build_index()."""

    essences: dict[str, Any]
    """Raw essences.json, keyed by internal essence item id."""

    essence_forcers_by_class: dict[str, dict[str, list[str]]]
    """item_class -> {mod_id -> [essence display names that force it]}.
    Built from essences.json's per-class `mods` map; this is how an
    essence-only mod's tier eligibility is determined (its spawn_weight is
    always 0 by design, so that check can't be used for these)."""

    fossils: dict[str, Any]
    """Raw fossils.json, keyed by internal fossil item id."""

    bench_options_by_class: dict[str, list[Any]]
    """item_class -> bench craft option entries."""

    spawn_weight_tags: frozenset[str]
    """Every tag any mod's `spawn_weights`/`generation_weights` actually
    keys on, across the whole dataset. A base's OTHER tags (flavor/
    provenance ones like "not_for_sale", "maraketh", "top_tier_base_item_type")
    can never affect `effective_spawn_weight` for any mod, since that
    function only ever looks up tags via `_first_matching_weight` against
    a mod's own spawn_weights list — verified directly (none of those
    candidate tags appear in any mod's weights). Used by
    `app/base_catalog.py` to group base items into crafting-pool-
    identical buckets by intersecting a base's tags against this set,
    rather than hardcoding which tags matter per item class."""


# split item_class -> the pre-split class whose essence table it shares.
# RePoE's essences.json still keys its per-class mod tables by the class
# names that existed BEFORE 3.7 split the caster/attack weapon lines out
# (Rune Dagger out of Dagger, Warstaff out of Staff), so these two classes
# — 30 real base items — resolve to an EMPTY essence table and no
# essence-based archetype can apply to them at all. Found via a real
# planning attempt on a Boot Blade, where essence_spam was silently absent
# and an uncraftable pipeline won by default.
#
# Copied VERBATIM, with no per-base compatibility filtering, because an
# essence's outcome is a property of the ESSENCE, not of what the base can
# normally roll: forcing an outcome the base's own spawn weights forbid is
# the whole point (confirmed by the user, and independently visible in this
# very data — the legacy "Dagger" table already lists SpellDamageOnWeapon1-4
# among 24 mods a plain Dagger cannot roll). Filtering by spawn weight here
# would delete real, craftable outcomes.
_ESSENCE_CLASS_ALIASES = {
    "Rune Dagger": "Dagger",
    "Warstaff": "Staff",
}


def _aliased_essences(raw: dict[str, Any]) -> dict[str, Any]:
    """Copy of essences.json with each split class's `mods` entry filled in
    from its pre-split parent (see `_ESSENCE_CLASS_ALIASES`).

    Applied to the RAW per-essence `mods` map, NOT just to the derived
    `essence_forcers_by_class` index, because both are load-bearing and
    they're read at different points in the same decision. The index
    answers "which essences can force this target?" — but every caller
    that then acts on the answer turns around and asks the raw map "so
    what does this essence actually force on this item_class?"
    (`planner._annul_cleanup_split_candidate`, `essence_spam.run` and
    `run_joint` all do exactly this, deliberately, since the essence can
    force a different equal-or-better mod than the one the target
    resolved to — see mod_resolver.essence_names_for_target).

    Aliasing only the index therefore produces the WORST possible state:
    essences appear forceable, every archetype that needs the actual
    forced mod id silently bails, and the whole thing surfaces as
    "no essence-forceable candidate produced a viable split plan" — a
    message that points away from the real cause. That was a real bug in
    the first cut of this fix, caught by annul_cleanup still not firing
    for a Rune Dagger after essence_names_for_target had started working.

    Never mutates the input: `RepoeData.essences` is also kept as-is in
    app state, and the aliasing should be visible only through the index.
    """
    aliased = dict(raw)
    for essence_id, essence in raw.items():
        mods = essence.get("mods") or {}
        additions = {
            split: mods[legacy]
            for split, legacy in _ESSENCE_CLASS_ALIASES.items()
            if split not in mods and legacy in mods
        }
        if additions:
            aliased[essence_id] = {**essence, "mods": {**mods, **additions}}
    return aliased


def _is_explicit_mod(mod_id: str, mod: dict) -> bool:
    if mod.get("domain") != "item":
        return False
    if mod.get("generation_type") not in NORMAL_GENERATION_TYPES:
        return False
    if any(s in mod_id for s in NON_NORMAL_ID_SUBSTRINGS):
        return False
    return True


def _is_exclusive_mod(mod: dict, domain: str) -> bool:
    return mod.get("domain") == domain and mod.get("generation_type") in NORMAL_GENERATION_TYPES


def build_index(data: RepoeData) -> RepoeIndex:
    mods: dict[str, dict] = {}
    for mod_id, mod in data.mods.items():
        enriched = dict(mod)
        enriched["id"] = mod_id
        mods[mod_id] = enriched

    explicit_mods = {mid: m for mid, m in mods.items() if _is_explicit_mod(mid, m)}
    normal_mods = {mid: m for mid, m in explicit_mods.items() if not m.get("is_essence_only")}
    exclusive_mods = {
        domain: {mid: m for mid, m in mods.items() if _is_exclusive_mod(m, domain)}
        for domain in EXCLUSIVE_DOMAINS
    }

    mods_by_type: dict[str, list[str]] = {}
    all_pools = [explicit_mods, *exclusive_mods.values()]
    for pool in all_pools:
        for mod_id, mod in pool.items():
            mods_by_type.setdefault(mod["type"], []).append(mod_id)
    for family, mod_ids in mods_by_type.items():
        mod_ids.sort(key=lambda mid: mods[mid]["required_level"], reverse=True)

    mods_by_group: dict[str, list[str]] = {}
    for mod_id, mod in mods.items():
        for group in mod.get("groups", []):
            mods_by_group.setdefault(group, []).append(mod_id)

    # 416 base-item display names collide with a leftover PoE Royale-mode
    # duplicate (id containing "Royale") that shares the same name but can
    # have different/incomplete tags (found via a real case: the normal
    # "Wand1" carries "wand_can_roll_caster_modifiers", but "Wand1Royale"
    # doesn't — silently losing the caster-weapon attack-mod penalty for
    # every wand, since plain last-one-wins insertion order let the
    # Royale id win for 165 of those 416 names). Two passes: real items
    # first, then Royale ids only fill in names nothing else claimed —
    # same "Royale" denylist idea NON_NORMAL_ID_SUBSTRINGS already applies
    # to mods, just applied here to base items too.
    base_items_by_name: dict[str, BaseItemInfo] = {}
    royale_items: list[tuple[str, dict]] = []
    for item_id, item in data.base_items.items():
        if "Royale" in item_id:
            royale_items.append((item_id, item))
            continue
        name = item.get("name")
        if not name:
            continue
        base_items_by_name[name] = BaseItemInfo(
            name=name,
            item_class=item.get("item_class", ""),
            tags=set(item.get("tags", [])),
            excluded_mod_tags=_excluded_mod_tags_for_base(item),
        )
    for _, item in royale_items:
        name = item.get("name")
        if not name or name in base_items_by_name:
            continue
        base_items_by_name[name] = BaseItemInfo(
            name=name,
            item_class=item.get("item_class", ""),
            tags=set(item.get("tags", [])),
            excluded_mod_tags=_excluded_mod_tags_for_base(item),
        )

    essences = _aliased_essences(data.essences)

    essence_forcers_by_class: dict[str, dict[str, list[str]]] = {}
    for essence in essences.values():
        essence_name = essence.get("name", "")
        for item_class, mod_id in essence.get("mods", {}).items():
            by_mod = essence_forcers_by_class.setdefault(item_class, {})
            by_mod.setdefault(mod_id, []).append(essence_name)

    bench_options_by_class: dict[str, list[Any]] = {}
    for option in data.bench_options:
        for item_class in option.get("item_classes", []):
            bench_options_by_class.setdefault(item_class, []).append(option)

    spawn_weight_tags: set[str] = set()
    for m in mods.values():
        for sw in m.get("spawn_weights", []):
            spawn_weight_tags.add(sw.get("tag"))
        for gw in m.get("generation_weights") or []:
            spawn_weight_tags.add(gw.get("tag"))

    return RepoeIndex(
        mods=mods,
        explicit_mods=explicit_mods,
        normal_mods=normal_mods,
        exclusive_mods=exclusive_mods,
        mods_by_type=mods_by_type,
        mods_by_group=mods_by_group,
        base_items_by_name=base_items_by_name,
        essences=essences,
        essence_forcers_by_class=essence_forcers_by_class,
        fossils=data.fossils,
        bench_options_by_class=bench_options_by_class,
        spawn_weight_tags=frozenset(spawn_weight_tags),
    )


def _first_matching_weight(entries: list[dict], base_tags: set[str], default: int) -> int:
    for entry in entries:
        if entry["tag"] in base_tags:
            return entry["weight"]
    return default


def effective_spawn_weight(
    mod: dict, base_tags: set[str], excluded_tags: frozenset[str] = frozenset()
) -> int:
    """Weight of `mod` on a base carrying `base_tags`.

    Approximation (ALGORITHM_PLAN.md §3, open question #2, not yet
    verified against real game behavior): use the *first* tag in the
    mod's own `spawn_weights` list order that's present in `base_tags`.
    `"default"` needs no special-casing — it's already one of the tags
    RePoE assigns to every base item.

    A second, separate weighting layer, `generation_weights`, applies on
    top when present (looked up the same way — first matching tag,
    "default" as the catch-all — then applied as weight * value/100,
    i.e. its values are percentages, not raw weights). Only 668 mods in
    the whole dataset carry it, in exactly two patterns: one is Sceptres,
    Staves, Rune Daggers, and Wands rolling Attack-tagged mods at 50%
    weight (Warstaves/Attack Daggers/everything else at 100%, i.e.
    unaffected) — this is the actual data backing the "Sceptres, Staves,
    Rune Daggers and Wands now roll Attack Modifiers less often" official
    patch note (previously hardcoded here as a guess before this field
    was found; that guess is gone now that the real data is used
    directly). The other is an unrelated Affliction-league jewel
    restriction (expansion_jewel_*/has_affliction_notable tags). Neither
    needs special-casing — both fall out of the same generic lookup.

    `excluded_tags` (typically a base's own `excluded_mod_tags`, see
    `BaseItemInfo`/`_CANNOT_ROLL_IMPLICIT_EXCLUDED_TAGS`): a THIRD,
    separate override this weighting model can't otherwise express at
    all — some bases' own implicit outright forbids whole categories of
    modifier regardless of spawn_weights/generation_weights (e.g. the 3
    Kinetic-line wands can never roll a caster mod no matter how high its
    listed weight is). Checked first, short-circuiting to 0 before either
    weighting layer runs, since this is an absolute "never," not a
    weight adjustment.
    """
    if excluded_tags and (set(mod.get("implicit_tags") or []) & excluded_tags):
        return 0
    weight = _first_matching_weight(mod.get("spawn_weights", []), base_tags, default=0)
    if weight <= 0:
        return 0
    generation_weights = mod.get("generation_weights")
    if generation_weights:
        multiplier = _first_matching_weight(generation_weights, base_tags, default=100)
        weight = round(weight * multiplier / 100)
    return weight


def tier_ladder(
    index: RepoeIndex,
    type_family: str,
    base_tags: set[str],
    generation_type: str | None = None,
    excluded_tags: frozenset[str] = frozenset(),
) -> list[dict]:
    """The base's fixed, ilvl-independent tier list for one affix family,
    numbered Tier 1..N — reroll-obtainable tiers only.

    Index 0 is Tier 1 (highest required_level among tag-eligible tiers),
    per ALGORITHM_PLAN.md §0 — tier identity does not depend on the
    target item's ilvl, only which tiers are tag-eligible on this base.

    Correction (found via real-item testing, see ALGORITHM_PLAN.md §0):
    essence-only mods must NOT be interleaved into this numbered ladder.
    Real PoE tooltips confirm this — an essence-forced mod is shown with
    no "(Tier: N)" annotation at all, because tier numbering only counts
    the weighted-roll pool. Essence-only mods are still real and still
    need to resolve; see essence_tier_ladder() for their separate,
    unnumbered list.

    INFLUENCE mods are excluded for the same reason, and the exclusion is
    load-bearing rather than defensive: influence eligibility is a
    synthesized `<slot>_<influence>` tag injected into `base_tags`, so on
    an influenced base these mods pass every other filter here and land
    INSIDE the numbered sequence, renumbering the normal tiers. Swept
    across all 217 pool signatures x 6 influences, exactly one family has
    a non-empty normal ladder that grows: `MinionDamage` prefix on the two
    `ring_can_roll_minion_modifiers` rings under Redeemer, where the
    ladder goes 5 -> 8 tiers and the three Redeemer mods insert at
    positions 2, 3 and 4 — so a request for "T2 Minion Damage" would
    silently resolve to `MinionDamageRingInfluence3` instead of
    `MinionDamagePercent4`. In game, influence tiers are numbered within
    their own family; see `influence_tier_ladder` for that separate list.

    `generation_type`: RePoE's `type` tag is occasionally reused across
    mods of DIFFERENT polarity that otherwise have nothing to do with
    each other (found via a real UI bug: "MovementVelocity" is shared by
    the normal armour/boots PREFIX ladder and an unrelated influence-
    exclusive WEAPON SUFFIX, `MovementVelocityWeaponInfluence*`) — pass
    the polarity the caller actually wants to scope the ladder to just
    that side; omit (None) to preserve every existing caller's original
    "whole type family, either polarity" behavior (only `app/base_catalog.py`
    opts into scoping so far, since it's the only caller that ever builds
    two separate same-type entries for different polarities).

    `excluded_tags`: see `effective_spawn_weight`'s own docstring — a
    base's own `excluded_mod_tags`, for the rare base whose implicit
    forbids whole categories of modifier outright (e.g. Blasting Wand
    can never roll a caster mod). Defaults to none, same "opt-in, no
    change for existing callers" convention as `generation_type` above.
    """
    candidates = [index.mods[mid] for mid in index.mods_by_type.get(type_family, [])]
    return [
        m
        for m in candidates
        if m.get("domain") == "item"
        and not m.get("is_essence_only")
        and not is_influence_mod(m)
        and (generation_type is None or m.get("generation_type") == generation_type)
        and effective_spawn_weight(m, base_tags, excluded_tags) > 0
    ]


def essence_tier_ladder(
    index: RepoeIndex,
    type_family: str,
    item_class: str,
    generation_type: str | None = None,
) -> list[dict]:
    """Essence-only mods in `type_family` forceable on `item_class`.

    Not numbered/ranked against the reroll ladder — see tier_ladder()'s
    docstring for why. Sorted by required_level descending only for
    consistent, readable display.

    `generation_type`: see tier_ladder()'s docstring — same optional
    same-type-different-polarity scoping, same default (None = every
    polarity, unchanged for existing callers).
    """
    candidates = [index.mods[mid] for mid in index.mods_by_type.get(type_family, [])]
    forceable = index.essence_forcers_by_class.get(item_class, {})
    result = [
        m
        for m in candidates
        if m.get("domain") == "item"
        and m.get("is_essence_only")
        and m["id"] in forceable
        and (generation_type is None or m.get("generation_type") == generation_type)
    ]
    result.sort(key=lambda m: m["required_level"], reverse=True)
    return result


def exclusive_tier_ladder(
    index: RepoeIndex, type_family: str, base_tags: set[str], domain: str
) -> list[dict]:
    """Mods in `type_family` from the given EXCLUSIVE_DOMAINS `domain`
    (unveiled/delve/mercenary/...), eligible for a base carrying
    `base_tags`.

    Not numbered/ranked — per real-item testing (ALGORITHM_PLAN.md §0),
    these are effectively single-tier: each distinct stat combination is
    its own `type` family (e.g. a veiled "Chosen" with the "if you
    haven't been Hit Recently" roll is a different family from "Chosen"
    with "Onslaught on Kill"), so there's nothing to rank within one
    family. Same eligibility mechanism as the reroll ladder — these mods
    have real per-tag spawn_weights, they just aren't reached by random
    rolling (only by the mechanic itself).
    """
    candidates = [index.mods[mid] for mid in index.mods_by_type.get(type_family, [])]
    return [
        m
        for m in candidates
        if m.get("domain") == domain and effective_spawn_weight(m, base_tags) > 0
    ]


def influence_tier_ladder(
    index: RepoeIndex,
    type_family: str,
    base_tags: set[str],
    item_class: str,
    influence: str,
    generation_type: str | None = None,
    excluded_tags: frozenset[str] = frozenset(),
) -> list[dict]:
    """Mods in `type_family` this base could roll if it carried `influence`.

    The same shape as `exclusive_tier_ladder` — un-numbered, separately
    sourced, still base-tag-gated — and un-numbered for the same reason
    `tier_ladder`'s docstring gives: mixing these into the Tier 1..N
    sequence renumbers the normal tiers.

    It cannot reuse `exclusive_tier_ladder`, which dispatches on `domain`.
    Influence mods are plain `domain: "item"`; there is no influence
    domain in the data. What gates them is a single composite
    `<slot>_<influence>` spawn tag, which no base carries (influence is
    per-item runtime state), so eligibility is decided by synthesizing
    that tag into `base_tags` and letting `effective_spawn_weight` do the
    rest unchanged — `generation_weights` still layers on top, which
    matters for the 160 influence mods that have them.

    Only ROLLABLE influence mods appear here. 256 mods carry an influence
    affix name but have weight 0 on every tag including their own, so the
    weight test drops them; they are refused as targets elsewhere rather
    than presented as something a pool could produce.
    """
    tag = influence_tag(item_class, influence)
    tags_with_influence = base_tags | {tag}
    candidates = [index.mods[mid] for mid in index.mods_by_type.get(type_family, [])]
    return [
        m
        for m in candidates
        if m.get("domain") == "item"
        and is_influence_mod(m)
        and (generation_type is None or m.get("generation_type") == generation_type)
        and effective_spawn_weight(m, tags_with_influence, excluded_tags) > 0
    ]


def other_item_mods(index: RepoeIndex, type_family: str) -> list[dict]:
    """`domain: "item"` mods in `type_family` that are neither reachable
    by random rolling nor essence-only — spawn_weight is 0 for *every*
    tag, not just this base's.

    Found via real-item testing (a Breach-lord-exclusive "of Esh" crit
    mod): RePoE doesn't give these their own `domain` value the way
    unveiled/delve/mercenary mods get one — they're plain `domain: "item"`
    with an all-zero spawn_weights list. This bucket is genuinely
    heterogeneous (spot-checked: Breach-lord mods, Maven-influence mods,
    "Inverted"/"Enhanced" variants, and others not yet identified) — there
    isn't a clean per-mechanic split available in the data, so it's kept
    as one catch-all.

    Unlike every other ladder here, this one is NOT base-tag-gated —
    there's no signal to gate by (weight is 0 for every tag, not just
    ones this base lacks), so any base can match here on text alone. That
    trades some precision (a mod meant for a different item type could in
    principle text-match against the wrong base) for actually resolving
    at all, which given the alternative — silently failing — is the
    better default per user request to cover mod pools broadly.
    """
    candidates = [index.mods[mid] for mid in index.mods_by_type.get(type_family, [])]
    return [
        m
        for m in candidates
        if m.get("domain") == "item"
        and not m.get("is_essence_only")
        and all(w["weight"] == 0 for w in m.get("spawn_weights", []))
    ]


def is_delve_drop_only(index: RepoeIndex, mod_id: str) -> bool:
    """Whether `mod_id` is a Delve drop-only modifier.

    These can't be crafted onto an item by anything: they arrive
    pre-rolled on items found in the Azurite Mine, so the only way to
    build around one is to acquire such an item and fracture the mod.
    Identified by the affix names the game gives them, which is also how
    `_delve_drop_only_mods` collects them -- RePoE has no flag for it,
    and its `delve` DOMAIN is the unrelated pre-3.10 fossil set.
    """
    mod = index.mods.get(mod_id)
    if mod is None:
        return False
    return (
        mod.get("domain") == "item"
        and mod.get("name") in ("Subterranean", "of the Underground")
        and mod.get("generation_type") in ("prefix", "suffix")
    )
