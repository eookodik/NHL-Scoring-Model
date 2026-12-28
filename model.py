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
PRIMARY_VERSION = "v2.5"
USE_GOALIES_IN_PRIMARY = False
HISTORY_DAYS = 400
WINDOW = 35
PRIOR_GAMES = 12
LINES = (4.5, 5, 5.5, 6, 6.5, 7, 7.5)
STANDARD_MAIN_LINES = (5.5, 6.0, 6.5)
ANTI_STEAM_PASS = "PASS — Anti-Steam Drop"
NON_TARGET_PASS = "PASS — NON_TARGET_TOTAL"
PLAY_MIN_WIN = 0.54
OVER_55_MIN_WIN = 0.53
TOP_PLAY_MIN_WIN = 0.555
OVER_65_MIN_WIN = 0.54
OVER_65_MAX_PRICE = -145
OVER_65_TEAM_GOALS = 3.0
OVER_65_COMBINED_GOALS = 6.55
OVER_55_FLOOR = 2.65
OVER_65_FLOOR = 2.95
TEAM_FLOOR_PASS = "PASS — BLOCKED_ONE_SIDED_TOTAL"
FAVORITE_TRAP_PASS = "PASS — BLOCKED_HEAVY_FAV_TRAP"
TRAP_MONEYLINE = -190
TRAP_UNDERDOG_GOALS = 2.05
TRAP_TOTAL_GOALS = 6.05
REASON_TAGS = {
    TEAM_FLOOR_PASS: "[BLOCKED: One-Sided Total <2.65]",
    FAVORITE_TRAP_PASS: "[BLOCKED: Heavy Favorite -190 Trap]",
}
TRAP_DATA_PASS = "PASS — Favorite Trap Data Unavailable"
GOALIE_PASS = "PASS — Strong Confirmed Goalies"
EASTERN = ZoneInfo("America/New_York")
B2B_PRIOR_GAMES = 12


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
                    if game["gameType"] == 2 and game["gameScheduleState"] == "OK":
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
    def poisson(rate):
        probabilities = [math.exp(-rate)]
        for goals in range(1, 31):
            probabilities.append(probabilities[-1] * rate / goals)
        return probabilities

    totals = defaultdict(float)
    for away, p_away in enumerate(poisson(away_rate)):
        for home, p_home in enumerate(poisson(home_rate)):
            # A tie after regulation adds exactly one goal for full-game settlement.
            totals[away + home + (away == home)] += p_away * p_home
    mass = sum(totals.values())
    return {goals: probability / mass for goals, probability in totals.items()}


def scheduled_team_ids(games, season, completed_only=False):
    return {game[side]["id"] for game in games
            if game["id"] // 1_000_000 == season
            and game.get("gameScheduleState", "OK") == "OK"
            and game["gameState"] in ({"FINAL", "OFF"} if completed_only else
                                      {"FUT", "PRE", "LIVE", "CRIT", "FINAL", "OFF"})
            for side in ("awayTeam", "homeTeam")}


def b2b_split(history):
    if not history:
        return None, None
    return tuple(sum(game[index] for game in history) / len(history) for index in (0, 1))


def b2b_adjustments(away_b2b, home_b2b, away_split, home_split,
                    away_all, home_all, away_backup, home_backup):
    """Blend split deviations toward zero, then apply fatigue to the tired team's attack."""
    adjustments = [0., 0.]
    fatigue = [0., 0.]
    for index, (active, split, overall, opponent_backup) in enumerate((
            (away_b2b, away_split, away_all, home_backup),
            (home_b2b, home_split, home_all, away_backup))):
        if not active:
            continue
        gf, ga = b2b_split(split)
        overall_gf, overall_ga = b2b_split(overall)
        if gf is not None and overall_gf is not None:
            weight = len(split) / (len(split) + B2B_PRIOR_GAMES)
            adjustments[index] += .5 * weight * (gf - overall_gf)
            adjustments[1 - index] += .5 * weight * (ga - overall_ga)
        fatigue[index] = (-.40 if index == 0 else -.25)
        fatigue[index] += .05 * (gf is not None and gf >= 3.10)
        fatigue[index] += .05 * bool(opponent_backup)
        adjustments[index] += fatigue[index]
    return adjustments, fatigue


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


def confirmed_goalie_adjustment(selection):
    if not selection or selection[3] not in {"NHL_CONFIRMED", "DFO_CONFIRMED", "EXPECTED"}:
        return 0.
    sv = selection[5] if len(selection) > 5 else None
    gsax = selection[6] if len(selection) > 6 else None
    seconds = selection[7] if len(selection) > 7 else 0
    appearances = selection[8] if len(selection) > 8 else 0
    sv_adjustment = .25 * 30 * (sv - .900) if sv is not None and math.isfinite(sv) and 0 <= sv <= 1 else 0.
    gsax_adjustment = nhl_automation.adjusted_goalie_rate(gsax, seconds, appearances) if gsax is not None else None
    return max(-.20, min(.20, sv_adjustment + (gsax_adjustment or 0.)))


def goalie_total_adjustment(fields, top_shot):
    """Return (away_delta, home_delta, superseded sides) from confirmed starters' recent form."""
    def profile(side):
        if fields.get(f"{side}_goalie_status") not in {"NHL_CONFIRMED", "DFO_CONFIRMED"}:
            return None
        sv = fields.get(f"{side}_goalie_last10_save_pct", fields.get(f"{side}_goalie_save_pct"))
        gsax60 = fields.get(f"{side}_goalie_last10_gsax60")
        rank = fields.get(f"{side}_goalie_gsax_rank")
        sv = sv if isinstance(sv, (int, float)) and math.isfinite(sv) else None
        gsax60 = gsax60 if isinstance(gsax60, (int, float)) and math.isfinite(gsax60) else None
        elite = (isinstance(rank, (int, float)) and math.isfinite(rank) and 1 <= rank <= 10) + (sv is not None and .920 <= sv <= 1)
        weak = (sv is not None and 0 <= sv <= .895) + (gsax60 is not None and gsax60 < 0)
        return elite, weak, bool(fields.get(f"{side}_goalie_is_backup"))

    away, home = profile("away"), profile("home")
    if away is not None and home is not None and away[0] and home[0]:
        penalty = -(.35 + .125 * (away[0] + home[0] - 2))
        return penalty / 2, penalty / 2, ("away", "home")
    deltas = {"away": 0., "home": 0.}
    superseded = []
    for other, goalie in (("home", away), ("away", home)):
        # The weak goalie's opponent is the offense facing him.
        if goalie is not None and (goalie[1] or goalie[2]) and top_shot.get(other):
            deltas[other] = min(.50, .30 + .20 * max(0, goalie[1] - 1))
            superseded.append(other)
    return deltas["away"], deltas["home"], tuple(superseded)


def forecast(games, start, end, lines, as_of=None, inputs=None):
    by_day = defaultdict(list)
    for game in games:
        by_day[game["date"]].append(game)

    history = defaultdict(lambda: deque(maxlen=WINDOW))
    season_history = defaultdict(list)
    b2b_history = defaultdict(list)
    league = deque()
    team_xg = defaultdict(list)
    xg_league = deque()
    team_stats, daily_rates, goalie_choices, underlying_stats, special_teams = (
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
            if {"AWAY", "HOME"} <= team_pair.keys():
                away_goals = game["awayTeam"]["score"]
                home_goals = game["homeTeam"]["score"]
                away_stats = (*team_pair["AWAY"], away_goals, home_goals)
                home_stats = (*team_pair["HOME"], home_goals, away_goals)
                team_xg[season, game["awayTeam"]["id"]].append(away_stats)
                team_xg[season, game["homeTeam"]["id"]].append(home_stats)
                xg_league.append((ratings_through, away_stats, home_stats, away, home))
        while xg_league and xg_league[0][0] < history_from:
            xg_league.popleft()
        while league and league[0][0] < history_from:
            league.popleft()
        if not start <= game_date <= end or len(league) < 100:
            continue
        average_away = sum(away for _, away, _ in league) / len(league)
        average_home = sum(home for _, _, home in league) / len(league)
        average = (average_away + average_home) / 2
        previous_date = (game_date - timedelta(days=1)).isoformat()
        if len(xg_league) >= nhl_inputs.MIN_LEAGUE_GAMES:
            n = len(xg_league)
            league_xg = (
                nhl_inputs.blended_rates([a for _, a, _, _, _ in xg_league])[0],
                nhl_inputs.blended_rates([h for _, _, h, _, _ in xg_league])[0],
                sum(a for _, _, _, a, _ in xg_league) / n,
                sum(h for _, _, _, _, h in xg_league) / n,
            )
        team_metrics = {key: nhl_inputs.weighted_metrics(values, special_teams.get(
                            (key[0], ratings_through), {}).get(key[1]))
                        for key, values in metric_history.items()
                        if len(values) >= nhl_inputs.MIN_TEAM_GAMES}
        metric_leagues = {}
        for season in {key[0] for key in team_metrics}:
            sample = [metrics for (year, _), metrics in team_metrics.items() if year == season and metrics]
            count = sum(len(values) for (year, _), values in metric_history.items() if year == season)
            if sample and count >= 2 * nhl_inputs.MIN_LEAGUE_GAMES:
                means = {key: sum(m[key] for m in sample) / len(sample) for key in sample[0]}
                if min(means["xgf60"], means["hdcf60"], means["pp_pct"]) > 0:
                    metric_leagues[season] = means
        for game in slate:
            kickoff = parse_time(game["startTimeUTC"])
            if as_of is not None and (kickoff <= as_of or game["gameState"] not in {"FUT", "PRE"}):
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
            b2b_changes, fatigue = b2b_adjustments(
                away_back_to_back, home_back_to_back, *split_lists,
                season_history[season, away_team["id"]], season_history[season, home_team["id"]],
                goalie_fields.get("away_goalie_is_backup", False), goalie_fields.get("home_goalie_is_backup", False))
            if inputs is None:
                b2b_changes, fatigue = [0., 0.], [0., 0.]
            rest_fields.update(away_b2b_adjustment=b2b_changes[0], home_b2b_adjustment=b2b_changes[1],
                               away_b2b_fatigue=fatigue[0], home_b2b_fatigue=fatigue[1])
            recent_ok = (xg_league and date.fromisoformat(xg_league[-1][0])
                         >= game_date - timedelta(days=14))
            if (len(xg_league) >= nhl_inputs.MIN_LEAGUE_GAMES and recent_ok
                    and min(len(away_xg), len(home_xg)) >= nhl_inputs.MIN_TEAM_GAMES):
                adjustments = []
                season_inputs = []
                for side, team, history_xg in (("away", away_team, away_xg), ("home", home_team, home_xg)):
                    current = daily_rates.get(nhl_automation.team_code(team["abbrev"]))
                    season_inputs.append([current] if current else history_xg)
                    selection = goalie_choices.get((game["id"], f"{side}Team"))
                    if selection:
                        player, name, rating, status = selection[:4]
                        goalie_fields.update({
                            f"{side}_selected_goalie": name,
                            f"{side}_goalie_player_id": player,
                            f"{side}_goalie_status": status,
                            f"{side}_goalie_gsax_per60_adjustment": rating,
                        })
                    else:
                        rating = None
                    adjustments.append(rating or 0.)
                rest = {"away_back_to_back": away_back_to_back, "home_back_to_back": home_back_to_back}
                away_rate, home_rate = nhl_inputs.scoring_rates(*season_inputs, league_xg, **rest)
                goalie_rates = nhl_inputs.scoring_rates(*season_inputs, league_xg, *adjustments, **rest)
                no_goalie_model = distribution(away_rate, home_rate)
                goalie_model = distribution(*goalie_rates) if any(adjustments) else no_goalie_model
                model = goalie_model if USE_GOALIES_IN_PRIMARY else no_goalie_model
                if USE_GOALIES_IN_PRIMARY:
                    away_rate, home_rate = goalie_rates
                scoring_source = "MoneyPuck team xG and NHL goals (70/30)"
            elif inputs is not None:
                away_rate += nhl_inputs.BACK_TO_BACK_GOALS * home_back_to_back
                home_rate += nhl_inputs.BACK_TO_BACK_GOALS * away_back_to_back
                model = no_goalie_model = goalie_model = distribution(away_rate, home_rate)
            if inputs is not None:
                away_metrics = team_metrics.get((season, away_team["id"]))
                home_metrics = team_metrics.get((season, home_team["id"]))
                league_metrics = metric_leagues.get(season)
                ready = away_metrics is not None and home_metrics is not None and league_metrics is not None
                metric_fields["metrics_status"] = "READY" if ready else "INSUFFICIENT_PRIOR_METRICS"
                notes = []
                for side, team in (("away", away_team), ("home", home_team)):
                    if len(metric_history[season, team["id"]]) < nhl_inputs.MIN_TEAM_GAMES:
                        notes.append(f"{side.upper()}_5V5_HISTORY_UNAVAILABLE")
                    if team["id"] not in special_teams.get((season, ratings_through), {}):
                        notes.append(f"{side.upper()}_PP_PK_UNAVAILABLE")
                if league_metrics is None:
                    notes.append("LEAGUE_METRICS_UNAVAILABLE")
                for side, metrics in (("away", away_metrics), ("home", home_metrics)):
                    if metrics:
                        metric_fields.update({f"{side}_{key}": value for key, value in metrics.items()})
                if ready:
                    rates, components = nhl_inputs.metric_scoring_rates(
                        baseline_rates, away_metrics, home_metrics, league_metrics, (average_away, average_home))
                    metric_fields.update(components)
                    scoring_source = "V2.5: baseline 50%, recency 5v5 xGF/60 30%, HDCF/60 10%, PP/PK 10%"
                else:
                    rates = list(baseline_rates)
                    scoring_source = "V2.5 score baseline fallback: insufficient prior metrics"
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
                    applied = confirmed_goalie_adjustment(selection)
                    if status not in {"NHL_CONFIRMED", "DFO_CONFIRMED", "EXPECTED"}:
                        notes.append(f"{side.upper()}_GOALIE_PROJECTED_OR_UNAVAILABLE")
                    else:
                        if goalie_fields.get(f"{side}_goalie_save_pct") is None:
                            notes.append(f"{side.upper()}_GOALIE_SV_UNAVAILABLE")
                        if goalie_fields.get(f"{side}_goalie_last10_gsax") is None:
                            notes.append(f"{side.upper()}_GOALIE_LAST10_GSAX_UNAVAILABLE")
                    metric_fields[f"{side}_confirmed_goalie_adjustment"] = applied
                    adjustments.append(applied)
                metric_fields["fallback_notes"] = "; ".join(notes)
                top_shot = {side: live_fields.get(f"{side}_top12_shot_offense", False)
                            for side in ("away", "home")}
                away_delta, home_delta, superseded = goalie_total_adjustment(goalie_fields, top_shot)
                away_rate = max(.2, rates[0] + away_delta if "away" in superseded else rates[0] - adjustments[1])
                home_rate = max(.2, rates[1] + home_delta if "home" in superseded else rates[1] - adjustments[0])
                metric_fields["goalie_total_adjustment"] = away_rate + home_rate - sum(rates)
                metric_fields["home_confirmed_goalie_adjustment"] = rates[0] - away_rate
                metric_fields["away_confirmed_goalie_adjustment"] = rates[1] - home_rate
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
    return row["market"] == "fanduel_main" and float(row["line"]) in STANDARD_MAIN_LINES


def implied_probability(price):
    if price in (None, ""):
        return None
    price = int(price)
    if abs(price) < 100:
        return None
    return abs(price) / (abs(price) + 100) if price < 0 else 100 / (100 + price)


def below_floor(value, floor):
    rounded = f"{value:.2f}"
    return rounded if float(rounded) < floor else str(value)


def win_tier(signals, probability, minimum=PLAY_MIN_WIN):
    if (not all(math.isfinite(value) for value in (*signals, probability))
            or min(signals) <= 0.50 or probability < minimum):
        return "PASS"
    return "TOP PLAY" if probability >= TOP_PLAY_MIN_WIN else "PLAY"


def add_line_movement(rows, archive, historical_quotes=None):
    """Keep Over vetoes sticky after any observed half-goal pregame drop."""
    main = [row for row in rows if row["market"] == "fanduel_main"]
    ids = {str(row["game_id"]) for row in main}
    history = defaultdict(list)

    def remember(row):
        if (str(row["game_id"]) not in ids or row["market"] != "fanduel_main"
                or not row.get("quoted_at_utc")):
            return
        quoted = parse_time(row["quoted_at_utc"])
        observed = parse_time(row.get("forecast_at_utc") or row["quoted_at_utc"])
        if quoted > observed:
            return
        if row.get("start_et") and max(quoted, observed) >= parse_time(row["start_et"]):
            return
        history[str(row["game_id"])].append((quoted, observed, float(row["line"])))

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
        snapshots = sorted({(quoted, line) for quoted, seen, line in history[str(row["game_id"])]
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


def over_65_shootout(row):
    """Return True only for a two-sided Over 6.5 shootout priced at -145 or better."""
    price = row.get("over_american")
    probability = row.get("over_three_way_win_probability")
    signals = (row.get("baseline_p_over"), row.get("p_over"), row.get("over_market_win_probability"))
    if (implied_probability(price) is None or int(price) < OVER_65_MAX_PRICE or probability is None
            or None in signals or not all(math.isfinite(v) for v in (*signals, probability))
            or min(signals) <= .50 or probability < OVER_65_MIN_WIN):
        return False
    away, home = row.get("away_reg_goals"), row.get("home_reg_goals")
    if away is None or home is None or not (math.isfinite(away) and math.isfinite(home)):
        return False
    if min(away, home) < OVER_65_FLOOR:
        return False
    if away >= OVER_65_TEAM_GOALS and home >= OVER_65_TEAM_GOALS:
        return True
    return away + home >= OVER_65_COMBINED_GOALS


def add_market_checks(row):
    implied = {side: implied_probability(row[f"{side}_american"]) for side in ("over", "under")}
    standard = standard_main_line(row)
    market_sum = sum(implied.values()) if None not in implied.values() else None
    for side in ("over", "under"):
        row[f"{side}_tier"] = "PASS" if standard else ""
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
        row[f"{side}_model_gap_pp"] = model_gap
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
            row[f"{side}_tier"] = win_tier(signals, three_way, OVER_55_MIN_WIN)
    if row.get("anti_steam_drop") is True:
        row["over_tier"] = ANTI_STEAM_PASS
        row["over_parlay_flag"] = "ANTI-STEAM DROP"
    if standard:
        for side in ("over", "under"):
            if side != "over" or float(row["line"]) != 5.5:
                row[f"{side}_tier"] = NON_TARGET_PASS
        if float(row["line"]) == 6.5 and over_65_shootout(row):
            row["over_tier"] = "PLAY"
        line = float(row["line"])
        if line == 5.5 and row["over_tier"] != ANTI_STEAM_PASS:
            goals = (row.get("away_reg_goals"), row.get("home_reg_goals"))
            valid = all(isinstance(value, (int, float)) and math.isfinite(value) for value in goals)
            priced = all(implied_probability(row.get(f"{side}_moneyline")) is not None
                         for side in ("away", "home"))
            total = row.get("projected_total")
            valid_total = isinstance(total, (int, float)) and math.isfinite(total)
            favorite_trap = next(((favorite, opponent)
                                  for favorite, opponent in (("away", "home"), ("home", "away"))
                                  if implied_probability(row.get(f"{favorite}_moneyline")) is not None
                                  and int(row[f"{favorite}_moneyline"]) <= TRAP_MONEYLINE), None)
            if (valid and favorite_trap and
                    (row[f"{favorite_trap[1]}_reg_goals"] < TRAP_UNDERDOG_GOALS
                     or not valid_total or total < TRAP_TOTAL_GOALS)):
                row["over_tier"] = FAVORITE_TRAP_PASS
            elif not valid or (favorite_trap is None and min(goals) < OVER_55_FLOOR):
                row["over_tier"] = TEAM_FLOOR_PASS
            elif not priced:
                row["over_tier"] = TRAP_DATA_PASS
        if line in (5.5, 6.5) and row["over_tier"] in {"PLAY", "TOP PLAY"}:
            strong = all(row.get(f"{side}_goalie_status") in {"NHL_CONFIRMED", "DFO_CONFIRMED"}
                         and isinstance(row.get(f"{side}_goalie_save_pct"), (int, float))
                         and math.isfinite(row[f"{side}_goalie_save_pct"])
                         and .912 <= row[f"{side}_goalie_save_pct"] <= 1
                         for side in ("away", "home"))
            if strong:
                row["over_tier"] = "PLAY" if row["over_tier"] == "TOP PLAY" else GOALIE_PASS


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
            "away_confirmed_goalie_adjustment", "home_confirmed_goalie_adjustment", "goalie_total_adjustment",
            "away_moneyline", "home_moneyline", "moneyline_quoted_at",
            "away_bottom10_offense", "home_bottom10_offense")},
        "line": row["line"], "market": row["market"],
        "american_odds": row[f"{side}_american"], "baseline_probability": row[f"baseline_p_{side}"],
        "matchup_probability": row[f"p_{side}"], "push_probability": row["p_push"],
        "market_win_probability": row.get(f"{side}_market_win_probability"),
        "three_way_win_probability": row.get(f"{side}_three_way_win_probability"),
        "tier": row[f"{side}_tier"],
        "reason": reason_text(row, side),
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
    return sorted(board, key=lambda row: -(row["three_way_win_probability"] or 0))


def replay_main_lines(rows, archive, historical_quotes):
    """Join completed replay games to the latest recorded pregame FanDuel main totals."""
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
                if game_id not in starts or quote["market"] != "fanduel_main" or not quote.get("quoted_at_utc"):
                    continue
                quoted = parse_time(quote["quoted_at_utc"])
                if quoted >= starts[game_id]:
                    continue
                previous = quotes.get(game_id)
                if previous is None or quoted > previous[0]:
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
    eligible = [row for row in market_board(priced_rows) if row["tier"] in {"TOP PLAY", "PLAY"}]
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
        if row.get("market") != "fanduel_main":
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
    """Rank main-line games by their higher three-way side probability."""
    def ranking_score(row):
        if standard_main_line(row):
            return max(row.get("over_three_way_win_probability", 0),
                       row.get("under_three_way_win_probability", 0))
        return row["p_over"]

    ranks = defaultdict(int)
    for row in sorted(rows, key=lambda row: (-ranking_score(row), row["game_id"])):
        group = (row["date"], row["market"], None if standard_main_line(row) else row["line"])
        ranks[group] += 1
        row["rank"] = ranks[group]
        row["model_minus_line"] = row["projected_total"] - row["line"]
        best_side = ("over" if row.get("over_three_way_win_probability", 0)
                     >= row.get("under_three_way_win_probability", 0) else "under")
        row["tier"] = row.get(f"{best_side}_tier", "")


def daily_board(path, rows, today, as_of, archive):
    """Keep the last pregame publication by NHL game ID, including both sides."""
    day = today.isoformat()
    state = path.with_name("board_state.json")
    previous = {}
    if state.exists():
        previous = {str(row["game_id"]): row for row in json.loads(state.read_text(encoding="utf-8"))
                    if row["date"] == day}
    else:
        # Upgrade an existing board even if the first refresh runs after puck drop.
        for snapshot in sorted(archive.glob(f"{day}-*.csv")):
            with snapshot.open(newline="", encoding="utf-8") as stream:
                for row in csv.DictReader(stream):
                    if row["date"] != day or row["version"] not in {"v2.4", PRIMARY_VERSION} or not standard_main_line(row):
                        continue
                    if parse_time(row["forecast_at_utc"]) >= parse_time(row["start_et"]):
                        continue
                    for key in ("line", "projected_total", "p_over", "p_under", "baseline_p_over",
                                "baseline_p_under", "over_market_win_probability", "under_market_win_probability",
                                "over_three_way_win_probability", "under_three_way_win_probability",
                                "away_reg_goals", "home_reg_goals"):
                        row[key] = float(row[key]) if row.get(key) else None
                    previous[row["game_id"]] = row

    board = {key: row for key, row in previous.items() if as_of >= parse_time(row["start_et"])}
    candidates = sorted(rows, key=lambda row: not standard_main_line(row))
    seen = set()
    for row in candidates:
        if row["date"] != day or (not standard_main_line(row) and
                                 not (row["market"] == "hypothetical" and float(row["line"]) == 5.5)):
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
    return sorted(board.values(), key=lambda row: (row["start_et"], int(row["game_id"])))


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


def decision_text(game, side, tier):
    tags = [REASON_TAGS[tier]] if tier in REASON_TAGS else []
    adjustment = game.get("goalie_total_adjustment")
    if side == "over" and adjustment:
        tags.append(f"[GOALIE ADJ: {adjustment:+.2f}]")
    if side == "over" and any(goalie_status(game.get(f"{team}_goalie_status")) != "CONFIRMED" for team in ("away", "home")):
        tags.append("[GOALIE_UNCONFIRMED]")
    return " ".join([tier, *tags])


def reason_text(game, side):
    def signal_driver(threshold):
        probability = game.get(f"{side}_three_way_win_probability")
        if probability is None:
            return "Passed: Scoring signals unavailable or invalid"
        signals = {"baseline": game.get(f"baseline_p_{side}"), "model": game.get(f"p_{side}"),
                   "market": game.get(f"{side}_market_win_probability")}
        failed = [f"{name} {value:.2%}" for name, value in signals.items()
                  if isinstance(value, (int, float)) and value <= .50]
        return ("Passed: " + ", ".join(failed) + " <= 50%" if failed else
                f"Passed: Consensus {probability:.2%} < {threshold:.1%}")

    goalie_parts = []
    for team in ("away", "home"):
        code = game[team]
        status = goalie_status(game.get(f"{team}_goalie_status"))
        if status is None:
            goalie_parts.append(f"{code} unconfirmed [GOALIE_UNCONFIRMED]")
            continue
        name = game.get(f"{team}_selected_goalie") or code + " starter"
        sv = game.get(f"{team}_goalie_last10_save_pct")
        form = f"{float(sv):.3f} SV%, last {game.get(f'{team}_goalie_last10_games', 0)} starts" if sv is not None else "recent SV% unavailable"
        backup = " backup" if game.get(f"{team}_goalie_is_backup") else " starter"
        goalie_parts.append(f"{status.title()} {name}{backup} ({form})")
    injuries = []
    for team in ("away", "home"):
        status = game.get(f"{team}_injury_status", "UNAVAILABLE")
        forwards = game.get(f"{team}_missing_top6_forwards")
        defense = game.get(f"{team}_missing_top4_defensemen")
        if forwards or defense:
            injuries.append(f"{game[team]} missing {forwards or 0} top-6 forwards, {defense or 0} top-4 defensemen (IR/OUT/DTD)")
        elif status == "READY":
            injuries.append(f"{game[team]} no key top-6/top-4 injuries")
        if status != "READY":
            injuries.append(f"{game[team]} injury coverage {'partial' if status == 'PARTIAL' else 'unavailable'}")
    tier = (game.get(f"{side}_tier") or "PASS") if game["market"] != "hypothetical" else "PASS"
    away, home = game.get("away_reg_goals"), game.get("home_reg_goals")
    valid_goals = all(isinstance(v, (int, float)) and math.isfinite(v) for v in (away, home))
    if tier == FAVORITE_TRAP_PASS:
        favorite, underdog = next((favorite, underdog)
                                 for favorite, underdog in (("away", "home"), ("home", "away"))
                                 if implied_probability(game.get(f"{favorite}_moneyline")) is not None
                                 and int(game[f"{favorite}_moneyline"]) <= TRAP_MONEYLINE)
        failed = []
        underdog_goals = game[f"{underdog}_reg_goals"]
        if underdog_goals < TRAP_UNDERDOG_GOALS:
            failed.append(f"{game[underdog]} {below_floor(underdog_goals, TRAP_UNDERDOG_GOALS)} "
                          f"< {TRAP_UNDERDOG_GOALS:.2f}")
        total = game.get("projected_total")
        if not isinstance(total, (int, float)) or not math.isfinite(total):
            failed.append("total projection unavailable")
        elif total < TRAP_TOTAL_GOALS:
            failed.append(f"total {below_floor(total, TRAP_TOTAL_GOALS)} < {TRAP_TOTAL_GOALS:.2f}")
        driver = (f"Passed: Heavy-favorite trap ({game[favorite]} {int(game[f'{favorite}_moneyline']):+d} ML; "
                  f"{' and '.join(failed)})")
    elif tier == TEAM_FLOOR_PASS:
        driver = (f"Passed: One-sided projection ({below_floor(min(away, home), 2.65)} goals < 2.65 floor)"
                  if valid_goals else "Passed: Team projection unavailable")
    elif tier == TRAP_DATA_PASS:
        driver = "Passed: Favorite-trap moneylines unavailable"
    elif tier == ANTI_STEAM_PASS:
        driver = "Passed: Observed pregame total dropped at least 0.5 goals"
    elif tier == GOALIE_PASS:
        driver = "Passed: Both confirmed goalies have at least .912 season SV%"
    elif tier == NON_TARGET_PASS:
        if side == "under":
            driver = "Passed: Under totals are non-target"
        elif float(game["line"]) != 6.5:
            driver = "Passed: Only Over 5.5 and qualifying Over 6.5 are targeted"
        elif implied_probability(game.get("over_american")) is None:
            driver = "Passed: Over 6.5 price unavailable"
        elif int(game["over_american"]) < OVER_65_MAX_PRICE:
            driver = f"Passed: Over 6.5 price {int(game['over_american']):+d} worse than -145"
        elif not valid_goals:
            driver = "Passed: Over 6.5 team projections unavailable"
        elif min(away, home) < OVER_65_FLOOR:
            driver = f"Passed: Over 6.5 projection {below_floor(min(away, home), 2.95)} goals < 2.95 floor"
        elif min(away, home) < OVER_65_TEAM_GOALS and away + home < OVER_65_COMBINED_GOALS:
            driver = f"Passed: Over 6.5 shootout floor unmet (combined {away + home:.2f} < 6.55; one team < 3.00)"
        else:
            driver = signal_driver(OVER_65_MIN_WIN)
    elif tier in {"PLAY", "TOP PLAY"}:
        if float(game["line"]) == 5.5:
            favorite_trap = next(((favorite, underdog)
                                  for favorite, underdog in (("away", "home"), ("home", "away"))
                                  if implied_probability(game.get(f"{favorite}_moneyline")) is not None
                                  and int(game[f"{favorite}_moneyline"]) <= TRAP_MONEYLINE), None)
            if favorite_trap:
                underdog = favorite_trap[1]
                floor_text = (f"Heavy-favorite floor ({game[underdog]} "
                              f"{game[f'{underdog}_reg_goals']:.2f} >= {TRAP_UNDERDOG_GOALS:.2f}; "
                              f"total {game['projected_total']:.2f} >= {TRAP_TOTAL_GOALS:.2f})")
            else:
                floor_text = f"Two-sided {away:.2f}/{home:.2f} goals >= {OVER_55_FLOOR:.2f}"
        else:
            floor_text = f"Two-sided {away:.2f}/{home:.2f} goals >= {OVER_65_FLOOR:.2f}"
        driver = (f"Play: {floor_text}; {game[f'{side}_three_way_win_probability']:.2%} "
                  "consensus, all signals > 50%")
        if all(goalie_status(game.get(f"{team}_goalie_status")) == "CONFIRMED"
               and isinstance(game.get(f"{team}_goalie_save_pct"), (int, float))
               and .912 <= game[f"{team}_goalie_save_pct"] <= 1 for team in ("away", "home")):
            driver += "; downgraded for strong confirmed goalies"
    elif any(game.get(f"{team}_american") in (None, "") for team in ("over", "under")):
        driver = "Passed: Market prices unavailable"
    else:
        threshold = OVER_55_MIN_WIN if float(game["line"]) == 5.5 else OVER_65_MIN_WIN
        driver = signal_driver(threshold)
    adjustment = game.get("goalie_total_adjustment")
    if adjustment:
        goalie_parts.append(f"goalie adjustment {float(adjustment):+.2f} goals")
    return "; ".join([*goalie_parts, f"rest: {rest_caution(game)}", *injuries, driver])


def daily_slate_records(rows, as_of):
    records = []
    for game in rows:
        for side in ("over", "under"):
            tier = (game.get(f"{side}_tier") or "PASS") if game["market"] != "hypothetical" else "PASS"
            price = game.get(f"{side}_american")
            priced = game["market"] != "hypothetical" and implied_probability(price) is not None
            records.append({
                "sport": "NHL", "start_et": game["start_et"],
                "matchup": f"{game['away']} @ {game['home']}", "market": side.title(),
                "main_line": game["line"] if game["market"] != "hypothetical" else None,
                "projection": game["projected_total"], "edge": game.get(f"{side}_model_gap_pp") if priced else None,
                "odds": int(price) if priced else None,
                "baseline_win_pct": percent_value(game.get(f"baseline_p_{side}")),
                "matchup_win_pct": percent_value(game.get(f"p_{side}")),
                "market_win_pct": percent_value(game.get(f"{side}_market_win_probability")),
                "consensus_win_pct": percent_value(game.get(f"{side}_three_way_win_probability")),
                "away_goalie_status": goalie_status(game.get("away_goalie_status")),
                "home_goalie_status": goalie_status(game.get("home_goalie_status")),
                "decision": "PLAY" if tier in {"PLAY", "TOP PLAY"} else "PASS", "tier": tier,
                "reason": reason_text(game, side),
                "updated_at": game.get("forecast_at_utc") or as_of.isoformat(),
            })
    return records


def percent_value(value):
    return round(value * 100, 6) if isinstance(value, (int, float)) and math.isfinite(value) else None


def compact_reason_text(game, side):
    statuses = [goalie_status(game.get(f"{team}_goalie_status")) or "UNAVAILABLE"
                for team in ("away", "home")]
    goalie = "Goalies: " + ("/".join(status.title() for status in statuses)
                           if statuses[0] != statuses[1] else statuses[0].title())
    rest_labels = []
    unknown_rest = []
    for team_side in ("away", "home"):
        value = game.get(f"{team_side}_back_to_back")
        if value is True or value == "True":
            rest_labels.append(f"{game[team_side]} B2B")
        elif value not in (False, "False"):
            unknown_rest.append(f"{game[team_side]} rest unknown")
    rest = ", ".join([*rest_labels, *unknown_rest]) if rest_labels else (
        "Unknown" if unknown_rest else "1d+")
    tier = game.get(f"{side}_tier") or "PASS"
    away, home = game.get("away_reg_goals"), game.get("home_reg_goals")
    valid_goals = all(isinstance(value, (int, float)) and math.isfinite(value)
                      for value in (away, home))
    if tier == FAVORITE_TRAP_PASS and valid_goals:
        favorite, underdog = next((favorite, underdog)
                                  for favorite, underdog in (("away", "home"), ("home", "away"))
                                  if implied_probability(game.get(f"{favorite}_moneyline")) is not None
                                  and int(game[f"{favorite}_moneyline"]) <= TRAP_MONEYLINE)
        failed = []
        underdog_goals = game[f"{underdog}_reg_goals"]
        if underdog_goals < TRAP_UNDERDOG_GOALS:
            failed.append(f"{game[underdog]} {below_floor(underdog_goals, TRAP_UNDERDOG_GOALS)} "
                          f"< {TRAP_UNDERDOG_GOALS:.2f}")
        total = game.get("projected_total")
        if not isinstance(total, (int, float)) or not math.isfinite(total):
            failed.append("total projection unavailable")
        elif total < TRAP_TOTAL_GOALS:
            failed.append(f"total {below_floor(total, TRAP_TOTAL_GOALS)} < {TRAP_TOTAL_GOALS:.2f}")
        driver = f"Passed: Heavy-favorite trap ({'; '.join(failed)})."
    elif tier == TEAM_FLOOR_PASS and valid_goals:
        driver = f"Passed: O5.5 team {min(away, home):.2f} < {OVER_55_FLOOR:.2f} floor."
    elif tier == NON_TARGET_PASS and side == "under":
        driver = "Passed: Under totals are non-target."
    elif tier == NON_TARGET_PASS and float(game["line"]) == 6.5 and valid_goals:
        if min(away, home) < OVER_65_FLOOR:
            driver = f"Passed: O6.5 team {min(away, home):.2f} < {OVER_65_FLOOR:.2f} floor."
        elif min(away, home) < OVER_65_TEAM_GOALS and away + home < OVER_65_COMBINED_GOALS:
            driver = f"Passed: O6.5 proj {away + home:.2f} below 6.55 shootout floor."
        else:
            driver = "Passed: O6.5 price or win probability below target."
    elif tier == TRAP_DATA_PASS:
        driver = "Passed: Favorite-trap moneylines unavailable."
    elif tier == ANTI_STEAM_PASS:
        driver = "Passed: Main total dropped at least 0.5 goals."
    elif tier == GOALIE_PASS:
        driver = "Passed: Strong confirmed goalies."
    elif tier in {"PLAY", "TOP PLAY"} and valid_goals:
        win_probability = game.get(f"{side}_three_way_win_probability")
        driver = f"Play: {game['projected_total']:.2f} proj, {win_probability:.1%} win prob."
    elif side == "under":
        driver = "Passed: Under totals are non-target."
    else:
        driver = "Passed: Win probability below target."
    return f"{goalie} | Rest: {rest} | {driver}"


def publish_daily_picks(path, rows, today, as_of, upcoming_count, archive=Path("archive")):
    """Publish the full board and export only eligible pregame legs."""
    evaluated = daily_board(path, rows, today, as_of, archive)
    main_lines = [game for game in evaluated if standard_main_line(game)]
    locked_count = sum(as_of >= parse_time(game["start_et"]) for game in main_lines)
    timestamp = as_of.astimezone(EASTERN).strftime("%Y-%m-%d %I:%M %p %Z")
    page = [f"# NHL {PRIMARY_VERSION.upper()} picks — {today.isoformat()}", "", f"Last updated **{timestamp}**", "",
            "Source: FanDuel main totals via The Odds API. Pregame snapshot.", "",
            "Over floors: **2.65 goals per team at 5.5** outside heavy-favorite games; heavy favorites (-190 or steeper) "
            "require the underdog at **2.05** and total at **6.05**. Over 6.5 requires **2.95 per team**. "
            "See goalie adjustments below; missing trap inputs block Over 5.5.", "",
            f"Standard FanDuel main lines available for **{len(main_lines) - locked_count} of {upcoming_count}** upcoming games. "
            f"Locked games: **{locked_count}**.", "", "[Upcoming picks JSON](latest_picks.json) · "
            "[All evaluated games JSON](daily_slate.json)"]

    candidates = []
    picks = []
    compact_rows = {}
    for game in main_lines:
        matchup = f"{game['away']} @ {game['home']}"
        start = parse_time(game["start_et"]).astimezone(EASTERN).strftime("%I:%M %p").lstrip("0")
        locked = as_of >= parse_time(game["start_et"])
        if locked:
            start += " (locked)"
        away_goals, home_goals = game.get("away_reg_goals"), game.get("home_reg_goals")
        for side in ("over", "under"):
            short_side = "O" if side == "over" else "U"
            pick = f"{short_side}{game['line']:g}"
            price = game[f"{side}_american"]
            price_text = f"{int(price):+d}" if implied_probability(price) is not None else "—"
            pick_text = f"{pick} ({price_text})"
            three_way = game.get(f"{side}_three_way_win_probability")
            tier = game[f"{side}_tier"]
            signals = [game.get(f"baseline_p_{side}"), game.get(f"p_{side}"),
                       game.get(f"{side}_market_win_probability")]
            formatted_signals = [
                f"{value:.1%}" if isinstance(value, (int, float)) and math.isfinite(value) else "—"
                for value in signals
            ]
            win = (f"{three_way:.1%}" if isinstance(three_way, (int, float))
                   and math.isfinite(three_way) else "—")
            away_text = (f"{away_goals:.2f}" if isinstance(away_goals, (int, float))
                         and math.isfinite(away_goals) else "—")
            home_text = (f"{home_goals:.2f}" if isinstance(home_goals, (int, float))
                         and math.isfinite(home_goals) else "—")
            total = game.get("projected_total")
            total_text = f"{total:.2f}" if isinstance(total, (int, float)) and math.isfinite(total) else "—"
            row = {
                "start": start,
                "matchup": matchup,
                "away": away_text,
                "home": home_text,
                "total": total_text,
                "pick": pick_text,
                "win": win,
                "base": formatted_signals[0],
                "match": formatted_signals[1],
                "market": formatted_signals[2],
                "decision": "TOP PLAY" if tier == "TOP PLAY" else "PLAY" if tier == "PLAY" else "PASS",
                "reason": compact_reason_text(game, side).replace("|", "&#124;").replace("\n", " "),
            }
            compact_rows[game["game_id"], side] = row
            eligible = (not locked and side == "over" and three_way is not None and price_text != "—"
                        and ((float(game["line"]) == 5.5 and tier in {"TOP PLAY", "PLAY"})
                             or (float(game["line"]) == 6.5 and tier == "PLAY"
                                 and int(price) >= OVER_65_MAX_PRICE)))
            if eligible:
                candidates.append((three_way, game["game_id"], matchup, pick, tier, int(price)))
                picks.append({
                    "sport": "NHL", "matchup": matchup, "start_time_et": game["start_et"],
                    "side": f"{side.title()} {game['line']:g}", "fanduel_odds": int(price),
                    "three_way_win_pct": round(100 * three_way, 6), "decision": tier,
                })

    if main_lines:
        table_header = [
            "| Start ET | Matchup | Away | Home | Total | Pick / Odds | Base % | Match % | Mkt % | Win % | Decision | Reason |",
            "|---|---|---:|---:|---:|---|---:|---:|---:|---:|---|---|",
        ]
        for side, title in (("over", "Table 1: Over Totals (Over 5.5 / Over 6.5)"),
                            ("under", "Table 2: Under Totals (Under 5.5 / Under 6.5)")):
            page.extend(["", f"## {title}", "", *table_header])
            for game in main_lines:
                row = compact_rows[game["game_id"], side]
                cells = (row["start"], row["matchup"], row["away"], row["home"], row["total"],
                         row["pick"], row["base"], row["match"], row["market"], row["win"],
                         row["decision"], row["reason"])
                page.append("| " + " | ".join(cells) + " |")

    picks.sort(key=lambda item: -item["three_way_win_pct"])
    write_json(path.with_name("latest_picks.json"), picks)
    write_json(path.with_name("daily_slate.json"), daily_slate_records(evaluated, as_of))
    legs = {}
    for candidate in sorted(candidates, key=lambda candidate: -candidate[0]):
        legs.setdefault(candidate[1], candidate)
        if len(legs) == 3:
            break

    page.extend(["", "## Suggested Daily Parlay", ""])
    if len(legs) < 2:
        page.append("No parlay today — fewer than 2 qualifying plays.")
    else:
        implied = math.prod(implied_probability(price) for _, _, _, _, _, price in legs.values())
        american = round(100 * (1 / implied - 1)) if implied <= 0.5 else round(-100 * implied / (1 - implied))
        for probability, _, matchup, pick, tier, price in legs.values():
            page.append(f"- **{matchup} {pick} ({price:+d})** · {tier} · {probability:.2%} three-way")
        page.extend(["", f"**Estimated combined odds {american:+d} · {implied:.2%} implied win probability**",
                     "", "Calculated from the posted individual leg prices. The FanDuel bet slip may quote a different price."])

    def goalie_detail(game, side):
        status = goalie_status(game.get(f"{side}_goalie_status"))
        if status is None:
            return "unavailable"
        sv = game.get(f"{side}_goalie_save_pct")
        gsax = game.get(f"{side}_goalie_last10_gsax")
        count = game.get(f"{side}_goalie_last10_games")
        adjustment = game.get(f"{side}_confirmed_goalie_adjustment")
        name = game.get(f"{side}_selected_goalie") or "starter"
        return (f"{name} ({status}): SV% {float(sv):.3f}" if sv is not None else f"{name} ({status}): SV% unavailable") + (
            f", last {count} GSAx {float(gsax):+.2f}" if gsax is not None else ", last-10 GSAx unavailable"
        ) + (f", opponent goals {-float(adjustment):+.2f}" if adjustment is not None else ", adjustment unavailable")

    if main_lines:
        page.extend(["", "## Goalie adjustments", "",
                     "Adjustments shown are applied to the opposing team's projected regulation goals. "
                     "Locked games retain their original pregame snapshot.", ""])
        page.extend(f"- {game['away']} @ {game['home']}: away {goalie_detail(game, 'away')}; "
                    f"home {goalie_detail(game, 'home')}" for game in main_lines)

    diagnostics = [f"- {game['away']} @ {game['home']}: {game['fallback_notes']}"
                   for game in main_lines if game.get("fallback_notes")]
    if diagnostics:
        page.extend(["", "## Fallback diagnostics", "",
                     "Unavailable secondary team metrics use the score baseline. Projected or unavailable "
                     "goalie components use zero. Missing moneylines block Over 5.5. Missing injury "
                     "coverage is unknown, not evidence of a healthy roster.",
                     "", *diagnostics])

    path.parent.mkdir(parents=True, exist_ok=True)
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
    end = args.end or (today if args.mode == "daily" else today - timedelta(days=1))
    start = args.start or (end if args.mode == "daily" else date(2025, 10, 7))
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
                team_frame, goalie_frame = nhl_automation.summary_frames(seasons[-1])
            except (OSError, ValueError) as error:
                print(f"MoneyPuck season summaries unavailable: {error}")
                import pandas as pd
                team_frame = pd.DataFrame(columns=["team"])
                goalie_frame = pd.DataFrame(columns=["team", "playerId", "name", "xGoals", "goals", "icetime", "games_played"])
            snapshot_at = datetime.now(timezone.utc)
            slate = [g for g in games if start.isoformat() <= g["date"] <= end.isoformat()
                     and g["gameState"] in {"FUT", "PRE"} and parse_time(g["startTimeUTC"]) > snapshot_at]
            daily_rates = nhl_automation.daily_team_rates(team_frame, games, today.isoformat(), seasons[-1])
            try:
                goalie_games = nhl_inputs.load_goalie_games(seasons[-1])
            except (OSError, ValueError, KeyError) as error:
                print(f"Recent MoneyPuck goalie games unavailable: {error}")
                goalie_games = {}
            rosters = nhl_automation.live_rosters(slate)
            contexts = nhl_automation.live_game_context(slate, rosters)
            profiles = nhl_automation.live_goalie_profiles(seasons[-1], today.isoformat(), goalie_games)
            top_shots = nhl_automation.live_shot_offenses(seasons[-1], today.isoformat())
            goalie_choices = nhl_automation.daily_goalies(
                goalie_frame, games, slate, today.isoformat(), goalie_games, contexts=contexts, profiles=profiles,
                morning=nhl_automation.morning_skate_starters(slate), rosters=rosters)
            live_fields = {}
            for game in slate:
                fields = contexts[game["id"]][1]
                fields.update({f"{side}_top12_shot_offense": game[f"{side}Team"]["id"] in top_shots
                               for side in ("away", "home")})
                live_fields[game["id"]] = fields
            print(f"MoneyPuck daily team ratings matched official game counts for {len(daily_rates)} teams.")
            inputs = team_stats, daily_rates, goalie_choices, underlying_stats, powerplays, live_fields
        as_of = datetime.now(timezone.utc)
        quotes = nhl_automation.match_quotes(events, games, as_of)
        moneylines = nhl_automation.match_moneylines(events, games, as_of)
        print(f"Matched {len(quotes)} valid pregame FanDuel quotes.")
    rows = forecast(games, start, end, quotes, as_of if args.mode == "daily" else None, inputs)
    if args.mode == "daily":
        for row in rows:
            moneyline = moneylines.get(str(row["game_id"]))
            if moneyline:
                row.update(away_moneyline=moneyline["away_moneyline"], home_moneyline=moneyline["home_moneyline"],
                           moneyline_quoted_at=moneyline["quoted_at"])
            if row["market"] == "fanduel_main":
                notes = []
                if moneyline is None:
                    notes.append("FANDUEL_MONEYLINE_UNAVAILABLE")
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
            publish_daily_picks(args.results_readme, rows, today, published_at, upcoming, args.archive)
    print(f"{args.mode}: {len(rows)} game/line records")


if __name__ == "__main__":
    main()
