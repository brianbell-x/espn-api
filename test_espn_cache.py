"""Cache integrity, bounded retries, and atomic replacement are checked offline."""

import ctypes
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import espn_cache as cache_module
from espn_utils import digest

CUTOFF = "2026-09-19T07:29:52+00:00"

def response(url, endpoint, payload):
    return {
        "provider": "espn",
        "url": url,
        "endpoint": endpoint,
        "payload": payload,
        "payload_sha256": digest(payload),
        "received_at": CUTOFF,
        "requested_at": CUTOFF,
        "http_status": 200,
        "headers": {},
    }


class ResponseCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pause = patch("time.sleep")
        self.pause.start()
        self.addCleanup(self.pause.stop)

    def cache(self, fetcher=None, **kwargs):
        if fetcher is None:
            fetcher = Mock(side_effect=AssertionError("Unexpected network request"))
        return cache_module.ResponseCache(self.root, fetcher=fetcher, delay=0, **kwargs)

    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics are required")
    def test_checkpoint_replace_succeeds_after_real_reader_lock_is_released(self):
        from ctypes import wintypes

        path = self.root / "checkpoint.json"
        cache_module.write_json(path, {"generation": 1})
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        # Reads/writes are shared, but deletion/replacement is denied by this reader.
        handle = kernel.CreateFileW(str(path), 0x80000000, 3, None, 3, 0x80, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        released = False

        def release_reader(_delay):
            nonlocal released
            self.assertEqual(cache_module.read_json(path), {"generation": 1})
            self.assertEqual(
                cache_module.read_json(path.with_suffix(".json.tmp")), {"generation": 2}
            )
            self.assertTrue(kernel.CloseHandle(handle))
            released = True

        try:
            with (
                patch.object(cache_module.time, "sleep", side_effect=release_reader) as pause,
                patch.object(cache_module.os, "replace", wraps=os.replace) as replace,
            ):
                cache_module.write_json(path, {"generation": 2})
            self.assertEqual(replace.call_count, 2)
            self.assertEqual(pause.call_count, 1)
            self.assertEqual(cache_module.read_json(path), {"generation": 2})
            self.assertFalse(path.with_suffix(".json.tmp").exists())
        finally:
            if not released:
                kernel.CloseHandle(handle)

    def test_checkpoint_windows_access_error_exhaustion_preserves_both_files(self):
        path = self.root / "checkpoint.json"
        cache_module.write_json(path, {"generation": 1})
        denied = PermissionError("A Windows reader is retaining the checkpoint.")
        denied.winerror = 5
        with (
            patch.object(cache_module.os, "replace", side_effect=denied) as replace,
            patch.object(cache_module.time, "sleep") as pause,
            self.assertRaises(PermissionError),
        ):
            cache_module.write_json(path, {"generation": 2})
        self.assertEqual(replace.call_count, 8)
        self.assertEqual(pause.call_count, 7)
        self.assertAlmostEqual(sum(call.args[0] for call in pause.call_args_list), 3.55)
        self.assertEqual(cache_module.read_json(path), {"generation": 1})
        self.assertEqual(
            cache_module.read_json(path.with_suffix(".json.tmp")), {"generation": 2}
        )

    def test_checkpoint_unrelated_replace_error_is_not_retried(self):
        path = self.root / "checkpoint.json"
        error = OSError("Disk capacity was exhausted.")
        error.winerror = 112
        with (
            patch.object(cache_module.os, "replace", side_effect=error) as replace,
            patch.object(cache_module.time, "sleep") as pause,
            self.assertRaises(OSError),
        ):
            cache_module.write_json(path, {"generation": 2})
        self.assertEqual(replace.call_count, 1)
        pause.assert_not_called()
        self.assertEqual(
            cache_module.read_json(path.with_suffix(".json.tmp")), {"generation": 2}
        )

    def test_retry_then_restart_uses_original_receipt_and_no_network(self):
        url = "https://site.api.espn.com/example"
        original = response(url, "summary", {"hello": "world"})
        fetcher = Mock(side_effect=[RuntimeError("temporary outage"), original])
        self.assertEqual(self.cache(fetcher)(url, "summary"), original)
        self.assertEqual(fetcher.call_count, 2)
        offline = Mock(
            side_effect=AssertionError("Network must not be used for cached responses")
        )
        self.assertEqual(self.cache(offline)(url, "summary"), original)
        offline.assert_not_called()
        self.assertEqual(
            len((self.root / "failures.jsonl").read_text().splitlines()), 1
        )

    def test_exhaustion_and_cancellation_are_bounded(self):
        fetcher = Mock(side_effect=RuntimeError("unavailable"))
        with self.assertRaises(RuntimeError):
            self.cache(fetcher, attempts=2)("https://site.api.espn.com/test", "summary")
        self.assertEqual(fetcher.call_count, 2)
        self.assertEqual(list((self.root / "raw").glob("*.json")), [])
        canceled = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.cache(canceled)("https://site.api.espn.com/test", "summary")
        self.assertEqual(canceled.call_count, 1)

    def test_corrupt_cache_is_not_silently_replaced(self):
        cache = self.cache()
        url = "https://site.api.espn.com/test"
        bad = response(url, "summary", {"a": 1})
        bad["payload"]["a"] = 2
        cache_module.write_json(cache.path(url), bad)
        with self.assertRaisesRegex(ValueError, "integrity"):
            cache(url, "summary")
        self.assertEqual(cache_module.read_json(cache.path(url)), bad)

    def test_permanent_http_error_is_not_retried(self):
        fetcher = Mock(
            side_effect=RuntimeError("ESPN summary was rejected with HTTP 404.")
        )
        with self.assertRaises(RuntimeError):
            self.cache(fetcher)("https://site.api.espn.com/test", "summary")
        self.assertEqual(fetcher.call_count, 1)


if __name__ == "__main__":
    unittest.main()
