"""ESPN normalization, receipt ordering, and complete pagination are checked offline."""

import copy
import http.client
import io
import unittest
from unittest.mock import Mock, patch

from espn_feed import (
    collect_game,
    discover_calendar,
    discover_games,
    fetch_core_plays,
    fetch_response,
    normalize_summary,
    summary_plays,
)


def play(play_id="101", sequence="100", modified="2026-09-13T17:01:00Z"):
    return {
        "id": play_id,
        "sequenceNumber": sequence,
        "modified": modified,
        "wallclock": "2026-09-13T17:00:50Z",
        "period": {"number": 1},
        "clock": {"displayValue": "14:10"},
        "type": {"text": "Rush"},
        "text": "A rush was recorded.",
        "homeScore": 0,
        "awayScore": 0,
        "statYardage": -2,
        "start": {
            "down": 1,
            "distance": 10,
            "team": {"id": "1"},
            "yardLine": 25,
            "yardsToEndzone": 75,
        },
    }


def summary(completed=False):
    return {
        "header": {
            "id": "123",
            "season": {"year": 2026},
            "competitions": [
                {
                    "id": "123",
                    "date": "2026-09-13T17:00:00Z",
                    "status": {
                        "type": {
                            "state": "post" if completed else "in",
                            "completed": completed,
                            "name": "STATUS_FINAL"
                            if completed
                            else "STATUS_IN_PROGRESS",
                        }
                    },
                    "competitors": [
                        {
                            "homeAway": side,
                            "score": "0",
                            "team": {
                                "id": team_id,
                                "displayName": name,
                                "name": name,
                                "location": "Test",
                                "abbreviation": side.upper(),
                            },
                        }
                        for side, team_id, name in (
                            ("away", "2", "Away Team"),
                            ("home", "1", "Home Team"),
                        )
                    ],
                }
            ],
        },
        "drives": {
            "previous": [{"id": "d1", "plays": [play()]}],
            "current": {"id": "d2", "plays": [play("102", "200")]},
        },
        "boxscore": {
            "players": [
                {
                    "team": {"id": "1"},
                    "statistics": [
                        {
                            "name": "passing",
                            "keys": ["completions/passingAttempts", "passingYards"],
                            "athletes": [
                                {
                                    "athlete": {
                                        "id": "11",
                                        "displayName": "Passing Player",
                                    },
                                    "stats": ["2/3", "24"],
                                }
                            ],
                        },
                        {
                            "name": "rushing",
                            "keys": ["rushingAttempts", "rushingYards"],
                            "athletes": [
                                {
                                    "athlete": {
                                        "id": "12",
                                        "displayName": "Rushing Player",
                                    },
                                    "stats": ["1", "-2"],
                                }
                            ],
                        },
                        {
                            "name": "receiving",
                            "keys": [
                                "receptions",
                                "receivingYards",
                                "receivingTargets",
                            ],
                            "athletes": [
                                {
                                    "athlete": {
                                        "id": "13",
                                        "displayName": "Receiving Player",
                                    },
                                    "stats": ["0", "--", "1"],
                                }
                            ],
                        },
                    ],
                }
            ],
            "teams": [
                {
                    "team": {"id": "1"},
                    "statistics": [
                        {"name": "totalYards", "displayValue": "22", "value": "-"}
                    ],
                }
            ],
        },
        "meta": {"lastUpdatedAt": "2026-09-13T17:01:10Z"},
        "article": {"headline": "Future outcome must be excluded"},
        "winprobability": [{"homeWinPercentage": 1}],
    }


def ready_summary():
    data = summary(True)
    competition = data["header"]["competitions"][0]
    competition.update(boxscoreAvailable=True, boxscoreSource="full")
    home = data["boxscore"]["players"][0]
    home["statistics"][0]["keys"].append("sacks-sackYardsLost")
    home["statistics"][0]["athletes"][0]["stats"].append("0-0")
    home["statistics"][2]["athletes"][0]["stats"] = ["2", "24", "2"]
    for category in home["statistics"]:
        category["totals"] = list(category["athletes"][0]["stats"])
    away = copy.deepcopy(home)
    away["team"]["id"] = "2"
    for category in away["statistics"]:
        for player in category["athletes"]:
            player["athlete"]["id"] += "0"
            player["athlete"]["displayName"] += " Away"
    data["boxscore"]["players"].append(away)
    return data


class ESPNTests(unittest.TestCase):
    def test_truncated_chunked_body_is_reported_as_retryable_request_failure(self):
        socket = Mock()
        socket.makefile.return_value = io.BytesIO(
            b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n20\r\n{"incomplete":'
        )
        response = http.client.HTTPResponse(socket)
        response.begin()
        with (
            patch("urllib.request.urlopen", return_value=response),
            self.assertRaisesRegex(RuntimeError, "valid ESPN summary response"),
        ):
            fetch_response("https://site.api.espn.com/test", "summary")

    def test_preseason_qbr_key_without_display_column_is_explicitly_aligned(self):
        data = ready_summary()
        category = data["boxscore"]["players"][0]["statistics"][0]
        category.update(
            keys=[
                "completions/passingAttempts",
                "passingYards",
                "yardsPerPassAttempt",
                "passingTouchdowns",
                "interceptions",
                "sacks-sackYardsLost",
                "adjQBR",
                "QBRating",
            ],
            labels=["C/ATT", "YDS", "AVG", "TD", "INT", "SACKS", "RTG"],
            totals=["2/3", "24", "8.0", "0", "0", "0-0", "92.4"],
        )
        category["athletes"][0]["stats"] = list(category["totals"])
        result = normalize_summary(data, "2026-09-13T17:02:00Z")
        self.assertTrue(result["settlement_ready"])
        self.assertEqual(result["audit"]["passing_qbr_column_omitted"], 1)
        self.assertEqual(result["audit"]["stat_reconciliation_mismatches"], [])
        self.assertEqual(len(category["keys"]), 8)
        category["labels"][-1] = "QBR"
        with self.assertRaisesRegex(ValueError, "aligned statistic columns"):
            normalize_summary(data, "2026-09-13T17:02:00Z")

    def test_live_state_preserves_current_drive_missing_and_negative_stats(self):
        data = summary()
        data["drives"]["current"]["plays"][0]["clock"]["displayValue"] = "13:40"
        result = normalize_summary(data, "2026-09-13T17:02:00Z")
        state = result["events"][0]["state"]
        self.assertEqual(result["game"]["home_team"], "Home Team")
        self.assertEqual(result["game"]["game_date"], "2026-09-13")
        self.assertEqual(len(state["plays"]), 2)
        self.assertEqual(state["clock_origin"], "latest_play")
        self.assertEqual(state["clock"], "13:40")
        self.assertEqual(
            state["teams"]["home"]["statistics"]["passing"][0]["attempts"], 3
        )
        self.assertEqual(
            state["teams"]["home"]["statistics"]["rushing"][0]["yards"], -2
        )
        receiving = state["teams"]["home"]["statistics"]["receiving"][0]
        self.assertEqual(receiving["receptions"], 0)
        self.assertNotIn("yards", receiving)
        self.assertEqual(
            state["teams"]["home"]["statistics"]["summary"]["total_yards"], 22
        )
        self.assertEqual(state["as_of"], "2026-09-13T17:02:00+00:00")
        self.assertNotIn("article", state)
        self.assertNotIn("winprobability", state)
        self.assertEqual(result["finals"], [])

    def test_final_boxscore_only_settles_and_missing_value_does_not_become_zero(self):
        result = normalize_summary(summary(True), "2026-09-13T20:02:00Z")
        self.assertTrue(result["complete"])
        self.assertFalse(result["settlement_ready"])
        self.assertEqual(result["events"], [])
        self.assertEqual(len(result["play_history"]), 2)
        self.assertEqual(result["finals"], [])
        self.assertIn(
            "incomplete_final_player_values",
            result["audit"]["settlement_pending_reasons"],
        )
        self.assertEqual(
            result["snapshot"]["summary"]["boxscore"]["players"][0]["statistics"][2][
                "athletes"
            ][0]["stats"][0],
            "0",
        )

    def test_ready_final_is_settled_and_final_conflicts_are_withheld(self):
        data = ready_summary()
        good = normalize_summary(data, "2026-09-13T20:02:00Z")
        self.assertTrue(good["complete"])
        self.assertTrue(good["settlement_ready"])
        self.assertEqual(len(good["finals"]), 12)
        self.assertEqual(good["events"], [])
        data["boxscore"]["teams"][0]["statistics"].append(
            {"name": "rushingYards", "displayValue": "-3"}
        )
        bad = normalize_summary(data, "2026-09-13T20:03:00Z")
        self.assertTrue(bad["complete"])
        self.assertFalse(bad["settlement_ready"])
        self.assertEqual(bad["finals"], [])
        self.assertEqual(bad["events"], [])
        self.assertEqual(len(bad["play_history"]), 2)
        self.assertIn(
            "incoherent_boxscore_totals", bad["audit"]["settlement_pending_reasons"]
        )

    def test_empty_or_declared_unavailable_final_is_retryable_without_predictor_state(
        self,
    ):
        for empty in (True, False):
            data = ready_summary()
            data["header"]["competitions"][0]["boxscoreAvailable"] = False
            if empty:
                data["boxscore"] = {}
            response = {"payload": data, "received_at": "2026-09-13T20:02:00Z"}
            result = collect_game(
                "123", fetcher=lambda url, endpoint, response=response: response
            )
            self.assertTrue(result["complete"])
            self.assertFalse(result["settlement_ready"])
            self.assertEqual(result["finals"], [])
            self.assertEqual(result["events"], [])
            self.assertEqual(len(result["play_history"]), 2)
            self.assertEqual(result["raw_responses"], [response])
            self.assertIn(
                "boxscore_unavailable", result["audit"]["settlement_pending_reasons"]
            )

    def test_all_six_supplied_category_market_totals_are_checked(self):
        for category_index, stat_index, bad_value, field in (
            (0, 0, "2/30", "attempts"),
            (0, 1, "240", "yards"),
            (1, 0, "10", "attempts"),
            (1, 1, "-3", "yards"),
            (2, 0, "20", "receptions"),
            (2, 1, "240", "yards"),
        ):
            with self.subTest(category=category_index, field=field):
                data = ready_summary()
                data["header"]["competitions"][0]["status"]["type"].update(
                    state="in", completed=False, name="STATUS_IN_PROGRESS"
                )
                category = data["boxscore"]["players"][0]["statistics"][category_index]
                category["athletes"][0]["stats"][stat_index] = bad_value
                result = normalize_summary(data, "2026-09-13T20:02:00Z")
                self.assertEqual(result["events"], [])
                self.assertTrue(
                    any(
                        row["category"] == category["name"] and row["field"] == field
                        for row in result["audit"]["stat_reconciliation_mismatches"]
                    )
                )

    def test_missing_category_totals_are_explicitly_audited(self):
        result = normalize_summary(summary(), "2026-09-13T20:02:00Z")
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["audit"]["stat_reconciliation_checks"], 0)
        self.assertEqual(
            {row["reason"] for row in result["audit"]["stat_reconciliation_skipped"]},
            {"missing_or_unaligned_totals"},
        )

    def test_reported_net_passing_total_requires_explicit_sack_basis(self):
        data = ready_summary()
        categories = data["boxscore"]["players"][0]["statistics"]
        categories[0]["athletes"][0]["stats"] = ["21/32", "257", "6-31"]
        categories[0]["totals"] = ["21/32", "226", "6-31"]
        categories[2]["athletes"][0]["stats"] = ["21", "257", "32"]
        categories[2]["totals"] = ["21", "257", "32"]
        team_stats = data["boxscore"]["teams"][0]["statistics"]
        team_stats.append({"name": "netPassingYards", "displayValue": "226"})
        good = normalize_summary(data, "2026-09-13T20:02:00Z")
        self.assertTrue(good["settlement_ready"])
        basis = next(
            row
            for row in good["audit"]["stat_reconciliation_bases"]
            if row["side"] == "home"
        )
        self.assertEqual(basis["expected_gross_yards"], 257)
        self.assertEqual(basis["reported_category_total"], 226)
        self.assertEqual(basis["comparison"], "category_net_plus_reported_sack_yards")
        categories[0]["athletes"][0]["stats"][1] = "258"
        bad = normalize_summary(data, "2026-09-13T20:03:00Z")
        self.assertFalse(bad["settlement_ready"])
        self.assertEqual(bad["finals"], [])
        self.assertEqual(
            bad["audit"]["stat_reconciliation_mismatches"][0]["expected"], 257
        )
        categories[0]["athletes"][0]["stats"][1] = "257"
        team_stats.pop()
        unresolved = normalize_summary(data, "2026-09-13T20:04:00Z")
        self.assertFalse(unresolved["settlement_ready"])
        self.assertEqual(unresolved["finals"], [])
        self.assertEqual(unresolved["events"], [])
        self.assertIn(
            "unresolved_stat_comparison",
            unresolved["audit"]["settlement_pending_reasons"],
        )
        self.assertTrue(
            any(
                row["reason"] == "passing_yard_basis_unresolved"
                for row in unresolved["audit"]["stat_reconciliation_skipped"]
            )
        )

    def test_receipt_cannot_be_historically_backdated(self):
        with self.assertRaisesRegex(ValueError, "after the recorded receipt"):
            normalize_summary(summary(True), "2026-09-13T17:00:00Z")
        with self.assertRaisesRegex(ValueError, "timestamp"):
            normalize_summary(summary(), None)

    def test_identity_is_explicit_and_validated(self):
        with self.assertRaisesRegex(ValueError, "was requested"):
            normalize_summary(summary(), "2026-09-13T17:02:00Z", event_id="456")
        data = summary()
        data["header"]["competitions"][0]["competitors"][0]["homeAway"] = "home"
        with self.assertRaisesRegex(ValueError, "home and one away"):
            normalize_summary(data, "2026-09-13T17:02:00Z")
        with self.assertRaisesRegex(ValueError, "game_date"):
            normalize_summary(summary(), "2026-09-13T17:02:00Z", game_date="not-a-date")
        with self.assertRaisesRegex(ValueError, "disagreed with the ESPN kickoff date"):
            normalize_summary(summary(), "2026-09-13T17:02:00Z", game_date="2026-09-14")

    def test_status_disagreement_is_rejected(self):
        data = summary(True)
        data["header"]["competitions"][0]["status"]["type"]["state"] = "in"
        with self.assertRaisesRegex(ValueError, "flags disagreed"):
            normalize_summary(data, "2026-09-13T20:02:00Z")

    def test_correction_can_reduce_yards_without_clamping(self):
        data = summary()
        first = normalize_summary(data, "2026-09-13T17:02:00Z")
        data["boxscore"]["players"][0]["statistics"][1]["athletes"][0]["stats"][1] = (
            "-3"
        )
        second = normalize_summary(data, "2026-09-13T17:03:00Z")
        self.assertNotEqual(first["events"][0]["id"], second["events"][0]["id"])
        self.assertEqual(
            second["events"][0]["state"]["teams"]["home"]["statistics"]["rushing"][0][
                "yards"
            ],
            -3,
        )

    def test_known_stat_conflict_suppresses_state_and_preserves_history(self):
        data = summary()
        data["boxscore"]["teams"][0]["statistics"].append(
            {"name": "rushingYards", "displayValue": "-3"}
        )
        result = normalize_summary(data, "2026-09-13T17:02:00Z")
        self.assertEqual(result["events"], [])
        self.assertEqual(len(result["play_history"]), 2)
        self.assertEqual(
            result["audit"]["state_suppressed_reason"], "incoherent_boxscore_totals"
        )
        self.assertEqual(
            result["audit"]["stat_reconciliation_mismatches"][0]["player_sum"], -2
        )
        data["boxscore"]["players"][0]["statistics"][1]["athletes"][0]["stats"][1] = (
            "--"
        )
        missing = normalize_summary(data, "2026-09-13T17:02:00Z")
        self.assertEqual(len(missing["events"]), 1)
        self.assertEqual(missing["audit"]["stat_reconciliation_checks"], 0)

    def test_receptions_reconcile_with_confirmed_completions_and_net_yards_are_excluded(
        self,
    ):
        data = summary()
        categories = data["boxscore"]["players"][0]["statistics"]
        categories[0]["totals"] = ["2/3", "24"]
        categories[2]["totals"] = ["0", "--", "1"]
        result = normalize_summary(data, "2026-09-13T17:02:00Z")
        self.assertEqual(result["events"], [])
        self.assertEqual(
            result["audit"]["stat_reconciliation_mismatches"][0]["comparison"],
            "completed_passes",
        )
        categories[2]["athletes"][0]["stats"][0] = "2"
        categories[2]["totals"][0] = "2"
        data["boxscore"]["teams"][0]["statistics"].append(
            {"name": "netPassingYards", "displayValue": "0"}
        )
        coherent = normalize_summary(data, "2026-09-13T17:02:00Z")
        self.assertEqual(len(coherent["events"]), 1)
        self.assertEqual(coherent["audit"]["stat_reconciliation_checks"], 4)

    def test_latest_duplicate_revision_is_selected_and_ambiguous_conflict_fails(self):
        data = summary()
        revised = play(modified="2026-09-13T17:01:20Z")
        revised["statYardage"] = -3
        data["drives"]["current"]["plays"].append(revised)
        rows, audit = summary_plays(data)
        self.assertEqual(len(rows), 2)
        self.assertEqual(audit["duplicate_play_ids"], 1)
        self.assertEqual(rows[0]["raw"]["statYardage"], -3)
        revised["modified"] = "2026-09-13T17:01:00Z"
        with self.assertRaisesRegex(ValueError, "Conflicting ESPN revisions"):
            summary_plays(data)

    def test_stat_columns_and_nonfinite_values_are_rejected(self):
        data = summary()
        data["boxscore"]["players"][0]["statistics"][0]["athletes"][0]["stats"].append(
            "0"
        )
        with self.assertRaisesRegex(ValueError, "aligned statistic columns"):
            normalize_summary(data, "2026-09-13T17:02:00Z")
        data = summary()
        data["boxscore"]["players"][0]["statistics"][1]["athletes"][0]["stats"][1] = (
            "NaN"
        )
        with self.assertRaisesRegex(ValueError, "finite statistic"):
            normalize_summary(data, "2026-09-13T17:02:00Z")

    def test_raw_summary_receipt_is_exposed_by_collector(self):
        captured = {
            "payload": summary(True),
            "received_at": "2026-09-13T20:02:00Z",
            "endpoint": "summary",
            "provider": "espn",
        }
        result = collect_game(
            "123", game_id="shared", fetcher=lambda url, endpoint: captured
        )
        self.assertEqual(result["raw_responses"], [captured])
        self.assertEqual(result["game_id"], "shared")
        self.assertEqual(
            result["snapshot"]["summary_received_at"], "2026-09-13T20:02:00+00:00"
        )

    def test_collector_can_request_a_larger_archive_page(self):
        calls = []

        def fetcher(url, endpoint):
            calls.append(url)
            data = (
                summary(True)
                if endpoint == "summary"
                else {
                    "count": 1,
                    "pageSize": 1000,
                    "pageCount": 1,
                    "pageIndex": 1,
                    "items": [
                        {
                            **play(),
                            "$ref": "https://sports.core.api.espn.com/events/123/competitions/123/plays/101",
                        }
                    ],
                }
            )
            return {
                "payload": data,
                "received_at": "2026-09-13T20:02:00Z",
                "endpoint": endpoint,
                "provider": "espn",
            }

        result = collect_game(
            "123", include_core_plays=True, core_page_size=1000, fetcher=fetcher
        )
        self.assertIn("limit=1000", calls[1])
        self.assertEqual(result["audit"]["core_play_count"], 1)

    def test_discovery_is_bounded_and_includes_explicit_identity(self):
        calls = []

        def fetcher(url, endpoint):
            calls.append(url)
            return {"payload": {"events": [summary()["header"]]}, "endpoint": endpoint}

        result = discover_games("2026-09-13", "2026-09-14", fetcher=fetcher)
        self.assertEqual(result["games"][0]["provider_game_id"], "123")
        self.assertEqual(result["games"][0]["away_team"], "Away Team")
        self.assertIn("dates=20260913-20260914", calls[0])
        with self.assertRaisesRegex(ValueError, "1 to 31"):
            discover_games("2026-09-13", "2027-01-01", fetcher=fetcher)
        self.assertEqual(len(calls), 1)

    def test_calendar_inventory_preserves_prior_season_and_rejects_truncation(self):
        calls = []
        event = summary(True)["header"]
        event["season"] = {"year": 2025, "type": 3}
        event["competitions"][0]["date"] = "2026-01-18T18:00:00Z"

        def fetcher(url, endpoint):
            calls.append(url)
            return {"payload": {"events": [event]}}

        result = discover_calendar(2026, fetcher=fetcher)
        self.assertEqual(result["games"][0]["season"], {"year": 2025, "type": 3})
        self.assertIn("dates=2026&limit=1000", calls[0])
        with self.assertRaisesRegex(ValueError, "result limit"):
            discover_calendar(
                2026, fetcher=lambda u, e: {"payload": {"events": [event] * 1000}}
            )
        with self.assertRaisesRegex(ValueError, "four-digit"):
            discover_calendar(True, fetcher=fetcher)
        self.assertEqual(len(calls), 1)

    def test_every_page_is_fetched_with_count_and_identity_checks(self):
        calls = []

        def fetcher(url, endpoint):
            calls.append(url)
            index = len(calls)
            items = [
                {
                    **play(str(i), str(i)),
                    "$ref": f"http://sports.core.api.espn.com/v2/sports/football/leagues/nfl/events/123/competitions/123/plays/{i}",
                }
                for i in ([1, 2] if index == 1 else [3])
            ]
            return {
                "payload": {
                    "count": 3,
                    "pageSize": 2,
                    "pageCount": 2,
                    "pageIndex": index,
                    "items": items,
                }
            }

        result = fetch_core_plays("123", fetcher=fetcher, page_size=2, pause_seconds=0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(result["plays"]), 3)
        self.assertTrue(result["audit"]["core_complete"])

    def test_empty_core_collection_retains_receipt_without_invented_plays(self):
        payload = {
            "count": 0,
            "pageSize": 25,
            "pageCount": 0,
            "pageIndex": 0,
            "items": [],
        }
        response = {"payload": payload}
        fetcher = Mock(return_value=response)
        result = fetch_core_plays("123", fetcher=fetcher, page_size=1000)
        self.assertEqual(result["plays"], [])
        self.assertEqual(result["raw_responses"], [response])
        self.assertTrue(result["audit"]["core_complete"])
        self.assertEqual(fetcher.call_count, 1)
        for changes in ({"count": 1}, {"items": [play()]}, {"pageIndex": False}):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(ValueError, "metadata"),
            ):
                fetch_core_plays(
                    "123",
                    fetcher=lambda u, e, changes=changes: {
                        "payload": {**payload, **changes}
                    },
                )

    def test_changed_counts_and_truncated_pages_are_rejected(self):
        for changed in (True, False):
            calls = []

            def fetcher(url, endpoint, calls=calls, changed=changed):
                calls.append(url)
                index = len(calls)
                item = {
                    **play(str(index), str(index)),
                    "$ref": f"https://sports.core.api.espn.com/events/123/competitions/123/plays/{index}",
                }
                return {
                    "payload": {
                        "count": 4 if changed and index == 2 else 3,
                        "pageSize": 2,
                        "pageCount": 2,
                        "pageIndex": index,
                        "items": [item],
                    }
                }

            with self.assertRaisesRegex(
                ValueError, "changed during pagination|Only 2 unique"
            ):
                fetch_core_plays("123", fetcher=fetcher, page_size=2, pause_seconds=0)


if __name__ == "__main__":
    unittest.main()
