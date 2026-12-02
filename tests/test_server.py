import io
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from PIL import Image

import server

CREATOR = "test-creator-secret"
ORIGIN = "https://idvork.in"


def jpeg(
    color: tuple[int, int, int] = (200, 120, 80), size: tuple[int, int] = (64, 64), exif: bytes | None = None
) -> bytes:
    out = io.BytesIO()
    kwargs = {"exif": exif} if exif else {}
    Image.new("RGB", size, color).save(out, "JPEG", **kwargs)
    return out.getvalue()


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(tmp_path: Path, clock: Clock) -> TestClient:
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR)
    return TestClient(app, headers={"Origin": ORIGIN})


def make_box(client: TestClient) -> dict[str, Any]:
    r = client.post("/boxes", headers={"X-Creator-Key": CREATOR})
    assert r.status_code == 201, r.text
    return r.json()


def k(key: str) -> dict[str, str]:
    return {"X-Box-Key": key}


def add(client: TestClient, box: dict[str, Any], key: str, data: bytes | None = None) -> Response:
    return client.post(
        f"/boxes/{box['box_id']}/smiles", content=data or jpeg(), headers={**k(key), "Content-Type": "image/jpeg"}
    )


# ---- creating boxes ----


def test_create_needs_creator_secret(client: TestClient) -> None:
    assert client.post("/boxes").status_code == 403
    assert client.post("/boxes", headers={"X-Creator-Key": "wrong"}).status_code == 403
    box = make_box(client)
    assert len(box["box_id"]) == 16 and box["join_key"] != box["owner_key"]
    assert box["max_smiles"] == 100 and box["when_full"] == "reject"


def test_no_creator_secret_configured_means_nobody_creates(tmp_path: Path) -> None:
    c = TestClient(server.create_app(tmp_path, creator_secret=""))
    assert c.post("/boxes", headers={"X-Creator-Key": ""}).status_code == 403


def test_secrets_are_stored_only_as_hashes(client: TestClient, tmp_path: Path) -> None:
    box = make_box(client)
    meta = (tmp_path / "boxes" / box["box_id"] / "meta.json").read_text()
    assert box["join_key"] not in meta and box["owner_key"] not in meta


# ---- members and owners ----


def test_member_adds_lists_and_fetches(client: TestClient) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"])
    assert r.status_code == 201
    sid = r.json()["id"]
    listing = client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).json()
    assert listing["role"] == "member" and [s["id"] for s in listing["smiles"]] == [sid]
    img = client.get(f"/boxes/{box['box_id']}/smiles/{sid}", headers=k(box["join_key"]))
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert img.headers["x-content-type-options"] == "nosniff"
    assert Image.open(io.BytesIO(img.content)).format == "JPEG"


def test_owner_key_works_as_join_key(client: TestClient) -> None:
    box = make_box(client)
    assert add(client, box, box["owner_key"]).status_code == 201
    listing = client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["owner_key"])).json()
    assert listing["role"] == "owner"


def test_bad_or_missing_key_is_403_and_unknown_box_looks_the_same(client: TestClient) -> None:
    box = make_box(client)
    url = f"/boxes/{box['box_id']}/smiles"
    assert client.get(url).status_code == 403
    assert client.get(url, headers=k("nope")).status_code == 403
    assert client.get("/boxes/AAAAAAAAAAAAAAAA/smiles", headers=k(box["join_key"])).status_code == 403
    assert client.get("/boxes/../../etc/smiles", headers=k(box["join_key"])).status_code in (403, 404)


def test_member_cannot_delete_or_administer(client: TestClient) -> None:
    box = make_box(client)
    sid = add(client, box, box["join_key"]).json()["id"]
    bid = box["box_id"]
    mk = k(box["join_key"])
    assert client.delete(f"/boxes/{bid}/smiles/{sid}", headers=mk).status_code == 403
    assert client.delete(f"/boxes/{bid}", headers=mk).status_code == 403
    assert client.patch(f"/boxes/{bid}", json={"max_smiles": 5}, headers=mk).status_code == 403
    assert client.post(f"/boxes/{bid}/join-key", headers=mk).status_code == 403


def test_owner_deletes_a_smile_then_the_box(client: TestClient) -> None:
    box = make_box(client)
    bid = box["box_id"]
    sid = add(client, box, box["join_key"]).json()["id"]
    ok = k(box["owner_key"])
    assert client.delete(f"/boxes/{bid}/smiles/{sid}", headers=ok).status_code == 200
    assert client.get(f"/boxes/{bid}/smiles", headers=ok).json()["smiles"] == []
    assert client.delete(f"/boxes/{bid}/smiles/{sid}", headers=ok).status_code == 404
    assert client.delete(f"/boxes/{bid}", headers=ok).status_code == 200
    assert client.get(f"/boxes/{bid}/smiles", headers=ok).status_code == 403


def test_rotating_the_join_key_kills_the_old_link(client: TestClient) -> None:
    box = make_box(client)
    bid = box["box_id"]
    new = client.post(f"/boxes/{bid}/join-key", headers=k(box["owner_key"])).json()["join_key"]
    assert new != box["join_key"]
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 403
    assert client.get(f"/boxes/{bid}/smiles", headers=k(new)).status_code == 200
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["owner_key"])).status_code == 200


# ---- uploads ----


def test_upload_rejects_non_jpeg_and_oversize(client: TestClient) -> None:
    box = make_box(client)
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, "PNG")
    assert add(client, box, box["join_key"], png.getvalue()).status_code == 415
    assert add(client, box, box["join_key"], b"\xff\xd8\xff" + b"junk").status_code == 415
    big = b"\xff\xd8\xff" + b"\0" * (server.MAX_BYTES + 10)
    assert add(client, box, box["join_key"], big).status_code == 413


def test_upload_strips_exif(client: TestClient) -> None:
    box = make_box(client)
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"
    r = add(client, box, box["join_key"], jpeg(exif=exif.tobytes()))
    sid = r.json()["id"]
    img = client.get(f"/boxes/{box['box_id']}/smiles/{sid}", headers=k(box["join_key"])).content
    assert b"SecretCameraMaker" not in img


def test_cap_rejects_by_default(client: TestClient) -> None:
    box = make_box(client)
    bid = box["box_id"]
    assert client.patch(f"/boxes/{bid}", json={"max_smiles": 2}, headers=k(box["owner_key"])).status_code == 200
    assert add(client, box, box["join_key"]).status_code == 201
    assert add(client, box, box["join_key"]).status_code == 201
    r = add(client, box, box["join_key"])
    assert r.status_code == 409 and "full" in r.json()["error"]


def test_cap_can_drop_oldest(client: TestClient, clock: Clock) -> None:
    box = make_box(client)
    bid = box["box_id"]
    ok = k(box["owner_key"])
    client.patch(f"/boxes/{bid}", json={"max_smiles": 2, "when_full": "drop_oldest"}, headers=ok)
    ids = []
    for _ in range(3):
        clock.t += 1
        ids.append(add(client, box, box["join_key"]).json()["id"])
    listing = client.get(f"/boxes/{bid}/smiles", headers=ok).json()
    assert [s["id"] for s in listing["smiles"]] == [ids[2], ids[1]]
    assert listing["max_smiles"] == 2 and listing["when_full"] == "drop_oldest"


def test_settings_are_validated(client: TestClient) -> None:
    box = make_box(client)
    url = f"/boxes/{box['box_id']}"
    ok = k(box["owner_key"])
    assert client.patch(url, json={"max_smiles": 0}, headers=ok).status_code == 400
    assert client.patch(url, json={"max_smiles": server.HARD_MAX_SMILES + 1}, headers=ok).status_code == 400
    assert client.patch(url, json={"max_smiles": "5"}, headers=ok).status_code == 400
    assert client.patch(url, json={"when_full": "explode"}, headers=ok).status_code == 400
    assert client.patch(url, json={"max_smiles": 500}, headers=ok).json()["max_smiles"] == 500


# ---- expiry, CORS, rate limits ----


def test_box_expires_after_30_idle_days(client: TestClient, clock: Clock, tmp_path: Path) -> None:
    box = make_box(client)
    bid = box["box_id"]
    clock.t += 29 * 86400
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 200  # bumps activity
    clock.t += 29 * 86400
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 200
    clock.t += 31 * 86400
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 403
    assert not (tmp_path / "boxes" / bid).exists()


def test_permanent_box_never_expires(tmp_path: Path, clock: Clock) -> None:
    keep, other = (make_box(TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR))) for _ in "ab")
    # Rebuild the app over the same data with one box marked permanent, as a deploy would.
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, permanent_boxes=frozenset({keep["box_id"]}))
    c = TestClient(app)
    clock.t += 400 * 86400  # past both the idle and the absolute limit
    assert app.state.sweep() == 1
    assert (tmp_path / "boxes" / keep["box_id"]).exists()
    assert not (tmp_path / "boxes" / other["box_id"]).exists()
    r = c.get(f"/boxes/{keep['box_id']}/smiles", headers=k(keep["join_key"]))
    assert r.status_code == 200 and r.json()["expires"] is None


def test_shared_box_is_permanent_in_production() -> None:
    assert "NtEquRJ9fJYt1MpW" in server.PERMANENT_BOXES


def test_sweep_deletes_expired_boxes(tmp_path: Path, clock: Clock) -> None:
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR)
    c = TestClient(app)
    keep, old = make_box(c), make_box(c)
    clock.t += 20 * 86400
    c.get(f"/boxes/{keep['box_id']}/smiles", headers=k(keep["join_key"]))
    clock.t += 15 * 86400
    assert app.state.sweep() == 1
    assert (tmp_path / "boxes" / keep["box_id"]).exists() and not (tmp_path / "boxes" / old["box_id"]).exists()


@pytest.mark.parametrize(
    "origin,allowed",
    [
        ("https://idvork.in", True),
        ("https://idvorkin-ai-tools.github.io", True),
        ("https://idvorkin-ai-tools.github.io.evil.example", False),
        ("https://evil.github.io", False),
        ("http://localhost:4000", True),
        ("http://localhost", True),
        ("https://c-5004.squeaker-teeth.ts.net:8611", False),
        ("https://evil.example", False),
        ("https://idvork.in.evil.example", False),
        ("http://127.0.0.1:4000", False),
    ],
)
def test_cors(client: TestClient, origin: str, allowed: bool) -> None:
    r = client.options(
        "/boxes/x/smiles",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-box-key",
        },
    )
    assert (r.headers.get("access-control-allow-origin") == origin) is allowed


def test_errors_still_carry_cors_headers(client: TestClient) -> None:
    r = client.get("/boxes/AAAAAAAAAAAAAAAA/smiles", headers=k("x"))
    assert r.status_code == 403 and r.headers["access-control-allow-origin"] == ORIGIN


def test_rate_limit_per_ip(tmp_path: Path) -> None:
    app = server.create_app(
        tmp_path,
        creator_secret=CREATOR,
        rate_limits={"create": (2, 60), "write": (5, 60), "read": (5, 60), "denied": (5, 60)},
    )
    h = {"X-Creator-Key": CREATOR}
    a = TestClient(app, client=("1.2.3.4", 1000))
    assert [a.post("/boxes", headers=h).status_code for _ in range(3)] == [201, 201, 429]
    # X-Forwarded-For is ignored (Modal strips it), so sending one doesn't buy a new bucket.
    assert a.post("/boxes", headers={**h, "X-Forwarded-For": "5.6.7.8"}).status_code == 429
    b = TestClient(app, client=("5.6.7.8", 1000))
    assert b.post("/boxes", headers=h).status_code == 201


# ---- hardening from the 2026-12-01 security review ----


def jpeg_bytes(**save_kwargs: Any) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 200, 30)).save(out, "JPEG", **save_kwargs)
    return out.getvalue()


def test_patch_checks_the_key_before_reading_the_body(client: TestClient) -> None:
    box = make_box(client)
    url = f"/boxes/{box['box_id']}"
    # No key: refused as 403 even though the body is far over the JSON cap, so it was never read.
    assert client.patch(url, content=b"{" + b" " * 50_000 + b"}").status_code == 403
    # The owner's oversized body is refused by size.
    big = b'{"max_smiles": 5' + b" " * 2000 + b"}"
    assert client.patch(url, content=big, headers=k(box["owner_key"])).status_code == 413


def test_declared_oversized_bodies_are_refused_unread(client: TestClient) -> None:
    box = make_box(client)
    for method, url in [("PATCH", f"/boxes/{box['box_id']}"), ("POST", f"/boxes/{box['box_id']}/smiles")]:
        r = client.request(method, url, headers={**k(box["owner_key"]), "Content-Length": str(10**9)}, content=b"x")
        assert r.status_code == 413


def test_upload_without_a_key_is_403_before_the_body_counts(client: TestClient) -> None:
    box = make_box(client)
    r = client.post(f"/boxes/{box['box_id']}/smiles", content=b"\xff\xd8\xff" + b"\0" * (server.MAX_BYTES + 10))
    assert r.status_code == 403


def test_full_box_refuses_before_decoding(client: TestClient) -> None:
    box = make_box(client)
    client.patch(f"/boxes/{box['box_id']}", json={"max_smiles": 1}, headers=k(box["owner_key"]))
    assert add(client, box, box["join_key"]).status_code == 201
    # Not even a JPEG: a full box answers 409 without looking at it.
    assert add(client, box, box["join_key"], b"not a jpeg").status_code == 409


def test_many_scan_jpegs_are_refused_but_normal_progressive_is_fine(client: TestClient) -> None:
    box = make_box(client)
    assert add(client, box, box["join_key"], jpeg_bytes(progressive=True)).status_code == 201
    many_scans = jpeg_bytes().replace(b"\xff\xd9", b"\xff\xda" * 20 + b"\xff\xd9")
    assert add(client, box, box["join_key"], many_scans).status_code == 415


def test_large_images_are_refused(client: TestClient) -> None:
    box = make_box(client)
    big = io.BytesIO()
    Image.new("RGB", (server.MAX_SIDE + 1, 8)).save(big, "JPEG")
    assert add(client, box, box["join_key"], big.getvalue()).status_code == 413


def test_jpeg_comments_are_stripped(client: TestClient) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"], jpeg_bytes(comment=b"Alice Smith 555-0100"))
    img = client.get(f"/boxes/{box['box_id']}/smiles/{r.json()['id']}", headers=k(box["join_key"]))
    assert b"Alice Smith" not in img.content and b"\xff\xfe" not in img.content
    assert img.headers["cache-control"] == "no-store"


def test_box_expires_90_days_after_creation_however_busy(client: TestClient, clock: Clock) -> None:
    box = make_box(client)
    for _ in range(9):
        clock.t += 10 * 86400
        assert client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).status_code == 200
    clock.t += 1 * 86400
    assert client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).status_code == 403


def test_strangers_cannot_use_up_guests_write_budget(tmp_path: Path) -> None:
    limits = {"create": (5, 60), "write": (3, 60), "read": (50, 60), "denied": (3, 60)}
    app = server.create_app(tmp_path, creator_secret=CREATOR, rate_limits=limits)
    c = TestClient(app, client=("10.0.0.1", 1000))  # everyone on one party Wi-Fi
    box = c.post("/boxes", headers={"X-Creator-Key": CREATOR}).json()
    junk = [c.delete(f"/boxes/{box['box_id']}", headers=k("junk")).status_code for _ in range(5)]
    assert junk == [403, 403, 403, 429, 429]
    assert add(c, box, box["join_key"]).status_code == 201


def test_health_sweeps_expired_boxes(tmp_path: Path, clock: Clock) -> None:
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR)
    c = TestClient(app)
    box = make_box(c)
    clock.t += 31 * 86400
    assert c.get("/health").status_code == 200
    assert not (tmp_path / "boxes" / box["box_id"]).exists()


# ---- "Remove my smile": the uploader's undo, offered for 10 s, good for an hour ----


def undo(client: TestClient, box: dict[str, Any], key: str, smile_id: str, token: str) -> Response:
    return client.delete(f"/boxes/{box['box_id']}/smiles/{smile_id}/undo", headers={**k(key), "X-Undo-Token": token})


def listed(client: TestClient, box: dict[str, Any]) -> list[str]:
    return [s["id"] for s in client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["owner_key"])).json()["smiles"]]


def test_undo_inside_the_window(client: TestClient, clock: Clock) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"]).json()
    assert r["undo_seconds"] == 10 and r["undo_window_seconds"] == 3600 and r["undo_token"]
    clock.t += 9
    assert undo(client, box, box["join_key"], r["id"], r["undo_token"]).status_code == 200
    assert listed(client, box) == []


def test_undo_works_later_in_the_visit(client: TestClient, clock: Clock) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"]).json()
    clock.t += 20 * 60  # long past the 10 s prompt, still this visit
    assert undo(client, box, box["join_key"], r["id"], r["undo_token"]).status_code == 200
    assert listed(client, box) == []


def test_undo_has_a_little_grace_then_closes(client: TestClient, clock: Clock) -> None:
    box = make_box(client)
    a = add(client, box, box["join_key"]).json()
    clock.t += 3600 + 4  # inside the grace for network lag
    assert undo(client, box, box["join_key"], a["id"], a["undo_token"]).status_code == 200
    b = add(client, box, box["join_key"]).json()
    clock.t += 3600 + 6
    assert undo(client, box, box["join_key"], b["id"], b["undo_token"]).status_code == 403
    assert listed(client, box) == [b["id"]]


def test_a_late_undo_burns_the_token(client: TestClient, clock: Clock, tmp_path: Path) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"]).json()
    clock.t += 3600 + 6
    assert undo(client, box, box["join_key"], r["id"], r["undo_token"]).status_code == 403
    assert not (tmp_path / "boxes" / box["box_id"] / f"{r['id']}.undo").exists()
    clock.t -= 3600  # even if the clock went back, nothing is left to match
    assert undo(client, box, box["join_key"], r["id"], r["undo_token"]).status_code == 403
    assert listed(client, box) == [r["id"]]


def test_undo_with_a_wrong_or_missing_token_is_403(client: TestClient) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"]).json()
    assert undo(client, box, box["join_key"], r["id"], "nope").status_code == 403
    assert undo(client, box, box["join_key"], r["id"], "").status_code == 403
    assert listed(client, box) == [r["id"]]


def test_one_guests_token_cannot_remove_another_guests_smile(client: TestClient, clock: Clock) -> None:
    box = make_box(client)
    mine = add(client, box, box["join_key"]).json()
    clock.t += 0.01
    theirs = add(client, box, box["join_key"]).json()
    assert undo(client, box, box["join_key"], theirs["id"], mine["undo_token"]).status_code == 403
    assert sorted(listed(client, box)) == sorted([mine["id"], theirs["id"]])


def test_undo_token_is_single_use_and_needs_the_box_key(client: TestClient) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"]).json()
    assert undo(client, box, "wrong-key", r["id"], r["undo_token"]).status_code == 403
    assert undo(client, box, box["join_key"], r["id"], r["undo_token"]).status_code == 200
    assert undo(client, box, box["join_key"], r["id"], r["undo_token"]).status_code == 403


def test_undo_token_stored_only_as_a_hash(client: TestClient, tmp_path: Path) -> None:
    box = make_box(client)
    r = add(client, box, box["join_key"]).json()
    stored = (tmp_path / "boxes" / box["box_id"] / f"{r['id']}.undo").read_text()
    assert r["undo_token"] not in stored
