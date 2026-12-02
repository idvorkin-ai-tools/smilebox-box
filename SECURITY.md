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

## Abuse limits

- Uploads: 200 KB counted on bytes received (not on `Content-Length`); must start with JPEG magic bytes, decode as JPEG and be at most 2000 px a side; re-encoded before storage, which removes EXIF (including GPS) and anything hidden after the image. Auth is checked before the image is decoded.
- Per box: owner-set cap of 1 to 500 smiles (default 100). Full boxes refuse uploads unless the owner chose "let the oldest go".
- Server-wide: at most 2000 boxes.
- Per IP: 10 box creations an hour, 60 writes a minute, 600 reads a minute.
- Expiry: a box and its smiles are deleted 30 days after its last activity.
- CORS allows only the Smilebox site (`idvorkin-ai-tools.github.io`), idvork.in, localhost and Igor's tailnet preview host. That stops other websites from driving a visitor's browser; it does nothing against scripts, which is why every route needs a key.
- Image responses set `X-Content-Type-Options: nosniff` and `Cache-Control: private`; everything else is JSON.

## What the operator can see

Anyone with access to the Modal workspace can read the Volume, which means every smile in every box. They can also see request logs (method, path, status, timing), which contain box ids and smile ids but never keys. Modal itself, as the host, can see the same.

## Known gaps

- **Anyone with the join link is a member.** A forwarded link or a photo of the QR works for whoever has it. Mitigation: the owner's "New join link", and keeping boxes small and short-lived.
- **Members can download smiles.** Nothing technical stops a member saving the photos they can see; deleting a smile removes it from the server, not from anyone's device.
- **Owner key loss.** The owner key lives in the creating device's localStorage (and wherever the owner pasted the owner link). There is no recovery; an unmanaged box still expires after 30 idle days.
- **Rate limits are in memory, so they are weak.** The container scales to zero after 5 idle minutes and every restart or deploy resets the counts, so "10 creates an hour" is really "10 per container lifetime, at most an hour". Someone with many IPs can also spread requests out. Box creation is still gated by the creator key; the limits mainly slow down key guessing (hopeless anyway at 32 random bytes) and upload floods from a member.
- **The site shares its origin with every idvorkin-ai-tools Pages site.** `https://idvorkin-ai-tools.github.io` is one origin, so a script on any other Pages site of that org can read Smilebox's localStorage (the stored keys) and can call the API cross-origin. Fix if it matters: a custom domain for this site.
- **A crafted link can't overwrite stored keys,** since box ids are public: a link's keys for a box the device already knows are kept only if the server accepts them. But **localStorage is readable by any script on idvork.in.** The blog loads third-party scripts (CDN libraries). A compromised CDN script on that origin could read stored keys.
- **No content moderation** beyond the owner's delete button.
- **Expiry sweep vs a live container.** The daily sweep runs in its own container. The web container also refuses expired boxes on every request, so an expired box is never served, but its files can linger until the sweep's commit lands.
