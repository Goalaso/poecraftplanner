// Port of backend/app/fossils.py's reweighting + combination search.
// Kept structurally close to the Python so the two can be diffed by eye,
// and held to matching the dumped fixtures exactly (see
// scripts/dump_fossil_fixtures.py) -- this math is independently
// cross-checked against poedb.tw and Craft of Exile, so a silent
// translation bug would undo that validation with no visible symptom.

import { exactJointHitProb, expectedAttempts } from "./craftSim";
import type { FossilClientData, FossilComboResult, FossilData, FossilJob, PoolEntry } from "./types";

const MAX_RESONATOR_SOCKETS = 4;

/**
 * Python's built-in round() is banker's rounding (round-half-to-EVEN):
 * round(2.5) == 2, round(3.5) == 4. JS Math.round is round-half-UP, so
 * Math.round(2.5) == 3. `reweight_pool` rounds every entry's weight on
 * every combo, so using Math.round here would silently skew pool weights
 * on exact .5 boundaries -- which fossil multipliers (x/100 ratios)
 * produce readily. Weights are always positive here, so this only needs
 * to handle the positive case.
 */
export function pyRound(x: number): number {
  const f = Math.floor(x);
  const diff = x - f;
  if (diff > 0.5) return f + 1;
  if (diff < 0.5) return f;
  return f % 2 === 0 ? f : f + 1;
}

const SANCTIFIED_REQUIRED_LEVEL_PIVOT = 40;

function sanctifiedMultiplier(requiredLevel: number): number {
  return 1 + 0.01 * (requiredLevel - SANCTIFIED_REQUIRED_LEVEL_PIVOT);
}

/**
 * Net spawn-weight multiplier a socketed set of fossils applies to one
 * mod, or `null` if any of them blocks it outright.
 *
 * NOTE: this mirrors the Python implementation's actual arithmetic, which
 * accumulates `more_total += max(matching_more)` from 0 (so two x10
 * fossils give 20, not 19). fossils.py's prose describes the additive
 * rule as `1 + sum(mult_i - 1)`; the code does the above, and the code is
 * what's been cross-checked against poedb.tw, so the code is what's
 * ported. Sanctified multiplies on top rather than joining the additive
 * pool.
 */
export function comboMultiplier(
  modTags: string[],
  requiredLevel: number,
  fossils: FossilData[],
): number | null {
  let moreTotal = 0;
  let fewerTotal = 1;
  let sanctifiedTotal = 1;
  let anyMore = false;

  for (const f of fossils) {
    if (f.is_sanctified) {
      sanctifiedTotal *= sanctifiedMultiplier(requiredLevel);
      continue;
    }
    // Opulent's block isn't tag-based -- it blocks mods with NO tags.
    if (modTags.length === 0 && f.blocks_tagless) return null;
    for (const t of modTags) {
      if (f.blocked.includes(t)) return null;
    }
    let bestMore: number | null = null;
    let bestFewer: number | null = null;
    for (const t of modTags) {
      const m = f.more[t];
      if (m !== undefined && (bestMore === null || m > bestMore)) bestMore = m;
      const w = f.fewer[t];
      if (w !== undefined && (bestFewer === null || w > bestFewer)) bestFewer = w;
    }
    if (bestMore !== null) {
      moreTotal += bestMore;
      anyMore = true;
    }
    if (bestFewer !== null) fewerTotal *= bestFewer;
  }
  if (!anyMore) moreTotal = 1;
  return moreTotal * fewerTotal * sanctifiedTotal;
}

/** Faceted's added_mods for this side, minus anything already in the
 *  pool -- pre-resolved server-side, so no mod database is needed here. */
function injectAddedEntries(
  pool: PoolEntry[],
  fossils: FossilData[],
  generationType: "prefix" | "suffix",
): PoolEntry[] {
  const extra: PoolEntry[] = [];
  const seen = new Set(pool.map((e) => e.mod_id));
  for (const f of fossils) {
    for (const e of f.added_entries[generationType]) {
      if (seen.has(e.mod_id)) continue;
      seen.add(e.mod_id);
      extra.push(e);
    }
  }
  return extra.length > 0 ? [...pool, ...extra] : pool;
}

/** The pool as it looks after rerolling with `fossils` socketed
 *  together: every weight adjusted, blocked/zero-weight entries dropped. */
export function reweightPool(
  pool: PoolEntry[],
  fossils: FossilData[],
  generationType: "prefix" | "suffix",
): PoolEntry[] {
  if (fossils.length === 0) return pool;
  const working = injectAddedEntries(pool, fossils, generationType);
  const result: PoolEntry[] = [];
  for (const e of working) {
    const mult = comboMultiplier(e.tags, e.required_level, fossils);
    if (mult === null) continue;
    const newWeight = pyRound(e.weight * mult);
    if (newWeight <= 0) continue;
    result.push({ ...e, weight: newWeight });
  }
  return result;
}

/** Fossils worth trying: everything supported and priced (the server
 *  already filtered to those) that doesn't block a REQUIRED mod.
 *  Deliberately NOT filtered by whether a fossil's positive tag matches
 *  a target -- one that only blocks an irrelevant tag can still help by
 *  removing a competing mod from the pool. */
export function candidateFossils(
  fossils: FossilData[],
  requiredTagsPerMod: string[][],
): FossilData[] {
  return fossils.filter((f) => {
    for (const tags of requiredTagsPerMod) {
      if (tags.length === 0 && f.blocks_tagless) return false;
      for (const t of tags) {
        if (f.blocked.includes(t)) return false;
      }
    }
    return true;
  });
}

function* combinations<T>(items: T[], k: number): Generator<T[]> {
  const idx = Array.from({ length: k }, (_, i) => i);
  if (k > items.length) return;
  yield idx.map((i) => items[i]);
  while (true) {
    let i = k - 1;
    while (i >= 0 && idx[i] === i + items.length - k) i--;
    if (i < 0) return;
    idx[i]++;
    for (let j = i + 1; j < k; j++) idx[j] = idx[j - 1] + 1;
    yield idx.map((i2) => items[i2]);
  }
}

export interface SearchProgress {
  done: number;
  total: number;
}

/**
 * The cheapest fossil combination that hits every target on the same
 * reroll, or `null` if none can. Mirrors `fossils.search()` including
 * its reachability short-circuit: fossils can only reweight mods already
 * in the pool (or inject Faceted's added_mods), so if a required mod has
 * no representative in either, no combination could ever help and the
 * whole enumeration is skipped.
 */
export function searchBestCombo(
  job: FossilJob,
  data: FossilClientData,
  onProgress?: (p: SearchProgress) => void,
  shouldCancel?: () => boolean,
): FossilComboResult | null {
  const prefixAccepted = job.prefix_accepted.map((a) => new Set(a));
  const suffixAccepted = job.suffix_accepted.map((a) => new Set(a));

  const injectable = { prefix: new Set<string>(), suffix: new Set<string>() };
  for (const f of data.fossils) {
    for (const side of ["prefix", "suffix"] as const) {
      for (const e of f.added_entries[side]) injectable[side].add(e.mod_id);
    }
  }
  const reachablePrefix = new Set([...job.prefix_pool.map((e) => e.mod_id), ...injectable.prefix]);
  const reachableSuffix = new Set([...job.suffix_pool.map((e) => e.mod_id), ...injectable.suffix]);
  const unreachable = (accepted: Set<string>[], reachable: Set<string>) =>
    accepted.some((a) => ![...a].some((id) => reachable.has(id)));
  if (unreachable(prefixAccepted, reachablePrefix)) return null;
  if (unreachable(suffixAccepted, reachableSuffix)) return null;

  const candidates = candidateFossils(data.fossils, job.required_tags_per_mod);
  const maxSize = Math.min(MAX_RESONATOR_SOCKETS, candidates.length);

  let totalCombos = 0;
  for (let size = 1; size <= maxSize; size++) {
    let c = 1;
    for (let i = 0; i < size; i++) c = (c * (candidates.length - i)) / (i + 1);
    totalCombos += Math.round(c);
  }

  const results: FossilComboResult[] = [];
  let done = 0;
  for (let size = 1; size <= maxSize; size++) {
    const resonator = data.resonators[String(size)];
    for (const combo of combinations(candidates, size)) {
      if (shouldCancel?.()) return null;
      done++;
      if (onProgress && done % 250 === 0) onProgress({ done, total: totalCombos });

      const rPrefix = reweightPool(job.prefix_pool, combo, "prefix");
      const rSuffix = reweightPool(job.suffix_pool, combo, "suffix");
      const p = exactJointHitProb(
        rPrefix, rSuffix, prefixAccepted, suffixAccepted, job.prefix_forced, job.suffix_forced,
      );
      if (p <= 0) continue;

      // Cost map insertion order mirrors Python's (resonator first, then
      // fossils in combo order) so floating-point summation matches.
      const unpriced: string[] = [];
      let perAttempt = 0;
      if (resonator?.price == null) unpriced.push(resonator?.id ?? `resonator_${size}`);
      else perAttempt += resonator.price;
      const counts = new Map<string, number>();
      for (const f of combo) counts.set(f.id, (counts.get(f.id) ?? 0) + 1);
      for (const [fid, n] of counts) {
        const f = combo.find((x) => x.id === fid) as FossilData;
        perAttempt += f.price * n;
      }

      const attempts = expectedAttempts(p);
      results.push({
        fossil_ids: combo.map((f) => f.id),
        fossil_names: combo.map((f) => f.name),
        resonator_id: resonator?.id ?? "",
        probability: p,
        expected_attempts: attempts,
        per_attempt_cost_chaos: perAttempt,
        total_cost_chaos: attempts * perAttempt,
        unpriced,
      });
    }
  }
  onProgress?.({ done, total: totalCombos });
  if (results.length === 0) return null;
  // Stable sort (spec-guaranteed since ES2019), matching Python's stable
  // sort so ties resolve to the same combo in both implementations.
  results.sort((a, b) => a.total_cost_chaos - b.total_cost_chaos);
  return results[0];
}
