# Smilebox shared boxes: design

## The idea

A smilebox shows the smiles inside it and captures new ones. A shared box puts those smiles on a server so several phones can look at and add to the same box. Joining is a QR code: scan it, read one short card about what happens to your smile, tap "Join the box".

## Three keys

| Key         | Who has it                                 | Can                                                                     | Where it travels                                                                     |
| ----------- | ------------------------------------------ | ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| creator key | Igor only                                  | make boxes                                                              | `#creator=` link once, then the device's localStorage; `X-Creator-Key` header        |
| owner key   | whoever made the box (Igor)                | everything a member can, plus delete smiles, set the cap, new join link, delete the box | localStorage on the creating device; the owner link `?box=<id>#k=<join>&owner=<owner>` |
| join key    | everyone the owner shares the QR or link with | list, view and add smiles                                               | the join link `?box=<id>#k=<join>`, then localStorage; `X-Box-Key` header            |

- Keys go in the URL **fragment**, which browsers never send to a server or put in a `Referer`. The page moves them to localStorage and strips the fragment from the address bar as soon as it loads.
- Keys go to the API in a **header**, never in a path or query string, so they stay out of access logs.
- The server stores only **SHA-256 hashes** of the join and owner keys (`meta.json`). The keys are 24 to 32 random bytes from `secrets.token_urlsafe`, so a plain hash is enough: there is nothing to brute-force. Comparison is `hmac.compare_digest` on the hashes.
- The creator key lives in a Modal Secret (`SMILEBOX_CREATOR_SECRET`). With no secret configured, nobody can create boxes.
- The owner key also works wherever the join key does.
- An unknown box and a wrong key both answer `403`, so box ids can't be probed.
- **Rotation**: `POST /boxes/{id}/join-key` replaces the join hash. Everyone holding the old link, including people who already joined, gets `403` on their next request; the page tells them to ask for a new link.

## Signing in: owners, co-managers and (optionally) guests

Keys are still how guests get in: a join link, never an account. Owners and the people helping them can also sign in, so a box can be managed from any phone without passing an owner link around. Guests may sign in too, never needing to, to find and remove their own smiles later.

- **Who signs in:** anyone who wants to; nobody has to. Two ways, both without a password: **Google**, or an **emailed code**. Password sign-up is switched off on the Neon branch, so nobody can pre-register someone else's address with a password that would outlive their later sign-in.
- **Who is who:** an account is its verified email, lowercased. Google and a code to the same address are the same person to Smilebox.
- **Roles on a box:** `member` (the join key), `manager` (a co-manager's account), `owner` (the owner key, or an owner's account). A request gets the best role among its key and its session.

|                                   | member | co-manager | owner |
| --------------------------------- | ------ | ---------- | ----- |
| see and add smiles                | yes    | yes        | yes   |
| delete smiles, cap, new join link |        | yes        | yes   |
| delete the box                    |        |            | yes   |
| add or remove co-managers/owners  |        |            | yes   |

- **Making boxes:** a signed-in account listed in `SMILEBOX_CREATOR_EMAILS` (Modal Secret `smilebox-auth`; Igor's) makes boxes it owns by account. The creator key still works as the break-glass way. Either way the new box also gets an owner key, so the owner link keeps working.
- **Old boxes:** whoever holds the owner key and is signed in taps "Link to my account" (a `PATCH /boxes/{id}/managers` with their own email as owner, authorised by the owner key).

### My smiles: guests who sign in

- A smile uploaded with a session carries a **guest tag** in the box's `meta.json`: `HMAC-SHA256(SMILEBOX_GUEST_SALT, box_id + "\n" + email)`. Not the email, and not the same in two boxes. The salt is a Modal Secret, so the Volume alone can't link a tag to the emails in `sessions.json`. The account is its email, as in the rest of sign-in, so Google and a code to one address find the same smiles.
- `GET /me/smiles` scans every box's `meta.json` (like `/me`) for this account's tag in that box. `GET` and `DELETE /me/smiles/{box}/{smile}` check only that tag: no key, no role, no time limit. Anything that isn't yours is the same 404.
- An upload from someone in the box's `managers` isn't tagged, and removing someone from `managers` strips their tags in that box, so a co-manager's phone used as the party camera never makes other guests' faces "theirs". Taking back your own smile doesn't refresh the box's idle clock.
- A guest session opens no box: roles still come only from `managers`. The page shows "My smiles" in the account panel, grouped by box, with a remove on each tile; the "Added" line after a capture says "Also in My smiles" when the upload was tagged. Signed out, a guest still has the hour-long "Your smiles this visit".

### Why the server relays to Neon Auth

Neon Auth (managed Better Auth, on the Neon project's `production` branch, database `neondb`) keeps its session in a `SameSite=None; Partitioned` cookie on `neon.tech`. The page is on `github.io`, so for the page that cookie is a third-party cookie: Chromium kept it, but WebKit dropped it (tried 2026-12-02: `/token` answered 401 after a successful sign-up), and iPhones are what Smilebox runs on. So the page never talks to Neon. `neon_auth.py` does, from the server:

1. **Email code:** `POST /auth/code` → Neon `email-otp/send-verification-otp` (type `sign-in`). `POST /auth/code/verify` → Neon `sign-in/email-otp`, which answers with Neon's session cookie.
2. **Google:** `POST /auth/google` → Neon `sign-in/social` with a callback on this server; the server keeps Neon's challenge cookie in memory for 10 minutes and the page goes to the URL it gets back. Neon sends the browser to `GET /auth/google/callback?p=…&neon_auth_session_verifier=…`, and the server swaps the verifier (with the challenge cookie) for Neon's session.
3. Either way the server then asks Neon's `get-session` for the JWT (`set-auth-jwt`), **verifies it against Neon's JWKS** (EdDSA only; issuer and audience the auth URL's origin; unexpired; `emailVerified` true; not banned), signs out of the Neon session, and makes its own **Smilebox session**: 32 random bytes, stored as a SHA-256 hash in `auth/sessions.json` on the Volume, good for 30 days. The page gets it in the response body (code) or in the URL fragment of the redirect back (Google), keeps it in localStorage and sends it as `X-Session`.
4. The Google redirect goes only to a page on the CORS origins, and carries back a nonce the page made; the page accepts the session only if the nonce matches the one it put in sessionStorage, so a link with someone else's session can't sign a visitor in as them.

### Why membership lives on the Volume, not in Neon Postgres

Who manages a box is a `managers` map (`email → owner|manager`, at most 20) in that box's `meta.json`. It is read on the same request, under the same lock, as the keys it sits next to; it is deleted with the box when the box expires or is deleted; and the web container stays the one writer of everything. Postgres would add a connection secret on Modal, a second source of truth to keep in step with box expiry, and a network hop on every request. Neon holds only the accounts. `GET /me` finds an account's boxes by reading every `meta.json` (at most 2000).

## Storage

One Modal Volume, `smilebox-data`:

```
boxes/<box_id>/meta.json          {join_hash, owner_hash, created, last_activity, max_smiles, when_full, managers,
                                   smiles: {smile_id: {country, guest, face, person}}}   only smiles that have something to note
boxes/<box_id>/<smile_id>.jpg     smile_id = <13-digit ms timestamp>-<6 hex>, so names sort newest-last
auth/sessions.json                {sha256(session): {email, created, expires}}
```

**Country flags.** At upload the server looks the client IP up in DB-IP Country Lite (`geo.py`; the file ships in the Modal image, so nothing leaves the server) and keeps only the ISO code, in `meta.json` beside the smile id. Keeping it in `meta.json` rather than a file per smile means the list every member polls stays one file read. `remove_smile` drops the entry, so every way a smile goes (owner delete, undo, drop-oldest) takes its country too; deleting or expiring a box removes the whole directory.

**Face grouping.** At upload, after `clean_jpeg`, a worker thread runs `faces.FaceEmbedder` on the re-encoded image: YuNet finds faces, the largest one (at least 24 px a side) is aligned and SFace gives 128 numbers, normalised to unit length. Then, under the storage lock, `faces.assign_person` compares it with each person already in the box by mean cosine similarity to that person's smiles (computed from the smiles still there, never stored) and takes the best match at or above `GROUP_COSINE` (0.45), else the next id. SFace's own 0.363 merged two men whose small selfies scored 0.30 to 0.39 against each other; see SECURITY.md. The backfill's `?regroup=1` redoes the whole box with `faces.regroup`, average-linkage clustering at the same threshold, so the result doesn't depend on upload order. The smile's entry gets `face` (base64 float32) and `person`; `face: null` means "looked, no face"; no `face` key means "never looked" (before this change, or the models were off or failed), which is what the backfill picks up. Keeping it in `meta.json` means `remove_smile`'s one `pop` takes the embedding along by every route a smile leaves; at ~0.7 KB a smile, a 100-smile box's `meta.json` is ~70 KB.

Only uploads whose `X-Consent` header (the about-card version the device agreed to) is 3 or more are embedded; the rest get `face: null, face_skipped: "consent"`, which the backfill also skips.

The list endpoint returns `faces.interleave(...)`: people round-robin, the largest group first, newest first within a group, smiles without a face (or not looked at) as one more group, so Igor, someone, Igor, someone, Igor instead of three Igors in a row. `smile_ids()` stays newest-first: drop-oldest depends on it. The page plays the list in the order it gets; the owner grid can "Group by person" (a per-device preference), which sorts tiles by person id and labels them "person 1", "person 2". Only managers get person ids.

The models are `opencv_zoo` files pinned by commit and sha256 in `faces.py`; the Modal image runs `python faces.py /faces` at build time, which downloads and checks them, and the server checks them again at start. With them missing, uploads still work and nothing is grouped.

The web function runs with `max_containers=1`: one process owns the Volume, so a single lock serialises writes and the in-memory rate limiter sees every request. The Volume is committed after every write. Ids are checked against strict regexes before they touch a path.

## Limits

| Limit                  | Value                                                    | Why                                                       |
| ---------------------- | -------------------------------------------------------- | --------------------------------------------------------- |
| Smile size             | 200 KB, counted on the bytes received; a larger declared `Content-Length` is refused unread | The page sends ~480 px JPEGs of 30 to 60 KB |
| Smile format           | JPEG magic bytes, ≤ 16 scans, decodes with Pillow, ≤ 1024 px a side | Then re-encoded (in a worker thread), which drops EXIF/GPS, comments and any appended data |
| Settings body          | 1 KB                                                     | Read only after the owner key checks out                  |
| Smiles per box         | owner sets 1 to 500, default 100                         | Igor's ask                                                |
| When full              | owner picks: refuse (default) or drop the oldest         | Refuse means no member can push other people's smiles out |
| Boxes on the server    | 2000                                                     | Belt and braces; creating already needs the creator key   |
| Expiry                 | 30 days after the last activity, 90 days after creation at most | Faces shouldn't sit on a server forever           |

**Expiry** is enforced twice: every request checks the box's age and deletes an expired box before answering, and `/health` sweeps every expired box at most every 6 hours. A daily Modal cron (`sweep_expired`) just calls `/health`, so the web container stays the Volume's only writer. Listing a box refreshes `last_activity` at most once an hour; adding, deleting and settings changes refresh it every time.

## Rate limits

Sliding window per client IP, per action:

| Action                         | Limit           |
| ------------------------------ | --------------- |
| create a box                   | 10 an hour      |
| writes (add, delete, settings) | 60 a minute, counted after the key checks out |
| reads (list, image)            | 600 a minute, counted after the key checks out |
| missing or wrong key           | 60 a minute     |
| sign-in calls                  | 20 an hour      |
| codes emailed to one address   | 3 per 15 minutes (per address, not per IP) |

The counts live in memory and reset whenever the container restarts (it scales to zero after 5 idle minutes), so treat them as a speed bump, not a quota. The client IP is `request.client.host`. Modal's proxy strips any `X-Forwarded-For` the client sends and gives the app the real peer address (checked live on 2026-12-01), so the app ignores forwarding headers. Several phones on one wifi share an IP, which is why the read limit is generous.

## CORS

`allow_origin_regex` matches exactly `https://idvorkin-ai-tools.github.io` (the site), `https://idvork.in`, and `http://localhost` on any port (local previews). Methods `GET POST PATCH DELETE`; headers `X-Box-Key`, `X-Creator-Key`, `X-Undo-Token`, `X-Session`, `X-Consent`, `Content-Type`. The CORS middleware is the outermost layer, so `403`, `409` and `429` reach the page with CORS headers and the page can show the reason. CORS only limits browsers; the keys are what protect the data.

## The page

`index.html` at the repo root, served by GitHub Pages at https://idvorkin-ai-tools.github.io/smilebox-box/. Plain HTML and one script; libraries from CDNs (MediaPipe Tasks Vision from jsdelivr, qrcode-generator from cdnjs, Fredoka from Google Fonts). The blog's `/smilebox` post tells the story and links here.

- Scripts are vendored under `vendor/` (MediaPipe Tasks Vision 1.2.3, qrcode-generator 1.4.4), so the page runs no third-party code it doesn't carry itself. That includes the Umami tracker (`vendor/umami.js`), which sends anonymous usage counts with no box ids or keys to Igor's self-hosted Umami on Modal (data on Neon); see [SECURITY.md](../SECURITY.md).
- `?box=<id>#k=<join>` on a new device opens the **about card**: a line about Smilebox, the consent line ("Your smile will be shared with everyone who has this box's link") and "Join the box". The camera starts only after that tap. "Not now" drops back to the local, on-device box. Only a key the server confirms as the owner's skips the card; a link's keys are stored by the role the server gives them. Auto capture stays off in someone else's box until a tap on this visit.
- The about card also says "Smilebox groups smiles by face so the slideshow mixes people. It never names anyone." (consent version 3, so devices that joined before see the card once more). The loop and the owner grid use the server's interleaved order.
- A smile with a country shows its flag (a regional-indicator emoji built from the code, after checking it is two capital letters) under the count on the looping smile and in the corner of each owner tile. The footer credits DB-IP.
- Images can't be `<img src>` URLs (they need the key header), so the page fetches each one as a blob, a smile ahead of the loop, and polls the list every 8 seconds while the tab is visible.
- After a capture in a shared box the guest sees "Remove my smile" counting down from 10 (`undo_seconds`) and the line "Added. Others can see it." The upload returned a single-use undo token; the server accepts it with the box key for an hour (`undo_window_seconds`) plus 5 s grace, for that one smile. The page keeps the tokens in the tab's sessionStorage and lists the tab's smiles under "Your smiles this visit", each with "Remove", until they expire. Against a server that doesn't send `undo_window_seconds` the list stays hidden.
- The first auto capture in a shared box on a device shows a notice on the capture side instead of the line: "Your smile was added to this Smilebox. Everyone with the box's link can see it.", with "Remove my smile (N)" and "Got it". Auto capture pauses from the capture until the notice goes ("Got it", the remove, or the 10 s running out), so a second smile can't go in unseen. `smilebox.autoNoticeSeen` in localStorage keeps it to once per device.
- The owner sees "Manage this box": a grid of every smile with a delete ×, the count against the cap, the cap and when-full settings, "New join link", "Copy owner link" and "Delete this box", and "People who manage this box" (add a co-manager by email, remove one, "Link to my account"). A co-manager sees the same view without "Delete this box", the owner link or the people list.
- "Sign in" in the header (and an optional link on the about card) opens Google or an emailed code; signed in, it shows My smiles and the boxes the account manages ("Open" works with no key on the device). A device without the join link shows "Make a join link", which replaces any join link already shared, because the server keeps only its hash.
- Without a box link the page opens **the shared Smilebox**: box `NtEquRJ9fJYt1MpW`, whose id and join key are in the `DEFAULT_BOX` block in `index.html`, public by design. A new visitor gets the same about card, worded for a public box ("shown to everyone who opens this site"). A device that holds the owner key for it goes straight to the owner view; the config never overwrites a stored owner key. An explicit `?box=` link always wins.
- `?local=1` (the about card's "Use it on my own (nothing uploaded)", and where leaving a box lands) is the local-only Smilebox it always was: smiles in IndexedDB, nothing uploaded.
- Rotating the shared Smilebox's join key ("New join link") means pasting the new key into `DEFAULT_BOX` and committing; see [SECURITY.md](../SECURITY.md).
