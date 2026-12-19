"""Shared fixtures for integration tests: they talk to the real Docker stack.

Values from .env are never printed: failures report key NAMES only.
"""

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import doctor  # scripts/doctor.py (pytest pythonpath)
import httpx
import psycopg
import pytest
from alembic.config import Config
from psycopg import sql

from warden.db.settings import build_url

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"
PG_HOST = "127.0.0.1"
PG_PORT = 5432
LITELLM_URL = "http://127.0.0.1:4000"
LANGFUSE_URL = "http://127.0.0.1:3001"


def read_env_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines from a .env file (comments and blanks ignored)."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def require_env(*keys: str) -> dict[str, str]:
    """Return the requested .env values. Fails (never skips) if the file or a key is missing."""
    if not ENV_FILE.exists():
        pytest.fail(f".env not found at {ENV_FILE}; copy .env.example and fill it in")
    env = read_env_file(ENV_FILE)
    missing = [k for k in keys if not env.get(k)]
    if missing:
        pytest.fail(f"missing or empty in .env: {', '.join(missing)}")
    return {k: env[k] for k in keys}


def connect_db(env: dict[str, str], dbname: str, autocommit: bool = False) -> psycopg.Connection:
    conninfo = psycopg.conninfo.make_conninfo(
        host=PG_HOST,
        port=PG_PORT,
        user=env["POSTGRES_USER"],
        password=env["POSTGRES_PASSWORD"],
        dbname=dbname,
        connect_timeout=5,
    )
    return psycopg.connect(conninfo, autocommit=autocommit)


def alembic_config(env: dict[str, str], dbname: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    settings = {**env, "POSTGRES_HOST": PG_HOST, "POSTGRES_PORT": str(PG_PORT)}
    cfg.attributes["url"] = build_url(settings, database=dbname)
    cfg.attributes["skip_logging_config"] = True  # leave pytest's logging alone
    return cfg


@contextmanager
def throwaway_database() -> Iterator[tuple[dict[str, str], str]]:
    """A fresh, EMPTY database (warden_test_<random>) with the `vector` extension, dropped at
    the end even on failure. The real POSTGRES_DB is never migrated or written to."""
    env = require_env("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")
    dbname = f"warden_test_{uuid.uuid4().hex[:12]}"
    assert dbname != env["POSTGRES_DB"]  # never the real database
    with connect_db(env, env["POSTGRES_DB"], autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    try:
        with connect_db(env, dbname, autocommit=True) as conn:
            # The init script only ran for POSTGRES_DB; a new database needs the extension too.
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        yield env, dbname
    finally:
        with connect_db(env, env["POSTGRES_DB"], autocommit=True) as admin:
            # FORCE (Postgres 13+) ends any session still connected, so the drop never hangs.
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname))
            )


@pytest.fixture
def env_value() -> Callable[[str], str]:
    """Look up one required .env value by name (fails loudly if missing)."""
    return lambda key: require_env(key)[key]


@pytest.fixture
def litellm_url() -> str:
    return LITELLM_URL


@pytest.fixture
def pg_conn() -> Iterator[psycopg.Connection]:
    """A real connection. If Postgres is down, psycopg raises and the test errors loudly."""
    env = require_env("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")
    conninfo = psycopg.conninfo.make_conninfo(
        host=PG_HOST,
        port=PG_PORT,
        user=env["POSTGRES_USER"],
        password=env["POSTGRES_PASSWORD"],
        dbname=env["POSTGRES_DB"],
        connect_timeout=5,
    )
    with psycopg.connect(conninfo) as conn:
        yield conn


@pytest.fixture
def langfuse_url() -> str:
    return LANGFUSE_URL


@pytest.fixture
def langfuse() -> Iterator[httpx.Client]:
    """Client for Langfuse's public API, using the project key pair (HTTP basic auth)."""
    env = require_env("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
    with httpx.Client(
        base_url=LANGFUSE_URL,
        auth=(env["LANGFUSE_PUBLIC_KEY"], env["LANGFUSE_SECRET_KEY"]),
        timeout=15,
    ) as client:
        yield client


@pytest.fixture
def litellm() -> Iterator[httpx.Client]:
    """Client for the LiteLLM proxy, authenticated with the master key.

    If the proxy is down, httpx raises ConnectError and the test errors loudly.
    """
    key = require_env("LITELLM_MASTER_KEY")["LITELLM_MASTER_KEY"]
    with httpx.Client(
        base_url=LITELLM_URL,
        headers={"Authorization": f"Bearer {key}"},
        timeout=180,  # first reader call may load the model into VRAM
    ) as client:
        yield client


def check_reachable(name: str) -> None:
    """Check one service from INSIDE the Docker network first, then from Windows.

    Known issue on Windows + Docker Desktop: after wsl --shutdown, a Docker Desktop restart or
    sleep, the Windows side of a published port can accept and then close connections while
    the container is healthy. That must never be reported as a service bug.
    """
    service = next(s for s in doctor.SERVICES if s.name == name)
    inside = doctor.probe_inside([service])[name]
    if inside is not doctor.Probe.OK:
        pytest.fail(
            f"{name} fails inside the Docker network ({inside}): service problem; "
            f"see ./scripts/tasks.ps1 logs {name}"
        )
    windows = doctor.probe_windows(service)  # SKIPPED for internal-only services
    if windows not in (doctor.Probe.OK, doctor.Probe.SKIPPED):
        pytest.fail(
            f"{name} works inside the Docker network but not from Windows ({windows}): "
            "stale port forward: run ./scripts/tasks.ps1 doctor"
        )


_REACHABLE: set[str] = set()  # services already checked OK in this pytest session


@pytest.fixture(autouse=True)
def _services_reachable(request: pytest.FixtureRequest) -> None:
    """Runs before EVERY integration/openrouter test: checks the services it declares with
    @pytest.mark.services(...), inside the network first. Undeclared tests fail."""
    is_stack_test = request.node.get_closest_marker("integration") or (
        request.node.get_closest_marker("openrouter")
    )
    if not is_stack_test:
        return
    if missing := doctor.docker_missing():
        pytest.fail(missing, pytrace=False)
    marker = request.node.get_closest_marker("services")
    if marker is None or not marker.args:
        pytest.fail("integration test must declare @pytest.mark.services(...) it depends on")
    for name in marker.args:
        if name not in _REACHABLE:
            check_reachable(name)
            _REACHABLE.add(name)
