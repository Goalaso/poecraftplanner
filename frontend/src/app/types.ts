import type { FossilClientData, FossilJob } from "./fossilSearch/types";

export type TierEntry = {
  mod_id: string;
  name: string;
  text: string;
  required_level: number;
  tier: number | null;
  reachable: boolean;
  source: string; // "reroll" | "essence" | "unveiled" | "delve" | "mercenary" | ...
  is_essence_only: boolean;
  essence_names: string[];
  weight: number | null;
};

export type ModResolution = {
  raw_text: string;
  base_item: string;
  type_family: string | null;
  generation_type: string | null;
  groups: string[] | null;
  tier_ladder: TierEntry[] | null;
  essence_tiers: TierEntry[] | null;
  exclusive_tiers: Record<string, TierEntry[]>;
  requested_tier: number | null;
  resolved: TierEntry | null;
  reachable: boolean;
  error: string | null;
  /** Which target slot this mod belongs to; mods sharing an id are
   *  ALTERNATIVES for one requirement. null means it's its own slot. */
  slot_id?: number | null;
};

export type CostLine = {
  /** e.g. "Deafening Essence of Woe" — what you actually go and buy. */
  label: string;
  count: number;
  /** Price of ONE, in chaos. Always chaos: a unit price in divine would
   *  be a fraction nobody can act on. */
  unit_chaos: number;
};

export type PlanStep = {
  description: string;
  probability: number | null;
  cost_chaos: number | null;
  /** Pre-formatted native price ("4x Exalted Orb") to show INSTEAD of a
   *  chaos/divine figure. Set for bench crafts, whose price is a fixed
   *  list of currency you hand over rather than an amount of value. */
  cost_display?: string | null;
  unpriced: string[];
  precondition: boolean;
  /** What this step's price is made of: one entry per currency, so the
   *  total can be checked rather than trusted. Empty when the cost has no
   *  simple decomposition. */
  cost_lines: CostLine[];
  is_fracture: boolean;
  /** Getting the influence onto the item — the one step that has to
   *  happen before everything else even though it arrives in
   *  crafted_steps (see the backend field of the same name). Hoisted to
   *  the front of the wizard exactly like is_fracture is. */
  is_influence_acquisition: boolean;
  fractured_mod_text: string | null;
};

export type ArchetypeResult = {
  name: string;
  applicable: boolean;
  reason: string | null;
  steps: PlanStep[];
  total_cost_chaos: number;
  notes: string[];
};

export type PlannedMethod = {
  name: string;
  foundation: ArchetypeResult;
  finishing: ArchetypeResult | null;
  steps: PlanStep[];
  total_cost_chaos: number;
  notes: string[];
  // "prefix"/"suffix" the foundation/finishing phase targeted; foundation_side
  // is null for a joint technique settling both sides at once, finishing_side
  // is null when there's no finishing phase. Used to figure out which
  // resolved_mods are locked in at each step-wizard checkpoint.
  foundation_side: string | null;
  finishing_side: string | null;
  // Which influence this method crafts the item as, player-facing
  // ("Redeemer", not the data's internal `eyrie` — the backend
  // translates). null for a plain item. Methods within one ranking can
  // differ: an ambiguous influence target is planned once per candidate
  // influence and the results ranked against each other.
  influence: string | null;
  // Same steps as foundation.steps/finishing.steps/crafted_steps, kept
  // separate (not sliced out of the flattened `steps` above, which gets a
  // fracture-hoisting resort that can move a step across the phase seam).
  foundation_steps: PlanStep[];
  finishing_steps: PlanStep[] | null;
  crafted_steps: PlanStep[];
};

export type PlanResponse = {
  resolved_mods: ModResolution[];
  methods: PlannedMethod[];
  divine_rate: number;
  /** Phase 1 of the client-side fossil flow only: searches for this
   *  client to run. When present, `methods` has no fossil pipelines yet —
   *  post the answers to /api/plan/fossil-results for the real ranking. */
  fossil_jobs?: FossilJob[] | null;
  fossil_client_data?: FossilClientData | null;
  /** Phase 2 only: non-zero means the server had to redo searches the
   *  client was supposed to have done. */
  fossil_fallback_computes?: number | null;
};

export type LeaguesResponse = {
  leagues: string[];
  default: string | null;
};

export type ParsedAffix = {
  kind: string;
  name: string;
  tier: number | null;
  category: string;
  bench_crafted: boolean;
  fractured: boolean;
  text: string;
  resolution: ModResolution | null;
  name_matches: boolean | null;
};

export type ParseItemResponse = {
  base_item: string | null;
  item_level: number | null;
  influences: string[];
  base_item_known: boolean;
  affixes: ParsedAffix[];
  implicits: string[];
  warnings: string[];
};

// group -> archetype label -> base item names (see app/base_catalog.py)
export type BaseGroups = Record<string, Record<string, string[]>>;

export type AvailableTier = {
  tier: number;
  text: string;
  required_level: number;
  weight: number;
  reachable: boolean;
};

export type AvailableEssenceTier = {
  text: string;
  required_level: number;
  reachable: boolean;
  essence_names: string[];
};

export type AvailableCraftedTier = {
  text: string;
  required_level: number;
  reachable: boolean;
};

/** Delve DROP-only: it arrives pre-rolled on an item found in the mine
 *  and no craft can put it there, so it never appears in the random-roll
 *  ladder and carries no weight. Distinct from AvailableFossilTier. */
export type AvailableDelveTier = {
  text: string;
  required_level: number;
  reachable: boolean;
};

/** Fossil-only: it DOES roll, but only while the naming fossil is in the
 *  resonator, so it is absent from the ordinary ladder and its weight is
 *  meaningless outside that craft. The three Faceted Fossil gem-level
 *  mods and Hollow Fossil's Abyssal Socket are the whole set. */
export type AvailableFossilTier = {
  text: string;
  required_level: number;
  reachable: boolean;
  fossil_names: string[];
  /** False for a fossil-only mod the fossil search cannot aim at: Hollow
   *  Fossil FORCES its Abyssal Socket rather than adding it to the roll
   *  pool, so it sits outside the weight model the search uses. Such a
   *  mod is shown but not selectable, since choosing it could only ever
   *  produce "no pipelines". */
  plannable: boolean;
};

/** An influence-exclusive modifier, available only while the item carries
 *  that influence.
 *
 *  Unlike every other non-reroll tier here (essence / delve / fossil), this
 *  one carries a real `weight` and is counted in the family's total,
 *  because on an influenced item it rolls from the ordinary pool like
 *  anything else. That is why choosing an influenced base visibly lowers
 *  every NORMAL family's share: the denominator genuinely grew. */
export type AvailableInfluenceTier = {
  text: string;
  required_level: number;
  reachable: boolean;
  influence: string;
  weight: number;
};

export type AvailableModFamily = {
  family: string;
  tags: string[];
  tiers: AvailableTier[];
  essence_tiers: AvailableEssenceTier[];
  crafted_tiers: AvailableCraftedTier[];
  delve_tiers: AvailableDelveTier[];
  fossil_tiers: AvailableFossilTier[];
  influence_tiers: AvailableInfluenceTier[];
  weight: number;
  side_pct: number;
  weight_pct: number;
};

export type SideTotals = {
  tier_count: number;
  weight: number;
};

export type AvailableModsResponse = {
  prefixes: AvailableModFamily[];
  suffixes: AvailableModFamily[];
  prefix_totals: SideTotals;
  suffix_totals: SideTotals;
};

/** One unveil outcome on a specific base. See backend app/unveil.py. */
export type VeiledMod = {
  mod_id: string;
  name: string;
  text: string;
  required_level: number;
  weight: number;
  /** Share of this side's live pool: the odds on a SINGLE draw. */
  weight_pct: number;
  /** Odds this modifier alone is among the offers. Lower than its
   *  group's figure whenever the group has several members, since only
   *  one member of a group is ever offered. */
  p_offered: number;
  tags: string[];
};

/** Modifiers sharing a mod group, which the game will not offer
 *  together. Widening within one of these is free probability; at most
 *  one member can ever show up. */
export type UnveilGroup = {
  key: string;
  mods: VeiledMod[];
  weight: number;
  weight_pct: number;
  /** Odds SOME member of this group is offered. */
  p_offered: number;
  /** Excluded: nothing in this group can be offered. */
  on_item: boolean;
  /** Why. "on_item" = the item already carries one from this group.
   *  "planned" = the craft aims at one, and two modifiers sharing a
   *  group can never coexist. "manual" = an explicit toggle. */
  reason: "on_item" | "planned" | "manual" | null;
  /** The modifier that claimed the group, for either inferred reason. */
  matched_text: string | null;
};

export type UnveilSide = {
  groups: UnveilGroup[];
  total_weight: number;
  pool_size: number;
  group_count: number;
  offers: number;
  selected_count: number;
  p_any_selected: number;
  p_any_selected_uniform: number;
};

export type UnveilResponse = {
  base_item: string;
  item_class: string;
  prefix: UnveilSide;
  suffix: UnveilSide;
  /** Item modifiers that matched nothing on this base, so excluded
   *  nothing. Shown rather than swallowed: a silently unmatched modifier
   *  makes the odds quietly too low. */
  unresolved_item_mods: string[];
  /** The item already has a veiled modifier. Only ONE is ever allowed on
   *  an item, fractured included, so there is nothing left to unveil. */
  item_has_veiled_mod: boolean;
};
