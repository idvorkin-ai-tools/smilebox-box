"""Deploys server.py on Modal. Run: uvx modal deploy modal_app.py

One container (max_containers=1) owns the Volume, so the in-memory lock and
rate limiter in server.py are correct. Each write commits the Volume.
"""

from pathlib import Path

import modal

app = modal.App("smilebox")
volume = modal.Volume.from_name("smilebox-data", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("fastapi>=0.115", "pillow>=11")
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
def web():
    import os

    from server import create_app

    return create_app(
        Path(DATA),
        on_write=volume.commit,
        creator_secret=os.environ["SMILEBOX_CREATOR_SECRET"],
    )


@app.function(image=image, volumes={DATA: volume}, schedule=modal.Cron("17 10 * * *"), timeout=300)
def sweep_expired():
    """Daily: delete boxes idle for 30 days. The server also refuses expired boxes on every request."""
    from server import create_app

    volume.reload()
    gone = create_app(Path(DATA), on_write=volume.commit).state.sweep()
    print(f"swept {gone} expired boxes")
