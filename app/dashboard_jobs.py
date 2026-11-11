"""Persistent dashboard jobs: status, logs, bounded concurrency and explicit restart.

Jobs are dashboard runtime state, kept in their own SQLite file next to the
ledger (output/dashboard/jobs.db), never in the mailer ledger. A job runs one
existing application service. When the dashboard stops, a running or queued
job is marked ``interrupted`` and is never resumed automatically: the operator
inspects the ledger and starts a new job explicitly (``retry_of`` links it).
Error text follows the CLI: ValueError messages are shown, other exceptions
only by type, so provider responses and tokens never reach the log.
"""
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid

STATES = ('queued', 'running', 'succeeded', 'failed', 'interrupted', 'cancelled')
ACTIVE = ('queued', 'running')
SCHEMA = 1
MAX_LOG = 2000


class JobRefused(ValueError):
    """The job was not queued (duplicate, busy scope, full queue or invalid input)."""


class JobCancelled(Exception):
    """Raised inside a running job at a point where stopping is safe."""


@dataclass(frozen=True)
class Kind:
    name: str
    run: object                  # run(context, params) -> JSON-serializable result
    lane: str = 'ledger'
    scope: object = None         # scope(params) -> str; one active job per (kind group, scope)
    group: str = None            # kinds sharing a group are mutually exclusive per scope
    cancel_running: bool = False  # the service offers a safe stop point while running
    restartable: bool = True


class Context:
    def __init__(self, runner, job_id):
        self.runner, self.job_id = runner, job_id

    def log(self, message, level='info'):
        self.runner._log(self.job_id, message, level)

    def cancelled(self):
        with self.runner._connect() as conn:
            return bool(conn.execute('SELECT cancel_requested FROM jobs WHERE id=?', (self.job_id,)).fetchone()[0])

    def check(self):
        if self.cancelled():
            raise JobCancelled()


def describe_error(exc):
    if isinstance(exc, JobCancelled):
        return 'Cancelled by the operator at a safe stop point.'
    if isinstance(exc, ValueError):
        return str(exc)[:1000] or type(exc).__name__
    return f'Stopped ({type(exc).__name__}): inspect the ledger status; no automatic retry was made.'


class JobRunner:
    def __init__(self, path, kinds, *, workers=2, lanes=None, max_pending=20, on_finish=None):
        self.path = Path(path)
        self.on_finish = on_finish  # called (job id) after every recorded outcome, e.g. to wake a scheduler
        self.kinds = {k.name: k for k in kinds}
        self.workers, self.lanes, self.max_pending = workers, dict(lanes or {'ledger': 1}), max_pending
        self._lock = threading.Condition()
        self._running = {}
        self._threads = []
        self._stopping = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            version = conn.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, SCHEMA):
                raise ValueError('dashboard_jobs_schema_unsupported: move output/dashboard/jobs.db aside.')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, lane TEXT NOT NULL, scope TEXT,
                    params_json TEXT NOT NULL, state TEXT NOT NULL CHECK (state IN
                    ('queued','running','succeeded','failed','interrupted','cancelled')),
                    idempotency_key TEXT UNIQUE, operator TEXT, retry_of TEXT REFERENCES jobs(id),
                    cancel_requested INTEGER NOT NULL DEFAULT 0, result_json TEXT, error TEXT,
                    created_at REAL NOT NULL, started_at REAL, finished_at REAL);
                CREATE INDEX IF NOT EXISTS ix_jobs_state ON jobs(state, created_at);
                CREATE TABLE IF NOT EXISTS job_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                    at REAL NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS ix_job_logs_job ON job_logs(job_id, id);
            ''')
            conn.execute(f'PRAGMA user_version={SCHEMA}')

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        return _Closing(conn)

    # ------------------------------------------------------------ lifecycle
    def start(self):
        self.recover()
        for number in range(self.workers):
            thread = threading.Thread(target=self._work, name=f'dashboard-job-{number}', daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout=5):
        with self._lock:
            self._stopping = True
            self._lock.notify_all()
        for thread in self._threads:
            thread.join(timeout)

    def recover(self):
        """A previous dashboard process ended: its unfinished jobs never continue by themselves."""
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute("SELECT id, state FROM jobs WHERE state IN ('queued','running')").fetchall()
            for row in rows:
                conn.execute("UPDATE jobs SET state='interrupted', finished_at=?, error=? WHERE id=?",
                             (now, 'The dashboard stopped before this job finished. Inspect the ledger, then start '
                                   'a new job explicitly if it is still needed.', row['id']))
                self._log_on(conn, row['id'], 'Marked interrupted on dashboard start (was ' + row['state'] + '); '
                             'it is not run again automatically.', 'warning')
        return len(rows)

    # ------------------------------------------------------------ submission
    def submit(self, kind, params, *, idempotency_key=None, operator=None, retry_of=None):
        definition = self.kinds.get(kind)
        if definition is None:
            raise JobRefused('dashboard_job_kind_unknown')
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 80):
            raise JobRefused('dashboard_idempotency_key_invalid')
        params_json = json.dumps(params, sort_keys=True)
        if len(params_json) > 200000:
            raise JobRefused('dashboard_job_parameters_too_large')
        scope = definition.scope(params) if definition.scope else None
        group = definition.group or definition.name
        with self._lock, self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                if idempotency_key is not None:
                    existing = conn.execute('SELECT * FROM jobs WHERE idempotency_key=?', (idempotency_key,)).fetchone()
                    if existing is not None:
                        conn.execute('COMMIT')
                        if existing['kind'] != kind or existing['params_json'] != params_json:
                            raise JobRefused('dashboard_idempotency_key_reused: this request key belongs to another job.')
                        return {**self._row(existing), 'deduplicated': True}
                if scope is not None:
                    kinds = [k.name for k in self.kinds.values() if (k.group or k.name) == group]
                    busy = conn.execute(f"SELECT id, kind FROM jobs WHERE state IN ('queued','running') AND scope=? "
                                        f"AND kind IN ({','.join('?' * len(kinds))})", (scope, *kinds)).fetchone()
                    if busy is not None:
                        raise JobRefused(f'dashboard_job_already_active: job {busy["id"]} ({busy["kind"]}) is still '
                                         'queued or running for the same scope; wait for it or cancel it.')
                pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
                if pending >= self.max_pending:
                    raise JobRefused('dashboard_job_queue_full: wait for queued jobs to finish.')
                if retry_of is not None:
                    previous = conn.execute('SELECT kind, state FROM jobs WHERE id=?', (retry_of,)).fetchone()
                    if previous is None or previous['kind'] != kind or previous['state'] in ACTIVE:
                        raise JobRefused('dashboard_retry_invalid: retry only a finished job of the same kind.')
                identity = str(uuid.uuid4())
                conn.execute('INSERT INTO jobs (id, kind, lane, scope, params_json, state, idempotency_key, operator, '
                             'retry_of, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (identity, kind, definition.lane, scope, params_json, 'queued', idempotency_key, operator,
                              retry_of, time.time()))
                self._log_on(conn, identity, 'Queued' + (f' as a new run of job {retry_of}' if retry_of else '') + '.')
                conn.execute('COMMIT')
            except BaseException:
                if conn.in_transaction:
                    conn.execute('ROLLBACK')
                raise
            self._lock.notify_all()
        # job_created=True only for the request that inserted the job (the HTTP layer answers 202 Accepted for it);
        # a repeated request with the same key gets the existing job back with deduplicated=True (200).
        return {**self.get(identity), 'job_created': True}

    def find(self, idempotency_key, kind):
        """The job an earlier identical click created, if any."""
        if not isinstance(idempotency_key, str):
            return None
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM jobs WHERE idempotency_key=?', (idempotency_key,)).fetchone()
        if row is None:
            return None
        if row['kind'] != kind:
            raise JobRefused('dashboard_idempotency_key_reused: this request key belongs to another job.')
        return {**self._row(row), 'deduplicated': True}

    def retry(self, job_id, *, idempotency_key=None, operator=None):
        job = self.get(job_id)
        if not self.kinds[job['kind']].restartable:
            raise JobRefused('dashboard_retry_not_offered: start this operation again from its page.')
        return self.submit(job['kind'], job['params'], idempotency_key=idempotency_key, operator=operator, retry_of=job_id)

    def cancel(self, job_id):
        with self._lock, self._connect() as conn:
            row = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row['state'] == 'queued':
                conn.execute("UPDATE jobs SET state='cancelled', finished_at=?, error=? WHERE id=? AND state='queued'",
                             (time.time(), 'Cancelled before it started.', job_id))
                self._log_on(conn, job_id, 'Cancelled before it started.')
            elif row['state'] == 'running':
                if not self.kinds[row['kind']].cancel_running:
                    raise JobRefused('dashboard_cancel_unavailable: this operation has no safe stop point and '
                                     'will finish by itself.')
                conn.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?', (job_id,))
                self._log_on(conn, job_id, 'Cancellation requested; the job stops at its next safe point.', 'warning')
            else:
                raise JobRefused('dashboard_job_finished: nothing to cancel.')
        return self.get(job_id)

    # ------------------------------------------------------------ queries
    def get(self, job_id):
        with self._connect() as conn:
            row = conn.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._row(row)

    def list(self, limit=100, state=None, kind=None):
        query, args = 'SELECT * FROM jobs', []
        conditions = []
        if state:
            conditions.append('state=?'); args.append(state)
        if kind:
            conditions.append('kind=?'); args.append(kind)
        if conditions:
            query += ' WHERE ' + ' AND '.join(conditions)
        query += ' ORDER BY created_at DESC LIMIT ?'
        args.append(max(1, min(int(limit), 500)))
        with self._connect() as conn:
            return [self._row(r) for r in conn.execute(query, args).fetchall()]

    def logs(self, job_id, after=0):
        with self._connect() as conn:
            rows = conn.execute('SELECT id, at, level, message FROM job_logs WHERE job_id=? AND id>? ORDER BY id LIMIT ?',
                                (job_id, int(after), MAX_LOG)).fetchall()
        return [dict(r) for r in rows]

    def _row(self, row):
        job = dict(row)
        job['params'] = json.loads(job.pop('params_json'))
        job['result'] = json.loads(job.pop('result_json')) if job['result_json'] is not None else None
        job['cancel_requested'] = bool(job['cancel_requested'])
        definition = self.kinds.get(job['kind'])
        job['restartable'] = bool(definition and definition.restartable and job['state'] not in ACTIVE)
        job['cancellable'] = bool(definition and (job['state'] == 'queued'
                                                  or job['state'] == 'running' and definition.cancel_running))
        return job

    # ------------------------------------------------------------ execution
    def _log(self, job_id, message, level='info'):
        with self._connect() as conn:
            self._log_on(conn, job_id, message, level)

    @staticmethod
    def _log_on(conn, job_id, message, level='info'):
        conn.execute('INSERT INTO job_logs (job_id, at, level, message) VALUES (?,?,?,?)',
                     (job_id, time.time(), level, str(message)[:4000]))

    def _next(self):
        """Oldest queued job whose lane has capacity; claimed atomically."""
        with self._connect() as conn:
            for row in conn.execute("SELECT id, lane FROM jobs WHERE state='queued' ORDER BY created_at").fetchall():
                if self._running.get(row['lane'], 0) >= self.lanes.get(row['lane'], 1):
                    continue
                claimed = conn.execute("UPDATE jobs SET state='running', started_at=? WHERE id=? AND state='queued'",
                                       (time.time(), row['id'])).rowcount
                if claimed:
                    self._running[row['lane']] = self._running.get(row['lane'], 0) + 1
                    return row['id'], row['lane']
        return None

    def _work(self):
        while True:
            with self._lock:
                claimed = None
                while not self._stopping and (claimed := self._next()) is None:
                    self._lock.wait(1)
                if self._stopping:
                    return
            job_id, lane = claimed
            try:
                self._execute(job_id)
            finally:
                with self._lock:
                    self._running[lane] -= 1
                    self._lock.notify_all()

    def _execute(self, job_id):
        job = self.get(job_id)
        context = Context(self, job_id)
        self._log(job_id, 'Started.')
        try:
            result = self.kinds[job['kind']].run(context, job['params'])
            state, error = 'succeeded', None
            # A service can finish with a recorded result that is still not a success (as the CLI exits 1).
            if isinstance(result, dict) and '__failure__' in result:
                state, error = 'failed', str(result.pop('__failure__'))
        except BaseException as exc:  # noqa: BLE001 - every outcome is recorded; nothing is retried here
            result, state, error = None, ('cancelled' if isinstance(exc, JobCancelled) else 'failed'), describe_error(exc)
            if not isinstance(exc, Exception):
                raise
        with self._connect() as conn:
            conn.execute('UPDATE jobs SET state=?, result_json=?, error=?, finished_at=? WHERE id=?',
                         (state, json.dumps(result) if result is not None else None, error, time.time(), job_id))
            self._log_on(conn, job_id, 'Finished: ' + state + (' - ' + error if error else '') + '.',
                         'info' if state == 'succeeded' else 'error')
        if self.on_finish is not None:
            try:
                self.on_finish(job_id)
            except Exception:  # noqa: BLE001 - a notification never changes the recorded outcome
                pass

    def wait(self, job_id, timeout=30):
        """Testing and CLI helper: block until the job leaves the active states."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.get(job_id)
            if job['state'] not in ACTIVE:
                return job
            time.sleep(.05)
        raise TimeoutError(job_id)


class _Closing:
    """sqlite3 connection as a context manager that closes (sqlite3's own only commits)."""
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        self.conn.close()
