"""Face grouping: anonymous per-box person ids from face embeddings, the interleaved slideshow order,
embeddings that never leave the server and go with their smile, and the owner-only backfill.

Most tests use a fake embedder (fixed vectors picked by the test image's size, which survives the
server's re-encode). The last ones run the real YuNet + SFace models on generated sample faces
(tests/faces/, the page's own sample smiles from idvorkin/blob blog/smilebox; nobody real) and skip
when the model files aren't downloaded (`uv run python faces.py`).
"""

import io
import json
import math
import random
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageOps

import faces
import modal_app
import server
from tests.test_auth import HELPER, OWNER, FakeSignIn, sign_in
from tests.test_server import CREATOR, ORIGIN, Clock, jpeg, k, make_box

SALT = "test-guest-salt-" + "x" * 32
GUEST = "guest@example.com"
FIXTURES = Path(__file__).parent / "faces"
# The page sends the about-card version the device agreed to; 3 is the one that mentions grouping.
H = {"Origin": ORIGIN, "X-Consent": "3"}


def unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


def axis(i: int) -> list[float]:
    return [1.0 if j == i else 0.0 for j in range(faces.DIMS)]


def rand_vec(seed: int) -> list[float]:
    r = random.Random(seed)
    return unit([r.gauss(0, 1) for _ in range(faces.DIMS)])


def near(base: list[float], seed: int, amount: float = 0.25) -> list[float]:
    """Another photo of the same person: the base vector plus a little noise (cosine ~0.97)."""
    r = random.Random(seed)
    return unit([b + amount * r.gauss(0, 1) / math.sqrt(faces.DIMS) * 4 for b in base])


IGOR, OTHER = rand_vec(1), rand_vec(2)
NO_FACE_WIDTH, BROKEN_WIDTH = 80, 88


class FakeFaces:
    """Width 64 is Igor, 72 the other person, 80 has no face, 88 makes the model fail. The height
    picks the noise, so each photo differs a little. `vectors` overrides by width."""

    def __init__(self) -> None:
        self.vectors: dict[int, list[float]] = {}
        self.calls = 0

    def __call__(self, data: bytes) -> list[float] | None:
        self.calls += 1
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
        if w in self.vectors:
            return self.vectors[w]
        if w == NO_FACE_WIDTH:
            return None
        if w == BROKEN_WIDTH:
            raise RuntimeError("model fell over")
        return near({64: IGOR, 72: OTHER}[w], seed=h)


def face_jpeg(width: int, height: int = 64) -> bytes:
    return jpeg(size=(width, height))


@pytest.fixture
def fake_faces() -> FakeFaces:
    return FakeFaces()


@pytest.fixture
def fc(tmp_path: Path, clock: Clock, fake: FakeSignIn, fake_faces: FakeFaces) -> TestClient:
    app = server.create_app(
        tmp_path,
        clock=clock,
        creator_secret=CREATOR,
        sign_in=fake,
        creator_emails=frozenset({OWNER}),
        guest_salt=SALT,
        face_of=fake_faces,
    )
    return TestClient(app, headers=H)


def upload(c: TestClient, box: dict[str, Any], data: bytes, headers: dict[str, str] | None = None) -> dict[str, Any]:
    h = headers if headers is not None else k(box["join_key"])
    r = c.post(f"/boxes/{box['box_id']}/smiles", content=data, headers={**h, "Content-Type": "image/jpeg"})
    assert r.status_code == 201, r.text
    return r.json()


def listing(c: TestClient, box: dict[str, Any], key: str) -> list[dict[str, Any]]:
    r = c.get(f"/boxes/{box['box_id']}/smiles", headers=k(key))
    assert r.status_code == 200, r.text
    return r.json()["smiles"]


def meta_of(tmp_path: Path, box: dict[str, Any]) -> dict[str, Any]:
    return json.loads((tmp_path / "boxes" / box["box_id"] / "meta.json").read_text())


def five_smiles(c: TestClient, box: dict[str, Any], clock: Clock) -> list[str]:
    """Igor, other, Igor, other, Igor (oldest first), as today's shared box. Returns ids oldest first."""
    ids = []
    for n, width in enumerate([64, 72, 64, 72, 64]):
        clock.t += 1
        ids.append(upload(c, box, face_jpeg(width, 64 + n))["id"])
    return ids


# ---- the grouping itself, with fixed vectors ----


def entry(vec: list[float] | None, person: str | None) -> dict[str, Any]:
    e: dict[str, Any] = {"face": faces.encode(vec) if vec is not None else None}
    if person:
        e["person"] = person
    return e


def test_embeddings_round_trip_and_bad_ones_are_refused() -> None:
    v = rand_vec(7)
    assert faces.decode(faces.encode(v)) == pytest.approx(v, abs=1e-6)
    with pytest.raises(ValueError):
        faces.encode(v[:-1])
    with pytest.raises(ValueError):
        faces.encode([math.nan] + v[1:])


def test_the_thresholds() -> None:
    assert faces.SAME_PERSON_COSINE == 0.363  # SFace's own, for one pair of good photos
    assert faces.GROUP_COSINE == 0.45  # what grouping uses (see faces.py for why)


def test_assign_person_matches_centroids_or_makes_a_new_id() -> None:
    assert faces.assign_person({}, IGOR) == "p1"
    entries = {"a": entry(IGOR, "p1")}
    assert faces.assign_person(entries, near(IGOR, 1)) == "p1"
    assert faces.assign_person(entries, OTHER) == "p2"  # random 128-d vectors: cosine ~0
    entries["b"] = entry(OTHER, "p2")
    entries["c"] = entry(None, None)  # no face: in no person's centroid
    assert faces.assign_person(entries, near(OTHER, 2)) == "p2"
    assert faces.assign_person(entries, rand_vec(3)) == "p3"


def test_the_best_centroid_wins() -> None:
    entries = {"a": entry(axis(0), "p1"), "b": entry(axis(1), "p2")}
    leaning = unit([0.4 if j == 0 else 0.9 if j == 1 else 0.0 for j in range(faces.DIMS)])
    assert faces.assign_person(entries, leaning) == "p2"


def test_a_centroid_is_recomputed_when_a_smile_goes() -> None:
    # p1 holds a smile along axis 0 and one along axis 1: its centroid sits between them, so a new
    # axis-1 face (cosine 0.71) joins p1. With the axis-1 smile gone the centroid is axis 0 alone
    # (cosine 0), so the same face is someone new.
    entries = {"a": entry(axis(0), "p1"), "b": entry(axis(1), "p1")}
    assert faces.assign_person(entries, axis(1)) == "p1"
    del entries["b"]
    assert faces.assign_person(entries, axis(1)) == "p2"


def test_interleave() -> None:
    # Newest first: Igor (a1), other (b1), Igor, other, Igor -> people alternate.
    people = {"a1": "p1", "b1": "p2", "a2": "p1", "b2": "p2", "a3": "p1"}
    entries = {i: {"person": p} for i, p in people.items()}
    assert faces.interleave(["a1", "b1", "a2", "b2", "a3"], entries) == ["a1", "b1", "a2", "b2", "a3"]
    # Largest group first, newest first within each group, no-face smiles as one group of their own.
    newest_first = ["n1", "b1", "a1", "a2", "n2", "a3", "b2", "c1"]
    entries = {
        "a1": {"person": "p1"},
        "a2": {"person": "p1"},
        "a3": {"person": "p1"},
        "b1": {"person": "p2"},
        "b2": {"person": "p2"},
        "c1": {"person": "p3"},
        "n1": {"face": None},  # looked, no face
        # n2: never looked at (no entry): also in the no-face group
    }
    assert faces.interleave(newest_first, entries) == ["a1", "n1", "b1", "c1", "a2", "n2", "b2", "a3"]
    # Equal sizes: the group with the newer newest smile goes first.
    assert faces.interleave(
        ["b1", "a1", "b2", "a2"],
        {"a1": {"person": "p1"}, "a2": {"person": "p1"}, "b1": {"person": "p2"}, "b2": {"person": "p2"}},
    ) == ["b1", "a1", "b2", "a2"]
    assert faces.interleave([], {}) == []
    assert faces.interleave(["x", "y"], {}) == ["x", "y"]  # nothing grouped: newest first, as before


# ---- through the server ----


def test_uploads_get_person_ids_and_the_list_mixes_people(fc: TestClient, clock: Clock, tmp_path: Path) -> None:
    box = make_box(fc)
    oldest_first = five_smiles(fc, box, clock)
    meta = meta_of(tmp_path, box)
    people = [meta["smiles"][i]["person"] for i in oldest_first]
    assert people == ["p1", "p2", "p1", "p2", "p1"]
    owner_view = listing(fc, box, box["owner_key"])
    assert [s["person"] for s in owner_view] == ["p1", "p2", "p1", "p2", "p1"]  # interleaved
    assert [s["id"] for s in owner_view] == [oldest_first[i] for i in (4, 3, 2, 1, 0)]  # newest first within
    # Members get the same order, but no person ids.
    member_view = listing(fc, box, box["join_key"])
    assert [s["id"] for s in member_view] == [s["id"] for s in owner_view]
    assert all(set(s) <= {"id", "created", "country"} for s in member_view)


def test_interleave_beats_newest_first(fc: TestClient, clock: Clock) -> None:
    box = make_box(fc)
    ids = []
    for width in [64, 64, 64, 72, 72]:  # Igor three times, then the other person twice
        clock.t += 1
        ids.append(upload(fc, box, face_jpeg(width, 64 + len(ids)))["id"])
    got = [s["id"] for s in listing(fc, box, box["join_key"])]
    # Igor's group is bigger, so it leads: Igor, other, Igor, other, Igor.
    assert got == [ids[2], ids[4], ids[1], ids[3], ids[0]]


def test_no_face_and_a_failed_model_never_fail_an_upload(fc: TestClient, clock: Clock, tmp_path: Path) -> None:
    box = make_box(fc)
    none = upload(fc, box, face_jpeg(NO_FACE_WIDTH))
    clock.t += 1
    broken = upload(fc, box, face_jpeg(BROKEN_WIDTH))
    smiles = meta_of(tmp_path, box).get("smiles", {})
    assert smiles[none["id"]] == {"face": None}  # looked: no face
    assert broken["id"] not in smiles  # not looked at: left for the backfill


def test_grouping_off_stores_nothing(tmp_path: Path, clock: Clock) -> None:
    c = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers=H)
    box = make_box(c)
    upload(c, box, face_jpeg(64))
    assert "smiles" not in meta_of(tmp_path, box)
    assert c.get("/health").json() == {"ok": True, "geo": False, "faces": False}


def test_health_says_whether_grouping_is_on(fc: TestClient) -> None:
    assert fc.get("/health").json() == {"ok": True, "geo": False, "faces": True}


def stored_embeddings(tmp_path: Path) -> list[str]:
    found = []
    for meta in (tmp_path / "boxes").glob("*/meta.json"):
        found += [e["face"] for e in json.loads(meta.read_text()).get("smiles", {}).values() if e.get("face")]
    return found


def test_every_way_a_smile_goes_takes_its_embedding(
    fc: TestClient, clock: Clock, tmp_path: Path, fake_faces: FakeFaces
) -> None:
    box = make_box(fc)
    ids = five_smiles(fc, box, clock)
    path = tmp_path / "boxes" / box["box_id"] / "meta.json"

    def gone(smile_id: str) -> None:
        text = path.read_text()
        assert smile_id not in text
        assert len(stored_embeddings(tmp_path)) == len(json.loads(text).get("smiles", {}))

    # The owner deletes one.
    assert fc.delete(f"/boxes/{box['box_id']}/smiles/{ids[0]}", headers=k(box["owner_key"])).status_code == 200
    gone(ids[0])
    # The uploader takes one back.
    clock.t += 1
    up = upload(fc, box, face_jpeg(72, 99))
    r = fc.delete(
        f"/boxes/{box['box_id']}/smiles/{up['id']}/undo",
        headers={**k(box["join_key"]), "X-Undo-Token": up["undo_token"]},
    )
    assert r.status_code == 200
    gone(up["id"])
    # A signed-in guest removes theirs from My smiles.
    g = sign_in(fc, GUEST)
    clock.t += 1
    mine = upload(fc, box, face_jpeg(64, 98), headers={**g, **k(box["join_key"])})
    assert fc.delete(f"/me/smiles/{box['box_id']}/{mine['id']}", headers=g).status_code == 200
    gone(mine["id"])
    # A full box letting the oldest go.
    assert (
        fc.patch(
            f"/boxes/{box['box_id']}", json={"max_smiles": 4, "when_full": "drop_oldest"}, headers=k(box["owner_key"])
        ).status_code
        == 200
    )
    clock.t += 1
    upload(fc, box, face_jpeg(72, 97))
    gone(ids[1])
    # Deleting the box takes the rest.
    assert stored_embeddings(tmp_path)
    assert fc.delete(f"/boxes/{box['box_id']}", headers=k(box["owner_key"])).status_code == 200
    assert stored_embeddings(tmp_path) == []


def test_a_person_with_no_smiles_left_has_no_centroid(
    fc: TestClient, clock: Clock, tmp_path: Path, fake_faces: FakeFaces
) -> None:
    # Through the server: p1 = an axis-0 face and an axis-1 face; delete the axis-1 one, and a new
    # axis-1 face is no longer close enough to p1's (recomputed) centroid.
    fake_faces.vectors = {100: axis(0), 101: axis(1), 102: axis(1)}
    box = make_box(fc)
    a = upload(fc, box, face_jpeg(100))["id"]
    clock.t += 1
    b = upload(fc, box, face_jpeg(101))["id"]
    meta = meta_of(tmp_path, box)
    assert meta["smiles"][a]["person"] == "p1" and meta["smiles"][b]["person"] == "p2"
    meta["smiles"][b]["person"] = "p1"  # make them one person, so p1's centroid sits between the axes
    (tmp_path / "boxes" / box["box_id"] / "meta.json").write_text(json.dumps(meta))
    clock.t += 1
    c = upload(fc, box, face_jpeg(102))["id"]
    assert meta_of(tmp_path, box)["smiles"][c]["person"] == "p1"
    for smile in (b, c):
        assert fc.delete(f"/boxes/{box['box_id']}/smiles/{smile}", headers=k(box["owner_key"])).status_code == 200
    clock.t += 1
    d = upload(fc, box, face_jpeg(102, 65))["id"]
    assert meta_of(tmp_path, box)["smiles"][d]["person"] == "p2"


def test_no_response_ever_carries_an_embedding(fc: TestClient, clock: Clock, tmp_path: Path) -> None:
    bodies: list[str] = []

    def keep(r: Any) -> Any:
        bodies.append(r.text)
        return r

    box = make_box(fc)
    g = sign_in(fc, GUEST)
    h = sign_in(fc, HELPER)
    keep(
        fc.patch(
            f"/boxes/{box['box_id']}/managers", json={"email": HELPER, "role": "manager"}, headers=k(box["owner_key"])
        )
    )
    for n, width in enumerate([64, 72, 64, BROKEN_WIDTH, NO_FACE_WIDTH]):
        clock.t += 1
        keep(
            fc.post(
                f"/boxes/{box['box_id']}/smiles",
                content=face_jpeg(width, 64 + n),
                headers={**g, **k(box["join_key"]), "Content-Type": "image/jpeg"},
            )
        )
    for headers in (k(box["join_key"]), k(box["owner_key"]), h):
        keep(fc.get(f"/boxes/{box['box_id']}/smiles", headers=headers))
    keep(fc.post(f"/boxes/{box['box_id']}/faces/backfill", headers=k(box["owner_key"])))
    keep(fc.get("/me", headers=h))
    keep(fc.get("/me/smiles", headers=g))
    keep(fc.get("/health"))
    keep(fc.patch(f"/boxes/{box['box_id']}", json={"max_smiles": 50}, headers=k(box["owner_key"])))
    embeddings = stored_embeddings(tmp_path)
    assert len(embeddings) == 3
    for body in bodies:
        assert '"face"' not in body
        for e in embeddings:
            assert e not in body and e[:24] not in body


def test_backfill_is_owner_only(fc: TestClient, clock: Clock) -> None:
    box = make_box(fc)
    url = f"/boxes/{box['box_id']}/faces/backfill"
    h = sign_in(fc, HELPER)
    g = sign_in(fc, GUEST)
    assert (
        fc.patch(
            f"/boxes/{box['box_id']}/managers", json={"email": HELPER, "role": "manager"}, headers=k(box["owner_key"])
        ).status_code
        == 200
    )
    assert fc.post(url).status_code == 403
    assert fc.post(url, headers=k(box["join_key"])).status_code == 403  # a member
    assert fc.post(url, headers=h).status_code == 403  # a co-manager
    assert fc.post(url, headers={**h, **k(box["join_key"])}).status_code == 403
    assert fc.post(url, headers=g).status_code == 403  # a signed-in guest
    assert fc.post(url, headers={"X-Creator-Key": CREATOR}).status_code == 403  # the creator key opens no box
    assert fc.post(url, headers=k(box["owner_key"])).status_code == 200
    o = sign_in(fc, OWNER)  # the creator account, but this box was made with the creator key
    assert fc.post(url, headers=o).status_code == 403  # so it isn't the owner until linked
    fc.patch(f"/boxes/{box['box_id']}/managers", json={"email": OWNER, "role": "owner"}, headers=k(box["owner_key"]))
    assert fc.post(url, headers=o).status_code == 200  # an owner account


def test_backfill_without_models_is_503(tmp_path: Path, clock: Clock) -> None:
    c = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers=H)
    box = make_box(c)
    assert c.post(f"/boxes/{box['box_id']}/faces/backfill", headers=k(box["owner_key"])).status_code == 503


def test_backfill_groups_old_smiles_oldest_first_in_batches(
    tmp_path: Path, clock: Clock, fake: FakeSignIn, fake_faces: FakeFaces, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Smiles taken before grouping: the server had no embedder.
    before = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers=H)
    box = make_box(before)
    ids = five_smiles(before, box, clock)
    clock.t += 1
    broken = upload(before, box, face_jpeg(BROKEN_WIDTH))["id"]
    # After the deploy.
    monkeypatch.setattr(server, "BACKFILL_BATCH", 4)
    after = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, face_of=fake_faces), headers=H)
    url = f"/boxes/{box['box_id']}/faces/backfill"
    assert [s["id"] for s in listing(after, box, box["join_key"])] == [broken, *reversed(ids)]  # not grouped yet
    first = after.post(url, headers=k(box["owner_key"])).json()
    assert first == {"grouped": 4, "failed": 0, "remaining": 2}
    second = after.post(url, headers=k(box["owner_key"])).json()
    assert second == {"grouped": 1, "failed": 1, "remaining": 1}  # the broken one stays to retry
    assert after.post(url, headers=k(box["owner_key"])).json() == {"grouped": 0, "failed": 1, "remaining": 1}
    meta = meta_of(tmp_path, box)
    assert [meta["smiles"][i]["person"] for i in ids] == ["p1", "p2", "p1", "p2", "p1"]  # p1 smiled first
    owner_view = listing(after, box, box["owner_key"])
    assert [s.get("person", "") for s in owner_view] == [
        "p1",
        "p2",
        "",
        "p1",
        "p2",
        "p1",
    ]  # the ungrouped one is a group of its own
    calls = fake_faces.calls
    after.post(url, headers=k(box["owner_key"]))
    assert fake_faces.calls == calls + 1  # done smiles aren't looked at again; only the broken one


def test_backfill_skips_smiles_deleted_while_it_ran(tmp_path: Path, clock: Clock) -> None:
    holder: dict[str, Callable[[], None]] = {}
    seen: list[bytes] = []

    def slow_faces(data: bytes) -> list[float] | None:
        seen.append(data)
        if len(seen) == 1:
            holder["delete"]()  # the owner deletes a smile while the backfill is embedding
        return IGOR

    before = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers=H)
    box = make_box(before)
    clock.t += 1
    a = upload(before, box, face_jpeg(64))["id"]
    clock.t += 1
    b = upload(before, box, face_jpeg(64, 65))["id"]
    after = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, face_of=slow_faces), headers=H)
    holder["delete"] = lambda: after.delete(
        f"/boxes/{box['box_id']}/smiles/{b}", headers=k(box["owner_key"])
    ).raise_for_status()
    r = after.post(f"/boxes/{box['box_id']}/faces/backfill", headers=k(box["owner_key"])).json()
    assert r == {"grouped": 1, "failed": 0, "remaining": 0}
    smiles = meta_of(tmp_path, box)["smiles"]
    assert set(smiles) == {a}


def test_modal_image_carries_the_faces_module() -> None:
    assert modal_app.FACES_LOCAL == Path(faces.__file__).resolve()


def test_missing_or_altered_models_turn_grouping_off(tmp_path: Path) -> None:
    assert faces.load_faces(tmp_path) is None
    for m in faces.MODELS:
        (tmp_path / m.name).write_bytes(b"not the model")
    assert faces.load_faces(tmp_path) is None


# ---- the real models, on generated sample faces ----

HAVE_MODELS = all((faces.MODEL_DIR / m.name).exists() for m in faces.MODELS)
real = pytest.mark.skipif(not HAVE_MODELS, reason="model files not downloaded: uv run python faces.py")


@pytest.fixture(scope="module")
def embedder() -> faces.FaceEmbedder:
    e = faces.load_faces()
    assert e is not None
    return e


def sample(name: str, transform: Callable[[Image.Image], Image.Image] = lambda im: im) -> bytes:
    with Image.open(FIXTURES / name) as im:
        out = io.BytesIO()
        transform(im.convert("RGB")).save(out, "JPEG", quality=85)
        return out.getvalue()


def reframe(im: Image.Image) -> Image.Image:
    """The same person, photographed again: mirrored, shifted, smaller and a bit darker."""
    w, h = im.size
    im = ImageOps.mirror(im).crop((30, 10, w - 10, h - 30)).resize((400, 400))
    return im.point(lambda p: int(p * 0.85))


@real
def test_the_downloaded_models_are_the_pinned_ones() -> None:
    for m in faces.MODELS:
        assert faces.sha256_of(faces.MODEL_DIR / m.name) == m.sha256
        assert (faces.MODEL_DIR / m.name).stat().st_size == m.size


@real
def test_real_models_tell_people_apart(embedder: faces.FaceEmbedder) -> None:
    a = embedder(sample("smile-02.jpg"))
    a2 = embedder(sample("smile-02.jpg", reframe))
    b = embedder(sample("smile-07.jpg"))
    c = embedder(sample("smile-10.jpg"))
    assert a is not None and a2 is not None and b is not None and c is not None
    assert len(a) == faces.DIMS
    assert faces.cosine(a, a2) >= faces.SAME_PERSON_COSINE
    for x, y in [(a, b), (a, c), (b, c), (a2, b)]:
        assert faces.cosine(x, y) < faces.SAME_PERSON_COSINE
    assert embedder(jpeg(size=(480, 480))) is None  # a flat colour: no face


@real
def test_real_models_through_the_server(tmp_path: Path, clock: Clock, embedder: faces.FaceEmbedder) -> None:
    c = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, face_of=embedder), headers=H)
    box = make_box(c)
    shots = [
        sample("smile-02.jpg"),
        sample("smile-07.jpg"),
        sample("smile-02.jpg", reframe),
        sample("smile-07.jpg", reframe),
        sample("smile-02.jpg", lambda im: im.rotate(8).resize((360, 360))),
    ]
    ids = []
    for s in shots:
        clock.t += 1
        ids.append(upload(c, box, s)["id"])
    meta = meta_of(tmp_path, box)
    assert [meta["smiles"][i]["person"] for i in ids] == ["p1", "p2", "p1", "p2", "p1"]
    assert [s["person"] for s in listing(c, box, box["owner_key"])] == ["p1", "p2", "p1", "p2", "p1"]


# ---- security review 2026-12-02 ----


@pytest.mark.parametrize("consent", ["", "1", "2", "abc", "-3", "9999999"])
def test_no_grouping_without_the_face_wording(
    fc: TestClient, tmp_path: Path, consent: str, fake_faces: FakeFaces
) -> None:
    # An older tab, another client, or a device that agreed only to older words: never embedded,
    # and the backfill leaves it alone too (finding 3).
    box = make_box(fc)
    up = upload(fc, box, face_jpeg(64), headers={**k(box["join_key"]), "X-Consent": consent})
    assert fake_faces.calls == 0
    assert meta_of(tmp_path, box)["smiles"][up["id"]] == {"face": None, "face_skipped": "consent"}
    r = fc.post(f"/boxes/{box['box_id']}/faces/backfill", headers=k(box["owner_key"])).json()
    assert r == {"grouped": 0, "failed": 0, "remaining": 0} and fake_faces.calls == 0


def test_a_bad_embedding_never_fails_an_upload(fc: TestClient, tmp_path: Path, fake_faces: FakeFaces) -> None:
    # NaN or a wrong length from the model: the upload still works, with an undo token, and the
    # smile stays ungrouped (finding 1).
    fake_faces.vectors = {100: [math.nan] * faces.DIMS, 101: [0.5] * 3}
    box = make_box(fc)
    for width in (100, 101):
        up = upload(fc, box, face_jpeg(width))
        assert up["undo_token"]
        assert up["id"] not in meta_of(tmp_path, box).get("smiles", {})


def test_a_corrupt_stored_embedding_is_ignored(fc: TestClient, clock: Clock, tmp_path: Path) -> None:
    box = make_box(fc)
    a = upload(fc, box, face_jpeg(64))["id"]
    meta = meta_of(tmp_path, box)
    meta["smiles"][a]["face"] = "not base64!"
    (tmp_path / "boxes" / box["box_id"] / "meta.json").write_text(json.dumps(meta))
    clock.t += 1
    b = upload(fc, box, face_jpeg(64, 70))["id"]
    assert meta_of(tmp_path, box)["smiles"][b]["person"] == "p2"  # p1's only embedding was unreadable


def test_entries_whose_image_is_gone_are_dropped_on_the_next_write(
    fc: TestClient, clock: Clock, tmp_path: Path
) -> None:
    # A crash between deleting an image and writing meta.json must not leave its embedding for good.
    box = make_box(fc)
    a = upload(fc, box, face_jpeg(64))["id"]
    (tmp_path / "boxes" / box["box_id"] / f"{a}.jpg").unlink()
    assert a in meta_of(tmp_path, box)["smiles"]
    clock.t += 1
    upload(fc, box, face_jpeg(72))
    assert a not in meta_of(tmp_path, box)["smiles"]
    assert len(stored_embeddings(tmp_path)) == 1


def test_the_backfill_gives_up_on_a_smile_that_keeps_failing(
    tmp_path: Path, clock: Clock, fake_faces: FakeFaces
) -> None:
    # Finding 4: a broken image can't stall the backfill for the smiles after it.
    before = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers=H)
    box = make_box(before)
    broken = upload(before, box, face_jpeg(BROKEN_WIDTH))["id"]
    clock.t += 1
    upload(before, box, face_jpeg(64))
    after = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, face_of=fake_faces), headers=H)
    url = f"/boxes/{box['box_id']}/faces/backfill"
    got = [after.post(url, headers=k(box["owner_key"])).json() for _ in range(4)]
    assert got[0] == {"grouped": 1, "failed": 1, "remaining": 1}
    assert got[1] == {"grouped": 0, "failed": 1, "remaining": 1}
    assert got[2] == {"grouped": 0, "failed": 1, "remaining": 0}
    assert got[3] == {"grouped": 0, "failed": 0, "remaining": 0}
    assert meta_of(tmp_path, box)["smiles"][broken] == {"face_tries": 3}


# ---- regression: two people merged in the shared box (2026-12-02) ----
# Measured on the five real smiles (never committed): small selfies of two different men scored
# 0.30 to 0.39 against each other, above SFace's 0.363, while one man's three scored 0.55 to 0.68
# with each other and the other man's two 0.96. Grouping in upload order (the other man twice, then
# Igor three times) put all five in p1. These synthetic vectors have the same geometry.


def geometry(seed: int) -> tuple[list[list[float]], list[list[float]]]:
    """(three photos of one person, two of another): cross cosine ~0.38, within ~0.6 and ~0.95."""
    shared, a, b = 0.62, math.sqrt(0.6 - 0.62**2), math.sqrt(0.955 - 0.62**2)

    def vec(person_axis: int, weight: float, noise_axis: int) -> list[float]:
        v = [0.0] * faces.DIMS
        v[0], v[person_axis] = shared, weight
        v[noise_axis] = math.sqrt(1 - shared**2 - weight**2)
        return v

    first = [vec(1, a, 10 + seed + n) for n in range(3)]
    second = [vec(2, b, 40 + seed + n) for n in range(2)]
    return first, second


def test_the_regression_geometry_is_what_broke() -> None:
    first, second = geometry(0)
    cross = [faces.cosine(x, y) for x in first for y in second]
    assert all(0.36 < c < 0.40 for c in cross)  # above SFace's 0.363: what merged them
    assert max(cross) > faces.SAME_PERSON_COSINE
    assert all(0.55 < faces.cosine(x, y) < 0.65 for x, y in [(first[0], first[1]), (first[0], first[2])])
    assert faces.cosine(second[0], second[1]) > 0.9


def test_two_people_whose_selfies_look_alike_stay_apart(
    fc: TestClient, clock: Clock, tmp_path: Path, fake_faces: FakeFaces
) -> None:
    first, second = geometry(0)
    # Upload order as in the shared box: the second person twice, then the first three times.
    fake_faces.vectors = {100: second[0], 101: second[1], 102: first[0], 103: first[1], 104: first[2]}
    box = make_box(fc)
    ids = []
    for width in range(100, 105):
        clock.t += 1
        ids.append(upload(fc, box, face_jpeg(width))["id"])
    meta = meta_of(tmp_path, box)
    assert [meta["smiles"][i]["person"] for i in ids] == ["p1", "p1", "p2", "p2", "p2"]
    assert [s["person"] for s in listing(fc, box, box["owner_key"])] == ["p2", "p1", "p2", "p1", "p2"]


def test_regroup_is_order_independent() -> None:
    first, second = geometry(3)
    vecs = {"a1": first[0], "b1": second[0], "a2": first[1], "b2": second[1], "a3": first[2]}
    entries: dict[str, dict[str, Any]] = {i: {"face": faces.encode(v), "person": "p1"} for i, v in vecs.items()}
    entries["n"] = {"face": None}
    got = faces.regroup(["a1", "b1", "a2", "n", "b2", "a3"], entries)
    assert got == {"a1": "p1", "b1": "p2", "a2": "p1", "b2": "p2", "a3": "p1"}
    backwards = faces.regroup(["a3", "b2", "a2", "b1", "a1"], entries)
    assert backwards == {"a3": "p1", "b2": "p2", "a2": "p1", "b1": "p2", "a1": "p1"}  # same split
    assert faces.regroup([], {}) == {}


def test_regroup_fixes_a_box_grouped_under_the_old_rule(
    fc: TestClient, clock: Clock, tmp_path: Path, fake_faces: FakeFaces
) -> None:
    first, second = geometry(0)
    fake_faces.vectors = {100: second[0], 101: second[1], 102: first[0], 103: first[1], 104: first[2]}
    box = make_box(fc)
    ids = []
    for width in range(100, 105):
        clock.t += 1
        ids.append(upload(fc, box, face_jpeg(width))["id"])
    # As deployed: everyone in p1.
    path = tmp_path / "boxes" / box["box_id"] / "meta.json"
    meta = json.loads(path.read_text())
    for i in ids:
        meta["smiles"][i]["person"] = "p1"
    path.write_text(json.dumps(meta))
    url = f"/boxes/{box['box_id']}/faces/backfill?regroup=1"
    h = sign_in(fc, HELPER)
    fc.patch(f"/boxes/{box['box_id']}/managers", json={"email": HELPER, "role": "manager"}, headers=k(box["owner_key"]))
    assert fc.post(url, headers=k(box["join_key"])).status_code == 403
    assert fc.post(url, headers=h).status_code == 403
    calls = fake_faces.calls
    r = fc.post(url, headers=k(box["owner_key"])).json()
    assert r == {"grouped": 0, "failed": 0, "remaining": 0, "regrouped": 3}
    assert fake_faces.calls == calls  # from the stored embeddings: no image looked at again
    meta = meta_of(tmp_path, box)
    assert [meta["smiles"][i]["person"] for i in ids] == ["p1", "p1", "p2", "p2", "p2"]
    assert [s["person"] for s in listing(fc, box, box["owner_key"])] == ["p2", "p1", "p2", "p1", "p2"]
    assert fc.post(url, headers=k(box["owner_key"])).json()["regrouped"] == 0  # idempotent
    # Without the flag, the answer is as before.
    plain = fc.post(f"/boxes/{box['box_id']}/faces/backfill", headers=k(box["owner_key"])).json()
    assert plain == {"grouped": 0, "failed": 0, "remaining": 0}
