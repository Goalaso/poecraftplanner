"""Backs the Craft-of-Exile-style base+modifier picker (ALGORITHM_PLAN.md
doesn't cover this yet — see the plan this was built from): enumerating,
rather than resolving, what's available — the reverse direction of
`app/mod_resolver.py`'s job.

Two things this module provides:
- `list_base_groups`: a 3-level base-item browser (group -> archetype ->
  base name) for the base picker, grouping the 24 real gear item
  classes (armour/weapons/jewelry — the same 24 confirmed via
  `base._CANNOT_BE_CHANGED_MOD_ID`'s bench-lock lookup elsewhere) into
  ~8 user-facing groups, then splitting each group into "archetype"
  buckets of bases that are provably identical for crafting-pool
  purposes.
- `list_available_mods`: every prefix/suffix family reachable on one
  base+ilvl, for the picker's PREFIXES/SUFFIXES columns.

**The archetype-bucketing trick**: rather than hardcoding which tags
matter (e.g. "str_armour/dex_armour/int_armour" for armour), a base's
bucket key is its own tags intersected with `RepoeIndex.spawn_weight_tags`
— every tag ANY mod's spawn_weights ever references, across the whole
dataset. A tag outside that set can never affect
`effective_spawn_weight` for any mod, so it's provably safe to ignore
for "do these two bases share an identical mod pool" purposes — no
per-item-class special-casing needed. Verified against real data before
relying on it: this reproduces Craft of Exile's own Body Armour split
exactly (DEX/DEX-INT/INT/STR/STR-DEX/STR-DEX-INT/STR-INT, 7 buckets) AND
correctly keeps weapon TYPES apart within a bundled group like
"One-Handed Weapons" (axe/claw/dagger/mace/sword/wand/sceptre/rune
dagger/thrusting sword each get their own bucket, because their own
type tag — e.g. "axe" — turns out to be spawn-weight-referenced too, so
it survives the intersection) — same general mechanism handles both
cases with no special-casing.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from app.fossils import craftable_injected_mod_ids
from app.influence import influence_tag
from app.mod_resolver import crafted_mods_for_class
from app.repoe_data import is_delve_drop_only  # noqa: F401  (re-exported)
from app.repoe_data import (
    BaseItemInfo,
    RepoeIndex,
    effective_spawn_weight,
    essence_tier_ladder,
    exclusive_tier_ladder,
    influence_tier_ladder,
    tier_ladder,
)

# The one genuinely new piece of static data in this module: the 24 real
# gear item classes (confirmed elsewhere via the "Prefixes/Suffixes
# Cannot Be Changed" bench-option lookup — see app/archetypes/base.py's
# _CANNOT_BE_CHANGED_MOD_ID) collapsed into Craft of Exile's own
# higher-level groups, verified against the user's own screenshots.
GEAR_ITEM_CLASS_TO_GROUP: dict[str, str] = {
    "Body Armour": "Body Armours",
    "Boots": "Boots",
    "Gloves": "Gloves",
    "Helmet": "Helmets",
    "Amulet": "Jewellery",
    "Ring": "Jewellery",
    "Belt": "Jewellery",
    "Claw": "One-Handed Weapons",
    "Dagger": "One-Handed Weapons",
    "One Hand Axe": "One-Handed Weapons",
    "One Hand Mace": "One-Handed Weapons",
    "One Hand Sword": "One-Handed Weapons",
    "Rune Dagger": "One-Handed Weapons",
    "Sceptre": "One-Handed Weapons",
    "Thrusting One Hand Sword": "One-Handed Weapons",
    "Wand": "One-Handed Weapons",
    "Bow": "Two-Handed Weapons",
    "Staff": "Two-Handed Weapons",
    "Warstaff": "Two-Handed Weapons",
    "Two Hand Axe": "Two-Handed Weapons",
    "Two Hand Mace": "Two-Handed Weapons",
    "Two Hand Sword": "Two-Handed Weapons",
    "Shield": "Offhands",
    "Quiver": "Offhands",
}

# Structural tags shared by an ENTIRE group (or an entire bundled
# sub-set of it) regardless of item_class -- always safe to drop from a
# label, since they can never be what distinguishes one bucket from
# another (every base in the group already carries them). Deliberately
# does NOT include any item_class-identifying tag (ring/belt/amulet/
# axe/claw/...) -- a first version did, which was wrong: within a
# bundled group like Jewellery (Amulet+Ring+Belt) or Offhands
# (Shield+Quiver), that tag is exactly what should distinguish one
# bucket from another, and stripping it silently merged Ring's and
# Belt's "no extra tag" buckets into one shared "Standard" bucket --
# confirmed as a real bug via the user's own Craft of Exile screenshot
# (a "Choose a base" row of Amulet/Belt/Bone Ring/Ring/Unset Ring
# pills, not a single merged bucket).
_STRUCTURAL_NOISE_TAGS = {"default", "armour", "shield", "weapon", "one_hand_weapon", "two_hand_weapon", "ranged"}


def _attr_signature(signature: frozenset[str]) -> list[str]:
    """["str","dex",...] present in `signature`'s armour/shield tags --
    those are compound single tags (e.g. "str_dex_armour" is ONE tag,
    not "str_armour"+"dex_armour" combined), so each is checked as a
    whole for any of str/dex/int as a substring; result is always in a
    fixed STR/DEX/INT order regardless of how the tag itself orders
    them."""
    attrs: list[str] = []
    for tag in signature:
        if not (tag.endswith("_armour") or tag.endswith("_shield")):
            continue
        for a in ("str", "dex", "int"):
            if a in tag and a not in attrs:
                attrs.append(a)
    attrs.sort(key=("str", "dex", "int").index)
    return attrs


def list_base_groups(index: RepoeIndex) -> dict[str, dict[str, list[str]]]:
    """group -> archetype label -> sorted base item names.

    Two passes: first bucket every base by (item_class, full tag
    signature) -- always correct, since two bases only ever share a
    bucket when their signature is IDENTICAL. Second, label each
    bucket, which needs to know about its SIBLING buckets (the other
    signatures sharing its item_class) to decide between a clean
    class-level name and a representative base name -- matching Craft
    of Exile's own approach, confirmed directly against real data: the
    common/default Ring bucket (38 bases) is labeled "Ring", while the
    rare `ring_can_roll_minion_modifiers` bucket (2 bases, one of which
    is literally named "Bone Ring") is labeled "Bone Ring" -- a real
    base name, not a tag-derived string.
    """
    buckets: dict[str, dict[tuple[str, frozenset[str]], list[str]]] = {}
    for name, base in index.base_items_by_name.items():
        group = GEAR_ITEM_CLASS_TO_GROUP.get(base.item_class)
        if group is None:
            continue
        signature = frozenset(base.tags) & index.spawn_weight_tags
        buckets.setdefault(group, {}).setdefault((base.item_class, signature), []).append(name)

    result: dict[str, dict[str, list[str]]] = {}
    for group, by_key in buckets.items():
        by_class: dict[str, list[tuple[frozenset[str], list[str]]]] = {}
        for (item_class, signature), names in by_key.items():
            by_class.setdefault(item_class, []).append((signature, names))

        group_result: dict[str, list[str]] = {}
        for item_class, sig_groups in by_class.items():
            # Largest bucket for this item_class is the "default" one
            # (ties broken by sorted signature for determinism).
            sig_groups.sort(key=lambda sn: (-len(sn[1]), sorted(sn[0])))
            for i, (signature, names) in enumerate(sig_groups):
                names = sorted(names)
                attrs = _attr_signature(signature)
                if attrs:
                    label = "/".join(a.upper() for a in attrs)
                elif i == 0:
                    label = item_class
                else:
                    label = names[0]
                group_result.setdefault(label, [])
                group_result[label] = sorted(set(group_result[label]) | set(names))
        result[group] = group_result
    return result


def _tier_dict(m: dict, tier: int, base_tags: set[str], item_level: int) -> dict:
    return {
        "tier": tier,
        "text": m["text"],
        "required_level": m["required_level"],
        "weight": effective_spawn_weight(m, base_tags),
        "reachable": m["required_level"] <= item_level,
    }


def _essence_dict(m: dict, essence_names: list[str], item_level: int) -> dict:
    return {
        "text": m["text"],
        "required_level": m["required_level"],
        "reachable": m["required_level"] <= item_level,
        "essence_names": essence_names,
    }


def _crafted_dict(m: dict, item_level: int) -> dict:
    return {
        "text": m["text"],
        "required_level": m["required_level"],
        "reachable": m["required_level"] <= item_level,
    }


DELVE_BASES_PATH = Path(__file__).resolve().parents[2] / "data" / "delve_mod_bases.json"


@lru_cache(maxsize=1)
def _delve_base_rules() -> dict[str, list[dict]]:
    """RePoE mod id -> the base rules it can drop on, from
    data/delve_mod_bases.json (see scripts/build_delve_bases.py).

    Needed because RePoE cannot answer this: drop-only Delve mods never
    roll, so they carry `spawn_weights: [{"tag": "default", "weight": 0}]`
    and nothing indicates which bases they appear on. Missing file means
    no delve mods are offered, which is the safe direction -- better to
    show none than to invent eligibility.
    """
    try:
        return json.loads(DELVE_BASES_PATH.read_text(encoding="utf-8"))["mods"]
    except (OSError, json.JSONDecodeError, KeyError):
        return {}




def _delve_allowed(mod_id: str, base: BaseItemInfo) -> bool:
    """Whether a drop-only Delve mod can appear on this base.

    A rule is either a specific base item, or an item class optionally
    narrowed by a tag -- the source splits armour by attribute
    ("Boots (STR/DEX)") where we carry that as the `str_dex_armour` tag.
    """
    for rule in _delve_base_rules().get(mod_id, []):
        if "base_item" in rule:
            if rule["base_item"] == base.name:
                return True
            continue
        if rule.get("item_class") != base.item_class:
            continue
        tag = rule.get("tag")
        if tag is None or tag in base.tags:
            return True
    return False


_DELVE_FAMILIES: dict[int, dict[tuple[str, str], list[dict]]] = {}


def _delve_drop_only_mods(index: RepoeIndex) -> dict[tuple[str, str], list[dict]]:
    """(type family, generation_type) -> drop-only Delve mods.

    These live in the ordinary "item" domain, not RePoE's `delve` domain
    -- that one holds the pre-3.10 fossil mods, removed from the game and
    excluded here entirely. The real ones are identified by the affix
    names the game gives them.
    """
    cached = _DELVE_FAMILIES.get(id(index))
    if cached is not None:
        return cached
    out: dict[tuple[str, str], list[dict]] = {}
    for mod in index.mods.values():
        if mod.get("domain") != "item":
            continue
        if mod.get("name") not in ("Subterranean", "of the Underground"):
            continue
        gen = mod.get("generation_type")
        if gen not in ("prefix", "suffix"):
            continue
        out.setdefault((mod["type"], gen), []).append(mod)
    _DELVE_FAMILIES[id(index)] = out
    return out


def _delve_dict(m: dict, item_level: int) -> dict:
    return {
        "text": m["text"],
        "required_level": m["required_level"],
        "reachable": m["required_level"] <= item_level,
    }


# Fossils that put a modifier on an item which nothing else can, and which
# are still live. NOT a derived list: three fossils declare `added_mods` or
# `forced_mods` in RePoE, and Tangled Fossil's eleven are the pre-3.10 Vaal
# set it no longer grants (confirmed against its current wiki page), so
# taking every fossil with an injected-mod list would reintroduce exactly
# the legacy mods this excludes. Faceted's three gem-level mods and
# Hollow's Abyssal Socket are the whole live set, and they are also
# precisely what Craft of Exile lists under "Fossil".
FOSSIL_MOD_SOURCES = ("Faceted Fossil", "Hollow Fossil")

_FOSSIL_FAMILIES: dict[int, dict[tuple[str, str], list[tuple[dict, list[str]]]]] = {}


def _fossil_only_mods(index: RepoeIndex) -> dict[tuple[str, str], list[tuple[dict, list[str]]]]:
    """(type family, generation_type) -> [(mod, fossils that add it)].

    These live in RePoE's `delve` domain and carry real spawn weights
    there, so unlike the drop-only mods their base eligibility IS in
    RePoE -- `effective_spawn_weight` answers it directly and no curated
    mapping is needed. They are absent from `index.explicit_mods`, which
    only holds the "item" domain, so `list_available_mods` gives them
    their own pass.
    """
    cached = _FOSSIL_FAMILIES.get(id(index))
    if cached is not None:
        return cached
    by_mod: dict[str, list[str]] = {}
    for fossil in index.fossils.values():
        if fossil.get("name") not in FOSSIL_MOD_SOURCES:
            continue
        for mod_id in (fossil.get("added_mods") or []) + (fossil.get("forced_mods") or []):
            by_mod.setdefault(mod_id, []).append(fossil["name"])
    out: dict[tuple[str, str], list[tuple[dict, list[str]]]] = {}
    for mod_id, names in by_mod.items():
        mod = index.mods.get(mod_id)
        if mod is None or mod.get("generation_type") not in ("prefix", "suffix"):
            continue
        out.setdefault((mod["type"], mod["generation_type"]), []).append((mod, sorted(names)))
    _FOSSIL_FAMILIES[id(index)] = out
    return out


def fossil_only_mod_ids(index: RepoeIndex) -> frozenset[str]:
    """Every mod obtainable ONLY while a fossil is socketed.

    The planner needs this, not just the picker: such a mod has zero
    weight in the ordinary pool, so a chaos/essence/harvest pipeline can
    never produce it however long it runs. Before this was checked, a plan
    for "+1 to Level of Socketed Dexterity Gems" happily returned two
    non-fossil pipelines at ~2700c that could not have worked.
    """
    return frozenset(
        m["id"] for pairs in _fossil_only_mods(index).values() for m, _ in pairs
    )


def is_fossil_plannable(index: RepoeIndex, mod_id: str) -> bool:
    """Whether a fossil-only mod is one the fossil search can aim at --
    Faceted's added mods yes, Hollow's forced Abyssal Socket no."""
    return mod_id in craftable_injected_mod_ids(index)


def _influence_dict(
    m: dict,
    base_tags: set[str],
    item_class: str,
    influence: str,
    item_level: int,
    excluded_tags: frozenset[str],
) -> dict:
    """One influence modifier as the picker sees it.

    Carries a real `weight`, unlike the essence/delve/fossil dicts beside
    it, because this one genuinely rolls -- the weight is what the family
    totals and every percentage on the page are computed from.
    """
    return {
        "text": m["text"],
        "required_level": m["required_level"],
        "reachable": m["required_level"] <= item_level,
        "influence": influence,
        "weight": effective_spawn_weight(
            m, base_tags | {influence_tag(item_class, influence)}, excluded_tags
        ),
    }


def _fossil_dict(index: RepoeIndex, m: dict, fossil_names: list[str], item_level: int) -> dict:
    return {
        "text": m["text"],
        "required_level": m["required_level"],
        "reachable": m["required_level"] <= item_level,
        "fossil_names": fossil_names,
        "plannable": is_fossil_plannable(index, m["id"]),
    }


def list_available_mods(
    index: RepoeIndex,
    base_item_name: str,
    item_level: int,
    influence: str | None = None,
) -> dict:
    """Every prefix/suffix family reachable on `base_item_name` at
    `item_level` — reroll ladder, essence-forceable, and bench-craft-only
    (via `mod_resolver.crafted_mods_for_class`), matching what
    `essence_spam`/`chaos_spam`/etc. (plus a bench-craft step) can
    actually plan toward. A family with NO reroll tiers at all (pure
    essence-only or pure crafted-only) still gets its own entry here —
    its `tiers` list is just empty, `weight` 0, so the frontend can show
    it's not obtainable by random roll rather than silently omitting it
    (the user's own ask: "if a mod cannot roll on the item naturally,
    list where it comes from" — `essence_tiers`/`crafted_tiers` already
    carry that "where" per entry).

DROP-ONLY delve mods ARE included, in `delve_tiers`: they exist on
    real items found in the mine, so you can buy one and fracture the mod
    to build around it. They stay out of `tiers` and contribute no
    `weight`, since no amount of random rolling produces one.

    Fossil-ONLY mods are listed too, in `fossil_tiers`: the three
    Faceted Fossil gem-level mods and Hollow Fossil's Abyssal Socket
    exist on no other route, so leaving them out made the picker claim a
    stat was unobtainable when a single fossil produces it. They are
    listed, not selectable: no archetype plans toward one yet, and their
    weight stays out of `tiers`/`weight` because normal rolling cannot
    produce them either.

    The other exclusive domains (veiled/mercenary/...) and
    influence-exclusive mods are still deliberately excluded (see this
    module's docstring) -- no current archetype can craft toward them,
    and influenced-base crafting isn't modeled here at all yet.
    """
    base = index.base_items_by_name[base_item_name]
    forceable = index.essence_forcers_by_class.get(base.item_class, {})
    delve_families = _delve_drop_only_mods(index)
    fossil_families = _fossil_only_mods(index)

    # Keyed by (type, generation_type), not type alone: RePoE's "type" tag
    # is a coarser grouping than PoE's actual affix groups and gets reused
    # across otherwise-unrelated modifier pools -- confirmed via a real
    # bug report: "AvoidFreeze" is shared by an ACTUAL random-roll suffix
    # family (e.g. AvoidFreezeInfluence, domain "item") and the "Chance to
    # Avoid being Frozen" bench-craft, which is a PREFIX in-game
    # (JunMasterAvoidFreeze*, domain "crafted"). Keying on "type" alone
    # merged the crafted prefix's tiers into the unrelated suffix family's
    # entry (whichever was seen first won the entry's generation_type),
    # displaying a real bench-craft prefix in the SUFFIXES column. Keying
    # on the pair keeps a crafted mod's own generation_type authoritative:
    # it only merges into an existing reroll family when they genuinely
    # agree on polarity (the common, desired case -- e.g. a stat with both
    # a reroll tier ladder AND a same-polarity bench craft, meant to share
    # one entry via `crafted_tiers`), and gets its own separate entry,
    # correctly placed, whenever they don't.
    crafted_by_family: dict[tuple[str, str], list[dict]] = {}
    for mod, _option in crafted_mods_for_class(index, base.item_class):
        crafted_by_family.setdefault((mod["type"], mod["generation_type"]), []).append(mod)

    families_seen: set[tuple[str, str]] = set()
    prefixes: list[dict] = []
    suffixes: list[dict] = []

    def build_entry(family: str, generation_type: str, sample: dict) -> dict | None:
        # Scoped to `generation_type` -- see tier_ladder()'s docstring:
        # without this, two entries sharing a "type" but split apart by
        # generation_type (the exact case this function exists to handle)
        # would each pull the SAME unscoped ladder/essence list, silently
        # duplicating one polarity's tiers onto the other's entry too
        # (found via a real UI bug: a suffix "MovementVelocity" entry,
        # split out here specifically because it's polarity-mismatched
        # with the normal prefix family, still showed the prefix ladder).
        reroll = tier_ladder(index, family, base.tags, generation_type, base.excluded_mod_tags)
        essence = essence_tier_ladder(index, family, base.item_class, generation_type)
        # Strongest first, matching `tier_ladder` (T1 at index 0) and
        # `essence_tier_ladder` (which sorts descending for exactly this
        # reason). Bench options arrive in the crafting bench's own order,
        # which is ASCENDING by required_level -- so without this a
        # crafted family rendered weakest-first while every reroll family
        # beside it rendered strongest-first, in the same list.
        crafted = sorted(
            crafted_by_family.get((family, generation_type), []),
            key=lambda m: m.get("required_level", 0),
            reverse=True,
        )
        # Drop-only Delve mods for this family, restricted to the bases
        # they can actually drop on (see `_delve_allowed`). Same
        # descending order as every other ladder here.
        delve = sorted(
            (
                m
                for m in delve_families.get((family, generation_type), [])
                if _delve_allowed(m["id"], base)
            ),
            key=lambda m: m.get("required_level", 0),
            reverse=True,
        )
        # Fossil-only mods for this family. Base eligibility is RePoE's
        # own spawn weight here, not a curated list -- these DO roll,
        # just only while a fossil is in the resonator.
        fossil = sorted(
            (
                (m, names)
                for m, names in fossil_families.get((family, generation_type), [])
                if effective_spawn_weight(m, base.tags) > 0
            ),
            key=lambda pair: pair[0].get("required_level", 0),
            reverse=True,
        )
        # Influence tiers for THIS influence, if one is active. Kept out
        # of the numbered `tiers` ladder (see `tier_ladder`'s docstring on
        # the renumbering hazard) but -- unlike essence/delve/fossil --
        # these DO contribute weight below, because on an influenced item
        # they are ordinary rollable modifiers.
        influence_tiers = (
            influence_tier_ladder(
                index, family, base.tags, base.item_class, influence,
                generation_type, base.excluded_mod_tags,
            )
            if influence
            else []
        )
        if (
            not reroll and not essence and not crafted
            and not delve and not fossil and not influence_tiers
        ):
            return None
        return {
            "family": family,
            "tags": sample.get("implicit_tags") or [],
            "tiers": [_tier_dict(m, i + 1, base.tags, item_level) for i, m in enumerate(reroll)],
            "essence_tiers": [
                _essence_dict(m, forceable.get(m["id"], []), item_level) for m in essence
            ],
            "crafted_tiers": [_crafted_dict(m, item_level) for m in crafted],
            "delve_tiers": [_delve_dict(m, item_level) for m in delve],
            "fossil_tiers": [
                _fossil_dict(index, m, names, item_level) for m, names in fossil
            ],
            "influence_tiers": [
                _influence_dict(m, base.tags, base.item_class, influence, item_level,
                                base.excluded_mod_tags)
                for m in influence_tiers
            ],
        }

    for mod in index.explicit_mods.values():
        key = (mod["type"], mod["generation_type"])
        if key in families_seen:
            continue
        families_seen.add(key)
        entry = build_entry(mod["type"], mod["generation_type"], mod)
        if entry is not None:
            (prefixes if mod["generation_type"] == "prefix" else suffixes).append(entry)

    # Bench-craft-only families never appear in explicit_mods at all
    # (crafted-domain mods aren't indexed there — see
    # crafted_mods_for_class's docstring), so the loop above can't find
    # them; add whichever ones it missed.
    for (family, generation_type), crafted_mods in crafted_by_family.items():
        key = (family, generation_type)
        if key in families_seen:
            continue
        families_seen.add(key)
        entry = build_entry(family, generation_type, crafted_mods[0])
        if entry is not None:
            (prefixes if generation_type == "prefix" else suffixes).append(entry)

    # Drop-only Delve families ARE in `explicit_mods` (they're ordinary
    # "item"-domain mods with zero spawn weight), so the main loop above
    # already visited them -- no extra pass needed. Fossil-only families
    # are NOT: they live in the `delve` domain, which explicit_mods does
    # not index, so they need the same catch-up pass the bench crafts get.
    for (family, generation_type), pairs in fossil_families.items():
        key = (family, generation_type)
        if key in families_seen:
            continue
        families_seen.add(key)
        entry = build_entry(family, generation_type, pairs[0][0])
        if entry is not None:
            (prefixes if generation_type == "prefix" else suffixes).append(entry)

    # Influence tiers are added to the family's weight, and essence /
    # delve / fossil tiers are not. The difference is real rather than
    # bookkeeping: an influence modifier on an influenced item rolls from
    # the ordinary pool like anything else, so it both CAN be hit by a
    # reroll and takes weight away from everything else. The visible
    # consequence is that putting a craft on an influenced base makes every
    # NORMAL target measurably rarer -- a true cost of choosing that base,
    # not a display artefact.
    for e in prefixes + suffixes:
        e["weight"] = sum(t["weight"] for t in e["tiers"]) + sum(
            t["weight"] for t in e["influence_tiers"]
        )
    prefix_weight = sum(e["weight"] for e in prefixes)
    suffix_weight = sum(e["weight"] for e in suffixes)
    combined_weight = prefix_weight + suffix_weight

    def finalize(entries: list[dict], side_total: float) -> tuple[list[dict], dict]:
        for e in entries:
            e["side_pct"] = e["weight"] / side_total if side_total else 0.0
            e["weight_pct"] = e["weight"] / combined_weight if combined_weight else 0.0
        # Total order, not just by weight. Many families tie on weight
        # and a stable sort then preserves BUILD order, which the
        # payload decoder cannot reproduce -- it starts from an
        # already-sorted list and appends. Adding the family name as a
        # tiebreak makes the ordering a pure function of the content,
        # so catalog and decoder agree by construction.
        entries.sort(key=lambda e: (-e["weight"], e["family"]))
        return entries, {
            "tier_count": sum(
                len(e["tiers"]) + len(e["influence_tiers"]) for e in entries
            ),
            "weight": side_total,
        }

    prefixes, prefix_totals = finalize(prefixes, prefix_weight)
    suffixes, suffix_totals = finalize(suffixes, suffix_weight)

    return {
        "prefixes": prefixes,
        "suffixes": suffixes,
        "prefix_totals": prefix_totals,
        "suffix_totals": suffix_totals,
    }
