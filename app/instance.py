"""One dashboard process per workspace, and the background (launcher) mode.

- The scheduler lock (output/automation/scheduler.lock, an OS file lock held for the life of the process) lets exactly
  one dashboard process per workspace run the automatic-campaign scheduler; a second one refuses to start (CLI) or runs
  without a scheduler (an embedded Dashboard object).
- Background mode keeps a private instance record outside the synchronised project folder:
  %LOCALAPPDATA%\\outreach-system\\instances\\<workspace key>\\instance.json (process id, port, sign-in link) and a
  log. The launcher (scripts/outreach-control.ps1) reads it for Status and Open, and asks for a graceful stop by
  creating stop.request there; the dashboard then stops scheduling, lets a pacing wait end at its safe point and
  exits. Nothing here sends or changes a pause.
"""
import json
import os
from pathlib import Path
import time

from app.gmail_access import workspace_key


class Lock:
    """A non-blocking exclusive OS lock on a file; held until release() or process exit."""

    def __init__(self, path):
        self.path, self.handle = Path(path), None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self):
        if self.handle is None:
            return
        try:
            if os.name == 'nt':
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None


def scheduler_lock(root):
    return Lock(Path(root) / 'output' / 'automation' / 'scheduler.lock')


def instance_dir(root):
    base = os.environ.get('OUTREACH_INSTANCE_DIR') or os.path.join(
        os.environ.get('LOCALAPPDATA') or str(Path.home()), 'outreach-system', 'instances')
    return Path(base) / workspace_key(root)


def write_instance(root, value):
    folder = instance_dir(root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'stop.request').unlink(missing_ok=True)
    temporary = folder / 'instance.json.tmp'
    temporary.write_text(json.dumps({**value, 'workspace': str(Path(root).resolve()), 'written_at': time.time()},
                                    indent=2), encoding='utf-8')
    os.replace(temporary, folder / 'instance.json')
    return folder


def clear_instance(root, pid):
    folder = instance_dir(root)
    try:
        value = json.loads((folder / 'instance.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        value = None
    if value and value.get('pid') == pid:
        (folder / 'instance.json').unlink(missing_ok=True)
    (folder / 'stop.request').unlink(missing_ok=True)


def stop_requested(root):
    return (instance_dir(root) / 'stop.request').is_file()


def redirect_output(root):
    """Background mode: send this process's output to dashboard.log / dashboard-error.log in its instance folder.

    The launcher starts the background dashboard detached (no inherited handles, so a caller that captures the
    launcher's output is never held open by the long-running dashboard); the process writes its own logs instead.
    The logs are appended, so a refused second start never truncates the running instance's log."""
    import sys
    folder = instance_dir(root)
    folder.mkdir(parents=True, exist_ok=True)
    header = f'--- {time.strftime("%Y-%m-%d %H:%M:%S")} process {os.getpid()} ---\n'
    for fd, name in ((1, 'dashboard.log'), (2, 'dashboard-error.log')):
        log = open(folder / name, 'a', encoding='utf-8', errors='replace', buffering=1)
        log.write(header)
        log.flush()
        os.dup2(log.fileno(), fd)   # also catches output written below Python (native libraries, child processes)
        if fd == 1:
            sys.stdout = log
        else:
            sys.stderr = log
    return folder


if __name__ == '__main__':  # python -m app.instance <workspace root>: the launcher's instance folder
    import sys
    print(instance_dir(Path(sys.argv[1]).resolve()))
