import { useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { api, requestKey } from '../api';
import { Badge, Choose, Empty, ErrorBox, JobProgress, Note, Page, Resource, Short, useResource, when } from '../components/common';
import { ContactChoice, SourceFields, emptySource, sourceProblems, sourceValues } from '../components/EvidencePicker';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';

const svgUrl = (svg) => 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);

const VISUAL = { eyebrow: 'PROPOSED ENQUIRY', intro: 'Explore the options, then share what you need.',
  options_title: 'Choose an area of interest', details_title: 'Your enquiry', action: 'Review enquiry',
  sample_fields: [{ label: 'Request', value: 'Example project' }, { label: 'Timing', value: 'Example planning stage' }] };

function ScreenText({ visual, setVisual }) {
  const set = (key, value) => setVisual({ ...visual, [key]: value });
  return (
    <div className="grid gap-3 md:grid-cols-2">
      {[['eyebrow', 'Small heading', 48], ['intro', 'Introduction', 200], ['options_title', 'Options heading', 64],
        ['details_title', 'Details heading', 64], ['action', 'Button text', 40]].map(([key, label, max]) => (
        <Field key={key} label={label}><Input value={visual[key]} maxLength={max} onChange={(e) => set(key, e.target.value)} /></Field>
      ))}
      <Field label="Example fields (synthetic)" className="md:col-span-2" help="One to four label/value pairs; clearly example data.">
        <div className="space-y-2">
          {visual.sample_fields.map((f, i) => (
            <div key={i} className="grid grid-cols-[1fr_1fr_auto] gap-2">
              <Input value={f.label} maxLength={32} onChange={(e) => set('sample_fields', visual.sample_fields.map((x, j) => (j === i ? { ...x, label: e.target.value } : x)))} />
              <Input value={f.value} maxLength={64} onChange={(e) => set('sample_fields', visual.sample_fields.map((x, j) => (j === i ? { ...x, value: e.target.value } : x)))} />
              <Button type="button" variant="ghost" size="sm" disabled={visual.sample_fields.length < 2}
                onClick={() => set('sample_fields', visual.sample_fields.filter((_, j) => j !== i))}>Remove</Button>
            </div>
          ))}
          {visual.sample_fields.length < 4 && (
            <Button type="button" variant="outline" size="sm" onClick={() => set('sample_fields', [...visual.sample_fields, { label: '', value: '' }])}>Add field</Button>
          )}
        </div>
      </Field>
    </div>
  );
}

function Generate({ leads, onDone }) {
  const [lead, setLead] = useState('');
  const [source, setSource] = useState(emptySource);
  const [custom, setCustom] = useState(false);
  const [visual, setVisual] = useState(VISUAL);
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const problems = lead ? sourceProblems(source) : ['Choose a contact.'];
  const submit = async () => {
    setError(null);
    try {
      const started = await api.post('/concepts', { values: { lead_id: lead, ...sourceValues(source), ...(custom ? { visual } : {}) }, idempotency_key: key });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Legacy template concept (no AI)</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        Builds a desktop and a mobile enquiry screen plus a draft email from the quotations you cite, with the business
        colours and subject template from Settings. It is a fixed template filled with your text: no AI is used.
      </p>
      <div className="space-y-4">
        <Field label="Contact"><ContactChoice leads={leads} value={lead} onChange={(v) => { setLead(v); setSource(emptySource()); }} /></Field>
        <SourceFields leadId={lead} source={source} setSource={setSource} />
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="rounded" checked={custom} onChange={(e) => setCustom(e.target.checked)} />
          Customise the screen text (template variant 2)
        </label>
        {custom && <ScreenText visual={visual} setVisual={setVisual} />}
        {lead && problems.length > 0 && <ul className="list-disc pl-5 text-xs text-amber-800">{problems.map((p) => <li key={p}>{p}</li>)}</ul>}
        <ErrorBox error={error} />
        <Button disabled={problems.length > 0 || !!job} onClick={submit}>Generate concept</Button>
        {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); onDone(); }} />}
        {job && <Button variant="ghost" size="sm" onClick={() => setJob(null)}>Generate another</Button>}
      </div>
    </Card>
  );
}

export function MockupLibrary({ resource }) {
  const [error, setError] = useState(null);
  const [added, setAdded] = useState(null);
  const upload = async (file) => {
    setError(null);
    try {
      const stored = await api.upload(`/mockups?filename=${encodeURIComponent(file.name)}`, file, 'image/svg+xml');
      setAdded(stored);
      resource.reload();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Mockup pictures you drew</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        Upload SVG files (desktop and a narrower mobile view, or one phone-width picture). Only rectangles and text are
        allowed, colours as #rrggbb, Arial, and the picture must say it shows demo data. Files are stored under a new name
        and never replaced. Attach them when you compose an email.
      </p>
      <FileUploadArea accept=".svg,image/svg+xml" onFile={upload}>Choose or drop an SVG mockup</FileUploadArea>
      <ErrorBox error={error} className="mt-3" />
      {added && <Note tone="ok" className="mt-3">Stored as {added.name} ({added.width}×{added.height}){added.created ? '' : ', identical to an existing file'}.</Note>}
      <Resource resource={resource} what="Loading mockups">
        {({ mockups }) => (
          <div className="mt-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
            {!mockups.length && <Empty>No mockup uploaded yet.</Empty>}
            {mockups.map((m) => (
              <div key={m.name} className="rounded-md border border-gray-200 p-2">
                {m.valid ? <img src={`/api/mockups/${encodeURIComponent(m.name)}`} alt={`Mockup ${m.name}`} className="h-32 w-full object-contain" />
                  : <p className="text-xs text-red-700">{m.problem}</p>}
                <div className="mt-1 break-all text-xs text-gray-600">{m.name}</div>
                {m.valid && <div className="text-xs text-gray-400">{m.width}×{m.height} px</div>}
              </div>
            ))}
          </div>
        )}
      </Resource>
    </Card>
  );
}

function PackageView({ id, fonts, onDone }) {
  const resource = useResource(`/packages/${id}`);
  const [view, setView] = useState('desktop');
  const [font, setFont] = useState('');
  const [scale, setScale] = useState(1);
  const [error, setError] = useState(null);
  const [job, setJob] = useState(null);
  const [key, setKey] = useState(requestKey);
  const render = async () => {
    setError(null);
    try {
      const started = await api.post(`/packages/${id}/pictures`, { font, scale: Number(scale), idempotency_key: key });
      setJob(started.id);
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Resource resource={resource} what="Loading package">
      {(p) => {
        const views = Object.keys(p.mockups);
        const shown = p.mockups[view] ? view : views[0];
        return (
          <div className="space-y-4">
            <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-gray-500">
              <span>{p.generated_by}</span><span>Template {p.template}</span><span>State {p.state}</span>
              <span>Package <Short value={p.package_id} /></span>
            </div>
            <div className="grid gap-4 lg:grid-cols-2">
              <div>
                <div className="mb-2 flex gap-2">
                  {views.map((v) => (
                    <Button key={v} size="sm" variant={v === shown ? 'default' : 'outline'} onClick={() => setView(v)}>{v}</Button>
                  ))}
                </div>
                {shown ? (
                  <div className={`mx-auto rounded-md border border-gray-200 bg-gray-50 p-2 ${shown === 'desktop' ? 'max-w-full' : 'max-w-xs'}`}>
                    <img src={svgUrl(p.mockups[shown])} alt={`${shown} mockup (demo data)`} className="w-full" />
                  </div>
                ) : <Empty>This package has no mockup.</Empty>}
              </div>
              <div>
                <div className="text-xs font-semibold uppercase text-gray-500">Subject</div>
                <p className="mb-2 text-sm">{p.subject || '—'}</p>
                <div className="text-xs font-semibold uppercase text-gray-500">Email text (before the footer)</div>
                <pre className="exact max-h-72">{p.body_text || '—'}</pre>
              </div>
            </div>
            {views.length > 0 && (
              <div className="space-y-3 border-t border-gray-100 pt-4">
                <div className="text-sm font-medium">Pictures for the email</div>
                <p className="text-xs text-gray-500">
                  Emails carry PNG pictures rendered offline from these SVGs. Render once, then choose the bundle when you
                  preview the email.
                </p>
                <div className="grid gap-3 sm:grid-cols-[1fr_8rem_auto]">
                  <Field label="Font">
                    <Choose value={font} onChange={setFont} placeholder={fonts.length ? 'Choose…' : 'No usable font found'}
                      options={fonts.map((f) => ({ value: f.id, label: f.family }))} />
                  </Field>
                  <Field label="Scale">
                    <Choose value={String(scale)} onChange={(v) => setScale(Number(v) || 1)} placeholder="1"
                      options={[{ value: '1', label: '1×' }, { value: '2', label: '2× (single phone picture)' }]} />
                  </Field>
                  <div className="flex items-end"><Button disabled={!font || !!job} onClick={render}>Render pictures</Button></div>
                </div>
                <ErrorBox error={error} />
                {job && <JobProgress id={job} onDone={() => { setKey(requestKey()); setJob(null); resource.reload(); onDone?.(); }} />}
                {p.bundles.map((b) => (
                  <div key={b.bundle_id} className="rounded-md border border-gray-200 p-3">
                    <div className="mb-2 text-xs text-gray-500">Bundle <Short value={b.bundle_id} /> · {b.font_family} · scale {b.scale} · {when(b.created_at)}</div>
                    <div className="flex flex-wrap gap-3">
                      {b.assets.map((a) => (
                        <img key={a.filename} src={`/api/bundles/${b.bundle_id}/${a.filename}`} alt={a.alt}
                          className="max-h-48 rounded border border-gray-100" />
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
            {p.review_html && (
              <details>
                <summary className="cursor-pointer text-sm text-primary">Package review page</summary>
                <iframe title="Package review" sandbox="" srcDoc={p.review_html} className="mt-2 h-96 w-full rounded-md border border-gray-200 bg-white" />
              </details>
            )}
          </div>
        );
      }}
    </Resource>
  );
}

export default function Concepts() {
  const leads = useResource('/leads');
  const packages = useResource('/packages');
  const mockups = useResource('/mockups');
  const bundles = useResource('/bundles');
  const [params, setParams] = useSearchParams();
  const selected = params.get('package') || '';
  return (
    <Page title="Concepts & mockups" subtitle="Legacy template concepts, your own SVG mockups and the email pictures of every package.">
      <Note>
        This page holds the legacy template concepts (a fixed layout filled with your cited quotations, no AI) and the SVG
        mockups you draw yourself. Business-specific generated briefs and mockups are on the <Link to="/ai-concepts">Proposal
        mockups</Link> page. Nothing is sent from either page.
      </Note>
      <div className="grid gap-6 xl:grid-cols-2">
        <Resource resource={leads} what="Loading contacts">
          {({ leads: list }) => <Generate leads={list} onDone={packages.reload} />}
        </Resource>
        <MockupLibrary resource={mockups} />
      </div>
      <Card>
        <CardTitle>Review a package</CardTitle>
        <Resource resource={packages} what="Loading packages">
          {({ packages: list }) => (
            <div className="space-y-4">
              <Choose value={selected} onChange={(v) => setParams(v ? { package: v } : {})}
                options={list.map((p) => ({ value: p.package_id, label: `${p.company} · ${p.template} · ${when(p.created_at)}${p.superseded_by.length ? ' (superseded)' : ''}${p.state === 'failed' || p.state === 'incomplete' ? ` (${p.state})` : ''}` }))} />
              {selected && <PackageView key={selected} id={selected} fonts={bundles.data?.fonts || []} onDone={bundles.reload} />}
              {list.length > 0 && !selected && (
                <div className="flex flex-wrap gap-2 text-xs">
                  {list.slice(0, 8).map((p) => (
                    <button key={p.package_id} type="button" className="rounded-full border border-gray-200 px-3 py-1 hover:bg-gray-50"
                      onClick={() => setParams({ package: p.package_id })}>
                      {p.company} <Badge value={p.state} /> {p.mockups.length > 0 && '· mockups'}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}
        </Resource>
      </Card>
    </Page>
  );
}
