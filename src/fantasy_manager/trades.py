"""Trade finder and evaluator: what a trade does to both teams' lineups for the rest of the season.

A trade is not the sum of averages. This module measures, for each side:

* **Long-run value per game.** The per-game model with settings tuned for the next several weeks
  rather than the next game. On 2026-27 data (927 player-windows, each at least 8 games) it missed a
  player's later average by 3.9 points a game, against 4.3 for the season average and 5.5 for the last
  five games. Players on hot streaks averaged about 7 points a game less than their last five.
* **Minutes.** Value is points per minute x expected minutes, so a role change shows up; `--min-minutes`
  filters on it, and big recent changes are flagged.
* **Games.** The real NBA schedule left, how often the player has been available, and ESPN's estimated
  return date if injured.
* **Team needs.** Every remaining day's best legal lineup, before and after. A fourth center who would
  sit on the bench adds little; a guard who fills an empty slot adds a lot.
* **Roster spots.** Giving two for one opens a spot, filled with the best free agent left. Getting two
  for one costs the least useful player. A trade gets no credit for an upgrade you could have made
  without it: gains are measured against your roster after the same number of free pickups.
* **How it looks to them.** Managers judge by season average, recent form, preseason rank and name. The
  "looks" score blends those. It is a rule of thumb, not calibrated on accepted trades.
* **Risk.** The chance you come out ahead, from how far these estimates, and players' health, have
  missed in the past.

Reading and scoring never contact other managers. Only `Manager.propose_trade(apply=True)` does.
"""
from datetime import date, timedelta
from itertools import combinations
import math

LONG_RUN = {"decay": 0.95, "rate_prior_minutes": 150.0, "minutes_prior_games": 3.0}
VALUE_SD = 5.2              # points per game a long-run estimate typically misses by (one player)
# Share of games played, shrunk hard toward typical: past absences only weakly predict later ones. In the
# same data healthy rotation players went on to play 85% of games (77% if they had missed a lot before,
# 87% if they rarely had), and any one player's share missed that by about 0.20.
AVAILABILITY_PRIOR = (0.85, 40)   # (rate, pseudo-games)
AVAILABILITY_SD = 0.20
LOOKS = {"season": 0.40, "recent": 0.25, "preseason": 0.35}
MINUTES_SHIFT = 4.0         # last-5 minutes this far from the season average is a role change worth a flag
RETURN_WINDOW = 30          # flag a high-minutes NBA teammate due back within this many days
MAX_SIDE = 3
SHORTLIST = 160             # trades scored in full, after a quick screen

# gain: your lineup points per week; chance: of coming out ahead; looks: points per game the other
# manager appears to gain (negative: they appear to lose); theirs: their real lineup points per week.
MODES = {
    "balanced": {"gain": (0.0, 15.0), "chance": 0.45, "looks": -2.0, "theirs": -5.0,
                 "about": "helps both teams; the easiest to get accepted"},
    "plus": {"gain": (6.0, 30.0), "chance": 0.60, "looks": -3.0, "theirs": -20.0,
             "about": "clearly better for you, still looks reasonable"},
    "plusplus": {"gain": (15.0, None), "chance": 0.80, "looks": -8.0, "theirs": None,
                 "about": "lopsided in your favor; most will be turned down"},
}
ALIASES = {"even": "balanced", "=": "balanced", "+": "plus", "++": "plusplus", "lopsided": "plusplus"}


def mode_name(name):
    name = ALIASES.get(name, name)
    if name not in MODES:
        raise ValueError("Mode must be balanced, plus (+) or plusplus (++)")
    return name


# ---------- lineups ----------

def best_lineup(players, slots):
    """Highest total from (value, eligible slots) pairs, one player per slot.

    Taking players best first and keeping each one that still fits (moving others between slots if
    needed) is optimal for this kind of assignment, and far faster than trying every combination.
    """
    holder, total = {}, 0.0

    def place(i, seen):
        for s, slot in enumerate(slots):
            if slot in ranked[i][1] and s not in seen:
                seen.add(s)
                if s not in holder or place(holder[s], seen):
                    holder[s] = i
                    return True
        return False

    ranked = sorted(players, key=lambda p: -p[0])
    for i, (value, _) in enumerate(ranked):
        if value > 0 and place(i, set()):
            total += value
    return total


class Book:
    """Everything needed to score a roster: {id: info} and the days left.

    info: name, value (expected points per game played), play (share of games played), days (set of
    periods with a game he can play), slots, plus display fields.
    """

    def __init__(self, players, days, slots, roster_limit, fillers=()):
        self.players, self.days, self.slots = players, list(days), slots
        self.roster_limit = roster_limit
        self.fillers = list(fillers)          # free agents, best first
        self.weeks = max(len(self.days) / 7, 1 / 7)
        self.cache = {}

    def points(self, ids):
        """Lineup points per week over the days left."""
        key = frozenset(ids)
        if key not in self.cache:
            total = 0.0
            for d in self.days:
                total += best_lineup([(p["value"] * p["play"], p["slots"]) for p in map(self.players.get, key)
                                      if p and d in p["days"]], self.slots)
            self.cache[key] = total / self.weeks
        return self.cache[key]

    def worth(self, pid):
        """Points per week if he always started: the quick screen."""
        p = self.players[pid]
        return p["value"] * p["play"] * len(p["days"] & set(self.days)) / self.weeks

    def without_trading(self, ids, swaps):
        """Points per week after up to `swaps` free pickups, each replacing the least useful player."""
        ids = set(ids)
        for f in [f for f in self.fillers if f not in ids][:swaps]:
            cut = max(sorted(ids, key=self.worth)[:3], key=lambda i: self.points(ids - {i}))
            swapped = (ids - {cut}) | {f}
            if self.points(swapped) <= self.points(ids):
                break
            ids = swapped
        return self.points(ids)

    def spread(self, pid):
        """How far off this player's weekly points could be: his level, and his health."""
        p = self.players[pid]
        games = len(p["days"] & set(self.days)) / self.weeks
        spare = self.players[self.fillers[0]]["value"] if self.fillers else 0.0
        level = VALUE_SD * games * p["play"]
        health = AVAILABILITY_SD * games * max(p["value"] - spare, 5.0)   # a pickup covers part of an absence
        return math.hypot(level, health)

    def settle(self, ids, active, protect=()):
        """Bring a post-trade roster back to `active` players: fill open spots, or drop the least useful.

        Players on IR when the trade is made stay there and don't count. Returns (ids, added, dropped).
        """
        ids, added, dropped = set(ids), [], []
        while len(ids) < active and len(added) < len(self.fillers):
            pid = next((f for f in self.fillers if f not in ids), None)
            if pid is None:
                break
            ids.add(pid)
            added.append(pid)
        while len(ids) > active:
            choices = sorted((i for i in ids if i not in protect), key=self.worth)[:3] or sorted(ids, key=self.worth)[:1]
            cut = max(choices, key=lambda i: self.points(ids - {i}))
            ids.discard(cut)
            dropped.append(cut)
        return ids, added, dropped


# ---------- scoring one trade ----------

def looks(info):
    """How good a player appears to another manager, in points per game."""
    parts = [(w, info.get(k)) for k, w in LOOKS.items() if info.get(k)]
    return sum(w * v for w, v in parts) / sum(w for w, _ in parts) if parts else 0.0


def win_chance(gain, spreads):
    """Chance the real gain is above zero. spreads: Book.spread of each player who changes hands."""
    sd = math.hypot(*spreads)
    if sd <= 0:
        return 1.0 if gain > 0 else 0.0
    return 0.5 * (1 + math.erf(gain / sd / math.sqrt(2)))


def score_trade(book, me, them, give, get, drop=()):
    """me / them: {"active": set, "ir": set}. Points per week for both sides, risk and appearance.

    drop: players you choose to cut; otherwise the least useful one goes if the trade overfills you."""
    def side(team, out, into, cuts=()):
        active = team["active"] | team["ir"]
        limit = min(len(team["active"]), book.roster_limit)
        kept_ir = team["ir"] - set(out)
        roster, added, dropped = book.settle((team["active"] - set(out) - set(cuts)) | set(into), limit, protect=set(into))
        dropped = [*cuts, *dropped]
        return book.points(roster | kept_ir) - book.without_trading(active, len(added)), added, dropped

    mine, added, dropped = side(me, give, get, drop)
    theirs, _, their_drops = side(them, get, give)
    # A 2-for-1 looks better than it is: people count the bodies, so the extra one counts at half.
    ranked = lambda ids: sorted((looks(book.players[i]) for i in ids), reverse=True)
    out, into = ranked(give), ranked(get)
    n = min(len(out), len(into))
    extra = 0.5 * 0.5 * (sum(out[n:]) - sum(into[n:]))
    return {"give": list(give), "get": list(get), "gain": mine, "theirs": theirs,
            "chance": win_chance(mine, [book.spread(i) for i in [*give, *get, *dropped]]),
            "looks": sum(out[:n]) - sum(into[:n]) + extra,
            "added": added, "dropped": dropped, "theirDrops": their_drops}


def fits(trade, mode, min_chance=None):
    rule = MODES[mode]
    low, high = rule["gain"]
    return (trade["gain"] >= low and (high is None or trade["gain"] <= high)
            and trade["chance"] >= (rule["chance"] if min_chance is None else min_chance)
            and trade["looks"] >= rule["looks"]
            and (rule["theirs"] is None or trade["theirs"] >= rule["theirs"]))


def odds(trade):
    """Plain-word guess at a yes. A rule of thumb from appearance and their real gain."""
    signal = trade["looks"] + trade["theirs"] / 10
    return "fair chance" if signal >= 2 else "possible" if signal >= -2 else "long shot"


def rank_key(trade, mode):
    if mode == "balanced":                     # best for both
        return -(min(trade["gain"], trade["theirs"]) + trade["looks"])
    if mode == "plus":                         # weigh getting a yes as much as the gain
        return -(trade["gain"] + 4.0 * min(trade["looks"], 3.0) + min(trade["theirs"], 0.0))
    return -(trade["gain"] + 2.0 * min(trade["looks"], 3.0) + 0.3 * min(trade["theirs"], 0.0))


def find(book, me, teams, mode="plusplus", *, give=(), get=(), keep=(), max_give=2, max_get=2,
         min_chance=None, position=None, min_minutes=0, allow_injured=False, top=5, per_player=2, per_team=2):
    """Best trades with the given teams. teams: {teamId: {"active", "ir"}}. Read-only.

    give / get: players every offer must include. keep: never offered. position: at least one incoming
    player must be eligible there. per_player / per_team: most offers listed with the same player or team.
    """
    if not (1 <= max_give <= MAX_SIDE and 1 <= max_get <= MAX_SIDE):
        raise ValueError(f"Trades can have 1 to {MAX_SIDE} players on each side")
    give, get, keep = set(give), set(get), set(keep)
    p = book.players
    outgoing = [i for i in me["active"] | me["ir"] if i in p and i not in keep]
    results = []
    filler = book.worth(book.fillers[0]) if book.fillers else 0.0
    bundles = lambda ids, most, must: [c for n in range(max(1, len(must)), most + 1)
                                       for c in combinations(sorted(ids), n) if must <= set(c)]
    outs = bundles(outgoing, max_give, give)
    screened = []
    for tid, them in teams.items():
        if get and not get <= (them["active"] | them["ir"]):
            continue
        incoming = [i for i in them["active"] | them["ir"] if i in p and (i in get or (
            p[i]["minutes"] >= min_minutes and (allow_injured or not p[i]["out"])))]
        for into in bundles(incoming, max_get, get):
            if position is not None and not any(position in p[i]["slots"] for i in into):
                continue
            for out in outs:
                rough = (sum(map(book.worth, into)) - sum(map(book.worth, out))
                         + filler * (len(out) - len(into)))
                shown = sum(looks(p[i]) for i in out) - sum(looks(p[i]) for i in into)
                if rough < -20 or shown < -25:
                    continue
                target = -abs(rough - 5) if mode == "balanced" else rough
                screened.append((target + 2.0 * min(shown, 5.0), tid, out, into))
    screened.sort(key=lambda r: -r[0])
    seen = {}
    for _, tid, out, into in screened:         # keep the shortlist spread across teams
        if seen.get(tid, 0) >= SHORTLIST // max(1, min(len(teams), 4)):
            continue
        seen[tid] = seen.get(tid, 0) + 1
        t = score_trade(book, me, teams[tid], out, into)
        if fits(t, mode, min_chance):
            results.append({**t, "team": tid})
    results.sort(key=lambda t: rank_key(t, mode))
    chosen, used, by_team = [], {}, {}
    if len(teams) == 1:
        per_team = top
    forced = give | get
    for t in results:
        people = [i for i in t["give"] + t["get"] if i not in forced]
        if by_team.get(t["team"], 0) >= per_team or any(used.get(i, 0) >= per_player for i in people):
            continue
        # Skip a bigger version of an offer already listed unless it adds something real.
        if any(set(c["get"]) == set(t["get"]) and set(c["give"]) < set(t["give"]) and t["gain"] < c["gain"] + 5
               for c in chosen):
            continue
        for i in people:
            used[i] = used.get(i, 0) + 1
        by_team[t["team"]] = by_team.get(t["team"], 0) + 1
        chosen.append(t)
        if len(chosen) == top:
            break
    return chosen


# ---------- gathering ----------

def horizon_days(snapshot, calendar, horizon):
    """Scoring periods to score: the rest of the season, only the playoffs, or the next N weeks."""
    current, final = snapshot["scoringPeriodId"], snapshot["status"]["finalScoringPeriod"]
    days = list(range(current + 1, final + 1))       # a trade has a review period; today never counts
    if horizon == "season":
        return days
    if horizon == "playoffs":
        from .manager import period_days
        regular = snapshot["settings"]["scheduleSettings"].get("matchupPeriodCount")
        if not regular:
            raise ValueError("ESPN did not say when this league's playoffs start")
        last = 0
        for d in days:
            mp = next((int(k) for k, group in snapshot["settings"]["scheduleSettings"]["matchupPeriods"].items()
                       if d in _group_days(snapshot, calendar, group)), None)
            if mp is not None and mp <= regular:
                last = d
        return [d for d in days if d > last]
    weeks = int(horizon)
    if weeks < 1:
        raise ValueError("Horizon must be season, playoffs or a number of weeks")
    return days[:weeks * 7]


def _group_days(snapshot, calendar, group):
    settings = snapshot["settings"]["scheduleSettings"]
    segment = next(s for s in calendar["segments"] if s["id"] == snapshot.get("segmentId", 0))
    kind = next(t for t in segment["periodTypes"] if t["id"] == settings["periodTypeId"])
    periods = {p["id"]: p for p in kind["periods"]}
    return {d for pid in group for d in range(periods[int(pid)]["scoringPeriodStart"],
                                              periods[int(pid)]["scoringPeriodEnd"] + 1)}


def describe_player(player, rows, prior, team_days, season, current, days, back):
    """The numbers used for one player. back: first period he can play, or None if unknown."""
    from .pergame import Params, predict
    from .stash import stat_avg
    model = predict(rows, prior, current, Params(use_availability=False, **LONG_RUN))
    if model is None:
        return None
    first = rows[0]["period"] if rows else current
    past = [d for d in team_days if first <= d < current]
    rate, weight = AVAILABILITY_PRIOR
    play = (len(rows) + rate * weight) / (max(len(past), len(rows)) + weight)
    mean = lambda key, r: sum(x[key] for x in r) / len(r) if r else None
    last5 = rows[-5:]
    return {"id": player["id"], "name": player["fullName"], "nba": player.get("proTeamId"),
            "value": model["points"], "minutes": model["minutes"], "play": min(play, 1.0),
            "days": {d for d in team_days if d in days and back is not None and d >= back},
            "slots": set(player["eligibleSlots"]), "status": player.get("injuryStatus"),
            "out": player.get("injuryStatus") not in ("ACTIVE", None, "DAY_TO_DAY"),
            "season": mean("points", rows), "gamesPlayed": len(rows),
            "last5": mean("points", last5), "last5Minutes": mean("minutes", last5),
            "seasonMinutes": mean("minutes", rows),
            "recent": stat_avg(player, f"02{season}")[0] or mean("points", rows[-7:]),
            "preseason": prior[0] * prior[1] if prior else None}


def gather(client, config, horizon="season", now=None):
    """Read the league once and return (book, teams, names, snapshot, returns)."""
    from datetime import datetime
    from .pergame import fetch_players, game_logs, preseason, team_game_periods
    from .roadmap import ET, in_parallel, period_date
    from .stash import fetch_injury
    snap, schedule, calendar = client.read("leagueSnapshot"), client.read("nbaSchedule"), client.read("seasonCalendar")
    season, current = config["season"], snap["scoringPeriodId"]
    settings = snap["settings"]
    if settings["scoringSettings"].get("scoringType") not in (None, "H2H_POINTS", "TOTAL_POINTS"):
        raise ValueError("Trade values need a points league")
    rules = settings["scoringSettings"]["scoringItems"]
    counts = {int(k): n for k, n in settings["rosterSettings"]["lineupSlotCounts"].items()}
    slots = [k for k, n in counts.items() if k < 12 for _ in range(n)]
    teams = {t["id"]: {"active": {e["playerId"] for e in t["roster"]["entries"] if e["lineupSlotId"] != 13},
                       "ir": {e["playerId"] for e in t["roster"]["entries"] if e["lineupSlotId"] == 13}}
             for t in snap["teams"]}
    rostered = set().union(*(t["active"] | t["ir"] for t in teams.values()))
    pool = fetch_players(season, current, rostered, limit=300)
    logs = {i: [r for r in rows if r["period"] < current] for i, rows in game_logs(pool, season, rules).items()}
    team_days = team_game_periods(schedule)
    days = set(horizon_days(snap, calendar, horizon))
    today = period_date(current, schedule, (now or datetime.now(ET)).date())

    def injury(pid):
        try:
            return fetch_injury(season, pid)
        except OSError:
            return None
    hurt = [p["id"] for p in pool if p["id"] in rostered and p.get("injuryStatus") not in ("ACTIVE", None, "DAY_TO_DAY")]
    injuries = in_parallel(injury, hurt)
    returns = {i: (r or {}).get("returnDate", "")[:10] or None if r and r.get("returnDate") else None
               for i, r in injuries.items()}
    players = {}
    for p in pool:
        back = current
        if p.get("injuryStatus") not in ("ACTIVE", None, "DAY_TO_DAY"):
            when = returns.get(p["id"])
            back = max(current, current + (date.fromisoformat(when) - today).days) if when else None
        info = describe_player(p, logs.get(p["id"], []), preseason(p, season, rules),
                               team_days.get(p["proTeamId"], []), season, current, days, back)
        if info:
            players[p["id"]] = {**info, "returns": returns.get(p["id"]), "games": len(info["days"])}
    capacity = sum(n for k, n in counts.items() if k < 13)
    snap["today"] = today.isoformat()
    book = Book(players, sorted(days), slots, capacity)
    free = [i for i in players if i not in rostered and not players[i]["out"] and players[i]["gamesPlayed"] >= 8]
    book.fillers = sorted(free, key=book.worth, reverse=True)[:6]
    names = {t["id"]: t.get("name") or str(t["id"]) for t in snap["teams"]}
    return book, teams, names, snap


def warnings(book, trade, snap):
    """Things the numbers can't fully capture, in plain words."""
    notes, p = [], book.players
    for i, side in [(i, "give") for i in trade["give"]] + [(i, "get") for i in trade["get"]]:
        x = p[i]
        if x["out"]:
            notes.append(f"{x['name']} is out" + (f", estimated back {x['returns']}" if x["returns"] else " with no return date, so he counts as zero"))
        elif x["status"] == "DAY_TO_DAY":
            notes.append(f"{x['name']} is day-to-day")
        if x["last5Minutes"] and x["seasonMinutes"] and abs(x["last5Minutes"] - x["seasonMinutes"]) >= MINUTES_SHIFT:
            notes.append(f"{x['name']}'s minutes are {'up' if x['last5Minutes'] > x['seasonMinutes'] else 'down'}: "
                         f"{x['last5Minutes']:.0f} over the last 5 against {x['seasonMinutes']:.0f} for the season")
        if side == "get" and x["gamesPlayed"] < 15:
            notes.append(f"{x['name']} has played only {x['gamesPlayed']} games, so his value is less certain")
        soon = (date.fromisoformat(snap["today"]) + timedelta(days=RETURN_WINDOW)).isoformat()
        mates = [m for m in p.values() if m["nba"] == x["nba"] and m["id"] != i and m["out"] and m["returns"]
                 and m["returns"] <= soon and m["minutes"] >= 25]
        for m in mates[:2]:
            notes.append(f"{m['name']} is due back {m['returns']} on the same NBA team, which could cut "
                         f"{x['name']}'s role" + (" (a reason to sell now)" if side == "give" else ""))
    if trade["dropped"]:
        notes.append("You would have to drop " + ", ".join(p[i]["name"] for i in trade["dropped"]))
    if trade["theirDrops"]:
        notes.append("They would have to drop someone (probably " + ", ".join(p[i]["name"] for i in trade["theirDrops"]) + ")")
    if trade["gain"] >= 25 and trade["theirs"] < -10:
        notes.append("Lopsided enough that other managers may vote to veto it"
                     if (snap["settings"].get("tradeSettings") or {}).get("vetoVotesRequired") else "Very lopsided")
    return notes


def draft_message(book, trade):
    """A short, truthful note to send with the offer. It only states facts that favor the offer."""
    p = book.players
    names = lambda ids: " and ".join(p[i]["name"] for i in ids)
    text = f"{names(trade['give'])} for {names(trade['get'])}?"
    best = max(trade["give"], key=lambda i: (p[i]["last5"] or 0))
    if p[best]["last5"] and p[best]["season"] and p[best]["last5"] >= p[best]["season"] + 3:
        text += f" {p[best]['name']} is averaging {p[best]['last5']:.0f} over his last five."
    elif p[best]["season"]:
        text += f" {p[best]['name']} is at {p[best]['season']:.0f} a game this season."
    if any(p[i]["out"] for i in trade["get"]) and not any(p[i]["out"] for i in trade["give"]):
        text += " You'd get someone who can play right now."
    elif len(trade["give"]) > len(trade["get"]):
        text += f" That's {len(trade['give'])} players for {len(trade['get'])}."
    return text


def row(book, trade, names, snap):
    r1 = lambda v: None if v is None else round(v, 1)
    person = lambda i: {"id": i, **{k: r1(book.players[i][k]) for k in
                        ("value", "season", "last5", "preseason", "minutes")},
                        "name": book.players[i]["name"], "games": book.players[i]["games"],
                        "availability": round(book.players[i]["play"], 2), "status": book.players[i]["status"]}
    return {"team": names[trade["team"]], "teamId": trade["team"],
            "give": [person(i) for i in trade["give"]], "get": [person(i) for i in trade["get"]],
            "yourGainPerWeek": r1(trade["gain"]), "theirGainPerWeek": r1(trade["theirs"]),
            "chanceYouComeOutAhead": round(trade["chance"], 2), "looksToThemPerGame": r1(trade["looks"]),
            "odds": odds(trade), "fillsSpotWith": [book.players[i]["name"] for i in trade["added"]],
            "warnings": warnings(book, trade, snap), "message": draft_message(book, trade)}


def free_upgrades(book, team, keep=(), top=3, least=5.0):
    """Pickups that improve the roster for the long run without a trade, best first."""
    ids, rows = team["active"] | team["ir"], []
    drops = sorted((i for i in team["active"] if i in book.players and i not in keep), key=book.worth)[:4]
    for f in book.fillers:
        cut = max(drops, key=lambda i: book.points((ids - {i}) | {f}), default=None)
        gain = book.points((ids - {cut}) | {f}) - book.points(ids) if cut else 0
        if gain >= least:
            rows.append({"add": book.players[f]["name"], "addId": f, "drop": book.players[cut]["name"], "dropId": cut,
                         "gainPerWeek": round(gain, 1), "addValue": round(book.players[f]["value"], 1),
                         "dropValue": round(book.players[cut]["value"], 1)})
    return sorted(rows, key=lambda r: -r["gainPerWeek"])[:top]


def resolve(book, ids, wanted):
    """Player IDs from IDs or names. Names must match exactly one player in `ids`."""
    found = []
    for w in wanted or ():
        if str(w).isdigit():
            hits = [i for i in ids if i == int(w)]
        else:
            hits = [i for i in ids if i in book.players and str(w).lower() in book.players[i]["name"].lower()]
            exact = [i for i in hits if book.players[i]["name"].lower() == str(w).lower()]
            hits = exact or hits
        if len(hits) != 1:
            raise ValueError(f"{w!r} matches {'no player' if not hits else 'more than one player'} there; use the full name or ID")
        found.append(hits[0])
    return found


def resolve_team(names, wanted, me):
    hits = [i for i, n in names.items() if i != me and (str(i) == str(wanted) or str(wanted).lower() in n.lower())]
    if len(hits) != 1:
        raise ValueError(f"Team {wanted!r} matches {'none' if not hits else 'more than one'} of the other teams")
    return hits[0]


def deadline_passed(snap, now_ms):
    end = (snap["settings"].get("tradeSettings") or {}).get("deadlineDate")
    return bool(end and now_ms > end)


def search(client, config, *, mode="plusplus", to=(), give=(), get=(), keep=(), horizon="season", max_give=2,
           max_get=2, min_chance=None, min_minutes=0, position=None, allow_injured=False, min_losses=0, top=5):
    mode = mode_name(mode)
    book, teams, names, snap = gather(client, config, horizon)
    me = config["teamId"]
    others = [resolve_team(names, t, me) for t in to] or [t for t in teams if t != me]
    losses = {t["id"]: ((t.get("record") or {}).get("overall") or {}).get("losses", 0) for t in snap["teams"]}
    chosen = {t: teams[t] for t in others if losses[t] >= min_losses}
    mine = teams[me]["active"] | teams[me]["ir"]
    theirs = set().union(*(t["active"] | t["ir"] for t in chosen.values())) if chosen else set()
    slot = POSITIONS.get(position.upper()) if position else None
    if position and slot is None:
        raise ValueError("Position must be one of " + ", ".join(POSITIONS))
    kept = resolve(book, mine, keep)
    offers = find(book, teams[me], chosen, mode, give=resolve(book, mine, give), get=resolve(book, theirs, get),
                  keep=kept, max_give=max_give, max_get=max_get, min_chance=min_chance,
                  position=slot, min_minutes=min_minutes, allow_injured=allow_injured, top=top)
    return {"mode": mode, "about": MODES[mode]["about"], "horizon": horizon, "daysScored": len(book.days),
            "offers": [row(book, t, names, snap) for t in offers],
            "freeUpgrades": free_upgrades(book, teams[me], kept),
            "note": "Read-only; nothing was sent. The odds of a yes are a rule of thumb. "
                    "Re-run before sending: injuries change values."}


def evaluate(client, config, *, to, give, get, horizon="season", drop=()):
    """Score one specific trade, whether you are sending it or were offered it."""
    book, teams, names, snap = gather(client, config, horizon)
    me, them = config["teamId"], resolve_team(names, to, config["teamId"])
    out = resolve(book, teams[me]["active"] | teams[me]["ir"], give)
    into = resolve(book, teams[them]["active"] | teams[them]["ir"], get)
    if not (1 <= len(out) <= MAX_SIDE and 1 <= len(into) <= MAX_SIDE):
        raise ValueError(f"Trades can have 1 to {MAX_SIDE} players on each side")
    trade = {**score_trade(book, teams[me], teams[them], out, into, resolve(book, teams[me]["active"], drop)), "team": them}
    grade = next((m for m in ("plusplus", "plus", "balanced") if fits(trade, m)), None)
    verdict = ("strongly in your favor" if trade["gain"] >= 15 and trade["chance"] >= 0.8 else
               "in your favor" if trade["gain"] >= 5 else "about even" if trade["gain"] > -5 else "against you")
    return {**row(book, trade, names, snap), "verdict": verdict, "meetsMode": grade, "horizon": horizon,
            "dropIds": trade["dropped"]}


POSITIONS = {"PG": 0, "SG": 1, "SF": 2, "PF": 3, "C": 4, "G": 5, "F": 6}


def markdown(report):
    offers = report.get("offers", [report] if "give" in report else [])
    lines = [f"# Trades ({report['mode']}: {report['about']})" if "mode" in report else f"# Trade check: {report['verdict']}", ""]
    if not offers:
        lines += ["No trade met these settings. Try a softer mode, or allow more players.", ""]
    n = lambda v: "-" if v is None else f"{v:.0f}"
    for k, o in enumerate(offers, 1):
        lines += [f"## {k}. {o['team']}: {' + '.join(p['name'] for p in o['give'])} for {' + '.join(p['name'] for p in o['get'])}", "",
                  f"You {o['yourGainPerWeek']:+.0f} points a week, them {o['theirGainPerWeek']:+.0f}. "
                  f"{o['chanceYouComeOutAhead']:.0%} chance you come out ahead. Getting a yes: {o['odds']}.", "",
                  "| | Player | Long-run | Season | Last 5 | Preseason | Minutes | Games left |", "|---|---|---|---|---|---|---|---|"]
        lines += [f"| {side} | {p['name']} | {n(p['value'])} | {n(p['season'])} | {n(p['last5'])} | {n(p['preseason'])} | {n(p['minutes'])} | {p['games']} |"
                  for side, people in (("Give", o["give"]), ("Get", o["get"])) for p in people]
        lines += [""] + ([f"Open spot filled by: {', '.join(o['fillsSpotWith'])}.", ""] if o["fillsSpotWith"] else [])
        lines += [f"- {w}" for w in o["warnings"]] + ["", f"> {o['message']}", ""]
    if report.get("freeUpgrades"):
        lines += ["## Free pickups to consider first", "", "Points a week over the same stretch, with no trade needed:", ""]
        lines += [f"- Add {u['add']} ({u['addValue']:.0f} a game long-run), drop {u['drop']} ({u['dropValue']:.0f}): "
                  f"{u['gainPerWeek']:+.0f}" for u in report["freeUpgrades"]] + [""]
    if report.get("note"):
        lines.append(f"_{report['note']}_")
    return "\n".join(lines) + "\n"
