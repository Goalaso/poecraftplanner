"""Golden corpus for planner regressions.

Dumps a canonical, diffable snapshot of `planner.plan`'s output for a
fixed set of realistic requests. The veiled-modifier work adds a new
target KIND and a new finishing technique, and it touches shared wiring
(`split_*`, `*_crafted_forced`, the Branch A/B selector). Nothing about
that is supposed to change a plan that has no veiled target -- so this
exists to prove it, rather than to hope.

Usage:

    python scripts/plan_corpus.py > before.txt
    ...make the change...
    python scripts/plan_corpus.py > after.txt
    diff before.txt after.txt          # expected EMPTY for stages 0-4

Deliberately read-only, and deliberately `include_fossils=False`: the
fossil search is ~250x the cost of everything else (see
`_plan_for_influence`'s docstring), so a whole pass runs in seconds and
can be run after every edit instead of at the end.

Prices move underneath this: `data/currency/<league>.json` refreshes on
a 24h TTL and HAS fired mid-session before. `--league` pins one, and the
header records which was used, so a diff that is really a price change
is obvious rather than mystifying.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.currency import build_currency_names, league_rates, list_leagues  # noqa: E402
from app.mod_resolver import (  # noqa: E402
    resolve_crafted_target_mod,
    resolve_target_mod,
)
from app.planner import plan as run_planner  # noqa: E402
from app.planner import slot_validation_errors  # noqa: E402
from app.repoe_data import build_index, load  # noqa: E402

#: (label, base item, item level, [(mod text, min tier or None, slot id)]).
#:
#: Slot ids are explicit so OR-slots can be exercised: two entries sharing
#: an id are alternatives for ONE requirement. Cases are chosen to cover
#: every branch the veiled work touches, not to be pretty -- see the
#: comment on each group.
CORPUS: list[tuple[str, str, int, list[tuple[str, int | None, int]]]] = [
    # --- plain two-sided, the most common shape -------------------------
    ("boots-life-ms", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("30% increased Movement Speed", 2, 2),
        ("+(46-48)% to Fire Resistance", 1, 3),
    ]),
    ("boots-dex-3suffix", "Shagreen Boots", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("30% increased Movement Speed", 2, 2),
        ("+(46-48)% to Cold Resistance", 1, 3),
        ("+(42-45)% to Lightning Resistance", 2, 4),
    ]),
    # Exercises _annul_cleanup_split_candidate / _roll_annul_finish_candidates:
    # exactly 3 required mods on one side is their hard gate.
    ("boots-3-suffix-side", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("+(46-48)% to Fire Resistance", 1, 2),
        ("+(46-48)% to Cold Resistance", 1, 3),
        ("Cannot be Poisoned", None, 4),
    ]),
    # --- OR slots -------------------------------------------------------
    ("boots-or-resists", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("30% increased Movement Speed", 2, 2),
        ("+(46-48)% to Fire Resistance", 2, 3),
        ("+(46-48)% to Cold Resistance", 2, 3),
        ("+(42-45)% to Lightning Resistance", 2, 3),
    ]),
    # --- body armour, eldritch-eligible class ---------------------------
    ("bodyarmour-life-res", "Vaal Regalia", 86, [
        ("+(115-129) to maximum Life", 1, 1),
        ("+(46-48)% to Fire Resistance", 1, 2),
        ("+(46-48)% to Cold Resistance", 1, 3),
    ]),
    # --- non-armour classes: eldritch must NOT appear --------------------
    ("ring-life-res", "Opal Ring", 84, [
        ("+(70-79) to maximum Life", 1, 1),
        ("+(46-48)% to Fire Resistance", 1, 2),
    ]),
    ("amulet-caster", "Onyx Amulet", 84, [
        ("+(70-79) to maximum Life", 1, 1),
        ("+(46-48)% to Cold Resistance", 1, 2),
    ]),
    ("wand-spell-damage", "Prophecy Wand", 84, [
        ("(115-129)% increased Spell Damage", 1, 1),
        ("+(56-60) to maximum Mana", 1, 2),
    ]),
    # --- single-side only: Branch B, which pairs no finishing -----------
    ("boots-suffix-only", "Leviathan Greaves", 84, [
        ("+(46-48)% to Fire Resistance", 1, 1),
        ("+(46-48)% to Cold Resistance", 1, 2),
    ]),
    ("boots-prefix-only", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("30% increased Movement Speed", 2, 2),
    ]),
]

#: Same shape, but the mod texts are BENCH CRAFTS. Split out because they
#: go through resolve_crafted_target_mod, and because stage 5 (multimod)
#: is expected to change exactly these and nothing else.
CRAFTED_CORPUS: list[tuple[str, str, int, list[tuple[str, int | None, int]], list[str]]] = [
    ("boots-one-craft", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("+(46-48)% to Fire Resistance", 1, 2),
    ], ["(18-21)% increased Armour\n+(12-14) to maximum Life"]),
    # THE stage-5 case: two bench crafts is impossible today without
    # multimod, and the planner currently prices it anyway.
    ("boots-two-crafts", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
    ], [
        "(18-21)% increased Armour\n+(12-14) to maximum Life",
        "+(16-20)% to Fire Resistance",
    ]),
]

#: Influence + delve, the two other target kinds that use the split-out
#: shape veiled is modelled on.
SPECIAL_CORPUS: list[tuple[str, str, int, list[tuple[str, int | None, int]]]] = [
    ("boots-hunter-influence", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("30% increased Movement Speed", 2, 2),
        ("Unaffected by Desecrated Ground", None, 3),
    ]),
    ("boots-delve-drop-only", "Leviathan Greaves", 84, [
        ("+(115-129) to maximum Life", 1, 1),
        ("You can apply an additional Curse", None, 2),
    ]),
]


def _canonical(pipelines) -> list:
    """Everything a plan asserts, and nothing that varies run to run.

    Costs are rounded because float noise is not a regression, but they
    are rounded FINELY (6 dp) so a real change of a fraction of a chaos
    still shows up.
    """
    out = []
    for p in pipelines:
        steps = []
        for phase, st in (
            [("crafted", s) for s in p.crafted_steps]
            + [("foundation", s) for s in p.foundation.steps]
            + [("finishing", s) for s in (p.finishing.steps if p.finishing else [])]
        ):
            steps.append({
                "phase": phase,
                "description": st.description,
                "cost_chaos": round(st.cost_chaos, 6),
                "probability": None if st.probability is None else round(st.probability, 9),
                "precondition": st.precondition,
                "is_fracture": st.is_fracture,
                "cost_lines": [
                    {"label": ln["label"],
                     "count": round(ln["count"], 6),
                     "unit_chaos": round(ln["unit_chaos"], 6)}
                    for ln in st.cost_lines
                ],
            })
        out.append({
            "foundation": p.foundation.name,
            "finishing": p.finishing.name if p.finishing else None,
            "foundation_side": p.foundation_side,
            "finishing_side": p.finishing_side,
            "total_cost_chaos": round(p.total_cost_chaos, 6),
            "notes": list(p.foundation.notes) + list(p.finishing.notes if p.finishing else []),
            "steps": steps,
        })
    return out


def _run_case(index, rates, names, label, base_name, ilvl, specs, crafted_texts=()):
    base = index.base_items_by_name[base_name]
    resolved = [
        resolve_target_mod(index, base_name, ilvl, text, tier)
        for text, tier, _ in specs
    ]
    slot_ids = [sid for _, _, sid in specs]
    next_slot = max(slot_ids, default=0) + 1
    for text in crafted_texts:
        resolved.append(resolve_crafted_target_mod(index, base_name, base.item_class, text))
        slot_ids.append(next_slot)
        next_slot += 1

    unresolved = [
        (s.raw_text, s.error) for s in resolved if s.resolved is None
    ]
    errors = slot_validation_errors(resolved, slot_ids, index)
    if unresolved or errors:
        # Reported rather than skipped: a corpus entry that silently
        # stopped resolving would quietly stop testing anything.
        return {"case": label, "unresolved": unresolved, "validation_errors": errors,
                "pipelines": []}

    pipelines = run_planner(
        index, base.tags, base.item_class, ilvl, resolved, rates, names,
        base.excluded_mod_tags, include_fossils=False, slot_ids=slot_ids,
    )
    return {"case": label, "unresolved": [], "validation_errors": [],
            "pipelines": _canonical(pipelines)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--league", default=None,
                    help="pin a league so a price refresh cannot masquerade as a regression")
    ap.add_argument("--only", default=None, help="substring filter on case label")
    args = ap.parse_args()

    data = load()
    index = build_index(data)
    names = build_currency_names(data)
    league = args.league or list_leagues()[0]
    rates = league_rates(league)

    cases = []
    for label, base, ilvl, specs in CORPUS + SPECIAL_CORPUS:
        cases.append((label, base, ilvl, specs, ()))
    for label, base, ilvl, specs, crafted in CRAFTED_CORPUS:
        cases.append((label, base, ilvl, specs, crafted))

    results = []
    for label, base, ilvl, specs, crafted in cases:
        if args.only and args.only not in label:
            continue
        results.append(_run_case(index, rates, names, label, base, ilvl, specs, crafted))

    print(json.dumps({
        "repoe_version": data.version if hasattr(data, "version") else None,
        "league": league,
        "cases": results,
    }, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
