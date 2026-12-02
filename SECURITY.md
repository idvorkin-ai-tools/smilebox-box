# Security

## Reporting a problem

Open an issue on this repo for anything that doesn't expose people's data. For anything that does (a way to read or delete a box you don't hold a key for, a leaked key), open an issue saying only "security report, please contact me" and wait for a reply before sharing details.

## The shared Smilebox is public

The bare site (https://idvorkin-ai-tools.github.io/smilebox-box/, no `?box=`) opens one box, `NtEquRJ9fJYt1MpW`, the shared Smilebox. Its join key sits in a config block in `index.html` (`DEFAULT_BOX`), so **anyone who visits can see every smile in it and add one**. That is the point: it's the box Igor shares around. Everything below about join keys being secret does not apply to this box.

- What still protects it: the about card (nothing is captured or uploaded until "Join the box"), the 10-second "Remove my smile", the cap (100 smiles) with the full policy set to refuse, so nobody can push other people's smiles out, the per-IP rate limits, and the owner's delete button.
- The owner key for this box is not in the site. Only Igor's device (localStorage) and his owner link hold it.
- **If it's abused:** the owner opens the box, taps "New join link" (every copy of the old key stops working at once), copies the new `k` from the join link into `DEFAULT_BOX.join` in `index.html`, and commits. **A rotation needs a site commit**: until the new build is on Pages, the bare site can't open the box and visitors fall back to the local box. The owner can also delete individual smiles, lower the cap, or delete the box.
- The box never expires: its id is in `PERMANENT_BOXES` in `server.py` (Igor, 2026-12-02). It is still capped and its owner can still delete smiles.
- `?local=1` (and "Use it on my own (nothing uploaded)" on the about card) is the on-device box: smiles stay in IndexedDB and nothing is uploaded.

## What's being protected

| Asset           | Why it matters                                                                                       |
| --------------- | ---------------------------------------------------------------------------------------------------- |
| Smiles (JPEGs)  | Photos of people's faces, often at private gatherings. The most sensitive thing here.               |
| Join keys       | Anyone holding one sees every face in that box and can add photos to it (the shared Smilebox's join key is public on purpose) |
| Owner keys      | Delete any smile or the whole box, change the cap, replace the join link                             |
| Creator key     | Make new boxes, which is what stops strangers using this as free photo storage                       |

## Actors

- **Igor**: holds the creator key and the owner keys of the boxes he makes.
- **Members**: people Igor shared a join link or QR with, and anyone who opens the bare site (the shared Smilebox). Trusted to see the box, not to moderate it.
- **Someone who got a join link second-hand**: a forwarded link or a photographed QR. Indistinguishable from a member; the answer is the owner's "New join link".
- **Strangers on the internet**: hold no key to any box except the shared Smilebox, whose join key is public (see above). For that box they are members.
- **The operator**: whoever controls the Modal workspace (Igor).

## What each key can do

|                         | none | join key | owner key | creator key |
| ----------------------- | ---- | -------- | --------- | ----------- |
| make a box              |      |          |           | yes         |
| list and view smiles    |      | yes      | yes       |             |
| add a smile             |      | yes      | yes       |             |
| delete a smile          |      |          | yes       |             |
| change cap / when full  |      |          | yes       |             |
| new join link           |      |          | yes       |             |
| delete the box          |      |          | yes       |             |

The creator key does not open existing boxes.

## How keys are made, stored and compared

- Generated server-side with `secrets.token_urlsafe`: 24 bytes for join keys, 32 for owner keys; box ids are 12 bytes.
- Only SHA-256 hashes of join and owner keys are stored. Unsalted is deliberate: the keys are random, so there is no dictionary to precompute.
- Compared with `hmac.compare_digest` on the hashes, so timing doesn't leak how much of a guess was right.
- The creator key is a Modal Secret; the server holds it in memory and compares its hash the same way. If it's unset, creation is refused.
- In transit: HTTPS only, keys in request headers (`X-Box-Key`, `X-Creator-Key`), never in URLs the server sees.
- In the browser: keys arrive in the URL fragment (except the shared Smilebox's public join key, which is in the page itself) (never sent to servers or in `Referer`), are moved to localStorage and stripped from the address bar on load. The page sets `referrer: no-referrer`.
- A link's keys are trusted only as far as the server vouches for them: a key is stored as an owner key only if the server answers `role: owner` for it, a link can't replace a stored key unless the new one works, and a link can't replace the creator key without a confirmation.
- Every script the page runs is served from this repo: MediaPipe Tasks Vision 1.2.3 (from the npm tarball, checked against the registry's sha512), qrcode-generator 1.4.4 (checked against cdnjs's SRI hash), and the Umami Cloud tracker (`vendor/umami.js`, fetched from https://cloud.umami.is/script.js on 2026-12-02, sha256 `417a0b92f86899cb94acadcfabc431f1dbff2cb8d2b131f029580e3fd26713dd`) are vendored under `vendor/`. The page still loads the Fredoka font CSS from Google Fonts, the face model file from `storage.googleapis.com`, and the sample images from GitHub; none of those run code.
- Usage counts: anonymous, cookieless usage counts via [Umami](https://umami.is) 3.5.0, self-hosted: the Umami server runs on Igor's own Modal account (`analytics/umami_modal.py`, `https://idvorkin--smilebox-umami.us-east.modal.run`) and keeps its data in Igor's Neon Postgres (database `umami`). No third-party analytics service is involved. It counts page views and four events: `join`, `smile`, `undo` and `box_created`, each tagged at most with the kind of box (`shared` or `private`). The on-device box (`?local=1`) sends no `smile` event, so "nothing uploaded" holds for its smiles; opening it still counts a page view of the bare path. No faces, keys or box ids are sent: the script drops the query string and fragment, and the page's `smileboxUmamiBeforeSend` hook rewrites every payload to the bare page path and the referring site's origin and drops any other event or property. It honours Do Not Track. Who sees what: the Modal container that receives `/api/send` sees each visitor's IP address and user agent, as any web host would; Umami uses the IP only in memory, to look up country/region/city and to hash an anonymous session id with a rotating salt, and does not store it. Neon stores the derived rows (path, referrer origin, browser, OS, device, screen size, language, coarse location, event names and box kinds). Only Igor can log in to the dashboard; the admin login lives outside the repo. The website ID in `index.html` is public by design, so anyone can post made-up counts; treat the numbers as indicative. Keep `UMAMI_SCRIPT` on the vendored copy: a script served by the Umami host is code this repo doesn't pin.

## Consent

- Anyone opening a box link, or the bare site, on a new device sees the about card ("Your smile will be shared with everyone who has this box's link"; for the shared Smilebox, "your smile will be shown to everyone who opens this site") and nothing is captured or uploaded until they tap "Join the box". Only a key the server confirms as the owner's skips the card.
- Auto capture never uploads to someone else's box until the person has tapped on this visit (Join, or the Auto capture switch), even if they left it on in the local box.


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
- The deployed image pins FastAPI, Starlette and Pillow to the versions in `uv.lock`.

## What the operator can see

Anyone with access to the Modal workspace can read the Volume, which means every smile in every box. They can also see request logs (method, path, status, timing), which contain box ids and smile ids but never keys. Modal itself, as the host, can see the same.

## Known gaps

- **The site shares its origin with every idvorkin-ai-tools Pages site.** `https://idvorkin-ai-tools.github.io` is one origin, so a script on any other Pages site of that org can read Smilebox's localStorage (the stored keys, including the creator key) and can call the API cross-origin. The fix is a custom domain for this site (or serving the page from the Modal app); until then, keep the org's other Pages sites free of unpinned third-party scripts.
- **The creator key stays in localStorage** so Igor unlocks a phone once. Storing it per session would be safer and more tedious.
- **Anyone with the join link is a member.** A forwarded link or a photo of the QR works for whoever has it. Mitigation: the owner's "New join link", and keeping boxes small and short-lived.
- **Members can download smiles.** Nothing technical stops a member saving the photos they can see; deleting a smile removes it from the server, not from anyone's device.
- **A guest can take back a smile only in the first 10 seconds.** The upload returns a single-use undo token (stored only as a hash next to the smile, kept only in the page's memory) that removes that one smile within 10 s plus 5 s grace, with the box key; after that only the owner can delete it. **The owner key can't be rotated**: a leaked owner link means deleting the box.
- **Owner key loss.** The owner key lives in the creating device's localStorage (and wherever the owner pasted the owner link). There is no recovery; an unmanaged box still expires.
- **Rate limits are in memory, so they are weak.** The container scales to zero after 5 idle minutes and every restart or deploy resets the counts. Someone with many IPs can also spread requests out.
- **No content moderation** beyond the owner's delete button.
- **Deploy overlap.** During a `modal deploy` an old and a new container may briefly both run. Each starts from the committed Volume, but two writers for a few seconds could lose one write.
