# Security

## Reporting a problem

Open an issue on this repo for anything that doesn't expose people's data. For anything that does (a way to read or delete a box you don't hold a key for, a leaked key), open an issue saying only "security report, please contact me" and wait for a reply before sharing details.

## What's being protected

| Asset           | Why it matters                                                                                       |
| --------------- | ---------------------------------------------------------------------------------------------------- |
| Smiles (JPEGs)  | Photos of people's faces, often at private gatherings. The most sensitive thing here.               |
| Join keys       | Anyone holding one sees every face in that box and can add photos to it                              |
| Owner keys      | Delete any smile or the whole box, change the cap, replace the join link                             |
| Creator key     | Make new boxes, which is what stops strangers using this as free photo storage                       |

## Actors

- **Igor**: holds the creator key and the owner keys of the boxes he makes.
- **Members**: people Igor shared a join link or QR with. Trusted to see the box, not to moderate it.
- **Someone who got a join link second-hand**: a forwarded link or a photographed QR. Indistinguishable from a member; the answer is the owner's "New join link".
- **Strangers on the internet**: hold no key.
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
- In the browser: keys arrive in the URL fragment (never sent to servers or in `Referer`), are moved to localStorage and stripped from the address bar on load. The page sets `referrer: no-referrer` and loads no analytics.
- A link's keys are trusted only as far as the server vouches for them: a key is stored as an owner key only if the server answers `role: owner` for it, a link can't replace a stored key unless the new one works, and a link can't replace the creator key without a confirmation.
- Every script the page runs is served from this repo: MediaPipe Tasks Vision 1.2.3 (from the npm tarball, checked against the registry's sha512) and qrcode-generator 1.4.4 (checked against cdnjs's SRI hash) are vendored under `vendor/`. The page still loads the Fredoka font CSS from Google Fonts, the face model file from `storage.googleapis.com`, and the sample images from GitHub; none of those run code.

## Consent

- Anyone opening a box link on a new device sees the about card ("Your smile will be shared with everyone who has this box's link") and nothing is captured or uploaded until they tap "Join the box". Only a key the server confirms as the owner's skips the card.
- Auto capture never uploads to someone else's box until the person has tapped on this visit (Join, or the Auto capture switch), even if they left it on in the local box.


## Abuse limits

- Bodies: a declared `Content-Length` over 201 KB is refused before anything reads it, and handlers that read a body stop at their own cap (200 KB for a smile, 1 KB for settings) on the bytes actually received.
- Order of work for an upload: key check, then room in the box, then read the body, then decode. A stranger never gets a body read, and a full box never gets a decode.
- Uploads: must start with JPEG magic bytes, contain at most 16 scans (a 200 KB file can hold ~14,000, which takes seconds to decode), decode as JPEG and be at most 1024 px a side. Then they are re-encoded, which drops EXIF (including GPS), comments, ICC/XMP and anything appended. Decoding runs in a worker thread, not on the event loop.
- Per box: owner-set cap of 1 to 500 smiles (default 100). Full boxes refuse uploads unless the owner chose "let the oldest go".
- Server-wide: at most 2000 boxes.
- Per IP: 10 box creations an hour, 60 writes and 600 reads a minute counted only after the key checks out, and a separate 60 a minute for requests with a missing or wrong key, so a stranger on the party Wi-Fi can't use up the guests' write budget.
- Expiry: a box and its smiles are deleted 30 days after its last activity, and 90 days after it was made however busy it is.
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
