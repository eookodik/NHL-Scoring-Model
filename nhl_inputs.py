"""Point-in-time NHL scoring inputs. Team and goalie data by MoneyPuck.com."""
from collections import defaultdict
import csv
from io import BytesIO, TextIOWrapper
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


def load_team_xg(game_ids):
    request = Request(TEAM_CSV, headers={"User-Agent": "NHL-Scoring-Model/2.1"})
    stats = defaultdict(dict)
    with urlopen(request, timeout=65) as response, TextIOWrapper(response, encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream):
            if row["situation"] == "all" and int(row["gameId"]) in game_ids:
                stats[int(row["gameId"])][row["home_or_away"]] = (
                    float(row["xGoalsFor"]), float(row["xGoalsAgainst"]))
    return stats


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
