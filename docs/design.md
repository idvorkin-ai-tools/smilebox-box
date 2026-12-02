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

## Storage

One Modal Volume, `smilebox-data`:

```
boxes/<box_id>/meta.json          {join_hash, owner_hash, created, last_activity, max_smiles, when_full}
boxes/<box_id>/<smile_id>.jpg     smile_id = <13-digit ms timestamp>-<6 hex>, so names sort newest-last
```

The web function runs with `max_containers=1`: one process owns the Volume, so a single lock serialises writes and the in-memory rate limiter sees every request. The Volume is committed after every write. Ids are checked against strict regexes before they touch a path.

## Limits

| Limit                  | Value                                                    | Why                                                       |
| ---------------------- | -------------------------------------------------------- | --------------------------------------------------------- |
| Smile size             | 200 KB, counted on the bytes received                    | The page sends ~480 px JPEGs of 30 to 60 KB               |
| Smile format           | JPEG magic bytes, decodes with Pillow, ≤ 2000 px a side  | Then re-encoded, which drops EXIF/GPS and any appended data |
| Smiles per box         | owner sets 1 to 500, default 100                         | Igor's ask                                                |
| When full              | owner picks: refuse (default) or drop the oldest         | Refuse means no member can push other people's smiles out |
| Boxes on the server    | 2000                                                     | Belt and braces; creating already needs the creator key   |
| Expiry                 | 30 days after the last activity                          | Faces shouldn't sit on a server forever                   |

**Expiry** is enforced twice: every request checks `last_activity` and deletes an expired box before answering, and a daily Modal cron (`sweep_expired`) deletes expired boxes nobody visits. Listing a box refreshes `last_activity` at most once an hour; adding, deleting and settings changes refresh it every time.

## Rate limits

Sliding window per client IP, per action:

| Action                         | Limit           |
| ------------------------------ | --------------- |
| create a box                   | 10 an hour      |
| writes (add, delete, settings) | 60 a minute     |
| reads (list, image)            | 600 a minute    |

The counts live in memory and reset whenever the container restarts (it scales to zero after 5 idle minutes), so treat them as a speed bump, not a quota. The client IP is `request.client.host`. Modal's proxy strips any `X-Forwarded-For` the client sends and gives the app the real peer address (checked live on 2026-12-01), so the app ignores forwarding headers. Several phones on one wifi share an IP, which is why the read limit is generous.

## CORS

`allow_origin_regex` matches exactly `https://idvorkin-ai-tools.github.io` (the site), `https://idvork.in`, `http://localhost` on any port, and `https://c-5004.squeaker-teeth.ts.net` on any port (Igor's tailnet previews). Methods `GET POST PATCH DELETE`; headers `X-Box-Key`, `X-Creator-Key`, `Content-Type`. The CORS middleware is the outermost layer, so `403`, `409` and `429` reach the page with CORS headers and the page can show the reason. CORS only limits browsers; the keys are what protect the data.

## The page

`index.html` at the repo root, served by GitHub Pages at https://idvorkin-ai-tools.github.io/smilebox-box/. Plain HTML and one script; libraries from CDNs (MediaPipe Tasks Vision from jsdelivr, qrcode-generator from cdnjs, Fredoka from Google Fonts). The blog's `/smilebox` post tells the story and links here.

- `?box=<id>#k=<join>` on a new device opens the **about card**: a line about Smilebox, the consent line ("Your smile will be shared with everyone who has this box's link") and "Join the box". The camera starts only after that tap. "Not now" drops back to the local, on-device box.
- Images can't be `<img src>` URLs (they need the key header), so the page fetches each one as a blob, a smile ahead of the loop, and polls the list every 8 seconds while the tab is visible.
- The owner sees "Manage this box": a grid of every smile with a delete ×, the count against the cap, the cap and when-full settings, "New join link", "Copy owner link" and "Delete this box".
- Without a box link the page is the same local-only Smilebox it was: smiles in IndexedDB, nothing uploaded.
