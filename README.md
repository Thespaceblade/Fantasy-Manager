<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/banner-white.svg">
  <img src="docs/banner-black.svg" width="520" alt="Fantasy Manager">
</picture>

A command line tool and MCP server for ESPN fantasy leagues. It forecasts your basketball
matchup, suggests pickups and previews roster changes. It can also read football leagues.

**[Read the documentation](https://fantasy.jasonindata.com)**

## Quick start

You need Python 3.10+, [pipx](https://pipx.pypa.io/), Node.js 22.13+, Chrome and an ESPN
account in the league.

```bash
pipx install "fantasy-manager[mcp] @ git+https://github.com/Thespaceblade/Fantasy-Manager.git"
fbm configure "https://fantasy.espn.com/basketball/team?leagueId=123&teamId=4&seasonId=2027"
npx -y api-anything@0.4.0 login fantasy-basketball-manager --window
fbm status
```

Use your own team page link, in quotes. The login command opens a window: sign in to ESPN,
then close it.

To use it from Claude Code:

```bash
claude mcp add fantasy -- fbm-mcp
```

Then ask things like "How am I doing this week?" or "Should I pick anyone up?"

## Good to know

- **Changes are previews** until you add `--apply`. Trade offers work the same way: one approved offer at a time.
- **Your ESPN login stays on your computer** and is only sent to ESPN. Never share or commit it.
- **ESPN has no public fantasy API.** This uses the same web addresses as ESPN's site, which
  can change without warning.
- **Forecasts and pickup plans only support basketball points leagues.** Football is read-only.

## Work on the code

```bash
git clone https://github.com/Thespaceblade/Fantasy-Manager.git
cd Fantasy-Manager
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[mcp]'
python -m unittest discover -s tests
```

The site is one file, [`docs/index.html`](docs/index.html). Update it when a command changes.

Requests to ESPN run through [API Anything](https://github.com/goodnight000/api-anything).
Not affiliated with ESPN or the NBA. [MIT License](LICENSE).
