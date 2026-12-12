"""Dated forward record for the V2.4 consensus rules introduced December 11."""
import csv
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
START = "2026-12-11"
FIRST_PUBLICATION = "2026-12-11-48888989206.csv"
TIERS = ("TOP PLAY", "PLAY")


def outcome(row, finals):
    total = finals.get(row["game_id"])
    if total is None:
        return "PENDING"
    return "HIT" if (total > float(row["line"])) == (row["side"] == "over") else "MISS"


def record(results):
    wins = results.count("HIT")
    losses = results.count("MISS")
    return f"{wins}–{losses}" if wins + losses else "—"


def publish_record(archive, folder, finals):
    days = {}
    parlays = {}
    sources = {}
    for source in sorted(archive.glob("*.csv")):
        if source.name < FIRST_PUBLICATION:
            continue
        snapshots = {}
        with source.open(newline="", encoding="utf-8") as stream:
            for game in csv.DictReader(stream):
                day = game["date"]
                if (day < START or game["version"] != "v2.4" or game["market"] != "fanduel_main"
                        or float(game["line"]) not in (5.5, 6.5)):
                    continue
                stamp = datetime.fromisoformat(game["forecast_at_utc"]).astimezone(EASTERN)
                if stamp.date().isoformat() != day or stamp >= datetime.fromisoformat(game["start_et"]):
                    continue
                if not all(game.get(f"{side}_three_way_win_probability") for side in ("over", "under")):
                    continue
                pair = [dict(game, side=side, tier=game[f"{side}_tier"],
                             consensus=float(game[f"{side}_three_way_win_probability"]))
                        for side in ("over", "under")]
                snapshots.setdefault(day, {})[game["game_id"]] = pair
        for day, games in snapshots.items():
            for game_id, pair in games.items():
                days.setdefault(day, {}).setdefault(game_id, pair)
            if day not in parlays:
                picks = [row for pair in games.values() for row in pair if row["tier"] in TIERS]
                picks.sort(key=lambda row: (-row["consensus"], int(row["game_id"])))
                if len(picks) >= 2:
                    parlays[day] = picks[:3]
                    sources[day] = source.name

    if not days:
        return
    folder.mkdir(parents=True, exist_ok=True)
    index = ["# NHL V2.4 · Live record", "",
             "Started December 11, 2026. Each game uses its first published, fully priced main line. "
             "The first qualifying published parlay per date is graded separately. "
             "Pending picks and passes are excluded from win rates.", "",
             "| Date (ET) | TOP PLAY | PLAY | All picks | Win rate | Parlay |",
             "|---|---:|---:|---:|---:|---|"]
    totals = {tier: [] for tier in TIERS}
    tickets = []

    def summary(label, by_tier, ticket):
        top, play = (by_tier[tier] for tier in TIERS)
        picks = top + play
        settled = picks.count("HIT") + picks.count("MISS")
        rate = f"{picks.count('HIT') / settled:.1%}" if settled else "—"
        index.append(f"| {label} | {record(top)} | {record(play)} | {record(picks)} | {rate} | {ticket} |")

    for day, games in sorted(days.items(), reverse=True):
        by_tier = {tier: [] for tier in TIERS}
        page = [f"# NHL V2.4 · {day}", "", "[Live record](README.md)", "",
                "| ET | Matchup | Projected | Side | FanDuel | Baseline | Model | Market | 3-Way | Tier | Goals | Result |",
                "|---|---|---:|---|---:|---:|---:|---:|---:|---|---:|---|"]
        for pair in sorted(games.values(), key=lambda pair: (pair[0]["start_et"], pair[0]["game_id"])):
            for row in pair:
                side = row["side"]
                result = outcome(row, finals)
                if row["tier"] in TIERS:
                    by_tier[row["tier"]].append(result)
                    totals[row["tier"]].append(result)
                start = datetime.fromisoformat(row["start_et"]).astimezone(EASTERN)
                cells = [start.strftime("%I:%M %p"), f"{row['away']} @ {row['home']}",
                         f"{float(row['projected_total']):.2f}", f"{side.title()} {row['line']}",
                         f"{int(row[side + '_american']):+d}", f"{float(row['baseline_p_' + side]):.2%}",
                         f"{float(row['p_' + side]):.2%}", f"{float(row[side + '_market_win_probability']):.2%}",
                         f"{row['consensus']:.2%}", row["tier"], str(finals.get(row["game_id"], "—")), result]
                page.append("| " + " | ".join(cells) + " |")
        ticket = "—"
        if day in parlays:
            legs = parlays[day]
            results = [outcome(row, finals) for row in legs]
            ticket = "MISS" if "MISS" in results else "PENDING" if "PENDING" in results else "HIT"
            tickets.append(ticket)
            page.extend(["", f"## Suggested parlay · {ticket}", ""])
            for row, result in zip(legs, results):
                page.append(f"- {row['away']} @ {row['home']} {row['side'].title()} {row['line']} · {result}")
            page.extend(["", f"[Published snapshot](../../archive/{sources[day]})"])
        summary(f"[{day}]({day}.md)", by_tier, ticket)
        (folder / f"{day}.md").write_text("\n".join(page) + "\n", encoding="utf-8")
    summary("**Total**", totals, record(tickets))
    (folder / "README.md").write_text("\n".join(index) + "\n", encoding="utf-8")


if __name__ == "__main__":
    with Path("tracking/paper_tracking.csv").open(newline="", encoding="utf-8") as stream:
        finals = {row["game_id"]: int(float(row["final_total"])) for row in csv.DictReader(stream)
                  if row["final_total"]}
    publish_record(Path("archive"), Path("tracking/v2.4"), finals)
