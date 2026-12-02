"""Creates (or replaces) the Modal Secret `smilebox-umami` from .env.local, printing no values.

Run from this directory after `neon deploy` has written .env.local:  uv run python make_secret.py

Umami gets the pooled Neon URL for queries (DATABASE_URL) and the direct one for
`prisma migrate deploy` (DIRECT_DATABASE_URL), both pointed at the `umami` database.
APP_SECRET signs Umami's login tokens; it is generated once into .env.local.
"""

import json
import os
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

HERE = Path(__file__).resolve().parent
DATABASE = "umami"


def read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("'\"")
    return env


def on_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path="/" + name))


def main() -> None:
    env_file = HERE / ".env.local"
    env = read_env(env_file)
    if "APP_SECRET" not in env:
        env["APP_SECRET"] = secrets.token_urlsafe(48)
        with env_file.open("a") as f:
            f.write(f"APP_SECRET={env['APP_SECRET']}\n")
    values = {
        "DATABASE_URL": on_database(env["DATABASE_URL"], DATABASE),
        "DIRECT_DATABASE_URL": on_database(env["DATABASE_URL_UNPOOLED"], DATABASE),
        "APP_SECRET": env["APP_SECRET"],
    }
    fd, tmp = tempfile.mkstemp(suffix=".json")  # mode 600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(values, f)
        result = subprocess.run(
            ["uvx", "modal", "secret", "create", "smilebox-umami", "--from-json", tmp, "--force"],
            capture_output=True,
            text=True,
        )
    finally:
        os.unlink(tmp)
    print("modal secret create smilebox-umami:", "ok" if result.returncode == 0 else "FAILED")
    print("keys:", ", ".join(values))
    if result.returncode != 0:
        print(re.sub(r"\S*://\S*|=\S+", "[redacted]", result.stderr)[-600:])
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
