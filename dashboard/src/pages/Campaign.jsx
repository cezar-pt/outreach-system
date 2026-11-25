// One campaign: its email (edit, preview with the campaign's own contacts, save = the campaign-level approval of that
// text), its signature, Start / Pause / Resume, progress, recipients and outcomes. Preparation and sending run in the
// background (the existing automatic workflow); every send gate is checked again before each email.
import { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { api } from '../api';
import { useNotify } from '../context';
import { Badge, ErrorBox, Menu, MenuItem, Note, Page, Resource, plainMessage, useResource, when } from '../components/common';
import DeleteCampaign from '../components/DeleteCampaign';
import { OperatorPrompt, useOperator } from '../components/Operator';
import PreparationMode from '../components/PreparationMode';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, TextArea } from '../components/ui/Field';
import { Connection, STATUS_BADGE } from './CampaignList';

const blankVariant = () => ({ name: '', match: '', subject: '', body: '' });
const toForm = (t) => ({ subject: t?.subject || '', body: t?.body || '',
  variants: (t?.variants || []).map((v) => ({ name: v.name, match: (v.match || []).join(', '), subject: v.subject || '', body: v.body || '' })) });
const toBody = (form) => ({ subject: form.subject, body: form.body,
  variants: form.variants.map((v) => ({ name: v.name, match: v.match, ...(v.subject.trim() ? { subject: v.subject } : {}), ...(v.body.trim() ? { body: v.body } : {}) })) });
const clock = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : '—');

function Stats({ counts, waiting, attention }) {
  const items = [['total', 'Contacts'], ['preparing', 'Preparing'], ['ready', 'Ready'], ['sent', 'Sent'], ['skipped', 'Skipped / blocked']];
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-3" data-testid="campaign-counts">
        {items.map(([key, label]) => (
          <div key={key} className="min-w-[7rem] flex-1 rounded-md border border-gray-200 bg-white p-3">
            <div className={`text-2xl font-bold tabular-nums ${key === 'sent' ? 'text-green-700' : key === 'skipped' && counts[key] ? 'text-amber-700' : 'text-gray-900'}`}>{counts[key]}</div>
            <div className="text-xs text-gray-600">{label}</div>
          </div>
        ))}
      </div>
      {attention ? <Note tone="danger" data-testid="attention">{attention}</Note>
        : waiting && <div className="text-sm text-gray-700" data-testid="next-send">{waiting}</div>}
    </div>
  );
}

function Preview({ result }) {
  if (!result) return null;
  return (
    <div className="space-y-2" data-testid="email-preview">
      <div className="text-xs text-gray-600">
        Preview for {result.contacts} contact(s) of this campaign. Versions used: {Object.entries(result.variants).map(([k, v]) => `${k} ${v}`).join(', ') || '—'}.
        Nothing is saved or sent by a preview.
      </div>
      {(result.warnings || []).length > 0 && <Note tone="warn"><ul className="list-disc pl-5 text-xs">{result.warnings.map((w) => <li key={w}>{w}</li>)}</ul></Note>}
      {result.failing.length > 0 && (
        <Note tone="warn"><div className="font-medium">{result.failing.length} contact(s) lack a value this text needs</div>
          <div className="text-xs">Wrap such words in [[ … ]] or give an alternative, for example [[Hi {'{{first_name}}'},||Hello {'{{company}}'} team,]].</div>
          <ul className="list-disc pl-5 text-xs">{result.failing.slice(0, 10).map((x) => <li key={x.lead_id}>{x.company}: {[...x.missing.map((m) => `no ${m.replaceAll('_', ' ')}`), ...x.problems].join('; ')}</li>)}</ul></Note>
      )}
      {result.samples.map((x) => (
        <details key={x.lead_id} className="rounded-md border border-gray-200 bg-white p-2 text-xs" open={result.samples.indexOf(x) < 2}>
          <summary className="cursor-pointer"><span className="font-medium">{x.company}</span> · {x.email} · {x.variant} version</summary>
          <div className="mt-2"><span className="font-medium">Subject:</span> {x.subject}</div>
          <pre className="mt-1 whitespace-pre-wrap rounded bg-gray-50 p-2 font-sans">{x.plain_text}</pre>
        </details>
      ))}
    </div>
  );
}

function EmailEditor({ data, onSaved }) {
  const notify = useNotify();
  const operator = useOperator();
  const running = data.run_state === 'running';
  const source = data.email || data.starter;
  const [form, setForm] = useState(() => toForm(source));
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  const version = data.email?.version;
  useEffect(() => { setForm(toForm(data.email || data.starter)); }, [version]); // eslint-disable-line react-hooks/exhaustive-deps
  const path = `/mail-campaigns/${encodeURIComponent(data.campaign)}`;
  const setVariant = (i, key, value) => setForm({ ...form, variants: form.variants.map((v, n) => (n === i ? { ...v, [key]: value } : v)) });
  const runPreview = async () => {
    setError(null);
    try { setPreview(await api.post(`${path}/preview`, { template: toBody(form) })); } catch (err) { setError(err); setPreview(null); }
  };
  const save = async () => {
    setError(null);
    setSaving(true);
    try {
      const saved = await api.post(`${path}/email`, toBody(form));
      notify({ message: `Email saved (version ${saved.version}) and in use for this campaign.` });
      onSaved();
    } catch (err) {
      setError(err);
    } finally {
      setSaving(false);
    }
  };
  if (data.mode === 'ai_mockups') {
    return <Note>This campaign writes each email with the AI-assisted mode (Advanced, below). Its proposals are under Settings → Advanced tools → Proposal mockups.</Note>;
  }
  return (
    <div className="space-y-3" data-testid="email-editor">
      {!data.email && <Note>Start from this outline: replace the REPLACE paragraph with your own text (or paste your email), then preview and save.</Note>}
      {data.email && !data.email.active && <Note tone="warn">This text is saved (version {data.email.version}) but not in use yet. Preview it to see which contacts lack a value it needs, adjust it and save again.</Note>}
      {running && <Note>The campaign is running. Pause it to change the email; unsent prepared emails are then prepared again from the new text.</Note>}
      <Field label="Subject">
        <Input value={form.subject} maxLength={150} disabled={running} onChange={(e) => setForm({ ...form, subject: e.target.value })} />
      </Field>
      <Field label="Email text" help="Paste or write your text. The closing, signature, postal address and opt-out line are added automatically.">
        <TextArea value={form.body} rows={14} maxLength={6000} disabled={running} onChange={(e) => setForm({ ...form, body: e.target.value })} />
      </Field>
      <details className="rounded-md border border-gray-200 bg-white p-3 text-sm" open={form.variants.length > 0}>
        <summary className="cursor-pointer font-medium text-gray-700">Versions by industry ({form.variants.length})</summary>
        <div className="mt-3 space-y-3">
          {form.variants.map((v, i) => (
            <div key={i} className="space-y-2 rounded-md border border-gray-200 p-2">
              <div className="grid gap-2 md:grid-cols-3">
                <Field label="Name"><Input value={v.name} maxLength={40} disabled={running} onChange={(e) => setVariant(i, 'name', e.target.value)} /></Field>
                <Field label="Industry words" help="Comma-separated; the first matching version is used." className="md:col-span-2">
                  <Input value={v.match} disabled={running} onChange={(e) => setVariant(i, 'match', e.target.value)} />
                </Field>
              </div>
              <Field label="Subject (empty: the main subject)"><Input value={v.subject} maxLength={150} disabled={running} onChange={(e) => setVariant(i, 'subject', e.target.value)} /></Field>
              <Field label="Text (empty: the main text)"><TextArea value={v.body} rows={7} maxLength={6000} disabled={running} onChange={(e) => setVariant(i, 'body', e.target.value)} /></Field>
              {!running && <Button size="sm" variant="secondary" onClick={() => setForm({ ...form, variants: form.variants.filter((_, n) => n !== i) })}>Remove this version</Button>}
            </div>
          ))}
          {!running && <Button size="sm" variant="outline" onClick={() => setForm({ ...form, variants: [...form.variants, blankVariant()] })}>Add a version for an industry</Button>}
        </div>
      </details>
      <details className="text-xs" data-testid="template-syntax">
        <summary className="cursor-pointer font-medium text-gray-700">Personal fields and fallbacks</summary>
        <ul className="mt-2 space-y-0.5 text-gray-600">
          {Object.entries(data.syntax.variables).map(([k, v]) => <li key={k}><code>{`{{${k}}}`}</code>: {v}</li>)}
          <li><code>{'[[ … ]]'}</code>: {data.syntax.segments.optional}.</li>
          <li><code>{'[[ first || second ]]'}</code>: {data.syntax.segments.alternatives}; for example <code>{'[[Hi {{first_name}},||Hello {{company}} team,]]'}</code>.</li>
          <li>Plain text only: no prices, links to attachments or HTML.</li>
        </ul>
      </details>
      <OperatorPrompt />
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" onClick={runPreview}>Preview with this campaign’s contacts</Button>
        {!running && <Button disabled={saving || !operator} onClick={save}>{saving ? 'Saving…' : 'Save email'}</Button>}
      </div>
      <ErrorBox error={error} />
      <Preview result={preview} />
    </div>
  );
}

function Signature({ signature }) {
  if (!signature) return <Note tone="warn">No signature yet. <Link to="/signature">Set it up on the Signature page</Link>.</Note>;
  if (signature.problem) return <Note tone="danger">{signature.problem} <Link to="/signature">Open Signature</Link></Note>;
  return (
    <div className="space-y-2 text-sm" data-testid="signature-summary">
      <pre className="whitespace-pre-wrap rounded bg-gray-50 p-2 font-sans text-xs">{signature.preview}</pre>
      {/* Sized as in the email itself: the full width, at most 480 px. */}
      {signature.banner && <img src={`/api/signatures/${encodeURIComponent(signature.banner)}`} alt="Signature banner" data-testid="campaign-banner" className="h-auto rounded border border-gray-100" style={{ width: '100%', maxWidth: 480 }} />}
      <div className="text-xs text-gray-500">Shown below each email (the HTML version shows the banner). <Link to="/signature">Change the signature</Link></div>
    </div>
  );
}

function Recipients({ campaign }) {
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState('');
  // Loaded only while the list is open, so the page itself stays light.
  const list = useResource(open ? `/mail-campaigns/${encodeURIComponent(campaign)}/recipients` : null, { interval: 10000 });
  const rows = (list.data?.recipients || []).filter((r) => !filter || `${r.company} ${r.email} ${r.label}`.toLowerCase().includes(filter.toLowerCase()));
  return (
    <details className="rounded-xl border border-gray-200 bg-white p-4" onToggle={(e) => setOpen(e.currentTarget.open)} data-testid="recipients">
      <summary className="cursor-pointer font-semibold">Recipients and outcomes</summary>
      {open && (
        <div className="mt-3 space-y-2">
          <Input className="h-8 w-64" placeholder="Filter by name, email or outcome" value={filter} onChange={(e) => setFilter(e.target.value)} />
          {!list.data && !list.error && <div className="text-sm text-gray-500">Loading…</div>}
          <ErrorBox error={list.error} />
          <div className="max-h-[32rem] overflow-y-auto">
            <table className="w-full text-sm">
              <thead className="sticky top-0 bg-white text-left text-xs text-gray-500"><tr><th className="p-2">Business</th><th className="p-2">Outcome</th><th className="p-2">Details</th></tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.lead_id} className="border-t border-gray-100 align-top">
                    <td className="p-2">{r.company}<div className="text-xs text-gray-500">{r.email}</div></td>
                    <td className="whitespace-nowrap p-2 text-xs">{r.label}</td>
                    <td className="p-2 text-xs text-gray-600">{plainMessage(r.reason)}{r.outbox_id && <> <Link to={`/outbox/${r.outbox_id}`}>view email</Link></>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </details>
  );
}

function Activity({ data, onChanged }) {
  const [error, setError] = useState(null);
  const notify = useNotify();
  const retry = async () => {
    setError(null);
    try {
      const result = await api.post(`/automation/${encodeURIComponent(data.campaign)}/requeue`, { execute: true });
      notify({ message: `${result.requeued.length} contact(s) will be prepared again; ${result.not_requeued.length} stay skipped.` });
      onChanged();
    } catch (err) { setError(err); }
  };
  return (
    <div className="grid gap-6 xl:grid-cols-2">
      <Card>
        <CardTitle>Recent sends</CardTitle>
        {data.recent_sends.length === 0 ? <p className="text-sm text-gray-500">Nothing sent yet.</p> : (
          <ul className="space-y-1 text-sm" data-testid="recent-sends">
            {data.recent_sends.map((x) => (
              <li key={`${x.at}-${x.email}`} className="flex justify-between gap-3">
                <span className="min-w-0 truncate">{x.company} <span className="text-xs text-gray-500">{x.email}</span></span>
                <span className="whitespace-nowrap text-xs text-gray-500">{x.state === 'accepted' ? 'sent' : x.state} {clock(x.at)}</span>
              </li>
            ))}
          </ul>
        )}
        <p className="mt-2 text-xs text-gray-400">“Sent” means Gmail accepted the email; it does not prove inbox delivery.</p>
      </Card>
      <Card>
        <CardTitle>Skipped and problems</CardTitle>
        {data.skipped.length === 0 && data.problems.length === 0 && <p className="text-sm text-gray-500">None.</p>}
        {data.skipped.length > 0 && (
          <ul className="space-y-1 text-xs text-gray-700">{data.skipped.map((x) => <li key={x.reason}><span className="font-medium">{x.count}×</span> {plainMessage(x.reason)}</li>)}</ul>
        )}
        {data.recoverable > 0 && data.run_state !== 'running' && (
          <div className="mt-2"><Button size="sm" variant="outline" onClick={retry}>Try the {data.recoverable} contact(s) without template data again</Button></div>
        )}
        {data.problems.length > 0 && (
          <details className="mt-3 text-xs"><summary className="cursor-pointer font-medium text-gray-700">Recent warnings ({data.problems.length})</summary>
            <ul className="mt-1 space-y-1">{data.problems.map((p) => <li key={`${p.at}-${p.text}`} className={p.level === 'error' ? 'text-red-700' : 'text-amber-800'}>{when(p.at)} · {plainMessage(p.text)}</li>)}</ul>
          </details>
        )}
        <ErrorBox error={error} className="mt-2" />
      </Card>
    </div>
  );
}

function Deleting({ data, onChanged }) {
  const navigate = useNavigate();
  const [error, setError] = useState(null);
  const keep = async () => {
    try { await api.post(`/mail-campaigns/${encodeURIComponent(data.campaign)}/keep`, {}); onChanged(); } catch (err) { setError(err); }
  };
  const d = data.deleting;
  return (
    <Page title={data.campaign}>
      <Note tone={d.state === 'deleted' ? 'ok' : 'warn'}>
        {d.state === 'deleted' ? `Deleted ${when(d.finished_at)}.` : d.reason || 'This campaign is being deleted; it stays paused meanwhile.'}
      </Note>
      {d.state !== 'deleted' && <Button variant="outline" onClick={keep}>Keep the campaign (cancel the deletion)</Button>}
      <ErrorBox error={error} />
      <Button variant="secondary" onClick={() => navigate('/campaigns')}>Back to campaigns</Button>
    </Page>
  );
}

// The campaign's own send interval (policy limit min_interval_seconds, 10 s or more), saved as a new settings version
// through the existing activation (the campaign must be paused). The mailbox pacing under Settings is shared by every
// campaign: when it is slower, it decides the real spacing, and the card says so.
function SendingPace({ data, onSaved }) {
  const notify = useNotify();
  const operator = useOperator();
  const pacing = useResource('/mailer/pacing');
  const current = data.policy?.limits?.min_interval_seconds;
  const [value, setValue] = useState(current ?? '');
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  useEffect(() => { setValue(current ?? ''); }, [current]);
  if (!data.policy) {
    return <p className="text-sm text-gray-600" data-testid="sending-pace">Save the email first. A new campaign sends at most one email every 60 seconds, or uses the interval of your most recent campaign; you can change it here.</p>;
  }
  const running = data.run_state === 'running';
  const limits = pacing.data?.limits;
  const mailbox = limits?.window_limit ? Math.ceil(limits.window_seconds / limits.window_limit) : null;
  const seconds = Number(value);
  const valid = Number.isInteger(seconds) && seconds >= 10 && seconds <= 86400;
  const effective = mailbox ? Math.max(current, mailbox) : current;
  const save = async () => {
    setError(null);
    setSaving(true);
    try {
      await api.post(`/automation/${encodeURIComponent(data.campaign)}/activate`, {
        mode: data.mode, confirm_campaign: data.campaign, limits: { min_interval_seconds: seconds },
        ...(data.mode === 'template_email' && data.advanced?.template?.version ? { template_version: data.advanced.template.version } : {}) });
      notify({ message: `This campaign now waits at least ${seconds} s between its emails.` });
      onSaved();
    } catch (err) { setError(err); } finally { setSaving(false); }
  };
  return (
    <div className="space-y-3 text-sm" data-testid="sending-pace">
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Seconds between this campaign’s emails" help="At least 10 seconds. New campaigns start at 60 seconds, or with the value of your most recent campaign.">
          <Input type="number" min={10} max={86400} className="w-40" value={value} disabled={running || saving} onChange={(e) => setValue(e.target.value)} />
        </Field>
        {!running && <Button variant="outline" disabled={!valid || saving || !operator || seconds === current} onClick={save}>{saving ? 'Saving…' : 'Save interval'}</Button>}
      </div>
      {running && <p className="text-xs text-gray-500">Pause the campaign to change its interval.</p>}
      <p className="text-gray-700" data-testid="effective-interval">
        {mailbox == null ? `This campaign waits at least ${current} s between its emails.`
          : mailbox > current ? `In practice one email every ${effective} s: the mailbox pacing under Settings (${limits.window_limit} per ${limits.window_seconds} s, shared by every campaign) is slower than this campaign’s ${current} s and decides the spacing.`
            : `In practice one email every ${current} s (the mailbox pacing under Settings allows one every ${mailbox} s).`}
        {' '}{data.policy.limits.daily_sends === 0 ? 'No campaign daily cap.' : `At most ${data.policy.limits.daily_sends} per 24 hours for this campaign.`}
        {' '}Gmail’s own limits and a Gmail backoff can add waits; those are shown above when they happen.
      </p>
      <ErrorBox error={error} />
    </div>
  );
}

export default function Campaign() {
  const { name } = useParams();
  const navigate = useNavigate();
  const notify = useNotify();
  const operator = useOperator();
  const resource = useResource(`/mail-campaigns/${encodeURIComponent(name)}`, { interval: 5000 });
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const act = async (action, body = {}) => {
    setError(null);
    setBusy(true);
    try {
      await api.post(`/automation/${encodeURIComponent(name)}/${action}`, body);
      resource.reload();
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };
  const check = async () => {
    try {
      await api.post(`/mail-campaigns/${encodeURIComponent(name)}/check-sends`, {});
      notify({ message: 'Checking against Gmail’s Sent folder; nothing is resent.' });
    } catch (err) { setError(err); }
  };
  const checkMailbox = async () => {
    setError(null);
    try {
      await api.post(`/mail-campaigns/${encodeURIComponent(name)}/check-mailbox`, {});
      notify({ message: 'Gmail is checked again now; the campaign continues where it stopped.' });
      resource.reload();
    } catch (err) { setError(err); }
  };
  return (
    <Resource resource={resource} what="Loading the campaign">
      {(data) => data.deleting ? <Deleting data={data} onChanged={resource.reload} /> : (
        <Page title={data.campaign}
          subtitle={<span className="flex flex-wrap items-center gap-2"><Badge value={STATUS_BADGE[data.status]} label={data.status_label} />
            {data.source && <span>from {data.source.filename}, {when(data.source.created_at)}</span>}</span>}
          actions={<>
            {data.has_policy && data.run_state !== 'running' && (
              <Button disabled={busy || !operator} onClick={() => act('start')}>{data.started ? 'Resume' : 'Start'}</Button>
            )}
            {data.run_state === 'running' && <Button variant="destructive" disabled={busy || !operator} onClick={() => act('pause')}>Pause</Button>}
            <Menu label="More">
              <MenuItem onClick={() => document.getElementById('advanced')?.setAttribute('open', '')}>Advanced settings</MenuItem>
              <MenuItem danger onClick={() => setDeleting(true)}>Delete campaign…</MenuItem>
            </Menu>
          </>}>
          <OperatorPrompt />
          <Connection data={data.connection} />
          {data.mailbox?.paused && (
            <Note tone="warn" data-testid="mailbox-paused">
              <div className="font-medium">Sending is paused for the whole mailbox</div>
              <ul className="list-disc pl-5 text-xs">{(data.mailbox.blockers || []).map((b) => <li key={b}>{plainMessage(b)}</li>)}</ul>
              <Button className="mt-2" size="sm" disabled={busy || !operator || !data.has_policy} onClick={() => act('start', { resume_mailer: true })}>Resume sending and start</Button>
            </Note>
          )}
          {data.counts.uncertain > 0 && (
            <Note tone="warn">A send outcome is uncertain. It is settled from Gmail’s Sent folder before anything else is sent, never resent blindly.
              <Button className="ml-2" size="sm" variant="outline" onClick={check}>Check now</Button></Note>
          )}
          {data.attention_kind === 'mailbox' && (
            <Note tone="danger" data-testid="mailbox-attention">
              <div className="font-medium">The Gmail check needs your attention</div>
              <div className="text-sm">{plainMessage(data.attention)}</div>
              <Button className="mt-2" size="sm" disabled={!operator} onClick={checkMailbox}>Check Gmail again</Button>
            </Note>
          )}
          <ErrorBox error={error} />
          <Stats counts={data.counts} waiting={data.waiting} attention={data.attention_kind === 'mailbox' ? null : data.attention} />
          <div className="grid gap-6 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <Card><CardTitle>Email</CardTitle><EmailEditor data={data} onSaved={resource.reload} /></Card>
            <Card><CardTitle>Signature</CardTitle><Signature signature={data.signature} /></Card>
          </div>
          <Card><CardTitle>Sending pace</CardTitle><SendingPace data={data} onSaved={resource.reload} /></Card>
          <Activity data={data} onChanged={resource.reload} />
          <Recipients campaign={data.campaign} />
          {data.advanced && (
            <details id="advanced" className="rounded-xl border border-gray-200 bg-white p-4 text-sm">
              <summary className="cursor-pointer font-semibold">Advanced</summary>
              <div className="mt-3 space-y-3">
                <div className="text-xs text-gray-600">
                  Signature file {data.policy.sender} · {data.policy.limits.min_interval_seconds} s between this campaign’s sends ·{' '}
                  {data.policy.limits.daily_sends === 0 ? 'no campaign daily cap' : `at most ${data.policy.limits.daily_sends} per 24 hours`} ·
                  mailbox pacing and Gmail’s own limits always apply · settings version {data.policy.version} by {data.policy.enabled_by}
                </div>
                <PreparationMode item={data.advanced} modes={{ template_email: 'Template email only', ai_mockups: 'AI-assisted email and mockups' }} onChanged={resource.reload} />
              </div>
            </details>
          )}
          {deleting && <DeleteCampaign campaign={data.campaign} onClose={() => setDeleting(false)} onDeleted={() => navigate('/campaigns')} />}
        </Page>
      )}
    </Resource>
  );
}
