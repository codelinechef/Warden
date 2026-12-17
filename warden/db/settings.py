"""Database connection settings for Warden's own Postgres (not Langfuse's).

The URL is built from POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, POSTGRES_HOST and
POSTGRES_PORT. Real environment variables win; otherwise the repo's .env is read. Nothing here
ever prints the password: SQLAlchemy's URL shows it as *** when rendered as a string.

Today the app connects as POSTGRES_USER, the database OWNER, so Row-Level Security would not
apply to it. Phase 3 adds a separate non-owner role for the app (docs/system-design.md, RLS).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy import URL

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
REQUIRED = ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")
DEFAULT_HOST = "127.0.0.1"  # the Compose port is published on the host loopback only
DEFAULT_PORT = 5432
DRIVER = "postgresql+psycopg"  # SQLAlchemy on top of psycopg 3, the driver we already use


class DatabaseSettingsError(RuntimeError):
    """A required setting is missing. The message names keys, never values."""


def read_env_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines (comments and blank lines ignored). Missing file: {}."""
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def merged_settings(environ: Mapping[str, str], dotenv: Mapping[str, str]) -> dict[str, str]:
    """Environment variables override .env. Empty values count as unset."""
    keys = (*REQUIRED, "POSTGRES_HOST", "POSTGRES_PORT")
    merged: dict[str, str] = {}
    for key in keys:
        value = environ.get(key) or dotenv.get(key) or ""
        if value:
            merged[key] = value
    return merged


def build_url(settings: Mapping[str, str], database: str | None = None) -> URL:
    """SQLAlchemy URL for the given settings; `database` overrides POSTGRES_DB (tests)."""
    missing = [key for key in REQUIRED if not settings.get(key)]
    if missing:
        raise DatabaseSettingsError(f"missing or empty (environment or .env): {', '.join(missing)}")
    port = settings.get("POSTGRES_PORT") or str(DEFAULT_PORT)
    if not port.isdigit():
        raise DatabaseSettingsError("POSTGRES_PORT must be a number")
    # URL.create escapes special characters in the password; never format the URL by hand.
    return URL.create(
        DRIVER,
        username=settings["POSTGRES_USER"],
        password=settings["POSTGRES_PASSWORD"],
        host=settings.get("POSTGRES_HOST") or DEFAULT_HOST,
        port=int(port),
        database=database or settings["POSTGRES_DB"],
    )


def database_url(database: str | None = None, env_file: Path = ENV_FILE) -> URL:
    """The URL for Warden's Postgres, from the environment first and then .env."""
    return build_url(merged_settings(os.environ, read_env_file(env_file)), database)
