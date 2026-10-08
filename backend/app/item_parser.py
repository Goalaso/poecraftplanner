"""Parses a pasted item tooltip (with Advanced Item Description enabled,
so mods are tagged like `{ Prefix Modifier "Athlete's" (Tier: 1) — Life }`)
into a base item, ilvl, influences, and a list of mods to resolve.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_ITEM_LEVEL_RE = re.compile(r"^Item Level:\s*(\d+)", re.IGNORECASE)
_INFLUENCE_RE = re.compile(
    r"^(Shaper|Elder|Crusader|Redeemer|Hunter|Warlord|Searing Exarch|Eater of Worlds) Item$"
)
# e.g. { Prefix Modifier "Athlete's" (Tier: 1) — Life }
#      { Master Crafted Prefix Modifier "Upgraded" — Elemental, Cold, Ailment }
#      { Suffix Modifier "of the Phoenix" (Tier: 1) — Life }
#      { Fractured Suffix Modifier "of the Underground" (Tier: 1) }
_AFFIX_TAG_RE = re.compile(
    r'^\{\s*(?P<crafted>Master Crafted\s+)?(?P<fractured>Fractured\s+)?'
    r'(?P<kind>Prefix|Suffix) Modifier\s*'
    r'"(?P<name>[^"]+)"\s*(?:\(Tier:\s*(?P<tier>\d+)\)\s*)?'
    r"[—\-–]?\s*(?P<category>[^}]*)\}$"
)
# e.g. { Searing Exarch Implicit Modifier (Greater) }
_IMPLICIT_TAG_RE = re.compile(r"^\{\s*(?P<label>.*Implicit Modifier.*)\}$")
_SEPARATOR_RE = re.compile(r"^-{4,}$")
_TAG_LINE_RE = re.compile(r"^\{.*\}$")
# A whole line that's just parenthetical reminder/flavour text, e.g.
# "(Recently refers to the past 4 seconds)" — not part of the mod's actual
# template text (RePoE's `text` field never includes these), so it must be
# excluded from multi-line stat collection or matching breaks.
_FLAVOUR_LINE_RE = re.compile(r"^\(.*[A-Za-z].*\)$")
# Whole-item marker lines that appear with NO separator before them in real
# item text (e.g. influence lines directly follow the last suffix's stat
# text) — multi-line stat collection must stop at these too, or it swallows
# them into the previous mod's text.
_FOOTER_MARKER_RE = re.compile(
    r"^(Corrupted|Mirrored|Unidentified|Fractured Item|Synthesised Item|"
    r"Scourged|Split|Veiled Prefix|Veiled Suffix)$"
)


def _is_stop_line(line: str) -> bool:
    return bool(
        _TAG_LINE_RE.match(line)
        or _SEPARATOR_RE.match(line)
        or _INFLUENCE_RE.match(line)
        or _FOOTER_MARKER_RE.match(line)
    )


@dataclass
class ParsedAffix:
    kind: str  # "prefix" | "suffix"
    name: str
    tier: int | None
    category: str
    bench_crafted: bool
    fractured: bool
    text: str


@dataclass
class ParsedItem:
    base_item: str | None
    item_level: int | None
    influences: list[str] = field(default_factory=list)
    affixes: list[ParsedAffix] = field(default_factory=list)
    implicits: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def parse_item_text(raw: str) -> ParsedItem:
    lines = [line.rstrip() for line in raw.splitlines()]
    lines = [line for line in lines if line.strip() != ""]

    result = ParsedItem(base_item=None, item_level=None)

    # Base item name: the name line(s) before the first separator. Rares/
    # uniques have two (custom name, then base type); normal/magic items
    # have one. Base type is always the last of them.
    name_lines: list[str] = []
    for line in lines:
        if _SEPARATOR_RE.match(line):
            break
        if line.startswith("Item Class:") or line.startswith("Rarity:"):
            continue
        name_lines.append(line)
    if name_lines:
        result.base_item = name_lines[-1]
    else:
        result.warnings.append("Couldn't find a base item name before the first '----' separator.")

    i = 0
    while i < len(lines):
        line = lines[i]

        if m := _ITEM_LEVEL_RE.match(line):
            result.item_level = int(m.group(1))
            i += 1
            continue

        if m := _INFLUENCE_RE.match(line):
            result.influences.append(m.group(1))
            i += 1
            continue

        if m := _AFFIX_TAG_RE.match(line):
            if i + 1 >= len(lines):
                result.warnings.append(f"Mod tag with no stat line after it: {line!r}")
                i += 1
                continue
            # Stat text can span multiple lines (e.g. veiled/unveiled mods
            # always have two), so collect lines until the next tag/
            # separator, dropping pure-flavour parenthetical lines that
            # aren't part of the mod's actual template text.
            j = i + 1
            text_lines = []
            while j < len(lines) and not _is_stop_line(lines[j]):
                if not _FLAVOUR_LINE_RE.match(lines[j]):
                    text_lines.append(lines[j])
                j += 1
            if not text_lines:
                result.warnings.append(f"Mod tag with no usable stat line after it: {line!r}")
                i = j
                continue
            tier = int(m.group("tier")) if m.group("tier") else None
            result.affixes.append(
                ParsedAffix(
                    kind=m.group("kind").lower(),
                    name=m.group("name"),
                    tier=tier,
                    category=m.group("category").strip(),
                    bench_crafted=bool(m.group("crafted")),
                    fractured=bool(m.group("fractured")),
                    text="\n".join(text_lines),
                )
            )
            i = j
            continue

        if m := _IMPLICIT_TAG_RE.match(line):
            if i + 1 >= len(lines):
                i += 1
                continue
            # Implicits can span multiple lines (e.g. a Searing Exarch
            # implicit's flavour-text second line) — take lines until the
            # next tag/separator/end.
            j = i + 1
            text_lines = []
            while j < len(lines) and not _is_stop_line(lines[j]):
                text_lines.append(lines[j])
                j += 1
            result.implicits.append(" ".join(text_lines))
            i = j
            continue

        i += 1

    if result.item_level is None:
        result.warnings.append("Couldn't find an 'Item Level:' line.")

    return result
