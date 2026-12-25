"""Weekly roadmap: one read-only report that plans the whole matchup and is re-run every day.

It pulls every source this tool can read, then plans pickups day by day:

* live score, days left, acquisitions left, open roster spots and IR (ESPN league API);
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


def outlook(score_me, score_opp, mine_by_day, opp_by_day, player_games):
    """Plain "how am I doing" read: projected final, likely range, and the lead after each day.

    mine_by_day / opp_by_day: {period: projected points} for the days left. player_games: projected
    starts left on both sides, which sets the spread. Today's projection is a full-game estimate, so
    while games are in progress the points already scored tonight are counted twice.
    """
    lead, days = score_me - score_opp, {}
    running = lead
    for d in mine_by_day:
        running += mine_by_day[d] - opp_by_day[d]
        days[d] = {"me": round(mine_by_day[d]), "opponent": round(opp_by_day[d]), "leadAfter": round(running)}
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
               banned=frozenset(), allowed=None, no_add_days=frozenset()):
    """Best pickup plan for each number of adds, by beam search.

    days: matchup periods in order. core: ids always on the roster (never dropped).
    flex0: droppable ids now. returning: {id: first period back} for IR players due back.
    candidates(d): free-agent ids worth adding on day d. day_value(roster_ids, d): lineup points.
    allowed(add, drop): optional guard; a swap it rejects is never planned.
    no_add_days: periods where today's one add is already used.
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
                        if allowed is None or allowed(p, y):
                            options.append(((flex - {y}) | {p}, (p, y)))
            for f, move in options:
                excess = len(f) - cap(d)
                if excess <= 0:
                    outcomes = [(f, ())]
                elif excess > 2:
                    continue  # more players than one add and one IR return can make room for
                else:
                    pickable = sorted(y for y in f if not move or y != move[0])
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


def build(client, config, now=None):
    """Gather everything and plan the rest of the matchup. Read-only."""
    from .forecast import optimize, pergame_estimator
    from .manager import counters, period_days
    from .pergame import fetch_players, game_logs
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
    mp = snap["status"]["currentMatchupPeriod"]
    matchup = next(m for m in snap["schedule"] if m["matchupPeriodId"] == mp
                   and me in ((m.get("home") or {}).get("teamId"), (m.get("away") or {}).get("teamId")))
    mine_side, opp_side = (matchup["home"], matchup["away"]) if matchup["home"]["teamId"] == me else \
        (matchup["away"], matchup["home"])
    opp_id = opp_side["teamId"]
    days = [d for d in period_days(snap, current, calendar) if d >= current]
    team = lambda t: next(x for x in snap["teams"] if x["id"] == t)
    entries = {t: team(t)["roster"]["entries"] for t in (me, opp_id)}
    count = counters(snap, me, calendar, schedule)
    remaining = count.get("matchupRemaining")
    remaining = 7 if remaining is None else remaining

    fa_entries = [e for e in client.read("availablePlayers", scoringPeriodId=current)
                  if e.get("status") == "FREEAGENT"][:200]
    free_agents = [e["player"] for e in fa_entries]
    roster_players = [e["playerPoolEntry"]["player"] for t in (me, opp_id) for e in entries[t]]
    pool = fetch_players(season, current, [p["id"] for p in roster_players + free_agents], limit=0)
    by_id = {p["id"]: p for p in pool}
    logs = game_logs(pool, season, rules)
    estimators = {d: pergame_estimator(pool, schedule, season, rules, d) for d in days}

    injuries = {}
    for p in roster_players + free_agents[:60]:
        if p.get("injuryStatus") not in ("ACTIVE", None):
            try:
                injuries[p["id"]] = fetch_injury(season, p["id"])
            except OSError:
                injuries[p["id"]] = None

    def back_on(p):
        """First period in this matchup the player can play, or None."""
        status = p.get("injuryStatus")
        if status in ("ACTIVE", None, "DAY_TO_DAY"):
            return days[0] if days else None
        ret = (injuries.get(p["id"]) or {}).get("returnDate")
        if not ret:
            return None
        first = date.fromisoformat(ret[:10])
        for d in days:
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
            players = [dict(by_id[i], injuryStatus="DAY_TO_DAY" if by_id[i].get("injuryStatus") == "DAY_TO_DAY"
                            else "ACTIVE") for i in ids if i in by_id and available(i, d)]
            cache[key] = optimize(players, d, pro, slots, season, rules, None, None, estimators[d])["points"]
        return cache[key]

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
    shortlist = {d: [p["id"] for p in sorted((p for p in healthy_fas if games_on(p, d) and available(p["id"], d)),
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
            returning[p["id"]] = start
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

    plans = plan_moves(days, core, droppable, returning, lambda d: shortlist[d], day_value, remaining,
                       allowed=no_downgrade,
                       no_add_days=frozenset(days[:1]) if added_today else frozenset()) if days else {0: {"points": 0.0, "moves": []}}

    so_far_me, so_far_opp = mine_side.get("totalPoints", 0), opp_side.get("totalPoints", 0)
    opp_total = so_far_opp + sum(opp_days.values())
    starts = sum(min(len(slots), sum(1 for i in opp_ids if available(i, d) and games_on(by_id[i], d)))
                 for d in days if all(i in by_id for i in opp_ids))
    margins, table = {}, []
    for k, pl in plans.items():
        margin = so_far_me + pl["points"] - opp_total
        margins[k] = round(margin, 1)
        table.append({"adds": k, "me": round(so_far_me + pl["points"]), "opponent": round(opp_total),
                      "margin": round(margin), "winProbability": round(win_probability(margin, 2 * starts), 3)})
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
        news = fetch_news(p["id"])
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

    people = [person(e["playerPoolEntry"]["player"], "mine" + (" (IR)" if e["lineupSlotId"] == 13 else ""))
              for e in entries[me]]
    people += [person(e["playerPoolEntry"]["player"], "opponent") for e in entries[opp_id]]
    planned_fas = {m["add"] for k in plans for m in plans[k]["moves"] if m.get("add")}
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
                    "addsUsed": count.get("matchupUsed"), "addsRemaining": remaining,
                    "openRosterSpots": max(0, ROSTER_LIMIT - len(mine_active)),
                    "addUsedToday": added_today,
                    "irReturningThisWeek": {name(p): s for p, s in returning.items()},
                    "opponentAddsLast14Days": opp_adds},
        "outlook": outlook(so_far_me, so_far_opp,
                           simulate_days(days, core, droppable, returning, day_value, plans[0]["moves"]),
                           opp_days, 2 * starts),
        "days": my_days,
        "scenarios": table,
        "recommendedAdds": pick,
        "plan": plan_rows,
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
    lines = [f"# Matchup {m['period']} vs {m['opponent']} — roadmap ({report['generatedAt']})", "",
             f"Score so far: **{m['scoreSoFar']['me']} – {m['scoreSoFar']['opponent']}**. "
             f"Adds left: {m['addsRemaining']} (used {m['addsUsed']}). Open roster spots: {m['openRosterSpots']}. Today's add used: {'yes' if m.get('addUsedToday') else 'no'}. "
             f"IR due back: {m['irReturningThisWeek'] or 'none'}. "
             f"Opponent adds, last 14 days: {m['opponentAddsLast14Days']}.", "",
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
