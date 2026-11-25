import { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import { Badge, Choose, Dot, Empty, ErrorBox, JobProgress, KeyValues, Note, Page, Resource, Short, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, TextArea } from '../components/ui/Field';

function Screenshot({ id }) {
  const [failed, setFailed] = useState(false);
  if (failed) return <p className="text-xs text-gray-500">No verified screenshot is stored for this page.</p>;
  return (
    <img
      src={`/api/evidence/screenshot/${id}`}
      alt="Captured page screenshot (verified against its stored hash)"
      className="max-h-96 rounded border border-gray-200 object-contain object-top"
      onError={() => setFailed(true)}
    />
  );
}

function Capture({ id }) {
  const resource = useResource(`/evidence/${id}`);
  return (
    <Resource resource={resource} what="Loading capture">
      {({ capture, pages }) => (
        <Card>
          <CardTitle aside={<Link to="/evidence" className="text-sm">Close</Link>}>Capture <Short value={capture.id} /></CardTitle>
          <KeyValues rows={[['Status', <Badge key="s" value={capture.status} />], ['Captured', when(capture.created_at)],
            ['Error', capture.error || '—'], ['Manifest', <Short key="m" value={capture.manifest_sha256} size={20} />]]} />
          <div className="mt-4 space-y-6">
            {pages.map((p) => (
              <div key={p.id} className="border-t border-gray-100 pt-4">
                <div className="mb-2 flex flex-wrap items-center gap-2 text-sm">
                  <Badge value={p.status} /> <span className="font-medium">{p.viewport}</span>
                  <span className="break-all text-gray-500">{p.final_url}</span>
                  {p.http_status && <span className="text-xs text-gray-400">HTTP {p.http_status}</span>}
                </div>
                <div className="grid gap-4 lg:grid-cols-2">
                  <div>
                    <div className="mb-1 text-xs font-semibold uppercase text-gray-500">Page title</div>
                    <p className="mb-3 text-sm">{p.title || '—'}</p>
                    <div className="mb-1 text-xs font-semibold uppercase text-gray-500">Observed visible text</div>
                    <pre className="exact max-h-72">{p.visible_text || '(none)'}</pre>
                    {p.error && <p className="mt-2 text-xs text-red-700">{p.error}</p>}
                  </div>
                  {p.screenshot_available ? <Screenshot id={p.id} /> : (
                    <p className="text-xs text-gray-500">No screenshot is stored for this page ({p.status}).</p>
                  )}
                </div>
              </div>
            ))}
          </div>
        </Card>
      )}
    </Resource>
  );
}

function Runtime({ status, onChange }) {
  const [job, setJob] = useState(null);
  const [error, setError] = useState(null);
  if (!status.data) return <ErrorBox error={status.error} />;
  const s = status.data;
  const state = s.verified ? 'ok' : s.image_present ? 'attention' : 'missing';
  const check = async () => {
    setError(null);
    try {
      setJob((await api.post('/capture/check', { idempotency_key: requestKey() })).id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="space-y-2 rounded-md border border-gray-200 p-3 text-sm">
      <div className="flex items-center gap-2"><Dot state={state} />
        {s.verified ? 'Capture runtime verified (valid for 24 hours).' : s.problem || 'Capture runtime not available.'}
      </div>
      {s.verified_at && <div className="text-xs text-gray-500">Last check {when(s.verified_at)}</div>}
      {!s.verified && s.image_present && <Button size="sm" variant="outline" disabled={!!job} onClick={check}>Check capture runtime</Button>}
      {!s.image_present && <p className="text-xs text-gray-500">See <Link to="/settings/setup">Setup</Link> for installing Docker and building the capture image.</p>}
      <ErrorBox error={error} />
      {job && <JobProgress id={job} onDone={() => { setJob(null); onChange(); }} />}
    </div>
  );
}

function StartCapture({ onDone }) {
  const leads = useResource('/leads');
  const campaigns = useResource('/campaigns');
  const status = useResource('/capture/status');
  const [campaign, setCampaign] = useState('');
  const [chosen, setChosen] = useState([]);
  const [pages, setPages] = useState('');
  const [refresh, setRefresh] = useState(false);
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const commercial = (campaigns.data?.campaigns || []).filter((c) => c.purpose === 'commercial');
  const named = pages.split('\n').map((x) => x.trim()).filter(Boolean);
  const toggle = (id) => setChosen(chosen.includes(id) ? chosen.filter((x) => x !== id) : chosen.length < 3 ? [...chosen, id] : chosen);
  const start = async () => {
    setError(null);
    try {
      const started = await api.post('/captures', { campaign, lead_ids: chosen, pages: named.length ? named : null, refresh, idempotency_key: key });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Capture websites</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        Saves what a contact's own website shows, in an isolated browser with no access to your network. Up to three
        businesses per run: the homepage and linked about, contact and service pages, or up to three pages you name.
        Blocked pages are never worked around.
      </p>
      <div className="space-y-3">
        <Runtime status={status} onChange={status.reload} />
        <Field label="Campaign" help="Only contacts in its target countries can be captured.">
          <Choose value={campaign} onChange={setCampaign} options={commercial.map((c) => ({ value: c.campaign, label: c.campaign }))} />
        </Field>
        <fieldset className="space-y-1">
          <legend className="text-sm font-medium text-gray-700">Contacts ({chosen.length} of at most 3)</legend>
          <div className="max-h-56 space-y-1 overflow-auto rounded-md border border-gray-200 p-2">
            {(leads.data?.leads || []).map((l) => (
              <label key={l.id} className="flex items-center gap-2 text-sm">
                <input type="checkbox" className="rounded" checked={chosen.includes(l.id)} disabled={!l.website}
                  onChange={() => toggle(l.id)} />
                <span>{l.company}</span>
                <span className="truncate text-xs text-gray-500">{l.website || 'no website'}</span>
              </label>
            ))}
          </div>
        </fieldset>
        <Field label="Named pages (optional, one contact only)" help="One address per line, at most three, on the contact's own website. Leave empty for automatic pages.">
          <TextArea rows={3} value={pages} disabled={chosen.length !== 1} onChange={(e) => setPages(e.target.value)} />
        </Field>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="rounded" checked={refresh} onChange={(e) => setRefresh(e.target.checked)} />
          Capture again even if these pages were captured with the same settings
        </label>
        <ErrorBox error={error} />
        <Button disabled={!campaign || !chosen.length || (named.length > 0 && chosen.length !== 1) || !!job} onClick={start}>Start capture</Button>
        {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); onDone(); }} />}
        {job && <Button variant="ghost" size="sm" onClick={() => setJob(null)}>Start another capture</Button>}
      </div>
    </Card>
  );
}

export default function Evidence() {
  const { id } = useParams();
  const resource = useResource('/evidence');
  return (
    <Resource resource={resource} what="Loading captures">
      {({ captures, note }) => (
        <Page title="Evidence" subtitle="Website captures recorded in the ledger.">
          <Note>{note}</Note>
          <StartCapture onDone={resource.reload} />
          {id && <Capture id={id} />}
          {!captures.length ? <Empty>No website capture is recorded.</Empty> : (
            <Card className="overflow-auto">
              <table className="data">
                <thead><tr><th>Business</th><th>Status</th><th>Pages</th><th>What it means</th><th>When</th></tr></thead>
                <tbody>
                  {captures.map((c) => (
                    <tr key={c.id}>
                      <td><Link to={`/evidence/${c.id}`}>{c.company}</Link><div className="break-all text-xs text-gray-500">{c.website}</div></td>
                      <td><Badge value={c.status} /></td>
                      <td>{c.pages}</td>
                      <td className="max-w-sm text-xs text-gray-600">{c.explanation}{c.error && <div className="mt-1 text-gray-500">{c.error}</div>}</td>
                      <td className="whitespace-nowrap text-xs text-gray-500">{when(c.created_at)}</td>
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
