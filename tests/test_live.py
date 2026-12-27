import unittest
from datetime import datetime
from fantasy_manager.forecast import pergame_estimator
from fantasy_manager.live import game_share, is_locked, score_now, share_left, split_lineup
from fantasy_manager.roadmap import ET, look_ahead, outlook, plan_moves, worthwhile_returns


def status(state, period=0, clock=0.0):
    return {"type": {"state": state}, "period": period, "clock": clock}


class ShareTests(unittest.TestCase):
    def test_share_left_follows_the_game_clock(self):
        self.assertEqual(share_left(status("pre")), 1.0)
        self.assertEqual(share_left(status("post", 4)), 0.0)
        self.assertEqual(share_left(status("in", 1, 720.0)), 1.0)
        self.assertEqual(share_left(status("in", 2, 0.0)), 0.5)               # halftime
        self.assertEqual(share_left(status("in", 4, 288.0)), 0.1)
        self.assertAlmostEqual(share_left(status("in", 5, 288.0)), 0.1)       # overtime adds only its own clock

    def test_game_share_falls_back_to_time_since_tipoff(self):
        now = datetime(2026, 12, 27, 20, 15, tzinfo=ET)
        tip = lambda h: {"id": 1, "date": int(datetime(2026, 12, 27, h, tzinfo=ET).timestamp() * 1000)}
        self.assertEqual(game_share(tip(19), {1: 0.25}, now), 0.25)           # the scoreboard wins
        self.assertEqual(game_share(tip(19), {}, now), 0.5)                   # 75 of 150 minutes
        self.assertEqual(game_share(tip(21), {}, now), 1.0)
        self.assertEqual(game_share(tip(15), {}, now), 0.0)
        self.assertTrue(is_locked([tip(19)], {1: 1.0}, now))                  # tip time has passed
        self.assertFalse(is_locked([tip(21)], {}, now))
        self.assertFalse(is_locked([], {}, now))


class LineupTests(unittest.TestCase):
    def test_locked_starters_keep_their_slot_and_locked_bench_is_out(self):
        starters, movable, free = split_lineup([1, 2, 3], {1, 2}, {1: 11, 2: 12, 3: 0}, [0, 11, 11])
        self.assertEqual((starters, movable, free), ([1], [3], [0, 11]))
        # A free agent whose game has started has no slot, so he adds nothing tonight.
        self.assertEqual(split_lineup([9], {9}, {}, [0])[0], [])


class ScoreTests(unittest.TestCase):
    def test_todays_points_are_counted_once(self):
        live = {"totalPoints": 1011, "totalPointsLive": 1198, "pointsByScoringPeriod": {"67": 182, "68": 187}}
        self.assertEqual(score_now(live, 68), (1011, 187))
        final = {"totalPoints": 1198, "totalPointsLive": 1198, "pointsByScoringPeriod": {"68": 187}}
        self.assertEqual(score_now(final, 68), (1011, 187))                   # ESPN has already rolled it in
        self.assertEqual(score_now({"totalPoints": 0}, 70), (0, 0))

    def test_outlook_shows_the_whole_day_but_projects_only_the_rest(self):
        o = outlook(1198, 1049, {68: 100, 69: 296}, {68: 103, 69: 313}, 25, (187, 294))
        self.assertEqual((o["leadNow"], o["finalMe"], o["finalOpponent"], o["margin"]), (149, 1594, 1465, 129))
        self.assertEqual(o["days"][68], {"me": 287, "opponent": 397, "leadAfter": 146})
        self.assertEqual(o["days"][69], {"me": 296, "opponent": 313, "leadAfter": 129})


class EstimatorTests(unittest.TestCase):
    def test_todays_partial_box_scores_do_not_touch_tomorrow(self):
        def row(period, points, minutes):
            return {"statSplitTypeId": 5, "seasonId": 2027, "scoringPeriodId": period, "externalId": str(period),
                    "proTeamId": 1, "stats": {"40": minutes, "0": points}}
        game = {"homeProTeamId": 1, "awayProTeamId": 2}
        schedule = [{"id": 1, "proGamesByScoringPeriod": {str(d): [dict(game, id=d)] for d in range(1, 6)}}]
        rules = [{"statId": 0, "points": 1}]
        full = [row(d, 30, 30) for d in (1, 2, 3)]
        playing = {"id": 1, "fullName": "Playing", "proTeamId": 1, "stats": full + [row(4, 2, 8)]}
        waiting = {"id": 2, "fullName": "Waiting", "proTeamId": 1, "stats": list(full)}
        est = pergame_estimator([playing, waiting], schedule, 2027, rules, 5, current=4)
        self.assertAlmostEqual(est(playing, game, None)[0], 30 * 0.93)
        self.assertAlmostEqual(est(waiting, game, None)[0], 30 * 0.93)
        old = pergame_estimator([playing, waiting], schedule, 2027, rules, 5)
        self.assertLess(old(waiting, game, None)[0], 20)                      # what went wrong before


class PlannerTests(unittest.TestCase):
    def test_locked_players_are_not_dropped_today(self):
        value = {1: 5, 2: 1, 3: 2, 5: 10}
        run = lambda locked: plan_moves([1, 2], {1}, {2, 3}, {}, lambda d: [5], lambda ids, d: sum(value[i] for i in ids),
                                        1, roster_limit=3, locked=frozenset(locked))[1]["moves"]
        self.assertEqual(run([]), [{"period": 1, "add": 5, "drop": 2}])
        self.assertEqual(run([2]), [{"period": 1, "add": 5, "drop": 3}])
        self.assertEqual(run([2, 3])[0]["period"], 2)                         # waits a day

    def test_uncertain_ir_return_waits_unless_it_helps(self):
        worth = {7: -41, 8: 30}
        points = lambda back: 1460 + sum(worth[p] for p in back)
        self.assertEqual(worthwhile_returns({7: 71, 8: 72}, points), ({8: 72}, {7: 71}))
        self.assertEqual(worthwhile_returns({}, points), ({}, {}))

    def test_look_ahead_never_costs_this_week(self):
        nxt = {None: 0, (5, 2): 20, (5, 3): 30, (6, 2): 10, (6, 3): 0.5, (7, 2): 40}
        this = {None: 0, (5, 2): 3, (5, 3): -4, (6, 2): 0, (6, 3): 9, (7, 2): 1}
        key = lambda a, y: None if a is None else (a, y)
        rows = look_ahead([5, 6, 7], [2, 3], lambda a, y: nxt.get(key(a, y), 0), lambda a, y: this.get(key(a, y), 0),
                          allowed=lambda a, y: a != 7)
        self.assertEqual([(r["add"], r["drop"], r["nextWeek"], r["thisWeek"]) for r in rows],
                         [(5, 2, 20, 3), (6, 2, 10, 0)])


if __name__ == "__main__":
    unittest.main()
