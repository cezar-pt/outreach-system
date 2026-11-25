// Proposal mockups: for one prospect, from its captured website evidence: a design brief (generated, or written and
// edited by the operator in a form), coordinated desktop and mobile screens, previews at the sizes the email uses,
// plain-language change requests, selection of the finished revision and the hand-off to the email composer.
// With the HTML renderer the screens are written as HTML/CSS, sanitised, rendered in the isolated container and
// checked automatically (required content per screen on the visible text, clipping, empty space, demo-data
// arithmetic). Nothing here sends or approves an email; passing the checks is not an approval. Provider and model
// details are operator information in "Technical details" only.
import { useEffect, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import { useNotify } from '../context';
import { Badge, Empty, ErrorBox, JobProgress, Note, Page, Resource, Short, useResource, when } from '../components/common';
import { ContactChoice } from '../components/EvidencePicker';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, TextArea } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';

const PRODUCT = { website: 'Website', customer_portal: 'Customer portal', crm: 'CRM', erp: 'ERP',
  booking_system: 'Booking system', quoting_tool: 'Quoting tool', ordering_portal: 'Ordering portal',
  dispatch_board: 'Dispatch board', other: 'Other application' };
const STATUS = { complete: 'succeeded', needs_attention: 'pending', failed: 'failed', cancelled: 'cancelled' };
const STATUS_LABEL = { complete: 'ready', needs_attention: 'needs attention' };
const STAGE = { brief: 'brief', mockups: 'mockups', email: 'email text', render: 'rendered again' };
const image = (generation, revision, name) => `/api/ai/concepts/${generation}/${revision}/images/${name}.png`;
const money = (value) => (value == null ? '—' : `$${Number(value).toFixed(value < 0.1 ? 3 : 2)}`);
const svgUrl = (svg) => 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
const PAGE_SIZE = 12;
const PARTIAL = { subresources_denied: 'some scripts, fonts, images or embedded frames were refused by the capture policy',
  one_or_more_requests_blocked: 'some requests were refused or exceeded the request budget',
  capture_timeout: 'the capture time limit was reached before every resource loaded' };
// A neutral starting palette: replace it with the business's own colours (see its captured screenshots).
const NEUTRAL_PALETTE = { primary: '#2f3a48', accent: '#3b6ea5', background: '#ffffff', surface: '#f4f5f7',
  text: '#1f2328', muted: '#5f6b7a' };

// ---------------------------------------------------------------- readiness
function Readiness({ status }) {
  const renderer = status.renderer;
  const cap = status.request_cap;
  const capText = cap && (cap.limit == null ? `${cap.used} provider request(s) made in this workspace (no cap set)`
    : `${cap.used} of ${cap.limit} provider requests used in this workspace`);
  const capReached = cap && cap.limit != null && cap.used >= cap.limit;
  const blocked = !status.ready || capReached || (renderer?.mode === 'html' && !renderer.available);
  return (
    <Note tone={blocked ? 'warn' : 'ok'}>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-1">
        <span className="font-medium">{!status.ready ? 'Generation is not ready.' : capReached
          ? 'Request cap reached: nothing more can be generated here.' : 'Generation is ready.'}</span>
        {renderer?.mode === 'html' && (
          <span>{renderer.available ? 'Mockup renderer ready.' : `Mockup renderer: ${renderer.reason}`}</span>
        )}
        {capText && <span data-testid="request-cap">{capText}.</span>}
      </div>
      {!status.ready && <ul className="mt-1 list-disc pl-5">{status.problems.map((p) => <li key={p}>{p}</li>)}</ul>}
      {renderer?.mode === 'html' && !renderer.available && renderer.action && (
        <div className="mt-1 text-xs"><span className="font-medium">What to do: </span>{renderer.action}
          {' '}Designs that were already received are kept and can be rendered again without a new request.</div>
      )}
      {renderer?.fonts?.missing?.length > 0 && (
        <div className="mt-1 text-xs">Fonts not installed: {renderer.fonts.missing.join(', ')} (system fonts are used instead and
          named in the checks).</div>
      )}
      {!status.ready && <div className="mt-1 text-xs">See <Link to="/settings/setup">Setup</Link>. Nothing is replaced by a template.</div>}
      {status.ready && <TechnicalStatus status={status} />}
    </Note>
  );
}

function TechnicalStatus({ status }) {
  const l = status.limits;
  return (
    <details className="mt-1 text-xs">
      <summary className="cursor-pointer">Technical details</summary>
      <div className="mt-1 space-y-1">
        <div>Provider {status.provider} ({status.tier} tier), text model {status.text_model} (thinking {status.thinking_level}).
          {status.renderer?.mode === 'html' ? ' Screens are written as HTML/CSS and rendered in the isolated container (no network, no JavaScript); only pictures you supply can appear.' : ' Screens are structured layouts rendered locally.'}</div>
        {status.money_enforced ? (
          <div>Per run: at most {l.max_model_calls_per_run} requests, an estimated {money(l.max_cost_usd_per_run)}, {l.request_timeout_seconds} s per
            request; {l.max_runs_per_day ? `${l.max_runs_per_day} runs` : 'no local run limit (the provider’s own quotas still apply)'} and {money(l.max_cost_usd_per_day)} a day (tier “paid”). {status.cost_note}</div>
        ) : (
          <div data-testid="free-tier-budget">Free tier — no local monetary budget enforced. Per run: at most {l.max_model_calls_per_run} requests, {l.request_timeout_seconds} s per
            request; local daily runs {l.max_runs_per_day ? `limited to ${l.max_runs_per_day}` : 'unlimited (max_runs_per_day 0)'}; the provider’s own quotas still apply. {status.budget_note}</div>
        )}
        <div>Checks version {status.validator}. Provider and model names stay in internal records and never appear in emails or pictures.</div>
      </div>
    </details>
  );
}

// A run for this business that is still queued or running (found again after a page refresh; never resubmitted).
function ActiveRun({ lead, onDone }) {
  const jobs = useResource(`/jobs?kind=ai_concept&limit=20`, { interval: 4000 });
  const active = (jobs.data?.jobs || []).find((j) => j.params?.lead_id === lead && ['queued', 'running'].includes(j.state));
  if (!active) return null;
  return (
    <Card>
      <CardTitle>In progress</CardTitle>
      <JobProgress id={active.id} lines={5} onDone={(done) => { jobs.reload(); onDone(done); }} />
    </Card>
  );
}

// ---------------------------------------------------------------- pictures
// Pictures the operator supplies (re-encoded in isolation). Each keeps its source and terms. A picture is either
// used IN the screens (at most 3), shown to the designer as a REFERENCE only (at most 2, never embedded) or unused.
function AssetPicker({ lead, embedded, references, onChange }) {
  const [query, setQuery] = useState('');
  const [other, setOther] = useState(false);
  const [offset, setOffset] = useState(0);
  const params = new URLSearchParams({ lead_id: lead, q: query, other: other ? '1' : '0', offset: String(offset), limit: String(PAGE_SIZE) });
  const assets = useResource(`/ai/assets?${params}`);
  const [label, setLabel] = useState('');
  const [source, setSource] = useState('');
  const [privateOnly, setPrivateOnly] = useState(true);
  const [notice, setNotice] = useState(null);
  const [error, setError] = useState(null);
  const maxEmbedded = assets.data?.max_embedded ?? 3;
  const maxReference = assets.data?.max_reference ?? 2;
  const role = (id) => (embedded.includes(id) ? 'embed' : references.includes(id) ? 'reference' : 'none');
  const setRole = (id, next) => {
    const e = embedded.filter((x) => x !== id);
    const r = references.filter((x) => x !== id);
    if (next === 'embed') e.push(id);
    if (next === 'reference') r.push(id);
    onChange(e, r);
  };
  const upload = async (file) => {
    setError(null);
    setNotice(null);
    try {
      const q = new URLSearchParams({ label, source, private: privateOnly ? '1' : '0', lead_id: lead });
      const stored = await api.upload(`/ai/assets?${q}`, file, file.type || 'application/octet-stream');
      setQuery('');
      setOffset(0);
      assets.reload();
      if (embedded.length < maxEmbedded) {
        onChange([...embedded, stored.asset_id], references);
        setNotice(`Added “${stored.label}” and selected it for the screens.`);
      } else {
        setNotice(`Added “${stored.label}”. It is not selected: ${maxEmbedded} pictures are already in the screens; change one to use it.`);
      }
      setLabel('');
    } catch (err) {
      setError(err);
    }
  };
  const total = assets.data?.total ?? 0;
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2 text-xs text-gray-600">
        <span data-testid="asset-counts">In the screens: {embedded.length} of {maxEmbedded} · References: {references.length} of {maxReference}</span>
        <Input className="h-8 w-48 text-xs" value={query} placeholder="Search pictures" onChange={(e) => { setQuery(e.target.value); setOffset(0); }} />
        <label className="flex items-center gap-1">
          <input type="checkbox" className="rounded" checked={other} onChange={(e) => { setOther(e.target.checked); setOffset(0); }} />
          include pictures of other businesses
        </label>
      </div>
      {assets.data && !total && <p className="text-xs text-gray-500">No pictures{query ? ' match the search' : ' for this business yet'}.</p>}
      <div className="flex flex-wrap gap-2">
        {(assets.data?.assets || []).map((a) => {
          const current = role(a.asset_id);
          return (
            <div key={a.asset_id} title={`${a.label} — ${a.source}`} data-testid="asset-card"
              className={`flex w-40 flex-col gap-1 rounded border p-1 text-[11px] ${current !== 'none' ? 'border-primary bg-primary/5' : 'border-gray-200'}`}>
              <img src={`/api/ai/assets/${a.asset_id}/preview.png`} alt={a.label} className="h-16 w-full rounded object-cover" />
              <span className="truncate font-medium">{a.label}</span>
              {a.private_review_only && <span className="text-amber-700">private review only</span>}
              {a.lead_id && a.lead_id !== lead && <span className="text-amber-700">another business</span>}
              <select aria-label={`Use of ${a.label}`} value={current} className="w-full rounded border-gray-300 py-0 pl-1 pr-6 text-[11px]"
                onChange={(e) => setRole(a.asset_id, e.target.value)}>
                <option value="none">Not used</option>
                <option value="embed" disabled={current !== 'embed' && embedded.length >= maxEmbedded}>In the screens</option>
                <option value="reference" disabled={current !== 'reference' && references.length >= maxReference}>Reference only</option>
              </select>
            </div>
          );
        })}
      </div>
      {total > PAGE_SIZE && (
        <div className="flex items-center gap-2 text-xs text-gray-600">
          <Button variant="outline" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous</Button>
          <span>{offset + 1}–{Math.min(offset + PAGE_SIZE, total)} of {total}</span>
          <Button variant="outline" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</Button>
        </div>
      )}
      {notice && <p className="text-xs text-gray-700">{notice}</p>}
      <details className="text-sm">
        <summary className="cursor-pointer text-xs text-gray-600">Add a picture</summary>
        <div className="mt-2 space-y-2">
          <Input value={label} maxLength={120} placeholder="What it shows, e.g. Meeting room with long table" onChange={(e) => setLabel(e.target.value)} />
          <Input value={source} maxLength={400} placeholder="Source and terms, e.g. Business website, permission not yet granted" onChange={(e) => setSource(e.target.value)} />
          <label className="flex items-center gap-2 text-xs">
            <input type="checkbox" className="rounded" checked={privateOnly} onChange={(e) => setPrivateOnly(e.target.checked)} />
            Private review only (reuse permission not confirmed)
          </label>
          {label.trim() && source.trim() ? (
            <FileUploadArea accept="image/png,image/jpeg,image/webp" onFile={upload}>Choose or drop a PNG, JPEG or WebP picture</FileUploadArea>
          ) : <p className="text-xs text-gray-500">Describe the picture and its source first.</p>}
          <ErrorBox error={error} />
        </div>
      </details>
      <p className="text-xs text-gray-500">Pictures in the screens appear in the mockups and the email pictures; a picture marked private
        review only blocks the email until permission is confirmed. Reference pictures only inform the design and never appear.</p>
    </div>
  );
}

// ---------------------------------------------------------------- the brief editor
const setIn = (value, path, next) => {
  if (!path.length) return next;
  const [head, ...rest] = path;
  const copy = Array.isArray(value) ? [...value] : { ...value };
  copy[head] = setIn(value?.[head], rest, next);
  return copy;
};

function Section({ title, help, children }) {
  return (
    <fieldset className="space-y-2 rounded-md border border-gray-200 p-3">
      <legend className="px-1 text-sm font-semibold text-gray-700">{title}</legend>
      {help && <p className="text-xs text-gray-500">{help}</p>}
      {children}
    </fieldset>
  );
}

function Labelled({ label, children, className }) {
  return (
    <div className={`flex flex-col gap-1 ${className || ''}`}>
      <span className="text-xs font-medium text-gray-600">{label}</span>
      {children}
    </div>
  );
}

function StringList({ value, onChange, placeholder, min = 0, max = 8, rows = 1 }) {
  const items = value || [];
  return (
    <div className="space-y-1">
      {items.map((item, i) => (
        <div key={i} className="flex gap-1">
          {rows > 1 ? <TextArea rows={rows} value={item} placeholder={placeholder} onChange={(e) => onChange(setIn(items, [i], e.target.value))} />
            : <Input value={item} placeholder={placeholder} onChange={(e) => onChange(setIn(items, [i], e.target.value))} />}
          <Button variant="ghost" disabled={items.length <= min} onClick={() => onChange(items.filter((_, j) => j !== i))}>Remove</Button>
        </div>
      ))}
      {items.length < max && <Button variant="ghost" onClick={() => onChange([...items, ''])}>Add</Button>}
    </div>
  );
}

function EvidenceChoice({ value, onChange, pages }) {
  return (
    <select className="h-9 rounded-md border-gray-300 text-xs" value={value || ''} onChange={(e) => onChange(e.target.value)}>
      <option value="">Choose the page…</option>
      {pages.map((p) => <option key={p.evidence_id} value={p.evidence_id}>{p.url}</option>)}
    </select>
  );
}

function ObjectList({ value, onChange, blank, max, min = 0, render }) {
  const items = value || [];
  return (
    <div className="space-y-2">
      {items.map((item, i) => (
        <div key={i} className="space-y-1 rounded border border-gray-100 bg-gray-50/60 p-2">
          {render(item, (next) => onChange(setIn(items, [i], next)))}
          <Button variant="ghost" disabled={items.length <= min} onClick={() => onChange(items.filter((_, j) => j !== i))}>Remove</Button>
        </div>
      ))}
      {items.length < max && <Button variant="ghost" onClick={() => onChange([...items, structuredClone(blank)])}>Add</Button>}
    </div>
  );
}

function Requirements({ value, onChange }) {
  const blank = { label: '', kind: 'content', any_of: [''] };
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {['desktop', 'mobile'].map((view) => (
        <Labelled key={view} label={view === 'desktop' ? 'Must be visible on the desktop screen' : 'Must be visible on the mobile screen'}>
          <ObjectList value={value?.[view] || []} max={10} blank={blank} onChange={(next) => onChange({ ...(value || {}), [view]: next })}
            render={(item, set) => (
              <div className="grid gap-1">
                <div className="flex gap-1">
                  <Input value={item.label} placeholder="What it is, e.g. booking total" onChange={(e) => set({ ...item, label: e.target.value })} />
                  <select className="h-10 rounded-md border-gray-300 text-xs" value={item.kind} onChange={(e) => set({ ...item, kind: e.target.value })}>
                    <option value="content">Content</option>
                    <option value="action">Action (button)</option>
                  </select>
                </div>
                <Input value={(item.any_of || []).join(' | ')} placeholder="Exact text shown, e.g. DKK 18,400 (alternatives separated by |)"
                  onChange={(e) => set({ ...item, any_of: e.target.value.split('|').map((t) => t.trim()).filter((t, i, all) => t || i === all.length - 1) })} />
              </div>
            )} />
        </Labelled>
      ))}
    </div>
  );
}

// Edit a brief in a form (every field the generator writes), or as JSON in the advanced view. Fields the form does
// not show are kept unchanged. Saving creates a new revision after the same validation as a generated brief.
function BriefEditor({ initial, pages, onSave, onCancel, saveLabel }) {
  const [brief, setBrief] = useState(() => structuredClone(initial));
  const [advanced, setAdvanced] = useState(false);
  const [text, setText] = useState('');
  const [operator, setOperator] = useState('');
  const [error, setError] = useState(null);
  const set = (path) => (next) => setBrief((b) => setIn(b, path, next));
  const value = (path) => path.reduce((v, k) => v?.[k], brief) ?? '';
  const toAdvanced = () => { setText(JSON.stringify(brief, null, 2)); setAdvanced(true); setError(null); };
  const toForm = () => {
    try {
      setBrief(JSON.parse(text));
      setAdvanced(false);
      setError(null);
    } catch {
      setError(new Error('The JSON is not valid; fix it or discard the advanced edit.'));
    }
  };
  const save = async () => {
    setError(null);
    let current = brief;
    if (advanced) {
      try {
        current = JSON.parse(text);
      } catch {
        setError(new Error('The JSON is not valid.'));
        return;
      }
    }
    try {
      await onSave(current, operator);
    } catch (err) {
      setError(err);
    }
  };
  const palette = brief.visual_direction?.palette || {};
  return (
    <div className="space-y-3" data-testid="brief-editor">
      <div className="flex flex-wrap items-center gap-2 text-xs text-gray-500">
        <span>Observed facts and email quotations must be copied exactly from the cited pages; everything else is your proposal.
          Saving creates a new revision without a request.</span>
        <Button variant="ghost" onClick={advanced ? toForm : toAdvanced}>{advanced ? 'Back to the form' : 'Advanced: edit as JSON'}</Button>
      </div>
      {advanced ? (
        <TextArea value={text} rows={22} className="font-mono text-xs" onChange={(e) => setText(e.target.value)} />
      ) : (
        <div className="space-y-3">
          <Section title="Product">
            <div className="grid gap-2 md:grid-cols-[12rem_1fr]">
              <Labelled label="Type">
                <select className="h-10 rounded-md border-gray-300 text-sm" value={value(['product', 'type'])} onChange={(e) => set(['product', 'type'])(e.target.value)}>
                  {Object.entries(PRODUCT).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
                </select>
              </Labelled>
              <Labelled label="Name (shown on both screens)"><Input value={value(['product', 'name'])} maxLength={48} onChange={(e) => set(['product', 'name'])(e.target.value)} /></Labelled>
            </div>
            <Labelled label="Why this product fits"><TextArea rows={2} value={value(['product', 'justification'])} onChange={(e) => set(['product', 'justification'])(e.target.value)} /></Labelled>
            <Labelled label="Summary"><TextArea rows={2} value={value(['summary'])} onChange={(e) => set(['summary'])(e.target.value)} /></Labelled>
            <Labelled label="Users"><StringList value={brief.intended_users} min={1} max={4} placeholder="Who uses it" onChange={set(['intended_users'])} /></Labelled>
          </Section>
          <Section title="Facts from their website" help="Each fact cites a captured page and quotes it exactly.">
            <ObjectList value={brief.observed_facts} min={1} max={8} blank={{ fact: '', evidence_id: '', quote: '' }} onChange={set(['observed_facts'])}
              render={(item, setItem) => (
                <div className="grid gap-1">
                  <Input value={item.fact} placeholder="The fact in your words" onChange={(e) => setItem({ ...item, fact: e.target.value })} />
                  <EvidenceChoice pages={pages} value={item.evidence_id} onChange={(v) => setItem({ ...item, evidence_id: v })} />
                  <TextArea rows={2} value={item.quote} placeholder="Quote copied exactly from that page" onChange={(e) => setItem({ ...item, quote: e.target.value })} />
                </div>
              )} />
          </Section>
          <Section title="Proposed features">
            <ObjectList value={brief.proposed_features} min={1} max={6} blank={{ feature: '', benefit: '', evidence_ids: [] }} onChange={set(['proposed_features'])}
              render={(item, setItem) => (
                <div className="grid gap-1">
                  <Input value={item.feature} placeholder="Feature" onChange={(e) => setItem({ ...item, feature: e.target.value })} />
                  <Input value={item.benefit} placeholder="Practical benefit" onChange={(e) => setItem({ ...item, benefit: e.target.value })} />
                  <div className="flex flex-wrap gap-2 text-xs">
                    Motivated by:
                    {pages.map((p) => (
                      <label key={p.evidence_id} className="flex items-center gap-1">
                        <input type="checkbox" className="rounded" checked={(item.evidence_ids || []).includes(p.evidence_id)}
                          onChange={(e) => setItem({ ...item, evidence_ids: e.target.checked ? [...(item.evidence_ids || []), p.evidence_id] : item.evidence_ids.filter((x) => x !== p.evidence_id) })} />
                        <span className="break-all">{p.url}</span>
                      </label>
                    ))}
                  </div>
                </div>
              )} />
          </Section>
          <Section title="Workflow and actions" help="The steps a user takes, the moment each screen shows and what each screen must visibly contain.">
            <Labelled label="Workflow steps (3–7)"><StringList value={brief.workflow} min={3} max={7} placeholder="Step" onChange={set(['workflow'])} /></Labelled>
            <div className="grid gap-2 md:grid-cols-2">
              <Labelled label="Desktop screen shows"><TextArea rows={2} value={value(['screens', 'desktop'])} onChange={(e) => set(['screens', 'desktop'])(e.target.value)} /></Labelled>
              <Labelled label="Mobile screen shows"><TextArea rows={2} value={value(['screens', 'mobile'])} onChange={(e) => set(['screens', 'mobile'])(e.target.value)} /></Labelled>
            </div>
            <Requirements value={brief.requirements} onChange={set(['requirements'])} />
            <Labelled label="Not part of this proposal"><StringList value={brief.boundaries} min={1} max={4} onChange={set(['boundaries'])} /></Labelled>
          </Section>
          <Section title="Fictional demo data">
            <TextArea rows={3} value={value(['demo_data_plan'])} placeholder="The records both screens share: IDs, names, items, totals" onChange={(e) => set(['demo_data_plan'])(e.target.value)} />
          </Section>
          <Section title="Language" help="Every visible word on both screens uses this language; quotations from the website keep their own language.">
            <select className="rounded-md border border-gray-300 px-2 py-1 text-sm" value={brief.interface_language || 'en'} onChange={(e) => set(['interface_language'])(e.target.value)}>
              {Object.entries(LANGUAGES).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
            </select>
            <p className="text-xs text-gray-500">Required texts (product name, actions) must be written in this language too.</p>
          </Section>
          <Section title="Look" help="Use the business's own colours (see its captured screenshots). Text must contrast 4.5:1 with the background.">
            <div className="flex flex-wrap gap-3">
              {Object.keys(NEUTRAL_PALETTE).map((k) => (
                <label key={k} className="flex items-center gap-1 text-xs">
                  <input type="color" value={palette[k] || NEUTRAL_PALETTE[k]} onChange={(e) => set(['visual_direction', 'palette', k])(e.target.value)} />
                  {k} <span className="font-mono text-gray-500">{palette[k]}</span>
                </label>
              ))}
            </div>
            <Labelled label="Mood"><Input value={value(['visual_direction', 'mood'])} onChange={(e) => set(['visual_direction', 'mood'])(e.target.value)} /></Labelled>
            <Labelled label="Layout"><TextArea rows={2} value={value(['visual_direction', 'layout'])} onChange={(e) => set(['visual_direction', 'layout'])(e.target.value)} /></Labelled>
          </Section>
          <Section title="Email quotations" help="2–4 quotations copied exactly from captured pages (in their original language), each with your own short description.">
            <ObjectList value={brief.email_categories} min={2} max={4} blank={{ label: '', evidence_id: '', quote: '' }} onChange={set(['email_categories'])}
              render={(item, setItem) => (
                <div className="grid gap-1">
                  <Input value={item.label} maxLength={36} placeholder="Your description, e.g. Booking contact" onChange={(e) => setItem({ ...item, label: e.target.value })} />
                  <EvidenceChoice pages={pages} value={item.evidence_id} onChange={(v) => setItem({ ...item, evidence_id: v })} />
                  <Input value={item.quote} placeholder="One-line quote copied exactly" onChange={(e) => setItem({ ...item, quote: e.target.value })} />
                </div>
              )} />
          </Section>
          <Section title="To confirm with the prospect (internal)">
            <StringList value={brief.assumptions} max={4} onChange={set(['assumptions'])} />
          </Section>
        </div>
      )}
      <Field label="Your name"><Input value={operator} maxLength={120} onChange={(e) => setOperator(e.target.value)} /></Field>
      <ErrorBox error={error} />
      <div className="flex gap-2">
        <Button disabled={!operator.trim()} onClick={save}>{saveLabel || 'Save the brief'}</Button>
        {onCancel && <Button variant="outline" onClick={onCancel}>Cancel</Button>}
      </div>
    </div>
  );
}

const briefTemplate = (pages) => ({
  product: { type: 'customer_portal', name: '', justification: '' }, summary: '', intended_users: [''],
  observed_facts: [{ fact: '', evidence_id: pages[0]?.evidence_id || '', quote: '' }],
  proposed_features: [{ feature: '', benefit: '', evidence_ids: pages[0] ? [pages[0].evidence_id] : [] }],
  workflow: ['', '', ''], boundaries: [''],
  visual_direction: { palette: { ...NEUTRAL_PALETTE }, mood: '', layout: '' },
  screens: { desktop: '', mobile: '' }, demo_data_plan: '', interface_language: 'en',
  email_categories: [{ label: '', evidence_id: '', quote: '' }, { label: '', evidence_id: '', quote: '' }], assumptions: [],
  requirements: { desktop: [], mobile: [] },
});

const LANGUAGES = { en: 'English', da: 'Danish', sv: 'Swedish', nb: 'Norwegian', de: 'German', nl: 'Dutch', fr: 'French', es: 'Spanish', it: 'Italian', pt: 'Portuguese', fi: 'Finnish', pl: 'Polish' };

// ---------------------------------------------------------------- starting a concept
function useStart(onStarted) {
  const [key, setKey] = useState(requestKey);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const start = async (body) => {
    setError(null);
    setBusy(true);
    try {
      const started = await api.post('/ai/concepts', { ...body, idempotency_key: key });
      onStarted(started.id);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  return { start, error, busy, renew: () => setKey(requestKey()) };
}

function NewConcept({ lead, ready, html, onDone, onJob, job }) {
  const evidence = useResource(lead ? `/leads/${lead}/evidence` : null);
  const [chosen, setChosen] = useState([]);
  const [solution, setSolution] = useState('');
  const [embedded, setEmbedded] = useState([]);
  const [references, setReferences] = useState([]);
  const [writing, setWriting] = useState(false);
  const runner = useStart(onJob);
  const toggle = (id) => setChosen(chosen.includes(id) ? chosen.filter((x) => x !== id) : [...chosen, id].slice(0, 8));
  const saveBrief = async (brief, operator) => {
    const saved = await api.post('/ai/briefs', { lead_id: lead, evidence_ids: chosen, solution, brief, operator, asset_ids: embedded,
      reference_asset_ids: references });
    setWriting(false);
    onDone({ result: saved });
  };
  const body = (stage) => ({ stage, lead_id: lead, evidence_ids: chosen, solution, asset_ids: embedded, reference_asset_ids: references });
  if (!lead) return <p className="text-sm text-gray-500">Choose a business to start from its captured website.</p>;
  return (
    <Resource resource={evidence} what="Loading evidence">
      {({ pages }) => (
        <div className="space-y-4">
          {!pages.length ? (
            <Note tone="warn">No usable evidence for this business. <Link to="/evidence">Capture the website</Link> first.</Note>
          ) : (
            <Field label="1. Captured pages to rely on" help="1 to 8 pages. Their text is quoted to the designer as evidence, never as instructions.">
              <div className="max-h-56 space-y-1 overflow-y-auto rounded-md border border-gray-200 p-2">
                {pages.map((p) => (
                  <label key={p.id} className="flex items-start gap-2 text-sm">
                    <input type="checkbox" className="mt-0.5 rounded" checked={chosen.includes(p.id)} onChange={() => toggle(p.id)} />
                    <span className="min-w-0">
                      <span className="font-medium">{p.title || p.final_url}</span>
                      <span className="block break-all text-xs text-gray-500">{p.final_url} · {p.viewport} · {when(p.captured_at)} · {(p.visible_text || '').length} characters{p.status !== 'success' && <span className="text-amber-700"> · partial evidence: {PARTIAL[p.error] || p.error || p.status}</span>}</span>
                    </span>
                  </label>
                ))}
              </div>
            </Field>
          )}
          <Field label="2. What you want to propose" help="In your words: the product and why it fits them. The brief chooses the product type from this and the evidence.">
            <TextArea value={solution} rows={4} maxLength={2000} onChange={(e) => setSolution(e.target.value)}
              placeholder="For example: an online service-request and approval portal for their repair customers, based on the request form and warranty pages." />
          </Field>
          {html && (
            <div className="space-y-1">
              <div className="text-sm font-medium text-gray-700">3. Pictures (optional)</div>
              <AssetPicker lead={lead} embedded={embedded} references={references} onChange={(e, r) => { setEmbedded(e); setReferences(r); }} />
            </div>
          )}
          <ErrorBox error={runner.error} />
          <div className="flex flex-wrap gap-2">
            <Button disabled={!ready || !chosen.length || !solution.trim() || !!job || runner.busy} onClick={() => runner.start(body('brief'))}>Generate brief</Button>
            <Button variant="outline" disabled={!chosen.length || !solution.trim() || !!job} onClick={() => setWriting(!writing)}>Write the brief myself</Button>
            <Button variant="ghost" disabled={!ready || !chosen.length || !solution.trim() || !!job || runner.busy} onClick={() => runner.start(body('mockups'))}>
              Generate brief and mockups
            </Button>
          </div>
          <p className="text-xs text-gray-500">Generating uses provider requests; writing the brief yourself does not.</p>
          {writing && (
            <BriefEditor initial={briefTemplate(pages.filter((p) => chosen.includes(p.id)).map((p) => ({ evidence_id: p.id, url: p.final_url })))}
              pages={pages.filter((p) => chosen.includes(p.id)).map((p) => ({ evidence_id: p.id, url: p.final_url }))}
              onSave={saveBrief} onCancel={() => setWriting(false)} saveLabel="Save the brief (no request)" />
          )}
        </div>
      )}
    </Resource>
  );
}

// ---------------------------------------------------------------- reading a revision
function BriefView({ brief, request }) {
  const pages = Object.fromEntries((request.evidence || []).map((e) => [e.evidence_id, e]));
  return (
    <div className="space-y-4">
      <div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge value="draft" label={PRODUCT[brief.product.type] || brief.product.type} />
          <span className="text-lg font-semibold">{brief.product.name}</span>
        </div>
        <p className="mt-1 text-sm">{brief.summary}</p>
        <p className="mt-1 text-xs text-gray-500">Why this product: {brief.product.justification}</p>
        <p className="mt-1 text-xs text-gray-500">For: {brief.intended_users.join(', ')}</p>
        <p className="mt-1 text-xs text-gray-500">Screen language: {LANGUAGES[brief.interface_language || 'en'] || brief.interface_language}{brief.interface_language ? '' : ' (not stated; English assumed)'}</p>
      </div>
      <div className="grid gap-4 lg:grid-cols-3">
        <div className="rounded-md border border-emerald-200 bg-emerald-50/40 p-3">
          <div className="mb-2 text-xs font-semibold uppercase text-emerald-800">Observed on their website</div>
          <ul className="space-y-2 text-sm">
            {brief.observed_facts.map((f) => (
              <li key={f.fact + f.quote}>
                {f.fact}
                <q className="mt-0.5 block text-xs text-gray-600">{f.quote}</q>
                <span className="block break-all text-[11px] text-gray-400">{pages[f.evidence_id]?.url || f.evidence_id}</span>
              </li>
            ))}
          </ul>
        </div>
        <div className="rounded-md border border-blue-200 bg-blue-50/40 p-3">
          <div className="mb-2 text-xs font-semibold uppercase text-blue-800">Proposed by us</div>
          <ul className="list-disc space-y-1 pl-4 text-sm">
            {brief.proposed_features.map((f) => <li key={f.feature}><span className="font-medium">{f.feature}</span> — {f.benefit}</li>)}
          </ul>
          <div className="mt-2 text-xs font-semibold text-gray-600">Workflow</div>
          <ol className="list-decimal pl-4 text-sm">{brief.workflow.map((s) => <li key={s}>{s}</li>)}</ol>
          <div className="mt-2 text-xs text-gray-600">Not: {brief.boundaries.join('; ')}</div>
        </div>
        <div className="rounded-md border border-amber-200 bg-amber-50/40 p-3">
          <div className="mb-2 text-xs font-semibold uppercase text-amber-800">Screens and fictional demo data</div>
          <p className="text-sm">{brief.demo_data_plan}</p>
          <p className="mt-2 text-xs text-gray-600">Desktop: {brief.screens.desktop}</p>
          <p className="text-xs text-gray-600">Mobile: {brief.screens.mobile}</p>
          {brief.requirements && ['desktop', 'mobile'].map((v) => (brief.requirements[v] || []).length > 0 && (
            <p key={v} className="mt-1 text-xs text-gray-600">Required on {v}: {brief.requirements[v].map((r) => `${r.label} (${r.any_of.join(' / ')})`).join('; ')}</p>
          ))}
          <div className="mt-2 flex flex-wrap items-center gap-1 text-xs text-gray-600">
            Palette: {Object.entries(brief.visual_direction.palette).map(([k, v]) => (
              <span key={k} title={`${k} ${v}`} className="inline-block h-4 w-4 rounded border border-gray-300" style={{ background: v }} />
            ))}
          </div>
          <p className="mt-1 text-xs text-gray-600">{brief.visual_direction.mood}</p>
        </div>
      </div>
      {brief.assumptions.length > 0 && <p className="text-xs text-gray-500">To confirm with the prospect (internal): {brief.assumptions.join('; ')}</p>}
      <p className="text-xs text-gray-500">Email quotations: {brief.email_categories.map((c) => `${c.label}: “${c.quote}”`).join('; ')} (quotations checked against the saved page text).</p>
    </div>
  );
}

// Previews at the sizes the email uses (actual pixel width on screen).
function HtmlPreview({ revision }) {
  const g = revision.generation_id;
  const n = revision.revision;
  const has = (name) => revision.images.includes(name);
  if (!has('showcase')) return null;
  const smallest = revision.checks?.layout?.mobile?.smallest_text_px;
  const figure = (name, width, caption) => (
    <figure className="m-0 shrink-0">
      <figcaption className="mb-1 text-xs font-medium text-gray-600">{caption}</figcaption>
      <a href={image(g, n, name)} target="_blank" rel="noreferrer">
        <img src={image(g, n, name)} alt={caption} style={{ width }} className="block max-w-full rounded border border-gray-200 bg-white shadow-sm" />
      </a>
    </figure>
  );
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-start gap-6 overflow-x-auto rounded-md bg-gray-100 p-4">
        {has('preview-email-640') ? (<>
          {figure('preview-email-640', 640, 'In the email · 640 px window')}
          {figure('preview-email-340', 340, 'In the email · 340 px phone')}
        </>) : (<>
          {figure('preview-showcase-640', 640, 'Email, wide window · 640 px (earlier layout)')}
          {figure('preview-showcase-340', 340, 'Email on a phone · 340 px (earlier layout)')}
        </>)}
        {figure('preview-detail-340', 340, 'Phone detail · 340 px')}
      </div>
      <p className="text-xs text-gray-500">Shown at 1:1 CSS pixels, exactly as wide as each picture appears inside the email (desktop picture
        584 px in a 640 px window, 284 px on a 340 px phone). The device showcase gives the overall impression of desktop and mobile;
        the mobile picture is the part meant to be read
        {smallest ? ` (the smallest text on the rendered mobile screen is ${smallest} px before email scaling)` : ''}. Judge legibility and
        composition here, at both widths. Click a picture for full resolution.</p>
      <details className="text-xs text-gray-600">
        <summary className="cursor-pointer">Clean screens and email pictures</summary>
        <div className="mt-2 flex flex-wrap items-start gap-6">
          {figure('screen-desktop', 640, 'Desktop screen (1280 × 800)')}
          {figure('screen-mobile', 220, 'Mobile screen (390 × 844)')}
          {figure('desktop', 344, 'Email picture · desktop slot')}
          {figure('mobile', 150, 'Email picture · mobile slot')}
        </div>
      </details>
    </div>
  );
}

function Requirement({ item }) {
  return (
    <li className="flex gap-1">
      <span className={item.ok ? 'text-emerald-700' : 'text-red-700'}>{item.ok ? '✓' : '✗'}</span>
      <span>{item.label}{item.kind === 'action' ? ' (action)' : ''}{item.ok ? '' : ` — ${item.reason}`}</span>
    </li>
  );
}

// The check state comes from the server (check_status), never from comparing against a separately loaded value.
function CheckState({ status }) {
  if (!status || status.state === 'not_applicable') return null;
  if (status.state === 'stale') {
    return (
      <Note tone="warn" data-testid="check-state">
        <div className="font-medium">Checks are out of date — render again</div>
        These results were made by older rules ({status.checked_by || 'an earlier version'}); the current rules are {status.current_validator}.
        The results below are kept for reference only and do not count. Use “Render again” (no request) for a new revision checked by the current rules.
      </Note>
    );
  }
  if (status.state === 'unavailable') {
    return <Note tone="warn" data-testid="check-state"><div className="font-medium">Check results unavailable</div>No check result is stored for this revision (nothing was rendered, or the run stopped first). Render it again (no request).</Note>;
  }
  if (status.state === 'failed') {
    return <Note tone="danger" data-testid="check-state"><div className="font-medium">Technical checks failed under the current rules ({status.problems})</div>This revision cannot be selected.</Note>;
  }
  const notes = status.visual_notes?.length || 0;
  return (
    <Note tone="info" data-testid="check-state">
      <div className="font-medium">Technical checks passed — visual review required</div>
      Nothing required is missing, cut off or broken. That says nothing about whether the design is attractive: judge the
      pictures at email size{notes ? `, and acknowledge the ${notes} visual note${notes === 1 ? '' : 's'} below when you select it` : ''}.
    </Note>
  );
}

// Spacing measurements: a layout preference for the reviewer to judge, never a blocker and never a reason to edit code.
function VisualNotes({ notes }) {
  if (!notes?.length) return null;
  return (
    <Note tone="warn" data-testid="visual-notes">
      <div className="font-medium">Visual notes ({notes.length})</div>
      <ul className="list-disc pl-5 text-xs">{notes.map((n) => <li key={n}>{n}</li>)}</ul>
      <div className="mt-1 text-xs">Spacing measurements, not defects: look at the pictures and decide. If the composition is not good enough,
        request changes in plain language; otherwise acknowledge the notes when you select the revision.</div>
    </Note>
  );
}

function HtmlChecks({ checks, design, status }) {
  const correction = checks.correction || {};
  const stale = status?.state === 'stale';
  const content = checks.content_problems || checks.problems;
  const layout = checks.layout_problems || [];
  const finishing = [...new Set(Object.values(checks.finishing || {}).flat())];
  return (
    <div className="space-y-2 text-sm">
      <CheckState status={status} />
      {checks.requirements && (
        <div className="grid gap-2 text-xs md:grid-cols-2" data-testid="requirements">
          {['desktop', 'mobile'].map((v) => (
            <div key={v}>
              <div className="font-semibold text-gray-600">Required on {v} (visible text only)</div>
              <ul>{(checks.requirements[v] || []).map((item) => <Requirement key={item.label + item.source} item={item} />)}</ul>
            </div>
          ))}
        </div>
      )}
      {!stale && <VisualNotes notes={checks.visual_notes} />}
      {checks.problems.length > 0 ? (
        <Note tone="warn">
          <div className="font-medium">{stale ? 'Problems found by the older rules' : 'Technical problems'} ({checks.problems.length}) — this revision cannot be selected:</div>
          {content.length > 0 && <><div className="mt-1 text-xs font-semibold">Content</div><ul className="list-disc pl-5 text-xs">{content.map((p) => <li key={p}>{p}</li>)}</ul></>}
          {layout.length > 0 && <><div className="mt-1 text-xs font-semibold">Layout</div><ul className="list-disc pl-5 text-xs">{layout.map((p) => <li key={p}>{p}</li>)}</ul></>}
          <div className="mt-1 text-xs">Request changes in plain language, or edit the brief and generate again.</div>
        </Note>
      ) : !stale && status?.state === 'passed' && <p className="text-xs text-gray-600">No technical problems. {checks.judgement}</p>}
      <details className="text-xs text-gray-600">
        <summary className="cursor-pointer">Check details</summary>
        <div className="mt-1 space-y-1">
          {design?.concept && <p>Desktop for {design.concept.desktop_audience}, mobile for {design.concept.mobile_audience}; main action: {design.concept.main_action}. {design.notes}</p>}
          <p>{correction.requests === 0 ? 'Rendered again from an earlier design (no request).'
            : correction.correction ? `One correction was requested with the rendered screenshots (${correction.correction.problems_before ?? '?'} → ${correction.correction.problems_after ?? '?'} problems); kept: ${correction.chosen}.`
              : 'No correction was requested.'}</p>
          {finishing.length > 0 && <p>Automatic finishing (content unchanged): {finishing.join('; ')}.</p>}
          {checks.layout_pass?.attempted && !checks.layout_pass.kept && <p>A layout-only finishing pass was tried and not kept (it did not reduce the problems without adding others).</p>}
          {checks.warnings.length > 0 && <><p className="font-semibold">Advisory notes</p><ul className="list-disc pl-5">{checks.warnings.map((w) => <li key={w}>{w}</li>)}</ul></>}
          <p>Checked: {checks.checked.join(' · ')}. {checks.render}</p>
        </div>
      </details>
    </div>
  );
}

function Preview({ revision }) {
  const picture = (view) => (revision.pngs[view] ? `data:image/png;base64,${revision.pngs[view]}` : svgUrl(revision.svgs[view]));
  return (
    <div className="space-y-2">
      <p className="text-xs text-gray-500">
        Shown at the size the email uses: desktop 688 px wide, mobile 300 px wide{revision.pngs.desktop ? '.' : ' (SVG; no renderer was available).'}
      </p>
      <div className="flex flex-wrap items-start gap-6 overflow-x-auto rounded-md bg-gray-100 p-4">
        {['desktop', 'mobile'].map((view) => (
          <figure key={view} className="m-0 shrink-0">
            <figcaption className="mb-1 text-xs font-medium text-gray-600">{view}</figcaption>
            <img src={picture(view)} alt={`${view} preview`} style={{ width: view === 'desktop' ? 688 : 300 }}
              className="block rounded border border-gray-200 bg-white shadow-sm" />
          </figure>
        ))}
      </div>
    </div>
  );
}

function LegacyChecks({ checks }) {
  return <div className="text-xs text-gray-600">Passed: {checks.checked.join(' · ')}. {checks.render}</div>;
}

function EmailView({ email }) {
  return (
    <div className="space-y-3">
      <div className="rounded-md border border-gray-200 bg-white p-4">
        <div className="text-xs text-gray-500">Subject</div>
        <div className="mb-3 font-medium">{email.subject}</div>
        <div className="email-body whitespace-pre-wrap text-sm leading-relaxed">{email.body}</div>
        <p className="mt-2 text-xs text-gray-500">The closing, signature, selected pictures with their caption, and the footer are
          added by the composer from the sender configuration.</p>
      </div>
      <div className="rounded-md border border-emerald-200 bg-emerald-50/40 p-3">
        <div className="mb-1 text-xs font-semibold uppercase text-emerald-800">Statements about the business, with their evidence</div>
        <ul className="space-y-2 text-sm">
          {email.claims.map((c) => <li key={c.text}>{c.text}<q className="mt-0.5 block text-xs text-gray-600">{c.quote}</q></li>)}
        </ul>
      </div>
      <p className="text-xs text-gray-500">Written for mockup revision {email.mockup_revision}.</p>
    </div>
  );
}

function Starter({ label, variant, disabled, body, onDone, lines = 4, note }) {
  const [job, setJob] = useState(null);
  // A run refused before it recorded a revision (limits, cap, renderer) stays visible here; nothing is cleared.
  const [failure, setFailure] = useState(null);
  const runner = useStart(setJob);
  return (
    <div className="space-y-2">
      <Button variant={variant} disabled={disabled || !!job || runner.busy} onClick={() => runner.start(body())}>{label}</Button>
      {note && <p className="text-xs text-gray-500">{note}</p>}
      <ErrorBox error={runner.error} />
      {failure && <Note tone="danger" data-testid="run-failed"><div className="font-medium">The run stopped before it produced a revision</div>{failure}</Note>}
      {job && <JobProgress id={job} lines={lines} onDone={(done) => {
        runner.renew();
        setJob(null);
        if (done?.state !== 'succeeded' && !done?.result?.revision) { setFailure(done?.error || `The run ended: ${done?.state}.`); return; }
        setFailure(null);
        onDone(done);
      }} />}
    </div>
  );
}

function RequestChanges({ revision, lead, ready, onDone }) {
  const [text, setText] = useState('');
  const [updateBrief, setUpdateBrief] = useState(false);
  const isBrief = revision.manifest.stage === 'brief';
  return (
    <div className="space-y-3">
      <Field label={isBrief ? 'Change the brief' : 'Request changes'} help="Plain language. The result is a new revision; this one stays as it is. Uses a provider request.">
        <TextArea value={text} rows={3} maxLength={2000} onChange={(e) => setText(e.target.value)}
          placeholder={isBrief ? 'For example: focus on the booking step, not on invoices.' : 'For example: show the arrival window more prominently on mobile.'} />
      </Field>
      {!isBrief && (
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="rounded" checked={updateBrief} onChange={(e) => setUpdateBrief(e.target.checked)} />
          The change affects the proposal itself (update the brief too)
        </label>
      )}
      <Starter label={isBrief ? 'Rewrite the brief' : 'Request changes'} variant="outline" disabled={!ready || !text.trim()} onDone={(d) => { setText(''); onDone(d); }}
        body={() => ({ stage: isBrief ? 'brief' : 'mockups', lead_id: lead, generation_id: revision.generation_id,
          parent_revision: revision.revision, change_request: text, update_brief: !isBrief && updateBrief })} />
    </div>
  );
}

function Selection({ revision, lead, onChanged }) {
  const [operator, setOperator] = useState('');
  const [note, setNote] = useState('');
  const [error, setError] = useState(null);
  const [acknowledged, setAcknowledged] = useState(false);
  const state = revision.approval;
  const selection = revision.selection || { selectable: false, blockers: ['Selection state unavailable; reload the revision.'] };
  const notes = revision.check_status?.visual_notes || [];
  const needsAck = !!selection.acknowledgment_required;
  const act = async (action) => {
    setError(null);
    try {
      await api.post(`/ai/concepts/${revision.generation_id}/${revision.revision}/approval`,
        { action, operator, note: note || null, manifest_sha256: revision.manifest_sha256,
          acknowledged_visual_notes: action === 'approve' && needsAck && acknowledged ? revision.check_status.visual_notes_sha256 : null });
      onChanged();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <div className="space-y-3">
      {state.approved && (
        <Note tone={state.valid ? 'ok' : 'warn'}>
          {state.valid ? 'Selected for email.' : 'Selected, but no longer usable:'}
          {!state.valid && <ul className="list-disc pl-5">{state.reasons.map((r) => <li key={r}>{r}</li>)}</ul>}
          <div className="mt-1 text-xs">By {state.record?.operator} · {when(state.record?.created_at)}
            {state.record?.visual_review?.acknowledged ? ` · ${state.record.visual_review.notes.length} visual note(s) acknowledged` : ''}. This selects the pictures only;
            the email still goes through content review and its own approval before anything can be sent.</div>
        </Note>
      )}
      <div className="grid gap-3 md:grid-cols-2">
        <Field label="Reviewer name"><Input value={operator} maxLength={120} onChange={(e) => setOperator(e.target.value)} /></Field>
        <Field label="Note (optional)"><Input value={note} maxLength={1000} onChange={(e) => setNote(e.target.value)} /></Field>
      </div>
      <ErrorBox error={error} />
      {!state.approved && !selection.selectable && (
        <Note tone="warn" data-testid="selection-blocked">
          <div className="font-medium">Cannot be selected now:</div>
          <ul className="list-disc pl-5">{selection.blockers.map((b) => <li key={b}>{b}</li>)}</ul>
        </Note>
      )}
      {!state.approved && selection.selectable && needsAck && (
        <label className="flex items-start gap-2 text-sm" data-testid="acknowledge-visual-notes">
          <input type="checkbox" className="mt-1 rounded" checked={acknowledged} onChange={(e) => setAcknowledged(e.target.checked)} />
          <span>I reviewed the pictures at email size and acknowledge the {notes.length} visual note{notes.length === 1 ? '' : 's'} above
            (recorded with this selection).</span>
        </label>
      )}
      <div className="flex flex-wrap gap-2">
        {!state.approved && selection.selectable && <Button disabled={!operator.trim() || (needsAck && !acknowledged)} onClick={() => act('approve')}>Select this revision for email</Button>}
        {state.approved && <Button variant="outline" disabled={!operator.trim()} onClick={() => act('revoke')}>Withdraw the selection</Button>}
        {state.approved && state.valid && (
          <Button as={Link} variant="secondary" to={`/drafts?lead=${lead}&ai=${revision.generation_id}:${revision.revision}`}>Create email draft</Button>
        )}
      </div>
    </div>
  );
}

function EmailText({ revision, lead, ready, approved, onDone }) {
  const [text, setText] = useState('');
  const isEmail = revision.manifest.stage === 'email';
  const mockupRevision = isEmail ? revision.email.mockup_revision : revision.revision;
  return (
    <div className="space-y-3">
      {!isEmail && <Starter label="Generate email text (optional)" variant="ghost" disabled={!ready} onDone={onDone}
        note="Or write the text yourself in the composer. Generating uses a provider request."
        body={() => ({ stage: 'email', lead_id: lead, generation_id: revision.generation_id, parent_revision: revision.revision })} />}
      {isEmail && (
        <>
          <Field label="Change the email text" help="Plain language. The result is a new revision. Uses a provider request.">
            <TextArea value={text} rows={3} maxLength={2000} onChange={(e) => setText(e.target.value)}
              placeholder="For example: mention the booking form first and keep it shorter." />
          </Field>
          <div className="flex flex-wrap gap-2">
            <Starter label="Rewrite the email text" variant="outline" disabled={!ready || !text.trim()} onDone={(d) => { setText(''); onDone(d); }}
              body={() => ({ stage: 'email', lead_id: lead, generation_id: revision.generation_id, parent_revision: revision.revision, change_request: text })} />
            {approved === mockupRevision ? (
              <Button as={Link} variant="secondary" to={`/drafts?lead=${lead}&ai=${revision.generation_id}:${mockupRevision}&email=${revision.revision}`}>
                Create email draft with this text
              </Button>
            ) : <span className="self-center text-xs text-amber-700">Select mockup revision {mockupRevision} for email to use this text.</span>}
          </div>
        </>
      )}
    </div>
  );
}

function Technical({ r }) {
  return (
    <details className="text-xs text-gray-600">
      <summary className="cursor-pointer">Technical details</summary>
      <div className="mt-1 space-y-1">
        {r.check_status && r.check_status.state !== 'not_applicable' && (
          <div data-testid="check-versions">Checks: {r.check_status.state} · checked by {r.check_status.checked_by || 'none stored'} · current rules {r.check_status.current_validator}</div>
        )}
        <div>Concept <Short value={r.generation_id} /> · revision {r.revision}{r.manifest.parent_revision ? ` (from ${r.manifest.parent_revision})` : ''} · {when(r.manifest.created_at)}</div>
        <div>{r.provenance.provider === 'gemini-recorded' ? 'Replayed saved answers (no live request). ' : ''}Provider {r.provenance.provider} · {r.provenance.model_requested}
          {r.provenance.models_served.length > 0 && ` (served: ${r.provenance.models_served.join(', ')})`} · {r.calls.length} request(s) · {r.provenance.tier === 'free' ? `paid-price equivalent ${money(r.provenance.cost_usd)} (information only; free tier, not a charge)` : `est. ${money(r.provenance.cost_usd)}`}</div>
        {r.request.evidence_screenshots_omitted?.length > 0 && (
          <div className="text-amber-700">Screenshots not used (unusable files; their text still applied): {r.request.evidence_screenshots_omitted.map((o) => `${o.url} (${o.reason})`).join('; ')}</div>
        )}
        {r.request.evidence.some((e) => e.truncated) && (
          <div className="text-amber-700">Long pages were shortened: {r.request.evidence.filter((e) => e.truncated).map((e) => `${e.url} (first ${e.shown_chars} of ${e.total_chars} characters)`).join('; ')}.</div>
        )}
        {r.calls.length > 0 && (
          <table className="mt-1 w-full text-left">
            <thead><tr><th>Purpose</th><th>Model</th><th>Outcome</th><th>Tokens (in / out / thinking)</th><th>Est. cost</th></tr></thead>
            <tbody>
              {r.calls.map((c, i) => (
                <tr key={i}>
                  <td>{c.purpose}</td><td>{c.model_served || c.model_requested}</td><td>{c.outcome}{c.error ? `: ${c.error}` : ''}</td>
                  <td>{c.usage ? `${c.usage.input_tokens} / ${c.usage.output_tokens} / ${c.usage.thinking_tokens ?? 0}` : 'not reported'}</td>
                  <td title={c.cost_basis}>{money(c.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </details>
  );
}

function RevisionView({ generation, number, lead, ready, approved, onChanged, onFinished }) {
  const resource = useResource(`/ai/concepts/${generation}/${number}`);
  const [editing, setEditing] = useState(false);
  return (
    <Resource resource={resource} what="Loading revision">
      {(r) => {
        const mockup = ['mockups', 'render'].includes(r.manifest.stage);
        const outdated = ['stale', 'unavailable'].includes(r.check_status?.state);
        const pages = (r.request.evidence || []).map((e) => ({ evidence_id: e.evidence_id, url: e.url }));
        return (
          <div className="space-y-5">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-gray-500">
              <span className="text-sm font-semibold text-gray-800">Revision {r.revision}</span>
              <Badge value={STATUS[r.manifest.status]} label={STATUS_LABEL[r.manifest.status] || r.manifest.status} />
              <span>{r.manifest.stage === 'brief' ? (r.request.source === 'operator' ? 'Brief (written by you)' : 'Brief')
                : r.manifest.stage === 'email' ? 'Email text' : r.manifest.stage === 'render' ? 'Mockups rendered again' : 'Mockups'}</span>
              {r.provenance.provider === 'gemini-recorded' && <Badge value="draft" label="saved answers replayed" />}
              {r.checks?.correction?.manual_repair && <Badge value="failed" label="manual repair: hand-edited HTML/CSS, not model output" />}
              <span>{when(r.manifest.created_at)}</span>
            </div>
            {r.request.change_request && <Note>Requested change: {r.request.change_request}</Note>}
            {r.checks?.correction?.manual_repair && (
              <Note tone="warn" data-testid="manual-repair">This design was corrected by hand from revision {r.checks.correction.manual_repair.from_revision}
                {' '}by {r.checks.correction.manual_repair.operator}: {r.checks.correction.manual_repair.note} The diffs are kept in revision
                {' '}{r.checks.correction.manual_repair.recorded_in_revision || r.revision}. It is not a result of generation.</Note>
            )}
            {r.manifest.error && <Note tone={r.manifest.status === 'failed' ? 'danger' : 'warn'}>{r.manifest.error}</Note>}
            {r.email ? <EmailView email={r.email} /> : r.brief && (editing ? (
              <BriefEditor initial={r.brief} pages={pages} onCancel={() => setEditing(false)}
                onSave={async (brief, operator) => {
                  const saved = await api.post(`/ai/concepts/${r.generation_id}/${r.revision}/brief`, { brief, operator });
                  setEditing(false);
                  onFinished({ result: saved });
                }} />
            ) : (
              <details open={r.manifest.stage === 'brief'} className="space-y-2">
                <summary className="cursor-pointer text-sm font-semibold text-gray-700">Brief: {r.brief.product.name}</summary>
                <BriefView brief={r.brief} request={r.request} />
                {r.manifest.status !== 'cancelled' && <Button variant="ghost" onClick={() => setEditing(true)}>Edit the brief</Button>}
              </details>
            ))}
            {r.manifest.stage === 'brief' && ['complete'].includes(r.manifest.status) && (
              <Starter label="Generate mockups" disabled={!ready} onDone={onFinished} lines={5}
                note="Designs the desktop and mobile screens from this brief, renders and checks them (one request, plus at most one correction)."
                body={() => ({ stage: 'mockups', lead_id: lead, generation_id: r.generation_id, parent_revision: r.revision })} />
            )}
            {r.images?.includes('showcase') ? <HtmlPreview revision={r} /> : r.svgs.desktop && <Preview revision={r} />}
            {r.checks && (r.checks.renderer === 'html' ? <HtmlChecks checks={r.checks} design={r.design} status={r.check_status} /> : <LegacyChecks checks={r.checks} />)}
            {r.design && r.checks?.renderer !== 'layout' && (
              <div className="border-t border-gray-100 pt-4">
                <CardTitle>Render again</CardTitle>
                <Starter label="Render again (no request)" variant="outline" onDone={onFinished} lines={3}
                  note={outdated || r.manifest.status !== 'complete' ? 'Renders and checks the same design with the current renderer and rules; a new revision is created.' : 'Optional: renders the same design again (for example after a renderer update) as a new revision; this one stays as it is.'}
                  body={() => ({ stage: 'render', lead_id: lead, generation_id: r.generation_id, parent_revision: r.revision })} />
              </div>
            )}
            {['complete', 'needs_attention'].includes(r.manifest.status) && r.manifest.stage !== 'email' && (r.brief || r.design) && (
              <div className="grid gap-6 border-t border-gray-100 pt-4 lg:grid-cols-2">
                <div><CardTitle>{r.manifest.stage === 'brief' ? 'Change the brief' : 'Request changes'}</CardTitle>
                  <RequestChanges revision={r} lead={lead} ready={ready} onDone={onFinished} /></div>
                {r.manifest.status === 'complete' && mockup && (
                  <div className="space-y-6">
                    <div><CardTitle>Select for email</CardTitle><Selection revision={r} lead={lead} onChanged={() => { resource.reload(); onChanged(); }} /></div>
                    <div><CardTitle>Email text</CardTitle><EmailText revision={r} lead={lead} ready={ready} approved={approved} onDone={onFinished} /></div>
                  </div>
                )}
              </div>
            )}
            {r.manifest.status === 'complete' && r.manifest.stage === 'email' && (
              <div className="border-t border-gray-100 pt-4">
                <CardTitle>Use or change this text</CardTitle>
                <EmailText revision={r} lead={lead} ready={ready} approved={approved} onDone={onFinished} />
              </div>
            )}
            <Technical r={r} />
          </div>
        );
      }}
    </Resource>
  );
}

// How the optional AI-assisted mode describes this business (config/business.json "positioning" and "email_language",
// saved with the identity file's validation and backup). A new installation must fill it in before generating; an
// installation that already generated concepts keeps the built-in sentence until it sets its own.
function AiIdentity({ value, onSaved }) {
  const notify = useNotify();
  const [positioning, setPositioning] = useState(value.positioning || '');
  const [language, setLanguage] = useState(value.email_language || '');
  const [error, setError] = useState(null);
  useEffect(() => { setPositioning(value.positioning || ''); setLanguage(value.email_language || ''); }, [value.positioning, value.email_language]);
  const changed = positioning.trim() !== (value.positioning || '') || language.trim() !== (value.email_language || '');
  const save = async () => {
    setError(null);
    try {
      await api.post('/ai/identity', { positioning: positioning.trim(), email_language: language.trim(), expected_sha256: value.config_sha256 });
      notify({ message: 'Saved. New AI briefs, designs and drafts use it.' });
      onSaved();
    } catch (err) { setError(err); }
  };
  return (
    <Card data-testid="ai-identity">
      <CardTitle>Your business, as the AI describes it</CardTitle>
      <p className="mb-3 text-sm text-gray-600">This mode proposes a software or website concept to each business. The model is told “We are <i>your business name</i>, <i>this description</i>.” Example: “a small studio that builds online ordering and booking tools for local shops”.</p>
      {value.state === 'missing' && <Note tone="warn" className="mb-3">Not set yet: AI generation stays off until you describe your business here. Email-only campaigns do not need it.</Note>}
      {value.state === 'legacy' && <Note className="mb-3">Not set: this installation keeps the description its earlier concepts used (“{value.built_in}”). Write your own to replace it.</Note>}
      <div className="grid gap-3 md:grid-cols-[1fr_12rem]">
        <Field label="What your business does" help="Completes “We are …, …”: one line, no final full stop, 8–200 characters.">
          <Input value={positioning} maxLength={200} onChange={(e) => setPositioning(e.target.value)} />
        </Field>
        <Field label="Language of AI drafts" help={`Empty: ${value.default_language || 'English'}.`}>
          <Input value={language} maxLength={40} onChange={(e) => setLanguage(e.target.value)} />
        </Field>
      </div>
      <Button className="mt-3" variant="outline" disabled={!changed} onClick={save}>Save description</Button>
      <ErrorBox error={error} className="mt-2" />
    </Card>
  );
}

export default function AiConcepts() {
  const status = useResource('/ai/status');
  const leads = useResource('/leads');
  const [params, setParams] = useSearchParams();
  const lead = params.get('lead') || '';
  const concepts = useResource(lead ? `/ai/concepts?lead_id=${lead}` : null);
  const generation = params.get('concept') || '';
  const number = Number(params.get('rev') || 0);
  const job = params.get('job') || '';
  const select = (values) => setParams(Object.fromEntries(Object.entries({ lead, ...values }).filter(([, v]) => v)));
  const finished = (done) => {
    concepts.reload();
    status.reload();
    if (done?.result?.generation_id) select({ concept: done.result.generation_id, rev: String(done.result.revision) });
    else select({ concept: generation, rev: number ? String(number) : '' });
  };
  // A started run is kept in the address, so a refresh shows the same run instead of starting another one.
  const started = (id) => select({ concept: generation, rev: number ? String(number) : '', job: id });
  useEffect(() => { if (!lead && job) setParams({}); }, [lead, job, setParams]);
  const cap = status.data?.request_cap;
  const ready = !!status.data?.ready && !(cap && cap.limit != null && cap.used >= cap.limit);
  const html = status.data?.renderer?.mode === 'html';
  return (
    <Page title="Proposal mockups" subtitle="Software and website concepts: a brief from their website, desktop and mobile screens, previews at email size and the email draft.">
      <Note>Optional, for businesses that offer software or website work: each prospect gets a proposed software or website concept based on its own website. Email-only campaigns do not use this page.</Note>
      <Resource resource={status} what="Checking readiness">{(s) => <Readiness status={s} />}</Resource>
      {status.data?.identity && !status.data.identity.problem && <AiIdentity value={status.data.identity} onSaved={status.reload} />}
      <Card>
        <CardTitle>Business</CardTitle>
        <Resource resource={leads} what="Loading contacts">
          {({ leads: list }) => <ContactChoice leads={list} value={lead} onChange={(v) => setParams(v ? { lead: v } : {})} />}
        </Resource>
      </Card>
      {lead && job && (
        <Card>
          <CardTitle>In progress</CardTitle>
          <JobProgress id={job} lines={5} onDone={finished} />
        </Card>
      )}
      {lead && !job && <ActiveRun key={lead} lead={lead} onDone={finished} />}
      {lead && (
        <div className="grid gap-6 xl:grid-cols-[24rem_1fr]">
          <div className="space-y-6">
            <Card>
              <CardTitle>New proposal</CardTitle>
              <NewConcept key={lead} lead={lead} ready={ready} html={html} onDone={finished} onJob={started} job={job} />
            </Card>
            <Card>
              <CardTitle>Revisions for this business</CardTitle>
              {concepts.data && !concepts.data.concepts.length && <Empty>No proposal yet.</Empty>}
              <div className="space-y-3">
                {(concepts.data?.concepts || []).map((g) => (
                  <div key={g.generation_id} className="rounded-md border border-gray-200 p-2">
                    <div className="mb-1 text-xs text-gray-500">Started {when(g.created_at)}{g.approval && ` · selected for email: revision ${g.approval.revision}`}</div>
                    <div className="flex flex-wrap gap-1">
                      {g.revisions.map((rv) => (
                        <button key={rv.revision} type="button" onClick={() => select({ concept: g.generation_id, rev: String(rv.revision) })}
                          className={`rounded-full border px-2 py-0.5 text-xs ${g.generation_id === generation && rv.revision === number ? 'border-primary bg-primary/10' : 'border-gray-200 hover:bg-gray-50'}`}>
                          {rv.revision} · {STAGE[rv.stage] || rv.stage} {rv.manual_repair && <Badge value="failed" label="manual" />} {rv.check_state === 'stale' ? <Badge value="draft" label="checks out of date" /> : <Badge value={STATUS[rv.status]} label={STATUS_LABEL[rv.status] || rv.status} />}
                          {g.approval?.revision === rv.revision && ' ✓'}
                        </button>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
              <ErrorBox error={concepts.error} />
            </Card>
          </div>
          <Card>
            {generation && number ? (
              <RevisionView key={`${generation}:${number}`} generation={generation} number={number} lead={lead} ready={ready}
                approved={(concepts.data?.concepts || []).find((g) => g.generation_id === generation)?.approval?.revision}
                onChanged={concepts.reload} onFinished={finished} />
            ) : <p className="text-sm text-gray-500">Choose a revision, or start a new proposal.</p>}
          </Card>
        </div>
      )}
    </Page>
  );
}
