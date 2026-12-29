"""Point-in-time NHL scoring inputs. Team and goalie data by MoneyPuck.com."""
from collections import defaultdict
import csv
from io import BytesIO, TextIOWrapper
import json
from math import isfinite
import sys
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zipfile import ZipFile

MONEYPUCK = "https://peter-tanner.com/moneypuck/downloads"
TEAM_CSV = "https://moneypuck.com/moneypuck/playerData/careers/gameByGame/all_teams.csv"
BACK_TO_BACK_GOALS = .20
MIN_TEAM_GAMES = 5
MIN_LEAGUE_GAMES = 100


def fetch(url):
    request = Request(url, headers={"User-Agent": "NHL-Scoring-Model/2.0"})
    with urlopen(request, timeout=65) as response:
        return response.read()


def season_rows(url):
    with ZipFile(BytesIO(fetch(url))) as archive:
        member, = [n for n in archive.namelist() if n.endswith(".csv") and not n.startswith("__")]
        with archive.open(member) as raw, TextIOWrapper(raw, encoding="utf-8-sig") as stream:
            yield from csv.DictReader(stream)


def load_goalie_games(season):
    """Read historical all-situations GSAx and time on ice in seconds."""
    games = defaultdict(list)
    for row in season_rows(f"{MONEYPUCK}/seasonPlayersSummary/goalies/{season}.zip"):
        if row["situation"] == "all" and float(row["icetime"]) > 0:
            games[int(row["gameId"])].append((int(row["playerId"]),
                                             float(row["icetime"]),
                                             float(row["xGoals"]) - float(row["goals"])))
    return games


def load_team_data(game_ids):
    request = Request(TEAM_CSV, headers={"User-Agent": "NHL-Scoring-Model/2.1"})
    stats = defaultdict(dict)
    five_on_five = defaultdict(dict)
    with urlopen(request, timeout=65) as response, TextIOWrapper(response, encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            game_id = int(row["gameId"])
            if game_id not in game_ids:
                continue
            if row["situation"] == "all":
                seconds = float(row["iceTime"]) if row.get("iceTime") else 3600.
                if not isfinite(seconds) or seconds <= 0:
                    raise ValueError(f"Invalid MoneyPuck ice time for {game_id}")
                rates = tuple(
                    3600 * float(row[key]) / seconds for key in ("xGoalsFor", "xGoalsAgainst"))
                if not all(isfinite(value) and value >= 0 for value in rates):
                    raise ValueError(f"Invalid MoneyPuck all-situations metrics for {game_id}")
                stats[game_id][row["home_or_away"]] = rates
                if row.get("penalityMinutesFor") and row.get("iceTime"):
                    penalty = (float(row["penalityMinutesFor"]), float(row["iceTime"]))
                    if not all(isfinite(value) and value >= 0 for value in penalty):
                        raise ValueError(f"Invalid MoneyPuck penalty metrics for {game_id}")
                    stats[game_id][row["home_or_away"]] += penalty
            elif row["situation"] == "5on5":
                values = tuple(float(row[key]) for key in
                               ("xGoalsFor", "xGoalsAgainst", "highDangerShotsFor",
                                "highDangerShotsAgainst", "iceTime", "goalsFor", "goalsAgainst"))
                if not all(isfinite(value) and value >= 0 for value in values):
                    raise ValueError(f"Invalid MoneyPuck 5v5 metrics for {game_id}")
                if values[4] > 0:
                    five_on_five[game_id][row["home_or_away"]] = values
    return stats, five_on_five


def load_powerplays(game_ids, cutoffs):
    """Load season PP/PK percentages through each forecast's historical cutoff."""
    if not game_ids:
        return {}
    result = {}
    try:
        seasons = {game_id // 1_000_000 for game_id in game_ids}
        for cutoff in sorted(set(cutoffs)):
            season = cutoff.year if cutoff.month >= 7 else cutoff.year - 1
            if season not in seasons:
                continue
            params = urlencode({"cayenneExp": f'seasonId={season}{season + 1} and gameTypeId=2 '
                                f'and gameDate<="{cutoff.isoformat()}"'})
            payload = json.loads(fetch(f"https://api.nhle.com/stats/rest/en/team/summary?{params}"))
            if len(payload["data"]) != payload["total"]:
                raise ValueError("Incomplete NHL team summary response")
            teams = {}
            for row in payload["data"]:
                if row["seasonId"] != int(f"{season}{season + 1}"):
                    raise ValueError("Unexpected season in NHL team summary")
                pp, pk = float(row["powerPlayPct"]), float(row["penaltyKillPct"])
                if not all(isfinite(value) and 0 <= value <= 1 for value in (pp, pk)):
                    raise ValueError(f"Invalid NHL PP/PK percentages for team {row['teamId']}")
                pim = row.get("penaltyMinutesPerGame")
                teams[row["teamId"]] = {"pp_pct": pp, "pk_pct": pk,
                                        "pim60": float(pim) if pim is not None else None}
            result[season, cutoff.isoformat()] = teams
    except (URLError, TimeoutError, ValueError, KeyError, TypeError) as exc:
        print(f"NHL power-play data unavailable; using baseline fallback: {exc}", file=sys.stderr)
        return {}
    return result


def underlying_games(games, five_on_five):
    result = defaultdict(dict)
    for game in games:
        pair = five_on_five.get(game["id"], {})
        away, home = game["awayTeam"]["id"], game["homeTeam"]["id"]
        if {"AWAY", "HOME"} <= pair.keys():
            result[game["id"]] = {
                away: pair["AWAY"], home: pair["HOME"],
            }
    return result


def weighted_metrics(history, special_teams):
    """Combine season exposure-weighted 5v5 rates with dated PP/PK percentages."""
    totals = [0.] * 7
    for row in history:
        for index, value in enumerate(row[:7]):
            totals[index] += value
    if not history or totals[4] <= 0:
        return None
    return {
        "xgf60": 3600 * totals[0] / totals[4], "xga60": 3600 * totals[1] / totals[4],
        "hdcf60": 3600 * totals[2] / totals[4], "hdca60": 3600 * totals[3] / totals[4],
        "gf60": 3600 * totals[5] / totals[4] if all(len(row) >= 7 for row in history) else None,
        "ga60": 3600 * totals[6] / totals[4] if all(len(row) >= 7 for row in history) else None,
        **(special_teams or {}),
    }


def metric_scoring_rates(baseline, away, home, league, venue):
    rates = []
    components = {}
    for index, (name, attack, defense) in enumerate((("away", away, home), ("home", home, away))):
        xg = venue[index] * attack["xgf60"] * defense["xga60"] / league["xgf60"] ** 2
        danger = venue[index] * attack["hdcf60"] * defense["hdca60"] / league["hdcf60"] ** 2
        pp = attack["pp_pct"] * (1 - defense["pk_pct"]) / league["pp_pct"] ** 2
        special = venue[index] * pp
        rates.append(.50 * baseline[index] + .30 * xg + .10 * danger + .10 * special)
        components.update({f"{name}_baseline_component": baseline[index], f"{name}_5v5_component": xg,
                           f"{name}_danger_component": danger, f"{name}_special_teams_component": special})
    return rates, components


def blended_rates(history):
    return tuple((.70 * sum(r[i] for r in history) + .30 * sum(r[i + 2] for r in history))
                 / len(history) for i in (0, 1))


def scoring_rates(away, home, league, away_goalie=0., home_goalie=0.,
                  away_back_to_back=False, home_back_to_back=False):
    af, aa = blended_rates(away)
    hf, ha = blended_rates(home)
    league_away, league_home, regulation_away, regulation_home = league
    # Regulation averages retain empty-net goals. Only a regulation tie
    # receives an additional goal when the full-game result is settled.
    return (
        max(.2, regulation_away * af * ha / league_away ** 2
            - home_goalie + BACK_TO_BACK_GOALS * home_back_to_back),
        max(.2, regulation_home * hf * aa / league_home ** 2
            - away_goalie + BACK_TO_BACK_GOALS * away_back_to_back),
    )
