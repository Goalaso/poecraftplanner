"""ALGORITHM_PLAN.md §2 — resolving a pasted/typed target mod line into a
concrete mod family, tier ladder, and reachability check.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.influence import INFLUENCE_ORDER
from app.repoe_data import (
    is_delve_drop_only,
    EXCLUSIVE_DOMAINS,
    RepoeIndex,
    effective_spawn_weight,
    essence_tier_ladder,
    exclusive_tier_ladder,
    influence_tier_ladder,
    other_item_mods,
    tier_ladder,
)

# Matches an optional sign + a parenthesized numeric range, e.g. "+(115-129)"
# or "(64.1-96)" — RePoE's own mod `text` template format.
_RANGE_RE = re.compile(r"[+-]?\(\s*-?\d+(?:\.\d+)?\s*-\s*-?\d+(?:\.\d+)?\s*\)")
# Matches any remaining standalone signed/unsigned number, e.g. the leading
# "89.8" in a live item tooltip's "89.8(64.1-96)" current-value-plus-range
# format, which RePoE's template doesn't have but pasted item text does.
_NUMBER_RE = re.compile(r"[+-]?\d+(?:\.\d+)?")
# Captures a parenthesized value range's bounds, e.g. "(56-60)" -> (56, 60),
# for matching a pasted mod's rolled range against a candidate mod's stats.
_VALUE_RANGE_RE = re.compile(r"\(\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*\)")
# PoE's advanced tooltip appends this to stats that don't scale with item
# quality/quantity modifiers (e.g. "Has 1 Abyssal Socket — Unscalable
# Value") — it's a live-UI annotation, not part of RePoE's template text.
_UNSCALABLE_SUFFIX_RE = re.compile(r"\s*[—\-–]\s*Unscalable Value\s*$", re.IGNORECASE)


def normalize_line(text: str) -> str:
    """Strip all numeric content from a single line so a live item
    tooltip line and RePoE's flat mod template compare equal regardless
    of value/range formatting.
    """
    text = _UNSCALABLE_SUFFIX_RE.sub("", text)
    text = _RANGE_RE.sub("", text)
    text = _NUMBER_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def text_skeleton(text: str) -> str:
    """Skeleton for a (possibly multi-line) mod's full text, order-
    independent across lines.

    Found via real-item testing: a multi-stat mod's line order in a live
    tooltip doesn't always match RePoE's `text` field order (e.g. a
    veiled Area-of-Effect-and-gem-level mod lists "Area of Effect" first
    in RePoE but displays gem level first in-game). Sorting the
    per-line skeletons before joining makes matching immune to that.
    """
    lines = sorted(l for line in text.split("\n") if (l := normalize_line(line)))
    return "\n".join(lines)


def _extract_value_ranges(text: str) -> list[tuple[float, float]]:
    """Every parenthesized range in `text`, in order — a "Adds X to Y
    Damage"-style mod has TWO (one for the min-damage roll, one for the
    max-damage roll), and different tiers of the same family can share
    the first range while differing only in the second (e.g.
    SpellAddedLightningDamage2 "Adds (1-2) to (22-23)..." vs tier 3
    "Adds (1-2) to (36-38)...") — comparing only the first range (a
    previous version of this function did, via `.search()` instead of
    `.findall()`) makes such tiers indistinguishable. Comparing the full
    ordered list disambiguates them correctly."""
    return [(float(lo), float(hi)) for lo, hi in _VALUE_RANGE_RE.findall(text)]


def _ranges_match(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> bool:
    return len(a) == len(b) and all(
        abs(a_lo - b_lo) < 1e-6 and abs(a_hi - b_hi) < 1e-6 for (a_lo, a_hi), (b_lo, b_hi) in zip(a, b)
    )


def _extract_plain_values(text: str) -> list[float]:
    """Every standalone number in `text` NOT inside a parenthesized
    range — the "plain rolled value" counterpart to
    `_extract_value_ranges`, for input that carries a real rolled value
    but no `(min-max)` annotation of its own (e.g. a manually-typed
    target mod, or any caller that didn't preserve a tooltip's own
    range annotation). Strips parenthesized ranges first so their own
    bounds don't get double-counted as "plain" values."""
    return [float(v) for v in _NUMBER_RE.findall(_RANGE_RE.sub("", text))]


def _values_within_ranges(values: list[float], ranges: list[tuple[float, float]]) -> bool:
    """Positional containment check — the containment counterpart to
    `_ranges_match`'s equality check, for comparing an observed plain
    value against a candidate's own template range rather than another
    range."""
    return len(values) == len(ranges) and all(
        lo - 1e-6 <= v <= hi + 1e-6 for v, (lo, hi) in zip(values, ranges)
    )


def _match_by_rolled_range(candidates: list[dict], raw_text: str) -> dict | None:
    """Of `candidates` (same family/base), find the one whose own
    template `text` matches the value(s) actually rolled in `raw_text` —
    used to identify a specific tier/mechanic-exclusive entry when no
    tier annotation is given (real PoE tooltips never annotate
    essence/exclusive-domain mods with a tier at all, and a reroll-ladder
    entry may not have an explicit tier claim from the caller either).

    Compares against each candidate's own `text` field (already in
    display units) rather than its internal `stats` — found necessary
    via real-item testing: a stat can be stored in different units than
    what's actually displayed (e.g. life regeneration's `stats` value is
    per-MINUTE while its displayed text says "per second"), so comparing
    the observed value against raw `stats` directly is unreliable in a
    way comparing against the template text isn't.

    Also handles a mod with a single FIXED value and no range at all
    (e.g. "18% reduced Attribute Requirements", no parenthesized range to
    extract) via an exact normalized-text match instead — `raw_text`
    without a range means there's nothing to compare numerically, so the
    whole line has to match one candidate's text exactly.

    If neither of those fires — `raw_text` has no range of its own and
    isn't an exact fixed-text match — but it does carry plain rolled
    value(s) (no parens, e.g. a manually-typed target mod, or any caller
    that dropped a tooltip's own range annotation), fall back to
    checking those values against each candidate's own template range by
    containment rather than equality. Found necessary via real-item
    testing: without this, a plain rolled value could get silently
    trusted against a family it doesn't actually belong to elsewhere in
    the resolution chain (see `_resolve_exclusive_single_or_by_range`) —
    this containment check is what actually catches that a value like
    31 doesn't fit a candidate's real (24-28) range.
    """
    observed_ranges = _extract_value_ranges(raw_text)
    if observed_ranges:
        matches = [
            m
            for m in candidates
            if _ranges_match(_extract_value_ranges(m.get("text", "")), observed_ranges)
        ]
        return matches[0] if len(matches) == 1 else None

    normalized_raw = raw_text.strip().lower()
    exact_matches = [m for m in candidates if m.get("text", "").strip().lower() == normalized_raw]
    if len(exact_matches) == 1:
        return exact_matches[0]

    observed_values = _extract_plain_values(raw_text)
    if observed_values:
        contained = [
            m
            for m in candidates
            if _values_within_ranges(observed_values, _extract_value_ranges(m.get("text", "")))
        ]
        return contained[0] if len(contained) == 1 else None
    return None


# Skeleton-text -> type-family reverse index, built once per RepoeIndex and
# cached here. Safe because exactly one RepoeIndex is built at process
# startup and reused for the process lifetime (see app/main.py).
_skeleton_cache: dict[int, dict[str, set[str]]] = {}


def _skeleton_index(index: RepoeIndex) -> dict[str, set[str]]:
    cached = _skeleton_cache.get(id(index))
    if cached is not None:
        return cached
    built: dict[str, set[str]] = {}
    # explicit_mods includes essence-only mods (real text to match against,
    # just not reachable by random rolling); every exclusive_mods domain
    # (unveiled/delve/mercenary/...) adds its mechanic-exclusive mods too.
    pools = [index.explicit_mods, *index.exclusive_mods.values()]
    for pool in pools:
        for mod in pool.values():
            text = mod.get("text")
            if not text:
                continue
            built.setdefault(text_skeleton(text), set()).add(mod["type"])
    _skeleton_cache[id(index)] = built
    return built


@dataclass
class TierEntry:
    mod_id: str
    name: str
    text: str
    required_level: int
    tier: int | None
    """1-indexed position in the reroll ladder. None for a mechanic-
    exclusive entry (essence/unveiled/delve/mercenary/...) — those aren't
    part of the numbered sequence (see repoe_data.tier_ladder's
    docstring)."""
    reachable: bool
    source: str
    """"reroll" | "essence" | "crafted" (bench-craft-only, see
    resolve_crafted_target_mod) | one of EXCLUSIVE_DOMAINS."""
    is_essence_only: bool
    essence_names: list[str]
    weight: int | None
    """Effective spawn_weight on this base, for reroll-ladder entries only
    (mechanic-exclusive mods aren't reached by weighted rolling, so a
    weight number for them wouldn't mean the same thing — see
    ALGORITHM_PLAN.md's weight-display note)."""


@dataclass
class TargetModResolution:
    raw_text: str
    base_item: str
    type_family: str | None = None
    generation_type: str | None = None
    groups: list[str] | None = None
    tier_ladder: list[TierEntry] | None = None
    essence_tiers: list[TierEntry] | None = None
    exclusive_tiers: dict[str, list[TierEntry]] = field(default_factory=dict)
    """domain -> entries, one key per EXCLUSIVE_DOMAINS (unveiled/delve/
    mercenary/...)."""
    requested_tier: int | None = None
    resolved: TierEntry | None = None
    reachable: bool = False
    error: str | None = None


def _family_candidates(index: RepoeIndex, raw_text: str) -> set[str]:
    return _skeleton_index(index).get(text_skeleton(raw_text), set())


def match_families(
    index: RepoeIndex,
    raw_text: str,
    base_tags: set[str],
    item_class: str,
    excluded_tags: frozenset[str] = frozenset(),
) -> list[str]:
    """Type families whose mod text matches `raw_text` AND have at least
    one tier eligible for a base carrying `base_tags`/`item_class`
    (reroll, essence-only, any exclusive domain, or the ungated "other"
    catch-all).

    `excluded_tags`: a base's own `excluded_mod_tags` (see
    `effective_spawn_weight`'s docstring) — passed to `tier_ladder` only,
    since it's specifically about the random-roll pool; essence/
    exclusive-domain/other eligibility below is unaffected (see
    `_CANNOT_ROLL_IMPLICIT_EXCLUDED_TAGS`'s own docstring for why this
    doesn't extend to those tracks).
    """
    candidates = _family_candidates(index, raw_text)
    return [
        fam
        for fam in candidates
        if tier_ladder(index, fam, base_tags, excluded_tags=excluded_tags)
        or essence_tier_ladder(index, fam, item_class)
        # Influence-exclusive tiers: reachable only if the item carries the
        # influence, which is per-item state we do not know here, so every
        # influence is considered and the applicability gate happens later
        # (planner). Without this a family whose ONLY match is an influence
        # mod was dropped outright, which is why asking for a real influence
        # stat returned "No mod matches X on Y".
        or any(
            influence_tier_ladder(
                index, fam, base_tags, item_class, infl, excluded_tags=excluded_tags
            )
            for infl in INFLUENCE_ORDER
        )
        or any(exclusive_tier_ladder(index, fam, base_tags, d) for d in EXCLUSIVE_DOMAINS)
        or other_item_mods(index, fam)
    ]


def _to_entry(
    m: dict,
    tier: int | None,
    item_level: int,
    source: str,
    essence_names: list[str] | None = None,
    weight: int | None = None,
) -> TierEntry:
    return TierEntry(
        mod_id=m["id"],
        name=m.get("name", ""),
        text=m["text"],
        required_level=m["required_level"],
        tier=tier,
        reachable=m["required_level"] <= item_level,
        source=source,
        is_essence_only=bool(m.get("is_essence_only")),
        essence_names=essence_names or [],
        weight=weight,
    )


def _resolve_exclusive_single_or_by_range(
    mods: list[dict], entries: list[TierEntry], raw_text: str, *, verify: bool
) -> TierEntry | None:
    """For a mechanic-exclusive track that's typically single-tier per
    family: if there's exactly one candidate AND `raw_text` carries no
    numeric evidence of its own to check it against, it needs no further
    disambiguation *given the family is already uniquely identified* —
    otherwise (more than one candidate, or `raw_text` has a value to
    check) resolve by matching rolled value.

    `verify` must be True whenever this family is one of several being
    tried during disambiguation (see resolve_target_mod): trusting a lone
    candidate without checking its value is only safe once the family
    itself is the sole match. Found via real-item testing — two different
    families can each have exactly one Delve-domain candidate, and only
    one of them actually matches the rolled value; blindly trusting
    "single candidate" for both made them both look resolved.

    The "no numeric evidence" condition on the lone-candidate shortcut
    (added after `_match_by_rolled_range` gained a plain-value
    containment check) is what actually matters now — always trying to
    match first means a lone candidate whose real range flatly
    contradicts `raw_text`'s own numbers is no longer trusted just
    because it's the only one eligible. Found via real-item testing: a
    plain-pasted "31% increased Armour\n+211 to maximum Life" used to
    resolve cleanly to an unrelated veiled mod capped at 24-28%/23-26
    purely because it was Titan Plate's only base-eligible candidate for
    that family's skeleton, with its actual numbers never checked at
    all. The shortcut is kept, not removed, for the case it was
    originally added for: a fixed, non-ranged mod (e.g. "You gain
    Onslaught for 6 seconds when Hit") whose exact-text match can
    legitimately miss on minor formatting differences — such text has no
    numbers to check, so `_match_by_rolled_range` failing there isn't
    evidence of anything, and the lone candidate is still trusted.
    """
    if mods:
        matched = _match_by_rolled_range(mods, raw_text)
        if matched is not None:
            return entries[mods.index(matched)]
    has_numeric_evidence = bool(_extract_value_ranges(raw_text) or _extract_plain_values(raw_text))
    if len(mods) == 1 and not verify and not has_numeric_evidence:
        return entries[0]
    return None


# The synthetic resolution pool for Delve drop-only modifiers; a subset
# of "other", kept separate only so resolution order can treat it
# differently. Named with a prefix so it cannot collide with a real
# RePoE domain.
_DELVE_DROP = "delve_drop_only"


def _resolve_within_family(
    index: RepoeIndex,
    base_tags: set[str],
    item_class: str,
    family: str,
    item_level: int,
    raw_text: str,
    min_tier: int | None,
    *,
    strict: bool = False,
    excluded_tags: frozenset[str] = frozenset(),
    prefer_influence: str | None = None,
) -> TargetModResolution:
    reroll_mods = tier_ladder(index, family, base_tags, excluded_tags=excluded_tags)
    essence_mods = essence_tier_ladder(index, family, item_class)
    # INSERTION ORDER IS LOAD-BEARING. `_resolve_within_family` walks this
    # dict in order, so whichever pool matches first wins the resolution.
    # Influence pools go FIRST, ahead of the real exclusive domains and
    # especially ahead of the ungated "other" catch-all, because an
    # influence match is gated by the item's own slot tag and is therefore
    # trustworthy in exactly the way `resolve_target_mod` already argues a
    # reroll match is trustworthy against "other".
    #
    # Concretely, this is what fixes a live mis-resolution: asking for
    # "12% increased Cooldown Recovery Rate" on Titan Greaves used to
    # resolve to `SanctumSpecialGlobalCooldownRecovery` -- a Sanctum relic
    # mod -- because `exclusive_tier_ladder(..., "sanctum_relic")` scores a
    # hit on a tag the boots happen to carry, while the boots influence mod
    # the user actually meant was invisible.
    exclusive_mods_by_domain = {
        f"influence:{infl}": influence_tier_ladder(
            index, family, base_tags, item_class, infl, excluded_tags=excluded_tags
        )
        for infl in INFLUENCE_ORDER
    }
    exclusive_mods_by_domain.update(
        {d: exclusive_tier_ladder(index, family, base_tags, d) for d in EXCLUSIVE_DOMAINS}
    )
    # "other" is the ungated domain=="item" catch-all (Breach/Maven-influence/
    # etc. — see other_item_mods' docstring) — folded into the same
    # dict-of-pools machinery as the real exclusive domains so it gets the
    # same eligibility/resolution/display treatment for free.
    exclusive_mods_by_domain["other"] = other_item_mods(index, family)
    # Delve DROP-ONLY modifiers have `domain: item`, so they land in the
    # ungated catch-all rather than the (unrelated, pre-3.10) `delve`
    # domain -- see base_catalog.is_delve_drop_only. They are pulled out
    # here as their own resolution pool so an uninfluenced item can
    # prefer them over an influence modifier it cannot carry, without
    # promoting the rest of the catch-all (Maven modifiers and the
    # loose-tag junk it also holds).
    exclusive_mods_by_domain[_DELVE_DROP] = [
        m for m in exclusive_mods_by_domain["other"] if is_delve_drop_only(index, m["id"])
    ]
    forceable = index.essence_forcers_by_class.get(item_class, {})

    reroll_entries = [
        _to_entry(m, i + 1, item_level, "reroll", weight=effective_spawn_weight(m, base_tags, excluded_tags))
        for i, m in enumerate(reroll_mods)
    ]
    essence_entries = [
        _to_entry(m, None, item_level, "essence", forceable.get(m["id"], []))
        for m in essence_mods
    ]
    exclusive_entries_by_domain = {
        d: [_to_entry(m, None, item_level, d) for m in mods]
        for d, mods in exclusive_mods_by_domain.items()
    }

    sample = reroll_mods[0] if reroll_mods else essence_mods[0] if essence_mods else next(
        m[0] for m in exclusive_mods_by_domain.values() if m
    )

    result = TargetModResolution(
        raw_text=raw_text,
        base_item="",  # filled in by caller
        type_family=family,
        generation_type=sample["generation_type"],
        groups=sample.get("groups", []),
        tier_ladder=reroll_entries,
        essence_tiers=essence_entries,
        exclusive_tiers=exclusive_entries_by_domain,
        requested_tier=min_tier,
    )

    # A claimed tier only means something against the reroll ladder — real
    # PoE tooltips never annotate essence/exclusive-domain mods with a
    # tier at all (confirmed via real-item testing), so a tier claim is
    # only honored when this family actually has a reroll ladder to check
    # it against. Otherwise fall through to mechanic-exclusive
    # identification, same as when no tier was given at all.
    if min_tier is not None and reroll_entries:
        idx = min_tier - 1
        if idx < 0 or idx >= len(reroll_entries):
            result.error = (
                f"Tier {min_tier} doesn't exist for this mod on this base "
                f"(it has {len(reroll_entries)} reroll tier(s))"
            )
            return result
        resolved = reroll_entries[idx]
        result.resolved = resolved
        result.reachable = resolved.reachable
        if not resolved.reachable:
            result.error = (
                f"Tier {min_tier} requires item level {resolved.required_level}, "
                f"but the target item is only ilvl {item_level}"
            )
        return result

    # No explicit tier claim, but the family DOES have a reroll ladder —
    # try to identify the specific tier from the raw text's own rolled
    # value, the same way essence/exclusive-domain entries are identified
    # below via _match_by_rolled_range. Without this, a mod that's only
    # reachable via the reroll ladder (no essence/exclusive-domain
    # candidates at all) could never resolve to a specific entry unless
    # the caller happened to pass an explicit tier number — found via
    # real-item testing: pasting a tier's own exact template text (e.g.
    # "Reflects (5-10) Physical Damage to Melee Attackers", uniquely
    # identifying tier 3 of AttackerTakesDamageNoRange) left `resolved`
    # at None even though the value range pins down exactly one entry.
    if reroll_mods:
        matched = _match_by_rolled_range(reroll_mods, raw_text)
        if matched is not None:
            resolved = reroll_entries[reroll_mods.index(matched)]
            result.resolved = resolved
            result.reachable = resolved.reachable
            return result

    # Essence resolution shares the same shape as the exclusive-domain one
    # below (trust a lone candidate unless disambiguating across families;
    # otherwise match by rolled value) — found necessary via real-item
    # testing: an essence mod with a fixed, non-ranged value (e.g. "You
    # gain Onslaught for 6 seconds when Hit", no roll variance at all)
    # can't be identified by range-matching alone even when it's the only
    # candidate.
    resolved = _resolve_exclusive_single_or_by_range(
        essence_mods, essence_entries, raw_text, verify=strict
    )
    if resolved is not None:
        result.resolved = resolved
        result.reachable = resolved.reachable
        return result

    # The item's OWN influence first. Several modifiers read identically
    # under two influences -- "+(1.1-1.5)% to Spell Critical Strike
    # Chance" exists as both Shaper and Hunter -- and walking the domains
    # in a fixed order resolved a Hunter item's modifier to "of Shaping",
    # which is a modifier that item cannot have. The planner corrected
    # for it internally (planner._retarget_to_influence), so the PLAN was
    # right while the resolution shown to the user was wrong; reported
    # from that display.
    order = list(exclusive_mods_by_domain)
    preferred = f"influence:{prefer_influence}" if prefer_influence else None
    if preferred in exclusive_mods_by_domain:
        order.remove(preferred)
        order.insert(0, preferred)
    else:
        # NO influence declared, so the item does not have one -- and an
        # influence-exclusive modifier cannot be on an item that isn't
        # influenced. Sources that need no influence therefore come
        # first: "You can apply an additional Curse" is both a Hunter
        # modifier and a Delve drop-only one, and on a plain item the
        # delve one is the only obtainable answer (user's point).
        #
        # Only `unveiled` and `delve` are promoted, NOT the rest of
        # EXCLUSIVE_DOMAINS. Those two are obtainable on any item, while
        # the tail (sanctum_relic, map_relic, ...) is the loose-tag junk
        # drawer that made "12% increased Cooldown Recovery Rate" on
        # Titan Greaves resolve to a Sanctum relic modifier -- which is
        # exactly what putting influences ahead of them was for. The
        # influence ladders stay ahead of that tail.
        for d in ("unveiled", "delve"):
            if d in order:
                order.remove(d)
        order = ["unveiled", "delve", _DELVE_DROP] + order
    for d in order:
        if d not in exclusive_mods_by_domain:
            continue
        resolved = _resolve_exclusive_single_or_by_range(
            exclusive_mods_by_domain[d], exclusive_entries_by_domain[d], raw_text, verify=strict
        )
        if resolved is not None:
            result.resolved = resolved
            result.reachable = resolved.reachable
            break

    return result


# Essence tiers below Wailing are Magic-only and can never be applied to
# a Rare item. Lives here (not app/archetypes/essence_spam.py, its
# original home) so app/archetypes/base.py's `try_fracture` can use it
# too, without a circular import (base.py -> essence_spam.py ->
# base.py) -- essence eligibility on a Rare item is a general rule, not
# specific to essence_spam's own technique.
SUB_WAILING_TIERS = ("Whispering ", "Muttering ", "Weeping ")


def is_rare_applicable_essence(essence_name: str) -> bool:
    return not essence_name.startswith(SUB_WAILING_TIERS)


def crafted_mods_for_class(index: RepoeIndex, item_class: str) -> list[tuple[dict, dict]]:
    """Every (mod, bench_option) pair for `item_class`'s bench-craft-only
    (domain == "crafted") mods, deduped by mod id. These live nowhere in
    `RepoeIndex.mods_by_type`/`explicit_mods` at all (`build_index` only
    indexes domain == "item" mods there) — bench-craft-only mods are
    reachable purely by walking `bench_options_by_class`, which is what
    this does. Shared by `resolve_crafted_target_mod` (resolving one
    target's text) and `app/base_catalog.py` (enumerating all of them
    for the mod picker) so the walk isn't duplicated.
    """
    seen_mod_ids: set[str] = set()
    result: list[tuple[dict, dict]] = []
    for option in index.bench_options_by_class.get(item_class, []):
        mod_id = option["actions"].get("add_explicit_mod")
        if not mod_id or mod_id in seen_mod_ids:
            continue
        mod = index.mods.get(mod_id)
        if not mod or mod.get("domain") != "crafted":
            continue
        seen_mod_ids.add(mod_id)
        result.append((mod, option))
    return result


def essence_names_for_target(
    index: RepoeIndex, item_class: str, resolution: TargetModResolution
) -> list[str]:
    """Every essence name that can force a result on `item_class` at least
    as good as `resolution`'s own resolved mod — not just an essence that
    forces that EXACT mod id.

    Found via a real user report: an essence-only mod is always a
    separate RePoE entry from the reroll ladder, even when its own rolled
    value matches or beats the best reroll tier in the same family — e.g.
    "+(51-58) to Strength" (`StrengthEssence7_`, essence-only) is a
    strictly better roll than "+(51-55) to Strength" (`Strength9`, the T1
    reroll tier it shares a family with), but has its own distinct mod
    id. A lookup keyed to the target's exact resolved mod id (what
    `essence_forcers_by_class` is keyed by) only ever finds essences tied
    to `Strength9` itself — none — so callers wrongly concluded essence
    couldn't help this target at all. Same gap applies to any family
    where an essence-only variant happens to out-roll the reroll ladder
    (the user's other example: Deafening Essence's attack speed roll on
    gloves/weapons beats T1 attack speed) — essences are balanced
    independently per family, not constrained to match an existing reroll
    tier's value.

    Falls back to any same-family, same-polarity mod whose every stat is
    at least as good (matched by stat id, `min` >= the target's own `min`)
    as the resolved mod's own -- an essence-only variant, or an ordinary
    reroll tier an essence happens to force — the same "requested
    tier or better" standard `accepted_mod_ids_for_target` already
    applies to reroll tiers, just extended to a differently-sourced mod
    that happens to share the family. Returns `[]` if nothing qualifies
    either way (including if the resolved mod has no numeric stats to
    compare, e.g. a fixed-effect mod).
    """
    if resolution.resolved is None:
        return []
    resolved_mod_id = resolution.resolved.mod_id
    forceable = index.essence_forcers_by_class.get(item_class, {})

    # Direct hits FIRST, then anything that out-rolls the target. Order is
    # load-bearing: `essence_spam`, `annul_cleanup` and the annul split all
    # take `names[0]`, so keeping the exact match at the front leaves their
    # behaviour untouched, while callers that scan the whole list (the
    # fracture path's `_best_priced_essence`) can now see the better tiers.
    #
    # This used to `return direct` immediately, which meant a strictly
    # better essence was invisible whenever an exact-match one existed --
    # e.g. targeting (26-27)% Attack Speed found only Shrieking Essence of
    # Zeal, never Deafening, whose own roll is (28-30)% under a different
    # mod id. The docstring already claimed "every essence at least as
    # good"; only now is that true.
    out: list[str] = list(forceable.get(resolved_mod_id, []))

    target_mod = index.mods.get(resolved_mod_id)
    if target_mod is None or resolution.type_family is None:
        return out
    target_stats = {s["id"]: s["min"] for s in target_mod.get("stats", [])}
    if not target_stats:
        return out
    for mid in index.mods_by_type.get(resolution.type_family, []):
        if mid == resolved_mod_id:
            continue
        candidate_mod = index.mods[mid]
        # Deliberately NOT restricted to essence-only mods. The point of
        # this loop is "some other mod in this family out-rolls the target
        # and an essence can force it", and an ordinary REROLL TIER can be
        # exactly that: Shrieking Essence of Woe forces T2 max Energy
        # Shield, so it satisfies a T3-or-better request -- but T2 is a
        # ladder mod, so the old `is_essence_only` filter skipped it and
        # the essence went missing. That made a LOOSER request find FEWER
        # essences than a stricter one (T2 found Shrieking via the exact-id
        # hit below; T3, which T2 also satisfies, found nothing), which is
        # backwards. Being forceable at all is already required further
        # down, so nothing unforceable slips in.
        if candidate_mod.get("domain") != "item":
            continue
        if candidate_mod.get("generation_type") != target_mod.get("generation_type"):
            continue
        names = forceable.get(mid, [])
        if not names:
            continue
        candidate_stats = {s["id"]: s["min"] for s in candidate_mod.get("stats", [])}
        if all(
            candidate_stats.get(stat_id, float("-inf")) >= min_val
            for stat_id, min_val in target_stats.items()
        ):
            out.extend(n for n in names if n not in out)
    return out


def resolve_crafted_target_mod(
    index: RepoeIndex,
    base_item_name: str,
    item_class: str,
    raw_text: str,
) -> TargetModResolution:
    """Resolve a target mod that's ONLY obtainable via the crafting bench
    (domain: "crafted") — a separate search from resolve_target_mod's
    reroll/essence/exclusive-domain search, since bench-craft-only mods
    live nowhere in that search space at all. Naively skeleton-matching a
    bench-craft mod's text against it (stripping numbers to compare
    families) is actively wrong here: a fixed-value crafted mod like
    "100% chance to Avoid being Frozen" collapses onto the same skeleton
    as unrelated *random-roll* suffixes like "(71-80)% chance to Avoid
    being Frozen", producing a confusing "ambiguous match" against mods
    that were never the real candidate (found via real user testing).

    Crafted mods typically have a single fixed value (not a range), so
    exact normalized text is tried first; skeleton matching is only a
    fallback for genuine multi-tier crafted families, scoped to crafted
    mods only so it can't collide with random-roll mods anymore.
    """
    exact: dict[str, tuple[dict, dict]] = {
        mod["text"].strip().lower(): (mod, option)
        for mod, option in crafted_mods_for_class(index, item_class)
    }

    match = exact.get(raw_text.strip().lower())
    if match is None:
        skeleton = text_skeleton(raw_text)
        family_matches = [
            pair for pair in exact.values() if text_skeleton(pair[0]["text"]) == skeleton
        ]
        if len(family_matches) == 1:
            match = family_matches[0]
        elif len(family_matches) > 1:
            # Several TIERS of one crafted family: same name, same
            # skeleton (which ignores numbers by design), different
            # ranges. A pasted item carries those ranges -- "21(18-21)%
            # increased Armour / +14(12-14) to maximum Life" is only the
            # top tier -- so they settle it. Without this the whole
            # modifier failed to resolve, and a crafted target that fails
            # to resolve is silently dropped from the plan: the user saw
            # a bench craft vanish from a pasted 6-modifier item.
            wanted_ranges = _extract_value_ranges(raw_text)
            if wanted_ranges:
                by_range = [
                    pair for pair in family_matches
                    if _ranges_match(_extract_value_ranges(pair[0]["text"]), wanted_ranges)
                ]
                if len(by_range) == 1:
                    match = by_range[0]
        if match is None and len(family_matches) > 1:
            return TargetModResolution(
                raw_text=raw_text,
                base_item=base_item_name,
                error=(
                    "Ambiguous crafted-mod match: "
                    f"{sorted(m.get('name', '?') for m, _ in family_matches)}"
                ),
            )

    if match is None:
        return TargetModResolution(
            raw_text=raw_text,
            base_item=base_item_name,
            error=f"No bench-craft-only mod matches {raw_text!r} for this item class",
        )

    mod, _option = match
    entry = TierEntry(
        mod_id=mod["id"],
        name=mod.get("name", ""),
        text=mod["text"],
        required_level=mod.get("required_level", 1),
        tier=None,
        reachable=True,
        source="crafted",
        is_essence_only=False,
        essence_names=[],
        weight=None,
    )
    return TargetModResolution(
        raw_text=raw_text,
        base_item=base_item_name,
        type_family=mod.get("type"),
        generation_type=mod.get("generation_type"),
        groups=mod.get("groups", []),
        tier_ladder=None,
        essence_tiers=None,
        exclusive_tiers={},
        requested_tier=None,
        resolved=entry,
        reachable=True,
        error=None,
    )


def resolve_target_mod(
    index: RepoeIndex,
    base_item_name: str,
    item_level: int,
    raw_text: str,
    min_tier: int | None = None,
    prefer_influence: str | None = None,
) -> TargetModResolution:
    base = index.base_items_by_name.get(base_item_name)
    if base is None:
        return TargetModResolution(
            raw_text=raw_text,
            base_item=base_item_name,
            error=f"Unknown base item: {base_item_name!r}",
        )

    families = match_families(index, raw_text, base.tags, base.item_class, base.excluded_mod_tags)
    if not families:
        return TargetModResolution(
            raw_text=raw_text,
            base_item=base_item_name,
            error=f"No mod matches {raw_text!r} on {base_item_name!r}",
        )

    if len(families) == 1:
        result = _resolve_within_family(
            index,
            base.tags,
            base.item_class,
            families[0],
            item_level,
            raw_text,
            min_tier,
            excluded_tags=base.excluded_mod_tags,
            prefer_influence=prefer_influence,
        )
        result.base_item = base_item_name
        return result

    # Multiple families share this skeleton (real case found via testing:
    # two conceptually different mods can render identical display text).
    # Try resolving within each before giving up — if the rolled value
    # only pins down a specific entry in one of them, that's not actually
    # ambiguous.
    per_family = {
        fam: _resolve_within_family(
            index,
            base.tags,
            base.item_class,
            fam,
            item_level,
            raw_text,
            min_tier,
            strict=True,
            excluded_tags=base.excluded_mod_tags,
            prefer_influence=prefer_influence,
        )
        for fam in families
    }
    resolved_families = {fam: r for fam, r in per_family.items() if r.resolved is not None}
    if len(resolved_families) == 1:
        (fam, result), = resolved_families.items()
        result.base_item = base_item_name
        return result

    # A real reroll-ladder match is inherently base-gated (it only exists
    # because this family has an eligible tier on THIS base's own tags);
    # `other_item_mods` deliberately isn't (see its docstring — it
    # resolves ANY base on text alone, as a fallback for genuinely
    # ungated mod categories). So when a text-value match happens to hit
    # both a real reroll entry and an other-domain one, the reroll match
    # is the trustworthy one, not a genuine ambiguity — prefer it rather
    # than reporting an error the ungated fallback manufactured.
    reroll_matches = {
        fam: r for fam, r in resolved_families.items() if r.resolved.source == "reroll"
    }
    if len(reroll_matches) == 1:
        (fam, result), = reroll_matches.items()
        result.base_item = base_item_name
        return result

    return TargetModResolution(
        raw_text=raw_text,
        base_item=base_item_name,
        error=f"Ambiguous match across mod families: {sorted(families)}",
    )
