import unittest
from datetime import date, datetime
from fantasy_manager.roadmap import (about_availability, alternatives, is_droppable, outlook, outlook_lines, period_date, simulate, ET, markdown, plan_moves, recommended_adds,
                                                streak, win_probability)

# Toy league: roster limit 4. Core players 1 and 2; droppable 3; player 9 is on IR and back on day 3.
# Free agent 5 plays days 1-2, free agent 6 plays days 3-4.
VALUES = {1: 5, 2: 5, 3: 1, 9: 20, 5: 10, 6: 8}


def day_value(ids, d):
    assert len(ids) <= 4, f"roster over the limit on day {d}: {sorted(ids)}"
    return sum(VALUES[i] for i in ids if not (i == 5 and d > 2) and not (i == 6 and d < 3))


def run(max_adds=3, candidates=(5, 6)):
    return plan_moves([1, 2, 3, 4], {1, 2}, {3}, {9: 3}, lambda d: list(candidates), day_value, max_adds,
                      roster_limit=4)


class PlanTests(unittest.TestCase):
    def test_every_add_count_is_reported_and_never_worse(self):
        out = run()
        self.assertEqual(sorted(out), [0, 1, 2, 3])
        points = [out[k]["points"] for k in range(4)]
        self.assertEqual(points, sorted(points))
        self.assertEqual(out[0]["points"], 4 * 10 + 4 * 1 + 2 * 20)  # core + droppable + IR return

    def test_ir_return_gets_a_spot_on_its_day(self):
        moves = run(1)[1]["moves"]
        self.assertIn({"period": 1, "add": 5, "drop": None}, moves)          # open spot, no drop
        self.assertIn({"period": 3, "activate": True, "drop": 5}, moves)     # room for player 9

    def test_add_and_ir_return_on_same_day_needs_two_drops(self):
        moves = run(2)[2]["moves"]
        day3 = [m for m in moves if m["period"] == 3]
        self.assertEqual(len(day3), 2)
        self.assertEqual({m["drop"] for m in day3}, {3, 5})
        self.assertTrue(any(m.get("add") == 6 and m["drop"] is not None for m in day3))

    def test_at_most_one_add_per_day_and_no_re_adds(self):
        for plan in run().values():
            adds = [m for m in plan["moves"] if m.get("add")]
            self.assertEqual(len({m["period"] for m in adds}), len(adds))
            dropped = [m["drop"] for m in plan["moves"] if m.get("drop")]
            for m in adds:
                earlier = [x["drop"] for x in plan["moves"] if x.get("drop") and x["period"] < m["period"]]
                self.assertNotIn(m["add"], earlier)
            self.assertEqual(len(dropped), len(set(dropped)))

    def test_simulate_matches_planner_and_alternatives_rank_others(self):
        plan = run(1)[1]
        self.assertAlmostEqual(simulate([1, 2, 3, 4], {1, 2}, {3}, {9: 3}, day_value, plan["moves"]), plan["points"])
        alts = alternatives([1, 2, 3, 4], {1, 2}, {3}, {9: 3}, day_value, plan["moves"], lambda d: [5, 6])
        (i, rows), = alts.items()
        self.assertEqual([c for _, c in rows], [6])
        self.assertLess(rows[0][0], 0)                       # the planner's pick is better

    def test_core_players_are_never_dropped(self):
        for plan in run().values():
            self.assertFalse({m.get("drop") for m in plan["moves"]} & {1, 2})


class RuleTests(unittest.TestCase):
    def test_win_probability(self):
        self.assertAlmostEqual(win_probability(0, 50), 0.5)
        # A 4-day margin is ~32 player-games; calibrated, it misses by about 100 (one sd).
        self.assertAlmostEqual(win_probability(100, 32), 0.84, places=2)
        self.assertLess(win_probability(136, 32), 0.93)          # a +136 lead is not a 96% lock
        self.assertLess(win_probability(-100, 32), 0.2)
        self.assertEqual(win_probability(5, 0), 1.0)

    def test_recommended_adds_holds_reserve_when_comfortable(self):
        margins = {0: 27, 1: 103, 2: 120, 3: 142, 4: 169, 5: 185, 6: 200}
        self.assertEqual(recommended_adds(margins, 6), 3)     # +150 needs 4 (only 2 left in reserve): hold 3, take the best of 0-3
        margins = {0: 160, 1: 200}
        self.assertEqual(recommended_adds(margins, 6), 0)     # already safe

    def test_reserve_never_exceeds_days_left_to_use_it(self):
        margins = {0: 56, 1: 101, 2: 138, 3: 165, 4: 181}
        self.assertEqual(recommended_adds(margins, 4), 1)                 # no day limit: hold 3
        self.assertEqual(recommended_adds(margins, 4, days_left=4), 2)    # 4 days left: hold 2
        self.assertEqual(recommended_adds(margins, 4, days_left=2), 3)    # weekend: reserve 0 -> +165 safe

    def test_recommended_adds_goes_all_in_when_behind(self):
        self.assertEqual(recommended_adds({0: -120, 1: -80, 2: -40, 3: -10}, 3), 3)

    def test_recent_form_protects_from_drops(self):
        self.assertTrue(is_droppable(24.0, 25.0, 25.6))
        self.assertTrue(is_droppable(26.5, 30.8, 25.6))        # can go, but only for someone as good
        self.assertFalse(is_droppable(30.0, 31.4, 25.6))       # well above streamers: core
        self.assertTrue(is_droppable(None, None, 23.0))

    def test_no_second_add_on_a_day_already_used(self):
        out = plan_moves([1, 2, 3, 4], {1, 2}, {3}, {9: 3}, lambda d: [5, 6], day_value, 3, roster_limit=4,
                         no_add_days=frozenset({1}))
        for plan in out.values():
            self.assertFalse(any(m.get("add") and m["period"] == 1 for m in plan["moves"]))

    def test_swap_guard_blocks_downgrades(self):
        out = plan_moves([1, 2, 3, 4], {1, 2}, {3}, {9: 3}, lambda d: [5, 6], day_value, 3, roster_limit=4,
                         allowed=lambda add, drop: drop != 3)    # player 3 may not be swapped out
        for plan in out.values():
            self.assertFalse(any(m.get("add") and m.get("drop") == 3 for m in plan["moves"]))

    def test_streak(self):
        rows = [{"points": 20, "minutes": 25}] * 10 + [{"points": 30, "minutes": 32}] * 5
        s = streak(rows)
        self.assertEqual(s["tag"], "hot")
        self.assertEqual(s["last5"], 30)
        self.assertIsNone(streak(rows[:6]))

    def test_availability_news_filter(self):
        self.assertTrue(about_availability("Brunson is questionable for Monday's game (wrist)"))
        self.assertTrue(about_availability("Johnson (ankle) won't play Monday"))
        self.assertFalse(about_availability("Maxey racked up 29 points and three steals"))

    def test_outlook_runs_the_lead_forward(self):
        o = outlook(350, 111, {5: 100, 6: 50}, {5: 200, 6: 60}, 16)
        self.assertEqual((o["leadNow"], o["finalMe"], o["finalOpponent"], o["margin"]), (239, 500, 371, 129))
        self.assertEqual([v["leadAfter"] for v in o["days"].values()], [139, 129])
        self.assertEqual(o["likelyRange"], [59, 199])              # +/- 17.5 * sqrt(16)
        self.assertEqual(o["verdict"], "in great shape")
        self.assertEqual(outlook(0, 0, {1: 10}, {1: 10}, 4)["verdict"], "a toss-up")
        self.assertEqual(outlook(0, 100, {1: 10}, {1: 10}, 4)["verdict"], "well behind")
        self.assertEqual(outlook(90, 80, {}, {}, 0)["winProbability"], 1.0)
        text = "\n".join(outlook_lines({"outlook": o, "days": {5: {"date": "2026-12-22"}}}))
        self.assertIn("How you're doing", text)
        self.assertIn("| 2026-12-22 | 100 | 200 | +139 |", text)
        self.assertEqual(outlook_lines({}), [])

    def test_period_date_comes_from_games_not_the_clock(self):
        tip = lambda *a: {"date": int(datetime(*a, tzinfo=ET).timestamp() * 1000)}
        schedule = [{"proGamesByScoringPeriod": {"65": [tip(2026, 12, 23, 22)], "67": [tip(2026, 12, 25, 12)]}},
                    {"proGamesByScoringPeriod": {"65": [tip(2026, 12, 23, 19)]}}]
        clock = date(2026, 12, 25)                                      # 12:49am, ESPN still on period 66
        self.assertEqual(period_date(66, schedule, clock), date(2026, 12, 24))   # a day with no games
        self.assertEqual(period_date(67, schedule, clock), date(2026, 12, 25))
        self.assertEqual(period_date(70, schedule, clock), date(2026, 12, 28))
        self.assertEqual(period_date(66, [], clock), clock)

    def test_markdown_renders(self):
        report = {"generatedAt": "2026-12-14T12:00-05:00", "recommendedAdds": 1, "method": "m",
                  "matchup": {"period": 9, "opponent": "Opp", "scoreSoFar": {"me": 0, "opponent": 0},
                              "addsUsed": 0, "addsRemaining": 7, "openRosterSpots": 1,
                              "irReturningThisWeek": {}, "opponentAddsLast14Days": 2},
                  "scenarios": [{"adds": 0, "me": 1, "opponent": 2, "margin": -1, "winProbability": 0.995},
                                {"adds": 1, "me": 3, "opponent": 2, "margin": 1, "winProbability": 0.5}],
                  "plan": [{"day": "Mon", "action": "add", "add": "A", "drop": None, "tipoff": None,
                            "command": "fbm call addFreeAgent playerId=1 scoringPeriodId=56"}],
                  "days": {56: {"date": "2026-12-14", "myPlayersWithGames": 9, "openStartingSlots": 1,
                                "opponentProjected": 300}},
                  "players": []}
        text = markdown(report)
        self.assertIn("← recommended", text)
        self.assertIn(">99%", text)
        self.assertIn("into the open spot", text)


if __name__ == "__main__":
    unittest.main()
