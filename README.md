# NHL Scoring Model

Python model for regular-season NHL game-total Overs. It generates independent scoring forecasts, grades historical totals and archives daily forecasts before puck drop.

## Run on GitHub

Open **Actions → NHL Over Model → Run workflow**. Choose **backtest** for a historical report or **daily** for the upcoming slate and grades of archived forecasts. Dates are Eastern time. Backtest defaults to October 7, 2025 through yesterday. Daily defaults to today's remaining games. Download **nhl-over-reports** from the run summary. The scheduled workflow runs at 10:17 a.m. and 3:17 p.m. Eastern. Main-branch daily forecasts with games are saved in `archive/` and graded on subsequent runs.

## Run locally

Install with `python -m pip install -r requirements.txt`. Run `python model.py backtest --start 2025-10-07 --end 2025-10-31` or `python model.py daily`. Reports include an Excel workbook and CSVs. Use separate output directories for separate runs. Source: NHL public web schedule endpoint. NHL can revise historical records. Backtests reconstruct pregame inputs from older game dates and do not have archival timestamps for source revisions.

## Model and validation

V1.1 estimates regulation goals for each side from up to 35 prior games using scoring and goals allowed shrunk toward the league average. Home and away league scoring set venue baselines. Both backtests and daily runs use a rolling 400-calendar-day history. Ratings use games dated at least two calendar days before puck drop to keep late prior-night games out of the morning snapshot. The league-average comparison uses the same data cutoff. The score distribution combines two Poisson goal counts and adds one goal when regulation ends tied. Full-game grading uses the NHL final score inclusive of overtime or the credited shootout goal. An exact whole-goal total is a push.

The backtest reports actual win, push and loss counts and model versus league baseline goal MAE and Over Brier score. Under the binary Brier calculation a push is an outcome other than a win. Raw probabilities have not been calibrated. V1.1 has no xG, confirmed goalie, team-specific special-teams or rest adjustments. Compare models on the same chronological sample before adopting any of those changes.

## FanDuel quotes

Optional `inputs/fanduel_lines.csv` accepts observed full-game FanDuel Over quotes with NHL game ID, total, `fanduel_main` or `fanduel_alternate`, optional American odds, an ISO 8601 timestamp with timezone and quote provenance. Feed it one snapshot per game and line for a clean evaluation. Quotes at or after puck drop are ignored. Daily forecasts also exclude quotes at or after the forecast time. Multiple archived snapshots are labeled by forecast time and each is graded. Historical FanDuel quotes and live alternate availability require a separate feed. Hypothetical lines are labeled and never recorded as FanDuel offers. Backtest summary metrics use the hypothetical grid. Quoted markets and their results appear in the detailed report.

Daily rankings compare the strict probability of clearing each verified FanDuel main line across all games on the same date. Alternate and hypothetical thresholds are ranked within their own line groups. The report shows projected full-game goals minus the posted number and applies provisional tiers by unrounded Over probability: PLAY at 60% or higher, STRONG LEAN from 55% to below 60%, LEAN above 50% and below 55%, and PASS at 50% or lower. Hypothetical lines receive no tier. Prices are optional metadata and never enter the forecast, ranking, or tier. These cutoffs are reporting conventions and have not been validated on a historical FanDuel quote sample.

## Over and Under price checks

The Over board and Under board report the simple baseline, matchup win probability, push probability, posted price, break-even, and each forecast's gap to break-even in percentage points. The input accepts optional `over_american` and `under_american` columns. A missing price leaves that side's gap blank. At whole-goal totals the price check compares win probabilities conditional on a decision because a push returns the stake. The hit tier still uses the unconditional win probability.

`BOTH CLEAR`, `ONE CLEARS`, and `NEITHER CLEARS` indicate how many forecasts exceed the posted break-even. Inspect the numeric gaps for thin margins. These flags do not impose a minimum gap, rate a ticket, or automatically select a parlay. Historical reports grade both sides using the recorded snapshot. Live FanDuel prices still need a supplied quote.
