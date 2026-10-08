"use client";

import { useState } from "react";
import ItemParserView from "./ItemParserView";
import PlannerView from "./PlannerView";
import UnveilView from "./UnveilView";

type Tab = "plan" | "unveil" | "parse";

type TabDef = {
  id: Tab;
  label: string;
  render: () => React.ReactNode;
  /** Kept in the app but not offered in the tab bar. The mod resolver is a
   *  debug view whose job the planner's own picker now does, so it isn't
   *  worth a permanent slot — but it still works, and flipping this back to
   *  false is all it takes to bring it out of retirement. */
  hidden?: boolean;
};

// The tab machinery is deliberately kept even while only one tab shows:
// more views are planned, and re-deriving this later is pure rework.
const TABS: TabDef[] = [
  { id: "plan", label: "Plan a craft", render: () => <PlannerView /> },
  { id: "unveil", label: "Unveil calculator", render: () => <UnveilView /> },
  {
    id: "parse",
    label: "Mod resolver (debug)",
    render: () => <ItemParserView />,
    hidden: true,
  },
];

export default function Home() {
  const [tab, setTab] = useState<Tab>("plan");
  const visible = TABS.filter((t) => !t.hidden);
  // A single tab is a label, not a choice, so the bar hides itself rather
  // than showing one permanently-selected button. It comes back on its own
  // as soon as a second tab is visible.
  const showTabBar = visible.length > 1;
  const active = visible.find((t) => t.id === tab) ?? visible[0];

  return (
    <div style={{ maxWidth: 1600, margin: "0 auto", padding: "24px 16px", fontFamily: "system-ui, sans-serif" }}>
      <h1 style={{ marginBottom: showTabBar ? undefined : 16 }}>PoE1 Crafting Planner</h1>

      {showTabBar && (
        <div style={{ display: "flex", gap: 4, marginBottom: 16, borderBottom: "1px solid #333" }}>
          {visible.map(({ id, label }) => (
            <button
              key={id}
              onClick={() => setTab(id)}
              style={{
                padding: "8px 16px",
                border: "none",
                borderBottom: tab === id ? "2px solid currentColor" : "2px solid transparent",
                background: "none",
                fontWeight: tab === id ? "bold" : "normal",
                cursor: "pointer",
              }}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      {active?.render()}
    </div>
  );
}
