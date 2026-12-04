"""Server performance telemetry: one timing span per request (plus a few child spans for the slow
parts of an upload or a backfill), plus one "camera visit" span per visit the page reports (POST
/telemetry/frames) with a "camera frame" child per sampled frame, kept in a bounded ring and read back as OTLP-JSON by the owner of
the telemetry box (GET /telemetry/spans). A puller on Igor's dev box forwards them to his own
OpenTelemetry collector; nothing is pushed anywhere from here.

Privacy is a closed allow-list, applied when a finished span is turned into the stored dict (so the
ring, the Modal Dict and the endpoint only ever hold allowed data):

- span names come from a fixed set (child and camera spans) or "<METHOD> <route template>", where the template
  is one of the app's own routes ("/boxes/{box_id}/smiles"), never the requested path;
- attribute keys come from ATTRS; numbers and booleans pass, a string passes only if it is one of
  that key's allowed values; anything else is dropped;
- no events, links, status messages or exception text; the resource is built here.

So no box id, smile id, key, session, email, IP, user agent string, query string, face embedding or image
byte can reach a span, whatever a caller passes to note().
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, Protocol

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

SPAN_CAP = 5000  # spans kept; the oldest chunk goes once more than this are stored
CHUNK_CAP = 500  # spans per stored chunk (one Dict value)
FLUSH_EVERY = 30.0  # seconds between background writes of finished spans to the store
SERVICE = "smilebox"
MAX_INT = 2**53 - 1  # largest whole number an attribute may hold (exact in a JSON double, too)
METHODS = frozenset({"GET", "POST", "PATCH", "DELETE", "PUT", "HEAD", "OPTIONS"})
UNMATCHED = "unmatched"  # the route of a request no route matched (its path is never recorded)
# Child spans: the slow parts worth seeing on their own.
CHILD_SPANS = frozenset(
    {
        "clean_jpeg",  # decode, check and re-encode an upload
        "face.embed",  # YuNet + SFace on one image
        "geo.lookup",  # IP -> country, offline
        "faces.backfill.embed",  # a backfill's batch of embeddings
        "faces.regroup",  # a backfill's ?regroup=1 clustering
    }
)
# The page's camera timing (record_camera_visit): a visit and its sampled frames.
CAMERA_SPANS = frozenset({"camera visit", "camera frame"})
UA = frozenset({"chrome", "safari", "firefox", "edge", "samsung", "other"})
DEVICES = frozenset({"mobile", "desktop"})
CORES = frozenset({"1-2", "3-4", "5-8", "9+", "unknown"})
DELEGATES = frozenset({"GPU", "CPU"})
SAMPLE_CAPS = {"slow": 20, "p50": 3, "p10": 3}  # frames kept per sample kind; the slowest "slow" ones
# A visit's numbers -> their ceiling, as the page's perfSummary clamps them. Whole numbers, at least 0.
VISIT_NUMBERS = {
    "frames": 100_000,
    "fps": 240,
    "p10_ms": 5000,
    "p50_ms": 5000,
    "p90_ms": 5000,
    "model_ms": 120_000,
}
FRAME_MS = 5000  # one frame's detection time, at most
WALL_MS = 600_000  # first frame to the report, at most (the page reports 60 s after the first frame)
# Attribute key -> the type its value must have, or the strings it may take. Nothing else is kept.
ATTRS: dict[str, type | frozenset[str]] = {
    "http.request.method": METHODS,
    "http.route": frozenset(),  # filled with the app's route templates by Telemetry(routes=...)
    "http.response.status_code": int,
    "http.request.body.size": int,
    "http.response.body.size": int,
    "smilebox.bytes_in": int,  # sizes of an upload before and after re-encoding
    "smilebox.bytes_out": int,
    "smilebox.face_found": bool,
    "smilebox.country_found": bool,
    "smilebox.smiles": int,  # how many smiles a list, batch or regroup covered
    "smilebox.grouped": int,
    "smilebox.failed": int,
    "smilebox.remaining": int,
    "smilebox.regrouped": int,
    "smilebox.boxes": int,
    # camera visit: the device class and the summary; camera frame: which sample it is
    "smilebox.ua": UA,
    "smilebox.device": DEVICES,
    "smilebox.cores": CORES,
    "smilebox.delegate": DELEGATES,
    **{f"smilebox.{name}": int for name in VISIT_NUMBERS},
    "smilebox.sample": frozenset(SAMPLE_CAPS),
}

Frame = tuple[str, float, float]  # (sample kind, offset from the first frame in ms, duration in ms)
CameraVisit = tuple[dict[str, str | int], float, list[Frame]]  # (visit attributes, wall ms, frames)


def _number(value: object, ceiling: float) -> float | None:
    """A JSON number clamped to 0..ceiling, or None for anything else (bools, strings, NaN, infinity)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return float(max(0, min(ceiling, value)))  # clamp before float(): a 4,000-digit int can't be one


def camera_visit(body: dict[str, Any]) -> CameraVisit | None:
    """The page's report of one visit, validated: (visit attributes, wall ms, sampled frames).
    Unknown keys, strings outside their closed sets and non-numbers are dropped, numbers are clamped
    and frames are capped per kind. None without a frame count, so a junk post records nothing."""
    frames = _number(body.get("frames"), VISIT_NUMBERS["frames"])
    if not frames:
        return None
    attrs: dict[str, str | int] = {}
    for key, allowed in (("ua", UA), ("device", DEVICES), ("cores", CORES), ("delegate", DELEGATES)):
        value = body.get(key)
        if isinstance(value, str) and value in allowed:
            attrs[f"smilebox.{key}"] = value
    for key, ceiling in VISIT_NUMBERS.items():
        n = _number(body.get(key), ceiling)
        if n is not None:
            attrs[f"smilebox.{key}"] = round(n)
    by_kind: dict[str, list[Frame]] = {kind: [] for kind in SAMPLE_CAPS}
    samples = body.get("samples")
    for s in samples[:100] if isinstance(samples, list) else []:
        kind = s.get("sample") if isinstance(s, dict) else None
        if not isinstance(kind, str) or kind not in SAMPLE_CAPS:
            continue
        at, ms = _number(s.get("at_ms"), WALL_MS), _number(s.get("ms"), FRAME_MS)
        if at is not None and ms is not None:
            by_kind[kind].append((kind, at, ms))
    by_kind["slow"].sort(key=lambda f: -f[2])
    kept = [f for kind, cap in SAMPLE_CAPS.items() for f in by_kind[kind][:cap]]
    wall = _number(body.get("wall_ms"), WALL_MS) or 0.0
    wall = max([wall] + [at + ms for _, at, ms in kept])  # the visit covers every frame in it
    return attrs, wall, kept


class Store(Protocol):
    """Where chunks of finished spans live: a plain dict in tests, a modal.Dict in production."""

    def get(self, key: str, default: Any = None, /) -> Any: ...

    def __setitem__(self, key: str, value: Any, /) -> None: ...

    def pop(self, key: str, /) -> Any: ...


def _attr_value(value: object) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


class SpanRing:
    """Finished spans, oldest first, in chunks of at most CHUNK_CAP under keys "chunk:<n>", with an
    "index" of [n, span count, newest ingest time] per chunk. Each span carries "_i", its ingest time
    in ns (strictly increasing), which is the `since` cursor; it is stripped on the way out.

    One process writes (Modal runs one container), so the index in memory is the truth and the
    store's copy lets the next container carry on. Store failures are swallowed: telemetry never
    fails a request, and spans that can't be written wait in memory (bounded) for the next flush."""

    def __init__(self, store: Store | None = None, cap: int = SPAN_CAP, chunk_cap: int = CHUNK_CAP) -> None:
        self.store: Store = store if store is not None else {}
        self.cap = cap
        self.chunk_cap = chunk_cap
        self.lock = threading.Lock()  # pending, index, last ingest time
        self.flush_lock = threading.Lock()  # one flush at a time; store calls happen outside self.lock
        self.pending: list[dict[str, Any]] = []
        self.tail: list[dict[str, Any]] | None = None  # the newest chunk's spans, once read or written
        self.last_ns = 0
        try:
            saved = self.store.get("index")
            self.index: list[list[int]] = [[int(n), int(c), int(t)] for n, c, t in saved] if saved else []
        except Exception as e:  # a store we can't read: start empty, never stop the server
            print(f"smilebox: telemetry index unreadable: {type(e).__name__}")
            self.index = []
        if self.index:
            self.last_ns = max(t for _, _, t in self.index)

    def add(self, span: dict[str, Any]) -> None:
        with self.lock:
            self.last_ns = max(self.last_ns + 1, time.time_ns())
            span["_i"] = self.last_ns
            self.pending.append(span)
            del self.pending[: max(0, len(self.pending) - self.cap)]

    def flush(self) -> None:
        with self.flush_lock:
            with self.lock:
                batch, self.pending = self.pending, []
                last = list(self.index[-1]) if self.index else None
            if not batch:
                return
            # Top up the newest chunk before starting another, so the ring stays at about
            # cap / chunk_cap chunks however often it is flushed (a read is one call per chunk).
            base: list[dict[str, Any]] = []
            start_n = last[0] + 1 if last else 0
            if last and last[1] < self.chunk_cap:
                if self.tail is None:
                    try:
                        self.tail = list(self.store.get(f"chunk:{last[0]}") or [])
                    except Exception as e:
                        print(f"smilebox: telemetry chunk unreadable: {type(e).__name__}")
                if self.tail is not None and len(self.tail) == last[1]:
                    base, start_n = self.tail, last[0]
            spans = base + batch
            chunks = [spans[i : i + self.chunk_cap] for i in range(0, len(spans), self.chunk_cap)]
            written: list[list[int]] = []
            try:
                for offset, chunk in enumerate(chunks):
                    self.store[f"chunk:{start_n + offset}"] = chunk
                    written.append([start_n + offset, len(chunk), chunk[-1]["_i"]])
            except Exception as e:
                print(f"smilebox: telemetry flush failed: {type(e).__name__}")
                stored_up_to = last[2] if last else 0
                with self.lock:  # put the unwritten spans back, ahead of newer ones, still bounded
                    unwritten = [s for c in chunks[len(written) :] for s in c if s["_i"] > stored_up_to]
                    self.pending = (unwritten + self.pending)[-self.cap :]
            if not written:
                return
            with self.lock:
                for row in written:
                    if self.index and self.index[-1][0] == row[0]:
                        self.index[-1] = row
                    else:
                        self.index.append(row)
                self.tail = chunks[len(written) - 1]
                dropped = []
                while len(self.index) > 1 and sum(c for _, c, _ in self.index) > self.cap:
                    dropped.append(self.index.pop(0)[0])
                index = [list(row) for row in self.index]
            try:
                self.store["index"] = index
                for n in dropped:
                    try:
                        self.store.pop(f"chunk:{n}")
                    except KeyError:
                        pass
            except Exception as e:
                print(f"smilebox: telemetry index write failed: {type(e).__name__}")

    def since(self, since_ns: int) -> list[dict[str, Any]]:
        """Spans ingested after since_ns, oldest first: the stored ones, then any not yet written (so
        a store that is down degrades to the in-memory ring). Stops at a chunk it can't read rather
        than skip it, so a cursor taken from the answer never jumps over unread spans."""
        with self.lock:
            wanted = [n for n, _, newest in self.index if newest > since_ns]
            unwritten = [s for s in self.pending if s["_i"] > since_ns]
        out: list[dict[str, Any]] = []
        for n in wanted:
            try:
                chunk = self.store.get(f"chunk:{n}") or []
            except Exception as e:
                print(f"smilebox: telemetry chunk unreadable: {type(e).__name__}")
                return out
            out.extend(s for s in chunk if s.get("_i", 0) > since_ns)
        return out + unwritten


class _ToRing(SpanProcessor):
    def __init__(self, telemetry: Telemetry) -> None:
        self.telemetry = telemetry

    def on_end(self, span: ReadableSpan) -> None:
        clean = self.telemetry.to_otlp(span)
        if clean is not None:
            self.telemetry.ring.add(clean)


class Telemetry:
    def __init__(
        self,
        store: Store | None = None,
        routes: frozenset[str] = frozenset(),
        flush_every: float = FLUSH_EVERY,
        cap: int = SPAN_CAP,
    ) -> None:
        self.ring = SpanRing(store, cap=cap)
        self.routes = routes | {UNMATCHED}
        self.flush_every = flush_every
        self._flusher: threading.Thread | None = None
        self._flusher_lock = threading.Lock()
        # A provider of our own, not the global one: nothing else in the process can add exporters,
        # and each test app gets a fresh ring.
        self.provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}), shutdown_on_exit=False)
        self.provider.add_span_processor(_ToRing(self))
        self.tracer = self.provider.get_tracer(SERVICE)

    # ---- recording ----

    @contextmanager
    def server_span(self, method: str) -> Generator[Span]:
        """The span around one request. The caller names it with name_request() once the route is known."""
        self._start_flusher()
        with self.tracer.start_as_current_span(
            "request", kind=SpanKind.SERVER, record_exception=False, set_status_on_exception=False
        ) as span:
            span.set_attribute("http.request.method", method)
            yield span

    def name_request(self, span: Span, method: str, route: str | None, status: int) -> None:
        route = route if route in self.routes else UNMATCHED
        span.update_name(f"{method if method in METHODS else 'OTHER'} {route}")
        span.set_attribute("http.route", route)
        span.set_attribute("http.response.status_code", status)
        if status >= 500:
            span.set_status(Status(StatusCode.ERROR))

    @contextmanager
    def child(self, name: str) -> Generator[Span]:
        """A timed part of the current request (one of CHILD_SPANS)."""
        with self.tracer.start_as_current_span(
            name, kind=SpanKind.INTERNAL, record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                yield span
            except BaseException:
                span.set_status(Status(StatusCode.ERROR))
                raise

    def record_camera_visit(self, visit: CameraVisit) -> None:
        """One visit the page reported (validated by camera_visit), as spans: "camera visit" ending now
        and lasting from the first frame to the report, with a "camera frame" child per sampled frame
        at its offset and with its real duration. Anchored to the server's clock, never the client's."""
        attrs, wall_ms, frames = visit
        self._start_flusher()  # /telemetry/* makes no request span, which is what starts it otherwise
        end = time.time_ns()
        start = end - round(wall_ms * 1e6)
        parent = self.tracer.start_span("camera visit", start_time=start, attributes=attrs)
        ctx = trace.set_span_in_context(parent)
        for kind, at_ms, ms in frames:
            at = start + round(at_ms * 1e6)
            child = self.tracer.start_span("camera frame", ctx, start_time=at, attributes={"smilebox.sample": kind})
            child.end(end_time=at + round(ms * 1e6))
        parent.end(end_time=end)

    def note(self, attrs: dict[str, int | bool]) -> None:
        """Counts or flags on the current span, e.g. note({"smilebox.smiles": 3}). A key not in ATTRS
        is dropped when the span is stored."""
        span = trace.get_current_span()
        for key, value in attrs.items():
            span.set_attribute(key, value)

    # ---- the allow-list ----

    def _allowed(self, key: str, value: object) -> bool:
        rule = self.routes if key == "http.route" else ATTRS.get(key)
        if rule is None:
            return False
        if isinstance(rule, frozenset):
            return isinstance(value, str) and value in rule
        if rule is int:
            # Non-negative and well inside OTLP's int64: some (Content-Length) are the client's word,
            # and one out-of-range value makes a collector refuse the whole batch.
            return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_INT
        return isinstance(value, rule)

    def _allowed_name(self, name: str) -> bool:
        if name in CHILD_SPANS or name in CAMERA_SPANS:
            return True
        method, _, route = name.partition(" ")
        return (method in METHODS or method == "OTHER") and route in self.routes

    def to_otlp(self, span: ReadableSpan) -> dict[str, Any] | None:
        """One finished span as an OTLP-JSON span, holding only allowed data."""
        ctx = span.context
        if ctx is None or span.start_time is None or span.end_time is None:
            return None
        out: dict[str, Any] = {
            "traceId": f"{ctx.trace_id:032x}",
            "spanId": f"{ctx.span_id:016x}",
            "name": span.name if self._allowed_name(span.name) else "span",
            "kind": 2 if span.kind == SpanKind.SERVER else 1,  # OTLP: 1 internal, 2 server
            "startTimeUnixNano": str(span.start_time),
            "endTimeUnixNano": str(span.end_time),
            "attributes": [
                {"key": k, "value": _attr_value(v)} for k, v in (span.attributes or {}).items() if self._allowed(k, v)
            ],
            "status": {"code": 2 if span.status.status_code == StatusCode.ERROR else 0},
        }
        if span.parent is not None:
            out["parentSpanId"] = f"{span.parent.span_id:016x}"
        return out

    # ---- reading back ----

    def export(self, since_ns: int) -> tuple[dict[str, Any], int]:
        """(OTLP-JSON ExportTraceServiceRequest of the spans ingested after since_ns, next cursor)."""
        self.ring.flush()
        spans = self.ring.since(since_ns)
        cursor = max([since_ns] + [s["_i"] for s in spans])
        body = {
            "resourceSpans": [
                {
                    "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": SERVICE}}]},
                    "scopeSpans": [
                        {
                            "scope": {"name": SERVICE},
                            "spans": [{k: v for k, v in s.items() if k != "_i"} for s in spans],
                        }
                    ],
                }
            ]
        }
        return body, cursor

    def _start_flusher(self) -> None:
        if self._flusher is not None or self.flush_every <= 0:
            return
        with self._flusher_lock:
            if self._flusher is None:
                self._flusher = threading.Thread(target=self._flush_loop, name="telemetry-flush", daemon=True)
                self._flusher.start()

    def _flush_loop(self) -> None:
        while True:
            time.sleep(self.flush_every)
            try:
                self.ring.flush()
            except Exception as e:  # never let the thread die
                print(f"smilebox: telemetry flush loop: {type(e).__name__}")
