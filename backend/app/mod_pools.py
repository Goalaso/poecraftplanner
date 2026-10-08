"""The whole mod-availability dataset as one precomputed static payload.

/api/available-mods used to be a POST fired on every base-item click:
~12.6ms of server work and 47-78KB of response each time, and a POST that
no browser or CDN will cache. What it returns is a pure function of static
RePoE data, so the entire thing (every base, every item level) fits in one
file the client fetches once and then answers every query from locally.

Three facts make it small enough to be worth doing, each verified by
`scripts/build_mod_pools.py --verify` rather than assumed:

 1. Mod availability depends on (item_class, tags, excluded_mod_tags),
    not on the base's NAME, so 1005 pickable bases collapse to 217
    distinct pools (all 18 one-hand swords share one).
 2. Repeated strings dominate the payload, so every mod text, family
    name, tag and essence name is interned into a single table.
 3. Item level changes NOTHING except each tier's `reachable` flag, which
    is just `required_level <= item_level`. So `reachable` is stripped
    here and re-derived by the reader, and one payload serves all 100
    item levels. That is what removes the item-level round trip too: the
    level box becomes a local filter instead of a request per keystroke.

Result: ~2MB raw, ~93KB gzipped, against 50KB for ONE uncached click.

The payload records the RePoE version it was built from. `load_payload`
rebuilds automatically when that diverges from the loaded data, so
updating data/repoe can't leave a stale dataset being served.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from app.base_catalog import list_available_mods, list_base_groups
from app.influence import INFLUENCE_ORDER

PAYLOAD_PATH = Path(__file__).resolve().parents[2] / "data" / "mod_pools.json"

# Bumped on ANY shape change. The frontend has its own copy of this in the
# request URL, but that only protects the browser cache -- `load_payload`
# reuses a file on disk whose RePoE version still matches, so without a
# format stamp a new reader would be handed an old-shaped payload it cannot
# read. Same class of bug as the "delve.map is not a function" one, but on
# the server where the URL cache-key cannot help.
FORMAT = 5

# The item level the pools are computed at. Nothing in the response
# depends on it except `reachable` (see above), so the maximum is used
# purely so every tier is present for the reader to filter.
BUILD_ITEM_LEVEL = 100


def _signature(base) -> tuple:
    """What actually determines a base's mod pool. Two bases sharing this
    produce byte-identical responses (asserted by --verify)."""
    return (
        base.item_class,
        tuple(sorted(getattr(base, "tags", []) or [])),
        tuple(sorted(getattr(base, "excluded_mod_tags", []) or [])),
    )


def build_payload(data, index) -> dict:
    """Compute the full payload. ~3s, which is why it is precomputed to
    disk rather than built per process (see `load_payload`)."""
    groups = list_base_groups(index)
    pickable = [b for g in groups.values() for a in g.values() for b in a]

    pools_by_sig: dict[tuple, list[str]] = {}
    for name in pickable:
        pools_by_sig.setdefault(_signature(index.base_items_by_name[name]), []).append(name)

    texts: list[str] = []
    text_ids: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in text_ids:
            text_ids[s] = len(texts)
            texts.append(s)
        return text_ids[s]

    def enc_side(families: list[dict]) -> list:
        return [
            [
                intern(f["family"]),
                [intern(t) for t in f["tags"]],
                [[intern(t["text"]), t["required_level"], t["weight"]] for t in f["tiers"]],
                [[intern(t["text"]), t["required_level"],
                  [intern(e) for e in t["essence_names"]]] for t in f["essence_tiers"]],
                [[intern(t["text"]), t["required_level"]] for t in f["crafted_tiers"]],
                [[intern(t["text"]), t["required_level"]] for t in f["delve_tiers"]],
                [[intern(t["text"]), t["required_level"],
                  [intern(n) for n in t["fossil_names"]],
                  1 if t["plannable"] else 0] for t in f["fossil_tiers"]],
                f["weight"],
                f["side_pct"],
                f["weight_pct"],
            ]
            for f in families
        ]

    def enc_influence_side(families: list[dict]) -> list:
        """Only the families an influence actually touches, and only the
        parts that differ: its influence tiers, plus the family's new total
        weight (the base tiers are unchanged, so they are not repeated)."""
        return [
            [
                intern(f["family"]),
                [intern(t) for t in f["tags"]],
                [[intern(t["text"]), t["required_level"], t["weight"]]
                 for t in f["influence_tiers"]],
                f["weight"],
            ]
            for f in families
            if f["influence_tiers"]
        ]

    pools: list = []
    base_to_pool: dict[str, int] = {}
    # Deduped overlay table. 217 signatures x 6 influences is 1302 pairs but
    # only ~155 distinct deltas, because every signature sharing an item
    # class shares its influence modifiers -- all 7 body-armour pools take
    # the same `body_armour_*` delta. Storing one overlay per pair instead
    # measured 3.91 MB / 175 KB gzipped against 2.29 MB / 92 KB for the base
    # payload; deduping cuts the addition to a fraction of that.
    overlays: list = []
    overlay_ids: dict[str, int] = {}
    overlay_index: list[list[int]] = []

    def overlay_for(base_name: str, influence: str) -> int:
        resp = list_available_mods(index, base_name, BUILD_ITEM_LEVEL, influence)
        entry = {
            "p": enc_influence_side(resp["prefixes"]),
            "s": enc_influence_side(resp["suffixes"]),
            "pt": [resp["prefix_totals"]["tier_count"], resp["prefix_totals"]["weight"]],
            "st": [resp["suffix_totals"]["tier_count"], resp["suffix_totals"]["weight"]],
        }
        key = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        if key not in overlay_ids:
            overlay_ids[key] = len(overlays)
            overlays.append(entry)
        return overlay_ids[key]

    for members in pools_by_sig.values():
        resp = list_available_mods(index, members[0], BUILD_ITEM_LEVEL)
        pools.append({
            "p": enc_side(resp["prefixes"]),
            "s": enc_side(resp["suffixes"]),
            "pt": [resp["prefix_totals"]["tier_count"], resp["prefix_totals"]["weight"]],
            "st": [resp["suffix_totals"]["tier_count"], resp["suffix_totals"]["weight"]],
        })
        overlay_index.append([overlay_for(members[0], i) for i in INFLUENCE_ORDER])
        for name in members:
            base_to_pool[name] = len(pools) - 1

    return {
        "format": FORMAT,
        "repoe_version": data.version,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "texts": texts,
        "pools": pools,
        # Positional by INFLUENCE_ORDER; `overlay_index[pool][i]` indexes
        # `influence_overlays`.
        "influence_overlays": overlays,
        "overlay_index": overlay_index,
        "base_to_pool": base_to_pool,
    }


def _apply_influence_overlay(
    sides: dict, overlay: dict, texts: list[str], item_level: int, influence: str
):
    """Merge one influence overlay into an already-decoded pool.

    Influence modifiers only ever ADD, which is what makes an overlay
    viable at all: a family the influence touches either already exists
    (and gains `influence_tiers` plus a larger `weight`) or is new. Nothing
    is ever removed, so the base pool never has to be rebuilt.

    The percentages CANNOT be carried over, though. Influence tiers are
    rollable, so they enlarge both the family weights and the side totals,
    and every `side_pct`/`weight_pct` on the page is a fraction of those.
    They are recomputed here from the overlay's own totals -- which is also
    what makes the pool dilution visible: a normal family's share drops
    because the denominator grew.
    """
    for key, side in (("p", "prefixes"), ("s", "suffixes")):
        by_family = {f["family"]: f for f in sides[side]}
        for family, tags, tiers, weight in overlay[key]:
            name = texts[family]
            entry = by_family.get(name)
            if entry is None:
                entry = {
                    "family": name,
                    "tags": [texts[t] for t in tags],
                    "tiers": [],
                    "essence_tiers": [],
                    "crafted_tiers": [],
                    "delve_tiers": [],
                    "fossil_tiers": [],
                    "influence_tiers": [],
                    "weight": 0,
                    "side_pct": 0.0,
                    "weight_pct": 0.0,
                }
                sides[side].append(entry)
                by_family[name] = entry
            entry["influence_tiers"] = [
                {"text": texts[tx], "required_level": rl, "reachable": rl <= item_level,
                 # Not stored per tier: the whole overlay belongs to one
                 # influence, so repeating it 3793 times would be waste.
                 "influence": influence, "weight": w}
                for tx, rl, w in tiers
            ]
            entry["weight"] = weight

    prefix_weight, suffix_weight = overlay["pt"][1], overlay["st"][1]
    combined = prefix_weight + suffix_weight
    for side, total in (("prefixes", prefix_weight), ("suffixes", suffix_weight)):
        for e in sides[side]:
            e["side_pct"] = e["weight"] / total if total else 0.0
            e["weight_pct"] = e["weight"] / combined if combined else 0.0
        # Same total order as `base_catalog.finalize` -- see its note.
        sides[side].sort(key=lambda e: (-e["weight"], e["family"]))


def decode(
    payload: dict, base_item: str, item_level: int, influence: str | None = None
) -> dict:
    """Reference implementation of the reader, reproducing exactly what
    `list_available_mods` would have returned.

    Its real job is to let --verify prove the payload is lossless. The
    TypeScript in the frontend mirrors it; change one, change both.
    """
    T = payload["texts"]
    pool = payload["pools"][payload["base_to_pool"][base_item]]

    def dec_side(families: list) -> list:
        out = []
        for (fam, tags, tiers, ess, crafted, delve, fossil,
             weight, side_pct, weight_pct) in families:
            out.append({
                "family": T[fam],
                "tags": [T[t] for t in tags],
                "tiers": [
                    {"tier": i + 1, "text": T[tx], "required_level": rl,
                     "weight": w, "reachable": rl <= item_level}
                    for i, (tx, rl, w) in enumerate(tiers)
                ],
                "essence_tiers": [
                    {"text": T[tx], "required_level": rl, "reachable": rl <= item_level,
                     "essence_names": [T[e] for e in names]}
                    for tx, rl, names in ess
                ],
                "crafted_tiers": [
                    {"text": T[tx], "required_level": rl, "reachable": rl <= item_level}
                    for tx, rl in crafted
                ],
                "delve_tiers": [
                    {"text": T[tx], "required_level": rl, "reachable": rl <= item_level}
                    for tx, rl in delve
                ],
                "fossil_tiers": [
                    {"text": T[tx], "required_level": rl, "reachable": rl <= item_level,
                     "fossil_names": [T[n] for n in names], "plannable": bool(plannable)}
                    for tx, rl, names, plannable in fossil
                ],
                # Filled by `_apply_influence_overlay` when an influence is
                # active; empty otherwise, so an un-influenced decode is
                # byte-identical to what it produced before overlays existed.
                "influence_tiers": [],
                "weight": weight,
                "side_pct": side_pct,
                "weight_pct": weight_pct,
            })
        return out

    out = {
        "prefixes": dec_side(pool["p"]),
        "suffixes": dec_side(pool["s"]),
        "prefix_totals": {"tier_count": pool["pt"][0], "weight": pool["pt"][1]},
        "suffix_totals": {"tier_count": pool["st"][0], "weight": pool["st"][1]},
    }
    if influence is not None:
        pool_index = payload["base_to_pool"][base_item]
        overlay = payload["influence_overlays"][
            payload["overlay_index"][pool_index][INFLUENCE_ORDER.index(influence)]
        ]
        _apply_influence_overlay(out, overlay, T, item_level, influence)
        out["prefix_totals"] = {"tier_count": overlay["pt"][0], "weight": overlay["pt"][1]}
        out["suffix_totals"] = {"tier_count": overlay["st"][0], "weight": overlay["st"][1]}
    return out


def save_payload(payload: dict) -> bytes:
    """Write the payload and hand back the exact bytes written, so the
    caller serves what is on disk rather than a re-serialisation of it."""
    raw = json.dumps(payload, separators=(",", ":")).encode()
    PAYLOAD_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAYLOAD_PATH.write_bytes(raw)
    return raw


def load_payload(data, index) -> tuple[bytes, bool]:
    """The payload bytes for serving, plus whether they were just rebuilt.

    Rebuilds when the file is missing, unreadable, or was built from a
    different RePoE version than the one loaded. That last check is what
    makes updating data/repoe safe: forgetting to re-run the build script
    costs one slow startup, not a silently stale dataset.
    """
    try:
        raw = PAYLOAD_PATH.read_bytes()
        existing = json.loads(raw)
        # BOTH checks. Version alone let a payload written by an older
        # format survive a format change, since RePoE had not moved.
        if (
            existing.get("repoe_version") == data.version
            and existing.get("format") == FORMAT
        ):
            return raw, False
    except (OSError, json.JSONDecodeError):
        pass
    return save_payload(build_payload(data, index)), True
