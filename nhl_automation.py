"""Daily feed joins and a paper-only record of priced pregame snapshots."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import json
from math import isfinite
import os
from pathlib import Path
import re
import unicodedata
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

MP = "https://moneypuck.com/moneypuck/playerData/seasonSummary"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/icehockey_nhl/odds"
NHL = "https://api-web.nhle.com/v1/gamecenter"
ALIASES = {"TB": "TBL", "LA": "LAK", "SJ": "SJS", "NJ": "NJD", "VEG": "VGK",
           "WAS": "WSH", "UTAH": "UTA", "PHX": "ARI"}
PAPER_COLUMNS = (
    "game_id", "date", "away", "home", "forecast_at_utc", "quoted_at_utc", "side",
    "line", "american_odds", "model_probability", "break_even", "edge_pp",
    "tier", "quote_source", "final_total", "result", "flat_unit_return",
)


def parse_time(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.utcoffset() is None:
        raise ValueError("Feed timestamp must include a time zone")
    return t


def normalized(value):
    return unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().casefold()


def team_code(value):
    key = re.sub(r"[^A-Z]", "", str(value).upper())
    return ALIASES.get(key, key)


def team_matches(name, team):
    name = normalized(name)
    nickname = normalized(team["commonName"]["default"])
    if team_code(team["abbrev"]) == "UTA":
        return name in {"utah hockey club", "utah mammoth"}
    return name == nickname or name.endswith(" " + nickname)


def request_json(url):
    request = Request(url, headers={"User-Agent": "NHL-Scoring-Model/2.2"})
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def odds_health(response, detail):
    counts = []
    for name, header in (("used", "x-requests-used"), ("remaining", "x-requests-remaining"),
                         ("last cost", "x-requests-last")):
        value = str(response.get(header, ""))
        counts.append(f"{name} {value if value.isdecimal() else 'unavailable'}")
    line = "Odds API credits: " + " | ".join(counts) + f" ({detail})"
    print(line)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")


def fan_duel_payload():
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if not key:
        odds_health({}, "API key missing")
        return []
    params = urlencode({"apiKey": key, "regions": "us", "markets": "totals,h2h",
                        "bookmakers": "fanduel", "oddsFormat": "american"})
    request = Request(f"{ODDS_URL}?{params}", headers={"User-Agent": "NHL-Scoring-Model/2.4"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
            odds_health(response.headers, "FanDuel totals and moneylines")
            return payload
    except HTTPError as error:
        odds_health(error.headers or {}, f"HTTP {error.code}")
    except (URLError, TimeoutError, ValueError):
        odds_health({}, "network or response error")
    return []


def match_quotes(events, games, as_of):
    quotes = {}
    for event in events:
        start = parse_time(event["commence_time"])
        candidates = [g for g in games if team_matches(event["away_team"], g["awayTeam"])
                      and team_matches(event["home_team"], g["homeTeam"])
                      and abs((parse_time(g["startTimeUTC"]) - start).total_seconds()) <= 7200]
        if len(candidates) != 1:
            continue
        game = candidates[0]
        cutoff = min(start, parse_time(game["startTimeUTC"]))
        if as_of >= cutoff or game["gameState"] not in {"FUT", "PRE"}:
            continue
        for book in event["bookmakers"]:
            if book["key"] != "fanduel":
                continue
            for market in book["markets"]:
                if market["key"] != "totals":
                    continue
                timestamp = market.get("last_update") or book.get("last_update")
                if not timestamp:
                    continue
                quote_time = parse_time(timestamp)
                if quote_time >= min(as_of, cutoff):
                    continue
                sides = {outcome["name"]: outcome for outcome in market["outcomes"]}
                if set(sides) != {"Over", "Under"} or len(market["outcomes"]) != 2:
                    continue
                over, under = sides["Over"], sides["Under"]
                line, over_odds, under_odds = over["point"], over["price"], under["price"]
                if (line != under["point"] or not 0 < line <= 30 or line * 2 != int(line * 2)
                        or abs(over_odds) < 100 or abs(under_odds) < 100
                        or over_odds != int(over_odds) or under_odds != int(under_odds)):
                    continue
                game_id = str(game["id"])
                if game_id not in quotes or quote_time > parse_time(quotes[game_id][3]):
                    quotes[game_id] = (line, "fanduel_main", int(over_odds), quote_time.isoformat(),
                                       "The Odds API / FanDuel", int(under_odds))
    return {game_id: [quote] for game_id, quote in quotes.items()}


def match_moneylines(events, games, as_of):
    quotes = {}
    for event in events:
        start = parse_time(event["commence_time"])
        candidates = [g for g in games if team_matches(event["away_team"], g["awayTeam"])
                      and team_matches(event["home_team"], g["homeTeam"])
                      and abs((parse_time(g["startTimeUTC"]) - start).total_seconds()) <= 7200]
        if len(candidates) != 1:
            continue
        game = candidates[0]
        cutoff = min(start, parse_time(game["startTimeUTC"]), as_of)
        if as_of >= min(start, parse_time(game["startTimeUTC"])) or game["gameState"] not in {"FUT", "PRE"}:
            continue
        for book in event["bookmakers"]:
            if book["key"] != "fanduel":
                continue
            for market in book["markets"]:
                if market["key"] != "h2h":
                    continue
                timestamp = market.get("last_update") or book.get("last_update")
                if not timestamp or parse_time(timestamp) >= cutoff:
                    continue
                outcomes = market["outcomes"]
                if len(outcomes) != 2:
                    continue
                prices = {}
                for side in ("awayTeam", "homeTeam"):
                    matches = [o for o in outcomes if team_matches(o["name"], game[side])]
                    if len(matches) != 1:
                        break
                    price = matches[0]["price"]
                    if not isinstance(price, (int, float)) or not isfinite(price) or abs(price) < 100 or price != int(price):
                        break
                    prices[side] = int(price)
                if len(prices) != 2:
                    continue
                game_id = str(game["id"])
                if game_id not in quotes or parse_time(timestamp) > parse_time(quotes[game_id]["quoted_at"]):
                    quotes[game_id] = {"away_moneyline": prices["awayTeam"], "home_moneyline": prices["homeTeam"],
                                       "quoted_at": timestamp}
    return quotes


def summary_frames(season):
    root = f"{MP}/{season}/regular"
    return tuple(pd.read_csv(f"{root}/{name}.csv").query("situation == 'all'")
                 for name in ("teams", "goalies"))


def daily_team_rates(team_frame, games, today, season):
    completed = defaultdict(list)
    for game in games:
        if (game["id"] // 1_000_000 != season or game["date"] >= today
                or game["gameState"] not in {"FINAL", "OFF"}):
            continue
        a, h = game["awayTeam"], game["homeTeam"]
        completed[team_code(a["abbrev"])].append((a["score"], h["score"]))
        completed[team_code(h["abbrev"])].append((h["score"], a["score"]))
    result = {}
    for row in team_frame.itertuples():
        code = team_code(row.team)
        games_played = completed[code]
        n = len(games_played)
        if n and row.games_played == n and isfinite(row.xGoalsFor) and isfinite(row.xGoalsAgainst):
            result[code] = (row.xGoalsFor / n, row.xGoalsAgainst / n,
                            sum(gf for gf, _ in games_played) / n,
                            sum(ga for _, ga in games_played) / n)
    return result


def adjusted_goalie_rate(gsax, seconds, appearances):
    if seconds <= 0 or appearances <= 0:
        return None
    if not isfinite(gsax) or not isfinite(seconds):
        return None
    weighted = .25 * gsax / (seconds / 3600 + 30)
    return max(-.20, min(.20, weighted))


def goalie_ratings(frame):
    teams = defaultdict(list)
    players = {}
    for row in frame.itertuples():
        rating = adjusted_goalie_rate(row.xGoals - row.goals, row.icetime, row.games_played)
        if rating is None:
            continue
        item = (int(row.playerId), row.name, rating)
        players[item[0]] = item
        teams[team_code(row.team)].append((row.games_played, row.icetime, item))
    for rows in teams.values():
        rows.sort(key=lambda row: (-row[0], -row[1], row[2][0]))
    return teams, players


def official_starters(game):
    try:
        payload = request_json(f"{NHL}/{game['id']}/landing")
    except (OSError, ValueError):
        return {}
    if payload.get("id") != game["id"] or payload.get("gameState") not in {"FUT", "PRE"}:
        return {}
    team_ids = {game[side]["id"]: side for side in ("awayTeam", "homeTeam")}
    candidates = defaultdict(set)

    def visit(node, side=None, goalie_context=False):
        if isinstance(node, list):
            for item in node:
                visit(item, side, goalie_context)
        elif isinstance(node, dict):
            position = node.get("position") or node.get("positionCode")
            player = node.get("playerId")
            own_side = team_ids.get(node.get("teamId"), side)
            if ((goalie_context or position in ("G", "GOALIE")) and node.get("starter") is True
                    and own_side in ("awayTeam", "homeTeam") and isinstance(player, int)):
                candidates[own_side].add(player)
            for key, value in node.items():
                child_side = key if key in ("awayTeam", "homeTeam") else own_side
                visit(value, child_side, goalie_context or key.lower() in {"goalies", "startinggoalies"})

    visit(payload)
    return {side: next(iter(ids)) for side, ids in candidates.items() if len(ids) == 1}


def recent_goalie_games(games, goalie_games, today):
    history = defaultdict(list)
    for game in sorted(games, key=lambda g: (g["date"], g["startTimeUTC"], g["id"])):
        if game["date"] >= today or game["gameState"] not in {"FINAL", "OFF"}:
            continue
        season = game["id"] // 1_000_000
        for player, seconds, gsax in goalie_games.get(game["id"], ()):
            if isfinite(seconds) and seconds > 0 and isfinite(gsax):
                history[season, player].append((gsax, seconds))
    return {key: values[-10:] for key, values in history.items()}


def daily_goalies(frame, games, slate, today, goalie_games=None):
    teams, players = goalie_ratings(frame)
    recent = recent_goalie_games(games, goalie_games or {}, today)
    rates60 = defaultdict(list)
    for (season, _), values in recent.items():
        hours = sum(seconds for _, seconds in values) / 3600
        if len(values) >= 3 and hours > 0:
            rates60[season].append(sum(gsax for gsax, _ in values) / hours)
    save_percentages = {}
    for row in frame.itertuples():
        shots = getattr(row, "ongoal", None)
        goals = row.goals
        if (shots is not None and isfinite(shots) and isfinite(goals)
                and shots > 0 and 0 <= goals <= shots):
            save_percentages[int(row.playerId)] = (shots - goals) / shots
    by_day = defaultdict(set)
    for g in games:
        states = ({"OFF", "FINAL"} if g["date"] < today else
                  {"OFF", "FINAL", "LIVE", "CRIT", "FUT", "PRE"})
        if g.get("gameScheduleState", "OK") == "OK" and g["gameState"] in states:
            by_day[g["date"]].update(g[s]["id"] for s in ("awayTeam", "homeTeam"))
    with ThreadPoolExecutor(max_workers=6) as pool:
        verified = list(pool.map(official_starters, [g for g in slate if g["date"] == today]))
    official = iter(verified)
    selections = {}
    for game in slate:
        confirmed = next(official) if game["date"] == today else {}
        day = datetime.fromisoformat(game["date"]).date()
        yesterday = by_day[day.fromordinal(day.toordinal() - 1).isoformat()]
        for side in ("awayTeam", "homeTeam"):
            team = game[side]
            depth = teams[team_code(team["abbrev"])]
            b2b = team["id"] in yesterday
            if side in confirmed:
                player_id = confirmed[side]
                item = players.get(player_id, (player_id, "", None))
                status = "NHL_CONFIRMED"
            elif depth:
                item = depth[1 if b2b and len(depth) > 1 else 0][2]
                status = ("PROJECTED_NO_BACKUP_DATA" if b2b and len(depth) < 2
                          else "PROJECTED_BACKUP" if b2b else "PROJECTED_STARTER")
            else:
                item, status = (None, "", None), "NO_GOALIE_DATA"
            backup = (bool(depth) and item[0] is not None
                      and item[0] != depth[0][2][0]
                      and any(entry[2][0] == item[0] for entry in depth[1:]))
            games10 = recent.get((game["id"] // 1_000_000, item[0]), [])
            seconds10 = sum(seconds for _, seconds in games10)
            gsax60 = sum(gsax for gsax, _ in games10) * 3600 / seconds10 if seconds10 > 0 else None
            rank = (1 + sum(value > gsax60 for value in rates60.get(game["id"] // 1_000_000, ()))
                    if gsax60 is not None else None)
            selections[game["id"], side] = (*item, status, backup, save_percentages.get(item[0]),
                                             sum(gsax for gsax, _ in games10) if games10 else None,
                                             seconds10, len(games10), gsax60, rank)
    return selections


def boxscore_starters(game):
    for attempt in range(3):
        try:
            box = request_json(f"{NHL}/{game['id']}/boxscore")
            break
        except (OSError, ValueError):
            if attempt == 2:
                return {}
            time.sleep(2 ** attempt)
    if box.get("id") != game["id"] or box.get("gameState") not in {"FINAL", "OFF"}:
        return {}
    starters = {}
    for side in ("awayTeam", "homeTeam"):
        goalie_rows = box.get("playerByGameStats", {}).get(side, {}).get("goalies", ())
        starters_list = [g for g in goalie_rows if g.get("starter") is True]
        if len(starters_list) == 1:
            goalie = starters_list[0]
            starters[side] = (goalie["playerId"], goalie.get("name", {}).get("default", ""))
    return starters


def replay_goalies(history, slate, goalie_games):
    """Replay boxscore starter identities with rates frozen before each NHL date."""
    by_date = defaultdict(list)
    for game in slate:
        by_date[game["date"]].append(game)
    with ThreadPoolExecutor(max_workers=10) as pool:
        starters = dict(zip((game["id"] for game in slate), pool.map(boxscore_starters, slate)))
    totals = defaultdict(lambda: [0., 0., 0])
    cursor = 0
    selections = {}
    for day, games in sorted(by_date.items()):
        while cursor < len(history) and history[cursor]["date"] < day:
            past = history[cursor]
            cursor += 1
            if past["gameState"] not in {"FINAL", "OFF"}:
                continue
            season = past["id"] // 1_000_000
            for player, seconds, gsax in goalie_games.get(past["id"], ()):
                stats = totals[season, player]
                stats[0] += gsax
                stats[1] += seconds
                stats[2] += 1
        for game in games:
            season = game["id"] // 1_000_000
            for side, (player, name) in starters[game["id"]].items():
                gsax, seconds, appearances = totals[season, player]
                rating = adjusted_goalie_rate(gsax, seconds, appearances)
                selections[game["id"], side] = (player, name, rating, "BOXSCORE_ACTUAL_STARTER")
    return selections


def update_paper(path, forecasts, finals):
    if path.exists():
        with path.open(newline="", encoding="utf-8") as stream:
            log = list(csv.DictReader(stream))
    else:
        log = []
    def identity(row):
        return tuple(str(row[k]) for k in ("game_id", "forecast_at_utc", "side", "line", "quoted_at_utc"))

    seen = {identity(row) for row in log}
    for forecast in forecasts:
        if forecast["market"] == "hypothetical":
            continue
        for side in ("over", "under"):
            price = forecast[f"{side}_american"]
            if price == "":
                continue
            row = {key: forecast[key] for key in
                   ("game_id", "date", "away", "home", "forecast_at_utc", "quoted_at_utc",
                    "line", "quote_source")}
            row.update(side=side, american_odds=price, model_probability=forecast[f"p_{side}"],
                       break_even=forecast[f"{side}_break_even"], edge_pp=forecast[f"{side}_model_gap_pp"],
                       tier=forecast[f"{side}_tier"])
            key = identity(row)
            if key not in seen:
                seen.add(key)
                log.append(row)

    for row in log:
        total = finals.get(str(row["game_id"]))
        if total is None:
            continue
        difference = (total - float(row["line"])) * (1 if row["side"] == "over" else -1)
        price = int(row["american_odds"])
        row.update(final_total=total, result=("WIN" if difference > 0 else "LOSS" if difference < 0 else "PUSH"),
                   flat_unit_return=round((price / 100 if price > 0 else 100 / abs(price))
                                          if difference > 0 else -1 if difference < 0 else 0, 6))
    if log:
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_suffix(".tmp")
        with pending.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=PAPER_COLUMNS)
            writer.writeheader()
            writer.writerows(log)
        pending.replace(path)
    return len(log)


