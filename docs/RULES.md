# NHL V3.0 model rules

V3.0 is an unvalidated heuristic, not a guarantee or a calibrated probability. Only postponed and cancelled games are excluded by schedule status. Missing prices or probabilities produce an unpriced `PASS`, not a hockey-factor veto.

## Scoring and probabilities

Per-team all-situations scoring and expected scoring are blended 30% goals and 70% xG. The matchup combines the full-season, last-10, and last-5 rates at 45%, 35%, and 20%. The season component incorporates exposure-weighted 5v5 goals and xG relative to league attack and defense. NHL season PP% versus opponent PK% contributes relative to the league mismatch, scaled by the opponent's penalty minutes per 60. MoneyPuck all-situations `penalityMinutesFor` and ice time supply that rate where available. Prior NHL results and team statistics use a two-day cutoff; absent xG uses goals for the missing game, with fallback notes.

Starting goalies resolve from NHL Gamecenter confirmations, then Daily Faceoff confirmations or expectations, then a depth/rotation projection. Confirmed, expected, and projected starters all use the same continuous opponent-goals adjustment. The amount subtracted from the opponent is `20 × (SV% − .905) + 0.15 × GSAx/60`, capped to ±0.8 goals; last-ten-start SV% is preferred to season SV%. Missing components contribute zero and are flagged as unavailable. Public injury feeds are incomplete: explicit IR/OUT/DTD flags only reduce the affected team's attack by 0.18/0.18/0.12 goals per top-six forward or defenseman with at least 19 minutes of season TOI. Roster omissions are not treated as injuries.

Zero rest is determined from the schedule, excluding postponed/cancelled games. A road back-to-back subtracts 0.25 from that team's attack and adds 0.20 to its opponent; a home back-to-back subtracts 0.12 from that team's attack.

Adjusted team lambdas are bounded below at 0.2 for numerical stability; this does not veto a game. Regulation goals use a shared-component bivariate Poisson distribution: each marginal expectation is the adjusted team lambda, with shared rate `min(0.10, lambda_away/2, lambda_home/2)`. The shared rate is a fixed, uncalibrated assumption. The matrix sums Poisson probabilities to numerical tail tolerance `1e-14`; a regulation tie adds one overtime/shootout settlement goal. Matchup probabilities for Over 5.5, Over 6.5 and Under 6.5 are exported even when a different main line is offered.

## Prices and decisions

The Odds API request is restricted to `fanduel,draftkings` in the US. The latest valid pregame two-sided quote is selected from FanDuel when available, otherwise DraftKings; prices from different books are never combined. Both sides of the selected main line are evaluated. The baseline uses league venue scoring; matchup uses the adjusted bivariate model; market probability is the selected book's two-sided no-vig probability. Win % is the equal-weight mean of baseline, matchup, and market probabilities. For integer lines the first two are conditional on no push.

Edge is Win % minus the selected side's raw implied probability. `TOP PRIORITY` requires edge at least 4.5 percentage points and Win % at least 56%; `STRONG LEAN` requires at least 2.5 points and 54%; otherwise the side is `PASS`. The calculations use unrounded values. There are no team-goal, moneyline, goalie-status, line-movement, or Over/Under vetoes.

## Slate, records, and fallbacks

The report separates today's Eastern-date games from later games within 72 hours. Its scorecard combines the graded paper tracking and settled ledger, deduplicates the latest pregame decision per date, matchup, and side, includes earlier model versions, and excludes pending results from win rates. The parlay chooses at most three upcoming qualifying sides from different games.

`daily_slate.json` has two records per evaluated game. `main_line`, `odds`, `bookmaker`, edge, and market/consensus probabilities are null when unavailable; hypothetical 5.5 probabilities are still displayed. Percentages use the 0–100 scale and edge is in percentage points. `history_log.csv` appends unique game/side/forecast-timestamp snapshots, including passes and unpriced records. `latest_picks.json` contains qualifying future sides, signed `odds`, `bookmaker`, and the legacy `fanduel_odds` field, which is null for DraftKings. Locked games retain their last pregame snapshot.

The NHL, MoneyPuck, and Odds API feeds can fail or revise data. Missing data are fallback estimates, not evidence that a team is healthy or that a goalie is confirmed. Historical replay uses dated inputs; retrospective boxscore starter identities are not pregame confirmations. The prior V2.4 goalie audit and historical scorecard are not validation of V3.0.
