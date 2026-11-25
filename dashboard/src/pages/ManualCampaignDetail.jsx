import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import {
  Badge, Blockers, Dot, Empty, ErrorBox, JobProgress, KeyValues, Note, Page, QueueState, Resource, Short, useResource, when,
} from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';
import { useConfirm, useNotify, useSession } from '../context';
import { BatchApproval } from './Drafts';

const TABS = { workflow: 'Workflow', messages: 'Messages', batches: 'Review batches', send: 'Sending', targeting: 'Targeting' };

const STEP_LABELS = { contact: 'Contact', evidence: 'Evidence', email: 'Email', mockups: 'Pictures', review: 'Preview',
  approval: 'Approval', send: 'Send', replies: 'Replies' };
// Where each next step is done in the dashboard.
const STEP_LINKS = { contact: '/uploads', evidence: '/evidence', email: '/drafts', mockups: '/concepts', review: '/drafts',
  approval: '/drafts', replies: '/inbox' };

function Workflow({ name, onSend }) {
  const resource = useResource(`/campaigns/${encodeURIComponent(name)}/workflow`);
  return (
    <Resource resource={resource} what="Loading the workflow">
      {(flow) => (
        <div className="space-y-4">
          <Note>{flow.note} Contacts in this campaign's target countries are listed.</Note>
          <Blockers items={flow.global_blockers} />
          {!flow.contacts.length ? <Empty>No imported contact is in this campaign's target countries. <Link to="/uploads">Upload contacts</Link>.</Empty> : (
            <div className="overflow-auto rounded-lg border border-gray-200 bg-white">
              <table className="data">
                <thead>
                  <tr><th>Contact</th>{flow.steps.map((s) => <th key={s} className="text-center">{STEP_LABELS[s]}</th>)}<th>Next</th></tr>
                </thead>
                <tbody>
                  {flow.contacts.map((c) => (
                    <tr key={c.lead_id}>
                      <td>{c.company}<div className="text-xs text-gray-500">{c.to}</div></td>
                      {flow.steps.map((s) => (
                        <td key={s} className="text-center"><Dot state={c.steps[s]?.state} title={`${STEP_LABELS[s]}: ${c.steps[s]?.text}`} /></td>
                      ))}
                      <td className="min-w-[16rem] text-xs">
                        {c.next ? (
                          <div className={c.next.blocked ? 'text-red-700' : ''}>
                            <span className="font-medium">{STEP_LABELS[c.next.step]}{c.next.blocked ? ' (blocked)' : ''}: </span>
                            {c.next.step === 'send' ? <button type="button" className="text-primary underline" onClick={onSend}>{c.next.text}</button>
                              : STEP_LINKS[c.next.step] ? <Link to={STEP_LINKS[c.next.step]}>{c.next.text}</Link> : c.next.text}
                          </div>
                        ) : <span className="text-emerald-700">All steps done.</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          <div className="flex flex-wrap gap-4 text-xs text-gray-500">
            <span className="flex items-center gap-1"><Dot state="done" /> done</span>
            <span className="flex items-center gap-1"><Dot state="todo" /> to do</span>
            <span className="flex items-center gap-1"><Dot state="blocked" /> blocked (hover for the reason)</span>
          </div>
        </div>
      )}
    </Resource>
  );
}

function Messages({ data }) {
  if (!data.queue.length) return <Empty>No message in this campaign yet. Render and approve a review batch first.</Empty>;
  return (
    <Card className="overflow-auto">
      <table className="data">
        <thead>
          <tr>
            <th>Recipient</th>
            <th>State and reasons</th>
            <th>What it means</th>
          </tr>
        </thead>
        <tbody>
          {data.queue.map((item) => (
            <tr key={item.outbox_id}>
              <td>
                <Link to={`/outbox/${item.outbox_id}`}>{item.to}</Link>
              </td>
              <td><QueueState item={item} /></td>
              <td className="max-w-md text-xs text-gray-600">
                {item.meaning}
                {item.action && <div className="mt-1 font-medium text-gray-800">Next: {item.action}</div>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </Card>
  );
}

function Batches({ data, reload }) {
  if (!data.batches.length) {
    return <Empty>No review batch for this campaign. Render one on the <Link to="/drafts">Drafts &amp; batches</Link> page.</Empty>;
  }
  return (
    <div className="space-y-4">
      {data.batches.map((b) => (
        <BatchApproval key={b.batch} batch={b} onDone={reload} />
      ))}
    </div>
  );
}

function PauseResume({ data, reload }) {
  const notify = useNotify();
  const confirm = useConfirm();
  const { session } = useSession();
  const [operator, setOperator] = useState('');
  const [text, setText] = useState('');
  const [error, setError] = useState(null);
  const act = async () => {
    setError(null);
    try {
      if (data.paused) {
        const ok = await confirm({
          title: 'Resume the mailer?',
          message: 'Resuming allows later explicit send runs. It sends nothing by itself, and every send gate still applies.',
          confirmLabel: 'Resume',
        });
        if (!ok) return;
        await api.post('/mailer/resume', { operator, notes: text, confirm: true });
        notify({ message: 'Mailer resumed. Nothing was sent.' });
      } else {
        await api.post('/mailer/pause', { operator, reason: text });
        notify({ message: 'Mailer paused. A running send stops before its next message.' });
      }
      setText('');
      reload();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>{data.paused ? 'Mailer is paused' : 'Mailer is not paused'}</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        {data.paused
          ? 'No message is submitted while paused. Resume only when you intend to run an explicit send.'
          : 'Pausing stops further submissions at mailbox scope, including a send run in progress (before its next message).'}
        {!session?.sending_unlocked && ' Send runs are also locked in this dashboard session.'}
      </p>
      <div className="grid gap-3 md:grid-cols-3">
        <Field label="Operator">
          <Input value={operator} onChange={(e) => setOperator(e.target.value)} />
        </Field>
        <Field label={data.paused ? 'Notes' : 'Reason'} className="md:col-span-2">
          <Input value={text} onChange={(e) => setText(e.target.value)} />
        </Field>
      </div>
      <ErrorBox error={error} className="mt-3" />
      <Button className="mt-3" variant={data.paused ? 'outline' : 'destructive'} disabled={!operator.trim() || !text.trim()} onClick={act}>
        {data.paused ? 'Resume mailer' : 'Pause mailer now'}
      </Button>
    </Card>
  );
}

function SendPanel({ name, data, reload }) {
  const { session } = useSession();
  const confirm = useConfirm();
  const [limit, setLimit] = useState(1);
  const [plan, setPlan] = useState(null);
  const [operator, setOperator] = useState('');
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const [busy, setBusy] = useState(false);

  const preview = async () => {
    setError(null);
    try {
      setPlan(await api.post(`/campaigns/${encodeURIComponent(name)}/dry-run`, { limit: Number(limit) }));
    } catch (err) {
      setError(err);
    }
  };

  const send = async () => {
    const ok = await confirm({
      title: `Send up to ${plan.would_send.length} message(s)?`,
      message: (
        <>
          <p>This run submits approved messages through Gmail to: {plan.would_send.join(', ')}.</p>
          <p>
            Each submission re-checks pause, approval, suppressions, holds, mailbox freshness and limits. Gmail API
            acceptance is not inbox delivery. An uncertain outcome stops the run and is never resent automatically.
          </p>
        </>
      ),
      confirmLabel: 'Send',
      destructive: true,
      typed: name,
    });
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      const started = await api.post(`/campaigns/${encodeURIComponent(name)}/send`, {
        limit: Number(limit), operator, confirm_campaign: name, expected_recipients: plan.would_send, idempotency_key: key,
      });
      setJob(started.id);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  const locked = !session?.sending_unlocked;
  return (
    <div className="space-y-4">
      <PauseResume data={data} reload={reload} />
      <Card>
        <CardTitle>Plan a send run</CardTitle>
        <p className="mb-3 text-sm text-gray-600">
          A dry run reads only the ledger: no Gmail access, no token read, no change.
        </p>
        <div className="flex flex-wrap items-end gap-3">
          <Field label="At most this many messages">
            <Input type="number" min={1} max={500} value={limit} onChange={(e) => { setLimit(e.target.value); setPlan(null); }} className="w-32" />
          </Field>
          <Button variant="outline" onClick={preview}>Dry run</Button>
        </div>
        {plan && (
          <div className="mt-4 space-y-3">
            <Blockers items={plan.global_blockers_explained} />
            <KeyValues
              rows={[
                ['Would send to', plan.would_send.length ? plan.would_send.join(', ') : 'nobody'],
                ['Reads the mailbox first', plan.would_poll_first ? 'yes (last read is not fresh)' : 'no'],
                ['Quota now', `${plan.quota.daily_remaining ?? 'no local daily cap'} today, ${plan.quota.window_remaining} in this window`],
              ]}
            />
          </div>
        )}
      </Card>
      <Card>
        <CardTitle>Send</CardTitle>
        {locked ? (
          <Note tone="warn">
            Sending is locked in this dashboard session. To allow explicit send runs, restart it with{' '}
            <code className="font-mono">python -m app dashboard --enable-sending</code>. The mailer stays paused until
            you resume it, and every gate still applies.
          </Note>
        ) : (
          <div className="space-y-3">
            <Field label="Operator" help="Recorded with every attempt.">
              <Input value={operator} onChange={(e) => setOperator(e.target.value)} className="max-w-sm" />
            </Field>
            <Button
              variant="destructive"
              disabled={busy || !plan || !plan.would_send.length || plan.global_blockers.length > 0 || !operator.trim() || !!job}
              onClick={send}
            >
              Send the planned messages
            </Button>
            {!plan && <p className="text-xs text-gray-500">Run a dry run first; the send is bound to that plan.</p>}
          </div>
        )}
        <ErrorBox error={error} className="mt-3" />
        {job && (
          <div className="mt-3 space-y-2">
            <JobProgress id={job} onDone={() => { reload(); setPlan(null); setKey(requestKey()); }} />
            <Button variant="ghost" size="sm" onClick={() => setJob(null)}>Start another plan</Button>
          </div>
        )}
      </Card>
    </div>
  );
}

function Targeting({ data }) {
  const t = data.targeting;
  if (!t) return <Empty>This campaign is not registered.</Empty>;
  return (
    <Card>
      <KeyValues
        rows={[
          ['Campaign', t.campaign],
          ['Purpose', t.purpose],
          ['Target countries', t.target_countries.join(', ') || '—'],
          t.recipient && ['Requesting recipient', t.recipient],
          ['Reviewer', t.reviewer],
          ['Evidence', t.evidence],
          ['Registered', when(t.created_at)],
          ['Record hash', <Short key="h" value={t.record_sha256} size={24} />],
        ]}
      />
    </Card>
  );
}

export default function ManualCampaignDetail() {
  const { name } = useParams();
  const resource = useResource(`/campaigns/${encodeURIComponent(name)}`);
  const [tab, setTab] = useState(() => (TABS[window.location.hash.slice(1)] ? window.location.hash.slice(1) : 'workflow'));
  const choose = (value) => {
    setTab(value);
    window.history.replaceState(null, '', '#' + value);
  };
  return (
    <Resource resource={resource} what="Loading campaign">
      {(data) => (
        <Page
          title={name}
          subtitle={data.targeting ? `${data.targeting.purpose} · ${data.targeting.target_countries.join(', ') || data.targeting.recipient || ''}` : 'Not registered'}
          actions={data.paused ? <Badge value="held" label="Mailer paused" /> : <Badge value="ready" label="Mailer not paused" />}
        >
          <div className="flex flex-wrap gap-3 text-sm">
            {Object.entries(data.counts).map(([state, n]) => (
              <Badge key={state} value={state} label={`${state.replaceAll('_', ' ')}: ${n}`} />
            ))}
          </div>
          <div className="-mb-2 flex gap-1 overflow-x-auto border-b border-gray-200">
            {Object.entries(TABS).map(([key, label]) => (
              <button
                key={key}
                type="button"
                onClick={() => choose(key)}
                className={
                  '-mb-px border-b-2 px-5 py-2.5 text-sm font-medium transition-colors ' +
                  (tab === key ? 'border-primary text-primary' : 'border-transparent text-gray-500 hover:border-gray-300 hover:text-gray-700')
                }
              >
                {label}
              </button>
            ))}
          </div>
          {tab === 'workflow' && <Workflow name={name} onSend={() => choose('send')} />}
          {tab === 'messages' && (
            <div className="space-y-4">
              <Blockers items={data.global_blockers} />
              <Messages data={data} />
              <p className="text-xs text-gray-500">{data.delivery_note}</p>
            </div>
          )}
          {tab === 'batches' && <Batches data={data} reload={resource.reload} />}
          {tab === 'send' && (data.sendable_purpose ? <SendPanel name={name} data={data} reload={resource.reload} /> :
            <Empty>This campaign's purpose is not sendable by the mailer.</Empty>)}
          {tab === 'targeting' && <Targeting data={data} />}
        </Page>
      )}
    </Resource>
  );
}
