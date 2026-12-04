"""POST /telemetry/frames: the page's camera timing for one visit, turned into a "camera visit" span
with a "camera frame" child per sampled frame, through telemetry.py's allow-list. Anyone may post;
what gets in is closed sets, clamped numbers and capped frames, and the posts are rate-limited."""

import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

import server
from tests.test_server import Clock, k
from tests.test_telemetry import IP, attrs, spans_of, two_apps

GOOD: dict[str, Any] = {
    "ua": "chrome",
    "device": "mobile",
    "cores": "5-8",
    "delegate": "GPU",
    "frames": 1800,
    "fps": 30,
    "p10_ms": 9,
    "p50_ms": 12,
    "p90_ms": 25,
    "model_ms": 1200,
    "wall_ms": 60000,
    "samples": [
        {"sample": "slow", "at_ms": 100, "ms": 80.5},
        {"sample": "slow", "at_ms": 30000, "ms": 40},
        {"sample": "p50", "at_ms": 2000, "ms": 12},
        {"sample": "p10", "at_ms": 5000, "ms": 9},
    ],
}


def post(c: TestClient, body: object) -> int:
    raw = body if isinstance(body, str) else json.dumps(body)
    return c.post("/telemetry/frames", content=raw, headers={"Content-Type": "text/plain"}).status_code


def camera(spans: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    (visit,) = [s for s in spans if s["name"] == "camera visit"]
    frames = [s for s in spans if s["name"] == "camera frame"]
    return visit, frames


def ns(span: dict[str, Any], field: str) -> int:
    return int(span[field])


def test_a_visit_becomes_a_parent_span_with_its_frames_as_children(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    assert post(c, GOOD) == 204
    spans, _, _ = spans_of(c, box)
    visit, frames = camera(spans)
    assert attrs(visit) == {
        "smilebox.ua": "chrome",
        "smilebox.device": "mobile",
        "smilebox.cores": "5-8",
        "smilebox.delegate": "GPU",
        "smilebox.frames": "1800",
        "smilebox.fps": "30",
        "smilebox.p10_ms": "9",
        "smilebox.p50_ms": "12",
        "smilebox.p90_ms": "25",
        "smilebox.model_ms": "1200",
    }
    assert "parentSpanId" not in visit
    assert ns(visit, "endTimeUnixNano") - ns(visit, "startTimeUnixNano") == 60_000 * 10**6
    assert len(frames) == 4
    for f in frames:
        assert f["traceId"] == visit["traceId"] and f["parentSpanId"] == visit["spanId"]
        assert ns(visit, "startTimeUnixNano") <= ns(f, "startTimeUnixNano") <= ns(f, "endTimeUnixNano")
        assert ns(f, "endTimeUnixNano") <= ns(visit, "endTimeUnixNano")
    by_offset = {ns(f, "startTimeUnixNano") - ns(visit, "startTimeUnixNano"): f for f in frames}
    slow = by_offset[100 * 10**6]
    assert attrs(slow) == {"smilebox.sample": "slow"}
    assert ns(slow, "endTimeUnixNano") - ns(slow, "startTimeUnixNano") == 80_500_000  # the frame's real time
    assert sorted(attrs(f)["smilebox.sample"] for f in frames) == ["p10", "p50", "slow", "slow"]
    # The posts themselves make no request span (as /telemetry/spans reads don't).
    assert not [s for s in spans if "/telemetry" in s["name"]]


def test_unknown_keys_strings_and_non_numbers_are_dropped(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    nasty = {
        **GOOD,
        "ua": "Mozilla/5.0 (iPhone) SECRET-UA",
        "device": "tablet",
        "cores": 8,
        "delegate": "gpu",
        "fps": "30",
        "p10_ms": True,
        "p50_ms": None,
        "p90_ms": [25],
        "box": box["box_id"],
        "key": box["join_key"],
        "smile": "SECRET-SMILE",
        "samples": [
            {"sample": "slow", "at_ms": 1, "ms": 50, "box": box["box_id"], "landmarks": [1, 2, 3]},
            {"sample": "SECRET-KIND", "at_ms": 1, "ms": 50},
            {"sample": "p50", "at_ms": "1", "ms": 12},
            {"sample": "p10", "at_ms": 1, "ms": True},
            "SECRET-STRING",
            ["slow", 1, 50],
        ],
    }
    assert post(c, nasty) == 204
    spans, _, text = spans_of(c, box)
    visit, frames = camera(spans)
    assert attrs(visit) == {"smilebox.frames": "1800", "smilebox.model_ms": "1200"}
    assert [attrs(f) for f in frames] == [{"smilebox.sample": "slow"}]
    for secret in ("SECRET", "Mozilla", box["box_id"], box["join_key"], "landmarks", "tablet", IP):
        assert secret not in text, secret


def test_numbers_are_clamped(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    big = 10**400  # past a float: Python's json reads it as an int, and it must not reach a span
    body = {
        "frames": big,
        "fps": 1e9,
        "p10_ms": -5,
        "p50_ms": 12.6,
        "p90_ms": 99999,
        "model_ms": big,
        "wall_ms": big,
        "samples": [{"sample": "slow", "at_ms": big, "ms": 1e9}, {"sample": "p10", "at_ms": -100, "ms": -3}],
    }
    assert post(c, json.dumps(body)) == 204
    for bad in ('{"frames": NaN}', '{"frames": Infinity}', '{"frames": -Infinity}', '{"frames": true}'):
        assert post(c, bad) == 400, bad
    assert post(c, '{"frames": 10, "fps": NaN, "samples": [{"sample": "slow", "at_ms": NaN, "ms": 5}]}') == 204
    spans, _, _ = spans_of(c, box)
    visits = [s for s in spans if s["name"] == "camera visit"]
    first, second = visits
    assert attrs(first) == {
        "smilebox.frames": "100000",
        "smilebox.fps": "240",
        "smilebox.p10_ms": "0",
        "smilebox.p50_ms": "13",
        "smilebox.p90_ms": "5000",
        "smilebox.model_ms": "120000",
    }
    assert attrs(second) == {"smilebox.frames": "10"}  # the NaN fps and the NaN frame are gone
    frames = [s for s in spans if s.get("parentSpanId") == first["spanId"]]
    durations = sorted(ns(f, "endTimeUnixNano") - ns(f, "startTimeUnixNano") for f in frames)
    assert durations == [0, 5000 * 10**6]
    # The visit stretches to hold its latest frame: at most 600 s plus one 5 s frame.
    assert ns(first, "endTimeUnixNano") - ns(first, "startTimeUnixNano") == 605_000 * 10**6
    assert not [s for s in spans if s.get("parentSpanId") == second["spanId"]]
    for s in spans:
        for a in s["attributes"]:
            if "intValue" in a["value"]:
                assert 0 <= int(a["value"]["intValue"]) < 2**53, a


def test_frames_are_capped_per_kind_keeping_the_slowest(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    samples = [{"sample": "slow", "at_ms": i * 10, "ms": 30 + i} for i in range(40)]
    samples += [{"sample": kind, "at_ms": i, "ms": 5} for kind in ("p50", "p10") for i in range(10)]
    assert post(c, {"frames": 1000, "samples": samples}) == 204
    spans, _, _ = spans_of(c, box)
    _, frames = camera(spans)
    kinds = [attrs(f)["smilebox.sample"] for f in frames]
    assert kinds.count("slow") == 20 and kinds.count("p50") == 3 and kinds.count("p10") == 3
    slow_ms = sorted(
        (ns(f, "endTimeUnixNano") - ns(f, "startTimeUnixNano")) // 10**6
        for f in frames
        if attrs(f)["smilebox.sample"] == "slow"
    )
    assert slow_ms == list(range(50, 70))  # the 20 slowest of 30..69


def test_junk_and_oversized_posts_are_refused_and_record_nothing(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    for junk in ("not json", "[1, 2]", "{}", '{"frames": 0}', '{"frames": "10"}', '"frames"', "[" * 2000 + "]" * 2000):
        assert post(c, junk) == 400, junk
    huge = {**GOOD, "pad": "x" * 5000}
    assert post(c, huge) == 413
    spans, _, _ = spans_of(c, box)
    assert not [s for s in spans if s["name"].startswith("camera")]


def test_posts_are_rate_limited_per_ip_and_in_all(tmp_path: Path, clock: Clock) -> None:
    limits = {**server.RATE_LIMITS, "frames": (2, 3600), "frames_all": (3, 3600)}
    app = server.create_app(tmp_path, clock=clock, rate_limits=limits, telemetry_flush_every=0)
    one = TestClient(app, client=("203.0.113.1", 1))
    two = TestClient(app, client=("203.0.113.2", 1))
    assert [post(one, GOOD) for _ in range(3)] == [204, 204, 429]  # per IP
    assert [post(two, GOOD) for _ in range(2)] == [204, 429]  # the global bucket is spent
    # Junk counts against the sender's own bucket, never the global one.
    three = TestClient(app, client=("203.0.113.3", 1))
    assert [post(three, "{}") for _ in range(3)] == [400, 400, 429]


def test_the_page_can_post_cross_origin_without_a_preflight(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    r = c.post("/telemetry/frames", content=json.dumps(GOOD), headers={"Content-Type": "text/plain;charset=UTF-8"})
    assert r.status_code == 204
    assert r.headers.get("access-control-allow-origin") == "https://idvork.in"
    assert c.get("/telemetry/spans", headers=k(box["owner_key"])).status_code == 200
