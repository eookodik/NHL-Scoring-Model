# NHL V2.5 instructions

When the user types **NHL picks**, open this repository (`eookodik/NHL-Scoring-Model`), read this file, and read [today’s published picks and parlay](results/README.md) from the default branch. Check that the slate date matches today in `America/New_York`. Report the last-updated time, the full table (including Away Proj Goals and Home Proj Goals) with each matchup’s Over and Under together, the decisions, confirmed goalie adjustments, and the Suggested Daily Parlay. If the report is missing or dated earlier, say that today's report is unavailable. The lookup is read-only.

## Forecast and decision rules

- Use the V2.5 primary from December 18, 2026: 50% score baseline, 30% recency-weighted 5v5 xGF/60, 10% MoneyPuck-defined 5v5 HDCF/60, and 10% PP%/PK% mismatch, with a 10-game half-life. Apply the capped season SV% and recent GSAx goalie adjustment to confirmed and expected starters. This blend and the new heuristics are unvalidated; the V2.4 replay benchmark does not apply.
- Grade FanDuel standard main game totals of **5.5, 6.0, and 6.5**. Display each game’s Over and Under side together.
- `Market Win %` is the no-vig probability. Convert both American prices to implied probabilities, then divide each by their sum. `3-Way Win %` is the equal-weight average of the simple baseline, matchup model, and Market Win %.
- Only **Over 5.5** (plus the qualifying Over 6.5 PLAY below) can qualify. All Unders and other totals are `PASS — NON_TARGET_TOTAL`.
- For non-heavy-favorite Over 5.5, both teams must project at least **2.65 regulation goals** before `TOP PLAY` or `PLAY`. `TOP PLAY` additionally requires all three signals strictly above 50% and an unrounded 3-Way Win % of at least **55.5%**.
- For Over 5.5, `PLAY` requires the same agreement and a 3-Way Win % of at least **53.0%** and below **55.5%**.
- Over 6.5 qualifies as `PLAY` only when priced -145 or better, all three signals are strictly above 50%, 3-Way Win % is at least **54.0%**, both teams project at least **2.95** goals, and either both project at least **3.00** goals or combined projected goals are at least **6.55**. All other Over 6.5 games are `PASS — NON_TARGET_TOTAL`.
- For Over 5.5, a FanDuel favorite priced **-190 or steeper** uses the heavy-favorite floor: block as `BLOCKED_HEAVY_FAV_TRAP` (`PASS`) when the underdog projects below **2.05** goals or the full-game projected total is below **6.05**. Such games that clear both floors are exempt from the standard per-team floor. Otherwise, both teams must project at least **2.65** goals; a lower projection blocks as `BLOCKED_ONE_SIDED_TOTAL`. Missing moneylines force `PASS — Favorite Trap Data Unavailable`.
- Goalie form uses official NHL started-game summaries for last-10-start SV%, joined to structured MoneyPuck GSAx/60. NHL starter flags take priority over Daily Faceoff confirmed or expected announcements; otherwise the starter is projected from rotation and B2B depth. If both confirmed starters rank top 10 in last-10-start GSAx/60 or have recent SV% of at least .920, scale -0.35 to -0.60 goals across the total. A confirmed backup, goalie at or below .895 recent SV%, or goalie with negative recent GSAx/60 facing a top-12 shots-per-game offense adds +0.30 to +0.50 to that offense. These replace the capped per-goalie adjustment for the affected sides. Projected goalies use zero adjustment. If both confirmed starters have season SV% at least **.912**, downgrade `TOP PLAY` to `PLAY` and `PLAY` to `PASS — Strong Confirmed Goalies`; this also blocks a qualifying Over 6.5.
- Only explicit NHL roster/game-center IR/OUT/DTD flags quantify key absences, using season TOI to identify top-6 forwards/top-4 defensemen. The public NHL JSON feeds do not guarantee injury coverage or pregame starter confirmations. Missing coverage is reported as unknown, never as a healthy roster. Compact table reasons explain goalie status, rest, and the exact play/pass driver; injury and fallback details remain in the diagnostics below the tables.
- `PASS` applies below the PLAY threshold or when any signal is at or below 50% or unavailable.
- A pregame main-total drop of at least 0.5 goals forces Over 5.5 to `PASS — Anti-Steam Drop`, independent of price. Once triggered from observed timestamped line history, the veto persists for that game.
- Missing secondary metrics use the score baseline, and projected or unavailable goalie components use zero adjustment. Goalie/secondary-metric fallback notes are informational, but missing trap data blocks Over 5.5. Missing prices or invalid signals still cannot qualify; never describe fallback coverage as the full blend.

## Publishing and parlay

The NHL Over Model GitHub Actions workflow runs at **1:30 p.m. and 4:30 p.m. Eastern**, with a **6:35 p.m.** late-scratch check. Each daily run publishes that Eastern date’s full board to [results/README.md](results/README.md). The report includes the timestamp and the FanDuel prices fetched through The Odds API using the `ODDS_API_KEY` secret.

Select up to three Over 5.5 or qualifying Over 6.5 `TOP PLAY` or `PLAY` legs from distinct matchups, ordered by highest 3-Way Win % first. Convert each posted leg price to decimal odds, multiply them, convert the result to American odds, and use the reciprocal of the decimal total as the implied win probability. These are calculated from the leg prices. FanDuel may display a different parlay price.

With fewer than two qualifying games, show this exact line.

> No parlay today — fewer than 2 qualifying plays.

## Results

For historical V2.4 results, open the [V2.4 live record](tracking/v2.4/README.md) and the requested Eastern date. Its first-publication rule and original decisions remain unchanged. V2.5 starts December 18, 2026; do not combine it into that record. The [performance report](results/NHL_PERFORMANCE.md) and detailed ledger combine versions using the final pregame decision, so label them accordingly. Keep replay results and previous model versions separate.


At or after the published start time, each game stays on the board with its last pregame projection, prices and decisions. The daily parlay and [aggregator feed](results/latest_picks.json) include upcoming TOP PLAY and PLAY sides only. The feed is an array ordered by descending consensus, with ISO 8601 Eastern timestamps, signed American prices, and percentages on a 0–100 scale. Consumers should check the Eastern date and require current time before start_time_et, including between refreshes. An empty array means no eligible picks.

The separate [full-slate export](results/daily_slate.json) contains Over and Under records for every evaluated game, including PASS and unpriced games. Its timestamps preserve original forecasts for locked games; it is not an upcoming-picks feed. See README.md for the schema and null-value conventions.
