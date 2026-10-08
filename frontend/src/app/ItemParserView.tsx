"use client";

import { useState } from "react";
import { TierTable } from "./TierTable";
import type { ParsedAffix, ParseItemResponse } from "./types";

const EXAMPLE = `Item Class: Boots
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

function AffixRow({ affix }: { affix: ParsedAffix }) {
  const res = affix.resolution;

  let statusColor = "#888";
  let statusText = "not resolved";
  if (affix.bench_crafted) {
    statusColor = "#888";
    statusText = "bench-crafted (not in normal roll pool)";
  } else if (res?.error) {
    statusColor = "#c0392b";
    statusText = res.error;
  } else if (res?.resolved) {
    const r = res.resolved;
    const isReroll = r.source === "reroll";
    const sourceNote = r.is_essence_only
      ? ` (essence-only: ${r.essence_names.join(", ") || "essence"})`
      : !isReroll
        ? ` (${r.source} mod)`
        : r.weight != null
          ? ` (weight ${r.weight})`
          : "";
    const tierLabel = r.tier != null ? `Tier ${r.tier}` : `${r.source} mod`;
    if (affix.name_matches) {
      statusColor = isReroll ? "#2e7d32" : "#1565c0";
      statusText = `matches: ${tierLabel} "${r.name}"${sourceNote}`;
    } else {
      statusColor = "#b8860b";
      statusText = `resolver says ${tierLabel} "${r.name}"${sourceNote} (claimed name differs)`;
    }
  } else if (res && !res.error) {
    const nonEmptyExclusive = Object.entries(res.exclusive_tiers ?? {}).find(
      ([, entries]) => entries.length > 0
    );
    if (res.essence_tiers && res.essence_tiers.length > 0) {
      statusColor = "#1565c0";
      statusText = `family matched (${res.type_family}) — couldn't pin an exact essence tier from the rolled value`;
    } else if (nonEmptyExclusive) {
      statusColor = "#1565c0";
      statusText = `family matched (${res.type_family}) — couldn't pin an exact ${nonEmptyExclusive[0]} mod from the rolled value`;
    } else {
      statusColor = "#888";
      statusText = `family matched (${res.type_family}) — no specific tier requested`;
    }
  }

  return (
    <div style={{ border: "1px solid #333", borderRadius: 6, padding: "8px 12px", marginBottom: 8 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "baseline", flexWrap: "wrap" }}>
        <span style={{ textTransform: "uppercase", fontSize: 11, opacity: 0.6 }}>{affix.kind}</span>
        <strong>
          {affix.name}
          {affix.tier != null ? ` (claimed Tier ${affix.tier})` : ""}
        </strong>
        {affix.fractured && (
          <span style={{ fontSize: 11, color: "#8e24aa", border: "1px solid #8e24aa", borderRadius: 4, padding: "0 4px" }}>
            FRACTURED
          </span>
        )}
        <span style={{ opacity: 0.6, fontSize: 13 }}>{affix.category}</span>
      </div>
      <div style={{ fontFamily: "monospace", fontSize: 14, margin: "4px 0" }}>{affix.text}</div>
      <div style={{ color: statusColor, fontSize: 13 }}>{statusText}</div>

      {res?.tier_ladder && res.tier_ladder.length > 0 && (
        <details style={{ marginTop: 6 }}>
          <summary style={{ cursor: "pointer", fontSize: 13, opacity: 0.8 }}>
            Reroll tier ladder for this base ({res.tier_ladder.length} tiers)
          </summary>
          <TierTable entries={res.tier_ladder} highlightId={res.resolved?.mod_id} />
        </details>
      )}

      {res?.essence_tiers && res.essence_tiers.length > 0 && (
        <details style={{ marginTop: 6 }}>
          <summary style={{ cursor: "pointer", fontSize: 13, opacity: 0.8 }}>
            Essence-only tiers for this base ({res.essence_tiers.length}, not part of the numbered ladder)
          </summary>
          <TierTable entries={res.essence_tiers} highlightId={res.resolved?.mod_id} />
        </details>
      )}

      {res?.exclusive_tiers &&
        Object.entries(res.exclusive_tiers).map(
          ([source, entries]) =>
            entries.length > 0 && (
              <details key={source} style={{ marginTop: 6 }}>
                <summary style={{ cursor: "pointer", fontSize: 13, opacity: 0.8 }}>
                  {source} mods for this base ({entries.length}, not part of the numbered ladder)
                </summary>
                <TierTable entries={entries} highlightId={res.resolved?.mod_id} />
              </details>
            )
        )}
    </div>
  );
}

export default function ItemParserView() {
  const [raw, setRaw] = useState(EXAMPLE);
  const [result, setResult] = useState<ParseItemResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  async function submit() {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch("/api/parse-item", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ raw_text: raw }),
      });
      if (!res.ok) throw new Error(`Backend returned ${res.status}`);
      setResult(await res.json());
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }

  return (
    <div>
      <p style={{ opacity: 0.75 }}>
        Paste an item with Advanced Item Description enabled (mods tagged like{" "}
        <code>{`{ Prefix Modifier "Athlete's" (Tier: 1) — Life }`}</code>). Each mod is independently
        resolved from the base item + item level and cross-checked against the tier/name the tooltip claims.
      </p>

      <textarea
        value={raw}
        onChange={(e) => setRaw(e.target.value)}
        rows={20}
        style={{ width: "100%", fontFamily: "monospace", fontSize: 13 }}
      />
      <div style={{ marginTop: 8 }}>
        <button onClick={submit} disabled={loading}>
          {loading ? "Parsing..." : "Parse item"}
        </button>
      </div>

      {error && <p style={{ color: "#c0392b" }}>{error}</p>}

      {result && (
        <div style={{ marginTop: 24 }}>
          <h2 style={{ marginBottom: 4 }}>
            {result.base_item ?? "(no base item found)"}{" "}
            {result.base_item && !result.base_item_known && (
              <span style={{ color: "#c0392b", fontSize: 14 }}>(unknown base item)</span>
            )}
          </h2>
          <p style={{ opacity: 0.75, margin: "4px 0" }}>
            ilvl {result.item_level ?? "?"}
            {result.influences.length > 0 ? ` · ${result.influences.join(", ")}` : ""}
          </p>

          {result.warnings.length > 0 && (
            <ul style={{ color: "#c0392b" }}>
              {result.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          )}

          {result.implicits.length > 0 && (
            <div style={{ margin: "12px 0", opacity: 0.75 }}>
              <div style={{ fontSize: 13, textTransform: "uppercase" }}>Implicits</div>
              {result.implicits.map((imp, i) => (
                <div key={i} style={{ fontFamily: "monospace", fontSize: 14 }}>
                  {imp}
                </div>
              ))}
            </div>
          )}

          <h3>Affixes</h3>
          {result.affixes.length === 0 && <p>No tagged affix lines found.</p>}
          {result.affixes.map((a, i) => (
            <AffixRow key={i} affix={a} />
          ))}
        </div>
      )}
    </div>
  );
}
