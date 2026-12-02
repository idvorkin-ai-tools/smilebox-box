"""Country flags: the offline DB-IP lookup, what the server keeps (the ISO code only, never the IP)."""

import gzip
import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import geo
import modal_app
import server
from tests.test_server import CREATOR, ORIGIN, Clock, add, k, make_box

# A real address DB-IP places in Great Britain, and one it places in the US. Distinctive enough to
# grep the data directory for.
GB_IP = "81.2.69.142"
US_IP = "8.8.8.8"


@pytest.fixture(scope="module")
def countries() -> geo.CountryLookup:
    lookup = geo.load_countries()
    assert lookup is not None
    return lookup


def test_the_bundled_db_is_the_pinned_one() -> None:
    data = gzip.decompress(geo.DBIP_FILE.read_bytes())
    assert hashlib.sha256(data).hexdigest() == geo.DBIP_SHA256
    # DB-IP's own published SHA1 for this month's file.
    assert hashlib.sha1(data).hexdigest() == "4b021e5c70e810a04ef3eee0eafe85b4b232dd9c"  # noqa: S324
    assert modal_app.DBIP_LOCAL == geo.DBIP_FILE  # the image ships exactly the file geo.py pins


@pytest.mark.parametrize(
    "ip,code",
    [
        (US_IP, "US"),
        (GB_IP, "GB"),
        ("::ffff:8.8.8.8", "US"),  # IPv4-mapped IPv6, as a dual-stack proxy may hand it over
        ("127.0.0.1", None),
        ("10.1.2.3", None),
        ("testclient", None),
        ("unknown", None),
        ("", None),
    ],
)
def test_lookup(countries: geo.CountryLookup, ip: str, code: str | None) -> None:
    assert countries(ip) == code


def test_a_missing_or_altered_db_turns_flags_off(tmp_path: Path) -> None:
    assert geo.load_countries(tmp_path / "nope.mmdb.gz") is None
    altered = tmp_path / "altered.mmdb.gz"
    altered.write_bytes(gzip.compress(gzip.decompress(geo.DBIP_FILE.read_bytes())[:-1] + b"\0"))
    assert geo.load_countries(altered) is None
    truncated = tmp_path / "truncated.mmdb.gz"  # EOFError, not OSError (security review finding 3)
    truncated.write_bytes(geo.DBIP_FILE.read_bytes()[:100_000])
    assert geo.load_countries(truncated) is None
    garbled = tmp_path / "garbled.mmdb.gz"  # zlib.error
    raw = bytearray(geo.DBIP_FILE.read_bytes())
    raw[50:5000] = b"\xff" * 4950
    garbled.write_bytes(bytes(raw))
    assert geo.load_countries(garbled) is None


def geo_client(tmp_path: Path, clock: Clock, countries: Callable[[str], str | None], ip: str) -> TestClient:
    app = server.create_app(tmp_path, clock=clock, creator_secret=CREATOR, country_of=countries)
    return TestClient(app, headers={"Origin": ORIGIN}, client=(ip, 50000))


def test_upload_stores_the_country_and_never_the_ip(tmp_path: Path, clock: Clock, countries: geo.CountryLookup) -> None:
    c = geo_client(tmp_path, clock, countries, GB_IP)
    box = make_box(c)
    r = add(c, box, box["join_key"])
    assert r.status_code == 201 and r.json()["country"] == "GB"
    clock.t += 1
    listed = c.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).json()
    assert listed["smiles"][0]["country"] == "GB"
    # The address is nowhere on disk, in any form, and in no response.
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files
    for p in files:
        data = p.read_bytes()
        assert GB_IP.encode() not in data and bytes([81, 2, 69, 142]) not in data, p
    assert GB_IP not in r.text and GB_IP not in str(listed)


def test_no_country_means_no_flag(tmp_path: Path, clock: Clock, countries: geo.CountryLookup) -> None:
    c = geo_client(tmp_path, clock, countries, "10.0.0.7")
    box = make_box(c)
    assert "country" not in add(c, box, box["join_key"]).json()
    listed = c.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).json()
    assert "country" not in listed["smiles"][0]


def test_no_db_still_takes_smiles(client: TestClient) -> None:
    box = make_box(client)
    assert add(client, box, box["join_key"]).status_code == 201
    assert client.get("/health").json() == {"ok": True, "geo": False, "faces": False}


@pytest.mark.parametrize("junk", ["gb", "USA", "1A", "", None])
def test_only_two_letter_codes_are_stored(tmp_path: Path, clock: Clock, junk: str | None) -> None:
    c = geo_client(tmp_path, clock, lambda ip: junk, US_IP)
    box = make_box(c)
    assert "country" not in add(c, box, box["join_key"]).json()
    assert '"country"' not in (tmp_path / "boxes" / box["box_id"] / "meta.json").read_text()


def test_deleting_a_smile_drops_its_country(tmp_path: Path, clock: Clock, countries: geo.CountryLookup) -> None:
    c = geo_client(tmp_path, clock, countries, US_IP)
    box = make_box(c)
    meta_path = tmp_path / "boxes" / box["box_id"] / "meta.json"
    first = add(c, box, box["join_key"]).json()
    clock.t += 1
    second = add(c, box, box["join_key"]).json()
    assert first["id"] in meta_path.read_text()
    assert c.delete(f"/boxes/{box['box_id']}/smiles/{first['id']}", headers=k(box["owner_key"])).status_code == 200
    assert first["id"] not in meta_path.read_text()
    undo = c.delete(
        f"/boxes/{box['box_id']}/smiles/{second['id']}/undo",
        headers={**k(box["join_key"]), "X-Undo-Token": second["undo_token"]},
    )
    assert undo.status_code == 200 and second["id"] not in meta_path.read_text()


def test_dropping_the_oldest_drops_its_country(tmp_path: Path, clock: Clock, countries: geo.CountryLookup) -> None:
    c = geo_client(tmp_path, clock, countries, US_IP)
    box = make_box(c)
    c.patch(f"/boxes/{box['box_id']}", json={"max_smiles": 1, "when_full": "drop_oldest"}, headers=k(box["owner_key"]))
    first = add(c, box, box["join_key"]).json()
    clock.t += 1
    add(c, box, box["join_key"])
    assert first["id"] not in (tmp_path / "boxes" / box["box_id"] / "meta.json").read_text()


def test_health_says_whether_flags_are_on(tmp_path: Path, clock: Clock, countries: geo.CountryLookup) -> None:
    assert geo_client(tmp_path, clock, countries, US_IP).get("/health").json() == {
        "ok": True,
        "geo": True,
        "faces": False,
    }
