"""The static data influence crafting needs, and a startup check on it.

RePoE has no notion of influence as a field, a domain, or a base-item
property. A specific item's influence is per-instance runtime state, so
nothing in the data will ever hand it to us -- it has to be SYNTHESIZED by
injecting a `<slot>_<influence>` tag into a base's tags, after which
`effective_spawn_weight` and `build_pool` need no changes at all and the
1446 influence-exclusive mods light up with their real weights.

That leaves two pieces of genuinely new static data, both hand-written,
and one cross-check that keeps them honest.

WHY ITEM_CLASS_TO_SLOT CANNOT BE DERIVED
----------------------------------------
The tempting shortcut is to intersect a base's own tags with the slot
vocabulary: `{f"{t}_{infl}" for t in base.tags if ... in spawn_weight_tags}`.
It was tried and it is WRONG -- not by failing to match, which is what a
naive check looks for, but by matching the wrong thing silently:

  Two Hand Axe   -> axe_shaper         (the ONE-HANDED pool)
  Two Hand Mace  -> mace_shaper        (likewise)
  Two Hand Sword -> sword_shaper       (likewise)
  Rune Dagger    -> dagger_shaper      (the plain-dagger pool)
  Warstaff       -> staff_shaper AND warstaff_shaper (ambiguous)

`2h_axe`, `2h_mace`, `2h_sword` and `rune_dagger` are carried as a tag by
no base at all, while `axe`/`mace`/`sword` are carried by both the 1H and
2H classes. And the slots PARTITION rather than nest -- 105 mods are
`2h_axe_*`-only, 105 are `axe_*`-only, 73 are both -- so exactly one tag
must be injected per class, and only a table can say which.

THE CROSS-CHECK, AND WHAT IT CAUGHT
-----------------------------------
Influence membership has a second, independent signal: the affix name.
Exactly 12 names cover it, two per influence. Identifying by affix name is
the same trick `base_catalog.is_delve_drop_only` already uses for Delve.

Writing that agreement down as an assertion immediately caught something
two separate investigations had both asserted was true -- that the
name-derived and tag-derived sets are identical at 1446 each. They are
not. **1446 mods are tag-gated and rollable; a further 256 carry an
influence affix name but have weight 0 on EVERY tag, including their own
influence tag** (e.g. `AddedColdDamageToSpellsAndAttacksUber1__`, "The
Shaper's", `ring_shaper: 0`, `default: 0`).

So the relationship is `tag-set is a strict subset of name-set`, and the
256 remainder matters:

- They can never enter a pool, even with the tag injected, so they cannot
  pollute a delta -- the 1446 figure the payload is sized on is right.
- But they ARE already resolvable today through `other_item_mods`' ungated
  text match, exactly like the 247 Elevated mods, which means a user can
  name one as a target and get a plan for something no modelled mechanic
  produces. They belong in the same refusal as Elevated.

Hence two predicates, deliberately distinct: `is_influence_mod` (by name,
broad, "this is influence-flavoured") and `is_rollable_influence_mod`
(has a nonzero influence tag, "a pool can actually contain this").
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    # Type-only: a RUNTIME import would make this module and repoe_data
    # circular, and the dependency has to run the other way -- repoe_data
    # imports `is_influence_mod` so `tier_ladder` can exclude influence
    # mods, and `influence_tier_ladder` lives beside the other ladders.
    from app.repoe_data import RepoeIndex

# Positional key for the precomputed payload's influence deltas. FROZEN
# once shipped: the wire format stores an index into this tuple, not a
# name, so reordering it silently remaps every delta.
INFLUENCE_ORDER = ("shaper", "elder", "crusader", "eyrie", "basilisk", "adjudicator")

# The data uses GGG's INTERNAL conqueror names; the game, the wiki and our
# own item parser (`item_parser._INFLUENCE_RE`) use the user-facing ones.
# Shaper/Elder/Crusader happen to agree; the other three do not, and
# nothing in the repo translated between them before this.
DISPLAY_BY_INTERNAL = {
    "shaper": "Shaper",
    "elder": "Elder",
    "crusader": "Crusader",
    "eyrie": "Redeemer",
    "basilisk": "Hunter",
    "adjudicator": "Warlord",
}
INTERNAL_BY_DISPLAY = {v: k for k, v in DISPLAY_BY_INTERNAL.items()}

# 24 gear item classes -> 23 influence slots. See the module docstring for
# why this cannot be derived from base tags. `One Hand Sword` and
# `Thrusting One Hand Sword` share `sword`, which is the only many-to-one
# entry; every other class has its own slot.
ITEM_CLASS_TO_SLOT = {
    "Amulet": "amulet",
    "Belt": "belt",
    "Body Armour": "body_armour",
    "Boots": "boots",
    "Bow": "bow",
    "Claw": "claw",
    "Dagger": "dagger",
    "Gloves": "gloves",
    "Helmet": "helmet",
    "One Hand Axe": "axe",
    "One Hand Mace": "mace",
    "One Hand Sword": "sword",
    "Quiver": "quiver",
    "Ring": "ring",
    # Its own pool, NOT `dagger` -- 89 mods are rune-dagger-only.
    "Rune Dagger": "rune_dagger",
    "Sceptre": "sceptre",
    "Shield": "shield",
    "Staff": "staff",
    "Thrusting One Hand Sword": "sword",
    # The four `2h_*` slots no base carries as a tag.
    "Two Hand Axe": "2h_axe",
    "Two Hand Mace": "2h_mace",
    "Two Hand Sword": "2h_sword",
    "Wand": "wand",
    # Its own pool, NOT `staff`, even though Warstaff bases carry both
    # tags (and 3 of them carry neither).
    "Warstaff": "warstaff",
}

# The orb that confers each influence. Two live under `.../Currency/` and
# four under `.../AtlasExiles/`, which is why `currency.REPOE_ID_TO_SLUG`
# needs explicit entries for the latter four -- `build_currency_names` only
# walks the Currency prefix, so without them these price as None.
#
# Mechanically these are the reason influence has a PRICED acquisition route
# at all: an influence orb works on any item that has no influence yet, and
# the influence it confers survives every later modification (the wiki is
# explicit that scouring does not remove it). So "orb a plain base, then
# craft it normally" costs exactly one orb, whatever the crafting does
# afterwards -- a real upper bound on what influence should cost, against a
# traded influenced base whose market price has no reliable signal.
INFLUENCE_ORB_ID = {
    "shaper": "Metadata/Items/Currency/CurrencyAddModToRareShaper",
    "elder": "Metadata/Items/Currency/CurrencyAddModToRareElder",
    "crusader": "Metadata/Items/AtlasExiles/AddModToRareCrusader",
    "eyrie": "Metadata/Items/AtlasExiles/AddModToRareRedeemer",
    "basilisk": "Metadata/Items/AtlasExiles/AddModToRareHunter",
    "adjudicator": "Metadata/Items/AtlasExiles/AddModToRareWarlord",
}

# Affix name -> internal influence. The independent signal validate() uses.
INFLUENCE_BY_AFFIX_NAME = {
    "The Shaper's": "shaper",
    "of Shaping": "shaper",
    "The Elder's": "elder",
    "of the Elder": "elder",
    "Crusader's": "crusader",
    "of the Crusade": "crusader",
    "Redeemer's": "eyrie",
    "of Redemption": "eyrie",
    "Hunter's": "basilisk",
    "of the Hunt": "basilisk",
    "Warlord's": "adjudicator",
    "of the Conquest": "adjudicator",
}

# Elevated modifiers: 247 mods across these 12 names. They carry weight 0
# on EVERY tag, including their own influence tag, so injecting a tag can
# never pull them into a pool -- but `other_item_mods`' ungated text match
# already resolves them today, with no mechanic behind them (they come from
# the Orb of Dominance, unimplemented). Named here so a target can be
# refused explicitly rather than silently planned as if it were rollable.
ELEVATED_AFFIX_NAMES = frozenset({
    "Elevated Shaper's", "of Elevated Shaping",
    "Elevated Elder's", "of the Elevated Elder",
    "Elevated Crusader's", "of the Elevated Crusade",
    "Elevated Redeemer's", "of Elevated Redemption",
    "Elevated Hunter's", "of the Elevated Hunt",
    "Elevated Warlord's", "of the Elevated Conquest",
})

# Expected counts for RePoE 3.29.3.1.4, asserted by validate(). Not
# numbers to keep in step by hand -- a mismatch means the data moved and
# the tables need re-deriving, which is exactly what the check is for.
#
# ROLLABLE: has a nonzero <slot>_<influence> weight, so an influenced pool
# can contain it. This is what the payload deltas are sized on (1446).
EXPECTED_ROLLABLE_COUNTS = {
    "shaper": 304, "elder": 276, "adjudicator": 233,
    "crusader": 232, "basilisk": 203, "eyrie": 198,
}
# UNROLLABLE: influence affix name, but weight 0 on every tag including its
# own influence tag (256 total). Already resolvable via `other_item_mods`,
# with no mechanic behind them -- refuse these like Elevated mods.
EXPECTED_UNROLLABLE_COUNTS = {
    "elder": 72, "shaper": 64, "crusader": 40,
    "eyrie": 30, "basilisk": 28, "adjudicator": 22,
}


def influence_tag(item_class: str, influence: str) -> str:
    """The `<slot>_<influence>` tag to inject for this class, e.g.
    ("Two Hand Axe", "shaper") -> "2h_axe_shaper"."""
    try:
        slot = ITEM_CLASS_TO_SLOT[item_class]
    except KeyError:
        raise KeyError(
            f"no influence slot for item class {item_class!r} -- add it to "
            "ITEM_CLASS_TO_SLOT (see this module's docstring on why it can't "
            "be derived)"
        ) from None
    return f"{slot}_{influence}"


def influence_of_mod(mod: dict) -> str | None:
    """Which influence this mod belongs to, by affix name, or None.

    Name-based rather than tag-based so it works on a mod in isolation,
    with no base or injected tag in hand -- which is what the resolver and
    the validation refusals need.
    """
    return INFLUENCE_BY_AFFIX_NAME.get(mod.get("name") or "")


def is_influence_mod(mod: dict) -> bool:
    """Influence-flavoured by affix name. Broad on purpose: includes the
    256 that carry the name but can never roll (see module docstring)."""
    return (mod.get("name") or "") in INFLUENCE_BY_AFFIX_NAME


def is_rollable_influence_mod(mod: dict) -> bool:
    """Has a nonzero `<slot>_<influence>` weight, so an influenced pool can
    actually contain it. This is the predicate the pools and the payload
    deltas are built from; `is_influence_mod` is the one the refusals use."""
    return any(
        w.get("weight", 0) > 0 and w["tag"].rsplit("_", 1)[-1] in DISPLAY_BY_INTERNAL
        for w in mod.get("spawn_weights", [])
    )


def is_elevated_mod(mod: dict) -> bool:
    return (mod.get("name") or "") in ELEVATED_AFFIX_NAMES


def validate(index: RepoeIndex) -> None:
    """Fail loudly at startup if either table has gone stale.

    Four independent assertions, each catching a different kind of drift:
    a renamed/added slot, an unmapped item class, a renamed affix, and the
    one structural property the whole design rests on (that an influence
    mod's ONLY nonzero spawn tag is its influence tag, which is what makes
    injecting the tag both necessary and sufficient).
    """
    missing_tags = [
        tag
        for slot in sorted(set(ITEM_CLASS_TO_SLOT.values()))
        for influence in INFLUENCE_ORDER
        for tag in (f"{slot}_{influence}",)
        if tag not in index.spawn_weight_tags
    ]
    if missing_tags:
        raise RuntimeError(
            f"influence: {len(missing_tags)} composite tag(s) absent from the data, "
            f"e.g. {missing_tags[:3]} -- ITEM_CLASS_TO_SLOT is stale"
        )

    by_name: dict[str, set[str]] = {i: set() for i in INFLUENCE_ORDER}
    by_tag: dict[str, set[str]] = {i: set() for i in INFLUENCE_ORDER}
    for mod_id, mod in index.explicit_mods.items():
        name_influence = influence_of_mod(mod)
        if name_influence is not None:
            by_name[name_influence].add(mod_id)
        tag_influences = {
            w["tag"].rsplit("_", 1)[-1]
            for w in mod.get("spawn_weights", [])
            if w.get("weight", 0) > 0 and w["tag"].rsplit("_", 1)[-1] in by_tag
        }
        if len(tag_influences) > 1:
            raise RuntimeError(
                f"influence: {mod_id} carries weight for more than one influence "
                f"({sorted(tag_influences)}) -- the one-influence-per-mod assumption "
                "the delta payload is keyed on no longer holds"
            )
        for influence in tag_influences:
            by_tag[influence].add(mod_id)
            # The design rests on this: the influence tag is the SOLE gate,
            # so injecting it is sufficient and no normal base tag can
            # leak an influence mod into an ordinary pool.
            others = [
                w["tag"]
                for w in mod.get("spawn_weights", [])
                if w.get("weight", 0) > 0
                and w["tag"].rsplit("_", 1)[-1] not in by_tag
            ]
            if others:
                raise RuntimeError(
                    f"influence: {mod_id} has nonzero weight on non-influence tag(s) "
                    f"{others} -- it would leak into an un-influenced pool"
                )

    for influence in INFLUENCE_ORDER:
        # Every TAGGED mod must also be NAMED. The reverse does not hold --
        # 256 mods are named but untagged, and that asymmetry is the whole
        # reason two predicates exist. A tag-only mod would mean an affix
        # name we don't know about, i.e. INFLUENCE_BY_AFFIX_NAME is stale.
        tag_only = sorted(by_tag[influence] - by_name[influence])
        if tag_only:
            raise RuntimeError(
                f"influence: {len(tag_only)} {influence} mod(s) have an influence "
                f"spawn tag but an unrecognised affix name, e.g. {tag_only[:3]} -- "
                "INFLUENCE_BY_AFFIX_NAME is stale"
            )
        rollable, expected = len(by_tag[influence]), EXPECTED_ROLLABLE_COUNTS[influence]
        if rollable != expected:
            raise RuntimeError(
                f"influence: {influence} has {rollable} rollable mods, expected "
                f"{expected} -- the data moved; re-derive the tables and update "
                "EXPECTED_ROLLABLE_COUNTS"
            )
        unrollable = len(by_name[influence] - by_tag[influence])
        if unrollable != EXPECTED_UNROLLABLE_COUNTS[influence]:
            raise RuntimeError(
                f"influence: {influence} has {unrollable} named-but-unrollable mods, "
                f"expected {EXPECTED_UNROLLABLE_COUNTS[influence]} -- update "
                "EXPECTED_UNROLLABLE_COUNTS"
            )
