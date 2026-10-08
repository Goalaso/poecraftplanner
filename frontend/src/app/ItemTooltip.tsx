// Renders an item preview styled like PoE's own in-game rare-item tooltip
// — used both for the live "what am I aiming for" preview while picking
// target mods (PlannerView's ModPicker) and for the step-by-step crafting
// wizard's "what should the item look like at this point" checkpoints.
//
// Deliberately doesn't reach for GGG's own assets or a third-party site's
// self-hosted font copy (see the investigation into thesettle.shop this
// was modeled on) -- an openly-licensed (Google Fonts, SIL OFL) fantasy-
// serif pair self-hosted via next/font/google gets the same "looks like
// the game, not a webpage" effect without a redistribution-rights
// question neither we nor the user has actually cleared.
//
// This project only ever plans a Rare item (a crafting target always has
// required mods, which only makes sense on a Rare), so this only
// implements Rare styling -- no normal/magic/unique variants needed.
// Implicits/enchants/sockets/attribute requirements aren't modeled by
// this planner at all, so the tooltip doesn't show them rather than
// inventing data it doesn't have.
"use client";

import { useState } from "react";
import { Cinzel, EB_Garamond } from "next/font/google";

const titleFont = Cinzel({ subsets: ["latin"], weight: ["600", "700"] });
const bodyFont = EB_Garamond({ subsets: ["latin"], weight: ["400", "500"] });

export type TooltipModLine = {
  text: string;
  // "normal" covers BOTH reroll- and essence-sourced mods -- once an
  // essence forces a mod onto the item, it renders exactly like any
  // other explicit mod in-game (no special color for how it got there).
  // "searing_exarch"/"eater_of_worlds" are for the eldritch dominance
  // implicit illustrated during eldritch_block_exalt's dominance step --
  // not a real resolved target mod, just a visual aid for which Horror
  // needs to be dominant.
  style: "normal" | "crafted" | "fractured" | "searing_exarch" | "eater_of_worlds";
  /** Why this modifier can't be on this item, if it can't -- e.g. its
   *  tier needs a higher item level than the base has. Rendered in red
   *  with the reason beneath it, because a plan containing it is not
   *  merely expensive, it is impossible. */
  problem?: string;
  // The three below turn a read-only tooltip line into an editable slot
  // row, so the planner's target list IS the item preview rather than a
  // second widget repeating it in a different visual language. All
  // optional: the step wizard passes lines without them and renders
  // exactly as before.
  /** e.g. "Prefix 1" -- the slot's per-side label. */
  label?: string;
  /** Adds another modifier that would ALSO satisfy this slot. */
  onAddAlternative?: () => void;
  /** Drops the whole slot. */
  onRemove?: () => void;
  /** The tier this line's requirement asks for, when it asks for one.
   *  Emitted into the Ctrl+C paste so a copied item comes back as the
   *  same requirement: the parser reads "(Tier: N)" as "this tier or
   *  better", and without it the paste silently becomes "exactly this
   *  modifier" -- both a different craft and a selection the picker
   *  could not match to a row. */
  tier?: number;
  /** What the Ctrl+C paste should say for this line, when that differs
   *  from what's displayed. A slot showing "A OR B" has no such item —
   *  the paste has to name ONE concrete modifier or it won't parse back
   *  in, so callers pass the first alternative here. */
  copyText?: string;
};

const MOD_COLOR: Record<TooltipModLine["style"], string> = {
  // Yellow rather than white -- off-white read too close to the grey
  // fractured text at a glance (confirmed against a real screenshot).
  normal: "#e8d878",
  crafted: "#88b7d5",
  // Grey + bold + an explicit "(fractured)" suffix (see renderModLine)
  // rather than just a distinct color -- the fracture is the one mod
  // guaranteed to survive every retry in the plan below it, so it needs
  // to read as unmistakably different at a glance, not just differently
  // tinted (confirmed with the user: a color alone wasn't clear enough).
  fractured: "#9a9a9a",
  // Matches each Horror's own thematic color (Searing Exarch = fire,
  // Eater of Worlds = void/teal) -- requested directly by the user.
  searing_exarch: "#e2603f",
  eater_of_worlds: "#3fb8ad",
};

const ACTION_BUTTON: React.CSSProperties = {
  background: "transparent",
  border: "1px solid #5a4326",
  color: "#c9a227",
  borderRadius: 3,
  fontSize: 10,
  lineHeight: 1.4,
  padding: "0 5px",
  cursor: "pointer",
};

function ModLineRow({ m }: { m: TooltipModLine }) {
  const [hover, setHover] = useState(false);
  const isFractured = m.style === "fractured";
  const problem = m.problem;
  const editable = Boolean(m.onAddAlternative || m.onRemove);
  return (
    <div
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        display: "flex",
        alignItems: "baseline",
        gap: 8,
        // Negative margin cancels the padding so the highlight bleeds to
        // the frame's inner edge instead of leaving a ragged inset.
        padding: "1px 5px",
        margin: "0 -5px",
        borderRadius: 3,
        background: editable && hover ? "rgba(175,96,37,0.16)" : "transparent",
      }}
    >
      <div
        title={problem}
        style={{
          flex: 1,
          color: problem ? "#e05c5c" : MOD_COLOR[m.style],
          fontWeight: isFractured || problem ? 700 : 400,
        }}
      >
        {m.label && (
          <span style={{ opacity: 0.4, fontSize: 11, marginRight: 6 }}>{m.label}</span>
        )}
        {m.text.split("\n").join(" / ")}
        {isFractured && " (fractured)"}
        {problem && (
          <div style={{ fontSize: 11, fontWeight: 400, opacity: 0.95 }}>{problem}</div>
        )}
      </div>
      {editable && (
        // Dimmed rather than hidden until hover: the buttons need to be
        // discoverable without hunting, but shouldn't compete with the
        // mod text for attention on a tooltip that's mostly read.
        <span style={{ display: "flex", gap: 4, opacity: hover ? 1 : 0.3, flexShrink: 0 }}>
          {m.onAddAlternative && (
            <button
              onClick={m.onAddAlternative}
              title="Accept another modifier here instead"
              style={ACTION_BUTTON}
            >
              + OR
            </button>
          )}
          {m.onRemove && (
            <button onClick={m.onRemove} title="Remove this requirement" style={ACTION_BUTTON}>
              &times;
            </button>
          )}
        </span>
      )}
    </div>
  );
}

function renderModLine(m: TooltipModLine, key: string) {
  return <ModLineRow key={key} m={m} />;
}

// A real Ctrl+C ("Advanced Item Description") paste, best-effort from
// what this component actually knows. Checked directly against this
// project's own `app/item_parser.py` regex (`_AFFIX_TAG_RE`): the
// bracketed `{ Prefix/Suffix Modifier "name" (Tier: N) — tags }` tag
// requires a quoted NAME (mandatory), but tier and tags are both
// optional -- and we don't track a mod's real crafted flavour name here,
// so a made-up name would be actively misleading. Using a plain "?"
// placeholder instead keeps this honest about what it doesn't know while
// still round-tripping. The TIER is different: when a requirement names
// one, that is real information the parser reads back as "this tier or
// better", and dropping it quietly turned every copied item into a
// stricter (and more expensive) craft than the one on screen -- so it is
// emitted whenever it is known
// correctly into THIS tool's own "Parse item" box (kind/crafted/
// fractured are the parts that actually matter for that, and those we
// DO know from `style`). "Item Class:" is likewise omitted rather than
// guessed -- the parser only skips that line when scanning for the
// base name, never validates its content, so its absence doesn't
// break anything. Implicits are deliberately left out entirely: the
// only one ever shown here (eldritch dominance) is an illustrative
// overlay, not a real tracked roll, and inventing one would misrepresent
// it as real data.
function advancedItemText(
  baseItemName: string,
  itemLevel: number,
  prefixes: TooltipModLine[],
  suffixes: TooltipModLine[],
  influences: string[],
): string {
  const lines: string[] = ["Rarity: Rare", baseItemName || "Unknown Base", "--------", `Item Level: ${itemLevel}`];
  for (const m of [...prefixes, ...suffixes]) {
    const kind = prefixes.includes(m) ? "Prefix" : "Suffix";
    const prefix = m.style === "crafted" ? "Master Crafted " : m.style === "fractured" ? "Fractured " : "";
    // The name stays "?" (see this function's docstring -- we don't know
    // the real flavour name), but the TIER we do know whenever the
    // requirement named one, and it is the half that changes the craft.
    const tier = m.tier !== undefined ? ` (Tier: ${m.tier})` : "";
    lines.push("--------", `{ ${prefix}${kind} Modifier "?"${tier} }`, m.copyText ?? m.text);
  }
  // Last, in their own section, exactly as the game emits them -- and
  // matching `item_parser._INFLUENCE_RE`, which wants the bare
  // "<Name> Item" line, so a copied plan round-trips back into the parse
  // box carrying the influence it was planned as rather than losing it.
  if (influences.length > 0) {
    lines.push("--------", ...influences.map((i) => `${i} Item`));
  }
  return lines.join("\n");
}

export function ItemTooltip({
  baseItemName,
  itemLevel,
  implicits = [],
  influences = [],
  prefixes,
  suffixes,
}: {
  baseItemName: string;
  itemLevel: number;
  // Real implicits/enchants/sockets aren't modeled by this planner (see
  // module docstring) -- the only thing ever shown here is the eldritch
  // dominance illustration during eldritch_block_exalt's dominance step,
  // above the prefix/suffix divider like a real implicit would be.
  implicits?: TooltipModLine[];
  /** Player-facing influence names ("Hunter", "Shaper") this item
   *  carries. Rendered as the game's own footer lines rather than as a
   *  badge somewhere, because that is where a player looks for it and
   *  because it is what the copy button has to emit anyway. Empty for a
   *  plain item, which is every craft that has no influence-exclusive
   *  target. */
  influences?: string[];
  // Two SEPARATE arrays, not one combined list -- this is the actual
  // mechanism that keeps prefixes always grouped above suffixes,
  // matching the real in-game tooltip: it's enforced by this component
  // always rendering `prefixes` fully before `suffixes` below,
  // regardless of what order callers happen to push lines into either
  // array. Callers (PlannerView's live picker preview and the wizard's
  // modsAtStep) only need to bucket each line into the right one of the
  // two -- they never need to worry about interleaving order themselves.
  prefixes: TooltipModLine[];
  suffixes: TooltipModLine[];
}) {
  const hasAnyMods = prefixes.length > 0 || suffixes.length > 0;
  const [copied, setCopied] = useState(false);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(
        advancedItemText(baseItemName, itemLevel, prefixes, suffixes, influences),
      );
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard access can be denied by the browser -- fail silently
      // rather than show an alarming error for a purely convenience
      // feature; the button just doesn't visibly confirm anything.
    }
  }

  return (
    <div
      className={bodyFont.className}
      style={{
        position: "relative",
        background: "linear-gradient(180deg, #1a1610 0%, #0d0b08 100%)",
        border: "2px solid #af6025",
        borderRadius: 3,
        padding: "12px 16px",
        color: MOD_COLOR.normal,
        fontSize: 14,
        lineHeight: 1.5,
        minWidth: 260,
        boxShadow: "0 4px 16px rgba(0,0,0,0.5)",
      }}
    >
      <div
        className={titleFont.className}
        style={{
          color: "#ffff77",
          fontSize: 17,
          textAlign: "center",
          fontWeight: 700,
          letterSpacing: 0.5,
        }}
      >
        {baseItemName || "(no base selected)"}
      </div>
      <hr style={{ border: "none", borderTop: "1px solid #4a3a2a", margin: "8px 0" }} />
      {implicits.map((m, i) => renderModLine(m, `i-${i}`))}
      {implicits.length > 0 && (
        <hr style={{ border: "none", borderTop: "1px solid #4a3a2a", margin: "8px 0" }} />
      )}
      {!hasAnyMods && (
        <div style={{ opacity: 0.5, fontStyle: "italic", textAlign: "center", padding: "4px 0" }}>
          No target mods selected yet
        </div>
      )}
      {prefixes.map((m, i) => renderModLine(m, `p-${i}`))}
      {prefixes.length > 0 && suffixes.length > 0 && (
        <div style={{ height: 4 }} />
      )}
      {suffixes.map((m, i) => renderModLine(m, `s-${i}`))}
      <hr style={{ border: "none", borderTop: "1px solid #4a3a2a", margin: "8px 0" }} />
      <div style={{ opacity: 0.7, fontSize: 12 }}>Item Level: {itemLevel}</div>
      {/* Same lavender the picker tints influence tiers with, rather than
          the game's own influence-line styling (which is an icon plus
          near-white text) -- within this app the color is what tells you
          at a glance that a row exists only because of the influence, and
          that association is worth more here than pixel fidelity. */}
      {influences.length > 0 && (
        <div style={{ marginTop: 4, color: "#b07fd0", fontSize: 12 }}>
          {influences.map((i) => (
            <div key={i}>{i} Item</div>
          ))}
        </div>
      )}
      <button
        onClick={handleCopy}
        title="Copy as a real item paste (Ctrl+C format)"
        style={{
          position: "absolute",
          bottom: 6,
          right: 6,
          border: "1px solid #3a2f22",
          borderRadius: 3,
          background: "rgba(255,255,255,0.03)",
          color: copied ? "#8fce8f" : "#6a5c48",
          fontSize: 11,
          padding: "2px 6px",
          cursor: "pointer",
          opacity: 0.6,
          transition: "opacity 0.15s, color 0.15s",
        }}
        onMouseEnter={(e) => (e.currentTarget.style.opacity = "1")}
        onMouseLeave={(e) => (e.currentTarget.style.opacity = "0.6")}
      >
        {copied ? "Copied!" : "⧉ Copy"}
      </button>
    </div>
  );
}
