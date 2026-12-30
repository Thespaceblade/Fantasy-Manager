"""Local API Anything adapter. Authentication remains in its own session store."""
import json
import os
from pathlib import Path
import subprocess

SITE = "fantasy-basketball-manager"


class BackendError(RuntimeError):
    pass


class Client:
    def __init__(self, config):
        self.config = config

    def run(self, *args):
        proc = subprocess.run(
            ["npx", "-y", "api-anything@0.4.0", *map(str, args)],
            text=True, capture_output=True, check=False,
        )
        try:
            result = json.loads(proc.stdout)
        except ValueError as exc:
            raise BackendError("API Anything returned no JSON; check installation and login locally") from exc
        if not result.get("ok"):
            # Do not echo request bodies, headers or captured session data.
            raise BackendError(json.dumps({k: result.get(k) for k in
                                          ("class", "reason", "next", "write")}))
        return result

    def call(self, operation, *, apply=False, **args):
        spec = operation_spec(operation)
        names = {p["name"] for p in spec.get("params", [])}
        season = int(self.config["season"])
        supplied = {**{k: self.config[k] for k in ("leagueId", "teamId", "season")},
                    "offset": 0,
                    **{f"statId{i}": prefix + str(year) for i, (prefix, year) in enumerate(
                        [("00", season), ("10", season), ("00", season-1),
                         ("01", season), ("02", season), ("03", season), ("04", season)])},
                    **args}
        missing = names - supplied.keys()
        if missing:
            raise ValueError("Missing arguments: " + ", ".join(sorted(missing)))
        extra = args.keys() - names
        if extra:
            raise ValueError("Unknown arguments: " + ", ".join(sorted(extra)))
        command = ["call", SITE, operation]
        command += [f"{k}={supplied[k]}" for k in sorted(names)]
        command += ["--max-chars", "200000"]
        if not spec["readOnly"]:
            command += ["--allow-writes", "--max-tier", "1"]
            if not apply:
                command.append("--dry")
        result = self.run(*command)
        if result.get("truncated"):
            chunks, offset = [], 0
            while True:
                page = self.run("result", result["resultId"], "--format", "json",
                                "--max-chars", "200000", "--offset", offset)
                chunks.append(page["data"])
                if not page.get("more"):
                    result["data"] = json.loads("".join(chunks))
                    result.pop("truncated", None)
                    break
                new_offset = page["more"]["offset"]
                if new_offset <= offset:
                    raise BackendError("Result pagination did not advance")
                offset = new_offset
        return result

    def read(self, operation, **args):
        data = self.call(operation, **args)["data"]
        if operation != "availablePlayers" or "offset" in args:
            return data
        # ESPN returns at most 1000 pool entries per page. Never silently call it all players.
        rows = list(data)
        for offset in range(1000, 10000, 1000):
            if len(data) < 1000:
                return rows
            data = self.call(operation, offset=offset, **args)["data"]
            rows.extend(data)
        if len(data) == 1000:
            raise BackendError("Player-pool pagination exceeded 10000 rows; narrow the request")
        return rows


TRADE_SHAPES = [(g, r, d) for g in (1, 2, 3) for r in (1, 2, 3) for d in range(max(0, r - g) + 1)]


def trade_name(give, get, drops=0):
    return f"proposeTrade_{give}_{get}_{drops}"


def _trade_operations(base):
    """One write template per trade shape, because a template's list of players has a fixed length.

    The body follows trade offers ESPN's own site recorded. They are used only by
    Manager.propose_trade and Manager.cancel_trade, never by a raw `fbm call`.
    """
    def operation(name, description, body, slots):
        kinds = {"season": "number", "leagueId": "string", "transactionId": "string"}
        params = [{"name": n, "type": kinds.get(n, "number"), "required": True, "example": "0"}
                  for n in dict.fromkeys(["season", *[p for p, _ in slots], "leagueId"])]
        return {**base, "name": name, "description": description,
                "request": {**base["request"], "body": json.dumps(body, separators=(",", ":"))},
                "slots": [{"param": "season", "at": ["path:5"]}, {"param": "leagueId", "at": ["path:9"]},
                          *[{"param": p, "at": ["body", "json:" + where]} for p, where in slots]],
                "params": params}
    head = {"isLeagueManager": False, "teamId": 0, "type": "TRADE_PROPOSAL", "scoringPeriodId": 0}
    top = [("teamId", "/teamId"), ("scoringPeriodId", "/scoringPeriodId")]
    result = [operation("cancelTrade", "Withdraw a trade offer you sent",
                        {**head, "executionType": "CANCEL", "relatedTransactionId": ""},
                        [*top, ("transactionId", "/relatedTransactionId")])]
    for give, get, drops in TRADE_SHAPES:
        items, slots = [], [*top, ("expirationDate", "/expirationDate")]
        for kind, count in (("give", give), ("get", get), ("drop", drops)):
            for n in range(1, count + 1):
                at = f"/items/{len(items)}/"
                slots += [(f"{kind}{n}", at + "playerId"),
                          ("otherTeamId" if kind == "get" else "teamId", at + "fromTeamId")]
                item = {"playerId": 0, "type": "DROP" if kind == "drop" else "TRADE", "fromTeamId": 0}
                if kind != "drop":
                    item["toTeamId"] = 0
                    slots.append(("teamId" if kind == "get" else "otherTeamId", at + "toTeamId"))
                items.append(item)
        result.append(operation(trade_name(give, get, drops), f"Offer a trade: {give} for {get}",
                                {**head, "executionType": "EXECUTE", "expirationDate": 0, "items": items}, slots))
    return result


def is_trade(name):
    return name == "cancelTrade" or name.startswith("proposeTrade_")


def templates():
    site = json.loads(Path(__file__).with_name("operations.json").read_text())
    base = next(o for o in site["operations"] if o["name"] == "addDropFreeAgent")
    site["operations"] += _trade_operations(base)
    return site


def operation_spec(name):
    return next((o for o in templates()["operations"] if o["name"] == name), None) or _unknown(name)


def _unknown(name):
    raise ValueError("Unknown operation: " + name)


def install_operations():
    target = Path.home() / ".api-anything" / "sites" / (SITE + ".json")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        # Preserve API Anything's previous site file for rollback, locally only.
        target.with_suffix(".json.bak").write_text(target.read_text())
    target.write_text(json.dumps(templates(), indent=2) + "\n")
    os.chmod(target, 0o600)
    return target
