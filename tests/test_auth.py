"""Sign-in for owners and co-managers: the JWT verifier, the Neon Auth relay and the server routes.

Nothing here touches the network: JWTs are signed with a local Ed25519 key, Neon Auth's HTTP is a
fake, and the server gets a fake SignIn.
"""

import json
import time
import urllib.parse
from email.message import Message
from pathlib import Path
from typing import Any

import base64

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from jwt.algorithms import OKPAlgorithm
from fastapi.testclient import TestClient

import server
from neon_auth import AuthError, Identity, JwtVerifier, NeonAuth, neon_cookies
from tests.test_server import CREATOR, ORIGIN, Clock, add, jpeg, k

BASE = "https://ep-test.neonauth.example.neon.tech/neondb/auth"
ISS = "https://ep-test.neonauth.example.neon.tech"
KID = "kid-1"


# ---- a local stand-in for Neon Auth's signing key ----


class Signer:
    def __init__(self, kid: str = KID) -> None:
        self.kid = kid
        self.key = Ed25519PrivateKey.generate()

    def jwk(self) -> dict[str, Any]:
        public = json.loads(OKPAlgorithm.to_jwk(self.key.public_key()))
        return {**public, "kid": self.kid, "alg": "EdDSA"}

    def token(self, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "sub": "user-1",
            "email": "Owner@Example.com",
            "emailVerified": True,
            "banned": False,
            "iat": now,
            "exp": now + 900,
            "iss": ISS,
            "aud": ISS,
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, self.key, algorithm="EdDSA", headers={"kid": self.kid})


@pytest.fixture
def signer() -> Signer:
    return Signer()


def verifier_for(*signers: Signer) -> tuple[JwtVerifier, list[str]]:
    fetched: list[str] = []

    def fetch(url: str) -> dict:
        fetched.append(url)
        return {"keys": [s.jwk() for s in signers]}

    return JwtVerifier(BASE, fetch_jwks=fetch), fetched


# ---- the verifier ----


def test_verified_token_gives_lowercased_email(signer: Signer) -> None:
    v, fetched = verifier_for(signer)
    assert v.verify(signer.token()) == Identity(email="owner@example.com", sub="user-1")
    assert fetched == [BASE + "/.well-known/jwks.json"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"emailVerified": False},  # anyone could type a co-manager's address into a password sign-up
        {"emailVerified": None},
        {"emailVerified": "true"},
        {"banned": True},
        {"iss": "https://evil.example.com"},
        {"aud": "https://evil.example.com"},
        {"exp": int(time.time()) - 3600},
        {"exp": None},
        {"email": "not an email"},
        {"email": None},
    ],
)
def test_bad_claims_are_refused(signer: Signer, overrides: dict[str, Any]) -> None:
    v, _ = verifier_for(signer)
    with pytest.raises(AuthError):
        v.verify(signer.token(**overrides))


def unsigned_token(claims: dict[str, Any]) -> str:
    def b64(d: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none', 'kid': KID})}.{b64(claims)}."


def test_other_algorithms_and_keys_are_refused(signer: Signer) -> None:
    v, _ = verifier_for(signer)
    now = int(time.time())
    claims = {"sub": "u", "email": "a@b.co", "emailVerified": True, "iat": now, "exp": now + 60, "iss": ISS, "aud": ISS}
    forged = [
        jwt.encode(claims, "an-hmac-secret-an-attacker-picked-32b", algorithm="HS256", headers={"kid": KID}),
        unsigned_token(claims),
        Signer(kid=KID).token(),  # same kid, a different private key
    ]
    t = signer.token()
    forged.append(t[:-6] + ("AAAAAA" if not t.endswith("AAAAAA") else "BBBBBB"))  # tampered signature
    for token in forged:
        with pytest.raises(AuthError):
            v.verify(token)


def test_unknown_kid_refetches_at_most_every_few_minutes(signer: Signer) -> None:
    clock = [1000.0]
    fetched: list[int] = []
    rotated = Signer(kid="kid-2")
    keys = [signer]

    def fetch(url: str) -> dict:
        fetched.append(1)
        return {"keys": [s.jwk() for s in keys]}

    v = JwtVerifier(BASE, fetch_jwks=fetch, clock=lambda: clock[0])
    v.verify(signer.token())
    for _ in range(5):  # a flood of tokens with an unknown kid doesn't hammer the JWKS endpoint
        with pytest.raises(AuthError):
            v.verify(rotated.token())
    assert len(fetched) == 1
    keys.append(rotated)  # Neon rotates its key; a few minutes later the new kid is fetched
    clock[0] += 301
    assert v.verify(rotated.token()).email == "owner@example.com"
    assert len(fetched) == 2


def test_a_failed_jwks_fetch_backs_off_briefly(signer: Signer) -> None:
    clock = [1000.0]
    calls: list[int] = []

    def fetch(url: str) -> dict:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("neon unreachable")
        return {"keys": [signer.jwk()]}

    v = JwtVerifier(BASE, fetch_jwks=fetch, clock=lambda: clock[0])
    with pytest.raises(AuthError):  # an AuthError (a clean 400), not a 500
        v.verify(signer.token())
    with pytest.raises(AuthError):  # within the back-off: no refetch
        v.verify(signer.token())
    assert len(calls) == 1
    clock[0] += 11  # seconds, not five minutes
    assert v.verify(signer.token()).email == "owner@example.com"


# ---- the Neon Auth relay ----


def headers(*cookies: str, **extra: str) -> Message:
    m = Message()
    for c in cookies:
        m["Set-Cookie"] = c
    for name, value in extra.items():
        m[name.replace("_", "-")] = value
    return m


def test_neon_cookies_keeps_only_neon_auth_cookies() -> None:
    h = headers(
        "__Secure-neon-auth.session_token=abc.sig; Max-Age=604800; Path=/; HttpOnly; Secure; SameSite=None; Partitioned",
        "tracking=1; Path=/",
    )
    assert neon_cookies(h) == {"__Secure-neon-auth.session_token": "abc.sig"}


def test_code_sign_in_relays_and_signs_out_of_neon(signer: Signer) -> None:
    calls: list[tuple[str, str, Any, dict[str, str]]] = []
    session_cookie = "__Secure-neon-auth.session_token=tok.sig; Path=/; HttpOnly; Secure; SameSite=None; Partitioned"

    def http(
        method: str, url: str, body: dict | None, cookies: dict[str, str], origin: str
    ) -> tuple[int, Message, bytes]:
        assert origin == "https://api.example"
        calls.append((method, url.removeprefix(BASE), body, cookies))
        if url.endswith("/sign-in/email-otp"):
            return 200, headers(session_cookie), b"{}"
        if url.endswith("/get-session"):
            assert cookies == {"__Secure-neon-auth.session_token": "tok.sig"}
            return 200, headers(set_auth_jwt=signer.token(email="owner@example.com")), b"{}"
        return 200, headers(), b"{}"

    v, _ = verifier_for(signer)
    neon = NeonAuth(BASE, origin="https://api.example", verifier=v, http=http)
    assert neon.finish_code("owner@example.com", "123456").email == "owner@example.com"
    assert [c[1] for c in calls] == ["/sign-in/email-otp", "/get-session", "/sign-out"]
    with pytest.raises(AuthError):
        neon.finish_code("owner@example.com", "12; drop")


def test_wrong_code_and_unverified_session_fail(signer: Signer) -> None:
    def http(
        method: str, url: str, body: dict | None, cookies: dict[str, str], origin: str
    ) -> tuple[int, Message, bytes]:
        if url.endswith("/sign-in/email-otp"):
            return 400, headers(), b'{"code":"INVALID_OTP"}'
        return 200, headers(), b"{}"

    v, _ = verifier_for(signer)
    with pytest.raises(AuthError):
        NeonAuth(BASE, origin="o", verifier=v, http=http).finish_code("a@b.co", "000000")


def test_google_start_refuses_a_redirect_off_neon() -> None:
    def http(
        method: str, url: str, body: dict | None, cookies: dict[str, str], origin: str
    ) -> tuple[int, Message, bytes]:
        return 200, headers("__Secure-neon-auth.session_challenge=c; Path=/"), b'{"url":"https://evil.example/x"}'

    with pytest.raises(AuthError):
        NeonAuth(BASE, origin="o", http=http).start_google("https://api.example/cb")


def test_google_finish_exchanges_the_verifier_with_the_challenge(signer: Signer) -> None:
    seen: dict[str, Any] = {}

    def http(
        method: str, url: str, body: dict | None, cookies: dict[str, str], origin: str
    ) -> tuple[int, Message, bytes]:
        if "/get-session?" in url:
            seen["query"] = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            seen["cookies"] = cookies
            return 200, headers("__Secure-neon-auth.session_token=s.sig; Path=/", set_auth_jwt=signer.token()), b"{}"
        return 200, headers(), b"{}"

    v, _ = verifier_for(signer)
    neon = NeonAuth(BASE, origin="o", verifier=v, http=http)
    who = neon.finish_google("ver-1", {"__Secure-neon-auth.session_challenge": "c"})
    assert who.email == "owner@example.com"
    assert seen["query"] == {"neon_auth_session_verifier": ["ver-1"]}
    assert seen["cookies"] == {"__Secure-neon-auth.session_challenge": "c"}


# ---- the server routes ----


class FakeSignIn:
    """Codes are "123456"; Google signs in whoever `google_email` says."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.google_email = "owner@example.com"
        self.started: list[str] = []

    def send_code(self, email: str) -> None:
        self.sent.append(email)

    def finish_code(self, email: str, code: str) -> Identity:
        if code != "123456":
            raise AuthError("that code isn't right, or it expired")
        return Identity(email=email, sub=f"sub-{email}")

    def start_google(self, callback_url: str) -> tuple[str, dict[str, str]]:
        self.started.append(callback_url)
        return BASE + "/sign-in/social/init?token=t", {"__Secure-neon-auth.session_challenge": "c"}

    def finish_google(self, verifier: str, challenge: dict[str, str]) -> Identity:
        if verifier != "good" or challenge != {"__Secure-neon-auth.session_challenge": "c"}:
            raise AuthError("no")
        return Identity(email=self.google_email, sub="g")


OWNER = "owner@example.com"
HELPER = "helper@example.com"


@pytest.fixture
def fake() -> FakeSignIn:
    return FakeSignIn()


@pytest.fixture
def app_client(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> TestClient:
    app = server.create_app(
        tmp_path, clock=clock, creator_secret=CREATOR, sign_in=fake, creator_emails=frozenset({"Owner@Example.com"})
    )
    return TestClient(app, headers={"Origin": ORIGIN})


def sign_in(c: TestClient, email: str) -> dict[str, str]:
    assert c.post("/auth/code", json={"email": email}).status_code == 200
    r = c.post("/auth/code/verify", json={"email": email, "code": "123456"})
    assert r.status_code == 200, r.text
    return {"X-Session": r.json()["session"]}


def test_code_sign_in_and_me(app_client: TestClient, fake: FakeSignIn, tmp_path: Path) -> None:
    s = sign_in(app_client, " Owner@Example.COM ")
    assert fake.sent == [OWNER]
    me = app_client.get("/me", headers=s).json()
    assert me == {"email": OWNER, "creator": True, "boxes": []}
    # Only the hash of the session is on disk.
    assert s["X-Session"] not in (tmp_path / "auth" / "sessions.json").read_text()
    assert app_client.get("/me").status_code == 401
    assert app_client.get("/me", headers={"X-Session": "sbs_nope"}).status_code == 401
    assert app_client.post("/auth/code/verify", json={"email": OWNER, "code": "999999"}).status_code == 400


def test_codes_to_one_address_are_limited(app_client: TestClient) -> None:
    for _ in range(3):
        assert app_client.post("/auth/code", json={"email": HELPER}).status_code == 200
    assert app_client.post("/auth/code", json={"email": HELPER}).status_code == 429
    assert app_client.post("/auth/code", json={"email": "nope"}).status_code == 400


def test_sign_in_needs_neon_configured(client: TestClient) -> None:
    assert client.post("/auth/code", json={"email": OWNER}).status_code == 503


def test_creator_account_makes_boxes_it_owns(app_client: TestClient) -> None:
    s = sign_in(app_client, OWNER)
    r = app_client.post("/boxes", headers=s)
    assert r.status_code == 201
    box = r.json()
    assert box["owner_key"]  # the owner key still comes back, as the break-glass link
    me = app_client.get("/me", headers=s).json()
    assert [(b["id"], b["role"]) for b in me["boxes"]] == [(box["box_id"], "owner")]
    listed = app_client.get(f"/boxes/{box['box_id']}/smiles", headers=s).json()
    assert listed["role"] == "owner" and listed["managers"] == [{"email": OWNER, "role": "owner"}]


def test_other_accounts_cant_make_boxes_but_the_secret_still_can(app_client: TestClient) -> None:
    s = sign_in(app_client, HELPER)
    assert app_client.post("/boxes", headers=s).status_code == 403
    assert app_client.post("/boxes", headers={"X-Creator-Key": CREATOR}).status_code == 201


def make_owned_box(c: TestClient) -> tuple[dict[str, Any], dict[str, str]]:
    s = sign_in(c, OWNER)
    return c.post("/boxes", headers=s).json(), s


def test_co_manager_moderates_but_cant_delete_the_box_or_add_people(app_client: TestClient) -> None:
    box, owner = make_owned_box(app_client)
    bid = box["box_id"]
    smile = add(app_client, box, box["join_key"]).json()["id"]
    helper = sign_in(app_client, HELPER)
    # Before being added, the helper's account opens nothing.
    assert app_client.get(f"/boxes/{bid}/smiles", headers=helper).status_code == 403
    r = app_client.patch(
        f"/boxes/{bid}/managers", headers=owner, json={"email": "Helper@Example.com", "role": "manager"}
    )
    assert r.status_code == 200
    assert {"email": HELPER, "role": "manager"} in r.json()["managers"]

    listed = app_client.get(f"/boxes/{bid}/smiles", headers=helper).json()
    assert listed["role"] == "manager" and "managers" not in listed  # only owners see who manages
    assert app_client.get("/me", headers=helper).json()["boxes"][0]["role"] == "manager"
    assert app_client.patch(f"/boxes/{bid}", headers=helper, json={"max_smiles": 10}).status_code == 200
    assert app_client.post(f"/boxes/{bid}/join-key", headers=helper).status_code == 200
    assert app_client.delete(f"/boxes/{bid}/smiles/{smile}", headers=helper).status_code == 200
    # Not allowed: deleting the box, or changing who manages it (including promoting themselves).
    assert app_client.delete(f"/boxes/{bid}", headers=helper).status_code == 403
    for body in [{"email": HELPER, "role": "owner"}, {"email": "x@example.com", "role": "manager"}]:
        assert app_client.patch(f"/boxes/{bid}/managers", headers=helper, json=body).status_code == 403

    # The owner removes them; their account stops opening the box at once.
    assert (
        app_client.patch(f"/boxes/{bid}/managers", headers=owner, json={"email": HELPER, "role": None}).status_code
        == 200
    )
    assert app_client.get(f"/boxes/{bid}/smiles", headers=helper).status_code == 403
    assert app_client.delete(f"/boxes/{bid}", headers=owner).status_code == 200


def test_owner_key_holder_claims_the_box_for_their_account(app_client: TestClient) -> None:
    box = app_client.post("/boxes", headers={"X-Creator-Key": CREATOR}).json()  # an old, key-only box
    bid = box["box_id"]
    s = sign_in(app_client, HELPER)
    claim = {"email": HELPER, "role": "owner"}
    # Signed in but no owner key: can't claim. A join key isn't enough either.
    assert app_client.patch(f"/boxes/{bid}/managers", headers=s, json=claim).status_code == 403
    assert (
        app_client.patch(f"/boxes/{bid}/managers", headers={**s, **k(box["join_key"])}, json=claim).status_code == 403
    )
    assert (
        app_client.patch(f"/boxes/{bid}/managers", headers={**s, **k(box["owner_key"])}, json=claim).status_code == 200
    )
    # From now on the account alone is the owner; the old owner link keeps working too.
    assert app_client.get(f"/boxes/{bid}/smiles", headers=s).json()["role"] == "owner"
    assert app_client.get(f"/boxes/{bid}/smiles", headers=k(box["owner_key"])).json()["role"] == "owner"


def test_manager_limits_and_bad_bodies(app_client: TestClient) -> None:
    box, owner = make_owned_box(app_client)
    url = f"/boxes/{box['box_id']}/managers"
    assert app_client.patch(url, headers=owner, json={"email": HELPER, "role": "admin"}).status_code == 400
    assert app_client.patch(url, headers=owner, json={"email": "nope", "role": "manager"}).status_code == 400
    assert app_client.patch(url, headers=owner, content=b"[]").status_code == 400
    for i in range(server.MAX_MANAGERS - 1):
        assert (
            app_client.patch(url, headers=owner, json={"email": f"p{i}@example.com", "role": "manager"}).status_code
            == 200
        )
    assert (
        app_client.patch(url, headers=owner, json={"email": "one-more@example.com", "role": "manager"}).status_code
        == 409
    )


def test_sign_out_and_expiry_end_the_session(app_client: TestClient, clock: Clock) -> None:
    s = sign_in(app_client, OWNER)
    assert app_client.delete("/auth/session", headers=s).status_code == 200
    assert app_client.get("/me", headers=s).status_code == 401
    s2 = sign_in(app_client, OWNER)
    clock.t += server.SESSION_SECONDS + 1
    assert app_client.get("/me", headers=s2).status_code == 401


def test_sessions_survive_a_restart(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> None:
    def make() -> TestClient:
        return TestClient(server.create_app(tmp_path, clock=clock, sign_in=fake), headers={"Origin": ORIGIN})

    s = sign_in(make(), HELPER)
    assert make().get("/me", headers=s).json()["email"] == HELPER


RETURN_TO = server.SITE_URL + "?box=AbCdEfGhIjKlMnOp"


def google_start(c: TestClient, return_to: str = RETURN_TO) -> Any:
    return c.post("/auth/google", json={"return_to": return_to, "nonce": "n" * 22})


@pytest.mark.parametrize(
    "return_to",
    [
        "https://evil.example/smilebox-box/",
        # Any other page on an allowed origin would get the session in its fragment, with no script
        # there to check the nonce or strip it (security review finding 1).
        "https://idvork.in/smilebox",
        "https://idvorkin-ai-tools.github.io/other-repo/",
        "http://localhost:4613/",
        server.SITE_URL + "?box=AbCdEfGhIjKlMnOp&x=1",
        server.SITE_URL + "?next=https://evil.example/",
        server.SITE_URL + "#k=1",
        "https://idvorkin-ai-tools.github.io.evil.example/",
        "https://user@idvorkin-ai-tools.github.io/",
        "javascript:alert(1)",
        "//evil.example/",
        None,
    ],
)
def test_google_only_returns_to_the_smilebox_site(app_client: TestClient, return_to: Any) -> None:
    assert google_start(app_client, return_to).status_code == 400


def test_google_round_trip_hands_back_a_session_in_the_fragment(app_client: TestClient, fake: FakeSignIn) -> None:
    r = google_start(app_client)
    assert r.status_code == 200 and r.json()["url"].startswith(BASE)
    pending = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.started[0]).query)["p"][0]
    assert fake.started[0].startswith(server.API_URL + "/auth/google/callback?p=")

    back = app_client.get(
        "/auth/google/callback", params={"p": pending, "neon_auth_session_verifier": "good"}, follow_redirects=False
    )
    assert back.status_code == 303
    loc = back.headers["location"]
    page, _, fragment = loc.partition("#")
    assert page == RETURN_TO
    got = urllib.parse.parse_qs(fragment)
    assert got["nonce"] == ["n" * 22]
    assert app_client.get("/me", headers={"X-Session": got["session"][0]}).json()["email"] == OWNER
    assert back.headers["referrer-policy"] == "no-referrer" and back.headers["cache-control"] == "no-store"

    # Single use: the same pending id doesn't sign anyone in twice.
    again = app_client.get(
        "/auth/google/callback", params={"p": pending, "neon_auth_session_verifier": "good"}, follow_redirects=False
    )
    assert "session=" not in again.headers["location"]


def test_google_failures_carry_no_session(app_client: TestClient, fake: FakeSignIn, clock: Clock) -> None:
    google_start(app_client)
    pending = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.started[0]).query)["p"][0]
    bad = app_client.get(
        "/auth/google/callback", params={"p": pending, "neon_auth_session_verifier": "bad"}, follow_redirects=False
    )
    assert bad.headers["location"].endswith("#signin=failed")
    google_start(app_client)
    pending = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.started[1]).query)["p"][0]
    clock.t += server.GOOGLE_PENDING_SECONDS + 1
    late = app_client.get(
        "/auth/google/callback", params={"p": pending, "neon_auth_session_verifier": "good"}, follow_redirects=False
    )
    assert late.headers["location"] == server.SITE_URL + "#signin=expired"


def test_session_header_is_allowed_by_cors(app_client: TestClient) -> None:
    r = app_client.options(
        "/me",
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-session",
        },
    )
    assert r.status_code == 200 and "x-session" in r.headers["access-control-allow-headers"].lower()


def test_join_key_holders_are_unaffected_by_sign_in(app_client: TestClient) -> None:
    box, _ = make_owned_box(app_client)
    assert add(app_client, box, box["join_key"], jpeg()).status_code == 201
    r = app_client.get(f"/boxes/{box['box_id']}/smiles", headers=k(box["join_key"])).json()
    assert r["role"] == "member" and "managers" not in r


def test_google_return_pages_are_the_smilebox_page_only(app_client: TestClient) -> None:
    for ok in [server.SITE_URL, server.SITE_URL + "?local=1", RETURN_TO]:
        assert google_start(app_client, ok).status_code == 200, ok


def test_a_flood_of_google_starts_doesnt_lock_others_out(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> None:
    limits = {**server.RATE_LIMITS, "auth": (10_000, 3600)}
    c = TestClient(
        server.create_app(tmp_path, clock=clock, sign_in=fake, rate_limits=limits), headers={"Origin": ORIGIN}
    )
    for _ in range(server.MAX_GOOGLE_PENDING + 50):  # one IP: only its newest few stay in flight
        assert google_start(c).status_code == 200
    first = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.started[0]).query)["p"][0]
    last = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.started[-1]).query)["p"][0]
    gone = c.get(
        "/auth/google/callback", params={"p": first, "neon_auth_session_verifier": "good"}, follow_redirects=False
    )
    assert "session=" not in gone.headers["location"]
    ok = c.get(
        "/auth/google/callback", params={"p": last, "neon_auth_session_verifier": "good"}, follow_redirects=False
    )
    assert "session=" in ok.headers["location"]


def test_session_caps_never_sign_out_the_creator(
    tmp_path: Path, clock: Clock, fake: FakeSignIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "MAX_SESSIONS", 5)
    limits = {**server.RATE_LIMITS, "auth": (10_000, 3600), "code_email": (10_000, 60), "code_all": (10_000, 60)}
    c = TestClient(
        server.create_app(tmp_path, clock=clock, sign_in=fake, rate_limits=limits, creator_emails=frozenset({OWNER})),
        headers={"Origin": ORIGIN},
    )
    creator = sign_in(c, OWNER)
    for i in range(20):  # a flood of throwaway accounts
        clock.t += 1
        sign_in(c, f"throwaway{i}@example.com")
    assert c.get("/me", headers=creator).status_code == 200


def test_one_address_keeps_a_bounded_number_of_sessions(tmp_path: Path, clock: Clock, fake: FakeSignIn) -> None:
    limits = {**server.RATE_LIMITS, "auth": (10_000, 3600), "code_email": (10_000, 60)}
    c = TestClient(
        server.create_app(tmp_path, clock=clock, sign_in=fake, rate_limits=limits), headers={"Origin": ORIGIN}
    )
    first = sign_in(c, HELPER)
    for _ in range(server.MAX_SESSIONS_PER_EMAIL):
        clock.t += 1
        sign_in(c, HELPER)
    assert c.get("/me", headers=first).status_code == 401
    assert len(json.loads((tmp_path / "auth" / "sessions.json").read_text())) == server.MAX_SESSIONS_PER_EMAIL


def test_me_has_its_own_tight_limit_and_skips_expired_boxes(app_client: TestClient, clock: Clock) -> None:
    box, owner = make_owned_box(app_client)
    assert len(app_client.get("/me", headers=owner).json()["boxes"]) == 1
    clock.t += server.EXPIRE_SECONDS + 1
    owner = sign_in(app_client, OWNER)  # the old session expired with the box
    assert app_client.get("/me", headers=owner).json()["boxes"] == []
    statuses = [app_client.get("/me", headers=owner).status_code for _ in range(40)]
    assert 429 in statuses
