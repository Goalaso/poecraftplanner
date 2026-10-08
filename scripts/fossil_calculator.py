#!/usr/bin/env python3
"""Standalone sanity-check tool for app/fossils.py's reweighting/search
math (Step 0 of the fossil_combo plan) — NOT wired into the planner
pipeline. Give it a base item, item level, and one or more target mod
texts (any mix of prefixes/suffixes); it prints every viable fossil
combination that can hit all of them on the same reroll, cheapest first,
for hand cross-checking against Craft of Exile's own fossil calculator.

Usage:
    python scripts/fossil_calculator.py "Base Item Name" <item_level> "mod text 1" ["mod text 2" ...]

Example:
    python scripts/fossil_calculator.py "Plate Vest" 84 "+#% to Fire Resistance" "+# to maximum Life"
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.archetypes.base import accepted_mod_ids_for_target, mod_display_text  # noqa: E402
from app.currency import build_currency_names, load_rates  # noqa: E402
from app.fossils import search  # noqa: E402
from app.mod_resolver import resolve_target_mod  # noqa: E402
from app.pool import build_pool  # noqa: E402
from app.repoe_data import build_index, load  # noqa: E402


def main() -> None:
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(1)

    base_item = sys.argv[1]
    try:
        item_level = int(sys.argv[2])
    except ValueError:
        print(f"item_level must be an integer, got {sys.argv[2]!r}")
        sys.exit(1)
    mod_texts = sys.argv[3:]

    data = load()
    index = build_index(data)
    rates = load_rates()
    currency_names = build_currency_names(data)

    base = index.base_items_by_name.get(base_item)
    if base is None:
        print(f"Unknown base item: {base_item!r}")
        sys.exit(1)

    resolutions = [resolve_target_mod(index, base_item, item_level, t) for t in mod_texts]
    errors = [r for r in resolutions if r.error]
    if errors:
        for r in errors:
            print(f"Could not resolve {r.raw_text!r}: {r.error}")
        sys.exit(1)

    prefix_pool = build_pool(index, base.tags, item_level, "prefix")
    suffix_pool = build_pool(index, base.tags, item_level, "suffix")

    prefix_accepted: list[set[str]] = []
    suffix_accepted: list[set[str]] = []
    required_tags_per_mod: list[set[str]] = []

    print(f"Target: {base_item} (ilvl {item_level})")
    for r in resolutions:
        if r.generation_type not in ("prefix", "suffix"):
            print(
                f"  ! Skipping {mod_display_text(r)!r} — not a random-roll prefix/suffix "
                f"mod (generation_type={r.generation_type!r})"
            )
            continue
        accepted = accepted_mod_ids_for_target(r)
        (prefix_accepted if r.generation_type == "prefix" else suffix_accepted).append(accepted)
        tags: set[str] = set()
        if r.resolved is not None:
            tags = set(index.mods.get(r.resolved.mod_id, {}).get("implicit_tags") or [])
        required_tags_per_mod.append(tags)
        tier = r.resolved.tier if r.resolved else None
        print(f"  - [{r.generation_type}] {mod_display_text(r)}  (tier {tier}, tags={sorted(tags)})")
    print()

    if not prefix_accepted and not suffix_accepted:
        print("No random-roll mods to search for.")
        return

    results = search(
        index,
        base.tags,
        prefix_pool,
        suffix_pool,
        prefix_accepted,
        suffix_accepted,
        required_tags_per_mod,
        rates,
        currency_names,
    )

    if not results:
        print(
            "No viable fossil combination found — either no simple tradeable fossil "
            "is relevant to these mods, or every relevant combo has zero probability "
            "(e.g. two required mods that a single fossil's block would conflict with)."
        )
        return

    header = f"{'Fossils':45s} {'Resonator':28s} {'P(hit)':>9s} {'~Attempts':>10s} {'Cost/try':>10s} {'Total (c)':>12s}"
    print(header)
    print("-" * len(header))
    for res in results[:20]:
        names = " + ".join(res.fossil_names)
        resonator_name = currency_names.get(res.resonator_id, res.resonator_id)
        unpriced_note = f"  [unpriced: {', '.join(res.unpriced)}]" if res.unpriced else ""
        print(
            f"{names:45s} {resonator_name:28s} {res.probability:>8.4%} "
            f"{res.expected_attempts:>10.1f} {res.per_attempt_cost_chaos:>10.1f} "
            f"{res.total_cost_chaos:>12.1f}{unpriced_note}"
        )
    if len(results) > 20:
        print(f"... and {len(results) - 20} more combinations")


if __name__ == "__main__":
    main()
