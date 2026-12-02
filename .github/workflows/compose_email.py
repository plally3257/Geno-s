import os, requests, datetime, sys, time, numpy as np
from jinja2 import Template

# =========================
# Utilities & configuration
# =========================

def fail(msg):
    print(f"[ERROR] {msg}", file=sys.stderr)
    sys.exit(1)

# Required env vars
for req in ["LEAGUE_ID", "ESPN_S2", "SWID"]:
    if not os.environ.get(req):
        fail(f"Missing env var {req}. Add it under GitHub Secrets.")

LEAGUE_ID = os.environ["LEAGUE_ID"]
SEASON = os.environ.get("SEASON")
WEEK = os.environ.get("WEEK")
ESPN_S2 = os.environ["ESPN_S2"]
SWID = os.environ["SWID"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://fantasy.espn.com",
    "Referer": f"https://fantasy.espn.com/football/league?leagueId={LEAGUE_ID}",
    "Connection": "keep-alive",
    "x-fantasy-source": "kona",
    "x-fantasy-platform": "kona-PROD",
}

LINEUP_SLOT_BENCH = 20  # ESPN bench slot id
POS_QB = 0
POS_WR = 4  # ESPN Wide Receiver position id
POS_RB = 2
POS_DST = 16
POS_K = 17   # Kicker
POS_TE = 6   # Tight End
LINEUP_SLOT_FLEX = 23   # ESPN RB/WR/TE FLEX lineup slot id
LINEUP_SLOT_IR = 21     # Injured reserve; not a starter

LOGO_URL = (
    os.environ.get("HEADER_IMG_URL")  # preferred (matches workflow)
    or os.environ.get("LOGO_URL")     # backward compatibility
)
if not LOGO_URL:
    _repo = os.environ.get("GITHUB_REPOSITORY")
    _branch = os.environ.get("GITHUB_REF_NAME", "main")
    _path = os.environ.get("LOGO_PATH", "assets/genosmith.PNG")
    if _repo:
        LOGO_URL = f"https://raw.githubusercontent.com/{_repo}/{_branch}/{_path}"

# ============
# HTTP helpers
# ============

def _try_fetch(session, url, params, cookies):
    r = session.get(url, params=params, cookies=cookies, timeout=30)
    ct = r.headers.get("Content-Type", "").lower()
    print(f"[INFO] HTTP {r.status_code}  content-type={ct}  url={r.url}")
    if "application/json" not in ct:
        snippet = (r.text or "")[:300].replace("\n", " ")
        print(f"[WARN] Non-JSON response snippet: {snippet}", file=sys.stderr)
    return r

# =====================
# ESPN data fetching
# =====================

def espn_fetch_jsons(league_id, season, week):
    """
    Returns a dict with keys:
      - scoreboard: schedule + maybe teams
      - teams: teams (ensured)
      - boxscore: schedule with roster entries for the scoring period, when available
    """
    cookies = {"espn_s2": ESPN_S2, "SWID": SWID}
    s = requests.Session()
    s.headers.update(HEADERS)

    hosts = [
        f"https://fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{league_id}",
        f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{league_id}",
    ]

    out = {"scoreboard": None, "teams": None, "boxscore": None}

    # 1) Scoreboard (mMatchupScore)
    for host in hosts:
        print(f"[INFO] Trying scoreboard host: {host}")
        for i in range(3):
            r = _try_fetch(s, host, {"view": "mMatchupScore", "scoringPeriodId": str(week)}, cookies)
            if r.status_code == 200 and r.headers.get("Content-Type", "").lower().startswith("application/json"):
                out["scoreboard"] = r.json()
                break
            time.sleep(1 + i)
        if out["scoreboard"] is not None:
            break

    if out["scoreboard"] is None:
        fail("Could not fetch scoreboard JSON (mMatchupScore).")

    # 2) Teams (mTeam) if not present
    if "teams" not in out["scoreboard"] or not out["scoreboard"].get("teams"):
        for host in hosts:
            print(f"[INFO] Fetching teams via mTeam: {host}")
            r = _try_fetch(s, host, {"view": "mTeam"}, cookies)
            if r.status_code == 200 and r.headers.get("Content-Type", "").lower().startswith("application/json"):
                out["teams"] = r.json().get("teams", [])
                break
    else:
        out["teams"] = out["scoreboard"].get("teams", [])

    # 3) Boxscore (mMatchup) for lineups/players (best-effort; may not exist in all leagues)
    for host in hosts:
        print(f"[INFO] Fetching boxscore via mMatchup: {host}")
        r = _try_fetch(
            s,
            host,
            {
                "view": ["mMatchupScore", "mScoreboard"] if int(week) == 12 else "mMatchup",
                "scoringPeriodId": str(week),
            },
            cookies,
        )
        if r.status_code == 200 and r.headers.get("Content-Type", "").lower().startswith("application/json"):
            out["boxscore"] = r.json()
            break

    return out

# =================
# Transformations
# =================

def _team_display_name(t: dict) -> str:
    loc = (t.get("location") or "").strip()
    nick = (t.get("nickname") or "").strip()
    nm = (t.get("name") or "").strip()
    abbr = (t.get("abbrev") or "").strip()
    tid = t.get("id")
    if loc or nick:
        return f"{loc} {nick}".strip()
    if nm:
        return nm
    if abbr:
        return abbr
    return f"Team {tid}" if tid is not None else "Team"

def build_team_logo_map(teams: list[dict]) -> dict:
    """
    Map display-name -> logo URL from ESPN team objects.
    """
    logo_map = {}
    for t in teams or []:
        name = _team_display_name(t)
        logo = t.get("logo") or t.get("logoUrl") or t.get("logo_url")
        if name and logo:
            logo_map[name] = logo
    return logo_map

def summarize_matchups(scoreboard, teams, week):
    team_map = {t.get("id"): _team_display_name(t) for t in (teams or []) if t.get("id") is not None}
    print(f"[INFO] Built team name map for {len(team_map)} teams")

    matchups = []
    for m in (scoreboard.get("schedule") or []):
        if m.get("matchupPeriodId") != int(week):
            continue
        if "away" not in m or "home" not in m:
            continue
        hid = m["home"]["teamId"]
        aid = m["away"]["teamId"]
        home_pts = float(m["home"].get("totalPoints", 0) or 0)
        away_pts = float(m["away"].get("totalPoints", 0) or 0)

        winner_flag = (m.get("winner") or "UNDECIDED").upper()
        if winner_flag == "HOME" and home_pts != away_pts:
            winner = "home"
        elif winner_flag == "AWAY" and home_pts != away_pts:
            winner = "away"
        elif home_pts > away_pts:
            winner = "home"
        elif away_pts > home_pts:
            winner = "away"
        else:
            winner = "tie" if home_pts == away_pts and winner_flag != "UNDECIDED" else "undecided"

        matchups.append({
            "home_id": hid,
            "away_id": aid,
            "home": team_map.get(hid, f"Team {hid}"),
            "away": team_map.get(aid, f"Team {aid}"),
            "home_pts": round(home_pts, 2),
            "away_pts": round(away_pts, 2),
            "winner": winner,
            "abs_margin": round(abs(home_pts - away_pts), 2),
        })
    return matchups

def extract_standings(teams):
    def get_record_fields(t: dict):
        rec = (t.get("record") or {}).get("overall") or {}
        wins = rec.get("wins")
        losses = rec.get("losses")
        ties = rec.get("ties")
        points_against = rec.get("pointsAgainst") if isinstance(rec, dict) else None
        # fallbacks
        wins = t.get("overallWins", wins)
        losses = t.get("overallLosses", losses)
        ties = t.get("overallTies", ties)
        return (int(wins or 0), int(losses or 0), int(ties or 0), float(points_against or 0))

    def get_points_for(t: dict) -> float:
        pf = t.get("points")
        if isinstance(pf, (int, float)):
            return float(pf)
        if isinstance(pf, dict):
            val = pf.get("scored")
            if isinstance(val, (int, float)):
                return float(val)
        vbs = t.get("valuesByStat") or {}
        stat0 = vbs.get("0")
        if isinstance(stat0, (int, float)):
            return float(stat0)
        return 0.0

    logo_overrides = {
        "unemployed clowns": (
            "https://raw.githubusercontent.com/"
            "plally3257/Geno-s/main/assets/unemployed-clowns.png"
        ),
        "make america's team great again": (
            "https://raw.githubusercontent.com/"
            "plally3257/Geno-s/main/assets/"
            "Make%20America%27s%20Team%20Great%20Again.png"
        ),
    }

    championship_markers = {
        "make america's team great again": "🏆",
        "highland fc": "🏆",
        "horsey knights": "🏆🏆",
        "jobu's rum runners": "🏆🏆*",
        "time for number seven": "🏆",
        "steve's super team": "🏆",
        "sir corgs a lot": "🏆",
    }

    rows = []
    for t in (teams or []):
        name = _team_display_name(t)
        wins, losses, ties, pa = get_record_fields(t)
        pf = round(get_points_for(t), 2)
        rows.append({
            "name": name,
            "championship_marker": championship_markers.get(
                " ".join(name.split()).casefold(),
            ),
            "logo": logo_overrides.get(
                name.strip().casefold(),
                t.get("logo"),
            ),
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "points_for": pf,
            "points_against": round(pa, 2),
        })
    rows.sort(key=lambda r: (r["wins"], r["points_for"]), reverse=True)
    return rows

def build_real_playoff_bracket(season: int, teams: list[dict], current_week: int | None = None) -> list[dict]:
    """
    Pulls the *actual* ESPN playoff schedule (winners & consolation brackets)
    using the mMatchup view, and returns rows for the email template.

    IMPORTANT: If current_week is provided, we prefer to show the *next* playoff
    matchup week (matchupPeriodId == current_week+1), falling back to the earliest
    playoff week >= current_week+1. This prevents showing already-played Round 1.
    """
    cookies = {"espn_s2": ESPN_S2, "SWID": SWID}
    s = requests.Session()
    s.headers.update(HEADERS)

    base = f"https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}/segments/0/leagues/{LEAGUE_ID}"
    r = _try_fetch(s, base, {"view": "mMatchup"}, cookies)
    if r.status_code != 200:
        return []

    data = r.json() or {}
    schedule = data.get("schedule") or []
    if not schedule:
        return []

    team_map = {t.get("id"): _team_display_name(t) for t in (teams or []) if t.get("id") is not None}
    logo_map = build_team_logo_map(teams)

    playoff_games = []
    for m in schedule:
        tier = m.get("playoffTierType")
        if not tier or str(tier).upper() == "NONE":
            continue

        home = m.get("home") or {}
        away = m.get("away") or {}
        hid = home.get("teamId")
        aid = away.get("teamId")
        if hid is None or aid is None:
            continue

        round_id = m.get("playoffMatchupPeriodId") or m.get("matchupPeriodId")
        if round_id is None:
            continue

        mpid = m.get("matchupPeriodId")
        mpid = int(mpid) if isinstance(mpid, (int, float)) else None

        home_pts = float(home.get("totalPoints", 0) or 0)
        away_pts = float(away.get("totalPoints", 0) or 0)
        winner_flag = (m.get("winner") or "").upper()

        if winner_flag in ("HOME", "AWAY") and home_pts != away_pts:
            status = "Final"
            result_tag = "FINAL"
        elif home_pts == 0 and away_pts == 0:
            status = "Not started"
            result_tag = "UPCOMING"
        else:
            status = "In progress"
            result_tag = "LIVE"

        team1_name = team_map.get(hid, f"Team {hid}")
        team2_name = team_map.get(aid, f"Team {aid}")

        playoff_games.append({
            "round_id": int(round_id),
            "matchup_period_id": mpid,
            "tier_raw": str(tier),
            "team1": team1_name,
            "team2": team2_name,
            "team1_logo": logo_map.get(team1_name),
            "team2_logo": logo_map.get(team2_name),
            "home_pts": home_pts,
            "away_pts": away_pts,
            "status": status,
            "result_tag": result_tag,
        })

    if not playoff_games:
        return []

    # ✅ NEW: pick the next playoff matchup week relative to the recap email week
    if current_week is not None:
        next_week = int(current_week) + 1
        with_mpid = [g for g in playoff_games if isinstance(g.get("matchup_period_id"), int)]

        exact = [g for g in with_mpid if g["matchup_period_id"] == next_week]
        if exact:
            playoff_games = exact
        else:
            future = [g for g in with_mpid if g["matchup_period_id"] >= next_week]
            if future:
                target = min(g["matchup_period_id"] for g in future)
                playoff_games = [g for g in future if g["matchup_period_id"] == target]
            else:
                # fallback: last playoff week available
                if with_mpid:
                    target = max(g["matchup_period_id"] for g in with_mpid)
                    playoff_games = [g for g in with_mpid if g["matchup_period_id"] == target]

    # Map round IDs to nice labels
    round_ids = sorted({g["round_id"] for g in playoff_games})
    round_labels = {}
    n_rounds = len(round_ids)
    for idx, rid in enumerate(round_ids, start=1):
        if n_rounds == 3:
            names = {1: "Quarterfinals", 2: "Semifinals", 3: "Final"}
        elif n_rounds == 2:
            names = {1: "Semifinals", 2: "Final"}
        else:
            names = {1: "Playoffs"}
        round_labels[rid] = names.get(idx, f"Round {idx}")

    def tier_label(tier_raw: str) -> str:
        t = tier_raw.upper()
        if "WINNER" in t:
            return "Championship (Winners Bracket)"
        if "LOSER" in t or "CONS" in t:
            return "Consolation"
        return tier_raw

    rows = []
    for g in playoff_games:
        score = ""
        if g["home_pts"] or g["away_pts"]:
            score = f"{g['team2']} {g['away_pts']:.1f} – {g['team1']} {g['home_pts']:.1f}"

        label = tier_label(g["tier_raw"])
        rows.append({
            "round": round_labels.get(g["round_id"], f"Round {g['round_id']}"),
            "tier": label,
            "team1": g["team1"],
            "team2": g["team2"],
            "team1_logo": g["team1_logo"],
            "team2_logo": g["team2_logo"],
            "score": score,
            "status": g["status"],
            "result_tag": g["result_tag"],
            "_tier_order": 0 if "Championship" in label else 1,
            "_mpid": g.get("matchup_period_id") or 999,
        })

    rows.sort(key=lambda x: (x["_mpid"], x["_tier_order"], x["team1"]))
    for r in rows:
        r.pop("_tier_order", None)
        r.pop("_mpid", None)
    return rows

def build_playoff_preview_from_standings(
    standings: list[dict],
    teams: list[dict] | None = None,
    num_seeds: int = 6
) -> list[dict]:
    """
    Projected 6-team winner's bracket from standings:

      #1  BYE
      #5  @ #4
      #6  @ #3
      #2  BYE

    Returns rows shaped like build_real_playoff_bracket, plus:
      team1_seed / team2_seed
      team1_record / team2_record
    """
    if not standings or len(standings) < num_seeds:
        return []

    seeds = standings[:num_seeds]

    def rec_str(row):
        w = row.get("wins", 0)
        l = row.get("losses", 0)
        t = row.get("ties", 0)
        if t:
            return f"{w}-{l}-{t}"
        return f"{w}-{l}"

    name_to_logo = build_team_logo_map(teams or [])

    def team_info(seed_idx: int):
        row = seeds[seed_idx - 1]
        name = row["name"]
        return {
            "name": name,
            "seed": seed_idx,
            "record": rec_str(row),
            "logo": name_to_logo.get(name),
        }

    rows: list[dict] = []

    t1 = team_info(1)
    rows.append({
        "round": "Round 1",
        "tier": "Projected Winner's Bracket",
        "team1": t1["name"],
        "team2": None,
        "team1_logo": t1["logo"],
        "team2_logo": None,
        "team1_seed": t1["seed"],
        "team2_seed": None,
        "team1_record": t1["record"],
        "team2_record": None,
        "score": "",
        "status": "BYE",
        "result_tag": "PROJ",
    })

    t4 = team_info(4)
    t5 = team_info(5)
    rows.append({
        "round": "Round 1",
        "tier": "Projected Winner's Bracket",
        "team1": t5["name"],
        "team2": t4["name"],
        "team1_logo": t5["logo"],
        "team2_logo": t4["logo"],
        "team1_seed": t5["seed"],
        "team2_seed": t4["seed"],
        "team1_record": t5["record"],
        "team2_record": t4["record"],
        "score": "",
        "status": "Projected matchup",
        "result_tag": "PROJ",
    })

    t3 = team_info(3)
    t6 = team_info(6)
    rows.append({
        "round": "Round 1",
        "tier": "Projected Winner's Bracket",
        "team1": t6["name"],
        "team2": t3["name"],
        "team1_logo": t6["logo"],
        "team2_logo": t3["logo"],
        "team1_seed": t6["seed"],
        "team2_seed": t3["seed"],
        "team1_record": t6["record"],
        "team2_record": t3["record"],
        "score": "",
        "status": "Projected matchup",
        "result_tag": "PROJ",
    })

    t2 = team_info(2)
    rows.append({
        "round": "Round 1",
        "tier": "Projected Winner's Bracket",
        "team1": t2["name"],
        "team2": None,
        "team1_logo": t2["logo"],
        "team2_logo": None,
        "team1_seed": t2["seed"],
        "team2_seed": None,
        "team1_record": t2["record"],
        "team2_record": None,
        "score": "",
        "status": "BYE",
        "result_tag": "PROJ",
    })

    return rows

def compute_waiver_order(teams: list[dict], standings: list[dict]) -> list[dict]:
    """
    Returns a list of {rank:int, name:str}. Tries to use ESPN's waiver priority
    from team objects; if unavailable, falls back to inverse standings.
    """
    if not teams:
        return []

    def team_name(t):
        return _team_display_name(t)

    def get_priority(t):
        for k in ("waiverRank", "waiverPriority", "waiverOrder", "acquisitionOrder"):
            v = t.get(k)
            if isinstance(v, (int, float)):
                return int(v)
        return None

    pri_rows = []
    for t in teams:
        pri = get_priority(t)
        if pri is not None:
            pri_rows.append({"name": team_name(t), "priority": pri})
    if pri_rows and len(pri_rows) >= max(1, len(teams) // 2):
        pri_rows.sort(key=lambda r: r["priority"])
        for i, r in enumerate(pri_rows, start=1):
            r["rank"] = i
        return [{"rank": r["rank"], "name": r["name"]} for r in pri_rows]

    if standings:
        inv = sorted(standings, key=lambda r: (r["wins"], r["points_for"]))
        return [{"rank": i, "name": r["name"]} for i, r in enumerate(inv, start=1)]

    alpha = sorted([team_name(t) for t in teams])
    return [{"rank": i, "name": nm} for i, nm in enumerate(alpha, start=1)]

# ==========================
# Build week/player details
# ==========================

def _safe_entries(side):
    if not isinstance(side, dict):
        return []
    r = side.get("rosterForCurrentScoringPeriod") or side.get("rosterForMatchupPeriod")
    entries = (r or {}).get("entries") if isinstance(r, dict) else None
    return entries or []

def build_week_stats_from_boxscore(boxscore, teams, week):
    if not isinstance(boxscore, dict):
        return None

    team_map = {t.get("id"): _team_display_name(t) for t in (teams or []) if t.get("id") is not None}
    rows = []
    wk = int(week)

    def _extract_points(e, ppe, player, wk_local):
        for k in ("appliedStatTotal", "appliedTotal", "points", "totalPoints"):
            v = e.get(k)
            if isinstance(v, (int, float)):
                return float(v)
        if isinstance(ppe, dict):
            for k in ("appliedStatTotal", "appliedTotal", "points", "totalPoints"):
                v = ppe.get(k)
                if isinstance(v, (int, float)):
                    return float(v)
        stats = (player or {}).get("stats")
        if isinstance(stats, list):
            for st in stats:
                try:
                    if int(st.get("scoringPeriodId")) == wk_local and st.get("statSourceId") in (0,):
                        val = st.get("appliedTotal") or st.get("appliedStatTotal") or st.get("points")
                        if isinstance(val, (int, float)):
                            return float(val)
                except Exception:
                    continue
        apps = e.get("appliedStats")
        if isinstance(apps, dict):
            total = 0.0
            any_num = False
            for v in apps.values():
                if isinstance(v, (int, float)):
                    total += float(v)
                    any_num = True
            if any_num:
                return total
        return 0.0

    def _extract_proj(e, ppe, player, wk_key):
        for record in (player, ppe):
            for stat in record.get("stats") or []:
                if (
                    str(stat.get("scoringPeriodId")) != wk_key
                    or str(stat.get("statSourceId")) != "1"
                ):
                    continue
                for key in ("appliedTotal", "appliedStatTotal"):
                    value = stat.get(key)
                    if isinstance(value, (int, float)):
                        return float(value)

        for record in (e, ppe):
            ratings = record.get("ratings") or {}
            weekly_ratings = ratings.get(wk_key) or {}
            for key in (
                "totalProjection",
                "totalProjectedPoints",
                "totalProjectPoints",
                "totalProjectionPoints",
            ):
                value = weekly_ratings.get(key)
                if isinstance(value, (int, float)):
                    return float(value)

        for key in ("projectedPoints", "projectedTotal", "pointsProjected"):
            value = e.get(key)
            if isinstance(value, (int, float)):
                return float(value)
        return None

    def parse_entries(e_list):
        out = []
        wk_key = str(wk)
        for e in (e_list or []):
            try:
                ppe = e.get("playerPoolEntry", {}) if isinstance(e, dict) else {}
                player = ppe.get("player", {}) if isinstance(ppe, dict) else {}
                full = player.get("fullName") or player.get("name") or "Player"
                posId = player.get("defaultPositionId")
                slotId = e.get("lineupSlotId")

                pts = _extract_points(e, ppe, player, wk)
                proj = _extract_proj(e, ppe, player, wk_key)

                out.append({
                    "name": full,
                    "posId": posId,
                    "slotId": slotId,
                    "points": round(float(pts), 2),
                    "proj": float(proj) if isinstance(proj, (int, float)) else None,
                })
            except Exception:
                continue
        return out

    def _safe_entries(side):
        if not isinstance(side, dict):
            return []
        current = side.get("rosterForCurrentScoringPeriod") or {}
        matchup = side.get("rosterForMatchupPeriod") or {}
        return current.get("entries") or matchup.get("entries") or []

    for m in (boxscore.get("schedule") or []):
        if m.get("matchupPeriodId") != wk:
            continue
        home = m.get("home") or {}
        away = m.get("away") or {}
        hid, aid = home.get("teamId"), away.get("teamId")

        h_entries = parse_entries(_safe_entries(home))
        a_entries = parse_entries(_safe_entries(away))

        EXCLUDE = {LINEUP_SLOT_BENCH, LINEUP_SLOT_IR}
        h_starters = [x for x in h_entries if x.get("slotId") not in EXCLUDE]
        h_bench = [x for x in h_entries if x.get("slotId") in EXCLUDE]
        a_starters = [x for x in a_entries if x.get("slotId") not in EXCLUDE]
        a_bench = [x for x in a_entries if x.get("slotId") in EXCLUDE]

        hpts = float(home.get("totalPoints", 0) or 0)
        apts = float(away.get("totalPoints", 0) or 0)
        margin = abs(hpts - apts)
        winner = "home" if hpts > apts else ("away" if apts > hpts else "tie")

        def sum_proj(starters):
            if not starters or any(p["proj"] is None for p in starters):
                return None
            return round(sum(p["proj"] for p in starters), 2)

        rows.append({
            "team": team_map.get(hid, f"Team {hid}"),
            "pts": round(hpts, 2),
            "opp": team_map.get(aid, f"Team {aid}"),
            "opp_pts": round(apts, 2),
            "won": winner == "home",
            "abs_margin": round(margin, 2),
            "starters": h_starters,
            "bench": h_bench,
            "proj": sum_proj(h_starters),
        })
        rows.append({
            "team": team_map.get(aid, f"Team {aid}"),
            "pts": round(apts, 2),
            "opp": team_map.get(hid, f"Team {hid}"),
            "opp_pts": round(hpts, 2),
            "won": winner == "away",
            "abs_margin": round(margin, 2),
            "starters": a_starters,
            "bench": a_bench,
            "proj": sum_proj(a_starters),
        })

    return rows

# ======================
# Weekly challenge logic
# ======================

def compute_week_challenge(week: int, matchups, standings, week_rows):
    """
    Returns dict {title:'Weekly Challenge Winner', winner:'Team ...', detail:'...'} or None.
    Implements your updated rotation for Weeks 1–17.
    """

    def highest_scoring_team():
        all_rows = []
        for m in matchups:
            all_rows.append({"team": m["home"], "pts": m["home_pts"]})
            all_rows.append({"team": m["away"], "pts": m["away_pts"]})
        if not all_rows:
            return None
        row = max(all_rows, key=lambda r: r["pts"])
        return ("Highest Scoring Team", row["team"], f"{row['pts']} pts")

    def team_with_highest_scoring_player_starters_incl_dst():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("starters") or []):
                pts = p.get("points", 0)
                if best is None or pts > best["points"]:
                    best = {"team": r["team"], "player": p.get("name", "Player"), "points": pts}
        if not best:
            return None
        return ("Highest scoring player (starter, D/ST incl.)", best["team"], f"{best['player']} — {best['points']} pts")

    def team_with_highest_scoring_bench_player():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("bench") or []):
                pts = p.get("points", 0)
                if best is None or pts > best["points"]:
                    best = {
                        "team": r["team"],
                        "player": p.get("name", "Player"),
                        "points": pts,
                    }
        if best is None:
            return None
        return (
            "Highest Scoring Bench Player",
            best["team"],
            f"{best['player']} — {best['points']} pts",
        )

    def smallest_margin_of_victory():
        winners = [m for m in matchups if m["winner"] in ("home", "away")]
        if not winners:
            return None
        m = min(winners, key=lambda x: x["abs_margin"])
        win_team = m["home"] if m["winner"] == "home" else m["away"]
        return ("Smallest margin of victory", win_team, f"margin {m['abs_margin']}")

    def widest_margin_of_victory():
        winners = [m for m in matchups if m["winner"] in ("home", "away")]
        if not winners:
            return None
        m = max(winners, key=lambda x: x["abs_margin"])
        win_team = m["home"] if m["winner"] == "home" else m["away"]
        return ("Widest margin of victory", win_team, f"margin {m['abs_margin']}")

    def highest_scoring_starting_k():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("starters") or []):
                if p.get("slotId") == POS_K:
                    pts = p.get("points", 0)
                    if best is None or pts > best["points"]:
                        best = {"team": r["team"], "player": p.get("name", "K"), "points": pts}
        if not best:
            return None
        return ("Highest scoring starting K", best["team"], f"{best['player']} — {best['points']} pts")

    def highest_scoring_starting_qb():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("starters") or []):
                if p.get("slotId") == POS_QB:
                    pts = p.get("points", 0)
                    if best is None or pts > best["points"]:
                        best = {"team": r["team"], "player": p.get("name", "QB"), "points": pts}
        if not best:
            return None
        return ("Highest scoring starting QB", best["team"], f"{best['player']} — {best['points']} pts")

    def most_points_scored_in_losing_effort():
        rows = []
        for m in matchups:
            if m["winner"] == "home":
                rows.append({"team": m["away"], "pts": m["away_pts"]})
            elif m["winner"] == "away":
                rows.append({"team": m["home"], "pts": m["home_pts"]})
        if not rows:
            return None
        r = max(rows, key=lambda x: x["pts"])
        return ("Most points in a losing effort", r["team"], f"{r['pts']} pts")

    def first_place_after_week9():
        if week < 9 or not standings:
            return None
        top = standings[0]
        ties = f"-{top['ties']}" if top.get("ties") else ""
        return ("First place overall (after 9 weeks)", top["name"], f"{top['wins']}-{top['losses']}{ties}, PF {top['points_for']}")

    def team_with_dst_most_points():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("starters") or []):
                if p.get("posId") == POS_DST:
                    pts = p.get("points", 0)
                    if best is None or pts > best["points"]:
                        best = {"team": r["team"], "player": p.get("name", "D/ST"), "points": pts}
        if not best:
            return None
        return ("D/ST with most points", best["team"], f"{best['player']} — {best['points']} pts")

    def highest_combined_starting_rb_points_incl_flex():
        if not week_rows:
            return None
        best_team = None
        best_sum = -1.0
        for r in week_rows:
            total = 0.0
            for p in (r.get("starters") or []):
                if p.get("posId") == POS_RB:
                    total += float(p.get("points", 0) or 0)
            if total > best_sum:
                best_sum = total
                best_team = r["team"]
        if best_team is None:
            return None
        return ("Highest combined starting RB points (FLEX incl.)", best_team, f"{round(best_sum, 2)} pts")

    def team_closest_to_projected_total():
        if not week_rows or len(week_rows) != 2 * len(matchups):
            return None

        title = "Closest to projected total"
        incomplete = [row for row in week_rows if row["proj"] is None]
        if incomplete:
            for row in incomplete:
                missing = [
                    p["name"] for p in row["starters"] if p["proj"] is None
                ]
                detail = ", ".join(missing) or "no starters returned"
                print(
                    f"[WARN] Week {week} projections missing for {row['team']}: {detail}",
                    file=sys.stderr,
                )
            return (title, "Projections unavailable", "Incomplete starting-lineup data")

        def projection_gap(row):
            return abs(round(row["pts"] * 100) - round(row["proj"] * 100))

        best = min(week_rows, key=projection_gap)
        return (
            title,
            best["team"],
            f"diff {projection_gap(best) / 100:.2f} "
            f"(proj {best['proj']:.2f} vs {best['pts']:.2f})",
        )

    def most_points_against_cumulative():
        if not standings:
            return None
        r = max(standings, key=lambda t: t.get("points_against", 0))
        pa = r.get("points_against", 0)
        return ("Most points against (season)", r["name"], f"{pa} against")

    def lowest_scoring_team():
        all_rows = []
        for m in matchups:
            all_rows.append({"team": m["home"], "pts": m["home_pts"]})
            all_rows.append({"team": m["away"], "pts": m["away_pts"]})
        if not all_rows:
            return None
        row = min(all_rows, key=lambda r: r["pts"])
        return ("Lowest weekly score", row["team"], f"{row['pts']} pts")

    def highest_scoring_flex():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("starters") or []):
                if p.get("slotId") == LINEUP_SLOT_FLEX:
                    pts = p.get("points", 0)
                    if best is None or pts > best["points"]:
                        best = {"team": r["team"], "player": p.get("name", "FLEX"), "points": pts}
        if not best:
            return None
        return ("Highest scoring FLEX", best["team"], f"{best['player']} — {best['points']} pts")

    def highest_scoring_te():
        if not week_rows:
            return None
        best = None
        for r in week_rows:
            for p in (r.get("starters") or []):
                if p.get("posId") == POS_TE:
                    pts = p.get("points", 0)
                    if best is None or pts > best["points"]:
                        best = {"team": r["team"], "player": p.get("name", "TE"), "points": pts}
        if not best:
            return None
        return ("Highest scoring TE", best["team"], f"{best['player']} — {best['points']} pts")

    def first_team_out_overall():
        if not standings or len(standings) < 7:
            return None
        t = standings[6]
        rec = f"{t['wins']}-{t['losses']}" + (f"-{t['ties']}" if t.get("ties") else "")
        return ("First Team Out", t["name"], f"7th place • {rec}, PF {t['points_for']}")

    mapping = {
        1: highest_scoring_team,
        2: team_with_highest_scoring_player_starters_incl_dst,
        3: team_with_highest_scoring_bench_player,
        4: smallest_margin_of_victory,
        5: widest_margin_of_victory,
        6: highest_scoring_starting_k,
        7: highest_scoring_starting_qb,
        8: most_points_scored_in_losing_effort,
        9: first_place_after_week9,
        10: team_with_dst_most_points,
        11: highest_combined_starting_rb_points_incl_flex,
        12: team_closest_to_projected_total,
        13: most_points_against_cumulative,
        14: lowest_scoring_team,
        15: highest_scoring_flex,
        16: highest_scoring_te,
        17: first_team_out_overall,
    }

    fn = mapping.get(int(week))
    if not fn:
        return None
    try:
        res = fn() if callable(fn) else None
        if not res:
            return None
        title, winner, detail = res
        return {
            "title": "Weekly Challenge Winner",
            "winner": winner,
            "detail": detail,
            "subtitle": title,
        }
    except Exception as e:
        print(f"[WARN] Challenge computation failed: {e}", file=sys.stderr)
        return None

# ============================
# Upcoming challenge (new)
# ============================

def get_challenge_title_by_week(week: int) -> str | None:
    titles = {
        1: "Highest scoring team",
        2: "Highest scoring player (starter, D/ST incl.)",
        3: "Highest scoring bench player",
        4: "Smallest margin of victory",
        5: "Widest margin of victory",
        6: "Highest scoring starting K",
        7: "Highest scoring starting QB",
        8: "Most points in a losing effort",
        9: "First place overall (after 9 weeks)",
        10: "D/ST with most points",
        11: "Highest combined starting RB points",
        12: "Closest to projected total",
        13: "Most points against (season)",
        14: "Lowest weekly score",
        15: "Highest scoring FLEX",
        16: "Highest scoring TE",
        17: "First Team Out",
    }
    return titles.get(int(week))

def describe_upcoming_challenge(current_week: int) -> dict | None:
    next_week = int(current_week) + 1
    title = get_challenge_title_by_week(next_week)
    if not title:
        return None
    return {
        "label": f"Next Week's Challenge (Week {next_week})",
        "subtitle": title,
    }

# ============================
# Power rankings (new)
# ============================

def compute_power_rankings(scoreboard, teams, standings, current_week):
    """
    Calculate Massey ratings using completed ESPN matchups through
    the selected week. Least-squares is used because early-season
    schedules may not form a fully connected matrix.
    """
    if not standings:
        return []

    team_map = {
        t["id"]: _team_display_name(t)
        for t in (teams or [])
        if t.get("id") is not None
    }

    team_ids = sorted(team_map)
    team_to_idx = {
        team_id: idx
        for idx, team_id in enumerate(team_ids)
    }

    num_teams = len(team_ids)
    if num_teams == 0:
        return []

    massey_matrix = np.zeros((num_teams, num_teams))
    margin_vector = np.zeros(num_teams)
    completed_games = 0

    for game in scoreboard.get("schedule") or []:
        matchup_week = int(game.get("matchupPeriodId") or 0)
        if matchup_week < 1 or matchup_week > int(current_week):
            continue

        home = game.get("home")
        away = game.get("away")
        if not home or not away:
            continue

        winner = str(game.get("winner") or "UNDECIDED").upper()
        if winner not in ("HOME", "AWAY", "TIE"):
            continue

        home_id = home.get("teamId")
        away_id = away.get("teamId")
        if home_id not in team_to_idx or away_id not in team_to_idx:
            continue

        home_idx = team_to_idx[home_id]
        away_idx = team_to_idx[away_id]
        margin = float(home.get("totalPoints", 0) or 0) - float(
            away.get("totalPoints", 0) or 0
        )

        massey_matrix[home_idx, home_idx] += 1
        massey_matrix[away_idx, away_idx] += 1
        massey_matrix[home_idx, away_idx] -= 1
        massey_matrix[away_idx, home_idx] -= 1

        margin_vector[home_idx] += margin
        margin_vector[away_idx] -= margin
        completed_games += 1

    if completed_games == 0:
        ratings = np.zeros(num_teams)
    else:
        constrained_matrix = np.vstack([
            massey_matrix,
            np.ones(num_teams),
        ])
        constrained_margin = np.append(margin_vector, 0)

        ratings = np.linalg.lstsq(
            constrained_matrix,
            constrained_margin,
            rcond=None,
        )[0]

    rating_by_name = {
        team_map[team_id]: float(ratings[idx])
        for idx, team_id in enumerate(team_ids)
    }

    rows = []
    for r in standings:
        name = r["name"]
        wins = r.get("wins", 0)
        losses = r.get("losses", 0)
        pf = float(r.get("points_for", 0))
        pa = float(r.get("points_against", 0))

        rows.append({
            "name": name,
            "record": f"{wins}-{losses}" + (
                f"-{r['ties']}" if r.get("ties") else ""
            ),
            "pf": round(pf, 2),
            "pa": round(pa, 2),
            "score": round(rating_by_name.get(name, 0), 2),
        })

    rows.sort(
        key=lambda row: (row["score"], row["pf"]),
        reverse=True,
    )

    for rank, row in enumerate(rows, start=1):
        row["rank"] = rank

    return rows

# =========================================
# NEW: Build full Weekly Challenges section
# =========================================

MAX_CHALLENGE_WEEK = 17

def _fetch_week_bits(season: int, week: int):
    payloads = espn_fetch_jsons(LEAGUE_ID, season, week)
    scoreboard = payloads["scoreboard"]
    teams = payloads["teams"]
    boxscore = payloads["boxscore"]
    matchups = summarize_matchups(scoreboard, teams, week)
    week_rows = build_week_stats_from_boxscore(boxscore, teams, week)
    standings = extract_standings(teams)
    return matchups, standings, week_rows

def build_weekly_challenges(season: int, current_week: int) -> list[dict]:
    rows = []
    for wk in range(1, MAX_CHALLENGE_WEEK + 1):
        title = get_challenge_title_by_week(wk) or f"Challenge Week {wk}"
        if wk <= current_week:
            try:
                matchups, standings, week_rows = _fetch_week_bits(season, wk)
                ch = compute_week_challenge(wk, matchups, standings, week_rows)
                if ch:
                    rows.append({
                        "week": wk,
                        "title": title,
                        "winner": ch["winner"],
                        "detail": ch["detail"],
                    })
                else:
                    rows.append({"week": wk, "title": title, "winner": "—", "detail": ""})
            except Exception as e:
                print(f"[WARN] Weekly challenge W{wk} failed: {e}", file=sys.stderr)
                rows.append({"week": wk, "title": title, "winner": "—", "detail": ""})
        else:
            rows.append({"week": wk, "title": title, "winner": "TBD", "detail": ""})
    return rows

# ===============
# Narrative blurb
# ===============

def build_narrative(matchups, week, week_rows=None):
    if not matchups:
        return f"No results yet for Week {week}."

    closest = min(matchups, key=lambda m: m["abs_margin"])
    blowout = max(matchups, key=lambda m: m["abs_margin"])
    lowest_pair = min(
        matchups,
        key=lambda m: min(m["home_pts"], m["away_pts"])
    )

    loser_team = (
        lowest_pair["home"]
        if lowest_pair["home_pts"] < lowest_pair["away_pts"]
        else lowest_pair["away"]
    )
    loser_score = min(
        lowest_pair["home_pts"],
        lowest_pair["away_pts"]
    )

    idx = (int(week) - 1) % 6
    lines = []

    opening_msgs = [
        f"Week {week} is officially in the books, and the fantasy gods have reviewed the evidence.",
        f"Week {week} left receipts—some impressive, some deeply unfortunate.",
        f"Another week of lineup decisions, questionable projections, and emotional damage is complete.",
        f"The dust has settled on Week {week}, and not everyone escaped with their dignity intact.",
        f"Week {week} delivered the usual mix of brilliance, bad luck, and players going off on the bench.",
        f"That’s a wrap on Week {week}. Let’s examine the damage.",
    ]
    lines.append(opening_msgs[idx])

    closest_msgs = [
        (
            f"{closest['away']} and {closest['home']} produced the week’s "
            f"closest matchup, separated by only {closest['abs_margin']:.1f} points."
        ),
        (
            f"Every decimal mattered between {closest['away']} and "
            f"{closest['home']}, with just {closest['abs_margin']:.1f} points "
            f"deciding it."
        ),
        (
            f"The matchup between {closest['away']} and {closest['home']} "
            f"came down to the wire—a margin of only "
            f"{closest['abs_margin']:.1f}."
        ),
        (
            f"{closest['away']} and {closest['home']} were one stat correction "
            f"away from chaos, finishing only {closest['abs_margin']:.1f} "
            f"points apart."
        ),
        (
            f"The week’s nail-biter belonged to {closest['away']} and "
            f"{closest['home']}, decided by {closest['abs_margin']:.1f} points."
        ),
        (
            f"No matchup was tighter than {closest['away']} versus "
            f"{closest['home']}, where the final difference was just "
            f"{closest['abs_margin']:.1f}."
        ),
    ]
    lines.append(closest_msgs[idx])

    blowout_msgs = [
        (
            f"At the other end of the spectrum, {blowout['home']} versus "
            f"{blowout['away']} ended with a {blowout['abs_margin']:.1f}-point "
            f"gap. Competitive balance took the week off."
        ),
        (
            f"{blowout['home']} and {blowout['away']} supplied the week’s "
            f"largest margin at {blowout['abs_margin']:.1f} points. "
            f"The mercy-rule committee has been notified."
        ),
        (
            f"The matchup between {blowout['home']} and {blowout['away']} "
            f"was settled by {blowout['abs_margin']:.1f} points—and was "
            f"probably settled well before Monday night."
        ),
        (
            f"{blowout['home']} versus {blowout['away']} turned into the "
            f"week’s runaway result, with a margin of "
            f"{blowout['abs_margin']:.1f}."
        ),
        (
            f"The widest gap belonged to {blowout['home']} and "
            f"{blowout['away']}: {blowout['abs_margin']:.1f} points and "
            f"very little suspense."
        ),
        (
            f"{blowout['home']} and {blowout['away']} finished "
            f"{blowout['abs_margin']:.1f} points apart. One side had fun."
        ),
    ]
    lines.append(blowout_msgs[idx])

    if isinstance(week_rows, list) and week_rows:
        underperformers = []

        for row in week_rows:
            projected = row.get("proj")
            points = row.get("pts", 0)

            if (
                isinstance(projected, (int, float))
                and (projected - points) >= 20
            ):
                underperformers.append({
                    "team": row["team"],
                    "proj": float(projected),
                    "pts": float(points),
                    "delta": round(
                        float(projected - points),
                        2,
                    ),
                })

        if underperformers:
            worst = max(
                underperformers,
                key=lambda team: team["delta"],
            )

            underperformance_msgs = [
                (
                    f"{worst['team']} was projected for "
                    f"{worst['proj']:.1f} but delivered only "
                    f"{worst['pts']:.1f}—a {worst['delta']:.1f}-point miss."
                ),
                (
                    f"The projections believed in {worst['team']}. Reality "
                    f"did not: {worst['pts']:.1f} against an expected "
                    f"{worst['proj']:.1f}."
                ),
                (
                    f"{worst['team']} fell {worst['delta']:.1f} points short "
                    f"of projection. The computers would like a do-over."
                ),
                (
                    f"The week’s biggest projection miss belonged to "
                    f"{worst['team']}: expected {worst['proj']:.1f}, scored "
                    f"{worst['pts']:.1f}."
                ),
                (
                    f"{worst['team']}'s {worst['proj']:.1f}-point projection "
                    f"aged poorly after a {worst['pts']:.1f}-point finish."
                ),
                (
                    f"{worst['team']} undercut its projection by "
                    f"{worst['delta']:.1f} points. Analytics can be cruel."
                ),
            ]
            lines.append(underperformance_msgs[idx])

    low_score_msgs = [
        (
            f"Bringing up the rear was {loser_team} with "
            f"{loser_score:.1f} points. Someone check the lineup settings."
        ),
        (
            f"The weekly scoring floor belongs to {loser_team}: "
            f"{loser_score:.1f} points. The bench is requesting an inquiry."
        ),
        (
            f"{loser_team} posted the week’s lowest total at "
            f"{loser_score:.1f}. Offensive coordinator interviews begin Tuesday."
        ),
        (
            f"At {loser_score:.1f} points, {loser_team} secured the kind of "
            f"weekly distinction nobody wants."
        ),
        (
            f"{loser_team} finished with a league-low "
            f"{loser_score:.1f} points. Thoughts and prayers to the roster."
        ),
        (
            f"The basement this week belongs to {loser_team}, whose "
            f"{loser_score:.1f} points left plenty of room for improvement."
        ),
    ]
    lines.append(low_score_msgs[idx])

    return " ".join(lines)

# =============
# HTML template
# =============

HTML_TMPL = Template("""<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="light dark">
    <meta name="supported-color-schemes" content="light dark">
    <style>
      :root {
        color-scheme: light dark;
        supported-color-schemes: light dark;
      }

      @media (prefers-color-scheme: dark) {
        .email-bg          { background-color: #0b1120 !important; }
        .email-content     { background-color: #111827 !important; color: #e2e8f0 !important; }
        .email-card        { background-color: #1e293b !important; }
        .email-placeholder { background-color: #334155 !important; }
        .email-border      { border-color: #475569 !important; }
        .text-main         { color: #f1f5f9 !important; }
        .text-secondary    { color: #cbd5e1 !important; }
        .text-muted        { color: #a8b5c8 !important; }
        .winner-card       { background-color: #052e25 !important; border-color: #34d399 !important; }
        .winner-text       { color: #86efac !important; }
        .upcoming-card     { background-color: #172554 !important; border-color: #60a5fa !important; }
        .upcoming-text     { color: #bfdbfe !important; }
        .score-pill        { background-color: #312e81 !important; color: #e0e7ff !important; }
        .tie-text          { color: #c4b5fd !important; }
      }
    </style>
  </head>
  <body class="email-bg" style="margin:0; padding:0; background:#f5f7fb;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" class="email-bg" style="background:#f5f7fb; padding:24px 0;">
      <tr>
        <td align="center">
          <table role="presentation" width="640" cellspacing="0" cellpadding="0" border="0" class="email-content" style="width:640px; max-width:100%; background:#ffffff; border-radius:12px; overflow:hidden; box-shadow:0 2px 8px rgba(0,0,0,0.06);">

<tr>
  <td bgcolor="#0f172a" style="background-color:#0f172a !important; color:#ffffff !important; padding:18px 28px; font-family:Arial, Helvetica, sans-serif;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
      <tr>
        <td align="left" valign="middle" style="padding-right:12px;">
          <div style="font-size:22px; line-height:1.2; font-weight:700; letter-spacing:.3px; color:#ffffff !important;">
              Geno's Weekly
          </div>
        </td>
        <td align="right" valign="middle" width="120" style="width:120px;">
          {% if logo_url %}
          <img src="{{ logo_url }}"
               alt="Geno's Weekly"
               width="120"
               style="display:block;width:120px;height:auto;border:0;outline:none;text-decoration:none;">
          {% endif %}
        </td>
      </tr>
    </table>
  </td>
</tr>

            <tr>
              <td style="padding:20px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:16px; font-weight:700; color:#0f172a; margin-bottom:10px;">Weekly Recap</div>
                <div class="text-secondary" style="font-size:14px; color:#334155; line-height:1.5;">
                  {{ narrative }}
                </div>
              </td>
            </tr>

            <tr>
              <td style="padding:12px 24px 6px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:16px; font-weight:700; color:#0f172a; margin-bottom:10px;">Matchups & Results</div>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="border-collapse:separate; border-spacing:0 10px;">
                  {% for m in matchups %}
                  <tr>
                    <td class="email-card email-border" style="background:#f8fafc; border:1px solid #e5e7eb; border-radius:10px; padding:12px;">
                      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0">
                        <tr>
                          <td class="text-main" style="width:40%; font-size:14px; color:#0f172a; {% if m.winner=='away' %}font-weight:700{% endif %}">{{ m.away }}</td>
                          <td class="text-secondary" style="width:20%; text-align:center; font-size:14px; color:#334155;">
                            <span class="score-pill" style="display:inline-block; background:#eef2ff; color:#3730a3; border-radius:999px; padding:3px 10px; font-size:12px;">
                              {{ m.away_pts }} — {{ m.home_pts }}
                            </span>
                          </td>
                          <td class="text-main" style="width:40%; font-size:14px; color:#0f172a; text-align:right; {% if m.winner=='home' %}font-weight:700{% endif %}">{{ m.home }}</td>
                        </tr>
                        <tr>
                          <td colspan="3" class="text-muted" style="padding-top:6px; font-size:12px; color:#64748b; text-align:center;">
                            {% if m.winner=='home' %}
                              <strong class="winner-text" style="color:#065f46;">Winner: {{ m.home }}</strong> (margin {{ m.abs_margin }})
                            {% elif m.winner=='away' %}
                              <strong class="winner-text" style="color:#065f46;">Winner: {{ m.away }}</strong> (margin {{ m.abs_margin }})
                            {% elif m.winner=='tie' %}
                              <strong class="tie-text" style="color:#7c3aed;">Result: Tie</strong>
                            {% else %}
                              <em>In progress</em>
                            {% endif %}
                          </td>
                        </tr>
                      </table>
                    </td>
                  </tr>
                  {% endfor %}
                </table>
                {% if matchups|length == 0 %}
                  <div class="text-muted" style="font-size:13px; color:#64748b; padding:6px 0 12px;">No matchups found for this week yet.</div>
                {% endif %}
              </td>
            </tr>

            {% if challenge %}
            <tr>
              <td style="padding:0 24px 8px 24px; font-family:Arial, Helvetica, sans-serif;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" class="winner-card" style="background:#ecfdf5; border:1px solid #10b981; border-radius:10px;">
                  <tr>
                    <td style="padding:14px 16px;">
                      <div class="winner-text" style="font-size:15px; font-weight:700; color:#065f46; margin-bottom:4px;">
                        🏅 Weekly Challenge Winner — {{ challenge.subtitle }}
                      </div>
                      <div class="winner-text" style="font-size:14px; color:#065f46;">
                        <strong>{{ challenge.winner }}</strong> <span style="opacity:.85;">({{ challenge.detail }})</span>
                      </div>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
            {% endif %}

            {% if standings and standings|length > 0 %}
            <tr>
              <td style="padding:4px 24px 12px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:16px; font-weight:700; color:#0f172a; margin:14px 0 8px;">
                  Standings
                </div>

                <table role="presentation"
                       width="100%"
                       cellpadding="0"
                       cellspacing="0"
                       border="0"
                       class="email-border" style="border-collapse:collapse; border:1px solid #e5e7eb;">
                  <thead>
                    <tr class="email-card" style="background:#f1f5f9;">
                      <th align="left"
                          class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">
                        Team
                      </th>
                      <th align="center"
                          class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">
                        W-L-T
                      </th>
                    </tr>
                  </thead>

                  <tbody>
                    {% for r in standings %}
                    <tr>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">
                        {% if r.logo %}
                        <img src="{{ r.logo }}"
                             alt=""
                             width="28"
                             height="28"
                             style="width:28px; height:28px; border-radius:50%; object-fit:cover; vertical-align:middle; margin-right:8px;">
                        {% endif %}
                        <span style="vertical-align:middle;">
                            {{ r.name }}{% if r.championship_marker %} {{ r.championship_marker }}{% endif %}
                        </span>
                      </td>

                      <td align="center" class="text-secondary email-border" style="padding:8px 10px; font-size:13px; color:#334155; border-bottom:1px solid #e5e7eb;">
                        {{ r.wins }}-{{ r.losses }}{% if r.ties %}-{{ r.ties }}{% endif %}
                      </td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>
              </td>
            </tr>
            {% endif %}

            {% if power and power|length > 0 %}
            <tr>
              <td style="padding:4px 24px 20px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:16px; font-weight:700; color:#0f172a; margin:14px 0 8px;">Power Rankings{% if (week|int) <= 2 %} (Provisional){% endif %}</div>
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="email-border" style="border-collapse:collapse; border:1px solid #e5e7eb;">
                  <thead>
                    <tr class="email-card" style="background:#f1f5f9;">
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">#</th>
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Team</th>
                      <th align="center" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Record</th>
                      <th align="right" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Massey</th>
                    </tr>
                  </thead>
                  <tbody>
                    {% for r in power %}
                    <tr>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">{{ r.rank }}</td>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">
                        {{ r.name }}
                      </td>
                      <td align="center" class="text-secondary email-border" style="padding:8px 10px; font-size:13px; color:#334155; border-bottom:1px solid #e5e7eb;">{{ r.record }}</td>
                      <td align="right" class="text-secondary email-border" style="padding:8px 10px; font-size:13px; color:#334155; border-bottom:1px solid #e5e7eb;">{{ r.score }}</td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>
                <div class="text-muted" style="font-size:11px; color:#94a3b8; margin-top:6px;">
                    Massey rating based on scoring margins and opponent strength through Week {{ week }}. Ratings are centered around zero; higher is better.
                </div>
              </td>
            </tr>
            {% endif %}

            {% if (week|int) >= 10 and playoff_bracket and playoff_bracket|length > 0 %}
            <tr>
              <td style="padding:16px 24px 8px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:14px; font-weight:700; color:#111827; text-transform:uppercase; letter-spacing:.1em; margin-bottom:2px;">
                  Winner's Bracket
                </div>
                <div class="text-muted" style="font-size:11px; color:#6b7280; text-transform:uppercase; letter-spacing:.12em; margin-bottom:10px;">
                  {% if playoff_bracket[0].result_tag == 'PROJ' %}
                    Projected | Round 1
                  {% else %}
                    Playoffs
                  {% endif %}
                </div>

                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:separate; border-spacing:0 8px;">
                  <tbody>
                    {% for g in playoff_bracket %}
                    {% set team1_logo = (standings | selectattr('name', 'equalto', g.team1) | selectattr('logo') | map(attribute='logo') | first | default(g.team1_logo)) if g.result_tag == 'PROJ' else g.team1_logo %}
                    {% set team2_logo = (standings | selectattr('name', 'equalto', g.team2) | selectattr('logo') | map(attribute='logo') | first | default(g.team2_logo)) if g.result_tag == 'PROJ' else g.team2_logo %}
                    <tr>
                      <td>
                        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
                               class="email-content email-border" style="border-radius:10px; border:1px solid #e5e7eb; background:#ffffff;">
                          <tr>
                            <td style="padding:8px 10px; width:36px; vertical-align:top;">
                              {% if team1_logo %}
                              <img src="{{ team1_logo }}" alt="{{ g.team1 }}" width="28" height="28"
                                   style="display:block; border-radius:999px; object-fit:cover;">
                              {% else %}
                              <div class="email-placeholder" style="width:28px; height:28px; border-radius:999px; background:#e5e7eb;"></div>
                              {% endif %}
                            </td>
                            <td style="padding:8px 10px 4px 0; vertical-align:top;">
                              <div class="text-main" style="font-size:13px; color:#111827; font-weight:600;">
                                {% if g.team1_seed %}#{{ g.team1_seed }} {% endif %}{{ g.team1 }}
                              </div>
                              {% if g.team1_record %}
                              <div class="text-muted" style="font-size:11px; color:#6b7280; margin-top:2px;">
                                ({{ g.team1_record }})
                              </div>
                              {% endif %}
                            </td>
                            <td style="padding:8px 10px 4px 10px; text-align:right; vertical-align:top; white-space:nowrap;">
                              {% if g.score and g.result_tag != 'PROJ' %}
                                <div class="text-main" style="font-size:13px; font-weight:700; color:#111827;"></div>
                              {% elif g.status == 'BYE' %}
                                <div class="text-muted" style="font-size:11px; color:#6b7280; font-weight:600;">BYE</div>
                              {% endif %}
                            </td>
                          </tr>

                          <tr>
                            <td style="padding:0 10px 8px 10px; width:36px; vertical-align:top;">
                              {% if g.team2 %}
                                {% if team2_logo %}
                                <img src="{{ team2_logo }}" alt="{{ g.team2 }}" width="28" height="28"
                                     style="display:block; border-radius:999px; object-fit:cover;">
                                {% else %}
                                <div class="email-placeholder" style="width:28px; height:28px; border-radius:999px; background:#e5e7eb;"></div>
                                {% endif %}
                              {% else %}
                                <div class="email-placeholder" style="width:28px; height:28px; border-radius:999px; background:#f3f4f6;"></div>
                              {% endif %}
                            </td>
                            <td style="padding:0 10px 8px 0; vertical-align:middle;">
                              {% if g.team2 %}
                              <div class="text-main" style="font-size:13px; color:#111827; font-weight:600;">
                                {% if g.team2_seed %}#{{ g.team2_seed }} {% endif %}{{ g.team2 }}
                              </div>
                              {% if g.team2_record %}
                              <div class="text-muted" style="font-size:11px; color:#6b7280; margin-top:2px;">
                                ({{ g.team2_record }})
                              </div>
                              {% endif %}
                              {% else %}
                              <div class="text-muted" style="font-size:13px; color:#9ca3af; font-style:italic;">
                                BYE
                              </div>
                              {% endif %}
                            </td>
                            <td style="padding:0 10px 8px 10px; text-align:right; vertical-align:middle; white-space:nowrap;">
                              {% if g.status and g.result_tag != 'PROJ' %}
                                <div class="text-muted" style="font-size:11px; color:#6b7280;">{{ g.status }}</div>
                              {% endif %}
                            </td>
                          </tr>
                        </table>
                      </td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>

                <div class="text-muted" style="font-size:11px; color:#94a3b8; margin-top:6px;">
                  {% if playoff_bracket[0].result_tag == 'PROJ' %}
                    Projected based on current standings (not an official ESPN bracket).
                  {% else %}
                    Pulled directly from ESPN’s live playoff schedule.
                  {% endif %}
                </div>
              </td>
            </tr>
            {% endif %}

            {% if waiver and waiver|length > 0 %}
            <tr>
              <td style="padding:12px 24px 6px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:16px; font-weight:700; color:#0f172a; margin-bottom:10px;">Waiver Wire Order (Next Week)</div>
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="email-border" style="border-collapse:collapse; border:1px solid #e5e7eb;">
                  <thead>
                    <tr class="email-card" style="background:#f1f5f9;">
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">#</th>
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Team</th>
                    </tr>
                  </thead>
                  <tbody>
                    {% for w in waiver %}
                    <tr>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">{{ w.rank }}</td>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">{{ w.name }}</td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>
                <div class="text-muted" style="font-size:11px; color:#94a3b8; margin-top:6px;">Inverse of Standings</div>
              </td>
            </tr>
            {% endif %}

            {% if next_challenge %}
            <tr>
              <td style="padding:0 24px 8px 24px; font-family:Arial, Helvetica, sans-serif;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" class="upcoming-card" style="background:#eff6ff; border:1px solid #3b82f6; border-radius:10px;">
                  <tr>
                    <td style="padding:14px 16px;">
                      <div class="upcoming-text" style="font-size:15px; font-weight:700; color:#1e40af; margin-bottom:4px;">
                        🔮 {{ next_challenge.label }}
                      </div>
                      <div class="upcoming-text" style="font-size:14px; color:#1e3a8a;">
                        {{ next_challenge.subtitle }}
                      </div>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
            {% endif %}

            {% if weekly_challenges and weekly_challenges|length > 0 %}
            <tr>
              <td style="padding:12px 24px 6px 24px; font-family:Arial, Helvetica, sans-serif;">
                <div class="text-main" style="font-size:16px; font-weight:700; color:#0f172a; margin-bottom:10px;">Challenge Tracker</div>
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="email-border" style="border-collapse:collapse; border:1px solid #e5e7eb;">
                  <thead>
                    <tr class="email-card" style="background:#f1f5f9;">
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Week</th>
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Challenge</th>
                      <th align="left" class="text-secondary email-border" style="padding:8px 10px; font-size:12px; color:#334155; border-bottom:1px solid #e5e7eb;">Result</th>
                    </tr>
                  </thead>
                  <tbody>
                    {% for row in weekly_challenges %}
                    <tr>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">W{{ row.week }}</td>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">{{ (' ' ~ (row.title|title) ~ ' ')|replace(' Qb ', ' QB ')|replace(' Rb ', ' RB ')|replace(' Te ', ' TE ')|replace(' Wr ', ' WR ')|replace(' D/St ', ' D/ST ')|replace('(Flex Incl.)', '(FLEX incl.)')|trim }}</td>
                      <td class="text-main email-border" style="padding:8px 10px; font-size:13px; color:#0f172a; border-bottom:1px solid #e5e7eb;">
                        <strong>{{ row.winner }}</strong>
                        {% if row.detail %}<div class="text-muted" style="font-size:12px; color:#64748b; margin-top:2px;">{{ row.detail }}</div>{% endif %}
                      </td>
                    </tr>
                    {% endfor %}
                  </tbody>
                </table>
              </td>
            </tr>
            {% endif %}

            <tr>
              <td class="text-muted" style="padding:18px 24px 26px 24px; font-family:Arial, Helvetica, sans-serif; color:#94a3b8; font-size:12px; text-align:center;">
                Sent from Geno's $600 Jaw League Headquarters By Commissioner Lally's Office • Week {{ week }}<br>
              </td>
            </tr>

          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
""".strip())

# =====
# Main
# =====

def main():
    today = datetime.date.today()
    season = int(SEASON) if SEASON else today.year
    week = int(WEEK) if WEEK else 1

    payloads = espn_fetch_jsons(LEAGUE_ID, season, week)
    scoreboard = payloads["scoreboard"]
    teams = payloads["teams"]
    boxscore = payloads["boxscore"]

    matchups = summarize_matchups(scoreboard, teams, week)
    standings = extract_standings(teams)
    week_rows = build_week_stats_from_boxscore(boxscore, teams, week)

    challenge = compute_week_challenge(
        week,
        matchups,
        standings,
        week_rows,
    )
    next_challenge = describe_upcoming_challenge(week)
    
    power = compute_power_rankings(
        scoreboard,
        teams,
        standings,
        week,
    )

    weekly_challenges = build_weekly_challenges(season, week)
    waiver = compute_waiver_order(teams, standings)

    # Playoff bracket: real if available, else projected preview
    playoff_bracket: list[dict] = []
    try:
        playoff_bracket = build_real_playoff_bracket(season, teams, current_week=week)
    except Exception as e:
        print(f"[WARN] Playoff bracket fetch failed: {e}", file=sys.stderr)
        playoff_bracket = []

    if (not playoff_bracket) and standings and len(standings) >= 6:
        playoff_bracket = build_playoff_preview_from_standings(standings, teams)

    narrative = build_narrative(matchups, week, week_rows)

    if not matchups:
        print("[WARN] No matchups found for that week/season.", file=sys.stderr)

    html = HTML_TMPL.render(
        week=week,
        matchups=matchups,
        standings=standings,
        narrative=narrative,
        challenge=challenge,
        next_challenge=next_challenge,
        power=power,
        weekly_challenges=weekly_challenges,
        waiver=waiver,
        playoff_bracket=playoff_bracket,
        logo_url=LOGO_URL,
        now=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
    )
    subject = f"Geno's Weekly — Week {week}"

    os.makedirs("out", exist_ok=True)
    with open("out/body.html", "w", encoding="utf-8") as f:
        f.write(html)
    with open("out/subject.txt", "w", encoding="utf-8") as f:
        f.write(subject)
    print("[INFO] Wrote out/body.html and out/subject.txt")

if __name__ == "__main__":
    main()
