import { useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { Badge, Empty, ErrorBox, Note, Page, Resource, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, Select, TextArea } from '../components/ui/Field';
import { useNotify } from '../context';

function Register({ onDone }) {
  const notify = useNotify();
  const [form, setForm] = useState({ campaign: '', purpose: 'commercial', countries: 'US', reviewer: '', evidence: '', recipient: '' });
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const set = (key) => (e) => setForm({ ...form, [key]: e.target.value });
  const submit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const result = await api.post('/campaigns', {
        campaign: form.campaign,
        purpose: form.purpose,
        target_countries: form.purpose === 'commercial' ? form.countries.split(',').map((x) => x.trim()).filter(Boolean) : [],
        reviewer: form.reviewer,
        evidence: form.evidence,
        recipient: form.purpose === 'requested_test' ? form.recipient : null,
      });
      notify({ message: `Campaign ${result.campaign} registered.` });
      onDone();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Card>
      <CardTitle>Register a campaign</CardTitle>
      <form className="grid gap-4 md:grid-cols-2" onSubmit={submit}>
        <Field label="Campaign name" help="Immutable once registered.">
          <Input value={form.campaign} onChange={set('campaign')} required />
        </Field>
        <Field label="Purpose">
          <Select value={form.purpose} onChange={set('purpose')}>
            <option value="commercial">Commercial (prospects in target countries)</option>
            <option value="requested_test">Requested test (one recipient who asked for it)</option>
          </Select>
        </Field>
        {form.purpose === 'commercial' ? (
          <Field label="Target countries" help="Comma-separated ISO codes, for example US or US, CA.">
            <Input value={form.countries} onChange={set('countries')} required />
          </Field>
        ) : (
          <Field label="Requesting recipient" help="The exact address that asked for this message.">
            <Input type="email" value={form.recipient} onChange={set('recipient')} required />
          </Field>
        )}
        <Field label="Reviewer">
          <Input value={form.reviewer} onChange={set('reviewer')} required />
        </Field>
        <Field label="Evidence" help="Who this campaign targets and why. A record, not permission to email anyone." className="md:col-span-2">
          <TextArea value={form.evidence} onChange={set('evidence')} required />
        </Field>
        <div className="md:col-span-2 space-y-3">
          <ErrorBox error={error} />
          <Button type="submit" disabled={busy}>{busy ? 'Registering…' : 'Register campaign'}</Button>
        </div>
      </form>
    </Card>
  );
}

export default function ManualCampaigns() {
  const resource = useResource('/campaigns');
  const [adding, setAdding] = useState(false);
  return (
    <Resource resource={resource} what="Loading campaigns">
      {({ campaigns }) => (
        <Page
          title="Manual sending"
          subtitle="Advanced: registered campaigns with their send queues, dry runs and explicit send runs (the older manual workflow)."
          actions={<Button variant="outline" size="sm" onClick={() => setAdding((x) => !x)}>{adding ? 'Close' : 'Register campaign'}</Button>}
        >
          {adding && <Register onDone={() => { setAdding(false); resource.reload(); }} />}
          {campaigns.length === 0 ? (
            <Empty>No campaign is registered yet.</Empty>
          ) : (
            <Card className="overflow-auto">
              <table className="data">
                <thead>
                  <tr>
                    <th>Campaign</th>
                    <th>Purpose</th>
                    <th>Target</th>
                    <th>Queue</th>
                    <th>Registered</th>
                  </tr>
                </thead>
                <tbody>
                  {campaigns.map((c) => (
                    <tr key={c.campaign}>
                      <td>
                        {c.registered ? (
                          <Link to={`/advanced/campaigns/${encodeURIComponent(c.campaign)}`}>{c.campaign}</Link>
                        ) : (
                          <span>{c.campaign}</span>
                        )}
                        {!c.registered && <div className="text-xs text-gray-500">Historical messages without registration; not renderable here.</div>}
                      </td>
                      <td>{c.purpose ? <Badge value={c.purpose} /> : '—'}</td>
                      <td className="text-xs">{c.purpose === 'requested_test' ? c.recipient : c.target_countries.join(', ') || '—'}</td>
                      <td className="space-x-1 space-y-1">
                        {Object.entries(c.queue_counts).map(([state, n]) => (
                          <Badge key={state} value={state} label={`${state.replaceAll('_', ' ')}: ${n}`} />
                        ))}
                        {Object.keys(c.queue_counts).length === 0 && <span className="text-xs text-gray-400">no messages</span>}
                      </td>
                      <td className="whitespace-nowrap text-xs text-gray-500">{c.created_at ? when(c.created_at) : '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          )}
          <Note>
            Registration records a campaign's purpose and targeting; it sends nothing and authorizes no message by itself. A
            country is never a reason to contact someone.
          </Note>
        </Page>
      )}
    </Resource>
  );
}
