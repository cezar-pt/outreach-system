// Shared states and small displays used by every page.
import { useCallback, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { Card } from './ui/Card';
import { cn } from './ui/cn';

export function Page({ title, actions, children, subtitle }) {
  return (
    <div className="space-y-6 p-4 sm:p-8">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold">{title}</h1>
          {subtitle && <p className="mt-1 text-sm text-gray-500">{subtitle}</p>}
        </div>
        {actions && <div className="flex flex-wrap gap-2">{actions}</div>}
      </div>
      {children}
    </div>
  );
}

// The last answer of each read, kept while the dashboard tab stays open, so a page you return to shows what it
// showed before (marked with its time) while it loads again. DISPLAY ONLY: no send, approval or other change ever
// relies on it; the server checks every gate itself at the moment of the action.
const cache = new Map();
const CACHE_SIZE = 40;

function remember(path, data, at) {
  cache.delete(path);
  cache.set(path, { data, at });
  while (cache.size > CACHE_SIZE) cache.delete(cache.keys().next().value);
}

export function forgetCachedReads() {
  cache.clear();
}

// Loads one API resource; reload() refreshes it. Errors keep the server's explanation and hint.
//
// - At most ONE request per resource at a time: the first load, the periodic refresh and reload() share it. A reload()
//   while a request is open runs once more after it (an action's result is never missed), never in parallel.
// - Leaving the page or changing the path aborts the open request; an answer that arrives anyway for an earlier path
//   or an earlier mount is ignored, so it can never replace the page's data.
// - A failed refresh keeps the last data (with the error shown); a read that gets no answer in time ends with an
//   explained error instead of an endless spinner.
// - Periodic refreshes pause while the browser tab is hidden and run once when it is shown again.
// Returned: data, error, loading (nothing to show yet), refreshing (a request is open), updatedAt (ms of the data shown),
// cached (the data shown comes from an earlier visit and has not been reloaded yet), reload().
export function useResource(path, { interval } = {}) {
  const initial = () => {
    const known = path ? cache.get(path) : null;
    return { data: known?.data ?? null, error: null, loading: !!path && !known, refreshing: !!path,
      updatedAt: known?.at ?? null, cached: !!known };
  };
  const [state, setState] = useState(initial);
  const generation = useRef(0);
  const open = useRef(null); // { promise, controller } of the request in flight for this generation
  const again = useRef(false);

  const load = useCallback(() => {
    if (!path) return Promise.resolve();
    if (open.current) {
      again.current = true;
      return open.current.promise;
    }
    const mine = generation.current;
    const controller = new AbortController();
    const current = () => generation.current === mine && !controller.signal.aborted;
    setState((s) => (s.refreshing ? s : { ...s, refreshing: true }));
    const promise = (async () => {
      try {
        do {
          again.current = false;
          try {
            const data = await api.get(path, { signal: controller.signal });
            if (!current()) return;
            const at = Date.now();
            remember(path, data, at);
            setState({ data, error: null, loading: false, refreshing: again.current, updatedAt: at, cached: false });
          } catch (error) {
            if (!current() || error.kind === 'aborted') return;
            setState((s) => ({ ...s, error, loading: false, refreshing: again.current }));
          }
        } while (again.current && current());
      } finally {
        if (generation.current === mine) open.current = null;
      }
    })();
    open.current = { promise, controller };
    return promise;
  }, [path]);

  useEffect(() => {
    generation.current += 1;
    open.current?.controller.abort();
    open.current = null;
    again.current = false;
    setState(initial());
    load();
    const refresh = () => {
      if (!document.hidden && !open.current) load();
    };
    const timer = interval ? setInterval(refresh, interval) : null;
    const shown = () => {
      if (interval && !document.hidden) refresh();
    };
    document.addEventListener('visibilitychange', shown);
    return () => {
      generation.current += 1;
      open.current?.controller.abort();
      open.current = null;
      if (timer) clearInterval(timer);
      document.removeEventListener('visibilitychange', shown);
    };
  }, [load, interval]); // eslint-disable-line react-hooks/exhaustive-deps -- initial() reads only `path`, already in load
  return { ...state, reload: load };
}

function age(ms) {
  const seconds = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (seconds < 60) return `${seconds} s ago`;
  return `${Math.round(seconds / 60)} min ago`;
}

// While a page shows data from an earlier visit, or the last refresh failed, a small fixed note says how old the data
// is (fixed, so it never moves the page under the pointer).
function Freshness({ resource }) {
  const [, tick] = useState(0);
  const stale = resource.data && (resource.cached || resource.error);
  useEffect(() => {
    if (!stale) return undefined;
    const timer = setInterval(() => tick((n) => n + 1), 5000);
    return () => clearInterval(timer);
  }, [stale]);
  if (!stale || !resource.updatedAt) return null;
  const time = new Date(resource.updatedAt).toLocaleTimeString();
  return (
    <div role="status" data-testid="freshness"
      className={cn('fixed bottom-3 right-3 z-30 rounded-md px-3 py-1.5 text-xs shadow',
        resource.error ? 'bg-amber-100 text-amber-900' : 'bg-gray-800 text-gray-100')}>
      {resource.error ? `Could not refresh; showing data from ${time} (${age(resource.updatedAt)})`
        : `Showing data from ${time} (${age(resource.updatedAt)}) · ${resource.refreshing ? 'refreshing…' : 'not refreshed'}`}
    </div>
  );
}

// Service messages begin with a fixed code for logs and the CLI ("automation_policy_invalid: …"); the page shows the
// explanation only.
export const plainMessage = (text) => String(text || '').replace(/^[a-z][a-z0-9_]+:\s*/, '');

export function ErrorBox({ error, className }) {
  if (!error) return null;
  return (
    <div className={cn('rounded-md border border-red-200 bg-red-50 p-3 text-sm text-red-800', className)} role="alert">
      <div className="font-medium">{plainMessage(error.message)}</div>
      {error.hint && <div className="mt-1 text-red-700">{error.hint}</div>}
    </div>
  );
}

// Secondary actions behind a small "More" button (closes when an item is chosen or the pointer clicks elsewhere).
export function Menu({ label = 'More', children, align = 'right' }) {
  const [open, setOpen] = useState(false);
  const box = useRef(null);
  useEffect(() => {
    if (!open) return undefined;
    const close = (e) => { if (!box.current?.contains(e.target)) setOpen(false); };
    document.addEventListener('mousedown', close);
    return () => document.removeEventListener('mousedown', close);
  }, [open]);
  return (
    <div className="relative" ref={box}>
      <button type="button" aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(!open)}
        className="inline-flex h-10 items-center rounded-md border border-gray-300 bg-white px-3 text-sm text-gray-700 hover:bg-gray-50">
        {label} ▾
      </button>
      {open && (
        <div role="menu" onClick={() => setOpen(false)}
          className={cn('absolute z-30 mt-1 min-w-[14rem] rounded-md border border-gray-200 bg-white py-1 shadow-lg',
            align === 'right' ? 'right-0' : 'left-0')}>
          {children}
        </div>
      )}
    </div>
  );
}

export function MenuItem({ onClick, danger, children }) {
  return (
    <button type="button" role="menuitem" onClick={onClick}
      className={cn('block w-full px-3 py-2 text-left text-sm hover:bg-gray-50', danger ? 'text-red-700' : 'text-gray-800')}>
      {children}
    </button>
  );
}

export function Loading({ what = 'Loading' }) {
  const [started] = useState(() => Date.now());
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  const waited = Math.round((Date.now() - started) / 1000);
  return (
    <div className="p-8 text-gray-400">
      {what}…{waited >= 3 && <span className="ml-2 text-xs">(waiting {waited} s)</span>}
    </div>
  );
}

function Retry({ resource }) {
  return (
    <button type="button" onClick={() => resource.reload()} disabled={resource.refreshing}
      className="mt-2 rounded border border-red-300 bg-white px-2 py-0.5 text-xs text-red-800 disabled:opacity-50">
      {resource.refreshing ? 'Retrying…' : 'Retry'}
    </button>
  );
}

export function Resource({ resource, children, what }) {
  if (resource.loading && !resource.data) return <Loading what={what} />;
  if (!resource.data) {
    return (
      <div className="p-8">
        <ErrorBox error={resource.error} />
        {resource.error && <Retry resource={resource} />}
      </div>
    );
  }
  return (
    <>
      {resource.error && (
        <div className="px-8 pt-4">
          <ErrorBox error={resource.error} />
          <Retry resource={resource} />
        </div>
      )}
      {children(resource.data)}
      <Freshness resource={resource} />
    </>
  );
}

export function Empty({ children }) {
  return <Card className="text-sm text-gray-500">{children}</Card>;
}

export function Note({ children, tone = 'info', className, ...rest }) {
  const tones = {
    info: 'border-blue-200 bg-blue-50 text-blue-900',
    warn: 'border-amber-200 bg-amber-50 text-amber-900',
    danger: 'border-red-200 bg-red-50 text-red-900',
    ok: 'border-green-200 bg-green-50 text-green-900',
  };
  return <div className={cn('rounded-md border p-3 text-sm', tones[tone], className)} {...rest}>{children}</div>;
}

const BADGES = {
  ready: 'bg-green-100 text-green-700',
  accepted_by_gmail_api: 'bg-blue-100 text-blue-700',
  accepted: 'bg-blue-100 text-blue-700',
  pending_approval: 'bg-gray-200 text-gray-700',
  approval_expired: 'bg-amber-100 text-amber-800',
  approval_invalid: 'bg-amber-100 text-amber-800',
  held: 'bg-amber-100 text-amber-800',
  suppressed: 'bg-red-100 text-red-700',
  unverifiable: 'bg-red-100 text-red-700',
  failed: 'bg-red-100 text-red-700',
  unknown: 'bg-purple-100 text-purple-800',
  pending: 'bg-purple-100 text-purple-800',
  queued: 'bg-gray-200 text-gray-700',
  running: 'bg-primary/15 text-primary',
  succeeded: 'bg-green-100 text-green-700',
  interrupted: 'bg-amber-100 text-amber-800',
  cancelled: 'bg-gray-200 text-gray-600',
  eligible: 'bg-green-100 text-green-700',
  draft: 'bg-gray-200 text-gray-700',
};

export function Badge({ value, label, title }) {
  return (
    <span
      title={title}
      className={cn('inline-block whitespace-nowrap rounded px-2 py-0.5 text-xs font-semibold', BADGES[value] || 'bg-gray-100 text-gray-700')}
    >
      {label || String(value).replaceAll('_', ' ')}
    </span>
  );
}

export function when(seconds) {
  if (!seconds) return '—';
  return new Date(seconds * 1000).toLocaleString();
}

export function Mono({ children, className }) {
  return <span className={cn('break-all font-mono text-xs', className)}>{children}</span>;
}

export function Short({ value, size = 12 }) {
  if (!value) return '—';
  return (
    <span title={value} className="font-mono text-xs">
      {value.length > size ? value.slice(0, size) + '…' : value}
    </span>
  );
}

export function KeyValues({ rows }) {
  return (
    <dl className="grid grid-cols-[minmax(8rem,max-content)_1fr] gap-x-6 gap-y-1.5 text-sm">
      {rows.filter(Boolean).map(([key, value]) => (
        <div key={key} className="contents">
          <dt className="text-gray-500">{key}</dt>
          <dd className="min-w-0 break-words">{value ?? '—'}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Stat({ label, value, hint, tone }) {
  const tones = { warn: 'text-amber-600', danger: 'text-red-600', ok: 'text-green-600' };
  return (
    <Card className="min-w-[9rem] flex-1">
      <div className={cn('text-2xl font-bold', tones[tone] || 'text-gray-900')}>{value}</div>
      <div className="text-xs text-gray-500">{label}</div>
      {hint && <div className="mt-1 text-[11px] text-gray-400">{hint}</div>}
    </Card>
  );
}

// Explained blockers from the API: what the gate means and what the operator can do.
export function Blockers({ items, empty = 'No mailbox-wide blockers.' }) {
  if (!items?.length) return <Note tone="ok">{empty}</Note>;
  return (
    <div className="space-y-2">
      {items.map((b) => (
        <Note key={b.text} tone="warn">
          <div className="font-medium">{b.meaning}</div>
          {b.text !== b.meaning && <div className="mt-0.5 font-mono text-xs text-amber-800">{b.text}</div>}
          {b.action && <div className="mt-1">Next: {b.action}</div>}
        </Note>
      ))}
    </div>
  );
}

export function QueueState({ item }) {
  if (!item) return <span className="text-xs text-gray-400">not in a send queue</span>;
  return (
    <div className="space-y-1">
      <Badge value={item.status} label={item.label} title={item.meaning} />
      {item.reasons?.length > 0 && (
        <ul className="list-disc pl-4 text-xs text-gray-600">
          {item.reasons.map((r) => (
            <li key={r}>{r}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function JobNotice({ job, onClose }) {
  if (!job) return null;
  return (
    <Note tone="info" className="flex items-center justify-between gap-3">
      <span>
        {job.deduplicated ? 'This request was already submitted as' : 'Started'} job{' '}
        <Link to={`/jobs/${job.id}`}>{job.kind.replaceAll('_', ' ')}</Link> ({job.state}).
      </span>
      {onClose && (
        <button type="button" className="text-xs text-blue-800 underline" onClick={onClose}>
          dismiss
        </button>
      )}
    </Note>
  );
}

// Polls a job until it finishes; returns the latest job record.
export function useJob(id, onDone) {
  const [job, setJob] = useState(null);
  const done = useRef(onDone);
  done.current = onDone;
  useEffect(() => {
    if (!id) return undefined;
    let stop = false;
    let timer;
    const tick = async () => {
      try {
        const value = await api.get(`/jobs/${id}`);
        if (stop) return;
        setJob(value);
        if (['queued', 'running'].includes(value.state)) timer = setTimeout(tick, 1000);
        else done.current?.(value);
      } catch {
        if (!stop) timer = setTimeout(tick, 2000);
      }
    };
    tick();
    return () => {
      stop = true;
      clearTimeout(timer);
    };
  }, [id]);
  return job;
}

// lines: how many recent log lines to show while it runs; a running job that offers a safe stop gets a Cancel button.
export function JobProgress({ id, onDone, lines = 1 }) {
  const job = useJob(id, onDone);
  const [cancelling, setCancelling] = useState(false);
  if (!id) return null;
  if (!job) return <Note>Job submitted…</Note>;
  const tone = { succeeded: 'ok', failed: 'danger', interrupted: 'warn', cancelled: 'warn' }[job.state] || 'info';
  const recent = (job.logs || []).slice(-lines);
  const cancel = async () => {
    setCancelling(true);
    try {
      await api.post(`/jobs/${job.id}/cancel`);
    } catch {
      setCancelling(false);
    }
  };
  return (
    <Note tone={tone}>
      <div className="flex flex-wrap items-center gap-2">
        <Badge value={job.state} /> <Link to={`/jobs/${job.id}`}>{job.kind.replaceAll('_', ' ')} job</Link>
        {job.deduplicated && <span className="text-xs">(already submitted)</span>}
        {job.cancellable && ['queued', 'running'].includes(job.state) && (
          <button type="button" disabled={cancelling || job.cancel_requested} onClick={cancel}
            className="ml-auto rounded border border-current px-2 py-0.5 text-xs disabled:opacity-50">
            {cancelling || job.cancel_requested ? 'Cancelling…' : 'Cancel'}
          </button>
        )}
      </div>
      {job.error && <div className="mt-1">{job.error}</div>}
      {job.recovery && <div className="mt-1 text-xs"><span className="font-medium">What to do: </span>{job.recovery}</div>}
      {!job.error && recent.map((entry) => <div key={entry.id} className="mt-1 text-xs opacity-80">{entry.message}</div>)}
    </Note>
  );
}

// Options for choosing a record by its human label; the identifier stays out of sight.
export function Choose({ value, onChange, options, placeholder = 'Choose…', disabled, className }) {
  return (
    <select
      className={cn('w-full rounded-md border-gray-300 text-sm focus:border-primary focus:ring-primary', className)}
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
    >
      <option value="">{placeholder}</option>
      {options.map((o) => (
        <option key={o.value} value={o.value} disabled={o.disabled}>{o.label}</option>
      ))}
    </select>
  );
}

// One-line state for a prerequisite or workflow step.
const STEP_TONE = { done: 'bg-emerald-500', ok: 'bg-emerald-500', todo: 'bg-gray-300', attention: 'bg-amber-400',
  blocked: 'bg-red-500', missing: 'bg-red-500' };

export function Dot({ state, title }) {
  return <span title={title || state} className={cn('inline-block h-2.5 w-2.5 shrink-0 rounded-full', STEP_TONE[state] || 'bg-gray-300')} />;
}
