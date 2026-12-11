# NHL Scoring Model

Python model for regular-season NHL game totals. It generates independent scoring forecasts, grades historical totals and archives daily forecasts before puck drop.

## Run on GitHub

Open **Actions → NHL Over Model → Run workflow**. Choose **backtest** for a historical report or **daily** for the upcoming slate and grades of archived forecasts. Dates are Eastern time. Backtest defaults to October 7, 2025 through yesterday. Daily defaults to today's remaining games. Download **nhl-over-reports** from the run summary. The scheduled workflow runs at 10:17 a.m., 3:17 p.m., 6:17 p.m., 8:17 p.m., and 9:17 p.m. Eastern. Main-branch daily forecasts with games are saved in `archive/` and graded on subsequent runs.

## Run locally

Install with `python -m pip install -r requirements.txt`. Run `python model.py backtest --start 2025-10-07 --end 2025-10-31` or `python model.py daily`. Reports include an Excel workbook and CSVs. Use separate output directories for separate runs. Source: NHL public web schedule endpoint. NHL can revise historical records. Backtests reconstruct pregame inputs from older game dates and do not have archival timestamps for source revisions.

## Model and validation

V2 uses MoneyPuck.com regulation shot data and NHL final scores. For both expected goals for and against it uses 65% current-season average and 35% last-ten average. Finishing is adjusted using actual and expected shooting percentages shrunk toward the observed league rate with an 800-shot prior. The model filters shots into an unoccupied net out of its base rates and learns the joint empty-net and overtime/shootout settlement increment from prior games by regulation goal margin with empty-net goals removed. The resulting full-game distribution supplies both Over and Under probabilities. A whole-goal tie is a push.

On a daily run, the model checks the dated HockeyInsights starter snapshot for explicitly confirmed names. When a starter has prior MoneyPuck.com goalie data, the script adjusts opposing scoring by GSAx per 60, shrunk toward zero with a 600-minute prior and capped at 0.8 goals in either direction. Unconfirmed and unavailable goalies receive zero adjustment. The snapshot must predate puck drop and the forecast. Historical backtests do not infer confirmed starters using postgame box scores. Pregame updates can only incorporate confirmations available when the job runs.

V1.1 remains available with `--scoring v1`, and its scoring forecast is included for comparison. V2 falls back to V1.1 when team xG history or recent calibration coverage is insufficient. Historical team and goalie features use games dated at least two days before puck drop. NHL and MoneyPuck.com can revise historical records. The date-ordered audit for October 30–December 10, 2026 covered 296 games with V2 input coverage. V2 and V1.1 had nearly identical goal error (1.948 vs 1.947 MAE), with slightly worse V2 Brier scores at 5.5 and 6.5. This test excludes goalie adjustments because historical confirmations were unavailable.

## FanDuel quotes

Optional `inputs/fanduel_lines.csv` accepts observed full-game FanDuel Over quotes with NHL game ID, total, `fanduel_main` or `fanduel_alternate`, optional American odds, an ISO 8601 timestamp with timezone and quote provenance. Feed it one snapshot per game and line for a clean evaluation. Quotes at or after puck drop are ignored. Daily forecasts also exclude quotes at or after the forecast time. Multiple archived snapshots are labeled by forecast time and each is graded. Historical FanDuel quotes and live alternate availability require a separate feed. Hypothetical lines are labeled and never recorded as FanDuel offers. Backtest summary metrics use the hypothetical grid. Quoted markets and their results appear in the detailed report.

Daily rankings compare the strict probability of clearing each verified FanDuel main line across all games on the same date. Alternate and hypothetical thresholds are ranked within their own line groups. The report shows projected full-game goals minus the posted number. Quote tiers use the unrounded model probability minus break-even, measured in percentage points: PASS below +2.0 or if the price is missing, LEAN from +2.0 to below +4.5, STRONG LEAN from +4.5 to below +7.0, and PLAY at +7.0 or higher. Hypothetical lines receive no tier. Prices enter the edge check and tier, while forecasts and hit-probability ranks are independent of price.nrounded Over probability: PLAY at 60% or higher, STRONG LEAN from 55% to below 60%, LEAN above 50% and below 55%, and PASS at 50% or lower. Hypothetical lines receive no tier. Prices are optional metadata and never enter the forecast, ranking, or tier. These cutoffs are reporting conventions and have not been validated on a historical FanDuel quote sample.

## Over and Under price checks

The Over board and Under board report the simple baseline, matchup win probability, push probability, posted price, break-even, and each forecast's gap to break-even in percentage points. The input accepts optional `over_american` and `under_american` columns. A missing price leaves that side's gap blank. At whole-goal totals the price check compares win probabilities conditional on a decision because a push returns the stake. At a half-goal line the push probability is zero.

`BOTH CLEAR`, `ONE CLEARS`, and `NEITHER CLEARS` indicate how many forecasts exceed the posted break-even. Inspect the numeric gaps for thin margins. These flags do not impose a minimum gap, rate a ticket, or automatically select a parlay. Historical reports grade both sides using the recorded snapshot. Live FanDuel prices still need a supplied quote.
