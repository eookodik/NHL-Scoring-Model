import csv
from datetime import date, datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import model
import nhl_automation
import nhl_inputs


def setUpModule():
    network = ExitStack()
    for target in ("urllib.request.urlopen", "model.urlopen", "nhl_inputs.urlopen", "nhl_automation.urlopen"):
        network.enter_context(patch(target, side_effect=AssertionError("Unit tests must not use the network")))
    unittest.addModuleCleanup(network.close)


class LiveFeedTests(unittest.TestCase):
    def roster(self, status=None):
        players = {i: {"id": i, "positionCode": "D" if i > 6 else "C"} for i in range(1, 11)}
        if status is not None:
            for player in players.values():
                player["injuryStatus"] = "HEALTHY"
            players[1]["injuryStatus"] = status
            players[7]["injuryStatus"] = "IR"
        stats = [{"playerId": i, "positionCode": p["positionCode"], "avgTimeOnIcePerGame": 1200 - i}
                 for i, p in players.items()]
        return players, stats

    def test_explicit_absences_and_unknown_coverage(self):
        absent = nhl_automation.skater_absences(self.roster("OUT"))
        self.assertEqual(absent["injury_status"], "READY")
        self.assertEqual(absent["missing_top6_forwards"], 1)
        self.assertEqual(absent["missing_top4_defensemen"], 1)
        self.assertAlmostEqual(absent["injury_attack_adjustment"], -.15)
        self.assertAlmostEqual(absent["injury_defense_adjustment"], .10)
        self.assertAlmostEqual(nhl_automation.skater_absences(self.roster("DTD"))["injury_attack_adjustment"], -.075)
        self.assertEqual(nhl_automation.skater_absences(self.roster())["injury_status"], "UNAVAILABLE")
        players, stats = self.roster()
        del players[1]
        missing = nhl_automation.skater_absences((players, stats))
        self.assertIsNone(missing["missing_top6_forwards"])
        partial = nhl_automation.skater_absences(self.roster(), [{"playerId": 1, "injuryStatus": "OUT"}])
        self.assertEqual(partial["injury_status"], "PARTIAL")
        self.assertEqual(partial["missing_top6_forwards"], 1)

    def test_structured_game_context_and_feed_failure(self):
        game = {"id": 2026020001, "gameState": "PRE", "awayTeam": {"id": 1, "abbrev": "LAK"},
                "homeTeam": {"id": 2, "abbrev": "NJD"}}
        payload = dict(game, rosters={"awayTeam": {"goalies": [{"playerId": 12, "starter": True}]}},
                       summary={"homeTeam": {"goalies": [{"playerId": 13, "starter": False}]}})
        with patch.object(nhl_automation, "request_json", return_value=payload):
            contexts = nhl_automation.live_game_context([game], {"LAK": self.roster("OUT")})
        self.assertEqual(contexts[game["id"]][0], {"awayTeam": 12})
        self.assertEqual(contexts[game["id"]][1]["away_missing_top6_forwards"], 1)
        with patch.object(nhl_automation, "request_json", side_effect=URLError("offline")), patch(
                "sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(nhl_automation.official_starters(game), {})
            self.assertEqual(nhl_automation.live_rosters([game]), {"LAK": None, "NJD": None})
            self.assertIn("unavailable", stderr.getvalue())
        with patch.object(nhl_automation, "urlopen", return_value=io.BytesIO(b"[]")):
            with self.assertRaisesRegex(ValueError, "JSON object"):
                nhl_automation.request_json("https://example.invalid")

    def test_morning_skate_matches_game_and_status_and_rejects_ambiguity(self):
        game = {"id": 2026020001, "date": "2026-12-18", "startTimeUTC": "2026-12-19T00:00:00Z",
                "awayTeam": {"id": 1, "abbrev": "LAK"}, "homeTeam": {"id": 2, "abbrev": "NJD"}}
        entry = {"dateGmt": "2026-12-19T00:00:00Z", "awayTeamAbbreviation": "LA",
                 "homeTeamAbbreviation": "NJ", "awayGoalieName": "Goalie One",
                 "awayNewsStrengthName": "Confirmed", "homeGoalieName": "Goalie Two",
                 "homeNewsStrengthName": "Likely"}
        def page(entries):
            data = {"props": {"pageProps": {"data": entries}}}
            return io.BytesIO(('<script id="__NEXT_DATA__" type="application/json">' +
                               json.dumps(data) + '</script>').encode())
        with patch.object(nhl_automation, "urlopen", return_value=page([entry])):
            found = nhl_automation.morning_skate_starters([game])
        self.assertEqual(found, {(game["id"], "awayTeam"): ("Goalie One", "DFO_CONFIRMED"),
                                 (game["id"], "homeTeam"): ("Goalie Two", "EXPECTED")})
        with patch.object(nhl_automation, "urlopen", return_value=page([entry, entry])):
            self.assertEqual(nhl_automation.morning_skate_starters([game]), {})
        with patch.object(nhl_automation, "urlopen", return_value=page([
                dict(entry, dateGmt="2026-12-18T12:00:00Z")])):
            self.assertEqual(nhl_automation.morning_skate_starters([game]), {})
        with patch.object(nhl_automation, "urlopen", return_value=page([
                dict(entry, awayNewsStrengthName="Unconfirmed", dateGmt="2026-12-19T00:00:00")])):
            found = nhl_automation.morning_skate_starters([game])
            self.assertNotIn((game["id"], "awayTeam"), found)
        with patch.object(nhl_automation, "urlopen", side_effect=URLError("offline")), patch(
                "sys.stderr", new_callable=io.StringIO) as stderr:
            self.assertEqual(nhl_automation.morning_skate_starters([game]), {})
            self.assertIn("unavailable", stderr.getvalue())

    def test_morning_precedence_rotation_and_expected_adjustment(self):
        import pandas as pd
        frame = pd.DataFrame([
            dict(team=team, playerId=player, name=name, xGoals=20., goals=18., ongoal=200.,
                 icetime=36000., games_played=games)
            for team, player, name, games in (("LAK", 1, "One", 20), ("LAK", 2, "Two", 10),
                                              ("NJD", 3, "Three", 20), ("NJD", 4, "Four", 10))])
        past = {"id": 2026020001, "date": "2026-12-17", "gameState": "FINAL",
                "startTimeUTC": "2026-12-17T23:00:00Z",
                "awayTeam": {"id": 1, "abbrev": "LAK"}, "homeTeam": {"id": 2, "abbrev": "NJD"}}
        game = {**past, "id": 2026020002, "date": "2026-12-18", "gameState": "FUT"}
        morning = {(game["id"], "awayTeam"): ("Two", "DFO_CONFIRMED"),
                   (game["id"], "homeTeam"): ("Four", "EXPECTED")}
        contexts = {game["id"]: ({"awayTeam": 1}, {})}
        profiles = {3: {"starts": 9, "last_start": ("2026-12-15", 10)},
                    4: {"starts": 3, "last_start": ("2026-12-17", 11)}}
        selected = nhl_automation.daily_goalies(frame, [past, game], [game], "2026-12-18",
                                                 contexts=contexts, profiles=profiles, morning=morning)
        self.assertEqual(selected[game["id"], "awayTeam"][:4:3], (1, "NHL_CONFIRMED"))
        expected = selected[game["id"], "homeTeam"]
        self.assertEqual(expected[:4:3], (4, "EXPECTED"))
        self.assertGreater(model.confirmed_goalie_adjustment(expected), 0)
        contexts = {game["id"]: ({}, {})}
        selected = nhl_automation.daily_goalies(frame, [past, game], [game], "2026-12-18",
                                                 contexts=contexts, profiles=profiles, morning=morning)
        self.assertEqual(selected[game["id"], "awayTeam"][:4:3], (2, "DFO_CONFIRMED"))
        self.assertGreater(model.confirmed_goalie_adjustment(selected[game["id"], "awayTeam"]), 0)
        selected = nhl_automation.daily_goalies(frame, [past, game], [game], "2026-12-18",
                                                 contexts=contexts, profiles=profiles)
        self.assertEqual(selected[game["id"], "homeTeam"][:4:3], (3, "PROJECTED_BACKUP"))
        self.assertEqual(model.confirmed_goalie_adjustment(selected[game["id"], "homeTeam"]), 0)

    def test_roster_fallback_and_unmatched_morning_name(self):
        import pandas as pd
        frame = pd.DataFrame(columns=["team", "playerId", "name", "xGoals", "goals", "icetime", "games_played"])
        game = {"id": 2026020001, "date": "2026-12-18", "gameState": "FUT",
                "startTimeUTC": "2026-12-18T23:00:00Z",
                "awayTeam": {"id": 1, "abbrev": "LAK"}, "homeTeam": {"id": 2, "abbrev": "NJD"}}
        roster = {1: {"positionCode": "G", "firstName": {"default": "First"},
                      "lastName": {"default": "Goalie"}}}
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            result = nhl_automation.daily_goalies(
                frame, [game], [game], game["date"], contexts={game["id"]: ({}, {})},
                rosters={"LAK": (roster, []), "NJD": (roster, [])},
                morning={(game["id"], "homeTeam"): ("Unknown Name", "EXPECTED")})
        self.assertEqual(result[game["id"], "awayTeam"][:4], (1, "First Goalie", None, "PROJECTED_STARTER"))
        self.assertEqual(result[game["id"], "homeTeam"][:4], (None, "Unknown Name", None, "EXPECTED"))
        self.assertIn("no unique statistics match", stderr.getvalue())

    def test_last_ten_starts_exclude_relief_today_and_join_gsax(self):
        rows = [{"gameId": 2026020000 + i, "gameDate": f"2026-12-{i + 1:02d}",
                 "goalieId": 12, "gamesStarted": 1, "shotsAgainst": 30, "saves": 28}
                for i in range(12)]
        rows.append(dict(rows[0], gameId=2026020099, gameDate="2026-12-12", gamesStarted=0, saves=0))
        data = {row["gameId"]: [(12, 3600., float(i))] for i, row in enumerate(rows[:12])}
        with patch.object(nhl_automation, "request_json", side_effect=[
                {"data": rows[:5], "total": len(rows)}, {"data": rows[5:], "total": len(rows)}]) as request:
            profiles = nhl_automation.live_goalie_profiles(2026, "2026-12-12", data)
        profile = profiles[12]
        self.assertEqual(profile["starts"], 10)
        self.assertAlmostEqual(profile["sv"], 28 / 30)
        self.assertEqual(profile["gsax"], sum(range(1, 11)))
        self.assertAlmostEqual(profile["gsax60"], sum(range(1, 11)) / 10)
        self.assertIsNone(profile["rank"])
        self.assertIn("start=5", request.call_args_list[1].args[0])
        del data[2026020001]
        with patch.object(nhl_automation, "request_json", return_value={"data": rows, "total": len(rows)}):
            self.assertIsNone(nhl_automation.live_goalie_profiles(2026, "2026-12-12", data)[12]["gsax60"])

    def test_shot_volume_rankings_not_expected_goals(self):
        rows = [{"teamId": i, "shotsForPerGame": 40 - i / 2} for i in range(32)]
        with patch.object(nhl_automation, "request_json", return_value={"data": rows, "total": 32}):
            self.assertEqual(nhl_automation.live_shot_offenses(2026, "2026-12-12"), set(range(12)))
        with patch.object(nhl_automation, "request_json", return_value={"data": [], "total": 32}), patch(
                "sys.stderr", new_callable=io.StringIO):
            self.assertEqual(nhl_automation.live_shot_offenses(2026, "2026-12-12"), set())

    def test_live_recent_sv_overrides_season_and_partial_confirmation(self):
        fields = {"away_goalie_status": "NHL_CONFIRMED", "home_goalie_status": "NHL_CONFIRMED",
                  "away_goalie_save_pct": .94, "home_goalie_save_pct": .94,
                  "away_goalie_last10_save_pct": .90, "home_goalie_last10_save_pct": .895}
        self.assertEqual(model.goalie_total_adjustment(fields, {"away": True}), (.30, 0., ("away",)))
        fields["away_goalie_status"] = "PROJECTED_STARTER"
        fields["home_goalie_last10_gsax60"] = -.1
        self.assertEqual(model.goalie_total_adjustment(fields, {"away": True}), (.50, 0., ("away",)))
        fields["home_goalie_last10_save_pct"] = None
        fields["home_goalie_last10_gsax60"] = None
        fields["home_goalie_is_backup"] = True
        self.assertEqual(model.goalie_total_adjustment(fields, {"away": True}), (.30, 0., ("away",)))

    def test_absences_adjust_forecast_before_guardrails(self):
        games, _ = UnderlyingMetricsTests().fixture()
        day = date.fromisoformat(games[-1]["date"])
        observed = datetime.combine(day, datetime.min.time(), timezone.utc)
        fields = {"away_injury_attack_adjustment": -.30, "home_injury_defense_adjustment": .10}
        base = model.forecast(games, day, day, {}, observed, ({}, {}, {}, {}, {}))[0]
        changed = model.forecast(games, day, day, {}, observed,
                                 ({}, {}, {}, {}, {}, {games[-1]["id"]: fields}))[0]
        self.assertAlmostEqual(changed["away_reg_goals"] - base["away_reg_goals"], -.20)
        self.assertEqual(changed["home_reg_goals"], base["home_reg_goals"])

    def test_recent_goalie_boost_replaces_default_adjustment(self):
        games, _ = UnderlyingMetricsTests().fixture()
        day = date.fromisoformat(games[-1]["date"])
        observed = datetime.combine(day, datetime.min.time(), timezone.utc)
        game_id = games[-1]["id"]
        base = model.forecast(games, day, day, {}, observed, ({}, {}, {}, {}, {}))[0]
        choices = {(game_id, "homeTeam"): (99, "Backup", .2, "NHL_CONFIRMED", True,
                                          .94, -2., 36000., 10, -.2, 20, .89)}
        row = model.forecast(games, day, day, {}, observed,
                             ({}, {}, choices, {}, {}, {game_id: {"away_top12_shot_offense": True}}))[0]
        self.assertAlmostEqual(row["away_reg_goals"] - base["away_reg_goals"], .55)
        self.assertAlmostEqual(row["goalie_total_adjustment"], .50)
        self.assertAlmostEqual(row["home_confirmed_goalie_adjustment"], -.50)
        self.assertEqual(row["home_goalie_last10_save_pct"], .89)
        # The extra .05 above is the existing B2B softening against a backup.

    def test_play_reason_covers_confirmed_backup_and_healthy_roster(self):
        row = AntiSteamTests().row(
            away_goalie_status="NHL_CONFIRMED", home_goalie_status="NHL_CONFIRMED",
            away_selected_goalie="Starter", home_selected_goalie="Backup", home_goalie_is_backup=True,
            away_goalie_last10_save_pct=.91, home_goalie_last10_save_pct=.89,
            away_goalie_last10_games=10, home_goalie_last10_games=10,
            away_back_to_back=False, home_back_to_back=False,
            away_injury_status="READY", home_injury_status="READY")
        model.add_market_checks(row)
        reason = model.reason_text(row, "over")
        self.assertIn("Confirmed Backup backup (0.890 SV%, last 10 starts)", reason)
        self.assertIn("no key top-6/top-4 injuries", reason)
        self.assertIn("Play: Two-sided 3.20/3.20 goals >= 2.65", reason)
        self.assertIn("rest: 1d+", reason)
        self.assertNotIn("[GOALIE_UNCONFIRMED]", reason)

    def test_complete_league_start_ranks(self):
        rows, data = [], {}
        for player in range(32):
            for index in range(10):
                game_id = 2026020000 + player * 10 + index
                rows.append({"gameId": game_id, "gameDate": f"2026-12-{index + 1:02d}",
                             "goalieId": player, "gamesStarted": 1, "shotsAgainst": 30, "saves": 27})
                data[game_id] = [(player, 3600., float(player))]
        with patch.object(nhl_automation, "request_json", return_value={"data": rows, "total": len(rows)}):
            profiles = nhl_automation.live_goalie_profiles(2026, "2026-12-12", data)
        self.assertEqual(profiles[31]["rank"], 1)
        self.assertEqual(profiles[22]["rank"], 10)
        self.assertEqual(profiles[21]["rank"], 11)

    def test_all_evaluated_games_export_and_locked_snapshots(self):
        now = datetime(2026, 12, 18, 22, 1, tzinfo=timezone.utc)
        row = AntiSteamTests().row(home_reg_goals=2.6499, away_back_to_back=False, home_back_to_back=True,
                                   away_goalie_status="DFO_CONFIRMED", home_goalie_status="EXPECTED")
        model.add_market_checks(row)
        unpriced = AntiSteamTests().row(game_id=2, away="MTL", market="hypothetical",
                                       over_american="", under_american="")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", [row, unpriced], now.date(), now, 2, path)
            feed = json.loads((path / "daily_slate.json").read_text())
            self.assertEqual(len(feed), 4)
            self.assertEqual(set(feed[0]), {"sport", "start_et", "matchup", "market", "main_line", "projection",
                                           "edge", "odds", "decision", "tier", "reason", "updated_at",
                                           "baseline_win_pct", "matchup_win_pct", "market_win_pct",
                                           "consensus_win_pct", "away_goalie_status", "home_goalie_status"})
            priced = next(item for item in feed if item["matchup"] == "LAK @ NJD" and item["market"] == "Over")
            self.assertEqual(priced["decision"], "PASS")
            self.assertEqual(priced["baseline_win_pct"], 70.)
            self.assertEqual(priced["matchup_win_pct"], 80.)
            self.assertAlmostEqual(priced["market_win_pct"], row["over_market_win_probability"] * 100, places=5)
            self.assertAlmostEqual(priced["consensus_win_pct"], row["over_three_way_win_probability"] * 100, places=5)
            self.assertEqual((priced["away_goalie_status"], priced["home_goalie_status"]), ("CONFIRMED", "EXPECTED"))
            under = next(item for item in feed if item["matchup"] == "LAK @ NJD" and item["market"] == "Under")
            self.assertEqual((under["baseline_win_pct"], under["matchup_win_pct"]), (30., 20.))
            self.assertIsNone(feed[0]["market_win_pct"])
            self.assertIsNone(feed[0]["consensus_win_pct"])
            self.assertIn("2.6499 goals < 2.65", priced["reason"])
            self.assertIn("Home B2B", priced["reason"])
            self.assertIn("injury coverage unavailable", priced["reason"])
            self.assertIsNone(feed[0]["main_line"])
            self.assertIsNone(feed[0]["odds"])
            page = (path / "README.md").read_text()
            self.assertIn("Base % | Match % | Mkt % | Win % | Decision | Reason |", page)
            model.publish_daily_picks(path / "README.md", [], now.date(), now + timedelta(hours=3), 0, path)
            locked = json.loads((path / "daily_slate.json").read_text())
            self.assertEqual(len(locked), 4)
            self.assertTrue(all(item["updated_at"] == row["forecast_at_utc"] for item in locked))
            self.assertEqual(locked[-1]["projection"], row["projected_total"])
            self.assertEqual(locked[-1]["consensus_win_pct"], priced["consensus_win_pct"]
                             if locked[-1]["market"] == "Over" else
                             round(row["under_three_way_win_probability"] * 100, 6))

    def test_quote_gap_does_not_replace_last_priced_snapshot_for_locking(self):
        now = datetime(2026, 12, 18, 22, 1, tzinfo=timezone.utc)
        row = AntiSteamTests().row()
        model.add_market_checks(row)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", [row], now.date(), now, 1, path)
            unpriced = dict(row, market="hypothetical", over_american="", under_american="")
            model.publish_daily_picks(path / "README.md", [unpriced], now.date(), now + timedelta(minutes=1), 1, path)
            self.assertEqual(json.loads((path / "latest_picks.json").read_text()), [])
            model.publish_daily_picks(path / "README.md", [], now.date(), now + timedelta(hours=3), 0, path)
            self.assertEqual(json.loads((path / "daily_slate.json").read_text())[0]["odds"], -150)


class BackToBackTests(unittest.TestCase):
    def test_split_blend_and_fatigue_for_both_sides(self):
        changes, fatigue = model.b2b_adjustments(
            True, True, [(4, 5)] * 4, [(2, 1)] * 4,
            [(3, 3)] * 10, [(3, 3)] * 10, False, True)
        self.assertAlmostEqual(fatigue[0], -.30)
        self.assertAlmostEqual(fatigue[1], -.25)
        self.assertAlmostEqual(changes[0], -.30 + .5 * .25 * (4 - 3) + .5 * .25 * (1 - 3))
        self.assertAlmostEqual(changes[1], -.25 + .5 * .25 * (2 - 3) + .5 * .25 * (5 - 3))
        self.assertEqual(model.b2b_adjustments(True, False, [], [], [], [], False, False),
                         ([-.4, 0.], [-.4, 0.]))
        self.assertAlmostEqual(model.b2b_adjustments(False, True, [], [], [], [], True, False)[1][1], -.2)

    def test_forecast_splits_are_seasonal_and_exclude_yesterday_results(self):
        games, _ = UnderlyingMetricsTests().fixture()
        target = games[-1]
        day = date.fromisoformat(target["date"])
        observed = datetime.combine(day, datetime.min.time(), timezone.utc)
        inputs = ({}, {}, {}, {}, {})
        row = model.forecast(games, day, day, {}, observed, inputs)[0]
        self.assertTrue(row["away_back_to_back"])
        self.assertTrue(row["home_back_to_back"])
        self.assertEqual(row["away_b2b_games"], 101)
        self.assertEqual(row["away_b2b_gf_per_game"], 3)
        self.assertEqual(row["away_b2b_ga_per_game"], 2)
        games[-2]["awayTeam"] = dict(games[-2]["awayTeam"], score=99)
        changed = model.forecast(games, day, day, {}, observed, inputs)[0]
        self.assertEqual(changed["away_b2b_gf_per_game"], 3)
        self.assertEqual(changed["projected_total"], row["projected_total"])

    def test_future_schedule_and_cancelled_games(self):
        games, _ = UnderlyingMetricsTests().fixture()
        prior = games[-1]
        target_day = date.fromisoformat(prior["date"]) + timedelta(days=1)
        target = {**prior, "id": prior["id"] + 1, "date": target_day.isoformat(),
                  "startTimeUTC": target_day.isoformat() + "T23:00:00+00:00"}
        games.append(target)
        as_of = datetime.combine(target_day - timedelta(days=1), datetime.min.time(), timezone.utc)
        row = model.forecast(games, target_day, target_day, {}, as_of, ({}, {}, {}, {}, {}))[0]
        self.assertTrue(row["away_back_to_back"])
        prior["gameScheduleState"] = "PPD"
        row = model.forecast(games, target_day, target_day, {}, as_of, ({}, {}, {}, {}, {}))[0]
        self.assertFalse(row["away_back_to_back"])
        self.assertEqual(model.rest_caution(row), "1d+")
        self.assertEqual(model.rest_caution({"away": "A", "home": "H",
                                            "away_back_to_back": True, "home_back_to_back": True}),
                         "A: Road B2B, H: Home B2B")
        self.assertEqual(model.rest_caution({"away": "A", "home": "H"}), "A: unknown, H: unknown")

    def test_fatigue_flows_into_over_decisions(self):
        games, _ = UnderlyingMetricsTests().fixture()
        day = date.fromisoformat(games[-1]["date"])
        observed = datetime.combine(day, datetime.min.time(), timezone.utc)
        def forecast():
            return {row["line"]: row for row in model.forecast(
                games, day, day, {}, observed, ({}, {}, {}, {}, {}))}
        tired = forecast()
        games[-2]["gameScheduleState"] = "PPD"
        rested = forecast()
        for line in (5.5, 6.5):
            self.assertLess(tired[line]["p_over"], rested[line]["p_over"])
            self.assertLess(tired[line]["away_reg_goals"], rested[line]["away_reg_goals"])
            self.assertLess(tired[line]["home_reg_goals"], rested[line]["home_reg_goals"])

    def test_daily_goalies_marks_confirmed_backup_and_future_b2b(self):
        import pandas as pd
        frame = pd.DataFrame([
            dict(team="LAK", playerId=1, name="Starter", xGoals=10., goals=10., icetime=36000., games_played=10),
            dict(team="LAK", playerId=2, name="Backup", xGoals=5., goals=5., icetime=18000., games_played=5),
        ])
        prior = {"id": 2026020001, "date": "2026-12-20", "gameState": "FUT",
                 "startTimeUTC": "2026-12-20T23:00:00Z",
                 "awayTeam": {"id": 1, "abbrev": "LAK"}, "homeTeam": {"id": 2, "abbrev": "NJD"}}
        game = {**prior, "id": 2026020002, "date": "2026-12-21"}
        selections = nhl_automation.daily_goalies(frame, [prior, game], [game], "2026-12-20")
        self.assertEqual(selections[game["id"], "awayTeam"][3:5], ("PROJECTED_BACKUP", True))
        with patch.object(nhl_automation, "official_starters", return_value={"awayTeam": 2}):
            selections = nhl_automation.daily_goalies(frame, [game], [game], "2026-12-21")
        self.assertEqual(selections[game["id"], "awayTeam"][3:5], ("NHL_CONFIRMED", True))

    def test_over_65_threshold_uses_adjusted_team_goals(self):
        games, _ = UnderlyingMetricsTests().fixture()
        for game in games:
            game["awayTeam"] = {**game["awayTeam"], "score": 4}
            game["homeTeam"] = {**game["homeTeam"], "score": 3}
        target = games[-1]
        day = date.fromisoformat(target["date"])
        observed = datetime.combine(day, datetime.min.time(), timezone.utc)
        choices = {(target["id"], "homeTeam"): (99, "Goalie", .15, "NHL_CONFIRMED", False,
                                                 .92, 0., 36000., 10)}
        def decision():
            rows = model.forecast(games, day, day, {}, observed, ({}, {}, choices, {}, {}))
            row = next(row for row in rows if row["line"] == 6.5)
            row.update(market="fanduel_main", over_american=-110, under_american=110)
            model.add_market_checks(row)
            return row
        tired = decision()
        games[-2]["gameScheduleState"] = "PPD"
        rested = decision()
        self.assertLess(tired["away_reg_goals"] + tired["home_reg_goals"], 6.55)
        self.assertEqual(tired["over_tier"], model.NON_TARGET_PASS)
        self.assertGreaterEqual(rested["away_reg_goals"] + rested["home_reg_goals"], 6.55)
        self.assertLess(rested["home_reg_goals"], 2.95)
        self.assertEqual(rested["over_tier"], model.NON_TARGET_PASS)


class AntiSteamTests(unittest.TestCase):
    def row(self, line=5.5, quoted="2026-12-18T22:00:00+00:00", **changes):
        return {
            "game_id": 2026020560, "date": "2026-12-18", "away": "LAK", "home": "NJD",
            "start_et": "2026-12-18T19:00:00-05:00", "forecast_at_utc": quoted,
            "line": line, "market": "fanduel_main", "quoted_at_utc": quoted, "quote_source": "test",
            "over_american": -150, "under_american": 130,
            "p_over": .8, "p_under": .2, "p_push": 0.,
            "baseline_p_over": .7, "baseline_p_under": .3, "baseline_p_push": 0.,
            "projected_total": 7., "away_reg_goals": 3.2, "home_reg_goals": 3.2,
            "away_moneyline": -120, "home_moneyline": 110,
            "away_bottom10_offense": False, "home_bottom10_offense": False, **changes,
        }

    def check(self, current, previous):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with (path / "earlier.csv").open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=previous[0])
                writer.writeheader()
                writer.writerows(previous)
            model.add_line_movement([current], path)
        model.add_market_checks(current)
        return current

    def test_half_goal_drops_veto_overs_regardless_of_price(self):
        for opening, closing in ((6.5, 6.), (6., 5.5), (6.5, 5.5)):
            for price in (-140, -150):
                with self.subTest(opening=opening, closing=closing, price=price):
                    row = self.check(self.row(closing, over_american=price),
                                     [self.row(opening, "2026-12-18T17:00:00+00:00")])
                    self.assertEqual(row["over_tier"],
                                     model.ANTI_STEAM_PASS if closing == 5.5 else model.NON_TARGET_PASS)
                    self.assertEqual(row["under_tier"], model.NON_TARGET_PASS)
                    self.assertEqual(row["pregame_peak_total"], opening)

    def test_no_drop_and_unavailable_history_do_not_veto(self):
        for earlier in (5.5, 5.75):
            row = self.check(self.row(), [self.row(earlier, "2026-12-18T17:00:00+00:00")])
            self.assertEqual(row["over_tier"], "TOP PLAY")
        with tempfile.TemporaryDirectory() as folder:
            row = self.row()
            model.add_line_movement([row], Path(folder))
        self.assertEqual(row["line_history_status"], "FIRST_OBSERVATION")
        self.assertFalse(row["anti_steam_drop"])

    def test_future_post_start_and_hypothetical_quotes_excluded(self):
        for previous in (
                self.row(6.5, "2026-12-18T23:00:00+00:00"),
                self.row(6.5, forecast_at_utc="2026-12-19T00:00:00+00:00"),
                self.row(6.5, "2026-12-18T17:00:00+00:00", market="hypothetical")):
            row = self.check(self.row(), [previous])
            self.assertFalse(row["anti_steam_drop"])

    def test_veto_survives_rebound_but_non_target_decisions_take_precedence(self):
        earlier = [self.row(6.5, "2026-12-18T17:00:00+00:00"),
                   self.row(6., "2026-12-18T20:00:00+00:00")]
        row = self.check(self.row(6.5, p_over=.2, p_under=.8, baseline_p_over=.3,
                                  baseline_p_under=.7, over_american=130, under_american=-150), earlier)
        self.assertTrue(row["anti_steam_drop"])
        self.assertEqual(row["over_tier"], model.NON_TARGET_PASS)
        self.assertEqual(row["under_tier"], model.NON_TARGET_PASS)

    def test_veto_propagates_to_published_feed_and_paper_log(self):
        import nhl_automation

        row = self.check(self.row(), [self.row(6., "2026-12-18T17:00:00+00:00")])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", [row], date(2026, 12, 18),
                                      datetime(2026, 12, 18, 22, 1, tzinfo=timezone.utc), 1, path)
            self.assertIn("Passed: Main total dropped at least 0.5 goals",
                          (path / "README.md").read_text())
            self.assertEqual(json.loads((path / "latest_picks.json").read_text()), [])
            nhl_automation.update_paper(path / "paper.csv", [row], {})
            with (path / "paper.csv").open() as stream:
                self.assertEqual(next(csv.DictReader(stream))["tier"], model.ANTI_STEAM_PASS)


class GuardrailTests(unittest.TestCase):
    def decision(self, **changes):
        row = AntiSteamTests().row(**changes)
        if ("projected_total" not in changes
                and isinstance(row["away_reg_goals"], (int, float))
                and isinstance(row["home_reg_goals"], (int, float))):
            row["projected_total"] = row["away_reg_goals"] + row["home_reg_goals"]
        model.add_market_checks(row)
        return row["over_tier"]

    def test_floor_is_per_team_and_uses_unrounded_adjusted_rates(self):
        self.assertEqual(self.decision(away_reg_goals=2.65), "TOP PLAY")
        self.assertEqual(self.decision(away_reg_goals=2.6499, home_reg_goals=4.5), model.TEAM_FLOOR_PASS)
        self.assertEqual(self.decision(away_reg_goals=None), model.TEAM_FLOOR_PASS)
        self.assertEqual(self.decision(line=6.5, over_american=-110, under_american=110,
                                       away_reg_goals=3.6, home_reg_goals=2.95), "PLAY")
        self.assertEqual(self.decision(line=6.5, over_american=-110, under_american=110,
                                       away_reg_goals=3.7, home_reg_goals=2.9499), model.NON_TARGET_PASS)

    def test_favorite_trap_and_missing_inputs(self):
        self.assertEqual(self.decision(away_moneyline=-190, home_reg_goals=2.49), model.FAVORITE_TRAP_PASS)
        self.assertEqual(self.decision(home_moneyline=-250, away_reg_goals=2.49), model.FAVORITE_TRAP_PASS)
        self.assertEqual(self.decision(away_moneyline=-189, home_reg_goals=2.49), model.TEAM_FLOOR_PASS)
        self.assertEqual(self.decision(away_moneyline=-190, away_reg_goals=4.00, home_reg_goals=2.05,
                                       projected_total=6.05), "TOP PLAY")
        self.assertEqual(self.decision(away_moneyline=-190, away_reg_goals=4.00, home_reg_goals=2.0499,
                                       projected_total=6.05),
                         model.FAVORITE_TRAP_PASS)
        self.assertEqual(self.decision(away_moneyline=-190, away_reg_goals=4.00, home_reg_goals=2.05,
                                       projected_total=6.0499),
                         model.FAVORITE_TRAP_PASS)
        self.assertEqual(self.decision(away_moneyline=-189, away_reg_goals=4.00, home_reg_goals=2.05),
                         model.TEAM_FLOOR_PASS)
        self.assertEqual(self.decision(away_moneyline=None), model.TRAP_DATA_PASS)
        self.assertEqual(self.decision(p_over=.4, away_reg_goals=1.92), model.TEAM_FLOOR_PASS)
        self.assertEqual(self.decision(p_over=.4, away_moneyline=-190, home_reg_goals=2.49), model.FAVORITE_TRAP_PASS)
        self.assertEqual(self.decision(away_moneyline=None, home_moneyline=-190, away_reg_goals=2.49),
                         model.FAVORITE_TRAP_PASS)

    def test_goalie_total_adjustment(self):
        confirmed = dict(away_goalie_status="NHL_CONFIRMED", home_goalie_status="NHL_CONFIRMED")
        elite = dict(confirmed, away_goalie_save_pct=.921, home_goalie_save_pct=.90,
                     home_goalie_gsax_rank=4)
        away, home, sides = model.goalie_total_adjustment(elite, {})
        self.assertAlmostEqual(away + home, -.35)
        self.assertEqual(sides, ("away", "home"))
        away, home, _ = model.goalie_total_adjustment(
            dict(elite, home_goalie_save_pct=.93, away_goalie_gsax_rank=1), {})
        self.assertAlmostEqual(away + home, -.60)
        weak = dict(confirmed, home_goalie_save_pct=.89, home_goalie_last10_gsax60=-.5,
                    away_goalie_save_pct=.905)
        self.assertEqual(model.goalie_total_adjustment(weak, {"away": True}), (.5, 0., ("away",)))
        self.assertEqual(model.goalie_total_adjustment(weak, {"home": True}), (0., 0., ()))
        self.assertEqual(model.goalie_total_adjustment(
            dict(weak, home_goalie_status="PROJECTED_STARTER"), {"away": True}), (0., 0., ()))

    def test_decision_tags(self):
        game = {"goalie_total_adjustment": -.45, "away_goalie_status": "NHL_CONFIRMED",
                "home_goalie_status": ""}
        self.assertEqual(model.decision_text(game, "over", model.TEAM_FLOOR_PASS),
                         f"{model.TEAM_FLOOR_PASS} [BLOCKED: One-Sided Total <2.65] [GOALIE ADJ: -0.45] [GOALIE_UNCONFIRMED]")

    def test_bottom_offense_uses_current_season_and_ties(self):
        histories = {(2026, i): [(i, 1)] * 5 for i in range(32)}
        histories[2026, 10] = [(9, 1)] * 5
        histories[2025, 50] = [(0, 0)] * 5
        self.assertEqual(model.bottom_offenses(histories, 2026), set(range(11)))
        del histories[2026, 31]
        self.assertIsNone(model.bottom_offenses(histories, 2026))

    def test_both_confirmed_goalies_downgrade_one_tier(self):
        goalies = dict(away_goalie_status="NHL_CONFIRMED", home_goalie_status="NHL_CONFIRMED",
                       away_goalie_save_pct=.912, home_goalie_save_pct=.912)
        self.assertEqual(self.decision(**goalies), "PLAY")
        self.assertEqual(self.decision(**goalies, p_over=.53, baseline_p_over=.55,
                                       over_american=-110, under_american=110), model.GOALIE_PASS)
        self.assertEqual(self.decision(**{**goalies, "home_goalie_status": "PROJECTED_STARTER"}), "TOP PLAY")
        self.assertEqual(self.decision(**{**goalies, "home_goalie_save_pct": .9119}), "TOP PLAY")
        self.assertEqual(self.decision(**goalies, line=6.5, over_american=-110, under_american=110,
                                       away_reg_goals=3.1, home_reg_goals=3.1), model.GOALIE_PASS)

    def test_recent_goalie_inputs_cutoff_and_capped_combination(self):
        games = [{"id": 2026020000 + n, "date": (date(2026, 12, 1) + timedelta(days=n)).isoformat(),
                  "startTimeUTC": (date(2026, 12, 1) + timedelta(days=n)).isoformat() + "T23:00:00Z",
                  "gameState": "FINAL"} for n in range(12)]
        data = {game["id"]: [(1, 3600., float(n))] for n, game in enumerate(games)}
        recent = nhl_automation.recent_goalie_games(games, data, "2026-12-12")
        self.assertEqual([g for g, _ in recent[2026, 1]], list(map(float, range(1, 11))))
        selection = (1, "Goalie", 0., "NHL_CONFIRMED", False, .92, 4., 36000., 10)
        self.assertAlmostEqual(model.confirmed_goalie_adjustment(selection), .175)
        self.assertEqual(model.confirmed_goalie_adjustment((*selection[:3], "PROJECTED_STARTER", *selection[4:])), 0.)
        self.assertEqual(model.confirmed_goalie_adjustment((*selection[:5], .98, *selection[6:])), .2)

    def test_confirmed_season_save_percentage_and_recent_appearances(self):
        import pandas as pd
        frame = pd.DataFrame([dict(team="LAK", playerId=1, name="Goalie", xGoals=20., goals=18.,
                                   ongoal=200., icetime=36000., games_played=10)])
        past = {"id": 2026020001, "date": "2026-12-17", "startTimeUTC": "2026-12-17T23:00:00Z",
                "gameState": "FINAL", "awayTeam": {"id": 1, "abbrev": "LAK"},
                "homeTeam": {"id": 2, "abbrev": "NJD"}}
        game = {**past, "id": 2026020002, "date": "2026-12-18",
                "startTimeUTC": "2026-12-18T23:00:00Z", "gameState": "FUT"}
        with patch.object(nhl_automation, "official_starters", return_value={"awayTeam": 1}):
            result = nhl_automation.daily_goalies(frame, [past, game], [game], "2026-12-18",
                                                   {past["id"]: [(1, 3600., 1.5)]})
        goalie = result[game["id"], "awayTeam"]
        self.assertAlmostEqual(goalie[5], .91)
        self.assertEqual(goalie[6:9], (1.5, 3600., 1))
        self.assertEqual(goalie[9], 1.5)
        self.assertGreater(model.confirmed_goalie_adjustment(goalie), 0.)

    def test_vetoed_picks_do_not_enter_published_feed(self):
        row = AntiSteamTests().row(away_moneyline=-190, home_reg_goals=2.4, projected_total=5.9)
        model.add_market_checks(row)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", [row], date(2026, 12, 18),
                                      datetime(2026, 12, 18, 22, 1, tzinfo=timezone.utc), 1, path)
            report = (path / "README.md").read_text()
            self.assertIn("Passed: Heavy-favorite trap", report)
            self.assertIn("2.05", report)
            self.assertIn("Goalie adjustments", report)
            self.assertIn("## Table 1: Over Totals", report)
            self.assertIn("## Table 2: Under Totals", report)
            self.assertEqual(report.count(
                "| Start ET | Matchup | Away | Home | Total | Pick / Odds | Base % | Match % | Mkt % | Win % | Decision | Reason |"
            ), 2)
            self.assertEqual(json.loads((path / "latest_picks.json").read_text()), [])

    def test_moneylines_match_by_team_and_reject_post_start_quotes(self):
        team = lambda ident, abbrev, name: {"id": ident, "abbrev": abbrev,
                                            "commonName": {"default": name}}
        game = {"id": 123, "gameState": "FUT", "startTimeUTC": "2026-12-18T23:00:00Z",
                "awayTeam": team(1, "LAK", "Kings"), "homeTeam": team(2, "NJD", "Devils")}
        event = {"away_team": "Los Angeles Kings", "home_team": "New Jersey Devils",
                 "commence_time": game["startTimeUTC"], "bookmakers": [{"key": "fanduel", "markets": [
                     {"key": "h2h", "last_update": "2026-12-18T20:00:00Z",
                      "outcomes": [{"name": "New Jersey Devils", "price": 160},
                                   {"name": "Los Angeles Kings", "price": -190}]}]}]}
        now = datetime(2026, 12, 18, 21, tzinfo=timezone.utc)
        quotes = nhl_automation.match_moneylines([event], [game], now)
        self.assertEqual(quotes["123"]["away_moneyline"], -190)
        event["bookmakers"][0]["markets"][0]["last_update"] = "2026-12-18T23:01:00Z"
        self.assertEqual(nhl_automation.match_moneylines([event], [game], now), {})


class UnderlyingMetricsTests(unittest.TestCase):
    def test_recency_weighting_uses_5v5_exposure_and_dated_pp_pk(self):
        old = (1, 2, 3, 4, 1800)
        recent = (3, 2, 5, 4, 3600)
        result = nhl_inputs.weighted_metrics([old, recent], {"pp_pct": .23, "pk_pct": .81})
        weight = 2 ** (-1 / 10)
        self.assertAlmostEqual(result["xgf60"], 3600 * (weight + 3) / (1800 * weight + 3600))
        self.assertAlmostEqual(result["hdcf60"], 3600 * (3 * weight + 5) / (1800 * weight + 3600))
        self.assertEqual(result["pp_pct"], .23)
        self.assertEqual(result["pk_pct"], .81)
        self.assertIsNone(nhl_inputs.weighted_metrics([old, recent], None))

    def test_each_metric_contributes_at_approved_weight(self):
        metrics = {"xgf60": 2., "xga60": 2., "hdcf60": 4., "hdca60": 4.,
                   "pp_pct": .2, "pk_pct": .8}
        base, _ = nhl_inputs.metric_scoring_rates((3., 3.), metrics, metrics, metrics, (3., 3.))
        self.assertAlmostEqual(base[0], 3.)
        for key, value, weight in (("xgf60", 4., .3), ("hdcf60", 8., .1), ("pp_pct", .4, .1)):
            with self.subTest(metric=key):
                changed, _ = nhl_inputs.metric_scoring_rates(
                    (3., 3.), dict(metrics, **{key: value}), metrics, metrics, (3., 3.))
                self.assertAlmostEqual(changed[0] - base[0], 3. * weight)
        changed, _ = nhl_inputs.metric_scoring_rates((5., 3.), metrics, metrics, metrics, (3., 3.))
        self.assertAlmostEqual(changed[0] - base[0], 1.)
        changed, _ = nhl_inputs.metric_scoring_rates(
            (3., 3.), metrics, dict(metrics, pk_pct=.6), metrics, (3., 3.))
        self.assertAlmostEqual(changed[0] - base[0], .3)

    def fixture(self):
        start = date(2026, 7, 1)
        games, metrics = [], {}
        for offset in range(104):
            day = start + timedelta(days=offset)
            game = {"id": 2026020000 + offset, "date": day.isoformat(),
                    "startTimeUTC": day.isoformat() + "T23:00:00+00:00",
                    "gameState": "FINAL", "gameOutcome": {"lastPeriodType": "REG"},
                    "awayTeam": {"id": 1, "abbrev": "LAK", "score": 3},
                    "homeTeam": {"id": 2, "abbrev": "NJD", "score": 2}}
            games.append(game)
            metrics[game["id"]] = {side: (2, 2, 4, 4, 3000) for side in (1, 2)}
        game = dict(games[-1], gameState="FUT")
        games[-1] = game
        return games, metrics

    def test_forecast_uses_metrics_and_announced_goalies_in_primary(self):
        games, metrics = self.fixture()
        target = games[-1]
        day = date.fromisoformat(target["date"])
        observed = datetime.combine(day, datetime.min.time(), timezone.utc)

        def forecast(status, data=metrics):
            choices = {(target["id"], "homeTeam"): (99, "Goalie", .15, status, False,
                                                     .92, 0., 36000., 10)}
            summaries = {(2026, (day - timedelta(days=2)).isoformat()):
                         {side: {"pp_pct": .25, "pk_pct": .75} for side in (1, 2)},
                         (2026, day.isoformat()):
                         {side: {"pp_pct": .99, "pk_pct": .01} for side in (1, 2)}}
            return model.forecast(games, day, day, {}, observed, ({}, {}, choices, data, summaries))[0]

        projected = forecast("PROJECTED_STARTER")
        confirmed = forecast("NHL_CONFIRMED")
        expected = forecast("EXPECTED")
        dfo_confirmed = forecast("DFO_CONFIRMED")
        self.assertEqual(confirmed["version"], "v2.5")
        self.assertEqual(confirmed["metrics_status"], "READY")
        self.assertAlmostEqual(projected["away_reg_goals"] - confirmed["away_reg_goals"], .15)
        self.assertEqual(projected["home_confirmed_goalie_adjustment"], 0.)
        self.assertAlmostEqual(confirmed["home_confirmed_goalie_adjustment"], .15)
        self.assertAlmostEqual(expected["away_reg_goals"], confirmed["away_reg_goals"])
        self.assertAlmostEqual(dfo_confirmed["away_reg_goals"], confirmed["away_reg_goals"])
        changed = dict(metrics)
        for game in games[-2:]:
            changed[game["id"]] = {side: (100, 100, 100, 100, 30) for side in (1, 2)}
        self.assertEqual(forecast("NHL_CONFIRMED", changed)["projected_total"], confirmed["projected_total"])
        self.assertEqual(confirmed["away_pp_pct"], .25)
        self.assertEqual(confirmed["away_pk_pct"], .75)

    def test_missing_secondary_metrics_use_baseline_without_veto(self):
        games, _ = self.fixture()
        target = games[-1]
        day = date.fromisoformat(target["date"])
        quoted = datetime.combine(day, datetime.min.time(), timezone.utc)
        quotes = {str(target["id"]): [(5.5, "fanduel_main", -150, quoted.isoformat(), "test", 130)]}
        rows = model.forecast(games, day, day, quotes, quoted + timedelta(minutes=1), ({}, {}, {}, {}, {}))
        row = next(r for r in rows if r["market"] == "fanduel_main")
        model.add_market_checks(row)
        self.assertEqual(row["metrics_status"], "INSUFFICIENT_PRIOR_METRICS")
        self.assertNotIn("Metrics Unavailable", row["over_tier"])
        self.assertNotIn("Metrics Unavailable", row["under_tier"])
        self.assertIn("AWAY_5V5_HISTORY_UNAVAILABLE", row["fallback_notes"])
        self.assertIn("HOME_PP_PK_UNAVAILABLE", row["fallback_notes"])
        self.assertIn("AWAY_GOALIE_PROJECTED_OR_UNAVAILABLE", row["fallback_notes"])
        self.assertEqual(row["away_confirmed_goalie_adjustment"], 0.)

    def test_fallback_qualifying_overs_populate_parlay_and_diagnostics(self):
        rows = []
        for game_id, away in ((1, "LAK"), (2, "MTL")):
            row = AntiSteamTests().row(
                game_id=game_id, away=away, version="v2.5", metrics_status="INSUFFICIENT_PRIOR_METRICS",
                over_american=-110, under_american=110, p_over=.53, p_under=.47,
                baseline_p_over=.55, baseline_p_under=.45,
                fallback_notes="AWAY_GOALIE_UNCONFIRMED; HOME_PP_PK_UNAVAILABLE")
            model.add_market_checks(row)
            self.assertEqual(row["over_tier"], "PLAY")
            self.assertLess(row["over_three_way_win_probability"], .54)
            rows.append(row)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", rows, date(2026, 12, 18),
                                      datetime(2026, 12, 18, 22, 1, tzinfo=timezone.utc), 2, path)
            report = (path / "README.md").read_text()
            self.assertIn("Estimated combined odds", report)
            self.assertIn("Fallback diagnostics", report)
            self.assertIn("AWAY_GOALIE_UNCONFIRMED", report)
            self.assertIn("HOME_PP_PK_UNAVAILABLE", report)
            self.assertEqual(len(json.loads((path / "latest_picks.json").read_text())), 2)

    def test_over_55_thresholds_and_invalid_signals(self):
        self.assertEqual(model.win_tier((.53, .53, .53), .53, model.OVER_55_MIN_WIN), "PLAY")
        self.assertEqual(model.win_tier((.53, .53, .53), .529999, model.OVER_55_MIN_WIN), "PASS")
        self.assertEqual(model.win_tier((.56, .56, .56), .554999, model.OVER_55_MIN_WIN), "PLAY")
        self.assertEqual(model.win_tier((.56, .56, .56), .555, model.OVER_55_MIN_WIN), "TOP PLAY")
        for target, expected in ((.5299, "PASS"), (.5301, "PLAY"),
                                 (.5549, "PLAY"), (.5551, "TOP PLAY")):
            market = model.implied_probability(-110)
            signal = (3 * target - market) / 2
            row = AntiSteamTests().row(
                version="v2.5", over_american=-110, under_american=110,
                p_over=signal, p_under=1 - signal, baseline_p_over=signal, baseline_p_under=1 - signal)
            model.add_market_checks(row)
            self.assertEqual(row["over_tier"], expected)
        self.assertEqual(model.win_tier((float("nan"), .6, .6), .6), "PASS")
        self.assertEqual(model.win_tier((.5, .6, .6), .56), "PASS")

    def test_non_target_totals_pass_even_with_strong_signals_or_missing_prices(self):
        for line in (5.5, 6., 6.5):
            for side in ("over", "under"):
                if line == 5.5 and side == "over":
                    continue
                for missing in (False, True):
                    with self.subTest(line=line, side=side, missing=missing):
                        row = AntiSteamTests().row(
                            version="v2.5", line=line,
                            p_over=.8 if side == "over" else .2,
                            p_under=.8 if side == "under" else .2,
                            baseline_p_over=.7 if side == "over" else .3,
                            baseline_p_under=.7 if side == "under" else .3,
                            over_american=(-150 if side == "over" else 130),
                            under_american=(-150 if side == "under" else 130))
                        if missing:
                            row[f"{side}_american"] = ""
                        model.add_market_checks(row)
                        self.assertEqual(row[f"{side}_tier"], model.NON_TARGET_PASS)

    def test_over_65_play_requires_two_sided_scoring_and_price(self):
        def check(**changes):
            values = dict(version="v2.5", line=6.5, over_american=-140, under_american=120,
                          p_over=.6, p_under=.4, baseline_p_over=.6, baseline_p_under=.4,
                          away_reg_goals=3.1, home_reg_goals=3.05)
            row = AntiSteamTests().row(**{**values, **changes})
            model.add_market_checks(row)
            return row["over_tier"]
        self.assertEqual(check(), "PLAY")
        self.assertEqual(check(home_reg_goals=2.9), model.NON_TARGET_PASS)
        self.assertEqual(check(over_american=-150), model.NON_TARGET_PASS)
        self.assertEqual(check(p_over=.5, baseline_p_over=.5), model.NON_TARGET_PASS)
        self.assertEqual(check(away_reg_goals=4.05, home_reg_goals=2.5), model.NON_TARGET_PASS)
        self.assertEqual(check(away_reg_goals=4.0, home_reg_goals=2.5), model.NON_TARGET_PASS)

    def test_team_goals_published_and_play_enters_feed(self):
        row = AntiSteamTests().row(
            version="v2.5", line=6.5, over_american=-140, under_american=120,
            p_over=.6, p_under=.4, baseline_p_over=.6, baseline_p_under=.4,
            away_reg_goals=3.1, home_reg_goals=3.05)
        model.add_market_checks(row)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", [row], date(2026, 12, 18),
                                      datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc), 1, path)
            page = (path / "README.md").read_text()
            self.assertIn(
                "| Start ET | Matchup | Away | Home | Total | Pick / Odds | Base % | Match % | Mkt % | Win % | Decision | Reason |",
                page)
            self.assertIn("| 3.10 | 3.05 | 7.00 |", page)
            self.assertIn("| 60.0% | 60.0% | 56.2% | 58.7% |", page)
            table_rows = [line for line in page.splitlines() if line.startswith("| ") and "Start ET" not in line]
            self.assertTrue(table_rows)
            self.assertTrue(all(len(line.split("|")) == 14 for line in table_rows))
            self.assertTrue(all("\n" not in line for line in table_rows))
            self.assertIn("Rest: Unknown", page)
            self.assertEqual(json.loads((path / "latest_picks.json").read_text())[0]["decision"],
                             "PLAY")

    def test_non_targets_cannot_enter_parlay_or_feed_even_with_stale_tiers(self):
        rows = []
        for game_id, line, side in ((1, 5.5, "under"), (2, 6.5, "over"),
                                    (3, 6.5, "under"), (4, 6., "over")):
            row = AntiSteamTests().row(game_id=game_id, away=f"T{game_id}", line=line)
            model.add_market_checks(row)
            row["over_tier"] = "PASS"
            row["under_tier"] = "PASS"
            row[f"{side}_tier"] = "TOP PLAY"
            row[f"{side}_three_way_win_probability"] = .7
            rows.append(row)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            model.publish_daily_picks(path / "README.md", rows, date(2026, 12, 18),
                                      datetime(2026, 12, 18, 22, 1, tzinfo=timezone.utc), 4, path)
            self.assertEqual(json.loads((path / "latest_picks.json").read_text()), [])
            self.assertIn("No parlay today — fewer than 2 qualifying plays.",
                          (path / "README.md").read_text())

    def test_missing_market_prices_cannot_qualify_despite_fallback(self):
        row = AntiSteamTests().row(version="v2.5", metrics_status="INSUFFICIENT_PRIOR_METRICS",
                                   under_american="")
        model.add_market_checks(row)
        self.assertEqual(row["over_tier"], "PASS")

    def test_fallback_does_not_override_anti_steam_or_invalid_probabilities(self):
        row = AntiSteamTests().row(version="v2.5", metrics_status="INSUFFICIENT_PRIOR_METRICS",
                                   anti_steam_drop=True)
        model.add_market_checks(row)
        self.assertEqual(row["over_tier"], model.ANTI_STEAM_PASS)
        for probability, push in ((float("nan"), 0.), (.9, 1.), (1.1, 0.)):
            row = AntiSteamTests().row(version="v2.5", p_over=probability, p_push=push)
            model.add_market_checks(row)
            self.assertEqual(row["over_tier"], "PASS")
            self.assertEqual(row["over_parlay_flag"], "PROBABILITY UNAVAILABLE")

    def test_underlying_games_keep_5v5_independent_of_summary_coverage(self):
        game = {"id": 1, "awayTeam": {"id": 10}, "homeTeam": {"id": 20}}
        five = {1: {"AWAY": (2, 3, 4, 5, 3000), "HOME": (3, 2, 5, 4, 3000)}}
        joined = nhl_inputs.underlying_games([game], five)
        self.assertEqual(joined[1][10], five[1]["AWAY"])
        self.assertEqual(joined[1][20], five[1]["HOME"])

    def test_powerplay_requests_each_season_with_regular_season_filter(self):
        games = {2025020001, 2026020001}
        cutoffs = [date(2025, 12, 16), date(2026, 12, 16)]
        responses = [{"data": [{"seasonId": season, "teamId": 10, "gamesPlayed": 30,
                               "powerPlayPct": .23, "penaltyKillPct": .81}], "total": 1}
                     for season in (20252026, 20262027)]
        with patch.object(nhl_inputs, "fetch", side_effect=[json.dumps(r).encode() for r in responses]) as fetch:
            result = nhl_inputs.load_powerplays(games, cutoffs)
        self.assertEqual(result, {(day.year, day.isoformat()): {10: {"pp_pct": .23, "pk_pct": .81}}
                                  for day in cutoffs})
        for call, season, cutoff in zip(fetch.call_args_list, ("20252026", "20262027"), cutoffs):
            url = urlparse(call.args[0])
            self.assertEqual(url.path, "/stats/rest/en/team/summary")
            self.assertEqual(parse_qs(url.query), {
                "cayenneExp": [f'seasonId={season} and gameTypeId=2 and gameDate<="{cutoff.isoformat()}"'],
            })

    def test_powerplay_errors_fall_back_without_partial_data(self):
        valid = json.dumps({"data": [{"seasonId": 20252026, "teamId": 10, "gamesPlayed": 30,
                                      "powerPlayPct": .2, "penaltyKillPct": .8}], "total": 1}).encode()
        failures = (HTTPError("https://example.invalid", 400, "Bad Request", {}, None),
                    URLError("unavailable"), b"invalid json",
                    json.dumps({"data": [], "total": 1}).encode())
        for failure in failures:
            with self.subTest(failure=failure), patch.object(
                    nhl_inputs, "fetch", side_effect=[valid, failure]), patch("sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(nhl_inputs.load_powerplays(
                    {2025020001, 2026020001}, [date(2025, 12, 16), date(2026, 12, 16)]), {})
                self.assertIn("baseline fallback", stderr.getvalue())

    def test_powerplay_summaries_keep_distinct_historical_cutoffs(self):
        days = [date(2026, 12, 15), date(2026, 12, 16)]
        responses = [{"data": [{"seasonId": 20262027, "teamId": 10, "gamesPlayed": 30,
                               "powerPlayPct": pp, "penaltyKillPct": .8}], "total": 1}
                     for pp in (.2, .3)]
        with patch.object(nhl_inputs, "fetch", side_effect=[json.dumps(r).encode() for r in responses]) as fetch:
            result = nhl_inputs.load_powerplays({2026020001}, [days[1], days[0], days[1]])
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result[2026, "2026-12-15"][10]["pp_pct"], .2)
        self.assertEqual(result[2026, "2026-12-16"][10]["pp_pct"], .3)

    def test_powerplay_summary_rejects_invalid_percentages(self):
        for pp, pk in ((23, .8), (.2, float("nan")), (-.1, .8), (.2, 1.1)):
            data = {"data": [{"seasonId": 20262027, "teamId": 10, "gamesPlayed": 30,
                              "powerPlayPct": pp, "penaltyKillPct": pk}], "total": 1}
            with self.subTest(pp=pp, pk=pk), patch.object(
                    nhl_inputs, "fetch", return_value=json.dumps(data).encode()), patch(
                    "sys.stderr", new_callable=io.StringIO) as stderr:
                self.assertEqual(nhl_inputs.load_powerplays({2026020001}, [date(2026, 12, 16)]), {})
                self.assertIn("Invalid NHL PP/PK percentages", stderr.getvalue())

    def test_team_feed_selects_5v5_counts_without_all_situations_contamination(self):
        data = """gameId,situation,home_or_away,xGoalsFor,xGoalsAgainst,highDangerShotsFor,highDangerShotsAgainst,iceTime
1,all,AWAY,4,3,10,9,3600
1,5on5,AWAY,2,1,6,5,2800
1,5on4,AWAY,2,2,4,4,800
2,5on5,HOME,9,9,9,9,2800
"""
        with patch.object(nhl_inputs, "urlopen", return_value=io.BytesIO(data.encode())):
            all_situations, five = nhl_inputs.load_team_data({1})
        self.assertEqual(all_situations[1]["AWAY"], (4, 3))
        self.assertEqual(five[1]["AWAY"], (2, 1, 6, 5, 2800))
        self.assertNotIn(2, five)


if __name__ == "__main__":
    unittest.main()
