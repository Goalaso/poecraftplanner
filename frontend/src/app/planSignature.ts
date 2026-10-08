/** Turning a target selection into a stable identity for it.
 *
 *  Used to decide whether a button would send a request that has already
 *  been answered. The hard part is that two selections can be identical
 *  in meaning while differing byte-for-byte:
 *
 *  - Slot ids come from a monotonic counter, so removing a mod and
 *    re-adding the same one gives it a NEW id and appends it at the end
 *    of the list. Nothing about the request has really changed.
 *  - Mods can be listed in any order, and the alternatives inside one OR
 *    slot are a set, not a sequence.
 *
 *  Verified against the live planner: reordering slots, reordering
 *  alternatives within a slot, and renumbering slot ids all leave the
 *  pipelines and their costs bit-identical. The only observable
 *  difference is the order mods are listed inside one step's sentence.
 *
 *  So the canonical form discards the ids, keeping only the GROUPING they
 *  express, and sorts at both levels.
 */

/** The shape this module needs from a target. `TargetModInput` in
 *  PlannerView satisfies it structurally. */
export type TargetModLike = {
  text: string;
  minTier: string;
  include: boolean;
  benchCrafted: boolean;
  slot: number | null;
};

export type WireTargetMod = {
  text: string;
  min_tier: number | null;
  bench_crafted: boolean;
  slot: number | null;
};

/** The wire form of the selected targets: the one place a target becomes
 *  a request `target_mod`. Both the plan request and the parse recorder
 *  go through it, so the request and its signature cannot drift apart. */
export function toTargetMods(targetList: TargetModLike[]): WireTargetMod[] {
  return targetList
    .filter((t) => t.include && t.text.trim() !== "")
    .map((t) => ({
      text: t.text,
      min_tier: t.minTier.trim() === "" ? null : Number(t.minTier),
      bench_crafted: t.benchCrafted,
      // Sent verbatim, NOT re-derived server-side: the two-phase fossil
      // flow replays this body and must walk an identical job
      // enumeration, so the grouping has to be stable.
      slot: t.slot,
    }));
}

/** Order-insensitive form of the targets: one string per slot, each
 *  holding that slot's sorted alternatives, with the slots sorted too. */
export function canonicalTargets(targetMods: WireTargetMod[]): string[] {
  const bySlot = new Map<number | null, string[]>();
  for (const t of targetMods) {
    const entry = JSON.stringify([t.text, t.min_tier, t.bench_crafted]);
    const list = bySlot.get(t.slot);
    if (list) list.push(entry);
    else bySlot.set(t.slot, [entry]);
  }
  return [...bySlot.values()].map((alts) => JSON.stringify([...alts].sort())).sort();
}

/** Canonical signature of a whole plan request. Spreading the body means
 *  a field added to the request is covered automatically rather than
 *  being silently left out of the comparison. */
export function canonicalPlanSignature(body: { target_mods: WireTargetMod[] }): string {
  return JSON.stringify({ ...body, target_mods: canonicalTargets(body.target_mods) });
}

/** The ITEM as described: base, level and mods, but not league or the
 *  fossil toggle. Those change what a plan costs, not what the item is,
 *  so they have no bearing on whether re-parsing the pasted text would
 *  tell you anything new. */
export function canonicalItemSignature(
  baseItem: string,
  itemLevel: number,
  targetMods: WireTargetMod[],
): string {
  return JSON.stringify([baseItem, itemLevel, canonicalTargets(targetMods)]);
}
