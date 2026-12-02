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
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from PIL import Image

MAX_BYTES = 200 * 1024
DEFAULT_MAX_SMILES = 100
HARD_MAX_SMILES = 500  # the owner picks a cap from 1 to this
WHEN_FULL = ("reject", "drop_oldest")
MAX_BOXES = 2000  # belt and braces: create already needs the creator secret
MAX_SIDE = 2000  # pixels; captures from the page are 480
EXPIRE_SECONDS = 30 * 24 * 3600
ACTIVITY_WRITE_EVERY = 3600  # bump last_activity on reads at most hourly, so reads rarely write

# The Smilebox site (GitHub Pages), idvork.in, any localhost port, and Igor's tailnet preview host on any port.
ALLOWED_ORIGINS = (
    r"https://idvorkin-ai-tools\.github\.io|https://idvork\.in|http://localhost(:\d+)?"
    r"|https://c-5004\.squeaker-teeth\.ts\.net(:\d+)?"
)

# (requests, window seconds) per client IP, per action.
RATE_LIMITS = {
    "create": (10, 3600),
    "write": (60, 60),
    "read": (600, 60),
}

BOX_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16}$")
SMILE_ID_RE = re.compile(r"^\d{13}-[0-9a-f]{6}$")
KEY_HEADER = "X-Box-Key"
CREATOR_HEADER = "X-Creator-Key"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _matches(secret: str, stored_hash: str) -> bool:
    return hmac.compare_digest(_hash(secret), stored_hash)


class RateLimiter:
    """Sliding-window counts per (ip, action). In memory: fine for one container."""

    def __init__(self, limits: dict[str, tuple[int, int]], clock: Callable[[], float] = time.monotonic):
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
            if len(self.hits) > 50_000:  # forget idle clients so memory stays bounded
                for k in [k for k, v in self.hits.items() if not v]:
                    del self.hits[k]
            return True


def client_ip(request: Request) -> str:
    # Modal's proxy strips any client-sent X-Forwarded-For and hands the app the real peer
    # address (checked live 2026-12-01), so request.client is the client and can't be spoofed.
    return request.client.host if request.client else "unknown"


def clean_jpeg(data: bytes) -> bytes:
    """Accept only a real JPEG, then re-encode it so EXIF/GPS and anything appended is dropped."""
    if not data.startswith(b"\xff\xd8\xff"):
        raise HTTPException(415, "JPEG only")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.format != "JPEG":
                raise HTTPException(415, "JPEG only")
            if max(probe.size) > MAX_SIDE:
                raise HTTPException(413, f"image larger than {MAX_SIDE}px")
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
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
) -> FastAPI:
    # Only someone holding the creator secret (Igor) can make boxes. No secret configured = nobody can.
    creator_hash = _hash(creator_secret) if creator_secret else ""
    boxes_dir = Path(root) / "boxes"
    boxes_dir.mkdir(parents=True, exist_ok=True)
    lock = threading.RLock()
    limiter = RateLimiter(rate_limits or RATE_LIMITS)

    app = FastAPI(title="smilebox", docs_url=None, redoc_url=None, openapi_url=None)

    # Added last = outermost, so 403/413/429 responses still carry CORS headers.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=[KEY_HEADER, CREATOR_HEADER, "Content-Type"],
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
        if clock() - meta["last_activity"] > EXPIRE_SECONDS:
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

    def authorize(request: Request, box_id: str, need_owner: bool) -> tuple[dict, str]:
        """Return (meta, role). Unknown box and wrong key both answer 403, so ids can't be probed."""
        key = request.headers.get(KEY_HEADER, "")
        meta = read_meta(box_id)
        if meta is None or not key:
            raise HTTPException(403, "no such box, or wrong key")
        if _matches(key, meta["owner_hash"]):
            return meta, "owner"
        if not need_owner and _matches(key, meta["join_hash"]):
            return meta, "member"
        raise HTTPException(403, "no such box, or wrong key")

    def touch(box_id: str, meta: dict, force: bool = False) -> None:
        now = clock()
        if force or now - meta["last_activity"] > ACTIVITY_WRITE_EVERY:
            meta["last_activity"] = now
            write_meta(box_id, meta)
            if not force:
                on_write()

    def smile_ids(box_id: str) -> list[str]:
        ids = [p.stem for p in box_dir(box_id).glob("*.jpg")]
        return sorted(ids, reverse=True)  # ids start with a ms timestamp: newest first

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.post("/boxes", status_code=201)
    def create_box(request: Request):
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
    def list_smiles(box_id: str, request: Request):
        limit(request, "read")
        with lock:
            meta, role = authorize(request, box_id, need_owner=False)
            touch(box_id, meta)
            ids = smile_ids(box_id)
        return {
            "role": role,
            "smiles": [{"id": i, "created": int(i[:13]) / 1000} for i in ids],
            **settings(meta),
            "expires": meta["last_activity"] + EXPIRE_SECONDS,
        }

    @app.post("/boxes/{box_id}/smiles", status_code=201)
    async def add_smile(box_id: str, request: Request):
        limit(request, "write")
        # Read at most MAX_BYTES + 1 from the stream: the cap is on bytes received, not on a header.
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise HTTPException(413, f"smiles must be at most {MAX_BYTES // 1024} KB")
        # Auth before decoding, so strangers can't make us run Pillow.
        with lock:
            authorize(request, box_id, need_owner=False)
        jpeg = clean_jpeg(bytes(data))
        with lock:
            meta, _ = authorize(request, box_id, need_owner=False)
            ids = smile_ids(box_id)
            cap = settings(meta)["max_smiles"]
            if len(ids) >= cap:
                # The owner picks: refuse (default, so no member can flush the box) or let the oldest go.
                if settings(meta)["when_full"] != "drop_oldest":
                    raise HTTPException(409, f"This box is full ({cap} smiles).")
                for old in ids[cap - 1 :]:
                    (box_dir(box_id) / f"{old}.jpg").unlink(missing_ok=True)
            smile_id = f"{int(clock() * 1000):013d}-{secrets.token_hex(3)}"
            (box_dir(box_id) / f"{smile_id}.jpg").write_bytes(jpeg)
            touch(box_id, meta, force=True)
            on_write()
        return {"id": smile_id, "created": int(smile_id[:13]) / 1000}

    @app.get("/boxes/{box_id}/smiles/{smile_id}")
    def get_smile(box_id: str, smile_id: str, request: Request):
        limit(request, "read")
        with lock:
            authorize(request, box_id, need_owner=False)
            path = box_dir(box_id) / f"{smile_id}.jpg"
            if not SMILE_ID_RE.match(smile_id) or not path.exists():
                raise HTTPException(404, "no such smile")
            data = path.read_bytes()
        return Response(
            data,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
        )

    @app.delete("/boxes/{box_id}/smiles/{smile_id}")
    def delete_smile(box_id: str, smile_id: str, request: Request):
        limit(request, "write")
        with lock:
            meta, _ = authorize(request, box_id, need_owner=True)
            path = box_dir(box_id) / f"{smile_id}.jpg"
            if not SMILE_ID_RE.match(smile_id) or not path.exists():
                raise HTTPException(404, "no such smile")
            path.unlink()
            touch(box_id, meta, force=True)
            on_write()
        return {"deleted": smile_id}

    @app.patch("/boxes/{box_id}")
    async def update_box(box_id: str, request: Request):
        limit(request, "write")
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(400, "send JSON") from e
        if not isinstance(body, dict):
            raise HTTPException(400, "send a JSON object")
        with lock:
            meta, _ = authorize(request, box_id, need_owner=True)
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
    def rotate_join_key(box_id: str, request: Request):
        """New join link; the old one stops working at once."""
        limit(request, "write")
        with lock:
            meta, _ = authorize(request, box_id, need_owner=True)
            join_key = secrets.token_urlsafe(24)
            meta["join_hash"] = _hash(join_key)
            touch(box_id, meta, force=True)
            on_write()
        return {"join_key": join_key}

    @app.delete("/boxes/{box_id}")
    def delete_box(box_id: str, request: Request):
        limit(request, "write")
        with lock:
            authorize(request, box_id, need_owner=True)
            delete_box_files(box_id)
        return {"deleted": box_id}

    def sweep() -> int:
        """Delete expired boxes. Returns how many went."""
        gone = 0
        with lock:
            for d in list(boxes_dir.iterdir()):
                if d.is_dir() and read_meta(d.name) is None:
                    shutil.rmtree(d, ignore_errors=True)
                    gone += 1
            if gone:
                on_write()
        return gone

    app.state.sweep = sweep

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    return app


def app_from_env() -> FastAPI:
    return create_app(
        Path(os.environ.get("SMILEBOX_DATA", "./data")),
        creator_secret=os.environ.get("SMILEBOX_CREATOR_SECRET", ""),
    )
