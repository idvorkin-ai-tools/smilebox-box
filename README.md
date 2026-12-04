# smilebox-box

Shared storage for [Smilebox](https://idvork.in/smilebox): a box that captures smiles. Igor makes a box, shows its QR code, and everyone who scans it can see the smiles inside and add their own. The box's owner can delete any smile, cap the box's size, replace the join link and delete the box. Owners can sign in (Google or an emailed code) to manage their boxes from any phone, and add co-managers by email. Guests may sign in too, never needing to: smiles they take signed in show up under "My smiles", where they can remove them from any phone at any time. Each smile shows a flag for the country it was taken in (an offline IP lookup on the server; the IP isn't kept). The server groups a box's smiles by face (OpenCV YuNet + SFace, on its own CPU) so the slideshow alternates people; it never names anyone, and the embeddings never leave the server.

**Open it: https://idvorkin-ai-tools.github.io/smilebox-box/** opens the shared Smilebox, a public box anyone can look in and add a smile to (after a "Join the box" card). `?local=1` is the on-device version that uploads nothing. The story behind it: [idvork.in/smilebox](https://idvork.in/smilebox).

The shared box's id and join key live in the `DEFAULT_BOX` block in `index.html`. If the owner makes a new join link, paste its `k` there and commit.

Usage counts (anonymous, cookieless) go to a self-hosted [Umami](https://umami.is) on Igor's Modal, with its data in Neon Postgres: dashboard at https://idvorkin--smilebox-umami.us-east.modal.run (login in `~/.config/smilebox/umami-admin` on Igor's dev box, never in this repo). `UMAMI_WEBSITE_ID` and `UMAMI_HOST` in `index.html` point the page at it; an empty `UMAMI_WEBSITE_ID` loads nothing. No faces, keys or box ids are sent, and the on-device box sends no smile counts; see [SECURITY.md](SECURITY.md).

Performance telemetry: each visit sends one `perf` event through the same Umami (detection FPS, P50/P90 frame time, model load and first-smile times, browser family and a CPU bucket; nothing goes out per frame), and at the same moment posts a sample of single frame times (every frame above the visit's P90, at most 20, plus 3 each around the P50 and P10) to `POST /telemetry/frames`, which becomes a `camera visit` span with a `camera frame` child per sampled frame. The server keeps those and timing spans for its own requests (route templates, status, sizes, counts; never ids, keys, IPs, emails or faces) that `analytics/pull_spans.py` pulls into Igor's local OpenTelemetry collector. What is and isn't collected: [SECURITY.md](SECURITY.md#performance-telemetry).

This repo holds both halves: the page (`index.html`, served by GitHub Pages) and the server (one FastAPI file on [Modal](https://modal.com)).

- Site: https://idvorkin-ai-tools.github.io/smilebox-box/
- API: `https://idvorkin--smilebox.us-east.modal.run` (`GET /health`)
- How it works: [docs/design.md](docs/design.md)
- Threat model and how to report a problem: [SECURITY.md](SECURITY.md)

## What it looks like

| Scan the QR | Share card | Owner view |
| --- | --- | --- |
| ![about card](docs/screenshots/about.jpg) | ![share card](docs/screenshots/share.jpg) | ![owner view](docs/screenshots/admin.jpg) |

(Phone screenshots at 390 px from the end-to-end test; the face is a generated sample, and the box in them is deleted.)

## Files

| File                   | What it is                                                                        |
| ---------------------- | --------------------------------------------------------------------------------- |
| `index.html`           | The whole app: camera and smile detection (MediaPipe, on the phone), the loop, local and shared boxes, about card, QR, owner view |
| `server.py`            | The whole API: storage, keys, sessions, co-managers, limits, CORS. No Modal import. |
| `neon_auth.py`         | Sign-in relayed to Neon Auth (email code, Google) and JWT verification against Neon's JWKS |
| `faces.py`             | Face grouping: YuNet finds the face, SFace embeds it (both pinned by sha256, fetched at image build), anonymous per-box person ids, and the interleaved order |
| `geo.py`               | IP address to country, offline, from the pinned DB-IP Country Lite file (`vendor/dbip-country-lite-2026-12.mmdb.gz`, CC BY 4.0) |
| `modal_app.py`         | Deploys `server.py` on one Modal container with a Volume, plus a daily expiry job |
| `tests/test_server.py` | API tests against a FastAPI `TestClient` and a temp directory                     |
| `tests/test_types.py`  | Runs `ty check` over the repo, so the test run fails on a type error             |
| `tests/e2e_browser.cjs` | Two-phone browser test of the live server through the Smilebox page (Playwright, fake camera) |
| `tests/test_geo.py`    | The country lookup, the pinned file's hashes, and that only the ISO code (never the IP) is stored |
| `tests/test_faces.py`  | Grouping with fixed fake embeddings, a deleted smile no longer counting for its person, the two-lookalike-selfies regression and `?regroup=1`, the interleave order, every way a smile goes taking its embedding, no embedding in any response, the owner-only backfill, and the real models on generated sample faces (`tests/faces/`, skipped until `uv run python faces.py` has downloaded them) |
| `tests/faces_browser.cjs` | The loop and owner grid in the server's interleaved order, "Group by person" for managers only, the about card's grouping line and consent version 3 (Playwright, API stubbed) |
| `tests/test_guests.py` | Guest tags (per-box HMAC, never the email or returned), My smiles across boxes, the same 404 for anything not yours, no box powers for guests, the co-manager who is a guest elsewhere |
| `tests/guests_browser.cjs` | Guest sign-in in the page: the about card's optional link, a signed-in capture landing in My smiles with its flag, removing from there with no box key, an older server, signing out (Playwright, API stubbed) |
| `tests/flags_browser.cjs` | Flags on the looping smile and the owner's tiles, none for a smile without a country, a bad code never rendered (Playwright, API stubbed) |
| `tests/test_auth.py`   | JWT verification (local Ed25519 key), the Neon relay (fake HTTP) and the sign-in, session and co-manager routes |
| `tests/auth_browser.cjs` | The page's sign-in: email code, Google return and its nonce, co-manager view, "Link to my account", and the "Loading smiles" state on a slow server (Playwright, API stubbed) |
| `analytics/umami_modal.py` | The self-hosted Umami (official `ghcr.io/umami-software/umami:3.5.0` image) on Modal, app `smilebox-umami` |
| `analytics/make_secret.py` | Builds the Modal Secret `smilebox-umami` (Neon URLs, `APP_SECRET`) from `analytics/.env.local` without printing values |
| `telemetry.py`         | Server timing spans: one per request plus the slow parts, a closed attribute allow-list, a bounded ring in a Modal Dict, read back as OTLP-JSON |
| `analytics/pull_spans.py` | Pulls `/telemetry/spans` into the local OTLP collector on Igor's dev box (stdlib only; exits quietly when the collector is down) |
| `tests/test_telemetry.py` | Spans per route with their children in one trace, owner-key-only reads (never an account), whole numbers bounded, the cursor, the bounded ring surviving a restart, a failing store, and that no key, session, email, IP, id, query string, error text, embedding or image reaches a span |
| `tests/test_camera_frames.py` | `POST /telemetry/frames`: a visit becomes a parent span with its sampled frames as children at their offsets and real durations; unknown keys, strings and non-numbers dropped, numbers clamped, frames capped per kind, junk and oversized posts refused, rate limits per IP and in all |
| `tests/test_pull_spans.py` | The puller against the app and a stub collector: forwards, moves the cursor only on success, never calls Smilebox when the collector is down, never follows a redirect with the key |
| `analytics/neon.ts`    | Neon project policy (`neon init` / `neon deploy`); `.env.local` it writes is gitignored |
| `tests/capture_browser.cjs` | Capturing into a shared box: the first auto capture's notice pauses auto capture until "Got it", later ones show "Added. Others can see it.", "Your smiles this visit" removes with each smile's own token, and the on-device box shows none of it (Playwright, API stubbed, fake camera) |
| `tests/guest_view_browser.cjs` | "View as a guest" on an owner's device: the about card with no owner controls, an upload as a member with the public join key, "Back to my view", localStorage unchanged throughout, and Sign out dropping the session (Playwright, API stubbed, fake camera) |
| `tests/umami_browser.cjs` | Usage counts: no Umami script while `UMAMI_WEBSITE_ID` is empty, and with it set no box id or key reaches Umami and the on-device box sends no smile; the `perf` summary is sent once with only its whitelisted fields, and without `smile_ms` in the on-device box; the frame sample is posted once as text/plain with only its fields, the frames above the P90 and 3 around the P50 and P10, and not at all under Do Not Track (Playwright, all network stubbed) |

## Run the tests

```bash
uv run python faces.py   # once: downloads the two face models (~39 MB) to ~/.cache/smilebox-faces, checking their hashes
uv run pytest
```

That includes `ty check` (`tests/test_types.py`). New and changed Python is fully type-annotated.

## Deploy

Needs the Modal CLI logged in (`uvx modal token new`), a Modal Secret named `smilebox-creator` holding `SMILEBOX_CREATOR_SECRET` (the break-glass key that may create boxes), `smilebox-auth` holding `SMILEBOX_CREATOR_EMAILS` (comma-separated accounts that may create boxes), and `smilebox-guest` holding `SMILEBOX_GUEST_SALT` (keys the guest tags; make it once and never change it, or every "My smiles" link is lost):

```bash
uvx modal secret create smilebox-creator --from-json creator.json   # {"SMILEBOX_CREATOR_SECRET": "..."}
uvx modal secret create smilebox-auth SMILEBOX_CREATOR_EMAILS=you@example.com
uvx modal secret create smilebox-guest SMILEBOX_GUEST_SALT="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"   # once, ever
MODAL_IMAGE_BUILDER_VERSION=2025.06 uvx modal deploy modal_app.py
```

Sign-in uses Neon Auth on the Neon project's `production` branch (`NEON_AUTH_URL` in `server.py`). The branch must list the API (`https://idvorkin--smilebox.us-east.modal.run`) as a trusted domain and have email-and-password sign-up off; see [docs/design.md](docs/design.md#signing-in-owners-co-managers-and-optionally-guests).

The server won't start without `SMILEBOX_GUEST_SALT` (at least 32 characters), so create the secret before the first deploy that needs it. Order for this change: **page first** (push to `main`; it copes with the old server: no `country`, a 404 on `/me/smiles`), so devices see the about card's flag wording before any country is stored; then create `smilebox-guest`; then deploy the server.

**Face grouping (this change).** Order: **page first** (push to `main`: it bumps the about card to consent version 3, and copes with an older server, which sends no person ids), then deploy the server (the image build downloads the two models and fails on a wrong hash), check `/health` answers `"faces": true`, then group the smiles already in a box with the owner-only backfill. For the shared Smilebox, on Igor's dev box (the owner key never reaches the command line or the screen):

```bash
grep 'box=NtEquRJ9fJYt1MpW#' ~/.config/smilebox/owner-links | sed -nE 's/.*[#&]owner=([A-Za-z0-9_-]+).*/X-Box-Key: \1/p' | head -1 | curl -s -X POST -H @- https://idvorkin--smilebox.us-east.modal.run/boxes/NtEquRJ9fJYt1MpW/faces/backfill
```

It answers `{"grouped": N, "failed": F, "remaining": R}`; run it again while `remaining` is above 0 (40 smiles a call; a smile that fails 3 times is given up). Smiles uploaded without the page's `X-Consent: 3` (tabs opened before the page update) are never grouped.

After a deploy, `curl https://idvorkin--smilebox.us-east.modal.run/health` should answer `"geo": true` and `"faces": true` (the DB-IP file loaded and matched its pinned hash); then one upload from a phone should show its flag. To update the DB-IP file, follow the steps at the top of `geo.py`.

The creator account sees "Make a shared box" once signed in. Break-glass: the creator unlocks it on a device by opening `https://idvorkin-ai-tools.github.io/smilebox-box/?local=1#creator=<secret>` once (the button lives in the local box).

Usage counts (Umami on Modal, data on Neon). Needs the Neon CLI signed in; run in `analytics/`:

```bash
npx -y neon@latest deploy --no-env-pull   # neon.ts -> Neon; first time, plain `neon deploy` writes .env.local
uv run python make_secret.py              # .env.local -> Modal Secret smilebox-umami (prints no values)
MODAL_IMAGE_BUILDER_VERSION=2025.06 uvx modal deploy umami_modal.py
```

The Umami image is Alpine, so the Modal image adds Alpine's own Python. It scales to zero; a cold start (start script, migration check, Neon wake) takes 20 to 30 seconds (a minute on the first deploy), and the tracker's request waits for it. To bump Umami, change `UMAMI_IMAGE`, redeploy, and diff the server's `/script.js` against `vendor/umami.js` (payload and `/api/send` must still match).

The sign-in browser test: `NODE_PATH=<dir with playwright>/node_modules node tests/auth_browser.cjs`. Preview the page locally with `python3 -m http.server 4613` and open `http://localhost:4613/` (localhost is in the server's CORS list). The usage-count test: `NODE_PATH=<dir with playwright>/node_modules node tests/umami_browser.cjs`. The capture test: `NODE_PATH=<dir with playwright>/node_modules node tests/capture_browser.cjs [screenshot.png]`. The flags test: `NODE_PATH=<dir with playwright>/node_modules node tests/flags_browser.cjs [shot-prefix]`. The guest sign-in test: `NODE_PATH=<dir with playwright>/node_modules node tests/guests_browser.cjs [screenshot.png]`. The e2e test: `PAGE=http://localhost:4613/ CLIP=<face>.y4m NODE_PATH=<dir with playwright>/node_modules node tests/e2e_browser.cjs`; it never uploads to the shared Smilebox (its upload is blocked, and the owner view is mocked).

## Pull the server's spans (Igor's dev box)

```bash
analytics/pull_spans.py              # one pull: collector down -> exits 0 without calling Smilebox
analytics/pull_spans.py --every 900  # every 15 minutes until stopped
```

It reads the shared Smilebox's owner key from `~/.config/smilebox/owner-links` (never printed; it refuses redirects, so the key goes to Smilebox only), fetches `/telemetry/spans` from where it left off (cursor in `~/.local/state/smilebox/spans-since`), and posts the OTLP-JSON to `http://127.0.0.1:4318/v1/traces` (`SMILEBOX_OTLP_ENDPOINT` to change it). **Each poll wakes the web container**, and a poll more often than every 5 minutes keeps it from ever scaling to zero; the ring holds ~5,000 spans, so a slow poll loses nothing at Smilebox's traffic.

## API

Every box call sends its key in the `X-Box-Key` header: the join key (view and add) or the owner key (everything). A signed-in owner or co-manager sends `X-Session` instead of (or as well as) a key; "owner" and "manager" below include those accounts.

| Method and path                      | Who                            | Does                                                                                     |
| ------------------------------------ | ------------------------------ | ---------------------------------------------------------------------------------------- |
| `POST /boxes`                        | creator (`X-Creator-Key`, or a creator account's `X-Session`) | Makes a box; returns `box_id`, `join_key`, `owner_key`. Made by the account, it is also owned by it |
| `GET /boxes/{id}/smiles`             | member, manager or owner       | Lists smiles (`id`, `created`, `country` when known; managers also get `person`, an anonymous per-box id) in interleaved order: round-robin across people, the largest group first, newest first within each, smiles with no face as one more group. Also your role (`member`, `manager`, `owner`), the cap and when the box expires; owners also get `managers` |
| `POST /boxes/{id}/smiles`            | member or owner                | Adds a JPEG (body is the image, at most 200 KB); the server notes the uploader's country from their IP (the code only) and, with `X-Consent: 3`, groups it by face |
| `GET /boxes/{id}/smiles/{smile}`     | member or owner                | The image                                                                                |
| `DELETE /boxes/{id}/smiles/{smile}`  | owner or manager               | Deletes one smile                                                                        |
| `DELETE /boxes/{id}/smiles/{smile}/undo` | the uploader (box key + `X-Undo-Token`) | "Remove my smile": within an hour of the upload, with the single-use token the upload returned |
| `PATCH /boxes/{id}`                  | owner or manager               | Sets `max_smiles` (1 to 500, default 100) and `when_full` (`reject` or `drop_oldest`)    |
| `POST /boxes/{id}/join-key`          | owner or manager               | New join key; the old one stops working                                                  |
| `DELETE /boxes/{id}`                 | owner                          | Deletes the box and every smile in it                                                    |
| `POST /telemetry/frames`             | anyone (no key; 30 an hour per IP, 120 an hour in all) | One visit's camera timing from the page (text/plain JSON, at most 4 KB): the `perf` summary plus `p10_ms`, `wall_ms` and up to 26 `{sample, at_ms, ms}` frames; recorded as spans, unknown keys and values dropped. Answers 204 |
| `GET /telemetry/spans?since=<cursor>` | the shared Smilebox's owner key (not an account) | The server's timing spans ingested after `since` (0: all kept, up to ~5,000) as OTLP-JSON; `X-Next-Since` is the next cursor |
| `POST /boxes/{id}/faces/backfill`    | owner                          | Groups up to 40 smiles never looked at for a face, oldest first; answers `{grouped, failed, remaining}`. `?regroup=1` also redoes every person id in the box from the stored embeddings and adds `regrouped` |
| `PATCH /boxes/{id}/managers`         | owner                          | `{email, role}`: role `manager` or `owner` adds, `null` removes. Signed in with the owner key, your own email as owner links the box to your account |
| `POST /auth/code`                    | anyone (rate-limited)          | Emails a sign-in code to `{email}`                                                       |
| `POST /auth/code/verify`             | anyone (rate-limited)          | `{email, code}` → `{session, email, creator}`                                            |
| `POST /auth/google`                  | anyone (rate-limited)          | `{return_to, nonce}` → `{url}` to open; comes back to `return_to#session=…&nonce=…`      |
| `GET /me`                            | signed in                      | `{email, creator, boxes: [{id, role, created}]}`                                         |
| `GET /me/smiles`                     | signed in                      | The smiles this account took while signed in, every box, newest first: `[{box, id, created, country}]` |
| `GET /me/smiles/{box}/{smile}`       | signed in, the smile's taker   | The image                                                                                |
| `DELETE /me/smiles/{box}/{smile}`    | signed in, the smile's taker   | Removes it, any time; anything not yours is a 404                                        |
| `DELETE /auth/session`               | signed in                      | Signs out                                                                                |

## Follow-ups

- **Pages off a box.** Igor's idea was "set up a site, join a box, and have all the pages off of that". Today there is one page. Next candidates: a slideshow page for a TV at a party (`/smilebox/show?box=…`), and a print/contact-sheet page for the owner.
- **Owner recovery.** A box linked to an owner's account is recoverable by signing in. A key-only box still lives only in the creator's localStorage and the "Copy owner link"; lose both and it can't be managed (it still expires after 30 idle days).
- **Persistent rate limits.** The limiter is in memory, so a container restart resets it. Fine at this scale; move it to a Modal Dict if abuse ever shows up.
