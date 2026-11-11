import { useState } from 'react';
import { api, requestKey } from '../api';
import { Badge, Empty, ErrorBox, JobProgress, Note, Page, Resource, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, Select, TextArea } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';
import { useConfirm, useNotify } from '../context';

function Import({ onDone }) {
  const [file, setFile] = useState(null);
  const [delimiter, setDelimiter] = useState(',');
  const [mapping, setMapping] = useState('');
  const [attest, setAttest] = useState(false);
  const [attestation, setAttestation] = useState('');
  const [attestedBy, setAttestedBy] = useState('');
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const [busy, setBusy] = useState(false);
  const submit = async (e) => {
    e.preventDefault();
    setError(null);
    let columns = null;
    if (mapping.trim()) {
      try {
        columns = JSON.parse(mapping);
      } catch {
        setError({ message: 'The column mapping is not valid JSON.', hint: 'Map source headers to field names, as in examples/column_mapping.json.' });
        return;
      }
    }
    setBusy(true);
    try {
      const upload = await api.upload(`/uploads?filename=${encodeURIComponent(file.name)}`, file);
      const started = await api.post('/imports', {
        upload_id: upload.upload_id, delimiter, mapping: columns,
        attestation: attest ? attestation : null, attested_by: attest ? attestedBy : null, idempotency_key: key,
      });
      setJob(started.id);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Card>
      <CardTitle>Import contacts (CSV)</CardTitle>
      <form className="space-y-3" onSubmit={submit}>
        <FileUploadArea accept=".csv,text/csv" onFile={(f) => { setFile(f); setJob(null); setKey(requestKey()); }}>
          {file ? `${file.name} (${Math.ceil(file.size / 1024)} KiB) — choose another` : 'Choose or drop a UTF-8 CSV file (at most 50 MiB)'}
        </FileUploadArea>
        <div className="grid gap-3 md:grid-cols-3">
          <Field label="Delimiter">
            <Select value={delimiter} onChange={(e) => setDelimiter(e.target.value)}>
              <option value=",">Comma</option>
              <option value=";">Semicolon</option>
              <option value={'\t'}>Tab</option>
            </Select>
          </Field>
          <Field label="Column mapping (optional JSON)" className="md:col-span-2" help='For example {"Website URL": "website"}.'>
            <Input value={mapping} onChange={(e) => setMapping(e.target.value)} className="font-mono text-xs" />
          </Field>
        </div>
        <label className="flex items-start gap-2 text-sm">
          <input type="checkbox" className="mt-0.5 rounded" checked={attest} onChange={(e) => setAttest(e.target.checked)} />
          <span>
            Optional, and not needed to contact these businesses: record a consent attestation, only if you hold real
            consent records for these contacts. It is recorded as your statement, with this file's name and hash, is not
            independently verified, and applies only to rows without an earlier record. It never overrides a
            do-not-contact record or a suppression.
          </span>
        </label>
        {attest && (
          <div className="grid gap-3 md:grid-cols-3">
            <Field label="Attestation" className="md:col-span-2" help="How and when these contacts gave permission.">
              <TextArea value={attestation} onChange={(e) => setAttestation(e.target.value)} />
            </Field>
            <Field label="Attested by"><Input value={attestedBy} onChange={(e) => setAttestedBy(e.target.value)} /></Field>
          </div>
        )}
        <ErrorBox error={error} />
        <Button type="submit" disabled={!file || busy || !!job || (attest && (!attestation.trim() || !attestedBy.trim()))}>
          {busy ? 'Uploading…' : 'Import'}
        </Button>
        {job && <JobProgress id={job} onDone={onDone} />}
      </form>
    </Card>
  );
}

function Suppress({ onDone }) {
  const notify = useNotify();
  const confirm = useConfirm();
  const [form, setForm] = useState({ target: '', scope: 'email', reason: '', operator: '' });
  const [error, setError] = useState(null);
  const set = (k) => (e) => setForm({ ...form, [k]: e.target.value });
  const submit = async (e) => {
    e.preventDefault();
    const ok = await confirm({
      title: 'Add a permanent suppression?',
      message: `No message will be sent to ${form.scope === 'domain' ? 'any address at ' : ''}${form.target}. The dashboard cannot remove suppressions.`,
      confirmLabel: 'Suppress',
      destructive: true,
    });
    if (!ok) return;
    setError(null);
    try {
      const result = await api.post('/suppressions', form);
      notify({ message: `Suppressed ${result.target}.` });
      setForm({ ...form, target: '', reason: '' });
      onDone();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Suppress an address or domain</CardTitle>
      <form className="grid gap-3 md:grid-cols-2" onSubmit={submit}>
        <Field label="Address or domain"><Input value={form.target} onChange={set('target')} required /></Field>
        <Field label="Scope">
          <Select value={form.scope} onChange={set('scope')}>
            <option value="email">This address</option>
            <option value="domain">Whole organization domain</option>
          </Select>
        </Field>
        <Field label="Reason"><Input value={form.reason} onChange={set('reason')} required /></Field>
        <Field label="Operator"><Input value={form.operator} onChange={set('operator')} required /></Field>
        <div className="space-y-2 md:col-span-2">
          <ErrorBox error={error} />
          <Button type="submit" variant="destructive">Suppress</Button>
        </div>
      </form>
    </Card>
  );
}

const CONTACT_BADGE = { valid_email: 'eligible', permission_recorded: 'eligible', do_not_contact: 'held', email_problem: 'failed' };

function Permission({ lead, onDone }) {
  const confirm = useConfirm();
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState({ decision: 'held', reason: '', evidence: '', reviewer: '' });
  const [error, setError] = useState(null);
  const set = (key, value) => setValues({ ...values, [key]: value });
  const save = async () => {
    const ok = await confirm({
      title: values.decision === 'held' ? `Do not contact ${lead.email_key}?` : `Record permission for ${lead.email_key}?`,
      message: values.decision === 'held'
        ? 'Every campaign skips this contact from now on. This is your audited decision.'
        : 'This records real permission you hold (your audited statement). It is optional: a valid email address is already enough. It never overrides a suppression, reply hold or approval check.',
      confirmLabel: 'Record',
    });
    if (!ok) return;
    setError(null);
    try {
      await api.post(`/leads/${lead.id}/eligibility`, values);
      setOpen(false);
      onDone();
    } catch (err) {
      setError(err);
    }
  };
  if (!open) return <button type="button" className="mt-1 text-xs text-primary underline" onClick={() => setOpen(true)}>Record a decision</button>;
  return (
    <div className="mt-2 w-72 space-y-2 rounded-md border border-gray-200 p-2">
      <Select value={values.decision} onChange={(e) => set('decision', e.target.value)}>
        <option value="held">Do not contact (held)</option>
        <option value="eligible">Permission recorded (optional)</option>
      </Select>
      <Input placeholder="Reason" value={values.reason} onChange={(e) => set('reason', e.target.value)} />
      <Input placeholder={values.decision === 'held' ? 'Evidence (for example the request or note)' : 'Evidence (how and when permission was given)'} value={values.evidence} onChange={(e) => set('evidence', e.target.value)} />
      <Input placeholder="Your name" value={values.reviewer} onChange={(e) => set('reviewer', e.target.value)} />
      <ErrorBox error={error} />
      <div className="flex gap-2">
        <Button size="sm" disabled={!values.reason.trim() || !values.evidence.trim() || !values.reviewer.trim()} onClick={save}>Record</Button>
        <Button size="sm" variant="ghost" onClick={() => setOpen(false)}>Cancel</Button>
      </div>
    </div>
  );
}

export default function Leads() {
  const resource = useResource('/leads');
  const [filter, setFilter] = useState('');
  return (
    <Resource resource={resource} what="Loading contacts">
      {({ leads, imports, suppressions }) => {
        const shown = leads.filter((l) => !filter || `${l.company} ${l.email_key}`.toLowerCase().includes(filter.toLowerCase()));
        return (
          <Page title="Contacts" subtitle={`${leads.length} contacts · ${suppressions.length} suppressions`}>
            <div className="grid gap-6 xl:grid-cols-2">
              <Import onDone={resource.reload} />
              <Suppress onDone={resource.reload} />
            </div>
            <Note>
              A contact with a valid email address can be included in a campaign you authorize; no separate assessment is
              needed. Your campaign authorization is not the recipient’s consent, so nobody is marked as having consented:
              “Permission recorded” appears only where you recorded real permission. A do-not-contact decision, a
              suppression or a reply, opt-out or bounce hold always stops sending.
            </Note>
            <Card className="overflow-auto">
              <CardTitle aside={<Input placeholder="Filter" value={filter} onChange={(e) => setFilter(e.target.value)} className="h-8 w-56" />}>
                Contacts
              </CardTitle>
              {!shown.length ? <Empty>No contact.</Empty> : (
                <table className="data">
                  <thead><tr><th>Contact</th><th>Country</th><th>Can be contacted</th><th>Stops</th><th>Updated</th></tr></thead>
                  <tbody>
                    {shown.map((l) => (
                      <tr key={l.id}>
                        <td>{l.company}<div className="text-xs text-gray-500">{l.email_key}</div>{l.recommendation && (<div className="mt-1 text-xs text-indigo-700" title="From the contact list: a recommendation to assess against the website evidence, not a verified fact.">Suggested: {l.recommendation.suggested_packages.join(' › ') || '—'}{l.recommendation.mockup_type ? ` · ${l.recommendation.mockup_type}` : ''}</div>)}</td>
                        <td className="text-xs">{l.country || 'unknown'}</td>
                        <td>
                          <Badge value={CONTACT_BADGE[l.contact.state] || 'unknown'} label={l.contact.label}
                            title={l.contact.state === 'permission_recorded' ? l.eligibility.evidence : undefined} />
                          <div className="mt-1 max-w-xs text-xs text-gray-500">{l.contact.detail}</div>
                          <Permission lead={l} onDone={resource.reload} />
                        </td>
                        <td className="space-y-1 text-xs">
                          {l.suppressed.map((r) => <div key={r}><Badge value="suppressed" /> {r}</div>)}
                          {l.hold && <div><Badge value="held" label="reply/delivery hold" /> {l.hold}</div>}
                          {l.pending_events.length > 0 && <div><Badge value="held" label={`${l.pending_events.length} mailbox event(s) to review`} /></div>}
                          {!l.suppressed.length && !l.hold && !l.pending_events.length && <span className="text-gray-400">none</span>}
                        </td>
                        <td className="whitespace-nowrap text-xs text-gray-500">{when(l.updated_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>
            <Card>
              <CardTitle>Recent imports</CardTitle>
              {!imports.length ? <p className="text-sm text-gray-500">No import recorded.</p> : (
                <table className="data">
                  <thead><tr><th>File</th><th>SHA-256</th><th>When</th></tr></thead>
                  <tbody>
                    {imports.map((i) => (
                      <tr key={i.id}><td>{i.filename.split(/[\\/]/).pop()}</td><td className="font-mono text-xs">{i.sha256.slice(0, 16)}…</td><td className="text-xs">{when(i.created_at)}</td></tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>
          </Page>
        );
      }}
    </Resource>
  );
}
