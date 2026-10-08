"""ALGORITHM_PLAN.md §6 — converting a {RePoE currency id: count} cost map
into a chaos-equivalent total, using a poe.ninja snapshot (per-league, see
`list_leagues`/`fetch_league_rates`/`load_rates` below — `scripts/
fetch_currency.py` is a thin CLI wrapper around the same two functions,
for the manual "re-run every few hours" refresh workflow its own docstring
describes).
"""
from __future__ import annotations

import json
import re
import time
import urllib.request
from pathlib import Path
from typing import Any

from app.repoe_data import RepoeData

DATA_DIR = Path(__file__).resolve().parents[2] / "data" / "currency"

# Refresh policy. Every outbound poe.ninja request the app makes goes
# through `list_leagues` or `league_rates` below, and both are TTL-gated
# against an on-disk cache, so the total call rate is bounded by the TTLs
# no matter how many people use the site: one currency pull per league per
# day, one league-list pull per fortnight. That bound only holds because
# the server is the only thing that calls poe.ninja at all - the browser
# talks exclusively to this app's own /api/* routes, so one user and ten
# thousand users produce exactly the same outbound traffic.
#
# Both caches live on DISK rather than in process memory: a 14-day TTL
# held only in memory would be reset by every restart and kept separately
# by every worker process.
RATES_MAX_AGE_SECONDS = 24 * 60 * 60
LEAGUES_MAX_AGE_SECONDS = 14 * 24 * 60 * 60

# Deliberately NOT inside DATA_DIR: `load_rates(None)` globs that directory
# for "*.json" and treats whatever it finds as a league snapshot, so a
# sibling file there would eventually be parsed as if it were rates.
LEAGUES_CACHE = DATA_DIR.parent / "leagues.json"

# How long to sit on a FAILED refresh before trying again. Without this a
# poe.ninja outage turns every single request into a fresh outbound
# attempt, which is exactly the traffic the TTLs above exist to prevent -
# and the slowest possible failure mode too, since each attempt pays the
# connection timeout before falling back to the stale snapshot.
REFRESH_RETRY_SECONDS = 10 * 60

# league name (or LEAGUES_KEY) -> time.time() of the last failed refresh.
_last_failure: dict[str, float] = {}
LEAGUES_KEY = "__leagues__"  # not a possible league name


def _refresh_blocked(key: str) -> bool:
    failed_at = _last_failure.get(key)
    return failed_at is not None and time.time() - failed_at < REFRESH_RETRY_SECONDS


# poe.ninja's own league list and per-league currency overview — same
# endpoints `scripts/fetch_currency.py` already used as a standalone
# script; moved here so the running server can also call them (for the
# league-selector dropdown), not just a manual offline refresh.
LEAGUES_URL = "https://poe.ninja/poe1/api/economy/leagues"
OVERVIEW_URL = "https://poe.ninja/poe1/api/economy/exchange/current/overview?league={league}&type={type}"
# poe.ninja splits currency-like items across categories; essences/fossils
# aren't in "Currency" (see ALGORITHM_PLAN.md §6).
CURRENCY_CATEGORIES = ["Currency", "Essence", "Fossil", "Resonator"]


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req) as resp:
        return json.load(resp)


def _file_age_seconds(path: Path) -> float | None:
    """Seconds since `path` was last written, or None if it isn't there."""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except FileNotFoundError:
        return None


def fetch_leagues() -> list[str]:
    """Every league poe.ninja currently tracks, newest/current-challenge-
    league first (poe.ninja's own ordering, which `scripts/fetch_currency.py`
    already relies on by taking `leagues[0]` as the current one).

    This is the uncached call. Prefer `list_leagues()`, which is the same
    thing behind the fortnight TTL; this exists for a deliberate refresh.
    """
    leagues = _fetch_json(LEAGUES_URL)
    return [entry["id"] for entry in leagues]


def list_leagues() -> list[str]:
    """The league list, refetched at most once every
    LEAGUES_MAX_AGE_SECONDS. Serving a stale answer costs almost nothing
    here: leagues appear a handful of times a year, so a fortnight-old
    list is nearly always still the right one.

    A failed refresh returns the stale cache instead of raising. An old
    league list is still a usable one, and the caller (the league-picker
    dropdown) would otherwise show an empty list over a transient blip.
    """
    age = _file_age_seconds(LEAGUES_CACHE)
    cached: list[str] | None = None
    if age is not None:
        try:
            cached = json.loads(LEAGUES_CACHE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            cached = None
        if cached and age < LEAGUES_MAX_AGE_SECONDS:
            return cached
    # Stale but present beats hammering a poe.ninja that just failed.
    if cached and _refresh_blocked(LEAGUES_KEY):
        return cached
    try:
        leagues = fetch_leagues()
    except Exception:
        _last_failure[LEAGUES_KEY] = time.time()
        if cached:
            return cached
        raise
    _last_failure.pop(LEAGUES_KEY, None)
    LEAGUES_CACHE.parent.mkdir(parents=True, exist_ok=True)
    LEAGUES_CACHE.write_text(json.dumps(leagues, indent=2), encoding="utf-8")
    return leagues


def fetch_league_rates(league: str) -> dict[str, float]:
    """Pull fresh chaos-equivalent rates for `league` directly from
    poe.ninja — the same live pull `scripts/fetch_currency.py` does, just
    callable from the running server too (for a league picked in the UI
    that hasn't been fetched to disk yet)."""
    rates: dict[str, float] = {}
    for category in CURRENCY_CATEGORIES:
        overview = _fetch_json(OVERVIEW_URL.format(league=league, type=category))
        for line in overview["lines"]:
            rates[line["id"]] = line["primaryValue"]
    rates.setdefault("chaos", 1.0)
    return rates


def save_league_rates(league: str, rates: dict[str, float]) -> Path:
    """Persist a fetched league's rates to disk, same file layout
    `scripts/fetch_currency.py` already writes — so a live on-demand fetch
    (see `main.py`'s `get_rates_for_league`) is cached across server
    restarts too, not just in memory."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    dest = DATA_DIR / f"{league}.json"
    dest.write_text(json.dumps(rates, indent=2, sort_keys=True))
    return dest

# poe.ninja's slug for essences/fossils is just the slugified full display
# name (verified: "Deafening Essence of Greed" -> "deafening-essence-of-
# greed", "Bound Fossil" -> "bound-fossil"). The handful of "basic"
# currencies below use an irregular abbreviation instead (drops "Orb" or
# reshapes the name), so they need an explicit override.
REPOE_ID_TO_SLUG: dict[str, str] = {
    "Metadata/Items/Currency/CurrencyRerollRare": "chaos",  # Chaos Orb
    "Metadata/Items/Currency/CurrencyAddModToRare": "exalted",  # Exalted Orb
    "Metadata/Items/Currency/CurrencyModValues": "divine",  # Divine Orb
    "Metadata/Items/Currency/CurrencyConvertToNormal": "scour",  # Orb of Scouring
    "Metadata/Items/Currency/CurrencyUpgradeMagicToRare": "regal",  # Regal Orb
    "Metadata/Items/Currency/CurrencyCorrupt": "vaal",  # Vaal Orb
    "Metadata/Items/Currency/CurrencyRerollMagic": "alt",  # Orb of Alteration
    "Metadata/Items/Currency/CurrencyAddModToMagic": "aug",  # Orb of Augmentation
    "Metadata/Items/Currency/CurrencyUpgradeRandomly": "chance",  # Orb of Chance
    "Metadata/Items/Currency/CurrencyRerollSocketLinks": "fusing",  # Orb of Fusing
    "Metadata/Items/Currency/CurrencyRerollSocketNumbers": "jewellers",  # Jeweller's Orb
    "Metadata/Items/Currency/CurrencyRerollSocketColours": "chrome",  # Chromatic Orb
    "Metadata/Items/Currency/CurrencyUpgradeToMagic": "transmute",  # Orb of Transmutation
    "Metadata/Items/Currency/CurrencyGemQuality": "gcp",  # Gemcutter's Prism
    "Metadata/Items/Currency/CurrencyRemoveMod": "annul",  # Orb of Annulment
    "Metadata/Items/Currency/CurrencyFlaskQuality": "bauble",  # Glassblower's Bauble
    "Metadata/Items/Currency/CurrencyInstillingOrb": "instilling-orb",  # Instilling Orb
    # The four Conqueror influence orbs. Needed EXPLICITLY because these
    # live under `Metadata/Items/AtlasExiles/`, not `Metadata/Items/Currency/`,
    # and `build_currency_names` only walks the latter -- so without these
    # `price_repoe_id` returns None for them and any step that applies one
    # lands silently unpriced. (Shaper's and Elder's do sit under
    # `.../Currency/` and are picked up automatically, which is exactly why
    # the gap was easy to miss: two of the six worked.)
    "Metadata/Items/AtlasExiles/AddModToRareCrusader": "crusaders-exalted-orb",
    "Metadata/Items/AtlasExiles/AddModToRareRedeemer": "redeemers-exalted-orb",
    "Metadata/Items/AtlasExiles/AddModToRareHunter": "hunters-exalted-orb",
    "Metadata/Items/AtlasExiles/AddModToRareWarlord": "warlords-exalted-orb",
    # poe.ninja's slugs for these drop "Crystallised" from the display name.
    "Metadata/Items/Currency/HarvestSeedRed": "wild-lifeforce",  # Wild Crystallised Lifeforce
    "Metadata/Items/Currency/HarvestSeedGreen": "vivid-lifeforce",  # Vivid Crystallised Lifeforce
    "Metadata/Items/Currency/HarvestSeedBlue": "primal-lifeforce",  # Primal Crystallised Lifeforce
    "Metadata/Items/Currency/HarvestSeedBoss": "sacred-lifeforce",  # Sacred Crystallised Lifeforce
    # "Crystallised Rancour" — a later, 5th lifeforce type distinct from
    # the four above (confirmed live: NOT a synonym for any of them, and
    # its slug doesn't follow the "drop Crystallised" pattern the others
    # do either — it's themed after its own zone/league, not a color).
    "Metadata/Items/Currency/HarvestSeedFaridun": "sandswept-lifeforce",  # Crystallised Rancour
}

HARVEST_LIFEFORCE_WILD_ID = "Metadata/Items/Currency/HarvestSeedRed"
HARVEST_LIFEFORCE_VIVID_ID = "Metadata/Items/Currency/HarvestSeedGreen"
HARVEST_LIFEFORCE_PRIMAL_ID = "Metadata/Items/Currency/HarvestSeedBlue"
HARVEST_LIFEFORCE_SACRED_ID = "Metadata/Items/Currency/HarvestSeedBoss"
HARVEST_LIFEFORCE_CRYSTALLISED_ID = "Metadata/Items/Currency/HarvestSeedFaridun"

# Convenience aliases for archetype code — these are just the id keys above,
# named so archetypes don't have to spell out the raw metadata path.
# Resonators (1-4 sockets: Primitive/Potent/Powerful/Prime Chaotic
# Resonator) aren't under Metadata/Items/Currency/ like the ids above —
# they're Delve items — so build_currency_names() below needs to pull
# their names explicitly rather than via the generic Currency/ prefix
# scan. poe.ninja tracks them under its own "Resonator" category (see
# fetch_currency.py) with slugs matching slugify(name) directly, same as
# fossils/essences, so no REPOE_ID_TO_SLUG override is needed.
RESONATOR_ID_BY_SOCKETS: dict[int, str] = {
    1: "Metadata/Items/Delve/DelveSocketableCurrencyReroll1",  # Primitive Chaotic Resonator
    2: "Metadata/Items/Delve/DelveSocketableCurrencyReroll2",  # Potent Chaotic Resonator
    3: "Metadata/Items/Delve/DelveSocketableCurrencyReroll3",  # Powerful Chaotic Resonator
    4: "Metadata/Items/Delve/DelveSocketableCurrencyReroll4",  # Prime Chaotic Resonator
}

CHAOS_ORB_ID = "Metadata/Items/Currency/CurrencyRerollRare"
EXALTED_ORB_ID = "Metadata/Items/Currency/CurrencyAddModToRare"
SCOURING_ORB_ID = "Metadata/Items/Currency/CurrencyConvertToNormal"
DIVINE_ORB_ID = "Metadata/Items/Currency/CurrencyModValues"
ELDRITCH_CHAOS_ORB_ID = "Metadata/Items/Currency/CurrencyEldritchRerollRare"
ELDRITCH_EXALTED_ORB_ID = "Metadata/Items/Currency/CurrencyEldritchAddModToRare"
ELDRITCH_ANNULMENT_ORB_ID = "Metadata/Items/Currency/CurrencyEldritchRemoveMod"
ANNULMENT_ORB_ID = "Metadata/Items/Currency/CurrencyRemoveMod"
FRACTURING_ORB_ID = "Metadata/Items/Currency/CurrencyFractureRare"


# league -> (mtime of the snapshot it came from, parsed rates). Purely to
# avoid re-parsing the same JSON on every /api/plan call; keying on mtime
# means a refresh (or an out-of-band `scripts/fetch_currency.py` run)
# invalidates it on its own, with no separate expiry to keep in sync.
_rates_memo: dict[str, tuple[float, dict[str, float]]] = {}


def league_rates(league: str) -> dict[str, float]:
    """Chaos-equivalent rates for `league`, refetched from poe.ninja at
    most once every RATES_MAX_AGE_SECONDS and cached to disk in between.

    This is the only path the server should use. `fetch_league_rates` is
    the raw call underneath it, and going straight there bypasses the rate
    limit that keeps outbound traffic independent of user count.

    Prices move over hours, not minutes, so a snapshot up to a day old is
    a fine basis for a plan that will take longer than that to execute.
    On a failed refresh an existing snapshot is served however old it is:
    slightly wrong prices rank pipelines almost as well as current ones,
    and failing a whole plan over a pricing lookup helps nobody.
    """
    path = DATA_DIR / f"{league}.json"
    age = _file_age_seconds(path)
    fresh = age is not None and age < RATES_MAX_AGE_SECONDS
    if fresh or (age is not None and _refresh_blocked(league)):
        mtime = path.stat().st_mtime
        memo = _rates_memo.get(league)
        if memo is not None and memo[0] == mtime:
            return memo[1]
        rates = load_rates(league)
        _rates_memo[league] = (mtime, rates)
        return rates
    # Only a league poe.ninja actually lists is worth a fetch. `league`
    # arrives from the request body, and poe.ninja answers an unknown one
    # with an EMPTY overview rather than an error - so without this check
    # any string a client invents becomes four uncached outbound requests
    # (one per category) and gets saved as a snapshot holding nothing but
    # the `chaos: 1.0` that `fetch_league_rates` fills in itself. That
    # junk file then sits in DATA_DIR where `load_rates(None)` globs for
    # the server's startup default. An existing snapshot is still served
    # above whatever the current list says, so a league that has since
    # rolled over keeps working from disk.
    if league not in list_leagues():
        raise ValueError(f"unknown league: {league!r}")
    try:
        rates = fetch_league_rates(league)
    except Exception:
        _last_failure[league] = time.time()
        if age is None:
            raise
        return load_rates(league)
    # An all-but-empty response means poe.ninja has nothing for this
    # league yet. Saving it would cache that emptiness for a full day and
    # price every craft at zero, so treat it as a failed refresh.
    if len(rates) <= 1:
        _last_failure[league] = time.time()
        if age is None:
            raise ValueError(f"no currency data for league {league!r}")
        return load_rates(league)
    _last_failure.pop(league, None)
    dest = save_league_rates(league, rates)
    _rates_memo[league] = (dest.stat().st_mtime, rates)
    return rates


def slugify(name: str) -> str:
    s = name.lower().replace("'", "")
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def load_rates(league: str | None = None) -> dict[str, float]:
    if league is not None:
        path = DATA_DIR / f"{league}.json"
    else:
        files = sorted(DATA_DIR.glob("*.json"))
        if not files:
            raise FileNotFoundError(
                f"No currency data in {DATA_DIR} — run scripts/fetch_currency.py"
            )
        path = files[0]
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def build_currency_names(data: RepoeData) -> dict[str, str]:
    """RePoE currency id -> display name, from base items (basic
    currencies), essences, and fossils — whatever an archetype's cost map
    might reference."""
    names: dict[str, str] = {}
    for item_id, item in data.base_items.items():
        if item_id.startswith("Metadata/Items/Currency/"):
            name = item.get("name")
            if name:
                names[item_id] = name
    for essence_id, essence in data.essences.items():
        name = essence.get("name")
        if name:
            names[essence_id] = name
    for fossil_id, fossil in data.fossils.items():
        name = fossil.get("name")
        if name:
            names[fossil_id] = name
    for resonator_id in RESONATOR_ID_BY_SOCKETS.values():
        item = data.base_items.get(resonator_id)
        name = item.get("name") if item else None
        if name:
            names[resonator_id] = name
    return names


def price_repoe_id(
    rates: dict[str, float], currency_names: dict[str, str], repoe_id: str
) -> float | None:
    slug = REPOE_ID_TO_SLUG.get(repoe_id)
    if slug is None:
        name = currency_names.get(repoe_id)
        if name is None:
            return None
        slug = slugify(name)
    return rates.get(slug)


def cost_to_chaos(
    cost: dict[str, float], rates: dict[str, float], currency_names: dict[str, str]
) -> tuple[float, list[str]]:
    """cost: {repoe_currency_id: count}. Returns (total_chaos, unpriced_ids)."""
    total = 0.0
    unpriced: list[str] = []
    for repoe_id, count in cost.items():
        price = price_repoe_id(rates, currency_names, repoe_id)
        if price is None:
            unpriced.append(repoe_id)
            continue
        total += price * count
    return total, unpriced
