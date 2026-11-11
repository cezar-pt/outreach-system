"""Moving the whole project folder keeps its state working; nothing binds it to one location."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from typer.testing import CliRunner

from app import concepts, mailer, paths, schema
from app.adoption_inventory import database
from app.capture import capture_report, enqueue_captures, publish_capture
from app.cli import app
from app.config import Settings
from app.jobs import claim
from test_capture import fake_result, pilot, request_for
from test_mailer import EMAILS, ledger, query
from test_mailer import approve_all as approve_batch


def test_relative_database_and_env_follow_moved_root_not_working_directory(tmp_path, monkeypatch):
    import app.config as config
    old = tmp_path / "old location"
    (old / "data").mkdir(parents=True)
    (old / ".env").write_text("DATABASE_URL=sqlite:///data/outreach.db\nSEND_MODE=dry-run\nACTIVE_COUNTRIES=US\n")
    with closing(sqlite3.connect(old / "data/outreach.db")) as connection, connection:
        connection.execute("CREATE TABLE marker (value TEXT)")
        connection.execute("INSERT INTO marker VALUES ('preserved')")
    moved = tmp_path / "new place with spaces" / "outreach system"
    moved.parent.mkdir()
    old.rename(moved)
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    (unrelated / ".env").write_text("DATABASE_URL=sqlite:///wrong.db\nSEND_MODE=live\n")
    monkeypatch.chdir(unrelated)
    for key in ("DATABASE_URL", "SEND_MODE", "ACTIVE_COUNTRIES"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "ROOT", moved)
    monkeypatch.setattr(paths, "ROOT", moved)
    settings = Settings.load()
    database_path = Path(make_url(settings.database_url).database)
    assert database_path == moved / "data/outreach.db"
    with sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT value FROM marker").fetchone()[0] == "preserved"
    assert not (unrelated / "data").exists() and not (unrelated / "wrong.db").exists()
    assert settings.active_countries == {"US"}


def test_database_special_urls_are_unchanged(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "ROOT", tmp_path / "outreach-system")
    assert paths.database_url("sqlite:///:memory:") == "sqlite:///:memory:"
    postgres = "postgresql+psycopg://user:password@localhost/db"
    assert paths.database_url(postgres) == postgres


def test_stale_absolute_database_path_is_refused_not_recreated(tmp_path):
    stale = tmp_path / "old project location" / "data" / "outreach.db"
    with pytest.raises(ValueError, match="moved or renamed"):
        paths.database_url("sqlite:///" + str(stale))
    assert not stale.parent.exists()
    # A new file in an existing folder is still allowed (init-db creates it there).
    (tmp_path / "data").mkdir()
    assert paths.database_url("sqlite:///" + str(tmp_path / "data/new.db")).endswith("new.db")


def test_moved_capture_evidence_reads_without_rewriting_history(db, pilot, tmp_path, monkeypatch):
    import app.capture as capture
    old, moved = tmp_path / "before", tmp_path / "after move"
    enqueue_captures(db, pilot)
    job = claim(db, stage="website_capture")
    request = request_for(db, job)
    result = fake_result(request["website_url"], "blocked")
    for page in result["pages"]:
        page.update(original_screenshot=page["screenshot"], original_visible_text="Original text",
                    interactions=[{"decision": "dismiss", "outcome": "dismissed", "label": "Close"}])
    capture_id = publish_capture(db, job, request, result, {}, old / "output/captures")
    with db.connect() as connection:
        before = connection.execute(select(schema.captures).where(schema.captures.c.id == capture_id)).mappings().one()
        pages = connection.execute(select(schema.evidence).where(schema.evidence.c.capture_id == capture_id)).mappings().all()
    # Stored paths are project-relative.
    assert before["manifest_path"] == f"output/captures/{capture_id}/manifest.json"
    assert all(not Path(p["text_path"]).is_absolute() for p in pages)
    originals = {p.relative_to(old): p.read_bytes() for p in old.rglob("*") if p.is_file()}
    old.rename(moved)
    monkeypatch.setattr(capture, "ROOT", moved)
    report = Path(capture_report(db, moved / "review.html")).read_text(encoding="utf-8")
    assert report.count('src="data:image/png;base64,') == 4
    assert "Capture status: <strong>blocked</strong>" in report
    assert {relative: (moved / relative).read_bytes() for relative in originals} == originals
    with db.connect() as connection:
        assert connection.execute(select(schema.captures).where(schema.captures.c.id == capture_id)).mappings().one() == before
    # Relocated files remain subject to integrity checking.
    (moved / "output/captures" / capture_id / "01-desktop.png").write_bytes(b"altered")
    report = Path(capture_report(db, moved / "corrupt-review.html")).read_text(encoding="utf-8")
    assert "Screenshot integrity check failed" in report and report.count('src="data:image/png;base64,') == 3


@pytest.mark.parametrize("pattern", [
    "C:\\old place\\project\\output\\captures\\{id}\\01-desktop-original.png",
    "/old/project/output/captures/{id}/01-desktop-original.png",
    "output/captures/{id}/01-desktop-original.png",
])
def test_capture_paths_resolve_only_inside_the_current_project(tmp_path, pattern):
    capture_id = str(uuid.uuid4())
    expected = tmp_path / "output/captures" / capture_id / "01-desktop-original.png"
    assert paths.capture_artifact(pattern.format(id=capture_id), capture_id, tmp_path) == expected


@pytest.mark.parametrize("pattern", [
    "/old/project/output/captures/{id}/../01-desktop.png",
    "/old/project/output/captures/{id}/secret.env",
    "/old/project/output/captures/{other}/01-desktop.png",
    "/old/project/output/other/{id}/01-desktop.png",
    "../output/captures/{id}/manifest.json",
])
def test_capture_relocation_refuses_unrelated_paths(tmp_path, pattern):
    capture_id = str(uuid.uuid4())
    assert paths.capture_artifact(pattern.format(id=capture_id, other=str(uuid.uuid4())), capture_id, tmp_path) is None


def test_stored_paths_must_stay_inside_the_project(tmp_path):
    assert paths.portable(tmp_path / "output/a.db", tmp_path) == "output/a.db"
    assert paths.stored_path("output/a.db", tmp_path) == (tmp_path / "output/a.db").resolve()
    for outside in ("../elsewhere.db", str(tmp_path.parent / "elsewhere.db")):
        with pytest.raises(ValueError):
            paths.stored_path(outside, tmp_path)
    with pytest.raises(ValueError):
        paths.portable(tmp_path.parent / "elsewhere.db", tmp_path)


def test_records_written_with_absolute_project_paths_still_match(tmp_path):
    # Records created before paths were stored project-relative hold absolute paths inside the same project.
    from app.adoption_inventory import names, relative_record
    root = tmp_path.resolve()
    (root / "output").mkdir()
    legacy = str(root / "output" / "a.db")
    assert names(legacy, root / "output/a.db", root) and names("output/a.db", root / "output/a.db", root)
    assert names(str(root), root, root) and names(".", root, root)
    assert not names(str(root.parent / "a.db"), root / "output/a.db", root)
    assert not names(None, root / "output/a.db", root)
    record = {legacy: {"path": legacy, "items": [legacy, "https://example.com/a", "plain"]},
              "outside": str(root.parent / "a.db")}
    assert relative_record(record, root) == {"output/a.db": {"path": "output/a.db",
                                                              "items": ["output/a.db", "https://example.com/a", "plain"]},
                                             "outside": str(root.parent / "a.db")}


def _absolute_references(root, old_root):
    """Every stored JSON file and database row in the moved project, searched for the old location."""
    needles = {str(old_root), old_root.as_posix(), str(old_root).replace("\\", "\\\\")}
    found = []
    for path in root.rglob("*"):
        if path.suffix == ".json":
            text = path.read_text(encoding="utf-8", errors="replace")
            found += [(str(path), n) for n in needles if n in text]
        elif path.suffix == ".db":
            dump = json.dumps(database(path)["rows"], default=str)
            found += [(str(path), n) for n in needles if n in dump]
    return found


def test_moved_mailer_project_keeps_working_from_a_path_with_spaces(ledger, tmp_path, monkeypatch):
    # Before the move: approve and send one message, so attempts, snapshots and events exist.
    approve_batch(ledger, EMAILS[:1])
    mailer.resume(ledger.path, 'Synthetic operator', 'Before the move')
    first = mailer.send(ledger.path, 'batch-1', limit=5, execute=True, api=ledger.api, operator='Synthetic operator',
                        sleep=lambda seconds: None)
    assert first['outcomes']['accepted'] == 1
    mailer.pause(ledger.path, 'Moving the project', 'Synthetic operator')
    # Close everything, then move the whole project folder (copy, then remove the original state).
    moved = tmp_path.parent / (tmp_path.name + " moved") / "My Outreach Project"
    shutil.copytree(ledger.root, moved)
    for name in ("output", "data"):
        shutil.rmtree(ledger.root / name)
    assert _absolute_references(moved, ledger.root) == []
    path = moved / "output/mailer/mail.db"
    state = mailer.status(path, 'batch-1')
    assert state['ledger'] == str(path.resolve()) and state['paused']
    assert state['campaigns']['batch-1']['counts'] == {'accepted_by_gmail_api': 1}
    for package_id in ledger.packages.values():
        assert concepts.package_status(package_id, moved)['manifest_sha256']
    # After the move: preview, approve and send the remaining messages from the new location.
    rendered = mailer.render(path, 'batch-1', ledger.sender, [ledger.packages[x] for x in EMAILS])
    batch = json.loads(Path(rendered['batch_file']).read_text(encoding='utf-8'))
    assert Path(rendered['batch_file']).is_relative_to(moved)
    assert [m['blockers'] for m in batch['messages']][1:] == [[], []]
    approved = mailer.approve(path, batch, 'Synthetic operator', 'Approved after the move', EMAILS[1:])
    assert approved['approved'] == 2
    mailer.resume(path, 'Synthetic operator', 'After the move')
    second = mailer.send(path, 'batch-1', limit=5, execute=True, api=ledger.api, operator='Synthetic operator',
                         sleep=lambda seconds: None)
    assert second['outcomes']['accepted'] == 2 and sorted(ledger.box.recipients()) == EMAILS
    # Commands work when launched from an unrelated working folder.
    elsewhere = tmp_path.parent / (tmp_path.name + " unrelated cwd")
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    shown = CliRunner().invoke(app, ['mail-status', '--database', str(path)])
    assert shown.exit_code == 0, shown.stderr
    assert json.loads(shown.stdout)['campaigns']['batch-1']['counts'] == {'accepted_by_gmail_api': 3}
    assert not any(elsewhere.iterdir())
    assert _absolute_references(moved, ledger.root) == []
