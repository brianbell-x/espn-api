# ESPN NFL API

An unofficial, read-only Python adapter has been extracted from BBLP for ESPN's public NFL scoreboard, summary, and play endpoints. No API keys, account operations, or betting execution are required or included.

## Use

Python 3.10+ is required. Timezone data are supplied by `tzdata`, including on Windows; HTTP requests are made with the standard library.

```sh
python -m pip install .
python -B espn_feed.py --list-date 2026-09-13
python -B espn_feed.py --event 401671889 --include-core-plays
```

The CLI is also installed as `espn-nfl`. JSON is printed to standard output.

```python
from espn_feed import collect_game, normalize_summary

game = collect_game("401671889", include_core_plays=True)
normalized = normalize_summary(
    game["snapshot"]["summary"],
    game["snapshot"]["summary_received_at"],
    event_id=game["provider_game_id"],
)
```

| Python interface | Returned data |
| --- | --- |
| `discover_games(start_date, end_date=None)` | Game identities and statuses for up to 31 inclusive days |
| `discover_calendar(year)` | Calendar-year inventory with actual season metadata preserved |
| `collect_game(event_id, include_core_plays=False)` | Normalized summary and optional core play pages |
| `normalize_summary(payload, received_at)` | Offline normalization using the actual receipt timestamp |
| `fetch_core_plays(event_id)` | Ordered plays with checked pagination |
| `core_play_history(payload, event_id)` | Projected fields from a core play page |

## Output and limits

Raw payloads, receipt times, selected headers, and hashes are retained. In-progress states are returned in `events`; validated final statistics are returned in `finals` for passing attempts/yards, rushing attempts/yards, and receptions/receiving yards. The inherited `market` labels and `settlement_ready` field are preserved. Completion is checked separately from final-stat readiness. Missing or contradictory values are withheld, with reasons recorded in `audit`; negative yardage and corrections are preserved. Historical live states are not reconstructed from final boxscores.

Requests are bounded by a 20-second timeout. Core pagination is limited to 20 pages by default, with a 0.25-second pause. Base-provider failures are surfaced without automatic retries.

An optional `espn_cache.ResponseCache(output_directory)` can be supplied as `fetcher`. Receipts are cached on disk with hash checks, atomic writes, and up to three attempts by default. Cached responses are reused without expiry; this option is intended for fixed historical captures, not fresh live polling.

## Validation and provenance

```sh
python -B -m unittest discover -v
```

Tests are performed offline with synthetic responses and temporary files. Live availability and historical coverage are not established by this suite. No supported ESPN API contract is assumed.

The provider, utility semantics, cache helpers, and tests were preserved from BBLP. Its season-specific batch runner, database integration, models, and collected artifacts were excluded.
