"""ESPN response receipts are cached with bounded retries and atomic writes."""

import hashlib
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import espn_feed
from espn_utils import digest

def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    """A complete checkpoint is replaced atomically after its bytes are flushed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, sort_keys=True, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    # Windows readers may omit FILE_SHARE_DELETE; a flushed checkpoint is retained
    # while replacement is retried, and on exhaustion for subsequent inspection.
    for attempt in range(8):
        try:
            os.replace(temporary, path)
            return
        except OSError as error:
            if getattr(error, "winerror", None) not in {5, 32, 33} or attempt == 7:
                raise
            time.sleep(min(0.05 * 2**attempt, 1.0))


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class ResponseCache:
    """Successful responses and failed attempts are retained across process restarts."""

    def __init__(
        self, output, *, fetcher=espn_feed.fetch_response, attempts=3, delay=0.25
    ):
        if not 1 <= attempts <= 5 or not math.isfinite(delay) or not 0 <= delay <= 60:
            raise ValueError(
                "Attempts must be 1..5 and request delay must be finite, 0..60 seconds."
            )
        self.output = Path(output)
        self.raw = self.output / "raw"
        self.raw.mkdir(parents=True, exist_ok=True)
        self.fetcher, self.attempts, self.delay = fetcher, attempts, delay
        self.lock = threading.Lock()
        self.next_request = 0.0

    def path(self, url):
        return self.raw / (hashlib.sha256(url.encode()).hexdigest() + ".json")

    def failure(self, **record):
        with (
            self.lock,
            (self.output / "failures.jsonl").open("a", encoding="utf-8") as handle,
        ):
            handle.write(json.dumps({"at": now(), **record}, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def __call__(self, url, endpoint):
        path = self.path(url)
        if path.exists():
            response = read_json(path)
            if (
                response.get("url") != url
                or response.get("endpoint") != endpoint
                or response.get("payload_sha256") != digest(response.get("payload"))
            ):
                raise ValueError(
                    f"Cached response integrity failed at {path}; the evidence must be inspected before retrying."
                )
            return response
        for attempt in range(1, self.attempts + 1):
            with self.lock:
                time.sleep(max(0, self.next_request - time.monotonic()))
                self.next_request = time.monotonic() + self.delay
            try:
                response = self.fetcher(url, endpoint)
                if response.get("url") != url or response.get("endpoint") != endpoint:
                    raise ValueError(
                        "The fetched response URL or endpoint did not match the requested identity."
                    )
                if response.get("payload_sha256") != digest(response.get("payload")):
                    raise ValueError(
                        "The fetched response payload hash did not match its contents."
                    )
            except (RuntimeError, OSError, ValueError, TypeError) as error:
                self.failure(
                    stage="request",
                    url=url,
                    endpoint=endpoint,
                    attempt=attempt,
                    error=str(error),
                )
                # Schema/identity failures cannot be repaired by repeating the same request.
                status = re.search(r"HTTP (\d{3})", str(error))
                permanent = (
                    status
                    and 400 <= int(status[1]) < 500
                    and int(status[1]) not in {408, 429}
                )
                if (
                    attempt == self.attempts
                    or permanent
                    or isinstance(error, (ValueError, TypeError))
                ):
                    raise
                time.sleep(min(2 ** (attempt - 1), 4))
            else:
                write_json(path, response)
                return response
