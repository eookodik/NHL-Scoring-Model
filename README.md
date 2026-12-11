# NHL Scoring Model

Python model for regular-season NHL game totals. It generates independent scoring forecasts, grades historical totals and archives daily forecasts before puck drop.

## Run on GitHub

Open **Actions → NHL Over Model → Run workflow**. Choose **backtest** for a historical report or **daily** for the upcoming slate and grades of archived forecasts. Dates are Eastern time. Backtest defaults to October 7, 2025 through yesterday. Daily defaults to today's remaining games. Download **nhl-over-reports** from the run summary. The scheduled workflow runs at noon and 6:40 p.m. Eastern. Main-branch daily forecasts with games are saved in `archive/` and graded on subsequent runs.

## Run locally

Install with `python -m pip install -r requirements.txt`. Run `python model.py backtest --start 2025-10-07 --end 2025-10-31` or `python model.py daily`. Reports include an Excel workbook and CSVs. Use separate output directories for separate runs. Source: NHL public web schedule endpoint. NHL can revise historical records. Backtests reconstruct pregame inputs from older game dates and do not have archival timestamps for source revisions.

## Model and validation

V2.4 uses the public MoneyPuck.com team game-by-game CSV (`situation=all`) and NHL API scores. Each team's current-season xGF and xGA per game are blended 70% with 30% NHL GF and GA per game. Venue-specific rates scale the scoring indexes to regulation goals inclusive of empty-net scoring. The full-game distribution adds one overtime/shootout settlement goal when the sampled regulation score is tied and zero otherwise. Historical team rates use completed games dated at least two days before puck drop.

When a team played a completed game yesterday, the opposing team's expected regulation scoring receives +0.20 goals. The report records both teams' back-to-back status and both adjustments.

Daily runs load MoneyPuck.com season teams and goalies files using pandas and filter to the all-situations rows. Daily team totals are accepted only when the completed-game count matches the NHL schedule. Other teams and historical replays use dated game-level inputs. The staged goalie choice uses games played, with time on ice as the tiebreaker, and selects the second goalie on a back-to-back when available. An explicit pregame NHL Gamecenter landing starter flag overrides the projection. Reported goalie status distinguishes projected and confirmed names. The goalie comparison applies a zero-GSAx prior of 30 hours (30 full games), multiplies the resulting GSAx/60 by 0.25, and caps each goalie at ±0.20 goals. The primary forecast, tiers and paper log use the no-goalie model. Historical replay excludes present-day goalie and season totals. Use the Actions `goalie-audit` mode or run `python model.py backtest --historical-goalies --start 2026-10-30 --end 2026-12-10`. The replay reads the actual starter ID from the completed NHL boxscore and builds a same-season GSAx/60 rating from MoneyPuck appearances dated strictly before the game. It compares the same games with and without that adjustment. Actual starter identity is retrospective and does not test the timing or accuracy of pregame confirmations.

Use `--scoring v1` for the legacy score-only comparator. When V2.4 has insufficient xG or league history, the daily report identifies the score-baseline fallback. The NHL and MoneyPuck can revise historical data.

## FanDuel quotes

The daily job retrieves both sides of FanDuel main totals from The Odds API. The run summary and log show the response headers for credits used, remaining and last request cost. Set the repository Actions secret `ODDS_API_KEY` under Settings → Secrets and variables → Actions. The request uses icehockey_nhl, regions=us, markets=totals, bookmakers=fanduel and American odds. Games join by team and start time. Quotes at or after puck drop are excluded. Missing keys or unavailable quotes leave the scoring forecast unpriced. The old manual CSV files remain historical references and are no longer read by the pipeline.

Daily rankings compare the strict probability of clearing each verified FanDuel main line across all games on the same date. Alternate and hypothetical thresholds are ranked within their own line groups. The report shows projected full-game goals minus the posted number. Quote tiers use the unrounded model probability minus break-even, measured in percentage points: PASS below +2.0 or if the price is missing, LEAN from +2.0 to below +4.5, STRONG LEAN from +4.5 to below +7.0, and PLAY at +7.0 or higher. Hypothetical lines receive no tier. Prices enter the edge check and tier, while forecasts and hit-probability ranks are independent of price.nrounded Over probability: PLAY at 60% or higher, STRONG LEAN from 55% to below 60%, LEAN above 50% and below 55%, and PASS at 50% or lower. Hypothetical lines receive no tier. Prices are optional metadata and never enter the forecast, ranking, or tier. These cutoffs are reporting conventions and have not been validated on a historical FanDuel quote sample.

## Over and Under price checks

The Over board and Under board report the simple baseline, matchup win probability, push probability, posted price, break-even, and each forecast's gap to break-even in percentage points. The live FanDuel snapshot supplies both prices. A missing quote leaves the forecast unpriced. At whole-goal totals the price check compares win probabilities conditional on a decision because a push returns the stake. At a half-goal line the push probability is zero.

`BOTH CLEAR`, `ONE CLEARS`, and `NEITHER CLEARS` indicate how many forecasts exceed the posted break-even. Inspect the numeric gaps for thin margins. These flags do not impose a minimum gap, rate a ticket, or automatically select a parlay. Historical archived forecasts retain their original quotes. The daily workflow commits a separate paper ledger in `tracking/paper_tracking.csv`, retaining each priced side, edge, tier and timestamp. It later grades the result against the exact quoted line using a flat-unit paper return. Morning and refresh snapshots are distinct observations, and no real bets are placed.

## V2.4 paired goalie audit

The October 30–December 10 replay matched all 592 NHL boxscore starter slots, with prior MoneyPuck data for 582. Both forecasts use the same 296 games, the same historical cutoff, and the same non-goalie inputs.

| Metric | No-goalie | Shrunk goalie |
|---|---:|---:|
| Total-goal MAE | 1.944942 | 1.945673 |
| Over 5.5 Brier | 0.240309 | 0.240852 |
| Over 6.5 Brier | 0.253128 | 0.253236 |

The shrunk version did not beat the baseline on any required metric. Its goals and side probabilities are retained in the reports for comparison, without setting the published tiers.
