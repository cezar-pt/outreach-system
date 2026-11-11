import { useState } from 'react';
import { api, requestKey } from '../api';
import { Badge, Empty, ErrorBox, JobProgress, Note, Page, Resource, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';
import { useConfirm, useNotify } from '../context';

function Sync({ onDone }) {
  const confirm = useConfirm();
  const [job, setJob] = useState(null);
  const [error, setError] = useState(null);
  const [key, setKey] = useState(requestKey);
  const run = async () => {
    const ok = await confirm({
      title: 'Synchronize the mailbox?',
      message: 'This reads the Gmail mailbox (read only) with the configured token, saves new mail and applies reply, opt-out and delivery-failure stops. It sends nothing.',
      confirmLabel: 'Read Gmail',
    });
    if (!ok) return;
    setError(null);
    try {
      setJob((await api.post('/inbox/sync', { confirm: true, idempotency_key: key })).id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="space-y-2">
      <Button onClick={run} disabled={!!job}>Sync inbox</Button>
      <ErrorBox error={error} />
      {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); setJob(null); onDone(); }} />}
    </div>
  );
}

function Review({ event, recipient, onDone }) {
  const notify = useNotify();
  const [reviewer, setReviewer] = useState('');
  const [notes, setNotes] = useState('');
  const [error, setError] = useState(null);
  const submit = async (e) => {
    e.preventDefault();
    setError(null);
    try {
      await api.post('/inbox/review', { event_id: event.event_id, recipient, reviewer, notes });
      notify({ message: `Recorded: this event does not stop ${recipient}.` });
      onDone();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <form onSubmit={submit} className="mt-2 grid gap-2 rounded-md border border-amber-200 bg-amber-50 p-3 md:grid-cols-[1fr_2fr_auto]">
      <Field label="Reviewer"><Input value={reviewer} onChange={(e) => setReviewer(e.target.value)} /></Field>
      <Field label={`Why this event does not stop ${recipient}`}><Input value={notes} onChange={(e) => setNotes(e.target.value)} /></Field>
      <div className="flex items-end"><Button type="submit" size="sm" disabled={!reviewer.trim() || !notes.trim()}>Record review</Button></div>
      <div className="md:col-span-3"><ErrorBox error={error} /></div>
    </form>
  );
}

export default function Inbox() {
  const resource = useResource('/inbox');
  const [open, setOpen] = useState(null);
  return (
    <Resource resource={resource} what="Loading mailbox events">
      {({ events, polls, note }) => (
        <Page title="Inbox" subtitle="Saved mailbox events and their relevance to recipients." actions={<Sync onDone={resource.reload} />}>
          <Note>{note} Reviewing an event never releases a reply hold, an opt-out suppression or a delivery-failure hold.</Note>
          <Card className="overflow-auto">
            <CardTitle>Events</CardTitle>
            {!events.length ? <Empty>No saved mailbox event.</Empty> : (
              <table className="data">
                <thead><tr><th>Received</th><th>Kind</th><th>From / subject</th><th>Concerns</th></tr></thead>
                <tbody>
                  {events.map((e) => (
                    <tr key={e.event_id}>
                      <td className="whitespace-nowrap text-xs text-gray-500">{when(e.received_at)}</td>
                      <td><Badge value={e.kind} /><div className="text-xs text-gray-400">{e.classification}</div></td>
                      <td className="max-w-md text-sm">
                        <div className="break-all text-xs text-gray-600">{e.headers.From || e.headers.error}</div>
                        <div>{e.headers.Subject}</div>
                      </td>
                      <td className="text-xs">
                        {e.pending_for.map((r) => (
                          <div key={r} className="mb-1">
                            <Badge value="held" label={`holds ${r}`} />{' '}
                            <button type="button" className="text-primary underline" onClick={() => setOpen({ event: e, recipient: r })}>review</button>
                          </div>
                        ))}
                        {e.reviewed.map((r) => <div key={r.recipient} className="text-gray-500">reviewed for {r.recipient} by {r.reviewer}</div>)}
                        {!e.pending_for.length && !e.reviewed.length && <span className="text-gray-400">no identified recipient</span>}
                        {open?.event.event_id === e.event_id && (
                          <Review event={e} recipient={open.recipient} onDone={() => { setOpen(null); resource.reload(); }} />
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
          <Card>
            <CardTitle>Recent mailbox reads</CardTitle>
            {!polls.length ? <p className="text-sm text-gray-500">No mailbox read is recorded.</p> : (
              <table className="data">
                <thead><tr><th>Started</th><th>Mode</th><th>State</th><th>Pages</th><th>Note</th></tr></thead>
                <tbody>
                  {polls.map((p) => (
                    <tr key={p.id}><td className="text-xs">{when(p.created_at)}</td><td>{p.mode}</td><td><Badge value={p.state} /></td><td>{p.pages}</td><td className="text-xs text-gray-600">{p.reason || '—'}</td></tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
        </Page>
      )}
    </Resource>
  );
}
