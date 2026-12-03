#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Pull Smilebox's server timing spans into the local OpenTelemetry collector (Igor's dev box).

Smilebox can't reach the tailnet, so this side pulls: GET /telemetry/spans?since=<cursor> with the
shared Smilebox's owner key, then POST the OTLP-JSON as-is to the collector's OTLP/HTTP endpoint.
The cursor (the server's X-Next-Since) moves only once the collector has taken the batch.

- Collector down: exits 0 without touching Modal (so a dead collector never wakes the container).
- The owner key is read from ~/.config/smilebox/owner-links and never printed or put in a URL.
- One pull per run; --every N repeats every N seconds. Any poll more often than every 5 minutes
  keeps Smilebox's web container from scaling to zero (scaledown_window=300 in modal_app.py).

    analytics/pull_spans.py               # once
    analytics/pull_spans.py --every 900   # every 15 minutes, until stopped
"""

import argparse
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

API = "https://idvorkin--smilebox.us-east.modal.run"
BOX = "NtEquRJ9fJYt1MpW"  # the shared Smilebox: its owner key reads the spans (server.TELEMETRY_BOX)
OWNER_LINKS = Path.home() / ".config" / "smilebox" / "owner-links"
COLLECTOR = os.environ.get("SMILEBOX_OTLP_ENDPOINT", "http://127.0.0.1:4318")
STATE = Path(os.environ.get("SMILEBOX_SPANS_STATE", Path.home() / ".local" / "state" / "smilebox" / "spans-since"))


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib re-sends every header, X-Box-Key included, to wherever a redirect points; refuse them,
    so the 3xx surfaces as an HTTPError (security review 2026-12-03, finding 3)."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


OPENER = urllib.request.build_opener(NoRedirects)


class Quiet(Exception):
    """Nothing to do (the collector is down): exit 0 without a word."""


def owner_key(links: Path = OWNER_LINKS, box: str = BOX) -> str:
    """The owner key from the owner link of `box`, the way the README's backfill command reads it."""
    for line in links.read_text().splitlines():
        if f"box={box}#" in line:
            found = re.search(r"[#&]owner=([A-Za-z0-9_-]+)", line)
            if found:
                return found.group(1)
    raise SystemExit(f"no owner link for box {box} in {links}")


def collector_up(endpoint: str = COLLECTOR) -> bool:
    parts = urlsplit(endpoint)
    try:
        with socket.create_connection((parts.hostname or "127.0.0.1", parts.port or 4318), timeout=2):
            return True
    except OSError:
        return False


def read_since(state: Path = STATE) -> int:
    try:
        return int(state.read_text().strip())
    except (FileNotFoundError, ValueError):
        return 0


def pull_once(api: str = API, endpoint: str = COLLECTOR, state: Path = STATE, key: str | None = None) -> int:
    """One pull. Returns how many spans went to the collector."""
    if not collector_up(endpoint):
        raise Quiet
    since = read_since(state)
    request = urllib.request.Request(
        f"{api}/telemetry/spans?since={since}", headers={"X-Box-Key": key if key is not None else owner_key()}
    )
    try:
        # A cold Smilebox container takes a while to start (models, Volume), hence the long timeout.
        with OPENER.open(request, timeout=90) as r:
            body = r.read()
            cursor = int(r.headers.get("X-Next-Since", since))
    except urllib.error.HTTPError as e:
        raise SystemExit(f"smilebox answered {e.code} for /telemetry/spans") from None
    count = body.count(b'"spanId"')
    if count:
        post = urllib.request.Request(
            f"{endpoint.rstrip('/')}/v1/traces", data=body, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(post, timeout=30) as r:
                if not 200 <= r.status < 300:
                    raise SystemExit(f"collector answered {r.status}")
        except urllib.error.HTTPError as e:
            raise SystemExit(f"collector answered {e.code}: {e.read()[:200]!r}") from None
        except OSError as e:  # went away between the check and the post: try again next run
            raise Quiet from e
    if cursor != since:
        state.parent.mkdir(parents=True, exist_ok=True)
        tmp = state.with_suffix(".tmp")
        tmp.write_text(str(cursor))
        tmp.replace(state)
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--every", type=float, default=0, help="repeat every N seconds (default: once)")
    args = parser.parse_args()
    while True:
        try:
            count = pull_once()
            if count:
                print(f"smilebox spans: {count} forwarded")
        except Quiet:
            pass
        except (SystemExit, OSError) as e:
            if not args.every:
                raise
            print(f"smilebox spans: {e}", file=sys.stderr)
        if not args.every:
            return
        time.sleep(args.every)


if __name__ == "__main__":
    main()
