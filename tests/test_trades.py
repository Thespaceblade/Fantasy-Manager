import copy
import json
import random
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from fantasy_manager import cli, trades
from fantasy_manager.client import TRADE_SHAPES, operation_spec, trade_name
from fantasy_manager.manager import Manager, pending_trades
from fantasy_manager.trades import Book, best_lineup, find, fits, looks, score_trade, win_chance

NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def info(pid, value, slots=(0,), days=range(1, 15), **extra):
    return {"id": pid, "name": f"Player {pid}", "nba": pid, "value": value, "play": 1.0, "days": set(days),
            "slots": set(slots), "status": "ACTIVE", "out": False, "returns": None, "season": value, "recent": value,
            "last5": value, "preseason": value, "minutes": 30, "last5Minutes": 30, "seasonMinutes": 30,
            "gamesPlayed": 30, "games": 14, **extra}


def book(*players, fillers=(), slots=(0, 0), limit=3):
    return Book({p["id"]: p for p in players}, range(1, 15), list(slots), limit, fillers)


def side(*ids, ir=()):
    return {"active": set(ids), "ir": set(ir)}


class LineupTests(unittest.TestCase):
    def test_matches_brute_force(self):
        def brute(players, slots, k=0, used=frozenset()):
            if k == len(players):
                return 0
            best = brute(players, slots, k + 1, used)
            for s, slot in enumerate(slots):
                if s not in used and slot in players[k][1]:
                    best = max(best, players[k][0] + brute(players, slots, k + 1, used | {s}))
            return best
        rng = random.Random(1)
        for _ in range(150):
            slots = [rng.choice([0, 1, 2, 3, 11]) for _ in range(3)]
            players = [(rng.randint(1, 50), {11, *rng.sample([0, 1, 2, 3], 2)}) for _ in range(5)]
            self.assertEqual(best_lineup(players, slots), brute(players, slots))


class ScoreTests(unittest.TestCase):
    def test_team_need_beats_raw_average(self):
        # Two centers for one center spot: a worse guard who starts helps more than a better center who sits.
        b = book(info(1, 40, (4,)), info(2, 35, (4,)), info(3, 38, (4,)), info(4, 25, (0,)), slots=(4, 0))
        self.assertAlmostEqual(score_trade(b, side(1, 2), side(3, 4), [2], [4])["gain"], 25 * 7)
        self.assertAlmostEqual(score_trade(b, side(1, 2), side(3, 4), [2], [3])["gain"], 0)

    def test_two_for_one_is_not_credited_for_a_free_pickup(self):
        # P9 is free and better than P2, so only the P1 -> P5 upgrade belongs to the trade.
        b = book(info(1, 30), info(2, 10), info(5, 40), info(6, 5), info(9, 25), fillers=[9], limit=2)
        t = score_trade(b, side(1, 2), side(5, 6), [1, 2], [5])
        self.assertEqual(t["added"], [9])
        self.assertAlmostEqual(t["gain"], (40 + 25 - 30 - 25) * 7)

    def test_receiving_more_players_costs_the_least_useful_or_the_named_one(self):
        b = book(info(1, 30), info(2, 10), info(3, 20), info(5, 25), info(6, 24), limit=3)
        self.assertEqual(score_trade(b, side(1, 2, 3), side(5, 6), [1], [5, 6])["dropped"], [2])
        self.assertEqual(score_trade(b, side(1, 2, 3), side(5, 6), [1], [5, 6], [3])["dropped"], [3])

    def test_player_out_all_season_adds_nothing(self):
        b = book(info(1, 30), info(5, 60, days=(), out=True))
        self.assertLess(score_trade(b, side(1), side(5), [1], [5])["gain"], 0)

    def test_chance_and_looks(self):
        self.assertAlmostEqual(win_chance(0, [10, 10]), 0.5)
        self.assertGreater(win_chance(20, [10]), win_chance(20, [30]))
        self.assertAlmostEqual(looks(info(1, 30, preseason=None)), 30)

    def test_modes(self):
        good = {"gain": 20, "theirs": -5, "chance": 0.9, "looks": 0}
        self.assertTrue(fits(good, "plusplus"))
        self.assertFalse(fits({**good, "chance": 0.7}, "plusplus"))
        self.assertTrue(fits({**good, "chance": 0.7}, "plusplus", min_chance=0.6))
        self.assertFalse(fits({**good, "gain": 20}, "balanced"))
        self.assertTrue(fits({**good, "gain": 5}, "balanced"))
        self.assertEqual([trades.mode_name(m) for m in ("+", "++", "balanced")], ["plus", "plusplus", "balanced"])
        self.assertRaises(ValueError, trades.mode_name, "steal")


class FindTests(unittest.TestCase):
    def setUp(self):
        # P5 is better than he looks (weak preseason); P1 looks better than he is.
        self.book = book(info(1, 30, preseason=45), info(2, 28), info(5, 40, preseason=30, minutes=33),
                         info(6, 20, minutes=18), info(7, 41, out=True, preseason=30),
                         info(9, 22), fillers=[9])
        self.args = (self.book, side(1, 2), {2: side(5, 6, 7)})

    def test_finds_the_undervalued_player_and_respects_settings(self):
        self.assertEqual([(t["give"], t["get"]) for t in find(*self.args, max_give=1, max_get=1)][0], ([1], [5]))
        self.assertEqual(find(*self.args, keep=[1, 2]), [])
        self.assertEqual(find(*self.args, min_minutes=34), [])
        self.assertEqual(find(*self.args, position=4), [])
        self.assertTrue(all(2 in t["give"] for t in find(*self.args, give=[2])))
        self.assertFalse(any(7 in t["get"] for t in find(*self.args)))
        self.assertTrue(any(7 in t["get"] for t in find(*self.args, allow_injured=True)))
        self.assertRaises(ValueError, find, *self.args, max_give=4)

    def test_names_must_be_unambiguous(self):
        self.assertEqual(trades.resolve(self.book, {1, 2}, ["player 1"]), [1])
        self.assertRaises(ValueError, trades.resolve, self.book, {1, 2}, ["player"])
        self.assertRaises(ValueError, trades.resolve, self.book, {1, 2}, ["5"])
        self.assertRaises(ValueError, trades.resolve_team, {1: "Me", 2: "A", 3: "AB"}, "a", 1)

    def test_free_upgrade_is_listed(self):
        b = book(info(1, 30), info(2, 10), info(9, 25), fillers=[9], limit=2)
        self.assertEqual([(u["add"], u["drop"]) for u in trades.free_upgrades(b, side(1, 2))], [("Player 9", "Player 2")])


def entry(pid, slot=0):
    return {"playerId": pid, "lineupSlotId": slot, "playerPoolEntry": {"tradeLocked": False, "player": {
        "id": pid, "fullName": f"Player {pid}", "droppable": pid != 3}}}


class FakeClient:
    """Fills the real templates the way the backend does."""
    def __init__(self):
        self.config = {"leagueId": "123", "teamId": 1, "season": 2027}
        self.sent, self.tamper, self.lose = [], False, False
        self.snapshot = {"scoringPeriodId": 72, "teams": [
            {"id": 1, "name": "Mine", "roster": {"entries": [entry(1), entry(2), entry(3), entry(4, 13)]}},
            {"id": 2, "name": "Other", "roster": {"entries": [entry(5), entry(6)]}}],
            "settings": {"rosterSettings": {"lineupSlotCounts": {"0": 2, "12": 1, "13": 1}},
                         "tradeSettings": {"deadlineDate": 1803056400000}}}

    def read(self, operation, **_):
        assert operation == "leagueSnapshot"
        return copy.deepcopy(self.snapshot)

    def call(self, operation, apply=False, **args):
        spec = operation_spec(operation)
        values = {**args, "teamId": 1, "season": 2027, "leagueId": "123"}
        assert {p["name"] for p in spec["params"]} == set(values)
        body = json.loads(spec["request"]["body"])
        for slot in spec["slots"]:
            if slot["at"][0] == "body":
                *path, last = slot["at"][1][6:].split("/")
                node = body
                for step in path:
                    node = node[int(step)] if isinstance(node, list) else node[step]
                assert last in node
                node[last] = values[slot["param"]]
        if self.tamper:
            body["items"][0]["playerId"] = 99
        if not apply:
            return {"dry": True, "request": {"method": "POST", "body": json.dumps(body), "url":
                "https://lm-api-writes.fantasy.espn.com/apis/v3/games/fba/seasons/2027/segments/0/leagues/123/transactions/"}}
        self.sent.append(body)
        if self.lose:
            raise RuntimeError("Response lost")
        if body["executionType"] == "CANCEL":
            self.snapshot["pendingTransactions"] = []
        else:
            self.snapshot["pendingTransactions"] = [{**body, "id": "offer-1", "status": "PENDING"}]
        return {"write": "accepted", "data": {}}


class ProposeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client = FakeClient()
        self.journal = Path(tmp.name) / "journal.jsonl"
        self.manager = Manager(self.client, self.journal)

    def propose(self, give=(1,), get=(5,), drops=(), **kwargs):
        return self.manager.propose_trade(kwargs.pop("to", 2), give, get, drops, now=kwargs.pop("now", NOW), **kwargs)

    def test_preview_sends_nothing_and_matches_espn_format(self):
        result = self.propose()
        self.assertEqual((result["sent"], self.client.sent), (False, []))
        self.assertEqual(result["body"], {
            "isLeagueManager": False, "teamId": 1, "type": "TRADE_PROPOSAL", "scoringPeriodId": 72,
            "executionType": "EXECUTE", "expirationDate": int(NOW.timestamp() * 1000) + 2 * 86_400_000,
            "items": [{"playerId": 1, "type": "TRADE", "fromTeamId": 1, "toTeamId": 2},
                      {"playerId": 5, "type": "TRADE", "fromTeamId": 2, "toTeamId": 1}]})
        self.assertFalse(self.journal.exists())

    def test_apply_sends_once_reads_back_and_will_not_repeat(self):
        self.assertTrue(self.propose(apply=True)["readback"]["verified"])
        self.assertEqual(self.propose(apply=True)["status"], "already_reflected")
        self.assertEqual(len(self.client.sent), 1)
        with self.assertRaisesRegex(ValueError, "already in an open offer"):
            self.propose(get=(6,), apply=True)
        self.assertTrue(self.manager.cancel_trade("offer-1", apply=True)["readback"]["verified"])
        self.assertEqual(self.client.sent[-1]["relatedTransactionId"], "offer-1")

    def test_lost_response_is_not_retried(self):
        self.client.lose = True
        self.assertRaises(RuntimeError, self.propose, apply=True)
        self.assertEqual(len(self.client.sent), 1)
        self.assertEqual(json.loads(self.journal.read_text().splitlines()[-1])["phase"], "sending")

    def test_changed_request_is_refused(self):
        self.client.tamper = True
        with self.assertRaisesRegex(ValueError, "differs"):
            self.propose(apply=True)
        self.assertEqual(self.client.sent, [])

    def test_bad_offers_are_refused(self):
        late = datetime(2027, 3, 1, tzinfo=timezone.utc)
        for problem, kwargs in {"deadline": {"now": late}, "no longer": {"get": (9,)}, "another team": {"to": 1},
                                "1 to 7": {"days": 9}, "over the limit": {"get": (5, 6)}, "twice": {"give": (1, 1)},
                                "1 to 3": {"drops": (2,)}, "not allow dropping": {"get": (5, 6), "drops": (3,)}}.items():
            with self.subTest(problem), self.assertRaisesRegex(ValueError, problem):
                self.propose(apply=True, **kwargs)
        self.assertEqual(self.client.sent, [])
        self.assertRaises(ValueError, self.manager.cancel_trade, "someone-elses")

    def test_two_for_one_and_ir_player_fit(self):
        self.assertEqual(len(self.propose(give=(1, 2))["body"]["items"]), 3)
        with self.assertRaisesRegex(ValueError, "over the limit"):    # P4 is on IR, so no active spot opens
            self.propose(give=(4,))
        self.assertEqual(self.propose(get=(5, 6), drops=(2,))["body"]["items"][-1],
                         {"playerId": 2, "type": "DROP", "fromTeamId": 1})

    def test_every_shape_has_a_template(self):
        for shape in TRADE_SHAPES:
            self.assertFalse(operation_spec(trade_name(*shape))["readOnly"])

    def test_offers_from_other_teams_are_ignored_or_received(self):
        self.client.snapshot["pendingTransactions"] = [
            {"id": "x", "type": "TRADE_PROPOSAL", "status": "PENDING", "executionType": "EXECUTE", "teamId": 3,
             "items": [{"playerId": 7, "type": "TRADE", "fromTeamId": 3, "toTeamId": 2}]}]
        self.assertEqual(pending_trades(self.client.snapshot, 1), [])


class CommandTests(unittest.TestCase):
    def run_cli(self, *argv, gain=10.0, drops=()):
        report = {"teamId": 2, "give": [{"id": 1}], "get": [{"id": 5}], "yourGainPerWeek": gain, "dropIds": list(drops)}
        with mock.patch.object(cli, "load_config", lambda path: {"teamId": 1, "season": 2027, "leagueId": "1"}), \
                mock.patch.object(trades, "evaluate", lambda *a, **k: report), \
                mock.patch.object(Manager, "propose_trade", autospec=True, return_value={}) as send:
            cli.execute(["trade", "propose", "--to", "Other", "--give", "1", "--get", "5", *argv])
        return send

    def test_sends_only_with_apply_and_only_named_drops(self):
        self.assertFalse(self.run_cli().call_args.kwargs["apply"])
        send = self.run_cli("--apply", "--drop", "2", drops=[2, 3])
        self.assertTrue(send.call_args.kwargs["apply"])
        self.assertEqual(send.call_args.args[4], [2])
        self.assertEqual(self.run_cli(drops=[3]).call_args.args[4], [])

    def test_losing_offer_needs_an_explicit_flag(self):
        with self.assertRaisesRegex(ValueError, "allow-loss"):
            self.run_cli("--apply", gain=-5.0)
        self.assertTrue(self.run_cli("--apply", "--allow-loss", gain=-5.0).called)

    def test_raw_call_cannot_send_trades(self):
        with mock.patch.object(cli, "load_config", lambda path: {"teamId": 1, "season": 2027, "leagueId": "1"}), \
                self.assertRaisesRegex(ValueError, "fbm trade"):
            cli.execute(["call", "proposeTrade_1_1_0", "--apply"])


if __name__ == "__main__":
    unittest.main()
