"""Chronological regular-season NHL totals model."""
import argparse
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import time
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from openpyxl import Workbook

import nhl_inputs
import nhl_automation

VERSION = "v1.1"
PRIMARY_VERSION = "v3.0"
HISTORY_DAYS = 400
WINDOW = 35
PRIOR_GAMES = 12
LINES = (4.5, 5, 5.5, 6, 6.5, 7, 7.5)
STANDARD_MAIN_LINES = (5.5, 6.0, 6.5)
PLAY_MIN_WIN = 0.54
TOP_PLAY_MIN_WIN = 0.56
EASTERN = ZoneInfo("America/New_York")


def get_week(day):
    request = Request(f"https://api-web.nhle.com/v1/schedule/{day}",
                      headers={"User-Agent": "NHL-Scoring-Model/1.0"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=15) as response:
                week = json.load(response)["gameWeek"]
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    dates = [date.fromisoformat(entry["date"]) for entry in week]
    if dates != [day + timedelta(days=offset) for offset in range(7)]:
        raise ValueError(f"Unexpected schedule window for {day}")
    return week


def get_schedule(start, end):
    games = {}
    starts = [start + timedelta(days=offset)
              for offset in range(0, (end - start).days + 1, 7)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for week in pool.map(get_week, starts):
            for entry in week:
                if not start <= date.fromisoformat(entry["date"]) <= end:
                    continue
                for game in entry["games"]:
                    if game["gameType"] == 2:
                        games[game["id"]] = {**game, "date": entry["date"]}
    return sorted(games.values(), key=lambda game: (game["date"], game["startTimeUTC"], game["id"]))


def parse_time(value):
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.utcoffset() is None:
        raise ValueError("Timestamp requires a timezone")
    return timestamp


def scores(game):
    if game["gameState"] not in {"FINAL", "OFF"}:
        return None
    away = game["awayTeam"]["score"]
    home = game["homeTeam"]["score"]
    period = game["gameOutcome"]["lastPeriodType"]
    if period not in {"REG", "OT", "SO"} or away == home:
        raise ValueError(f"Unexpected final score or period for {game['id']}")
    finished_after_regulation = period in {"OT", "SO"}
    reg_away = away - int(finished_after_regulation and away > home)
    reg_home = home - int(finished_after_regulation and home > away)
    if finished_after_regulation and reg_away != reg_home:
        raise ValueError(f"Invalid OT/shootout score for {game['id']}")
    return away + home, reg_away, reg_home


def smoothed(values, prior):
    return (sum(values) + PRIOR_GAMES * prior) / (len(values) + PRIOR_GAMES)


def distribution(away_rate, home_rate):
    """Full-game totals from a shared-component bivariate Poisson model."""
    def poisson(rate):
        probabilities = [math.exp(-rate)]
        if probabilities[0] == 0:
            raise ValueError("Expected goals exceed the supported numerical range")
        goals = 1
        while True:
            probabilities.append(probabilities[-1] * rate / goals)
            ratio = rate / (goals + 1)
            if ratio < 1 and probabilities[-1] * ratio / (1 - ratio) < 1e-14:
                break
            goals += 1
        return probabilities

    if not all(math.isfinite(rate) and rate > 0 for rate in (away_rate, home_rate)):
        raise ValueError("Expected goals must be finite and positive")
    shared = min(.10, away_rate / 2, home_rate / 2)
    totals = defaultdict(float)
    away_probs = poisson(away_rate - shared)
    home_probs = poisson(home_rate - shared)
    for shared_goals, p_shared in enumerate(poisson(shared)):
        for away, p_away in enumerate(away_probs):
            for home, p_home in enumerate(home_probs):
                totals[away + home + 2 * shared_goals + (away == home)] += p_shared * p_away * p_home
    mass = sum(totals.values())
    return {goals: probability / mass for goals, probability in totals.items()}


def scheduled_team_ids(games, season, completed_only=False):
    return {game[side]["id"] for game in games
            if game["id"] // 1_000_000 == season
            and game.get("gameScheduleState", "OK") not in {"PPD", "CNCL"}
            and game["gameState"] in ({"FINAL", "OFF"} if completed_only else
                                      {"FUT", "PRE", "LIVE", "CRIT", "FINAL", "OFF"})
            for side in ("awayTeam", "homeTeam")}


def b2b_split(history):
    if not history:
        return None, None
    return tuple(sum(game[index] for game in history) / len(history) for index in (0, 1))


def b2b_adjustments(away_b2b, home_b2b):
    fatigue = [-.25 * bool(away_b2b), -.12 * bool(home_b2b)]
    return [fatigue[0], fatigue[1] + .20 * bool(away_b2b)], fatigue


def rest_caution(game):
    labels = []
    for side, label in (("away", "Road B2B"), ("home", "Home B2B")):
        value = game.get(f"{side}_back_to_back")
        if value is True or value == "True":
            labels.append(f"{game[side]}: {label}")
        elif value not in (False, "False"):
            labels.append(f"{game[side]}: unknown")
    return ", ".join(labels) if labels else "1d+"


def bottom_offenses(season_history, season):
    rates = {team: sum(gf for gf, _ in games) / len(games)
             for (year, team), games in season_history.items()
             if year == season and len(games) >= nhl_inputs.MIN_TEAM_GAMES}
    if len(rates) != 32:
        return None
    cutoff = sorted(rates.values())[9]
    return {team for team, rate in rates.items() if rate <= cutoff}


def goalie_adjustment(selection):
    if not selection or not goalie_status(selection[3]):
        return 0.
    sv = selection[11] if len(selection) > 11 and selection[11] is not None else selection[5] if len(selection) > 5 else None
    gsax = selection[6] if len(selection) > 6 else None
    seconds = selection[7] if len(selection) > 7 else 0
    rate = selection[9] if len(selection) > 9 else (
        gsax * 3600 / seconds if gsax is not None and seconds else None)
    sv_adjustment = 20 * (sv - .905) if sv is not None and math.isfinite(sv) and 0 <= sv <= 1 else 0.
    gsax_adjustment = .15 * rate if rate is not None and math.isfinite(rate) else 0.
    return max(-.8, min(.8, sv_adjustment + gsax_adjustment))




def forecast(games, start, end, lines, as_of=None, inputs=None):
    by_day = defaultdict(list)
    for game in games:
        by_day[game["date"]].append(game)

    history = defaultdict(lambda: deque(maxlen=WINDOW))
    season_history = defaultdict(list)
    b2b_history = defaultdict(list)
    league = deque()
    team_xg = defaultdict(list)
    missing_xg = defaultdict(int)
    penalty_history = defaultdict(list)
    xg_league = deque()
    team_stats, _, goalie_choices, underlying_stats, special_teams = (
        inputs[:5] if inputs is not None else ({}, {}, {}, {}, {}))
    live_context = inputs[5] if inputs is not None and len(inputs) > 5 else {}
    metric_history = defaultdict(list)
    rows = []
    if not by_day:
        return rows
    first_day = date.fromisoformat(min(by_day))
    for offset in range((end - first_day).days + 1):
        day = (first_day + timedelta(days=offset)).isoformat()
        slate = by_day[day]
        # Leave a full calendar day between results and ratings. The schedule
        # feed gives start times but not historical final-publication timestamps.
        game_date = date.fromisoformat(day)
        ratings_through = (game_date - timedelta(days=2)).isoformat()
        history_from = (game_date - timedelta(days=HISTORY_DAYS)).isoformat()
        for game in by_day.get(ratings_through, ()):
            result = scores(game)
            if result is None:
                continue
            _, away, home = result
            league.append((ratings_through, away, home))
            history[game["awayTeam"]["id"]].append((ratings_through, away, home))
            history[game["homeTeam"]["id"]].append((ratings_through, home, away))
            season = game["id"] // 1_000_000
            previous = scheduled_team_ids(by_day.get(
                (date.fromisoformat(ratings_through) - timedelta(days=1)).isoformat(), ()), season, True)
            for side, opponent in (("awayTeam", "homeTeam"), ("homeTeam", "awayTeam")):
                team = game[side]
                result_pair = (team["score"], game[opponent]["score"])
                season_history[season, team["id"]].append(result_pair)
                if team["id"] in previous:
                    b2b_history[season, team["id"]].append(result_pair)
            for team_id, stats in underlying_stats.get(game["id"], {}).items():
                metric_history[season, team_id].append(stats)
            team_pair = team_stats.get(game["id"], {})
            away_goals, home_goals = away, home
            if {"AWAY", "HOME"} <= team_pair.keys():
                away_stats = (*team_pair["AWAY"][:2], away_goals, home_goals)
                home_stats = (*team_pair["HOME"][:2], home_goals, away_goals)
                for side, team in (("AWAY", game["awayTeam"]), ("HOME", game["homeTeam"])):
                    if len(team_pair[side]) >= 4 and team_pair[side][3] > 0:
                        penalty_history[season, team["id"]].append(team_pair[side][2:4])
                xg_league.append((ratings_through, away_stats, home_stats, away, home))
            else:
                away_stats = (away_goals, home_goals, away_goals, home_goals)
                home_stats = (home_goals, away_goals, home_goals, away_goals)
                for side in ("awayTeam", "homeTeam"):
                    missing_xg[season, game[side]["id"]] += 1
            team_xg[season, game["awayTeam"]["id"]].append(away_stats)
            team_xg[season, game["homeTeam"]["id"]].append(home_stats)
        while xg_league and xg_league[0][0] < history_from:
            xg_league.popleft()
        while league and league[0][0] < history_from:
            league.popleft()
        if not start <= game_date <= end:
            continue
        average_away = (sum(away for _, away, _ in league) / len(league) if league else 0.) or 3.
        average_home = (sum(home for _, _, home in league) / len(league) if league else 0.) or 3.
        average = (average_away + average_home) / 2
        previous_date = (game_date - timedelta(days=1)).isoformat()
        if xg_league:
            n = len(xg_league)
            league_xg = (
                nhl_inputs.blended_rates([a for _, a, _, _, _ in xg_league])[0],
                nhl_inputs.blended_rates([h for _, _, h, _, _ in xg_league])[0],
                sum(a for _, _, _, a, _ in xg_league) / n,
                sum(h for _, _, _, _, h in xg_league) / n,
            )
        team_metrics = {key: nhl_inputs.weighted_metrics(values, special_teams.get(
                            (key[0], ratings_through), {}).get(key[1]))
                        for key, values in metric_history.items() if values}
        for key, metrics in team_metrics.items():
            samples = penalty_history.get(key, [])
            if metrics and samples:
                metrics["pim60"] = 3600 * sum(pim for pim, _ in samples) / sum(seconds for _, seconds in samples)
        metric_leagues = {}
        for season in {key[0] for key in team_metrics}:
            sample = [metrics for (year, _), metrics in team_metrics.items() if year == season and metrics]
            if sample:
                means = {}
                for key in dict.fromkeys(key for metrics in sample for key in metrics):
                    values = [m[key] for m in sample
                              if isinstance(m.get(key), (int, float)) and math.isfinite(m[key])]
                    if values:
                        means[key] = sum(values) / len(values)
                if means.get("xgf60", 0) > 0:
                    metric_leagues[season] = means
        for game in slate:
            if game.get("gameScheduleState") in {"PPD", "CNCL"}:
                continue
            kickoff = parse_time(game["startTimeUTC"])
            if as_of is not None and (kickoff <= as_of or kickoff > as_of + timedelta(hours=72)
                                      or game["gameState"] not in {"FUT", "PRE"}):
                continue
            away_team = game["awayTeam"]
            home_team = game["homeTeam"]
            away_history = [(scored, allowed) for played, scored, allowed
                            in history[away_team["id"]] if played >= history_from]
            home_history = [(scored, allowed) for played, scored, allowed
                            in history[home_team["id"]] if played >= history_from]
            away_attack = smoothed([scored for scored, _ in away_history], average) / average
            home_attack = smoothed([scored for scored, _ in home_history], average) / average
            away_defense = smoothed([allowed for _, allowed in away_history], average) / average
            home_defense = smoothed([allowed for _, allowed in home_history], average) / average
            away_rate = average_away * away_attack * home_defense
            home_rate = average_home * home_attack * away_defense
            baseline_rates = away_rate, home_rate
            scoring_source = "score baseline"
            goalie_fields = {}
            metric_fields = {}
            live_fields = live_context.get(game["id"], {})
            score_model = distribution(away_rate, home_rate)
            model = no_goalie_model = goalie_model = score_model
            season = game["id"] // 1_000_000
            bottom = bottom_offenses(season_history, season)
            away_xg = team_xg[season, away_team["id"]]
            home_xg = team_xg[season, home_team["id"]]
            completed_only = as_of is None or date.fromisoformat(previous_date) < as_of.astimezone(EASTERN).date()
            yesterday = scheduled_team_ids(by_day.get(previous_date, ()), season, completed_only)
            away_back_to_back = away_team["id"] in yesterday
            home_back_to_back = home_team["id"] in yesterday
            split_lists = [b2b_history[season, team["id"]] for team in (away_team, home_team)]
            rest_fields = {}
            for side, sample in zip(("away", "home"), split_lists):
                gf, ga = b2b_split(sample)
                rest_fields.update({f"{side}_b2b_games": len(sample), f"{side}_b2b_gf_per_game": gf,
                                    f"{side}_b2b_ga_per_game": ga})
            for side in ("away", "home"):
                selection = goalie_choices.get((game["id"], f"{side}Team"))
                if selection:
                    player, name, rating, status = selection[:4]
                    backup = selection[4] if len(selection) > 4 else status == "PROJECTED_BACKUP"
                    goalie_fields.update({
                        f"{side}_selected_goalie": name, f"{side}_goalie_player_id": player,
                        f"{side}_goalie_status": status, f"{side}_goalie_gsax_per60_adjustment": rating,
                        f"{side}_goalie_is_backup": backup,
                    })
                    if len(selection) > 5:
                        goalie_fields.update({
                            f"{side}_goalie_save_pct": selection[5],
                            f"{side}_goalie_last10_gsax": selection[6],
                            f"{side}_goalie_last10_seconds": selection[7],
                            f"{side}_goalie_last10_games": selection[8],
                            f"{side}_goalie_last10_gsax60": selection[9] if len(selection) > 9 else None,
                            f"{side}_goalie_gsax_rank": selection[10] if len(selection) > 10 else None,
                            f"{side}_goalie_last10_save_pct": selection[11] if len(selection) > 11 else None,
                        })
            b2b_changes, fatigue = b2b_adjustments(away_back_to_back, home_back_to_back)
            if inputs is None:
                b2b_changes, fatigue = [0., 0.], [0., 0.]
            rest_fields.update(away_b2b_adjustment=b2b_changes[0], home_b2b_adjustment=b2b_changes[1],
                               away_b2b_fatigue=fatigue[0], home_b2b_fatigue=fatigue[1])
            if inputs is not None:
                away_metrics = team_metrics.get((season, away_team["id"]))
                home_metrics = team_metrics.get((season, home_team["id"]))
                league_metrics = metric_leagues.get(season)
                ready = away_metrics is not None and home_metrics is not None and league_metrics is not None
                complete = ready and all(all(metrics.get(key) is not None for key in ("pp_pct", "pk_pct", "pim60"))
                                         for metrics in (away_metrics, home_metrics))
                metric_fields["metrics_status"] = "READY" if complete else (
                    "PARTIAL" if ready else "INSUFFICIENT_PRIOR_METRICS")
                notes = []
                if not league:
                    notes.append("LEAGUE_SCORING_HISTORY_UNAVAILABLE")
                for side, team in (("away", away_team), ("home", home_team)):
                    if missing_xg[season, team["id"]]:
                        notes.append(f"{side.upper()}_XG_PARTIAL_OR_UNAVAILABLE")
                    if not metric_history[season, team["id"]]:
                        notes.append(f"{side.upper()}_5V5_HISTORY_UNAVAILABLE")
                    if team["id"] not in special_teams.get((season, ratings_through), {}):
                        notes.append(f"{side.upper()}_PP_PK_UNAVAILABLE")
                if league_metrics is None:
                    notes.append("LEAGUE_METRICS_UNAVAILABLE")
                for side, metrics in (("away", away_metrics), ("home", home_metrics)):
                    if metrics:
                        metric_fields.update({f"{side}_{key}": value for key, value in metrics.items()})
                samples = [
                    away_xg or [(gf, ga, gf, ga) for gf, ga in away_history],
                    home_xg or [(gf, ga, gf, ga) for gf, ga in home_history],
                ]
                if all(samples):
                    reference = (league_xg if xg_league and min(league_xg[:2]) > 0
                                 else (average, average, average_away, average_home))
                    horizons = [nhl_inputs.scoring_rates(
                        samples[0][-window:] if window else samples[0],
                        samples[1][-window:] if window else samples[1], reference)
                        for window in (None, 10, 5)]
                    rates = [sum(weight * horizon[index] for weight, horizon in
                                 zip((.45, .35, .20), horizons)) for index in (0, 1)]
                else:
                    notes.append("TEAM_SCORING_HISTORY_UNAVAILABLE")
                    rates = list(baseline_rates)
                scoring_source = "45% season, 35% last 10, 20% last 5"
                if ready:
                    for index, (attack, defense) in enumerate(((away_metrics, home_metrics),
                                                               (home_metrics, away_metrics))):
                        league_gf = league_metrics.get("gf60")
                        if league_gf and attack.get("gf60") is not None:
                            attack_ratio = .5 * (attack["xgf60"] / league_metrics["xgf60"]
                                                   + attack["gf60"] / league_gf)
                            rates[index] += .45 * baseline_rates[index] * (
                                attack_ratio * defense["xga60"] / league_metrics["xgf60"] - 1)
                        pim = defense.get("pim60")
                        league_pim = league_metrics.get("pim60")
                        if (pim is not None and league_pim and league_pim > 0
                                and "pp_pct" in attack and "pk_pct" in defense
                                and "pp_pct" in league_metrics and "pk_pct" in league_metrics):
                            mismatch = attack["pp_pct"] - defense["pk_pct"]
                            league_mismatch = league_metrics["pp_pct"] - league_metrics["pk_pct"]
                            rates[index] += (mismatch - league_mismatch) * pim / league_pim
                        else:
                            notes.append(f"{('AWAY', 'HOME')[index]}_SPECIAL_TEAMS_DATA_UNAVAILABLE")
                injury_changes = [
                    live_fields.get(f"{side}_injury_attack_adjustment", 0.)
                    + live_fields.get(f"{opponent}_injury_defense_adjustment", 0.)
                    for side, opponent in (("away", "home"), ("home", "away"))]
                rates = [max(.2, rate + adjustment + injury) for rate, adjustment, injury
                         in zip(rates, b2b_changes, injury_changes)]
                no_goalie_model = distribution(*rates)
                adjustments = []
                for side in ("away", "home"):
                    status = goalie_fields.get(f"{side}_goalie_status")
                    selection = goalie_choices.get((game["id"], f"{side}Team"))
                    applied = goalie_adjustment(selection)
                    if not goalie_status(status):
                        notes.append(f"{side.upper()}_GOALIE_UNAVAILABLE")
                    else:
                        if (goalie_fields.get(f"{side}_goalie_save_pct") is None
                                and goalie_fields.get(f"{side}_goalie_last10_save_pct") is None):
                            notes.append(f"{side.upper()}_GOALIE_SV_UNAVAILABLE")
                        if goalie_fields.get(f"{side}_goalie_last10_gsax") is None:
                            notes.append(f"{side.upper()}_GOALIE_LAST10_GSAX_UNAVAILABLE")
                    metric_fields[f"{side}_goalie_adjustment"] = applied
                    adjustments.append(applied)
                metric_fields["fallback_notes"] = "; ".join(notes)
                away_rate = max(.2, rates[0] - adjustments[1])
                home_rate = max(.2, rates[1] - adjustments[0])
                metric_fields["goalie_total_adjustment"] = away_rate + home_rate - sum(rates)
                metric_fields["home_goalie_adjustment"] = rates[0] - away_rate
                metric_fields["away_goalie_adjustment"] = rates[1] - home_rate
                model = distribution(away_rate, home_rate)
                comparison = []
                for side in ("away", "home"):
                    rating = goalie_fields.get(f"{side}_goalie_gsax_per60_adjustment")
                    comparison.append(rating if rating is not None and math.isfinite(rating) else 0.)
                goalie_model = distribution(max(.2, rates[0] - comparison[1]),
                                             max(.2, rates[1] - comparison[0]))
            baseline = distribution(average_away, average_home)
            result = scores(game) if as_of is None else None
            actual = result[0] if result else None
            candidates = {(line, "hypothetical", "", "", "", "") for line in LINES}
            candidates.update(lines.get(str(game["id"]), ()))
            for line, market, price, quoted, quote_source, under_price in sorted(
                    candidates, key=lambda item: (item[0], item[1], item[3], str(item[2]), item[4], str(item[5]))):
                if quoted and parse_time(quoted) >= min(kickoff, as_of or kickoff):
                    continue
                rows.append({
                    "version": PRIMARY_VERSION if inputs is not None else VERSION,
                    "away_back_to_back": away_back_to_back, "home_back_to_back": home_back_to_back,
                    "scoring_source": scoring_source, **goalie_fields, **metric_fields, **rest_fields, **live_fields,
                    "game_id": game["id"], "date": day,
                    "start_et": kickoff.astimezone(EASTERN).isoformat(),
                    "ratings_through": ratings_through,
                    "forecast_at_utc": as_of.isoformat() if as_of else "",
                    "away": away_team["abbrev"], "home": home_team["abbrev"],
                    "away_bottom10_offense": None if bottom is None else away_team["id"] in bottom,
                    "home_bottom10_offense": None if bottom is None else home_team["id"] in bottom,
                    "away_reg_goals": away_rate, "home_reg_goals": home_rate,
                    "projected_total": sum(g * p for g, p in model.items()),
                    "baseline_total": sum(g * p for g, p in baseline.items()),
                    "v1_projected_total": sum(g * p for g, p in score_model.items()),
                    "v1_p_over": sum(p for g, p in score_model.items() if g > line),
                    "no_goalie_projected_total": sum(g * p for g, p in no_goalie_model.items()),
                    "no_goalie_p_over": sum(p for g, p in no_goalie_model.items() if g > line),
                    "shrunk_goalie_projected_total": sum(g * p for g, p in goalie_model.items()),
                    "shrunk_goalie_p_over": sum(p for g, p in goalie_model.items() if g > line),
                    "shrunk_goalie_p_under": sum(p for g, p in goalie_model.items() if g < line),
                    "line": line, "market": market, "over_american": price, "under_american": under_price,
                    "quoted_at_utc": quoted, "quote_source": quote_source,
                    "p_over": sum(p for g, p in model.items() if g > line),
                    "p_push": model.get(line, 0), "p_under": sum(p for g, p in model.items() if g < line),
                    "p_over_5_5": sum(p for g, p in model.items() if g > 5.5),
                    "p_over_6_5": sum(p for g, p in model.items() if g > 6.5),
                    "p_under_6_5": sum(p for g, p in model.items() if g < 6.5),
                    "baseline_p_over": sum(p for g, p in baseline.items() if g > line),
                    "baseline_p_under": sum(p for g, p in baseline.items() if g < line),
                    "baseline_p_push": baseline.get(line, 0),
                    "final_total": actual, "result": grade(actual, line),
                    "under_result": under_result(grade(actual, line)),
                })
    return rows


def grade(actual, line):
    if actual is None:
        return ""
    return "WIN" if actual > line else "PUSH" if actual == line else "LOSS"


def under_result(over_result):
    return {"WIN": "LOSS", "LOSS": "WIN"}.get(over_result, over_result)


def standard_main_line(row):
    return row["market"] in {"fanduel_main", "draftkings_main"} and 0 < float(row["line"]) <= 30


def implied_probability(price):
    if price in (None, ""):
        return None
    price = int(price)
    if abs(price) < 100:
        return None
    return abs(price) / (abs(price) + 100) if price < 0 else 100 / (100 + price)






def add_line_movement(rows, archive, historical_quotes=None):
    """Record historical pregame line movement without changing decisions."""
    main = [row for row in rows if standard_main_line(row)]
    ids = {(str(row["game_id"]), row["market"]) for row in main}
    history = defaultdict(list)

    def remember(row):
        key = (str(row["game_id"]), row["market"])
        if key not in ids or not row.get("quoted_at_utc"):
            return
        quoted = parse_time(row["quoted_at_utc"])
        observed = parse_time(row.get("forecast_at_utc") or row["quoted_at_utc"])
        if quoted > observed:
            return
        if row.get("start_et") and max(quoted, observed) >= parse_time(row["start_et"]):
            return
        history[key].append((quoted, observed, float(row["line"])))

    files = sorted(archive.glob("*.csv"))
    if historical_quotes is not None and historical_quotes.is_file():
        files.append(historical_quotes)
    for path in files:
        with path.open(newline="", encoding="utf-8") as stream:
            for row in csv.DictReader(stream):
                remember(row)
    for row in main:
        remember(row)
    for row in main:
        if not row.get("quoted_at_utc"):
            continue
        current = parse_time(row["quoted_at_utc"])
        kickoff = parse_time(row["start_et"])
        observed = parse_time(row.get("forecast_at_utc") or row["quoted_at_utc"])
        snapshots = sorted({(quoted, line) for quoted, seen, line in history[str(row["game_id"]), row["market"]]
                            if quoted <= current and seen <= observed and max(quoted, seen) < kickoff})
        peak = None
        blocked = False
        for _, line in snapshots:
            peak = line if peak is None else max(peak, line)
            blocked |= peak - line >= .5
        row["anti_steam_drop"] = blocked
        row["pregame_peak_total"] = peak
        row["main_total_drop"] = peak - float(row["line"]) if peak is not None else None
        row["line_history_status"] = "OBSERVED_HISTORY" if len(snapshots) > 1 else "FIRST_OBSERVATION"




def add_market_checks(row):
    implied = {side: implied_probability(row[f"{side}_american"]) for side in ("over", "under")}
    standard = standard_main_line(row)
    market_sum = sum(implied.values()) if None not in implied.values() else None
    for side in ("over", "under"):
        row[f"{side}_tier"] = "PASS" if standard else ""
        row[f"{side}_composite_score"] = None
        for field in ("market_win_probability", "three_way_win_probability", "model_gap_pp",
                      "baseline_gap_pp", "break_even"):
            row[f"{side}_{field}"] = None
        break_even = implied[side]
        if break_even is None:
            row[f"{side}_parlay_flag"] = "PRICE MISSING"
            continue
        probabilities = (row[f"p_{side}"], row["p_push"],
                         row[f"baseline_p_{side}"], row["baseline_p_push"])
        if (not all(math.isfinite(value) and 0 <= value <= 1 for value in probabilities)
                or row["p_push"] >= 1 or row["baseline_p_push"] >= 1):
            row[f"{side}_parlay_flag"] = "PROBABILITY UNAVAILABLE"
            continue
        # A push returns the stake. Compare payout to win probability among decisions.
        model = row[f"p_{side}"] / (1 - row["p_push"])
        baseline = row[f"baseline_p_{side}"] / (1 - row["baseline_p_push"])
        model_gap = 100 * (model - break_even)
        baseline_gap = 100 * (baseline - break_even)
        row[f"{side}_break_even"] = break_even
        row[f"{side}_baseline_gap_pp"] = baseline_gap
        if min(model_gap, baseline_gap) > 0:
            flag = "BOTH CLEAR"
        elif max(model_gap, baseline_gap) > 0:
            flag = "ONE CLEARS"
        else:
            flag = "NEITHER CLEARS"
        row[f"{side}_parlay_flag"] = flag
        if standard and market_sum:
            market_win = break_even / market_sum
            signals = (baseline, model, market_win)
            three_way = sum(signals) / len(signals)
            row[f"{side}_market_win_probability"] = market_win
            row[f"{side}_three_way_win_probability"] = three_way
            edge = three_way - break_even
            row[f"{side}_model_gap_pp"] = 100 * edge
            score = composite_score(row, side, three_way, break_even, market_sum)
            row[f"{side}_composite_score"] = score
            row[f"{side}_tier"] = score_tier(score)


def clamp_score(value):
    return max(0., min(100., value))


def composite_score(row, side, win_probability, implied, market_sum):
    """Uncalibrated, bounded component scores; projections remain unchanged."""
    direction = 1 if side == "over" else -1
    projection = clamp_score(50 + 25 * direction * (row["projected_total"] - float(row["line"])))
    probability = clamp_score(50 + 500 * (win_probability - .5))
    rates = [row.get(f"{team}_reg_goals") for team in ("away", "home")]
    two_way = (20 * clamp_score(200 * (min(rates) - 2.4)) / 100
               * clamp_score(2000 * (win_probability - .5)) / 100
               if all(isinstance(rate, (int, float)) and math.isfinite(rate) for rate in rates) else 0)
    goalie = 0.
    fatigue = 0.
    for team in ("away", "home"):
        status = goalie_status(row.get(f"{team}_goalie_status"))
        certainty = {"CONFIRMED": 1., "EXPECTED": .75, "PROJECTED": .5}.get(status, 0.)
        adjustment = row.get(f"{team}_goalie_adjustment")
        if isinstance(adjustment, (int, float)) and math.isfinite(adjustment):
            goalie -= 12.5 * adjustment * certainty
        if row.get(f"{team}_goalie_is_backup") in (True, "True"):
            goalie += 4 * certainty
        if row.get(f"{team}_back_to_back") in (True, "True"):
            fatigue -= 1 if team == "away" else 2.4
    matchup = clamp_score(50 + direction * (two_way + goalie + fatigue))
    price = clamp_score(100 - 200 * max(0, implied - .5) - 250 * max(0, market_sum - 1))
    return round(.35 * projection + .25 * probability + .25 * matchup + .15 * price, 1)


def score_tier(score):
    if score >= 75:
        return "TOP PRIORITY"
    if score >= 65:
        return "STRONG LEAN"
    if score >= 58:
        return "LEAN"
    return "PASS"


def market_board(rows, sides=("over", "under")):
    board = [{
        "side": side,
        "start_et": row["start_et"], "away": row["away"], "home": row["home"],
        "projected_total": row["projected_total"],
        "away_proj_goals": row.get("away_reg_goals"), "home_proj_goals": row.get("home_reg_goals"),
        "v1_projected_total": row["v1_projected_total"],
        "scoring_source": row["scoring_source"],
        "shrunk_goalie_projected_total": row["shrunk_goalie_projected_total"],
        "shrunk_goalie_probability": row[f"shrunk_goalie_p_{side}"],
        **{key: row.get(key) for key in ("away_back_to_back", "home_back_to_back",
           "away_b2b_games", "home_b2b_games", "away_b2b_gf_per_game", "home_b2b_gf_per_game",
           "away_b2b_ga_per_game", "home_b2b_ga_per_game", "away_b2b_adjustment",
           "home_b2b_adjustment", "away_b2b_fatigue", "home_b2b_fatigue",
           "away_goalie_is_backup", "home_goalie_is_backup")},
        "away_selected_goalie": row.get("away_selected_goalie"),
        "away_goalie_status": row.get("away_goalie_status"),
        "home_selected_goalie": row.get("home_selected_goalie"),
        "home_goalie_status": row.get("home_goalie_status"),
        "away_goalie_gsax_per60_adjustment": row.get("away_goalie_gsax_per60_adjustment"),
        "home_goalie_gsax_per60_adjustment": row.get("home_goalie_gsax_per60_adjustment"),
        **{key: row.get(key) for key in (
            "away_goalie_save_pct", "home_goalie_save_pct", "away_goalie_last10_gsax",
            "home_goalie_last10_gsax", "away_goalie_last10_games", "home_goalie_last10_games",
            "away_goalie_adjustment", "home_goalie_adjustment", "goalie_total_adjustment",
            "away_moneyline", "home_moneyline", "moneyline_quoted_at",
            "away_bottom10_offense", "home_bottom10_offense")},
        "line": row["line"], "market": row["market"],
        "american_odds": row[f"{side}_american"], "baseline_probability": row[f"baseline_p_{side}"],
        "matchup_probability": row[f"p_{side}"], "push_probability": row["p_push"],
        "market_win_probability": row.get(f"{side}_market_win_probability"),
        "three_way_win_probability": row.get(f"{side}_three_way_win_probability"),
        "composite_score": row.get(f"{side}_composite_score"),
        "tier": row[f"{side}_tier"],
        "reason": slate_reason(row, side),
        "anti_steam_drop": row.get("anti_steam_drop"),
        "pregame_peak_total": row.get("pregame_peak_total"),
        "main_total_drop": row.get("main_total_drop"),
        "line_history_status": row.get("line_history_status"),
        "metrics_status": row.get("metrics_status"),
        "fallback_notes": row.get("fallback_notes"),
        "break_even": row.get(f"{side}_break_even"), "model_gap_pp": row.get(f"{side}_model_gap_pp"),
        "baseline_gap_pp": row.get(f"{side}_baseline_gap_pp"),
        "parlay_flag": row[f"{side}_parlay_flag"], "quoted_at_utc": row["quoted_at_utc"],
        "quote_source": row["quote_source"], "final_total": row["final_total"],
        "result": row["result" if side == "over" else "under_result"],
    } for row in rows if standard_main_line(row) for side in sides]
    return sorted(board, key=lambda row: (-(row["composite_score"] if row["composite_score"] is not None else -1),
                                          -(row["three_way_win_probability"] or 0)))


def replay_main_lines(rows, archive, historical_quotes):
    """Join completed replay games to recorded pregame main totals."""
    replay = {(str(row["game_id"]), row["line"]): row for row in rows
              if row["market"] == "hypothetical" and row["line"] in STANDARD_MAIN_LINES and row["result"]}
    starts = {game_id: parse_time(row["start_et"]) for (game_id, _), row in replay.items()}
    quotes = {}
    files = sorted(archive.glob("*.csv"))
    if historical_quotes.is_file():
        files.append(historical_quotes)
    for path in files:
        with path.open(newline="", encoding="utf-8") as stream:
            for quote in csv.DictReader(stream):
                game_id = quote["game_id"]
                if game_id not in starts or quote["market"] not in {"fanduel_main", "draftkings_main"} or not quote.get("quoted_at_utc"):
                    continue
                quoted = parse_time(quote["quoted_at_utc"])
                if quoted >= starts[game_id]:
                    continue
                previous = quotes.get(game_id)
                priority = {"fanduel_main": 0, "draftkings_main": 1}
                if (previous is None or priority[quote["market"]] < priority[previous[1]["market"]]
                        or (quote["market"] == previous[1]["market"] and quoted > previous[0])):
                    quotes[game_id] = quoted, quote

    priced_rows = []
    for game_id, (_, quote) in quotes.items():
        forecast = replay.get((game_id, float(quote["line"])))
        if forecast is None or any(implied_probability(quote.get(f"{side}_american")) is None
                                   for side in ("over", "under")):
            continue
        priced = {**forecast, **{key: quote[key] for key in
                  ("market", "over_american", "under_american", "quoted_at_utc", "quote_source")}}
        priced_rows.append(priced)

    add_line_movement(priced_rows, archive, historical_quotes)
    for row in priced_rows:
        add_market_checks(row)
    eligible = [row for row in market_board(priced_rows) if row["tier"] in {"TOP PRIORITY", "STRONG LEAN"}]
    games = len(starts)
    stats = []
    for threshold in (PLAY_MIN_WIN, TOP_PLAY_MIN_WIN):
        results = [row["result"] for row in eligible if row["three_way_win_probability"] >= threshold]
        wins = results.count("WIN")
        decisions = wins + results.count("LOSS")
        stats.append({"minimum_three_way_win": threshold, "replay_games": games,
                      "priced_games": len(priced_rows), "missing_quotes": games - len(priced_rows),
                      "qualified_games": len(results), "wins": wins, "losses": results.count("LOSS"),
                      "pushes": results.count("PUSH"), "win_rate": wins / decisions if decisions else None})
    return priced_rows, stats


def summary(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["result"] and row["market"] == "hypothetical":
            groups[row["line"]].append(row)
    metrics = []
    for line, sample in sorted(groups.items()):
        count = len(sample)
        wins = sum(row["result"] == "WIN" for row in sample)
        pushes = sum(row["result"] == "PUSH" for row in sample)
        metrics.append({
            "line": line, "games": count, "wins": wins, "pushes": pushes,
            "losses": count - wins - pushes, "win_rate_all": wins / count,
            "mean_p_over": sum(row["p_over"] for row in sample) / count,
            "brier_model": sum((row["p_over"] - (row["result"] == "WIN")) ** 2 for row in sample) / count,
            "brier_baseline": sum((row["baseline_p_over"] - (row["result"] == "WIN")) ** 2 for row in sample) / count,
            "brier_shrunk_goalie": sum((row["shrunk_goalie_p_over"] - (row["result"] == "WIN")) ** 2
                                       for row in sample) / count,
            "mae_shrunk_goalie": sum(abs(row["shrunk_goalie_projected_total"] - row["final_total"])
                                    for row in sample) / count,
            "brier_no_goalie": sum((row["no_goalie_p_over"] - (row["result"] == "WIN")) ** 2
                                    for row in sample) / count,
            "mae_no_goalie": sum(abs(row["no_goalie_projected_total"] - row["final_total"])
                                 for row in sample) / count,
            "mae_model": sum(abs(row["projected_total"] - row["final_total"]) for row in sample) / count,
            "mae_baseline": sum(abs(row["baseline_total"] - row["final_total"]) for row in sample) / count,
        })
    return metrics


def price_check_summary(rows, grades):
    groups = defaultdict(list)
    seen = set()
    for row in [*rows, *grades]:
        if row.get("market") not in {"fanduel_main", "draftkings_main"}:
            continue
        for side, result_column in (("over", "result"), ("under", "under_result")):
            gap = row.get(f"{side}_model_gap_pp")
            result = row.get(result_column)
            quote = (str(row["game_id"]), float(row["line"]), row["quoted_at_utc"], side)
            if gap in (None, "") or not result or quote in seen:
                continue
            seen.add(quote)
            groups[side, "MODEL CLEARS" if float(gap) > 0 else "MODEL BELOW OR EQUAL"].append(result)
            if row.get(f"{side}_parlay_flag") == "BOTH CLEAR":
                groups[side, "BOTH CLEAR"].append(result)
    return [{"side": side, "check": check, "quotes": len(results),
             "wins": results.count("WIN"), "losses": results.count("LOSS"),
             "pushes": results.count("PUSH")}
            for (side, check), results in sorted(groups.items())]


def export(out, rows, grades=(), priced_replay=(), replay_stats=()):
    out.mkdir(parents=True, exist_ok=True)
    for filename in ("forecasts.csv", "backtest_summary.csv", "archived_grades.csv",
                     "main_line_board.csv", "over_board.csv", "under_board.csv", "price_checks.csv",
                     "three_way_replay.csv"):
        (out / filename).unlink(missing_ok=True)
    book = Workbook()
    book.remove(book.active)
    board_rows = [*rows, *priced_replay]
    for name, records in (("Forecasts", rows), ("Main line board", market_board(board_rows)),
                          ("Over board", market_board(board_rows, ("over",))),
                          ("Under board", market_board(board_rows, ("under",))),
                          ("Price checks", price_check_summary(rows, grades)),
                          ("Three way replay", replay_stats),
                          ("Backtest summary", summary(rows)), ("Archived grades", grades)):
        sheet = book.create_sheet(name)
        if not records:
            sheet.append(["No records"])
            continue
        columns = list(dict.fromkeys(key for record in records for key in record))
        labels = {"baseline_probability": "Simple baseline %", "matchup_probability": "Matchup model %",
                  "market_win_probability": "Market Win %", "three_way_win_probability": "3-Way Win %",
                  "tier": "Tier"}
        sheet.append([labels.get(column, column) for column in columns])
        sheet.freeze_panes = "A2"
        for row_number, record in enumerate(records, start=2):
            sheet.append([record.get(column) for column in columns])
            for column_number, column in enumerate(columns, start=1):
                value = record.get(column)
                if isinstance(value, str) and value.startswith("="):
                    sheet.cell(row_number, column_number).data_type = "s"
                elif isinstance(value, float) and column in {
                        "baseline_probability", "matchup_probability", "push_probability", "break_even",
                        "market_win_probability", "three_way_win_probability", "minimum_three_way_win",
                        "win_rate"}:
                    sheet.cell(row_number, column_number).number_format = "0.00%"
        sheet.auto_filter.ref = sheet.dimensions
        with (out / f"{name.lower().replace(' ', '_')}.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            writer.writerows(records)
    book.save(out / "NHL_Over_Audit.xlsx")


def grade_archive(path, games):
    by_id = {str(game["id"]): game for game in games}
    grades = []
    for frozen in sorted(path.glob("*.csv")):
        with frozen.open(newline="") as stream:
            for row in csv.DictReader(stream):
                game = by_id.get(row["game_id"])
                result = scores(game) if game else None
                if result:
                    grades.append({**row, "final_total": result[0],
                                   "result": grade(result[0], float(row["line"])),
                                   "under_result": under_result(grade(result[0], float(row["line"])))})
    return grades


def rank_slate(rows):
    """Rank main-line games by their higher composite side score."""
    def ranking_score(row):
        if standard_main_line(row):
            return max(row.get("over_composite_score") or 0, row.get("under_composite_score") or 0)
        return row["p_over"]

    ranks = defaultdict(int)
    for row in sorted(rows, key=lambda row: (-ranking_score(row), row["game_id"])):
        group = (row["date"], row["market"], None if standard_main_line(row) else row["line"])
        ranks[group] += 1
        row["rank"] = ranks[group]
        row["model_minus_line"] = row["projected_total"] - row["line"]
        best_side = ("over" if (row.get("over_composite_score") or 0)
                     >= (row.get("under_composite_score") or 0) else "under")
        row["tier"] = row.get(f"{best_side}_tier", "")


def daily_board(path, rows, today, as_of, archive, blocked_ids=()):
    """Keep today's locked snapshots and the next 72 hours of pregame games."""
    day = today.isoformat()
    end = as_of + timedelta(hours=72)
    state = path.with_name("board_state.json")
    previous = {}
    blocked_ids = {str(game_id) for game_id in blocked_ids}
    if state.exists():
        previous = {str(row["game_id"]): row for row in json.loads(state.read_text(encoding="utf-8"))
                    if str(row["game_id"]) not in blocked_ids
                    and parse_time(row["start_et"]).astimezone(EASTERN).date() >= today
                    and parse_time(row["start_et"]) <= end}
    else:
        # Upgrade an existing board even if the first refresh runs after puck drop.
        for snapshot in sorted(archive.glob(f"{day}-*.csv")):
            with snapshot.open(newline="", encoding="utf-8") as stream:
                for row in csv.DictReader(stream):
                    if (str(row["game_id"]) in blocked_ids or row["date"] != day
                            or row["version"] not in {"v2.4", PRIMARY_VERSION} or not standard_main_line(row)):
                        continue
                    if parse_time(row["forecast_at_utc"]) >= parse_time(row["start_et"]):
                        continue
                    for key in ("line", "projected_total", "p_over", "p_under", "baseline_p_over",
                                "baseline_p_under", "over_market_win_probability", "under_market_win_probability",
                                "over_three_way_win_probability", "under_three_way_win_probability",
                                "away_reg_goals", "home_reg_goals"):
                        row[key] = float(row[key]) if row.get(key) else None
                    previous[row["game_id"]] = row

    board = {key: row for key, row in previous.items()
             if as_of >= parse_time(row["start_et"])
             and parse_time(row["start_et"]).astimezone(EASTERN).date() == today}
    candidates = sorted(rows, key=lambda row: not standard_main_line(row))
    seen = set()
    for row in candidates:
        if str(row["game_id"]) in blocked_ids:
            continue
        kickoff = parse_time(row["start_et"])
        if (kickoff.astimezone(EASTERN).date() < today or kickoff > end or
                (not standard_main_line(row) and
                 not (row["market"] == "hypothetical" and float(row["line"]) == 5.5))):
            continue
        key = str(row["game_id"])
        if key in board or key in seen:
            continue
        seen.add(key)
        if as_of >= parse_time(row["start_et"]):
            if key in previous:
                board[key] = previous[key]
        else:
            board[key] = row

    # Retain the last known quote across a temporary pregame feed gap for later locking.
    previous.update({key: row for key, row in board.items()
                     if standard_main_line(row) or key not in previous or not standard_main_line(previous[key])})
    write_json(state, list(previous.values()))
    return sorted(board.values(), key=lambda row: (parse_time(row["start_et"]), int(row["game_id"])))


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    pending.replace(path)


def goalie_status(value):
    if value in {"NHL_CONFIRMED", "DFO_CONFIRMED", "CONFIRMED"}:
        return "CONFIRMED"
    if value == "EXPECTED":
        return "EXPECTED"
    if isinstance(value, str) and value.startswith("PROJECTED"):
        return "PROJECTED"
    return None






def slate_reason(game, side):
    rates = [game.get(f"{team}_reg_goals") for team in ("away", "home")]
    if not all(isinstance(rate, (int, float)) and math.isfinite(rate) for rate in rates):
        scoring = "Scoring estimates unavailable"
    elif min(rates) >= 2.9:
        scoring = "Both teams score well"
    elif max(rates) >= 2.9:
        scoring = "One team drives scoring"
    else:
        scoring = "Both teams score modestly"
    backups = [team for team in ("away", "home") if game.get(f"{team}_goalie_is_backup") in (True, "True")]
    statuses = [goalie_status(game.get(f"{team}_goalie_status")) for team in ("away", "home")]
    if backups:
        goalie = ("confirmed backup" if any(statuses[("away", "home").index(team)] == "CONFIRMED"
                                            for team in backups) else "unconfirmed backup")
    elif all(status == "CONFIRMED" for status in statuses):
        goalie = "goalies confirmed"
    elif any(status is None for status in statuses):
        goalie = "goalies unavailable"
    else:
        goalie = "goalies unconfirmed"
    fatigue = any(game.get(f"{team}_back_to_back") in (True, "True") for team in ("away", "home"))
    implied = {item: implied_probability(game.get(f"{item}_american")) for item in ("over", "under")}
    price = ("price unavailable" if None in implied.values() else
             "high book margin" if sum(implied.values()) > 1.06 else
             "steep price" if implied[side] > .56 else "lower price")
    return f"{scoring}; {goalie}; {'B2B fatigue; ' if fatigue else ''}{price}"


def daily_slate_records(rows, as_of):
    records = []
    for game in rows:
        for side in ("over", "under"):
            tier = (game.get(f"{side}_tier") or "PASS") if game["market"] != "hypothetical" else "PASS"
            price = game.get(f"{side}_american")
            priced = game["market"] != "hypothetical" and implied_probability(price) is not None
            records.append({
                "sport": "NHL", "game_id": game["game_id"], "start_et": game["start_et"],
                "matchup": f"{game['away']} @ {game['home']}", "market": side.title(),
                "main_line": game["line"] if game["market"] != "hypothetical" else None,
                "projection": game["projected_total"], "edge": game.get(f"{side}_model_gap_pp") if priced else None,
                "odds": int(price) if priced else None,
                "bookmaker": game["market"].removesuffix("_main") if priced else None,
                "baseline_win_pct": percent_value(game.get(f"baseline_p_{side}")),
                "matchup_win_pct": percent_value(game.get(f"p_{side}")),
                "matchup_over_5_5_pct": percent_value(game.get("p_over_5_5")),
                "matchup_over_6_5_pct": percent_value(game.get("p_over_6_5")),
                "matchup_under_6_5_pct": percent_value(game.get("p_under_6_5")),
                "market_win_pct": percent_value(game.get(f"{side}_market_win_probability")),
                "consensus_win_pct": percent_value(game.get(f"{side}_three_way_win_probability")),
                "away_goalie_status": goalie_status(game.get("away_goalie_status")),
                "home_goalie_status": goalie_status(game.get("home_goalie_status")),
                "decision": "PASS" if tier == "PASS" else "PLAY", "tier": tier,
                "composite_score": game.get(f"{side}_composite_score"),
                "reason": slate_reason(game, side),
                "updated_at": game.get("forecast_at_utc") or as_of.isoformat(),
            })
    return records


def percent_value(value):
    return round(value * 100, 6) if isinstance(value, (int, float)) and math.isfinite(value) else None






def historical_scorecard(paper_path, ledger_path):
    historical = {}
    for path, is_paper in ((paper_path, True), (ledger_path, False)):
        if not path.exists():
            continue
        with path.open(newline="", encoding="utf-8") as stream:
            for record in csv.DictReader(stream):
                if record.get("result") not in {"WIN", "LOSS", "PUSH"}:
                    continue
                matchup = f"{record['away']} @ {record['home']}" if is_paper else record["matchup"]
                key = (record["date"], matchup, record["side"].lower())
                stamp = parse_time(record["forecast_at_utc" if is_paper else "decision_at"])
                if key not in historical or stamp > historical[key][0]:
                    historical[key] = stamp, record
    scorecard = {"PLAY": [], "PASS": []}
    for _, record in historical.values():
        decision = "PASS" if record["tier"].startswith("PASS") else "PLAY"
        scorecard[decision].append(record["result"])
    return scorecard


def publish_daily_picks(path, rows, today, as_of, upcoming_count, archive=Path("archive"), blocked_ids=(),
                        *, slate_unavailable=False):
    if slate_unavailable and rows:
        raise ValueError("An unavailable slate cannot contain evaluated rows")
    evaluated = [] if slate_unavailable else daily_board(path, rows, today, as_of, archive, blocked_ids)
    records = daily_slate_records(evaluated, as_of)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path.with_name("daily_slate.json"), records)

    history_path = path.with_name("history_log.csv")
    columns = list(records[0]) if records else [
        "sport", "game_id", "start_et", "matchup", "market", "main_line", "projection", "edge", "odds", "bookmaker",
        "baseline_win_pct", "matchup_win_pct", "matchup_over_5_5_pct", "matchup_over_6_5_pct",
        "matchup_under_6_5_pct", "market_win_pct", "consensus_win_pct",
        "away_goalie_status", "home_goalie_status", "decision", "tier", "composite_score", "reason", "updated_at"]
    seen = set()
    if history_path.exists():
        with history_path.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            columns = reader.fieldnames or columns
            existing = list(reader)
            seen = {(row["game_id"], row["market"], row["updated_at"]) for row in existing}
        if "composite_score" not in columns:
            columns = [*columns, "composite_score"]
            pending = history_path.with_suffix(".tmp")
            with pending.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
                writer.writeheader()
                writer.writerows(existing)
            pending.replace(history_path)
    new = [record for record in records
           if (str(record["game_id"]), record["market"], record["updated_at"]) not in seen]
    if new or not history_path.exists():
        with history_path.open("a", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns, lineterminator="\n")
            if not seen and stream.tell() == 0:
                writer.writeheader()
            writer.writerows(new)

    scorecard = historical_scorecard(Path("tracking/paper_tracking.csv"), Path("data/nhl_settled_log.csv"))
    stamp = as_of.astimezone(EASTERN).strftime("%Y-%m-%d %I:%M %p %Z")
    page = [f"# NHL {PRIMARY_VERSION.upper()} picks — {today.isoformat()}", "",
            f"Last updated **{stamp}**", ""]
    if slate_unavailable:
        page.extend(["**Live slate unavailable: the NHL schedule could not be retrieved. No games were evaluated.**", ""])
    page.extend(["## PLAY vs. PASS Performance Scorecard", "",
            "Historical graded decisions; earlier model versions are included.", "",
            "| Decision | Wins | Losses | Pushes | Win rate |", "|---|---:|---:|---:|---:|"])
    for decision, results in scorecard.items():
        wins, losses = results.count("WIN"), results.count("LOSS")
        rate = f"{wins / (wins + losses):.1%}" if wins + losses else "—"
        page.append(f"| {decision} | {wins} | {losses} | {results.count('PUSH')} | {rate} |")

    header = ["|Time|Matchup|Proj A-H|Pick/Odds|Base%|Match%|Mkt%|Win%|Edge|Decision|Reason|",
              "|---|---|---|---|---:|---:|---:|---:|---:|---|---|"]

    def format_number(value, pattern):
        return format(value, pattern) if isinstance(value, (int, float)) and math.isfinite(value) else "—"

    def table(games, side):
        if not games:
            return [*header, "", "Live slate unavailable." if slate_unavailable else "No games."]
        lines = list(header)
        for game in games:
            start = parse_time(game["start_et"]).astimezone(EASTERN)
            label = start.strftime("%m/%d %H:%M")
            if as_of >= start:
                label += "*"
            price = game.get(f"{side}_american")
            price_text = f"{int(price):+d}" if implied_probability(price) is not None else "—"
            book = {"fanduel_main": "FD", "draftkings_main": "DK"}.get(game["market"], "")
            pick = f"{side[0].upper()}{float(game['line']):g}/{price_text}{book}"
            score = game.get(f"{side}_composite_score")
            tier = game.get(f"{side}_tier") or "PASS"
            decision = f"{tier} ({score:.1f})" if isinstance(score, (int, float)) else tier
            projection = (f"{format_number(game.get('away_reg_goals'), '.2f')}–"
                          f"{format_number(game.get('home_reg_goals'), '.2f')} "
                          f"({format_number(game.get('projected_total'), '.2f')})")
            cells = [label, f"{game['away']}@{game['home']}", projection, pick,
                     format_number(game.get(f"baseline_p_{side}"), ".0%"),
                     format_number(game.get(f"p_{side}"), ".0%"),
                     format_number(game.get(f"{side}_market_win_probability"), ".0%"),
                     format_number(game.get(f"{side}_three_way_win_probability"), ".0%"),
                     format_number(game.get(f"{side}_model_gap_pp"), "+.1f"),
                     decision,
                     slate_reason(game, side).replace("|", "&#124;").replace("\n", " ")]
            lines.append("|" + "|".join(cells) + "|")
        return lines

    today_games = [game for game in evaluated if parse_time(game["start_et"]).astimezone(EASTERN).date() == today]
    future = [game for game in evaluated if parse_time(game["start_et"]).astimezone(EASTERN).date() > today]
    for side in ("over", "under"):
        page.extend(["", f"## Today's {side.title()} Totals", "", *table(today_games, side)])
    page.extend(["", "Times ET; * indicates a locked pregame snapshot. Proj A-H shows regulation goals "
                 "and expected total (including overtime). Mkt% is the no-vig market probability. "
                 "Edge is in percentage points."])
    page.extend(["", "## Upcoming NHL Slate (Next 72 Hours)"])
    for side in ("over", "under"):
        page.extend(["", f"### {side.title()} Totals", "", *table(future, side)])

    picks = []
    for game in evaluated:
        if as_of >= parse_time(game["start_et"]):
            continue
        for side in ("over", "under"):
            tier = game.get(f"{side}_tier")
            if (tier not in {"TOP PRIORITY", "STRONG LEAN"} or not standard_main_line(game)
                    or implied_probability(game.get(f"{side}_american")) is None):
                continue
            picks.append({"sport": "NHL", "matchup": f"{game['away']} @ {game['home']}",
                          "start_time_et": game["start_et"], "side": f"{side.title()} {game['line']:g}",
                          "odds": int(game[f"{side}_american"]),
                          "fanduel_odds": int(game[f"{side}_american"]) if game["market"] == "fanduel_main" else None,
                          "bookmaker": game["market"].removesuffix("_main"),
                          "three_way_win_pct": round(100 * game[f"{side}_three_way_win_probability"], 6),
                          "composite_score": game.get(f"{side}_composite_score"),
                          "decision": tier})
    picks.sort(key=lambda pick: (-(pick["composite_score"] if pick["composite_score"] is not None else -1),
                                 -pick["three_way_win_pct"]))
    write_json(path.with_name("latest_picks.json"), picks)
    legs = {}
    for pick in picks:
        if parse_time(pick["start_time_et"]).astimezone(EASTERN).date() == today:
            legs.setdefault(pick["matchup"], pick)
        if len(legs) == 3:
            break
    page.extend(["", "## Suggested Daily Parlay", ""])
    if slate_unavailable:
        page.append("Unavailable — the live slate could not be retrieved.")
    elif len(legs) < 2:
        page.append("No parlay today — fewer than 2 qualifying plays.")
    else:
        for pick in legs.values():
            page.append(f"- **{pick['matchup']} {pick['side']} ({pick['odds']:+d})** · {pick['decision']}")
    temporary = path.with_suffix(".tmp")
    temporary.write_text("\n".join(page) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["backtest", "daily"])
    parser.add_argument("--scoring", choices=["v1", "v2"], default="v2")
    parser.add_argument("--historical-goalies", action="store_true",
                        help="Replay actual NHL boxscore starters using only earlier goalie statistics")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--out", type=Path, default=Path("reports"))
    parser.add_argument("--archive", type=Path, default=Path("archive"))
    parser.add_argument("--historical-quotes", type=Path, default=Path("inputs/fanduel_lines.csv"),
                        help="Existing timestamped FanDuel totals used in backtest reports")
    parser.add_argument("--paper-log", type=Path, default=Path("tracking/paper_tracking.csv"))
    parser.add_argument("--results-readme", type=Path, default=Path("results/README.md"))
    args = parser.parse_args()
    as_of = datetime.now(timezone.utc)
    today = as_of.astimezone(EASTERN).date()
    end = args.end or (today + timedelta(days=3) if args.mode == "daily" else today - timedelta(days=1))
    start = args.start or (today if args.mode == "daily" else date(2025, 10, 7))
    if start > end or (args.mode == "backtest" and end >= today):
        parser.error("Backtest requires a completed date range")
    if args.mode == "daily" and not today <= start <= end <= today + timedelta(days=7):
        parser.error("Daily forecast dates must fall within the next seven days")
    if args.historical_goalies and (args.mode != "backtest" or args.scoring != "v2"):
        parser.error("--historical-goalies requires a V2 backtest")
    history_start = start - timedelta(days=HISTORY_DAYS)
    if args.mode == "daily":
        archives = sorted(args.archive.glob("*.csv"))
        if archives:
            history_start = min(history_start, date.fromisoformat(archives[0].name[:10]))
    games = get_schedule(history_start, end)
    quotes = {}
    inputs = None
    if args.scoring == "v2":
        seasons = sorted({g["id"] // 1_000_000 for g in games})
        game_ids = {g["id"] for g in games}
        try:
            team_stats, five_on_five = nhl_inputs.load_team_data(game_ids)
        except (OSError, ValueError) as error:
            print(f"Secondary MoneyPuck team metrics unavailable; using score baseline: {error}")
            team_stats, five_on_five = {}, {}
        cutoffs = [start + timedelta(days=offset - 2) for offset in range((end - start).days + 1)]
        powerplays = nhl_inputs.load_powerplays(game_ids, cutoffs)
        underlying_stats = nhl_inputs.underlying_games(games, five_on_five)
        goalie_choices = {}
        if args.historical_goalies:
            slate = [g for g in games if start.isoformat() <= g["date"] <= end.isoformat()
                     and scores(g) is not None]
            audit_seasons = sorted({g["id"] // 1_000_000 for g in slate})
            with ThreadPoolExecutor(max_workers=4) as pool:
                goalie_games = {key: value for part in pool.map(nhl_inputs.load_goalie_games, audit_seasons)
                                for key, value in part.items()}
            goalie_choices = nhl_automation.replay_goalies(games, slate, goalie_games)
            print(f"Historical starters: {len(goalie_choices)}/{2 * len(slate)} sides identified.")
        inputs = team_stats, {}, goalie_choices, underlying_stats, powerplays

    if args.mode == "daily":
        events = nhl_automation.fan_duel_payload()
        if inputs and seasons:
            try:
                _, goalie_frame = nhl_automation.summary_frames(seasons[-1])
            except (OSError, ValueError) as error:
                print(f"MoneyPuck season summaries unavailable: {error}")
                import pandas as pd
                goalie_frame = pd.DataFrame(columns=["team", "playerId", "name", "xGoals", "goals", "icetime", "games_played"])
            snapshot_at = datetime.now(timezone.utc)
            slate = [g for g in games if start.isoformat() <= g["date"] <= end.isoformat()
                     and g.get("gameScheduleState") not in {"PPD", "CNCL"}
                     and g["gameState"] in {"FUT", "PRE"}
                     and snapshot_at < parse_time(g["startTimeUTC"]) <= snapshot_at + timedelta(hours=72)]
            try:
                goalie_games = nhl_inputs.load_goalie_games(seasons[-1])
            except (OSError, ValueError, KeyError) as error:
                print(f"Recent MoneyPuck goalie games unavailable: {error}")
                goalie_games = {}
            rosters = nhl_automation.live_rosters(slate)
            contexts = nhl_automation.live_game_context(slate, rosters)
            profiles = nhl_automation.live_goalie_profiles(seasons[-1], today.isoformat(), goalie_games)
            goalie_choices = nhl_automation.daily_goalies(
                goalie_frame, games, slate, today.isoformat(), goalie_games, contexts=contexts, profiles=profiles,
                morning=nhl_automation.morning_skate_starters(slate), rosters=rosters)
            live_fields = {}
            for game in slate:
                fields = contexts[game["id"]][1]
                live_fields[game["id"]] = fields
            inputs = team_stats, {}, goalie_choices, underlying_stats, powerplays, live_fields
        as_of = datetime.now(timezone.utc)
        quotes = nhl_automation.match_quotes(events, games, as_of)
        moneylines = nhl_automation.match_moneylines(events, games, as_of)
        print(f"Matched {len(quotes)} valid pregame FanDuel/DraftKings quotes.")
    rows = forecast(games, start, end, quotes, as_of if args.mode == "daily" else None, inputs)
    if args.mode == "daily":
        for row in rows:
            moneyline = moneylines.get(str(row["game_id"]))
            if moneyline:
                row.update(away_moneyline=moneyline["away_moneyline"], home_moneyline=moneyline["home_moneyline"],
                           moneyline_quoted_at=moneyline["quoted_at"])
            if row["market"] in {"fanduel_main", "draftkings_main"}:
                notes = []
                if moneyline is None:
                    notes.append("MONEYLINE_UNAVAILABLE")
                row["fallback_notes"] = "; ".join(filter(None, (row.get("fallback_notes"), *notes)))
    if args.mode == "backtest":
        rows = [row for row in rows if row["result"]]
        if not rows:
            raise ValueError("No eligible completed games in backtest")
    add_line_movement(rows, args.archive, args.historical_quotes)
    for row in rows:
        if row["market"] != "hypothetical":
            add_market_checks(row)
    if args.mode == "daily":
        rank_slate(rows)
    if args.mode == "backtest":
        priced_replay, replay_stats = replay_main_lines(rows, args.archive, args.historical_quotes)
        print(f"Three-way replay coverage: {replay_stats[0]['priced_games']}/{replay_stats[0]['replay_games']} games.")
        export(args.out, rows, priced_replay=priced_replay, replay_stats=replay_stats)
    else:
        export(args.out, rows, grade_archive(args.archive, games))
    if args.mode == "daily":
        finals = {str(g["id"]): result[0] for g in games if (result := scores(g)) is not None}
        count = nhl_automation.update_paper(args.paper_log, rows, finals)
        print(f"Paper tracking: {count} recorded sides.")
        if args.scoring == "v2" and start <= today <= end:
            published_at = datetime.now(timezone.utc)
            upcoming = sum(g["date"] == today.isoformat() and g["gameState"] in {"FUT", "PRE"}
                           and parse_time(g["startTimeUTC"]) > published_at for g in games)
            blocked = {game["id"] for game in games if game.get("gameScheduleState") in {"PPD", "CNCL"}}
            publish_daily_picks(args.results_readme, rows, today, published_at, upcoming, args.archive, blocked)
    print(f"{args.mode}: {len(rows)} game/line records")


if __name__ == "__main__":
    main()
