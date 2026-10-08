#!/usr/bin/env python3
"""Precompute data/mod_pools.json, the whole mod-availability dataset.

Thin CLI wrapper around backend/app/mod_pools.py, which is what the
server itself uses, so this script and the live app share one
implementation rather than two. See that module's docstring for the
encoding and why it exists.

Re-run whenever data/repoe is updated. Forgetting is not fatal: the
payload records the RePoE version it came from and the server rebuilds
automatically on a mismatch, at the cost of ~3s on the next startup.

  python scripts/build_mod_pools.py            # build
  python scripts/build_mod_pools.py --verify   # build + prove losslessness
  python scripts/build_mod_pools.py --verify --exhaustive-influence
"""
from __future__ import annotations

import gzip
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.base_catalog import list_available_mods  # noqa: E402
from app.influence import INFLUENCE_ORDER, ITEM_CLASS_TO_SLOT  # noqa: E402
from app.mod_pools import PAYLOAD_PATH, build_payload, decode, save_payload  # noqa: E402
from app.mod_pools import _signature  # noqa: E402
from app.repoe_data import build_index, load  # noqa: E402


LEVELS = (1, 30, 68, 84, 100)


def verify(payload: dict, index) -> int:
    """Every pickable base, at several item levels, must decode to exactly
    what the server would have computed. This is the entire safety net for
    deleting the round trip, so it checks all 1005 bases, not a sample."""
    bases = sorted(payload["base_to_pool"])
    print(f"verifying {len(bases)} bases x {len(LEVELS)} item levels ...")
    t0 = time.time()
    bad = 0
    for i, name in enumerate(bases):
        for ilvl in LEVELS:
            live = list_available_mods(index, name, ilvl)
            mine = decode(payload, name, ilvl)
            if json.dumps(live, sort_keys=True) != json.dumps(mine, sort_keys=True):
                bad += 1
                if bad <= 5:
                    print(f"  MISMATCH {name} @ ilvl {ilvl}")
        if i and i % 200 == 0:
            print(f"  ... {i}/{len(bases)}")
    print(f"verified in {time.time() - t0:.1f}s -> {bad} mismatches")
    return bad


def verify_influence(payload: dict, index, exhaustive: bool = False) -> int:
    """The same proof on the influence axis.

    By default this walks the 217 SIGNATURE REPRESENTATIVES rather than all
    1005 bases, which is sound by construction rather than by sampling: the
    tag an influence injects is `ITEM_CLASS_TO_SLOT[item_class] + influence`,
    a pure function of `item_class`, and `item_class` is element 0 of
    `_signature` -- so every base sharing a signature necessarily gets the
    same injected tag and the same overlay. That property is ASSERTED below
    rather than assumed, because it is the thing making the short run
    equivalent to the long one.

    `--exhaustive-influence` does all 1005 x 6 anyway, for a data update.
    """
    by_sig: dict[tuple, list[str]] = {}
    for name in sorted(payload["base_to_pool"]):
        by_sig.setdefault(_signature(index.base_items_by_name[name]), []).append(name)

    # The property the short run rests on.
    for sig, names in by_sig.items():
        classes = {index.base_items_by_name[n].item_class for n in names}
        if len(classes) != 1:
            print(f"  SIGNATURE SPANS CLASSES {sorted(classes)} -- short run is unsound")
            return 1
        if classes.pop() not in ITEM_CLASS_TO_SLOT:
            print(f"  NO INFLUENCE SLOT for {sig[0]!r} -- ITEM_CLASS_TO_SLOT is stale")
            return 1

    bases = (
        sorted(payload["base_to_pool"])
        if exhaustive
        else [names[0] for names in by_sig.values()]
    )
    scope = "ALL bases" if exhaustive else f"{len(bases)} signature representatives"
    print(f"verifying influence: {scope} x {len(INFLUENCE_ORDER)} influences "
          f"x {len(LEVELS)} item levels ...")
    t0 = time.time()
    bad = 0
    for i, name in enumerate(bases):
        for influence in INFLUENCE_ORDER:
            for ilvl in LEVELS:
                live = list_available_mods(index, name, ilvl, influence)
                mine = decode(payload, name, ilvl, influence)
                if json.dumps(live, sort_keys=True) != json.dumps(mine, sort_keys=True):
                    bad += 1
                    if bad <= 5:
                        print(f"  MISMATCH {name} @ ilvl {ilvl} influence={influence}")
        if i and i % 50 == 0:
            print(f"  ... {i}/{len(bases)}")
    print(f"verified in {time.time() - t0:.1f}s -> {bad} mismatches")
    return bad


def main() -> int:
    data = load()
    index = build_index(data)

    t0 = time.time()
    payload = build_payload(data, index)
    build_s = time.time() - t0
    raw = save_payload(payload)

    print(f"RePoE version : {payload['repoe_version']}")
    print(f"pools         : {len(payload['pools'])} distinct, {len(payload['base_to_pool'])} bases")
    print(f"interned      : {len(payload['texts'])} strings")
    print(f"built in      : {build_s:.1f}s")
    print(f"wrote         : {PAYLOAD_PATH}  {len(raw) / 1024 / 1024:.2f} MB raw"
          f"  ({len(gzip.compress(raw, 9)) / 1024:.0f} KB gzipped on the wire)")

    print(f"influence     : {len(payload['influence_overlays'])} distinct overlays "
          f"for {len(payload['overlay_index']) * len(INFLUENCE_ORDER)} "
          f"(pool, influence) pairs")

    if "--verify" in sys.argv:
        print()
        bad = verify(payload, index)
        print()
        bad += verify_influence(
            payload, index, exhaustive="--exhaustive-influence" in sys.argv
        )
        if bad:
            print("FAILED: payload is not lossless, do not ship it")
            return 1
        print("payload reproduces the server exactly, influenced and not")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
