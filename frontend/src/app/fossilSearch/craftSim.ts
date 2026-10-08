// Port of the exact hit-probability math from backend/app/craft_sim.py.
// Kept structurally line-for-line with the Python so the two can be
// diffed by eye -- this math is cross-checked against poedb.tw and Craft
// of Exile, and a silent translation bug would undo that validation with
// no visible symptom. Held to matching the dumped fixtures exactly (see
// scripts/dump_fossil_fixtures.py).

import type { PoolEntry } from "./types";

/** Total mod count across BOTH sides for one full-item reroll: 4 two
 *  thirds of the time, 5 a quarter, 6 a twelfth. */
export const AFFIX_COUNT_DISTRIBUTION: Array<[number, number]> = [
  [4, 2 / 3],
  [5, 1 / 4],
  [6, 1 / 12],
];

export const MAX_PER_SIDE = 3;

/** group -> [totalWeight, {targetIndex: acceptedWeight}] */
type TargetGroups = Map<string, [number, Map<number, number>]>;

/** One target: which side it must land on, and which mod ids satisfy it. */
export type TargetSpec = { side: "prefix" | "suffix"; accepted: Set<string> };

/**
 * Splits one side's pool into groups relevant to `targetSpecs` vs
 * everything else ("junk"). `junkSumSq` is the sum of each junk group's
 * OWN weight squared -- used instead of a plain group count to shrink
 * the junk bucket by its correctly weighted per-draw expectation
 * (`sum(w^2)/sum(w)`, not `total/count`), which matters once fossils
 * create a skewed junk mix.
 */
export function buildSideGroups(
  pool: PoolEntry[],
  side: "prefix" | "suffix",
  targetSpecs: TargetSpec[],
): { targetGroups: TargetGroups; junkTotal: number; junkSumSq: number } {
  const groupWeight = new Map<string, number>();
  for (const e of pool) {
    for (const g of e.groups) {
      groupWeight.set(g, (groupWeight.get(g) ?? 0) + e.weight);
    }
  }

  const targetGroupAccs = new Map<string, Map<number, number>>();
  targetSpecs.forEach((spec, idx) => {
    if (spec.side !== side) return;
    for (const e of pool) {
      if (!spec.accepted.has(e.mod_id)) continue;
      for (const g of e.groups) {
        let accs = targetGroupAccs.get(g);
        if (accs === undefined) {
          accs = new Map<number, number>();
          targetGroupAccs.set(g, accs);
        }
        accs.set(idx, (accs.get(idx) ?? 0) + e.weight);
      }
    }
  });

  let junkTotal = 0;
  let junkSumSq = 0;
  for (const [g, w] of groupWeight) {
    if (targetGroupAccs.has(g)) continue;
    junkTotal += w;
    junkSumSq += w * w;
  }

  const targetGroups: TargetGroups = new Map();
  for (const [g, accs] of targetGroupAccs) {
    targetGroups.set(g, [groupWeight.get(g) as number, accs]);
  }
  return { targetGroups, junkTotal, junkSumSq };
}

/**
 * Exact recursive expectation over one full-item reroll's draw sequence,
 * GIVEN the total mod count. Branches over the handful of groups that
 * can satisfy a target (each splitting into "hit" vs "group used up,
 * wrong tier"); every other group is aggregated into one junk bucket per
 * side that shrinks per draw by `sum(w^2)/sum(w)`.
 *
 * The junk state is a pure function of how many junk draws have happened
 * on that side, so it's precomputed into a table indexed by draw count
 * rather than threaded through the recursion -- that's what makes the
 * memo key hashable (floats threaded through a recursion can't be
 * meaningfully memoized against, and originally weren't, which cost
 * ~2,600 redundant recursive calls per probability check).
 */
export function exactRollHitProbGivenTotal(
  remainingDraws: number,
  prefixCount: number,
  suffixCount: number,
  prefixTargetGroups: TargetGroups,
  suffixTargetGroups: TargetGroups,
  prefixJunkTotal: number,
  prefixJunkSq: number,
  suffixJunkTotal: number,
  suffixJunkSq: number,
  fullMask: number,
): number {
  // Fixed for this call; which groups are still in play is tracked by a
  // bitmask of removed indices rather than by copying the collection.
  const allGroups: Array<{ side: "prefix" | "suffix"; totalW: number; accs: Map<number, number>; bit: number }> = [];
  for (const [, v] of prefixTargetGroups) {
    allGroups.push({ side: "prefix", totalW: v[0], accs: v[1], bit: 1 << allGroups.length });
  }
  for (const [, v] of suffixTargetGroups) {
    allGroups.push({ side: "suffix", totalW: v[0], accs: v[1], bit: 1 << allGroups.length });
  }

  const junkTable = (total: number, sq: number): Array<[number, number]> => {
    const table: Array<[number, number]> = [[total, sq]];
    let r = total;
    let s = sq;
    for (let i = 0; i < remainingDraws; i++) {
      const q = r > 0 ? s / r : 0;
      r = Math.max(0, r - q);
      s = Math.max(0, s - q * q);
      table.push([r, s]);
    }
    return table;
  };
  const prefixJunkTable = junkTable(prefixJunkTotal, prefixJunkSq);
  const suffixJunkTable = junkTable(suffixJunkTotal, suffixJunkSq);

  const memo = new Map<string, number>();

  function recurse(
    pc: number,
    sc: number,
    draws: number,
    satisfiedMask: number,
    deadMask: number,
    removedMask: number,
    pJunkDraws: number,
    sJunkDraws: number,
  ): number {
    if (satisfiedMask === fullMask) return 1;
    if ((satisfiedMask | deadMask) === fullMask) return 0;
    if (draws <= 0) return 0;

    const prefixOpen = pc < MAX_PER_SIDE;
    const suffixOpen = sc < MAX_PER_SIDE;
    if (!prefixOpen && !suffixOpen) return 0;

    const memoKey = `${pc},${sc},${draws},${satisfiedMask},${deadMask},${removedMask},${pJunkDraws},${sJunkDraws}`;
    const cached = memo.get(memoKey);
    if (cached !== undefined) return cached;

    const prefixJunkRemaining = prefixJunkTable[pJunkDraws][0];
    const suffixJunkRemaining = suffixJunkTable[sJunkDraws][0];

    type Cand = { kind: "target" | "prefix_junk" | "suffix_junk"; w: number; g?: typeof allGroups[number] };
    const candidates: Cand[] = [];
    for (const g of allGroups) {
      if ((removedMask & g.bit) !== 0) continue;
      if ((g.side === "prefix" && prefixOpen) || (g.side === "suffix" && suffixOpen)) {
        candidates.push({ kind: "target", w: g.totalW, g });
      }
    }
    if (prefixOpen && prefixJunkRemaining > 0) candidates.push({ kind: "prefix_junk", w: prefixJunkRemaining });
    if (suffixOpen && suffixJunkRemaining > 0) candidates.push({ kind: "suffix_junk", w: suffixJunkRemaining });

    let totalWeight = 0;
    for (const c of candidates) totalWeight += c.w;
    if (totalWeight <= 0) {
      memo.set(memoKey, 0);
      return 0;
    }

    let result = 0;
    for (const c of candidates) {
      const p = c.w / totalWeight;
      if (c.kind === "target") {
        const g = c.g as typeof allGroups[number];
        const newRemoved = removedMask | g.bit;
        const npc = g.side === "prefix" ? pc + 1 : pc;
        const nsc = g.side === "suffix" ? sc + 1 : sc;
        let acceptedTotal = 0;
        for (const v of g.accs.values()) acceptedTotal += v;
        const pMiss = Math.max(0, 1 - acceptedTotal / c.w);
        for (const [idx, acceptedW] of g.accs) {
          result += p * (acceptedW / c.w) * recurse(
            npc, nsc, draws - 1, satisfiedMask | (1 << idx), deadMask, newRemoved, pJunkDraws, sJunkDraws);
        }
        if (pMiss > 0) {
          let newDead = deadMask;
          for (const idx of g.accs.keys()) newDead |= 1 << idx;
          result += p * pMiss * recurse(
            npc, nsc, draws - 1, satisfiedMask, newDead, newRemoved, pJunkDraws, sJunkDraws);
        }
      } else if (c.kind === "prefix_junk") {
        result += p * recurse(pc + 1, sc, draws - 1, satisfiedMask, deadMask, removedMask, pJunkDraws + 1, sJunkDraws);
      } else {
        result += p * recurse(pc, sc + 1, draws - 1, satisfiedMask, deadMask, removedMask, pJunkDraws, sJunkDraws + 1);
      }
    }
    memo.set(memoKey, result);
    return result;
  }

  return recurse(prefixCount, suffixCount, remainingDraws, 0, 0, 0, 0, 0);
}

/** Sums the exact per-total probability over the {4,5,6} affix-count
 *  distribution. `*Forced` are slots already reserved by something
 *  deterministic (an essence-forced mod, a fracture, a required
 *  bench-craft), which reduce the budget available for random draws. */
export function exactFullRollHitProb(
  prefixPool: PoolEntry[],
  suffixPool: PoolEntry[],
  targetSpecs: TargetSpec[],
  prefixForced = 0,
  suffixForced = 0,
): number {
  if (targetSpecs.length === 0) return 1;
  const fullMask = (1 << targetSpecs.length) - 1;

  const pre = buildSideGroups(prefixPool, "prefix", targetSpecs);
  const suf = buildSideGroups(suffixPool, "suffix", targetSpecs);

  let totalP = 0;
  for (const [total, pTotal] of AFFIX_COUNT_DISTRIBUTION) {
    const remainingDraws = Math.max(0, total - prefixForced - suffixForced);
    totalP += pTotal * exactRollHitProbGivenTotal(
      remainingDraws, prefixForced, suffixForced,
      pre.targetGroups, suf.targetGroups,
      pre.junkTotal, pre.junkSumSq, suf.junkTotal, suf.junkSumSq,
      fullMask,
    );
  }
  return totalP;
}

/** Every target on BOTH sides must land on the same single reroll. */
export function exactJointHitProb(
  prefixPool: PoolEntry[],
  suffixPool: PoolEntry[],
  prefixAccepted: Set<string>[],
  suffixAccepted: Set<string>[],
  prefixForced = 0,
  suffixForced = 0,
): number {
  const specs: TargetSpec[] = [
    ...prefixAccepted.map((accepted) => ({ side: "prefix" as const, accepted })),
    ...suffixAccepted.map((accepted) => ({ side: "suffix" as const, accepted })),
  ];
  return exactFullRollHitProb(prefixPool, suffixPool, specs, prefixForced, suffixForced);
}

/** Geometric-distribution expected tries to first success. */
export function expectedAttempts(p: number): number {
  if (p <= 0) return Infinity;
  return 1 / p;
}
