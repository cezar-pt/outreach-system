import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import {
  Badge, ErrorBox, JobProgress, KeyValues, Mono, Note, Page, QueueState, Resource, Short, useResource, when,
} from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';
import { useConfirm } from '../context';

function Reconcile({ attempt, onDone }) {
  const confirm = useConfirm();
  const [operator, setOperator] = useState('');
  const [notes, setNotes] = useState('');
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key] = useState(requestKey);
  const run = async () => {
    const ok = await confirm({
      title: 'Reconcile from Sent evidence?',
      message: 'This reads the Gmail mailbox (read only) to settle this attempt. It never resends.',
      confirmLabel: 'Read Gmail and reconcile',
    });
    if (!ok) return;
    try {
      setJob((await api.post(`/attempts/${attempt.id}/reconcile`, { operator, notes, confirm: true, idempotency_key: key })).id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="mt-2 space-y-2 rounded-md border border-purple-200 bg-purple-50 p-3">
      <p className="text-sm text-purple-900">This attempt's outcome is not settled. Sending stays blocked mailbox-wide until it is.</p>
      <div className="grid gap-2 md:grid-cols-3">
        <Field label="Operator"><Input value={operator} onChange={(e) => setOperator(e.target.value)} /></Field>
        <Field label="Notes" className="md:col-span-2"><Input value={notes} onChange={(e) => setNotes(e.target.value)} /></Field>
      </div>
      <ErrorBox error={error} />
      <Button size="sm" variant="outline" disabled={!operator.trim() || !notes.trim() || !!job} onClick={run}>Reconcile attempt</Button>
      {job && <JobProgress id={job} onDone={onDone} />}
    </div>
  );
}

export default function Message() {
  const { id } = useParams();
  const resource = useResource(`/outbox/${id}`);
  return (
    <Resource resource={resource} what="Verifying the stored message">
      {(m) => (
        <Page
          title={m.subject}
          subtitle={<>To {m.recipient} · campaign <Link to={`/campaigns/${encodeURIComponent(m.campaign)}`}>{m.campaign}</Link></>}
          actions={(
            <div className="flex gap-2">
              <Button as="a" href={`/api/outbox/${m.outbox_id}/mime`} target="_blank" rel="noreferrer" variant="outline" size="sm">Exact MIME bytes</Button>
              <Button as="a" href={`/api/outbox/${m.outbox_id}/mime?download=eml`} variant="outline" size="sm">Export .eml</Button>
            </div>
          )}
        >
          {m.integrity !== 'verified' && (
            <Note tone="danger">The stored message or its artifacts failed integrity verification. It is never sendable.</Note>
          )}
          <div className="grid gap-6 xl:grid-cols-[1fr_24rem]">
            <div className="space-y-6">
              {m.exact && (
                <>
                  <Card>
                    <CardTitle>Headers</CardTitle>
                    <KeyValues rows={m.exact.headers.map(([k, v]) => [k, <Mono key={k}>{v}</Mono>])} />
                  </Card>
                  <Card>
                    <CardTitle>HTML part as sent</CardTitle>
                    {m.exact.html_preview ? (
                      <iframe
                        title="HTML part"
                        sandbox=""
                        srcDoc={m.exact.html_preview}
                        className="h-[36rem] w-full rounded-md border border-gray-200 bg-white"
                      />
                    ) : <p className="text-sm text-gray-500">No HTML part.</p>}
                    <p className="mt-2 text-xs text-gray-500">
                      Shown in a frame without scripts or network access; inline images are the message's own parts.
                    </p>
                  </Card>
                  <Card>
                    <CardTitle>Exact plain-text part (including footer)</CardTitle>
                    <pre className="exact">{m.exact.text}</pre>
                  </Card>
                </>
              )}
            </div>
            <div className="space-y-6">
              <Card>
                <CardTitle>State</CardTitle>
                <QueueState item={m.queue} />
                <p className="mt-2 text-xs text-gray-600" data-testid="stored-state">Stored state: <b>{m.outbox_state}</b>{m.outbox_state === 'held' ? ' — an immutable message kept for review; it is not approved and cannot be sent as it is.' : ''}</p>
                {m.queue?.meaning && <p className="mt-2 text-xs text-gray-600">{m.queue.meaning}</p>}
                {m.queue?.action && <p className="mt-1 text-xs font-medium">Next: {m.queue.action}</p>}
              </Card>
              <Card>
                <CardTitle>Revision</CardTitle>
                <KeyValues
                  rows={[
                    ['Contact', `${m.lead.company} (${m.lead.country || 'country unknown'})`],
                    ['Revision', `${m.revision.revision_number ?? '—'}${m.revision.is_current ? ' (current)' : ''}`],
                    ['Final review', m.revision.review_state],
                    ['MIME sha256', <Short key="m" value={m.exact?.mime_sha256} size={20} />],
                    ['MIME size', m.exact ? `${m.exact.mime_bytes} bytes` : '—'],
                    ['Inline images', m.exact?.inline_images.map((i) => i.filename).join(', ') || 'none'],
                    ['Image hashes', (m.revision.included_assets || []).map((a) => <div key={a.sha256 || a.filename}>{a.filename} <Short value={a.sha256} size={12} /></div>)],
                    ['Package', m.source ? <Short key="p" value={m.source.package_id} size={12} /> : '—'],
                    ['Mockups from', m.source?.mockups || '—'],
                    ['Raster bundle', m.source?.raster_bundle_id ? <Short key="r" value={m.source.raster_bundle_id} size={12} /> : '—'],
                    ['Content approval scope', m.source?.approval_scope || '—'],
                    ['Footer', m.revision.footer ? `${m.revision.footer.postal_address} · ${m.revision.footer.opt_out_text}` : '—'],
                  ]}
                />
                {m.revision.final_review_blockers?.length > 0 && (
                  <div className="mt-2 text-xs text-amber-800">Review blockers: {m.revision.final_review_blockers.join(', ')}</div>
                )}
              </Card>
              <Card>
                <CardTitle>Approvals</CardTitle>
                {!m.approvals.length && <p className="text-sm text-gray-500">No mailer approval recorded.</p>}
                {m.approvals.map((a) => (
                  <div key={a.authorization_id} className="mb-3 text-sm">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge value={a.expired ? 'approval_expired' : 'ready'} label={a.expired ? 'expired' : 'valid until ' + when(a.expires_at)} />
                      {!a.record_verified && <Badge value="failed" label="record integrity failed" />}
                    </div>
                    <div className="mt-1 text-xs text-gray-600">{a.reviewer}: “{a.statement}”</div>
                    <div className="text-xs text-gray-400">Recorded {when(a.created_at)}</div>
                  </div>
                ))}
              </Card>
              <Card>
                <CardTitle>Send attempts</CardTitle>
                {!m.attempts.length && <p className="text-sm text-gray-500">No attempt. Nothing was submitted.</p>}
                {m.attempts.map((a) => (
                  <div key={a.id} className="mb-3 text-sm">
                    <Badge value={a.state} label={`#${a.attempt_number} ${a.display}`} />
                    <KeyValues
                      rows={[
                        ['Result', a.result || '—'],
                        ['Started', when(a.started_at)],
                        ['Finished', when(a.finished_at)],
                        ['Gmail message id', a.provider_message_id ? <Mono key="p">{a.provider_message_id}</Mono> : '—'],
                        ['Bytes match revision', a.mime_sha256 ? (a.matches_current_revision ? 'yes' : 'no (an earlier revision)') : '—'],
                      ]}
                    />
                    {['pending', 'unknown'].includes(a.state) && <Reconcile attempt={a} onDone={resource.reload} />}
                  </div>
                ))}
                <p className="text-xs text-gray-500">{m.delivery_note}</p>
              </Card>
            </div>
          </div>
        </Page>
      )}
    </Resource>
  );
}
