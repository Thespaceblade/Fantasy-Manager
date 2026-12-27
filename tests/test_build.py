"""The whole roadmap build on a made-up league, with no network."""
import copy
import unittest
from datetime import datetime
from unittest import mock
from fantasy_manager import roadmap
from fantasy_manager.roadmap import ET, build, markdown

NOW = datetime(2026, 12, 27, 20, 0, tzinfo=ET)          # Sunday, period 10; week 2 is periods 11-12
RULES = [{"statId": 0, "points": 1}]


def game(gid, period, day, hour, home, away):
    return {"id": gid, "homeProTeamId": home, "awayProTeamId": away, "scoringPeriodId": period,
            "date": int(datetime(2026, 12, day, hour, tzinfo=ET).timestamp() * 1000)}


# NBA teams: 1 v 2 is at halftime tonight, 3 v 4 tips at 10pm, 5 and 6 are off tonight.
GAMES = [game(100 + d, d, 17 + d, 19, 1, 2) for d in range(1, 13)] + \
        [game(200 + d, d, 17 + d, 22, 3, 4) for d in range(1, 13)] + \
        [game(300 + d, d, 17 + d, 19, 5, 6) for d in (1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12)]
SCHEDULE = [{"id": t, "proGamesByScoringPeriod": {str(d): [g for g in GAMES if g["scoringPeriodId"] == d
                                                           and t in (g["homeProTeamId"], g["awayProTeamId"])]
                                                  for d in range(1, 13)}} for t in range(1, 7)]


def player(pid, team, points, tonight=None):
    rows = [{"statSplitTypeId": 5, "seasonId": 2027, "scoringPeriodId": d, "externalId": str(d), "proTeamId": team,
             "statSourceId": 0, "stats": {"0": points, "40": 30}} for d in range(1, 10)]
    if tonight is not None:
        rows.append({**rows[0], "scoringPeriodId": 10, "stats": {"0": tonight, "40": 14}})
    average = [{"id": f"0{k}2027", "appliedAverage": points, "stats": {"42": 9}} for k in (0, 2)]
    return {"id": pid, "fullName": f"P{pid}", "proTeamId": team, "injuryStatus": "ACTIVE",
            "eligibleSlots": [0, 12], "stats": rows + average}


def entry(p, slot):
    return {"playerId": p["id"], "lineupSlotId": slot, "playerPoolEntry": {"player": p}}


class Client:
    def __init__(self, second_team=3):
        mine = [entry(player(1, 1, 40, 25), 0), entry(player(2, second_team, 30), 0), entry(player(3, 2, 20, 9), 12)]
        theirs = [entry(player(4, 2, 40, 10), 0), entry(player(5, 4, 30), 0)]
        third = [entry(player(6, 5, 50), 0), entry(player(7, 6, 10), 0)]
        side = lambda t, before, today: {"teamId": t, "totalPoints": before, "totalPointsLive": before + today,
                                         "pointsByScoringPeriod": {"9": before, "10": today}}
        self.data = {
            "leagueSnapshot": {"scoringPeriodId": 10, "seasonId": 2027, "status": {"currentMatchupPeriod": 1},
                "teams": [{"id": i, "name": n, "roster": {"entries": r},
                           "transactionCounter": {"matchupAcquisitionTotals": {}}}
                          for i, n, r in ((1, "Mine", mine), (2, "Now", theirs), (3, "Next", third))],
                "schedule": [{"matchupPeriodId": 1, "home": side(1, 500, 25), "away": side(2, 480, 10)},
                             {"matchupPeriodId": 2, "home": {"teamId": 3, "totalPoints": 0}, "away": {"teamId": 1, "totalPoints": 0}}],
                "settings": {"scoringSettings": {"scoringItems": RULES},
                    "rosterSettings": {"lineupSlotCounts": {"0": 2, "12": 1}},
                    "scheduleSettings": {"matchupPeriods": {"1": [1], "2": [2]}, "periodTypeId": 2},
                    "acquisitionSettings": {"matchupAcquisitionLimit": 1, "matchupLimitPerScoringPeriod": True}}},
            "nbaSchedule": SCHEDULE,
            "seasonCalendar": {"segments": [{"id": 0, "periodTypes": [{"id": 2, "periods": [
                {"id": 1, "scoringPeriodStart": 1, "scoringPeriodEnd": 10},
                {"id": 2, "scoringPeriodStart": 11, "scoringPeriodEnd": 12}]}]}]},
            # P8 is mid-game, so he cannot help tonight; P9 is off tonight and plays next week.
            "availablePlayers": [{"status": "FREEAGENT", "player": p} for p in (player(8, 2, 45, 20), player(9, 5, 35))]}

    def read(self, operation, **_):
        return copy.deepcopy(self.data[operation])


def run(shares={110: 0.5, 210: 1.0}, second_team=3, **kwargs):
    client = Client(second_team)
    teams = client.data["leagueSnapshot"]["teams"]
    everyone = [e["playerPoolEntry"]["player"] for t in teams for e in t["roster"]["entries"]] + \
        [e["player"] for e in client.data["availablePlayers"]]
    with mock.patch("fantasy_manager.pergame.fetch_players",
                    lambda season, period, ids, limit: [p for p in everyone if p["id"] in ids]), \
            mock.patch("fantasy_manager.live.fetch_shares", lambda day: shares), \
            mock.patch.object(roadmap, "fetch_news", lambda pid: None), \
            mock.patch("fantasy_manager.transactions.fetch_topics", lambda *a: []), \
            mock.patch("fantasy_manager.stash.streamer_level", lambda *a: 25.0):
        return build(client, {"season": 2027, "teamId": 1, "leagueId": "1"}, now=NOW, **kwargs)


class BuildTests(unittest.TestCase):
    def test_during_games_only_the_rest_of_tonight_is_projected(self):
        r = run()
        self.assertEqual(r["matchup"]["scoreSoFar"], {"me": 525, "opponent": 490})
        # P1 has half a 40-point game left; P2 tips later (30 x 93%). P3 is locked on the bench.
        self.assertEqual(r["outlook"]["finalMe"], round(525 + 20 + 27.9))
        self.assertEqual(r["outlook"]["finalOpponent"], round(490 + 20 + 27.9))
        self.assertEqual(r["outlook"]["days"][10]["me"], round(25 + 20 + 27.9))
        self.assertEqual(r["plan"], [])                      # the only useful add has already tipped off
        text = markdown(r)
        self.assertIn("Games in progress", text)
        self.assertNotIn("scoreboard didn't load", text)

    def test_missing_scoreboard_is_estimated_and_said_so(self):
        r = run(shares={})                                   # tipped 60 of ~150 minutes ago
        self.assertEqual(r["outlook"]["finalMe"], round(525 + 40 * 0.6 + 27.9))
        self.assertIn("scoreboard didn't load", markdown(r))

    def test_next_week_starts_level_against_the_next_opponent(self):
        r = run(next_week=True)
        m = r["matchup"]
        self.assertEqual((m["period"], m["opponent"], m["scoreSoFar"]), (2, "Next", {"me": 0, "opponent": 0}))
        self.assertEqual((m["addsRemaining"], list(r["days"])), (2, [11, 12]))
        self.assertEqual(r["days"][11]["date"], "2026-12-28")
        self.assertEqual(r["outlook"]["days"][11]["me"], round((40 + 30) * 0.93))
        self.assertEqual(r["outlook"]["days"][11]["opponent"], round((50 + 10) * 0.93))
        # P9 is better than P2 next week, but P2 still plays tonight and P3 is locked: nothing to offer.
        self.assertEqual(r["lookAhead"], [])
        self.assertNotIn("Games in progress", markdown(r))

    def test_look_ahead_offers_a_swap_that_costs_nothing_tonight(self):
        r = run(next_week=True, second_team=6)               # P2 is off tonight
        self.assertEqual([(a["add"], a["drop"], a["nextWeek"], a["thisWeek"]) for a in r["lookAhead"]],
                         [("P9", "P2", 9.3, 0.0)])            # 5 more points x 93% x 2 games
        self.assertIn("scoringPeriodId=10", r["lookAhead"][0]["command"])
        self.assertIn("| P9 | P2 | +9.3 | +0.0 |", markdown(r))


if __name__ == "__main__":
    unittest.main()
