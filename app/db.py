from pathlib import Path
import sqlite3
import uuid
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from alembic.config import Config
from alembic import command


def make_engine(database_url):
    url = make_url(database_url)
    if url.get_backend_name() not in {"sqlite", "postgresql"}:
        raise ValueError("Only SQLite and PostgreSQL are supported.")
    if url.get_backend_name() == "sqlite":
        if url.database and url.database != ":memory:":
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"timeout": 30, "check_same_thread": False})
        @event.listens_for(engine, "connect")
        def setup(connection, _):
            connection.isolation_level = None
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
        @event.listens_for(engine, "begin")
        def begin(connection):
            # SQLite demo serializes transactions; PostgreSQL uses row locks.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        return engine
    return create_engine(url, pool_pre_ping=True)


def snapshot_sqlite(source, target):
    """Exclusive consistent SQLite snapshot; source is opened read-only (including WAL)."""
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or source == target:
        raise ValueError("Snapshot requires an existing source and a distinct new destination.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb"):
        pass
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(target) as backup:
            original.backup(backup)
            if backup.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("SQLite snapshot integrity check failed.")
    return str(target)


def backup_sqlite(engine):
    """Consistent online backup, including committed WAL content; never overwrite."""
    if engine.dialect.name != "sqlite" or not engine.url.database or engine.url.database == ":memory:":
        return None
    source = Path(engine.url.database).resolve()
    if not source.is_file() or source.stat().st_size == 0:
        return None
    directory = source.parent / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / (source.stem + "-pre-migration-" + uuid.uuid4().hex + ".db")
    return snapshot_sqlite(source, target)


def migrate(engine, backup=False):
    backup_path = backup_sqlite(engine) if backup else None
    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    with engine.begin() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")
    return backup_path
