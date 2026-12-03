"""Deploys server.py on Modal. Run: uvx modal deploy modal_app.py

One container (max_containers=1) owns the Volume, so the in-memory lock and
rate limiter in server.py are correct. Each write commits the Volume. The daily
cron only calls /health, which sweeps expired boxes inside that same container,
so the web container stays the Volume's only writer.
"""

from pathlib import Path
from typing import TYPE_CHECKING

import modal

if TYPE_CHECKING:
    from fastapi import FastAPI

app = modal.App("smilebox")
# The offline IP -> country database (DB-IP Country Lite, CC BY 4.0). Must be the file geo.py pins.
DBIP_LOCAL = Path(__file__).resolve().parent / "vendor" / "dbip-country-lite-2026-12.mmdb.gz"
DBIP_REMOTE = f"/geo/{DBIP_LOCAL.name}"
FACES_LOCAL = Path(__file__).resolve().parent / "faces.py"
FACE_MODELS = "/faces"  # YuNet + SFace from opencv_zoo, fetched at build time; faces.py pins their hashes
volume = modal.Volume.from_name("smilebox-data", create_if_missing=True)
# The server's timing spans (telemetry.py): a bounded ring that outlives a container, so a span isn't
# lost when the container scales to zero before the puller on Igor's dev box reads it.
spans = modal.Dict.from_name("smilebox-telemetry", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install(
        # Pinned to uv.lock. Pillow parses untrusted bytes: bump it deliberately on advisories.
        "fastapi==0.165.0",
        "starlette==1.10.0",
        "pillow==13.0.0",
        # Verifies Neon Auth's EdDSA JWTs. Pinned to uv.lock.
        "pyjwt[crypto]==2.15.1",
        "cryptography==50.0.2",
        # Reads the DB-IP country file. Pinned to uv.lock.
        "maxminddb==3.3.0",
        # Face grouping (YuNet + SFace) on CPU. Pinned to uv.lock. OpenCV parses only images the
        # server has already re-encoded with Pillow.
        "opencv-python-headless==5.1.0.95",
        "numpy==2.5.5",
        # Timing spans (telemetry.py). Pinned to uv.lock.
        "opentelemetry-api==1.45.3",
        "opentelemetry-sdk==1.45.3",
        "opentelemetry-semantic-conventions==0.66b3",
    )
    # Download the pinned model files; `python faces.py <dir>` refuses any whose sha256 is wrong, so
    # a changed file fails the build. faces.py is copied in for this one step (it imports only the
    # stdlib at the top) and added again below as the module the server imports.
    .add_local_file(FACES_LOCAL, "/build/faces.py", copy=True)
    .run_commands(f"python /build/faces.py {FACE_MODELS}")
    .add_local_file(DBIP_LOCAL, DBIP_REMOTE)
    .add_local_python_source("server", "neon_auth", "geo", "faces", "telemetry")
)
DATA = "/data"


@app.function(
    image=image,
    volumes={DATA: volume},
    secrets=[
        modal.Secret.from_name("smilebox-creator"),  # SMILEBOX_CREATOR_SECRET (break-glass)
        modal.Secret.from_name("smilebox-auth"),  # SMILEBOX_CREATOR_EMAILS: accounts that may make boxes
        # SMILEBOX_GUEST_SALT: keys the HMAC that links a signed-in guest's smiles to their account.
        # Lose or change it and every "My smiles" link is gone (the smiles stay in their boxes).
        modal.Secret.from_name("smilebox-guest"),
    ],
    max_containers=1,
    scaledown_window=300,
    timeout=60,
)
@modal.concurrent(max_inputs=50)
@modal.asgi_app(label="smilebox")
def web() -> "FastAPI":
    import os

    from faces import load_faces
    from geo import load_countries
    from neon_auth import NeonAuth
    from server import API_URL, NEON_AUTH_URL, PERMANENT_BOXES, TELEMETRY_BOX, create_app, creator_emails_from_env

    volume.reload()  # start from the committed state, not whatever a previous container left
    return create_app(
        Path(DATA),
        on_write=volume.commit,
        creator_secret=os.environ["SMILEBOX_CREATOR_SECRET"],
        permanent_boxes=PERMANENT_BOXES,
        sign_in=NeonAuth(NEON_AUTH_URL, origin=API_URL),
        creator_emails=creator_emails_from_env(),
        country_of=load_countries(Path(DBIP_REMOTE)),
        guest_salt=os.environ["SMILEBOX_GUEST_SALT"],
        face_of=load_faces(Path(FACE_MODELS)),
        telemetry_box=TELEMETRY_BOX,
        span_store=spans,
    )


@app.function(image=image, schedule=modal.Cron("17 10 * * *"), timeout=120)
def sweep_expired() -> None:
    """Daily: wake the web container, whose /health deletes boxes past their expiry.
    The server also refuses expired boxes on every request."""
    import urllib.request

    base = web.get_web_url()
    if base is None:
        raise RuntimeError("the web function has no URL; deploy it first")
    with urllib.request.urlopen(base + "/health", timeout=60) as r:
        print("health", r.status)
