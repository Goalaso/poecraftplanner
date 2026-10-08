"""Builds the self-contained data blob a client needs to run
`fossils.search()` itself, plus the fixture dumper that validates a
client-side port against this (Python) reference implementation.

Design rule: **pre-compute anything the client would otherwise have to
re-derive.** Every re-derivation is a chance for a translation bug, and
the fossil math here is independently cross-checked against poedb.tw and
Craft of Exile (see `fossils.py`'s module docstring) — a silent port bug
would undo that validation invisibly. So the server ships:

- `more`/`fewer`/`blocked` already split out of each fossil's raw
  `positive_mod_weights`/`negative_mod_weights` (no `_fossil_effect`
  port needed).
- `is_sanctified`/`is_faceted`/`blocks_tagless` as plain booleans (no
  fossil-name string matching in the client, which is how those three
  special mechanics are currently detected).
- Faceted's `added_mods` already resolved into ready-to-use pool entries
  with weights computed via `effective_spawn_weight` against this base's
  own tags — so the client needs no RePoE mod database at all.
- Each pool entry carrying its own `tags` and `required_level`, the only
  two mod properties `combo_multiplier` actually reads.

What's left for the client is genuinely just the search: combination
enumeration, pool reweighting, the exact hit-probability recursion, and
cost arithmetic.
"""
from __future__ import annotations

from app.currency import RESONATOR_ID_BY_SOCKETS, price_repoe_id
from app.fossils import (
    _blocks_tagless,
    _fossil_effect,
    _is_faceted,
    _is_sanctified,
    _is_supported_fossil,
    INJECT_ADDED_MODS,
)
from app.pool import PoolEntry
from app.repoe_data import RepoeIndex, effective_spawn_weight


def _entry_json(index: RepoeIndex, e: PoolEntry) -> dict:
    mod = index.mods.get(e.mod_id, {})
    return {
        "mod_id": e.mod_id,
        "groups": list(e.groups),
        "weight": e.weight,
        # The only two mod properties combo_multiplier reads.
        "tags": list(mod.get("implicit_tags") or []),
        "required_level": mod.get("required_level", 0),
    }


def _added_entries(index: RepoeIndex, fossil: dict, base_tags: set[str]) -> dict[str, list[dict]]:
    """Faceted's `added_mods`, pre-resolved per side into pool entries —
    mirrors `fossils._inject_added_mods`'s own weighting/filtering, done
    here so the client doesn't need the mods database. Entries are NOT
    deduplicated against the live pool here; the client still skips ones
    already present, same as `_inject_added_mods` does."""
    out: dict[str, list[dict]] = {"prefix": [], "suffix": []}
    if not INJECT_ADDED_MODS:
        return out
    for mod_id in fossil.get("added_mods") or []:
        mod = index.mods.get(mod_id)
        if mod is None:
            continue
        gen_type = mod.get("generation_type")
        if gen_type not in out:
            continue
        weight = effective_spawn_weight(mod, base_tags)
        if weight <= 0:
            continue
        out[gen_type].append(
            {
                "mod_id": mod_id,
                "groups": list(mod.get("groups", [])),
                "weight": weight,
                "tags": list(mod.get("implicit_tags") or []),
                "required_level": mod.get("required_level", 0),
            }
        )
    return out


def build_client_data(
    index: RepoeIndex,
    base_tags: set[str],
    rates: dict[str, float],
    currency_names: dict[str, str],
) -> dict:
    """Everything a client needs to run the fossil search for one base.

    Only fossils with a resolvable market price are included — that's the
    same filter `candidate_fossils` applies, and it's what cuts
    fossils.json's hundreds of entries (unreleased/hidden variants with
    no price data, which would otherwise look spuriously free) down to
    the ~18 real tradeable ones.
    """
    fossils = []
    for fid, f in index.fossils.items():
        if not _is_supported_fossil(f):
            continue
        price = price_repoe_id(rates, currency_names, fid)
        if price is None:
            continue
        more, fewer, blocked = _fossil_effect(f)
        fossils.append(
            {
                "id": fid,
                "name": f.get("name", fid),
                "more": more,
                "fewer": fewer,
                "blocked": sorted(blocked),
                "is_sanctified": _is_sanctified(f),
                "is_faceted": _is_faceted(f),
                "blocks_tagless": _blocks_tagless(f),
                "price": price,
                "added_entries": _added_entries(index, f, base_tags),
            }
        )

    resonators = {}
    for sockets, rid in RESONATOR_ID_BY_SOCKETS.items():
        resonators[str(sockets)] = {
            "id": rid,
            "name": currency_names.get(rid, rid),
            "price": price_repoe_id(rates, currency_names, rid),
        }

    return {"fossils": fossils, "resonators": resonators}


def job_json(index: RepoeIndex, job) -> dict:
    """One `fossil_jobs.FossilJob` as JSON. Pools are inlined per job:
    they're small (~24 KB raw, ~1.6 KB gzipped for both sides) and
    inlining keeps each job independently runnable, which is what a
    Worker wants."""
    return {
        "job_id": job.job_id,
        "input_hash": job.input_hash,
        "prefix_pool": [_entry_json(index, e) for e in job.prefix_pool],
        "suffix_pool": [_entry_json(index, e) for e in job.suffix_pool],
        "prefix_accepted": [sorted(s) for s in job.prefix_accepted],
        "suffix_accepted": [sorted(s) for s in job.suffix_accepted],
        "required_tags_per_mod": [sorted(s) for s in job.required_tags_per_mod],
        "prefix_forced": job.prefix_forced,
        "suffix_forced": job.suffix_forced,
    }
