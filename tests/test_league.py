import contextlib
import io
from pathlib import Path
import tempfile
import unittest

from fantasy_manager.league import League, accuracy, load_config, pick_team, report


def player(pid, name, pos, stats):
    return {"id": pid, "fullName": name, "defaultPositionId": pos, "stats": stats}


def stat(period, source, total, split=1):
    return {"seasonId": 2030, "scoringPeriodId": period, "statSourceId": source,
            "statSplitTypeId": split, "appliedTotal": total}


class FakeLeague(League):
    """Serves synthetic league data in place of ESPN."""
    def __init__(self, sport, settings, rosters, now=5):
        super().__init__(sport, 1, 2030, {"ESPN_SWID": "{ME}"})
        self.settings, self.rosters, self.now = settings, rosters, now

    def get(self, views, period=None, filt=None):
        if "kona_player_info" in views:
            return {"players": []}
        teams = [{"id": i, "name": f"Team {i}", "owners": ["{ME}"] if i == 2 else ["{OTHER}"],
                  "record": {"overall": {"wins": 1, "losses": 0, "ties": 0, "pointsFor": 10}},
                  "roster": {"entries": [{"lineupSlotId": s, "playerPoolEntry": {"player": p}} for s, p in r]}}
                 for i, r in self.rosters.items()]
        return {"settings": self.settings, "scoringPeriodId": self.now, "teams": teams,
                "status": {"currentMatchupPeriod": 5},
                "schedule": [{"matchupPeriodId": 5, "home": {"teamId": 2, "totalPoints": 7.5}}]}  # playoff bye


def settings(kind="H2H_POINTS", slots=None, **acquisition):
    return {"name": "Test", "scoringSettings": {"scoringType": kind}, "scheduleSettings": {},
            "rosterSettings": {"lineupSlotCounts": slots or {"0": 1, "7": 1, "20": 5}},
            "acquisitionSettings": acquisition}


def output(fn, *args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        fn(*args)
    return out.getvalue()


class LeagueTests(unittest.TestCase):
    def test_rules_come_from_the_league(self):
        rosters = {i: [] for i in range(1, 15)}
        rosters[2] = [(0, player(1, "Passer", 1, [stat(5, 1, 20.5), stat(5, 0, 18.0)]))]
        s = settings(isUsingAcquisitionBudget=True, matchupAcquisitionLimit=3, matchupLimitPerScoringPeriod=False)
        text = output(report, FakeLeague("ffl", s, rosters), None)
        for expected in ("14 teams", "OPx1", "bidding True", "limit 3 per matchup"):
            self.assertIn(expected, text)
        self.assertRegex(text, r"Passer\s+QB\s+20\.5\s+18\.0")

    def test_daily_sport_falls_back_to_season_projection_and_says_so(self):
        season = {"seasonId": 2030, "scoringPeriodId": 0, "statSourceId": 1, "statSplitTypeId": 0, "appliedAverage": 33.3}
        rosters = {2: [(0, player(1, "Guard", 1, [season, stat(5, 0, 41, split=5)]))]}
        text = output(report, FakeLeague("fba", settings(slots={"0": 1, "12": 3}), rosters), None)
        self.assertIn("projected season average", text)
        self.assertRegex(text, r"Guard\s+PG\s+33\.3\s+41\.0")

    def test_category_league_warns(self):
        text = output(report, FakeLeague("fba", settings("H2H_CATEGORY"), {2: []}), None)
        self.assertIn("not a points league", text)

    def test_team_is_found_from_login_or_checked(self):
        data = {"teams": [{"id": 1, "owners": ["{A}"]}, {"id": 2, "owners": ["{ME}"]}]}
        self.assertEqual(pick_team(data, "{ME}", None), 2)
        self.assertEqual(pick_team(data, "{ME}", "1"), 1)
        with self.assertRaises(SystemExit):
            pick_team(data, "{ME}", "9")
        with self.assertRaises(SystemExit):
            pick_team(data, "", None)

    def test_accuracy_scores_finished_periods_only(self):
        good = player(1, "Good", 2, [stat(w, 1, 15) for w in range(1, 6)] + [stat(w, 0, 12) for w in range(1, 6)])
        bad = player(2, "Bad", 2, [stat(w, 1, 5) for w in range(1, 6)] + [stat(w, 0, 6) for w in range(1, 6)])
        text = output(accuracy, FakeLeague("ffl", settings(), {2: [(2, good), (20, bad)]}), None)
        self.assertIn("8 player results, periods 1-4", text)
        self.assertRegex(text, r"all\s+8\s+10\.0\s+9\.0\s+\+1\.0\s+2\.0")
        self.assertRegex(text, r"any gap\s+ESPN\s+100% of 1")

    def test_config_file_is_optional_and_parsed(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "credentials.env"
            self.assertEqual(load_config(path), {})
            path.write_text('# note\nexport FFL_LEAGUE_ID="12"\nESPN_SWID={ABC}\n')
            self.assertEqual(load_config(path), {"FFL_LEAGUE_ID": "12", "ESPN_SWID": "{ABC}"})


if __name__ == "__main__":
    unittest.main()
