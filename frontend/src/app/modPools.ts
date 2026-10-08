/** The whole mod-availability dataset, fetched once and queried locally.
 *
 *  This replaces a POST to /api/available-mods on every base-item click
 *  (~50-78KB each, and a POST no browser or CDN will cache). The answer
 *  is a pure function of static RePoE data, so the backend precomputes
 *  the entire thing into one payload: ~93KB gzipped for all 1005 bases,
 *  less than a single click used to cost.
 *
 *  Two things make it queryable offline:
 *
 *  - Bases sharing (item_class, tags, exclusions) share a mod pool, so
 *    1005 bases collapse to 217 pools plus a name -> pool index.
 *  - Item level affects NOTHING except each tier's `reachable` flag,
 *    which is just `required_level <= itemLevel`. So the payload stores
 *    no reachability and `decodeModPool` derives it per query, which is
 *    why editing the item level costs no request either.
 *
 *  Mirrors backend/app/mod_pools.py's `decode`, whose --verify pass
 *  checks the two agree on every base at five item levels. Change one,
 *  change the other.
 */
import type {
  AvailableCraftedTier,
  AvailableDelveTier,
  AvailableEssenceTier,
  AvailableFossilTier,
  AvailableModFamily,
  AvailableModsResponse,
  AvailableTier,
} from "./types";

/** Wire format. Arrays rather than objects throughout: repeating a key
 *  like "required_level" 20,000 times is most of what the interning is
 *  there to avoid. Indices point into `texts`. */
type EncodedTier = [text: number, requiredLevel: number, weight: number];
type EncodedEssenceTier = [text: number, requiredLevel: number, essenceNames: number[]];
type EncodedCraftedTier = [text: number, requiredLevel: number];
type EncodedDelveTier = [text: number, requiredLevel: number];
type EncodedFossilTier = [
  text: number,
  requiredLevel: number,
  fossilNames: number[],
  plannable: 0 | 1,
];
type EncodedFamily = [
  family: number,
  tags: number[],
  tiers: EncodedTier[],
  essenceTiers: EncodedEssenceTier[],
  craftedTiers: EncodedCraftedTier[],
  delveTiers: EncodedDelveTier[],
  fossilTiers: EncodedFossilTier[],
  weight: number,
  sidePct: number,
  weightPct: number,
];
/** An influence overlay. Deliberately NOT a widening of EncodedFamily:
 *  influence adds families rather than changing existing ones, so only the
 *  touched families are carried, and only the two things that differ --
 *  the influence tiers themselves and the family's new total weight. The
 *  base pool's 10-tuple is untouched, which is what keeps FAMILY_FIELDS
 *  and every existing positional read valid.
 *
 *  Which influence an overlay belongs to is its POSITION in
 *  `INFLUENCE_ORDER`, not a field -- repeating the name on ~3,800 tiers
 *  would cost more than the tiers do. */
type EncodedInfluenceTier = [text: number, requiredLevel: number, weight: number];
type EncodedInfluenceFamily = [
  family: number,
  tags: number[],
  tiers: EncodedInfluenceTier[],
  weight: number,
];
type EncodedInfluenceOverlay = {
  p: EncodedInfluenceFamily[];
  s: EncodedInfluenceFamily[];
  pt: [tierCount: number, weight: number];
  st: [tierCount: number, weight: number];
};

/** Frozen, and it must match backend/app/influence.py's INFLUENCE_ORDER
 *  exactly: the payload stores an INDEX into this, so reordering it
 *  silently remaps every overlay. Internal names, as the data uses them --
 *  `eyrie` is Redeemer, `basilisk` Hunter, `adjudicator` Warlord. */
export const INFLUENCE_ORDER = [
  "shaper",
  "elder",
  "crusader",
  "eyrie",
  "basilisk",
  "adjudicator",
] as const;
export type Influence = (typeof INFLUENCE_ORDER)[number];

type EncodedPool = {
  p: EncodedFamily[];
  s: EncodedFamily[];
  pt: [tierCount: number, weight: number];
  st: [tierCount: number, weight: number];
};

export type ModPoolsPayload = {
  repoe_version: string;
  built_at: string;
  texts: string[];
  pools: EncodedPool[];
  /** Deduped: 217 pools x 6 influences is 1302 pairs but only ~358
   *  distinct overlays, because pools sharing an item class share their
   *  influence modifiers. `overlay_index[pool][i]` indexes into this. */
  influence_overlays: EncodedInfluenceOverlay[];
  overlay_index: number[][];
  base_to_pool: Record<string, number>;
};

/** Bumped whenever the wire format changes. It goes in the request URL
 *  so an old and a new format can never share a browser cache entry --
 *  the reason a previously cached payload kept being decoded against a
 *  newer reader, failing with "delve.map is not a function". The server
 *  ignores the parameter; its only job is to be part of the cache key. */
const FORMAT = 5;

/** Number of fields in an encoded family, checked on arrival so a
 *  mismatch reports itself instead of surfacing as a random TypeError
 *  deep inside the decoder. */
const FAMILY_FIELDS = 10;

/** The overlay tuple has its own arity, and its own guard: FAMILY_FIELDS
 *  only ever looks at `pools[0].p[0]`, so a change to the overlay shape
 *  would slip past it entirely. */
const INFLUENCE_FAMILY_FIELDS = 4;

/** Module-level so the fetch survives component remounts, and so several
 *  components mounting at once share ONE request rather than racing. */
let pending: Promise<ModPoolsPayload> | null = null;

export function loadModPools(): Promise<ModPoolsPayload> {
  if (!pending) {
    pending = fetch(`/api/mod-pools?format=${FORMAT}`)
      .then((r) => {
        if (!r.ok) throw new Error(`Backend returned ${r.status}`);
        return r.json() as Promise<ModPoolsPayload>;
      })
      .then((payload) => {
        const sample = payload.pools?.[0]?.p?.[0];
        if (sample && sample.length !== FAMILY_FIELDS) {
          throw new Error(
            `Mod data is in an unexpected format (${sample.length} fields, expected ` +
              `${FAMILY_FIELDS}). Reload the page; if it persists the server and this ` +
              "page are on different versions.",
          );
        }
        // Checked separately: the guard above only ever inspects
        // `pools[0].p[0]`, so a change to the overlay tuple would sail
        // straight past it and surface as a TypeError mid-decode instead.
        const overlaySample = payload.influence_overlays?.[0]?.p?.[0];
        if (overlaySample && overlaySample.length !== INFLUENCE_FAMILY_FIELDS) {
          throw new Error(
            `Influence data is in an unexpected format (${overlaySample.length} fields, ` +
              `expected ${INFLUENCE_FAMILY_FIELDS}). Reload the page; if it persists the ` +
              "server and this page are on different versions.",
          );
        }
        return payload;
      })
      .catch((err) => {
        // Don't cache a failure: a transient error would otherwise make
        // the picker permanently empty for the rest of the session.
        pending = null;
        throw err;
      });
  }
  return pending;
}

export function decodeModPool(
  payload: ModPoolsPayload,
  baseItem: string,
  itemLevel: number,
  influence: Influence | null = null,
): AvailableModsResponse | null {
  const poolIndex = payload.base_to_pool[baseItem];
  if (poolIndex === undefined) return null;
  const pool = payload.pools[poolIndex];
  const T = payload.texts;

  const side = (families: EncodedFamily[]): AvailableModFamily[] =>
    families.map(
      ([family, tags, tiers, essence, crafted, delve, fossil, weight, sidePct, weightPct]) => ({
      family: T[family],
      tags: tags.map((t) => T[t]),
      tiers: tiers.map(
        ([text, requiredLevel, tierWeight], i): AvailableTier => ({
          tier: i + 1,
          text: T[text],
          required_level: requiredLevel,
          weight: tierWeight,
          reachable: requiredLevel <= itemLevel,
        }),
      ),
      essence_tiers: essence.map(
        ([text, requiredLevel, names]): AvailableEssenceTier => ({
          text: T[text],
          required_level: requiredLevel,
          reachable: requiredLevel <= itemLevel,
          essence_names: names.map((n) => T[n]),
        }),
      ),
      crafted_tiers: crafted.map(
        ([text, requiredLevel]): AvailableCraftedTier => ({
          text: T[text],
          required_level: requiredLevel,
          reachable: requiredLevel <= itemLevel,
        }),
      ),
      delve_tiers: delve.map(
        ([text, requiredLevel]): AvailableDelveTier => ({
          text: T[text],
          required_level: requiredLevel,
          reachable: requiredLevel <= itemLevel,
        }),
      ),
      fossil_tiers: fossil.map(
        ([text, requiredLevel, names, plannable]): AvailableFossilTier => ({
          text: T[text],
          required_level: requiredLevel,
          reachable: requiredLevel <= itemLevel,
          fossil_names: names.map((n) => T[n]),
          plannable: plannable === 1,
        }),
      ),
        // Filled by the overlay below when an influence is active.
        influence_tiers: [],
        weight,
        side_pct: sidePct,
        weight_pct: weightPct,
      }),
    );

  const out: AvailableModsResponse = {
    prefixes: side(pool.p),
    suffixes: side(pool.s),
    prefix_totals: { tier_count: pool.pt[0], weight: pool.pt[1] },
    suffix_totals: { tier_count: pool.st[0], weight: pool.st[1] },
  };
  if (influence === null) return out;

  const overlay =
    payload.influence_overlays[
      payload.overlay_index[poolIndex][INFLUENCE_ORDER.indexOf(influence)]
    ];
  // Influence modifiers only ever ADD, which is what lets this be an
  // overlay at all: a touched family either already exists (and gains
  // tiers plus a bigger weight) or is new. Nothing is removed.
  for (const [key, list] of [
    ["p", out.prefixes],
    ["s", out.suffixes],
  ] as const) {
    const byFamily = new Map(list.map((f) => [f.family, f]));
    for (const [family, tags, tiers, weight] of overlay[key]) {
      const name = T[family];
      let entry = byFamily.get(name);
      if (entry === undefined) {
        entry = {
          family: name,
          tags: tags.map((t) => T[t]),
          tiers: [],
          essence_tiers: [],
          crafted_tiers: [],
          delve_tiers: [],
          fossil_tiers: [],
          influence_tiers: [],
          weight: 0,
          side_pct: 0,
          weight_pct: 0,
        };
        list.push(entry);
        byFamily.set(name, entry);
      }
      entry.influence_tiers = tiers.map(([text, requiredLevel, w]) => ({
        text: T[text],
        required_level: requiredLevel,
        reachable: requiredLevel <= itemLevel,
        influence,
        weight: w,
      }));
      entry.weight = weight;
    }
  }
  // The percentages cannot carry over. Influence tiers are ROLLABLE, so
  // they enlarge both the family weights and the side totals that every
  // percentage is a fraction of -- which is also why an influenced base
  // visibly makes normal targets rarer rather than that being a display
  // artefact.
  out.prefix_totals = { tier_count: overlay.pt[0], weight: overlay.pt[1] };
  out.suffix_totals = { tier_count: overlay.st[0], weight: overlay.st[1] };
  const combined = overlay.pt[1] + overlay.st[1];
  for (const [list, total] of [
    [out.prefixes, overlay.pt[1]],
    [out.suffixes, overlay.st[1]],
  ] as const) {
    for (const f of list) {
      f.side_pct = total ? f.weight / total : 0;
      f.weight_pct = combined ? f.weight / combined : 0;
    }
    // Same total order the backend uses (see base_catalog.finalize): many
    // families tie on weight, and sorting by weight alone leaves the order
    // dependent on build sequence, which this side cannot reproduce.
    list.sort((a, b) => b.weight - a.weight || a.family.localeCompare(b.family));
  }
  return out;
}
