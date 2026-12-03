"""Server telemetry: timing spans per request, read back as OTLP-JSON by the telemetry box's owner,
and nothing in them that could identify anyone (keys, sessions, emails, IPs, box or smile ids, query
strings, error messages, face embeddings, image bytes)."""

import base64
import json
import math
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

import faces
import server
from telemetry import SpanRing, Telemetry
from tests.test_auth import FakeSignIn, sign_in
from tests.test_server import CREATOR, ORIGIN, Clock, jpeg, k, make_box

SALT = "telemetry-test-salt-0123456789abcdefghijkl"
IP = "203.0.113.77"  # TEST-NET-3: the client address every request comes from
EMAIL = "sentinel.person@example.com"
QUERY_SECRET = "qs-sentinel-9f8e7d"
ERROR_SECRET = "error-sentinel-4c3b2a"
# A face embedding with recognisable numbers: 0.0883883476... (1/sqrt(128)) at every position.
VECTOR = [1 / math.sqrt(faces.DIMS)] * faces.DIMS


def two_apps(tmp_path: Path, clock: Clock, store: dict[str, Any]) -> tuple[TestClient, dict[str, Any], list[bool]]:
    """An app whose telemetry box exists (made by a first app on the same data), with sign-in, flags
    and faces on, every request from IP. Returns (client, telemetry box, a switch that makes the
    country lookup raise)."""
    first = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers={"Origin": ORIGIN})
    box = make_box(first)
    explode = [False]

    def country_of(ip: str) -> str | None:
        if explode[0]:
            raise RuntimeError(f"lookup failed for {ip} {ERROR_SECRET}")
        return "US" if ip == IP else None

    app = server.create_app(
        tmp_path,
        clock=clock,
        creator_secret=CREATOR,
        sign_in=FakeSignIn(),
        creator_emails=frozenset({EMAIL}),
        country_of=country_of,
        guest_salt=SALT,
        face_of=lambda _: VECTOR,
        telemetry_box=box["box_id"],
        span_store=store,
        telemetry_flush_every=0,
    )
    c = TestClient(app, headers={"Origin": ORIGIN}, client=(IP, 5555), raise_server_exceptions=False)
    return c, box, explode


def spans_of(c: TestClient, box: dict[str, Any], since: int = 0) -> tuple[list[dict[str, Any]], int, str]:
    r = c.get(f"/telemetry/spans?since={since}", headers=k(box["owner_key"]))
    assert r.status_code == 200, r.text
    body = r.json()
    (rs,) = body["resourceSpans"]
    (ss,) = rs["scopeSpans"]
    return ss["spans"], int(r.headers["X-Next-Since"]), r.text


def attrs(span: dict[str, Any]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}


def test_spans_per_request_with_children_in_one_trace(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    up = c.post(
        f"/boxes/{box['box_id']}/smiles",
        content=jpeg(),
        headers={**k(box["join_key"]), "Content-Type": "image/jpeg", "X-Consent": "3"},
    )
    assert up.status_code == 201, up.text
    assert c.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).status_code == 200
    spans, cursor, _ = spans_of(c, box)
    by_name = {s["name"]: s for s in spans}
    upload = by_name["POST /boxes/{box_id}/smiles"]
    assert attrs(upload)["http.route"] == "/boxes/{box_id}/smiles"
    assert attrs(upload)["http.response.status_code"] == "201"  # OTLP-JSON: int64 as a string
    assert int(attrs(upload)["http.request.body.size"]) > 0
    assert upload["kind"] == 2 and "parentSpanId" not in upload
    # The slow parts are children of the upload's span, in its trace, across the worker threads.
    for child in ("clean_jpeg", "face.embed", "geo.lookup"):
        s = by_name[child]
        assert s["traceId"] == upload["traceId"] and s["parentSpanId"] == upload["spanId"], child
        assert s["kind"] == 1
    assert attrs(by_name["face.embed"]) == {"smilebox.face_found": True}
    assert attrs(by_name["geo.lookup"]) == {"smilebox.country_found": True}
    assert int(attrs(by_name["clean_jpeg"])["smilebox.bytes_out"]) > 0
    listed = by_name["GET /boxes/{box_id}/smiles"]
    assert attrs(listed)["smilebox.smiles"] == "1"
    # OTLP-JSON shape: hex ids, nanosecond times as decimal strings.
    assert len(upload["traceId"]) == 32 and len(upload["spanId"]) == 16
    int(upload["traceId"], 16)
    assert int(upload["endTimeUnixNano"]) >= int(upload["startTimeUnixNano"]) > 1_600_000_000 * 10**9
    # The cursor: nothing new since it, then only the newer request. Polls themselves aren't recorded.
    assert spans_of(c, box, cursor)[0] == []
    c.get("/health")
    newer, _, _ = spans_of(c, box, cursor)
    assert [s["name"] for s in newer] == ["GET /health"]
    assert not any("/telemetry" in s["name"] for s in spans_of(c, box)[0])


def test_only_the_telemetry_box_owner_reads_spans(tmp_path: Path, clock: Clock) -> None:
    c, box, _ = two_apps(tmp_path, clock, {})
    other = make_box(c)
    for headers in ({}, k(box["join_key"]), k(other["owner_key"]), k("nope"), {"X-Creator-Key": CREATOR}):
        r = c.get("/telemetry/spans", headers=headers)
        assert r.status_code == 403, headers
        assert r.json() == {"error": "no such box, or wrong key"}
    assert c.get("/telemetry/spans", headers=k(box["owner_key"])).status_code == 200
    # No telemetry box configured: the route answers like any unknown path.
    plain = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers={"Origin": ORIGIN})
    assert plain.get("/telemetry/spans", headers=k(box["owner_key"])).status_code == 404


def test_no_secret_email_ip_id_or_face_reaches_a_span(tmp_path: Path, clock: Clock) -> None:
    store: dict[str, Any] = {}
    c, box, explode = two_apps(tmp_path, clock, store)
    bid = box["box_id"]
    session = sign_in(c, EMAIL)
    image = jpeg((10, 200, 30))
    up = c.post(
        f"/boxes/{bid}/smiles?{QUERY_SECRET}=1",
        content=image,
        headers={**k(box["join_key"]), **session, "Content-Type": "image/jpeg", "X-Consent": "3"},
    )
    assert up.status_code == 201, up.text
    smile = up.json()
    made = c.post("/boxes", headers=session).json()  # a box made by the signed-in account
    calls = [
        c.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])),
        c.get(f"/boxes/{bid}/smiles/{smile['id']}", headers=k(box["join_key"])),
        c.patch(f"/boxes/{bid}/managers", json={"email": EMAIL, "role": "manager"}, headers=k(box["owner_key"])),
        c.get("/me", headers=session),
        c.get("/me/smiles", headers=session),
        c.post(f"/boxes/{bid}/faces/backfill?regroup=1", headers=k(box["owner_key"])),
        c.get(f"/boxes/{bid}/smiles", headers=k("wrong-key-" + QUERY_SECRET)),
        c.get(f"/no/such/{bid}/{QUERY_SECRET}"),  # a 404: its path must not become a span name
        c.delete(f"/boxes/{bid}/smiles/{smile['id']}/undo", headers={**k(box["join_key"]), "X-Undo-Token": "x"}),
    ]
    assert [r.status_code for r in calls] == [200, 200, 200, 200, 200, 200, 403, 404, 403]
    explode[0] = True  # a request that raises inside the app, with secrets in the exception text
    boom = c.post(f"/boxes/{bid}/smiles", content=jpeg(), headers={**k(box["join_key"]), "Content-Type": "image/jpeg"})
    assert boom.status_code == 500

    spans, _, raw = spans_of(c, box)
    stored = json.dumps(store)
    secrets = {
        "box id": bid,
        "made box id": made["box_id"],
        "smile id": smile["id"],
        "join key": box["join_key"],
        "owner key": box["owner_key"],
        "made box's keys": made["owner_key"],
        "creator key": CREATOR,
        "session": session["X-Session"],
        "undo token": smile["undo_token"],
        "email": EMAIL,
        "email user": "sentinel.person",
        "ip": IP,
        "query string": QUERY_SECRET,
        "error text": ERROR_SECRET,
        "user agent": "testclient",
        "embedding value": str(VECTOR[0])[:10],
        "embedding as stored": faces.encode(VECTOR)[:24],
        "image bytes": base64.b64encode(image)[:24].decode(),
        "guest salt": SALT,
        "country": '"US"',
    }
    for what, needle in secrets.items():
        assert needle not in raw, f"{what} in the endpoint's answer"
        assert needle not in stored, f"{what} in the stored ring"
    # Positive controls: the spans are there, with what they may say.
    names = {s["name"] for s in spans}
    assert {"POST /boxes/{box_id}/smiles", "PATCH /boxes/{box_id}/managers", "GET /me/smiles"} <= names
    assert {"POST /boxes/{box_id}/faces/backfill", "faces.regroup", "GET unmatched", "POST /boxes"} <= names
    assert any(attrs(s).get("http.response.status_code") == "500" and s["status"]["code"] == 2 for s in spans)
    assert "/boxes/{box_id}/smiles" in raw and "/boxes/{box_id}/smiles" in stored


def test_the_allow_list_drops_anything_else(tmp_path: Path) -> None:
    tel = Telemetry(routes=frozenset({"/a/{x}"}), flush_every=0)
    with tel.server_span("GET") as span:
        span.set_attribute("http.url", "https://x/a/SECRET?k=SECRET")
        span.set_attribute("client.address", "203.0.113.9")
        span.set_attribute("smilebox.smiles", "SECRET")  # right key, wrong type
        span.set_attribute("smilebox.face_found", 1)  # an int isn't a bool
        span.set_attribute("smilebox.grouped", True)  # a bool isn't an int
        span.add_event("SECRET", {"k": "SECRET"})
        with tel.child("SECRET-child"):
            pass
        tel.name_request(span, "GET", "/a/SECRET", 200)  # a path that isn't a template
    body, _ = tel.export(0)
    text = json.dumps(body)
    assert "SECRET" not in text and "203.0.113.9" not in text
    names = sorted(s["name"] for s in body["resourceSpans"][0]["scopeSpans"][0]["spans"])
    assert names == ["GET unmatched", "span"]


class Flaky(dict):
    """A store that fails while `down` is set."""

    down = False

    def __setitem__(self, key: str, value: Any) -> None:
        if self.down:
            raise ConnectionError("store down")
        super().__setitem__(key, value)


def span(n: int) -> dict[str, Any]:
    return {"name": f"s{n}"}


def test_ring_is_bounded_and_outlives_the_process() -> None:
    store: dict[str, Any] = {}
    ring = SpanRing(store, cap=10, chunk_cap=3)
    for n in range(25):
        ring.add(span(n))
        if n % 4 == 3:
            ring.flush()
    ring.flush()
    kept = [s["name"] for s in ring.since(0)]
    assert kept[-1] == "s24" and len(kept) <= 10 + 3  # the oldest chunks went
    assert len([key for key in store if key.startswith("chunk:")]) == len(store["index"])
    # A new container picks up where the last one left off, and its cursor keeps rising.
    later = SpanRing(store, cap=10, chunk_cap=3)
    cursor = max(s["_i"] for s in later.since(0))
    later.add(span(99))
    later.flush()
    assert [s["name"] for s in later.since(cursor)] == ["s99"]


def test_a_failing_store_never_fails_a_request_and_keeps_the_spans(tmp_path: Path, clock: Clock) -> None:
    store = Flaky()
    c, box, _ = two_apps(tmp_path, clock, store)
    store.down = True
    assert c.get("/health").status_code == 200
    # Store down: the spans still come back, from memory, and the cursor moves past them.
    spans, cursor, _ = spans_of(c, box)
    assert [s["name"] for s in spans] == ["GET /health"]
    store.down = False
    assert c.get("/health").status_code == 200
    spans, _, _ = spans_of(c, box, cursor)
    assert [s["name"] for s in spans] == ["GET /health"]  # the newer one only, no repeat
    assert sum(len(v) for key, v in store.items() if key.startswith("chunk:")) == 2  # both written now


class Counting:
    """A store that counts reads, and can fail reading one chunk."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.gets = 0
        self.broken = ""

    def get(self, key: str, default: Any = None, /) -> Any:
        self.gets += 1
        if key == self.broken:
            raise ConnectionError("chunk unreadable")
        return self.data.get(key, default)

    def __setitem__(self, key: str, value: Any, /) -> None:
        self.data[key] = value

    def pop(self, key: str, /) -> Any:
        return self.data.pop(key)


def test_frequent_small_flushes_keep_the_chunk_count_bounded() -> None:
    store = Counting()
    ring = SpanRing(store, cap=50, chunk_cap=10)
    for n in range(600):  # one span per flush, as with one request every 30 s
        ring.add(span(n))
        ring.flush()
    store.gets = 0
    kept = ring.since(0)
    assert store.gets <= 50 // 10 + 2, store.gets
    assert [s["name"] for s in kept] == [f"s{n}" for n in range(600 - len(kept), 600)] and len(kept) >= 50
    # A new container tops up the same newest chunk instead of starting one per flush.
    later = SpanRing(store, cap=50, chunk_cap=10)
    later.add(span(600))
    later.flush()
    assert len(later.index) <= 50 // 10 + 1


def test_an_unreadable_chunk_stops_the_read_instead_of_skipping_it() -> None:
    store = Counting()
    ring = SpanRing(store, cap=100, chunk_cap=3)
    for n in range(9):
        ring.add(span(n))
    ring.flush()
    store.broken = "chunk:1"
    assert [s["name"] for s in ring.since(0)] == ["s0", "s1", "s2"]  # chunk 2 isn't returned past the gap


def test_only_the_owner_key_reads_spans_never_an_account(tmp_path: Path, clock: Clock) -> None:
    """Security review 2026-12-03, finding 1: spans cover every box on the server, so an account
    that owns or co-manages the telemetry box (a role scoped to that one box) must not read them."""
    c, box, _ = two_apps(tmp_path, clock, {})
    owner = sign_in(c, "co-owner@example.com")
    manager = sign_in(c, "co-manager@example.com")
    for email, role in (("co-owner@example.com", "owner"), ("co-manager@example.com", "manager")):
        r = c.patch(f"/boxes/{box['box_id']}/managers", json={"email": email, "role": role}, headers=k(box["owner_key"]))
        assert r.status_code == 200, r.text
    assert c.get(f"/boxes/{box['box_id']}/smiles", headers=owner).json()["role"] == "owner"  # the role is real
    for headers in (owner, manager, {**owner, **k(box["join_key"])}, {**owner, **k("nope")}):
        r = c.get("/telemetry/spans", headers=headers)
        assert r.status_code == 403, headers
        assert r.json() == {"error": "no such box, or wrong key"}
    assert c.get("/telemetry/spans", headers=k(box["owner_key"])).status_code == 200


def test_numbers_a_client_chooses_are_bounded(tmp_path: Path, clock: Clock) -> None:
    """Security review 2026-12-03, finding 2: Content-Length is the client's word, and it reached the
    span before the 413. A huge number (past OTLP's int64, which would make the collector refuse the
    whole batch and stall the puller's cursor) or a negative one is dropped, here and for any caller."""
    c, box, _ = two_apps(tmp_path, clock, {})
    for value in ("9" * 4000, "-5", "1_000"):
        c.get("/health", headers={"Content-Length": value})
    tel = Telemetry(routes=frozenset({"/a"}), flush_every=0)
    with tel.server_span("GET") as span:
        span.set_attribute("http.request.body.size", 2**63)
        span.set_attribute("smilebox.smiles", -1)
        span.set_attribute("smilebox.boxes", 7)
        tel.name_request(span, "GET", "/a", 200)
    (direct,) = tel.export(0)[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert attrs(direct).get("smilebox.boxes") == "7"
    assert "http.request.body.size" not in attrs(direct) and "smilebox.smiles" not in attrs(direct)
    for s in spans_of(c, box)[0] + [direct]:
        for a in s["attributes"]:
            if "intValue" in a["value"]:
                assert 0 <= int(a["value"]["intValue"]) < 2**53, a
