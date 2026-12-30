"""Optional stdio MCP tools, read-only unless started with --allow-writes."""
import argparse
import contextlib
import io
import threading
import time
from pathlib import Path
from . import league
from .cli import CONFIG, execute
from .client import operation_spec

PLAN_MAX_AGE = 1800  # seconds a finished roadmap is reused before a new one is built


class BackgroundPlan:
    """Builds the roadmap in a thread, because it can take longer than an MCP client waits for one call."""

    def __init__(self, build, wait=45, max_age=PLAN_MAX_AGE, clock=time.monotonic):
        self.build, self.wait, self.max_age, self.clock = build, wait, max_age, clock
        self.lock, self.thread, self.result, self.error = threading.Lock(), None, None, None
        self.started = self.finished = 0.0

    def _run(self):
        try:
            self.result = self.build()
        except Exception as exc:  # reported to the caller on the next call
            self.error = str(exc) or type(exc).__name__
        self.finished = self.clock()

    def get(self, refresh=False):
        with self.lock:
            running = self.thread is not None and self.thread.is_alive()
            stale = self.result is not None and self.clock() - self.finished > self.max_age
            if not running and (refresh or stale or (self.result is None and self.error is None)):
                self.result = self.error = None
                self.started = self.clock()
                self.thread = threading.Thread(target=self._run, daemon=True)
                self.thread.start()
            thread = self.thread
        thread.join(self.wait)
        if thread.is_alive():
            return {"status": "running", "secondsSoFar": round(self.clock() - self.started),
                    "next": "Call fantasy_plan again in a minute or two with the same next_week, without refresh."}
        with self.lock:
            if self.error is not None:
                error, self.error = self.error, None  # the next call tries again
                raise RuntimeError(error)
            return {"status": "ready", "ageSeconds": round(self.clock() - self.finished), "roadmap": self.result}


def league_text(*argv):
    """Run the `fantasy` reader and return its report; stdout must stay free for the MCP protocol."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            league.main([str(a) for a in argv])
    except SystemExit as exc:
        if exc.code not in (0, None):
            raise ValueError(exc.code if isinstance(exc.code, str) else err.getvalue().strip()) from exc
    return out.getvalue()


def plan_text(prefix, *extra):
    from .roadmap import markdown
    return markdown(execute([*prefix, "plan", *extra]))


def create_server(config_path=CONFIG, allow_writes=False):
    from mcp.server.fastmcp import FastMCP
    server = FastMCP("Fantasy Basketball Manager")
    prefix = ["--config", str(config_path)]
    roadmap = BackgroundPlan(lambda: plan_text(prefix))
    next_roadmap = BackgroundPlan(lambda: plan_text(prefix, "--next-week"))

    @server.tool()
    def fantasy_operations() -> list:
        """List all supported ESPN operations and their required extra arguments."""
        return execute([*prefix, "ops"])

    @server.tool()
    def fantasy_status() -> dict:
        """Read current roster, scoring period, matchup status and acquisition limits."""
        return execute([*prefix, "status"])

    @server.tool()
    def fantasy_read(operation: str, args: dict | None = None) -> dict:
        """Call a named read operation. Use fantasy_operations to discover its inputs."""
        if not operation_spec(operation)["readOnly"]:
            raise ValueError("Use fantasy_preview for write operations")
        data = execute([*prefix, "call", operation, *[f"{k}={v}" for k, v in (args or {}).items()]])
        return {"data": data}

    @server.tool()
    def fantasy_project(exclude_player_ids: list[int] | None = None) -> dict:
        """Project both teams day by day with the per-game model; optionally exclude players."""
        args = [*prefix, "project"]
        if exclude_player_ids:
            args += ["--exclude", *map(str, exclude_player_ids)]
        return execute(args)

    @server.tool()
    def fantasy_transactions(days: int = 30, team_id: int | None = None) -> dict:
        """League adds and drops by team over the last `days` days, newest first."""
        args = [*prefix, "transactions", "--days", str(days)]
        if team_id is not None:
            args += ["--team", str(team_id)]
        return execute(args)

    @server.tool()
    def fantasy_stream(from_period: int | None = None, keep_player_ids: list[int] | None = None) -> dict:
        """Rank free-agent add/drop pairs by lineup points added this matchup. Read-only; sends nothing."""
        args = [*prefix, "stream"]
        if from_period is not None:
            args += ["--from-period", str(from_period)]
        if keep_player_ids:
            args += ["--keep", *map(str, keep_player_ids)]
        return execute(args)

    @server.tool()
    def fantasy_stash(top: int = 12) -> dict:
        """When to pick up injured free agents and whether to hold your own. Read-only; sends nothing."""
        return execute([*prefix, "stash", "--top", str(top)])

    @server.tool()
    def fantasy_plan(refresh: bool = False, next_week: bool = False) -> dict:
        """Weekly roadmap: win chance, projected lead by day, injuries, streaks and a day-by-day pickup plan.

        Read-only. Building it can take several minutes: while status is "running", call again
        without refresh. A finished roadmap is reused for 30 minutes unless refresh is true: ask for a
        refresh while games are in progress. next_week plans the next matchup from today's rosters.
        """
        return (next_roadmap if next_week else roadmap).get(refresh)

    @server.tool()
    def fantasy_trades(mode: str = "plusplus", to: list[str] | None = None, give: list[str] | None = None,
                       get: list[str] | None = None, keep: list[str] | None = None, max_give: int = 2, max_get: int = 2,
                       min_chance: float | None = None, min_minutes: float = 0, position: str | None = None,
                       min_losses: int = 0, include_injured: bool = False, horizon: str = "season", top: int = 5) -> dict:
        """Find trades that help this team, with values, risk, team fit and a draft message. Read-only.

        mode: balanced (helps both), plus (clearly better for you) or plusplus (lopsided). Players and teams
        can be names or IDs. horizon: season, playoffs or a number of weeks. The odds of a yes are a rule of thumb.
        """
        args = [*prefix, "trade", "find", "--mode", mode, "--max-give", str(max_give), "--max-get", str(max_get),
                "--min-minutes", str(min_minutes), "--min-losses", str(min_losses), "--horizon", horizon, "--top", str(top)]
        for flag, values in (("--to", to), ("--give", give), ("--get", get), ("--keep", keep)):
            if values:
                args += [flag, *map(str, values)]
        args += ["--min-chance", str(min_chance)] if min_chance is not None else []
        args += ["--position", position] if position else []
        return execute(args + (["--include-injured"] if include_injured else []))

    @server.tool()
    def fantasy_trade_check(to: str, give: list[str], get: list[str], horizon: str = "season") -> dict:
        """Score one trade, yours or one you were offered. give is what this team sends. Read-only."""
        return execute([*prefix, "trade", "check", "--to", to, "--give", *give, "--get", *get, "--horizon", horizon])

    @server.tool()
    def fantasy_trade_offers() -> dict:
        """Open trade offers, sent and received, with their IDs. Read-only."""
        return execute([*prefix, "trade", "offers"])

    def propose(to, give, get, drop, expires_days, *extra):
        return execute([*prefix, "trade", "propose", "--to", to, "--give", *give, "--get", *get,
                        *(["--drop", *drop] if drop else []), "--expires", str(expires_days), *extra])

    @server.tool()
    def fantasy_trade_preview(to: str, give: list[str], get: list[str], drop: list[str] | None = None,
                              expires_days: int = 2) -> dict:
        """Check and preview a trade offer. Sends nothing."""
        return propose(to, give, get, drop, expires_days)

    @server.tool()
    def fantasy_league_report(sport: str, league_id: int, season: int, team_id: int | None = None) -> str:
        """Read any ESPN football (ffl) or basketball (fba) league: rules, standings, matchup, best available.

        Read-only. season is the ESPN season year. Pass team_id unless the saved login owns a team there.
        """
        team = ["--team", team_id] if team_id is not None else []
        return league_text("report", "--sport", sport, "--league", league_id, "--season", season, *team)

    @server.tool()
    def fantasy_preview(operation: str, args: dict | None = None) -> dict:
        """Fresh-state preflight and exact preview of a lineup or acquisition write; sends nothing."""
        if operation_spec(operation)["readOnly"]:
            raise ValueError("Use fantasy_read for read operations")
        return execute([*prefix, "call", operation, *[f"{k}={v}" for k, v in (args or {}).items()]])

    if allow_writes:
        @server.tool()
        def fantasy_apply(operation: str, args: dict | None = None) -> dict:
            """Execute an explicitly user-authorized write once after preflight, then read back ESPN state."""
            if operation_spec(operation)["readOnly"]:
                raise ValueError("Use fantasy_read for read operations")
            return execute([*prefix, "call", operation, *[f"{k}={v}" for k, v in (args or {}).items()], "--apply"])

        @server.tool()
        def fantasy_trade_send(to: str, give: list[str], get: list[str], drop: list[str] | None = None,
                               expires_days: int = 2) -> dict:
            """Send one trade offer the user has explicitly approved. The other manager sees it immediately."""
            return propose(to, give, get, drop, expires_days, "--apply")

        @server.tool()
        def fantasy_trade_cancel(offer_id: str) -> dict:
            """Withdraw one of your open offers, once the user has explicitly approved it."""
            return execute([*prefix, "trade", "cancel", offer_id, "--apply"])
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--allow-writes", action="store_true")
    args = parser.parse_args()
    create_server(args.config, args.allow_writes).run(transport="stdio")
