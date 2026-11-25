// Delete campaign: one confirmation that says exactly what is removed, what stays and why. Emails already sent cannot
// be unsent; a minimal "already contacted / do not contact" record stays so nobody is emailed twice.
import { useState } from 'react';
import { api, requestKey } from '../api';
import { useNotify } from '../context';
import { ErrorBox, Note, useJob, useResource } from './common';
import { OperatorPrompt, useOperator } from './Operator';
import { Button } from './ui/Button';

export default function DeleteCampaign({ campaign, onClose, onDeleted }) {
  const plan = useResource(`/mail-campaigns/${encodeURIComponent(campaign)}/deletion`);
  const notify = useNotify();
  const operator = useOperator();
  const [jobId, setJobId] = useState(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState(null);
  const [key] = useState(requestKey);
  const job = useJob(jobId, (done) => {
    if (done.state === 'succeeded') {
      notify({ message: `Campaign ${campaign} deleted.` });
      onDeleted?.();
    } else {
      setError({ message: done.error || 'The deletion did not finish.',
        hint: 'It continues automatically (for example once a running step has finished); the campaign stays hidden and paused meanwhile.' });
    }
  });
  const remove = async () => {
    setError(null);
    try {
      const result = await api.post(`/mail-campaigns/${encodeURIComponent(campaign)}/delete`, { confirm: campaign, idempotency_key: key });
      if (result.job) setJobId(result.job.id);
      else onDeleted?.();
    } catch (err) {
      setError(err);
    }
  };
  const check = async () => {
    setError(null);
    setChecking(true);
    try {
      await api.post(`/mail-campaigns/${encodeURIComponent(campaign)}/check-sends`, {});
      notify({ message: 'Checking the uncertain send(s) against Gmail’s Sent folder; try deleting again in a minute.' });
    } catch (err) {
      setError(err);
    } finally {
      setChecking(false);
    }
  };
  const p = plan.data;
  const busy = !!jobId && (!job || ['queued', 'running'].includes(job.state));
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" role="dialog" aria-modal="true" data-testid="delete-dialog">
      <div className="max-h-[90vh] w-full max-w-lg overflow-y-auto rounded-xl bg-white p-6 shadow-lg">
        <h2 className="mb-2 text-lg font-semibold">Delete campaign {campaign}?</h2>
        {!p && !plan.error && <div className="text-sm text-gray-500">Checking what would be removed…</div>}
        <ErrorBox error={plan.error} />
        {p && (
          <div className="space-y-3 text-sm text-gray-700">
            {p.running && <Note tone="warn">The campaign is running: it is paused first, and any email being sent right now finishes before anything is removed.</Note>}
            <div>
              <div className="font-medium text-gray-900">Removed</div>
              <ul className="list-disc pl-5">{p.removed.map((x) => <li key={x}>{x}</li>)}</ul>
            </div>
            <div>
              <div className="font-medium text-gray-900">Kept, and why</div>
              <ul className="list-disc pl-5">
                <li>{p.sent} email(s) already sent cannot be unsent; their delivery records stay.</li>
                {p.contacts_kept.map((x) => <li key={x.reason}>{x.count} contact record(s): {x.reason}</li>)}
                {p.retained.map((x) => <li key={x}>{x}</li>)}
              </ul>
            </div>
            {p.blockers.length > 0 && (
              <Note tone="warn">
                {p.blockers.map((b) => <div key={b}>{b}</div>)}
                <Button className="mt-2" size="sm" variant="outline" disabled={checking} onClick={check}>Check uncertain sends</Button>
              </Note>
            )}
            <div className="text-xs text-gray-500">This cannot be undone.</div>
          </div>
        )}
        <OperatorPrompt className="mt-3" />
        <ErrorBox error={error} className="mt-3" />
        {busy && <div className="mt-3 text-sm text-gray-600">Deleting… {job?.logs?.length ? job.logs[job.logs.length - 1].message : ''}</div>}
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="outline" size="sm" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button variant="destructive" size="sm" disabled={!p || p.blockers.length > 0 || busy || !operator} onClick={remove}>
            Delete campaign
          </Button>
        </div>
      </div>
    </div>
  );
}
