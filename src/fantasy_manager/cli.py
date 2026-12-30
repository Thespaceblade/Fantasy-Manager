"""Command-line entry point; all account changes are previews unless --apply is given."""
import argparse
import json
import os
from pathlib import Path
import sys
from .client import Client, install_operations, is_trade, operation_spec, templates
from .forecast import project
from .pergame import Params, evaluate, fetch_players
from .stream import plan as stream_plan
from .transactions import fetch_topics, parse, summarize
from .manager import period_days
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo
from .manager import Manager, counters, pending_trades

CONFIG = Path.home() / ".config" / "fantasy-basketball-manager" / "config.json"


def load_config(path):
    try:
        config = json.loads(Path(path).read_text())
    except FileNotFoundError as exc:
        raise ValueError("Set your team first: fbm configure \"YOUR ESPN TEAM PAGE LINK\"") from exc
    for k in ("leagueId", "teamId", "season"):
        if int(config[k]) <= 0:
            raise ValueError("Config values must be positive: " + k)
    config["leagueId"] = str(config["leagueId"])
    config["teamId"], config["season"] = int(config["teamId"]), int(config["season"])
    return config


def parse_team_url(url):
    """League, team and season from an ESPN basketball team link."""
    parts = urlparse(url)
    if parts.hostname != "fantasy.espn.com" or not parts.path.startswith("/basketball/"):
        raise ValueError("Paste your team page link from fantasy.espn.com/basketball")
    query = parse_qs(parts.query)
    return {name: int(query[key][0]) if query.get(key, [""])[0].isdigit() else None
            for name, key in (("league_id", "leagueId"), ("team_id", "teamId"), ("season", "seasonId"))}


def execute(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path, default=CONFIG)
    sub = p.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("configure", help="Save non-secret local league settings and install API operations")
    setup.add_argument("url", nargs="?", help="Your ESPN team page link, in quotes; fills in the options below")
    setup.add_argument("--league-id", type=int)
    setup.add_argument("--team-id", type=int)
    setup.add_argument("--season", type=int, help="ESPN season-ending year, e.g. 2027 for 2026–27")
    sub.add_parser("install-operations", help="Install or update local API Anything operation templates")
    sub.add_parser("ops", help="List every operation and its arguments")
    call = sub.add_parser("call", help="Call a named operation (writes preview by default)")
    call.add_argument("operation")
    call.add_argument("args", nargs="*", help="Arguments as key=value")
    call.add_argument("--apply", action="store_true", help="Send an explicitly authorized write once after preflight")
    sub.add_parser("status", help="Live roster, matchup status, and acquisition counters")
    forecast = sub.add_parser("project", help="Project current matchup using forward stat forecasts")
    forecast.add_argument("--model", choices=("pergame", "espn"), default="pergame",
                          help="pergame (default): recent game logs + preseason prior; espn: ESPN preseason per-game forecast")
    forecast.add_argument("--minutes", type=Path, help="Optional JSON {date: YYYY-MM-DD, players: {ESPN_ID: minutes}}")
    test = sub.add_parser("backtest", help="Score the per-game model against completed games (public data, no login)")
    test.add_argument("--from-period", type=int, required=True, help="First daily scoring period to test")
    test.add_argument("--to-period", type=int, required=True, help="Last daily scoring period to test")
    forecast.add_argument("--exclude", type=int, nargs="*", default=[], help="Scenario: exclude these player IDs on future days")
    forecast.add_argument("--output", type=Path)
    history = sub.add_parser("transactions", help="League transaction history: adds and drops by team, newest first")
    history.add_argument("--days", type=int, default=30, help="How many days back to read (default 30)")
    history.add_argument("--team", type=int, help="Only this team ID")
    stream = sub.add_parser("stream", help="Rank free-agent add/drop pairs by lineup points added this matchup (read-only)")
    stream.add_argument("--from-period", type=int, help="First scoring period a pickup would count (default: today)")
    stream.add_argument("--minutes", type=Path, help="Optional day-of minutes JSON, same format as project --minutes")
    stream.add_argument("--top", type=int, default=10)
    stream.add_argument("--keep", type=int, nargs="*", default=[], help="Player IDs never to suggest dropping")
    stream.add_argument("--allow-downgrade", action="store_true",
                        help="Allow dropping a player with a clearly higher season average than the add")
    roadmap = sub.add_parser("plan", help="Weekly roadmap: projections, injuries, news, streaks and a day-by-day pickup plan (read-only)")
    roadmap.add_argument("--output-dir", type=Path, help="Also write roadmap-<date>.json and .md here")
    roadmap.add_argument("--next-week", action="store_true",
                         help="Plan the next matchup from today's rosters, and rank pickups you could make now for it")
    stash = sub.add_parser("stash", help="When to pick up injured free agents (and hold or cut your own), using ESPN return estimates")
    stash.add_argument("--top", type=int, default=12)
    trade = sub.add_parser("trade", help="Find, check, send or withdraw trades")
    trades = trade.add_subparsers(dest="trade", required=True)
    search = trades.add_parser("find", help="Search for trades that help you (read-only)")
    search.add_argument("--mode", default="plusplus", help="balanced, plus (+) or plusplus (++, the default)")
    search.add_argument("--to", nargs="*", default=[], help="Only these teams (names or IDs)")
    search.add_argument("--give", nargs="*", default=[], help="Every offer includes these players of yours (names or IDs)")
    search.add_argument("--get", nargs="*", default=[], help="Every offer asks for these players")
    search.add_argument("--keep", nargs="*", default=[], help="Never offer these players")
    search.add_argument("--max-give", type=int, default=2, help="Most players you send, 1-3 (default 2)")
    search.add_argument("--max-get", type=int, default=2, help="Most players you receive, 1-3 (default 2)")
    search.add_argument("--min-chance", type=float, help="Lowest chance of coming out ahead, 0-1 (default depends on mode)")
    search.add_argument("--min-minutes", type=float, default=0, help="Only target players expected to play this many minutes")
    search.add_argument("--position", help="At least one incoming player plays this: PG, SG, SF, PF, C, G or F")
    search.add_argument("--min-losses", type=int, default=0, help="Only teams with at least this many losses")
    search.add_argument("--include-injured", action="store_true", help="Also target players who are out")
    search.add_argument("--top", type=int, default=5)
    check = trades.add_parser("check", help="Score one trade, yours or one you were offered (read-only)")
    propose = trades.add_parser("propose", help="Preview a trade offer; --apply sends it to the other manager once")
    for one in (check, propose):
        one.add_argument("--to", required=True, help="The other team (name or ID)")
        one.add_argument("--give", nargs="+", required=True)
        one.add_argument("--get", nargs="+", required=True)
    for one in (search, check, propose):
        one.add_argument("--horizon", default="season", help="season (default), playoffs, or a number of weeks")
    for one in (search, check):
        one.add_argument("--markdown", action="store_true", help="Print a readable report instead of JSON")
    propose.add_argument("--drop", nargs="*", default=[], help="Who you drop if the trade overfills your roster")
    propose.add_argument("--expires", type=int, default=2, help="Days the offer stays open, 1-7 (default 2)")
    propose.add_argument("--allow-loss", action="store_true", help="Allow an offer the model scores against you")
    propose.add_argument("--apply", action="store_true", help="Send this offer once")
    trades.add_parser("offers", help="Your open offers, sent and received")
    withdraw = trades.add_parser("cancel", help="Preview withdrawing an offer; --apply withdraws it once")
    withdraw.add_argument("offer_id")
    withdraw.add_argument("--apply", action="store_true")
    compare = sub.add_parser("compare", help="Compare two saved fbm project outputs by team ID and scoring period")
    compare.add_argument("original", type=Path)
    compare.add_argument("current", type=Path)
    args = p.parse_args(argv)
    if args.command == "configure":
        if args.url:
            for name, value in parse_team_url(args.url).items():
                if getattr(args, name) is None:
                    setattr(args, name, value)
        missing = [f"--{n.replace('_', '-')}" for n in ("league_id", "team_id", "season") if getattr(args, n) is None]
        if missing:
            raise ValueError("Could not find " + ", ".join(missing) + "; pass it, or a team link that includes it")
        if min(args.league_id, args.team_id, args.season) <= 0:
            p.error("IDs and season must be positive")
        config = {"leagueId": str(args.league_id), "teamId": args.team_id, "season": args.season}
        args.config.parent.mkdir(parents=True, exist_ok=True)
        args.config.write_text(json.dumps(config, indent=2) + "\n")
        os.chmod(args.config, 0o600)
        return {"config": str(args.config), "operations": str(install_operations()),
                "login": "npx -y api-anything@0.4.0 login fantasy-basketball-manager --window"}
    if args.command == "install-operations":
        return {"operations": str(install_operations())}
    if args.command == "ops":
        internal = {"leagueId", "teamId", "season", "offset", *[f"statId{i}" for i in range(7)]}
        return [{"name": o["name"], "write": not o["readOnly"], "description": o.get("description"),
                 "args": [p["name"] for p in o["params"] if p["name"] not in internal]}
                for o in templates()["operations"] if not is_trade(o["name"])]
    if args.command == "compare":
        old, new = (json.loads(path.read_text()) for path in (args.original, args.current))
        if old["matchupId"] != new["matchupId"]:
            raise ValueError("Cannot compare different matchups")
        originals = {t["teamId"]: t for t in old["teams"]}
        result = []
        for t in new["teams"]:
            o = originals[t["teamId"]]; days = {d["period"]: d for d in o["days"]}
            result.append({"teamId": t["teamId"], "original": o["total"], "current": t["total"],
                "change": round(t["total"] - o["total"], 2),
                "days": [{"period": d["period"], "original": days[d["period"]]["points"],
                          "current": d["points"], "actual": d["actual"],
                          "change": round(d["points"] - days[d["period"]]["points"], 2)} for d in t["days"]]})
        return result
    config = load_config(args.config)
    client = Client(config)
    if args.command == "trade":
        return trade_command(args, client, config)
    if args.command == "status":
        s = client.read("leagueSnapshot")
        return {"scoringPeriodId": s["scoringPeriodId"], "status": s["status"],
                "counters": counters(s, config["teamId"], client.read("seasonCalendar"), client.read("nbaSchedule")),
                "lineup": client.read("lineup", scoringPeriodId=s["scoringPeriodId"])}
    if args.command == "transactions":
        if args.days <= 0:
            raise ValueError("--days must be positive")
        snapshot = client.read("leagueSnapshot")
        end = int(datetime.now(ZoneInfo("America/New_York")).timestamp() * 1000)
        topics = fetch_topics(client, end - args.days * 86_400_000, end)
        team_names = {t["id"]: t.get("name", str(t["id"])) for t in snapshot["teams"]}
        ids = {m.get("targetId") for t in topics if t.get("type") == "ACTIVITY_TRANSACTIONS"
               for m in t.get("messages", []) if isinstance(m.get("targetId"), int)}
        players = {p["id"]: p["fullName"] for p in fetch_players(config["season"], snapshot["scoringPeriodId"], ids, limit=0)} if ids else {}
        rows = parse(topics, team_names, players, args.team)
        return {"days": args.days, "byTeam": summarize(rows), "transactions": rows}
    if args.command == "plan":
        from .roadmap import build, markdown
        report = build(client, config, next_week=args.next_week)
        if args.output_dir:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            stem = args.output_dir / (("roadmap-next-" if args.next_week else "roadmap-") + report["generatedAt"][:10])
            stem.with_suffix(".json").write_text(json.dumps(report, indent=2) + "\n")
            stem.with_suffix(".md").write_text(markdown(report))
        return report
    if args.command == "stash":
        from .stash import MIN_SURPLUS, fetch_injury, plan as stash_plan, streamer_level, value_per_game
        snapshot = client.read("leagueSnapshot")
        today = datetime.now(ZoneInfo("America/New_York")).date()
        season_end = today + timedelta(days=snapshot["status"]["finalScoringPeriod"] - snapshot["scoringPeriodId"])
        mine = next(t for t in snapshot["teams"] if t["id"] == config["teamId"])
        free_agents = [e["player"] for e in client.read("availablePlayers", scoringPeriodId=snapshot["scoringPeriodId"])
                       if e.get("status") == "FREEAGENT"]
        streamer = streamer_level(free_agents, config["season"])
        hurt = [p for p in free_agents if p.get("injuryStatus") in ("OUT", "DAY_TO_DAY")
                and value_per_game(p, config["season"]) - streamer >= MIN_SURPLUS]
        own = [e["playerPoolEntry"]["player"] for e in mine["roster"]["entries"]
               if e["playerPoolEntry"]["player"].get("injuryStatus") in ("OUT", "DAY_TO_DAY")]
        injuries = {}
        for p in hurt + own:
            try:
                injuries[p["id"]] = fetch_injury(config["season"], p["id"])
            except OSError:
                injuries[p["id"]] = None
        end = int(datetime.now(ZoneInfo("America/New_York")).timestamp() * 1000)
        rows = parse(fetch_topics(client, end - 14 * 86_400_000, end), {}, {})
        others = len(snapshot["teams"]) - 1
        rate = sum(1 for r in rows if "add" in r["action"] and r["teamId"] != config["teamId"]) / max(others, 1) / 2
        return stash_plan(mine["roster"]["entries"], hurt, injuries, today, season_end, rate, config["season"],
                          args.top, streamer=streamer)
    if args.command == "stream":
        snapshot, schedule, calendar = client.read("leagueSnapshot"), client.read("nbaSchedule"), client.read("seasonCalendar")
        current = snapshot["scoringPeriodId"]
        start = args.from_period or current
        if start < current:
            raise ValueError("--from-period cannot be in the past")
        periods = [d for d in period_days(snapshot, current, calendar) if d >= start]
        mine = next(t for t in snapshot["teams"] if t["id"] == config["teamId"])
        roster = [e["playerPoolEntry"]["player"] for e in mine["roster"]["entries"] if e["lineupSlotId"] != 13]
        entries = [e for e in client.read("availablePlayers", scoringPeriodId=current) if e.get("status") == "FREEAGENT"]
        free_agents = [e["player"] for e in entries[:200]]  # ESPN sorts by percent rostered
        pool = fetch_players(config["season"], current, [p["id"] for p in roster + free_agents], limit=0)
        slots = [int(k) for k, n in snapshot["settings"]["rosterSettings"]["lineupSlotCounts"].items() if int(k) < 12 for _ in range(n)]
        remaining = counters(snapshot, config["teamId"], calendar, schedule)["matchupRemaining"]
        # Only the lowest-value long-term injury on the bench is offered as a first drop;
        # short absences and better injured players are protected (see stash.py).
        from .stash import fetch_injury, first_to_drop
        entries = mine["roster"]["entries"]
        hurt_ids = [e["playerId"] for e in entries if e["playerPoolEntry"]["player"].get("injuryStatus") == "OUT"]
        injuries = {pid: fetch_injury(config["season"], pid) for pid in hurt_ids}
        today = datetime.now(ZoneInfo("America/New_York")).date()
        cut = first_to_drop(entries, injuries, today, config["season"])
        first_drop = [cut] if cut and any(e["playerId"] == cut and e["lineupSlotId"] != 13 for e in entries) else []
        return stream_plan(roster, free_agents, periods, {p["id"]: p for p in schedule}, slots, config["season"],
                           snapshot["settings"]["scoringSettings"]["scoringItems"], pool, schedule,
                           remaining if remaining is not None else 99,
                           json.loads(args.minutes.read_text()) if args.minutes else None, top=args.top,
                           keep=args.keep, allow_downgrade=args.allow_downgrade,
                           first_drop_ids=first_drop, current=current)
    if args.command == "backtest":
        if not 0 < args.from_period <= args.to_period:
            raise ValueError("Periods must be positive and in order")
        snapshot = client.read("leagueSnapshot")
        pool = fetch_players(config["season"], snapshot["scoringPeriodId"])
        return evaluate(pool, client.read("nbaSchedule"), config["season"],
                        snapshot["settings"]["scoringSettings"]["scoringItems"],
                        set(range(args.from_period, args.to_period + 1)), Params())
    if args.command == "project":
        snapshot = client.read("leagueSnapshot")
        pool = None
        if args.model == "pergame":
            ids = [e["playerId"] for t in snapshot["teams"] for e in t["roster"]["entries"]]
            pool = fetch_players(config["season"], snapshot["scoringPeriodId"], ids)
        result = project(snapshot, client.read("nbaSchedule"), client.read("seasonCalendar"), config["teamId"],
                         config["season"], json.loads(args.minutes.read_text()) if args.minutes else None,
                         set(args.exclude), pool)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, indent=2) + "\n")
        return result
    if is_trade(args.operation):
        raise ValueError("Use fbm trade propose or fbm trade cancel")
    spec = operation_spec(args.operation)
    supplied = {}
    for value in args.args:
        key, sep, val = value.partition("=")
        if not sep or key in supplied:
            raise ValueError("Arguments must be unique key=value pairs")
        param = next((x for x in spec["params"] if x["name"] == key), None)
        if param is None:
            raise ValueError("Unknown argument: " + key)
        if key in ("leagueId", "teamId", "season") or key.startswith("statId"):
            raise ValueError("Use a separate --config to change league, team, or season")
        supplied[key] = int(val) if param["type"] == "number" else val
    if not spec["readOnly"]:
        journal = args.config.parent / "transactions.local.jsonl"
        return Manager(client, journal).write(args.operation, supplied, apply=args.apply)
    if args.apply:
        raise ValueError("--apply is only for write operations")
    if "scoringPeriodId" in {x["name"] for x in spec["params"]} and "scoringPeriodId" not in supplied:
        supplied["scoringPeriodId"] = client.read("leagueSnapshot")["scoringPeriodId"]
    return client.read(args.operation, **supplied)


def trade_command(args, client, config):
    from . import trades
    manager = Manager(client, args.config.parent / "transactions.local.jsonl")
    if args.trade == "cancel":
        return manager.cancel_trade(args.offer_id, apply=args.apply)
    if args.trade == "offers":
        snapshot = client.read("leagueSnapshot")
        names = {t["id"]: t.get("name", str(t["id"])) for t in snapshot["teams"]}
        players = {e["playerId"]: e["playerPoolEntry"]["player"]["fullName"]
                   for t in snapshot["teams"] for e in t["roster"]["entries"]}
        me, rows = config["teamId"], []
        for t in pending_trades(snapshot, me):
            moves = [i for i in t["items"] if i["type"] == "TRADE"]
            other = next(x for i in moves for x in (i["fromTeamId"], i["toTeamId"]) if x != me)
            named = lambda key: [players.get(i["playerId"], str(i["playerId"])) for i in moves if i[key] == me]
            rows.append({"id": t["id"], "direction": "sent" if t.get("teamId") == me else "received",
                         "team": names[other], "give": named("fromTeamId"), "get": named("toTeamId"),
                         "expires": datetime.fromtimestamp(t["expirationDate"] / 1000, ZoneInfo("America/New_York"))
                         .isoformat(timespec="minutes") if t.get("expirationDate") else None})
        return {"offers": rows}
    if args.trade == "find":
        report = trades.search(client, config, mode=args.mode, to=args.to, give=args.give, get=args.get, keep=args.keep,
                               horizon=args.horizon, max_give=args.max_give, max_get=args.max_get,
                               min_chance=args.min_chance, min_minutes=args.min_minutes, position=args.position,
                               allow_injured=args.include_injured, min_losses=args.min_losses, top=args.top)
        return trades.markdown(report) if args.markdown else report
    report = trades.evaluate(client, config, to=args.to, give=args.give, get=args.get, horizon=args.horizon,
                             drop=getattr(args, "drop", ()))
    if args.trade == "check":
        return trades.markdown(report) if args.markdown else report
    if report["yourGainPerWeek"] < 0 and not args.allow_loss:
        raise ValueError(f"This trade scores {report['yourGainPerWeek']:+.0f} points a week for you; "
                         "nothing was sent. Pass --allow-loss to offer it anyway")
    result = manager.propose_trade(report["teamId"], [p["id"] for p in report["give"]], [p["id"] for p in report["get"]],
                                   report["dropIds"][:len(args.drop)], days=args.expires, apply=args.apply)
    return {"offer": report, **result}


def main():
    try:
        result = execute()
        print(result if isinstance(result, str) else json.dumps(result, indent=2))
    except (ValueError, RuntimeError, KeyError, StopIteration, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc),
                          "note": "No automatic write retries. Inspect ESPN state after any uncertain send."}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
