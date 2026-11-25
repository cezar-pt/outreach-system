import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import { Badge, Choose, Empty, ErrorBox, JobProgress, Note, Page, Resource, Short, useResource, when } from '../components/common';
import { ContactChoice, SourceFields, emptySource, sourceProblems, sourceValues } from '../components/EvidencePicker';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, Select, TextArea } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';
import { useConfirm } from '../context';

// Exact review page written by mail-render, shown in a frame without scripts or network access.
function ReviewFrame({ batch }) {
  const [page, setPage] = useState(null);
  const [error, setError] = useState(null);
  useEffect(() => {
    api.get(`/batches/${encodeURIComponent(batch)}/review`).then(setPage, setError);
  }, [batch]);
  if (error) return <ErrorBox error={error} />;
  if (!page) return <p className="text-sm text-gray-400">Loading review page…</p>;
  if (!page.review_html) return <Note tone="warn">This batch has no review page on disk.</Note>;
  return (
    <iframe
      title={`Review ${batch}`}
      sandbox=""
      srcDoc={page.review_html}
      className="h-[36rem] w-full rounded-md border border-gray-200 bg-white"
    />
  );
}

export function BatchApproval({ batch, onDone }) {
  const confirm = useConfirm();
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState(() => new Set());
  const [reviewer, setReviewer] = useState('');
  const [statement, setStatement] = useState('');
  const [days, setDays] = useState(30);
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const [holdKey, setHoldKey] = useState(requestKey);
  const clean = (batch.messages || []).filter((m) => !m.blockers.length);
  const toggle = (to) => {
    const next = new Set(selected);
    next.has(to) ? next.delete(to) : next.add(to);
    setSelected(next);
  };
  const approve = async () => {
    const recipients = [...selected];
    const ok = await confirm({
      title: 'Record approval?',
      message: (
        <>
          <p>
            You approve the exact text and images of {recipients.length} message(s) as shown in this review page:
            {' '}{recipients.join(', ')}.
          </p>
          <p>Each message is re-rendered first; anything changed since this review is refused. Approval sends nothing.</p>
        </>
      ),
      confirmLabel: 'Approve',
    });
    if (!ok) return;
    setError(null);
    try {
      const started = await api.post(`/batches/${encodeURIComponent(batch.batch)}/approve`, {
        expected_sha256: batch.batch_sha256, recipients, reviewer, statement, expires_days: Number(days), idempotency_key: key,
      });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  // A held message: the exact bytes are stored in the Outbox for inspection, without any approval to send.
  const hold = async () => {
    const recipients = [...selected];
    const ok = await confirm({
      title: 'Prepare held messages?',
      message: (
        <>
          <p>The exact reviewed text and images of {recipients.length} message(s) become held messages in the Outbox: {recipients.join(', ')}.</p>
          <p>This records your content review only. No final approval and no approval to send is recorded; nothing can be sent from a held message without the separate approval below.</p>
        </>
      ),
      confirmLabel: 'Prepare held messages',
    });
    if (!ok) return;
    setError(null);
    try {
      const started = await api.post(`/batches/${encodeURIComponent(batch.batch)}/hold`, {
        expected_sha256: batch.batch_sha256, recipients, reviewer, statement, idempotency_key: holdKey,
      });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  if (batch.error) return <Note tone="danger">{batch.batch}: {batch.error}</Note>;
  return (
    <Card>
      <CardTitle aside={<Button variant="outline" size="sm" onClick={() => setOpen((x) => !x)}>{open ? 'Close' : 'Review and approve'}</Button>}>
        <span className="text-base">{batch.batch}</span>
      </CardTitle>
      <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-gray-500">
        <span>Campaign {batch.campaign}</span>
        <span>Rendered {when(batch.created_at)}</span>
        <span>{batch.messages.length} message(s), {clean.length} without blocking issues</span>
        <span>Approvals recorded from this file: {batch.approvals}</span>
        <span>Batch <Short value={batch.batch_sha256} /></span>
      </div>
      {open && (
        <div className="mt-4 space-y-4">
          <ReviewFrame batch={batch.batch} />
          <table className="data">
            <thead>
              <tr><th>Approve</th><th>Recipient</th><th>Subject</th><th>Blocking issues</th></tr>
            </thead>
            <tbody>
              {batch.messages.map((m) => (
                <tr key={m.to}>
                  <td>
                    <input type="checkbox" className="rounded" disabled={m.blockers.length > 0} checked={selected.has(m.to)}
                      onChange={() => toggle(m.to)} aria-label={`Approve ${m.to}`} />
                  </td>
                  <td>{m.to}<div className="text-xs text-gray-500">{m.company}</div></td>
                  <td className="text-sm">{m.subject}</td>
                  <td className="text-xs">
                    {m.blockers.length ? <ul className="list-disc pl-4 text-amber-800">{m.blockers.map((b) => <li key={b}>{b}</li>)}</ul> : 'None found when rendered'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="grid gap-3 md:grid-cols-4">
            <Field label="Reviewer"><Input value={reviewer} onChange={(e) => setReviewer(e.target.value)} /></Field>
            <Field label="Review statement" className="md:col-span-2" help="What you reviewed (and, for approval, approved), in your words.">
              <Input value={statement} onChange={(e) => setStatement(e.target.value)} />
            </Field>
            <Field label="Expires after (days)"><Input type="number" min={1} max={90} value={days} onChange={(e) => setDays(e.target.value)} /></Field>
          </div>
          <ErrorBox error={error} />
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" disabled={!selected.size || !reviewer.trim() || !statement.trim() || !!job} onClick={hold}>
              Prepare {selected.size} as held message(s) — no approval to send
            </Button>
            <Button disabled={!selected.size || !reviewer.trim() || !statement.trim() || !!job} onClick={approve}>
              Approve {selected.size} selected message(s)
            </Button>
          </div>
          <p className="text-xs text-gray-500">A held message stores the exact bytes in the Outbox (inspect, export the .eml) without approving it. Approval records the final review and the time-limited approval that a later, separate send run requires.</p>
          {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); setHoldKey(requestKey()); onDone?.(); }} />}
        </div>
      )}
    </Card>
  );
}

function MockupChoice({ mockups, layout, value, setValue }) {
  const views = layout === 'single' ? ['concept'] : ['desktop', 'mobile'];
  const set = (key, v) => {
    const next = { ...value, [key]: v };
    // Choosing other pictures detaches the approved AI concept they came from.
    if (views.includes(key) && value.ai_concept && v?.name !== value[key]?.name) delete next.ai_concept;
    setValue(next);
  };
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {views.map((view) => (
        <div key={view} className="space-y-2">
          <Field label={view === 'concept' ? 'Phone-width picture (at most 430 px wide)' : `${view[0].toUpperCase()}${view.slice(1)} picture`}>
            <Choose value={value[view]?.name || ''} onChange={(name) => set(view, { ...value[view], name })}
              options={mockups.filter((m) => m.valid).map((m) => ({ value: m.name, label: `${m.name} (${m.width}×${m.height})` }))} />
          </Field>
          {value[view]?.name && <img src={`/api/mockups/${encodeURIComponent(value[view].name)}`} alt="" className="h-24 w-full object-contain" />}
          <Field label="Alt text" help='Describes the picture; must say "demo".'>
            <Input value={value[view]?.alt || ''} onChange={(e) => set(view, { ...value[view], alt: e.target.value })} />
          </Field>
        </div>
      ))}
      <Field label="What the mockup shows" className="md:col-span-2"><Input value={value.description || ''} maxLength={600} onChange={(e) => set('description', e.target.value)} /></Field>
      <Field label="Who drew it, from which information" className="md:col-span-2"><Input value={value.provenance || ''} maxLength={1000} onChange={(e) => set('provenance', e.target.value)} /></Field>
      <Field label={layout === 'single' ? 'Caption (required)' : 'Line above the pictures (optional)'} className="md:col-span-2" help="Shown only in the HTML version.">
        <Input value={value.intro || ''} maxLength={200} onChange={(e) => set('intro', e.target.value)} />
      </Field>
    </div>
  );
}

// An approved AI concept for this contact: fills the pictures, their captions and the cited quotations.
function AiConceptChoice({ lead, value, onApply }) {
  const approved = useResource(lead ? `/ai/approved?lead_id=${lead}` : null);
  const [error, setError] = useState(null);
  const usable = (approved.data?.approved || []).filter((a) => a.valid);
  const apply = async (choice) => {
    setError(null);
    if (!choice) return;
    const [generation, revision] = choice.split(':');
    try {
      onApply(await api.post(`/ai/concepts/${generation}/${revision}/email`, {}), { generation_id: generation, revision: Number(revision) });
    } catch (err) {
      setError(err);
    }
  };
  if (!lead || (!usable.length && !(approved.data?.approved || []).length)) return null;
  return (
    <Field label="Approved AI concept" help="Fills the desktop/mobile pictures, their alt text and caption, and the cited quotations. Review every field.">
      <Choose value={value} onChange={apply} placeholder="None"
        options={usable.map((a) => ({ value: `${a.generation_id}:${a.revision}`, label: `${a.product?.name} · revision ${a.revision} · approved ${when(a.approved_at)}` }))} />
      {(approved.data?.approved || []).filter((a) => !a.valid).map((a) => (
        <span key={a.generation_id} className="text-xs text-amber-700">Revision {a.revision} is no longer usable: {a.reasons.join(' ')}</span>
      ))}
      <ErrorBox error={error} />
    </Field>
  );
}

function Compose({ packages, onDone }) {
  const [params] = useSearchParams();
  const leads = useResource('/leads');
  const senders = useResource('/senders');
  const mockups = useResource('/mockups');
  const config = useResource('/config');
  const [lead, setLead] = useState(params.get('lead') || '');
  const [sender, setSender] = useState('');
  const [source, setSource] = useState(emptySource);
  const [subject, setSubject] = useState('');
  const [body, setBody] = useState('');
  const [layout, setLayout] = useState('');
  const [pictures, setPictures] = useState({});
  const [previous, setPrevious] = useState('');
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const problems = [...(lead ? sourceProblems(source) : ['Choose a contact.'])];
  if (!sender) problems.push('Choose a sender configuration.');
  if (!subject.trim()) problems.push('Write the subject.');
  if (!body.trim()) problems.push('Write the email text.');
  const submit = async () => {
    setError(null);
    try {
      const values = { lead_id: lead, sender, subject, body, ...sourceValues(source),
        ...(layout ? { mockups: { layout, ...pictures } } : {}) };
      const started = await api.post('/drafts/compose', { values, previous: previous || null, idempotency_key: key });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  const [concept, setConcept] = useState('');
  const applyConcept = (handed, reference) => {
    mockups.reload();
    setLayout('pair');
    const { layout: _pair, ...chosen } = handed.mockups; // eslint-disable-line no-unused-vars
    setPictures({ ...chosen, ai_concept: reference });
    setSource((s) => ({ ...s, ...handed.source }));
    setConcept(`${reference.generation_id}:${reference.revision}`);
    if (handed.draft) {
      // A generated draft is only a starting text: edit it freely; it is reviewed and approved like any other email.
      setSubject(handed.draft.subject);
      setBody(handed.draft.body);
    }
  };
  useEffect(() => {
    const wanted = params.get('ai');
    if (!wanted || !lead || concept) return;
    const [generation, revision] = wanted.split(':');
    const email = params.get('email');
    api.post(`/ai/concepts/${generation}/${revision}/email`, email ? { email_revision: Number(email) } : {})
      .then((handed) => applyConcept(handed, { generation_id: generation, revision: Number(revision) }), setError);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const mine = packages.filter((p) => p.package_id && leads.data?.leads.find((l) => l.id === lead)?.email_key === p.recipient);
  return (
    <Card>
      <CardTitle>Compose an email</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        Your exact words, linked to the website quotations they rely on. It becomes a package pending review; nothing is
        approved or sent. The closing, contacts and footer are added for you.
      </p>
      <div className="space-y-4">
        <div className="grid gap-3 md:grid-cols-2">
          <Field label="Contact">
            {leads.data ? <ContactChoice leads={leads.data.leads} value={lead} onChange={(v) => { setLead(v); setSource(emptySource()); setPrevious(''); setConcept(''); setPictures({}); }} /> : <ErrorBox error={leads.error} />}
          </Field>
          <Field label="Sender configuration" help="Its signature banner is recorded with the email.">
            <Choose value={sender} onChange={setSender}
              options={(senders.data?.senders || []).map((s) => ({ value: s.name, label: s.name + (s.valid ? '' : ' (not usable)'), disabled: !s.valid }))} />
          </Field>
        </div>
        <AiConceptChoice lead={lead} value={concept} onApply={applyConcept} />
        <SourceFields leadId={lead} source={source} setSource={setSource} />
        <Field label="Subject" help="Up to 180 characters."><Input value={subject} maxLength={180} onChange={(e) => setSubject(e.target.value)} /></Field>
        <Field label="Email text" help="Greeting and message only; quote nothing you did not cite.">
          <TextArea value={body} rows={8} onChange={(e) => setBody(e.target.value)} />
        </Field>
        {config.data && (
          <div className="text-xs text-gray-500">Added automatically: <pre className="exact mt-1">{config.data.derived.closing.trim()}{'\n'}{config.data.derived.contact_text.trim()}</pre></div>
        )}
        <Field label="Mockup pictures">
          <Choose value={layout} onChange={(v) => { setLayout(v); if (v !== 'pair') setConcept(''); }} placeholder="No pictures (text email)"
            options={[{ value: 'pair', label: 'Desktop and mobile pair' }, { value: 'single', label: 'One phone-width picture' }]} />
        </Field>
        {layout && <MockupChoice mockups={mockups.data?.mockups || []} layout={layout} value={pictures} setValue={setPictures} />}
        {layout && <p className="text-xs text-gray-500">Upload mockups on the <Link to="/concepts">Concepts</Link> page. After importing, render the package pictures there.</p>}
        <Field label="Replaces package (optional)" help="The older package is then reported as superseded and cannot be approved.">
          <Choose value={previous} onChange={setPrevious} placeholder="None"
            options={mine.map((p) => ({ value: p.package_id, label: `${p.template} · ${when(p.created_at)}` }))} />
        </Field>
        {lead && problems.length > 0 && <ul className="list-disc pl-5 text-xs text-amber-800">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
        <ErrorBox error={error} />
        <Button disabled={problems.length > 0 || !!job} onClick={submit}>Create email package</Button>
        {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); onDone(); }} />}
        {job && <Button variant="ghost" size="sm" onClick={() => setJob(null)}>Compose another</Button>}
      </div>
    </Card>
  );
}

function DraftImport({ packages, onDone }) {
  const [text, setText] = useState('');
  const [previous, setPrevious] = useState('');
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const submit = async (e) => {
    e.preventDefault();
    setError(null);
    let draft;
    try {
      draft = JSON.parse(text);
    } catch {
      setError({ message: 'The draft is not valid JSON.', hint: 'See docs/DRAFT_IMPORT.md for the format.' });
      return;
    }
    try {
      const started = await api.post('/drafts', { draft, previous: previous || null, idempotency_key: key });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Import an editorial draft</CardTitle>
      <form className="space-y-3" onSubmit={submit}>
        <FileUploadArea accept=".json,application/json" onFile={(file) => file.text().then(setText)}>
          Choose or drop a draft JSON file
        </FileUploadArea>
        <Field label="Draft JSON" help="Exact copy, evidence associations and signature (docs/DRAFT_IMPORT.md). Creates a package pending review; no approval.">
          <TextArea value={text} onChange={(e) => setText(e.target.value)} className="min-h-[10rem] font-mono text-xs" spellCheck={false} />
        </Field>
        <Field label="Replaces package (optional)" help="The older package is then reported as superseded and cannot be approved.">
          <Select value={previous} onChange={(e) => setPrevious(e.target.value)}>
            <option value="">None</option>
            {packages.map((p) => <option key={p.package_id} value={p.package_id}>{p.company} · {p.package_id.slice(0, 8)}</option>)}
          </Select>
        </Field>
        <ErrorBox error={error} />
        <Button type="submit" disabled={!text.trim() || !!job}>Import draft</Button>
        {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); onDone(); }} />}
        {job && <Button variant="ghost" size="sm" onClick={() => { setJob(null); setText(''); }}>Import another</Button>}
      </form>
    </Card>
  );
}

function Render({ packages, onDone }) {
  const campaigns = useResource('/campaigns');
  const config = useResource('/config');
  const bundles = useResource('/bundles');
  const [campaign, setCampaign] = useState('');
  const [sender, setSender] = useState('');
  const [chosen, setChosen] = useState(() => new Set());
  const [rasters, setRasters] = useState({});
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const usable = packages.filter((p) => p.verified && !p.superseded_by.length && !['failed', 'incomplete'].includes(p.state));
  const sendable = (campaigns.data?.campaigns || []).filter((c) => ['commercial', 'requested_test'].includes(c.purpose));
  const toggle = (id) => {
    const next = new Set(chosen);
    next.has(id) ? next.delete(id) : next.add(id);
    setChosen(next);
  };
  const submit = async () => {
    setError(null);
    try {
      const filled = Object.fromEntries(Object.entries(rasters).filter(([id, v]) => chosen.has(id) && v.trim()).map(([id, v]) => [id, v.trim()]));
      const started = await api.post('/batches', { campaign, sender, packages: [...chosen], rasters: filled, idempotency_key: key });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Render a review batch</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        Writes one private review page and the exact batch file that approval binds. Records no approval.
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        <Field label="Campaign">
          <Select value={campaign} onChange={(e) => setCampaign(e.target.value)}>
            <option value="">Choose…</option>
            {sendable.map((c) => <option key={c.campaign} value={c.campaign}>{c.campaign}</option>)}
          </Select>
        </Field>
        <Field label="Sender configuration" help="Files in output/mailer-inputs/.">
          <Select value={sender} onChange={(e) => setSender(e.target.value)}>
            <option value="">Choose…</option>
            {(config.data?.senders || []).map((s) => <option key={s.name} value={s.name}>{s.name}{s.valid ? '' : ' (invalid)'}</option>)}
          </Select>
        </Field>
      </div>
      <table className="data mt-4">
        <thead><tr><th></th><th>Recipient</th><th>Email</th><th>Pictures for inline mockups</th></tr></thead>
        <tbody>
          {usable.map((p) => {
            const own = (bundles.data?.bundles || []).filter((b) => b.package_id === p.package_id);
            return (
              <tr key={p.package_id}>
                <td><input type="checkbox" className="rounded" checked={chosen.has(p.package_id)} onChange={() => toggle(p.package_id)} aria-label={`Include ${p.company}`} /></td>
                <td>{p.recipient}<div className="text-xs text-gray-500">{p.company}</div></td>
                <td className="text-xs">{p.template}<div className="text-gray-500">{when(p.created_at)} · <Link to={`/concepts?package=${p.package_id}`}>view</Link></div></td>
                <td>
                  {p.mockups.length === 0 ? <span className="text-xs text-gray-400">no mockups</span> : own.length === 0 ? (
                    <span className="text-xs text-amber-700">Not rendered yet: <Link to={`/concepts?package=${p.package_id}`}>render pictures</Link></span>
                  ) : (
                    <Choose value={rasters[p.package_id] || ''} disabled={!chosen.has(p.package_id)} placeholder="Choose rendered pictures…"
                      onChange={(v) => setRasters({ ...rasters, [p.package_id]: v })}
                      options={own.map((b) => ({ value: `${b.bundle_id}:${b.manifest_sha256}`, label: `${b.font_family}, scale ${b.scale}, ${when(b.created_at)}` }))} />
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {!usable.length && <p className="mt-2 text-sm text-gray-500">No verified, current package yet.</p>}
      <ErrorBox error={error} className="mt-3" />
      <Button className="mt-3" disabled={!campaign || !sender || !chosen.size || !!job} onClick={submit}>Render batch</Button>
      {job && (
        <div className="mt-3 space-y-2">
          <JobProgress id={job} onDone={() => { setKey(requestKey()); onDone(); }} />
          <Button variant="ghost" size="sm" onClick={() => setJob(null)}>Render another</Button>
        </div>
      )}
    </Card>
  );
}

export default function Drafts() {
  const packages = useResource('/packages');
  const batches = useResource('/batches');
  const reload = () => { packages.reload(); batches.reload(); };
  return (
    <Resource resource={packages} what="Loading packages">
      {({ packages: list }) => (
        <Page title="Emails" subtitle="Compose evidence-linked emails, preview them exactly as sent, and approve exact messages.">
          <div className="grid gap-6 xl:grid-cols-2">
            <Compose packages={list} onDone={reload} />
            <div className="space-y-6">
              <Render packages={list} onDone={reload} />
              <details className="rounded-lg border border-gray-200 bg-white p-4">
                <summary className="cursor-pointer text-sm font-medium">Import a draft file instead (advanced)</summary>
                <div className="mt-3"><DraftImport packages={list} onDone={reload} /></div>
              </details>
            </div>
          </div>
          <Card className="overflow-auto">
            <CardTitle>Packages</CardTitle>
            {!list.length ? <Empty>No package for a ledger contact yet.</Empty> : (
              <table className="data">
                <thead><tr><th>Package</th><th>Recipient</th><th>State</th><th>Reviews</th><th>Notes</th></tr></thead>
                <tbody>
                  {list.map((p) => (
                    <tr key={p.package_id}>
                      <td><Short value={p.package_id} /><div className="text-xs text-gray-500">{p.template}</div></td>
                      <td>{p.recipient}<div className="text-xs text-gray-500">{p.company}</div></td>
                      <td><Badge value={p.verified ? p.state : 'failed'} label={p.verified ? p.state : 'integrity failed'} /></td>
                      <td className="text-xs">{p.reviews.map((r) => `${r.decision} by ${r.reviewer}`).join('; ') || 'none'}</td>
                      <td className="text-xs text-gray-600">
                        {p.superseded_by.length > 0 && <div>Superseded by {p.superseded_by.map((x) => x.slice(0, 8)).join(', ')}</div>}
                        {!p.lead_revision_current && <div>Contact changed since this package was made</div>}
                        {p.mockups.length > 0 && <div>Mockups: {p.mockups.join(', ')}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
          <div className="space-y-4">
            <h2 className="text-lg font-semibold">Review batches</h2>
            {batches.error && <ErrorBox error={batches.error} />}
            {(batches.data?.batches || []).length === 0 && <Empty>No review batch yet.</Empty>}
            {(batches.data?.batches || []).map((b) => <BatchApproval key={b.batch} batch={b} onDone={reload} />)}
          </div>
          <Note>
            Approval binds the exact text, images and signature of each selected message for a limited time. Editing the
            copy, the contact or its contact record invalidates it. See also <Link to="/advanced/campaigns">manual sending</Link>.
          </Note>
        </Page>
      )}
    </Resource>
  );
}
