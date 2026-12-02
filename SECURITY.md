# Security

## Reporting a problem

Open an issue on this repo for anything that doesn't expose people's data. For anything that does (a way to read or delete a box you don't hold a key for, a leaked key), open an issue saying only "security report, please contact me" and wait for a reply before sharing details.

## The shared Smilebox is public

The bare site (https://idvorkin-ai-tools.github.io/smilebox-box/, no `?box=`) opens one box, `NtEquRJ9fJYt1MpW`, the shared Smilebox. Its join key sits in a config block in `index.html` (`DEFAULT_BOX`), so **anyone who visits can see every smile in it and add one**. That is the point: it's the box Igor shares around. Everything below about join keys being secret does not apply to this box.

- What still protects it: the about card (nothing is captured or uploaded until "Join the box"), "Remove my smile" (offered for 10 seconds, and for an hour under "Your smiles this visit"), the first-auto-capture notice, the cap (100 smiles) with the full policy set to refuse, so nobody can push other people's smiles out, the per-IP rate limits, and the owner's delete button.
- The owner key for this box is not in the site. Only Igor's device (localStorage) and his owner link hold it.
- **If it's abused:** the owner opens the box, taps "New join link" (every copy of the old key stops working at once), copies the new `k` from the join link into `DEFAULT_BOX.join` in `index.html`, and commits. **A rotation needs a site commit**: until the new build is on Pages, the bare site can't open the box and visitors fall back to the local box. The owner can also delete individual smiles, lower the cap, or delete the box.
- The box never expires: its id is in `PERMANENT_BOXES` in `server.py` (Igor, 2026-12-02). It is still capped and its owner can still delete smiles.
- `?local=1` (and "Use it on my own (nothing uploaded)" on the about card) is the on-device box: smiles stay in IndexedDB and nothing is uploaded.

## What's being protected

| Asset           | Why it matters                                                                                       |
| --------------- | ---------------------------------------------------------------------------------------------------- |
| Smiles (JPEGs)  | Photos of people's faces, often at private gatherings. The most sensitive thing here.               |
| Smile countries | The two-letter country each smile was uploaded from, shown as a flag to everyone who sees the smile |
| Join keys       | Anyone holding one sees every face in that box and can add photos to it (the shared Smilebox's join key is public on purpose) |
| Owner keys      | Delete any smile or the whole box, change the cap, replace the join link                             |
| Creator key     | Make new boxes, which is what stops strangers using this as free photo storage                       |
| Smilebox sessions | A signed-in session: whatever its account may do on the boxes it manages, plus seeing and removing the smiles it took |
| Guest tags      | On each smile taken signed in: HMAC-SHA256 of the box id and the account under `SMILEBOX_GUEST_SALT`. With the salt, the operator could tell whose smile it is |
| Guest salt      | Modal Secret `smilebox-guest`. Lose it and every "My smiles" link is gone; leak it with the Volume and tags can be matched to emails |
| Manager emails  | Who owns or co-manages a box (stored in that box's `meta.json`, shown only to its owners)           |

## Actors

- **Igor**: holds the creator key and the owner keys of the boxes he makes; his account (the email in Modal Secret `smilebox-auth`) may make boxes.
- **Co-managers**: people an owner added by email. They sign in with Google or an emailed code and help moderate.
- **Signed-in guests**: anyone who chose to sign in (it is optional). They are members of the boxes whose join links they hold, exactly as before, and can also see and remove the smiles they took while signed in. Signing in gives no role on any box.
- **Members**: people Igor shared a join link or QR with, and anyone who opens the bare site (the shared Smilebox). Trusted to see the box, not to moderate it.
- **Someone who got a join link second-hand**: a forwarded link or a photographed QR. Indistinguishable from a member; the answer is the owner's "New join link".
- **Strangers on the internet**: hold no key to any box except the shared Smilebox, whose join key is public (see above). For that box they are members.
- **The operator**: whoever controls the Modal workspace (Igor).

## What each key can do

|                         | none | join key | co-manager account | owner key or owner account | creator key or creator account |
| ----------------------- | ---- | -------- | ------------------ | -------------------------- | ------------------------------ |
| make a box              |      |          |                    |                            | yes                            |
| list and view smiles    |      | yes      | yes                | yes                        |                                |
| add a smile             |      | yes      | yes                | yes                        |                                |
| delete a smile          |      |          | yes                | yes                        |                                |
| change cap / when full  |      |          | yes                | yes                        |                                |
| new join link           |      |          | yes                | yes                        |                                |
| delete the box          |      |          |                    | yes                        |                                |
| add/remove co-managers and owners |  |      |                    | yes                        |                                |

Any signed-in account, guest or not, can also list, see and remove **the smiles it took while signed in**, in any box, with no box key and no time limit (`/me/smiles`). Nothing else: no listing, no other smile, no settings.

The creator key and the creator account do not open existing boxes; a box made by the creator account is owned by it. A request's role is the best of what its box key and its session open; wrong key, wrong account and too low a role all answer the same 403.

## How keys are made, stored and compared

- Generated server-side with `secrets.token_urlsafe`: 24 bytes for join keys, 32 for owner keys; box ids are 12 bytes.
- Only SHA-256 hashes of join and owner keys are stored. Unsalted is deliberate: the keys are random, so there is no dictionary to precompute.
- Compared with `hmac.compare_digest` on the hashes, so timing doesn't leak how much of a guess was right.
- The creator key is a Modal Secret; the server holds it in memory and compares its hash the same way. If it's unset, creation is refused.
- In transit: HTTPS only, keys in request headers (`X-Box-Key`, `X-Creator-Key`), never in URLs the server sees.
- In the browser: keys arrive in the URL fragment (except the shared Smilebox's public join key, which is in the page itself) (never sent to servers or in `Referer`), are moved to localStorage and stripped from the address bar on load. The page sets `referrer: no-referrer`.
- "View as a guest" is a sessionStorage flag for one tab (the account panel, or a link in the owner view). While it is on the page loads no stored key, creator key or session and writes none back, so it behaves as a new visitor's page would; the keys stay in localStorage untouched. It is a convenience for seeing the guest experience, not a security boundary: any script on the origin can still read localStorage.
- A link's keys are trusted only as far as the server vouches for them: a key is stored as an owner key only if the server answers `role: owner` for it, a link can't replace a stored key unless the new one works, and a link can't replace the creator key without a confirmation.
- Every script the page runs is served from this repo: MediaPipe Tasks Vision 1.2.3 (from the npm tarball, checked against the registry's sha512), qrcode-generator 1.4.4 (checked against cdnjs's SRI hash), and the Umami Cloud tracker (`vendor/umami.js`, fetched from https://cloud.umami.is/script.js on 2026-12-02, sha256 `417a0b92f86899cb94acadcfabc431f1dbff2cb8d2b131f029580e3fd26713dd`) are vendored under `vendor/`. The page still loads the Fredoka font CSS from Google Fonts, the face model file from `storage.googleapis.com`, and the sample images from GitHub; none of those run code.
- The IP-to-country database is DB-IP Country Lite ([db-ip.com](https://db-ip.com), CC BY 4.0, credited in the page footer), the December 2026 file (`vendor/dbip-country-lite-2026-12.mmdb.gz`, downloaded 2026-12-02). Its unpacked sha256 is pinned in `geo.py` (`83d74f5ddede7aa8a842e4025318f5428e06db969593a9210b92c80b17c09c1d`) and checked when the server starts; DB-IP's published SHA1 for that file, `4b021e5c70e810a04ef3eee0eafe85b4b232dd9c`, matched. A file that doesn't match turns flags off (`/health` answers `"geo": false`); uploads still work. It is read by `maxminddb` 3.3.0, pinned like the other server dependencies.
- Usage counts: anonymous, cookieless usage counts via [Umami](https://umami.is) 3.5.0, self-hosted: the Umami server runs on Igor's own Modal account (`analytics/umami_modal.py`, `https://idvorkin--smilebox-umami.us-east.modal.run`) and keeps its data in Igor's Neon Postgres (database `umami`). No third-party analytics service is involved. It counts page views and four events: `join`, `smile`, `undo` and `box_created`, each tagged at most with the kind of box (`shared` or `private`). The on-device box (`?local=1`) sends no `smile` event, so "nothing uploaded" holds for its smiles; opening it still counts a page view of the bare path. No faces, keys or box ids are sent: the script drops the query string and fragment, and the page's `smileboxUmamiBeforeSend` hook rewrites every payload to the bare page path and the referring site's origin and drops any other event or property. It honours Do Not Track. Who sees what: the Modal container that receives `/api/send` sees each visitor's IP address and user agent, as any web host would; Umami uses the IP only in memory, to look up country/region/city and to hash an anonymous session id with a rotating salt, and does not store it. Neon stores the derived rows (path, referrer origin, browser, OS, device, screen size, language, coarse location, event names and box kinds). Only Igor can log in to the dashboard; the admin login lives outside the repo. The website ID in `index.html` is public by design, so anyone can post made-up counts; treat the numbers as indicative. Keep `UMAMI_SCRIPT` on the vendored copy: a script served by the Umami host is code this repo doesn't pin.

## Sign-in

- **Optional for everyone, never needed to join.** Joining is still a link or QR code and nothing else. Guests may sign in to find and remove their smiles later; owners and co-managers sign in to manage boxes. The same session does both.
- **No passwords.** Google, or a code emailed to the address. Email-and-password sign-up is off on the Neon branch (`neon neon-auth config email-password update --enabled false`), because with it anyone could register a co-manager's address unverified, and a password set before the real person verified could keep working afterwards.
- **The page never talks to Neon.** Safari drops Neon's third-party session cookie, so `server.py` (via `neon_auth.py`) makes every Neon Auth call server-to-server from the API's own origin, which is the branch's only trusted domain (localhost is switched off too: `neon neon-auth domain allow-localhost disable`). Neon's cookies exist on the server only for one sign-in, and the server signs out of the Neon session as soon as it has the JWT.
- **The JWT is checked before anything is trusted:** fetched from Neon's `get-session`, verified against the branch's JWKS (`<auth URL>/.well-known/jwks.json`, a fixed URL in `server.py`; keys refetched at most every 5 minutes for an unknown `kid`), `alg` EdDSA only, issuer and audience the auth URL's origin, `exp` checked, `emailVerified` must be `true`, `banned` must not be. The identity is the lowercased email.
- **Smilebox sessions:** 32 random bytes from `secrets.token_urlsafe`, stored only as a SHA-256 hash in `auth/sessions.json` on the Volume, 30 days, sent as `X-Session` (a header, never a URL the server logs). Sign-out deletes the hash. The page keeps the session in localStorage next to the box keys.
- **Google's way back:** the redirect after Google goes only to the Smilebox page itself (`SITE_URL`, with no query but `?local=1` or `?box=<id>`; checked when the sign-in starts), never another page on the same origins, because only this page's script checks the nonce and strips the fragment. It carries the session in the URL fragment, with `Referrer-Policy: no-referrer` and `Cache-Control: no-store`. The page accepts it only with the nonce it stored in sessionStorage when it started, so a crafted link can't sign someone into another person's account, and it revokes a session that arrives without its nonce. The pending sign-in is single use and lasts 10 minutes; one IP has at most 3 in flight, and when 1000 are in flight the oldest goes, so a flood can't lock others out.
- **Codes through Smilebox are limited:** at most 3 codes per address per 15 minutes, 200 codes an hour in all (so `+tags` and Gmail dots don't multiply one inbox), and 20 sign-in calls per IP an hour. These limits bind only calls through this server: the Neon Auth URL is public, so someone can call Neon directly, where Neon's own rate limits are what apply. Codes are checked by Neon, stored there hashed, and a code dies after 3 wrong tries (checked live 2026-12-02: the fourth try answers `TOO_MANY_ATTEMPTS`). A code sign-in marks the address verified; Better Auth's change-email can't leave an unproven address marked verified (a verified user must confirm the new address).
- **Sessions are bounded:** at most 10 per address (the oldest goes) and 10,000 in all; when full, the oldest session of an account that can't make boxes goes, so throwaway sign-ins can never sign the creator out.
- **`/me` can't stall boxes:** it reads box files without the server lock and has its own limit (30 a minute per IP).
- **Co-managers** can delete smiles, change the cap and make a new join link; they can't delete the box, see the owner link, or change who manages it. Removing one ends their manager role on their next request, but **not a join link they hold**: a co-manager who made a new join link keeps it, and with it member access (see every smile, add one). After removing someone, also tap "New join link". At most 20 people manage one box.
- **Old owner links keep working**, and the creator key stays as the break-glass way to make boxes.

## My smiles (signed-in guests)

- **What a smile carries.** A smile uploaded with a valid session gets a guest tag in the box's `meta.json`: `HMAC-SHA256(SMILEBOX_GUEST_SALT, box_id + "\n" + email)`, hex. Never the email, and different in every box, so tags can't be matched across boxes or to an account without the salt. The salt is a Modal Secret (`smilebox-guest`), not on the Volume, so a copy of the Volume alone can't tie smiles to the emails in `auth/sessions.json`. It must be at least 32 characters; with none set, nothing is tagged and `/me/smiles` answers 503.
- **The account is its verified email**, as everywhere in Smilebox (Google and a code to the same address are one account). So legacy sessions work, and a smile follows the address, not a Neon user id.
- **Nothing returns the tag.** Box listings, upload answers and `/me/smiles` carry only ids, times, countries and a `mine` flag on the uploader's own upload answer. Owners and co-managers can't see who took a smile.
- **The routes:** `GET /me/smiles` (scans every box's `meta.json`, lock-free like `/me`, 30 a minute), `GET /me/smiles/{box}/{smile}` (the image; `no-store`, `nosniff`) and `DELETE /me/smiles/{box}/{smile}`. They need a session and nothing else, and check only the smile's tag (with `hmac.compare_digest`). Unknown box, expired box, bad id, someone else's smile and an untagged smile all answer the same 404 and count as denied requests; successes count against their own limit (300 a minute). Both limits apply per IP and per account, so one session spread over many addresses is still held to them.
- **Guests get no box powers.** The session's role on a box still comes only from that box's `managers`; a guest session with no key gets 403 on every box route, the same as before. A co-manager who is a guest in another box has their manager role in the first and only their own smiles in the second.
- **Managers' captures aren't tagged, and removal strips tags.** Only an upload whose role in the box is plain member is tagged; one from an owner or co-manager (by key or by account) gets no tag, since they can delete any smile there anyway. Removing someone who was in `managers` deletes every tag of theirs in that box (an email that was never there strips nothing, so an owner can't orphan a guest's smiles). So a co-manager who ran the box signed in on their phone, auto capture on, can't keep other guests' faces after the owner removes them and makes a new join link.
- **Taking back a smile doesn't keep a box alive.** `DELETE /me/smiles/…` writes `meta.json` without touching `last_activity`, so someone without a key can't hold off a box's idle expiry.
- **No time limit, and no box key.** That is the point: the hour-long undo token (signed-out guests, "Your smiles this visit") stays as it was. It also means **a new join link doesn't cut a guest off from their own smiles**: they can still see and remove the ones they took. They can't see anyone else's.
- **Owners still win.** An owner or co-manager can delete a tagged smile like any other; deleting or expiring the box removes its smiles and tags.

## Country flags

- At upload the server looks up the client's IP address (`request.client.host`, the real peer on Modal; see the design doc) in the DB-IP file it carries. The lookup is a local call: no address is sent anywhere.
- Only the two-letter ISO code is kept, in the box's `meta.json` next to the smile id. The IP address is never written to disk or returned in a response (a test uploads from a known address and scans every file and response for it). As before, the in-memory rate limiter holds client IPs for its window.
- The code is shown as a flag on the smile to everyone who can see the box, and the about card says so. It is the country of the network, not the person: a VPN or a roaming phone shows somewhere else, and private or unknown addresses get no flag. Smiles from before this change have none.
- Deleting a smile (owner, undo, a full box letting the oldest go) deletes its country with it.

## Consent

- Anyone opening a box link, or the bare site, on a new device sees the about card ("Your smile will be shared with everyone who has this box's link, with a flag for the country you're in"; for the shared Smilebox, "your smile will be shown to everyone who opens this site, with a flag …") and nothing is captured or uploaded until they tap "Join the box". Only a key the server confirms as the owner's skips the card. When the card's promise changes (`CONSENT_VERSION` in `index.html`; 2 = the country flag), a device that joined under older words sees the card again before its next upload.
- Auto capture never uploads to someone else's box until the person has tapped on this visit (Join, or the Auto capture switch), even if they left it on in the local box.
- The first auto capture in a shared box on a device shows a notice next to the camera ("Your smile was added to this Smilebox. Everyone with the box's link can see it.") with "Remove my smile" and "Got it", and auto capture pauses until it goes, so a first smile never goes in unnoticed. Later captures show "Added. Others can see it." beside the remove button.


## Abuse limits

- Bodies: a declared `Content-Length` over 201 KB is refused before anything reads it, and handlers that read a body stop at their own cap (200 KB for a smile, 1 KB for settings) on the bytes actually received.
- Order of work for an upload: key check, then room in the box, then read the body, then decode. A stranger never gets a body read, and a full box never gets a decode.
- Uploads: must start with JPEG magic bytes, contain at most 16 scans (a 200 KB file can hold ~14,000, which takes seconds to decode), decode as JPEG and be at most 1024 px a side. Then they are re-encoded, which drops EXIF (including GPS), comments, ICC/XMP and anything appended. Decoding runs in a worker thread, not on the event loop.
- Per box: owner-set cap of 1 to 500 smiles (default 100). Full boxes refuse uploads unless the owner chose "let the oldest go".
- Server-wide: at most 2000 boxes.
- Per IP: 10 box creations an hour, 60 writes and 600 reads a minute counted only after the key checks out, and a separate 60 a minute for requests with a missing or wrong key, so a stranger on the party Wi-Fi can't use up the guests' write budget.
- Expiry: a box and its smiles are deleted 30 days after its last activity, and 90 days after it was made however busy it is. Boxes listed in `PERMANENT_BOXES` (only the shared Smilebox) never expire.
- CORS allows only the Smilebox site (`idvorkin-ai-tools.github.io`), idvork.in and localhost. That stops other websites from driving a visitor's browser; it does nothing against scripts, which is why every route needs a key.
- Image responses set `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`, so a deleted smile doesn't live on in browser caches.
- The deployed image pins FastAPI, Starlette, Pillow, PyJWT, cryptography and maxminddb to the versions in `uv.lock`.

## What the operator can see

Anyone with access to the Modal workspace can read the Volume, which means every smile in every box with its country code and guest tag, the emails of each box's owners and co-managers, and the email of every signed-in session (guests included) in `auth/sessions.json`. They can also read the Modal Secrets, so with `SMILEBOX_GUEST_SALT` they could compute which signed-in account took a smile. They can also see request logs (method, path, status, timing), which contain box ids and smile ids but never keys or sessions; a 200 on `/me/smiles/{box}/{smile}` shows that smile was taken signed in. Modal itself, as the host, can see the same. Anyone with access to the Neon project sees the sign-in accounts (emails, names, Google profile pictures) and their sign-in history; the server relays each sign-in code, so it sees codes in transit.

## Security reviews

- **2026-12-02, sign-in (branch `neon-auth`)**, an independent review of the diff. No critical or high findings. Fixed: (1, medium) the Google redirect could deliver a session to any page on an allowed origin (`https://idvork.in/…`, other org Pages sites, localhost), where nothing checks the nonce or clears the fragment: `return_to` must now be the Smilebox page, and the page revokes a session that arrives without its nonce. (2) A flood of Google starts could fill the pending table and refuse everyone: now 3 per IP and the oldest goes. (3) `/me` scanned every box under the global lock at the read limit: now lock-free with its own limit. (6) Codes to one inbox via `+tags`/dots: a global hourly cap. (7) Throwaway sign-ins could push out real sessions: per-address cap, and the creator is never evicted. Documented rather than changed: (4) a removed co-manager keeps any join link they made, (5) sessions aren't rechecked against Neon, (8) sessions share the github.io origin and the Google verifier reaches request logs (both in Known gaps).

- **2026-12-02, country flags and guest sign-in (branch `guests-flags`)**, an independent review of the diff. No critical or high findings. Fixed: (1, medium) a co-manager (or owner) whose phone ran the box signed in had every guest's smile tagged to their account and kept key-free access to those faces after being removed and the join link replaced: managers' uploads are no longer tagged, and removing someone strips their tags in that box. (2) Removing your own smile bumped the box's idle clock, so a cut-off member could keep a box from expiring: it no longer does. (3) A truncated or garbled DB-IP file raised an error the loader didn't catch and would have stopped the server: any load failure now turns flags off. (4) Devices that joined before flags never saw the new consent wording: a consent version now brings the about card back once. (5) The new routes were limited per IP only and shared `/me`'s bucket: each has its own limit, per IP and per account. (6) Stale lines in this file about undo and `/me`. Documented rather than changed: (7) a microsecond timing difference between untagged and someone else's tagged smiles (below network noise), (8) the DB hash pin sits in the same repo as the file, so it catches drift, not a malicious commit, (9) request logs show which smiles were fetched through My smiles, (10) a missing or short `SMILEBOX_GUEST_SALT` stops the server from starting (deploy order in the README), (11) identity is the email (Known gaps).

## Known gaps

- **Sign-in shares the origin's weakness.** A script on another idvorkin-ai-tools Pages site can read the stored Smilebox session just as it can read the box keys (see the next item). For a guest that session sees and removes their own smiles.
- **A tab opened before a deploy keeps the old page.** It sends no new consent check, so if the server changed first, its smiles would get a country without the flag wording. Hence the deploy order in the README: page first.
- **A device left signed in tags whoever uses it.** Smiles taken on a phone that is signed in go to that account's My smiles, whoever is smiling. An owner's or co-manager's phone running their own box isn't affected (managers' uploads aren't tagged). But a guest who signs in on someone else's phone and walks off could later see and remove smiles taken there after them, in boxes they don't manage, until the box goes; nothing tells them apart from the guest's own. The header shows the signed-in email and the "Added" line says "Also in My smiles", so it is visible; signing out ends it.
- **A smile belongs to an email address.** Whoever controls the address later (a recycled or reassigned work address) inherits its My smiles; in the shared Smilebox, which never expires, that is forever.
- **My smiles hangs on one secret.** Lose or change `SMILEBOX_GUEST_SALT` and every tag is orphaned: the smiles stay in their boxes but no account can find them (owners can still delete them).
- **Google's one-time verifier is in a URL.** Neon sends the browser to `/auth/google/callback?p=…&neon_auth_session_verifier=…`, so that query string reaches Modal's request logs. It is single use, expires in minutes and is useless without the challenge cookie the server holds, but it breaks the "nothing secret in URLs" rule.
- **A Smilebox session isn't rechecked against Neon.** It lasts 30 days from sign-in; an account banned or deleted in Neon keeps its Smilebox session until it expires or signs out. The operator can end every session by deleting `auth/sessions.json` on the Volume (or one by deleting its line).
- **Sign-in is per container.** Google sign-ins in flight live in memory; a restart or deploy mid-sign-in means "try again".
- **A device without the join link can only replace it.** Join keys are stored as hashes, so a co-manager (or an owner signed in on a new phone) who wants a QR code must make a new join link, which stops every join link already shared.
- **The site shares its origin with every idvorkin-ai-tools Pages site.** `https://idvorkin-ai-tools.github.io` is one origin, so a script on any other Pages site of that org can read Smilebox's localStorage (the stored keys, including the creator key) and can call the API cross-origin. The fix is a custom domain for this site (or serving the page from the Modal app); until then, keep the org's other Pages sites free of unpinned third-party scripts.
- **The creator key stays in localStorage** so Igor unlocks a phone once. Storing it per session would be safer and more tedious.
- **Anyone with the join link is a member.** A forwarded link or a photo of the QR works for whoever has it. Mitigation: the owner's "New join link", and keeping boxes small and short-lived.
- **Members can download smiles.** Nothing technical stops a member saving the photos they can see; deleting a smile removes it from the server, not from anyone's device.
- **A signed-out guest can take back a smile only during the visit.** (Signed in, they can also remove it later from My smiles.) The upload returns a single-use undo token that removes that one smile, with the box key, for an hour (plus 5 s grace); after that only the owner can delete it. The server stores only its hash, next to the smile. A wrong token gets a 403; a late one gets a 403 and its hash is deleted. Undo calls count against the same write limit as before. The page offers "Remove my smile" for 10 s after each capture and lists the tab's smiles under "Your smiles this visit" for the rest of the hour. It keeps the tokens in that tab's sessionStorage, never localStorage: they survive a reload and die with the tab. A script that can read the origin's storage in that tab (see the shared-origin gap) could remove those smiles, and nothing else; the box key it needs is already in localStorage. **The owner key can't be rotated**: a leaked owner link means deleting the box.
- **Owner key loss.** The owner key lives in the creating device's localStorage (and wherever the owner pasted the owner link). There is no recovery; an unmanaged box still expires.
- **Rate limits are in memory, so they are weak.** The container scales to zero after 5 idle minutes and every restart or deploy resets the counts. Someone with many IPs can also spread requests out.
- **No content moderation** beyond the owner's delete button.
- **Deploy overlap.** During a `modal deploy` an old and a new container may briefly both run. Each starts from the committed Volume, but two writers for a few seconds could lose one write.
