# Crafting Planner — Algorithm Plan

Companion to [CRAFTING_PLANNER_DESIGN.md](CRAFTING_PLANNER_DESIGN.md). That
doc says *what* archetypes exist and *what* rules to encode; this doc is
*how* the pipeline actually turns a target item into ranked, costed methods.

Data files are pulled locally via `scripts/fetch_repoe_data.py` (RePoE,
poe1 fork) and `scripts/fetch_currency.py` (poe.ninja, chaos-equivalent
rates) — see those scripts for exact sources. Both write into `data/`,
which is gitignored since it's fully regenerable.

## 0. A field the design doc didn't call out: `type`

Every mod in `mods.json` has a `type` string that groups all tiers of the
same affix line together (e.g. `IncreasedLife0` … `IncreasedLife12` all
share `type: "IncreasedLife"`), plus a human-readable `text` field
(`"+(115-129) to maximum Life"`) and `name` (the affix name, `"Athlete's"`).
This is the key the whole tier-resolution step hangs off — it's not in the
original design notes but everything below depends on it.

**Correction from an earlier draft of this doc**: tier number is *fixed
per family*, not relative to the target item's ilvl. Tier 1 is always the
same specific mod (same fixed value range) — ilvl only determines whether
that fixed tier is *reachable* on a given item, not which tier counts as
"1". Two things narrow a family down to a base's actual fixed tier list:

- **Tag eligibility**: a tier only counts for a given base at all if its
  `spawn_weights` includes one of the base's tags with weight > 0. This
  is per-tier, not per-family — e.g. in the `IncreasedLife` family,
  `IncreasedLife9` ("Fecund") explicitly lists `boots: weight 0`
  (excluded from boots), and `IncreasedLife10-12` ("Vigorous"/
  "Rapturous"/"Prime") only spawn on `shield`/`body_armour`. So for
  *boots specifically*, the highest tag-eligible tier is `IncreasedLife8`
  ("Athlete's", req_lvl 54) — that's genuinely Tier 1 for boots, full
  stop, regardless of the target item's ilvl. This is why the Plague Pace
  worked example (ilvl 85) correctly shows Athlete's as Tier 1: it's not
  that Prime etc. were unreachable at ilvl 85, it's that they don't spawn
  on boots at any ilvl.
- **Reachability given ilvl**: among the tag-eligible tiers for a base,
  sort by `required_level` descending — that fixed order *is* the tier
  list (Tier 1 = top, Tier 2 = next, …). Separately, only entries with
  `required_level <= item_level` are actually in the item's weighted pool
  right now. A fixed Tier 1 can still be *unreachable* on a specific item
  if its ilvl is too low (e.g. movement speed on boots: fixed Tier 1 is
  35%/req ilvl 86; an ilvl 84 boots can only reach the fixed Tier 2, 30%
  — Tier 1 doesn't shift down to mean "30% at ilvl 84").

So tier resolution is two independent filters (tag eligibility fixes
*what the tier list is*; ilvl gates *which of those are currently
reachable*), not one ilvl-relative computation as originally written here.

A `type` family mixes normal weighted-pool tiers with essence-only,
unique-only, implicit-only, and delve/hellscape-only variants. **Resolved**
(verified against the data, not guessed): the normal weighted-roll pool is
exactly `domain == "item"` AND `generation_type in {"prefix", "suffix"}`
AND `is_essence_only == False`, plus nonzero `spawn_weight` for one of the
base's tags. This one combination cleanly excludes every other mechanic
without any naming-convention guessing: uniques/implicits/synthesis
implicits (`generation_type: "unique"`, confirmed despite the misleading
label), Hellscape (`generation_type: "scourge_benefit"` /
`"scourge_detriment"`), eldritch implicits (`"searing_exarch_implicit"` /
`"eater_of_worlds_implicit"`), enchantments, crucible tree, delve/blight/
sanctum/heist/expedition/necropolis-specific mods (~30 other
`generation_type` values total), and bench-craftable mods (`domain:
"crafted"` — confirmed cross-referenced against
`crafting_bench_options.json`'s `add_explicit_mod`, e.g.
`HelenaMasterIncreasedLife1`; these belong to `bench_multimod_finish`'s
own lookup, not this pool).

One known residual gap: a handful of mods from defunct one-off game modes
keep normal-looking `domain`/`generation_type`/nonzero weight — e.g.
`MovementVelocity2Royale` (a PoE Royale-only variant, req_lvl 5, sitting
between the real Runner's/Sprinter's tiers) — with no clean field to
exclude them by. Current mitigation: a small id-substring denylist
(`Royale`, expand as more are found), spot-checked per family, not a
general solution.

**Correction (found via real-item testing): essence-only mods need to be
resolvable, but NOT interleaved into the numbered tier ladder.** First
attempt got this half right: essence-only mods genuinely need to resolve
instead of erroring out (an item can carry one), but merging them into
the same Tier 1..N sequence as reroll tiers was wrong and broke a
previously-correct case — a real item's "Athlete's" (Tier: 1) life mod
started resolving as "Tier 4" once 3 essence-only life tiers got sorted
above it by `required_level`. Cross-checked against a real pasted item:
essence-only mods get **no tier annotation at all** in the game's own
advanced tooltip (confirmed — a "chance to Avoid being Shocked" essence
mod on a real item had no "(Tier: N)" tag), which independently confirms
tier numbering only ever counts the weighted-roll pool.

Fixed model: `tier_ladder()` is reroll-only again (unchanged from the
original design, essence-only mods excluded, numbered 1..N). A new
`essence_tier_ladder()` returns a family's essence-only mods separately,
unnumbered (`tier: None`), each tagged with which essence(s) force it.
Text/family matching (§2 step 2) still searches across both — an
essence-only mod's text needs to resolve to the right family — but a
*specific* tier request (`min_tier`) only ever looks up the reroll
ladder, matching what the game itself annotates. When no tier is given
(the essence-only case), the resolver instead matches the mod's actual
rolled value range against each essence-only candidate's declared
min/max to identify which one it is.

**Extended to a general "mechanic-exclusive domain" mechanism**, found
incrementally via real pasted items — each new one was a `domain` value
the resolver didn't know about yet:

- **Veiled/unveiled mods** (`domain: "unveiled"`, Jun/Betrayal). Unlike
  essence, **each distinct veiled stat combination is its own `type`
  family** (e.g. the "Chosen" movement speed variant that also grants
  "if you haven't been Hit Recently" is a different family from the one
  granting Onslaught-on-Kill), so there's normally exactly one candidate
  per family — no ranking needed, and per direct confirmation, tiering
  "doesn't really matter" for these (real tooltips give them no tier
  annotation, same as essence). Also confirmed by the same source: a
  **bench-crafted version of a similar stat is a distinct, lower-tier
  `domain: "crafted"` mod**, already handled separately via the "Master
  Crafted" tag (§2's parsing step below) — not to be confused with the
  veiled version.
- **Delve-exclusive mods** (`domain: "delve"`) — narrower in practice
  (e.g. abyssal socket mods), not a typical crafting target, but
  resolvable now rather than erroring.
- **Mercenary-exclusive mods** (`domain: "mercenary"`) — a Mercenary-
  contract-exclusive source, same treatment.

All three share the same eligibility mechanism as the reroll ladder (real
per-tag `spawn_weight`, just never reached by random rolling) and the
same single-candidate-per-family shape, so rather than hand-writing a
near-identical `X_tier_ladder()`/branch per domain, the implementation
generalized to a single `EXCLUSIVE_DOMAINS` tuple + one
`exclusive_tier_ladder(index, family, base_tags, domain)` function, and
`TierEntry` carries a `source` field (`"reroll" | "essence" | one of
EXCLUSIVE_DOMAINS`) instead of ad-hoc per-source booleans. New domains
found later are a one-line addition to the tuple, not a new function.

Two more real bugs found via this same item, both fixed:

- **Multi-line order mismatch**: a veiled mod's two stat lines can appear
  in the *opposite order* on a live tooltip from RePoE's own `text`
  field order (confirmed: a veiled AoE/gem-level mod lists "Area of
  Effect" first in RePoE but displays gem level first in-game). Text
  matching was line-order-sensitive and missed it. Fixed by sorting each
  mod's per-line skeletons before joining (`text_skeleton()`), on both
  sides of the comparison — order no longer matters.
- **Unsafe single-candidate shortcut during disambiguation**: when a
  mod's skeleton matches multiple candidate `type` families (a real case
  — two different underlying stats, `base_mana_reservation_efficiency_+%`
  vs `mana_reservation_efficiency_-2%_per_1`, render identical display
  text), the resolver tries each family and keeps the one that uniquely
  produces a match. But the "exactly one candidate in this domain, trust
  it" shortcut (reasonable when a family is *already* uniquely
  identified) is unsafe here: two different families can each have
  exactly one Delve-domain candidate, and only one actually matches the
  rolled value — blindly trusting "single candidate" made both look
  resolved. Fixed: that shortcut now requires an explicit value-range
  match (`verify=True`) whenever it's being used as part of multi-family
  disambiguation, and only skips verification once the family itself is
  already the sole match.

RePoE data quirk found via a different item: the live tooltip can append
`" — Unscalable Value"` to a stat that doesn't scale with quality/quantity
(e.g. "Has 1 Abyssal Socket — Unscalable Value") — this is a live-UI
annotation, not part of RePoE's template text, so text normalization
strips it before matching.

**Mod weight display**: for reroll-ladder entries specifically (i.e. mods
*not* exclusive to essence or an EXCLUSIVE_DOMAINS mechanic), each
`TierEntry` now also carries the raw `effective_spawn_weight` for the
base being resolved against. This is the raw weight number used in
weighted-roll probability math, not a computed hit-probability (that
needs the full pool sum — §3/§4, not yet built) — shown as a diagnostic/
reference value. Essence and EXCLUSIVE_DOMAINS entries carry
`weight: None`, since spawn_weight doesn't mean the same thing for a mod
that's never reached by random rolling.

**Went comprehensive instead of discovering domains one item at a time.**
The incremental approach (add a domain each time a real item surfaces one)
doesn't scale — a full scan of `mods.json` found 29 distinct `domain`
values (besides `"item"` and `"crafted"`) that produce prefix/suffix mods:
`area`, `map_relic`, `brequel_graft`, `affliction_jewel`, `abyss_jewel`,
`watchstone`, `heist_npc`, `heist_area`, `unveiled`, `flask`,
`affliction_charm`, `leaguestone`, `misc`, `sentinel`, `delve`,
`sanctum_relic`, `atlas`, `heist_trinket`, `expedition_relic`, `monster`,
`templar_relic`, `crucible_remnant`, `chest`, `deepwater_chart`,
`tincture`, `mercenary`, `veiled`, `memory_lines`, `ducat_crafted`. All are
now in `EXCLUSIVE_DOMAINS` up front. This is safe to do broadly: a domain
whose mods only carry weight for tags no gear item has (e.g.
`"watchstone"`) simply never matches a gear base, so including domains
irrelevant to typical crafting targets causes no false positives — it
just means whichever item type actually uses that domain (a Watchstone,
a Heist Trinket, a Map Relic, …) resolves correctly if someone pastes one.

**A second, structurally different gap surfaced from the same sweep**: a
Breach-lord-exclusive mod (`"of Esh"`, `+% Critical Strike Chance by
Overcapped Lightning Resistance`) turned out to be plain `domain: "item"`
— not a distinct domain at all — but with `spawn_weight: 0` for *every*
tag, not just this base's. RePoE doesn't give these their own domain the
way unveiled/delve/mercenary mods get one, so weight-based reroll
eligibility (needs weight > 0) and essence eligibility (needs
`is_essence_only`) both structurally can't see them — they'd be invisible
regardless of how many entries `EXCLUSIVE_DOMAINS` has. A full scan found
**1186** such mods, and they're genuinely heterogeneous (spot-checked:
Breach-lord mods, Maven-influence mods, "Inverted"/"Enhanced" variants,
and others not yet identified) — there's no clean per-mechanic split
available in the data. Handled as one catch-all pool, `other_item_mods()`
— source label `"other"` — folded into the same dict-of-pools machinery
as the real exclusive domains (§5's per-family resolution already treats
`exclusive_tiers` as a `domain -> entries` dict, so this needed no new
code path, just one more key). Unlike every other ladder, this one is
**not base-tag-gated** — there's no signal to gate by (weight is 0 for
every tag, not just ones this base lacks) — so it trades a little
precision (a mod meant for a different item type could in principle
text-match against the wrong base) for actually resolving instead of
silently failing, which given the goal (broad coverage over the
mechanic-specific mod pools) is the right default.

**One more essence gap found alongside this**: essence resolution only
ever tried to identify a specific tier by matching a rolled numeric
*range* — but an essence mod can have a fixed, non-ranged value ("You
gain Onslaught for 6 seconds when Hit", no roll variance, only one
essence tier for that family at all), which has no `(lo-hi)` range to
extract even when there's nothing to disambiguate. Fixed by reusing the
same "trust a lone candidate, else match by range" helper already built
for the exclusive-domain tracks (§0's disambiguation-safety note above)
for essence too, rather than essence having its own narrower one-off
matching rule.

## 1. Data layer (`repoe_data` module)

Load once, build indices, cache in memory for the process lifetime:

- **`mods_by_type`**: `type` → list of mod entries, sorted by
  `required_level` ascending. Powers tier resolution (§2).
- **`mods_by_tag`**: base-item tag → list of `(mod_id, weight)` for mods
  whose `spawn_weights` include that tag with weight > 0. Powers pool
  construction (§3).
- **`mods_by_group`**: `group` name → list of mod ids. Powers mutual
  exclusion when building "remaining pool after slot X is filled" (§4,
  bench-block).
- **`base_item_tags`**: base name → `{tags, item_class}`, from
  `base_items.json`.
- **`essence_forcers_by_class`**: `item_class` → `{mod_id → [essence
  names that force it]}`, from `essences.json`'s per-class `mods` map.
  This is also how an essence-only mod's tier *eligibility* is
  determined for a given base — see the §0 correction below, its
  `spawn_weight` is always 0 by design, so weight-based eligibility can't
  be used for it.
- **`fossil_bias`**: fossil id → `{positive_tags: [(tag, weight)],
  negative_tags: [(tag, weight)], forbidden_tags, forced_mods}`, from
  `fossils.json`.
- **`bench_options_by_class`**: item class → list of bench craft option
  entries (cost, added mod, prefix/suffix-lock flags), from
  `crafting_bench_options.json`.
- **`currency_rates`**: currency id → chaos value, from the poe.ninja
  snapshot.

## 2. Resolving a target mod from human input

Input target mods will most naturally be given as text copy-pasted off an
item (like the appendix in the design doc) or a loose description ("life
regen suffix, T1+"). Resolution pipeline:

1. Strip value ranges/numbers from the pasted stat line, normalize
   whitespace → a template like `"increased Movement Speed"`.
2. Match against `text` templates across all mods (regex built from each
   mod's `text` with the numeric range stripped to `\d+`), constrained by
   the base item's eligible tags. This should almost always land on
   exactly one `type` family.
3. Given the family, filter to "normal droppable" tiers per §0 that are
   also tag-eligible for the target base (spawn_weight > 0 for one of the
   base's tags) — this fixed, ilvl-independent list is the base's real
   tier ladder for that affix. Sort descending by `required_level`:
   position in that list is the tier number (Tier 1 = top).
4. Map the user's requested tier (e.g. "Tier 1") to that fixed entry, then
   separately check `required_level <= item_level` for reachability. If
   the requested tier isn't reachable at the item's ilvl, that's a hard
   constraint violation to surface immediately (no archetype can roll a
   tier the base's ilvl doesn't unlock) — not something to silently
   downgrade to the best reachable tier.
5. Record `generation_type` (prefix/suffix) and `groups` from the mod
   entry directly — no inference needed there.

Output of this stage: for each target mod, a `TargetMod` with `type`
family, `generation_type`, `groups`, `min_required_level` (the tier
cutoff), `required: bool`.

The overall item spec also needs an `influences: []` field — read directly
off the pasted item text's footer lines ("Shaper Item", "Elder Item",
"Searing Exarch Item", etc.), not looked up from RePoE (a base item's
*current* influence is per-instance state, not base-type data). This
drives the hard applicability gate on fracturing and eldritch currency in
§5 (implemented: `planner.plan` disables fracture for an influenced item,
and `eldritch_block_exalt` refuses one outright).

## 3. Building the weighted pool for a base + ilvl

For a given base item and a given `generation_type` (prefix or suffix):

1. Start from `mods_by_tag` for each tag on the base, union the mod
   lists, dedupe by mod id, sum weights per tag (RePoE weights are
   already per-tag, so a mod eligible via two tags on the base uses the
   higher/appropriate single tag weight per PoE's real sampling rule —
   need to confirm against community-verified sampling behavior, not
   just naively summed).
2. Drop mods where `required_level > item_level`.
3. Drop `is_essence_only` mods (they never appear in this pool).
4. This is the "full eligible pool" for that generation_type. Probability
   of a specific mod on a fresh roll = its weight ÷ pool weight sum.

This pool is the shared foundation every archetype's math sits on top of.

## 4. Probability primitives

- **`hit_prob(pool, accepted_mod_ids)`**: sum of accepted mods' weights ÷
  pool weight sum. Used directly for "spam until any acceptable mod in
  this slot appears."
- **`expected_attempts(p)`** = `1/p` (geometric distribution). This is the
  core conversion from probability → expected number of currency-item
  uses, for every archetype except essence (which is deterministic on the
  forced slot).
- **`pool_after_exclusion(pool, filled_mod_id)`**: remove the filled mod
  and every mod sharing any of its `groups` from the pool, renormalize.
  Used for bench-block-then-slam and for reasoning about multi-mod-in-
  one-craft scenarios (e.g. hitting 2 target suffixes simultaneously via
  chaos spam — second slot's pool excludes the first slot's group).
- **Multi-slot simultaneous target** (e.g. want mod A in suffix slot 1
  *and* mod B in suffix slot 2 on the same chaos-spam roll): approximate
  as independent draws from the same base pool minus each other's groups,
  acknowledging PoE's real without-replacement sampling across slots is
  more complex than pure independence — flag this as an approximation in
  the report, not silently.

## 5. Archetype interface

The real PoE rule of thumb isn't "pick one archetype for the whole item" —
it's a **two-phase pipeline**: finish one entire affix side (prefixes or
suffixes) in bulk, then precision-finish the remaining side with a
narrower technique. The 7 archetypes split into two tiers accordingly:

- **Foundation** (fills one whole side from scratch): `chaos_spam`,
  `essence_fracture`, `fossil_combo`, `harvest`.
- **Finishing** (precision-fills the remaining side, given the other side
  is already locked and must not be disturbed): `bench_multimod_finish`,
  `exalt_slam_bench_block`, `harvest`, `eldritch_block_exalt`.

`harvest` appears in both tiers — it's dual-role: a bulk "reforge
[category]" craft can fill a whole side (foundation), or a targeted
"augment [category]" craft can add one mod to a single remaining open slot
without disturbing the rest (finishing). Its `applicable()` takes a
`role: foundation | finishing` parameter since the eligibility check
differs per role (see harvest's cost sketch below).

Each archetype implements:

```
applicable(target, role) -> bool   # can this technique reach the target, in this role?
preconditions(target) -> [Step0]   # e.g. "must start from a fractured base"
plan(target) -> [Step]             # ordered list of priced actions
expected_cost_chaos(target) -> float
```

An archetype is **not applicable** and is skipped (not just penalized) if,
e.g., a required target mod is `is_essence_only` and the archetype isn't
essence-based, or a required mod's family has no reachable tier within
the essence's forced-mod tier at that item's essence level.

### Influence gating (fracture and eldritch)

Two techniques are hard-gated by the target item's **existing** influence
type, read off the pasted item text (e.g. "Shaper Item"/"Elder Item"
footer lines — RePoE has no notion of a specific item's current influence,
this is purely an input-parsing concern, not a data lookup):

- If the item already carries a **Shaper / Elder / Crusader / Redeemer /
  Hunter / Warlord** influence, both **fracturing** (the Step 0
  precondition below) and **all eldritch currency** are entirely
  unavailable — not priced-high, just not applicable. Implemented: an
  influence target sets `disable_fracture` in `planner.plan`, and
  `eldritch_block_exalt` refuses an influenced item.
- Otherwise, applying Searing Exarch/Eater of Worlds influence (if the
  item doesn't already have it) is a single, cheap Eldritch Ember/Ichor
  application rather than a scarce precondition. Non-influenced and
  eldritch-influenced items are otherwise crafted identically.

  **The dominance mechanic itself is NOT specified here.** An earlier
  sketch in this document described how to flip which Horror is dominant
  and the user has confirmed it was simply wrong, so it has been deleted
  rather than left to read as a specification. `eldritch_block_exalt`'s
  live dominance step text still carries that wrong assumption and is
  flagged in the code as unverified; correcting it is its own task, with
  the wiki page as the source.

### Preconditions / Step 0 (fracture)

Per the design doc's rule: if a required mod is not essence-forceable and
its `hit_prob` in its pool is below a threshold (needs a concrete cutoff —
proposing **p < 1%**, i.e. expected attempts > ~100, as "not reasonably
hittable by reroll," open to tuning), or it's essence-only but conflicts
with another required essence-only mod, the plan emits a Step 0
precondition instead of pricing a reroll loop for it — **unless the item
has other (Shaper/Elder/Crusader/Redeemer/Hunter/Warlord) influence, in
which case fracturing isn't available at all and the whole plan is
inapplicable if that mod is otherwise unreachable.** Cost for the
remaining steps is computed *given* Step 0 is satisfied — Step 0 itself is
reported separately as "acquire this base" rather than priced in chaos
(trade price for a fractured base isn't derivable from RePoE/poe.ninja
currency data).

### Per-archetype cost sketch

- **chaos_spam**: `expected_attempts(hit_prob(full pool, all required mods
  hit simultaneously)) × chaos_orb_price`.
- **essence_fracture**: forced slot is free (prob 1); remaining slots'
  cost = chaos-spam math on the *reduced* pool (essence's own forced mod's
  group excluded) using Scouring+Essence per attempt instead of Chaos.
- **fossil_combo**: same as chaos_spam but pool weights are first
  transformed by `fossil_bias` (multiply positive-tag mods, zero out
  `forbidden_tags`/negative-weight-0 mods) before computing `hit_prob`;
  cost per attempt = fossil(s) + resonator price.
- **harvest**: RePoE has no dedicated harvest data file, but every mod's
  `implicit_tags` field looks like a strong proxy for Harvest's reforge
  categories (`IncreasedLife8` → `["resource", "life"]`,
  `MovementVelocity4` → `["speed"]`, `FireResist8` → `["elemental",
  "fire", "resistance"]`) — plan to build a small hardcoded map from
  Harvest's craft-category names (Reforge Life, Reforge Speed, Reforge
  Resistance, …) to `implicit_tags` values, spot-checked against the real
  Harvest UI before implementation. A reforge/augment **guarantees a mod
  tagged with the chosen category lands in the slot, not the exact target
  mod** — so cost math is `hit_prob` on the category-filtered
  (implicit_tags-matching) subset of the pool, same shape as chaos_spam
  but on a much smaller, higher-density pool. In the **foundation** role
  this fills a whole side via repeated reforges; in the **finishing**
  role, an "augment" targets one remaining open slot without touching
  existing mods. Acquiring the specific harvest craft itself
  (sacred-grove availability) isn't priced by any data source here —
  flag as manual/unpriced input for now.
- **bench_multimod_finish**: bench-craft a fixed mod into one slot
  (`crafting_bench_options.json` cost, deterministic), forcing multimod if
  needed to keep 2 existing mods safe, then chaos-spam or exalt-slam the
  remaining open slot.
- **exalt_slam_bench_block**: bench-craft a common non-target mod into one
  slot to strip its `group` (and weight) from the pool, then
  `hit_prob(pool_after_exclusion, accepted_mods)` for a single Exalted
  Orb slam on the last open slot.
- **eldritch dominance**: deliberately unspecified. The sketch that used
  to sit here (apply Exarch/Eater influence, flip whichever Horror is
  dominant via an Ember/Ichor tier→cost table, then roll the
  Horror-specific pool) was wrong about the mechanic, per the user, and
  has been removed so nothing here reads as something to build from. The
  dominance step text `eldritch_block_exalt` ships today inherits that
  same wrong assumption and is marked unverified in the code.

## 6. Currency → chaos-equivalent

Every archetype's per-attempt cost is a `{currency_id: count}` map (e.g.
`{"chaos": 1}`, `{"essence-of-hatred": 1, "scouring-orb": 1}`). Convert via
`currency_rates` at report time: `chaos_cost = sum(count * rates[id])`.
Currency ids in `crafting_bench_options.json`/fossil costs are RePoE
metadata paths (`Metadata/Items/Currency/...`), not poe.ninja's slug ids
(`chaos`, `divine`, ...) — need a small mapping table between the two
naming schemes, built once against the known currency set (~30-40 items,
not the full 102-line list).

## 7. Ranking & report

Ranked results are **composed (foundation, finishing) pipelines**, one
phase per affix side, not single archetypes — this matches how the
worked Plague Pace example is actually structured (essence+fracture fills
all three suffixes, then bench-block+exalt-slam+dominance-flip fills the
remaining prefixes).

1. For each of the two side assignments — foundation-on-prefixes +
   finishing-on-suffixes, and foundation-on-suffixes + finishing-on-
   prefixes — check which assignment is structurally valid (e.g. if only
   one side has essence-only or fracture-requiring mods, that side must
   be the foundation side, since finishing techniques can't reach those).
2. Heuristic for which side *should* be the foundation side: the side
   with more required mods, or mods needing a fracture/essence
   precondition, goes to foundation (bulk rerolling handles simultaneous
   multi-mod targets well); the side with fewer/more flexible
   requirements (e.g. an OR condition like "life OR movement speed") goes
   to finishing (single-slot precision tools suit 1-2 remaining open
   mods). Where both assignments are structurally valid, compute both and
   keep whichever is cheaper rather than hardcoding a direction.
3. For each valid assignment, run every foundation archetype's
   `applicable()` against that side, and every finishing archetype's
   `applicable()` against the other side (computed on the pool *after*
   the foundation side is locked in — finishing must treat the foundation
   side's mods/groups as fixed, not reroll-able).
4. Combined expected cost for a pipeline = foundation's
   `expected_cost_chaos` + finishing's `expected_cost_chaos`.
5. Sort all valid pipelines ascending by combined cost, take top 2-3.
6. Report per pipeline: which side each phase targets, step-by-step plan
   for both phases, probability at each step, expected currency spend per
   step and total, and any Step 0 preconditions, influence-gating notes,
   or approximations flagged (per §4's multi-slot caveat).

## Implementation status

**Built and working end-to-end** (backend `app/`, wired into
`POST /api/plan`): §1 (`repoe_data.py`), §2 (`mod_resolver.py`,
`item_parser.py`), §3/§4 (`pool.py` — `build_pool`, `hit_prob`,
`expected_attempts`, `pool_after_exclusion`, `joint_hit_prob`), §6
(`currency.py`), and §7's pipeline composition/ranking (`planner.py`).
Verified against a real scenario on Hydrascale Boots: an
essence-foundation pipeline (214.76c) correctly outranks a pure-chaos-spam
one (509.92c) for the same target, and a single-side-only target
correctly skips the finishing phase entirely (`finishing: None`).

**§5 archetypes implemented**: `chaos_spam`, `essence_fracture`
(foundation), `exalt_slam_bench_block` (finishing) — chosen specifically
because none of them depend on the still-missing hand-entered cost data
(harvest, eldritch) below. Two scope simplifications, called out in each
module's own docstring rather than left implicit:

- `essence_fracture` only does the essence-forcing half of its name — the
  *fracture*-as-Step-0-precondition logic (§5's "Preconditions" section:
  flag a hard-to-hit non-essence mod as needing a pre-fractured base
  rather than pricing an astronomical reroll count) isn't implemented
  yet. A side with a very-low-probability non-essence mod will just
  report a very expensive chaos-spam-shaped cost instead of flagging the
  precondition.
- `exalt_slam_bench_block` treats every mod on the finishing side as one
  OR-acceptable outcome for a *single* remaining slot (matches
  `CRAFTING_PLANNER_DESIGN.md`'s own "life OR movement speed" example
  exactly). It does not yet handle a finishing side that genuinely needs
  several separate slots each filled with a specific different mod —
  that needs a sequential multi-step model, deferred along with
  `bench_multimod_finish`.

**Not yet implemented**: `bench_multimod_finish` (needs the sequential
multi-slot model above), and the correct eldritch dominance mechanic (see
§5 — the old sketch was wrong and has been removed). `fossil_combo`,
`harvest`, `eldritch_block_exalt`, the fracture precondition and
influence gating are all built since this section was written.

## Open questions still outstanding

1. **Tier cutoff for "flag as Step 0 fracture precondition"** — moot until
   the fracture-precondition logic above is implemented; still proposing
   1% hit probability whenever that happens.
2. **Multi-tag weight resolution** (§3 step 1) — `effective_spawn_weight`
   uses "first matching tag in the mod's own list order," consistently
   applied everywhere (resolver and pool math both use it) but still
   unverified against real game sampling behavior.
3. **The eldritch dominance mechanic** — the assumption this document
   used to record is wrong (confirmed by the user); the wiki page is the
   source to rebuild it from. Harvest's craft-category mapping and cost
   tables, listed here as the other blocker, have since been done.
4. **Currency mapping completeness** — `currency.py`'s
   `REPOE_ID_TO_SLUG` override table covers the ~16 basic currencies
   actually exercised by the implemented archetypes so far; a new
   archetype referencing an unmapped currency will show up as `unpriced`
   in that step rather than silently mis-costing (verified: `cost_to_chaos`
   returns unpriced ids explicitly, never guesses).

## Module layout (updated to reflect what's actually built)

```
scripts/fetch_repoe_data.py   # done
scripts/fetch_currency.py     # done — now also pulls Essence/Fossil categories
app/repoe_data.py             # done — §1
app/item_parser.py            # done — §2 (item-tooltip parsing)
app/mod_resolver.py           # done — §2
app/pool.py                   # done — §3, §4
app/currency.py               # done — §6
app/archetypes/
    base.py                   # done — §5 interface + SideTarget model
    chaos_spam.py              # done — foundation
    essence_fracture.py        # done (essence-forcing only) — foundation
    fossil_combo.py             # not started — foundation
    harvest.py                  # not started — foundation + finishing (dual role)
    bench_multimod_finish.py    # not started — finishing
    exalt_slam_bench_block.py  # written but currently unused — see below
app/planner.py                # done — §7, now per-side (no foundation/finishing split — see below)
app/craft_sim.py               # done — universal affix-count distribution + Monte Carlo hit-prob
main.py                        # done — FastAPI app, POST /api/plan wires all of the above
```

## Rework per user domain knowledge (real crafting sequence walkthrough)

The two-phase foundation/finishing framing, and `exalt_slam_bench_block`,
have been superseded by direction from an actual worked example — kept in
the codebase but not currently wired into `planner.py`, pending the
finishing-side model described below.

**Essence-forceability and fracture, corrected.** An item can only have
**one fractured mod, ever** — `essence_fracture` was letting a pipeline
fracture on *both* sides simultaneously, which is impossible; each side
now independently tries chaos_spam vs essence_fracture (see `planner.py`)
but the "at most one fracture total" constraint across the whole pipeline
still needs enforcing (open item, not yet fixed). Essence-forceability is
now checked directly against `essences.json` for *every* required mod on
a side (`essence_forcers_by_class`), not by whether a mod's resolution
happened to come from the essence track — confirmed this matters: on a
real test item, "Screaming Essence of Zeal" turned out to force a
*prefix* mod that had resolved via plain reroll, an essence path the old
logic would never have found. The fracture target is the lowest-weight
mod among a side's *other* required mods specifically (not compared to
the general pool) — verified against real weights (a 500-weight mod vs.
1000 for its sibling on the same side) and cross-checked step-by-step
against Craft of Exile numbers for the finishing side (see below).

**Universal affix-count distribution (`craft_sim.py`).** The single
biggest correctness gap found this way: every probability calculation
previously assumed a slot always exists for every required mod. Real PoE
behavior, confirmed against community-verified numbers: a freshly-rolled
side ends up with 1 affix 2/3 of the time, 2 affixes 1/4 of the time, 3
affixes only 1/12 of the time — this is a *general* rule, not specific to
any currency or archetype, so it's hardcoded once
(`AFFIX_COUNT_DISTRIBUTION`) and every archetype must route its
probability math through it. Implemented via Monte Carlo simulation
(simulate the roll — sample a count, draw that many mods sequentially
with real group-based exclusion — many times, take the hit rate) rather
than closed-form algebra, since it generalizes to new scenarios (extra
guaranteed slots from fracture/essence via `pre_filled_count`, eventually
the eldritch/annul branching below) without a new derivation each time.
Verified this was a real, large bug: a suffix's true expected-attempts
was ~4x higher than the old slot-count-blind number once corrected (0.56%
vs. the old, wrong 2.17%) — because 3/4 of rerolls in that scenario don't
even produce the 3rd slot needed to land the mod at all, which the old
`joint_hit_prob` had no way to represent. `chaos_spam` and
`essence_fracture` both now call `craft_sim.monte_carlo_hit_prob` instead
of the old `pool.joint_hit_prob` (still present, no longer called by
either).

**Verified against Craft of Exile, step by step, for a specific finishing
sequence** (eldritch-chaos reforge → annul away junk prefixes, restart on
mistake → bench-block the highest-weight *non-target* group → exalt-slam
→ on miss, remove the crafted blocker for free, then annul: 50/50 recover
vs. full restart): single-slot pool math matched Craft of Exile's
"chance to hit" numbers closely (1/12≈1/11.67, 1/10≈1/9.5, one case off by
~20% — likely a base/ilvl difference in the reference, not a method
error) after fixing a real bug found along the way: the "block the
highest-weight group" step must exclude *both* target mods' own groups,
not just pick the global maximum (which, on the test item, was one of the
targets' own group — blocking your own target's group makes hitting it
impossible). This finishing sequence itself — eldritch chaos/annul with
restart-on-failure, bench-block, exalt with miss-recovery — is not
implemented yet; the plan is Monte Carlo simulation of the whole
described decision process (chosen over closed-form renewal-equation
algebra given how many coupled branches it has), picking up once the
sequence is fully specified.
