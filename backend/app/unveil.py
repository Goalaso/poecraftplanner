"""Unveiling (Jun / Betrayal): which veiled modifier you actually get.

A Veiled Chaos Orb or Veiled Exalted Orb leaves a *veiled* prefix or
suffix on the item. Unveiling it at Jun offers a handful of concrete
modifiers drawn from that side's veiled pool, and you keep whichever one
you pick. So the question a crafter actually asks is not "what are the
odds of rolling this mod" but "what are the odds it is among the ones I
am OFFERED" -- being offered it is the same as having it.

Two facts in the data make this its own module rather than a corner of
the normal pool machinery:

  * Veiled modifiers live in RePoE's `unveiled` domain, NOT `item`, so
    `build_pool` never sees them. They cannot come from a Chaos Orb, an
    essence, a fossil or a Harvest reforge. Unveiling is the only source.
  * 211 of the 258 have a WEAKER twin in the `crafted` domain: the bench
    recipe that unveiling unlocks, which `list_available_mods` already
    surfaces as a crafted tier. The veiled modifier itself is strictly
    better and is not bench-craftable -- on boots the veiled hybrid is
    (25-30)% movement speed where the bench tops out at (18-20)%.
    Confirmed by the user.

Item level barely matters here: 257 of the 258 require level 60 and the
last requires level 1, so any ilvl 60+ item sees the whole pool. The
filter is applied anyway because it is one comparison and the
alternative is being quietly wrong on a low-level item.

## The offer model

`OFFER_COUNT` modifiers are drawn from the side's eligible pool, one at
a time, weighted by spawn weight, and **picking a modifier removes its
whole MOD GROUP from the bag**. So no two offers ever share a group:
boots never show two movement-speed hybrids at once.

That group rule comes from the user's own unveiling experience, not from
the data, and it is the load-bearing part of the model. It explains the
other thing they reported -- that a movement-speed option on boots, or a
physical-damage option on an attack weapon, is *basically guaranteed* to
appear. Nothing is special about those modifiers. Those sides simply
hold only four or five distinct GROUPS while three get offered, so a
group carrying half the weight can hardly fail to come up:

    Boots prefixes        7 mods /  5 groups   MovementVelocity     94.2%
    Bow prefixes          7 mods /  4 groups   LocalPhysicalDamage  98.6%
    Ring prefixes         5 mods /  2 groups   both groups         100.0%

The last line is the extreme case: with only two groups there are only
two possible offers, and you get both every time.

A consequence worth stating, because it is the actual crafting decision:
since at most ONE member of a group can be offered, a specific
movement-speed hybrid sits at 31.4%, and the way to reach 94.2% is to
accept all three. Widening within a group is free probability; widening
across groups is not.

## What is assumed, and what is known

KNOWN (user, from play): the group-exclusion rule, and that modifiers
already on the item are not offered -- which this models the same way,
by dropping that whole group from the pool before drawing.

ASSUMED: that the draw is weighted by spawn weight at all. RePoE stores
the pool and the weights but says nothing about how Jun picks from it.
`weighted=False` answers the uniform version instead, which is the only
reason that parameter exists. Note the two known-guaranteed cases do NOT
discriminate between them -- both models put boots movement speed and
bow physical damage near certainty -- so they are not evidence either
way, and this is still worth settling before a pipeline prices a craft
off the per-modifier numbers.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable

from app.repoe_data import RepoeIndex, effective_spawn_weight

#: How many modifiers Jun offers when you unveil. The effective number
#: is capped by the count of distinct GROUPS in the pool, not by the
#: count of modifiers, since one group can supply at most one offer.
OFFER_COUNT = 3

UNVEILED_DOMAIN = "unveiled"

#: Carried by every unveiled modifier and by nothing else, so it says
#: "veiled" rather than describing the mod. Dropped from the tag list a
#: caller displays.
_MARKER_TAG = "unveiled_mod"


@dataclasses.dataclass(frozen=True)
class VeiledMod:
    """One unveil outcome, already filtered to a specific base item."""

    mod_id: str
    name: str
    text: str
    generation_type: str
    required_level: int
    weight: int
    #: RePoE mod groups. Two modifiers sharing this can never be on the
    #: same item, and -- per the user -- can never be offered together
    #: either, which is what `p_offered` keys its exclusion on.
    groups: tuple[str, ...]
    tags: tuple[str, ...]


def veiled_pool(
    index: RepoeIndex, base_item: str, item_level: int = 100
) -> dict[str, list[VeiledMod]]:
    """Every veiled modifier that can be offered on `base_item`, split
    into "prefix" and "suffix" -- the two independent pools, since the
    veiled affix you are unveiling is already one or the other.

    Sorted heaviest first, which is also roughly most-likely-offered
    first, so the interesting rows are at the top without the caller
    having to sort.
    """
    base = index.base_items_by_name.get(base_item)
    if base is None:
        raise KeyError(base_item)
    return veiled_pool_for_tags(index, base.tags, base.excluded_mod_tags, item_level)


def veiled_pool_for_tags(
    index: RepoeIndex,
    base_tags: set[str] | frozenset[str],
    excluded_mod_tags: frozenset[str] = frozenset(),
    item_level: int = 100,
) -> dict[str, list[VeiledMod]]:
    """`veiled_pool` keyed on TAGS rather than a base item name.

    The planner works in tags -- it never carries the base's name, and
    adding one to its signature just to look the tags back up would be
    the wrong direction. This is the real implementation; the by-name
    version is the convenience wrapper for callers that do have a name
    (the API endpoints and the standalone calculator).
    """
    out: dict[str, list[VeiledMod]] = {"prefix": [], "suffix": []}
    for mod_id, mod in index.mods.items():
        if mod.get("domain") != UNVEILED_DOMAIN:
            continue
        side = mod.get("generation_type")
        if side not in out:
            continue
        if mod.get("required_level", 0) > item_level:
            continue
        weight = effective_spawn_weight(mod, base_tags, excluded_mod_tags)
        if weight <= 0:
            continue
        out[side].append(
            VeiledMod(
                mod_id=mod_id,
                name=mod.get("name", ""),
                text=mod.get("text", ""),
                generation_type=side,
                required_level=mod.get("required_level", 0),
                weight=weight,
                groups=tuple(mod.get("groups", [])),
                tags=tuple(t for t in mod.get("implicit_tags", []) if t != _MARKER_TAG),
            )
        )
    for side in out:
        out[side].sort(key=lambda m: (-m.weight, m.text))
    return out


def group_count(pool: Iterable[VeiledMod]) -> int:
    """Distinct mod groups, which is the real ceiling on how many
    modifiers can be offered."""
    return len({m.groups for m in pool})


def effective_offers(pool: Iterable[VeiledMod], offers: int = OFFER_COUNT) -> int:
    """How many modifiers actually get offered. Fewer than `offers` when
    the pool has fewer groups than that -- ring prefixes hold two groups,
    so unveiling one shows two options and no more."""
    return min(offers, group_count(pool))


def _p_miss(
    eligible: list[tuple[int, tuple[str, ...], bool]],
    undrawn_weight: int,
    draws: int,
) -> float:
    """P(no wanted modifier appears in the remaining `draws` offers).

    Each entry is (weight, groups, wanted). Picking an entry deletes
    every entry sharing its groups, so the denominator shrinks by a whole
    group at a time -- including any WANTED modifier that happens to
    share a group with an unwanted one, which is why the recursion
    carries the eligible list rather than a running weight total.

    Ordered sequences are enumerated rather than collapsed, because
    weighted sampling without replacement has a denominator that depends
    on WHICH modifiers came out, not just how many. The pool is at most
    18 deep and `draws` is 3, so this is a few thousand nodes.
    """
    if draws <= 0 or undrawn_weight <= 0:
        # Out of offers, or the bag emptied before the offers ran out.
        # Either way nothing wanted turned up.
        return 1.0
    acc = 0.0
    for weight, groups, wanted in eligible:
        if wanted:
            continue  # this branch is a hit, not a miss
        rest = [e for e in eligible if e[1] != groups]
        acc += (weight / undrawn_weight) * _p_miss(
            rest, sum(e[0] for e in rest), draws - 1
        )
    return acc


def p_offered(
    pool: list[VeiledMod],
    chosen: set[str] | frozenset[str],
    *,
    offers: int = OFFER_COUNT,
    weighted: bool = True,
) -> float:
    """P(at least one modifier in `chosen` is among the unveil offers).

    That IS the success probability, because the offers are a choice:
    anything offered can be taken. Several acceptable modifiers are an
    OR, and this counts their union correctly rather than adding
    per-modifier odds that overlap -- which matters most WITHIN a group,
    where the odds do not merely overlap but exclude each other.

    Modifiers already on the item are handled by the caller dropping
    their group from `pool` before calling, since the game will not offer
    a modifier that conflicts with one the item already carries.
    """
    if not pool or not chosen:
        return 0.0
    eligible = [
        ((m.weight if weighted else 1), m.groups, m.mod_id in chosen) for m in pool
    ]
    if not any(wanted for _, _, wanted in eligible):
        return 0.0  # nothing chosen lives in this pool
    return 1.0 - _p_miss(
        eligible, sum(w for w, _, _ in eligible), effective_offers(pool, offers)
    )


def is_veiled_resolution(resolution) -> bool:
    """Is this resolved target a veiled modifier?

    The resolver already tells us: it promotes the `unveiled` domain
    ahead of the exclusive ones, so a veiled target comes back with
    `source == "unveiled"` and nothing else does. Kept here rather than
    in the planner so the one definition serves both.
    """
    resolved = getattr(resolution, "resolved", None)
    return resolved is not None and resolved.source == UNVEILED_DOMAIN


def claimed_groups_of(
    resolutions: Iterable, exclude: object = None
) -> set[str]:
    """Mod GROUP names already spoken for by the item's other targets.

    Jun never offers a modifier that conflicts with one the item carries,
    so every group claimed elsewhere has to come out of the unveil pool
    before the odds mean anything. Groups are collected by NAME across
    BOTH sides, since two modifiers sharing any group are mutually
    exclusive wherever they sit.

    The planner-side twin of `main._claimed_groups`, which resolves raw
    text because that is all an API caller sends. Here the resolutions
    already carry `.groups`, so re-resolving would be slower and could
    disagree -- and those two disagreeing is exactly what the
    planner/endpoint cross-check in the verification plan looks for.
    """
    claimed: set[str] = set()
    for resolution in resolutions:
        if resolution is exclude:
            continue
        claimed.update(getattr(resolution, "groups", ()) or ())
    return claimed
