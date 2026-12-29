"""Daily feed joins and a paper-only record of priced pregame snapshots."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from math import isfinite
import os
from pathlib import Path
import re
import sys
import unicodedata
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

MP = "https://moneypuck.com/moneypuck/playerData/seasonSummary"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/icehockey_nhl/odds"
NHL = "https://api-web.nhle.com/v1/gamecenter"
NHL_WEB = "https://api-web.nhle.com/v1"
DAILY_FACEOFF = "https://www.dailyfaceoff.com/starting-goalies"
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
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("NHL structured feed must be a JSON object")
    return payload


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
                        "bookmakers": "fanduel,draftkings", "oddsFormat": "american"})
    request = Request(f"{ODDS_URL}?{params}", headers={"User-Agent": "NHL-Scoring-Model/2.4"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
            odds_health(response.headers, "FanDuel/DraftKings totals and moneylines")
            return payload
    except HTTPError as error:
        odds_health(error.headers or {}, f"HTTP {error.code}")
    except (URLError, TimeoutError, ValueError):
        odds_health({}, "network or response error")
    return []


def match_quotes(events, games, as_of):
    quotes = {}
    priorities = {"fanduel": 0, "draftkings": 1}
    for event in events:
        start = parse_time(event["commence_time"])
        candidates = [g for g in games if team_matches(event["away_team"], g["awayTeam"])
                      and team_matches(event["home_team"], g["homeTeam"])
                      and abs((parse_time(g["startTimeUTC"]) - start).total_seconds()) <= 7200]
        if len(candidates) != 1:
            continue
        game = candidates[0]
        cutoff = min(start, parse_time(game["startTimeUTC"]))
        if (as_of >= cutoff or game["gameState"] not in {"FUT", "PRE"}
                or game.get("gameScheduleState") in {"PPD", "CNCL"}):
            continue
        for book in event["bookmakers"]:
            if book["key"] not in priorities:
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
                old = quotes.get(game_id)
                if (old is None or priorities[book["key"]] < priorities[old[1].removesuffix("_main")]
                        or (old[1] == f"{book['key']}_main" and quote_time > parse_time(old[3]))):
                    label = "FanDuel" if book["key"] == "fanduel" else "DraftKings"
                    quotes[game_id] = (line, f"{book['key']}_main", int(over_odds), quote_time.isoformat(),
                                       f"The Odds API / {label}", int(under_odds))
    return {game_id: [quote] for game_id, quote in quotes.items()}


def match_moneylines(events, games, as_of):
    quotes = {}
    priorities = {"fanduel": 0, "draftkings": 1}
    for event in events:
        start = parse_time(event["commence_time"])
        candidates = [g for g in games if team_matches(event["away_team"], g["awayTeam"])
                      and team_matches(event["home_team"], g["homeTeam"])
                      and abs((parse_time(g["startTimeUTC"]) - start).total_seconds()) <= 7200]
        if len(candidates) != 1:
            continue
        game = candidates[0]
        cutoff = min(start, parse_time(game["startTimeUTC"]), as_of)
        if (as_of >= min(start, parse_time(game["startTimeUTC"])) or game["gameState"] not in {"FUT", "PRE"}
                or game.get("gameScheduleState") in {"PPD", "CNCL"}):
            continue
        for book in event["bookmakers"]:
            if book["key"] not in priorities:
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
                old = quotes.get(game_id)
                if (old is None or priorities[book["key"]] < priorities[old["bookmaker"]]
                        or (book["key"] == old["bookmaker"] and parse_time(timestamp) > parse_time(old["quoted_at"]))):
                    quotes[game_id] = {"away_moneyline": prices["awayTeam"], "home_moneyline": prices["homeTeam"],
                                       "quoted_at": timestamp, "bookmaker": book["key"]}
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
    except (OSError, ValueError) as exc:
        print(f"NHL starter confirmation unavailable for {game['id']}: {exc}", file=sys.stderr)
        return {}
    return extract_starters(payload, game)


def extract_starters(payload, game):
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


class NextDataParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            self.active = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)


def morning_skate_starters(slate):
    """Match Daily Faceoff's embedded game data by teams and scheduled start."""
    selections = {}
    for day in sorted({game["date"] for game in slate}):
        try:
            request = Request(f"{DAILY_FACEOFF}/{day}", headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(request, timeout=20) as response:
                html = response.read(5_000_001)
            if len(html) > 5_000_000:
                raise ValueError("starting-goalie page too large")
            parser = NextDataParser()
            parser.feed(html.decode("utf-8"))
            games = json.loads("".join(parser.parts))["props"]["pageProps"]["data"]
            if not isinstance(games, list):
                raise ValueError("invalid starting-goalie game list")
            for game in (g for g in slate if g["date"] == day):
                matches = []
                for entry in games:
                    if not isinstance(entry, dict):
                        continue
                    if any(team_code(entry.get(f"{side}TeamAbbreviation", "")) !=
                           team_code(game[f"{side}Team"]["abbrev"]) for side in ("away", "home")):
                        continue
                    try:
                        timestamp = entry["dateGmt"]
                        start = parse_time(timestamp if timestamp.endswith("Z") or
                                           re.search(r"[+-]\d\d:\d\d$", timestamp) else timestamp + "Z")
                    except (KeyError, TypeError, ValueError):
                        continue
                    if abs((start - parse_time(game["startTimeUTC"])).total_seconds()) <= 7200:
                        matches.append(entry)
                if len(matches) != 1:
                    print(f"Morning-skate goalie matchup unavailable or ambiguous for {game['id']}",
                          file=sys.stderr)
                    continue
                entry = matches[0]
                for side in ("away", "home"):
                    name = entry.get(f"{side}GoalieName")
                    strength = str(entry.get(f"{side}NewsStrengthName") or "").casefold()
                    status = {"confirmed": "DFO_CONFIRMED", "expected": "EXPECTED",
                              "likely": "EXPECTED", "probable": "EXPECTED"}.get(strength)
                    if isinstance(name, str) and name.strip() and status:
                        selections[game["id"], f"{side}Team"] = (name.strip(), status)
        except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
            print(f"Morning-skate goalie coverage unavailable for {day}: {exc}", file=sys.stderr)
    return selections


def live_rosters(slate):
    """Read explicit injury flags only; roster omissions are not injury evidence."""
    teams = {team_code(g[side]["abbrev"]) for g in slate for side in ("awayTeam", "homeTeam")}

    def load(code):
        try:
            roster = request_json(f"{NHL_WEB}/roster/{code}/current")
            stats = request_json(f"{NHL_WEB}/club-stats/{code}/now")
            skaters = stats["skaters"]
            if not isinstance(skaters, list):
                raise ValueError("Invalid NHL skater summary")
            players = {p["id"]: p for group in ("forwards", "defensemen", "goalies")
                       for p in roster[group]}
            return code, (players, skaters)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"NHL roster/injury coverage unavailable for {code}: {exc}", file=sys.stderr)
            return code, None

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(load, sorted(teams)))


def skater_absences(roster, game_players=()):
    """Apply scoring impact to injured top-six forwards and high-TOI defenders."""
    empty = {"injury_status": "UNAVAILABLE", "missing_top6_forwards": None,
             "missing_top4_defensemen": None, "injury_attack_adjustment": 0.,
             "injury_defense_adjustment": 0.}
    if roster is None:
        return empty
    players, skaters = roster
    statuses = {}
    for player in [*players.values(), *game_players]:
        status = player.get("injuryStatus")
        if status is not None:
            player_id = player.get("playerId", player.get("id"))
            if player_id is not None:
                statuses[player_id] = str(status).upper()
    # Public NHL responses often omit injuryStatus entirely, including healthy players.
    if not statuses:
        return empty
    groups = {"F": [], "D": []}
    for player in skaters:
        position = player.get("positionCode", players.get(player["playerId"], {}).get("positionCode"))
        toi = player.get("avgTimeOnIcePerGame")
        if position not in {"C", "L", "R", "F", "D"} or not isinstance(toi, (int, float)) or not isfinite(toi):
            continue
        groups["D" if position == "D" else "F"].append((toi, player["playerId"]))
    result = dict(empty, injury_status="PARTIAL")
    for group, limit, count_key in (("F", 6, "missing_top6_forwards"),
                                    ("D", 4, "missing_top4_defensemen")):
        regulars = sorted(groups[group], reverse=True)[:limit]
        if group == "F" and len(regulars) < limit:
            continue
        missing = [(toi, statuses.get(player)) for toi, player in regulars
                   if statuses.get(player) in {"IR", "OUT", "DTD"}]
        if len(regulars) >= limit:
            result[count_key] = len(missing)
        if group == "D":
            missing = [(toi, statuses.get(player)) for toi, player in groups[group]
                       if toi >= 1140 and statuses.get(player) in {"IR", "OUT", "DTD"}]
        result["injury_attack_adjustment"] -= sum(
            .12 if status == "DTD" else .18 for _, status in missing)
    regulars = [player for _, player in sorted(groups["F"], reverse=True)[:6]]
    regulars += [player for toi, player in groups["D"] if toi >= 1140]
    if len(groups["F"]) >= 6 and len(groups["D"]) >= 4 and all(player in statuses for player in regulars):
        result["injury_status"] = "READY"
    return result


def live_game_context(slate, rosters):
    def load(game):
        try:
            landing = request_json(f"{NHL}/{game['id']}/landing")
            if landing.get("id") != game["id"] or landing.get("gameState") not in {"FUT", "PRE"}:
                raise ValueError("Mismatched or non-pregame NHL landing")
        except (OSError, ValueError) as exc:
            print(f"NHL game-center coverage unavailable for {game['id']}: {exc}", file=sys.stderr)
            landing = {}
        fields = {}
        injury_players = defaultdict(list)
        team_ids = {game[f"{side}Team"]["id"]: side for side in ("away", "home")}

        def visit(node, side=None):
            if isinstance(node, list):
                for item in node:
                    visit(item, side)
            elif isinstance(node, dict):
                own_side = team_ids.get(node.get("teamId"), side)
                if "injuryStatus" in node and own_side is not None:
                    injury_players[own_side].append(node)
                for key, value in node.items():
                    child_side = key.removesuffix("Team") if key in {"awayTeam", "homeTeam"} else own_side
                    visit(value, child_side)

        visit(landing)
        starters = extract_starters(landing, game)
        for side in ("away", "home"):
            roster = rosters.get(team_code(game[f"{side}Team"]["abbrev"]))
            try:
                coverage = skater_absences(roster, injury_players[side])
            except (ValueError, KeyError, TypeError) as exc:
                print(f"NHL injury coverage invalid for {game['id']} {side}: {exc}", file=sys.stderr)
                coverage = skater_absences(None)
            fields.update({f"{side}_{key}": value for key, value in coverage.items()})
            player = roster[0].get(starters.get(f"{side}Team"), {}) if roster else {}
            name = " ".join(player.get(key, {}).get("default", "") for key in ("firstName", "lastName")).strip()
            if name:
                fields[f"{side}_selected_goalie"] = name
        return game["id"], (starters, fields)

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(load, slate))


def live_goalie_profiles(season, today, goalie_games):
    """Join official started-game summaries to MoneyPuck GSAx, strictly before today."""
    try:
        rows = []
        start = 0
        while True:
            params = urlencode({"isAggregate": "false", "isGame": "true", "start": start, "limit": 100,
                                "cayenneExp": f'seasonId={season}{season + 1} and gameTypeId=2 '
                                f'and gameDate<"{today}"'})
            payload = request_json(f"https://api.nhle.com/stats/rest/en/goalie/summary?{params}")
            rows.extend(payload["data"])
            start += len(payload["data"])
            if start >= payload["total"]:
                break
            if not payload["data"]:
                raise ValueError("Incomplete NHL goalie summaries")
        history = defaultdict(list)
        for row in rows:
            if row["gamesStarted"] != 1 or row["gameDate"][:10] >= today:
                continue
            history[row["goalieId"]].append(row)
        profiles = {}
        for player, starts in history.items():
            starts = sorted(starts, key=lambda row: (row["gameDate"], row["gameId"]))[-10:]
            shots = sum(row["shotsAgainst"] for row in starts)
            saves = sum(row["saves"] for row in starts)
            if not 0 <= saves <= shots or shots <= 0:
                print(f"NHL recent SV% unavailable for {player}: invalid or zero shots/saves", file=sys.stderr)
                continue
            matched = [entry for row in starts for entry in goalie_games.get(row["gameId"], ())
                       if entry[0] == player]
            if any(not isfinite(entry[1]) or entry[1] <= 0 or not isfinite(entry[2]) for entry in matched):
                raise ValueError(f"Invalid MoneyPuck starter metrics for {player}")
            seconds = sum(entry[1] for entry in matched)
            gsax = sum(entry[2] for entry in matched)
            complete = len(matched) == len(starts) and seconds > 0
            profiles[player] = {"sv": saves / shots, "starts": len(starts),
                                "last_start": (starts[-1]["gameDate"], starts[-1]["gameId"]),
                                "gsax": gsax if complete else None, "seconds": seconds if complete else 0.,
                                "gsax60": gsax * 3600 / seconds if complete else None, "rank": None}
        ranked = [p["gsax60"] for p in profiles.values() if p["starts"] == 10 and p["gsax60"] is not None]
        if len(ranked) >= 32:
            for profile in profiles.values():
                if profile["starts"] == 10 and profile["gsax60"] is not None:
                    profile["rank"] = 1 + sum(value > profile["gsax60"] for value in ranked)
        return profiles
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"NHL last-10-start goalie coverage unavailable: {exc}", file=sys.stderr)
        return {}


def live_shot_offenses(season, today):
    try:
        params = urlencode({"limit": -1, "cayenneExp": f'seasonId={season}{season + 1} and gameTypeId=2 '
                            f'and gameDate<"{today}"'})
        payload = request_json(f"https://api.nhle.com/stats/rest/en/team/summary?{params}")
        rows = payload["data"]
        if len(rows) != payload["total"] or len(rows) != 32:
            raise ValueError("Incomplete NHL shot-volume rankings")
        rates = {row["teamId"]: row["shotsForPerGame"] for row in rows}
        if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in rates.values()):
            raise ValueError("Invalid NHL shot-volume rates")
        cutoff = sorted(rates.values(), reverse=True)[11]
        return {team for team, rate in rates.items() if rate >= cutoff}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"NHL shot-volume rankings unavailable: {exc}", file=sys.stderr)
        return set()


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


def daily_goalies(frame, games, slate, today, goalie_games=None, *, contexts=None, profiles=None, morning=None,
                  rosters=None):
    teams, players = goalie_ratings(frame)
    for code, roster in (rosters or {}).items():
        if not roster:
            continue
        known = {entry[2][0] for entry in teams[code]}
        for player_id, player in roster[0].items():
            if player.get("positionCode") != "G" or player_id in known:
                continue
            name = " ".join(player.get(key, {}).get("default", "") for key in ("firstName", "lastName")).strip()
            if name:
                item = (player_id, name, None)
                teams[code].append((0, 0, item))
                players.setdefault(player_id, item)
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
    if contexts is None:
        with ThreadPoolExecutor(max_workers=6) as pool:
            verified = list(pool.map(official_starters, [g for g in slate if g["date"] == today]))
    else:
        verified = [contexts[g["id"]][0] for g in slate if g["date"] == today]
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
            elif (game["id"], side) in (morning or {}):
                name, status = morning[game["id"], side]
                matches = [entry[2] for entry in depth if normalized(entry[2][1]) == normalized(name)]
                item = matches[0] if len(matches) == 1 else (None, name, None)
                if len(matches) != 1:
                    print(f"Morning-skate goalie {name} for {team['abbrev']} has no unique statistics match",
                          file=sys.stderr)
            elif depth:
                ranked = sorted(depth, key=lambda entry: (-(profiles or {}).get(entry[2][0], {}).get("starts", 0),
                                                           -entry[0], -entry[1], entry[2][0]))
                last = max(depth, key=lambda entry: (profiles or {}).get(entry[2][0], {}).get("last_start", ("", 0)))
                if b2b and len(depth) > 1:
                    previous = last if (profiles or {}).get(last[2][0], {}).get("last_start") else ranked[0]
                    ranked = [entry for entry in ranked if entry[2][0] != previous[2][0]]
                item = ranked[0][2]
                status = ("PROJECTED_NO_BACKUP_DATA" if b2b and len(depth) < 2
                          else "PROJECTED_BACKUP" if b2b else "PROJECTED_STARTER")
            else:
                item, status = (None, "", None), "NO_GOALIE_DATA"
                print(f"No goalie data available for {team['abbrev']} in {game['id']}", file=sys.stderr)
            backup = (bool(depth) and item[0] is not None
                      and item[0] != depth[0][2][0]
                      and any(entry[2][0] == item[0] for entry in depth[1:]))
            games10 = recent.get((game["id"] // 1_000_000, item[0]), [])
            seconds10 = sum(seconds for _, seconds in games10)
            gsax60 = sum(gsax for gsax, _ in games10) * 3600 / seconds10 if seconds10 > 0 else None
            rank = (1 + sum(value > gsax60 for value in rates60.get(game["id"] // 1_000_000, ()))
                    if gsax60 is not None else None)
            profile = (profiles or {}).get(item[0], {})
            if profiles is not None:
                gsax60, rank = profile.get("gsax60"), profile.get("rank")
            selections[game["id"], side] = (*item, status, backup, save_percentages.get(item[0]),
                                             profile.get("gsax") if profiles is not None else
                                             sum(gsax for gsax, _ in games10) if games10 else None,
                                             profile.get("seconds", 0) if profiles is not None else seconds10,
                                             profile.get("starts", 0) if profiles is not None else len(games10),
                                             gsax60, rank, profile.get("sv"))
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


