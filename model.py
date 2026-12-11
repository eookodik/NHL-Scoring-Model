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
USE_GOALIES_IN_PRIMARY = False
HISTORY_DAYS = 400
WINDOW = 35
PRIOR_GAMES = 12
LINES = (4.5, 5, 5.5, 6, 6.5, 7, 7.5)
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


def forecast(games, start, end, lines, as_of=None, inputs=None):
    by_day = defaultdict(list)
    for game in games:
        by_day[game["date"]].append(game)

    history = defaultdict(lambda: deque(maxlen=WINDOW))
    league = deque()
    team_xg = defaultdict(list)
    xg_league = deque()
    team_stats, daily_rates, goalie_choices = inputs or ({}, {}, {})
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
        yesterday = {g[side]["id"] for g in by_day.get(previous_date, ())
                     if scores(g) is not None for side in ("awayTeam", "homeTeam")}
        if len(xg_league) >= nhl_inputs.MIN_LEAGUE_GAMES:
            n = len(xg_league)
            league_xg = (
                nhl_inputs.blended_rates([a for _, a, _, _, _ in xg_league])[0],
                nhl_inputs.blended_rates([h for _, _, h, _, _ in xg_league])[0],
                sum(a for _, _, _, a, _ in xg_league) / n,
                sum(h for _, _, _, _, h in xg_league) / n,
            )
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
            scoring_source = "score baseline"
            goalie_fields = {}
            score_model = distribution(away_rate, home_rate)
            model = no_goalie_model = goalie_model = score_model
            season = game["id"] // 1_000_000
            away_xg = team_xg[season, away_team["id"]]
            home_xg = team_xg[season, home_team["id"]]
            away_back_to_back = away_team["id"] in yesterday
            home_back_to_back = home_team["id"] in yesterday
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
                        player, name, rating, status = selection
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
                    "version": "v2.4" if inputs is not None else VERSION,
                    "away_back_to_back": away_back_to_back, "home_back_to_back": home_back_to_back,
                    "away_b2b_goal_bonus": nhl_inputs.BACK_TO_BACK_GOALS * home_back_to_back if inputs else 0,
                    "home_b2b_goal_bonus": nhl_inputs.BACK_TO_BACK_GOALS * away_back_to_back if inputs else 0,
                    "scoring_source": scoring_source, **goalie_fields,
                    "game_id": game["id"], "date": day,
                    "start_et": kickoff.astimezone(EASTERN).isoformat(),
                    "ratings_through": ratings_through,
                    "forecast_at_utc": as_of.isoformat() if as_of else "",
                    "away": away_team["abbrev"], "home": home_team["abbrev"],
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


def edge_tier(gap):
    if gap is None or gap < 2:
        return "PASS"
    if gap < 4.5:
        return "LEAN"
    if gap < 7:
        return "STRONG LEAN"
    return "PLAY"


def add_market_checks(row):
    for side in ("over", "under"):
        price = row[f"{side}_american"]
        if price == "":
            row[f"{side}_parlay_flag"] = "PRICE MISSING"
            row[f"{side}_tier"] = "PASS"
            continue
        break_even = abs(price) / (abs(price) + 100) if price < 0 else 100 / (100 + price)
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
        row[f"{side}_tier"] = edge_tier(model_gap)


def market_board(rows, side):
    return [{
        "start_et": row["start_et"], "away": row["away"], "home": row["home"],
        "projected_total": row["projected_total"], "v1_projected_total": row["v1_projected_total"],
        "scoring_source": row["scoring_source"],
        "shrunk_goalie_projected_total": row["shrunk_goalie_projected_total"],
        "shrunk_goalie_probability": row[f"shrunk_goalie_p_{side}"],
        "away_b2b_goal_bonus": row["away_b2b_goal_bonus"], "home_b2b_goal_bonus": row["home_b2b_goal_bonus"],
        "away_selected_goalie": row.get("away_selected_goalie"),
        "away_goalie_status": row.get("away_goalie_status"),
        "home_selected_goalie": row.get("home_selected_goalie"),
        "home_goalie_status": row.get("home_goalie_status"),
        "away_goalie_gsax_per60_adjustment": row.get("away_goalie_gsax_per60_adjustment"),
        "home_goalie_gsax_per60_adjustment": row.get("home_goalie_gsax_per60_adjustment"),
        "line": row["line"], "market": row["market"],
        "american_odds": row[f"{side}_american"], "baseline_probability": row[f"baseline_p_{side}"],
        "matchup_probability": row[f"p_{side}"], "push_probability": row["p_push"],
        "break_even": row.get(f"{side}_break_even"), "model_gap_pp": row.get(f"{side}_model_gap_pp"),
        "baseline_gap_pp": row.get(f"{side}_baseline_gap_pp"), "tier": edge_tier(row.get(f"{side}_model_gap_pp")),
        "parlay_flag": row[f"{side}_parlay_flag"], "quoted_at_utc": row["quoted_at_utc"],
        "quote_source": row["quote_source"], "final_total": row["final_total"],
        "result": row["result" if side == "over" else "under_result"],
    } for row in rows if row["market"] != "hypothetical"]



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


def export(out, rows, grades=()):
    out.mkdir(parents=True, exist_ok=True)
    for filename in ("forecasts.csv", "backtest_summary.csv", "archived_grades.csv",
                     "over_board.csv", "under_board.csv", "price_checks.csv"):
        (out / filename).unlink(missing_ok=True)
    book = Workbook()
    book.remove(book.active)
    for name, records in (("Forecasts", rows), ("Over board", market_board(rows, "over")),
                          ("Under board", market_board(rows, "under")),
                          ("Price checks", price_check_summary(rows, grades)),
                          ("Backtest summary", summary(rows)), ("Archived grades", grades)):
        sheet = book.create_sheet(name)
        if not records:
            sheet.append(["No records"])
            continue
        columns = list(dict.fromkeys(key for record in records for key in record))
        sheet.append(columns)
        sheet.freeze_panes = "A2"
        for row_number, record in enumerate(records, start=2):
            sheet.append([record.get(column) for column in columns])
            for column_number, column in enumerate(columns, start=1):
                value = record.get(column)
                if isinstance(value, str) and value.startswith("="):
                    sheet.cell(row_number, column_number).data_type = "s"
                elif isinstance(value, float) and column in {
                        "baseline_probability", "matchup_probability", "push_probability", "break_even"}:
                    sheet.cell(row_number, column_number).number_format = "0.0%"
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
    """Rank verified main lines together, even when their goal thresholds differ."""
    ranks = defaultdict(int)
    for row in sorted(rows, key=lambda row: (-row["p_over"], row["game_id"])):
        group = (row["date"], row["market"], None if row["market"] == "fanduel_main" else row["line"])
        ranks[group] += 1
        row["rank"] = ranks[group]
        row["model_minus_line"] = row["projected_total"] - row["line"]
        row["tier"] = edge_tier(row.get("over_model_gap_pp")) if row["market"] != "hypothetical" else ""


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
    parser.add_argument("--paper-log", type=Path, default=Path("tracking/paper_tracking.csv"))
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
        team_stats = nhl_inputs.load_team_xg({g["id"] for g in games})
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
        inputs = team_stats, {}, goalie_choices

    if args.mode == "daily":
        events = nhl_automation.fan_duel_payload()
        if inputs and seasons:
            team_frame, goalie_frame = nhl_automation.summary_frames(seasons[-1])
            snapshot_at = datetime.now(timezone.utc)
            slate = [g for g in games if start.isoformat() <= g["date"] <= end.isoformat()
                     and g["gameState"] in {"FUT", "PRE"} and parse_time(g["startTimeUTC"]) > snapshot_at]
            daily_rates = nhl_automation.daily_team_rates(team_frame, games, today.isoformat(), seasons[-1])
            goalie_choices = nhl_automation.daily_goalies(goalie_frame, games, slate, today.isoformat())
            print(f"MoneyPuck daily team ratings matched official game counts for {len(daily_rates)} teams.")
            inputs = team_stats, daily_rates, goalie_choices
        as_of = datetime.now(timezone.utc)
        quotes = nhl_automation.match_quotes(events, games, as_of)
        print(f"Matched {len(quotes)} valid pregame FanDuel quotes.")
    rows = forecast(games, start, end, quotes, as_of if args.mode == "daily" else None, inputs)
    if args.mode == "backtest":
        rows = [row for row in rows if row["result"]]
        if not rows:
            raise ValueError("No eligible completed games in backtest")
    for row in rows:
        if row["market"] != "hypothetical":
            add_market_checks(row)
    if args.mode == "daily":
        rank_slate(rows)
    export(args.out, rows, grade_archive(args.archive, games) if args.mode == "daily" else [])
    if args.mode == "daily":
        finals = {str(g["id"]): result[0] for g in games if (result := scores(g)) is not None}
        count = nhl_automation.update_paper(args.paper_log, rows, finals)
        print(f"Paper tracking: {count} recorded sides.")
    print(f"{args.mode}: {len(rows)} game/line records")


if __name__ == "__main__":
    main()





