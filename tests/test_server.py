import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import server

CREATOR = "test-creator-secret"
ORIGIN = "https://idvork.in"


def jpeg(color=(200, 120, 80), size=(64, 64), exif: bytes | None = None) -> bytes:
    out = io.BytesIO()
    kwargs = {"exif": exif} if exif else {}
    Image.new("RGB", size, color).save(out, "JPEG", **kwargs)
    return out.getvalue()


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def client(tmp_path, clock):
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR)
    return TestClient(app, headers={"Origin": ORIGIN})


def make_box(client):
    r = client.post("/boxes", headers={"X-Creator-Key": CREATOR})
    assert r.status_code == 201, r.text
    return r.json()


def k(key):
    return {"X-Box-Key": key}


def add(client, box, key, data=None):
    return client.post(
        f"/boxes/{box['box_id']}/smiles", content=data or jpeg(), headers={**k(key), "Content-Type": "image/jpeg"}
    )


# ---- creating boxes ----


def test_create_needs_creator_secret(client):
    assert client.post("/boxes").status_code == 403
    assert client.post("/boxes", headers={"X-Creator-Key": "wrong"}).status_code == 403
    box = make_box(client)
    assert len(box["box_id"]) == 16 and box["join_key"] != box["owner_key"]
    assert box["max_smiles"] == 100 and box["when_full"] == "reject"


def test_no_creator_secret_configured_means_nobody_creates(tmp_path):
    c = TestClient(server.create_app(tmp_path, creator_secret=""))
    assert c.post("/boxes", headers={"X-Creator-Key": ""}).status_code == 403


def test_secrets_are_stored_only_as_hashes(client, tmp_path):
    box = make_box(client)
    meta = (tmp_path / "boxes" / box["box_id"] / "meta.json").read_text()
    assert box["join_key"] not in meta and box["owner_key"] not in meta


# ---- members and owners ----


def test_member_adds_lists_and_fetches(client):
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


def test_owner_key_works_as_join_key(client):
    box = make_box(client)
    assert add(client, box, box["owner_key"]).status_code == 201
    listing = client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["owner_key"])).json()
    assert listing["role"] == "owner"


def test_bad_or_missing_key_is_403_and_unknown_box_looks_the_same(client):
    box = make_box(client)
    url = f"/boxes/{box['box_id']}/smiles"
    assert client.get(url).status_code == 403
    assert client.get(url, headers=k("nope")).status_code == 403
    assert client.get("/boxes/AAAAAAAAAAAAAAAA/smiles", headers=k(box["join_key"])).status_code == 403
    assert client.get("/boxes/../../etc/smiles", headers=k(box["join_key"])).status_code in (403, 404)


def test_member_cannot_delete_or_administer(client):
    box = make_box(client)
    sid = add(client, box, box["join_key"]).json()["id"]
    bid = box["box_id"]
    mk = k(box["join_key"])
    assert client.delete(f"/boxes/{bid}/smiles/{sid}", headers=mk).status_code == 403
    assert client.delete(f"/boxes/{bid}", headers=mk).status_code == 403
    assert client.patch(f"/boxes/{bid}", json={"max_smiles": 5}, headers=mk).status_code == 403
    assert client.post(f"/boxes/{bid}/join-key", headers=mk).status_code == 403


def test_owner_deletes_a_smile_then_the_box(client):
    box = make_box(client)
    bid = box["box_id"]
    sid = add(client, box, box["join_key"]).json()["id"]
    ok = k(box["owner_key"])
    assert client.delete(f"/boxes/{bid}/smiles/{sid}", headers=ok).status_code == 200
    assert client.get(f"/boxes/{bid}/smiles", headers=ok).json()["smiles"] == []
    assert client.delete(f"/boxes/{bid}/smiles/{sid}", headers=ok).status_code == 404
    assert client.delete(f"/boxes/{bid}", headers=ok).status_code == 200
    assert client.get(f"/boxes/{bid}/smiles", headers=ok).status_code == 403


def test_rotating_the_join_key_kills_the_old_link(client):
    box = make_box(client)
    bid = box["box_id"]
    new = client.post(f"/boxes/{bid}/join-key", headers=k(box["owner_key"])).json()["join_key"]
    assert new != box["join_key"]
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 403
    assert client.get(f"/boxes/{bid}/smiles", headers=k(new)).status_code == 200
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["owner_key"])).status_code == 200


# ---- uploads ----


def test_upload_rejects_non_jpeg_and_oversize(client):
    box = make_box(client)
    png = io.BytesIO()
    Image.new("RGB", (8, 8)).save(png, "PNG")
    assert add(client, box, box["join_key"], png.getvalue()).status_code == 415
    assert add(client, box, box["join_key"], b"\xff\xd8\xff" + b"junk").status_code == 415
    big = b"\xff\xd8\xff" + b"\0" * (server.MAX_BYTES + 10)
    assert add(client, box, box["join_key"], big).status_code == 413


def test_upload_strips_exif(client):
    box = make_box(client)
    exif = Image.Exif()
    exif[0x010F] = "SecretCameraMaker"
    r = add(client, box, box["join_key"], jpeg(exif=exif.tobytes()))
    sid = r.json()["id"]
    img = client.get(f"/boxes/{box['box_id']}/smiles/{sid}", headers=k(box["join_key"])).content
    assert b"SecretCameraMaker" not in img


def test_cap_rejects_by_default(client):
    box = make_box(client)
    bid = box["box_id"]
    assert client.patch(f"/boxes/{bid}", json={"max_smiles": 2}, headers=k(box["owner_key"])).status_code == 200
    assert add(client, box, box["join_key"]).status_code == 201
    assert add(client, box, box["join_key"]).status_code == 201
    r = add(client, box, box["join_key"])
    assert r.status_code == 409 and "full" in r.json()["error"]


def test_cap_can_drop_oldest(client, clock):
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


def test_settings_are_validated(client):
    box = make_box(client)
    url = f"/boxes/{box['box_id']}"
    ok = k(box["owner_key"])
    assert client.patch(url, json={"max_smiles": 0}, headers=ok).status_code == 400
    assert client.patch(url, json={"max_smiles": server.HARD_MAX_SMILES + 1}, headers=ok).status_code == 400
    assert client.patch(url, json={"max_smiles": "5"}, headers=ok).status_code == 400
    assert client.patch(url, json={"when_full": "explode"}, headers=ok).status_code == 400
    assert client.patch(url, json={"max_smiles": 500}, headers=ok).json()["max_smiles"] == 500


# ---- expiry, CORS, rate limits ----


def test_box_expires_after_30_idle_days(client, clock, tmp_path):
    box = make_box(client)
    bid = box["box_id"]
    clock.t += 29 * 86400
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 200  # bumps activity
    clock.t += 29 * 86400
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 200
    clock.t += 31 * 86400
    assert client.get(f"/boxes/{bid}/smiles", headers=k(box["join_key"])).status_code == 403
    assert not (tmp_path / "boxes" / bid).exists()


def test_sweep_deletes_expired_boxes(tmp_path, clock):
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
        ("https://c-5004.squeaker-teeth.ts.net:8611", True),
        ("https://evil.example", False),
        ("https://idvork.in.evil.example", False),
        ("http://127.0.0.1:4000", False),
    ],
)
def test_cors(client, origin, allowed):
    r = client.options(
        "/boxes/x/smiles",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-box-key",
        },
    )
    assert (r.headers.get("access-control-allow-origin") == origin) is allowed


def test_errors_still_carry_cors_headers(client):
    r = client.get("/boxes/AAAAAAAAAAAAAAAA/smiles", headers=k("x"))
    assert r.status_code == 403 and r.headers["access-control-allow-origin"] == ORIGIN


def test_rate_limit_per_ip(tmp_path):
    app = server.create_app(
        tmp_path, creator_secret=CREATOR, rate_limits={"create": (2, 60), "write": (5, 60), "read": (5, 60)}
    )
    h = {"X-Creator-Key": CREATOR}
    a = TestClient(app, client=("1.2.3.4", 1000))
    assert [a.post("/boxes", headers=h).status_code for _ in range(3)] == [201, 201, 429]
    # X-Forwarded-For is ignored (Modal strips it), so sending one doesn't buy a new bucket.
    assert a.post("/boxes", headers={**h, "X-Forwarded-For": "5.6.7.8"}).status_code == 429
    b = TestClient(app, client=("5.6.7.8", 1000))
    assert b.post("/boxes", headers=h).status_code == 201
