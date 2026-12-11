"""Point-in-time NHL scoring inputs. Shot and goalie data by MoneyPuck.com."""
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from html import unescape
from io import BytesIO, TextIOWrapper
import math
import re
from urllib.request import Request, urlopen
from zipfile import ZipFile

MONEYPUCK = "https://peter-tanner.com/moneypuck/downloads"
STARTERS = "https://hockeyinsights.ca/goalies/"
SHOT_PRIOR = 800
GOALIE_MINUTES_PRIOR = 600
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


def load_goalies(season):
    games = defaultdict(list)
    for row in season_rows(f"{MONEYPUCK}/seasonPlayersSummary/goalies/{season}.zip"):
        if row["situation"] == "all":
            games[int(row["gameId"])].append(
                (int(row["playerId"]), float(row["icetime"]) / 60,
                 float(row["xGoals"]) - float(row["goals"])))
    return games


def parse_starters(html, day, as_of):
    build = re.search(r"Starting goalies, (\w+ \d+, \d{4}): \d+ games?\. Built ([\d-]+ [\d:]+) UTC", html)
    if not build or datetime.strptime(build[1], "%B %d, %Y").date() != day:
        return {}
    built = datetime.fromisoformat(build[2]).replace(tzinfo=timezone.utc)
    if built > as_of:
        return {}
    starters = {}
    for row in re.findall(r'<div[^>]+class="hi-static-row"[^>]*>(.*?)</div>', html, flags=re.S):
        entries = re.findall(
            r'<a href="/team/[^"]+">([A-Z]{2,3})</a>\s*'
            r'<a href="/players/(\d+)/">([^<]+)</a>\s*<small>\(([^)]+)\)</small>',
            row)
        if len(entries) != 2:
            continue
        away, home = entries[0][0], entries[1][0]
        for team, player_id, name, status in entries:
            if status == "Confirmed":
                starters[away, home, team] = int(player_id), unescape(name), built
    return starters


def fit_game(side_stats, regulation_scores, final_total):
    away, home = side_stats
    if [away[2] + away[3], home[2] + home[3]] != list(regulation_scores):
        return None
    return (abs(away[2] - home[2]), away[3] + home[3],
            final_total - sum(regulation_scores))


def blended_xg(history):
    season, recent = history, history[-10:]
    return tuple(.65 * sum(r[i] for r in season) / len(season)
                 + .35 * sum(r[i] for r in recent) / len(recent) for i in (0, 1))


def scoring_rates(away, home, league, away_goalie=0., home_goalie=0.):
    axf, axa = blended_xg(away)
    hxf, hxa = blended_xg(home)
    al, hl, league_shots, league_goals = league
    # Shrink actual and expected conversion toward the same measured league rate.
    # Their ratio isolates finishing beyond the shot quality already captured by xG.
    league_pct = league_goals / league_shots

    def finishing(history):
        xg = sum(r[0] for r in history)
        shots = sum(r[2] for r in history)
        goals = sum(r[3] for r in history)
        denominator = shots + SHOT_PRIOR
        actual = (goals + SHOT_PRIOR * league_pct) / denominator
        expected = (xg + SHOT_PRIOR * league_pct) / denominator
        return actual / expected

    return (max(.2, axf * hxa / al * finishing(away) - home_goalie),
            max(.2, hxf * axa / hl * finishing(home) - away_goalie))


def goalie_rate(totals):
    minutes, gsax = totals
    return max(-.8, min(.8, gsax * 60 / (minutes + GOALIE_MINUTES_PRIOR)))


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
