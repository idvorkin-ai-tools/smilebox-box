"""Smilebox shared-box API. The whole server is this one file; modal_app.py only deploys it.

Layout on disk (the Modal Volume in production, a tmp dir in tests):

    <root>/boxes/<box_id>/meta.json     hashes of the two secrets, timestamps, settings, managers,
                                        and per smile its country code (never an IP address), if
                                        taken signed in its guest tag (an HMAC, never the email), and
                                        its face embedding and anonymous person id (faces.py)
    <root>/boxes/<box_id>/<smile_id>.jpg
    <root>/auth/sessions.json           signed-in Smilebox sessions (hashes only) -> email

Sign-in is relayed to Neon Auth by neon_auth.py. Owners and co-managers sign in to manage boxes;
anyone may sign in (it's optional, never needed to join) to find and remove their own smiles later.
A smile taken while signed in carries a per-box HMAC of the account, never the email.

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
import urllib.parse
from collections import defaultdict, deque
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from PIL import Image

import faces
from neon_auth import AuthError, Identity, SignIn, normal_email
from telemetry import UNMATCHED, Store, Telemetry, camera_visit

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
# Whose owner key reads the server's timing spans (GET /telemetry/spans): the shared Smilebox's.
TELEMETRY_BOX = "NtEquRJ9fJYt1MpW"
ACTIVITY_WRITE_EVERY = 3600  # bump last_activity on reads at most hourly, so reads rarely write
BACKFILL_BATCH = 40  # smiles embedded per backfill call: well inside the 60 s request timeout
BACKFILL_TRIES = 3  # a smile whose embedding keeps failing is skipped after this many backfills
CONSENT_HEADER = "X-Consent"  # the about-card version this device agreed to (index.html CONSENT_VERSION)
FACES_CONSENT = 3  # the version whose words say smiles are grouped by face

# The Smilebox site (GitHub Pages), idvork.in, and any localhost port for local previews.
ALLOWED_ORIGINS = r"https://idvorkin-ai-tools\.github\.io|https://idvork\.in|http://localhost(:\d+)?"
SITE_URL = "https://idvorkin-ai-tools.github.io/smilebox-box/"
API_URL = "https://idvorkin--smilebox.us-east.modal.run"  # this server; a trusted domain on the Neon branch
# Neon Auth for project muddy-bird-15666588, branch production (enabled 2026-12-02). Not a secret.
NEON_AUTH_URL = "https://ep-wandering-firefly-bdpzbl1t.neonauth.c-8.us-east-2.aws.neon.tech/neondb/auth"

SESSION_HEADER = "X-Session"
SESSION_SECONDS = 30 * 24 * 3600
MAX_SESSIONS = 10_000
MAX_SESSIONS_PER_EMAIL = 10  # an address's oldest session goes when it signs in an 11th time
MAX_GOOGLE_PENDING_PER_IP = 3
MAX_MANAGERS = 20  # people (owners + co-managers) attached to one box
GOOGLE_PENDING_SECONDS = 600  # from "Continue with Google" to coming back
MAX_GOOGLE_PENDING = 1000
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
PENDING_RE = re.compile(r"^[A-Za-z0-9_-]{22}$")
# What each role may do, lowest first. Co-managers moderate; only owners delete the box or change who manages it.
RANK = {"member": 1, "manager": 2, "owner": 3}

# (requests, window seconds) per client IP, per action. Writes and reads count only once the key
# checks out; requests with a missing or wrong key count in "denied", so a stranger on the same
# Wi-Fi can't use up the guests' write budget.
RATE_LIMITS = {
    "create": (10, 3600),
    "write": (60, 60),
    "read": (600, 60),
    "denied": (60, 60),
    "auth": (20, 3600),  # sign-in calls: each one costs a Neon round trip, a code costs an email
    "code_email": (3, 900),  # codes sent to one address, so the server can't be used to spam someone
    "code_all": (200, 3600),  # codes sent in all: +tags and Gmail dots make "one address" many
    "me": (30, 60),  # /me reads every box's meta.json
    "my_list": (30, 60),  # /me/smiles reads every box's meta.json too; per IP and per account
    "mine": (300, 60),  # a signed-in guest's own smiles: thumbnails and removes; per IP and per account
    # The page's camera timing, one post a visit and no key: per IP (a party shares one NAT), and in
    # all, so an hour of posts (at most 27 spans each) can't turn over the ~5,000-span ring.
    "frames": (30, 3600),
    "frames_all": (120, 3600),
}
MAX_FRAMES_BYTES = 4096  # a visit's report is ~1.5 KB

BOX_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
SMILE_ID_RE = re.compile(r"^\d{13}-[0-9a-f]{6}$")
KEY_HEADER = "X-Box-Key"
CREATOR_HEADER = "X-Creator-Key"
UNDO_HEADER = "X-Undo-Token"
UNDO_SECONDS = 10  # how long the page offers "Remove my smile" right after a capture
# How long the undo token keeps working: the page lists this visit's smiles and lets the guest
# take any of them back for an hour. The token removes only its own smile, once.
UNDO_WINDOW_SECONDS = 3600
UNDO_GRACE_SECONDS = 5  # network lag between the tap and the server


# What embed() hands store_smile when the uploader's page didn't show the face-grouping wording.
NO_CONSENT: Literal["no-consent"] = "no-consent"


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
    sign_in: SignIn | None = None,
    creator_emails: frozenset[str] = frozenset(),
    public_url: str = API_URL,
    return_pages: frozenset[str] = frozenset({SITE_URL}),
    country_of: Callable[[str], str | None] | None = None,
    guest_salt: str = "",
    face_of: Callable[[bytes], list[float] | None] | None = None,
    telemetry_box: str = "",
    span_store: Store | None = None,
    telemetry_flush_every: float = 30.0,
) -> FastAPI:
    # Boxes are made by a signed-in creator account (Igor) or, as break-glass, the creator secret.
    # No secret and no creator emails configured = nobody can.
    creator_hash = _hash(creator_secret) if creator_secret else ""
    if guest_salt and len(guest_salt) < 32:
        raise ValueError("SMILEBOX_GUEST_SALT must be at least 32 characters of randomness")
    creator_emails = frozenset(normal_email(e) for e in creator_emails)
    boxes_dir = Path(root) / "boxes"
    boxes_dir.mkdir(parents=True, exist_ok=True)
    auth_dir = Path(root) / "auth"
    auth_dir.mkdir(parents=True, exist_ok=True)
    sessions_path = auth_dir / "sessions.json"
    lock = threading.RLock()
    limiter = RateLimiter(rate_limits or RATE_LIMITS)
    last_sweep = [0.0]
    # Signed-in sessions: sha256(token) -> {email, created, expires}. One process owns the Volume,
    # so this dict is the truth and sessions.json is its copy.
    try:
        sessions: dict[str, dict[str, Any]] = json.loads(sessions_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        sessions = {}
    # Google sign-ins in flight: pending id -> {challenge cookies, return_to, nonce, started}.
    # ponytail: in memory, so a container restart mid-sign-in means "try again"; a Modal Dict if that bites.
    google_pending: dict[str, dict[str, Any]] = {}

    tel = Telemetry(span_store, flush_every=telemetry_flush_every)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        await run_in_threadpool(tel.ring.flush)  # the container is stopping: keep its last spans

    app = FastAPI(title="smilebox", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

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

    @app.middleware("http")
    async def time_requests(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        # One span per request: method, route template (never the path), status, sizes, duration.
        # Telemetry reads aren't recorded, or the puller's polls would fill the ring.
        if request.url.path.startswith("/telemetry/"):
            return await call_next(request)
        with tel.server_span(request.method) as span:
            status = 500
            try:
                size = int(request.headers.get("content-length", ""))
                span.set_attribute("http.request.body.size", size)
            except ValueError:
                pass
            try:
                response = await call_next(request)
                status = response.status_code
                if response.headers.get("content-length", "").isdigit():
                    span.set_attribute("http.response.body.size", int(response.headers["content-length"]))
                return response
            finally:
                tel.name_request(span, request.method, getattr(request.scope.get("route"), "path", None), status)

    # Added last = outermost, so 403/413/429 responses still carry CORS headers.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=[KEY_HEADER, CREATOR_HEADER, UNDO_HEADER, SESSION_HEADER, CONSENT_HEADER, "Content-Type"],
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
        # Drop the entry (country, guest tag, face embedding) of any smile whose image is gone, so
        # a write that failed halfway through a delete can't leave biometric data behind for good.
        if meta.get("smiles"):
            meta["smiles"] = {i: e for i, e in meta["smiles"].items() if (box_dir(box_id) / f"{i}.jpg").exists()}
        tmp = box_dir(box_id) / "meta.json.tmp"
        tmp.write_text(json.dumps(meta))
        tmp.replace(box_dir(box_id) / "meta.json")

    def delete_box_files(box_id: str) -> None:
        shutil.rmtree(box_dir(box_id), ignore_errors=True)
        on_write()
        if box_dir(box_id).exists():  # don't report a delete that didn't happen
            raise HTTPException(500, "the box could not be fully deleted; try again")

    # ---- signed-in sessions ----

    def save_sessions() -> None:
        tmp = auth_dir / "sessions.json.tmp"
        tmp.write_text(json.dumps(sessions))
        tmp.replace(sessions_path)
        on_write()

    def new_session(who: Identity) -> str:
        token = "sbs_" + secrets.token_urlsafe(32)
        now = clock()
        with lock:
            for h in [h for h, s in sessions.items() if s["expires"] <= now]:
                del sessions[h]
            mine = sorted((s["created"], h) for h, s in sessions.items() if s["email"] == who.email)
            for _, h in mine[: max(0, len(mine) - MAX_SESSIONS_PER_EMAIL + 1)]:
                del sessions[h]
            if len(sessions) >= MAX_SESSIONS:
                # Full: push out the oldest session of an account that can't make boxes, so a flood of
                # throwaway sign-ins can never sign the creator out. All creators: refuse.
                others = [h for h, s in sessions.items() if s["email"] not in creator_emails]
                if not others:
                    raise HTTPException(503, "too many people signed in; try again later")
                del sessions[min(others, key=lambda h: sessions[h]["created"])]
            sessions[_hash(token)] = {"email": who.email, "created": now, "expires": now + SESSION_SECONDS}
            save_sessions()
        return token

    def session_email(request: Request) -> str | None:
        """The signed-in email for this request's X-Session, or None. The lookup is by SHA-256 of a
        random 256-bit token, so there's nothing for timing to reveal."""
        token = request.headers.get(SESSION_HEADER, "")
        if not token:
            return None
        entry = sessions.get(_hash(token))
        if entry is None or entry["expires"] <= clock():
            return None
        return entry["email"]

    def guest_tag(box_id: str, email: str) -> str:
        """What a smile taken while signed in carries: HMAC-SHA256 of the box id and the account (its
        verified email) under a server secret. Never the email, different in every box so tags can't
        be matched across boxes, and useless without the secret. Never sent to anyone."""
        return hmac.new(guest_salt.encode(), f"{box_id}\n{email}".encode(), hashlib.sha256).hexdigest()

    def is_creator(email: str | None) -> bool:
        return email is not None and email in creator_emails

    def authorize(request: Request, box_id: str, need: str, action: str | None) -> tuple[dict, str]:
        """Return (meta, role), then count the request against `action`. The role is the best of what
        the box key opens (join -> member, owner key -> owner) and what the signed-in account is on this
        box (manager or owner). Unknown box, wrong key and too low a role all answer the same 403, so
        ids can't be probed; those count against "denied" instead."""
        key = request.headers.get(KEY_HEADER, "")
        meta = read_meta(box_id)
        role = None
        if meta is not None:
            found = []
            if key and _matches(key, meta["owner_hash"]):
                found.append("owner")
            elif key and _matches(key, meta["join_hash"]):
                found.append("member")
            email = session_email(request)
            if email and email in meta.get("managers", {}):
                found.append(meta["managers"][email])
            if found:
                role = max(found, key=RANK.__getitem__)
        if role is None or meta is None or RANK[role] < RANK[need]:
            limit(request, "denied")
            raise HTTPException(403, "no such box, or wrong key")
        if action:
            limit(request, action)
        return meta, role

    async def read_json(request: Request) -> dict:
        raw = await read_capped(request, MAX_JSON_BYTES)
        try:
            body = json.loads(raw)
        except ValueError as e:
            raise HTTPException(400, "send JSON") from e
        if not isinstance(body, dict):
            raise HTTPException(400, "send a JSON object")
        return body

    def need_sign_in() -> SignIn:
        if sign_in is None:
            raise HTTPException(503, "sign-in isn't set up on this server")
        return sign_in

    def managers_list(meta: dict) -> list[dict[str, str]]:
        return [{"email": e, "role": r} for e, r in sorted(meta.get("managers", {}).items())]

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
        return {"ok": True, "geo": country_of is not None, "faces": face_of is not None}

    @app.post("/boxes", status_code=201)
    def create_box(request: Request) -> dict[str, Any]:
        limit(request, "create")
        offered = request.headers.get(CREATOR_HEADER, "")
        email = session_email(request)
        by_secret = bool(creator_hash and offered and _matches(offered, creator_hash))
        if not by_secret and not is_creator(email):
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
                    # A creator signed in owns the box by account too, so any device they sign in on manages it.
                    "managers": {email: "owner"} if is_creator(email) and email else {},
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
            meta, role = authorize(request, box_id, need="member", action="read")
            touch(box_id, meta)
            ids = smile_ids(box_id)
        entries = meta.get("smiles", {})
        manager = RANK[role] >= RANK["manager"]
        tel.note({"smilebox.smiles": len(ids)})
        return {
            "role": role,
            # Only an owner sees who else manages the box (their emails).
            **({"managers": managers_list(meta)} if role == "owner" else {}),
            # Interleaved so neighbours are different people; managers also see each smile's
            # anonymous person id, for the owner grid's grouping. Never the embedding.
            "smiles": [smile_info(meta, i, person=manager) for i in faces.interleave(ids, entries)],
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
                meta, _ = authorize(request, box_id, need="member", action="write")
                cap = settings(meta)["max_smiles"]
                if settings(meta)["when_full"] != "drop_oldest" and len(smile_ids(box_id)) >= cap:
                    raise HTTPException(409, f"This box is full ({cap} smiles).")

        await run_in_threadpool(check)
        data = await read_capped(request, MAX_BYTES)
        jpeg = await run_in_threadpool(timed_clean_jpeg, data)
        # Only a page that showed the about card's face-grouping line (consent 3) gets grouped; an
        # older tab or any other client's smile stays ungrouped (security review 2026-12-02, finding 3).
        face = await run_in_threadpool(embed, jpeg) if consented(request) else NO_CONSENT
        return await run_in_threadpool(store_smile, request, box_id, jpeg, face)

    def timed_clean_jpeg(data: bytes) -> bytes:
        with tel.child("clean_jpeg"):
            tel.note({"smilebox.bytes_in": len(data)})
            jpeg = clean_jpeg(data)
            tel.note({"smilebox.bytes_out": len(jpeg)})
            return jpeg

    def consented(request: Request) -> bool:
        offered = request.headers.get(CONSENT_HEADER, "")
        return offered.isdigit() and len(offered) < 6 and int(offered) >= FACES_CONSENT

    def embed(jpeg: bytes) -> list[float] | Literal[False] | None:
        """The smile's face embedding, None for "looked, no face", or False for "not looked at"
        (grouping off, or the models failed): left for a backfill. Never fails an upload."""
        if face_of is None:
            return False
        with tel.child("face.embed"):
            try:
                vec = face_of(jpeg)
                if vec is not None:
                    faces.encode(vec)  # NaN, inf or the wrong length raise here, not later under the lock
                tel.note({"smilebox.face_found": vec is not None})
                return vec
            except Exception as e:
                print(f"smilebox: face embedding failed: {type(e).__name__}")
                return False

    def note_face(
        entries: dict[str, dict[str, Any]], smile_id: str, face: list[float] | Literal["no-consent"] | None
    ) -> None:
        """Record what embed() found for a smile in meta["smiles"]: the embedding and its person, or
        that it has no face. Call under the lock, before the caller writes meta."""
        entry = entries.setdefault(smile_id, {})
        entry.pop("face_tries", None)
        if face == NO_CONSENT:
            entry["face"] = None  # never looked at, and never will be: the backfill skips it
            entry["face_skipped"] = "consent"
            return
        if face is None:
            entry["face"] = None
            entry.pop("person", None)
            return
        others = {i: e for i, e in entries.items() if i != smile_id}
        entry["face"] = faces.encode(face)
        entry["person"] = faces.assign_person(others, face)

    def country(request: Request) -> str | None:
        """The uploader's country, looked up offline from the client IP. Only the code is kept."""
        if country_of is None:
            return None
        with tel.child("geo.lookup"):
            code = country_of(client_ip(request))
            found = isinstance(code, str) and COUNTRY_RE.match(code) is not None
            tel.note({"smilebox.country_found": found})
        return code if found else None

    def smile_info(meta: dict, smile_id: str, person: bool = False) -> dict[str, Any]:
        """What members see about a smile: its id, when, and its country if known. A whitelist:
        never the guest tag or the face embedding. With person=True (managers only) also its
        anonymous person id, if it has one."""
        info: dict[str, Any] = {"id": smile_id, "created": int(smile_id[:13]) / 1000}
        entry = meta.get("smiles", {}).get(smile_id, {})
        code = entry.get("country")
        if code:
            info["country"] = code
        if person and isinstance(entry.get("person"), str):
            info["person"] = entry["person"]
        return info

    def store_smile(
        request: Request, box_id: str, jpeg: bytes, face: list[float] | Literal[False, "no-consent"] | None = False
    ) -> dict[str, Any]:
        code = country(request)
        email = session_email(request)  # signed in: the smile goes in their "My smiles"
        with lock:
            # Check the key again (uncounted): the box may have been deleted, or the join link
            # replaced, while the image was decoding.
            meta, role = authorize(request, box_id, need="member", action=None)
            ids = smile_ids(box_id)
            cap = settings(meta)["max_smiles"]
            if len(ids) >= cap:
                # The owner picks: refuse (default, so no member can flush the box) or let the oldest go.
                if settings(meta)["when_full"] != "drop_oldest":
                    raise HTTPException(409, f"This box is full ({cap} smiles).")
                for old in ids[cap - 1 :]:
                    remove_smile(box_id, meta, old)
            smile_id = f"{int(clock() * 1000):013d}-{secrets.token_hex(3)}"
            (box_dir(box_id) / f"{smile_id}.jpg").write_bytes(jpeg)
            # A single-use token that lets whoever uploaded this smile take it back for
            # UNDO_WINDOW_SECONDS. Only its hash is stored, next to the smile; it opens nothing else.
            undo_token = secrets.token_urlsafe(24)
            (box_dir(box_id) / f"{smile_id}.undo").write_text(_hash(undo_token))
            entry = {"country": code} if code else {}
            # Someone who manages this box doesn't need its smiles in "My smiles" (they can delete
            # any of them), and tagging them would let a device they run as a kiosk keep every
            # guest's face after they are removed (security review 2026-12-02, finding 1).
            if email and guest_salt and role == "member":
                entry["guest"] = guest_tag(box_id, email)
            if entry:
                meta.setdefault("smiles", {})[smile_id] = entry
            if face is not False:
                note_face(meta.setdefault("smiles", {}), smile_id, face)  # can't raise: embed() checked it
            touch(box_id, meta, force=True)  # writes meta.json, with the smile's entry
            on_write()
        return {
            **smile_info(meta, smile_id),
            "mine": "guest" in entry,  # in this account's "My smiles"
            "undo_token": undo_token,
            "undo_seconds": UNDO_SECONDS,
            "undo_window_seconds": UNDO_WINDOW_SECONDS,
        }

    def remove_smile(box_id: str, meta: dict, smile_id: str) -> None:
        """Delete a smile, its undo token and its entry in meta (the caller writes meta). The entry
        holds its country, guest tag and face embedding, so they all go with it, and its person's
        centroid (computed from the embeddings left) no longer counts it."""
        (box_dir(box_id) / f"{smile_id}.jpg").unlink(missing_ok=True)
        (box_dir(box_id) / f"{smile_id}.undo").unlink(missing_ok=True)
        meta.get("smiles", {}).pop(smile_id, None)

    @app.get("/boxes/{box_id}/smiles/{smile_id}")
    def get_smile(box_id: str, smile_id: str, request: Request) -> Response:
        with lock:
            authorize(request, box_id, need="member", action="read")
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
            meta, _ = authorize(request, box_id, need="manager", action="write")
            path = box_dir(box_id) / f"{smile_id}.jpg"
            if not SMILE_ID_RE.match(smile_id) or not path.exists():
                raise HTTPException(404, "no such smile")
            remove_smile(box_id, meta, smile_id)
            touch(box_id, meta, force=True)
            on_write()
        return {"deleted": smile_id}

    @app.delete("/boxes/{box_id}/smiles/{smile_id}/undo")
    def undo_smile(box_id: str, smile_id: str, request: Request) -> dict[str, str]:
        """The uploader takes a smile back: box key plus that smile's undo token, within
        UNDO_WINDOW_SECONDS (+ grace) of the upload. Any failure is the same 403."""
        with lock:
            meta, _ = authorize(request, box_id, need="member", action="write")
            offered = request.headers.get(UNDO_HEADER, "")
            undo_path = box_dir(box_id) / f"{smile_id}.undo"
            ok = False
            if SMILE_ID_RE.match(smile_id) and offered and undo_path.exists():
                fresh = clock() - int(smile_id[:13]) / 1000 <= UNDO_WINDOW_SECONDS + UNDO_GRACE_SECONDS
                ok = fresh and _matches(offered, undo_path.read_text().strip())
                if not fresh:
                    undo_path.unlink(missing_ok=True)  # expired: nothing left to try
            if not ok:
                raise HTTPException(403, "too late to remove that smile, or wrong token")
            remove_smile(box_id, meta, smile_id)  # removes the token too: single use
            touch(box_id, meta, force=True)
            on_write()
        return {"deleted": smile_id}

    @app.patch("/boxes/{box_id}")
    async def update_box(box_id: str, request: Request) -> dict[str, Any]:
        def check() -> None:
            with lock:
                authorize(request, box_id, need="manager", action="write")

        await run_in_threadpool(check)  # key first: strangers never get their body read
        body = await read_json(request)
        return await run_in_threadpool(apply_settings, request, box_id, body)

    def apply_settings(request: Request, box_id: str, body: dict) -> dict:
        with lock:
            meta, _ = authorize(request, box_id, need="manager", action=None)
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
            meta, _ = authorize(request, box_id, need="manager", action="write")
            join_key = secrets.token_urlsafe(24)
            meta["join_hash"] = _hash(join_key)
            touch(box_id, meta, force=True)
            on_write()
        return {"join_key": join_key}

    @app.delete("/boxes/{box_id}")
    def delete_box(box_id: str, request: Request) -> dict[str, str]:
        with lock:
            authorize(request, box_id, need="owner", action="write")
            delete_box_files(box_id)
        return {"deleted": box_id}

    @app.post("/boxes/{box_id}/faces/backfill")
    def backfill_faces(box_id: str, request: Request, regroup: bool = False) -> dict[str, int]:
        """Owner only: group smiles that were never looked at for a face (taken before grouping, or
        while the models were off). Oldest first, at most BACKFILL_BATCH a call; call again until
        `remaining` is 0. With ?regroup=1 it then redoes every person id in the box from the stored
        embeddings (faces.regroup: order-independent, under the current rule), for a box grouped
        under an older one; no image is looked at again for that. Answers counts only."""
        if face_of is None:
            raise HTTPException(503, "face grouping isn't set up on this server")
        with lock:
            meta, _ = authorize(request, box_id, need="owner", action="write")
            entries = meta.get("smiles", {})
            todo = [i for i in reversed(smile_ids(box_id)) if pending(entries.get(i, {}))]
            batch = {}
            for i in todo[:BACKFILL_BATCH]:
                try:
                    batch[i] = (box_dir(box_id) / f"{i}.jpg").read_bytes()
                except FileNotFoundError:
                    continue
        # Embed outside the lock, so uploads and the slideshow carry on meanwhile.
        with tel.child("faces.backfill.embed"):
            tel.note({"smilebox.smiles": len(batch)})
            found = {i: embed(jpeg) for i, jpeg in batch.items()}
        with lock:
            # Again, uncounted: the box may have gone, or the owner been removed, meanwhile.
            meta, _ = authorize(request, box_id, need="owner", action=None)
            entries = meta.setdefault("smiles", {})
            present = set(smile_ids(box_id))
            done = failed = 0
            for i, face in found.items():  # oldest first, so p1 is whoever smiled first
                if i not in present or not pending(entries.get(i, {})):
                    continue  # deleted, or grouped by someone else meanwhile
                if face is False:
                    failed += 1
                    entry = entries.setdefault(i, {})
                    entry["face_tries"] = int(entry.get("face_tries", 0)) + 1
                    continue
                note_face(entries, i, face)
                done += 1
            changed = 0
            if regroup:
                # ponytail: average linkage is O(n^3) in numpy, ~1 s at the 500-smile cap, under the
                # lock; owner-only and rare. Move it outside the lock if boxes grow.
                with tel.child("faces.regroup"):
                    people = faces.regroup([i for i in reversed(smile_ids(box_id))], entries)
                    tel.note({"smilebox.smiles": len(people)})
                for i, person in people.items():
                    if entries[i].get("person") != person:
                        entries[i]["person"] = person
                        changed += 1
            write_meta(box_id, meta)  # no last_activity bump: housekeeping isn't activity
            on_write()
            remaining = sum(1 for i in present if pending(entries.get(i, {})))
        result = {"grouped": done, "failed": failed, "remaining": remaining}
        tel.note({"smilebox.grouped": done, "smilebox.failed": failed, "smilebox.remaining": remaining})
        if regroup:
            tel.note({"smilebox.regrouped": changed})
        return {**result, "regrouped": changed} if regroup else result

    def pending(entry: dict[str, Any]) -> bool:
        """Never looked at for a face, and not given up on after BACKFILL_TRIES failures."""
        return "face" not in entry and int(entry.get("face_tries", 0)) < BACKFILL_TRIES

    # ---- who manages a box ----

    @app.patch("/boxes/{box_id}/managers")
    async def set_manager(box_id: str, request: Request) -> dict[str, Any]:
        """Owner only. Body {email, role}: role "manager" or "owner" adds or changes, null removes.
        An owner-key holder who is signed in claims the box for their account with their own email."""

        def check() -> None:
            with lock:
                authorize(request, box_id, need="owner", action="write")

        await run_in_threadpool(check)  # key first: strangers never get their body read
        body = await read_json(request)
        try:
            email = normal_email(body.get("email"))
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        role = body.get("role")
        if role not in ("manager", "owner", None):
            raise HTTPException(400, "role must be manager, owner or null")
        return await run_in_threadpool(apply_manager, request, box_id, email, role)

    def apply_manager(request: Request, box_id: str, email: str, role: str | None) -> dict[str, Any]:
        with lock:
            meta, _ = authorize(request, box_id, need="owner", action=None)
            managers: dict[str, str] = dict(meta.get("managers", {}))
            if role is None:
                was_manager = managers.pop(email, None) is not None
            if role is None and was_manager:
                # Only someone who was managing loses their tags: an owner can't orphan an arbitrary
                # guest's smiles by "removing" an email that was never on the list.
                # Whatever this account took here stops being theirs: a removed co-manager may have
                # run the box signed in on their phone before being added, tagging other people's
                # faces. Removing them and making a new join link must cut them off entirely.
                tag = guest_tag(box_id, email) if guest_salt else None
                for entry in meta.get("smiles", {}).values():
                    if tag and entry.get("guest") == tag:
                        del entry["guest"]
                meta["smiles"] = {i: e for i, e in meta.get("smiles", {}).items() if e}
            elif role is not None:
                if email not in managers and len(managers) >= MAX_MANAGERS:
                    raise HTTPException(409, f"A box can have at most {MAX_MANAGERS} people managing it.")
                managers[email] = role
            meta["managers"] = managers
            touch(box_id, meta, force=True)
            on_write()
        return {"managers": managers_list(meta)}

    # ---- sign-in (optional for everyone; owners and co-managers use it to manage boxes) ----

    @app.post("/auth/code")
    async def auth_code(request: Request) -> dict[str, bool]:
        """Email a sign-in code. No password anywhere: the code proves the address."""
        limit(request, "auth")
        neon = need_sign_in()
        body = await read_json(request)
        try:
            email = normal_email(body.get("email"))
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        if not limiter.allow(email, "code_email") or not limiter.allow("*", "code_all"):
            raise HTTPException(429, "A code was just sent to that address. Check your email, or wait a few minutes.")
        try:
            await run_in_threadpool(neon.send_code, email)
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        return {"sent": True}

    @app.post("/auth/code/verify")
    async def auth_code_verify(request: Request) -> dict[str, Any]:
        limit(request, "auth")
        neon = need_sign_in()
        body = await read_json(request)
        code = body.get("code")
        try:
            email = normal_email(body.get("email"))
            if not isinstance(code, str):
                raise AuthError("enter the code from the email")
            who = await run_in_threadpool(neon.finish_code, email, code.strip())
        except AuthError as e:
            raise HTTPException(400, str(e)) from e
        if who.email != email:  # never true for a code sign-in; refuse rather than guess
            raise HTTPException(400, "that code is for a different address")
        token = await run_in_threadpool(new_session, who)
        return {"session": token, "email": who.email, "creator": is_creator(who.email)}

    def safe_return(value: object) -> str:
        """Where to send the browser after Google. The session rides on that redirect, so only to the
        Smilebox page itself (one of `return_pages`), whose script checks the nonce and strips the
        fragment, and with no query but ?local=1 or ?box=<id>. Never another page on the same origin."""
        if not isinstance(value, str) or len(value) > 512:
            raise HTTPException(400, "bad return address")
        page, _, query = value.partition("?")
        if page not in return_pages or "#" in value:
            raise HTTPException(400, "bad return address")
        if query and query != "local=1" and not re.fullmatch(r"box=[A-Za-z0-9_-]{16}", query):
            raise HTTPException(400, "bad return address")
        return value

    @app.post("/auth/google")
    async def auth_google(request: Request) -> dict[str, str]:
        """Start Google sign-in. Body {return_to, nonce}; answers {url} for the page to open. The page
        keeps the nonce in sessionStorage and accepts the session it comes back with only if it matches."""
        limit(request, "auth")
        neon = need_sign_in()
        body = await read_json(request)
        return_to = safe_return(body.get("return_to"))
        nonce = body.get("nonce")
        if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
            raise HTTPException(400, "bad nonce")
        pending_id = secrets.token_urlsafe(16)
        callback = f"{public_url}/auth/google/callback?p={pending_id}"
        try:
            url, challenge = await run_in_threadpool(neon.start_google, callback)
        except AuthError as e:
            raise HTTPException(502, str(e)) from e
        now = clock()
        ip = client_ip(request)
        with lock:
            for p in [p for p, v in google_pending.items() if now - v["started"] > GOOGLE_PENDING_SECONDS]:
                del google_pending[p]
            # Per IP at most a few in flight (their oldest goes); when full overall the oldest goes, so a
            # flood of starts can't lock everyone else out of Google sign-in.
            from_ip = sorted((v["started"], p) for p, v in google_pending.items() if v["ip"] == ip)
            for _, p in from_ip[: max(0, len(from_ip) - MAX_GOOGLE_PENDING_PER_IP + 1)]:
                del google_pending[p]
            while len(google_pending) >= MAX_GOOGLE_PENDING:
                del google_pending[min(google_pending, key=lambda p: google_pending[p]["started"])]
            google_pending[pending_id] = {
                "challenge": challenge,
                "return_to": return_to,
                "nonce": nonce,
                "started": now,
                "ip": ip,
            }
        return {"url": url}

    @app.get("/auth/google/callback")
    def auth_google_callback(request: Request) -> Response:
        """Neon Auth sends the browser here after Google. Swap the verifier for the identity, make a
        Smilebox session and hand it to the page in the URL fragment (never sent to a server)."""
        limit(request, "auth")
        pending_id = request.query_params.get("p", "")
        verifier = request.query_params.get("neon_auth_session_verifier", "")
        with lock:
            pending = google_pending.pop(pending_id, None) if PENDING_RE.match(pending_id) else None
        headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        if pending is None or clock() - pending["started"] > GOOGLE_PENDING_SECONDS:
            return RedirectResponse(SITE_URL + "#signin=expired", status_code=303, headers=headers)
        back = pending["return_to"]
        try:
            if not verifier or len(verifier) > 512:
                raise AuthError("no verifier")
            who = need_sign_in().finish_google(verifier, pending["challenge"])
        except AuthError:
            return RedirectResponse(back + "#signin=failed", status_code=303, headers=headers)
        token = new_session(who)
        fragment = urllib.parse.urlencode({"session": token, "nonce": pending["nonce"]})
        return RedirectResponse(f"{back}#{fragment}", status_code=303, headers=headers)

    @app.get("/me")
    def me(request: Request) -> dict[str, Any]:
        """Who this session is, whether it may make boxes, and the boxes it manages."""
        email = session_email(request)
        if email is None:
            limit(request, "denied")
            raise HTTPException(401, "not signed in")
        limit(request, "me")
        boxes = []
        # Read without the lock (write_meta replaces files atomically), so this scan never stalls box
        # requests; expired boxes are skipped here and left for the sweep.
        # ponytail: reads every meta.json (at most MAX_BOXES); an email -> boxes index if that gets slow.
        now = clock()
        for d in sorted(boxes_dir.iterdir()):
            try:
                meta = json.loads((d / "meta.json").read_text()) if BOX_ID_RE.match(d.name) else None
            except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError):
                continue
            if not meta or email not in meta.get("managers", {}):
                continue
            expired = now - meta["last_activity"] > EXPIRE_SECONDS or now - meta["created"] > MAX_AGE_SECONDS
            if d.name in permanent_boxes or not expired:
                boxes.append({"id": d.name, "role": meta["managers"][email], "created": meta["created"]})
        boxes.sort(key=lambda b: b["created"], reverse=True)
        tel.note({"smilebox.boxes": len(boxes)})
        return {"email": email, "creator": is_creator(email), "boxes": boxes}

    # ---- a signed-in guest's own smiles, in any box, from any device ----
    # These open no box: no key, no role. The only thing they check is that the smile's guest tag is
    # this account's, and every failure (not yours, gone, bad id, expired box) is the same 404.

    def need_guests() -> None:
        if not guest_salt:
            raise HTTPException(503, "My smiles isn't set up on this server")

    def signed_in(request: Request) -> str:
        email = session_email(request)
        if email is None:
            limit(request, "denied")
            raise HTTPException(401, "not signed in")
        return email

    def own_smile(request: Request, box_id: str, smile_id: str) -> tuple[dict, Path]:
        """(meta, image path) for a smile this session took; else 404. Call under the lock."""
        email = signed_in(request)
        meta = read_meta(box_id)  # checks the id's shape and the box's expiry
        tag = meta.get("smiles", {}).get(smile_id, {}).get("guest") if meta and SMILE_ID_RE.match(smile_id) else None
        path = box_dir(box_id) / f"{smile_id}.jpg"
        if (
            meta is None
            or not isinstance(tag, str)
            or not hmac.compare_digest(tag, guest_tag(box_id, email))
            or not path.exists()
        ):
            limit(request, "denied")
            raise HTTPException(404, "no such smile")
        limit(request, "mine")
        if not limiter.allow("account:" + email, "mine"):  # one session from many IPs
            raise HTTPException(429, "slow down")
        return meta, path

    @app.get("/me/smiles")
    def my_smiles(request: Request) -> dict[str, Any]:
        """The smiles this account took while signed in, in every box, newest first."""
        need_guests()
        email = signed_in(request)
        limit(request, "my_list")
        if not limiter.allow("account:" + email, "my_list"):  # one session from many IPs
            raise HTTPException(429, "slow down")
        found = []
        now = clock()
        # Lock-free like /me (meta.json is replaced atomically); expired boxes are left to the sweep.
        # ponytail: reads every meta.json (at most MAX_BOXES); an index by tag if that gets slow.
        for d in sorted(boxes_dir.iterdir()):
            try:
                meta = json.loads((d / "meta.json").read_text()) if BOX_ID_RE.match(d.name) else None
            except (FileNotFoundError, NotADirectoryError, json.JSONDecodeError):
                continue
            if not meta or not meta.get("smiles"):
                continue
            expired = now - meta["last_activity"] > EXPIRE_SECONDS or now - meta["created"] > MAX_AGE_SECONDS
            if expired and d.name not in permanent_boxes:
                continue
            tag = guest_tag(d.name, email)
            for smile_id, entry in meta["smiles"].items():
                if entry.get("guest") == tag and (d / f"{smile_id}.jpg").exists():
                    found.append({"box": d.name, **smile_info(meta, smile_id)})
        found.sort(key=lambda f: f["id"], reverse=True)
        tel.note({"smilebox.smiles": len(found)})
        return {"smiles": found}

    @app.get("/me/smiles/{box_id}/{smile_id}")
    def my_smile_image(box_id: str, smile_id: str, request: Request) -> Response:
        need_guests()
        with lock:
            _, path = own_smile(request, box_id, smile_id)
            data = path.read_bytes()
        return Response(
            data, media_type="image/jpeg", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        )

    @app.delete("/me/smiles/{box_id}/{smile_id}")
    def remove_my_smile(box_id: str, smile_id: str, request: Request) -> dict[str, str]:
        """Take back a smile this account took, any time, with no box key."""
        need_guests()
        with lock:
            meta, _ = own_smile(request, box_id, smile_id)
            remove_smile(box_id, meta, smile_id)
            # No last_activity bump: someone without a key mustn't be able to keep a box alive.
            write_meta(box_id, meta)
            on_write()
        return {"deleted": smile_id}

    @app.delete("/auth/session")
    def sign_out(request: Request) -> dict[str, bool]:
        token = request.headers.get(SESSION_HEADER, "")
        with lock:
            if token and sessions.pop(_hash(token), None) is not None:
                save_sessions()
        return {"signed_out": True}

    # ---- performance telemetry ----

    @app.get("/telemetry/spans")
    def telemetry_spans(request: Request, since: int = 0) -> JSONResponse:
        """The telemetry box's owner key only: the server's timing spans ingested after `since` (ns;
        0 for all kept), as an OTLP-JSON ExportTraceServiceRequest. X-Next-Since is the cursor for
        the next call. See telemetry.py for what a span may hold.

        Not an owner account: spans cover every box on the server, and an account's role is scoped to
        one box, so a co-owner of the shared Smilebox would see other boxes' traffic (security review
        2026-12-03, finding 1)."""
        if not telemetry_box:
            raise HTTPException(404, "Not Found")
        key = request.headers.get(KEY_HEADER, "")
        meta = read_meta(telemetry_box)
        if not key or meta is None or not _matches(key, meta["owner_hash"]):
            limit(request, "denied")
            raise HTTPException(403, "no such box, or wrong key")
        limit(request, "read")
        body, cursor = tel.export(max(0, since))
        return JSONResponse(body, headers={"X-Next-Since": str(cursor), "Cache-Control": "no-store"})

    @app.post("/telemetry/frames", status_code=204)
    async def telemetry_frames(request: Request) -> Response:
        """Anyone's page, once a visit: its camera's frame timing (a summary and a sample of frames),
        recorded as spans through telemetry.py's allow-list. No key: the data is anonymous and bounded,
        and rate-limited per IP and in all. The page sends it as text/plain so it needs no preflight."""
        limit(request, "frames")
        raw = await read_capped(request, MAX_FRAMES_BYTES)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError) as e:  # deep nesting fits in 4 KB
            raise HTTPException(400, "send JSON") from e
        visit = camera_visit(body) if isinstance(body, dict) else None
        if visit is None:
            raise HTTPException(400, "send a visit's frame timing")
        if not limiter.allow("*", "frames_all"):
            raise HTTPException(429, "slow down")
        tel.record_camera_visit(visit)
        return Response(status_code=204)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    # Span names and http.route may only be one of these templates (never a requested path).
    tel.routes = frozenset(getattr(r, "path", "") for r in app.routes) - {""} | {UNMATCHED}
    return app


def creator_emails_from_env() -> frozenset[str]:
    """SMILEBOX_CREATOR_EMAILS: comma-separated accounts that may make boxes (Igor's)."""
    return frozenset(e for e in os.environ.get("SMILEBOX_CREATOR_EMAILS", "").split(",") if e.strip())


def app_from_env() -> FastAPI:
    from geo import load_countries
    from neon_auth import NeonAuth

    return create_app(
        Path(os.environ.get("SMILEBOX_DATA", "./data")),
        creator_secret=os.environ.get("SMILEBOX_CREATOR_SECRET", ""),
        permanent_boxes=PERMANENT_BOXES,
        sign_in=NeonAuth(NEON_AUTH_URL, origin=API_URL),
        creator_emails=creator_emails_from_env(),
        country_of=load_countries(),
        guest_salt=os.environ.get("SMILEBOX_GUEST_SALT", ""),
        face_of=faces.load_faces(),
        telemetry_box=TELEMETRY_BOX,
    )
