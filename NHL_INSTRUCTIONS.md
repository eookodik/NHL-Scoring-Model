# NHL V2.5 instructions

When the user types **NHL picks**, open this repository (`eookodik/NHL-Scoring-Model`), read this file, and read [today’s published picks and parlay](results/README.md) from the default branch. Check that the slate date matches today in `America/New_York`. Report the last-updated time, the full table (including Away Proj Goals and Home Proj Goals) with each matchup’s Over and Under together, the decisions, and the Suggested Daily Parlay. If the report is missing or dated earlier, say that today's report is unavailable. The lookup is read-only.

## Forecast and decision rules

- Use the V2.5 primary from December 18, 2026: 50% score baseline, 30% recency-weighted 5v5 xGF/60, 10% MoneyPuck-defined 5v5 HDCF/60, and 10% PP%/PK% mismatch, with a 10-game half-life. Apply the capped GSAx adjustment only for NHL-confirmed starters. This starting blend is unvalidated; the V2.4 replay benchmark does not apply.
- Grade FanDuel standard main game totals of **5.5, 6.0, and 6.5**. Display each game’s Over and Under side together.
- `Market Win %` is the no-vig probability. Convert both American prices to implied probabilities, then divide each by their sum. `3-Way Win %` is the equal-weight average of the simple baseline, matchup model, and Market Win %.
- Only **Over 5.5** (plus the Over 6.5 STRONG LEAN below) can qualify. All Unders and other totals are `PASS — NON_TARGET_TOTAL`.
- For Over 5.5, `TOP PLAY` requires all three signals strictly above 50% and an unrounded 3-Way Win % of at least **55.5%**.
- For Over 5.5, `PLAY` requires the same agreement and a 3-Way Win % of at least **53.0%** and below **55.5%**.
- Over 6.5 qualifies as `STRONG LEAN` only when priced -145 or better, all three signals are strictly above 50%, 3-Way Win % is at least **54.0%**, and both teams project at least **3.00** goals (or combined projected goals are at least 6.50 against a confirmed goalie with GAA of at least 3.30, when GAA is available). All other Over 6.5 games are `PASS — NON_TARGET_TOTAL`. STRONG LEAN legs appear in the feed but not the parlay.
- `PASS` applies below the PLAY threshold or when any signal is at or below 50% or unavailable.
- A pregame main-total drop of at least 0.5 goals forces Over 5.5 to `PASS — Anti-Steam Drop`, independent of price. Once triggered from observed timestamped line history, the veto persists for that game.
- Missing secondary metrics use the score baseline, and unconfirmed/unrated goalies use zero GSAx adjustment. Informational fallback notes appear in the report footer without vetoing valid qualifying plays. Missing prices or invalid signals still cannot qualify; never describe fallback coverage as the full blend.

## Publishing and parlay

The NHL Over Model GitHub Actions workflow runs at **10:30 a.m., noon, 6:00 p.m., and 6:30 p.m. Eastern**. Each daily run publishes that Eastern date’s full board to [results/README.md](results/README.md). The report includes the timestamp and the FanDuel prices fetched through The Odds API using the `ODDS_API_KEY` secret.

Select up to three Over 5.5 `TOP PLAY` or `PLAY` legs from distinct matchups, ordered by highest 3-Way Win % first. Convert each posted leg price to decimal odds, multiply them, convert the result to American odds, and use the reciprocal of the decimal total as the implied win probability. These are calculated from the leg prices. FanDuel may display a different parlay price.

With fewer than two qualifying games, show this exact line.

> No parlay today — fewer than 2 qualifying plays.

## Results

For historical V2.4 results, open the [V2.4 live record](tracking/v2.4/README.md) and the requested Eastern date. Its first-publication rule and original decisions remain unchanged. V2.5 starts December 18, 2026; do not combine it into that record. The [performance report](results/NHL_PERFORMANCE.md) and detailed ledger combine versions using the final pregame decision, so label them accordingly. Keep replay results and previous model versions separate.


At or after the published start time, each game stays on the board with its last pregame projection, prices and decisions. The daily parlay and [aggregator feed](results/latest_picks.json) include upcoming TOP PLAY and PLAY sides only. The feed is an array ordered by descending consensus, with ISO 8601 Eastern timestamps, signed American prices, and percentages on a 0–100 scale. Consumers should check the Eastern date and require current time before start_time_et, including between refreshes. An empty array means no eligible picks.
