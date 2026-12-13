"""pgvector is installed in the Compose Postgres and nearest-neighbour search works."""

import psycopg
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.services("postgres")]

# Must match the image tag in docker-compose.yml (pgvector/pgvector:0.8.7-pg16).
EXPECTED_PGVECTOR_VERSION = "0.8.7"


def test_vector_extension_is_installed(pg_conn: psycopg.Connection) -> None:
    row = pg_conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    assert row is not None, "vector extension is not installed (did the init script run?)"
    assert row[0] == EXPECTED_PGVECTOR_VERSION


def test_nearest_neighbour_by_l2_distance(pg_conn: psycopg.Connection) -> None:
    # TEMP tables live only for this session, so the test leaves nothing behind.
    pg_conn.execute("CREATE TEMP TABLE items (id int PRIMARY KEY, name text, embedding vector(3))")
    pg_conn.execute(
        "INSERT INTO items VALUES "
        "(1, 'origin', '[0,0,0]'), (2, 'x-axis', '[1,0,0]'), (3, 'far', '[5,5,5]')"
    )

    nearest = pg_conn.execute(
        "SELECT name FROM items ORDER BY embedding <-> '[0.9,0.1,0]' LIMIT 1"
    ).fetchone()

    assert nearest == ("x-axis",)
