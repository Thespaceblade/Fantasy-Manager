"""Read-only view of any ESPN fantasy league. Only GET requests; never prints the login.

  fantasy report   --sport ffl
  fantasy accuracy --sport ffl --league ID --season YEAR [--periods 1-14]

League, team and season come from the flags, else from <SPORT>_LEAGUE_ID, <SPORT>_TEAM_ID and
<SPORT>_SEASON in ~/.config/espn/credentials.env. With no team set for the league, the team owned
by the logged-in account is used. Lineup slots, scoring and pickup rules are read from ESPN.
To add a sport, add its position and slot names to SPORTS.
"""
import argparse, itertools, json, os, re, sys, urllib.error, urllib.request
from collections import defaultdict
from statistics import mean

SPORTS = {
    "ffl": {"pos": {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "DST"},
            "slot": {0: "QB", 1: "TQB", 2: "RB", 3: "RB/WR", 4: "WR", 5: "WR/TE", 6: "TE", 7: "OP", 8: "DT", 9: "DE",
                     10: "LB", 11: "DL", 12: "CB", 13: "S", 14: "DB", 15: "DP", 16: "DST", 17: "K", 18: "P", 19: "HC",
                     20: "BENCH", 21: "IR", 23: "FLEX"}, "inactive": {20, 21}},
    "fba": {"pos": {1: "PG", 2: "SG", 3: "SF", 4: "PF", 5: "C"},
            "slot": {0: "PG", 1: "SG", 2: "SF", 3: "PF", 4: "C", 5: "G", 6: "F", 7: "SG/SF", 8: "G/F", 9: "PF/C",
                     10: "F/C", 11: "UTIL", 12: "BENCH", 13: "IR"}, "inactive": {12, 13}},
}
HOST = "https://lm-api-reads.fantasy.espn.com/apis/v3/games"


def load_config(path="~/.config/espn/credentials.env"):
    out = {}
    try:
        with open(os.path.expanduser(path)) as f:
            for line in f:
                m = re.match(r"\s*(?:export\s+)?(\w+)\s*=\s*(.*?)\s*$", line)
                if m:
                    out[m[1].upper()] = m[2].strip("'\"")
    except FileNotFoundError:
        pass  # public leagues need no login
    return out


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):  # keep the login on ESPN's API host
        return None


class League:
    def __init__(self, sport, league, season, cfg):
        self.sport, self.names = sport, SPORTS[sport]
        self.season, self.swid = int(season), cfg.get("ESPN_SWID", "")
        self.url = f"{HOST}/{sport}/seasons/{self.season}/segments/0/leagues/{int(league)}"
        self.headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
        if cfg.get("ESPN_S2"):
            self.headers["Cookie"] = f"espn_s2={cfg['ESPN_S2']}; SWID={self.swid}"
        self.opener = urllib.request.build_opener(NoRedirect)

    def get(self, views, period=None, filt=None):
        q = "&".join(f"view={v}" for v in views) + (f"&scoringPeriodId={period}" if period else "")
        h = dict(self.headers, **({"X-Fantasy-Filter": json.dumps(filt)} if filt else {}))
        try:
            with self.opener.open(urllib.request.Request(f"{self.url}?{q}", headers=h), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            why = {401: "not allowed: check the saved login", 404: "no such league for this sport and season"}
            sys.exit(f"ESPN returned {e.code} ({why.get(e.code, 'request failed')})")

    def slot(self, i):
        return self.names["slot"].get(int(i), f"slot{i}")

    def pos(self, player):
        i = player.get("defaultPositionId")
        return self.names["pos"].get(i, f"pos{i}")

    def points(self, player, period, projected):
        # ESPN files daily-sport results under split 5; weekly football and all projections use 1.
        split = 1 if projected or self.sport == "ffl" else 5
        want = (self.season, period, int(projected), split)
        return next((s.get("appliedTotal") for s in player.get("stats", []) if (s.get("seasonId"),
                     s.get("scoringPeriodId"), s.get("statSourceId"), s.get("statSplitTypeId")) == want), None)


    def season_projection(self, player):
        """ESPN's projected average per game, for sports without per-period projections."""
        return next((s.get("appliedAverage") for s in player.get("stats", []) if (s.get("seasonId"), s.get("scoringPeriodId"),
                     s.get("statSourceId"), s.get("statSplitTypeId")) == (self.season, 0, 1, 0)), None)


def team_name(t):
    return t.get("name") or f"{t.get('location', '')} {t.get('nickname', '')}".strip()


def pick_team(data, swid, wanted):
    ids = {t["id"] for t in data["teams"]}
    if wanted:
        return int(wanted) if int(wanted) in ids else sys.exit(f"No team {wanted}; this league has {sorted(ids)}")
    mine = [t["id"] for t in data["teams"] if swid and swid in (t.get("owners") or [])]
    return mine[0] if mine else sys.exit(f"Can't tell which team is yours; pass --team, one of {sorted(ids)}")


def fmt(v):
    return "-" if v is None else f"{v:.1f}"


def report(lg, team):
    d = lg.get(["mSettings", "mTeam", "mRoster", "mMatchup", "mMatchupScore", "mStatus"])
    s, now, mp = d["settings"], d["scoringPeriodId"], d["status"].get("currentMatchupPeriod")
    team, teams = pick_team(d, lg.swid, team), {t["id"]: t for t in d["teams"]}
    acq, sched = s["acquisitionSettings"], s["scheduleSettings"]
    kind = s["scoringSettings"].get("scoringType", "?")
    print(f"{s['name']}: {len(teams)} teams, {kind}, scoring period {now}, matchup {mp}")
    print("lineup:", ", ".join(f"{lg.slot(k)}x{v}" for k, v in s["rosterSettings"]["lineupSlotCounts"].items() if v))
    lim = lambda v: "none" if v in (None, -1) else f"{v:g}"
    print(f"pickups: {acq.get('acquisitionType')}, bidding {acq.get('isUsingAcquisitionBudget')}, "
          f"season limit {lim(acq.get('acquisitionLimit'))}, limit {lim(acq.get('matchupAcquisitionLimit'))}"
          f"{' per scoring period' if acq.get('matchupLimitPerScoringPeriod') else ' per matchup'}")
    print(f"playoffs: {sched.get('playoffTeamCount')} teams after matchup {sched.get('matchupPeriodCount')}")
    if "POINTS" not in kind:
        print("NOTE: not a points league, so the point projections below may be empty or meaningless.")
    for t in sorted(teams.values(), key=lambda t: t.get("playoffSeed", 99)):
        r = t["record"]["overall"]
        print(f"  {t.get('playoffSeed', '-'):>2} {team_name(t):30} {r['wins']}-{r['losses']}-{r['ties']} "
              f"PF {r['pointsFor']:.1f}{'  <- you' if t['id'] == team else ''}")
    players = [e["playerPoolEntry"]["player"] for t in d["teams"] for e in t["roster"]["entries"]]
    per_period = any(lg.points(p, now, True) is not None for p in players)
    proj = (lambda p: lg.points(p, now, True)) if per_period else lg.season_projection
    if not per_period:
        print("NOTE: ESPN has no projections for this scoring period; showing its projected season average per game.")
    show = [team]
    for m in d["schedule"]:
        sides = [m[k] for k in ("home", "away") if m.get(k)]
        if m["matchupPeriodId"] == mp and team in [x["teamId"] for x in sides]:
            print("matchup:", " vs ".join(f"{team_name(teams[x['teamId']])} {x.get('totalPointsLive', x.get('totalPoints', 0)):.1f}"
                  f" (live proj {fmt(x.get('totalProjectedPointsLive'))})" for x in sides))
            show += [x["teamId"] for x in sides if x["teamId"] != team]
    for tid in show:
        print(f"\n{team_name(teams[tid])}   projected / actual")
        for e in sorted(teams[tid]["roster"]["entries"], key=lambda e: (e["lineupSlotId"] in lg.names["inactive"], e["lineupSlotId"])):
            p = e["playerPoolEntry"]["player"]
            print(f"  {lg.slot(e['lineupSlotId']):6}{p['fullName']:26}{lg.pos(p):4}{fmt(proj(p)):>6}"
                  f"{fmt(lg.points(p, now, False)):>7}  {p.get('injuryStatus', '')}")
    print("\navailable, best projections")
    for k, n in s["rosterSettings"]["lineupSlotCounts"].items():
        if n and int(k) not in lg.names["inactive"]:
            x = lg.get(["kona_player_info"], now, {"players": {"filterStatus": {"value": ["FREEAGENT", "WAIVERS"]},
                "filterSlotIds": {"value": [int(k)]}, "limit": 50, "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}})
            best = sorted(x.get("players", []), key=lambda e: -(proj(e["player"]) or 0))[:4]
            print(f"  {lg.slot(k)}: " + "; ".join(f"{e['player']['fullName']} {fmt(proj(e['player']))}"
                  + (f" ({st})" if (st := e["player"].get("injuryStatus", "ACTIVE")) != "ACTIVE" else "") for e in best))


def accuracy(lg, periods):
    now = lg.get(["mStatus"])["scoringPeriodId"]
    lo, hi = periods or (1, now - 1)
    rows, past = [], defaultdict(list)
    for w in range(lo, min(hi, now - 1) + 1):  # finished periods only
        week = []
        for t in lg.get(["mRoster"], w)["teams"]:
            for e in t.get("roster", {}).get("entries", []):
                p = e["playerPoolEntry"]["player"]
                pr, ac = lg.points(p, w, True), lg.points(p, w, False)
                if pr and pr > 0 and ac is not None:
                    h = past[p["id"]]
                    week.append(dict(w=w, team=t["id"], id=p["id"], pos=lg.pos(p), pr=pr, ac=ac, avg=mean(h) if len(h) >= 3 else None,
                                     start=e["lineupSlotId"] not in lg.names["inactive"]))
        if not week and w == lo:
            sys.exit(f"ESPN has no projections for scoring period {w}, so there is nothing to score.")
        for r in week:
            past[r["id"]].append(r["ac"])
        rows += week
    if not rows:
        sys.exit("No finished periods with both projections and results.")
    print(f"{len(rows)} player results, periods {rows[0]['w']}-{rows[-1]['w']}, rostered players with a projection above 0")
    print(f"{'':10}{'n':>6}{'proj':>7}{'actual':>8}{'bias':>7}{'avg miss':>10}")
    def line(label, rs):
        print(f"{label:10}{len(rs):6}{mean(r['pr'] for r in rs):7.1f}{mean(r['ac'] for r in rs):8.1f}"
              f"{mean(r['pr'] - r['ac'] for r in rs):+7.1f}{mean(abs(r['pr'] - r['ac']) for r in rs):10.1f}")
    line("all", rows)
    line("starters", [r for r in rows if r["start"]] or rows)
    for pos in sorted({r["pos"] for r in rows}):
        line(pos, [r for r in rows if r["pos"] == pos])
    both = [r for r in rows if r["avg"] is not None]
    if both:
        print(f"\nsame {len(both)} results, average miss: ESPN {mean(abs(r['pr'] - r['ac']) for r in both):.2f}, "
              f"player's own average so far {mean(abs(r['avg'] - r['ac']) for r in both):.2f}")
    groups = defaultdict(list)
    for r in both:
        groups[r["w"], r["team"], r["pos"]].append(r)
    pairs = [(a, b) for g in groups.values() for a, b in itertools.combinations(g, 2) if a["ac"] != b["ac"]]
    print("\nstart/sit: same team, same position, did the higher-rated player score more?")
    for label, gap in (("any gap", 0), ("gap 3+", 3), ("gap 6+", 6)):
        for who, k in (("ESPN", "pr"), ("average", "avg")):
            ps = [(a, b) for a, b in pairs if a[k] != b[k] and abs(a[k] - b[k]) >= gap]
            if ps:
                print(f"  {label:8}{who:8}{100 * mean((a[k] > b[k]) == (a['ac'] > b['ac']) for a, b in ps):5.0f}% of {len(ps)}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["report", "accuracy"])
    ap.add_argument("--sport", choices=SPORTS, required=True)
    ap.add_argument("--league"); ap.add_argument("--team"); ap.add_argument("--season")
    ap.add_argument("--periods", help="for accuracy, e.g. 1-14")
    a, cfg = ap.parse_args(argv), load_config()
    pre = a.sport.upper()
    league, season = a.league or cfg.get(f"{pre}_LEAGUE_ID"), a.season or cfg.get(f"{pre}_SEASON")
    if not (league and season):
        ap.error("pass --league and --season, or set them in the config file")
    # the saved team only applies to the saved league
    team = a.team or (cfg.get(f"{pre}_TEAM_ID") if league == cfg.get(f"{pre}_LEAGUE_ID") else None)
    lg = League(a.sport, league, season, cfg)
    if a.command == "report":
        report(lg, team)
    else:
        accuracy(lg, tuple(map(int, a.periods.split("-"))) if a.periods else None)


if __name__ == "__main__":
    main()
