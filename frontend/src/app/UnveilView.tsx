"use client";

/** Unveil calculator, standalone tab.
 *
 *  Veiled modifiers are the one pool nothing else in this app can reach:
 *  they live in RePoE's `unveiled` domain, so no Chaos Orb, essence,
 *  fossil or Harvest reforge can produce them, and most of them have a
 *  strictly WEAKER bench twin that the planner's picker already shows as
 *  a crafted tier. Unveiling is the only route to the strong version.
 *
 *  This tab answers "what is in this pool on this base", with no craft
 *  in mind. The planner asks a different question of the same data --
 *  "given the item I am building, what are my odds" -- and shares every
 *  piece of rendering and math through UnveilPanel.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import type { BaseGroups, UnveilSide } from "./types";
import {
  UnveilFootnote,
  UnveilSideColumn,
  flip,
  useUnveil,
} from "./UnveilPanel";

const PILL = (active: boolean): React.CSSProperties => ({
  fontSize: 12,
  padding: "3px 9px",
  borderRadius: 4,
  background: active ? "#444" : undefined,
  fontWeight: active ? "bold" : "normal",
});

export default function UnveilView() {
  const [baseGroups, setBaseGroups] = useState<BaseGroups | null>(null);
  const [group, setGroup] = useState<string | null>(null);
  const [archetype, setArchetype] = useState<string | null>(null);
  const [baseItem, setBaseItem] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [onItem, setOnItem] = useState<Set<string>>(new Set());
  const [baseError, setBaseError] = useState<string | null>(null);

  // No item context in this tab, so nothing is auto-excluded and the
  // override set stays empty -- both only mean something in the planner.
  const { data, error } = useUnveil({
    baseItem,
    selected,
    onItem,
    offItem: EMPTY,
    itemMods: NO_ITEM_MODS,
  });

  useEffect(() => {
    fetch("/api/base-items")
      .then((r) => r.json())
      .then((g: BaseGroups) => {
        setBaseGroups(g);
        // Boots is the showcase case (the 25-30% movement speed hybrids
        // the bench cannot match), so open on it rather than on whatever
        // happens to sort first.
        const g0 = "Boots" in g ? "Boots" : Object.keys(g).sort()[0];
        const a0 = Object.keys(g[g0] ?? {}).sort()[0] ?? null;
        setGroup(g0);
        setArchetype(a0);
        setBaseItem((a0 ? g[g0][a0][0] : "") ?? "");
      })
      .catch(() => setBaseError("Could not load base items."));
  }, []);

  const groupNames = useMemo(
    () => (baseGroups ? Object.keys(baseGroups).sort() : []),
    [baseGroups],
  );
  const archetypes = useMemo(
    () => (group && baseGroups ? Object.keys(baseGroups[group]).sort() : []),
    [group, baseGroups],
  );
  const bases = group && archetype && baseGroups ? baseGroups[group][archetype] : [];

  // Both selections are sets of mod ids, and mod ids do not survive a
  // change of base: a boot veiled pool shares nothing with a wand one.
  // Clearing is the only honest option, since silently keeping ids that
  // no longer exist would read as "0% chance" rather than "gone".
  const pickBase = useCallback((b: string) => {
    setBaseItem(b);
    setSelected(new Set());
    setOnItem(new Set());
  }, []);

  function pickGroup(g: string) {
    setGroup(g);
    const a = Object.keys(baseGroups?.[g] ?? {}).sort()[0] ?? null;
    setArchetype(a);
    const b = a ? baseGroups?.[g]?.[a]?.[0] : undefined;
    if (b) pickBase(b);
  }

  function pickArchetype(a: string) {
    setArchetype(a);
    const b = group ? baseGroups?.[group]?.[a]?.[0] : undefined;
    if (b) pickBase(b);
  }

  const toggle = useCallback((modId: string) => {
    setSelected((prev) => flip(prev, modId));
  }, []);

  const toggleOnItem = useCallback((modId: string) => {
    setOnItem((prev) => flip(prev, modId));
  }, []);

  const clearSide = useCallback((side: UnveilSide) => {
    const ids = new Set(side.groups.flatMap((g) => g.mods.map((m) => m.mod_id)));
    setSelected((prev) => new Set([...prev].filter((id) => !ids.has(id))));
  }, []);

  const shown = baseError ?? error;

  return (
    <div>
      <p style={{ fontSize: 13, opacity: 0.8, marginTop: 0, maxWidth: 940 }}>
        Veiled modifiers come only from unveiling a Veiled Chaos Orb or Veiled Exalted Orb at Jun.
        Most have a weaker crafting-bench version that unveiling unlocks, and the veiled modifier
        itself is the stronger one that cannot be bench-crafted. Unveiling offers you a few
        modifiers and you keep the one you pick, so what matters is the chance your modifier is
        among the ones offered. Modifiers boxed together share a mod group, and Jun never offers
        two from the same group, so accepting more of one box costs you nothing.
      </p>

      {shown && (
        <div
          style={{
            border: "1px solid #a55",
            background: "rgba(170,85,85,0.12)",
            borderRadius: 4,
            padding: "6px 10px",
            fontSize: 13,
            marginBottom: 12,
          }}
        >
          {shown}
        </div>
      )}

      <div style={{ border: "1px solid #333", borderRadius: 6, padding: 12, marginBottom: 16 }}>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
          {groupNames.map((g) => (
            <button key={g} onClick={() => pickGroup(g)} style={PILL(g === group)}>
              {g}
            </button>
          ))}
        </div>
        {group && (
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 8 }}>
            {archetypes.map((a) => (
              <button key={a} onClick={() => pickArchetype(a)} style={PILL(a === archetype)}>
                {a}
              </button>
            ))}
          </div>
        )}
        {bases.length > 1 && (
          <div style={{ fontSize: 12, opacity: 0.8 }}>
            <label>
              Specific base{" "}
              <select value={baseItem} onChange={(e) => pickBase(e.target.value)}>
                {bases.map((b) => (
                  <option key={b} value={b}>
                    {b}
                  </option>
                ))}
              </select>
            </label>
          </div>
        )}
      </div>

      {data && (
        <>
          <div style={{ display: "flex", gap: 24, flexWrap: "wrap", alignItems: "flex-start" }}>
            <UnveilSideColumn
              side={data.prefix}
              label="Prefixes"
              selected={selected}
              onToggle={toggle}
              onToggleOnItem={toggleOnItem}
              onClear={() => clearSide(data.prefix)}
            />
            <UnveilSideColumn
              side={data.suffix}
              label="Suffixes"
              selected={selected}
              onToggle={toggle}
              onToggleOnItem={toggleOnItem}
              onClear={() => clearSide(data.suffix)}
            />
          </div>
          <UnveilFootnote data={data} />
        </>
      )}
    </div>
  );
}

/** Module-level constants so the query key stays stable across renders
 *  (a fresh `new Set()` every render would refetch forever). */
const EMPTY: Set<string> = new Set();
const NO_ITEM_MODS: string[] = [];
