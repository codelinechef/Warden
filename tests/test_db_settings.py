"""warden.db.settings builds the database URL without ever exposing the password."""

from pathlib import Path

import pytest

from warden.db.settings import (
    DatabaseSettingsError,
    build_url,
    merged_settings,
    read_env_file,
)

BASE = {"POSTGRES_USER": "warden", "POSTGRES_PASSWORD": "p@ss:w/rd%", "POSTGRES_DB": "warden"}


def test_defaults_to_host_loopback_and_5432() -> None:
    url = build_url(BASE)
    assert (url.drivername, url.host, url.port, url.database) == (
        "postgresql+psycopg",
        "127.0.0.1",
        5432,
        "warden",
    )


def test_password_is_escaped_and_hidden_when_printed() -> None:
    url = build_url(BASE)
    assert url.password == "p@ss:w/rd%"  # kept exactly, special characters and all
    assert "p@ss" not in str(url)  # str() masks it as ***
    assert "***" in str(url)


def test_database_override_for_throwaway_test_databases() -> None:
    assert build_url(BASE, database="warden_test_x").database == "warden_test_x"


def test_missing_keys_are_named_without_values() -> None:
    with pytest.raises(DatabaseSettingsError) as info:
        build_url({"POSTGRES_USER": "warden"})
    message = str(info.value)
    assert "POSTGRES_PASSWORD" in message and "POSTGRES_DB" in message
    assert "warden" not in message.replace("POSTGRES", "")


def test_non_numeric_port_is_rejected() -> None:
    with pytest.raises(DatabaseSettingsError, match="POSTGRES_PORT"):
        build_url({**BASE, "POSTGRES_PORT": "abc"})


def test_environment_overrides_dotenv_and_empty_means_unset() -> None:
    merged = merged_settings(
        {"POSTGRES_HOST": "db.internal", "POSTGRES_DB": ""},
        {**BASE, "POSTGRES_HOST": "127.0.0.1", "POSTGRES_PORT": ""},
    )
    assert merged["POSTGRES_HOST"] == "db.internal"
    assert merged["POSTGRES_DB"] == "warden"  # empty env value falls back to .env
    assert "POSTGRES_PORT" not in merged  # empty in both: default applies later


def test_read_env_file(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("# comment\n\nPOSTGRES_USER='warden'\nPOSTGRES_DB = warden\nBAD\n")
    assert read_env_file(env) == {"POSTGRES_USER": "warden", "POSTGRES_DB": "warden"}
    assert read_env_file(tmp_path / "missing") == {}
