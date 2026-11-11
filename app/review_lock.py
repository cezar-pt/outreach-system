"""Local cross-process synchronization. No remote-call atomicity is implied."""
from contextlib import contextmanager
from functools import wraps
import inspect
from pathlib import Path
import os
import time

from app.paths import ROOT


@contextmanager
def local_lock(path, timeout=5):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b'\0'); handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            handle.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise ValueError('Another local review/delivery operation holds the lock.') from None
                time.sleep(.02)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def review_boundary(root=ROOT):
    return local_lock(Path(root) / 'output/review-dispatch.lock')


def synchronized_review(function):
    signature = inspect.signature(function)
    @wraps(function)
    def synchronized(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        with review_boundary(bound.arguments.get('root', ROOT)):
            return function(*args, **kwargs)
    return synchronized
