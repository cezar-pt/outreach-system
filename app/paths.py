"""Project-local paths. Persisted state stores project-relative paths so a moved folder keeps working."""
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import uuid

from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent


def database_url(value):
    """Resolve relative SQLite files against the project root, never the shell cwd."""
    url = make_url(value)
    if url.get_backend_name() == "sqlite" and url.database not in {None, "", ":memory:"}:
        path = Path(url.database)
        if not path.is_absolute():
            path = ROOT / path
        elif not path.exists() and not path.parent.exists():
            # A stale absolute path (for example after the project folder was moved or renamed) would
            # otherwise silently create an empty database in a recreated folder.
            raise ValueError("The folder of the configured absolute SQLite path does not exist (was the project moved "
                             "or renamed?). Review DATABASE_URL before creating a database.")
        url = url.set(database=str(path.resolve()))
        return url.render_as_string(hide_password=False)
    return value


def portable(path, root=ROOT):
    """Project-relative POSIX text for persisted state; refuses anything outside the project."""
    root = Path(root).resolve()
    path = Path(path)
    path = (path if path.is_absolute() else root / path).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Persisted paths must stay inside the project folder.")
    return path.relative_to(root).as_posix()


def stored_path(value, root=ROOT):
    """Absolute path for a persisted project-relative value, resolved against the project root.

    Absolute values are accepted only inside the current project; anything that escapes it is refused.
    """
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError("A stored project path is missing or invalid.")
    root = Path(root).resolve()
    path = Path(value)
    resolved = (path if path.is_absolute() else root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("Stored path is outside this project folder: " + value)
    return resolved


class Located(dict):
    """A verified, hash-bound record plus the project folder it was loaded from.

    The folder is an attribute, not record content, so digests and comparisons of the
    record are unchanged while code can resolve its project-relative paths.
    """
    root = None


def located(value, root):
    record = Located(value)
    record.root = Path(root).resolve()
    return record


def root_of(record):
    root = getattr(record, "root", None)
    if root is None:
        raise ValueError("Record was not loaded from a project folder.")
    return root


def project_root_of(path):
    """The project folder holding a state file under its output/ directory (nearest output/ ancestor)."""
    for parent in Path(path).resolve().parents:
        if parent.name == "output":
            return parent.parent
    raise ValueError("State files live under the project's output/ folder.")


def capture_artifact(value, capture_id, root):
    """Locate one capture's own evidence file under this project; callers still verify its hash.

    Stored values are project-relative (output/captures/<id>/<file>). Older absolute values from a
    previous location map to the same capture's file here. Nothing outside that capture's folder is
    ever read, and only the capture's own known file names are accepted.
    """
    try:
        if str(uuid.UUID(capture_id)) != capture_id:
            return None
        original = PureWindowsPath(value) if "\\" in value or re.match(r"^[A-Za-z]:/", value) else PurePosixPath(value)
        parts = original.parts
        if ".." in parts or len(parts) < 4:
            return None
        if tuple(parts[-4:-2]) != ("output", "captures") or parts[-2] != capture_id:
            return None
        filename = parts[-1]
        if not re.fullmatch(r"(?:manifest\.json|diagnostics\.json|\d{2}-(?:desktop|mobile)(?:-original)?\.(?:png|txt))", filename):
            return None
        expected_root = (Path(root) / "output" / "captures").resolve()
        current = (expected_root / capture_id / filename).resolve()
        if not current.is_relative_to(expected_root / capture_id):
            return None
        return current
    except (ValueError, OSError, TypeError):
        pass
    return None
