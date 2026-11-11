import csv
from pathlib import Path
import os
import uuid
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from app.db import make_engine, migrate
from synthetic_identity import write_identity


@pytest.fixture(autouse=True)
def business_identity(tmp_path_factory):
    """Every test runs as a synthetic business; nothing falls back to a real identity.

    A private patch context, so a test's own monkeypatch.undo() cannot remove the identity.
    """
    path = write_identity(tmp_path_factory.mktemp('identity') / 'business.json')
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv('OUTREACH_BUSINESS_CONFIG', str(path))
        yield path


PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def nothing_written_outside_test_roots(tmp_path_factory):
    """Stored paths are project-relative; resolving one against the working folder instead of the
    project root is a bug. Each test starts in an empty working folder that must stay empty, and the
    real project folder must not gain any entry."""
    before = {p.name for p in PROJECT.iterdir()}
    cwd = tmp_path_factory.mktemp('cwd')
    with pytest.MonkeyPatch.context() as patcher:
        patcher.chdir(cwd)
        yield
    assert sorted(p.name for p in cwd.iterdir()) == [], 'A test wrote files relative to the working folder.'
    assert sorted({p.name for p in PROJECT.iterdir()} - before - {'.pytest_cache', '__pycache__'}) == [], \
        'A test wrote into the real project folder.'


@pytest.fixture
def db(tmp_path, request):
    # An explicitly SQLite-only test must also seed its dependent fixtures in
    # that disposable SQLite DB, even in the PostgreSQL suite.
    url = None if getattr(request, "param", None) == "sqlite" else os.getenv("TEST_DATABASE_URL")
    admin, schema = None, None
    if url:
        if make_url(url).get_backend_name() != "postgresql":
            raise ValueError("TEST_DATABASE_URL must point to a disposable PostgreSQL test database.")
        schema = "outreach_test_" + uuid.uuid4().hex
        admin = make_engine(url)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        url = make_url(url).update_query_dict({"options": "-csearch_path=" + schema})
    else:
        url = "sqlite:///" + str(tmp_path / "test.db")
    engine = make_engine(url)
    migrate(engine)
    try:
        yield engine
    finally:
        engine.dispose()
        if admin:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            admin.dispose()


@pytest.fixture
def csv_file(tmp_path):
    def write(rows, headers=None, name="leads.csv"):
        path = tmp_path / name
        headers = headers or list(dict.fromkeys(key for row in rows for key in row))
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=headers)
            writer.writeheader()
            writer.writerows(rows)
        return path
    return write


@pytest.fixture
def lead():
    return {"company": "Sample Manufacturing", "email": "office@sample.example.com", "website": "https://sample.example.com",
            "country": "USA", "contact_name": "", "source_url": "https://sample.example.com/contact", "notes": "Supplied CSV notes."}
