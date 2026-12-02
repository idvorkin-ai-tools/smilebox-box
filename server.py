"""Smilebox shared-box API. The whole server is this one file; modal_app.py only deploys it.

Layout on disk (the Modal Volume in production, a tmp dir in tests):

    <root>/boxes/<box_id>/meta.json     hashes of the two secrets + timestamps
    <root>/boxes/<box_id>/<smile_id>.jpg

The app assumes ONE process owns <root> (Modal runs it with max_containers=1),
which is what makes the in-memory lock and rate limiter correct.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from PIL import Image

MAX_BYTES = 200 * 1024
MAX_JSON_BYTES = 1024  # a settings change is a few dozen bytes
MAX_REQUEST_BYTES = MAX_BYTES + 1024  # any declared Content-Length above this is refused unread
DEFAULT_MAX_SMILES = 100
HARD_MAX_SMILES = 500  # the owner picks a cap from 1 to this
WHEN_FULL = ("reject", "drop_oldest")
MAX_BOXES = 2000  # belt and braces: create already needs the creator secret
MAX_SIDE = 1024  # pixels; captures from the page are 480
# Decode time grows with the number of scans: a 200 KB file can hold ~14,000 and take seconds.
# Baseline JPEGs have 1 to 3 and a normal progressive one about 10 (some phone browsers may
# encode progressive), so allow 16.
MAX_SCANS = 16
EXPIRE_SECONDS = 30 * 24 * 3600  # idle
MAX_AGE_SECONDS = 90 * 24 * 3600  # absolute, however busy the box is
SWEEP_EVERY = 6 * 3600
# Boxes that never expire: the shared Smilebox the bare site opens (its id is public in index.html).
# Igor, Cockpit ask igor2-88g.1970 (2026-12-02): "Never expire it".
PERMANENT_BOXES = frozenset({"NtEquRJ9fJYt1MpW"})
ACTIVITY_WRITE_EVERY = 3600  # bump last_activity on reads at most hourly, so reads rarely write

# The Smilebox site (GitHub Pages), idvork.in, and any localhost port for local previews.
ALLOWED_ORIGINS = r"https://idvorkin-ai-tools\.github\.io|https://idvork\.in|http://localhost(:\d+)?"

# (requests, window seconds) per client IP, per action. Writes and reads count only once the key
# checks out; requests with a missing or wrong key count in "denied", so a stranger on the same
# Wi-Fi can't use up the guests' write budget.
RATE_LIMITS = {
    "create": (10, 3600),
    "write": (60, 60),
    "read": (600, 60),
    "denied": (60, 60),
}

BOX_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16}$")
SMILE_ID_RE = re.compile(r"^\d{13}-[0-9a-f]{6}$")
KEY_HEADER = "X-Box-Key"
CREATOR_HEADER = "X-Creator-Key"
UNDO_HEADER = "X-Undo-Token"
UNDO_SECONDS = 10  # the guest's "Remove my smile" window
UNDO_GRACE_SECONDS = 5  # network lag between the tap and the server


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _matches(secret: str, stored_hash: str) -> bool:
    return hmac.compare_digest(_hash(secret), stored_hash)


class RateLimiter:
    """Sliding-window counts per (ip, action). In memory: fine for one container."""

    def __init__(self, limits: dict[str, tuple[int, int]], clock: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self.clock = clock
        self.hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, ip: str, action: str) -> bool:
        limit, window = self.limits[action]
        now = self.clock()
        with self.lock:
            q = self.hits[(ip, action)]
            while q and q[0] <= now - window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            if len(self.hits) > 50_000:  # forget clients whose newest hit is outside its window
                stale = [k for k, v in self.hits.items() if v[-1] <= now - self.limits[k[1]][1]]
                for k in stale:
                    del self.hits[k]
            return True


def client_ip(request: Request) -> str:
    # Modal's proxy strips any client-sent X-Forwarded-For and hands the app the real peer
    # address (checked live 2026-12-01), so request.client is the client and can't be spoofed.
    return request.client.host if request.client else "unknown"


def clean_jpeg(data: bytes) -> bytes:
    """Accept only a small JPEG with few scans, then re-encode it so EXIF/GPS, comments and anything
    appended are dropped. CPU-heavy: call it from a worker thread, never the event loop."""
    if not data.startswith(b"\xff\xd8\xff"):
        raise HTTPException(415, "JPEG only")
    # Entropy-coded data stuffs every 0xFF as FF 00, so FF DA only ever appears as a start-of-scan marker.
    if data.count(b"\xff\xda") > MAX_SCANS:
        raise HTTPException(415, "too many JPEG scans")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.format != "JPEG":
                raise HTTPException(415, "JPEG only")
            if max(probe.size) > MAX_SIDE:
                raise HTTPException(413, f"image larger than {MAX_SIDE}px")
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.info.clear()  # convert() copies info, and the JPEG writer would carry comments over
            out = io.BytesIO()
            img.save(out, "JPEG", quality=88)
    except HTTPException:
        raise
    except Exception as e:  # truncated or corrupt image
        raise HTTPException(415, "not a readable JPEG") from e
    cleaned = out.getvalue()
    if len(cleaned) > MAX_BYTES:  # re-encoding can grow a tiny, heavily compressed image
        raise HTTPException(413, f"smiles must be at most {MAX_BYTES // 1024} KB")
    return cleaned


def settings(meta: dict) -> dict:
    return {
        "max_smiles": meta.get("max_smiles", DEFAULT_MAX_SMILES),
        "hard_max_smiles": HARD_MAX_SMILES,
        "when_full": meta.get("when_full", "reject"),
    }


def create_app(
    root: Path,
    on_write: Callable[[], None] = lambda: None,
    rate_limits: dict[str, tuple[int, int]] | None = None,
    clock: Callable[[], float] = time.time,
    creator_secret: str = "",
    permanent_boxes: frozenset[str] = frozenset(),
) -> FastAPI:
    # Only someone holding the creator secret (Igor) can make boxes. No secret configured = nobody can.
    creator_hash = _hash(creator_secret) if creator_secret else ""
    boxes_dir = Path(root) / "boxes"
    boxes_dir.mkdir(parents=True, exist_ok=True)
    lock = threading.RLock()
    limiter = RateLimiter(rate_limits or RATE_LIMITS)
    last_sweep = [0.0]

    app = FastAPI(title="smilebox", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def refuse_big_bodies(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        # Refuse a declared oversized body before anything reads it. Handlers that read a body
        # also cap the bytes actually received, which covers chunked uploads with no length.
        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            declared = MAX_REQUEST_BYTES + 1
        if declared > MAX_REQUEST_BYTES:
            return JSONResponse({"error": f"request bodies must be at most {MAX_BYTES // 1024} KB"}, status_code=413)
        return await call_next(request)

    # Added last = outermost, so 403/413/429 responses still carry CORS headers.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=[KEY_HEADER, CREATOR_HEADER, UNDO_HEADER, "Content-Type"],
        max_age=600,
    )

    def limit(request: Request, action: str) -> None:
        if not limiter.allow(client_ip(request), action):
            raise HTTPException(429, "slow down")

    def box_dir(box_id: str) -> Path:
        return boxes_dir / box_id

    def read_meta(box_id: str) -> dict | None:
        if not BOX_ID_RE.match(box_id):
            return None
        try:
            meta = json.loads((box_dir(box_id) / "meta.json").read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return None
        now = clock()
        if box_id in permanent_boxes:
            return meta
        if now - meta["last_activity"] > EXPIRE_SECONDS or now - meta["created"] > MAX_AGE_SECONDS:
            delete_box_files(box_id)
            return None
        return meta

    def write_meta(box_id: str, meta: dict) -> None:
        tmp = box_dir(box_id) / "meta.json.tmp"
        tmp.write_text(json.dumps(meta))
        tmp.replace(box_dir(box_id) / "meta.json")

    def delete_box_files(box_id: str) -> None:
        shutil.rmtree(box_dir(box_id), ignore_errors=True)
        on_write()
        if box_dir(box_id).exists():  # don't report a delete that didn't happen
            raise HTTPException(500, "the box could not be fully deleted; try again")

    def authorize(request: Request, box_id: str, need_owner: bool, action: str | None) -> tuple[dict, str]:
        """Return (meta, role), then count the request against `action`. Unknown box and wrong key
        both answer 403, so ids can't be probed; those count against "denied" instead."""
        key = request.headers.get(KEY_HEADER, "")
        meta = read_meta(box_id)
        role = None
        if meta is not None and key:
            if _matches(key, meta["owner_hash"]):
                role = "owner"
            elif not need_owner and _matches(key, meta["join_hash"]):
                role = "member"
        if role is None or meta is None:  # role is only set when meta exists; this narrows meta
            limit(request, "denied")
            raise HTTPException(403, "no such box, or wrong key")
        if action:
            limit(request, action)
        return meta, role

    def touch(box_id: str, meta: dict, force: bool = False) -> None:
        now = clock()
        if force or now - meta["last_activity"] > ACTIVITY_WRITE_EVERY:
            meta["last_activity"] = now
            write_meta(box_id, meta)
            if not force:
                on_write()

    async def read_capped(request: Request, cap: int) -> bytes:
        """The body, refusing it as soon as more than `cap` bytes have arrived."""
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > cap:
                raise HTTPException(413, f"request bodies here must be at most {cap // 1024 or 1} KB")
        return bytes(data)

    def smile_ids(box_id: str) -> list[str]:
        ids = [p.stem for p in box_dir(box_id).glob("*.jpg")]
        return sorted(ids, reverse=True)  # ids start with a ms timestamp: newest first

    def sweep() -> int:
        """Delete expired boxes. Returns how many went. Runs in this process only, so the web
        container stays the Volume's single writer (the daily cron just calls /health)."""
        gone = 0
        with lock:
            last_sweep[0] = clock()
            for d in list(boxes_dir.iterdir()):
                if d.is_dir() and read_meta(d.name) is None:
                    shutil.rmtree(d, ignore_errors=True)
                    gone += 1
            if gone:
                on_write()
        return gone

    app.state.sweep = sweep

    @app.get("/health")
    def health() -> dict[str, bool]:
        if clock() - last_sweep[0] > SWEEP_EVERY:
            sweep()
        return {"ok": True}

    @app.post("/boxes", status_code=201)
    def create_box(request: Request) -> dict[str, Any]:
        limit(request, "create")
        offered = request.headers.get(CREATOR_HEADER, "")
        if not creator_hash or not offered or not _matches(offered, creator_hash):
            raise HTTPException(403, "only the Smilebox owner can make boxes")
        with lock:
            if sum(1 for _ in boxes_dir.iterdir()) >= MAX_BOXES:
                raise HTTPException(507, "too many boxes on this server")
            box_id = secrets.token_urlsafe(12)  # 16 chars
            join_key = secrets.token_urlsafe(24)
            owner_key = secrets.token_urlsafe(32)
            now = clock()
            box_dir(box_id).mkdir()
            write_meta(
                box_id,
                {
                    "join_hash": _hash(join_key),
                    "owner_hash": _hash(owner_key),
                    "created": now,
                    "last_activity": now,
                    "max_smiles": DEFAULT_MAX_SMILES,
                    "when_full": "reject",
                },
            )
            on_write()
        return {
            "box_id": box_id,
            "join_key": join_key,
            "owner_key": owner_key,
            **settings({"max_smiles": DEFAULT_MAX_SMILES, "when_full": "reject"}),
        }

    @app.get("/boxes/{box_id}/smiles")
    def list_smiles(box_id: str, request: Request) -> dict[str, Any]:
        with lock:
            meta, role = authorize(request, box_id, need_owner=False, action="read")
            touch(box_id, meta)
            ids = smile_ids(box_id)
        return {
            "role": role,
            "smiles": [{"id": i, "created": int(i[:13]) / 1000} for i in ids],
            **settings(meta),
            "expires": None
            if box_id in permanent_boxes
            else min(meta["last_activity"] + EXPIRE_SECONDS, meta["created"] + MAX_AGE_SECONDS),
        }

    @app.post("/boxes/{box_id}/smiles", status_code=201)
    async def add_smile(box_id: str, request: Request) -> dict[str, Any]:
        # Order: key, then room in the box, then read the body (capped), then decode in a worker
        # thread. Strangers never get a body read, and a full box never gets a decode.
        def check() -> None:
            with lock:
                meta, _ = authorize(request, box_id, need_owner=False, action="write")
                cap = settings(meta)["max_smiles"]
                if settings(meta)["when_full"] != "drop_oldest" and len(smile_ids(box_id)) >= cap:
                    raise HTTPException(409, f"This box is full ({cap} smiles).")

        await run_in_threadpool(check)
        data = await read_capped(request, MAX_BYTES)
        jpeg = await run_in_threadpool(clean_jpeg, data)
        return await run_in_threadpool(store_smile, request, box_id, jpeg)

    def store_smile(request: Request, box_id: str, jpeg: bytes) -> dict[str, Any]:
        with lock:
            # Check the key again (uncounted): the box may have been deleted, or the join link
            # replaced, while the image was decoding.
            meta, _ = authorize(request, box_id, need_owner=False, action=None)
            ids = smile_ids(box_id)
            cap = settings(meta)["max_smiles"]
            if len(ids) >= cap:
                # The owner picks: refuse (default, so no member can flush the box) or let the oldest go.
                if settings(meta)["when_full"] != "drop_oldest":
                    raise HTTPException(409, f"This box is full ({cap} smiles).")
                for old in ids[cap - 1 :]:
                    remove_smile(box_id, old)
            smile_id = f"{int(clock() * 1000):013d}-{secrets.token_hex(3)}"
            (box_dir(box_id) / f"{smile_id}.jpg").write_bytes(jpeg)
            # A single-use token that lets whoever uploaded this smile take it back for a few
            # seconds. Only its hash is stored, next to the smile; it opens nothing else.
            undo_token = secrets.token_urlsafe(24)
            (box_dir(box_id) / f"{smile_id}.undo").write_text(_hash(undo_token))
            touch(box_id, meta, force=True)
            on_write()
        return {
            "id": smile_id,
            "created": int(smile_id[:13]) / 1000,
            "undo_token": undo_token,
            "undo_seconds": UNDO_SECONDS,
        }

    def remove_smile(box_id: str, smile_id: str) -> None:
        (box_dir(box_id) / f"{smile_id}.jpg").unlink(missing_ok=True)
        (box_dir(box_id) / f"{smile_id}.undo").unlink(missing_ok=True)

    @app.get("/boxes/{box_id}/smiles/{smile_id}")
    def get_smile(box_id: str, smile_id: str, request: Request) -> Response:
        with lock:
            authorize(request, box_id, need_owner=False, action="read")
            path = box_dir(box_id) / f"{smile_id}.jpg"
            if not SMILE_ID_RE.match(smile_id) or not path.exists():
                raise HTTPException(404, "no such smile")
            data = path.read_bytes()
        return Response(
            data,
            media_type="image/jpeg",
            # no-store: a deleted smile shouldn't live on in browser caches (the page keeps blob URLs anyway).
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.delete("/boxes/{box_id}/smiles/{smile_id}")
    def delete_smile(box_id: str, smile_id: str, request: Request) -> dict[str, str]:
        with lock:
            meta, _ = authorize(request, box_id, need_owner=True, action="write")
            path = box_dir(box_id) / f"{smile_id}.jpg"
            if not SMILE_ID_RE.match(smile_id) or not path.exists():
                raise HTTPException(404, "no such smile")
            remove_smile(box_id, smile_id)
            touch(box_id, meta, force=True)
            on_write()
        return {"deleted": smile_id}

    @app.delete("/boxes/{box_id}/smiles/{smile_id}/undo")
    def undo_smile(box_id: str, smile_id: str, request: Request) -> dict[str, str]:
        """The uploader takes a smile back: box key plus that smile's undo token, within
        UNDO_SECONDS (+ grace) of the upload. Any failure is the same 403."""
        with lock:
            meta, _ = authorize(request, box_id, need_owner=False, action="write")
            offered = request.headers.get(UNDO_HEADER, "")
            undo_path = box_dir(box_id) / f"{smile_id}.undo"
            ok = False
            if SMILE_ID_RE.match(smile_id) and offered and undo_path.exists():
                fresh = clock() - int(smile_id[:13]) / 1000 <= UNDO_SECONDS + UNDO_GRACE_SECONDS
                ok = fresh and _matches(offered, undo_path.read_text().strip())
                if not fresh:
                    undo_path.unlink(missing_ok=True)  # expired: nothing left to try
            if not ok:
                raise HTTPException(403, "too late to remove that smile, or wrong token")
            remove_smile(box_id, smile_id)  # removes the token too: single use
            touch(box_id, meta, force=True)
            on_write()
        return {"deleted": smile_id}

    @app.patch("/boxes/{box_id}")
    async def update_box(box_id: str, request: Request) -> dict[str, Any]:
        def check() -> None:
            with lock:
                authorize(request, box_id, need_owner=True, action="write")

        await run_in_threadpool(check)  # key first: strangers never get their body read
        raw = await read_capped(request, MAX_JSON_BYTES)
        try:
            body = json.loads(raw)
        except ValueError as e:
            raise HTTPException(400, "send JSON") from e
        if not isinstance(body, dict):
            raise HTTPException(400, "send a JSON object")
        return await run_in_threadpool(apply_settings, request, box_id, body)

    def apply_settings(request: Request, box_id: str, body: dict) -> dict:
        with lock:
            meta, _ = authorize(request, box_id, need_owner=True, action=None)
            if "max_smiles" in body:
                cap = body["max_smiles"]
                if not isinstance(cap, int) or isinstance(cap, bool) or not 1 <= cap <= HARD_MAX_SMILES:
                    raise HTTPException(400, f"max_smiles must be 1 to {HARD_MAX_SMILES}")
                meta["max_smiles"] = cap
            if "when_full" in body:
                if body["when_full"] not in WHEN_FULL:
                    raise HTTPException(400, f"when_full must be one of {WHEN_FULL}")
                meta["when_full"] = body["when_full"]
            touch(box_id, meta, force=True)
            on_write()
        return settings(meta)

    @app.post("/boxes/{box_id}/join-key")
    def rotate_join_key(box_id: str, request: Request) -> dict[str, str]:
        """New join link; the old one stops working at once."""
        with lock:
            meta, _ = authorize(request, box_id, need_owner=True, action="write")
            join_key = secrets.token_urlsafe(24)
            meta["join_hash"] = _hash(join_key)
            touch(box_id, meta, force=True)
            on_write()
        return {"join_key": join_key}

    @app.delete("/boxes/{box_id}")
    def delete_box(box_id: str, request: Request) -> dict[str, str]:
        with lock:
            authorize(request, box_id, need_owner=True, action="write")
            delete_box_files(box_id)
        return {"deleted": box_id}

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    return app


def app_from_env() -> FastAPI:
    return create_app(
        Path(os.environ.get("SMILEBOX_DATA", "./data")),
        creator_secret=os.environ.get("SMILEBOX_CREATOR_SECRET", ""),
        permanent_boxes=PERMANENT_BOXES,
    )
