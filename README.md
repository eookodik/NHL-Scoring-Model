# NHL Scoring Model

[Today’s picks and parlay](results/README.md) · [NHL V2.4 instructions](NHL_INSTRUCTIONS.md)

Python model for regular-season NHL game totals. It generates independent scoring forecasts, grades historical totals and archives daily forecasts before puck drop.

## Run on GitHub

Open **Actions → NHL Over Model → Run workflow**. Choose **backtest** for a historical report or **daily** for the upcoming slate and grades of archived forecasts. Dates are Eastern time. Backtest defaults to October 7, 2025 through yesterday. Daily defaults to today's remaining games. Download **nhl-over-reports** from the run summary. The scheduled workflow runs at 10:43 a.m., 12:13 p.m., 6:13 p.m., and 6:43 p.m. Eastern. Main-branch daily forecasts with games are saved in `archive/` and graded on subsequent runs.

After a successful main-branch daily publication, the workflow sends a `model-updated` repository dispatch to Cross-Sport-Parlay-Builder. Configure the `GH_PAT` Actions secret with access to that repository and permission to dispatch workflows (Contents: read and write for a fine-grained token). The default `GITHUB_TOKEN` is scoped to this repository; if the available token cannot access the builder, the workflow warns and continues.

## Run locally

Install with `python -m pip install -r requirements.txt`. Run `python model.py backtest --start 2025-10-07 --end 2025-10-31` or `python model.py daily`. Reports include an Excel workbook and CSVs. Use separate output directories for separate runs. Source: NHL public web schedule endpoint. NHL can revise historical records. Backtests reconstruct pregame inputs from older game dates and do not have archival timestamps for source revisions.

## Performance grading

The [performance report](results/NHL_PERFORMANCE.md) and [settled ledger](data/nhl_settled_log.csv) are rebuilt daily at 8:20 a.m. Eastern and after successful main-branch NHL Over Model runs, or manually with `python grade_nhl.py`. Full Git history and network access to ESPN are required. The latest pregame decision for each date and matchup supersedes earlier decisions, including when it changes to PASS; hypothetical lines are excluded. The ledger includes pending games and combines model versions, unlike the separate first-publication V2.4 live record. The V2.5 section lists graded picks with away–home final scores, including completed games today. Win rates exclude pushes and pending games; the seven-day period ends yesterday, and the season begins July 1.

## Model and validation

V2.5 is the primary scoring model from December 18, 2026. Its initial, **unvalidated** blend is 50% smoothed score baseline, 30% recency-weighted 5v5 xGF/60 matchup scoring, 10% 5v5 HDCF/60 matchup scoring, and 10% PP% versus opponent PK% matchup scoring. Recency weights halve every 10 team games; 5v5 rates divide weighted counts by weighted ice time. MoneyPuck's `5on5` game rows provide xGF, xGA, and high-danger attempts (its definition: unblocked attempts with at least 20% expected scoring probability, not Natural Stat Trick's HDCF). The NHL `team/summary` endpoint supplies season-to-date `powerPlayPct` and `penaltyKillPct` directly, using a season/regular-season filter and a `gameDate` cutoff at least two days before each forecast. Daily forecasts and backtests use these dated summaries, never today's full-season percentages for a historical date. Each matchup component scales league venue scoring by the team's attack and opponent's defense relative to league team averages. Summary responses do not provide opportunity counts, so the special-teams component uses PP/PK percentages without opportunity-frequency scaling. Missing secondary team/league metrics use the score baseline without vetoing valid qualifying signals. Forecast exports and the published report footer identify missing 5v5 history, PP/PK summaries, league metrics, and unconfirmed or unrated goalies. Unconfirmed/unrated goalies use a league-average zero GSAx adjustment; fallback coverage is not presented as the full blend.

Only NHL-confirmed starters adjust the V2.5 primary. The unvalidated adjustment subtracted from the opponent's expectation is `0.25 × 30 × (season SV% − .900) + 0.25 × recent GSAx / (recent hours + 30)`, capped to ±0.20 goals. SV% is MoneyPuck saves divided by shots on goal; recent GSAx uses up to 10 same-season appearances before the current date. Missing components contribute zero, and projected goalies contribute no primary adjustment. If both confirmed starters have SV% at least .912, qualifying Overs are downgraded one tier: TOP PLAY to PLAY, PLAY to PASS. Projected goalies also inform the separate B2B fatigue softening described below. Exports and the published board show goalie inputs and applied adjustments. The single OT/shootout settlement goal is retained. Historical archives and published probabilities are not recomputed.

The previous V2.4 model used all-situations MoneyPuck xG (70%) and NHL goals (30%). Its historical audit below is not validation of V2.5.

For each team on a back-to-back (zero days off), the model computes its actual current-season B2B goals for and against per game, including overtime and shootout settlement goals. Samples and season averages include only completed games through the same two-day ratings cutoff as the other scoring inputs. Each B2B split's difference from that team's overall season average is shrunk by `B2B games / (B2B games + 12)`; half of the shrunk GF difference adjusts its own scoring rate and half of the GA difference adjusts the opponent's rate. With no sample, the split contribution is zero. The tired team's attack also receives a -0.40 road or -0.25 home fatigue adjustment, softened by 0.05 each if its B2B GF/G is at least 3.10 or its opponent's projected or confirmed goalie is identified as a backup. This heuristic is unvalidated and applied before probabilities and thresholds, alongside the separate confirmed-goalie GSAx adjustment.

The schedule marks prior completed games, live games today, and future scheduled games when assessing the following day; postponed/cancelled games do not count. Backup identification uses MoneyPuck's team depth ranking, not a confirmed goalie's GSAx. Exports include B2B sample sizes, splits, fatigue and net adjustments; the published board shows `Rest / Caution` for both sides, with unknown for old snapshots missing rest fields.

Daily goalie selections use MoneyPuck season goalie files. The staged goalie choice uses games played, with time on ice as the tiebreaker, and selects the second goalie on a back-to-back when available. An explicit pregame NHL Gamecenter landing starter flag overrides the projection. Reported goalie status distinguishes projected and confirmed names. Historical replay excludes present-day goalie and season totals. Use the Actions `goalie-audit` mode or run `python model.py backtest --historical-goalies --start 2026-10-30 --end 2026-12-10`. The replay reads the actual starter ID from the completed NHL boxscore and builds a same-season GSAx/60 rating from MoneyPuck appearances dated strictly before the game. It compares the same games with and without that adjustment. Actual starter identity is retrospective and never treated as a pregame confirmation in the primary.

Use `--scoring v1` for the legacy score-only comparator. V2.5 identifies secondary-metric score-baseline fallbacks without blocking valid qualifying plays. The minimum league scoring history remains required to generate forecasts. The NHL and MoneyPuck can revise historical data.

## FanDuel quotes

The daily job retrieves FanDuel main totals and h2h moneylines from The Odds API. The run summary and log show the response headers for credits used, remaining and last request cost; requesting two markets can increase API credit usage. Set the repository Actions secret `ODDS_API_KEY` under Settings → Secrets and variables → Actions. Games join by team and start time. Quotes at or after puck drop are excluded. Missing keys or unavailable quotes leave the scoring forecast unpriced. The old manual CSV files remain historical references and are no longer read by the pipeline.

## FanDuel main-line board

The Main line board combines Over and Under sides for posted FanDuel main totals of 5.5, 6.0, and 6.5 and sorts them by 3-Way Win %. The Over board and Under board show the same rankings for each side. Market Win % is each side's raw implied probability divided by the sum of the two implied probabilities. The 3-Way Win % is the equal-weight average of the simple baseline, primary matchup forecast, and Market Win %. Both FanDuel prices are required for a three-way score.

**Anti-Steam Guardrail:** any observed pregame main-total drop of at least 0.5 goals vetoes Over 5.5 as `PASS — Anti-Steam Drop`, regardless of price (including -145 or shorter). Timestamped archives and existing historical quotes supply the observed open/afternoon reference; hypothetical, future, and post-puck-drop snapshots are excluded. Once triggered, the veto remains for that game even after a rebound. The forecast, paper log, published board, parlay, and JSON feed use the vetoed decision. Exports distinguish a first observation from actual line history; no claim is made to an unseen sportsbook opening line.

Over 5.5 can qualify when both teams project at least 2.65 regulation goals and each signal is finite and strictly above 50%: apply `TOP PLAY` at a 3-Way Win % of at least 55.5%, and `PLAY` from 53.0% up to 55.5%. A -190 or steeper FanDuel favorite against a bottom-10 current-season goals-per-game offense forces PASS. Rankings include ties at tenth, use completed games through the two-day ratings cutoff, and require at least five games for each of 32 teams. Missing moneylines or rankings force PASS; old replay quotes lacking moneylines cannot qualify. Over 6.5 can qualify as `PLAY` with a 3-Way Win % of at least 54%, a price of -145 or better, at least 2.95 goals for each team, and either both teams projected for at least 3.0 or a combined projection of at least 6.55. All Unders and other main totals are `PASS — NON_TARGET_TOTAL`. Thresholds use full precision. Break-even, edge, and price-check flags remain reference columns.

The replay joins completed games to the latest recorded pregame FanDuel main quote per game using the forecast archives and existing historical quotes. `--historical-quotes` can point to a different timestamped FanDuel CSV in the same format. The Three way replay sheet reports coverage and cumulative counts, wins, losses, and win rates at 54.0% and 55.5%. A blank win rate means there were no qualifying games. The daily paper ledger keeps each priced side and grades it against the original quote.

## V2.4 paired goalie audit

The October 30–December 10 replay matched all 592 NHL boxscore starter slots, with prior MoneyPuck data for 582. Both forecasts use the same 296 games, the same historical cutoff, and the same non-goalie inputs.

| Metric | No-goalie | Shrunk goalie |
|---|---:|---:|
| Total-goal MAE | 1.944942 | 1.945673 |
| Over 5.5 Brier | 0.240309 | 0.240852 |
| Over 6.5 Brier | 0.253128 | 0.253236 |

The shrunk version did not beat the baseline on any required metric. Its goals and side probabilities are retained in the reports for comparison, without setting the published tiers.


At or after the published start time, each game stays on the board with its last pregame projection, prices and decisions. The daily parlay and [aggregator feed](results/latest_picks.json) include upcoming TOP PLAY and PLAY sides only. The feed is an array ordered by descending consensus, with ISO 8601 Eastern timestamps, signed American prices, and percentages on a 0–100 scale. Consumers should check the Eastern date and require current time before start_time_et, including between refreshes. An empty array means no eligible picks.
