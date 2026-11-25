import { useState } from 'react';
import { Link } from 'react-router-dom';
import { api, requestKey } from '../api';
import { Dot, ErrorBox, JobProgress, Mono, Note, Page, Resource, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';
import { useConfirm, useNotify } from '../context';

const LABEL = { ok: 'Ready', attention: 'Needs attention', missing: 'Missing' };

function Item({ item, children }) {
  return (
    <Card>
      <CardTitle aside={<span className="flex items-center gap-2 text-xs text-gray-600"><Dot state={item.state} />{LABEL[item.state] || item.state}</span>}>
        {item.title}
      </CardTitle>
      <p className="text-sm">{item.summary}</p>
      {item.details.length > 0 && <ul className="mt-2 list-disc pl-5 text-xs text-gray-600">{item.details.map((d) => <li key={d}>{d}</li>)}</ul>}
      {item.actions.length > 0 && (
        <div className="mt-3 space-y-1">
          <div className="text-xs font-semibold uppercase text-gray-500">To fix</div>
          {item.actions.map((a) => <Mono key={a} className="block whitespace-pre-wrap break-words rounded bg-gray-50 p-2 text-xs">{a}</Mono>)}
        </div>
      )}
      {children}
    </Card>
  );
}

function Tokens({ setup, onChange }) {
  const notify = useNotify();
  const [error, setError] = useState(null);
  const choose = async (name) => {
    setError(null);
    try {
      await api.post('/setup/token', { name });
      notify({ message: `Using ${name} for inbox sync, reconciliation and send runs.` });
      onChange();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="mt-3 space-y-2">
      <div className="text-xs font-semibold uppercase text-gray-500">Token files (names and expiry only)</div>
      {!setup.tokens.length && <p className="text-xs text-gray-500">No mailer token in output/credentials yet.</p>}
      {setup.tokens.map((t) => (
        <div key={t.name} className="flex flex-wrap items-center justify-between gap-2 rounded border border-gray-100 px-3 py-2 text-sm">
          <span className="flex items-center gap-2"><Dot state={t.state === 'valid' ? 'ok' : 'blocked'} />{t.name}</span>
          <span className="text-xs text-gray-500">{t.expires_at ? `${t.state === 'valid' ? 'expires' : 'expired'} ${when(t.expires_at)}` : 'unreadable'}</span>
          <Button size="sm" variant="outline" disabled={t.state !== 'valid'} onClick={() => choose(t.name)}>Use this token</Button>
        </div>
      ))}
      <ErrorBox error={error} />
    </div>
  );
}

// Reuse sign-in files kept outside the project: their paths are saved, the files are read in place.
function ExistingFiles({ oauth, onDone }) {
  const notify = useNotify();
  const [open, setOpen] = useState(false);
  const [client, setClient] = useState(oauth.client_file || '');
  const [python, setPython] = useState(oauth.python || '');
  const [error, setError] = useState(null);
  const save = async (body) => {
    setError(null);
    try {
      await api.put('/config/dashboard', body);
      notify({ message: 'Sign-in file locations saved.' });
      setOpen(false);
      onDone();
    } catch (err) {
      setError(err);
    }
  };
  if (!open) {
    return (
      <button type="button" className="mt-3 text-xs text-primary underline" onClick={() => setOpen(true)}>
        {oauth.client_file || oauth.python ? 'Change the existing sign-in files in use' : 'Use an existing OAuth client file or sign-in environment'}
      </button>
    );
  }
  return (
    <div className="mt-3 space-y-2 rounded-md border border-gray-200 p-3">
      <p className="text-xs text-gray-600">
        Absolute paths on this computer. The files are checked (a Google “Desktop app” client; an environment with the
        OAuth libraries) and used where they are; nothing is copied or shown.
      </p>
      <Field label="OAuth client file"><Input value={client} onChange={(e) => setClient(e.target.value)} /></Field>
      <Field label="Sign-in environment python"><Input value={python} onChange={(e) => setPython(e.target.value)} /></Field>
      <ErrorBox error={error} />
      <div className="flex gap-2">
        <Button size="sm" onClick={() => save({ oauth_client_file: client, oauth_python: python })}>Save</Button>
        <Button size="sm" variant="ghost" onClick={() => save({ oauth_client_file: null, oauth_python: null })}>Use the project defaults</Button>
        <Button size="sm" variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
      </div>
    </div>
  );
}

function SignIn({ available, onDone }) {
  const confirm = useConfirm();
  const [job, setJob] = useState(null);
  const [error, setError] = useState(null);
  const start = async () => {
    const ok = await confirm({
      title: 'Sign in to Gmail?',
      message: 'Your browser opens Google’s consent page. Choose the sender account and allow reading and sending Gmail, within five minutes. A new token file is created; nothing is read or sent now.',
      confirmLabel: 'Open Google sign-in',
    });
    if (!ok) return;
    setError(null);
    try {
      const started = await api.post('/setup/signin', { confirm: true, idempotency_key: requestKey() });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="mt-3 space-y-2">
      <Button onClick={start} disabled={!available || !!job}>Sign in to Gmail</Button>
      {!available && <p className="text-xs text-gray-500">Available once the sign-in environment and the Google client file exist (see above).</p>}
      <ErrorBox error={error} />
      {job && <JobProgress id={job} onDone={() => { setJob(null); onDone(); }} />}
    </div>
  );
}

function CaptureCheck({ onDone }) {
  const [job, setJob] = useState(null);
  const [error, setError] = useState(null);
  const start = async () => {
    setError(null);
    try {
      const started = await api.post('/capture/check', { idempotency_key: requestKey() });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="mt-3 space-y-2">
      <Button variant="outline" onClick={start} disabled={!!job}>Check capture runtime</Button>
      <p className="text-xs text-gray-500">Runs the isolated browser against built-in test pages only; it visits no website.</p>
      <ErrorBox error={error} />
      {job && <JobProgress id={job} onDone={() => { setJob(null); onDone(); }} />}
    </div>
  );
}

export default function Setup() {
  const resource = useResource('/setup');
  return (
    <Resource resource={resource} what="Checking this computer">
      {(setup) => (
        <Page title="Setup" subtitle="What this installation needs, and how to fix anything missing."
          actions={<Button variant="outline" onClick={resource.reload}>Check again</Button>}>
          <Note>{setup.note} AI concept generation is optional: it needs your own provider key (see the AI concept generation item).</Note>
          <div className="grid gap-6 xl:grid-cols-2">
            {setup.items.map((item) => (
              <Item key={item.key} item={item}>
                {item.key === 'gmail' && <><Tokens setup={setup} onChange={resource.reload} /><SignIn available={setup.signin_available} onDone={resource.reload} /><ExistingFiles oauth={setup.oauth} onDone={resource.reload} /></>}
                {item.key === 'capture' && <CaptureCheck onDone={resource.reload} />}
                {item.key === 'sender' && <p className="mt-3 text-sm"><Link to="/signature">Open the signature</Link></p>}
                {item.key === 'identity' && <p className="mt-3 text-sm"><Link to="/signature">Open the signature</Link></p>}
              </Item>
            ))}
          </div>
          <Note>
            Failed or interrupted work is listed under <Link to="/settings/jobs">Background tasks</Link> with what to do next. A send run
            with an uncertain outcome is never retried automatically; reconcile it from the campaign page.
          </Note>
        </Page>
      )}
    </Resource>
  );
}
