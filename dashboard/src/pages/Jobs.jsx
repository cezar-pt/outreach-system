import { useEffect, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import { Badge, Empty, ErrorBox, KeyValues, Note, Page, Resource, Short, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { useConfirm } from '../context';

const RUNNING = ['queued', 'running'];

export default function Jobs() {
  const resource = useResource('/jobs?limit=200', { interval: 3000 });
  return (
    <Resource resource={resource} what="Loading jobs">
      {({ jobs }) => (
        <Page title="Background tasks" subtitle="Troubleshooting: preparation, send and mailbox tasks with their logs. Refreshed every 3 s.">
          <Note>
            A job interrupted by a dashboard restart is marked interrupted and is never run again automatically. Inspect
            its log and the ledger, then start it again explicitly if it is still needed.
          </Note>
          {!jobs.length ? <Empty>No job yet.</Empty> : (
            <Card className="overflow-auto">
              <table className="data">
                <thead><tr><th>Job</th><th>State</th><th>Operator</th><th>Created</th><th>Finished</th><th>Error</th></tr></thead>
                <tbody>
                  {jobs.map((j) => (
                    <tr key={j.id}>
                      <td><Link to={`/jobs/${j.id}`}>{j.kind.replaceAll('_', ' ')}</Link><div><Short value={j.id} size={8} /></div></td>
                      <td><Badge value={j.state} /></td>
                      <td className="text-xs">{j.operator || '—'}</td>
                      <td className="whitespace-nowrap text-xs text-gray-500">{when(j.created_at)}</td>
                      <td className="whitespace-nowrap text-xs text-gray-500">{when(j.finished_at)}</td>
                      <td className="max-w-sm text-xs text-red-700">{j.error || ''}{j.recovery && <div className="mt-1 text-gray-600">{j.recovery}</div>}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          )}
        </Page>
      )}
    </Resource>
  );
}

export function JobDetail() {
  const { id } = useParams();
  const navigate = useNavigate();
  const confirm = useConfirm();
  const [job, setJob] = useState(null);
  const [error, setError] = useState(null);
  const [actionError, setActionError] = useState(null);
  const logs = useRef([]);
  const [, force] = useState(0);

  useEffect(() => {
    let stop = false;
    let timer;
    logs.current = [];
    const tick = async () => {
      try {
        const after = logs.current.length ? logs.current[logs.current.length - 1].id : 0;
        const value = await api.get(`/jobs/${id}?after=${after}`);
        if (stop) return;
        logs.current = [...logs.current, ...value.logs];
        setJob(value);
        force((x) => x + 1);
        if (RUNNING.includes(value.state)) timer = setTimeout(tick, 1000);
      } catch (err) {
        if (!stop) setError(err);
      }
    };
    tick();
    return () => {
      stop = true;
      clearTimeout(timer);
    };
  }, [id]);

  if (error) return <div className="p-8"><ErrorBox error={error} /></div>;
  if (!job) return <div className="p-8 text-gray-400">Loading job…</div>;

  const cancel = async () => {
    const ok = await confirm({ title: 'Cancel this job?', message: job.state === 'running'
      ? 'The job stops at its next safe point (for a send run: after the current message, during the pacing wait).'
      : 'The job has not started and will not run.', confirmLabel: 'Cancel job', destructive: true });
    if (!ok) return;
    try {
      setJob(await api.post(`/jobs/${id}/cancel`));
    } catch (err) {
      setActionError(err);
    }
  };
  const retry = async () => {
    const ok = await confirm({ title: 'Run this job again?', message: 'A new job runs the same operation with the same inputs. Every check runs again.', confirmLabel: 'Run again' });
    if (!ok) return;
    try {
      const next = await api.post(`/jobs/${id}/retry`, { idempotency_key: requestKey() });
      navigate(`/jobs/${next.id}`);
    } catch (err) {
      setActionError(err);
    }
  };

  return (
    <Page
      title={`${job.kind.replaceAll('_', ' ')} job`}
      subtitle={<Short value={job.id} size={36} />}
      actions={
        <>
          {job.cancellable && <Button variant="destructive" size="sm" onClick={cancel}>Cancel</Button>}
          {job.restartable && ['failed', 'interrupted', 'cancelled'].includes(job.state) && (
            <Button variant="outline" size="sm" onClick={retry}>Run again</Button>
          )}
        </>
      }
    >
      <ErrorBox error={actionError} />
      <div className="grid gap-6 xl:grid-cols-[22rem_1fr]">
        <Card>
          <KeyValues
            rows={[
              ['State', <Badge key="s" value={job.state} />],
              ['Operator', job.operator],
              ['Created', when(job.created_at)],
              ['Started', when(job.started_at)],
              ['Finished', when(job.finished_at)],
              job.retry_of && ['Runs again', <Link key="r" to={`/jobs/${job.retry_of}`}>job {job.retry_of.slice(0, 8)}</Link>],
              job.cancel_requested && ['Cancellation', 'requested'],
            ]}
          />
          {job.error && <Note tone="danger" className="mt-3">{job.error}</Note>}
          {job.recovery && <Note tone="warn" className="mt-3"><span className="font-medium">What to do next: </span>{job.recovery}</Note>}
          {job.kind === 'send' && !job.restartable && !RUNNING.includes(job.state) && (
            <p className="mt-3 text-xs text-gray-500">Send runs start again only from the campaign page, after a new dry-run plan.</p>
          )}
        </Card>
        <Card>
          <CardTitle>Log</CardTitle>
          <div className="max-h-[28rem] overflow-auto rounded bg-gray-900 p-3 font-mono text-xs leading-relaxed text-gray-100">
            {logs.current.map((line) => (
              <div key={line.id} className={line.level === 'error' ? 'text-red-300' : line.level === 'warning' ? 'text-amber-200' : ''}>
                <span className="text-gray-500">{new Date(line.at * 1000).toLocaleTimeString()} </span>
                {line.message}
              </div>
            ))}
          </div>
        </Card>
      </div>
      <Card>
        <CardTitle>Inputs and result</CardTitle>
        <div className="grid gap-4 lg:grid-cols-2">
          <pre className="exact">{JSON.stringify(job.params, null, 2)}</pre>
          <pre className="exact">{job.result ? JSON.stringify(job.result, null, 2) : 'No result recorded.'}</pre>
        </div>
      </Card>
    </Page>
  );
}
