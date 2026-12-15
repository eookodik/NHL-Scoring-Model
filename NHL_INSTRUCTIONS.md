# NHL V2.4 instructions

When the user types **NHL picks**, open this repository (`eookodik/NHL-Scoring-Model`), read this file, and read [today’s published picks and parlay](results/README.md) from the default branch. Check that the slate date matches today in `America/New_York`. Report the last-updated time, the full table with each matchup’s Over and Under together, the decisions, and the Suggested Daily Parlay. If the report is missing or dated earlier, say that today's report is unavailable. The lookup is read-only.

## Forecast and decision rules

- Use the frozen V2.4 no-goalie projection math, weights, and probability formulas. The 296-game replay benchmark is **1.945 goals MAE**. The goalie-adjusted forecast is a comparison.
- Grade FanDuel standard main game totals of **5.5 and 6.5**. Display each game’s Over and Under side together.
- `Market Win %` is the no-vig probability. Convert both American prices to implied probabilities, then divide each by their sum. `3-Way Win %` is the equal-weight average of the simple baseline, matchup model, and Market Win %.
- `TOP PLAY` requires all three signals strictly above 50% and an unrounded 3-Way Win % of at least **55.5%**.
- `PLAY` requires the same agreement and a 3-Way Win % of at least **54.0%** and below **55.5%**.
- `PASS` applies below 54.0% or when any signal is at or below 50% or unavailable.

## Publishing and parlay

The NHL Over Model GitHub Actions workflow runs at **10:30 a.m., noon, 6:00 p.m., and 6:30 p.m. Eastern**. Each daily run publishes that Eastern date’s full board to [results/README.md](results/README.md). The report includes the timestamp and the FanDuel prices fetched through The Odds API using the `ODDS_API_KEY` secret.

Select up to three `TOP PLAY` or `PLAY` legs from distinct matchups, ordered by highest 3-Way Win % first. Convert each posted leg price to decimal odds, multiply them, convert the result to American odds, and use the reciprocal of the decimal total as the implied win probability. These are calculated from the leg prices. FanDuel may display a different parlay price.

With fewer than two qualifying games, show this exact line.

> No parlay today — fewer than 2 qualifying plays.

## Results

For results, open the [V2.4 live record](tracking/v2.4/README.md) and the requested Eastern date. Show both sides of each game together with the original decision and HIT or MISS. Count only TOP PLAY and PLAY toward the official record. Track the first qualifying daily parlay separately. Use the first fully priced published board for each game starting December 11, 2026. Keep replay results and previous model versions separate. Give future rule changes their own dated records.


At or after the published start time, each game stays on the board with its last pregame projection, prices and decisions. The daily parlay and [aggregator feed](results/latest_picks.json) include upcoming TOP PLAY and PLAY sides only. The feed is an array ordered by descending consensus, with ISO 8601 Eastern timestamps, signed American prices, and percentages on a 0–100 scale. Consumers should check the Eastern date and require current time before start_time_et, including between refreshes. An empty array means no eligible picks.
