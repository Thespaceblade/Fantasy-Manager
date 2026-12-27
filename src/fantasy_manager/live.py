"""Tonight's games: how much of each is left, and what today's lineup can still add.

Used by the roadmap while games are in progress, so points already scored count once and
only the unplayed part of each game is projected.
"""
from datetime import datetime
import json
from urllib.request import Request, urlopen

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={day:%Y%m%d}"
GAME_SECONDS, QUARTER_SECONDS = 2880, 720
REAL_TIME_MS = 150 * 60_000     # a game takes about 2.5 hours; only used when the scoreboard is unavailable


def share_left(status):
    """Fraction of regulation still to play, from an ESPN scoreboard status."""
    state = status.get("type", {}).get("state")
    if state == "pre":
        return 1.0
    if state != "in":
        return 0.0          # final, postponed or canceled
    quarters_after = max(0, 4 - (status.get("period") or 1))
    return min(1.0, (quarters_after * QUARTER_SECONDS + (status.get("clock") or 0)) / GAME_SECONDS)


def fetch_shares(day, timeout=20):
    """{gameId: fraction left} for one calendar day, or {} if ESPN's public scoreboard cannot be read."""
    for _ in range(2):          # a read-only page that is sometimes slow: one more try
        try:
            with urlopen(Request(SCOREBOARD.format(day=day), headers={"accept": "application/json"}),
                         timeout=timeout) as r:
                return {int(e["id"]): share_left(e["status"]) for e in json.loads(r.read().decode()).get("events", [])}
        except (OSError, ValueError, KeyError):
            continue
    return {}


def game_share(game, shares, now):
    """Fraction of a scheduled game left, falling back to time since tip-off."""
    if game["id"] in shares:
        return shares[game["id"]]
    elapsed = now.timestamp() * 1000 - game["date"]
    return 1.0 if elapsed <= 0 else max(0.0, 1 - elapsed / REAL_TIME_MS)


def is_locked(games, shares, now):
    """A player locks at tip-off: the scheduled time has passed or the game is under way."""
    return any(g["date"] <= now.timestamp() * 1000 or game_share(g, shares, now) < 1 for g in games)


def split_lineup(ids, locked, slot_of, slots):
    """(locked starters, players who can still be moved, starting slots still open to them).

    Locked players stay where they are: a starter keeps his slot, and a benched player whose
    game has started cannot score for the team tonight.
    """
    free, starters, movable = list(slots), [], []
    for i in ids:
        if i not in locked:
            movable.append(i)
        elif slot_of.get(i) in free:
            free.remove(slot_of[i])
            starters.append(i)
    return starters, movable, free


def score_now(side, period):
    """(points before today, points today) for one side of ESPN's matchup."""
    today = (side.get("pointsByScoringPeriod") or {}).get(str(period), 0) or 0
    live = side.get("totalPointsLive")
    # totalPoints only moves once the day is final; totalPointsLive always includes today.
    return (live - today if live is not None else side.get("totalPoints", 0)), today
