#!/usr/bin/env python3
"""Dumps fossil-search fixtures (inputs + this implementation's own
answers) so a client-side port can be validated against the Python
reference rather than trusted.

This is the gate for the client-side fossil search: `app/fossils.py`'s
math is independently cross-checked against poedb.tw and Craft of Exile
(see its module docstring), and a translation bug in a port would undo
that validation silently — the plan would just start quoting slightly
wrong fossil costs with no visible symptom. So the port is held to
matching these fixtures exactly.

Each fixture is a real planner scenario: the script runs `plan()` in
`collect` mode to get the exact jobs the planner would ask a client to
run, then computes each one with `fossils.search()` and records the
answer.

Usage:
    python scripts/dump_fossil_fixtures.py [output.json]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.currency import build_currency_names, load_rates  # noqa: E402
from app.fossil_client_data import build_client_data, job_json  # noqa: E402
from app.fossil_jobs import FossilSearchBroker  # noqa: E402
from app.fossils import search  # noqa: E402
from app.mod_resolver import TargetModResolution, TierEntry  # noqa: E402
from app.planner import plan  # noqa: E402
from app.repoe_data import build_index, load  # noqa: E402

# Real scenarios used throughout this project's own verification work --
# deliberately spanning weapon vs armour, prefix vs suffix, and 1-3
# required mods, since those are what change the search's shape.
SCENARIOS = [
    ("rapier_suffix_x3", "Antique Rapier", 100,
     [("SpellDamageOnWeaponEssence7", "prefix", True), ("LocalIncreasedAttackSpeed8", "suffix", False),
      ("LocalCriticalMultiplier6", "suffix", False), ("LocalCriticalStrikeChance6", "suffix", False)]),
    ("rapier_suffix_x2", "Antique Rapier", 100,
     [("LocalCriticalMultiplier6", "suffix", False), ("LocalCriticalStrikeChance6", "suffix", False)]),
    ("rapier_suffix_x1", "Antique Rapier", 100,
     [("LocalCriticalMultiplier6", "suffix", False)]),
    ("boots_trires", "Hydrascale Boots", 84,
     [("ColdResist8", "suffix", False), ("FireResist8", "suffix", False),
      ("LightningResist8", "suffix", False)]),
    ("boots_prefix_life_ms", "Hydrascale Boots", 84,
     [("IncreasedLife8", "prefix", False), ("MovementVelocity4", "prefix", False)]),
    ("boots_mixed", "Hydrascale Boots", 84,
     [("IncreasedLife8", "prefix", False), ("FireResist8", "suffix", False),
      ("ColdResist8", "suffix", False)]),
]


def main() -> None:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else (
        Path(__file__).resolve().parent.parent / "frontend" / "src" / "app" / "fossilSearch"
        / "__fixtures__" / "fossil_search_fixtures.json"
    )

    data = load()
    index = build_index(data)
    rates = load_rates()
    currency_names = build_currency_names(data)

    fixtures = []
    for name, base_name, ilvl, mods in SCENARIOS:
        base = index.base_items_by_name[base_name]

        resolutions = []
        for mod_id, gen, essence_only in mods:
            m = index.mods[mod_id]
            entry = TierEntry(
                mod_id=mod_id, name=m.get("name", ""), text=m["text"],
                required_level=m["required_level"], tier=None, reachable=True,
                source="essence" if essence_only else "reroll",
                is_essence_only=essence_only, essence_names=[], weight=None,
            )
            resolutions.append(
                TargetModResolution(raw_text=m["text"], base_item=base_name,
                                    generation_type=gen, resolved=entry, reachable=True)
            )

        collector = FossilSearchBroker(mode="collect")
        plan(index, base.tags, base.item_class, ilvl, resolutions, rates, currency_names,
             include_fossils=True, fossil_broker=collector)

        jobs = []
        for job in collector.jobs:
            results = search(
                index, base.tags, job.prefix_pool, job.suffix_pool,
                job.prefix_accepted, job.suffix_accepted, job.required_tags_per_mod,
                rates, currency_names,
                prefix_forced=job.prefix_forced, suffix_forced=job.suffix_forced,
            )
            best = results[0] if results else None
            jobs.append({
                "job": job_json(index, job),
                # The reference answer the port must reproduce. `None`
                # means "searched, found no viable combination" -- a real
                # answer, distinct from "not computed" (see
                # fossil_jobs.FossilSearchBroker.results).
                "expected": None if best is None else {
                    "fossil_ids": best.fossil_ids,
                    "fossil_names": best.fossil_names,
                    "resonator_id": best.resonator_id,
                    "probability": best.probability,
                    "expected_attempts": best.expected_attempts,
                    "per_attempt_cost_chaos": best.per_attempt_cost_chaos,
                    "total_cost_chaos": best.total_cost_chaos,
                    "unpriced": best.unpriced,
                },
                "expected_result_count": len(results),
            })

        fixtures.append({
            "name": name,
            "base_item": base_name,
            "item_level": ilvl,
            "client_data": build_client_data(index, base.tags, rates, currency_names),
            "jobs": jobs,
        })
        n_hit = sum(1 for j in jobs if j["expected"] is not None)
        print(f"{name:24s} {len(jobs)} job(s), {n_hit} with a viable combo")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(fixtures, indent=1))
    size_kb = out_path.stat().st_size / 1024
    print(f"\nwrote {out_path} ({size_kb:.0f} KB, {len(fixtures)} scenarios)")


if __name__ == "__main__":
    main()
