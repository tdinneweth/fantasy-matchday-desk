#!/usr/bin/env python3
"""Collect live points for the four fantasy teams and emit one JSON state doc.

Network goes through curl on purpose: the TLS proxy on this Mac breaks
urllib/requests.

Usage:
    ./refresh.py            # write state.json, print a one-line summary
    ./refresh.py --gate     # same, but print NOOP and skip writing when nothing is live
    ./refresh.py --pace     # seconds to wait before the next reading, or "stop"
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
STATE = os.path.join(HERE, "state.json")
EVENTS = os.path.join(HERE, "events.json")
NEW_EVENTS = os.path.join(HERE, "new-events.json")
RANKS = os.path.join(HERE, "ranks-history.json")
CACHE = os.path.join(HERE, ".cache")

FPL = "https://fantasy.premierleague.com/api"
PRO = "https://proleague.code.brussels"
PRO_Q = "competitionFeed=JPL&seasonId=2027"

POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD", 5: "MNG"}


def get(url, headers=None, cache_seconds=0):
    """GET json via curl, with an optional on-disk cache."""
    key = None
    if cache_seconds:
        os.makedirs(CACHE, exist_ok=True)
        key = os.path.join(CACHE, str(abs(hash(url))) + ".json")
        if os.path.exists(key) and time.time() - os.path.getmtime(key) < cache_seconds:
            with open(key) as fh:
                return json.load(fh)

    cmd = ["curl", "-sS", "-m", "30", "--compressed"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url)
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"curl failed for {url}: {out.stderr.strip()}")
    data = json.loads(out.stdout)
    if not isinstance(data, (dict, list)):
        # FPL answers with a bare string such as "The game is being updated."
        # while it recalculates. Treat that as a failed read and never cache it.
        raise RuntimeError(f"no data from {url}: {str(data)[:80]}")

    if key:
        with open(key, "w") as fh:
            json.dump(data, fh)
    return data


def delta_of(rows, field):
    """Movement between the last two gameweeks that carry `field`.
    A positive delta means the rank number fell, i.e. you climbed."""
    ranked = [r for r in rows if r.get(field)]
    if len(ranked) < 2:
        return None
    prev, now = ranked[-2], ranked[-1]
    return {
        "from": prev[field],
        "to": now[field],
        "delta": prev[field] - now[field],
        "basis": "GW%s" % prev["event"],
    }


def remember_rank(team_id, week, rank):
    """The Pro League feed has no overall-rank history, so keep our own.
    Returns the movement against the most recent earlier week on record."""
    if not rank or not week:
        return None
    book = {}
    if os.path.exists(RANKS):
        try:
            book = json.load(open(RANKS))
        except ValueError:
            book = {}

    key = str(team_id)
    weeks = book.setdefault(key, {})
    earlier = [int(w) for w in weeks if int(w) < int(week)]
    move = None
    if earlier:
        prev_week = max(earlier)
        prev_rank = weeks[str(prev_week)]
        move = {
            "from": prev_rank,
            "to": rank,
            "delta": prev_rank - rank,
            "basis": "week %s" % prev_week,
        }

    weeks[str(week)] = rank
    with open(RANKS, "w") as fh:
        json.dump(book, fh, indent=1, sort_keys=True)
    return move


# --------------------------------------------------------------------------
# Fantasy Premier League
# --------------------------------------------------------------------------

# how FPL's own stat identifiers read on screen
FPL_DRIVERS = {
    "minutes": "minutes", "goals_scored": "goals", "assists": "assists",
    "clean_sheets": "clean sheet", "goals_conceded": "conceded",
    "own_goals": "own goal", "penalties_saved": "pen save",
    "penalties_missed": "pen miss", "yellow_cards": "yellow card",
    "red_cards": "red card", "saves": "saves", "bonus": "bonus",
    "defensive_contribution": "defensive work",
}


def fpl_drivers(credit):
    rows = [{"label": FPL_DRIVERS.get(k, k.replace("_", " ")), "points": v}
            for k, v in (credit or {}).items() if v]
    rows.sort(key=lambda r: -abs(r["points"]))
    return rows


def pro_drivers(pos, detail, total):
    """The Pro League feed gives no per-stat points, so price each stat it records.

    The rules were worked out from three confirmed rounds (weeks 5 to 7), where
    the game publishes every player's total: these reproduce the total it
    credited for every player in our squads, and for the full player list.
    Several differ from the published rules table: only keepers and defenders
    lose points for goals conceded, saves earn rather than cost, interceptions
    pay nothing, and a big chance created pays only from the second. While a
    match is on the feed reports no minutes, and pays none, until it ends.
    """
    minutes = detail.get("time", 0) or 0
    conceded = len(detail.get("conceeded") or [])
    goals = len(detail.get("goals") or [])
    assists = len(detail.get("assists") or [])
    rows = []

    def add(label, points):
        if points:
            rows.append({"label": label, "points": points})

    def count(label, n):
        return label if n == 1 else "%s (%d)" % (label, n)

    if minutes:
        add("played %d min" % minutes, 2 if minutes >= 60 else 1)
    add(count("goal", goals), goals * (JPL_POINTS["goal"].get(pos) or 0))
    add(count("assist", assists), assists * JPL_POINTS["assist"])
    if minutes >= 60 and not conceded:
        add("clean sheet", {"GK": 4, "DEF": 4, "MID": 1}.get(pos, 0))
    if pos in ("GK", "DEF") and conceded >= 2:
        add("%d goals conceded" % conceded, (conceded // 2) * {"GK": -2, "DEF": -1}[pos])
    yellows, reds = len(detail.get("yellow_cards") or []), len(detail.get("red_card") or [])
    if reds:
        # sent off for a second yellow costs the red alone
        add("red card" + (" (second yellow)" if yellows else ""), reds * JPL_POINTS["red"])
    else:
        add(count("yellow card", yellows), yellows * JPL_POINTS["yellow"])
    add(count("own goal", len(detail.get("own_goals") or [])),
        len(detail.get("own_goals") or []) * JPL_POINTS["ownGoal"])
    add(count("penalty saved", len(detail.get("penalty_saved") or [])),
        len(detail.get("penalty_saved") or []) * JPL_POINTS["penaltySave"])
    add(count("penalty missed", len(detail.get("penalty_miss") or [])),
        len(detail.get("penalty_miss") or []) * JPL_POINTS["penaltyMiss"])
    saves = detail.get("saves", 0) or 0
    add("%d saves" % saves, saves // 3)

    # the game's own bonus for the best-rated player of the match
    if detail.get("skillIndex") == 1:
        add("best player of the match", JPL_POINTS["bonus"])

    won, lost = detail.get("duelWon", 0) or 0, detail.get("duelLost", 0) or 0
    if won > lost:
        add("won %d of %d duels" % (won, won + lost), 1)
    recoveries = detail.get("ballRecovery", 0) or 0
    if pos != "GK" and recoveries >= 6:
        add("%d ball recoveries" % recoveries, 1)
    clearances = detail.get("headClearance", 0) or 0
    if clearances >= 4:
        add("%d headed clearances" % clearances, 1)
    chances = detail.get("bigChanceCreated", 0) or 0
    if chances >= 2:
        add("%d big chances created" % chances, 1)
    off_target = detail.get("shotOffTarget", 0) or 0
    if off_target >= 3:
        add("%d shots off target" % off_target, -1)
    errors = detail.get("errorLeadToGoal", 0) or 0
    add(count("error leading to a goal", errors), -errors)

    # Anything the rules above miss is the game's own adjustment. Say so, and by
    # how much, rather than hide it in a catch-all.
    add("game adjustment", (total or 0) - sum(r["points"] for r in rows))
    rows.sort(key=lambda r: -abs(r["points"]))
    return rows


def fixture_state(fx):
    """Verified against the live feed: bonus is already inside total_points while a
    match is in play, so nothing here needs to re-derive it from bps."""
    if fx is None:
        return "blank"
    if fx.get("finished") or fx.get("finished_provisional"):
        return "done"
    if fx.get("started"):
        return "live"
    return "upcoming"


def fpl_ahead(boot, future, count=5):
    """Each club's next fixtures: opponent, venue and FPL's own difficulty rating
    (1 easy to 5 hard). This is what a transfer or captaincy call is weighed on."""
    clubs = {t["id"]: t["short_name"] for t in boot["teams"]}
    ahead = {}
    for f in sorted(future, key=lambda f: (f.get("event") or 99, f.get("kickoff_time") or "")):
        if not f.get("event") or f.get("started") or f.get("finished"):
            continue
        for mine, other, home, diff in (
            (f["team_h"], f["team_a"], True, f.get("team_h_difficulty")),
            (f["team_a"], f["team_h"], False, f.get("team_a_difficulty")),
        ):
            rows = ahead.setdefault(mine, [])
            if len(rows) < count:
                rows.append({"gw": f["event"], "opp": clubs.get(other, "?"), "home": home,
                             "diff": diff, "kickoff": f.get("kickoff_time")})
    return ahead


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fpl_plan(el, ahead):
    """What the game itself knows about a player beyond this round's points: the
    availability flag and its news line, form, price and where it is heading,
    how many managers are buying or selling, bookings, and the fixtures to come."""
    return {
        "status": el.get("status"),
        "news": el.get("news") or "",
        "newsAt": el.get("news_added"),
        "chance": el.get("chance_of_playing_next_round"),
        "form": number(el.get("form")),
        "perGame": number(el.get("points_per_game")),
        "price": (el.get("now_cost") or 0) / 10,
        "priceMove": (el.get("cost_change_event") or 0) / 10,
        "owned": number(el.get("selected_by_percent")),
        "in": el.get("transfers_in_event", 0),
        "out": el.get("transfers_out_event", 0),
        "yellows": el.get("yellow_cards", 0),
        "seasonMinutes": el.get("minutes", 0),
        "next": ahead.get(el.get("team"), []),
    }


def free_transfers(rows, chips):
    """Free transfers in hand for the next deadline. FPL does not publish this for
    a team you are not signed in as, so it is rebuilt from the season so far: one
    a week, unused ones roll over up to five, and a wildcard or free hit week
    leaves the count alone. An estimate - the page says so."""
    played = {c.get("event"): c.get("name") for c in chips or []}
    have = 1
    for i, r in enumerate(rows):
        if i == 0 or played.get(r.get("event")) in ("wildcard", "freehit"):
            continue
        have = min(5, max(0, have - (r.get("event_transfers") or 0)) + 1)
    return have if rows else None


def fpl_market(boot, ahead, count=8):
    """Who the whole game is buying and selling this gameweek, and who is in form.
    A flood of sales usually means news; a flood of buys means a price rise."""
    clubs = {t["id"]: t["short_name"] for t in boot["teams"]}

    def row(el):
        plan = fpl_plan(el, ahead)
        plan["next"] = plan["next"][:3]
        return dict(plan, id=el["id"], name=el["web_name"], photo="fpl-%s.png" % el["code"],
                    club=clubs.get(el["team"], "?"), pos=POS.get(el["element_type"], "?"))

    els = boot["elements"]
    fit = [e for e in els if e.get("status") == "a" and (e.get("minutes") or 0) >= 450]
    return {
        "in": [row(e) for e in sorted(els, key=lambda e: -(e.get("transfers_in_event") or 0))[:count]],
        "out": [row(e) for e in sorted(els, key=lambda e: -(e.get("transfers_out_event") or 0))[:count]],
        "form": [row(e) for e in sorted(fit, key=lambda e: -(number(e.get("form")) or 0))[:20]],
    }


def fpl_team(entry, label, boot, live, fixtures, gw, ahead=None):
    elements = {e["id"]: e for e in boot["elements"]}
    clubs = {t["id"]: t for t in boot["teams"]}
    livemap = {e["id"]: e for e in live["elements"]}
    fixmap = {f["id"]: f for f in fixtures}

    meta = get(f"{FPL}/entry/{entry}/", cache_seconds=600)
    picks = get(f"{FPL}/entry/{entry}/event/{gw}/picks/")

    squad, live_total, bench_total = [], 0, 0
    for p in picks["picks"]:
        el = elements[p["element"]]
        lv = livemap.get(p["element"], {})
        stats = lv.get("stats", {})
        pts = stats.get("total_points", 0)

        club = clubs[el["team"]]
        my_fixtures = [
            fixmap[ex["fixture"]] for ex in lv.get("explain", []) if ex.get("fixture") in fixmap
        ]
        upcoming = [f for f in fixtures if el["team"] in (f["team_h"], f["team_a"])]
        fx = my_fixtures[0] if my_fixtures else (upcoming[0] if upcoming else None)

        state = fixture_state(fx)

        opponent = ""
        if fx:
            home = fx["team_h"] == el["team"]
            other = fx["team_a"] if home else fx["team_h"]
            opponent = clubs[other]["short_name"] + (" (H)" if home else " (A)")

        score = minute = None
        if fx and (fx.get("started") or fx.get("finished")):
            # a match that has just kicked off carries no score yet
            if fx.get("team_h_score") is not None and fx.get("team_a_score") is not None:
                score = "%s-%s" % (fx["team_h_score"], fx["team_a_score"])
            minute = fx.get("minutes")

        credit = {}
        for ex in lv.get("explain", []):
            for st in ex.get("stats", []):
                credit[st["identifier"]] = credit.get(st["identifier"], 0) + st.get("points", 0)

        bench = p["position"] > 11
        row = {
            "id": el["id"],
            "credit": credit,
            "drivers": fpl_drivers(credit),
            "name": el["web_name"],
            "photo": "fpl-%s.png" % el["code"],
            "score": score,
            "matchMinute": minute,
            "pos": POS.get(el["element_type"], "?"),
            "club": club["short_name"],
            "opponent": opponent,
            "points": pts,
            "bonus": stats.get("bonus", 0),
            "multiplier": p["multiplier"],
            "captain": p["is_captain"],
            "vice": p["is_vice_captain"],
            "bench": bench,
            "minutes": stats.get("minutes", 0),
            "state": state,
            "kickoff": (fx or {}).get("kickoff_time"),
            "goals": stats.get("goals_scored", 0),
            "assists": stats.get("assists", 0),
            "cleanSheet": bool(stats.get("clean_sheets", 0)),
            "yellow": stats.get("yellow_cards", 0),
            "red": stats.get("red_cards", 0),
            "ownGoals": stats.get("own_goals", 0),
            "penaltySaves": stats.get("penalties_saved", 0),
            "penaltyMisses": stats.get("penalties_missed", 0),
            "bps": stats.get("bps", 0),
            "plan": fpl_plan(el, ahead or {}),
        }
        squad.append(row)
        if bench:
            bench_total += pts
        else:
            live_total += pts * p["multiplier"]

    hist = picks.get("entry_history", {})
    hit = hist.get("event_transfers_cost", 0)

    overall_move = week_move = None
    rows, chips = [], []
    try:
        season = get(f"{FPL}/entry/{entry}/history/", cache_seconds=300)
        rows = season.get("current") or []
        chips = season.get("chips") or []
        overall_move = delta_of(rows, "overall_rank")
        week_move = delta_of(rows, "rank")
    except Exception:
        pass

    # one row per gameweek played, for the season charts
    history = [{
        "w": r["event"],
        "pts": r.get("points"),
        "total": r.get("total_points"),
        "rank": r.get("rank"),
        "overall": r.get("overall_rank"),
        "bench": r.get("points_on_bench"),
    } for r in rows]
    latest = rows[-1] if rows else {}

    try:
        moves = get(f"{FPL}/entry/{entry}/transfers/", cache_seconds=600) or []
    except Exception:
        moves = []

    def side(element_id, cost):
        el = elements.get(element_id) or {}
        club = clubs.get(el.get("team")) or {}
        return {
            "name": el.get("web_name", "?"),
            "pos": POS.get(el.get("element_type"), "?"),
            "club": club.get("short_name", ""),
            "badge": "fpl-club-%s.png" % club["code"] if club else None,
            "photo": "fpl-%s.png" % el["code"] if el else None,
            "price": cost / 10 if cost is not None else None,
        }

    transfers = [{
        "w": m.get("event"),
        "at": m.get("time"),
        "in": side(m.get("element_in"), m.get("element_in_cost")),
        "out": side(m.get("element_out"), m.get("element_out_cost")),
    } for m in sorted(moves, key=lambda m: m.get("time") or "", reverse=True)]

    return {
        "game": "FPL",
        "id": entry,
        "name": meta.get("name", label),
        "manager": f"{meta.get('player_first_name','')} {meta.get('player_last_name','')}".strip(),
        "gwPoints": live_total - hit,
        "hit": hit,
        "benchPoints": bench_total,
        "totalPoints": meta.get("summary_overall_points", 0),
        "overallRank": (overall_move or {}).get("to") or meta.get("summary_overall_rank"),
        "gwRank": (week_move or {}).get("to") or hist.get("rank"),
        "overallMove": overall_move,
        "weekMove": week_move,
        "chip": picks.get("active_chip"),
        "transfersMade": hist.get("event_transfers", 0),
        "autoSubs": len(picks.get("automatic_subs") or []),
        "freeTransfers": free_transfers(rows, chips),
        "chipsPlayed": [{"name": c.get("name"), "w": c.get("event")} for c in chips],
        # FPL counts money in tenths of a million
        "value": (latest.get("value") or 0) / 10 or None,
        "bank": (latest["bank"] / 10) if latest.get("bank") is not None else None,
        "history": history,
        "transfers": transfers,
        "squad": squad,
        "playersPlayed": sum(1 for r in squad if not r["bench"] and r["state"] == "done"),
        "playersLive": sum(1 for r in squad if not r["bench"] and r["state"] == "live"),
        "playersLeft": sum(1 for r in squad if not r["bench"] and r["state"] == "upcoming"),
    }


def fpl_block(cfg):
    boot = get(f"{FPL}/bootstrap-static/", cache_seconds=600)
    events = boot["events"]
    cur = next((e for e in events if e.get("is_current")), None)
    if cur is None:
        cur = next((e for e in events if e.get("is_next")), events[0])
    gw = cur["id"]

    live = get(f"{FPL}/event/{gw}/live/")
    fixtures = get(f"{FPL}/fixtures/?event={gw}")
    clubs = {t["id"]: t["short_name"] for t in boot["teams"]}

    badge = {t["id"]: "fpl-club-%s.png" % t["code"] for t in boot["teams"]}
    ordered = sorted(fixtures, key=lambda f: f.get("kickoff_time") or "")
    matches = fpl_fixture_rows(ordered, clubs, badge)

    detail = fpl_match_events(boot, live)
    for m, f in zip(matches, ordered):
        m["events"] = detail.get(f["id"], [])

    # once a gameweek is over, the next one's fixtures are what matters
    nxt = next((e for e in events if e.get("is_next")), None)
    upcoming = []
    if nxt and cur.get("finished"):
        try:
            later = get(f"{FPL}/fixtures/?event={nxt['id']}", cache_seconds=600)
            upcoming = fpl_fixture_rows(
                sorted(later, key=lambda f: f.get("kickoff_time") or ""), clubs, badge)
        except Exception:
            upcoming = []

    # the fixtures ahead and the transfer market are for planning, not scoring;
    # a failure here must not cost the page its live points
    try:
        ahead = fpl_ahead(boot, get(f"{FPL}/fixtures/?future=1", cache_seconds=600))
        market = fpl_market(boot, ahead)
    except Exception:
        ahead, market = {}, None

    teams = [fpl_team(t["entry"], t.get("label", ""), boot, live, fixtures, gw, ahead) for t in cfg]
    return {
        "gw": gw,
        "name": cur["name"],
        "deadline": cur.get("deadline_time"),
        "finished": bool(cur.get("finished")),
        "average": cur.get("average_entry_score"),
        "highest": cur.get("highest_score"),
        "averages": {str(e["id"]): e.get("average_entry_score") for e in events
                     if e.get("finished") or e.get("is_current")},
        "next": {"gw": nxt["id"], "deadline": nxt.get("deadline_time")} if nxt else None,
        "upcoming": upcoming,
        "market": market,
        "matches": matches,
        "teams": teams,
        "anyLive": any(m["started"] and not m["finished"] for m in matches),
    }


def fpl_fixture_rows(fixtures, clubs, badge):
    return [
        {
            "home": clubs[f["team_h"]],
            "away": clubs[f["team_a"]],
            "homeBadge": badge[f["team_h"]],
            "awayBadge": badge[f["team_a"]],
            "homeGoals": f.get("team_h_score"),
            "awayGoals": f.get("team_a_score"),
            "minutes": f.get("minutes", 0),
            "started": bool(f.get("started")),
            "finished": bool(f.get("finished") or f.get("finished_provisional")),
            "kickoff": f.get("kickoff_time"),
        }
        for f in fixtures
    ]


def fpl_match_events(boot, live):
    """Scorers, cards and bonus per fixture — the live feed carries every player,
    not just mine, so a match can be summarised properly."""
    names = {e["id"]: e["web_name"] for e in boot["elements"]}
    clubs = {t["id"]: t["short_name"] for t in boot["teams"]}
    sides = {e["id"]: clubs[e["team"]] for e in boot["elements"]}

    watch = [("goals_scored", "goal"), ("assists", "assist"), ("own_goals", "own goal"),
             ("penalties_saved", "pen save"), ("penalties_missed", "pen miss"),
             ("red_cards", "red card"), ("yellow_cards", "yellow card")]

    out = {}
    for el in live["elements"]:
        stats = el["stats"]
        for ex in el.get("explain", []):
            fid = ex.get("fixture")
            if fid is None:
                continue
            for key, label in watch:
                count = stats.get(key, 0) or 0
                if count:
                    out.setdefault(fid, []).append({
                        "kind": label,
                        "player": names.get(el["id"], "?"),
                        "club": sides.get(el["id"], ""),
                        "count": count,
                    })
            if stats.get("bonus"):
                out.setdefault(fid, []).append({
                    "kind": "bonus", "player": names.get(el["id"], "?"),
                    "club": sides.get(el["id"], ""), "count": stats["bonus"],
                })

    order = {"goal": 0, "assist": 1, "own goal": 2, "pen save": 3, "pen miss": 4,
             "red card": 5, "yellow card": 6, "bonus": 7}
    for rows in out.values():
        rows.sort(key=lambda r: (order.get(r["kind"], 9), -r["count"], r["player"]))
    return out


# --------------------------------------------------------------------------
# Fantasy Pro League (Fan Arena backend)
# --------------------------------------------------------------------------

def pro_token():
    """Session token comes from the environment in CI, otherwise from the login
    keychain. Never from the repo."""
    from_env = os.environ.get("PROLEAGUE_TOKEN", "").strip()
    if from_env:
        return from_env
    out = subprocess.run(
        ["security", "find-generic-password", "-a", os.environ.get("USER", ""),
         "-s", "fantasy-proleague-token", "-w"],
        capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def pro_matches(week):
    """Public endpoint. `final`: absent = not kicked off, 0 = in play,
    1 = played awaiting confirmation, 2 = confirmed."""
    payload = get(f"{PRO}/matches?{PRO_Q}&weekId={week}", cache_seconds=60)
    rows = payload.get("matches", []) if isinstance(payload, dict) else (payload or [])
    now = datetime.now(timezone.utc)
    out = []
    for m in rows:
        final = m.get("final")
        kickoff = m.get("date")
        started = False
        if kickoff:
            try:
                started = datetime.fromisoformat(kickoff.replace("Z", "+00:00")) <= now
            except ValueError:
                started = False
        finished = final is not None and final >= 1
        out.append({
            "id": m.get("id"),
            "home": (m.get("homeId") or {}).get("short", "?"),
            "away": (m.get("awayId") or {}).get("short", "?"),
            "homeBadge": "pro-club-%s.png" % (m.get("homeId") or {}).get("id"),
            "awayBadge": "pro-club-%s.png" % (m.get("awayId") or {}).get("id"),
            "homeGoals": m.get("homeScore") if (started or finished) else None,
            "awayGoals": m.get("awayScore") if (started or finished) else None,
            "started": started or finished,
            "finished": finished,
            "kickoff": kickoff,
        })
    return out


def pro_scorers(week, headers):
    """Goal scorers and assist givers for every Pro League match of a week.

    `players-stats` carries a row per player per match. Its `goals` and `assists`
    fields are fantasy POINTS, not counts — the raw counts are `statGoals` and
    `statAssists`, which is what this reads. Verified against week 6: the derived
    scorers reproduce WES 4-2 STA exactly.

    Rows only exist once a week has been confirmed, so a round still being played
    returns nothing and the caller falls back to what it knows.
    """
    confirmed = get(f"{PRO}/points-confirmation?{PRO_Q}", cache_seconds=600)
    if not any(c.get("weekId") == week and c.get("confirmed") for c in confirmed):
        return {}

    names = {p["id"]: (p.get("short") or p.get("name") or "?")
             for p in get(f"{PRO}/players?{PRO_Q}", cache_seconds=86400)["players"]}
    rows = get(f"{PRO}/players-stats?{PRO_Q}&weekId={week}&pageNumber=1&pageRecords=800",
               headers=headers, cache_seconds=3600).get("data") or []

    out = {}
    for r in rows:
        for count, kind in ((r.get("statGoals") or 0, "goal"),
                            (r.get("statAssists") or 0, "assist"),
                            (r.get("statOwnGoal") or 0, "own goal")):
            if count:
                out.setdefault(r.get("matchId"), []).append({
                    "kind": kind,
                    "player": names.get(r.get("playerId"), "?"),
                    "club": r.get("clubShort", ""),
                    "count": count,
                })

    order = {"goal": 0, "assist": 1, "own goal": 2}
    for rows_ in out.values():
        rows_.sort(key=lambda r: (order.get(r["kind"], 9), -r["count"], r["player"]))
    return out


def pro_team(cfg, week, headers, clubs):
    """Everything comes from team/{id}/points/{week} — it carries the team record,
    the week's lineup and every player's stats, and it answers for teams the
    account does not own (plain team/{id} does not)."""
    tid = cfg["id"]
    payload = get(f"{PRO}/team/{tid}/points/{week}?{PRO_Q}", headers=headers)
    team = payload.get("team") or {}

    # lineup for this week: roster.players is indexed by week number
    lineup = {}
    roster = (team.get("roster") or [{}])[0].get("players") or []
    if week < len(roster):
        for slot in roster[week] or []:
            lineup[slot.get("id")] = slot

    squad = []
    for p in payload.get("players") or []:
        slot = lineup.get(p.get("id"), {})
        stat = next((s for s in (p.get("stats") or []) if s.get("weekId") == week), None)
        detail = {}
        if stat and stat.get("value"):
            try:
                detail = json.loads(stat["value"])
            except (ValueError, TypeError):
                detail = {}

        cap = slot.get("cap", 0)
        portrait = p.get("portraitUrl") or ""
        pos_name = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}.get(p.get("positionId"), "?")
        squad.append({
            "id": p.get("id"),
            "credit": {},
            "minuteLog": {
                "goal": detail.get("goals") or [],
                "assist": detail.get("assists") or [],
                "yellow": detail.get("yellow_cards") or [],
                "red": detail.get("red_card") or [],
                "ownGoal": detail.get("own_goals") or [],
                "penaltySave": detail.get("penalty_saved") or [],
                "penaltyMiss": detail.get("penalty_miss") or [],
            },
            "name": p.get("short") or p.get("name") or "?",
            "drivers": pro_drivers(pos_name, detail, (stat or {}).get("points", 0) or 0),
            "photo": ("pro-%s.png" % p.get("id")) if portrait and "dummy" not in portrait else None,
            "photoSource": portrait if "dummy" not in portrait else None,
            "pos": {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}.get(p.get("positionId"), "?"),
            "club": clubs.get(p.get("clubId") or detail.get("club_id"), ""),
            "opponent": "",
            "points": (stat or {}).get("points", 0) or 0,
            "bonus": 0,
            "multiplier": 2 if cap == 1 else 1,
            "captain": cap == 1,
            "vice": cap == 2,
            "bench": slot.get("pos", 0) == 0,
            "minutes": detail.get("time", 0) or 0,
            "state": "done" if stat else "upcoming",
            "goals": len(detail.get("goals") or []),
            "assists": len(detail.get("assists") or []),
            "cleanSheet": bool(detail.get("time")) and not (detail.get("conceeded") or []),
            "yellow": len(detail.get("yellow_cards") or []),
            "red": len(detail.get("red_card") or []),
            "ownGoals": len(detail.get("own_goals") or []),
            "penaltySaves": len(detail.get("penalty_saved") or []),
            "penaltyMisses": len(detail.get("penalty_miss") or []),
            "bps": 0,
        })

    # order the way the game shows it: keepers first, bench last
    order = {"GK": 0, "DEF": 1, "MID": 2, "FWD": 3, "?": 4}
    squad.sort(key=lambda s: (s["bench"], order[s["pos"]]))

    stats = payload.get("weekStat") or []
    wk = next((s for s in stats if s.get("weekId") == week), stats[0] if stats else {})
    starters = [s for s in squad if not s["bench"]]

    # the feed carries no overall-rank history, but each week's own rank is
    # retrievable a week at a time
    week_move = None
    if week > 1 and wk.get("rank"):
        try:
            prev = get(f"{PRO}/team/{tid}/points/{week - 1}?{PRO_Q}",
                       headers=headers, cache_seconds=1800)
            pstats = prev.get("weekStat") or []
            pwk = next((s for s in pstats if s.get("weekId") == week - 1), None)
            if pwk and pwk.get("rank"):
                week_move = {
                    "from": pwk["rank"],
                    "to": wk["rank"],
                    "delta": pwk["rank"] - wk["rank"],
                    "basis": "week %s" % (week - 1),
                }
        except Exception:
            week_move = None

    history, transfers = pro_history(tid, week, headers, payload, clubs)
    if history and history[-1]["w"] == week:
        history[-1]["overall"] = team.get("rank")

    # the feed sometimes answers with squads and season totals but no weekStat;
    # starters plus the captain's double reproduce it exactly, so derive it
    computed = sum(s["points"] * (2 if s["captain"] else 1) for s in starters)

    return {
        "game": "PRO",
        "id": tid,
        "name": team.get("name") or cfg.get("label", "?"),
        "gwPoints": wk.get("points") if wk.get("points") is not None else computed,
        "gwRank": wk.get("rank"),
        "weekMove": week_move,
        "overallMove": remember_rank(tid, week, team.get("rank")),
        "totalPoints": team.get("points"),
        "overallRank": team.get("rank"),
        "benchPoints": sum(s["points"] for s in squad if s["bench"]),
        "value": team.get("value"),
        "bank": team.get("budget"),
        "history": history,
        "transfers": transfers,
        "chip": next((c for c in ("tripleCaptain", "freeHit", "wildCard")
                      if team.get(c) == week), None),
        "squad": squad,
        "playersPlayed": sum(1 for s in starters if s["minutes"]),
        "playersLive": 0,
        "playersLeft": sum(1 for s in starters if not s["minutes"]),
    }


def pro_history(tid, week, headers, current, clubs):
    """Points and week rank per round, plus every transfer made.

    There is no history endpoint, so each played week is read on its own. Past
    weeks never change once confirmed, so they are cached for a day. Overall rank
    per week only exists from the record this script keeps (ranks-history.json).
    """
    book = {}
    if os.path.exists(RANKS):
        try:
            book = json.load(open(RANKS)).get(str(tid), {})
        except ValueError:
            book = {}

    try:
        directory = {p["id"]: p for p in get(f"{PRO}/players?{PRO_Q}", cache_seconds=86400)["players"]}
    except Exception:
        directory = {}

    def side(pid, price):
        p = directory.get(pid) or {}
        portrait = p.get("portraitUrl") or ""
        real = portrait and "dummy" not in portrait
        return {
            "name": p.get("short") or p.get("name") or "?",
            "pos": {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}.get(p.get("positionId"), "?"),
            "club": clubs.get(p.get("clubId"), ""),
            "badge": "pro-club-%s.png" % p["clubId"] if p.get("clubId") else None,
            "photo": ("pro-%s.png" % pid) if real else None,
            "photoSource": portrait if real else None,
            "price": price,
        }

    history, moves, total = [], {}, 0
    for w in range(1, week + 1):
        if w == week:
            payload = current
        else:
            try:
                payload = get(f"{PRO}/team/{tid}/points/{w}?{PRO_Q}", headers=headers,
                              cache_seconds=86400)
            except Exception:
                continue
        if not isinstance(payload, dict) or not payload.get("team"):
            continue
        stat = next((s for s in payload.get("weekStat") or [] if s.get("weekId") == w), None)
        if stat:
            total += stat.get("points") or 0
            history.append({"w": w, "pts": stat.get("points"), "total": total,
                            "rank": stat.get("rank"), "overall": book.get(str(w))})
        for m in payload.get("transfers") or []:
            moves[m.get("id")] = m

    transfers = [{
        "w": m.get("weekId"),
        "at": m.get("datetime"),
        "in": side(m.get("inId"), m.get("inValue")),
        "out": side(m.get("outId"), m.get("outValue")),
    } for m in sorted(moves.values(), key=lambda m: m.get("datetime") or "", reverse=True)]
    return history, transfers


def pro_block(cfg):
    teams_cfg = (cfg or {}).get("teams") or []
    if not teams_cfg:
        return None

    info = get(f"{PRO}/matches/deadline-info?{PRO_Q}", cache_seconds=300)
    week = info["deadlineInfo"]["displayWeek"]
    deadline = info["deadlineInfo"].get("deadlineDate")
    out = {"week": week, "deadline": deadline, "teams": [], "matches": []}
    if deadline and deadline > datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"):
        out["next"] = {"week": week, "deadline": deadline}

    token = (cfg or {}).get("token") or pro_token()
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    # Between rounds the feed answers the coming week with "No points available"
    # until its deadline passes, which left both cards blank for days. Score the
    # last round that has points instead; the fixtures still look ahead to the next.
    points_week = week
    if token and week > 1:
        try:
            probe = get(f"{PRO}/team/{teams_cfg[0]['id']}/points/{week}?{PRO_Q}", headers=headers)
            if not (isinstance(probe, dict) and probe.get("team")):
                points_week = week - 1
        except Exception:
            pass   # a network hiccup is not "no points"; never step back mid-round on one
    if points_week != week:
        out["week"] = points_week
        try:
            out["upcoming"] = pro_matches(week)
        except Exception:
            out["upcoming"] = []

    try:
        out["matches"] = pro_matches(points_week)
    except Exception as exc:
        out["matchError"] = str(exc)

    if not token:
        out["error"] = "no session token"
        out["teams"] = [
            {"game": "PRO", "id": t.get("id"), "name": t.get("label", "?"), "gwPoints": None,
             "totalPoints": None, "squad": [], "unavailable": True}
            for t in teams_cfg
        ]
        return out

    try:
        clubs = {c["id"]: c["short"] for c in get(f"{PRO}/clubs?{PRO_Q}", cache_seconds=3600)["clubs"]}
    except Exception:
        clubs = {}

    week = points_week
    try:
        scorers = pro_scorers(week, headers)
    except Exception as exc:
        scorers, out["scorerError"] = {}, str(exc)
    for m in out["matches"]:
        if m.get("id") not in scorers:
            continue
        m["events"] = scorers[m["id"]]
        # the feed occasionally leaves a goal unattributed (1 of 49 across weeks 5
        # and 6), so say so rather than presenting a short list as complete
        scored = sum(e["count"] for e in m["events"] if e["kind"] in ("goal", "own goal"))
        total = (m.get("homeGoals") or 0) + (m.get("awayGoals") or 0)
        if total > scored:
            m["unattributed"] = total - scored

    # what each club is doing this week, so every player row can name an opponent
    context = {}
    for m in out["matches"]:
        state = "done" if m["finished"] else ("live" if m["started"] else "upcoming")
        score = None
        if m["homeGoals"] is not None:
            score = "%s-%s" % (m["homeGoals"], m["awayGoals"])
        context[m["home"]] = {"opponent": m["away"] + " (H)", "state": state,
                              "kickoff": m["kickoff"], "score": score}
        context[m["away"]] = {"opponent": m["home"] + " (A)", "state": state,
                              "kickoff": m["kickoff"], "score": score}

    for t in teams_cfg:
        try:
            row = pro_team(t, week, headers, clubs)
            for s in row["squad"]:
                ctx = context.get(s["club"])
                if ctx:
                    s["opponent"] = ctx["opponent"]
                    s["kickoff"] = ctx["kickoff"]
                    s["state"] = ctx["state"]
                    s["score"] = ctx["score"]
            starters = [s for s in row["squad"] if not s["bench"]]
            row["playersLive"] = sum(1 for s in starters if s["state"] == "live")
            row["playersPlayed"] = sum(1 for s in starters if s["state"] == "done")
            row["playersLeft"] = sum(1 for s in starters if s["state"] == "upcoming")
            out["teams"].append(row)
        except Exception as exc:
            out["teams"].append({
                "game": "PRO", "id": t.get("id"), "name": t.get("label", "?"),
                "gwPoints": None, "totalPoints": None, "squad": [],
                "unavailable": True, "error": str(exc),
            })
    return out



# --------------------------------------------------------------------------
# Match events that move my players' scores
# --------------------------------------------------------------------------

# what we watch, and how each reads in the ticker
KINDS = [
    ("goal", "goals", "goal", "goals_scored"),
    ("assist", "assists", "assist", "assists"),
    ("bonus", "bonus", "bonus point", "bonus"),
    ("yellow", "yellow", "yellow card", "yellow_cards"),
    ("red", "red", "red card", "red_cards"),
    ("ownGoal", "ownGoals", "own goal", "own_goals"),
    ("penaltySave", "penaltySaves", "penalty save", "penalties_saved"),
    ("penaltyMiss", "penaltyMisses", "penalty miss", "penalties_missed"),
]

# Fantasy Pro League scoring, from the official rules at
# https://fantasy.proleague.be/info/rules (section 2.1). The Pro League feed
# gives no per-event points, unlike FPL, so discrete events are priced here.
# Note the differences from FPL: a yellow is -2 and a red -4.
JPL_POINTS = {
    "goal": {"GK": 10, "DEF": 6, "MID": 5, "FWD": 4},
    "assist": 3,
    "yellow": -2,
    "red": -4,
    "ownGoal": -2,
    "penaltySave": 5,
    "penaltyMiss": -3,
    "bonus": 3,   # "prestatiebonus"
}


def track_events(state):
    """Rebuild the whole event list from the current stats each run.

    An earlier version diffed against the previous reading, which meant any hiccup
    in the stored counters left events that had already happened permanently
    missing from the ticker. Deriving the full list every time is idempotent and
    self-healing; the only thing carried between runs is when each event was first
    seen, which is what stamps a live FPL event with the match clock.
    """
    gw = (state.get("fpl") or {}).get("gw")
    week = (state.get("pro") or {}).get("week")
    key = "gw%s-wk%s" % (gw, week)

    book = {"key": key, "firstSeen": {}}
    if os.path.exists(EVENTS):
        try:
            loaded = json.load(open(EVENTS))
            if loaded.get("key") == key:
                book = {"key": key, "firstSeen": loaded.get("firstSeen") or {}}
        except ValueError:
            pass

    first_seen = book["firstSeen"]
    # a cold start has no history, so everything looks new — worth noting so the
    # notifier does not announce the whole week at once
    cold_start = not first_seen
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    owners = {}
    for t in state["fpl"]["teams"] + ((state.get("pro") or {}).get("teams") or []):
        for p in t.get("squad", []):
            owners.setdefault(player_key(t, p), []).append({
                "team": t["name"],
                "game": t["game"],
                "multiplier": p.get("multiplier", 1),
                "bench": p.get("bench", False),
            })

    log, seen_players = [], set()
    for t in state["fpl"]["teams"] + ((state.get("pro") or {}).get("teams") or []):
        for p in t.get("squad", []):
            k = player_key(t, p)
            if k in seen_players:
                continue
            seen_players.add(k)

            for kind, field, label, identifier in KINDS:
                count = count_of(p, field)
                if count <= 0:
                    continue
                minutes = (p.get("minuteLog") or {}).get(kind) or []
                # bonus is one line for the running total, everything else one per occurrence
                occurrences = 1 if kind == "bonus" else count
                for i in range(occurrences):
                    eid = "%s:%s:%s:%s" % (k, kind, i, count if kind == "bonus" else "")
                    fresh = eid not in first_seen
                    if fresh:
                        first_seen[eid] = now
                    minute = (minutes[i] if i < len(minutes)
                              else (p.get("matchMinute") if fresh and p.get("state") == "live" else None))
                    log.append({
                        "id": eid,
                        "ts": first_seen[eid],
                        "backfilled": False,
                        "kind": kind,
                        "label": ("%s bonus point%s" % (count, "" if count == 1 else "s"))
                                 if kind == "bonus" else label,
                        "player": p["name"],
                        "club": p.get("club", ""),
                        "photo": p.get("photo"),
                        "opponent": p.get("opponent", ""),
                        "score": p.get("score"),
                        "at": happened_at(p.get("kickoff"), minute, first_seen[eid]),
                        "minute": minute,
                        "points": credit_for(t["game"], p, kind, identifier, count,
                                             count if kind == "bonus" else 1),
                        "teams": owners.get(k, []),
                    })

    log.sort(key=lambda e: e["at"], reverse=True)
    log = log[:60]

    # what appeared for the first time in this pass, for the notifier to announce
    announce = [] if cold_start else [e for e in log if e["ts"] == now]
    with open(NEW_EVENTS, "w") as fh:
        json.dump({"coldStart": cold_start, "events": announce}, fh, indent=1)

    # forget first-seen stamps for events that no longer exist
    live_ids = {e["id"] for e in log}
    book["firstSeen"] = {k: v for k, v in first_seen.items() if k in live_ids}
    with open(EVENTS, "w") as fh:
        json.dump(book, fh, indent=1)
    return log


def happened_at(kickoff, minute, fallback):
    """When an event actually occurred, in absolute time.

    Match minutes alone sort wrongly across matches that kicked off hours apart,
    so each event is placed at kickoff + minute. An event whose minute the feed
    does not publish sits at its own kickoff — the right neighbourhood, without
    inventing a minute it never gave us.
    """
    if not kickoff:
        return fallback
    try:
        start = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
    except ValueError:
        return fallback
    return (start + timedelta(minutes=minute or 0)).isoformat(timespec="seconds")


def player_key(team, player):
    return "%s:%s" % (team["game"], player.get("id") or player["name"])


def count_of(player, field):
    if field == "bonus":
        return player.get("bonus", 0) or 0
    return player.get(field, 0) or 0


def credit_for(game, player, kind, identifier, total, gained):
    """FPL publishes points per stat in its `explain` block, so its events are
    priced from the feed itself. The Pro League publishes no such figure, so
    those come from the official rules table."""
    if game == "FPL":
        credit = player.get("credit") or {}
        if identifier not in credit or not total:
            return None
        if kind == "bonus":
            # a bonus point is worth exactly one point, so a climb from 1 to 2
            # is +1 — not the new total
            return gained
        return round(credit[identifier] / total) * gained

    value = JPL_POINTS.get(kind)
    if isinstance(value, dict):
        return value.get(player.get("pos"))
    return value


def kickoff_time(stamp):
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def next_kickoff(state):
    """Earliest kickoff in either game that is not under way yet, this round or the
    next. A match the feed has not flagged as started stays in, even past its
    kickoff time, so the collector keeps watching until it does."""
    fpl, pro = state.get("fpl") or {}, state.get("pro") or {}
    pending = [kickoff_time(m.get("kickoff"))
               for m in ((fpl.get("matches") or []) + (fpl.get("upcoming") or [])
                         + (pro.get("matches") or []) + (pro.get("upcoming") or []))
               if not m.get("started")]
    # a postponed match can keep its old kickoff and never start; let it go
    stale = datetime.now(timezone.utc) - WATCH_AHEAD
    pending = [k for k in pending if k and k > stale]
    return min(pending).isoformat(timespec="seconds") if pending else None


# A match never runs this long past its kickoff; one that has not started by
# then has been postponed.
WATCH_AHEAD = timedelta(hours=3)

# How far ahead a kickoff keeps the collector up. GitHub's cron cannot be relied
# on to start a run before a matchday (on Sunday 11 October it fired at 22:52
# and 01:22, then not again until long after the 11:30 kickoff), so the run that
# covers one day waits through the night for the next. Thirty hours spans the
# longest gap inside a round: Sunday evening to Monday's late kickoff.
STAY_UP = timedelta(hours=30)


def pace():
    """How long the publisher should sleep before the next reading: a minute while
    anything is live, up to the next kickoff when one is due, otherwise "stop".
    With a kickoff hours away it reads every half hour, enough to keep the page
    and the deadline current overnight. No reading at all means no pass has
    worked yet, so try again in a minute."""
    if not os.path.exists(STATE):
        return 60
    with open(STATE) as fh:
        state = json.load(fh)
    if state.get("live"):
        return 60
    kickoff = kickoff_time(state.get("nextKickoff"))
    if kickoff is None:
        return "stop"
    until = kickoff - datetime.now(timezone.utc)
    if until > STAY_UP:
        return "stop"
    longest = 300 if until <= WATCH_AHEAD else 1800
    return int(min(longest, max(60, until.total_seconds())))


# --------------------------------------------------------------------------

def main():
    if "--pace" in sys.argv:
        print(pace())
        return 0
    if not os.path.exists(CONFIG):
        print(f"missing {CONFIG} — copy config.example.json and fill in the ids", file=sys.stderr)
        return 2
    with open(CONFIG) as fh:
        cfg = json.load(fh)

    try:
        with open(STATE) as fh:
            previous = json.load(fh)
    except Exception:
        previous = {}

    def keep(name, build):
        # One source failing (FPL mid-update, say) should not blank the page or
        # stop the other source refreshing: carry the last good block forward.
        try:
            return build()
        except Exception as exc:
            if not previous.get(name):
                raise
            print(f"{name} read failed, keeping last reading: {exc}", file=sys.stderr)
            return dict(previous[name], stale=str(exc)[:160])

    state = {
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fpl": keep("fpl", lambda: fpl_block([t for t in cfg.get("fpl", []) if t.get("entry")])),
        "pro": keep("pro", lambda: pro_block(cfg.get("proleague"))),
    }

    try:
        state["ticker"] = track_events(state)
    except Exception as exc:
        state["ticker"] = []
        state["tickerError"] = str(exc)

    # Pro League "started" is only the kickoff time passing, so a postponed match
    # would read as live for good, and keep the collector up with it. No match
    # runs three hours past its kickoff.
    stale = datetime.now(timezone.utc) - WATCH_AHEAD
    live = state["fpl"]["anyLive"] or any(
        m.get("started") and not m.get("finished")
        and (kickoff_time(m.get("kickoff")) or stale) > stale
        for m in ((state["pro"] or {}).get("matches") or [])
    )
    state["live"] = live
    state["nextKickoff"] = next_kickoff(state)

    if "--gate" in sys.argv and not live:
        print("NOOP")
        return 0

    with open(STATE, "w") as fh:
        json.dump(state, fh, indent=1)

    rows = state["fpl"]["teams"] + ((state["pro"] or {}).get("teams") or [])
    summary = ", ".join(f"{t['name']}: {t['gwPoints']}" for t in rows)
    print(f"{'LIVE' if live else 'IDLE'} {STATE} | {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
