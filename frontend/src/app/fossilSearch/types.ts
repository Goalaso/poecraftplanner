// Data contract for the client-side fossil search. Everything here is
// produced by the backend (app/fossil_client_data.py) -- deliberately
// pre-computed so the client re-derives as little as possible, since
// every re-derivation is a chance for a translation bug in math that's
// independently cross-checked against poedb.tw and Craft of Exile.

/** One candidate mod in a roll pool, carrying the only two mod
 *  properties the reweighting math actually reads (`tags`,
 *  `requiredLevel`) so no mod database is needed client-side. */
export interface PoolEntry {
  mod_id: string;
  groups: string[];
  weight: number;
  tags: string[];
  required_level: number;
}

/** A fossil, with its raw positive/negative weight lists already split
 *  into more/fewer/blocked, and its three special mechanics already
 *  identified by flag rather than by name-matching. */
export interface FossilData {
  id: string;
  name: string;
  /** tag -> multiplier (>1), combining ADDITIVELY across fossils. */
  more: Record<string, number>;
  /** tag -> multiplier (<1), combining MULTIPLICATIVELY. */
  fewer: Record<string, number>;
  /** Tags this fossil blocks outright. */
  blocked: string[];
  /** Untagged: applies 1 + 0.01*(required_level - 40) to EVERY mod, as a
   *  standalone multiplicative factor rather than joining `more`'s
   *  additive pool. */
  is_sanctified: boolean;
  is_faceted: boolean;
  /** Opulent: blocks any mod with NO tags at all (not tag-based). */
  blocks_tagless: boolean;
  price: number;
  /** Faceted's added_mods, pre-resolved per side into ready-to-use pool
   *  entries with weights already computed against this base's tags. */
  added_entries: { prefix: PoolEntry[]; suffix: PoolEntry[] };
}

export interface ResonatorData {
  id: string;
  name: string;
  price: number | null;
}

export interface FossilClientData {
  fossils: FossilData[];
  /** Keyed by socket count ("1".."4"). */
  resonators: Record<string, ResonatorData>;
}

/** One fully-specified search the server wants run. The client never
 *  decides WHAT to search for -- side/fracture/finishing choices are all
 *  made server-side; this is purely "given exactly this, which fossil
 *  combination is cheapest". */
export interface FossilJob {
  job_id: number;
  /** Fingerprint of the inputs; echoed back so the server can detect a
   *  shifted enumeration instead of pairing a result with the wrong job. */
  input_hash: string;
  prefix_pool: PoolEntry[];
  suffix_pool: PoolEntry[];
  prefix_accepted: string[][];
  suffix_accepted: string[][];
  required_tags_per_mod: string[][];
  prefix_forced: number;
  suffix_forced: number;
}

export interface FossilComboResult {
  fossil_ids: string[];
  fossil_names: string[];
  resonator_id: string;
  probability: number;
  expected_attempts: number;
  per_attempt_cost_chaos: number;
  total_cost_chaos: number;
  unpriced: string[];
}

/** What the client sends back per job. `result: null` means "searched,
 *  found no viable combination" -- a real answer, distinct from never
 *  having reported on the job at all. */
export interface FossilJobResult {
  job_id: number;
  input_hash: string;
  result: FossilComboResult | null;
}
