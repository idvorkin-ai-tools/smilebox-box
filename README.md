# smilebox-box

Shared storage for [Smilebox](https://idvork.in/smilebox): a box that captures smiles. Igor makes a box, shows its QR code, and everyone who scans it can see the smiles inside and add their own. The box's owner can delete any smile, cap the box's size, replace the join link and delete the box.

The page lives in the blog ([`_td/smilebox.md`](https://github.com/idvorkin/idvorkin.github.io/blob/main/_td/smilebox.md)). This repo is only the server: one FastAPI file, deployed on [Modal](https://modal.com).

- Live: `https://idvorkin--smilebox.us-east.modal.run` (`GET /health`)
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
| `server.py`            | The whole API: storage, auth, limits, CORS. No Modal import.                      |
| `modal_app.py`         | Deploys `server.py` on one Modal container with a Volume, plus a daily expiry job |
| `tests/test_server.py` | API tests against a FastAPI `TestClient` and a temp directory                     |
| `tests/e2e_browser.cjs` | Two-phone browser test of the live server through the Smilebox page (Playwright, fake camera) |

## Run the tests

```bash
uv run pytest
```

## Deploy

Needs the Modal CLI logged in (`uvx modal token new`) and a Modal Secret named `smilebox-creator` holding `SMILEBOX_CREATOR_SECRET`, the key that may create boxes:

```bash
uvx modal secret create smilebox-creator --from-json creator.json   # {"SMILEBOX_CREATOR_SECRET": "..."}
MODAL_IMAGE_BUILDER_VERSION=2025.06 uvx modal deploy modal_app.py
```

The creator unlocks "Make a shared box" on a device by opening `https://idvork.in/smilebox#creator=<secret>` once.

## API

Every box call sends its key in the `X-Box-Key` header: the join key (view and add) or the owner key (everything).

| Method and path                      | Who                            | Does                                                                                     |
| ------------------------------------ | ------------------------------ | ---------------------------------------------------------------------------------------- |
| `POST /boxes`                        | creator (`X-Creator-Key`)      | Makes a box; returns `box_id`, `join_key`, `owner_key`                                   |
| `GET /boxes/{id}/smiles`             | member or owner                | Lists smile ids (newest first), your role, the cap and when the box expires              |
| `POST /boxes/{id}/smiles`            | member or owner                | Adds a JPEG (body is the image, at most 200 KB)                                          |
| `GET /boxes/{id}/smiles/{smile}`     | member or owner                | The image                                                                                |
| `DELETE /boxes/{id}/smiles/{smile}`  | owner                          | Deletes one smile                                                                        |
| `PATCH /boxes/{id}`                  | owner                          | Sets `max_smiles` (1 to 500, default 100) and `when_full` (`reject` or `drop_oldest`)    |
| `POST /boxes/{id}/join-key`          | owner                          | New join key; the old one stops working                                                  |
| `DELETE /boxes/{id}`                 | owner                          | Deletes the box and every smile in it                                                    |

## Follow-ups

- **Pages off a box.** Igor's idea was "set up a site, join a box, and have all the pages off of that". Today there is one page. Next candidates: a slideshow page for a TV at a party (`/smilebox/show?box=…`), and a print/contact-sheet page for the owner.
- **Owner recovery.** The owner key lives in the creator's localStorage and the "Copy owner link". Lose both and the box can't be managed; it still expires after 30 idle days.
- **Persistent rate limits.** The limiter is in memory, so a container restart resets it. Fine at this scale; move it to a Modal Dict if abuse ever shows up.
