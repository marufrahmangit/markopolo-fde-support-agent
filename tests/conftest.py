"""Database fixtures. TEST_DATABASE_URL is wiped before each test that uses them."""
import os

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app import db


def pytest_collection_modifyitems(config, items):
    if config.getoption("-m") != "live":
        for item in items:
            if item.get_closest_marker("live"):
                item.add_marker(pytest.mark.skip(reason="run with: pytest -m live"))


@pytest.fixture(scope="session")
def test_url():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    name = conninfo_to_dict(url).get("dbname", "")
    if "test" not in name:
        pytest.fail("refusing to wipe a database without 'test' in its name")
    with psycopg.connect(make_conninfo(url, dbname="postgres"), autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            conn.execute(f'CREATE DATABASE "{name}"')
    return url


@pytest.fixture
def database(test_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", test_url)
    with psycopg.connect(test_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    db.init()
