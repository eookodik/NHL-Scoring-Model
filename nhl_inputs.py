"""Point-in-time NHL scoring inputs. Shot and goalie data by MoneyPuck.com."""
from collections import Counter, defaultdict
import csv
from io import BytesIO, TextIOWrapper
import math
from urllib.request import Request, urlopen
from zipfile import ZipFile

MONEYPUCK = "https://peter-tanner.com/moneypuck/downloads"
TEAM_CSV = "https://moneypuck.com/moneypuck/playerData/careers/gameByGame/all_teams.csv"
BACK_TO_BACK_GOALS = .20
MIN_TEAM_GAMES = 5
MIN_CALIBRATION_GAMES = 100


def fetch(url):
    request = Request(url, headers={"User-Agent": "NHL-Scoring-Model/2.0"})
    with urlopen(request, timeout=65) as response:
        return response.read()


def season_rows(url):
    with ZipFile(BytesIO(fetch(url))) as archive:
        member, = [n for n in archive.namelist() if n.endswith(".csv") and not n.startswith("__")]
        with archive.open(member) as raw, TextIOWrapper(raw, encoding="utf-8-sig") as stream:
            yield from csv.DictReader(stream)


def load_shots(season):
    games = defaultdict(lambda: [[0., 0, 0, 0], [0., 0, 0, 0]])
    for row in season_rows(f"{MONEYPUCK}/shots_{season}.zip"):
        if float(row["isPlayoffGame"]) != 0 or int(row["period"]) > 3:
            continue
        raw_id = int(row["game_id"])
        game_id = raw_id if raw_id >= 1_000_000_000 else season * 1_000_000 + raw_id
        team = games[game_id][int(float(row["isHomeTeam"]))]
        goal = int(float(row["goal"]))
        if float(row["shotOnEmptyNet"]):
            team[3] += goal
        else:
            team[0] += float(row["xGoal"])
            team[1] += int(float(row["shotWasOnGoal"]))
            team[2] += goal
    return games


def fit_game(side_stats, regulation_scores, final_total):
    away, home = side_stats
    if [away[2] + away[3], home[2] + home[3]] != list(regulation_scores):
        return None
    return (abs(away[2] - home[2]), away[3] + home[3],
            final_total - sum(regulation_scores))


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
    league_away, league_home, clean_away, clean_home = league
    # Scale the full-game team indexes to clean regulation scoring before
    # the settlement model adds empty-net and OT/shootout goals.
    return (
        max(.2, clean_away * af * ha / league_away ** 2
            - home_goalie + BACK_TO_BACK_GOALS * home_back_to_back),
        max(.2, clean_home * hf * aa / league_home ** 2
            - away_goalie + BACK_TO_BACK_GOALS * away_back_to_back),
    )


def calibrated_distribution(away_rate, home_rate, samples):
    def poisson(rate):
        probabilities = [math.exp(-rate)]
        for goals in range(1, 31):
            probabilities.append(probabilities[-1] * rate / goals)
        return probabilities

    transitions = defaultdict(Counter)
    for margin, empty, extra in samples:
        transitions[min(3, margin)][empty + extra] += 1
    kernels = {}
    for margin in range(4):
        kernel = transitions[margin]
        # Prior assumes no empty-net scoring, with one settlement goal for a tie.
        kernel[int(margin == 0)] += 20
        count = sum(kernel.values())
        kernels[margin] = [(extra, n / count) for extra, n in kernel.items()]
    totals = Counter()
    for a, pa in enumerate(poisson(away_rate)):
        for h, ph in enumerate(poisson(home_rate)):
            for extra, chance in kernels[min(3, abs(a - h))]:
                totals[a + h + extra] += pa * ph * chance
    mass = sum(totals.values())
    return {total: probability / mass for total, probability in totals.items()}


