# smilebox-box

Shared storage for [Smilebox](https://idvork.in/smilebox): a box that captures smiles. Igor makes a box, shows its QR code, and everyone who scans it can see the smiles inside and add their own. The box's owner can delete any smile, cap the box's size, replace the join link and delete the box.

**Open it: https://idvorkin-ai-tools.github.io/smilebox-box/** opens the shared Smilebox, a public box anyone can look in and add a smile to (after a "Join the box" card). `?local=1` is the on-device version that uploads nothing. The story behind it: [idvork.in/smilebox](https://idvork.in/smilebox).

The shared box's id and join key live in the `DEFAULT_BOX` block in `index.html`. If the owner makes a new join link, paste its `k` there and commit.

Usage counts (anonymous, cookieless) go to a self-hosted [Umami](https://umami.is) on Igor's Modal, with its data in Neon Postgres: dashboard at https://idvorkin--smilebox-umami.us-east.modal.run (login in `~/.config/smilebox/umami-admin` on Igor's dev box, never in this repo). `UMAMI_WEBSITE_ID` and `UMAMI_HOST` in `index.html` point the page at it; an empty `UMAMI_WEBSITE_ID` loads nothing. No faces, keys or box ids are sent, and the on-device box sends no smile counts; see [SECURITY.md](SECURITY.md).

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
| `server.py`            | The whole API: storage, auth, limits, CORS. No Modal import.                      |
| `modal_app.py`         | Deploys `server.py` on one Modal container with a Volume, plus a daily expiry job |
| `tests/test_server.py` | API tests against a FastAPI `TestClient` and a temp directory                     |
| `tests/test_types.py`  | Runs `ty check` over the repo, so the test run fails on a type error             |
| `tests/e2e_browser.cjs` | Two-phone browser test of the live server through the Smilebox page (Playwright, fake camera) |
| `analytics/umami_modal.py` | The self-hosted Umami (official `ghcr.io/umami-software/umami:3.5.0` image) on Modal, app `smilebox-umami` |
| `analytics/make_secret.py` | Builds the Modal Secret `smilebox-umami` (Neon URLs, `APP_SECRET`) from `analytics/.env.local` without printing values |
| `analytics/neon.ts`    | Neon project policy (`neon init` / `neon deploy`); `.env.local` it writes is gitignored |
| `tests/umami_browser.cjs` | Usage counts: no Umami script while `UMAMI_WEBSITE_ID` is empty, and with it set no box id or key reaches Umami and the on-device box sends no smile (Playwright, all network stubbed) |

## Run the tests

```bash
uv run pytest
```

That includes `ty check` (`tests/test_types.py`). New and changed Python is fully type-annotated.

## Deploy

Needs the Modal CLI logged in (`uvx modal token new`) and a Modal Secret named `smilebox-creator` holding `SMILEBOX_CREATOR_SECRET`, the key that may create boxes:

```bash
uvx modal secret create smilebox-creator --from-json creator.json   # {"SMILEBOX_CREATOR_SECRET": "..."}
MODAL_IMAGE_BUILDER_VERSION=2025.06 uvx modal deploy modal_app.py
```

The creator unlocks "Make a shared box" on a device by opening `https://idvorkin-ai-tools.github.io/smilebox-box/?local=1#creator=<secret>` once (the button lives in the local box).

Usage counts (Umami on Modal, data on Neon). Needs the Neon CLI signed in; run in `analytics/`:

```bash
npx -y neon@latest deploy --no-env-pull   # neon.ts -> Neon; first time, plain `neon deploy` writes .env.local
uv run python make_secret.py              # .env.local -> Modal Secret smilebox-umami (prints no values)
MODAL_IMAGE_BUILDER_VERSION=2025.06 uvx modal deploy umami_modal.py
```

The Umami image is Alpine, so the Modal image adds Alpine's own Python. It scales to zero; a cold start (start script, migration check, Neon wake) takes 20 to 30 seconds (a minute on the first deploy), and the tracker's request waits for it. To bump Umami, change `UMAMI_IMAGE`, redeploy, and diff the server's `/script.js` against `vendor/umami.js` (payload and `/api/send` must still match).

Preview the page locally with `python3 -m http.server 4613` and open `http://localhost:4613/` (localhost is in the server's CORS list). The usage-count test: `NODE_PATH=<dir with playwright>/node_modules node tests/umami_browser.cjs`. The e2e test: `PAGE=http://localhost:4613/ CLIP=<face>.y4m NODE_PATH=<dir with playwright>/node_modules node tests/e2e_browser.cjs`; it never uploads to the shared Smilebox (its upload is blocked, and the owner view is mocked).

## API

Every box call sends its key in the `X-Box-Key` header: the join key (view and add) or the owner key (everything).

| Method and path                      | Who                            | Does                                                                                     |
| ------------------------------------ | ------------------------------ | ---------------------------------------------------------------------------------------- |
| `POST /boxes`                        | creator (`X-Creator-Key`)      | Makes a box; returns `box_id`, `join_key`, `owner_key`                                   |
| `GET /boxes/{id}/smiles`             | member or owner                | Lists smile ids (newest first), your role, the cap and when the box expires              |
| `POST /boxes/{id}/smiles`            | member or owner                | Adds a JPEG (body is the image, at most 200 KB)                                          |
| `GET /boxes/{id}/smiles/{smile}`     | member or owner                | The image                                                                                |
| `DELETE /boxes/{id}/smiles/{smile}`  | owner                          | Deletes one smile                                                                        |
| `DELETE /boxes/{id}/smiles/{smile}/undo` | the uploader (box key + `X-Undo-Token`) | "Remove my smile": within 10 s of the upload, with the single-use token the upload returned |
| `PATCH /boxes/{id}`                  | owner                          | Sets `max_smiles` (1 to 500, default 100) and `when_full` (`reject` or `drop_oldest`)    |
| `POST /boxes/{id}/join-key`          | owner                          | New join key; the old one stops working                                                  |
| `DELETE /boxes/{id}`                 | owner                          | Deletes the box and every smile in it                                                    |

## Follow-ups

- **Pages off a box.** Igor's idea was "set up a site, join a box, and have all the pages off of that". Today there is one page. Next candidates: a slideshow page for a TV at a party (`/smilebox/show?box=…`), and a print/contact-sheet page for the owner.
- **Owner recovery.** The owner key lives in the creator's localStorage and the "Copy owner link". Lose both and the box can't be managed; it still expires after 30 idle days.
- **Persistent rate limits.** The limiter is in memory, so a container restart resets it. Fine at this scale; move it to a Modal Dict if abuse ever shows up.
