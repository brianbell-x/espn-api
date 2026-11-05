"""Public ESPN NFL data are fetched and normalized with receipt provenance."""

import argparse
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from espn_utils import MARKETS, digest, timestamp

SITE_ROOT = "https://site.api.espn.com/apis/site/v2/sports/football/nfl"
CORE_ROOT = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl"
STAT_FIELDS = {
    "passing": {
        "passingAttempts": "attempts",
        "completions": "completions",
        "passingYards": "yards",
        "passingTouchdowns": "touchdowns",
        "interceptions": "interceptions",
        "sacks": "sacks",
    },
    "rushing": {
        "rushingAttempts": "attempts",
        "rushingYards": "yards",
        "rushingTouchdowns": "touchdowns",
    },
    "receiving": {
        "receptions": "receptions",
        "receivingYards": "yards",
        "receivingTouchdowns": "touchdowns",
        "receivingTargets": "targets",
    },
}


def _id(value):
    value = str(value)
    if not re.fullmatch(r"[0-9]{1,20}", value):
        raise ValueError(
            f"An ESPN numeric event ID was required; {value!r} was supplied. A value such as 401671889 is required."
        )
    return value


def _time(value, field, required=False):
    if value is None and not required:
        return None
    try:
        result = timestamp(value)
        if result is None or result.tzinfo is None or isinstance(value, bool):
            raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        raise ValueError(
            f"A timezone-bearing timestamp was required for {field}; {value!r} was supplied. A value such as 2026-09-13T17:00:00Z is required."
        ) from None


def _number(value, field):
    if value in (None, "", "--", "-", "N/A"):
        return None
    if isinstance(value, bool):
        raise TypeError(
            f"A numeric statistic was required for {field}; {value!r} was supplied."
        )
    try:
        parsed = float(str(value).replace(",", ""))
    except (ValueError, TypeError):
        raise ValueError(
            f"A numeric statistic was required for {field}; {value!r} was supplied. Unknown display formats must be checked before normalization is resumed."
        ) from None
    if not math.isfinite(parsed):
        raise ValueError(
            f"A finite statistic was required for {field}; {value!r} was supplied."
        )
    return int(parsed) if parsed.is_integer() else parsed


def fetch_response(url, endpoint, *, timeout=20):
    """A bounded public request is made and its actual receipt is retained."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in {
        "site.api.espn.com",
        "sports.core.api.espn.com",
    }:
        raise ValueError(
            "Only the configured public ESPN HTTPS hosts are permitted; arbitrary response references cannot be followed."
        )
    requested = datetime.now(timezone.utc).isoformat()
    try:
        # Python's default identifiable user agent was accepted in the live check.
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = json.load(response)
            receipt = datetime.now(timezone.utc).isoformat()
            status = response.status
            headers = {
                key: response.headers[key]
                for key in ("Date", "ETag", "Last-Modified", "Cache-Control", "Age")
                if response.headers.get(key) is not None
            }
    except urllib.error.HTTPError as error:
        raise RuntimeError(
            f"ESPN {endpoint} was rejected with HTTP {error.code}. The request was stopped; endpoint availability should be checked before another collection cycle is attempted."
        ) from None
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        json.JSONDecodeError,
        http.client.HTTPException,
    ):
        raise RuntimeError(
            f"A valid ESPN {endpoint} response was not received within the request limit. No data were inferred; the connection or endpoint should be checked."
        ) from None
    if not isinstance(payload, dict):
        raise TypeError(
            f"An ESPN {endpoint} JSON object was required; a different response shape was received."
        )
    return {
        "provider": "espn",
        "endpoint": endpoint,
        "url": url,
        "requested_at": requested,
        "received_at": receipt,
        "http_status": status,
        "headers": headers,
        "payload": payload,
        "payload_sha256": digest(payload),
    }


def _identity(payload, event_id, game_id, game_date):
    header = payload.get("header", {})
    event_id = _id(event_id or header.get("id", ""))
    if str(header.get("id")) != event_id:
        raise ValueError(
            f"ESPN event {event_id} was requested, but {header.get('id')!r} was returned. No game state was emitted."
        )
    competitions = header.get("competitions", [])
    if len(competitions) != 1 or str(competitions[0].get("id")) != event_id:
        raise ValueError(
            "Exactly one matching ESPN competition was required; the returned event identity must be checked."
        )
    competition = competitions[0]
    competitors = competition.get("competitors", [])
    sides = {row.get("homeAway"): row for row in competitors}
    if len(competitors) != 2 or set(sides) != {"home", "away"}:
        raise ValueError(
            "Exactly one home and one away competitor were required from ESPN. Array position cannot be used as team identity."
        )
    team_ids = [
        str(sides[side].get("team", {}).get("id", "")) for side in ("home", "away")
    ]
    if not all(team_ids) or len(set(team_ids)) != 2:
        raise ValueError(
            "Two distinct ESPN team IDs were required; the game identity must be corrected."
        )
    scheduled = _time(competition.get("date"), "competition.date", True)
    try:
        explicit_day = date.fromisoformat(game_date) if game_date else None
    except (ValueError, TypeError):
        raise ValueError(
            "A valid NFL game_date in YYYY-MM-DD form was required; the supplied date must be corrected."
        ) from None
    try:
        scheduled_day = scheduled.astimezone(ZoneInfo("America/New_York")).date()
    except ZoneInfoNotFoundError:
        scheduled_day = None
        if explicit_day is None:
            raise ValueError(
                "America/New_York timezone data were unavailable; an explicit NFL game_date in YYYY-MM-DD form is required."
            ) from None
    if explicit_day and scheduled_day and explicit_day != scheduled_day:
        raise ValueError(
            f"The supplied game_date {game_date!r} disagreed with the ESPN kickoff date {scheduled_day.isoformat()}. A different historical game cannot be selected by overriding its date."
        )
    day = (explicit_day or scheduled_day).isoformat()
    game = {
        "game_id": str(game_id or f"espn:{event_id}"),
        "provider": "espn",
        "sport": "americanfootball",
        "league": "nfl",
        "provider_game_id": event_id,
        "scheduled": scheduled.isoformat(),
        "game_date": day,
        "season": header.get("season", {}),
        "neutral_site": competition.get("neutralSite"),
    }
    for side in ("home", "away"):
        team = sides[side]["team"]
        if not team.get("displayName") or not team.get("abbreviation"):
            raise ValueError(
                f"An ESPN {side} team name and abbreviation were required before game identity could be established."
            )
        game[f"{side}_team"] = team["displayName"]
        game[f"{side}_team_id"] = str(team["id"])
    return game, competition, sides


def summary_plays(payload):
    """Completed and current drives are combined; the latest explicit play revision is retained."""
    drives = payload.get("drives", {})
    previous = drives.get("previous", [])
    current = drives.get("current")
    if not isinstance(previous, list) or (
        current is not None and not isinstance(current, dict)
    ):
        raise ValueError(
            "ESPN previous/current drive containers were malformed; a list and an optional object were required."
        )
    all_drives = previous + ([current] if current else [])
    selected = {}
    duplicates = 0
    for drive in all_drives:
        for play in drive.get("plays", []):
            key = str(play.get("id", ""))
            sequence = str(play.get("sequenceNumber", ""))
            if not key or not sequence.isdigit():
                raise ValueError(
                    "Stable ESPN play IDs and numeric sequenceNumber values were required; the PBP response must be checked."
                )
            modified = _time(play.get("modified"), f"play {key}.modified")
            if key in selected:
                duplicates += 1
                old = selected[key]
                old_modified = _time(old["modified"], f"play {key}.modified")
                if digest(old["raw"]) != digest(play):
                    if not modified or not old_modified or modified == old_modified:
                        raise ValueError(
                            f"Conflicting ESPN revisions for play {key} were received without distinct modification times. No arbitrary revision was selected."
                        )
                    if modified < old_modified:
                        continue
            selected[key] = {
                "id": key,
                "drive_id": str(drive.get("id", "")) or None,
                "sequence": int(sequence),
                "modified": play.get("modified"),
                "raw": play,
            }
    ordered = sorted(selected.values(), key=lambda row: (row["sequence"], row["id"]))
    return ordered, {
        "previous_drives": len(previous),
        "current_drive_present": bool(current),
        "unique_plays": len(ordered),
        "duplicate_play_ids": duplicates,
    }


def _stat_keys(category):
    """The documented display columns are used for ESPN's omitted preseason QBR."""
    keys = category.get("keys", [])
    if (
        category.get("name") == "passing"
        and keys
        == [
            "completions/passingAttempts",
            "passingYards",
            "yardsPerPassAttempt",
            "passingTouchdowns",
            "interceptions",
            "sacks-sackYardsLost",
            "adjQBR",
            "QBRating",
        ]
        and category.get("labels")
        == ["C/ATT", "YDS", "AVG", "TD", "INT", "SACKS", "RTG"]
    ):
        return [key for key in keys if key != "adjQBR"]
    return keys


def _player_stats(payload, sides):
    by_id = {str(row["team"]["id"]): side for side, row in sides.items()}
    result = {
        side: {"summary": {}, **{category: [] for category in STAT_FIELDS}}
        for side in sides
    }
    audit = Counter()
    seen = set()
    for group in payload.get("boxscore", {}).get("players", []):
        team_id = str(group.get("team", {}).get("id", ""))
        if team_id not in by_id:
            raise ValueError(
                f"Boxscore team {team_id!r} was not matched to the ESPN competition; no player statistics were emitted."
            )
        side = by_id[team_id]
        for category in group.get("statistics", []):
            kind = category.get("name")
            if kind not in STAT_FIELDS:
                continue
            keys = _stat_keys(category)
            if keys != category.get("keys", []):
                audit["passing_qbr_column_omitted"] += 1
            if len(keys) != len(set(keys)):
                raise ValueError(
                    f"Duplicate ESPN statistic keys were received for {kind}; the schema must be checked."
                )
            audit[f"{side}_{kind}_present"] += 1
            for row in category.get("athletes", []):
                athlete = row.get("athlete", {})
                player_id, name = str(athlete.get("id", "")), athlete.get("displayName")
                if not player_id or not name or len(keys) != len(row.get("stats", [])):
                    raise ValueError(
                        f"A complete ESPN athlete identity and aligned statistic columns were required for {kind}; {name!r} was received."
                    )
                identity = (team_id, kind, player_id)
                if identity in seen:
                    raise ValueError(
                        f"Duplicate ESPN athlete {player_id} was received in {kind}; the boxscore must be corrected before totals are used."
                    )
                seen.add(identity)
                values = dict(zip(keys, row["stats"]))
                combo = values.get("completions/passingAttempts")
                if combo not in (None, "--", "-", ""):
                    parts = str(combo).split("/")
                    if len(parts) != 2:
                        raise ValueError(
                            f"ESPN completions/attempts {combo!r} was malformed; a value such as 12/20 was required."
                        )
                    values.update(zip(("completions", "passingAttempts"), parts))
                sacks = values.get("sacks-sackYardsLost")
                if sacks not in (None, "--", "-", ""):
                    match = re.fullmatch(r"(\d+)-(-?\d+)", str(sacks))
                    if not match:
                        raise ValueError(
                            f"ESPN sacks/yardage {sacks!r} was malformed; a value such as 2-14 was required."
                        )
                    values["sacks"] = match.group(1)
                normalized = {"id": player_id, "name": name}
                position = athlete.get("position", {}).get("abbreviation")
                if position:
                    normalized["position"] = position
                for source, target in STAT_FIELDS[kind].items():
                    if source in values:
                        value = _number(values[source], f"{name}.{source}")
                        if value is not None:
                            normalized[target] = value
                        else:
                            audit["missing_player_values"] += 1
                result[side][kind].append(normalized)
    mappings = {
        "totalOffensivePlays": "play_count",
        "rushingAttempts": "rush_plays",
        "totalYards": "total_yards",
        "turnovers": "turnovers",
    }
    for group in payload.get("boxscore", {}).get("teams", []):
        side = by_id.get(str(group.get("team", {}).get("id", "")))
        if side is None:
            raise ValueError(
                "An ESPN team-statistics identity was not matched to the competition."
            )
        for stat in group.get("statistics", []):
            key = stat.get("name")
            if key in mappings:
                # Numeric display values are authoritative where ESPN's value is '-'.
                value = _number(stat.get("displayValue", stat.get("value")), key)
                if value is not None:
                    result[side]["summary"][mappings[key]] = value
            elif key == "possessionTime" and stat.get("displayValue"):
                result[side]["summary"]["possession_time"] = stat["displayValue"]
            elif key == "totalPenaltiesYards" and re.fullmatch(
                r"\d+-\d+", str(stat.get("displayValue", ""))
            ):
                count, yards = stat["displayValue"].split("-")
                result[side]["summary"].update(
                    penalties=int(count), penalty_yards=int(yards)
                )
    return result, dict(audit)


def _reconcile_stats(payload, statistics, sides):
    """Exact comparable totals are checked without inferred missing-player values."""
    team_ids = {str(row["team"]["id"]): side for side, row in sides.items()}
    expected = {}
    skipped = []
    bases = []
    net_passing = {}
    for group in payload.get("boxscore", {}).get("teams", []):
        side = team_ids[str(group["team"]["id"])]
        for stat in group.get("statistics", []):
            if stat.get("name") == "netPassingYards":
                value = _number(
                    stat.get("displayValue", stat.get("value")),
                    f"{side}.netPassingYards",
                )
                if value is not None:
                    net_passing[side] = value
    fields = {
        "passing": {
            "completions": "completions",
            "passingAttempts": "attempts",
            "passingYards": "yards",
        },
        "rushing": {"rushingAttempts": "attempts", "rushingYards": "yards"},
        "receiving": {"receptions": "receptions", "receivingYards": "yards"},
    }
    for group in payload.get("boxscore", {}).get("players", []):
        side = team_ids[str(group["team"]["id"])]
        for category in group.get("statistics", []):
            kind = category.get("name")
            keys, totals = _stat_keys(category), category.get("totals", [])
            if kind not in fields:
                continue
            if not keys or len(keys) != len(totals):
                skipped.append(
                    {
                        "side": side,
                        "category": kind,
                        "comparison": "category_total",
                        "reason": "missing_or_unaligned_totals",
                    }
                )
                continue
            values = dict(zip(keys, totals))
            combo = values.get("completions/passingAttempts")
            if combo not in (None, "--", "-", ""):
                parts = str(combo).split("/")
                if len(parts) == 2:
                    values["completions"] = parts[0]
                    values["passingAttempts"] = parts[1]
            for key, field in fields[kind].items():
                value = _number(values.get(key), f"{side}.{kind}.total.{key}")
                if value is None:
                    skipped.append(
                        {
                            "side": side,
                            "category": kind,
                            "field": field,
                            "comparison": "category_total",
                            "reason": "missing_total_value",
                        }
                    )
                else:
                    origin = "category_total"
                    if kind == "passing" and field == "yards":
                        reported = value
                        sacks = re.fullmatch(
                            r"(\d+)-(-?\d+)", str(values.get("sacks-sackYardsLost", ""))
                        )
                        sack_yards = int(sacks.group(2)) if sacks else None
                        net = net_passing.get(side)
                        if sack_yards == 0:
                            origin = "category_total_zero_sack_yards"
                        elif sack_yards is not None and net == value:
                            value += sack_yards
                            origin = "category_net_plus_reported_sack_yards"
                        elif (
                            sack_yards is not None
                            and net is not None
                            and net + sack_yards == value
                        ):
                            origin = "category_gross_confirmed_by_net_and_sacks"
                        else:
                            skipped.append(
                                {
                                    "side": side,
                                    "category": kind,
                                    "field": field,
                                    "comparison": "category_total",
                                    "reason": "passing_yard_basis_unresolved",
                                    "reported_category_total": value,
                                    "reported_team_net_yards": net,
                                    "reported_sack_yards": sack_yards,
                                }
                            )
                            continue
                        bases.append(
                            {
                                "side": side,
                                "field": "passing_yards",
                                "reported_category_total": reported,
                                "reported_team_net_yards": net,
                                "reported_sack_yards": sack_yards,
                                "expected_gross_yards": value,
                                "comparison": origin,
                            }
                        )
                    expected[(side, kind, field, origin)] = value
    for group in payload.get("boxscore", {}).get("teams", []):
        side = team_ids[str(group["team"]["id"])]
        for stat in group.get("statistics", []):
            if stat.get("name") in ("rushingAttempts", "rushingYards"):
                value = _number(
                    stat.get("displayValue", stat.get("value")),
                    f"{side}.{stat['name']}",
                )
                if value is not None:
                    field = "attempts" if stat["name"] == "rushingAttempts" else "yards"
                    expected[(side, "rushing", field, "team_total")] = value
    checks, mismatches, confirmed = 0, [], set()
    for (side, category, field, origin), value in expected.items():
        players = statistics[side][category]
        if not players or any(field not in player for player in players):
            skipped.append(
                {
                    "side": side,
                    "category": category,
                    "field": field,
                    "comparison": origin,
                    "reason": "missing_player_values",
                }
            )
            continue
        total = sum(player[field] for player in players)
        checks += 1
        if total != value:
            mismatches.append(
                {
                    "side": side,
                    "category": category,
                    "field": field,
                    "player_sum": total,
                    "expected": value,
                    "comparison": origin,
                }
            )
        elif origin == "category_total":
            confirmed.add((side, category, field))
    for side in sides:
        if {
            (side, "passing", "completions"),
            (side, "receiving", "receptions"),
        } <= confirmed:
            completions = sum(
                player["completions"] for player in statistics[side]["passing"]
            )
            receptions = sum(
                player["receptions"] for player in statistics[side]["receiving"]
            )
            checks += 1
            if receptions != completions:
                mismatches.append(
                    {
                        "side": side,
                        "category": "receiving",
                        "field": "receptions",
                        "player_sum": receptions,
                        "expected": completions,
                        "comparison": "completed_passes",
                    }
                )
    return {
        "stat_reconciliation_checks": checks,
        "stat_reconciliation_mismatches": mismatches,
        "stat_reconciliation_skipped": skipped,
        "stat_reconciliation_bases": bases,
    }


def _normalized_play(row, aliases):
    play = row["raw"]
    start = play.get("start", {})
    possession = str(start.get("team", {}).get("id", ""))
    location = {
        key: start[key] for key in ("yardLine", "yardsToEndzone") if key in start
    }
    return {
        "id": row["id"],
        "drive_id": row["drive_id"],
        "sequence": row["sequence"],
        "quarter": play.get("period", {}).get("number"),
        "clock": play.get("clock", {}).get("displayValue"),
        "play_type": play.get("type", {}).get("text"),
        "description": play.get("text"),
        "home_points": play.get("homeScore"),
        "away_points": play.get("awayScore"),
        "wall_clock": play.get("wallclock"),
        "modified_at": play.get("modified"),
        "stat_yardage": play.get("statYardage"),
        "is_penalty": play.get("isPenalty"),
        "is_turnover": play.get("isTurnover"),
        "start": {
            "down": start.get("down"),
            "yfd": start.get("distance"),
            "possession": aliases.get(possession),
            "location": location,
        },
    }


def normalize_summary(
    payload, received_at, *, event_id=None, game_id=None, game_date=None
):
    """An observed live state or validated final boxscore is produced, without backdating."""
    received = _time(received_at, "summary_received_at", True)
    game, competition, sides = _identity(payload, event_id, game_id, game_date)
    event_id, game_id = game["provider_game_id"], game["game_id"]
    status = competition.get("status", {})
    status_type = status.get("type", {})
    source_state = status_type.get("state")
    if source_state not in {"pre", "in", "post"}:
        raise ValueError(
            f"ESPN game state {source_state!r} was not recognized; pre, in, or post was required."
        )
    complete = status_type.get("completed") is True
    if complete != (source_state == "post"):
        raise ValueError(
            "ESPN completion and game-state flags disagreed; no prediction or settlement was emitted."
        )
    rows, audit = summary_plays(payload)
    player_stats, stats_audit = _player_stats(payload, sides)
    audit.update(stats_audit)
    audit.update(_reconcile_stats(payload, player_stats, sides))
    audit["missing_stat_categories"] = [
        f"{side}_{category}"
        for side in ("home", "away")
        for category in STAT_FIELDS
        if not stats_audit.get(f"{side}_{category}_present")
    ]
    audit["play_by_play_source"] = competition.get("playByPlaySource")
    audit["boxscore_source"] = competition.get("boxscoreSource")
    audit["boxscore_available"] = competition.get("boxscoreAvailable")
    aliases = {
        str(row["team"]["id"]): row["team"]["abbreviation"] for row in sides.values()
    }
    plays = [_normalized_play(row, aliases) for row in rows]
    generated = _time(
        payload.get("meta", {}).get("lastUpdatedAt"), "meta.lastUpdatedAt"
    )
    audit["provider_generated_at"] = generated.isoformat() if generated else None
    later = []
    for row in rows:
        for field in ("wallclock", "modified"):
            value = _time(row["raw"].get(field), f"play {row['id']}.{field}")
            if value and value > received:
                later.append(f"{row['id']}.{field}")
    if generated and generated > received:
        later.append("meta.lastUpdatedAt")
    if later:
        raise ValueError(
            f"ESPN source fields were dated after the recorded receipt: {later[:5]}. A genuine endpoint receipt is required; historical play times cannot be supplied as receipt times."
        )
    source = {
        "adapter": "espn_summary_v1",
        "provider": "espn",
        "provider_game_id": event_id,
        "summary_sha256": digest(payload),
        "local_received_at": received.isoformat(),
        "provider_generated_at": generated.isoformat() if generated else None,
        "timing_basis": "actual_endpoint_receipt",
    }
    result = {
        "provider": "espn",
        "provider_game_id": event_id,
        "game_id": game_id,
        "game": game,
        "snapshot": {
            "game_id": game_id,
            "game_date": game["game_date"],
            "summary": payload,
            "summary_received_at": received.isoformat(),
        },
        "events": [],
        "finals": [],
        "complete": complete,
        "settlement_ready": False,
        "audit": audit,
        "play_history": plays,
    }
    if complete:
        pending = []
        if audit["stat_reconciliation_mismatches"]:
            pending.append("incoherent_boxscore_totals")
        if any(
            row["reason"] == "passing_yard_basis_unresolved"
            for row in audit["stat_reconciliation_skipped"]
        ):
            pending.append("unresolved_stat_comparison")
        if audit["boxscore_available"] is False:
            pending.append("boxscore_unavailable")
        if audit["boxscore_source"] not in (None, "full"):
            pending.append("incomplete_boxscore_source")
        if audit["missing_stat_categories"]:
            pending.append("missing_stat_categories")
        missing_fields = []
        empty_categories = []
        candidate_finals = []
        for side, statistics in player_stats.items():
            for category in STAT_FIELDS:
                if not statistics[category]:
                    empty_categories.append(f"{side}_{category}")
            for market, (category, field) in MARKETS.items():
                for player in statistics[category]:
                    if field in player:
                        candidate_finals.append(
                            {
                                "game_id": game_id,
                                "player": player["name"],
                                "player_id": player["id"],
                                "team_id": str(sides[side]["team"]["id"]),
                                "market": market,
                                "value": player[field],
                                "source": {
                                    **source,
                                    "status": "live_final_stats",
                                    "source_status": status_type.get("name"),
                                    "statistics_origin": "espn_completed_boxscore",
                                },
                            }
                        )
                    else:
                        missing_fields.append(
                            {
                                "side": side,
                                "category": category,
                                "player_id": player["id"],
                                "field": field,
                            }
                        )
        if missing_fields:
            pending.append("incomplete_final_player_values")
        if empty_categories:
            pending.append("empty_final_categories")
        if not candidate_finals:
            pending.append("empty_final_boxscore")
        audit["settlement_pending_reasons"] = pending
        audit["settlement_missing_fields"] = missing_fields
        audit["settlement_empty_categories"] = empty_categories
        if not pending:
            result["settlement_ready"] = True
            result["finals"] = candidate_finals
        return result
    if source_state == "pre":
        # Pre-game responses are retained as raw evidence, without a betting state.
        return result
    if audit["stat_reconciliation_mismatches"]:
        audit["state_suppressed_reason"] = "incoherent_boxscore_totals"
        return result
    if not rows:
        raise ValueError(
            "An in-progress ESPN response was received without any play history; a later complete response is required before a predictor state is emitted."
        )
    teams = {}
    for side, competitor in sides.items():
        team = competitor["team"]
        teams[side] = {
            "id": str(team["id"]),
            "name": team.get("name"),
            "market": team.get("location"),
            "alias": team["abbreviation"],
            "statistics": player_stats[side],
        }
        score = _number(competitor.get("score"), f"{side}.score")
        if score is not None:
            teams[side]["points"] = score
    latest = plays[-1]
    quarter, clock = status.get("period"), status.get("displayClock")
    explicit_clock = quarter is not None and clock is not None
    if not explicit_clock:
        quarter, clock = latest["quarter"], latest["clock"]
    if (
        not isinstance(quarter, int)
        or isinstance(quarter, bool)
        or quarter < 1
        or not re.fullmatch(r"\d{1,2}:\d{2}", str(clock))
    ):
        raise ValueError(
            "A valid current or latest-play ESPN quarter and clock were required; an unfinished game state was not emitted."
        )
    state = {
        "game_id": game_id,
        "game_date": game["game_date"],
        "as_of": received.isoformat(),
        "scheduled": game["scheduled"],
        "quarter": quarter,
        "clock": clock,
        "clock_origin": "competition_status" if explicit_clock else "latest_play",
        "status": "inprogress",
        "weather": {},
        "teams": teams,
        "plays": plays,
        "statistics_origin": "espn_summary_boxscore",
        "source_received_at": {
            "pbp": received.isoformat(),
            "stats": received.isoformat(),
        },
        "local_received_at": received.isoformat(),
        "endpoint_clock_mismatch": False,
        "adapter_audit": audit,
    }
    result["events"] = [
        {
            "type": "state",
            "id": digest([game_id, "state", state]),
            "game_id": game_id,
            "at": received.isoformat(),
            "state": state,
            "source": source,
        }
    ]
    return result


def fetch_core_plays(
    event_id, *, fetcher=fetch_response, page_size=100, max_pages=20, pause_seconds=0.25
):
    """Every advertised play page is captured and count consistency is checked."""
    event_id = _id(event_id)
    if not 1 <= page_size <= 1000 or not 1 <= max_pages <= 100 or pause_seconds < 0:
        raise ValueError(
            "Bounded ESPN pagination was required: page_size 1..1000, max_pages 1..100, and nonnegative pause_seconds."
        )
    responses, selected, expected = [], {}, None
    page = 1
    while True:
        url = (
            f"{CORE_ROOT}/events/{event_id}/competitions/{event_id}/plays?"
            + urllib.parse.urlencode({"limit": page_size, "page": page})
        )
        response = fetcher(url, f"plays_page_{page}")
        payload = response["payload"]
        metadata = tuple(payload.get(key) for key in ("count", "pageSize", "pageCount"))
        page_index = payload.get("pageIndex")
        empty_collection = (
            page == 1
            and page_index == 0
            and metadata[0] == 0
            and metadata[2] == 0
            and payload.get("items") == []
        )
        if (
            any(
                not isinstance(value, int) or isinstance(value, bool) or value < 0
                for value in metadata
            )
            or type(page_index) is not int
            or (page_index != page and not empty_collection)
        ):
            raise ValueError(
                "Valid ESPN count/pageSize/pageCount/pageIndex metadata were required; partial pagination was not accepted."
            )
        if (
            metadata[1] < 1
            or metadata[2] > max_pages
            or metadata[2] != math.ceil(metadata[0] / metadata[1])
        ):
            raise ValueError(
                f"ESPN pagination metadata {metadata!r} exceeded the configured bound or disagreed with the total count; a partial archive was not accepted."
            )
        if expected is not None and metadata != expected:
            raise ValueError(
                "ESPN play counts changed during pagination. The capture was rejected; a fresh cycle is required after the feed has stabilized."
            )
        expected = metadata
        items = payload.get("items")
        if not isinstance(items, list):
            raise TypeError(
                "An ESPN play item list was required; a partial archive was not accepted."
            )
        for item in items:
            key = str(item.get("id", ""))
            ref = item.get("$ref", "")
            if (
                not key
                or f"/events/{event_id}/competitions/{event_id}/plays/" not in ref
            ):
                raise ValueError(
                    "A core play was not matched to the requested ESPN event. Cross-game or reference-only records were rejected."
                )
            if key in selected:
                raise ValueError(
                    f"ESPN play {key} was repeated across pages; pagination overlap was rejected before completeness was asserted."
                )
            if not str(item.get("sequenceNumber", "")).isdigit():
                raise ValueError(
                    f"ESPN core play {key} was received without a numeric sequenceNumber."
                )
            selected[key] = item
        responses.append(response)
        if page >= expected[2]:
            break
        page += 1
        time.sleep(pause_seconds)
    if len(selected) != expected[0]:
        raise ValueError(
            f"Only {len(selected)} unique ESPN plays were received against an advertised {expected[0]}; no complete archive was emitted."
        )
    return {
        "plays": sorted(
            selected.values(),
            key=lambda item: (int(item["sequenceNumber"]), str(item["id"])),
        ),
        "raw_responses": responses,
        "audit": {
            "core_play_count": len(selected),
            "core_pages": len(responses),
            "core_complete": True,
        },
    }


def core_play_history(payload, event_id):
    """Core play details are projected for archive queries without predictor states."""
    event_id = _id(event_id)
    items = payload.get("items")
    if not isinstance(items, list):
        raise TypeError(
            "An ESPN core page with an items list is required for archival play indexing."
        )
    result = []
    seen = set()
    for play in items:
        if not isinstance(play, dict):
            raise TypeError(
                "Each ESPN core play must be an object before archival indexing."
            )
        play_id = str(play.get("id", ""))
        reference = play.get("$ref", "")
        if (
            not play_id
            or play_id in seen
            or not isinstance(reference, str)
            or not urllib.parse.urlsplit(reference)
            .path.rstrip("/")
            .endswith(f"/events/{event_id}/competitions/{event_id}/plays/{play_id}")
        ):
            raise ValueError(
                f"A unique core play belonging to ESPN event {event_id} was required; the supplied play {play_id!r} cannot be indexed."
            )
        seen.add(play_id)
        result.append(
            {
                **play,
                "id": play_id,
                "sequence": _number(
                    play.get("sequenceNumber"), "core_play.sequenceNumber"
                ),
                "modified_at": play.get("modified"),
                "wall_clock": play.get("wallclock"),
                "quarter": play.get("period", {}).get("number"),
                "clock": play.get("clock", {}).get("displayValue"),
                "play_type": play.get("type", {}).get("text"),
                "description": play.get("text"),
            }
        )
    return result


def collect_game(
    event_id,
    *,
    game_id=None,
    game_date=None,
    include_core_plays=False,
    core_page_size=100,
    fetcher=fetch_response,
):
    """One summary and optional complete play archive are returned with receipt metadata."""
    event_id = _id(event_id)
    response = fetcher(
        f"{SITE_ROOT}/summary?" + urllib.parse.urlencode({"event": event_id}), "summary"
    )
    result = normalize_summary(
        response["payload"],
        response["received_at"],
        event_id=event_id,
        game_id=game_id,
        game_date=game_date,
    )
    result["raw_responses"] = [response]
    if include_core_plays:
        time.sleep(0.25)
        archive = fetch_core_plays(event_id, fetcher=fetcher, page_size=core_page_size)
        result["raw_responses"].extend(archive["raw_responses"])
        result["core_plays"] = archive["plays"]
        result["audit"].update(archive["audit"])
        summary_rows, _ = summary_plays(response["payload"])
        summary_ids = {row["id"] for row in summary_rows}
        core_ids = {str(play["id"]) for play in archive["plays"]}
        result["audit"].update(
            summary_only_play_ids=sorted(summary_ids - core_ids),
            core_only_play_ids=sorted(core_ids - summary_ids),
        )
    return result


def discover_games(start_date, end_date=None, *, fetcher=fetch_response):
    """A bounded NFL scoreboard date range is returned with explicit game identities."""
    try:
        start = date.fromisoformat(start_date)
        end = date.fromisoformat(end_date) if end_date else start
    except (ValueError, TypeError):
        raise ValueError(
            "Discovery dates were required in YYYY-MM-DD form; a value such as 2026-09-13 is required."
        ) from None
    if not 0 <= (end - start).days <= 30:
        raise ValueError(
            "An inclusive discovery range of 1 to 31 days was required; reversed or larger ranges were rejected."
        )
    dates = start.strftime("%Y%m%d")
    if end != start:
        dates += "-" + end.strftime("%Y%m%d")
    url = f"{SITE_ROOT}/scoreboard?" + urllib.parse.urlencode(
        {"dates": dates, "limit": 1000}
    )
    response = fetcher(url, "scoreboard")
    return {
        **_scoreboard_inventory(response),
        "from_date": start.isoformat(),
        "through_date": end.isoformat(),
    }


def discover_calendar(year, *, fetcher=fetch_response):
    """A calendar-year inventory is returned with each game's actual season retained."""
    if isinstance(year, bool) or not isinstance(year, int) or not 1000 <= year <= 9999:
        raise ValueError("A four-digit integer calendar year such as 2023 is required.")
    url = f"{SITE_ROOT}/scoreboard?" + urllib.parse.urlencode(
        {"dates": year, "limit": 1000}
    )
    return {
        **_scoreboard_inventory(fetcher(url, "scoreboard")),
        "calendar_year": year,
        "from_date": f"{year}-01-01",
        "through_date": f"{year}-12-31",
    }


def _scoreboard_inventory(response):
    """Scoreboard identities and explicit completion states are checked once."""
    events = response["payload"].get("events")
    if not isinstance(events, list):
        raise TypeError(
            "An ESPN scoreboard event list was required; discovery could not be completed."
        )
    if len(events) >= 1000:
        raise ValueError(
            "The ESPN scoreboard result limit was reached; a shorter date range is required before completeness can be assumed."
        )
    games = []
    seen = set()
    for event in events:
        game, competition, _ = _identity({"header": event}, event.get("id"), None, None)
        if game["provider_game_id"] in seen:
            raise ValueError(
                "Duplicate ESPN games were received in the scoreboard; the discovery response must be checked."
            )
        seen.add(game["provider_game_id"])
        game["status"] = event.get("status", competition.get("status", {})).get(
            "type", {}
        )
        games.append(game)
    return {
        "provider": "espn",
        "games": sorted(
            games, key=lambda game: (game["scheduled"], game["provider_game_id"])
        ),
        "raw_responses": [response],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--event")
    target.add_argument(
        "--list-date", help="A starting NFL discovery date in YYYY-MM-DD form."
    )
    parser.add_argument(
        "--through-date",
        help="An optional last discovery date; the inclusive range is limited to 31 days.",
    )
    parser.add_argument("--game-id")
    parser.add_argument("--game-date")
    parser.add_argument("--include-core-plays", action="store_true")
    args = parser.parse_args()
    if args.list_date:
        result = discover_games(args.list_date, args.through_date)
        print(json.dumps(result["games"], indent=2))
        return
    else:
        if args.through_date:
            parser.error("--through-date is only supported with --list-date.")
        result = collect_game(
            args.event,
            game_id=args.game_id,
            game_date=args.game_date,
            include_core_plays=args.include_core_plays,
        )
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
