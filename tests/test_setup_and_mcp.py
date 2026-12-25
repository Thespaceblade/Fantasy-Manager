import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from fantasy_manager import cli, mcp_server
from fantasy_manager.mcp_server import BackgroundPlan, league_text

LINK = "https://fantasy.espn.com/basketball/team?leagueId=111&teamId=2&seasonId=2027"


class ConfigureTests(unittest.TestCase):
    def configure(self, *argv):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(cli, "install_operations", return_value="ops"):
            path = Path(d) / "config.json"
            cli.execute(["--config", str(path), "configure", *argv])
            return json.loads(path.read_text())

    def test_team_link_fills_everything_in(self):
        self.assertEqual(self.configure(LINK), {"leagueId": "111", "teamId": 2, "season": 2027})

    def test_flags_still_work_and_override_the_link(self):
        self.assertEqual(self.configure("--league-id", "5", "--team-id", "6", "--season", "2026"),
                         {"leagueId": "5", "teamId": 6, "season": 2026})
        self.assertEqual(self.configure(LINK, "--team-id", "9")["teamId"], 9)

    def test_incomplete_or_wrong_links_are_refused(self):
        with self.assertRaisesRegex(ValueError, "--team-id, --season"):
            self.configure("https://fantasy.espn.com/basketball/league?leagueId=111")
        for bad in ("https://fantasy.espn.com/football/team?leagueId=1&teamId=2&seasonId=2027",
                    "https://example.com/basketball/team?leagueId=1&teamId=2&seasonId=2027"):
            with self.assertRaisesRegex(ValueError, "team page link"):
                self.configure(bad)


class BackgroundPlanTests(unittest.TestCase):
    def test_slow_build_reports_running_then_ready_and_is_built_once(self):
        gate, calls = threading.Event(), []

        def build():
            calls.append(1)
            gate.wait(5)
            return "# roadmap"

        plan = BackgroundPlan(build, wait=0.01)
        self.assertEqual(plan.get()["status"], "running")
        self.assertEqual(plan.get(refresh=True)["status"], "running")   # does not start a second copy
        gate.set()
        plan.thread.join(5)
        self.assertEqual(plan.get()["roadmap"], "# roadmap")
        self.assertEqual(len(calls), 1)

    def test_refresh_and_age_rebuild(self):
        now, calls = [0.0], []
        plan = BackgroundPlan(lambda: calls.append(1) or len(calls), wait=5, max_age=100, clock=lambda: now[0])
        self.assertEqual([plan.get()["roadmap"], plan.get()["roadmap"]], [1, 1])
        self.assertEqual(plan.get(refresh=True)["roadmap"], 2)
        now[0] = 101
        self.assertEqual(plan.get()["roadmap"], 3)

    def test_error_is_raised_once_then_retried(self):
        results = [ValueError("not logged in"), "ok"]

        def build():
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        plan = BackgroundPlan(build, wait=5)
        with self.assertRaisesRegex(RuntimeError, "not logged in"):
            plan.get()
        self.assertEqual(plan.get()["roadmap"], "ok")


class LeagueTextTests(unittest.TestCase):
    def test_report_is_captured_and_exits_become_errors(self):
        real = io.StringIO()
        with contextlib.redirect_stdout(real), mock.patch.object(mcp_server.league, "main", lambda a: print("hi", a[0])):
            self.assertEqual(league_text("report"), "hi report\n")
        self.assertEqual(real.getvalue(), "")           # nothing leaks into the MCP stream
        with mock.patch.object(mcp_server.league, "main", side_effect=SystemExit("pass --team")):
            with self.assertRaisesRegex(ValueError, "pass --team"):
                league_text("report")
        with self.assertRaisesRegex(ValueError, "invalid choice"):
            league_text("report", "--sport", "chess")


if __name__ == "__main__":
    unittest.main()
