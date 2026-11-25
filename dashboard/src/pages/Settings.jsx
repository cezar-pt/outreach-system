// Settings: the small control behind the three everyday sections. Your name, the Gmail connection (with the direct
// fix when it needs reconnecting), whether sending is unlocked or paused, the mailbox pacing, recent problems with
// what to do, and the optional advanced tools. Opening it makes no Gmail, Docker or AI request.
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { api, requestKey } from '../api';
import { useConfirm, useNotify, useSession } from '../context';
import { Dot, ErrorBox, JobProgress, Note, Page, Resource, plainMessage, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';

const ADVANCED = [
  ['/settings/setup', 'Full setup check', 'Every prerequisite of this computer with what to fix (Python, ledger, Gmail sign-in files, capture, renderer, AI).'],
  ['/settings/jobs', 'Background tasks', 'Every preparation, send and mailbox task with its log (troubleshooting).'],
  ['/inbox', 'Mailbox events', 'Replies, opt-outs and bounces the background reading found; review a held recipient.'],
  ['/ai-concepts', 'Proposal mockups (AI)', 'Optional AI-assisted proposals of software or website concepts (briefs and mockups); not used by email campaigns.'],
  ['/concepts', 'Concepts & mockups', 'Software and website concept pictures from a fixed package catalogue, for editorial emails.'],
  ['/drafts', 'Manual emails', 'Hand-written editorial drafts and review batches.'],
  ['/evidence', 'Website evidence', 'Website captures used by the AI-assisted mode.'],
  ['/advanced/campaigns', 'Manual sending', 'Dry runs and explicit send runs per campaign (the older manual workflow).'],
  ['/outbox', 'Outbox', 'Every stored message and its state.'],
];

function Name({ current }) {
  const { refresh } = useSession();
  const notify = useNotify();
  const [name, setName] = useState(current || '');
  const [error, setError] = useState(null);
  const save = async () => {
    setError(null);
    try {
      await api.put('/config/dashboard', { operator: name.trim() });
      await refresh();
      notify({ message: 'Name saved.' });
    } catch (err) { setError(err); }
  };
  return (
    <Card>
      <CardTitle>Your name</CardTitle>
      <p className="mb-2 text-sm text-gray-600">Recorded with campaign actions (create, start, pause, email and signature changes, deletion).</p>
      <div className="flex flex-wrap gap-2">
        <Input className="w-64" value={name} maxLength={120} onChange={(e) => setName(e.target.value)} />
        <Button variant="outline" disabled={name.trim().length < 2 || name.trim() === current} onClick={save}>Save</Button>
      </div>
      <ErrorBox error={error} className="mt-2" />
    </Card>
  );
}

function Gmail({ gmail, onChanged }) {
  const confirm = useConfirm();
  const [job, setJob] = useState(null);
  const [error, setError] = useState(null);
  const access = gmail.access || {};
  const persistent = access.persistent;
  const connect = async () => {
    const ok = await confirm({ title: 'Connect Gmail?', message: 'Your browser opens Google’s consent page. Choose the sending account and allow reading and sending, within five minutes. Nothing is read or sent now.', confirmLabel: 'Open Google sign-in' });
    if (!ok) return;
    setError(null);
    try { setJob((await api.post('/setup/signin', { confirm: true, offline: true, idempotency_key: requestKey() })).id); } catch (err) { setError(err); }
  };
  const disconnect = async () => {
    const ok = await confirm({ title: 'Disconnect Gmail?', message: 'The stored access is removed from this computer. Sending and reply reading stop until you connect again.', confirmLabel: 'Disconnect', destructive: true });
    if (!ok) return;
    try { await api.post('/gmail/access/disconnect', { confirm: true }); onChanged(); } catch (err) { setError(err); }
  };
  const state = gmail.ready && (!persistent || access.state === 'ok') ? 'ok' : access.state === 'retrying' ? 'attention' : 'blocked';
  const text = persistent
    ? access.state === 'reconnect_required' ? `Reconnect required: ${access.reason || 'the access is no longer valid'}.`
      : access.state === 'retrying' ? `Connected as ${access.account}; renewing (${access.reason}).`
        : `Connected as ${access.account}; renewed automatically.`
    : gmail.ready ? 'Signed in for about an hour only; connect lasting access for unattended campaigns.' : (gmail.reason || 'Not connected.');
  return (
    <Card data-testid="gmail-connection">
      <CardTitle aside={<Dot state={state} />}>Gmail connection</CardTitle>
      <p className="text-sm text-gray-700">{text}</p>
      <p className="mt-1 text-xs text-gray-500">Replies, opt-outs and bounces are read in the background; you answer conversations in Gmail itself.</p>
      <div className="mt-3 flex flex-wrap gap-2">
        {(!persistent || access.state === 'reconnect_required') && access.store_available !== false && (
          <Button onClick={connect} disabled={!!job}>{persistent ? 'Reconnect Gmail' : 'Connect Gmail'}</Button>
        )}
        {persistent && <Button variant="secondary" onClick={disconnect}>Disconnect</Button>}
      </div>
      <ErrorBox error={error} className="mt-2" />
      {job && <div className="mt-2"><JobProgress id={job} onDone={() => { setJob(null); onChanged(); }} /></div>}
      {access.store_available === false && <Note tone="warn" className="mt-2">The Windows credential store is not available; see the full setup check.</Note>}
    </Card>
  );
}

function Pacing({ pacing, onChanged }) {
  const confirm = useConfirm();
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState(null);
  const [reason, setReason] = useState('');
  const [error, setError] = useState(null);
  if (!pacing || pacing.error) return <p className="text-sm text-gray-600">{pacing?.error || 'Mailbox pacing unknown.'}</p>;
  const limits = values || pacing.limits;
  const labels = { daily_limit: 'Emails per 24 hours (0 = no local cap)', window_limit: 'Emails per pacing window', window_seconds: 'Pacing window (seconds)', poll_max_age_seconds: 'Mailbox reading fresh for (seconds)' };
  const save = async () => {
    const ok = await confirm({ title: 'Change the mailbox pacing?', message: 'It applies to every campaign. Unsent emails are authorized again under the new values; nothing is sent by this change, and Gmail’s own limits still apply.', confirmLabel: 'Change' });
    if (!ok) return;
    setError(null);
    try {
      await api.post('/mailer/pacing', { confirm: true, reason, values: Object.fromEntries(Object.entries(limits).map(([k, v]) => [k, Number(v)])) });
      setOpen(false); setValues(null); onChanged();
    } catch (err) { setError(err); }
  };
  return (
    <div className="space-y-2 text-sm" data-testid="mailbox-pacing">
      <p className="text-gray-700">
        At most {pacing.limits.window_limit} email(s) per {pacing.limits.window_seconds} s
        {pacing.limits.daily_limit ? ` and ${pacing.limits.daily_limit} per 24 hours` : ', no local daily cap'}; {pacing.sent_last_24h} sent in the last 24 hours.
        {pacing.backoff_until && pacing.backoff_until * 1000 > Date.now() ? ` Gmail asked to wait until ${when(pacing.backoff_until)}.` : ''}
      </p>
      <button type="button" className="text-xs text-primary underline" onClick={() => setOpen(!open)}>{open ? 'Close' : 'Change the pacing'}</button>
      {open && (
        <div className="space-y-2 rounded-md border border-gray-200 p-3">
          <div className="grid gap-3 md:grid-cols-2">
            {Object.keys(labels).map((k) => (
              <Field key={k} label={labels[k]} help={`${pacing.bounds[k].min}–${pacing.bounds[k].max}`}>
                <Input type="number" min={pacing.bounds[k].min} max={pacing.bounds[k].max} value={limits[k]} onChange={(e) => setValues({ ...limits, [k]: e.target.value })} />
              </Field>
            ))}
          </div>
          <Field label="Reason"><Input value={reason} maxLength={1000} onChange={(e) => setReason(e.target.value)} /></Field>
          <ErrorBox error={error} />
          <Button size="sm" disabled={!reason.trim()} onClick={save}>Save pacing</Button>
        </div>
      )}
    </div>
  );
}

export default function Settings() {
  const resource = useResource('/settings/overview');
  return (
    <Page title="Settings">
      <Resource resource={resource} what="Loading settings">
        {(data) => (
          <div className="grid gap-6 xl:grid-cols-2">
            <Gmail gmail={data.gmail} onChanged={resource.reload} />
            <Card>
              <CardTitle>Sending</CardTitle>
              <ul className="mb-3 space-y-1 text-sm">
                <li className="flex items-start gap-2"><Dot state={data.sending_unlocked ? 'ok' : 'blocked'} />
                  {data.sending_unlocked ? 'Sending is unlocked in this dashboard session.' : 'Sending is locked in this session: restart the dashboard with sending enabled (launcher Stop, then Start). Preparation still runs.'}</li>
                <li className="flex items-start gap-2"><Dot state={data.mailer.paused ? 'attention' : 'ok'} />
                  <span>{data.mailer.paused ? 'Sending is paused for the mailbox; Resume sending on a campaign page continues it.' : 'The mailbox is not paused.'}
                    {(data.mailer.blockers || []).length > 0 && <ul className="list-disc pl-5 text-xs text-gray-600">{data.mailer.blockers.map((b) => <li key={b}>{plainMessage(b)}</li>)}</ul>}</span></li>
                <li className="flex items-start gap-2"><Dot state={data.scheduler.running ? 'ok' : 'blocked'} />
                  {data.scheduler.running ? 'Campaigns are prepared and sent in the background while the dashboard runs.' : plainMessage(data.scheduler.reason)}</li>
              </ul>
              <Pacing pacing={data.pacing} onChanged={resource.reload} />
            </Card>
            <Name current={data.operator} />
            <Card>
              <CardTitle aside={<Link to="/settings/jobs" className="text-sm">All background tasks</Link>}>Recent problems</CardTitle>
              {data.problems.length === 0 ? <p className="text-sm text-gray-500">None.</p> : (
                <ul className="space-y-2 text-sm">
                  {data.problems.map((p) => (
                    <li key={p.id}>
                      <Link to={`/jobs/${p.id}`}>{p.kind.replaceAll('_', ' ')}</Link> <span className="text-xs text-gray-500">{p.state} {when(p.finished_at)}</span>
                      {p.error && <div className="text-xs text-red-700">{plainMessage(p.error)}</div>}
                      {p.recovery && <div className="text-xs text-gray-600">What to do: {p.recovery}</div>}
                    </li>
                  ))}
                </ul>
              )}
            </Card>
            <Card className="xl:col-span-2">
              <CardTitle>Advanced tools</CardTitle>
              <p className="mb-3 text-sm text-gray-600">Not needed for email campaigns. Each opens only when you choose it.</p>
              <ul className="grid gap-2 md:grid-cols-2">
                {ADVANCED.map(([to, label, text]) => (
                  <li key={to} className="text-sm"><Link to={to} className="font-medium">{label}</Link><div className="text-xs text-gray-500">{text}</div></li>
                ))}
              </ul>
            </Card>
          </div>
        )}
      </Resource>
    </Page>
  );
}
