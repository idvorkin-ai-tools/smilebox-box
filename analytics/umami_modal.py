"""Self-hosted Umami (usage counts for Smilebox) on Modal, data on Neon Postgres.

Deploy:  MODAL_IMAGE_BUILDER_VERSION=2025.06 uvx modal deploy umami_modal.py
Needs the Modal Secret `smilebox-umami` (DATABASE_URL, DIRECT_DATABASE_URL, APP_SECRET);
make_secret.py builds it from .env.local.

The container runs the official image's own start script: it checks the database,
applies Umami's migrations over the direct URL, then serves on port 3000. It scales
to zero; the first request after idle waits for that start.
"""

import modal

UMAMI_IMAGE = "ghcr.io/umami-software/umami:3.5.0"  # bump deliberately; vendor/umami.js must keep matching /api/send

app = modal.App("smilebox-umami")
# The image is Alpine (musl), so Modal's standalone Python can't run in it; Alpine's own can.
image = modal.Image.from_registry(UMAMI_IMAGE).dockerfile_commands(
    ["USER root", "RUN apk add --no-cache python3 py3-pip", "ENTRYPOINT []"]
)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("smilebox-umami")],
    min_containers=0,
    max_containers=1,  # one Postgres pool; the traffic is tiny
    scaledown_window=300,
    timeout=600,
    memory=1024,
)
@modal.concurrent(max_inputs=100)
@modal.web_server(3000, startup_timeout=180, label="smilebox-umami")
def umami() -> None:
    import os
    import subprocess

    env = {**os.environ, "HOSTNAME": "0.0.0.0", "PORT": "3000", "DISABLE_TELEMETRY": "1"}
    subprocess.Popen(["sh", "scripts/start-docker.sh"], cwd="/app", env=env)
