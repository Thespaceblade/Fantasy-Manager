"""Weekly roadmap: one read-only report that plans the whole matchup and is re-run every day.

It pulls every source this tool can read, then plans pickups day by day:

* live score (during games, only the unplayed part of tonight is projected), days left, acquisitions left, open roster spots and IR (ESPN league API);
* each player's games per day and lock (tip-off) time (ESPN NBA schedule);
* projections for both teams from the per-game model, weighted by chance to play;
* injury status and ESPN's estimated return date, for both rosters and the top free agents;
* the latest ESPN news headline per player, flagged when it is under 48 hours old;
* hot and cold streaks: last-5-game points and minutes against the player's season;
* the opponent's recent adds, so we know whether they stream;
* a day-by-day pickup plan for every number of adds, from a beam search over the matchup.

Nothing here writes to ESPN. Every move it proposes still needs the user's approval and
the normal preview -> --apply -> readback path.

Rules the planner follows (from the user's playbook):
* at most one add per day;
* a player dropped this week is not re-added (he goes through waivers);
* players on IR who are due back this week rejoin on their return date and need a roster
  spot, which costs a drop but not an add;
* only "droppable" players are ever cut: those whose better of season and last-15-day
  average is within DROPPABLE_MARGIN of a typical streamer, plus streamers added this week;
* and a droppable player in good form is only swapped for someone at least about as good
  (no long-term downgrade: the add's better average must be within DOWNGRADE_MARGIN of
  the drop's), so a one-week stream never costs a player who is playing well;
* how many adds to use depends on the projected margin (see `recommended_adds`).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from itertools import combinations
import json
import math
import re
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROSTER_LIMIT = 13            # active players; IR does not count
# Spread per projected player-game, calibrated on real team-weeks (Dec 2026: 60 Thu-Sun windows of
# this league's rosters, weeks 3-8). Single-game noise is ~11, but games are not independent
# (injuries, minutes swings, blowouts), so a team's 4-day total missed by ~72 (sd), not the ~46
# that 11 per game implies. 17.5 per game reproduces the observed spread.
GAME_SD = 17.5
FREE_DROP_MARGIN = 3.0       # better of season/last-15 average this close to a streamer: cut for anyone
DROPPABLE_MARGIN = 5.5       # this close: cut only for an add who is about as good (no downgrade)
DOWNGRADE_MARGIN = 2.0       # "about as good": add's better average at most this much lower
HOT, COLD = 1.20, 0.80       # last-5 average vs season average
NEWS_URL = "https://site.api.espn.com/apis/fantasy/v2/games/fba/news/players?limit=6&playerId={pid}"
AVAILABILITY_WORDS = ("out", "questionable", "doubtful", "probable", "injur", "ankle", "knee", "hamstring",
                      "wrist", "sore", "illness", "rest", "suspend", "restriction", "return",
                      "won't play", "will play", "starting", "bench", "g league", "sidelined", "day-to-day")
BEAM = 40
SHORTLIST = 14               # free agents considered per day


# ---------- pure helpers (unit tested) ----------

def win_probability(margin, player_games):
    """Normal approximation: each remaining projected player-game adds GAME_SD of spread."""
    if player_games <= 0:
        return 1.0 if margin > 0 else 0.0 if margin < 0 else 0.5
    z = margin / (GAME_SD * math.sqrt(player_games))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def outlook(score_me, score_opp, mine_by_day, opp_by_day, player_games, scored_today=(0, 0)):
    """Plain "how am I doing" read: projected final, likely range, and the lead after each day.

    mine_by_day / opp_by_day: {period: projected points} for the days left. player_games: projected
    starts left on both sides, which sets the spread. The scores include tonight's points so far, so
    the first day's projection must be only what is left; scored_today (me, opponent) is added back
    to that day's row so it shows the whole day.
    """
    lead, days = score_me - score_opp, {}
    running = lead
    for i, d in enumerate(mine_by_day):
        running += mine_by_day[d] - opp_by_day[d]
        done = scored_today if i == 0 else (0, 0)
        days[d] = {"me": round(mine_by_day[d] + done[0]), "opponent": round(opp_by_day[d] + done[1]),
                   "leadAfter": round(running)}
    p = win_probability(running, player_games)
    spread = GAME_SD * math.sqrt(max(0, player_games))
    verdict = ("in great shape" if p >= 0.9 else "comfortably ahead" if p >= 0.75 else "slightly ahead" if p >= 0.55
               else "a toss-up" if p > 0.45 else "slightly behind" if p > 0.25 else "well behind")
    return {"verdict": verdict, "leadNow": round(lead), "finalMe": round(score_me + sum(mine_by_day.values())),
            "finalOpponent": round(score_opp + sum(opp_by_day.values())), "margin": round(running),
            "winProbability": round(p, 3), "likelyRange": [round(running - spread), round(running + spread)],
            "days": days}


def recommended_adds(margins, remaining, days_left=None):
    """How many adds to use, from {adds: projected margin}. Follows the user's playbook:

    * already +150 with no moves: use none;
    * +150 reachable while keeping 3 in reserve: the fewest adds that get there;
    * +100 or better while keeping 3: hold 3, take the fewest adds within 10 of that best;
    * ahead by 50+ while keeping 2: hold 2, same rule;
    * close or behind: use whatever it takes (fewest adds within 5 of the best margin).

    Adds expire at the end of the matchup and only one can be used per day, so a reserve
    larger than the days left to use it is wasted: with `days_left`, the reserve is capped
    at days_left - 2 (hold one for injuries until two days remain).
    """
    cap = 3 if days_left is None else max(0, days_left - 2)
    ks = sorted(k for k in margins if k <= remaining)
    if not ks:
        return 0
    if margins[ks[0]] >= 150:
        return ks[0]
    safe = [k for k in ks if margins[k] >= 150 and k <= remaining - min(3, cap)]
    if safe:
        return safe[0]
    for reserve, floor in ((min(3, cap), 100), (min(2, cap), 50)):
        allowed = [k for k in ks if k <= remaining - reserve]
        if allowed and max(margins[k] for k in allowed) >= floor:
            top = max(margins[k] for k in allowed)
            return next(k for k in allowed if margins[k] >= top - 10)
    best = max(margins[k] for k in ks)
    return next(k for k in ks if margins[k] >= best - 5)


def is_droppable(season_avg, recent_avg, streamer):
    """May be cut at all: better of season and last-15 average within DROPPABLE_MARGIN of a streamer."""
    best = max(season_avg or 0, recent_avg or 0)
    return best <= streamer + DROPPABLE_MARGIN


def streak(rows, n=5):
    """Last-n points/minutes vs season. rows: played games oldest first."""
    if len(rows) < n + 3:
        return None
    season = sum(r["points"] for r in rows) / len(rows)
    last = rows[-n:]
    recent = sum(r["points"] for r in last) / n
    mins_season = sum(r["minutes"] for r in rows) / len(rows)
    mins_recent = sum(r["minutes"] for r in last) / n
    ratio = recent / season if season > 0 else 1.0
    tag = "hot" if ratio >= HOT else "cold" if ratio <= COLD else None
    return {"season": round(season, 1), "last5": round(recent, 1), "minutesSeason": round(mins_season, 1),
            "minutesLast5": round(mins_recent, 1), "tag": tag}


def plan_moves(days, core, flex0, returning, candidates, day_value, max_adds, roster_limit=ROSTER_LIMIT,
               banned=frozenset(), allowed=None, no_add_days=frozenset(), locked=frozenset()):
    """Best pickup plan for each number of adds, by beam search.

    days: matchup periods in order. core: ids always on the roster (never dropped).
    flex0: droppable ids now. returning: {id: first period back} for IR players due back.
    candidates(d): free-agent ids worth adding on day d. day_value(roster_ids, d): lineup points.
    allowed(add, drop): optional guard; a swap it rejects is never planned.
    no_add_days: periods where today's one add is already used.
    locked: players whose game has started; they cannot be dropped on the first day.
    Returns {adds_used: {"points": total, "moves": [...]}} for 0..max_adds.
    A move is {"period", "add", "drop"} (drop None = open spot) and/or {"activate", "drop"}.
    """
    def cap(d):
        back = sum(1 for p, start in returning.items() if d >= start)
        return roster_limit - len(core) - back

    def roster(flex, d):
        return frozenset(core) | flex | {p for p, start in returning.items() if d >= start}

    beam = {(frozenset(flex0), 0): (0.0, (), frozenset(banned))}
    for d in days:
        nxt = {}
        for (flex, used), (score, hist, gone) in beam.items():
            options = [(flex, None)]
            if used < max_adds and d not in no_add_days:
                for p in candidates(d):
                    if p in flex or p in gone or p in core or p in returning:
                        continue
                    options.append((flex | {p}, (p, None)))   # trimmed below if no open spot
                    for y in flex:
                        if d == days[0] and y in locked:
                            continue
                        if allowed is None or allowed(p, y):
                            options.append(((flex - {y}) | {p}, (p, y)))
            for f, move in options:
                excess = len(f) - cap(d)
                if excess <= 0:
                    outcomes = [(f, ())]
                elif excess > 2:
                    continue  # more players than one add and one IR return can make room for
                else:
                    pickable = sorted(y for y in f if (not move or y != move[0]) and not (d == days[0] and y in locked))
                    outcomes = [(f - set(c), c) for c in combinations(pickable, excess)]
                for g, cut in outcomes:
                    cut = list(cut)
                    add_drop = move[1] if move else None
                    if move and add_drop is None and cut and len(f) - 1 >= cap(d - 1 if d > days[0] else d):
                        add_drop = cut.pop(0)          # no open spot: the add itself needs a drop
                        if allowed is not None and not allowed(move[0], add_drop):
                            continue
                    step = []
                    if move:
                        step.append({"period": d, "add": move[0], "drop": add_drop})
                    for y in cut:                      # room for a player back from IR
                        step.append({"period": d, "activate": True, "drop": y})
                    dropped = {s["drop"] for s in step if s.get("drop") is not None}
                    key = (g, used + (1 if move else 0))
                    total = score + day_value(roster(g, d), d)
                    if key not in nxt or total > nxt[key][0]:
                        nxt[key] = (total, hist + tuple(step), gone | dropped)
        # Keep the best states for every number of adds used, so each scenario survives.
        beam = {}
        for used in {k[1] for k in nxt}:
            group = sorted(((k, v) for k, v in nxt.items() if k[1] == used), key=lambda kv: -kv[1][0])
            beam.update(group[:BEAM])
    best = {}
    for (flex, used), (score, hist, _) in beam.items():
        if used not in best or score > best[used]["points"]:
            best[used] = {"points": round(score, 1), "moves": list(hist)}
    # Using more adds can never be worse than fewer: carry the best plan forward.
    out, prev = {}, None
    for k in range(0, max_adds + 1):
        cur = best.get(k)
        if prev and (not cur or prev["points"] >= cur["points"]):
            cur = prev
        if cur:
            out[k] = cur
            prev = cur
    return out


# ---------- network gathering ----------

def simulate_days(days, core, flex0, returning, day_value, moves):
    """Lineup points per day for a fixed list of moves (same format plan_moves returns)."""
    flex, out = set(flex0), {}
    for d in days:
        for m in moves:
            if m["period"] == d:
                if m.get("drop") is not None:
                    flex.discard(m["drop"])
                if m.get("add"):
                    flex.add(m["add"])
        out[d] = day_value(frozenset(core) | flex | {p for p, s in returning.items() if d >= s}, d)
    return out


def simulate(days, core, flex0, returning, day_value, moves):
    """Total lineup points for a fixed list of moves."""
    return sum(simulate_days(days, core, flex0, returning, day_value, moves).values())


def alternatives(days, core, flex0, returning, day_value, moves, candidates, top=3):
    """For each add in the plan: the best other adds for the same day and drop, and how far behind."""
    base = simulate(days, core, flex0, returning, day_value, moves)
    used = {m["add"] for m in moves if m.get("add")}
    out = {}
    for i, m in enumerate(moves):
        if not m.get("add"):
            continue
        rows = []
        for c in candidates(m["period"]):
            if c in used or c in core or c in flex0:
                continue
            # Swap the add, and have any later move that drops him drop the substitute instead.
            trial = [dict(x, add=c) if j == i else
                     dict(x, drop=c) if j > i and x.get("drop") == m["add"] else x
                     for j, x in enumerate(moves)]
            rows.append((round(simulate(days, core, flex0, returning, day_value, trial) - base, 1), c))
        out[i] = sorted(rows, reverse=True)[:top]
    return out


def in_parallel(fetch, ids, workers=8):
    """{id: fetch(id)} for small public reads, a few at a time."""
    ids = list(dict.fromkeys(ids))
    with ThreadPoolExecutor(workers) as pool:
        return dict(zip(ids, pool.map(fetch, ids)))


def fetch_news(pid, timeout=15):
    try:
        with urlopen(Request(NEWS_URL.format(pid=int(pid)), headers={"accept": "application/json"}),
                     timeout=timeout) as r:
            feed = json.loads(r.read().decode()).get("feed") or []
    except (OSError, ValueError):
        return None
    stories = [i for i in feed if i.get("type") != "Media" and "highlight" not in (i.get("headline") or "").lower()]
    if not stories:
        return None
    item = stories[0]
    return {"published": item.get("published"), "headline": item.get("headline"),
            "story": (item.get("story") or item.get("description") or "")[:400],
            "aboutAvailability": about_availability(item.get("headline", "") + " " + (item.get("story") or ""))}


def about_availability(text):
    t = text.lower()
    return any(re.search(r"\b" + re.escape(w), t) for w in AVAILABILITY_WORDS)


def tipoff(pro_team, period):
    games = pro_team.get("proGamesByScoringPeriod", {}).get(str(period)) or []
    return datetime.fromtimestamp(games[0]["date"] / 1000, ET).isoformat(timespec="minutes") if games else None


def period_date(period, schedule, fallback):
    """Calendar date (Eastern) of a scoring period, counted from the nearest scheduled game day.

    ESPN moves to the next period some hours after midnight, so the clock's date can be a day ahead.
    """
    starts = {}
    for team in schedule:
        for d, games in team.get("proGamesByScoringPeriod", {}).items():
            for g in games or []:
                starts[int(d)] = min(g["date"], starts.get(int(d), g["date"]))
    if not starts:
        return fallback
    near = min(starts, key=lambda d: abs(d - period))
    return datetime.fromtimestamp(starts[near] / 1000, ET).date() + timedelta(days=period - near)


def worthwhile_returns(returning, points):
    """Split {id: first day back} into (returns that help the projection, {id: day} left on IR for now)."""
    kept, waiting = dict(returning), {}
    for p in returning:
        without = {k: v for k, v in kept.items() if k != p}
        if points(without) > points(kept):
            waiting[p], kept = kept[p], without
    return kept, waiting


def look_ahead(adds, drops, next_value, this_value, allowed=None, top=5):
    """Rank one pickup made now for the next matchup: [{add, drop, nextWeek, thisWeek}].

    next_value / this_value(add, drop): lineup points for each matchup, with (None, None) as the
    baseline. Swaps that cost points this week are left out: this week comes first.
    """
    base_next, base_this = next_value(None, None), this_value(None, None)
    rows = []
    for a in adds:
        options = []
        for y in drops:
            if allowed is not None and not allowed(a, y):
                continue
            gain = next_value(a, y) - base_next
            if gain < 1:
                continue
            change = this_value(a, y) - base_this
            if change > -0.5:
                options.append({"add": a, "drop": y, "nextWeek": round(gain, 1), "thisWeek": round(change, 1)})
        if options:
            rows.append(max(options, key=lambda r: (r["nextWeek"], r["thisWeek"])))
    return sorted(rows, key=lambda r: (-r["nextWeek"], -r["thisWeek"]))[:top]


def build(client, config, now=None, next_week=False):
    """Gather everything and plan the rest of the matchup, or the whole next one. Read-only.

    next_week: both rosters as they stand now, a score of 0-0 and a full set of pickups.
    """
    from .live import fetch_shares, game_share, is_locked, score_now, split_lineup
    from .forecast import optimize, pergame_estimator
    from .manager import counters, matchup_limit, next_matchup_days, period_days
    from .pergame import Params, fetch_players, game_logs
    from .stash import fetch_injury, stat_avg, streamer_level
    from .transactions import fetch_topics, parse

    now = now or datetime.now(ET)
    season, me = config["season"], config["teamId"]
    snap, schedule, calendar = client.read("leagueSnapshot"), client.read("nbaSchedule"), client.read("seasonCalendar")
    pro = {t["id"]: t for t in schedule}
    current = snap["scoringPeriodId"]
    today = period_date(current, schedule, now.date())
    rules = snap["settings"]["scoringSettings"]["scoringItems"]
    slots = [int(k) for k, n in snap["settings"]["rosterSettings"]["lineupSlotCounts"].items()
             if int(k) < 12 for _ in range(n)]
    mp = snap["status"]["currentMatchupPeriod"] + (1 if next_week else 0)
    matchup = next((m for m in snap["schedule"] if m["matchupPeriodId"] == mp
                    and me in ((m.get("home") or {}).get("teamId"), (m.get("away") or {}).get("teamId"))), None)
    if matchup is None or not matchup.get("home") or not matchup.get("away"):
        raise ValueError("No opponent is scheduled for matchup " + str(mp))
    mine_side, opp_side = (matchup["home"], matchup["away"]) if matchup["home"]["teamId"] == me else \
        (matchup["away"], matchup["home"])
    opp_id = opp_side["teamId"]
    this_week = [d for d in period_days(snap, current, calendar) if d >= current]
    days = next_matchup_days(snap, calendar) if next_week else this_week
    if not days:
        raise ValueError("There is no next matchup to plan")
    team = lambda t: next(x for x in snap["teams"] if x["id"] == t)
    entries = {t: team(t)["roster"]["entries"] for t in (me, opp_id)}
    count = counters(snap, me, calendar, schedule)
    remaining = count.get("matchupRemaining")
    remaining = 7 if remaining is None else remaining
    adds_now, used = remaining, count.get("matchupUsed")
    if next_week:
        limit = matchup_limit(snap, days, schedule)
        remaining, used = (7 if limit < 0 else limit), 0

    fa_entries = [e for e in client.read("availablePlayers", scoringPeriodId=current)
                  if e.get("status") == "FREEAGENT"][:200]
    free_agents = [e["player"] for e in fa_entries]
    roster_players = [e["playerPoolEntry"]["player"] for t in (me, opp_id) for e in entries[t]]
    pool = fetch_players(season, current, [p["id"] for p in roster_players + free_agents], limit=0)
    by_id = {p["id"]: p for p in pool}
    logs = {i: [r for r in rows if r["period"] < current] for i, rows in game_logs(pool, season, rules).items()}
    all_days = sorted(set(this_week) | set(days))
    estimators = {d: pergame_estimator(pool, schedule, season, rules, d, current=current) for d in all_days}

    # Tonight: who is locked, how much of each game is left, and who is already on the floor.
    games_of = lambda p, d: pro.get(p["proTeamId"], {}).get("proGamesByScoringPeriod", {}).get(str(d)) or []
    shares = fetch_shares(today) if any(is_locked(games_of(p, current), {}, now) for p in pool) else {}
    locked = {p["id"] for p in pool if is_locked(games_of(p, current), shares, now)}
    slot_of = {e["playerId"]: e["lineupSlotId"] for t in (me, opp_id) for e in entries[t]}
    on_floor = {i for i, rows in game_logs(pool, season, rules).items() if any(r["period"] == current for r in rows)}
    sure = pergame_estimator(pool, schedule, season, rules, current, Params(use_availability=False), current)

    def injury(pid):
        try:
            return fetch_injury(season, pid)
        except OSError:
            return None

    injuries = in_parallel(injury, [p["id"] for p in roster_players + free_agents[:60]
                                    if p.get("injuryStatus") not in ("ACTIVE", None)])

    def back_on(p):
        """First period planned here that the player can play, or None."""
        status = p.get("injuryStatus")
        if status in ("ACTIVE", None, "DAY_TO_DAY"):
            return all_days[0]
        ret = (injuries.get(p["id"]) or {}).get("returnDate")
        if not ret:
            return None
        first = date.fromisoformat(ret[:10])
        for d in all_days:
            if today + timedelta(days=d - current) >= first:
                return d
        return None

    def available(pid, d):
        p = by_id.get(pid)
        start = back_on(p) if p else None
        return start is not None and d >= start

    cache = {}

    def day_value(ids, d):
        key = (frozenset(ids), d)
        if key not in cache:
            starters, movable, free = split_lineup(ids, locked if d == current else (), slot_of, slots)
            players = [dict(by_id[i], injuryStatus="DAY_TO_DAY" if by_id[i].get("injuryStatus") == "DAY_TO_DAY"
                            else "ACTIVE") for i in movable if i in by_id and available(i, d)]
            cache[key] = (optimize(players, d, pro, free, season, rules, None, None, estimators[d])["points"]
                          + sum(still_to_come(i) for i in starters))
        return cache[key]

    def still_to_come(i):
        """Projected points in the unplayed part of a locked starter's game tonight."""
        p, total = by_id.get(i), 0.0
        for g in games_of(p, current) if p else []:
            left = game_share(g, shares, now)
            if i not in on_floor and (left < 0.5 or not available(i, current)):
                continue                        # still has not played by halftime
            try:
                total += (sure if i in on_floor else estimators[current])(p, g, None)[0] * left
            except (ValueError, KeyError):
                pass
        return total

    def games_left(ids, d):
        """Projected starts on a day; a game in progress counts for the part still to play."""
        starters, movable, free = split_lineup(ids, locked if d == current else (), slot_of, slots)
        waiting = sum(1 for i in movable if i in by_id and available(i, d) and games_on(by_id[i], d))
        return min(len(free), waiting) + sum(game_share(g, shares, now) for i in starters if i in by_id
                                             for g in games_of(by_id[i], d))

    def games_on(p, d):
        return bool(pro.get(p["proTeamId"], {}).get("proGamesByScoringPeriod", {}).get(str(d)))

    def fa_value(p, frm):
        total = 0.0
        for d in days:
            if d < frm or not available(p["id"], d) or not games_on(p, d):
                continue
            for g in pro[p["proTeamId"]]["proGamesByScoringPeriod"][str(d)]:
                try:
                    total += estimators[d](by_id[p["id"]], g, None)[0]
                except (ValueError, KeyError):
                    pass
        return total

    healthy_fas = [p for p in free_agents if p["id"] in by_id and p.get("injuryStatus") not in ("OUT", "SUSPENSION")]
    shortlist = {d: [p["id"] for p in sorted((p for p in healthy_fas if games_on(p, d) and available(p["id"], d)
                                               and not (d == current and p["id"] in locked)),
                                              key=lambda p: -fa_value(p, d))[:SHORTLIST]] for d in days}

    mine_active = [e["playerPoolEntry"]["player"] for e in entries[me] if e["lineupSlotId"] != 13]
    mine_ir = [e["playerPoolEntry"]["player"] for e in entries[me] if e["lineupSlotId"] == 13]
    streamer = streamer_level(free_agents, season)
    droppable = {p["id"] for p in mine_active
                 if is_droppable(stat_avg(p, f"00{season}")[0], stat_avg(p, f"02{season}")[0], streamer)}
    core = {p["id"] for p in mine_active} - droppable
    returning = {}
    for p in mine_ir:
        start = back_on(p)
        if start is not None:
            returning[p["id"]] = max(start, days[0])
    opp_ids = [e["playerId"] for e in entries[opp_id] if e["lineupSlotId"] != 13]
    opp_days = {d: round(day_value(opp_ids, d), 1) for d in days}
    full = {p["id"]: p for p in free_agents + mine_active}   # league reads carry last-15 averages

    def form(pid):
        p = full.get(pid)
        return max(stat_avg(p, f"00{season}")[0] or 0, stat_avg(p, f"02{season}")[0] or 0) if p else 0.0

    def no_downgrade(add, drop):
        if form(drop) <= streamer + FREE_DROP_MARGIN or drop not in full:
            return True
        return form(add) >= form(drop) - DOWNGRADE_MARGIN

    end = int(now.timestamp() * 1000)
    try:
        activity = parse(fetch_topics(client, end - 14 * 86_400_000, end), {}, {})
        opp_adds = sum(1 for r in activity if r["teamId"] == opp_id and "add" in r["action"])
        added_today = any(r["teamId"] == me and "add" in r["action"] and r["date"][:10] in (today.isoformat(), now.date().isoformat())
                          for r in activity)
    except Exception:  # activity feed is a nice-to-have; assume today's add is still free
        opp_adds, added_today = None, False

    # An injured player is only activated once he is cleared, so an uncertain return that would cost
    # more than it adds (he needs someone's roster spot) is left out of the plan and reported.
    on_hand = frozenset() if next_week else locked
    returning, waiting_on = worthwhile_returns(returning, lambda back: plan_moves(
        days, core, droppable, back, lambda d: [], day_value, 0, locked=on_hand).get(0, {"points": 0})["points"])

    plans = plan_moves(days, core, droppable, returning, lambda d: shortlist[d], day_value, remaining,
                       allowed=no_downgrade,
                       no_add_days=frozenset({current}) if added_today else frozenset(),
                       locked=on_hand)

    (before_me, today_me), (before_opp, today_opp) = ((0, 0), (0, 0)) if next_week else \
        (score_now(mine_side, current), score_now(opp_side, current))
    so_far_me, so_far_opp = before_me + today_me, before_opp + today_opp
    opp_total = so_far_opp + sum(opp_days.values())
    mine_on = lambda d: core | droppable | {p for p, s in returning.items() if d >= s}
    starts = sum(games_left(mine_on(d), d) + games_left(opp_ids, d) for d in days)
    margins, table = {}, []
    for k, pl in plans.items():
        margin = so_far_me + pl["points"] - opp_total
        margins[k] = round(margin, 1)
        table.append({"adds": k, "me": round(so_far_me + pl["points"]), "opponent": round(opp_total),
                      "margin": round(margin), "winProbability": round(win_probability(margin, starts), 3)})
    pick = recommended_adds(margins, remaining, len(days))

    name = lambda i: by_id[i]["fullName"] if i in by_id else str(i)

    def describe(move):
        d = move["period"]
        out = {"day": (today + timedelta(days=d - current)).strftime("%a %b %d"), "period": d}
        if move.get("add"):
            p = by_id[move["add"]]
            out.update(action="add", add=name(move["add"]), addId=move["add"], tipoff=tipoff(pro[p["proTeamId"]], d),
                       drop=name(move["drop"]) if move.get("drop") else None, dropId=move.get("drop"),
                       command=(f"fbm call addDropFreeAgent playerId={move['add']} dropPlayerId={move['drop']} "
                                f"scoringPeriodId={d}" if move.get("drop") else
                                f"fbm call addFreeAgent playerId={move['add']} scoringPeriodId={d}"))
        else:
            out.update(action="activate from IR (user does this in the ESPN app)",
                       activate=[name(p) for p, s in returning.items() if s == d],
                       drop=name(move["drop"]), dropId=move["drop"],
                       note="dropping to make room is a drop only; it does not use an add")
        return out

    picked = plans[pick]["moves"]
    alts = alternatives(days, core, droppable, returning, day_value, picked, lambda d: shortlist[d])
    plan_rows = []
    for i, m in enumerate(picked):
        row = describe(m)
        if i in alts:
            row["alternatives"] = [{"add": name(c), "addId": c, "pointsVsPlan": delta} for delta, c in alts[i]]
            row["closeCall"] = bool(alts[i]) and alts[i][0][0] > -5
        plan_rows.append(row)

    def person(p, side):
        rows = logs.get(p["id"], [])
        inj = injuries.get(p["id"])
        news = stories.get(p["id"])
        fresh = False
        if news and news.get("published"):
            try:
                fresh = now - datetime.fromisoformat(news["published"].replace("Z", "+00:00")) < timedelta(hours=48)
            except ValueError:
                pass
        return {"side": side, "id": p["id"], "name": p["fullName"], "status": p.get("injuryStatus"),
                "returnDate": (inj or {}).get("returnDate"), "injuryNote": (inj or {}).get("comment"),
                "gameDays": [d for d in days if games_on(p, d)], "streak": streak(rows),
                "news": news, "newsUnder48h": fresh}

    planned_fas = {m["add"] for k in plans for m in plans[k]["moves"] if m.get("add")}
    ahead = []
    if next_week and adds_now and not added_today:
        roster_now = core | droppable
        back_now = lambda d: {p for p, s in returning.items() if d >= s}
        swap = lambda a, y: roster_now if a is None else (roster_now - {y}) | {a}

        def next_value(a, y):
            # An IR return needs a spot too: the least useful droppable player makes way.
            ids, total, cut = swap(a, y), 0.0, frozenset()
            if len(ids) + len(back_now(days[-1])) > ROSTER_LIMIT and ids & (droppable | {a}):
                spare = min(ids & (droppable | {a}), key=lambda i: fa_value(by_id[i], days[0]) if i in by_id else 0)
                cut = frozenset({spare})
            for d in days:
                back = back_now(d)
                total += day_value((ids - cut if back else ids) | back, d)
            return total

        adds = sorted((p for p in healthy_fas if p["id"] not in locked), key=lambda p: -fa_value(p, days[0]))[:SHORTLIST]
        ahead = look_ahead([p["id"] for p in adds], sorted(droppable - locked), next_value,
                           lambda a, y: sum(day_value(swap(a, y), d) for d in this_week), no_downgrade)
        ahead = [dict(r, add=name(r["add"]), addId=r["add"], drop=name(r["drop"]), dropId=r["drop"],
                      command=f"fbm call addDropFreeAgent playerId={r['add']} dropPlayerId={r['drop']} "
                              f"scoringPeriodId={current}") for r in ahead]
        planned_fas |= {r["addId"] for r in ahead}
    stories = in_parallel(fetch_news, [p["id"] for p in roster_players] + sorted(planned_fas))
    people = [person(e["playerPoolEntry"]["player"], "mine" + (" (IR)" if e["lineupSlotId"] == 13 else ""))
              for e in entries[me]]
    people += [person(e["playerPoolEntry"]["player"], "opponent") for e in entries[opp_id]]
    people += [person(by_id[i], "free agent (in plan)") for i in planned_fas if i in by_id]


    my_days = {}
    for d in days:
        playing = [p for p in mine_active if available(p["id"], d) and games_on(p, d)]
        my_days[d] = {"date": (today + timedelta(days=d - current)).isoformat(),
                      "myPlayersWithGames": len(playing), "openStartingSlots": max(0, len(slots) - len(playing)),
                      "opponentProjected": opp_days[d]}
    return {
        "generatedAt": now.isoformat(timespec="minutes"),
        "matchup": {"period": mp, "opponentId": opp_id, "opponent": team(opp_id).get("name"),
                    "scoreSoFar": {"me": so_far_me, "opponent": so_far_opp},
                    "nextWeek": next_week, "gamesInProgress": not next_week and any(0 < game_share(g, shares, now) < 1 for p in pool
                                                               for g in games_of(p, current)),
                    "clockEstimated": bool(locked) and not shares,
                    "scoredToday": {"me": today_me, "opponent": today_opp},
                    "addsUsed": used, "addsRemaining": remaining,
                    "openRosterSpots": max(0, ROSTER_LIMIT - len(mine_active)),
                    "addUsedToday": added_today and not next_week,
                    "irReturningThisWeek": {name(p): s for p, s in returning.items()},
                    "irNotCounted": {name(p): (today + timedelta(days=s - current)).isoformat() for p, s in waiting_on.items()},
                    "opponentAddsLast14Days": opp_adds},
        "outlook": outlook(so_far_me, so_far_opp,
                           simulate_days(days, core, droppable, returning, day_value, plans[0]["moves"]),
                           opp_days, starts, (today_me, today_opp)),
        "days": my_days,
        "scenarios": table,
        "recommendedAdds": pick,
        "plan": plan_rows,
        "lookAhead": ahead,
        "droppable": [name(i) for i in sorted(droppable)],
        "streamerLevel": round(streamer, 1),
        "players": people,
        "method": ("Per-game model weighted by chance to play; beam search over one add per day; "
                   "win chance uses a spread calibrated on past team-weeks (17.5 pts per player-game; "
                   "a 4-day margin typically misses by about 100). Read-only."),
    }


def chance(p):
    return ">99%" if p > 0.99 else "<1%" if p < 0.01 else f"{p:.0%}"


def outlook_lines(report):
    o = report.get("outlook")
    if not o:
        return []
    low, high = o["likelyRange"]
    lines = ["## How you're doing", "",
             f"**You're {o['verdict']}**: {o['leadNow']:+} now, projected final **{o['finalMe']} – {o['finalOpponent']}** "
             f"({o['margin']:+}), win chance {chance(o['winProbability'])}. Two times in three the final margin "
             f"lands between {low:+} and {high:+}. This assumes no more adds and full lineups on both sides.", "",
             "| Date | Me | Opponent | Lead after |", "|---|---|---|---|"]
    for d, v in o["days"].items():
        when = (report["days"].get(d) or report["days"].get(str(d)) or {}).get("date", d)
        lines.append(f"| {when} | {v['me']} | {v['opponent']} | {v['leadAfter']:+} |")
    return lines + [""]


def markdown(report):
    m = report["matchup"]
    lines = [f"# Matchup {m['period']} vs {m['opponent']} — {'next-week ' if m.get('nextWeek') else ''}roadmap ({report['generatedAt']})", "",
             *(["_Next week from today's rosters. Injuries and pickups by either team will change it._", ""] if m.get("nextWeek") else []),
             *([f"_Games in progress: tonight's {m['scoredToday']['me']:g} – {m['scoredToday']['opponent']:g} is already in the "
                "score, and only the rest of each game is projected."
                + (" ESPN's scoreboard didn't load, so time left is estimated from tip-off." if m.get("clockEstimated") else "")
                + "_", ""] if m.get("gamesInProgress") else []),
             f"Score so far: **{m['scoreSoFar']['me']} – {m['scoreSoFar']['opponent']}**. "
             f"Adds left: {m['addsRemaining']} (used {m['addsUsed']}). Open roster spots: {m['openRosterSpots']}. Today's add used: {'yes' if m.get('addUsedToday') else 'no'}. "
             f"IR due back: {m['irReturningThisWeek'] or 'none'}. "
             f"Opponent adds, last 14 days: {m['opponentAddsLast14Days']}.", "",
             *[line for who, day in (m.get("irNotCounted") or {}).items() for line in (
                 f"**{who}** could be back {day}, but his return is too uncertain to count on, so he isn't in these "
                 "numbers. Re-run once he is cleared.", "")],
             *outlook_lines(report),
             "## Scenarios", "", "| Adds | Me | Opponent | Margin | Win chance |", "|---|---|---|---|---|"]
    for s in report["scenarios"]:
        mark = " ← recommended" if s["adds"] == report["recommendedAdds"] else ""
        lines.append(f"| {s['adds']}{mark} | {s['me']} | {s['opponent']} | {s['margin']:+} | {chance(s['winProbability'])} |")
    lines += ["", "## Plan (each step needs approval on the day)", ""]
    for p in report["plan"] or [{"day": "—", "action": "no moves"}]:
        if p["action"] == "add":
            lines.append(f"- **{p['day']}**: add {p['add']} (tips {p.get('tipoff', '?')[11:16] if p.get('tipoff') else '?'})"
                         + (f", drop {p['drop']}" if p.get("drop") else " into the open spot")
                         + f" — `{p['command']}`")
            if p.get("alternatives"):
                alt = ", ".join(f"{a['add']} ({a['pointsVsPlan']:+})" for a in p["alternatives"])
                lines.append(f"  - next best: {alt}" + ("  **← close call: decide on the day's news**" if p.get("closeCall") else ""))
        elif p["action"] != "no moves":
            lines.append(f"- **{p['day']}**: {', '.join(p.get('activate') or [])} back from IR (move him in the app); drop {p['drop']}")
        else:
            lines.append("- No moves recommended.")
    if m.get("nextWeek"):
        lines += ["", "## Pickups you could make now for next week", ""]
        if report.get("lookAhead"):
            lines += ["These use one of this week's adds. The margins above don't include them.", "",
                      "| Add | Drop | Next week | This week |", "|---|---|---|---|"]
            lines += [f"| {r['add']} | {r['drop']} | {r['nextWeek']:+} | {r['thisWeek']:+} |" for r in report["lookAhead"]]
        else:
            lines.append("- None: no add is left today, or no swap helps next week without costing points this week.")
    lines += ["", "## Days", "", "| Date | My players with games | Open slots | Opp projected |", "|---|---|---|---|"]
    for d, v in report["days"].items():
        lines.append(f"| {v['date']} | {v['myPlayersWithGames']} | {v['openStartingSlots']} | {v['opponentProjected']} |")
    lines += ["", "## Watch list (injuries, fresh news, streaks)", ""]
    for p in report["players"]:
        flags = []
        if p["status"] not in ("ACTIVE", None):
            flags.append(f"{p['status']}" + (f", back {p['returnDate'][:10]}" if p.get("returnDate") else ""))
        if p["streak"] and p["streak"]["tag"]:
            s = p["streak"]
            flags.append(f"{s['tag']}: last 5 {s['last5']} vs {s['season']} (min {s['minutesLast5']} vs {s['minutesSeason']})")
        if p["newsUnder48h"] and p.get("news") and p["news"].get("aboutAvailability"):
            flags.append("news: " + (p["news"].get("headline") or "")[:110])
        if flags:
            lines.append(f"- {p['name']} ({p['side']}): " + "; ".join(flags))
    lines += ["", f"_{report['method']}_", ""]
    return "\n".join(lines)
