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
volume = modal.Volume.from_name("smilebox-data", create_if_missing=True)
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
    )
    .add_local_python_source("server", "neon_auth")
)
DATA = "/data"


@app.function(
    image=image,
    volumes={DATA: volume},
    secrets=[
        modal.Secret.from_name("smilebox-creator"),  # SMILEBOX_CREATOR_SECRET (break-glass)
        modal.Secret.from_name("smilebox-auth"),  # SMILEBOX_CREATOR_EMAILS: accounts that may make boxes
    ],
    max_containers=1,
    scaledown_window=300,
    timeout=60,
)
@modal.concurrent(max_inputs=50)
@modal.asgi_app(label="smilebox")
def web() -> "FastAPI":
    import os

    from neon_auth import NeonAuth
    from server import API_URL, NEON_AUTH_URL, PERMANENT_BOXES, create_app, creator_emails_from_env

    volume.reload()  # start from the committed state, not whatever a previous container left
    return create_app(
        Path(DATA),
        on_write=volume.commit,
        creator_secret=os.environ["SMILEBOX_CREATOR_SECRET"],
        permanent_boxes=PERMANENT_BOXES,
        sign_in=NeonAuth(NEON_AUTH_URL, origin=API_URL),
        creator_emails=creator_emails_from_env(),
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
