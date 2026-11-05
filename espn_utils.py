"""Shared statistic keys, payload hashes, and timestamps are preserved from BBLP."""

import hashlib
import json
from datetime import datetime, timezone

MARKETS = {
    "player_pass_attempts": ("passing", "attempts"),
    "player_pass_yds": ("passing", "yards"),
    "player_rush_attempts": ("rushing", "attempts"),
    "player_rush_yds": ("rushing", "yards"),
    "player_receptions": ("receiving", "receptions"),
    "player_reception_yds": ("receiving", "yards"),
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def timestamp(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, timezone.utc)
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError(f"A timezone is required in timestamp {value!r}.")
    return result
