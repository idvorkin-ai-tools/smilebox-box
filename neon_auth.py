"""Talks to Neon Auth (managed Better Auth) server-to-server and verifies the JWTs it issues.

Why the server and not the page: Neon Auth keeps its session in a cookie on neon.tech, and the page
lives on github.io. Safari (and Playwright's WebKit, tried 2026-12-02) drops that third-party cookie,
so a page talking to Neon directly can never read its session on an iPhone. The Smilebox server
does the Neon calls instead, holds the Neon cookies only for the length of one sign-in, verifies
the resulting JWT against Neon's JWKS, and then hands the page its own Smilebox session.

Every identity that leaves this module is a verified, lowercased email: a JWT is accepted only
with alg EdDSA, the expected issuer and audience, an unexpired exp, emailVerified true and not banned.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from typing import Any, Protocol

import jwt

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,189}\.[^@\s]{2,63}$")
OTP_RE = re.compile(r"^[0-9]{4,10}$")
VERIFIER_PARAM = "neon_auth_session_verifier"
COOKIE_PREFIX = "__Secure-neon-auth."
JWKS_REFRESH_SECONDS = 300  # an unknown kid refetches the key set at most this often
JWKS_RETRY_SECONDS = 10  # after a failed fetch, wait this long before trying again
HTTP_TIMEOUT = 15


class AuthError(Exception):
    """Sign-in failed. The message is safe to show the person signing in."""


def normal_email(email: object) -> str:
    """Lowercased, trimmed email, or AuthError. Emails are the identity everywhere in Smilebox."""
    if not isinstance(email, str):
        raise AuthError("enter an email address")
    e = email.strip().lower()
    if len(e) > 254 or not EMAIL_RE.match(e):
        raise AuthError("that doesn't look like an email address")
    return e


@dataclass(frozen=True)
class Identity:
    email: str  # verified, lowercased
    sub: str  # the Neon Auth user id


class SignIn(Protocol):
    """What server.py needs from Neon Auth. Tests swap in a fake."""

    def send_code(self, email: str) -> None: ...
    def finish_code(self, email: str, code: str) -> Identity: ...
    def start_google(self, callback_url: str) -> tuple[str, dict[str, str]]: ...
    def finish_google(self, verifier: str, challenge: dict[str, str]) -> Identity: ...


# (method, url, json body or None, cookies) -> (status, headers, body bytes)
Http = Callable[[str, str, dict | None, dict[str, str], str], tuple[int, Message, bytes]]


def urllib_http(
    method: str, url: str, body: dict | None, cookies: dict[str, str], origin: str
) -> tuple[int, Message, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    # Neon Auth checks Origin against the branch's trusted domains (the Smilebox API is one).
    req.add_header("Origin", origin)
    req.add_header("User-Agent", "smilebox-server")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if cookies:
        req.add_header("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:  # noqa: S310 - fixed https base URL
            return r.status, r.headers, r.read(64 * 1024)
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read(64 * 1024)


def neon_cookies(headers: Message) -> dict[str, str]:
    """The Neon Auth cookies a response set, name -> value. Other cookies are ignored."""
    out: dict[str, str] = {}
    for raw in headers.get_all("Set-Cookie") or []:
        name, _, rest = raw.partition("=")
        name = name.strip()
        if name.startswith(COOKIE_PREFIX):
            out[name] = rest.split(";", 1)[0]
    return out


class JwtVerifier:
    """Verifies Neon Auth JWTs against the branch's JWKS, cached in memory."""

    def __init__(
        self,
        base_url: str,
        fetch_jwks: Callable[[str], dict] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        parts = urllib.parse.urlsplit(base_url)
        self.issuer = f"{parts.scheme}://{parts.netloc}"  # Neon sets iss and aud to the auth URL's origin
        self.jwks_url = base_url.rstrip("/") + "/.well-known/jwks.json"
        self.fetch_jwks = fetch_jwks or self._fetch
        self.clock = clock
        self.keys: dict[str, jwt.PyJWK] = {}
        self.fetched_at = -float("inf")
        self.lock = threading.Lock()

    def _fetch(self, url: str) -> dict:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as r:  # noqa: S310 - fixed https URL
            return json.loads(r.read(256 * 1024))

    def _key(self, kid: str) -> jwt.PyJWK:
        with self.lock:
            if kid not in self.keys and self.clock() - self.fetched_at > JWKS_REFRESH_SECONDS:
                try:
                    keys: dict[str, jwt.PyJWK] = {}
                    for k in self.fetch_jwks(self.jwks_url).get("keys", []):
                        if k.get("kty") == "OKP" and k.get("crv") == "Ed25519" and k.get("kid"):
                            keys[k["kid"]] = jwt.PyJWK(k, algorithm="EdDSA")
                except Exception as e:  # network, JSON or key errors: a short back-off, not a 5-minute lockout
                    self.fetched_at = self.clock() - JWKS_REFRESH_SECONDS + JWKS_RETRY_SECONDS
                    raise AuthError("couldn't check the sign-in; try again") from e
                self.fetched_at = self.clock()
                self.keys = keys
            if kid not in self.keys:
                raise AuthError("sign-in token signed by an unknown key")
            return self.keys[kid]

    def verify(self, token: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") != "EdDSA" or not isinstance(header.get("kid"), str):
                raise AuthError("unexpected sign-in token")
            claims: dict[str, Any] = jwt.decode(
                token,
                self._key(header["kid"]),
                algorithms=["EdDSA"],
                issuer=self.issuer,
                audience=self.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=30,
            )
        except jwt.PyJWTError as e:
            raise AuthError("sign-in token didn't verify") from e
        if claims.get("emailVerified") is not True:
            raise AuthError("that email address isn't verified")
        if claims.get("banned") is True:
            raise AuthError("this account can't sign in")
        return Identity(email=normal_email(claims.get("email")), sub=str(claims["sub"]))


class NeonAuth:
    """The two sign-in flows, relayed: email code (no password) and Google."""

    def __init__(
        self, base_url: str, origin: str, verifier: JwtVerifier | None = None, http: Http = urllib_http
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("Neon Auth base URL must be https")
        self.base = base_url.rstrip("/")
        self.origin = origin  # the Smilebox API's own origin: a trusted domain on the Neon branch
        self.verifier = verifier or JwtVerifier(base_url)
        self.http = http

    def _call(
        self, method: str, path: str, body: dict | None = None, cookies: dict[str, str] | None = None
    ) -> tuple[int, Message, bytes]:
        try:
            return self.http(method, self.base + path, body, cookies or {}, self.origin)
        except (OSError, urllib.error.URLError) as e:
            raise AuthError("couldn't reach the sign-in service; try again") from e

    def _identity_from_session(self, session_cookies: dict[str, str]) -> Identity:
        """get-session with the Neon session cookie answers with the JWT in set-auth-jwt."""
        status, headers, _ = self._call("GET", "/get-session", cookies=session_cookies)
        token = headers.get("set-auth-jwt") if status == 200 else None
        if not token:
            raise AuthError("sign-in didn't complete; try again")
        try:
            return self.verifier.verify(token)
        finally:
            # Smilebox keeps its own session; the Neon one has done its job. Best effort.
            try:
                self._call("POST", "/sign-out", body={}, cookies=session_cookies)
            except AuthError:
                pass

    def send_code(self, email: str) -> None:
        status, _, _ = self._call("POST", "/email-otp/send-verification-otp", {"email": email, "type": "sign-in"})
        if status == 429:
            raise AuthError("too many codes asked for; wait a few minutes")
        if status != 200:
            raise AuthError("couldn't send a code to that address")

    def finish_code(self, email: str, code: str) -> Identity:
        if not OTP_RE.match(code):
            raise AuthError("that code isn't right")
        status, headers, _ = self._call("POST", "/sign-in/email-otp", {"email": email, "otp": code})
        cookies = neon_cookies(headers)
        if status != 200 or not cookies:
            raise AuthError("that code isn't right, or it expired")
        return self._identity_from_session(cookies)

    def start_google(self, callback_url: str) -> tuple[str, dict[str, str]]:
        """Returns the URL to send the browser to, and the challenge cookies the finish needs."""
        status, headers, body = self._call(
            "POST", "/sign-in/social", {"provider": "google", "callbackURL": callback_url}
        )
        try:
            url = json.loads(body).get("url") if status == 200 else None
        except ValueError:
            url = None
        challenge = neon_cookies(headers)
        if not isinstance(url, str) or not url.startswith(self.base + "/") or not challenge:
            raise AuthError("couldn't start Google sign-in")
        return url, challenge

    def finish_google(self, verifier: str, challenge: dict[str, str]) -> Identity:
        q = urllib.parse.urlencode({VERIFIER_PARAM: verifier})
        status, headers, _ = self._call("GET", f"/get-session?{q}", cookies=challenge)
        cookies = neon_cookies(headers)
        session = {k: v for k, v in cookies.items() if k.endswith("session_token")}
        if status != 200 or not session:
            raise AuthError("Google sign-in didn't complete; try again")
        token = headers.get("set-auth-jwt")
        if token:  # the exchange already answered with the JWT
            try:
                return self.verifier.verify(token)
            finally:
                try:
                    self._call("POST", "/sign-out", body={}, cookies=session)
                except AuthError:
                    pass
        return self._identity_from_session(session)
