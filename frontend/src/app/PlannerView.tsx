"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { ItemTooltip } from "./ItemTooltip";
import type { TooltipModLine } from "./ItemTooltip";
import { INFLUENCE_ORDER, decodeModPool, loadModPools } from "./modPools";
import { UnveilFootnote, VeiledGroupBlock, oneIn, pct, useUnveil } from "./UnveilPanel";
import type { Influence } from "./modPools";
import {
  canonicalItemSignature,
  canonicalPlanSignature,
  toTargetMods,
} from "./planSignature";
import type { ModPoolsPayload } from "./modPools";
import { runFossilJobs } from "./fossilSearch/runFossilSearch";
import type { FossilProgress } from "./fossilSearch/runFossilSearch";
import type {
  AvailableModFamily,
  AvailableModsResponse,
  BaseGroups,
  LeaguesResponse,
  ModResolution,
  ParseItemResponse,
  PlanResponse,
  PlannedMethod,
  PlanStep,
  SideTotals,
  UnveilResponse,
  UnveilSide,
} from "./types";

/** The target selection in a form where two selections that MEAN the same
 *  thing produce the same string.
 *
 *  Needed because neither the order of the mods nor the numeric slot ids
 *  carry meaning. Slot ids come from a monotonic counter, so removing a
 *  mod and re-adding it yields a different id and appends it at the end,
 *  producing a different request body for an identical request. Verified
 *  against the live planner: reordering slots, reordering alternatives
 *  within a slot, and renumbering slot ids all leave the pipelines and
 *  costs bit-identical (the only difference is the order mods are listed
 *  inside one step's sentence).
 *
 *  So: group by slot, sort the alternatives in each slot, then sort the
 *  slots. The ids themselves are discarded, only the grouping survives.
 */
/** Everything the picker needs to show veiled modifiers. Bundled into
 *  one prop rather than six, because they only ever travel together and
 *  ModPicker has no use for any of them on its own.
 *
 *  Veiled modifiers are NOT targets: the planner cannot cost them yet
 *  (see app/unveil.py), so selecting one here changes the odds readout
 *  and nothing else. Keeping them out of `targets` is what stops a
 *  veiled pick from silently producing a zero-pipeline plan. */
type VeiledPicker = {
  data: UnveilResponse | null;
  selected: Set<string>;
  /** Which side the current picks commit the item to. An item can hold
   *  exactly ONE veiled modifier, fractured included, so picking a
   *  prefix rules out every suffix and the reverse. Derived from the
   *  selection, never set on its own -- the same shape as
   *  `lockedInfluence`, for the same reason. */
  lockedSide: "prefix" | "suffix" | null;
  onToggle: (modId: string, side: "prefix" | "suffix") => void;
};

type TargetModInput = {
  text: string;
  minTier: string; // free text so the field can be empty; parsed to number|null on submit
  include: boolean;
  benchCrafted: boolean;
  /** This modifier is PHYSICALLY on the item right now (it came from a
   *  paste), as opposed to one you want it to end up with.
   *
   *  Nothing in the plan reads this yet -- the planner still treats every
   *  target as a wish. The unveil readout does: Jun never offers a
   *  modifier conflicting with one the item already has, and that
   *  exclusion is only correct for modifiers that are actually there. */
  present?: boolean;
  /** Set ONLY for a veiled modifier: the `unveiled`-domain mod id it
   *  came from.
   *
   *  Its presence is what marks the target as veiled, and the id is what
   *  the unveil endpoint keys on -- the planner works in mod text, the
   *  unveil odds work in mod ids, and carrying both here is what lets a
   *  veiled pick be an ordinary target without a lookup table. Several
   *  veiled targets share one `slot`, because they are ALTERNATIVES: one
   *  unveil, any of which you would accept. */
  veiledModId?: string;
  family: string; // "" when unknown (e.g. an unresolved parsed affix) -- see toggleTargetFromMod
  /** Which requirement ("slot") this mod belongs to. Mods sharing a slot
   *  are ALTERNATIVES -- any one of them satisfies that requirement, and
   *  the slot still takes just one of the item's 3-per-side mod slots.
   *  Ids come from a monotonic counter, never array position, because
   *  positions shift when an alternative is removed. */
  slot: number;
  /** Set ONLY for an influence-exclusive modifier: which influence it
   *  belongs to, internal name (`eyrie`, not "Redeemer").
   *
   *  This is what makes the item's influence a property of the SELECTION
   *  rather than a separate switch that can drift out of step with it.
   *  The lock is derived (`lockedInfluence`), so removing the modifier
   *  removes the influence with it, and no clearing logic can be
   *  forgotten. It also disambiguates the modifiers whose text is
   *  identical under two influences -- 123 of the 127 such pairs differ
   *  in weight or item level, so they are genuinely different rows and
   *  cannot be told apart by text alone. */
  influence?: Influence;
};

// A rare item has at most 3 prefixes + 3 suffixes -- more than 6 wanted
// SLOTS can never fit on one item regardless of which archetype crafts
// it, so it's disallowed outright rather than left to fail later. Counts
// slots, not mods: a slot listing four alternatives is still one thing
// the item has to carry, so counting mods would wrongly block a
// perfectly craftable item.
/** Stable empty sets: the query key is serialised, but a fresh Set on
 *  every render would still churn the hook's inputs. */
const NO_VEILED_IDS: Set<string> = new Set();
const MAX_TARGET_MODS = 6;

/** What an EMPTY item-level box means to everything downstream. No modifier
 *  requires above 100, so planning at 100 is exactly "nothing is ruled out
 *  by item level" -- which is what leaving the field blank is asking for.
 *  Kept as a named constant so the substitution is greppable: a plan built
 *  this way really does assume an ilvl-100 base, and the item preview shows
 *  100 rather than hiding it. */
const ANY_ITEM_LEVEL = 100;

export type Currency = "chaos" | "divine";

/** Counts for a breakdown line. Rounded UP to a whole unit above 1: you
 *  cannot buy 74.4 essences, and "75" is what you go shopping for.
 *  Fractions below 1 stay as they are, because "0.4 Orbs of Annulment"
 *  genuinely means "you will not usually need one". */
function formatCount(n: number): string {
  if (n >= 1) return String(Math.ceil(n));
  return n.toFixed(2);
}

/** Below this many divines, an individual PLAN STEP reads in chaos even
 *  in divine mode. A step is an instruction you act on at the vendor —
 *  "0.34 div" is a worse thing to hold in your head than "112c", and
 *  small step costs are the common case. Plan TOTALS keep the much lower
 *  default threshold instead: a total is what you compare between plans,
 *  so it should stay in the unit you asked for. */
const STEP_MIN_DIVINE = 0.5;

/** Every price in the UI goes through this, so one toggle switches the
 *  whole page. Costs are ALWAYS chaos on the wire (`total_cost_chaos`,
 *  `cost_chaos`) — divine is purely a display conversion using the
 *  league's own rate from the same response, never a second server value
 *  that could drift from it.
 *
 *  Divine shows 2 decimals rather than chaos's 2-at-any-size because a
 *  divine is worth a few hundred chaos: "0.03 div" and "0.00 div" are the
 *  difference between a trivial craft and a free one, so more precision
 *  is needed at the small end.
 *
 *  `minDivine` is where it gives up and shows chaos instead. The default
 *  only avoids printing "0.00 div", which would read as FREE; callers
 *  showing a single step pass a much higher bar (see STEP_MIN_DIVINE). */
function formatCost(
  chaos: number,
  currency: Currency,
  divineRate: number,
  minDivine = 0.01,
): string {
  if (currency === "chaos" || !divineRate) return `${chaos.toFixed(2)}c`;
  const div = chaos / divineRate;
  if (div < minDivine) return `${chaos.toFixed(2)}c`;
  return `${div.toFixed(2)} div`;
}

const EXAMPLE_ITEM = `Item Class: Boots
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
Eater of Worlds Item`;

function resolutionStatus(r: ModResolution): { color: string; text: string } {
  if (r.error) return { color: "#c0392b", text: r.error };
  if (r.resolved) {
    const tierLabel = r.resolved.tier != null ? `Tier ${r.resolved.tier}` : `${r.resolved.source} mod`;
    return {
      color: r.resolved.source === "reroll" ? "#2e7d32" : "#1565c0",
      text: `${tierLabel} "${r.resolved.name}" (${r.type_family})`,
    };
  }
  return { color: "#888", text: `family matched (${r.type_family}) — no specific entry pinned down` };
}

// The wizard's virtual step sequence for one method -- foundation's own
// steps, then finishing's (if any), then the trailing bench-craft-only
// steps, EXCEPT a fracture step is always hoisted to the very front
// (stable otherwise) -- the same fix already applied to the API's own
// flattened `steps` field (main.py's _pipeline_model: acquiring a base
// with a mod already fractured is a precondition on the item's STARTING
// state, not a step that happens partway through, so it can't be left
// wherever plain concatenation puts it -- found via a real report that
// it showed up as "step 5" when the FINISHING phase was the one that
// fractured). Re-done here rather than reused from that field because
// this wizard deliberately walks the three separate per-phase lists
// instead (see those fields' own docstrings for why).
function wizardSteps(method: PlannedMethod): PlanStep[] {
  const combined = [...method.foundation_steps, ...(method.finishing_steps ?? []), ...method.crafted_steps];
  // Acquiring the influence hoists for the same reason a fracture does:
  // it rides in crafted_steps but is the first thing you actually do,
  // and every roll afterwards comes out of the influenced pool. The two
  // never compete for the front -- an influenced item cannot be
  // fractured -- so one combined flag is enough.
  const first = (s: PlanStep) => s.is_fracture || s.is_influence_acquisition;
  return combined
    .map((s, i) => ({ s, i }))
    .sort((a, b) => (first(a.s) === first(b.s) ? a.i - b.i : first(a.s) ? -1 : 1))
    .map(({ s }) => s);
}

// A step's own description text already names exactly which mod(s) it
// produces -- e.g. essence_spam's step literally reads `guarantees 'X',
// repeat until 'Y' ALSO lands`, quoting both mods it's chasing verbatim
// -- so whether a mod is "on the item" at a given step is just: has any
// step UP TO AND INCLUDING this one mentioned its exact text? (confirmed
// with the user against a real worked example: by the annulment-cleanup
// step, both suffixes the essence step named are already expected to be
// there, well before that whole phase's own last step). This replaces
// an earlier, coarser "wait for the whole phase to finish" design.
const BENCH_LOCK_RE = /Bench-craft '(Prefixes|Suffixes) Cannot Be Changed'/;
// The harvest reforge that follows a bench-lock strips the lock again
// as part of rerolling the whole item -- see harvest.py's own docstring
// (it must be re-applied before EVERY attempt, including the final,
// successful one) -- so once a reforge step has been reached, the lock
// isn't on the item anymore; it did its one job (protecting the reforge
// that just happened) and is gone.
//
// ANY reforge strips it, not just one on the locked polarity. The
// polarity used to have to match, which held only because the original
// bench-lock technique locked the very side it was filling. The
// other-side-locked variant (harvest.run_finishing_other_locked: lock
// the finished suffixes, reforge the prefixes) breaks that assumption,
// and the lock was left sitting on the preview for every step after it.
const HARVEST_REFORGE_RE = /Harvest-reforge the (prefix|suffix)es/;
// eldritch_block_exalt's dominance step -- illustrated as an implicit
// once reached, since a real eldritch implicit (which Horror actually
// out-tiers the other) is exactly what "dominant" refers to. Persists
// once seen, same as everything else here -- dominance, once
// established, doesn't go away on a later step.
const DOMINANCE_RE = /needs (Searing Exarch|Eater of Worlds) to be your DOMINANT eldritch influence/;

function modsAtStep(
  method: PlannedMethod,
  resolvedMods: PlanResponse["resolved_mods"],
  stepIndex: number,
): { implicits: TooltipModLine[]; prefixes: TooltipModLine[]; suffixes: TooltipModLine[] } {
  const seenSoFar = wizardSteps(method).slice(0, stepIndex + 1);
  const seenText = seenSoFar.map((s) => s.description).join("\n");

  const implicits: TooltipModLine[] = [];
  const dominance = seenText.match(DOMINANCE_RE);
  if (dominance) {
    implicits.push({
      text: `${dominance[1]} dominant`,
      style: dominance[1] === "Searing Exarch" ? "searing_exarch" : "eater_of_worlds",
    });
  }

  const prefixes: TooltipModLine[] = [];
  const suffixes: TooltipModLine[] = [];
  for (const r of resolvedMods) {
    if (!r.resolved || !seenText.includes(r.resolved.text)) continue;
    const isFractured = seenSoFar.some((s) => s.is_fracture && s.fractured_mod_text === r.resolved!.text);
    const isCrafted = r.resolved.source === "crafted";
    const line: TooltipModLine = {
      text: r.resolved.text,
      style: isFractured ? "fractured" : isCrafted ? "crafted" : "normal",
    };
    (r.generation_type === "suffix" ? suffixes : prefixes).push(line);
  }

  // "Prefixes/Suffixes Cannot Be Changed" is a bench-craft meta-mod, not
  // a resolved target mod at all -- it can't be found via the scan
  // above, so synthesize a line for each one seen so far instead. It
  // cross-assigns to the OPPOSITE column in-game -- "Suffixes Cannot Be
  // Changed" displays as a prefix and vice versa (confirmed with the
  // user) -- so `m[1]` (which polarity it PROTECTS) inverts to pick
  // which group it's actually shown under.
  for (const [i, s] of seenSoFar.entries()) {
    const m = s.description.match(BENCH_LOCK_RE);
    if (!m) continue;
    // Only a reforge AFTER the lock was crafted can have stripped it.
    const consumed = seenSoFar.slice(i + 1).some((later) =>
      HARVEST_REFORGE_RE.test(later.description),
    );
    if (consumed) continue;
    const line: TooltipModLine = { text: `${m[1]} Cannot Be Changed`, style: "crafted" };
    (m[1] === "Suffixes" ? prefixes : suffixes).push(line);
  }

  return { implicits, prefixes, suffixes };
}

function MethodWizard({
  method,
  resolvedMods,
  baseItem,
  itemLevel,
  currency,
  divineRate,
  onBack,
}: {
  method: PlannedMethod;
  resolvedMods: PlanResponse["resolved_mods"];
  baseItem: string;
  itemLevel: number;
  currency: Currency;
  divineRate: number;
  onBack: () => void;
}) {
  const [stepIndex, setStepIndex] = useState(0);
  const steps = wizardSteps(method);
  const step = steps[stepIndex];
  const { implicits: implicitLines, prefixes: prefixLines, suffixes: suffixLines } = modsAtStep(
    method,
    resolvedMods,
    stepIndex,
  );

  return (
    <div style={{ border: "1px solid #333", borderRadius: 6, padding: "10px 14px", marginBottom: 10 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", flexWrap: "wrap", gap: 8 }}>
        <button onClick={onBack} style={{ fontSize: 12 }}>
          ← back to plans
        </button>
        <strong>{method.name}</strong>
        <span style={{ fontSize: 16 }}>
          {formatCost(method.total_cost_chaos, currency, divineRate)}
        </span>
      </div>

      <div style={{ display: "flex", gap: 16, marginTop: 12, alignItems: "flex-start" }}>
        <button
          onClick={() => setStepIndex((i) => Math.max(0, i - 1))}
          disabled={stepIndex === 0}
          style={{ fontSize: 20, padding: "8px 12px" }}
        >
          ←
        </button>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: 12, opacity: 0.6, marginBottom: 4 }}>
            Step {stepIndex + 1} of {steps.length}
          </div>
          <div style={{ fontSize: 14, marginBottom: 6 }}>{step?.description}</div>
          <div style={{ fontSize: 13, opacity: 0.8 }}>
            {step?.probability != null && <span>p={(step.probability * 100).toFixed(2)}% </span>}
            {/* A bench craft's own price list wins over the currency
                toggle: it's a fixed thing you hand the bench, not an
                amount of value, so converting it would turn something
                you can go and buy into a number that drifts with the
                market. */}
            {/* No cost shown when a step genuinely doesn't cost anything.
                It used to print "0.00c", which reads as a priced-at-zero
                claim rather than "this step is just an instruction" —
                and worse, several steps that DO consume currency showed
                0.00c because their archetype hung the whole simulated
                total on one final step (now re-attributed, see
                eldritch_block_exalt). */}
            {step?.cost_display ? (
              <span>{step.cost_display}</span>
            ) : (
              step?.cost_chaos != null &&
              step.cost_chaos > 0 && (
                <span>
                  {formatCost(step.cost_chaos, currency, divineRate, STEP_MIN_DIVINE)}
                </span>
              )
            )}
            {step && step.unpriced.length > 0 && (
              <span style={{ color: "#c0392b" }}> (unpriced: {step.unpriced.join(", ")})</span>
            )}
            {/* The arithmetic behind the figure above. Without it a step
                reading "~74.4 applications" and then "1.67 div" asks the
                reader to take the conversion on trust, which is exactly
                what made the totals hard to sanity-check. */}
            {step && step.cost_lines?.length > 0 && (
              <div style={{ fontSize: 11.5, opacity: 0.7, marginTop: 3, lineHeight: 1.5 }}>
                {step.cost_lines.map((line, i) => (
                  <div key={i}>
                    {formatCount(line.count)} &times; {line.label} @{" "}
                    {line.unit_chaos.toFixed(2)}c ={" "}
                    {formatCost(line.count * line.unit_chaos, currency, divineRate, STEP_MIN_DIVINE)}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
        <div>
          <ItemTooltip
            baseItemName={baseItem}
            itemLevel={itemLevel}
            implicits={implicitLines}
            // Only from the checkpoint where the influence was actually
            // acquired onwards -- on the orb route the item genuinely
            // isn't influenced before that step, and a preview claiming
            // otherwise would be showing an item you don't have yet. It
            // never disappears again: influence survives every later
            // modification, Scouring included.
            influences={
              method.influence &&
              steps.slice(0, stepIndex + 1).some((s) => s.is_influence_acquisition)
                ? [method.influence]
                : []
            }
            prefixes={prefixLines}
            suffixes={suffixLines}
          />
        </div>
        <button
          onClick={() => setStepIndex((i) => Math.min(steps.length - 1, i + 1))}
          disabled={stepIndex >= steps.length - 1}
          style={{ fontSize: 20, padding: "8px 12px" }}
        >
          →
        </button>
      </div>

      {method.notes.length > 0 && (
        <ul style={{ fontSize: 12, opacity: 0.7, marginTop: 10 }}>
          {method.notes.map((n, i) => (
            <li key={i}>{n}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

// One grid template shared by the column header, every family row and the
// totals row, so the numbers line up in real columns instead of trailing
// off each row as a run-on string. The numeric columns are FIXED widths,
// not fractions, precisely so they stay aligned when a long BASE text
// wraps onto a second line.
/** Internal influence names are what the data (and the payload's
 *  positional order) uses; these are what players call them. */
const INFLUENCE_LABEL: Record<Influence, string> = {
  shaper: "Shaper",
  elder: "Elder",
  crusader: "Crusader",
  eyrie: "Redeemer",
  basilisk: "Hunter",
  adjudicator: "Warlord",
};

const FAMILY_GRID = "1fr 46px 46px 62px 56px 56px 22px";

const NUM_CELL: CSSProperties = {
  fontSize: 11,
  opacity: 0.75,
  textAlign: "right",
  // Digits share a width, so figures in a column line up on their decimal
  // point instead of jittering row to row.
  fontVariantNumeric: "tabular-nums",
  whiteSpace: "nowrap",
};

/** A family's numbers restricted to what the item level can actually roll.
 *
 *  The mod pool is precomputed WITHOUT an item level -- that is what lets
 *  it be one cached payload instead of a request per click -- so every
 *  family arrives carrying its full tier list and its full summed weight.
 *  On an ilvl 83 base the T1 that needs ilvl 86 is still in there,
 *  inflating both the family's weight and every share derived from it.
 *
 *  So the rollable subset is derived here, and it is what the percentages
 *  are measured against: a share of a pool that includes mods which cannot
 *  drop is not the probability of anything. The unrestricted figures stay
 *  visible in parentheses, because "this family is worth more on a higher
 *  base" is exactly the thing you want to see when the two differ.
 */
type Rollable = {
  tierCount: number;
  /** Tiers plus essence / bench / delve entries the item level allows. */
  entryCount: number;
  weight: number;
  /** Highest item level among rollable tiers; 0 when none are. */
  maxIlvl: number;
};

function rollable(f: AvailableModFamily, influence: Influence | null = null): Rollable {
  let tierCount = 0;
  let weight = 0;
  let maxIlvl = 0;
  for (const t of f.tiers) {
    if (!t.reachable) continue;
    tierCount += 1;
    weight += t.weight;
    if (t.required_level > maxIlvl) maxIlvl = t.required_level;
  }
  // Influence tiers ROLL, so once the item carries that influence they are
  // part of the pool exactly like any other tier -- they add to the family
  // weight and to the side total, which is precisely why committing to an
  // influence makes every NORMAL modifier measurably rarer. Counting them
  // was missing here, so that dilution existed in the planner's math but
  // not in the numbers on screen.
  //
  // Only the influence the item actually carries counts: an item has at
  // most one, so summing all six would price a pool no item can have.
  if (influence !== null) {
    for (const it of f.influence_tiers) {
      if (!it.reachable || it.influence !== influence) continue;
      tierCount += 1;
      weight += it.weight;
      if (it.required_level > maxIlvl) maxIlvl = it.required_level;
    }
  }
  const others =
    f.essence_tiers.filter((e) => e.reachable).length +
    f.crafted_tiers.filter((c) => c.reachable).length +
    f.delve_tiers.filter((d) => d.reachable).length;
  return { tierCount, entryCount: tierCount + others, weight, maxIlvl };
}

/** A share, to THREE decimals rather than one.
 *
 *  A single tier is often worth around 1% of its side, so one decimal
 *  place prints half a family's tiers as the same number and you cannot
 *  tell which of two mods is the rarer roll -- which is the only question
 *  this column exists to answer. `null` leaves the cell empty, for rows
 *  that have no weight at all (essence, bench craft, delve).
 */
function PctCell({ share }: { share: number | null }) {
  if (share === null) return <div style={NUM_CELL} />;
  return (
    <div style={NUM_CELL}>
      {(share * 100).toFixed(3)}
      <span style={{ fontSize: 9, opacity: 0.6 }}> %</span>
    </div>
  );
}

/** A figure with its unrestricted counterpart behind it: "5000 (6000)"
 *  says the item level is holding 1000 weight of this family out of
 *  reach. The parenthetical appears ONLY when the two differ, so on a
 *  base that can roll everything the column stays a single clean number. */
function CappedCell({ value, full }: { value: number | string; full: number | string }) {
  return (
    <div style={NUM_CELL}>
      {value}
      {String(value) !== String(full) && (
        <span style={{ fontSize: 9, opacity: 0.5 }}> ({full})</span>
      )}
    </div>
  );
}

/** One modifier row inside an expanded family, on the SAME grid as the
 *  family header above it.
 *
 *  These used to be free text with "(ilvl 54, w=1000)" tacked onto the
 *  end, so the numbers landed wherever the mod text happened to stop and
 *  could not be scanned down the column their own header labels. Sharing
 *  FAMILY_GRID puts a tier's item level directly under the family's,
 *  which is what makes "this tier wants ilvl 84 and my base is 83"
 *  visible at a glance instead of something you have to read for.
 *
 *  A tier carries its OWN share of the side and of the whole item, not
 *  just the family's: the family header answers "how likely am I to roll
 *  movement speed at all", and only the per-tier figure answers "how
 *  likely am I to roll the 30% one", which is the number a craft is
 *  actually planned around.
 */
function ModTierRow({
  tier,
  prefix,
  text,
  suffixNote,
  ilvl,
  weight,
  sidePct,
  allPct,
  reachable,
  selected,
  covered,
  tone,
  title,
  onClick,
  onContext,
}: {
  /** Tier number, shown in the TIERS column. Absent for entries that have
   *  no tier of their own (essence, bench craft, delve). */
  tier?: number;
  /** Inline label naming the source, for those same tierless entries. */
  prefix?: string;
  text: string;
  /** Trailing detail, e.g. which essences force this tier. */
  suffixNote?: string;
  ilvl: number;
  /** Only random-rollable tiers have one; the rest leave the cell empty. */
  weight?: number;
  sidePct?: number | null;
  allPct?: number | null;
  reachable: boolean;
  selected: boolean;
  covered?: boolean;
  /** Colour when neither selected nor covered: the source's own colour. */
  tone?: string;
  title?: string;
  /** Omitted for a row that is informational only: it still shows what the
   *  mod is and where it comes from, but cannot become a target because no
   *  archetype can plan toward one yet. */
  onClick?: () => void;
  onContext?: (x: number, y: number) => void;
}) {
  const color = selected ? "#2e7d32" : covered ? "#6fae72" : tone;
  const why = reachable ? "" : `Needs item level ${ilvl}, above this base's.`;
  return (
    <div
      onClick={onClick}
      onContextMenu={
        onContext &&
        ((e) => {
          e.preventDefault();
          onContext(e.clientX, e.clientY);
        })
      }
      title={[title, why].filter(Boolean).join(" ") || undefined}
      style={{
        display: "grid",
        gridTemplateColumns: FAMILY_GRID,
        gap: 5,
        alignItems: "baseline",
        fontSize: 12,
        fontFamily: "monospace",
        cursor: onClick ? "pointer" : "default",
        padding: "2px 0",
        color,
        fontWeight: selected ? "bold" : "normal",
        // Out of reach at this item level gets the same treatment the tag
        // filter gives an excluded family: struck through and faded, still
        // there to compare weights against but unmistakably not a
        // candidate. The red ilvl cell below says which number is at fault.
        textDecoration: reachable ? undefined : "line-through",
        opacity: reachable ? undefined : 0.45,
      }}
    >
      <div style={{ minWidth: 0, paddingLeft: 10 }}>
        {(selected || covered) && "✓ "}
        {prefix ? `${prefix}: ` : ""}
        {text.split("\n").join(" / ")}
        {suffixNote && <span style={{ opacity: 0.75 }}> ({suffixNote})</span>}
      </div>
      <div style={NUM_CELL}>{tier ?? ""}</div>
      <div style={{ ...NUM_CELL, color: reachable ? undefined : "#e05c5c" }}>{ilvl}</div>
      <div style={NUM_CELL}>{weight ?? ""}</div>
      <PctCell share={sidePct ?? null} />
      <PctCell share={allPct ?? null} />
      <div style={NUM_CELL} />
    </div>
  );
}

/** Per-side numbers for the CURRENT tag selection.
 *
 *  Tag filtering re-bases the whole column rather than just hiding rows:
 *  pick "Fire" and the totals become "what can roll if I only count Fire
 *  mods", and every family's share is measured against THAT, not against
 *  the unfiltered pool. A family excluded by the tags still gets a share
 *  computed the same way, so a struck-out row shows what it WOULD have
 *  been worth — which is the comparison you actually want when weighing
 *  whether a tag filter is worth crafting around.
 */
type SideStats = {
  tierCount: number;
  weight: number;
  /** This side's share of both sides' filtered weight. */
  sharePct: number;
  /** Both sides' filtered weight: the denominator of the ALL column. */
  allWeight: number;
};

function sideStats(
  own: AvailableModFamily[],
  other: AvailableModFamily[],
  matchesTags: (f: AvailableModFamily) => boolean,
  influence: Influence | null = null,
): SideStats {
  // Rollable, not total: an ilvl 83 base's suffix pool genuinely IS
  // smaller than the family list suggests, and totalling the full weights
  // would make every share on the page a fraction of a pool that cannot
  // exist on this item.
  const sum = (list: AvailableModFamily[]) =>
    list.filter(matchesTags).reduce(
      (acc, f) => {
        const r = rollable(f, influence);
        acc.tierCount += r.tierCount;
        acc.weight += r.weight;
        return acc;
      },
      { tierCount: 0, weight: 0 },
    );
  const mine = sum(own);
  const theirs = sum(other);
  const all = mine.weight + theirs.weight;
  return { ...mine, sharePct: all > 0 ? mine.weight / all : 0, allWeight: all };
}

/** Matches a roll value in a mod's text: an optionally-parenthesised
 *  number or range, decimals included, so "(64.1-96)" and "35" both go. */
const ROLL_VALUE = /\(?\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?\)?/g;

/** A family's headline in generic form: "#% increased Movement Speed"
 *  rather than the T1 roll, "35% increased Movement Speed".
 *
 *  The collapsed row names the FAMILY, so a specific roll there is both
 *  misleading (it's only the top tier's range) and much longer, which is
 *  what pushed multi-stat mods onto four wrapped lines. Expanding a family
 *  still shows every tier's real numbers, and the target list and item
 *  preview always do, because there the number is the whole point.
 *
 *  Derived rather than read off a template: RePoE bakes the ranges into
 *  the text, so no placeholder form exists to use.
 */
function genericModText(text: string): string {
  return text.replace(ROLL_VALUE, "#");
}

function TagChip({ tag }: { tag: string }) {
  return (
    <span
      style={{
        fontSize: 9,
        border: "1px solid #3a3a3a",
        borderRadius: 3,
        padding: "0 4px",
        marginRight: 3,
        opacity: 0.7,
        whiteSpace: "nowrap",
      }}
    >
      {tag}
    </span>
  );
}

/** Column labels above one side's family list. */
function FamilyHeaderRow() {
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: FAMILY_GRID,
        gap: 5,
        alignItems: "end",
        padding: "0 8px 3px",
        fontSize: 9.5,
        textTransform: "uppercase",
        letterSpacing: 0.4,
        opacity: 0.45,
        borderBottom: "1px solid #2a2a2a",
        marginBottom: 4,
      }}
    >
      <div>Base</div>
      <div style={{ textAlign: "right" }}>Tiers</div>
      <div style={{ textAlign: "right" }}>iLvl</div>
      <div style={{ textAlign: "right" }}>Weight</div>
      <div style={{ textAlign: "right" }}>Side</div>
      <div style={{ textAlign: "right" }}>All</div>
      <div />
    </div>
  );
}

/** The "all modifiers on this side" summary, mirroring the row layout so
 *  its figures sit directly under the per-family ones. */
function FamilyTotalsRow({ label, stats }: { label: string; stats: SideStats }) {
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: FAMILY_GRID,
        gap: 5,
        alignItems: "center",
        padding: "5px 8px",
        marginBottom: 6,
        background: "#1b1b1b",
        border: "1px solid #2a2a2a",
        borderRadius: 4,
        fontSize: 12,
      }}
    >
      <div style={{ opacity: 0.8 }}>{label}</div>
      <div style={NUM_CELL}>{stats.tierCount}</div>
      <div style={NUM_CELL} />
      <div style={NUM_CELL}>{stats.weight}</div>
      <PctCell share={stats.weight > 0 ? 1 : null} />
      <PctCell share={stats.sharePct} />
      <div />
    </div>
  );
}

/** The chaos/divine switch. Every price it affects is inside the results
 *  popup, so that is where it lives -- it used to sit up in the toolbar,
 *  out of sight behind the overlay while you were reading the numbers it
 *  controls. */
function CurrencyToggle({
  currency,
  onChange,
}: {
  currency: Currency;
  onChange: (c: Currency) => void;
}) {
  return (
    <span style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
      <span style={{ opacity: 0.6, fontSize: 12 }}>Show prices in</span>
      {(["chaos", "divine"] as Currency[]).map((c) => (
        <button
          key={c}
          onClick={() => onChange(c)}
          style={{
            fontSize: 12,
            padding: "3px 10px",
            borderRadius: 4,
            cursor: "pointer",
            border: `1px solid ${currency === c ? "#af6025" : "#333"}`,
            background: currency === c ? "rgba(175,96,37,0.22)" : "transparent",
            color: currency === c ? "#e8d878" : "#888",
            fontWeight: currency === c ? 600 : 400,
          }}
        >
          {c === "chaos" ? "Chaos" : "Divine"}
        </button>
      ))}
    </span>
  );
}

const PILL_STYLE = (active: boolean): CSSProperties => ({
  fontSize: 12,
  padding: "3px 9px",
  borderRadius: 4,
  background: active ? "#444" : undefined,
  fontWeight: active ? "bold" : "normal",
});

// One PREFIXES or SUFFIXES column -- a top-level component (not defined
// inside ModPicker) so it isn't recreated every render, per
// react-hooks/static-components; everything it needs comes in as props
// instead of closures.
function familyHasSelection(
  f: AvailableModFamily,
  isSelected: (text: string, minTier: string) => boolean,
  // Influence rows are matched on (text, influence), never on text alone:
  // the same text exists under two influences in 127 places, and in 123 of
  // them the two differ in weight or required level, so they are different
  // rows. Keyed on text alone, picking the Shaper one would light up the
  // Warlord one as chosen.
  isInfluenceSelected: (text: string, influence: Influence) => boolean = () => false,
): boolean {
  return (
    f.tiers.some((t) => isSelected(t.text, String(t.tier))) ||
    f.essence_tiers.some((et) => isSelected(et.text, "")) ||
    f.crafted_tiers.some((ct) => isSelected(ct.text, "")) ||
    f.delve_tiers.some((dt) => isSelected(dt.text, "")) ||
    f.fossil_tiers.some((ft) => ft.plannable && isSelected(ft.text, "")) ||
    f.influence_tiers.some((it) => isInfluenceSelected(it.text, it.influence as Influence))
  );
}

// One family's row (collapsed header, optionally expanded to individual
// tiers/essence/crafted options) -- a plain function returning JSX
// elements (called via .map, never used as a `<FamilyRow/>` JSX tag),
// shared by FamilyColumn (natural families) and SpecialSection
// (essence-/craft-only families) so they render identically.
function familyRow({
  f,
  isSelected,
  isCovered,
  onToggleTarget,
  onContextTarget,
  expandOverride,
  onToggleExpand,
  dimmed = false,
  sideWeight,
  allWeight,
  poolInfluence = null,
  lockedInfluence = null,
  isInfluenceSelected = () => false,
  onToggleInfluenceTarget,
  onBlockedInfluence,
}: {
  f: AvailableModFamily;
  isSelected: (text: string, minTier: string) => boolean;
  isCovered: (family: string, tier: number) => boolean;
  onToggleTarget: (text: string, minTier: string, benchCrafted: boolean, family: string) => void;
  /** Right-click on a mod row: opens the "add to which requirement"
   *  menu at the cursor. Same first four args as onToggleTarget, plus
   *  viewport coords to position the menu. */
  onContextTarget: (
    text: string,
    minTier: string,
    benchCrafted: boolean,
    family: string,
    x: number,
    y: number,
  ) => void;
  expandOverride: Map<string, boolean>;
  onToggleExpand: (family: string, open: boolean) => void;
  /** Excluded by the active tag filter: shown struck through rather than
   *  removed, so its weight stays comparable against what does match. */
  dimmed?: boolean;
  /** Total weight of the tag-matching families on this side, so each row's
   *  share is measured against the CURRENT filter rather than the whole
   *  side. `undefined` falls back to the server's unfiltered percentages. */
  sideWeight?: number;
  /** The same for BOTH sides, backing the ALL column. */
  allWeight?: number;
  /** Which influence's pool these numbers are measured in. `null` is the
   *  plain pool. In the normal columns this is whatever the item is
   *  committed to; inside an influence group it is that group's own
   *  influence, so its rows read as "what this would be worth if you
   *  committed to it" rather than as a share of a pool it isn't in. */
  poolInfluence?: Influence | null;
  /** What the item is actually committed to, which is what decides
   *  whether a row is choosable. Separate from `poolInfluence` precisely
   *  so a blocked group can still show honest numbers. */
  lockedInfluence?: Influence | null;
  isInfluenceSelected?: (text: string, influence: Influence) => boolean;
  onToggleInfluenceTarget?: (text: string, influence: Influence, family: string) => void;
  /** A click on a row from an influence the item can't have. Surfaces the
   *  reason instead of the click doing nothing, which reads as a bug. */
  onBlockedInfluence?: (influence: Influence) => void;
}) {
  const totalEntries =
    f.tiers.length + f.essence_tiers.length + f.crafted_tiers.length + f.delve_tiers.length;
  const hasSelection = familyHasSelection(f, isSelected, isInfluenceSelected);
  // A family with only ONE option has nothing to collapse, so it renders
  // permanently open and its single entry is directly clickable. Making
  // it toggle would put a pointless open/close step in front of the only
  // thing in it (and, before the header stopped selecting, was why such
  // families were unselectable at all).
  const collapsible = totalEntries > 1;
  // Default: open when something inside is selected, so a chosen tier is
  // visible without hunting. An explicit click overrides that default and
  // KEEPS overriding it -- selecting a tier inside an open family must not
  // close the family you're working in.
  const isExpanded = !collapsible || (expandOverride.get(f.family) ?? hasSelection);
  const best = f.tiers[0];
  const headlineText =
    f.tiers[0]?.text ??
    f.essence_tiers[0]?.text ??
    f.crafted_tiers[0]?.text ??
    f.delve_tiers[0]?.text ??
    f.family;
  const naturalRoll = f.tiers.length > 0;
  // Against the CURRENT filter, not the whole side. With no tags active
  // this reproduces the server's own side_pct; with tags it answers the
  // question the filter actually asked.
  // Both denominators and the numerator come from the ROLLABLE subset, so
  // a family whose T1 is out of reach reports what it is worth on THIS
  // base rather than on an ideal one. The server's own side_pct/weight_pct
  // remain the fallback for when no side total was passed down.
  const roll = rollable(f, poolInfluence);
  const sidePct =
    sideWeight !== undefined && sideWeight > 0 ? roll.weight / sideWeight : f.side_pct;
  const allPct =
    allWeight !== undefined && allWeight > 0 ? roll.weight / allWeight : f.weight_pct;
  const tierSideShare = (w: number) =>
    sideWeight !== undefined && sideWeight > 0 ? w / sideWeight : null;
  const tierAllShare = (w: number) =>
    allWeight !== undefined && allWeight > 0 ? w / allWeight : null;
  return (
    <div
      key={f.family}
      style={{
        border: hasSelection ? "1px solid #2e7d32" : "1px solid #333",
        background: hasSelection ? "rgba(46, 125, 50, 0.12)" : undefined,
        borderRadius: 4,
        marginBottom: 4,
        padding: "4px 8px",
        // Struck through AND faded, not hidden: the row is still there to
        // compare weights against, but can't be mistaken for a candidate.
        textDecoration: dimmed ? "line-through" : undefined,
        opacity: dimmed ? 0.4 : undefined,
      }}
    >
      {/* The whole header row is the expand/collapse control. Clicking a
          group never SELECTS anything any more: picking a mod means
          picking a tier, which only exists inside the expanded list. The
          old behaviour quietly selected the family's T1 on a click meant
          to open it, which is a destructive surprise (it replaces any
          other tier of that family already chosen).

          This is why a single-option family must still expand rather than
          being treated as "nothing to open" -- its one option is the only
          place its click target lives. */}
      <div
        onClick={collapsible ? () => onToggleExpand(f.family, !isExpanded) : undefined}
        title={collapsible ? (isExpanded ? "Collapse" : "Show every tier") : undefined}
        style={{
          display: "grid",
          gridTemplateColumns: FAMILY_GRID,
          gap: 5,
          alignItems: "center",
          cursor: collapsible ? "pointer" : "default",
        }}
      >
        <div
          style={{
            fontSize: 12.5,
            lineHeight: 1.3,
            color: hasSelection ? "#2e7d32" : undefined,
            fontWeight: hasSelection ? "bold" : "normal",
            minWidth: 0,
          }}
        >
          {hasSelection && <span style={{ marginRight: 4 }}>&#10003;</span>}
          {genericModText(headlineText).replace("\n", " / ")}
          {/* Tags as chips on their own line rather than a trailing
              comma-list. You scan for a tag, and a run-on
              "resource, unveiled_mod, life, defences" reads as part of
              the mod's own name. */}
          {f.tags.length > 0 && (
            <div style={{ marginTop: 2 }}>
              {f.tags.map((t) => (
                <TagChip key={t} tag={t} />
              ))}
            </div>
          )}
        </div>
        <CappedCell value={roll.entryCount} full={totalEntries} />
        <CappedCell
          value={naturalRoll ? roll.maxIlvl || "-" : ""}
          full={naturalRoll && best ? best.required_level : ""}
        />
        <CappedCell value={naturalRoll ? roll.weight : ""} full={naturalRoll ? f.weight : ""} />
        <PctCell share={naturalRoll ? sidePct : null} />
        <PctCell share={naturalRoll ? allPct : null} />
        {/* Indicator, not a button: the row itself is the control, and a
            nested button would just be a second hit target doing the
            same thing. */}
        <div style={{ fontSize: 10, opacity: 0.5, textAlign: "center" }}>
          {collapsible ? (isExpanded ? "▾" : "▸") : ""}
        </div>
      </div>
      {isExpanded && (
        // The nesting indent lives on each row's TEXT cell, not here as
        // padding: padding on this wrapper would shift the whole grid
        // left of the header's, and having the numeric columns line up
        // with the header is the point of sharing FAMILY_GRID.
        <div style={{ marginTop: 4, borderLeft: "2px solid #333" }}>
          {f.tiers.map((t) => {
            // Only ONE tier per family can be the real selection at a
            // time (clicking any tier replaces it -- see
            // toggleTargetFromMod), and `sel` is that literal selection.
            // Selecting a tier means "this tier or better", so every
            // BETTER (lower-numbered) tier shows as implicitly covered
            // too, purely for display; it is still only the actual
            // selected (worst-acceptable) tier that is sent to the plan.
            const sel = isSelected(t.text, String(t.tier));
            const covered = !sel && isCovered(f.family, t.tier);
            return (
              <ModTierRow
                key={t.tier}
                tier={t.tier}
                text={t.text}
                ilvl={t.required_level}
                weight={t.weight}
                sidePct={tierSideShare(t.weight)}
                allPct={tierAllShare(t.weight)}
                reachable={t.reachable}
                selected={sel}
                covered={covered}
                onClick={() => onToggleTarget(t.text, String(t.tier), false, f.family)}
                onContext={(x, y) =>
                  onContextTarget(t.text, String(t.tier), false, f.family, x, y)
                }
                title={
                  covered
                    ? "Included by your selection below (click to select this tier instead)"
                    : undefined
                }
              />
            );
          })}
          {f.essence_tiers.map((et, i) => (
            <ModTierRow
              key={`essence-${i}`}
              prefix="essence"
              text={et.text}
              suffixNote={et.essence_names.join(", ")}
              ilvl={et.required_level}
              reachable={et.reachable}
              selected={isSelected(et.text, "")}
              tone="#1565c0"
              onClick={() => onToggleTarget(et.text, "", false, f.family)}
              onContext={(x, y) => onContextTarget(et.text, "", false, f.family, x, y)}
            />
          ))}
          {f.crafted_tiers.map((ct, i) => (
            <ModTierRow
              key={`crafted-${i}`}
              prefix="bench craft"
              text={ct.text}
              ilvl={ct.required_level}
              reachable={ct.reachable}
              selected={isSelected(ct.text, "")}
              tone="#e67e22"
              onClick={() => onToggleTarget(ct.text, "", true, f.family)}
              onContext={(x, y) => onContextTarget(ct.text, "", true, f.family, x, y)}
            />
          ))}
          {/* Selectable, but a PRECONDITION rather than a craft: planning
              one assumes you buy an item that already carries it and
              fracture the modifier, which is how the planner prices it
              (see planner._delve_steps). One per item, enforced in
              slot_validation_errors. */}
          {f.delve_tiers.map((dt, i) => (
            <ModTierRow
              key={`delve-${i}`}
              prefix="delve"
              text={dt.text}
              ilvl={dt.required_level}
              reachable={dt.reachable}
              selected={isSelected(dt.text, "")}
              tone="#7fa6c9"
              title="Delve drop-only: found on items in the Azurite Mine, never crafted on. Planning one assumes you buy such an item and fracture the modifier. One per item."
              onClick={() => onToggleTarget(dt.text, "", false, f.family)}
              onContext={(x, y) => onContextTarget(dt.text, "", false, f.family, x, y)}
            />
          ))}
          {/* Influence modifiers ROLL, unlike the essence/delve/fossil rows
              above -- so they carry a real weight and a real share of the
              side, and they are ordinary selectable targets. Picking one
              is what tells the planner the item must carry that influence,
              which then drops every fracture and eldritch option, because
              neither works on an influenced item. */}
          {f.influence_tiers.map((it, i) => {
            const own = it.influence as Influence;
            // An item carries at most ONE influence, so once something is
            // committed every other influence's rows are unchoosable. They
            // stay visible (and keep their real numbers) rather than being
            // hidden: seeing what you gave up is the point of showing all
            // six at once.
            const blocked = lockedInfluence !== null && lockedInfluence !== own;
            return (
              <ModTierRow
                key={`influence-${i}`}
                prefix={INFLUENCE_LABEL[own] ?? it.influence}
                text={it.text}
                ilvl={it.required_level}
                weight={it.weight}
                sidePct={tierSideShare(it.weight)}
                allPct={tierAllShare(it.weight)}
                // Shown struck through when another influence owns the
                // item, using the same treatment an out-of-reach tier
                // gets -- both mean "not available on this item".
                reachable={it.reachable && !blocked}
                selected={isInfluenceSelected(it.text, own)}
                tone="#b07fd0"
                title={
                  blocked
                    ? `Needs ${INFLUENCE_LABEL[own]} influence, but this item is already `
                      + `committed to ${INFLUENCE_LABEL[lockedInfluence]}. An item can only `
                      + "carry one influence."
                    : `Only rollable while the item carries ${INFLUENCE_LABEL[own]} influence. `
                      + "Selecting it commits the craft to that influence, which rules out "
                      + "fracturing and all eldritch currency."
                }
                onClick={() =>
                  blocked
                    ? onBlockedInfluence?.(own)
                    : onToggleInfluenceTarget?.(it.text, own, f.family)
                }
                onContext={(x, y) =>
                  blocked ? onBlockedInfluence?.(own) : onContextTarget(it.text, "", false, f.family, x, y)
                }
              />
            );
          })}
          {/* Selectable only when the fossil search can actually aim at
              it. Hollow Fossil FORCES its Abyssal Socket rather than
              adding it to the roll pool, so it sits outside the weight
              model the search uses -- a clickable row there could only
              ever produce "no pipelines". Picking a plannable one locks
              the fossil checkbox on, since no other technique can roll
              a mod that is absent from the ordinary pool. */}
          {f.fossil_tiers.map((ft, i) => (
            <ModTierRow
              key={`fossil-${i}`}
              prefix="fossil"
              text={ft.text}
              suffixNote={ft.fossil_names.join(", ")}
              ilvl={ft.required_level}
              reachable={ft.reachable}
              selected={ft.plannable && isSelected(ft.text, "")}
              tone="#c9a227"
              title={
                ft.plannable
                  ? `Only obtainable with ${ft.fossil_names.join(" or ")}. Selecting it forces the plan to use fossils.`
                  : `Only obtainable with ${ft.fossil_names.join(" or ")}, which forces the modifier rather than adding it to the roll pool. That is outside the fossil search's model, so it can't be planned toward yet.`
              }
              onClick={
                ft.plannable ? () => onToggleTarget(ft.text, "", false, f.family) : undefined
              }
              onContext={
                ft.plannable
                  ? (x, y) => onContextTarget(ft.text, "", false, f.family, x, y)
                  : undefined
              }
            />
          ))}
        </div>
      )}
    </div>
  );
}

function FamilyColumn({
  title,
  color,
  families,
  stats,
  poolInfluence,
  isInfluenceSelected,
  matchesTags,
  expandOverride,
  onToggleExpand,
  isSelected,
  isCovered,
  onToggleTarget,
  onContextTarget,
}: {
  title: string;
  color: string;
  families: AvailableModFamily[];
  /** Totals for the CURRENT tag selection, not the whole side. */
  stats: SideStats;
  /** False for a family the active tags exclude: it still renders, struck
   *  through, so its weight can be compared against what does match. */
  matchesTags: (f: AvailableModFamily) => boolean;
  expandOverride: Map<string, boolean>;
  onToggleExpand: (family: string, open: boolean) => void;
  isSelected: (text: string, minTier: string) => boolean;
  isCovered: (family: string, tier: number) => boolean;
  onToggleTarget: (text: string, minTier: string, benchCrafted: boolean, family: string) => void;
  /** Right-click on a mod row: opens the "add to which requirement"
   *  menu at the cursor. Same first four args as onToggleTarget, plus
   *  viewport coords to position the menu. */
  onContextTarget: (
    text: string,
    minTier: string,
    benchCrafted: boolean,
    family: string,
    x: number,
    y: number,
  ) => void;
  /** What the item is committed to. These are the ordinary families, so
   *  the influence never adds ROWS here -- but it does add weight to any
   *  family it extends, and to the side totals every share divides by. */
  poolInfluence: Influence | null;
  isInfluenceSelected: (text: string, influence: Influence) => boolean;
}) {
  return (
    <div style={{ flex: 1, minWidth: 460 }}>
      <h4 style={{ color, marginBottom: 6 }}>{title}</h4>
      <FamilyHeaderRow />
      <FamilyTotalsRow label="All modifiers" stats={stats} />
      {families
        .filter((f) => f.tiers.length > 0)
        .map((f) =>
          familyRow({
            f,
            isSelected,
            isCovered,
            onToggleTarget,
            onContextTarget,
            expandOverride,
            onToggleExpand,
            dimmed: !matchesTags(f),
            sideWeight: stats.weight,
            allWeight: stats.allWeight,
            poolInfluence,
            lockedInfluence: poolInfluence,
            isInfluenceSelected,
          }),
        )}
    </div>
  );
}

// The "not obtainable by random roll" families, pulled OUT of
// FamilyColumn and rendered in their own row below both columns (rather
// than appended inside each column) so the two sections line up with
// each other regardless of how many natural families each side has —
// the whole reason this is a separate component.
function SpecialSection({
  families,
  expandOverride,
  onToggleExpand,
  isSelected,
  isCovered,
  onToggleTarget,
  onContextTarget,
  matchesTags,
  influenceFamilies,
  influenceStats,
  lockedInfluence,
  isInfluenceSelected,
  onToggleInfluenceTarget,
  onBlockedInfluence,
}: {
  families: AvailableModFamily[];
  matchesTags: (f: AvailableModFamily) => boolean;
  /** This side's influence-exclusive families, per influence, decoded
   *  from that influence's own pool. Kept OUT of `families` on purpose:
   *  the influences are genuinely six different pools -- the same
   *  modifier text usually carries a different weight and a different
   *  item level under each (123 of the 127 shared texts differ), so
   *  merging them into one list would have to invent a number. */
  influenceFamilies: Map<Influence, AvailableModFamily[]>;
  /** This side's totals under each influence, so a group's percentages
   *  divide by the pool they would actually be rolled in. */
  influenceStats: Map<Influence, SideStats>;
  lockedInfluence: Influence | null;
  isInfluenceSelected: (text: string, influence: Influence) => boolean;
  onToggleInfluenceTarget: (text: string, influence: Influence, family: string) => void;
  onBlockedInfluence: (influence: Influence) => void;
  expandOverride: Map<string, boolean>;
  onToggleExpand: (family: string, open: boolean) => void;
  isSelected: (text: string, minTier: string) => boolean;
  isCovered: (family: string, tier: number) => boolean;
  onToggleTarget: (text: string, minTier: string, benchCrafted: boolean, family: string) => void;
  /** Right-click on a mod row: opens the "add to which requirement"
   *  menu at the cursor. Same first four args as onToggleTarget, plus
   *  viewport coords to position the menu. */
  onContextTarget: (
    text: string,
    minTier: string,
    benchCrafted: boolean,
    family: string,
    x: number,
    y: number,
  ) => void;
}) {
  // Split by WHERE the mod comes from rather than lumping everything a
  // random roll can't produce into one list: essence, bench craft and
  // delve are different acquisition routes with different costs, and
  // which one a mod needs is the first thing you want to know about it.
  // A family with two routes appears under both, deliberately -- that IS
  // the useful information, not a duplication to hide.
  const specialFamilies = families.filter((f) => f.tiers.length === 0);
  // One group per influence, in INFLUENCE_ORDER, so the list doesn't
  // reshuffle as you click between bases.
  const influenceGroups = INFLUENCE_ORDER.map((i) => ({
    influence: i,
    families: influenceFamilies.get(i) ?? [],
    stats: influenceStats.get(i),
  })).filter((g) => g.families.length > 0);
  if (specialFamilies.length === 0 && influenceGroups.length === 0) {
    return <div style={{ flex: 1, minWidth: 460 }} />;
  }

  const sources: { label: string; of: AvailableModFamily[] }[] = [
    {
      label: "Essence only",
      of: specialFamilies.filter((f) => f.essence_tiers.length > 0),
    },
    {
      label: "Bench craft only",
      of: specialFamilies.filter((f) => f.crafted_tiers.length > 0),
    },
    {
      // NOT "fossil crafting in the mine": these are the drop-only
      // mods, which no fossil can put on an item. The delve mods you
      // CAN craft carry ordinary spawn weights and so appear in the
      // rollable columns like any other mod.
      label: "Delve drop-only (found in the mine, never crafted)",
      of: specialFamilies.filter((f) => f.delve_tiers.length > 0),
    },
    {
      // The other half of "delve", and the distinction that matters when
      // you are deciding what to do: these DO get crafted on, by one
      // specific fossil, where the group above can only ever be bought
      // on an item that already has it.
      label: "Fossil only (Faceted / Hollow)",
      of: specialFamilies.filter((f) => f.fossil_tiers.length > 0),
    },
  ].filter((s) => s.of.length > 0);

  return (
    <div style={{ flex: 1, minWidth: 460, display: "flex", flexDirection: "column", gap: 6 }}>
      {sources.map(({ label, of }) => (
        <SpecialSourceGroup
          key={label}
          label={label}
          families={of}
          matchesTags={matchesTags}
          expandOverride={expandOverride}
          onToggleExpand={onToggleExpand}
          isSelected={isSelected}
          isCovered={isCovered}
          onToggleTarget={onToggleTarget}
          onContextTarget={onContextTarget}
        />
      ))}
      {influenceGroups.map(({ influence, families: fams, stats }) => (
        <SpecialSourceGroup
          key={`influence-${influence}`}
          label={`${INFLUENCE_LABEL[influence]} influence`}
          families={fams}
          matchesTags={matchesTags}
          expandOverride={expandOverride}
          onToggleExpand={onToggleExpand}
          isSelected={isSelected}
          isCovered={isCovered}
          onToggleTarget={onToggleTarget}
          onContextTarget={onContextTarget}
          poolInfluence={influence}
          lockedInfluence={lockedInfluence}
          isInfluenceSelected={isInfluenceSelected}
          onToggleInfluenceTarget={onToggleInfluenceTarget}
          onBlockedInfluence={onBlockedInfluence}
          sideWeight={stats?.weight}
          allWeight={stats?.allWeight}
          tone="#b07fd0"
          note={
            lockedInfluence !== null && lockedInfluence !== influence
              ? `unavailable: the item is already ${INFLUENCE_LABEL[lockedInfluence]}`
              : "shares assume the item carries this influence"
          }
        />
      ))}
    </div>
  );
}

/** The unveil answer, shown above the item preview so it stays visible
 *  while the picker sections themselves stay collapsed. Lists what you
 *  accepted, because with several picks the single percentage does not
 *  say WHICH modifiers earned it, and the per-modifier odds are the
 *  thing that shows widening inside one group is free. */
function VeiledSummary({
  data,
  lockedSide,
  selected,
  onRemove,
}: {
  data: UnveilResponse | null;
  lockedSide: "prefix" | "suffix" | null;
  selected: Set<string>;
  onRemove: (modId: string) => void;
}) {
  if (!data || data.item_has_veiled_mod || !lockedSide) return null;
  const side = lockedSide === "prefix" ? data.prefix : data.suffix;
  if (side.selected_count === 0) return null;
  const accepted = side.groups.flatMap((g) =>
    g.mods.filter((m) => selected.has(m.mod_id)),
  );

  return (
    <div
      style={{
        marginBottom: 10,
        fontSize: 11.5,
        padding: "8px 10px",
        borderRadius: 4,
        border: "1px solid #5aa0c8",
        background: "rgba(90,160,200,0.10)",
        color: "#bfe0f2",
      }}
    >
      <div style={{ fontSize: 20, fontWeight: 600, lineHeight: 1.1 }}>
        {pct(side.p_any_selected)}
      </div>
      <div style={{ opacity: 0.8, marginTop: 2 }}>
        to unveil one of these, if the veiled affix lands as a {lockedSide}
        {oneIn(side.p_any_selected) ? ` (${oneIn(side.p_any_selected)})` : ""}
      </div>
      <ul style={{ margin: "6px 0 0", paddingLeft: 16, lineHeight: 1.35 }}>
        {accepted.map((m) => (
          <li key={m.mod_id} style={{ marginBottom: 5 }}>
            {/* Flex, not a float: the modifier text renders as block
                spans, and a floated button placed before them gets
                painted UNDER those blocks and stops receiving clicks. */}
            <div style={{ display: "flex", alignItems: "flex-start", gap: 6 }}>
              <div style={{ flex: 1, minWidth: 0 }}>
                {m.text.split(String.fromCharCode(10)).map((line, i) => (
                  <span key={i} style={{ display: "block", opacity: i === 0 ? 0.95 : 0.7 }}>
                    {line}
                  </span>
                ))}
              </div>
              <button
                onClick={() => onRemove(m.mod_id)}
                title="Stop accepting this modifier"
                style={{
                  flexShrink: 0,
                  background: "transparent",
                  border: "1px solid #3c6b85",
                  color: "#8fc4dd",
                  borderRadius: 3,
                  fontSize: 10,
                  lineHeight: 1.4,
                  padding: "0 5px",
                  cursor: "pointer",
                }}
              >
                &times;
              </button>
            </div>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** One side's veiled modifiers, as a collapsible source group matching
 *  the essence / delve / influence ones. Collapsed by default so it
 *  costs no page height, but the header carries the live number so the
 *  answer is visible without opening it. */
function VeiledSourceGroup({
  side,
  label,
  sideKey,
  veiled,
}: {
  side: UnveilSide;
  label: string;
  sideKey: "prefix" | "suffix";
  veiled: VeiledPicker;
}) {
  const [openOverride, setOpenOverride] = useState<boolean | null>(null);
  const hasSelection = side.selected_count > 0;
  const isOpen = openOverride ?? hasSelection;
  const blocked =
    veiled.data?.item_has_veiled_mod
      ? "unavailable: your item already has a veiled modifier, and an item can only ever have one"
      : veiled.lockedSide && veiled.lockedSide !== sideKey
        ? `unavailable: you have picked a veiled ${veiled.lockedSide}, and an item can only ever have one veiled modifier`
        : null;

  if (side.groups.length === 0) return null;

  return (
    <div
      style={{
        border: hasSelection ? "1px solid #2e7d32" : "1px solid #444",
        borderRadius: 4,
        opacity: blocked ? 0.55 : 1,
      }}
    >
      <div
        onClick={() => setOpenOverride(!isOpen)}
        style={{
          cursor: "pointer",
          padding: "4px 8px",
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          fontSize: 12,
          color: "#5aa0c8",
          background: hasSelection ? "rgba(46, 125, 50, 0.12)" : undefined,
        }}
      >
        <span>
          {hasSelection && <span style={{ marginRight: 4, color: "#2e7d32" }}>&#10003;</span>}
          {label} ({side.pool_size})
          <span style={{ opacity: 0.55, marginLeft: 6 }}>
            &mdash;{" "}
            {blocked ??
              `unveil only, ${side.group_count} groups, ${side.offers} offered`}
          </span>
        </span>
        <span style={{ display: "flex", gap: 10, alignItems: "center" }}>
          {hasSelection && !blocked && (
            <strong style={{ color: "#5aa0c8" }}>{pct(side.p_any_selected)}</strong>
          )}
          <span>{isOpen ? "−" : "+"}</span>
        </span>
      </div>
      {isOpen && (
        <div style={{ padding: "4px 8px 6px" }}>
          {side.groups.map((g) => (
            <VeiledGroupBlock
              key={g.key}
              group={g}
              selected={veiled.selected}
              blocked={!!blocked}
              onToggle={(id) => veiled.onToggle(id, sideKey)}
            />
          ))}
        </div>
      )}
    </div>
  );
}

/** One collapsible "not obtainable by random roll" source group. Each
 *  keeps its own open/closed state so opening the essences doesn't drag
 *  the delve list open with it. */
function SpecialSourceGroup({
  label,
  families,
  expandOverride,
  onToggleExpand,
  isSelected,
  isCovered,
  onToggleTarget,
  onContextTarget,
  matchesTags,
  poolInfluence = null,
  lockedInfluence = null,
  isInfluenceSelected,
  onToggleInfluenceTarget,
  onBlockedInfluence,
  sideWeight,
  allWeight,
  tone = "#e67e22",
  note,
}: {
  label: string;
  families: AvailableModFamily[];
  matchesTags: (f: AvailableModFamily) => boolean;
  /** Set for an influence group: which pool its numbers are measured in,
   *  and what the item is committed to (which decides whether its rows
   *  can be picked at all). See familyRow's props of the same names. */
  poolInfluence?: Influence | null;
  lockedInfluence?: Influence | null;
  isInfluenceSelected?: (text: string, influence: Influence) => boolean;
  onToggleInfluenceTarget?: (text: string, influence: Influence, family: string) => void;
  onBlockedInfluence?: (influence: Influence) => void;
  sideWeight?: number;
  allWeight?: number;
  /** Header colour, so an influence group reads as influence at a glance
   *  (the same lavender its rows and the item preview use). */
  tone?: string;
  /** One short line after the header saying what the group's numbers mean,
   *  or why it can't be used right now. */
  note?: string;
  expandOverride: Map<string, boolean>;
  onToggleExpand: (family: string, open: boolean) => void;
  isSelected: (text: string, minTier: string) => boolean;
  isCovered: (family: string, tier: number) => boolean;
  onToggleTarget: (text: string, minTier: string, benchCrafted: boolean, family: string) => void;
  onContextTarget: (
    text: string,
    minTier: string,
    benchCrafted: boolean,
    family: string,
    x: number,
    y: number,
  ) => void;
}) {
  // null = no explicit choice yet, follow the default. NOT a plain
  // boolean XOR'd against `hasSelection`: that collapsed the section the
  // moment you selected something inside it, which is exactly when you
  // least want it to close.
  const [openOverride, setOpenOverride] = useState<boolean | null>(null);
  const hasSelection = families.some((f) =>
    familyHasSelection(f, isSelected, isInfluenceSelected),
  );
  const isOpen = openOverride ?? hasSelection;

  return (
    <div style={{ border: hasSelection ? "1px solid #2e7d32" : "1px solid #444", borderRadius: 4 }}>
      <div
        onClick={() => setOpenOverride(!isOpen)}
        style={{
          cursor: "pointer",
          padding: "4px 8px",
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          fontSize: 12,
          color: tone,
          background: hasSelection ? "rgba(46, 125, 50, 0.12)" : undefined,
        }}
      >
        <span>
          {hasSelection && <span style={{ marginRight: 4, color: "#2e7d32" }}>&#10003;</span>}
          {label} ({families.length})
          {note && <span style={{ opacity: 0.55, marginLeft: 6 }}>&mdash; {note}</span>}
        </span>
        <span>{isOpen ? "−" : "+"}</span>
      </div>
      {isOpen && (
        <div style={{ padding: "4px 8px" }}>
          {families.map((f) =>
            familyRow({
              f,
              isSelected,
              isCovered,
              onToggleTarget,
              onContextTarget,
              expandOverride,
              onToggleExpand,
              dimmed: !matchesTags(f),
              poolInfluence,
              lockedInfluence,
              isInfluenceSelected,
              onToggleInfluenceTarget,
              onBlockedInfluence,
              sideWeight,
              allWeight,
            }),
          )}
        </div>
      )}
    </div>
  );
}

// Craft-of-Exile-style base+modifier picker: group -> archetype -> base
// (see app/base_catalog.py), then PREFIXES/SUFFIXES columns pulled from
// /api/available-mods. Clicking a family or tier toggles a row in the
// SAME `targets` table the manual-entry/parse-item flows already
// populate — this component never plans anything itself, it just feeds
// that shared list via `onToggleTarget`.
function ModPicker({
  baseItem,
  itemLevel,
  onBaseItemChange,
  targets,
  onToggleTarget,
  onContextTarget,
  onModsLoaded,
  lockedInfluence,
  isInfluenceSelected,
  onToggleInfluenceTarget,
  onBlockedInfluence,
  veiled,
}: {
  baseItem: string;
  itemLevel: number;
  onBaseItemChange: (name: string) => void;
  targets: TargetModInput[];
  onToggleTarget: (text: string, minTier: string, benchCrafted: boolean, family: string) => void;
  /** Right-click on a mod row: opens the "add to which requirement"
   *  menu at the cursor. Same first four args as onToggleTarget, plus
   *  viewport coords to position the menu. */
  onContextTarget: (
    text: string,
    minTier: string,
    benchCrafted: boolean,
    family: string,
    x: number,
    y: number,
  ) => void;
  onModsLoaded: (mods: AvailableModsResponse, validTexts: Set<string>) => void;
  /** What the item is committed to, internal name. DERIVED in the parent
   *  from the selected targets, never set independently -- picking an
   *  influence modifier is what makes the item influenced, and dropping
   *  it is what makes it plain again. */
  lockedInfluence: Influence | null;
  isInfluenceSelected: (text: string, influence: Influence) => boolean;
  onToggleInfluenceTarget: (text: string, influence: Influence, family: string) => void;
  onBlockedInfluence: (influence: Influence) => void;
  veiled: VeiledPicker;
}) {
  const [baseGroups, setBaseGroups] = useState<BaseGroups | null>(null);
  const [selectedGroup, setSelectedGroup] = useState<string | null>(null);
  const [selectedArchetype, setSelectedArchetype] = useState<string | null>(null);
  // Starts true: the dataset fetch below begins on mount, so the picker
  // IS loading during the first render. Setting it inside the effect
  // instead would make the first render claim otherwise and then
  // immediately re-render to correct itself.
  const [loadingMods, setLoadingMods] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  // family -> the user's EXPLICIT open/closed choice. Absent means "no
  // choice made, follow the default" (open when something inside is
  // selected). This replaced a Set used as `has(family) !== hasSelection`,
  // which looked like the same thing but broke as soon as the default
  // flipped underneath a choice already made: open a family, click a tier
  // in it, and `true !== true` collapsed the family you were using.
  const [expandOverride, setExpandOverride] = useState<Map<string, boolean>>(new Map());
  const [search, setSearch] = useState("");
  const [activeTags, setActiveTags] = useState<Set<string>>(new Set());

  useEffect(() => {
    fetch("/api/base-items")
      .then((r) => r.json())
      .then(setBaseGroups)
      .catch(() => {});
  }, []);

  // The whole dataset, fetched once per session. `loadModPools` dedupes
  // concurrent callers and the response is immutable for a given RePoE
  // version, so a revisit is a 304 with no body.
  const [pools, setPools] = useState<ModPoolsPayload | null>(null);
  useEffect(() => {
    let cancelled = false;
    loadModPools()
      .then((p) => {
        if (!cancelled) setPools(p);
      })
      .catch((err) => {
        if (!cancelled) setLoadError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoadingMods(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Switching base or item level is a local decode (sub-millisecond), not
  // a request. This is the whole point of the payload: clicking through
  // bases and editing the level box cost no network at all.
  //
  // Derived rather than stored in state: the answer is a pure function of
  // what is already in state, so keeping a copy of it would mean a second
  // render pass every time either input changed, for no added
  // information.
  const mods = useMemo(
    () =>
      pools && baseItem && itemLevel
        ? decodeModPool(pools, baseItem, itemLevel, lockedInfluence)
        : null,
    [pools, baseItem, itemLevel, lockedInfluence],
  );

  // Every influence's pool, decoded up front so all six can be shown at
  // once (Craft of Exile style) instead of behind a toggle. Six extra
  // decodes of a pool that is already in memory: measured in tenths of a
  // millisecond, and it only re-runs when the base or item level changes.
  //
  // Each influence keeps its OWN decode rather than being merged into
  // one list, because each is a different pool: a modifier's weight, its
  // item level and its share of the side all change with the influence.
  const influencePools = useMemo(() => {
    const m = new Map<Influence, AvailableModsResponse>();
    if (!pools || !baseItem || !itemLevel) return m;
    for (const i of INFLUENCE_ORDER) {
      const decoded = decodeModPool(pools, baseItem, itemLevel, i);
      if (decoded) m.set(i, decoded);
    }
    return m;
  }, [pools, baseItem, itemLevel]);

  const modsError =
    loadError ??
    (pools && baseItem && !mods ? `No mod data for base item: ${baseItem}` : null);

  // Every modifier text this base can carry by ANY route, including all
  // six influences. The parent prunes targets against this on a pool
  // change; building it from the active pool alone would delete an
  // influence target the moment anything re-decoded, and it was already
  // silently dropping delve and fossil picks the same way.
  const validTexts = useMemo(() => {
    const texts = new Set<string>();
    const add = (r: AvailableModsResponse | null | undefined) => {
      if (!r) return;
      for (const f of [...r.prefixes, ...r.suffixes]) {
        for (const t of f.tiers) texts.add(t.text);
        for (const et of f.essence_tiers) texts.add(et.text);
        for (const ct of f.crafted_tiers) texts.add(ct.text);
        for (const dt of f.delve_tiers) texts.add(dt.text);
        for (const ft of f.fossil_tiers) texts.add(ft.text);
        for (const it of f.influence_tiers) texts.add(it.text);
      }
    };
    add(mods);
    for (const r of influencePools.values()) add(r);
    return texts;
  }, [mods, influencePools]);

  // The one genuine side effect left: telling the parent what loaded.
  useEffect(() => {
    if (mods) onModsLoaded(mods, validTexts);
  }, [mods, validTexts, onModsLoaded]);

  const groupNames = baseGroups ? Object.keys(baseGroups).sort() : [];
  const archetypes = selectedGroup && baseGroups ? Object.keys(baseGroups[selectedGroup]).sort() : [];
  const basesForArchetype =
    selectedGroup && selectedArchetype && baseGroups ? baseGroups[selectedGroup][selectedArchetype] : [];

  function pickGroup(g: string) {
    setSelectedGroup(g);
    const archs = Object.keys(baseGroups?.[g] ?? {}).sort();
    const firstArch = archs[0] ?? null;
    setSelectedArchetype(firstArch);
    const bases = firstArch ? baseGroups?.[g]?.[firstArch] : undefined;
    if (bases?.[0]) onBaseItemChange(bases[0]);
  }

  function pickArchetype(a: string) {
    setSelectedArchetype(a);
    const bases = selectedGroup ? baseGroups?.[selectedGroup]?.[a] : undefined;
    if (bases?.[0]) onBaseItemChange(bases[0]);
  }

  function toggleExpand(family: string, open: boolean) {
    setExpandOverride((prev) => {
      const next = new Map(prev);
      next.set(family, open);
      return next;
    });
  }

  function toggleTag(tag: string) {
    setActiveTags((prev) => {
      const next = new Set(prev);
      if (next.has(tag)) next.delete(tag);
      else next.add(tag);
      return next;
    });
  }

  function isSelected(text: string, minTier: string) {
    return targets.some(
      (t) =>
        t.text === text &&
        // A target carrying an influence belongs to THAT influence's row,
        // matched by isInfluenceSelected. Several modifiers share their
        // text with a non-influence one -- "You can apply an additional
        // Curse" is both a Hunter modifier and a Delve drop-only one --
        // so without this the delve row lit up for a Hunter target.
        !t.influence &&
        // A target with NO tier is that exact modifier and nothing else
        // (see the backend's accepted_mod_ids_for_target), so it names
        // this row whatever tier the row happens to be -- a tier's text
        // is unique within the pool. Comparing tiers alone meant a
        // pasted item, whose affix tags carry no "(Tier: N)", selected
        // nothing in the picker while still showing on the item preview.
        // Our own Copy button produces exactly such a paste.
        (t.minTier === minTier || t.minTier === ""),
    );
  }

  // A tier is "covered" (implied, not the literal selection) when this
  // family's actual selection is some tier at least as good as it --
  // "T5 or better" already includes T1..T4, purely for display; only
  // the real selection's own (text, minTier) is ever sent to the plan.
  function isCovered(family: string, tier: number) {
    if (!family) return false;
    const sel = targets.find((t) => t.family === family && t.minTier !== "");
    if (!sel) return false;
    const selTier = Number(sel.minTier);
    return Number.isFinite(selTier) && tier <= selTier;
  }

  const allTags = mods
    ? Array.from(new Set([...mods.prefixes, ...mods.suffixes].flatMap((f) => f.tags))).sort()
    : [];

  // Two filters, deliberately behaving differently.
  //
  // SEARCH hides: you typed a name because you're hunting for one mod, and
  // eighty struck-out rows around it would defeat the point.
  //
  // TAGS dim: clicking "Fire" is a question about WEIGHT ("what share of
  // this side is fire?"), so the excluded rows have to stay visible to be
  // compared against. Hiding them also throws away the answer, since the
  // totals are what you're reading.
  function matchesSearch(f: AvailableModFamily) {
    const needle = search.trim().toLowerCase();
    if (!needle) return true;
    return (
      f.family.toLowerCase().includes(needle) ||
      f.tiers.some((t) => t.text.toLowerCase().includes(needle)) ||
      f.influence_tiers.some((t) => t.text.toLowerCase().includes(needle))
    );
  }

  function matchesTags(f: AvailableModFamily) {
    if (activeTags.size === 0) return true;
    return [...activeTags].every((t) => f.tags.includes(t));
  }

  // Per influence, per side: the families that carry that influence's own
  // modifiers, and that side's totals in that influence's pool. Totals
  // come from the influence's OWN decode so a group's percentages divide
  // by the pool those modifiers would really be rolled in -- including
  // the weight they themselves add to it.
  const influenceFamiliesFor = (side: "prefixes" | "suffixes") => {
    const m = new Map<Influence, AvailableModFamily[]>();
    for (const [i, decoded] of influencePools) {
      const fams = decoded[side].filter(
        (f) => f.influence_tiers.length > 0 && matchesSearch(f),
      );
      if (fams.length > 0) m.set(i, fams);
    }
    return m;
  };
  const influenceStatsFor = (side: "prefixes" | "suffixes") => {
    const m = new Map<Influence, SideStats>();
    for (const [i, decoded] of influencePools) {
      const [own, other] =
        side === "prefixes"
          ? [decoded.prefixes, decoded.suffixes]
          : [decoded.suffixes, decoded.prefixes];
      m.set(i, sideStats(own, other, matchesTags, i));
    }
    return m;
  };
  const influenceFamilies = {
    prefixes: influenceFamiliesFor("prefixes"),
    suffixes: influenceFamiliesFor("suffixes"),
  };
  const influenceStats = {
    prefixes: influenceStatsFor("prefixes"),
    suffixes: influenceStatsFor("suffixes"),
  };


  return (
    <div style={{ border: "1px solid #333", borderRadius: 6, padding: 12, marginBottom: 16 }}>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
        {groupNames.map((g) => (
          <button key={g} onClick={() => pickGroup(g)} style={PILL_STYLE(g === selectedGroup)}>
            {g}
          </button>
        ))}
      </div>
      {selectedGroup && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
          {archetypes.map((a) => (
            <button key={a} onClick={() => pickArchetype(a)} style={PILL_STYLE(a === selectedArchetype)}>
              {a}
            </button>
          ))}
        </div>
      )}
      {selectedGroup && selectedArchetype && basesForArchetype.length > 1 && (
        <div style={{ marginBottom: 8, fontSize: 12, opacity: 0.8 }}>
          <label>
            Specific base (optional — same mod pool){" "}
            <select value={baseItem} onChange={(e) => onBaseItemChange(e.target.value)}>
              {basesForArchetype.map((b) => (
                <option key={b} value={b}>
                  {b}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}

      {/* No influence PICKER any more: the influence is whatever your
          selected modifiers require, so this only reports it. Every
          influence's modifiers are listed below at all times, each in its
          own group -- choosing one from any group is what commits the
          item, and dropping it is what releases it. */}
      {selectedGroup && baseItem && lockedInfluence && (
        <div
          style={{
            display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap",
            marginBottom: 8, fontSize: 12, padding: "4px 8px", borderRadius: 4,
            border: "1px solid #b07fd0", background: "rgba(176,127,208,0.10)",
            color: "#d9b3f0",
          }}
        >
          <strong>{INFLUENCE_LABEL[lockedInfluence]} item</strong>
          <span style={{ opacity: 0.75 }}>
            set by the influence modifier you picked. The other five are
            unavailable until you drop it, and this item can no longer be
            fractured or take eldritch currency.
          </span>
        </div>
      )}

      {loadingMods && <p style={{ fontSize: 13, opacity: 0.7 }}>Loading mods...</p>}
      {modsError && <p style={{ color: "#c0392b", fontSize: 13 }}>{modsError}</p>}

      {mods && (
        <>
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap", margin: "8px 0" }}>
            <input
              placeholder="Search for an affix"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              style={{ width: 200, fontSize: 12 }}
            />
            {allTags.map((tag) => (
              <button key={tag} onClick={() => toggleTag(tag)} style={PILL_STYLE(activeTags.has(tag))}>
                {tag}
              </button>
            ))}
          </div>
          <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
            <FamilyColumn
              title="PREFIXES"
              color="#9b59b6"
              families={mods.prefixes.filter(matchesSearch)}
              stats={sideStats(mods.prefixes, mods.suffixes, matchesTags, lockedInfluence)}
              matchesTags={matchesTags}
              expandOverride={expandOverride}
              onToggleExpand={toggleExpand}
              isSelected={isSelected}
              isCovered={isCovered}
              onToggleTarget={onToggleTarget}
              onContextTarget={onContextTarget}
              poolInfluence={lockedInfluence}
              isInfluenceSelected={isInfluenceSelected}
            />
            <FamilyColumn
              title="SUFFIXES"
              color="#3498db"
              families={mods.suffixes.filter(matchesSearch)}
              stats={sideStats(mods.suffixes, mods.prefixes, matchesTags, lockedInfluence)}
              matchesTags={matchesTags}
              expandOverride={expandOverride}
              onToggleExpand={toggleExpand}
              isSelected={isSelected}
              isCovered={isCovered}
              onToggleTarget={onToggleTarget}
              onContextTarget={onContextTarget}
              poolInfluence={lockedInfluence}
              isInfluenceSelected={isInfluenceSelected}
            />
          </div>
          <div style={{ display: "flex", gap: 16, flexWrap: "wrap", marginTop: 8 }}>
            <SpecialSection
              families={mods.prefixes.filter(matchesSearch)}
              matchesTags={matchesTags}
              expandOverride={expandOverride}
              onToggleExpand={toggleExpand}
              isSelected={isSelected}
              isCovered={isCovered}
              onToggleTarget={onToggleTarget}
              onContextTarget={onContextTarget}
              influenceFamilies={influenceFamilies.prefixes}
              influenceStats={influenceStats.prefixes}
              lockedInfluence={lockedInfluence}
              isInfluenceSelected={isInfluenceSelected}
              onToggleInfluenceTarget={onToggleInfluenceTarget}
              onBlockedInfluence={onBlockedInfluence}
            />
            <SpecialSection
              families={mods.suffixes.filter(matchesSearch)}
              matchesTags={matchesTags}
              expandOverride={expandOverride}
              onToggleExpand={toggleExpand}
              isSelected={isSelected}
              isCovered={isCovered}
              onToggleTarget={onToggleTarget}
              onContextTarget={onContextTarget}
              influenceFamilies={influenceFamilies.suffixes}
              influenceStats={influenceStats.suffixes}
              lockedInfluence={lockedInfluence}
              isInfluenceSelected={isInfluenceSelected}
              onToggleInfluenceTarget={onToggleInfluenceTarget}
              onBlockedInfluence={onBlockedInfluence}
            />
          </div>
          {veiled.data && (
            <div style={{ display: "flex", gap: 16, flexWrap: "wrap", marginTop: 8 }}>
              <div style={{ flex: 1, minWidth: 460 }}>
                <VeiledSourceGroup
                  side={veiled.data.prefix}
                  label="Veiled prefixes"
                  sideKey="prefix"
                  veiled={veiled}
                />
              </div>
              <div style={{ flex: 1, minWidth: 460 }}>
                <VeiledSourceGroup
                  side={veiled.data.suffix}
                  label="Veiled suffixes"
                  sideKey="suffix"
                  veiled={veiled}
                />
              </div>
            </div>
          )}
          {/* Same caveats as the standalone tab, from one source, so the
              two views cannot drift on what is known versus assumed. */}
          {veiled.data && veiled.lockedSide && <UnveilFootnote data={veiled.data} />}
        </>
      )}
    </div>
  );
}

export default function PlannerView() {
  const [raw, setRaw] = useState(EXAMPLE_ITEM);
  const [baseItem, setBaseItem] = useState("");
  // null = the box is empty, meaning "don't restrict by item level": every
  // modifier shows as available. Requests substitute ANY_ITEM_LEVEL, which
  // is what "unrestricted" means to the backend (nothing out-levels 100).
  const [itemLevel, setItemLevel] = useState<number | null>(null);
  const [targets, setTargets] = useState<TargetModInput[]>([]);
  /** A message that appears for a moment and then goes: used for an
   *  action that was REFUSED, where doing nothing silently would read as
   *  a broken click. */
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const flashNotice = useCallback((message: string) => {
    setNotice(message);
    if (noticeTimer.current) clearTimeout(noticeTimer.current);
    noticeTimer.current = setTimeout(() => setNotice(null), 4000);
  }, []);
  /** Veiled modifiers the crafter would accept, as an OR within one
   *  side. Deliberately NOT part of `targets`: the planner cannot cost a
   *  veiled modifier yet, and a veiled target resolves cleanly then
   *  produces zero pipelines with no message, so putting them in would
   *  break planning rather than extend it. */
  // DERIVED, not state. Veiled picks are ordinary targets now, so the
  // plan request carries them through `toTargetMods` like anything else
  // and the item preview renders them through the normal slot
  // machinery. Keeping a second copy is what would let the two drift.
  /** Monotonic slot-id source. Never array position: removing one
   *  alternative would renumber the rest and silently merge slots. */
  const nextSlotId = useRef(1);
  /** The slot "+ OR" is currently adding to -- the last one touched. */
  const activeSlotRef = useRef<number | null>(null);
  const [orMode, setOrMode] = useState(false);
  const [currency, setCurrency] = useState<Currency>("chaos");
  /** Right-click "add to which requirement" menu: the mod that was
   *  right-clicked plus where to draw the menu. */
  const [ctxMenu, setCtxMenu] = useState<{
    x: number;
    y: number;
    text: string;
    minTier: string;
    benchCrafted: boolean;
    family: string;
  } | null>(null);
  const [parseWarnings, setParseWarnings] = useState<string[]>([]);
  const [result, setResult] = useState<PlanResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [parsing, setParsing] = useState(false);
  const [planning, setPlanning] = useState(false);
  // Lifted up from ModPicker (which still owns fetching it) so the live
  // right-column preview can classify a selected target's text as
  // prefix/suffix without re-fetching or re-deriving anything.
  const [mods, setMods] = useState<AvailableModsResponse | null>(null);
  const [leagues, setLeagues] = useState<string[]>([]);
  const [league, setLeague] = useState<string>("");
  const [selectedMethodIndex, setSelectedMethodIndex] = useState<number | null>(null);
  // Results show in their own popup rather than squeezed inline below
  // the (often very tall) mod picker -- found via a real complaint that
  // the picker took up so much of the screen the results were hard to
  // even get to. Kept separate from `result` itself so closing the
  // popup doesn't lose the plan -- a small "View results" button (see
  // the sidebar) reopens it without re-planning.
  const [resultsOpen, setResultsOpen] = useState(false);
  // Off by default: fossil search dominates plan time by a wide margin
  // (measured ~22.5s with it vs ~0.09s without -- see planner.plan's own
  // docstring), so a default plan should come back effectively instantly
  // and fossils are asked for explicitly when actually wanted.
  const [includeFossils, setIncludeFossils] = useState(false);
  // The exact text last parsed, and the exact request body last planned.
  // Both exist purely to stop a second identical request: re-sending them
  // costs the server real work (a plan is ~0.1s, or ~22s with fossils)
  // and can only produce the answer already on screen.
  const [parsedRaw, setParsedRaw] = useState<string | null>(null);
  const [parsedItemSignature, setParsedItemSignature] = useState<string | null>(null);
  const [plannedSignature, setPlannedSignature] = useState<string | null>(null);
  const [fossilProgress, setFossilProgress] = useState<FossilProgress | null>(null);
  const fossilCancelRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    fetch("/api/leagues")
      .then((r) => r.json())
      .then((data: LeaguesResponse) => {
        setLeagues(data.leagues);
        if (data.default) setLeague(data.default);
      })
      .catch(() => {});
  }, []);

  // Fed by ModPicker: clicking a family/tier adds it as a target row, a
  // second click on the same one removes it -- same identity check
  // (text + minTier) ModPicker itself uses to render a row as selected.
  // Only one modifier per family/group can be targeted at a time: picking
  // a new tier (or essence/crafted option) in a family replaces whatever
  // was previously selected there rather than adding alongside it --
  // `family` is "" for anything ModPicker can't attribute to a known
  // group (shouldn't normally happen from the picker itself), which is
  // deliberately left out of the replace-on-pick behavior so it can't
  // wipe out unrelated rows that all happen to share the empty string.
  function toggleTargetFromMod(
    text: string,
    minTier: string,
    benchCrafted: boolean,
    family: string,
    destination: number | null = null,
  ) {
    setTargets((prev) => {
      const idx = prev.findIndex((t) => t.text === text && t.minTier === minTier);
      if (idx >= 0) {
        // Deselecting. If this was the last mod in its slot the slot just
        // disappears, which is what dropping the row already does.
        return prev.filter((_, i) => i !== idx);
      }
      // One mod per family across ALL slots stays enforced: an item can
      // only ever carry one modifier from a family, so the same family
      // can't be both a requirement and an alternative elsewhere. This is
      // also the invariant `isCovered` relies on to decide which tiers a
      // selection already implies.
      const displaced = family ? prev.find((t) => t.family === family) : undefined;
      const withoutFamily = family ? prev.filter((t) => t.family !== family) : prev;

      // Which slot the new pick lands in, in priority order:
      //
      // 1. An explicit `destination` (right-click menu, or "+ OR") — the
      //    player named a slot, so that wins. A stale id, whose slot was
      //    removed while the menu was open, doesn't count: falling through
      //    beats resurrecting a requirement they had deleted.
      // 2. The slot the SAME FAMILY already occupied. Picking a different
      //    tier of a mod you've already chosen is a change of mind about
      //    the tier, not a new requirement — so it stays exactly where it
      //    was. That matters most inside an OR group: switching T2 Life to
      //    T1 Life must leave it as an alternative in that slot, not tear
      //    it out into a slot of its own. It also stops a single-mod slot
      //    from jumping to the end of the list (and renumbering everything
      //    after it) just because you adjusted its tier.
      // 3. Otherwise a brand-new requirement.
      const explicit =
        destination !== null && withoutFamily.some((t) => t.slot === destination)
          ? destination
          : null;
      const slot = explicit ?? displaced?.slot ?? nextSlotId.current++;
      activeSlotRef.current = slot;
      return [...withoutFamily, { text, minTier, include: true, benchCrafted, family, slot }];
    });
  }

  /** What the item is committed to, DERIVED from the selection rather
   *  than stored. An influence-exclusive modifier can only sit on an item
   *  of that influence, so choosing one settles it and dropping it
   *  releases it -- with the lock derived, there is no second piece of
   *  state that can be left behind saying the item is still influenced.
   *
   *  Only INCLUDED targets count: unticking a target is how you park a
   *  requirement without deleting it, and a parked modifier isn't going
   *  on the item. */
  const lockedInfluence = useMemo(
    () => targets.find((t) => t.include && t.influence)?.influence ?? null,
    [targets],
  );

  const isInfluenceSelected = useCallback(
    (text: string, influence: Influence) =>
      targets.some((t) => t.text === text && t.influence === influence),
    [targets],
  );

  /** Picking (or dropping) an influence-exclusive modifier. Separate from
   *  `toggleTargetFromMod` only in that it stamps the influence onto the
   *  target and refuses a second, different one. The refusal is also
   *  enforced in the picker, which renders the other five influences as
   *  unavailable -- this is the guard at the point the state actually
   *  changes, so the rule holds however the call arrives. */
  const toggleInfluenceTarget = useCallback(
    (text: string, influence: Influence, family: string) => {
      const already = targets.find((t) => t.text === text && t.influence === influence);
      if (!already && lockedInfluence !== null && lockedInfluence !== influence) {
        flashNotice(
          `An item can carry only one influence. This one is already ` +
            `${INFLUENCE_LABEL[lockedInfluence]}, so drop that modifier first to pick a ` +
            `${INFLUENCE_LABEL[influence]} one.`,
        );
        return;
      }
      setTargets((prev) => {
        const idx = prev.findIndex((t) => t.text === text && t.influence === influence);
        if (idx >= 0) return prev.filter((_, i) => i !== idx);
        const displaced = family ? prev.find((t) => t.family === family) : undefined;
        const withoutFamily = family ? prev.filter((t) => t.family !== family) : prev;
        const slot = displaced?.slot ?? nextSlotId.current++;
        activeSlotRef.current = slot;
        return [
          ...withoutFamily,
          { text, minTier: "", include: true, benchCrafted: false, family, slot, influence },
        ];
      });
    },
    [targets, lockedInfluence, flashNotice],
  );

  const blockedInfluenceNotice = useCallback(
    (influence: Influence) => {
      if (lockedInfluence === null) return;
      flashNotice(
        `${INFLUENCE_LABEL[influence]} modifiers need a ${INFLUENCE_LABEL[influence]} item, ` +
          `and this one is already ${INFLUENCE_LABEL[lockedInfluence]}. An item can carry ` +
          `only one influence.`,
      );
    },
    [lockedInfluence, flashNotice],
  );

  /** Drops a whole slot (the requirement and every alternative in it). */
  function removeSlot(slot: number) {
    setTargets((prev) => prev.filter((t) => t.slot !== slot));
    if (activeSlotRef.current === slot) activeSlotRef.current = null;
  }

  // Fed by ModPicker every time it loads a new base/ilvl's mod pool:
  // drop any currently-selected target whose text doesn't appear
  // anywhere in the new pool (a tier stays present -- just marked
  // unreachable -- even when it's below the current ilvl, so an ilvl
  // change alone never prunes anything; only a genuinely different base
  // whose pool doesn't include that mod at all does). `useCallback` with
  // no deps keeps this reference stable across renders (it only closes
  // over the stable `setTargets` setter) so it's safe as a dependency of
  // ModPicker's own fetch effect without refiring on every render.
  const handleModsLoaded = useCallback(
    (loaded: AvailableModsResponse, validTexts: Set<string>) => {
      setMods(loaded);
      // `validTexts` covers every route this base has, all six influences
      // included -- built in the picker, which is the only place that
      // holds all of them. Deriving it here from `loaded` alone (the pool
      // as currently influenced) deleted delve, fossil and influence picks
      // the moment anything re-decoded.
      setTargets((prev) => prev.filter((t) => validTexts.has(t.text)));
    },
    [],
  );

  // family -> side, built once per mods load, so the live preview can
  // classify a selected target by its `family` (added earlier for the
  // one-per-group picker fix) instead of re-matching against every
  // tier/essence/crafted text again.
  const familyToSide = useMemo(() => {
    const map = new Map<string, "prefix" | "suffix">();
    if (mods) {
      for (const f of mods.prefixes) map.set(f.family, "prefix");
      for (const f of mods.suffixes) map.set(f.family, "suffix");
    }
    return map;
  }, [mods]);

  // Only modifiers the item PHYSICALLY has can exclude an unveil
  // option. Aspirational targets must not: a modifier you have not
  // crafted yet is not on the item when you unveil, which is the user's
  // own rule about the pool not shrinking before a mod actually lands.
  const itemMods = useMemo(
    () => targets.filter((t) => t.present && t.include).map((t) => t.text),
    [targets],
  );
  // Everything else you are asking for excludes its group too, for a
  // different reason: two modifiers sharing a mod group can NEVER
  // coexist, so wanting a plain movement-speed prefix rules out the
  // veiled movement-speed hybrids however you order the craft. Without
  // this the picker happily let you select both and described an
  // impossible item.
  const plannedMods = useMemo(
    () => targets.filter((t) => !t.present && t.include).map((t) => t.text),
    [targets],
  );
  const veiledSelectedIds = useMemo(
    () =>
      new Set(
        targets
          .filter((t) => t.veiledModId && t.include)
          .map((t) => t.veiledModId as string),
      ),
    [targets],
  );

  const { data: unveilData } = useUnveil({
    baseItem,
    itemLevel,
    selected: veiledSelectedIds,
    // Nothing manual here: in the planner the exclusion is INFERRED from
    // what the item carries, so these exist only to satisfy the shared
    // query shape. The standalone tab, which has no item, uses them.
    onItem: NO_VEILED_IDS,
    offItem: NO_VEILED_IDS,
    itemMods,
    plannedMods,
  });

  /** Which side the veiled picks commit the item to. An item can hold
   *  exactly ONE veiled modifier, a fractured one included, so the two
   *  sides are alternatives and never an "and". */
  const lockedVeiledSide: "prefix" | "suffix" | null = useMemo(() => {
    if (!unveilData) return null;
    // selected_count counts only LIVE modifiers, so a pick whose group
    // has since been claimed by a target stops locking the side and
    // stops reserving an affix slot -- it is unreachable, not chosen.
    if (unveilData.prefix.selected_count > 0) return "prefix";
    if (unveilData.suffix.selected_count > 0) return "suffix";
    return null;
  }, [unveilData]);

  const toggleVeiled = useCallback(
    (modId: string, side: "prefix" | "suffix") => {
      if (unveilData?.item_has_veiled_mod) {
        flashNotice(
          "That item already has a veiled modifier, and an item can only ever carry one. " +
            "Remove it first (a fractured veiled modifier counts too).",
        );
        return;
      }
      // Same side is an OR and always allowed. The opposite side is not
      // a second wish, it is a contradiction, so it is refused rather
      // than silently swapped.
      if (lockedVeiledSide && lockedVeiledSide !== side && !veiledSelectedIds.has(modId)) {
        flashNotice(
          `You already accept a veiled ${lockedVeiledSide}. An item can only ever have one ` +
            `veiled modifier, so clear those before picking a ${side}.`,
        );
        return;
      }
      const mod = [unveilData?.prefix, unveilData?.suffix]
        .flatMap((s) => s?.groups ?? [])
        .flatMap((g) => g.mods)
        .find((m) => m.mod_id === modId);
      if (!mod) return;
      setTargets((prev) => {
        if (prev.some((t) => t.veiledModId === modId)) {
          return prev.filter((t) => t.veiledModId !== modId);
        }
        // Every veiled pick shares ONE slot: they are alternatives for a
        // single unveil, not separate requirements, and that is exactly
        // what takes the odds from 31% to 94%.
        const existing = prev.find((t) => t.veiledModId);
        const slot = existing ? existing.slot : nextSlotId.current++;
        return [
          ...prev,
          {
            text: mod.text,
            minTier: "",
            include: true,
            benchCrafted: false,
            veiledModId: modId,
            family: "",
            slot,
          },
        ];
      });
    },
    [unveilData, lockedVeiledSide, veiledSelectedIds, flashNotice],
  );

  /** Dropping a pick is never refused, so it does not go through
   *  toggleVeiled: that one guards ADDING (wrong side, item already
   *  veiled), and those guards would block the very click that clears
   *  the state causing them. */
  const removeVeiled = useCallback((modId: string) => {
    setTargets((prev) => prev.filter((t) => t.veiledModId !== modId));
  }, []);

  const veiledPicker: VeiledPicker = useMemo(
    () => ({
      data: unveilData,
      selected: veiledSelectedIds,
      lockedSide: lockedVeiledSide,
      onToggle: toggleVeiled,
    }),
    [unveilData, veiledSelectedIds, lockedVeiledSide, toggleVeiled],
  );

  // Slots in first-appearance order, each rendering as ONE tooltip line --
  // "A OR B" -- because a slot is one thing the item will carry, not two.
  const slotOrder: number[] = [];
  const bySlot = new Map<number, TargetModInput[]>();
  for (const t of targets) {
    if (!t.include || t.text.trim() === "") continue;
    if (!bySlot.has(t.slot)) {
      bySlot.set(t.slot, []);
      slotOrder.push(t.slot);
    }
    bySlot.get(t.slot)!.push(t);
  }
  // Prefixes first, then suffixes, so the list always reads Prefix 1..3
  // then Suffix 1..3 no matter what order the mods were clicked in --
  // otherwise a late-added prefix renders below the suffixes and the
  // numbering looks like it jumped. Array.sort is stable, so click order
  // is preserved WITHIN each side.
  slotOrder.sort(
    (a, b) =>
      (familyToSide.get(bySlot.get(a)![0].family) === "suffix" ? 1 : 0) -
      (familyToSide.get(bySlot.get(b)![0].family) === "suffix" ? 1 : 0),
  );

  // Human labels, numbered PER SIDE ("Prefix 1", "Suffix 2") because
  // that's how a player reads an item -- three prefix lines and three
  // suffix lines -- not as one flat 1..6 list.
  const slotLabel = new Map<number, string>();
  const slotSide = new Map<number, "prefix" | "suffix">();
  const perSideCount = { prefix: 0, suffix: 0 };
  for (const slot of slotOrder) {
    const alts = bySlot.get(slot)!;
    const side = familyToSide.get(alts[0].family) === "suffix" ? "suffix" : "prefix";
    perSideCount[side] += 1;
    slotSide.set(slot, side);
    slotLabel.set(slot, `${side === "prefix" ? "Prefix" : "Suffix"} ${perSideCount[side]}`);
  }

  // Text -> the item level that modifier needs, taken from the picker
  // data already in memory. Lets an impossible selection be caught the
  // moment it's made instead of after a round trip: the planner rejects
  // it too, but by then you've waited for a plan that can't exist.
  const requiredLevelByText = new Map<string, number>();
  for (const f of [...(mods?.prefixes ?? []), ...(mods?.suffixes ?? [])]) {
    for (const t of f.tiers) requiredLevelByText.set(t.text, t.required_level);
    for (const t of f.essence_tiers) requiredLevelByText.set(t.text, t.required_level);
    for (const t of f.crafted_tiers) requiredLevelByText.set(t.text, t.required_level);
    for (const t of f.delve_tiers) requiredLevelByText.set(t.text, t.required_level);
  }
  const effectiveItemLevel = itemLevel ?? ANY_ITEM_LEVEL;
  /** Selected modifiers whose tier needs a higher item level than the
   *  base has. A plan containing one isn't expensive, it's impossible:
   *  the modifier can't roll, and it can't be bought pre-rolled either
   *  without buying a higher-level item than the one being planned. */
  const tooHighForItemLevel = new Map<string, number>();
  for (const t of targets) {
    if (!t.include || t.text.trim() === "") continue;
    const needs = requiredLevelByText.get(t.text);
    if (needs !== undefined && needs > effectiveItemLevel) {
      tooHighForItemLevel.set(t.text, needs);
    }
  }

  const livePrefixes: TooltipModLine[] = [];
  const liveSuffixes: TooltipModLine[] = [];
  for (const slot of slotOrder) {
    const alts = bySlot.get(slot)!;
    const line: TooltipModLine = {
      text: alts.map((a) => a.text).join(" OR "),
      // The tier the slot actually asks for, so a copied item pastes back
      // as the same requirement it left as. Without it the round-trip
      // silently tightened "this tier or better" into "exactly this
      // tier", which is a different and much more expensive craft.
      tier: alts[0].minTier !== "" ? Number(alts[0].minTier) : undefined,
      // The paste names the FIRST alternative only: "A OR B" isn't an item
      // anyone can have, and this text round-trips back into the Parse-item
      // box, so it has to describe one concrete outcome.
      copyText: alts[0].text,
      style: alts[0].benchCrafted ? "crafted" : "normal",
      problem: (() => {
        // An OR slot is only impossible if EVERY alternative is.
        const blocked = alts
          .map((a) => tooHighForItemLevel.get(a.text))
          .filter((n): n is number => n !== undefined);
        if (blocked.length !== alts.length) return undefined;
        const needs = Math.min(...blocked);
        return `Needs item level ${needs}; this base is ${effectiveItemLevel}.`;
      })(),
      label: slotLabel.get(slot),
      onAddAlternative: () => {
        activeSlotRef.current = slot;
        setOrMode(true);
      },
      onRemove: () => removeSlot(slot),
    };
    (slotSide.get(slot) === "suffix" ? liveSuffixes : livePrefixes).push(line);
  }

  // NOTE: no synthesized "reserved" line here any more. A veiled pick is
  // an ordinary target sharing one slot, so `slotOrder` above already
  // renders it -- with its alternatives joined by " OR ", its own remove
  // button, and a place in the slot count -- exactly like every other
  // requirement. The hand-built placeholder this replaces could not do
  // any of that.

  /** Fossil-only mods currently targeted.
   *
   *  These are absent from the ordinary roll pool, so they can only be
   *  hit with their fossil socketed -- which makes the fossil search
   *  stop being an optional extra and start being the only thing that
   *  can produce the item. So the checkbox below is forced on and locked
   *  while one is picked. The backend enforces the same rule rather than
   *  trusting this (planner.plan returns nothing for a fossil-only
   *  target without the flag, and restricts the foundation to the fossil
   *  craft with it), so the lock is a courtesy to the user, not the
   *  guarantee.
   */
  const fossilOnlyTargets = useMemo(() => {
    if (!mods) return [];
    const plannable = new Set<string>();
    for (const f of [...mods.prefixes, ...mods.suffixes]) {
      for (const ft of f.fossil_tiers) if (ft.plannable) plannable.add(ft.text);
    }
    return targets.filter((t) => t.include && plannable.has(t.text));
  }, [mods, targets]);
  const fossilsRequired = includeFossils || fossilOnlyTargets.length > 0;

  /** The request body, built in ONE place so the "already planned"
   *  signature below is derived from exactly what gets sent. Computing
   *  the two separately is how a guard like this silently rots: add a
   *  field to the request, forget the signature, and the button starts
   *  refusing to re-run a plan that would actually differ. */
  const buildPlanBody = useCallback(
    (base: string, ilvl: number, targetList: TargetModInput[]) => ({
      base_item: base,
      item_level: ilvl,
      // A tie-breaker, not an instruction -- see the `influence` state
      // above and `planner.plan`'s docstring. Sent as the player-facing
      // name because that is what the backend (and a pasted item's own
      // footer line) speaks.
      influences: lockedInfluence ? [INFLUENCE_LABEL[lockedInfluence]] : [],
      league: league || null,
      include_fossils: fossilsRequired,
      target_mods: toTargetMods(targetList),
    }),
    [league, fossilsRequired, lockedInfluence],
  );

  async function runPlan(base: string, ilvl: number, targetList: TargetModInput[]) {
    setPlanning(true);
    setError(null);
    setSelectedMethodIndex(null);
    setFossilProgress(null);
    // Whether the fossil phase was cancelled. A cancelled run still shows
    // the fossil-free pipelines, but that plan is incomplete, so it must
    // NOT be recorded as "already planned" -- pressing the button again
    // to let the search finish is a legitimate thing to want.
    let fossilCancelled = false;
    try {
      // The request body is reused verbatim for phase 2 -- the server
      // replays it to walk the identical fossil-job enumeration, so it
      // must not differ between the two calls.
      const planBody = buildPlanBody(base, ilvl, targetList);
      const res = await fetch("/api/plan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // Fossil searches run here, in a Worker, rather than on the
        // server -- it's ~99% of what a plan would otherwise cost there.
        body: JSON.stringify({ ...planBody, defer_fossil_search: fossilsRequired }),
      });
      if (!res.ok) throw new Error(`Backend returned ${res.status}`);
      const phase1: PlanResponse = await res.json();
      // Nothing is rendered until the ranking is FINAL. The phase-1
      // response deliberately has no fossil pipelines in it, so showing
      // it early would put a ranked list on screen that the merge then
      // re-ranks underneath the reader -- and a plan whose #1 is only #1
      // because the fossil answer hasn't arrived is worse than a spinner.
      // The progress bar is what fills the wait instead.
      if (phase1.fossil_jobs?.length && phase1.fossil_client_data) {
        const handle = runFossilJobs(
          phase1.fossil_jobs,
          phase1.fossil_client_data,
          setFossilProgress,
        );
        fossilCancelRef.current = handle.cancel;
        const results = await handle.promise;
        fossilCancelRef.current = null;
        if (results !== null) {
          const merged = await fetch("/api/plan/fossil-results", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ request: planBody, results }),
          });
          if (!merged.ok) throw new Error(`Backend returned ${merged.status}`);
          setResult(await merged.json());
          setResultsOpen(true);
          setPlannedSignature(canonicalPlanSignature(planBody));
          return;
        }
        // Cancelled. The fossil-free pipelines are still a correct plan,
        // just not necessarily the complete one, so fall through and show
        // them -- the user asked for the wait to stop, not for the work
        // already done to be thrown away.
        fossilCancelled = true;
      }
      setResult(phase1);
      setResultsOpen(true);
      if (!fossilCancelled) setPlannedSignature(canonicalPlanSignature(planBody));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPlanning(false);
      setFossilProgress(null);
      fossilCancelRef.current = null;
    }
  }

  async function parseItem() {
    // Captured up front: `raw` can change while the request is in flight,
    // and recording a different string than the one actually parsed would
    // leave the button enabled (or disabled) against the wrong text.
    const text = raw;
    setParsing(true);
    setError(null);
    setResult(null);
    setPlannedSignature(null);
    try {
      const res = await fetch("/api/parse-item", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ raw_text: text }),
      });
      if (!res.ok) throw new Error(`Backend returned ${res.status}`);
      const parsed: ParseItemResponse = await res.json();
      setParsedRaw(text);

      const warnings = [...parsed.warnings];
      if (!parsed.base_item) warnings.push("Couldn't find a base item name in the pasted text.");
      if (parsed.item_level == null) warnings.push("Couldn't find an item level.");
      setParseWarnings(warnings);

      const newTargets: TargetModInput[] = parsed.affixes.map((a) => {
        // Bench-crafted affixes resolve via a separate crafted-mod-only
        // search (see backend resolve_crafted_target_mod) rather than the
        // normal resolution shown in `a.resolution` — so their inclusion
        // shouldn't depend on that field's error, only random-roll affixes'.
        const skip = !a.bench_crafted && (a.resolution?.error ?? null) !== null;
        // Use the resolver's own canonical template text (e.g.
        // "+(115-129) to maximum Life") rather than the raw pasted
        // tooltip text (e.g. "+128(115-129) to maximum Life") when a
        // resolution exists -- this is the exact text ModPicker's tier
        // list itself shows, so a parsed affix lines up with (and shows
        // as already-selected in) the picker instead of silently
        // mismatching on formatting alone.
        const text = a.resolution?.resolved?.text ?? a.text;
        // "influence:shaper" etc -- the resolver already says which pool
        // an affix came out of, so a pasted influenced item arrives with
        // its influence attached instead of being guessed from the footer
        // line. The footer is only a claim about the item; the modifier is
        // the thing that actually requires the influence.
        const source = a.resolution?.resolved?.source ?? "";
        const influence = source.startsWith("influence:")
          ? (source.slice("influence:".length) as Influence)
          : undefined;
        return {
          text,
          minTier: a.tier != null ? String(a.tier) : "",
          include: !skip,
          benchCrafted: a.bench_crafted,
          // It came off a real item, so it is on the item.
          present: true,
          influence,
          family: a.resolution?.type_family ?? "",
          // A pasted item has concrete mods, not choices -- each is its own
          // requirement, never an alternative for another.
          slot: nextSlotId.current++,
        };
      });
      setTargets(newTargets);
      // Recorded from newTargets directly, not from state: setTargets is
      // async, so reading `targets` here would capture the PREVIOUS
      // selection and leave the button disabled against the wrong item.
      setParsedItemSignature(
        canonicalItemSignature(
          parsed.base_item ?? "",
          parsed.item_level ?? ANY_ITEM_LEVEL,
          toTargetMods(newTargets),
        ),
      );
      setBaseItem(parsed.base_item ?? "");
      // null, not 1: an item whose level we couldn't parse means "we don't
      // know", and the honest reading of that is "don't restrict" -- 1
      // would silently narrow the pool to level-1 modifiers.
      setItemLevel(parsed.item_level ?? null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setParsing(false);
    }
  }

  // Distinct SLOTS, not mods -- see MAX_TARGET_MODS. Counting mods would
  // disable the Plan button on e.g. 2 slots holding 7 alternatives, an
  // item that fits on the base perfectly well.
  const includedCount = new Set(
    targets.filter((t) => t.include).map((t) => t.slot),
  ).size;
  const tooMany = includedCount > MAX_TARGET_MODS;
  // Both signatures come from the REAL request body, with only
  // target_mods swapped for its canonical form. Spreading the body means
  // a field added to the request is covered automatically, instead of
  // being silently left out of the comparison.
  const planBodyNow = useMemo(
    () => (baseItem ? buildPlanBody(baseItem, itemLevel ?? ANY_ITEM_LEVEL, targets) : null),
    [buildPlanBody, baseItem, itemLevel, targets],
  );

  /** What the plan button would send right now. */
  const currentPlanSignature = useMemo(
    () =>
      planBodyNow ? canonicalPlanSignature(planBodyNow) : "",
    [planBodyNow],
  );

  /** The ITEM as currently described: base, level and mods, but not
   *  league or the fossil toggle. Those change what a plan costs, not
   *  what the item is, so they have no bearing on whether re-parsing the
   *  pasted text would tell you anything new. */
  const currentItemSignature = useMemo(
    () =>
      planBodyNow
        ? canonicalItemSignature(
            planBodyNow.base_item,
            planBodyNow.item_level,
            planBodyNow.target_mods,
          )
        : "",
    [planBodyNow],
  );
  // Nothing about the request has changed since the plan being displayed,
  // so pressing the button again would spend the same work to redraw the
  // same answer. Any edit (a mod, the base, item level, league, the
  // fossil toggle) changes the signature and re-enables it.
  const alreadyPlanned =
    result !== null && plannedSignature !== null && plannedSignature === currentPlanSignature;
  // A modifier the base's item level can't support makes the whole
  // request impossible, not merely costly, so the button refuses rather
  // than sending it. The offending line is already flagged red in the
  // item preview, which is where the explanation belongs.
  const itemLevelConflicts = [...tooHighForItemLevel.entries()];
  const planDisabled =
    planning || parsing || !baseItem || tooMany || alreadyPlanned
    || itemLevelConflicts.length > 0;

  // Parsing is only pointless when re-running it would change nothing:
  // the same text AND a selection that still matches what that parse
  // produced. Edit the mods and parsing becomes meaningful again, since
  // it restores the item as pasted -- that is the way back from an
  // experiment with the mod list.
  const nothingToParse = raw.trim() === "";
  const alreadyParsed =
    parsedRaw !== null &&
    raw === parsedRaw &&
    parsedItemSignature !== null &&
    parsedItemSignature === currentItemSignature;
  const parseDisabled = parsing || planning || nothingToParse || alreadyParsed;

  return (
    <div>
    {/* Page-level controls: league and price unit. Both change how EVERY
      number below reads, so they sit above everything rather than inside
      a section. Deliberately a real row in normal flow -- as an absolute
      overlay it sat on top of the intro paragraph and collided with it. */}
      <div
      style={{
        display: "flex",
        justifyContent: "flex-end",
        alignItems: "center",
        gap: 6,
        fontSize: 12,
        marginBottom: 10,
      }}
      >
      {/* League sits with the currency toggle because they answer the
          same question -- what do these numbers mean? -- and both apply
          to every price on the page rather than to any one section. */}
      {leagues.length > 0 && (
        <>
          <label style={{ opacity: 0.6 }} title="Prices every plan using this league's currency rates">
            League{" "}
            <select
              value={league}
              onChange={(e) => setLeague(e.target.value)}
              style={{ fontSize: 12 }}
            >
              {leagues.map((l) => (
                <option key={l} value={l}>
                  {l}
                </option>
              ))}
            </select>
          </label>
          <span style={{ opacity: 0.25, margin: "0 2px" }}>|</span>
        </>
      )}
      </div>
    <div style={{ display: "flex", gap: 24, alignItems: "flex-start", paddingBottom: 40 }}>
      {/* minWidth matches the mod picker's own two FamilyColumns
          (340px each + 16px gap) so they never get squeezed into
          wrapping onto separate rows now that the sticky sidebar takes
          some of the page's width -- found via a real "prefixes and
          suffixes are in one column now" report. */}
      <div style={{ flex: 1, minWidth: 820 }}>
      <p style={{ opacity: 0.75 }}>
        Paste an item (Advanced Item Description enabled) to plan a craft for it, or
        pick a base below and choose the mods you want.
      </p>

      <textarea
        value={raw}
        onChange={(e) => setRaw(e.target.value)}
        rows={16}
        style={{ width: "100%", fontFamily: "monospace", fontSize: 13 }}
      />
      <div style={{ marginTop: 8 }}>
        <button
          onClick={parseItem}
          disabled={parseDisabled}
          title={
            alreadyParsed
              ? "The mods below already match this text. Edit either to parse again."
              : nothingToParse
                ? "Paste an item first"
                : parsedRaw !== null && raw === parsedRaw
                  ? "Restore the mods as pasted"
                  : undefined
          }
          style={{ cursor: parseDisabled ? "default" : "pointer" }}
        >
          {parsing ? "Parsing..." : alreadyParsed ? "Parsed" : "Parse item"}
        </button>
      </div>

      {parseWarnings.length > 0 && (
        <ul style={{ color: "#c0392b", fontSize: 13 }}>
          {parseWarnings.map((w, i) => (
            <li key={i}>{w}</li>
          ))}
        </ul>
      )}

      <div style={{ display: "flex", gap: 12, margin: "16px 0 12px" }}>
        <label>
          Base item{" "}
          <input value={baseItem} onChange={(e) => setBaseItem(e.target.value)} style={{ width: 220 }} />
        </label>
        <label>
          Item level{" "}
          <input
            type="number"
            // min/max drive the spinner arrows; the clamp below covers
            // typing and pasting, which the arrows' bounds do not.
            min={1}
            max={ANY_ITEM_LEVEL}
            value={itemLevel ?? ""}
            placeholder="any"
            onChange={(e) => {
              const text = e.target.value.trim();
              if (text === "") {
                setItemLevel(null);
                return;
              }
              const n = Number(text);
              // NaN from a partial entry ("-", "e") leaves the value
              // alone rather than snapping to 1 mid-keystroke.
              if (Number.isNaN(n)) return;
              setItemLevel(Math.min(ANY_ITEM_LEVEL, Math.max(1, Math.trunc(n))));
            }}
            style={{ width: 70 }}
          />
        </label>
      </div>

      <p style={{ fontSize: 12, opacity: 0.7, marginTop: 0 }}>
        Parsing an item auto-selects its mods below (click again to deselect).
      </p>
      <ModPicker
        baseItem={baseItem}
        itemLevel={itemLevel ?? ANY_ITEM_LEVEL}
        onBaseItemChange={setBaseItem}
        targets={targets}
        onToggleTarget={(text, minTier, benchCrafted, family) => {
          toggleTargetFromMod(
            text, minTier, benchCrafted, family,
            orMode ? activeSlotRef.current : null,
          );
          setOrMode(false);
        }}
        onContextTarget={(text, minTier, benchCrafted, family, x, y) =>
          setCtxMenu({ x, y, text, minTier, benchCrafted, family })
        }
        onModsLoaded={handleModsLoaded}
        lockedInfluence={lockedInfluence}
        isInfluenceSelected={isInfluenceSelected}
        onToggleInfluenceTarget={toggleInfluenceTarget}
        onBlockedInfluence={blockedInfluenceNotice}
        veiled={veiledPicker}
      />

      {error && <p style={{ color: "#c0392b" }}>{error}</p>}
      </div>

      {notice && (
        <div
          role="status"
          onClick={() => setNotice(null)}
          style={{
            position: "fixed",
            left: "50%",
            bottom: 24,
            transform: "translateX(-50%)",
            zIndex: 400,
            maxWidth: 560,
            padding: "8px 14px",
            borderRadius: 6,
            border: "1px solid #b07fd0",
            background: "#2a1f33",
            color: "#e9d7f5",
            fontSize: 12.5,
            lineHeight: 1.45,
            boxShadow: "0 6px 20px rgba(0,0,0,0.55)",
            cursor: "pointer",
          }}
        >
          {notice}
        </div>
      )}

      {result && resultsOpen && (
        <div
          onClick={() => setResultsOpen(false)}
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(0,0,0,0.75)",
            zIndex: 200,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            padding: 24,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              background: "#141414",
              border: "1px solid #333",
              borderRadius: 8,
              padding: 20,
              width: "100%",
              maxWidth: 900,
              maxHeight: "85vh",
              overflowY: "auto",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
              <h3 style={{ margin: 0 }}>Resolved target mods</h3>
              <button onClick={() => setResultsOpen(false)} style={{ fontSize: 13 }}>
                ✕ Close
              </button>
            </div>
            {result.resolved_mods.map((r, i) => {
              const status = resolutionStatus(r);
              return (
                <div key={i} style={{ fontSize: 13, marginBottom: 4, marginTop: 8 }}>
                  <span style={{ fontFamily: "monospace", opacity: 0.7 }}>{r.raw_text}</span>
                  {" — "}
                  <span style={{ color: status.color }}>{status.text}</span>
                </div>
              );
            })}

            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "baseline",
                marginTop: 20,
                gap: 12,
                flexWrap: "wrap",
              }}
            >
              <h3 style={{ margin: 0 }}>Ranked methods ({result.methods.length})</h3>
              <CurrencyToggle currency={currency} onChange={setCurrency} />
            </div>
            {result.methods.length === 0 && (
              <p style={{ opacity: 0.7 }}>
                No applicable pipeline found — either the base item is unknown, no target mods resolved,
                or none of the implemented archetypes fit this target (see ALGORITHM_PLAN.md for what&apos;s
                not built yet).
              </p>
            )}
            {selectedMethodIndex == null
              ? result.methods.map((m, i) => (
                  <div
                    key={i}
                    onClick={() => setSelectedMethodIndex(i)}
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "baseline",
                      border: "1px solid #333",
                      borderRadius: 6,
                      padding: "10px 14px",
                      marginBottom: 8,
                      cursor: "pointer",
                    }}
                  >
                    <strong>
                      #{i + 1} {m.name}
                    </strong>
                    <span style={{ fontSize: 16 }}>
                      {formatCost(m.total_cost_chaos, currency, result.divine_rate)}{" "}
                      <span style={{ fontSize: 13, opacity: 0.7 }}>
                        (
                        {formatCost(
                          m.total_cost_chaos,
                          currency === "chaos" ? "divine" : "chaos",
                          result.divine_rate,
                        )}
                        )
                      </span>
                    </span>
                  </div>
                ))
              : result.methods[selectedMethodIndex] && (
                  <MethodWizard
                    method={result.methods[selectedMethodIndex]}
                    resolvedMods={result.resolved_mods}
                    baseItem={baseItem}
                    itemLevel={itemLevel ?? ANY_ITEM_LEVEL}
                    currency={currency}
                    divineRate={result.divine_rate}
                    onBack={() => setSelectedMethodIndex(null)}
                  />
                )}
          </div>
        </div>
      )}

      {ctxMenu && (() => {
        // Only slots on the SAME side can take this mod as an alternative:
        // a requirement is satisfied by one modifier, and a prefix can
        // never stand in for a suffix. The backend rejects a mixed slot
        // outright, so offering one here would just build a request that
        // comes back as an error.
        const side =
          familyToSide.get(ctxMenu.family) === "suffix" ? "suffix" : "prefix";
        const already = targets.find(
          (t) => t.text === ctxMenu.text && t.minTier === ctxMenu.minTier,
        );
        const joinable = slotOrder.filter(
          (slot) => slotSide.get(slot) === side && slot !== already?.slot,
        );
        const close = () => setCtxMenu(null);
        const pick = (destination: number | null) => {
          // Re-picking a mod that's already selected would TOGGLE it off,
          // so drop it first and re-add it into the chosen slot -- the
          // menu means "put this here", never "remove this".
          if (already) {
            setTargets((prev) =>
              prev.filter(
                (t) => !(t.text === ctxMenu.text && t.minTier === ctxMenu.minTier),
              ),
            );
          }
          toggleTargetFromMod(
            ctxMenu.text, ctxMenu.minTier, ctxMenu.benchCrafted, ctxMenu.family,
            destination,
          );
          close();
        };
        return (
          <div
            onClick={close}
            onContextMenu={(e) => {
              e.preventDefault();
              close();
            }}
            style={{ position: "fixed", inset: 0, zIndex: 300 }}
          >
            <div
              onClick={(e) => e.stopPropagation()}
              style={{
                position: "fixed",
                left: Math.min(ctxMenu.x, 1100),
                top: ctxMenu.y,
                background: "#141414",
                border: "1px solid #444",
                borderRadius: 6,
                padding: 4,
                fontSize: 12,
                minWidth: 200,
                boxShadow: "0 4px 14px rgba(0,0,0,0.6)",
              }}
            >
              <div style={{ opacity: 0.6, padding: "4px 8px", maxWidth: 260 }}>
                {ctxMenu.text.replace("\n", " / ")}
              </div>
              <div style={{ borderTop: "1px solid #333", margin: "2px 0" }} />
              <div
                onClick={() => pick(null)}
                style={{ padding: "5px 8px", cursor: "pointer", borderRadius: 4 }}
              >
                New requirement ({side})
              </div>
              {joinable.length > 0 && (
                <>
                  <div style={{ borderTop: "1px solid #333", margin: "2px 0" }} />
                  <div style={{ opacity: 0.5, padding: "3px 8px" }}>
                    or accept it INSTEAD of&hellip;
                  </div>
                  {joinable.map((slot) => (
                    <div
                      key={slot}
                      onClick={() => pick(slot)}
                      style={{ padding: "5px 8px", cursor: "pointer", borderRadius: 4 }}
                    >
                      {slotLabel.get(slot)}
                      <span style={{ opacity: 0.55 }}>
                        {" — "}
                        {bySlot
                          .get(slot)!
                          .map((a) => a.text.replace("\n", " / "))
                          .join(" or ")
                          .slice(0, 46)}
                      </span>
                    </div>
                  ))}
                </>
              )}
            </div>
          </div>
        );
      })()}
      {/* Vertically centered in the viewport, but never higher than this
          row's own top.

          It used to be top:50% + translateY(-50%), the usual
          sticky-centering trick. That transform shifts the panel up by
          half its height UNCONDITIONALLY, so on a short viewport (dev
          tools open, a laptop screen) a tall panel was lifted clear out
          of the row and over the league selector above it.

          Instead the panel is a viewport-tall sticky BOX that centers its
          own contents. A flex child cannot escape its parent's box, so
          the cap is structural rather than a magic offset that would
          need retuning whenever the header or the panel changes height.
          Grid rather than flex for the centering: grid rows size to
          their content, whereas flex children shrink by default, which
          would squash the tooltip instead of scrolling once the panel
          outgrew the viewport. "safe center" then degrades to start
          alignment rather than centering (and clipping the top of)
          content taller than the box, and overflowY scrolls it. */}
      <div
        style={{
          position: "sticky",
          top: 0,
          height: "100vh",
          display: "grid",
          alignContent: "safe center",
          overflowY: "auto",
          width: 300,
          flexShrink: 0,
        }}
      >
        {/* The target list and the item preview used to be two separate
            widgets showing the same thing in different visual languages.
            They're one now: ItemTooltip renders each SLOT as an editable
            row (label + "+ OR" + remove), so what you're editing is
            literally the item you're building. */}
        <VeiledSummary
          data={unveilData}
          lockedSide={lockedVeiledSide}
          selected={veiledSelectedIds}
          onRemove={removeVeiled}
        />
        <ItemTooltip
          baseItemName={baseItem}
          itemLevel={itemLevel ?? ANY_ITEM_LEVEL}
          influences={lockedInfluence ? [INFLUENCE_LABEL[lockedInfluence]] : []}
          prefixes={livePrefixes}
          suffixes={liveSuffixes}
        />
        {orMode ? (
          <div style={{ color: "#2e7d32", fontSize: 11, marginTop: 6 }}>
            Pick a modifier to accept in {slotLabel.get(activeSlotRef.current ?? -1) ?? "that slot"}{" "}
            instead &mdash; must be the same side.{" "}
            <button onClick={() => setOrMode(false)} style={{ fontSize: 11 }}>
              cancel
            </button>
          </div>
        ) : (
          <div style={{ opacity: 0.5, fontSize: 11, marginTop: 6 }}>
            {slotOrder.length}/{MAX_TARGET_MODS} slots &middot; right-click a modifier
            to add it to an existing one
          </div>
        )}
        <label
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            marginTop: 12,
            fontSize: 12,
            cursor: "pointer",
            opacity: 0.85,
          }}
          title={
            fossilOnlyTargets.length > 0
              ? `Locked on: ${fossilOnlyTargets
                  .map((t) => t.text.split(String.fromCharCode(10)).join(" / "))
                  .join(", ")} only exists while a fossil is socketed, so no other technique can roll it.`
              : "Fossil search is by far the slowest part of planning (~22s vs ~0.1s without). Leave off for instant plans; turn on to also consider fossil-based crafts."
          }
        >
          <input
            type="checkbox"
            checked={fossilsRequired}
            disabled={fossilOnlyTargets.length > 0}
            onChange={(e) => setIncludeFossils(e.target.checked)}
          />
          <span>
            Include fossils
            {fossilOnlyTargets.length > 0 ? (
              <span style={{ opacity: 0.7, color: "#c9a227" }}> (required by your targets)</span>
            ) : (
              <span style={{ opacity: 0.6 }}> (much slower)</span>
            )}
          </span>
        </label>
        <button
          onClick={() => runPlan(baseItem, itemLevel ?? ANY_ITEM_LEVEL, targets)}
          disabled={planDisabled}
          title={
            itemLevelConflicts.length > 0
              ? itemLevelConflicts
                  .map(([text, needs]) =>
                    `"${text.split(String.fromCharCode(10)).join(" / ")}" needs item level ${needs}`,
                  )
                  .join("; ") + ` — this base is ${effectiveItemLevel}`
              : tooMany
              ? "Too many affixes"
              : alreadyPlanned
                ? "This plan is already shown. Change a mod, the base, item level or league to re-plan."
                : undefined
          }
          style={{
            width: "100%",
            marginTop: 8,
            padding: "14px 0",
            fontSize: 16,
            fontWeight: "bold",
            borderRadius: 8,
            border: `1px solid ${tooMany ? "#c0392b" : "#2e7d32"}`,
            background: planDisabled ? "#333" : "#2e7d32",
            color: "#fff",
            cursor: planDisabled ? "default" : "pointer",
            boxShadow: "0 2px 10px rgba(0,0,0,0.5)",
          }}
        >
          {planning
            ? "Planning..."
            : itemLevelConflicts.length > 0
              ? `Item level too low (${itemLevelConflicts.length})`
              : alreadyPlanned
              ? `Plan shown (${includedCount})`
              : `Plan craft (${includedCount})`}
        </button>
        {fossilProgress && (
          <div
            style={{
              marginTop: 8,
              padding: "8px 10px",
              border: "1px solid #444",
              borderRadius: 6,
              fontSize: 12,
              background: "#1b1b1b",
            }}
          >
            <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
              <span>
                Fossil search{" "}
                {fossilProgress.jobCount > 1
                  ? `(${fossilProgress.jobIndex}/${fossilProgress.jobCount})`
                  : ""}
              </span>
              <span style={{ opacity: 0.7 }}>
                {fossilProgress.done.toLocaleString()} /{" "}
                {fossilProgress.total.toLocaleString()}
              </span>
            </div>
            <div style={{ height: 4, background: "#333", borderRadius: 2, marginTop: 6 }}>
              <div
                style={{
                  height: "100%",
                  borderRadius: 2,
                  background: "#2e7d32",
                  width: `${Math.min(100, (fossilProgress.done / Math.max(1, fossilProgress.total)) * 100)}%`,
                }}
              />
            </div>
            <button
              onClick={() => fossilCancelRef.current?.()}
              style={{ marginTop: 8, width: "100%", padding: "5px 0", fontSize: 12 }}
            >
              Cancel fossil search
            </button>
            <div style={{ marginTop: 6, opacity: 0.55, fontSize: 11 }}>
              Runs in your browser — cancelling keeps the non-fossil results.
            </div>
          </div>
        )}
        {/* Hidden while a plan is running: `result` still holds the
            PREVIOUS plan until the new one is final, and re-opening a
            stale ranking mid-search is the same "results that are about
            to change underneath you" problem the deferred render above
            exists to avoid. */}
        {result && !resultsOpen && !planning && (
          <button
            onClick={() => setResultsOpen(true)}
            style={{ width: "100%", marginTop: 8, padding: "8px 0", fontSize: 13 }}
          >
            View results ({result.methods.length} methods)
          </button>
        )}
      </div>
    </div>
    </div>
  );
}
