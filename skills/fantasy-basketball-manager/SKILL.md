---
name: fantasy-basketball-manager
description: Manage ESPN fantasy basketball with live rosters, waiver-pool stats, lineup optimization, points forecasts, matchup history, and explicitly authorized player acquisitions. Uses the Fantasy Basketball Manager CLI or MCP server and API Anything's saved local session.
---

Use the installed `fbm` CLI or the Fantasy Basketball Manager MCP tools. Run `fbm ops`
or `fantasy_operations` to discover calls. The documentation at https://fantasy.jasonindata.com contains installation
and the complete argument reference. League, team, and season come from the local
configuration; do not assume a particular user's IDs or dates.

Start with `fbm status` / `fantasy_status` and resolve the current scoring period,
matchup dates, roster, counters, and scoring rules from live ESPN data. ESPN's season
is the ending year: 2027 means 2026–27. A scoring period is not a day of the month.

For lineups, preview `quickLineupRestOfMatchup` first; execute when the user requested
it, then inspect every remaining day. The call returns an empty list even when slots
change. Verify healthy players with games are starting where capacity and eligibility
permit. With a full slate, compare projected points. Later injury news can invalidate
the initial arrangement. Quick Lineup does not acquire players.

For acquisition decisions, start with `fbm stream` / `fantasy_stream`: it ranks
free-agent add/drop pairs by lineup points added over the remaining matchup days, which
favors players who fill empty slots on light days. Follow its reserve advice (hold one
acquisition for injuries until two days remain), pass `--keep` for players the user
wants to hold, and rerun after every move. Then confirm the candidate's injury status,
schedule, starting-slot capacity, remaining acquisitions, and IR eligibility. ESPN may
refuse IR for a player listed OUT; check the IR slot actually accepts him before relying
on it. Add before the player's game locks; drop only after the dropped player's game ends.
Use `fbm transactions` / `fantasy_transactions` for league adds and drops by team.

For injured players, use `fbm stash` / `fantasy_stash` before recommending any stash.
Never fill the bench with injured players to hold for months: hold at most one bench
stash, for a player back within about 30 days, and treat him as the first drop if one of
the user's better players gets hurt and IR is full. For longer absences, give the
"pick up by" date instead. ESPN return dates are estimates; mention team reports when
they differ. Distinguish FREEAGENT from WAIVERS. Waiver bids/claims are unsupported.
Use combined `addDropFreeAgent` when a drop is needed; never split it into a standalone
drop and later add. Do not substitute players without authorization.

All writes preview by default. `--apply` / `fantasy_apply` is only for the exact action
the user authorized. A general request for analysis does not authorize roster changes.
The manager reads live state, checks preconditions, previews, sends once, journals
intent/result, and reads back. Do not bypass a blocker or repeat an uncertain send.
Inspect ESPN and the local journal after interrupted/accepted calls. If add is already
present and drop absent, report it as already reflected. If Quick Lineup's bench review
is flagged, inspect whether starting slots are full before calling it a failure.

Use `fbm project --output data/current.json` for points forecasts and save dated
snapshots to compare later using `fbm compare`. The default per-game model uses recent
game logs shrunk toward ESPN's preseason rate, scored with the league's rules; it
removed ESPN's ~3-point-per-game overestimate in backtests (`fbm backtest`), but single
games still miss by about 10 points. `--model espn` gives the old preseason forecast. Explain that
future minutes, OUT exclusions, and DTD participation are assumptions; use exclusion
scenarios where needed. These forecasts are not calibrated win probabilities.
Completed days are actuals; today's estimate is a full-game forecast, not a remaining
live-game projection. Label the original forecast's date and method when comparing.

Keep ESPN cookies, captures, member IDs, private snapshots, and journals local. API
Anything owns login; never request passwords or display authentication material.
If private reads work but writes report missing login cookies, check the site's
`loginCookies` configuration for `espn_s2` and `SWID` before asking the user to sign in
again. Do not modify other sites or publish captured sessions.

## Trades

`fbm trade find` / `fantasy_trades` searches for trades; `fbm trade check` / `fantasy_trade_check` scores one,
including offers received. Modes: `balanced`, `plus`, `plusplus`. Compare every idea with the report's free
pickups first. Say that the odds of a yes are a rule of thumb. Check same-day injury news on every player.

`fbm trade propose` previews; `--apply` / `fantasy_trade_send` contacts another manager, so it needs the user's
explicit yes to that exact offer (team, players both ways, any drop). Approval of a list of ideas is not approval
to send them. Send once, read back with `fbm trade offers`, never resend an uncertain offer. Offered players may be
locked while the offer is open. Never accept or decline an offer; the user does that on ESPN.

## Weekly roadmap and daily refresh

`fbm plan --output-dir DIR` is the one read-only report to start from each day. It gathers
the live score, adds left, open roster spots, IR returns, both teams' per-day projections
(weighted by chance to play), ESPN injury status and return dates, the latest availability
news (flagged under 48 hours), last-5 hot/cold streaks with minutes, the opponent's recent
adds, and a day-by-day pickup plan for every number of adds with a recommended count.

The report opens with "How you're doing": a plain verdict, the projected final, win chance, likely
range, and the projected lead after each remaining day. Lead every update to the user with it, even
when no move is needed.

During games it uses the live score, projects only the unplayed part of tonight, and treats
players whose games have started as locked. Quote its numbers as they are; do not subtract
tonight's points yourself.

`fbm plan --next-week` (MCP: `fantasy_plan` with `next_week`) plans the next matchup from today's
rosters, saved as `roadmap-next-DATE`. Its "Pickups you could make now" table shows what one add
today is worth next week and this week. Use it late in a safe week, then rebuild the normal plan
on the first day. `swapFutureLineup` can set lineups in the next matchup; pickups cannot be made early.

Run it on the first morning of the matchup (the roadmap) and again every morning (the
refresh). Over MCP use `fantasy_plan`; while it returns `running`, call it again. Each day:

1. Run `fbm plan`. Compare with yesterday's report: margin, recommended adds, today's step.
2. Check sources ESPN does not have yet: the official NBA injury report and beat reporters
   for every player in today's step, every DTD player on either roster, and anyone whose
   ESPN news is over 24 hours old with a game today. Prefer team announcements over ESPN.
3. Re-plan if anything changed: a player ruled out, a return date moved, a streak, or a
   streamer whose minutes collapsed. Never rely on a plan made before the latest news.
4. Present today's step for approval: exact add/drop, why, points it adds, tip-off time,
   and the margin and win chance with and without it. Name the DTD players the margin
   depends on. Nothing is sent without the user's explicit yes for that specific move.
5. After approval: preview, `--apply` once, read back the roster and counters, then make
   sure every healthy player with a game today is starting (swap only into slots of players
   with no game), and check tomorrow's lineup too.
6. Log the day in the journal: score, margin, decision, and what changed.

Before tip-off on game days, check again for late scratches among today's starters. If
one is ruled out and a bench player or an add can replace him, ask for approval the same
way. IR moves and activations are done by the user in the ESPN app.

The planner never re-adds a player dropped that week, uses at most one add per day (and
none today if today's add is already used), only cuts players near streamer level by the
better of season and last-15 averages, swaps an in-form player only for someone about as
good, and makes room for IR returns on their return date with a drop that does not use an
add. Each plan step lists its runner-up adds; a runner-up within 5 points is a close call
to settle with that day's news, not with the projection.

