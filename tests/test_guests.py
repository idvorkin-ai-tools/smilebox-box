"""Optional guest sign-in: smiles taken signed in carry a per-box HMAC of the account (never the email),
and "My smiles" lists, shows and removes them from any device, with no box key and no time limit.
Guests get no box powers."""

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server
from tests.test_auth import HELPER, OWNER, FakeSignIn, sign_in
from tests.test_server import CREATOR, ORIGIN, Clock, add, jpeg, k, make_box

SALT = "test-guest-salt-" + "x" * 32
GUEST = "guest@example.com"
OTHER = "other@example.com"


@pytest.fixture
def gc(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> TestClient:
    app = server.create_app(
        tmp_path,
        clock=clock,
        creator_secret=CREATOR,
        sign_in=fake,
        creator_emails=frozenset({OWNER}),
        guest_salt=SALT,
        country_of=lambda ip: "FR",
    )
    return TestClient(app, headers={"Origin": ORIGIN})


def add_as(c: TestClient, box: dict[str, Any], session: dict[str, str] | None, key: str | None = None) -> Any:
    headers = {**(session or {}), **k(key or box["join_key"])}
    r = c.post(f"/boxes/{box['box_id']}/smiles", content=jpeg(), headers={**headers, "Content-Type": "image/jpeg"})
    assert r.status_code == 201, r.text
    return r.json()


def mine(c: TestClient, s: dict[str, str]) -> list[dict[str, Any]]:
    r = c.get("/me/smiles", headers=s)
    assert r.status_code == 200, r.text
    return r.json()["smiles"]


def test_signed_in_smiles_are_mine_across_boxes(gc: TestClient, clock: Clock, tmp_path: Path) -> None:
    a, b = make_box(gc), make_box(gc)
    g = sign_in(gc, GUEST)
    first = add_as(gc, a, g)
    clock.t += 1
    second = add_as(gc, b, g)
    clock.t += 1
    anon = add_as(gc, a, None)  # signed out: not anyone's
    assert first["mine"] and second["mine"] and not anon["mine"]
    listed = mine(gc, g)
    assert [(s["box"], s["id"], s["country"]) for s in listed] == [
        (b["box_id"], second["id"], "FR"),
        (a["box_id"], first["id"], "FR"),
    ]
    assert mine(gc, sign_in(gc, OTHER)) == []


def test_the_tag_is_never_the_email_never_returned_and_differs_per_box(gc: TestClient, tmp_path: Path) -> None:
    a, b = make_box(gc), make_box(gc)
    g = sign_in(gc, GUEST)
    responses = [json.dumps(add_as(gc, a, g)), json.dumps(add_as(gc, b, g))]
    responses += [gc.get(f"/boxes/{x['box_id']}/smiles", headers=k(x["join_key"])).text for x in (a, b)]
    responses.append(gc.get("/me/smiles", headers=g).text)
    tags = []
    for x in (a, b):
        meta = (tmp_path / "boxes" / x["box_id"] / "meta.json").read_text()
        assert GUEST not in meta and "guest@" not in meta
        (entry,) = json.loads(meta)["smiles"].values()
        tags.append(entry["guest"])
    assert tags[0] != tags[1]  # the same account can't be matched across boxes by its tags
    assert SALT not in "".join(p.read_text(errors="ignore") for p in tmp_path.rglob("*") if p.is_file())
    for text in responses:
        assert "guest" not in text and all(t not in text for t in tags)


def test_my_smile_image_and_remove_need_no_box_key_and_no_time_limit(gc: TestClient, clock: Clock) -> None:
    box = make_box(gc)
    g = sign_in(gc, GUEST)
    smile = add_as(gc, box, g)
    url = f"/me/smiles/{box['box_id']}/{smile['id']}"
    clock.t += 20 * 24 * 3600  # long after the visit's undo token died
    gc.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"]))  # keep the box alive
    g = sign_in(gc, GUEST)  # a new device (and the old session would have expired)
    r = gc.get(url, headers=g)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    assert gc.delete(url, headers=g).status_code == 200
    assert mine(gc, g) == []
    listed = gc.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).json()["smiles"]
    assert listed == []
    assert gc.delete(url, headers=g).status_code == 404  # gone


def test_someone_elses_smile_is_the_same_404_as_none(gc: TestClient) -> None:
    box = make_box(gc)
    g, other = sign_in(gc, GUEST), sign_in(gc, OTHER)
    smile = add_as(gc, box, g)
    anon = add_as(gc, box, None)
    bid = box["box_id"]
    for path in [
        f"/me/smiles/{bid}/{smile['id']}",  # not theirs
        f"/me/smiles/{bid}/{anon['id']}",  # nobody's
        f"/me/smiles/{bid}/1800000000000-abcdef",  # no such smile
        f"/me/smiles/AAAAAAAAAAAAAAAA/{smile['id']}",  # no such box
        f"/me/smiles/{bid}/meta",  # not an id
        f"/me/smiles/{bid}/{smile['id']}x",  # not an id either
    ]:
        for method in ("GET", "DELETE"):
            r = gc.request(method, path, headers=other)
            assert r.status_code == 404 and r.json() == {"error": "no such smile"}, (method, path)
    # A member's box key opens nothing here either.
    assert gc.delete(f"/me/smiles/{bid}/{smile['id']}", headers=k(box["owner_key"])).status_code == 401
    assert gc.get(f"/me/smiles/{bid}/{smile['id']}", headers=g).status_code == 200  # still there


def test_signed_out_gets_401(gc: TestClient) -> None:
    assert gc.get("/me/smiles").status_code == 401
    assert gc.get("/me/smiles", headers={"X-Session": "sbs_nope"}).status_code == 401
    assert gc.delete("/me/smiles/AAAAAAAAAAAAAAAA/1800000000000-abcdef").status_code == 401


def test_a_guest_session_opens_no_box(gc: TestClient) -> None:
    box = make_box(gc)
    g = sign_in(gc, GUEST)
    smile = add_as(gc, box, g)
    bid = box["box_id"]
    for method, path in [
        ("GET", f"/boxes/{bid}/smiles"),
        ("POST", f"/boxes/{bid}/smiles"),
        ("GET", f"/boxes/{bid}/smiles/{smile['id']}"),
        ("DELETE", f"/boxes/{bid}/smiles/{smile['id']}"),
        ("DELETE", f"/boxes/{bid}/smiles/{smile['id']}/undo"),
        ("PATCH", f"/boxes/{bid}"),
        ("POST", f"/boxes/{bid}/join-key"),
        ("DELETE", f"/boxes/{bid}"),
        ("PATCH", f"/boxes/{bid}/managers"),
    ]:
        assert gc.request(method, path, headers=g).status_code == 403, (method, path)
    # With the join key the guest is a member, and taking smiles doesn't make them more.
    assert gc.get(f"/boxes/{bid}/smiles", headers={**g, **k(box["join_key"])}).json()["role"] == "member"
    assert gc.get("/me", headers=g).json()["boxes"] == []


def test_a_co_manager_who_is_a_guest_elsewhere(gc: TestClient, clock: Clock) -> None:
    owner = sign_in(gc, OWNER)
    managed = gc.post("/boxes", headers=owner).json()
    elsewhere = make_box(gc)
    h = sign_in(gc, HELPER)
    before = add_as(gc, managed, h)  # taken as a plain guest, before being made co-manager
    gc.patch(f"/boxes/{managed['box_id']}/managers", headers=owner, json={"email": HELPER, "role": "manager"})
    clock.t += 1
    as_manager = add_as(gc, managed, h)  # their phone runs the box: not tagged (review finding 1)
    clock.t += 1
    in_elsewhere = add_as(gc, elsewhere, h)
    assert not as_manager["mine"] and in_elsewhere["mine"]
    assert {s["id"] for s in mine(gc, h)} == {before["id"], in_elsewhere["id"]}
    # The role comes only from `managers`; taking smiles elsewhere gives nothing there.
    assert gc.get(f"/boxes/{managed['box_id']}/smiles", headers=h).json()["role"] == "manager"
    assert gc.get(f"/boxes/{elsewhere['box_id']}/smiles", headers=h).status_code == 403
    # Removed as co-manager: cut off from this box entirely, including smiles tagged to them here;
    # their smiles in other boxes stay theirs.
    gc.patch(f"/boxes/{managed['box_id']}/managers", headers=owner, json={"email": HELPER, "role": None})
    assert gc.get(f"/boxes/{managed['box_id']}/smiles", headers=h).status_code == 403
    assert [s["id"] for s in mine(gc, h)] == [in_elsewhere["id"]]
    assert gc.get(f"/me/smiles/{managed['box_id']}/{before['id']}", headers=h).status_code == 404
    # The owner's own captures in their box aren't tagged either.
    assert not add_as(gc, managed, owner)["mine"]
    assert mine(gc, owner) == []


def test_removing_my_smile_doesnt_keep_the_box_alive(gc: TestClient, clock: Clock, tmp_path: Path) -> None:
    box = make_box(gc)
    g = sign_in(gc, GUEST)
    smile = add_as(gc, box, g)
    meta_path = tmp_path / "boxes" / box["box_id"] / "meta.json"
    before = json.loads(meta_path.read_text())["last_activity"]
    clock.t += 7200
    assert gc.delete(f"/me/smiles/{box['box_id']}/{smile['id']}", headers=g).status_code == 200
    assert json.loads(meta_path.read_text())["last_activity"] == before


def test_one_account_from_many_ips_is_still_limited(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> None:
    limits = {**server.RATE_LIMITS, "mine": (2, 60), "my_list": (2, 60)}
    app = server.create_app(
        tmp_path, clock=clock, creator_secret=CREATOR, sign_in=fake, guest_salt=SALT, rate_limits=limits
    )
    box_client = TestClient(app, headers={"Origin": ORIGIN})
    box = make_box(box_client)
    g = sign_in(box_client, GUEST)
    smile = add_as(box_client, box, g)
    url = f"/me/smiles/{box['box_id']}/{smile['id']}"
    codes = [
        TestClient(app, headers={"Origin": ORIGIN}, client=(f"203.0.113.{i}", 1)).get(url, headers=g).status_code
        for i in range(3)
    ]
    assert codes == [200, 200, 429]
    codes = [
        TestClient(app, headers={"Origin": ORIGIN}, client=(f"203.0.113.{i}", 1))
        .get("/me/smiles", headers=g)
        .status_code
        for i in range(10, 13)
    ]
    assert codes == [200, 200, 429]


def test_owner_moderation_and_box_deletion_still_win(gc: TestClient, clock: Clock) -> None:
    box = make_box(gc)
    g = sign_in(gc, GUEST)
    a = add_as(gc, box, g)
    clock.t += 1
    add_as(gc, box, g)
    assert gc.delete(f"/boxes/{box['box_id']}/smiles/{a['id']}", headers=k(box["owner_key"])).status_code == 200
    assert len(mine(gc, g)) == 1
    # A new join link doesn't cut a guest off from their own smile (documented in SECURITY.md).
    gc.post(f"/boxes/{box['box_id']}/join-key", headers=k(box["owner_key"]))
    assert len(mine(gc, g)) == 1
    assert gc.delete(f"/boxes/{box['box_id']}", headers=k(box["owner_key"])).status_code == 200
    assert mine(gc, g) == []


def test_expired_boxes_drop_out_of_my_smiles(gc: TestClient, clock: Clock) -> None:
    box = make_box(gc)
    g = sign_in(gc, GUEST)
    smile = add_as(gc, box, g)
    clock.t += server.EXPIRE_SECONDS + 1
    g = sign_in(gc, GUEST)
    assert mine(gc, g) == []
    assert gc.get(f"/me/smiles/{box['box_id']}/{smile['id']}", headers=g).status_code == 404


def test_legacy_sessions_and_old_meta_work(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> None:
    """A sessions.json and meta.json written before this change (no tags, no smiles map)."""
    c = TestClient(server.create_app(tmp_path, clock=clock, creator_secret=CREATOR), headers={"Origin": ORIGIN})
    box = make_box(c)
    add(c, box, box["join_key"])
    token = "sbs_legacy"
    (tmp_path / "auth" / "sessions.json").write_text(
        json.dumps({server._hash(token): {"email": GUEST, "created": clock.t, "expires": clock.t + 3600}})
    )
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, sign_in=fake, guest_salt=SALT)
    c = TestClient(app, headers={"Origin": ORIGIN})
    s = {"X-Session": token}
    assert mine(c, s) == []
    assert add_as(c, box, s)["mine"]
    assert len(mine(c, s)) == 1
    assert len(c.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).json()["smiles"]) == 2


def test_no_salt_means_no_tags_and_no_my_smiles(app_client: TestClient, tmp_path: Path) -> None:
    box = make_box(app_client)
    g = sign_in(app_client, GUEST)
    assert not add_as(app_client, box, g)["mine"]
    assert "guest" not in (tmp_path / "boxes" / box["box_id"] / "meta.json").read_text()
    assert app_client.get("/me/smiles", headers=g).status_code == 503


def test_a_short_salt_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        server.create_app(tmp_path, guest_salt="short")


def test_my_smiles_has_its_own_limits(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> None:
    limits = {**server.RATE_LIMITS, "mine": (2, 60), "my_list": (2, 60)}
    app = server.create_app(
        tmp_path, clock=clock, creator_secret=CREATOR, sign_in=fake, guest_salt=SALT, rate_limits=limits
    )
    c = TestClient(app, headers={"Origin": ORIGIN})
    box = make_box(c)
    g = sign_in(c, GUEST)
    smile = add_as(c, box, g)
    url = f"/me/smiles/{box['box_id']}/{smile['id']}"
    assert [c.get(url, headers=g).status_code for _ in range(3)] == [200, 200, 429]
    assert [c.get("/me/smiles", headers=g).status_code for _ in range(3)] == [200, 200, 429]


def test_owners_cant_orphan_a_guests_smiles_by_email(gc: TestClient) -> None:
    owner = sign_in(gc, OWNER)
    box = gc.post("/boxes", headers=owner).json()
    g = sign_in(gc, GUEST)
    add_as(gc, box, g)
    r = gc.patch(f"/boxes/{box['box_id']}/managers", headers=owner, json={"email": GUEST, "role": None})
    assert r.status_code == 200 and {"email": GUEST, "role": None} not in r.json()["managers"]
    assert len(mine(gc, g)) == 1  # never a manager here, so nothing was stripped


def test_an_owner_key_holder_signed_in_isnt_tagged(gc: TestClient) -> None:
    box = make_box(gc)  # a key-only box: the signed-in account isn't in managers
    g = sign_in(gc, GUEST)
    assert not add_as(gc, box, g, key=box["owner_key"])["mine"]
    assert add_as(gc, box, g)["mine"]  # with the join key they're a member: tagged
