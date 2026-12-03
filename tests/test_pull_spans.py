"""analytics/pull_spans.py against a real Smilebox app (behind a local HTTP server) and a stub OTLP
collector: spans arrive at /v1/traces, the cursor moves only after the collector took them, and a
dead collector means Smilebox is never called."""

import importlib.util
import json
import socket
import threading
import urllib.request
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server
from tests.test_server import CREATOR, Clock, make_box

spec = importlib.util.spec_from_file_location(
    "pull_spans", Path(__file__).parent.parent / "analytics" / "pull_spans.py"
)
assert spec and spec.loader
pull_spans = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pull_spans)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Collector:
    def __init__(self, status: int = 200) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.status = status
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                assert self.path == "/v1/traces"
                assert self.headers["Content-Type"] == "application/json"
                outer.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(outer.status)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def smilebox(tmp_path: Path, clock: Clock) -> Generator[tuple[str, dict[str, Any], list[int]]]:
    """A Smilebox app with a telemetry box behind a local HTTP server (which relays GETs to it through
    a TestClient). Yields (url, box, telemetry request count)."""
    box = make_box(TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR)))
    app = server.create_app(
        tmp_path, clock=clock, creator_secret=CREATOR, telemetry_box=box["box_id"], telemetry_flush_every=0
    )
    client = TestClient(app)
    seen = [0]

    class Relay(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/telemetry/"):
                seen[0] += 1
            r = client.get(self.path, headers={k: v for k, v in self.headers.items() if k.lower() == "x-box-key"})
            self.send_response(r.status_code)
            for name in ("Content-Type", "X-Next-Since"):
                if name in r.headers:
                    self.send_header(name, r.headers[name])
            self.send_header("Content-Length", str(len(r.content)))
            self.end_headers()
            self.wfile.write(r.content)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", box, seen
    httpd.shutdown()


def get(url: str) -> None:
    with urllib.request.urlopen(url) as r:
        r.read()


def test_pull_forwards_and_moves_the_cursor(smilebox: tuple[str, dict[str, Any], list[int]], tmp_path: Path) -> None:
    url, box, _ = smilebox
    collector = Collector()
    state = tmp_path / "state" / "since"
    get(f"{url}/health")
    assert pull_spans.pull_once(url, collector.url, state, key=box["owner_key"]) == 1
    (rs,) = collector.bodies[0]["resourceSpans"]
    assert [s["name"] for s in rs["scopeSpans"][0]["spans"]] == ["GET /health"]
    first = int(state.read_text())
    assert first > 0
    # Nothing new: nothing posted, cursor unchanged.
    assert pull_spans.pull_once(url, collector.url, state, key=box["owner_key"]) == 0
    assert len(collector.bodies) == 1 and int(state.read_text()) == first


def test_a_dead_collector_never_wakes_smilebox(smilebox: tuple[str, dict[str, Any], list[int]], tmp_path: Path) -> None:
    url, box, seen = smilebox
    with pytest.raises(pull_spans.Quiet):
        pull_spans.pull_once(url, f"http://127.0.0.1:{free_port()}", tmp_path / "since", key=box["owner_key"])
    assert seen[0] == 0


def test_a_refusing_collector_keeps_the_cursor(smilebox: tuple[str, dict[str, Any], list[int]], tmp_path: Path) -> None:
    url, box, _ = smilebox
    get(f"{url}/health")
    state = tmp_path / "since"
    with pytest.raises(SystemExit):
        pull_spans.pull_once(url, Collector(status=503).url, state, key=box["owner_key"])
    assert not state.exists()


def test_a_wrong_key_says_so_without_the_key(smilebox: tuple[str, dict[str, Any], list[int]], tmp_path: Path) -> None:
    url, _, _ = smilebox
    with pytest.raises(SystemExit) as e:
        pull_spans.pull_once(url, Collector().url, tmp_path / "since", key="not-the-owner-key-123")
    assert "403" in str(e.value) and "not-the-owner-key-123" not in str(e.value)


def test_owner_key_is_read_from_the_owner_link(tmp_path: Path) -> None:
    links = tmp_path / "owner-links"
    links.write_text(
        "OtherBoxOtherBox0 https://x/?box=OtherBoxOtherBox#k=a&owner=nope\n"
        f"{pull_spans.BOX} (made …) https://x/?box={pull_spans.BOX}#k=join-key&owner=the_owner-key\n"
    )
    assert pull_spans.owner_key(links) == "the_owner-key"


def test_the_key_never_follows_a_redirect(tmp_path: Path) -> None:
    """Security review 2026-12-03, finding 3: urllib re-sends custom headers to wherever a redirect
    points, so a redirected /telemetry/spans would hand X-Box-Key to another host. The puller refuses."""
    seen: list[str | None] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("X-Box-Key"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    target = f"http://127.0.0.1:{other.server_address[1]}/x"

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    api = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    try:
        with pytest.raises(SystemExit) as e:
            pull_spans.pull_once(
                f"http://127.0.0.1:{api.server_address[1]}", Collector().url, tmp_path / "since", key="secret-key-xyz"
            )
        assert "302" in str(e.value) and "secret-key-xyz" not in str(e.value)
        assert seen == []
    finally:
        api.shutdown()
        other.shutdown()
