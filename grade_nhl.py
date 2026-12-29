"""Rebuild the NHL picks ledger and grade it against ESPN final scores."""

import csv
import json
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
EASTERN = ZoneInfo("America/New_York")
TIERS = ("TOP PRIORITY", "TOP PLAY", "PLAY", "STRONG LEAN", "LEAN")
ALIASES = {"LA": "LAK", "NJ": "NJD", "SJ": "SJS", "TB": "TBL",
           "UTAH": "UTA", "UTAH HC": "UTA", "WSH": "WSH"}
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard"


def team(value):
    value = value.strip().upper()
    return ALIASES.get(value, value)


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError(f"Missing timezone: {value}")
    return result


@dataclass(frozen=True)
class Board:
    day: date
    away: str
    home: str
    start: datetime
    observed: datetime
    line: Decimal
    decisions: tuple
    source: str
    version: str = ""

    @property
    def key(self):
        return self.day, self.away, self.home


def archive_boards(folder):
    for path in sorted(folder.glob("*.csv")):
        with path.open(newline="", encoding="utf-8-sig") as stream:
            for row in csv.DictReader(stream):
                if row.get("market") not in {"fanduel_main", "draftkings_main"}:
                    continue
                over, under = row.get("over_tier", ""), row.get("under_tier", "")
                # Early archives had one tier, always for the Over.
                if not over and not under:
                    over = row.get("tier", "")
                if not over and not under:
                    continue
                start = timestamp(row["start_et"])
                observed = timestamp(row["forecast_at_utc"])
                if observed >= start:
                    continue
                if row.get("quoted_at_utc") and timestamp(row["quoted_at_utc"]) >= start:
                    continue
                yield Board(start.astimezone(EASTERN).date(), team(row["away"]),
                            team(row["home"]), start, observed, Decimal(row["line"]),
                            (over, under), str(path.relative_to(ROOT)), row.get("version", "").lower())


def report_boards(text, source):
    heading = re.search(r"^# .*?(\d{4}-\d{2}-\d{2})\s*$", text, re.MULTILINE)
    updated = re.search(r"Last updated \*\*(\d{4}-\d{2}-\d{2} \d{1,2}:\d{2} [AP]M) (?:EST|EDT)\*\*", text)
    if not heading or not updated:
        raise ValueError(f"Unrecognized published report header: {source}")
    day = date.fromisoformat(heading.group(1))
    version_match = re.search(r"\bv(\d+\.\d+)\b", heading.group(0), re.IGNORECASE)
    version = f"v{version_match.group(1)}" if version_match else ""
    observed = datetime.strptime(updated.group(1), "%Y-%m-%d %I:%M %p").replace(tzinfo=EASTERN)
    groups = {}
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) not in (10, 12, 13) or not re.fullmatch(r"[A-Z]+ @ [A-Z]+", cells[1]):
            continue
        side_index = {10: 3, 12: 5, 13: 6}[len(cells)]
        if version == "v3.0" and len(cells) == 12:
            match = re.fullmatch(r"([OU])(\d+(?:\.\d+)?)\s+\([^)]+\)", cells[side_index])
        else:
            match = re.fullmatch(r"(Over|Under)\s+(\d+(?:\.\d+)?)", cells[side_index], re.IGNORECASE)
        if not match:
            continue
        start_text = cells[0].removesuffix(" (locked)")
        if version == "v3.0":
            parsed = datetime.strptime(f"{day.year} {start_text}", "%Y %b %d %I:%M %p")
            start = parsed.replace(tzinfo=EASTERN)
            if start.date() != day:
                continue
        else:
            start = datetime.combine(day, datetime.strptime(start_text, "%I:%M %p").time(), EASTERN)
        if observed >= start:
            continue
        away, home = map(team, cells[1].split(" @ "))
        key = away, home
        side = {"o": "over", "u": "under"}.get(match.group(1).lower(), match.group(1).lower())
        line_value = Decimal(match.group(2))
        entry = groups.setdefault(key, {"start": start, "line": line_value, "decisions": {}})
        if entry["line"] != line_value or entry["start"] != start or side in entry["decisions"]:
            raise ValueError(f"Conflicting report rows in {source}: {key}")
        entry["decisions"][side] = cells[10 if version == "v3.0" else -1].upper()
    for (away, home), entry in groups.items():
        yield Board(day, away, home, entry["start"], observed, entry["line"],
                    (entry["decisions"].get("over", ""), entry["decisions"].get("under", "")), source, version)


def historical_reports():
    if subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=ROOT, text=True).strip() == "true":
        raise RuntimeError("Full Git history is required; run git fetch --unshallow.")
    commits = subprocess.check_output(
        ["git", "log", "--format=%H", "--", "results/README.md"], cwd=ROOT, text=True
    ).splitlines()
    for commit in commits:
        text = subprocess.check_output(["git", "show", f"{commit}:results/README.md"], cwd=ROOT, text=True)
        yield from report_boards(text, f"results/README.md@{commit}")


def select_picks(boards):
    latest = {}
    for board in boards:
        old = latest.get(board.key)
        if old is None or board.observed > old.observed:
            latest[board.key] = board
        elif board.observed == old.observed and (board.line, board.decisions) != (old.line, old.decisions):
            raise ValueError(f"Conflicting simultaneous decisions for {board.key}")
    picks = []
    for board in latest.values():
        chosen = [(side, tier) for side, tier in zip(("Over", "Under"), board.decisions) if tier in TIERS]
        if len(chosen) > 1:
            raise ValueError(f"Multiple qualifying sides for {board.key}")
        if chosen:
            picks.append((board, *chosen[0]))
    return sorted(picks, key=lambda pick: (pick[0].day, pick[0].start, pick[0].away, pick[0].home))


def fetch_finals(day):
    url = SCOREBOARD + "?" + urlencode({"dates": day.strftime("%Y%m%d"), "limit": 1000})
    request = Request(url, headers={"User-Agent": "NHL-Scoring-Model/1.0"})
    with urlopen(request, timeout=30) as response:
        data = json.load(response)
    if "events" not in data:
        raise ValueError(f"ESPN response missing events for {day}")
    finals = {}
    for event in data["events"]:
        for game in event["competitions"]:
            if not game["status"]["type"].get("completed"):
                continue
            competitors = {c["homeAway"]: c for c in game["competitors"]}
            away, home = competitors["away"], competitors["home"]
            key = team(away["team"]["abbreviation"]), team(home["team"]["abbreviation"])
            if key in finals:
                raise ValueError(f"Duplicate ESPN matchup on {day}: {key}")
            finals[key] = (int(away["score"]), int(home["score"]))
    return finals


def grade(total, line, side):
    if Decimal(total) == line:
        return "PUSH"
    return "WIN" if (Decimal(total) > line) == (side == "Over") else "LOSS"


def build_rows(picks, today, fetch=fetch_finals):
    dates = sorted({board.day for board, _, _ in picks if board.day <= today})
    finals = {day: fetch(day) for day in dates}
    rows = []
    for board, side, tier in picks:
        score = finals.get(board.day, {}).get((board.away, board.home))
        rows.append({
            "date": board.day.isoformat(), "matchup": f"{board.away} @ {board.home}",
            "start_et": board.start.astimezone(EASTERN).isoformat(),
            "decision_at": board.observed.isoformat(), "side": side, "line": str(board.line),
            "tier": tier, "away_score": score[0] if score else "",
            "home_score": score[1] if score else "",
            "result": grade(sum(score), board.line, side) if score else "PENDING",
            "source": board.source, "version": board.version,
        })
    return rows


def performance(rows, today):
    yesterday = today - timedelta(days=1)
    season_start = date(today.year if today.month >= 7 else today.year - 1, 7, 1)
    periods = (("Last Night", yesterday, yesterday),
               ("Last 7 Days (This Week)", yesterday - timedelta(days=6), yesterday),
               ("Season-to-Date", season_start, yesterday))
    out = ["# NHL Performance", "",
           f"As of {today.isoformat()} ET. Periods end yesterday; the season starts July 1.", "",
           "Latest pre-puck-drop decision per date and matchup from archived FanDuel/DraftKings main lines and "
           "published report history. A final PASS removes an earlier pick. Early single-tier archives "
           "represent Overs. Model versions are combined; this is separate from the official V2.4 live record.",
           "", "Scores: ESPN NHL scoreboard, including overtime and shootouts. Win % = wins / (wins + losses); "
           "pushes and pending games are excluded. Pending includes unmatched, postponed, or unfinished games.", ""]
    for title, start, end in periods:
        selected = [r for r in rows if start <= date.fromisoformat(r["date"]) <= end]
        out.extend([f"## {title} ({start.isoformat()} to {end.isoformat()})", "",
                    "| Breakdown | Wins | Losses | Pushes | Pending | Win % |",
                    "|---|---:|---:|---:|---:|---:|"])
        for label, subset in ([("All picks", selected)] +
                              [(tier, [r for r in selected if r["tier"] == tier]) for tier in TIERS] +
                              [(side + "s", [r for r in selected if r["side"] == side])
                               for side in ("Over", "Under")]):
            counts = Counter(row["result"] for row in subset)
            decided = counts["WIN"] + counts["LOSS"]
            pct = f"{counts['WIN'] / decided:.1%}" if decided else "—"
            out.append(f"| {label} | {counts['WIN']} | {counts['LOSS']} | {counts['PUSH']} | {counts['PENDING']} | {pct} |")
        out.append("")
    out.extend(["## Current V2.5 model", "",
                "Graded V2.5 picks, including completed games today. Final scores are away–home.", "",
                "| Date | Matchup | Pick | Final | Result |",
                "|---|---|---|---|---|"])
    symbols = {"WIN": "✅", "LOSS": "❌", "PUSH": "PUSH"}
    for row in rows:
        if row.get("version") == "v2.5" and row["result"] in symbols:
            out.append(f"| {row['date']} | {row['matchup']} | {row['side']} {row['line']} | "
                       f"{row['away_score']}-{row['home_score']} | {symbols[row['result']]} |")
    out.append("")
    out.append("[Detailed ledger](../data/nhl_settled_log.csv)")
    return "\n".join(out) + "\n"


def main():
    from itertools import chain

    today = datetime.now(EASTERN).date()
    picks = select_picks(chain(archive_boards(ROOT / "archive"), historical_reports()))
    rows = build_rows(picks, today)
    ledger = ROOT / "data" / "nhl_settled_log.csv"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=("date", "matchup", "start_et", "decision_at", "side",
                                                    "line", "tier", "away_score", "home_score", "result", "source",
                                                    "version"), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    (ROOT / "results" / "NHL_PERFORMANCE.md").write_text(performance(rows, today), encoding="utf-8")
    print(f"Graded {len(rows)} picks; {sum(r['result'] == 'PENDING' for r in rows)} pending.")


if __name__ == "__main__":
    main()
