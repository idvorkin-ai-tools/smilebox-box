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
    )
    .add_local_python_source("server")
)
DATA = "/data"


@app.function(
    image=image,
    volumes={DATA: volume},
    secrets=[modal.Secret.from_name("smilebox-creator")],  # SMILEBOX_CREATOR_SECRET
    max_containers=1,
    scaledown_window=300,
    timeout=60,
)
@modal.concurrent(max_inputs=50)
@modal.asgi_app(label="smilebox")
def web() -> "FastAPI":
    import os

    from server import PERMANENT_BOXES, create_app

    volume.reload()  # start from the committed state, not whatever a previous container left
    return create_app(
        Path(DATA),
        on_write=volume.commit,
        creator_secret=os.environ["SMILEBOX_CREATOR_SECRET"],
        permanent_boxes=PERMANENT_BOXES,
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
