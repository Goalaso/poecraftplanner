#!/usr/bin/env python3
"""Pull current-league currency exchange rates from poe.ninja.

Unlike the RePoE pull, this is dynamic data — re-run every few hours.
Writes chaos-equivalent rates for every currency line to
data/currency/<league>.json.

Thin CLI wrapper around app/currency.py, sharing one implementation with
the live server rather than keeping a second copy.

This is the deliberate FORCE refresh, so it calls the uncached
fetch_leagues()/fetch_league_rates() directly. The server itself goes
through league_rates()/list_leagues() instead, which hold the same data
behind a TTL (a day for rates, a fortnight for the league list) so that
outbound poe.ninja traffic stays independent of how many people are using
the site.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.currency import fetch_league_rates, fetch_leagues, save_league_rates


def main() -> None:
    league = sys.argv[1] if len(sys.argv) > 1 else fetch_leagues()[0]
    print(f"League: {league}")

    rates = fetch_league_rates(league)
    print(f"  {len(rates)} currency lines")

    dest = save_league_rates(league, rates)
    print(f"Wrote {len(rates)} currency rates -> {dest}")


if __name__ == "__main__":
    main()
