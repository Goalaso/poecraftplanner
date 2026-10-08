#!/usr/bin/env python3
"""Build data/delve_mod_bases.json: which bases each drop-only Delve
modifier can appear on.

WHY THIS IS A SEPARATE, HAND-SOURCED FILE
-----------------------------------------
Delve drop-only mods ("Subterranean" prefixes, "of the Underground"
suffixes, required_level 60) never roll: they arrive pre-rolled on items
found in the Azurite Mine. RePoE therefore records them with
`spawn_weights: [{"tag": "default", "weight": 0}]` and an empty
`generation_weights`, so nothing in RePoE says which bases they can turn
up on. Verified exhaustively: every field of those 89 mod records, all
five files of our RePoE export, and the `mods_by_base.json` published by
the lvlvllvlvllvlvl RePoE fork, which contains 0 of the 89 because it is
generated from the same zero spawn weights. The PoE wiki lists the mods
and their thematic delve nodes, but not the item classes.

Craft of Exile (craftofexile.com) maintains this mapping by hand, and
this script transcribes the delve portion of it into our own file, keyed
by OUR RePoE mod ids so it stays valid across RePoE updates. Credit to
Craft of Exile for the underlying curation.

The result is a small set of facts about the game (mod X appears on item
class Y), not a copy of their dataset: their modifier ids, schema, tier
data, prices and everything else are discarded.

HOW THE JOIN WORKS, AND WHY IT IS FUSSY
---------------------------------------
Their `id_mgroup == "12"` is the Delve group (83 modifiers), to be paired
with our 89 drop-only mods. The obvious key, (modgroup, affix), is NOT
unique: 52 of our 89 share one with at least one sibling, because a RePoE
group is a mutual-exclusion set and the whole point of it is that several
mods live there. Pairing on it alone hands one modifier's base list to
every sibling, which is how "+2 to Level of Socketed Minion Gems" and
"Lose Mana per second" both came to be offered on Boots.

So the join runs in stages, and EVERY stage requires a 1:1 pairing and
consumes both sides before the next one runs:

  1. (modgroup, affix, stat lines).   Their text joins stats with ", "
     and ours with newlines, in a different order, so lines are compared
     as a sorted multiset rather than as one string.
  2. Roll values, for text that is identical by construction: the
     one-hand and two-hand halves of a hybrid damage mod differ only in
     their numbers, which their `tiers[].nvalues` carries exactly. Works
     for the weapon-local hybrids; their SPELL numbers were never
     refreshed after a rebalance, so those fall through to stage 3.
  3. The RESTRICTION each side declares, for pairs identical in wording
     whose values cannot be compared because theirs are stale. Every such
     pair is one mod split in two by where it can appear -- one-hand
     versus two-hand, body armour versus amulet -- which RePoE states in
     the mod id (`...TwoHandDelve`, `...AmuletZombieDelve`) and they
     state in the base list itself. Cross-checked against stage 2: on all
     eight one-hand/two-hand pairs that exact roll values resolve, this
     rule picks the same partner.
  4. (modgroup, affix) alone, for a mod whose wording they have not
     refreshed (their Raging Spirits mod still says "a Unique Enemy"
     where ours says "a Rare or Unique Enemy").
  5. (affix, stat lines) alone, for a mod they file under a different
     group than RePoE does (DoomGainRate is `AllDamage` to RePoE and
     `HexDoomGain` to them).

Whatever is left over is DROPPED rather than guessed at, and
`_delve_allowed` then refuses to offer it anywhere. That currently costs
82 of 89 mods paired and seven set aside: six "...DelveInverted" drawbacks
("Leeched by Enemy as Life", "Lose Mana per second") that Craft of Exile
does not list at all, and one added-physical-spell-damage mod for which
they carry only the hybrid version. Rerun after a RePoE update and read
the summary: a drop in the paired count means the wording moved and a
stage needs revisiting, not that mods left the game.

Their base vocabulary is item-class-level with armour split by attribute
("Boots (STR/DEX)"), which maps onto our item_class plus a base tag.

  python scripts/build_delve_bases.py <path to poec_data.json>
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.repoe_data import build_index, load  # noqa: E402

OUT = ROOT / "data" / "delve_mod_bases.json"

# Their base vocabulary -> ours. An entry is (item_class, required tag):
# armour is split by attribute on their side and by tag on ours, so the
# tag half is what distinguishes "Boots (STR)" from "Boots (DEX)".
ATTRIBUTE_TAGS = {
    "STR": "str_armour",
    "DEX": "dex_armour",
    "INT": "int_armour",
    "STR/DEX": "str_dex_armour",
    "STR/INT": "str_int_armour",
    "DEX/INT": "dex_int_armour",
    "STR/DEX/INT": "str_dex_int_armour",
    "Ward": "ward_armour",
}

# Names that are a specific BASE ITEM on their side rather than a class.
SPECIFIC_BASES = {"Convoking Wand", "Bone Ring", "Unset Ring", "Bone Spirit Shield"}

# Stage 3. Item classes that make a base two-handed, so "which half of
# this 1H/2H pair is it" can be asked of a base list as well as of a mod
# id. Their spell-damage numbers are years out of date, so handedness is
# the only sound way left to tell those two apart.
TWO_HANDED = {
    "Bow",
    "Fishing Rod",
    "Staff",
    "Two Hand Axe",
    "Two Hand Mace",
    "Two Hand Sword",
    "Warstaff",
}

# A number or a range: "35", "(30-50)", "-3", "(1.5-2)".
NUMBER = r"-?\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?"


def translate_base(name: str) -> dict | None:
    """One of their base names as a rule we can evaluate against a base."""
    if name in SPECIFIC_BASES:
        return {"base_item": name}
    m = re.fullmatch(r"(.+?) \((.+)\)", name)
    if m:
        item_class, attribute = m.group(1), m.group(2)
        tag = ATTRIBUTE_TAGS.get(attribute)
        if tag is None:
            return None
        return {"item_class": item_class, "tag": tag}
    return {"item_class": name}


def stat_lines(text: str) -> tuple[str, ...]:
    """A mod's wording reduced to something comparable across the two
    sources: numbers become '#', case and punctuation go, and the stat
    lines are SORTED, so their comma-joined order and our newline order
    stop mattering."""
    out = []
    for part in re.split(r"\n|, (?=[A-Z#+])", text):
        cleaned = re.sub(r"\(?" + NUMBER + r"\)?", "#", part)
        cleaned = re.sub(r"[^a-z#]+", "", cleaned.lower())
        if cleaned:
            out.append(cleaned)
    return tuple(sorted(out))


def our_values(text: str) -> tuple[tuple[float, float], ...]:
    """Every roll range in one of OUR mod texts, as sorted (lo, hi)."""
    out = []
    for raw in re.findall(r"\(" + NUMBER + r"\)|" + NUMBER, text):
        raw = raw.strip("()")
        lo, sep, hi = raw.lstrip("-").partition("-")
        sign = -1.0 if raw.startswith("-") else 1.0
        try:
            low = sign * float(lo)
            out.append((low, float(hi)) if sep else (low, low))
        except ValueError:
            continue
    return tuple(sorted(out))


def their_values(entry: dict, tiers: dict) -> tuple[tuple[float, float], ...]:
    """The same, from their `tiers` table. Every base they list carries the
    same numbers, so the first one speaks for all of them."""
    for per_base in tiers.get(entry["id_modifier"], {}).values():
        if not per_base:
            continue
        out = []
        for v in json.loads(per_base[0]["nvalues"]):
            if isinstance(v, list):
                out.append((float(v[0]), float(v[1])))
            else:
                out.append((float(v), float(v)))
        return tuple(sorted(out))
    return ()


def bucket(mods: list, entries: list, our_key, their_key) -> dict:
    """Group both sides under a shared key: {key: (our mods, their entries)}."""
    out: dict = defaultdict(lambda: ([], []))
    for m in mods:
        for k in our_key(m):
            out[k][0].append(m)
    for e in entries:
        for k in their_key(e):
            out[k][1].append(e)
    return out


def pair_uniquely(buckets: dict, ours_left: dict, theirs_left: dict, matched: dict, stage: int):
    """Commit only the buckets holding exactly one unmatched mod on each
    side, and consume both. Anything more crowded is left to a later,
    narrower stage -- that restraint is what makes this join trustworthy,
    since the alternative is handing a base list to a mod that merely
    resembles its owner."""
    for mods, entries in buckets.values():
        free_mods = [m for m in mods if m["id"] in ours_left]
        free_entries = [e for e in entries if e["id_modifier"] in theirs_left]
        if len(free_mods) == 1 and len(free_entries) == 1:
            matched[free_mods[0]["id"]] = (free_entries[0], stage)
            del ours_left[free_mods[0]["id"]]
            del theirs_left[free_entries[0]["id_modifier"]]


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    source = Path(sys.argv[1])
    payload = json.loads(source.read_text(encoding="utf-8").split("=", 1)[1])

    repoe = load()
    index = build_index(repoe)
    ours = [
        m
        for m in index.mods.values()
        if m.get("domain") == "item"
        and m.get("name") in ("Subterranean", "of the Underground")
        and m.get("generation_type") in ("prefix", "suffix")
    ]

    bases = {b["id_base"]: b["name_base"] for b in payload["bases"]["seq"]}
    mod_bases = payload["modbases"]
    tiers = payload["tiers"]
    delve = [m for m in payload["modifiers"]["seq"] if m["id_mgroup"] == "12"]

    ours_left = {m["id"]: m for m in ours}
    theirs_left = {e["id_modifier"]: e for e in delve}
    matched: dict[str, tuple[dict, int]] = {}

    def groups(m: dict) -> list:
        return [(g, m["generation_type"]) for g in m.get("groups", [])]

    def our_restriction(m: dict) -> str:
        """What RePoE's mod id says this variant is limited to. Empty means
        the unrestricted half of the pair, which is a real answer: it is
        what pairs with the sibling entry once the marked one is taken."""
        if "TwoHand" in m["id"]:
            return "two-handed"
        if "Amulet" in m["id"]:
            return "amulet"
        return ""

    def their_restriction(e: dict) -> str:
        """The same, read off the base list they publish."""
        names = {bases.get(b) for b in mod_bases.get(e["id_modifier"], [])}
        classes = {n.split(" (")[0] for n in names if n}
        if not classes:
            return ""
        if classes <= TWO_HANDED:
            return "two-handed"
        if classes == {"Amulet"}:
            return "amulet"
        return ""

    stages = [
        # 1. group + affix + wording
        (
            lambda m: [(g, a, stat_lines(m["text"])) for g, a in groups(m)],
            lambda e: [(e["modgroup"], e["affix"], stat_lines(e["name_modifier"]))],
        ),
        # 2. ... then roll values, which separate 1H from 2H hybrids
        (
            lambda m: [(g, a, our_values(m["text"])) for g, a in groups(m)],
            lambda e: [(e["modgroup"], e["affix"], their_values(e, tiers))],
        ),
        # 3. ... then the restriction each side declares
        (
            lambda m: [(g, a, stat_lines(m["text"]), our_restriction(m)) for g, a in groups(m)],
            lambda e: [
                (e["modgroup"], e["affix"], stat_lines(e["name_modifier"]), their_restriction(e))
            ],
        ),
        # 4. ... then group + affix alone, for wording they never refreshed
        (groups, lambda e: [(e["modgroup"], e["affix"])]),
        # 5. ... then wording alone, for mods they file under another group
        (
            lambda m: [(m["generation_type"], stat_lines(m["text"]))],
            lambda e: [(e["affix"], stat_lines(e["name_modifier"]))],
        ),
    ]
    for stage, (our_key, their_key) in enumerate(stages, start=1):
        pair_uniquely(
            bucket(ours, delve, our_key, their_key), ours_left, theirs_left, matched, stage
        )

    mapping: dict[str, list[dict]] = {}
    provenance: dict[str, dict] = {}
    unknown_bases: set[str] = set()
    for mod_id, (entry, stage) in matched.items():
        rules: list[dict] = []
        for bid in mod_bases.get(entry["id_modifier"], []):
            name = bases.get(bid)
            if name is None:
                continue
            rule = translate_base(name)
            if rule is None:
                unknown_bases.add(name)
                continue
            if rule not in rules:
                rules.append(rule)
        if not rules:
            continue
        mapping[mod_id] = rules
        provenance[mod_id] = {"coe": entry["id_modifier"], "stage": stage}

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps(
            {
                "_source": (
                    "Base eligibility transcribed from craftofexile.com's curated delve "
                    "mod data (mgroup 12), keyed to RePoE mod ids. RePoE itself records "
                    "these mods with zero spawn weights and so cannot say which bases "
                    "they drop on. Credit to Craft of Exile."
                ),
                "_matching": (
                    "Every mod here was paired 1:1 with exactly one of their modifiers; "
                    "`matching` records which, and at which stage of the join (see "
                    "scripts/build_delve_bases.py). A mod that could not be paired "
                    "unambiguously is absent rather than given a sibling's bases."
                ),
                "repoe_version": repoe.version,
                "matching": provenance,
                "mods": mapping,
            },
            indent=1,
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    by_stage: dict[int, int] = defaultdict(int)
    for _, stage in matched.values():
        by_stage[stage] += 1
    print(f"our drop-only mods : {len(ours)}")
    print(f"CoE delve entries  : {len(delve)}")
    print(
        f"paired             : {len(matched)}  "
        + "  ".join(f"stage{s}={by_stage[s]}" for s in sorted(by_stage))
    )
    print(f"with base rules    : {len(mapping)}")
    print(f"wrote              : {OUT}")
    for stage in (3, 4, 5):
        rows = [(mid, e) for mid, (e, s) in matched.items() if s == stage]
        if rows:
            print(f"\nstage {stage} pairings (review these):")
            for mid, e in sorted(rows):
                print(f"   {mid:<48} <- {e['id_modifier']} {e['name_modifier'][:44]}")
    if ours_left:
        print(f"\nunpaired mods of ours ({len(ours_left)}), not offered anywhere:")
        for mid, m in sorted(ours_left.items()):
            print(f"   {mid:<48} {m['text'].splitlines()[0][:50]}")
    if theirs_left:
        print(f"\nunpaired CoE entries ({len(theirs_left)}):")
        for eid, e in sorted(theirs_left.items()):
            print(f"   {eid:<7} {e['affix']:<7} {e['modgroup']:<32} {e['name_modifier'][:42]}")
    if unknown_bases:
        print(f"\nunrecognised base names: {sorted(unknown_bases)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
