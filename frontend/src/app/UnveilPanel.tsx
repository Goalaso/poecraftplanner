"use client";

/** Shared unveil-calculator pieces, used by BOTH the standalone tab
 *  (UnveilView) and the planner's veiled section and popup.
 *
 *  The layout is built around mod GROUPS rather than a flat list,
 *  because the game offers at most one modifier per group. That single
 *  rule is what makes a specific boots movement-speed hybrid only 31%
 *  while "any of the three" is 94%, and drawing the group boundary is
 *  what makes that legible instead of looking like an arithmetic error.
 *
 *  The math lives in the backend (app/unveil.py), so this file only ever
 *  renders numbers it was handed.
 */

import { useEffect, useState } from "react";
import type { UnveilGroup, UnveilResponse, UnveilSide } from "./types";

export const UNVEIL_ACCENT = "#5aa0c8";

/** Set toggle, shared by the several independent selections here (what
 *  you would accept, what the item already has, what to un-exclude). */
export function flip(prev: Set<string>, modId: string) {
  const next = new Set(prev);
  if (next.has(modId)) next.delete(modId);
  else next.add(modId);
  return next;
}

export function pct(p: number) {
  if (p <= 0) return "0%";
  if (p >= 1) return "100%";
  return `${(p * 100).toFixed(p < 0.01 ? 2 : 1)}%`;
}

/** "1 in N" is how crafters actually think about this, and it answers
 *  the follow-up question (how many Veiled Chaos Orbs am I buying)
 *  without needing a second control. */
export function oneIn(p: number) {
  if (p <= 0) return null;
  if (p >= 1) return "every time";
  return `1 in ${(1 / p).toFixed(1)}`;
}

export type UnveilQuery = {
  baseItem: string;
  itemLevel?: number | null;
  selected: Set<string>;
  onItem: Set<string>;
  offItem: Set<string>;
  /** Modifiers the item PHYSICALLY carries. Each one takes its whole
   *  group out of the pool, since Jun never offers a modifier that
   *  conflicts with one already there. */
  itemMods: string[];
  /** Modifiers the craft is AIMING at. They exclude a group too: two
   *  modifiers sharing a group can never coexist, so wanting a plain
   *  movement-speed prefix rules out the veiled hybrids whatever the
   *  order of operations. */
  plannedMods?: string[];
};

/** Fetches the pool and the odds. Keyed on a serialised query rather
 *  than on the objects themselves: `itemMods` is derived on every render
 *  of the planner, so depending on its identity would refetch forever. */
export function useUnveil(q: UnveilQuery) {
  const key = JSON.stringify({
    base_item: q.baseItem,
    item_level: q.itemLevel ?? 100,
    selected: [...q.selected].sort(),
    on_item: [...q.onItem].sort(),
    off_item: [...q.offItem].sort(),
    item_mods: [...q.itemMods].sort(),
    planned_mods: [...(q.plannedMods ?? [])].sort(),
  });
  const [data, setData] = useState<UnveilResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const body = JSON.parse(key) as { base_item: string };
    // No base yet means nothing to ask about. Left as-is rather than
    // cleared: both callers gate their rendering on having a base, so
    // there is nothing stale on screen to correct.
    if (!body.base_item) return;
    let live = true;
    fetch("/api/unveil", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: key,
    })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
      .then((d: UnveilResponse) => {
        if (live) {
          setData(d);
          setError(null);
        }
      })
      .catch(() => {
        if (live) setError(`Could not load veiled modifiers for ${body.base_item}.`);
      });
    return () => {
      live = false;
    };
  }, [key]);

  return { data, error };
}

/** Why a group is greyed out, where the reader cannot change it. */
function OnItemReason({ group }: { group: UnveilGroup }) {
  const planned = group.reason === "planned";
  return (
    <span
      title={
        group.matched_text
          ? planned
            ? `You are already asking for "${group.matched_text}". It shares a mod group with these, and an item can never carry two modifiers from one group.`
            : `Your item already has "${group.matched_text}", and Jun never offers a modifier that conflicts with one you have.`
          : undefined
      }
      style={{ fontSize: 10, whiteSpace: "nowrap", color: "#e0bc7a", opacity: 0.85 }}
    >
      {planned ? "conflicts with a modifier you want" : "already on your item"}
    </span>
  );
}

function OnItemToggle({
  group,
  onClick,
}: {
  group: UnveilGroup;
  onClick: () => void;
}) {
  const on = group.on_item;
  const inferred = group.reason === "on_item" || group.reason === "planned";
  const why = inferred
    ? `Excluded automatically: your item already has "${group.matched_text}". Click if you plan to remove it before unveiling.`
    : on
      ? "Marked as already on your item, so Jun will not offer it. Click to put it back in the pool."
      : "Mark as already on your item. Jun never offers a modifier conflicting with one you have, so this removes the whole group and raises everything else.";
  return (
    <button
      onClick={(e) => {
        e.preventDefault();
        e.stopPropagation();
        onClick();
      }}
      title={why}
      style={{
        fontSize: 10,
        padding: "1px 6px",
        borderRadius: 3,
        whiteSpace: "nowrap",
        opacity: on ? 1 : 0.4,
        border: `1px solid ${on ? "#b08a4a" : "#555"}`,
        background: on ? "rgba(176,138,74,0.18)" : "transparent",
        color: on ? "#e0bc7a" : undefined,
        cursor: "pointer",
      }}
    >
      {inferred ? "on item (auto)" : on ? "on my item" : "on my item?"}
    </button>
  );
}

export function VeiledGroupBlock({
  group,
  selected,
  blocked,
  onToggle,
  onToggleOnItem,
}: {
  group: UnveilGroup;
  selected: Set<string>;
  /** The whole side is unavailable (an item can hold one veiled
   *  modifier, so choosing a prefix rules out every suffix). */
  blocked?: boolean;
  onToggle: (modId: string) => void;
  /** Omitted where the exclusion is INFERRED rather than chosen: the
   *  planner knows what the item carries, so a manual toggle there would
   *  only be a way to contradict it. The standalone tab has no item, so
   *  the toggle is the only way to model blocking and it keeps one. */
  onToggleOnItem?: (modId: string) => void;
}) {
  const multi = group.mods.length > 1;
  const dead = group.on_item || !!blocked;
  return (
    <div
      style={{
        border: `1px solid ${multi && !dead ? "#3a3a3a" : "transparent"}`,
        borderRadius: 5,
        padding: multi ? "4px 4px 2px" : 0,
        marginBottom: multi ? 6 : 2,
        opacity: dead ? 0.4 : 1,
        background: multi ? "rgba(255,255,255,0.015)" : undefined,
      }}
    >
      {multi && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 8,
            padding: "2px 6px 4px",
            fontSize: 11,
          }}
        >
          <span style={{ fontWeight: 600, color: dead ? undefined : UNVEIL_ACCENT }}>
            {pct(group.p_offered)}
          </span>
          <span style={{ opacity: 0.65 }}>
            that one of these {group.mods.length} is offered, and never more than one
          </span>
          <span style={{ marginLeft: "auto", display: "flex", gap: 6, alignItems: "center" }}>
            <span style={{ opacity: 0.35 }}>{group.key}</span>
            {onToggleOnItem ? (
              <OnItemToggle group={group} onClick={() => onToggleOnItem(group.mods[0].mod_id)} />
            ) : (
              group.on_item && <OnItemReason group={group} />
            )}
          </span>
        </div>
      )}
      {group.mods.map((m) => {
        const checked = selected.has(m.mod_id);
        return (
          <label
            key={m.mod_id}
            style={{
              display: "flex",
              gap: 8,
              alignItems: "flex-start",
              padding: "5px 8px",
              borderRadius: 4,
              cursor: dead ? "default" : "pointer",
              border: `1px solid ${checked && !dead ? UNVEIL_ACCENT : "transparent"}`,
              background:
                checked && !dead ? "rgba(90,160,200,0.14)" : "rgba(255,255,255,0.02)",
            }}
          >
            <input
              type="checkbox"
              checked={checked}
              disabled={dead}
              onChange={() => onToggle(m.mod_id)}
              style={{ marginTop: 3 }}
            />
            <span style={{ flex: 1, fontSize: 13, lineHeight: 1.35 }}>
              {m.text.split("\n").map((line, i) => (
                <span key={i} style={{ display: "block", opacity: i === 0 ? 1 : 0.8 }}>
                  {line}
                </span>
              ))}
            </span>
            {!multi &&
              (onToggleOnItem ? (
                <OnItemToggle group={group} onClick={() => onToggleOnItem(m.mod_id)} />
              ) : (
                group.on_item && <OnItemReason group={group} />
              ))}
            <span
              style={{
                fontSize: 11,
                textAlign: "right",
                opacity: 0.75,
                whiteSpace: "nowrap",
                minWidth: 96,
              }}
              title={`spawn weight ${m.weight}`}
            >
              <span style={{ display: "block", fontWeight: 600, opacity: 0.95 }}>
                {pct(m.p_offered)} offered
              </span>
              <span style={{ display: "block" }}>{pct(m.weight_pct)} of the pool</span>
            </span>
          </label>
        );
      })}
    </div>
  );
}

/** The headline for one side: what your current picks are worth. */
export function UnveilResult({
  side,
  label,
  blockedReason,
}: {
  side: UnveilSide;
  label: string;
  blockedReason?: string | null;
}) {
  const n = side.selected_count;
  const p = side.p_any_selected;
  const affix = label === "Prefixes" ? "a prefix" : "a suffix";

  return (
    <div
      style={{
        border: `1px solid ${blockedReason ? "#7a5a2a" : n > 0 ? UNVEIL_ACCENT : "#333"}`,
        background: blockedReason
          ? "rgba(176,138,74,0.08)"
          : n > 0
            ? "rgba(90,160,200,0.10)"
            : undefined,
        borderRadius: 6,
        padding: "10px 12px",
        marginBottom: 10,
      }}
    >
      {blockedReason ? (
        <div style={{ fontSize: 12, opacity: 0.8 }}>{blockedReason}</div>
      ) : n === 0 ? (
        <div style={{ fontSize: 12, opacity: 0.6 }}>
          Tick the {label.toLowerCase()} you would accept. Several count as OR.
        </div>
      ) : (
        <>
          <div style={{ fontSize: 26, fontWeight: 600, lineHeight: 1.1 }}>{pct(p)}</div>
          <div style={{ fontSize: 12, opacity: 0.85, marginTop: 2 }}>
            chance at least one of your {n} pick{n === 1 ? "" : "s"} is offered, given the veiled
            affix is {affix}
            {oneIn(p) ? ` (${oneIn(p)})` : ""}
          </div>
          <div style={{ fontSize: 11, opacity: 0.55, marginTop: 4 }}>
            If the offers turn out to be unweighted: {pct(side.p_any_selected_uniform)}
          </div>
        </>
      )}
    </div>
  );
}

/** One whole side: headline, then the grouped modifier list. */
export function UnveilSideColumn({
  side,
  label,
  selected,
  blockedReason,
  onToggle,
  onToggleOnItem,
  onClear,
}: {
  side: UnveilSide;
  label: string;
  selected: Set<string>;
  blockedReason?: string | null;
  onToggle: (modId: string) => void;
  onToggleOnItem: (modId: string) => void;
  onClear: () => void;
}) {
  return (
    <div style={{ flex: "1 1 480px", minWidth: 360 }}>
      <div style={{ display: "flex", alignItems: "baseline", gap: 8, marginBottom: 6 }}>
        <h3 style={{ margin: 0, fontSize: 14, letterSpacing: 0.5 }}>{label}</h3>
        <span style={{ fontSize: 12, opacity: 0.6 }}>
          {side.pool_size} in {side.group_count} group{side.group_count === 1 ? "" : "s"},{" "}
          {side.offers} offered
        </span>
        {side.selected_count > 0 && (
          <button
            onClick={onClear}
            style={{
              fontSize: 12,
              padding: "3px 9px",
              borderRadius: 4,
              marginLeft: "auto",
            }}
          >
            clear {side.selected_count}
          </button>
        )}
      </div>

      {/* The answer sits above the list, not below it: you change a
          checkbox and read the number without moving your eyes. */}
      <UnveilResult side={side} label={label} blockedReason={blockedReason} />

      {side.groups.length === 0 && (
        <div style={{ fontSize: 12, opacity: 0.6, padding: "8px 0" }}>
          No veiled {label.toLowerCase()} exist on this base.
        </div>
      )}
      {side.groups.map((g) => (
        <VeiledGroupBlock
          key={g.key}
          group={g}
          selected={selected}
          blocked={!!blockedReason}
          onToggle={onToggle}
          onToggleOnItem={onToggleOnItem}
        />
      ))}
    </div>
  );
}

/** The standing caveats. One place, so the tab and the planner cannot
 *  drift apart on what is known versus assumed. */
export function UnveilFootnote({ data }: { data: UnveilResponse }) {
  return (
    <div style={{ fontSize: 11, opacity: 0.55, marginTop: 16, maxWidth: 940 }}>
      {data.unresolved_item_mods.length > 0 && (
        <p style={{ margin: "0 0 8px", color: "#c9a227", opacity: 0.9 }}>
          Could not match {data.unresolved_item_mods.length} of your item&apos;s modifiers against
          this base, so they excluded nothing and these odds may be slightly low:{" "}
          {data.unresolved_item_mods.join("; ")}
        </p>
      )}
      <p style={{ margin: 0 }}>
        The two sides are separate questions, because a veiled prefix can only ever unveil into a
        veiled prefix. Two things here come from real unveiling and are treated as fact: that no
        two offers share a mod group, and that a modifier already on your item is not offered. What
        is assumed is that the draw is weighted by spawn weight at all, so the unweighted figure is
        shown alongside every result.
      </p>
    </div>
  );
}
