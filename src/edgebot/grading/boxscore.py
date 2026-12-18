"""PrizePicks stat_type -> PropLine box-score stat key(s).

Keys verified 2026-12-17 against live /sports/{key}/players/{name}/games responses
(Ovechkin, Shesterkin, Barlow, Mike Evans, Mahomes, Butker, Myles Garrett, Fred Warner,
Saka, Raya). A list means "sum these keys". NFL `tackles_assists` = solo + assisted
(checked: Warner 6 solo + 1 assist = 7).

Not graded (no unambiguous box-score key): NFL "Anytime TDs", fantasy score, combos.
"""
from __future__ import annotations

_SOCCER = {
    "Shots": ["shots"],
    "Shots On Target": ["shots_on_target"],
    "Goals": ["goals"],
    "Assists": ["assists"],
    "Goal + Assist": ["goals", "assists"],
    "Goalie Saves": ["saves"],
}

BOXSCORE_KEYS: dict[str, dict[str, list[str]]] = {
    "NBA": {
        "Points": ["points"], "Rebounds": ["rebounds"], "Assists": ["assists"],
        "3-PT Made": ["threes"], "3-PT Attempted": ["threes_attempted"],
        "Steals": ["steals"], "Blocked Shots": ["blocks"], "Blks+Stls": ["blocks_steals"],
        "Turnovers": ["turnovers"], "Pts+Rebs": ["points_rebounds"], "Pts+Asts": ["points_assists"],
        "Rebs+Asts": ["rebounds_assists"], "Pts+Rebs+Asts": ["points_rebounds_assists"],
        "FG Attempted": ["field_goals_attempted"], "FG Made": ["field_goals_made"],
        "Free Throws Attempted": ["free_throws_attempted"], "Free Throws Made": ["free_throws_made"],
        "Two Pointers Attempted": ["twos_attempted"], "Two Pointers Made": ["twos_made"],
        "Offensive Rebounds": ["offensive_rebounds"], "Defensive Rebounds": ["defensive_rebounds"],
    },
    "NFL": {
        "Pass Yards": ["passing_yards"], "Pass TDs": ["passing_tds"], "Pass Attempts": ["passing_attempts"],
        "Pass Completions": ["passing_completions"], "INT": ["interceptions"],
        "Pass+Rush Yds": ["pass_rush_yds"], "Longest Completion": ["longest_completion"],
        "Rush Yards": ["rushing_yards"], "Rush Attempts": ["rushing_attempts"], "Rush TDs": ["rushing_tds"],
        "Longest Rush": ["longest_rush"], "Rush+Rec Yds": ["rush_reception_yds"],
        "Receiving Yards": ["receiving_yards"], "Receptions": ["receptions"],
        "Rec Targets": ["receiving_targets"], "Rec TDs": ["receiving_tds"],
        "Longest Reception": ["longest_reception"], "Kicking Points": ["kicking_points"],
        "FG Made": ["field_goals_made"], "Tackles+Ast": ["tackles_assists"], "Sacks": ["sacks"],
    },
    "NHL": {
        "Shots On Goal": ["shots_on_goal"], "Goals": ["goals"], "Assists": ["assists"],
        "Points": ["points_nhl"], "Power Play Points": ["power_play_points"], "Goalie Saves": ["saves"],
        "Blocked Shots": ["blocked_shots"], "Hits": ["hits"],
    },
    "EPL": _SOCCER, "UCL": _SOCCER, "LALIGA": _SOCCER, "BUNDESLIGA": _SOCCER,
    # Tennis: `games_w` = games the player won (2026-12-18: Pigato 12-5 -> games_w 12, games 17).
    "TENNIS": {"Total Games Won": ["games_w"]},
}
# College box scores use the same keys as the pros (verified 2026-12-18).
BOXSCORE_KEYS["CBB"] = BOXSCORE_KEYS["NBA"]
BOXSCORE_KEYS["CFB"] = BOXSCORE_KEYS["NFL"]


def stat_value(league: str, stat_type: str, stats: dict) -> tuple[float | None, str | None]:
    """Returns (value, None) or (None, reason)."""
    keys = BOXSCORE_KEYS.get(league, {}).get(stat_type)
    if not keys:
        return None, f"no box-score mapping for {league} '{stat_type}'"
    total = 0.0
    for k in keys:
        v = stats.get(k)
        if v is None:
            # The feed omits stats it has no row for; don't guess zero.
            return None, f"box score has no '{k}'"
        total += float(v)
    return total, None
