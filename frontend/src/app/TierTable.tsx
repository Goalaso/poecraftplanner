import type { TierEntry } from "./types";

export function TierTable({ entries, highlightId }: { entries: TierEntry[]; highlightId?: string }) {
  return (
    <table style={{ fontSize: 13, marginTop: 4, borderCollapse: "collapse" }}>
      <tbody>
        {entries.map((t) => (
          <tr
            key={t.mod_id}
            style={{
              fontWeight: t.mod_id === highlightId ? "bold" : "normal",
              opacity: t.reachable ? 1 : 0.4,
            }}
          >
            <td style={{ padding: "2px 8px" }}>{t.tier != null ? `T${t.tier}` : "—"}</td>
            <td style={{ padding: "2px 8px" }}>{t.name}</td>
            <td style={{ padding: "2px 8px", fontFamily: "monospace" }}>{t.text}</td>
            <td style={{ padding: "2px 8px" }}>ilvl {t.required_level}</td>
            <td style={{ padding: "2px 8px" }}>{t.weight != null ? `weight ${t.weight}` : ""}</td>
            <td style={{ padding: "2px 8px", color: "#1565c0" }}>
              {t.is_essence_only ? `essence: ${t.essence_names.join(", ")}` : ""}
            </td>
            <td style={{ padding: "2px 8px" }}>{t.reachable ? "" : "unreachable"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
