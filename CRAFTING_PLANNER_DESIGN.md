# PoE1 Crafting Planner — Design Notes

## Goal
Input: a target rare item (base type, item level, target mods with minimum
acceptable tier, required vs. nice-to-have).
Output: 2-3 ranked crafting methods, each with an expected chaos-equivalent
cost, drawn from a fixed set of known technique archetypes (not a full
open-ended search).

## Data sources
- **RePoE** (`repoe-fork.github.io`, poe1 export) — static, re-pull per
  league/patch, not per-request.
  - `mods.json` — per mod: `spawn_weights` (tag→weight pairs, used for
    weighted-sampling probability), `groups` (mutual-exclusion groups),
    `generation_type` (prefix/suffix), `required_level` (ilvl gate),
    `stats` (tier value ranges), `is_essence_only`.
  - `essences.json` — which essence forces which mod, per item class/tier.
  - `fossils.json` — tag bias/block behavior per fossil.
  - `crafting_bench_options.json` — bench craft options (incl.
    prefixes/suffixes-cannot-be-changed, multimod).
- **poe.ninja** — dynamic, sync every few hours (data itself refreshes
  ~hourly). Documented endpoints:
  - `GET /poe1/api/economy/exchange/current/overview?league={league}&type=Currency`
  - Leagues endpoint lists active leagues; first entry = current challenge league.
  - Use to convert "expected units of currency X" → chaos-equivalent cost.
- **Small hardcoded reference tables** (not from an API, rarely change):
  - Eldritch Ember/Ichor currency-tier → implicit-tier costs (for computing
    dominance-flip cost).

## Core algorithm: curated archetypes, not full MDP search
Rejected: solving the fully general adaptive multi-step planning problem
(stochastic shortest-path over the whole action space) — real but avoidable
complexity/state-blowup.

Adopted: maintain a fixed list of named technique archetypes (chaos spam,
essence + fracture, fossil combo, harvest, bench-multimod-finish-other-side,
exalt-slam with bench-craft block, eldritch dominance-flip for prefix/suffix
targeting). For a given target, evaluate each applicable archetype's
expected cost using the weighted-sampling math, then rank and return the
top 2-3. This mirrors how an experienced player already reasons about a
craft — the tool formalizes and costs it out rather than discovering it.

## Key rules to encode
- **Mod eligibility / probability**: filter `mods.json` entries by base
  item tags + `required_level`; probability of a given mod on a roll =
  its weight ÷ sum of eligible weights. `groups` enforces "only one mod
  per group."
- **Essence-forceable check**: cross-reference a target mod against
  `essences.json` for the item's class. `is_essence_only` flags mods that
  *only* ever appear via essence (never via normal weighted rolls).
- **Fracture handling**: NOT priced as an action. If a target mod is
  either (a) not essence-forceable and too low-weight to reasonably hit
  by random reroll, or (b) essence-only and incompatible with other
  required mods in the same essence application — flag it as a
  **Step 0 precondition**: "acquire a base with `<mod>` fractured
  (trade, drop, or essence-then-fracture-yourself)." Cost for the rest of
  the method is computed assuming Step 0 is already done.
- **Eldritch dominance**: which Horror (Searing Exarch vs. Eater of
  Worlds) is dominant is determined by comparing current implicit tiers
  on the item (higher tier = dominant), NOT fixed. Dominance determines
  whether Eldritch Chaos/Annulment/Exalted target prefixes (Exarch
  dominant) or suffixes (Eater dominant). Dominance can be deliberately
  flipped mid-craft by investing more Ember/Ichor into the other
  implicit — model this as an explicit action with its own cost table.
- **Bench-block + exalt-slam**: to raise odds of hitting one of several
  acceptable mods (e.g. life OR movement speed) on a final open slot,
  bench-craft a high-weight non-target mod into another slot first
  (removing its weight, and any mod sharing its `group`, from the
  remaining pool) before slamming. Success probability = sum of accepted
  mods' weights ÷ filtered pool weight.

## Worked test case
"Plague Pace" Hydrascale Boots (dual Exarch/Eater influenced, ilvl 85) —
used throughout the design conversation to validate the model: fractured
life-regen suffix + Essence of Anger spam for the other suffixes, then
Exarch-dominance-flip + bench-block + exalt-slam for prefixes (life or
movement speed) plus a bench-crafted "avoid freeze" mod.

## Appendix: full target item text

```
Item Class: Boots
Rarity: Rare
Plague Pace
Hydrascale Boots
--------
Quality: +20% (augmented)
Armour: 145 (augmented)
Evasion Rating: 145 (augmented)
Memory Strands: 61
--------
Requirements:
Level: 68
Str: 56
Dex: 56
--------
Sockets: G W-W W 
--------
Item Level: 85
--------
{ Searing Exarch Implicit Modifier (Greater) }
Drops Sapped Ground while moving, lasting 3 seconds
(Enemies on your Sapped Ground are Sapped. They deal 6% less Damage)
{ Eater of Worlds Implicit Modifier (Perfect) }
17(16-17)% increased Rallying Cry Buff Effect
--------
{ Prefix Modifier "Athlete's" (Tier: 1) — Life }
+128(115-129) to maximum Life
{ Prefix Modifier "Gazelle's" (Tier: 3) — Speed }
25% increased Movement Speed
{ Master Crafted Prefix Modifier "Upgraded" — Elemental, Cold, Ailment }
100% chance to Avoid being Frozen
{ Suffix Modifier "of the Phoenix" (Tier: 1) — Life }
Regenerate 89.8(64.1-96) Life per second
{ Suffix Modifier "of Everlasting" (Tier: 1) — Life }
20(20-21)% increased Life Regeneration rate
{ Suffix Modifier "of Tzteosh" (Tier: 1) — Elemental, Fire, Resistance }
+48(46-48)% to Fire Resistance
Searing Exarch Item
Eater of Worlds Item
```
