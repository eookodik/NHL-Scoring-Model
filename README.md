# NHL Scoring Model

[Today's picks and parlay](results/README.md) · [Model rules](docs/RULES.md) · [NHL picks lookup](NHL_INSTRUCTIONS.md)

Python forecasts regular-season NHL totals, archives pregame decisions, and grades historical results. V3.0 is a new, unvalidated model; older results are not evidence of its performance.

## Run

Install with `python -m pip install -r requirements.txt`. Run `python model.py daily` for today's games and the next 72 hours, or `python model.py backtest --start 2025-10-07 --end 2025-10-31` for a historical report. Dates are Eastern. The daily job requires NHL and MoneyPuck feeds; set `ODDS_API_KEY` for FanDuel and DraftKings prices. Without prices, games remain visible as unpriced passes.

In GitHub Actions, choose **NHL Over Model → Run workflow** and select `daily`, `backtest`, or `goalie-audit`. Scheduled runs occur at 1:30, 4:30, and 6:35 p.m. Eastern. Reports are uploaded as **nhl-over-reports**. Main-branch runs archive forecasts and publish the slate. After publication the workflow triggers Cross-Sport-Parlay-Builder when a suitably scoped `GH_PAT` secret is configured.

`results/daily_slate.json` contains both evaluated sides of each game, including passes and unpriced games. `results/history_log.csv` appends distinct forecast snapshots, and `results/latest_picks.json` contains eligible upcoming plays. Locked games retain their latest pregame snapshot. See [model rules](docs/RULES.md) for field meanings and limitations.

The [performance report](results/NHL_PERFORMANCE.md) and [settled ledger](data/nhl_settled_log.csv) are rebuilt by `python grade_nhl.py`; this needs full Git history and ESPN network access. The slate scorecard combines the graded paper log and settled ledger, using the last graded pregame decision per date, matchup, and side across model versions.

## Historical V2.4 goalie audit

The October 30–December 10 replay matched 592 starter slots in 296 games. Prior MoneyPuck data was available for 582 slots. The shrunk-goalie comparator did not improve total-goal MAE (1.945673 versus 1.944942), Over 5.5 Brier score (0.240852 versus 0.240309), or Over 6.5 Brier score (0.253236 versus 0.253128). These findings do not validate V3.0.
