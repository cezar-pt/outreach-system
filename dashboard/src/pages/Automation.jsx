// Automatic campaigns: one policy per campaign authorizes the whole chain (evidence, brief, mockups, email, pictures,
// authorization, paced sending, mailbox reading) without per-item approval. Every send gate still applies; decisions
// are recorded under the policy's name, never as a person's review. This page configures, starts, pauses and shows
// progress; the server's scheduler does the work.
import { useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, requestKey } from '../api';
import { useConfirm } from '../context';
import { Badge, Dot, ErrorBox, Note, Page, Resource, Stat, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, Select, TextArea } from '../components/ui/Field';

const STATUS_LABEL = { pending: 'waiting', active: 'working', ready: 'ready to send', sent: 'sent', skipped: 'skipped',
  failed: 'failed', stopped: 'stopped', uncertain: 'send outcome uncertain' };
const STATUS_BADGE = { pending: 'draft', active: 'running', ready: 'ready', sent: 'accepted', skipped: 'held',
  failed: 'failed', stopped: 'held', uncertain: 'unknown' };
const STAGE_LABEL = { check: 'checks', evidence: 'website evidence', brief: 'brief', mockups: 'mockups',
  select: 'selection', email: 'email text', package: 'email package', raster: 'pictures', batch: 'message',
  authorize: 'authorization', send: 'send', sent: 'sent' };
const LIMIT_LABEL = {
  max_design_runs: ['Design runs per contact', 'Each run is a design and at most one automatic correction.'],
  max_text_runs: ['Brief / email runs per contact', 'A contact is skipped when these runs fail.'],
  daily_sends: ['Sends per 24 hours', 'This campaign’s limit; the mailbox daily limit (all campaigns) also applies.'],
  min_interval_seconds: ['Seconds between sends', 'Send spacing: how long after this campaign’s previous submission the next may go. Only outbound sends wait for it, never research or mockups; the mailbox pacing and Gmail’s own limits also apply.'],
  poll_interval_seconds: ['Seconds between mailbox reads', 'Mailbox polling: how often replies, opt-outs and bounces are checked (one read serves every campaign on this mailbox). It never delays preparation or sending.'],
  authorization_days: ['Authorization valid (days)', 'An unsent message is authorized again automatically after this.'],
  monitor_days: ['Reply monitoring (days)', 'How long the mailbox is still read after the last send.'],
  preparation_slots: ['Contacts prepared at once', 'Research, briefs, mockups and emails continue while finished emails wait; one AI request and one website capture run at a time.'],
};
const when2 = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : '—');

function MailboxPacing({ pacing, onChanged }) {
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState(null);
  const [form, setForm] = useState({ operator: '', reason: '' });
  const [error, setError] = useState(null);
  const confirm = useConfirm();
  if (!pacing || pacing.error) return <li className="flex gap-2"><Dot state="attention" /><span className="w-36 shrink-0 font-medium">Mailbox pacing</span><span className="text-gray-600">{pacing?.error || 'unknown'}</span></li>;
  const limits = values || pacing.limits;
  const labels = { daily_limit: 'Sends per 24 hours (mailbox)', window_limit: 'Sends per pacing window', window_seconds: 'Pacing window (seconds)', poll_max_age_seconds: 'Mailbox read fresh for (seconds)' };
  const save = async () => {
    const ok = await confirm({ title: 'Change the mailbox pacing for every campaign?', message: 'Approvals of messages that are not sent yet are renewed (automatic campaigns authorize them again under their policy). Nothing is sent by this change, and Gmail’s own limits still apply.', confirmLabel: 'Change' });
    if (!ok) return;
    setError(null);
    try {
      await api.post('/mailer/pacing', { confirm: true, values: Object.fromEntries(Object.entries(limits).map(([k, v]) => [k, Number(v)])), ...form });
      setOpen(false); setValues(null); onChanged();
    } catch (err) { setError(err); }
  };
  const backoff = pacing.backoff_until && pacing.backoff_until * 1000 > Date.now();
  return (
    <li className="space-y-2" data-testid="mailbox-pacing">
      <div className="flex flex-wrap items-start gap-2">
        <Dot state={backoff || pacing.paused ? 'attention' : 'ok'} /><span className="w-36 shrink-0 font-medium">Mailbox pacing</span>
        <span className="min-w-0 flex-1 text-gray-600">
          All campaigns on this mailbox: at most {pacing.limits.window_limit} send(s) per {pacing.limits.window_seconds} s (closest spacing {pacing.spacing_seconds} s) and {pacing.limits.daily_limit} per 24 hours; {pacing.sent_last_24h} sent in the last 24 hours.
          {pacing.next_allowed_at ? ` Next send allowed by the mailbox at ${when2(pacing.next_allowed_at)}.` : ''}
          {backoff ? ` Gmail backoff until ${when2(pacing.backoff_until)}: ${pacing.backoff_reason}.` : ''}
        </span>
        <Button size="sm" variant="outline" onClick={() => setOpen(!open)}>{open ? 'Close' : 'Change'}</Button>
      </div>
      {open && (
        <div className="space-y-2 rounded-md border border-gray-200 p-3">
          <div className="grid gap-3 md:grid-cols-4">
            {Object.keys(labels).map((k) => (
              <Field key={k} label={labels[k]} help={`${pacing.help?.[k] || ''} (${pacing.bounds[k].min}–${pacing.bounds[k].max})`}>
                <Input type="number" min={pacing.bounds[k].min} max={pacing.bounds[k].max} value={limits[k]} onChange={(e) => setValues({ ...limits, [k]: e.target.value })} />
              </Field>
            ))}
          </div>
          <div className="grid gap-3 md:grid-cols-2">
            <Field label="Your name"><Input value={form.operator} maxLength={120} onChange={(e) => setForm({ ...form, operator: e.target.value })} /></Field>
            <Field label="Reason"><Input value={form.reason} maxLength={1000} onChange={(e) => setForm({ ...form, reason: e.target.value })} /></Field>
          </div>
          <ErrorBox error={error} />
          <Button size="sm" disabled={!form.operator.trim() || !form.reason.trim()} onClick={save}>Save mailbox pacing</Button>
        </div>
      )}
    </li>
  );
}

function GmailAccess({ access, ready, reason, onChanged }) {
  const [error, setError] = useState(null);
  const confirm = useConfirm();
  const call = async (path, body) => {
    setError(null);
    try {
      await api.post(path, { confirm: true, idempotency_key: requestKey(), ...body });
      onChanged();
    } catch (err) { setError(err); }
  };
  const connect = () => call('/setup/signin', { offline: true });
  const disconnect = async () => {
    if (await confirm({ title: 'Disconnect persistent Gmail access?', message: 'The stored refresh credential is removed from this computer. Automatic sending and reply reading stop until you connect again.', confirmLabel: 'Disconnect', destructive: true })) {
      call('/gmail/access/disconnect', {});
    }
  };
  const persistent = access?.persistent;
  const state = !persistent ? (ready ? 'attention' : 'blocked') : access.state === 'ok' ? 'ok' : access.state === 'retrying' ? 'attention' : 'blocked';
  const text = !persistent
    ? (ready ? 'Short-lived sign-in (about one hour; not renewed). Connect persistent access for unattended campaigns.' : reason || 'Not signed in.')
    : access.state === 'reconnect_required' ? `Reconnect required: ${access.reason || 'the grant is no longer valid'}.`
      : access.state === 'retrying' ? `Persistent, renewing: ${access.reason} (attempt ${access.failures}; next try ${when(access.next_retry_at)}).`
        : `Persistent for ${access.account}: renewed automatically (current token valid until ${when(access.expires_at)}; ${access.refreshes} renewal${access.refreshes === 1 ? '' : 's'}). Stored in ${access.store}.`;
  return (
    <li className="flex flex-wrap items-start gap-2" data-testid="gmail-access">
      <Dot state={state} /><span className="w-36 shrink-0 font-medium">Gmail access</span>
      <span className="min-w-0 flex-1 text-gray-600">{text}</span>
      <span className="flex gap-2">
        {(!persistent || access.state === 'reconnect_required') && access?.store_available !== false && (
          <Button size="sm" variant="outline" onClick={connect}>{persistent ? 'Reconnect Gmail' : 'Connect persistent Gmail access'}</Button>
        )}
        {persistent && <Button size="sm" variant="secondary" onClick={disconnect}>Disconnect</Button>}
      </span>
      <ErrorBox error={error} className="w-full" />
    </li>
  );
}

function Readiness({ readiness, onChanged }) {
  const mailer = readiness.mailer || {};
  const cap = readiness.request_cap || {};
  const scheduler = readiness.scheduler || {};
  const provider = readiness.ai_provider || {};
  const renderer = readiness.renderer || {};
  const rwait = readiness.renderer_wait || {};
  const limits = readiness.ai_limits;
  const rows = [
    [scheduler.running ? 'ok' : 'blocked', 'Scheduler', scheduler.running ? 'running in this dashboard process (keep it running: use the launcher for background operation)' : scheduler.reason],
    [renderer.available ? (rwait.active ? 'attention' : 'ok') : 'blocked', 'Mockup renderer', renderer.available
      ? (rwait.active ? `available again; mockup steps of every campaign resume at ${when2(rwait.backoff_until)} (${rwait.failures} failure(s) while it was unavailable; saved designs are rendered without a new model request).`
        : `ready (${renderer.engine || 'isolated container'}).`)
      : `${renderer.reason || renderer.state || 'not available'} ${renderer.action || ''} Mockup steps of every campaign wait with a bounded retry (1 to 15 minutes); no contact loses an attempt and a design that already arrived is kept for rendering later.`],
    // Budget and daily runs: on the free tier no monetary figure is a limit or money owed (summary says so); a
    // missing or invalid configuration (including a missing tier) is a clear block, never read as free.
    [!limits ? 'blocked' : limits.blocked ? 'attention' : 'ok', limits && !limits.money_enforced ? 'AI budget (free tier)' : 'AI daily limits',
      !limits ? `AI configuration is not usable, so no model step runs: ${(readiness.ai?.problems || []).join(' ') || 'config/ai.json is missing or invalid'} (fix config/ai.json in the project folder; Setup → AI concept generation shows the details).`
        : limits.blocked ? `${limits.sentence}${limits.money_enforced ? '' : ` ${limits.summary}`}` : limits.summary],
    [readiness.sending_unlocked ? 'ok' : 'blocked', 'Sending', readiness.sending_unlocked ? 'unlocked in this dashboard process'
      : 'locked: start the dashboard with --enable-sending (preparation still runs; sends wait)'],
    [readiness.ai?.ready ? 'ok' : 'attention', 'AI generation', readiness.ai?.ready ? 'ready' : (readiness.ai?.problems || []).join(' ') || 'not ready'],
    [provider.active ? 'attention' : 'ok', 'AI provider', provider.active
      ? `temporarily unavailable; briefs, mockups and email texts of every campaign wait until ${when2(provider.backoff_until)} (${provider.failures} failure(s) since ${when2(provider.since)}; the wait grows up to an hour, or as long as the provider asks). No contact is skipped or loses an attempt for this. ${provider.reason || ''}`
      : `no cooldown active. This does not prove the provider is available now: the next request tells (temporary failures such as HTTP 503 and the provider’s own quota or Retry-After are waited out, never counted against a contact).`],
    [cap.limit != null && cap.used >= cap.limit ? 'attention' : 'ok', 'AI request cap', cap.limit == null ? `no workspace request cap set (${cap.used} provider requests counted so far; nothing stops on this count)` : `${cap.used} of ${cap.limit} provider requests of this workspace used${cap.used >= cap.limit ? ': model steps wait; raising the cap is an explicit decision (python -m app ai-request-cap --set N --operator NAME --note TEXT)' : ''}`],
    [mailer.paused ? 'attention' : 'ok', 'Mailer', mailer.paused ? 'paused (Start can resume it)' : 'running'],
  ];
  return (
    <Card>
      <CardTitle>Readiness</CardTitle>
      <ul className="space-y-1 text-sm">
        <GmailAccess access={readiness.gmail_access} ready={readiness.gmail_ready} reason={readiness.gmail_reason} onChanged={onChanged} />
        <MailboxPacing pacing={readiness.pacing} onChanged={onChanged} />
        {rows.map(([state, label, text]) => (
          <li key={label} className="flex items-start gap-2"><Dot state={state} /><span className="w-36 shrink-0 font-medium">{label}</span><span className="text-gray-600">{text}</span></li>
        ))}
      </ul>
      {(mailer.blockers || []).length > 0 && (
        <Note tone="warn" className="mt-2"><div className="font-medium">Mailbox-wide blockers</div>
          <ul className="list-disc pl-5 text-xs">{mailer.blockers.map((b) => <li key={typeof b === 'string' ? b : JSON.stringify(b)}>{typeof b === 'string' ? b : b.message || JSON.stringify(b)}</li>)}</ul></Note>
      )}
    </Card>
  );
}

function PolicyForm({ data, existing, onSaved }) {
  const campaigns = useResource('/campaigns');
  const senders = useResource('/senders');
  const leads = useResource('/leads');
  const base = existing || {};
  const defaults = Object.fromEntries(Object.entries(data.limits).map(([k, v]) => [k, base.limits?.[k] ?? v.default]));
  const [form, setForm] = useState({ campaign: base.campaign || '', sender: base.sender || '', font: base.font || data.fonts[0]?.id || '',
    offer: base.offer || '', enabled_by: '', statement: base.statement || '', confirm: '', limits: defaults });
  const [chosen, setChosen] = useState(new Set(base.lead_ids || []));
  const [filter, setFilter] = useState('');
  const [error, setError] = useState(null);
  const set = (key) => (e) => setForm({ ...form, [key]: e.target.value });
  const list = useMemo(() => (leads.data?.leads || []).filter((l) => !filter || `${l.company} ${l.email_key} ${l.country}`.toLowerCase().includes(filter.toLowerCase())), [leads.data, filter]);
  // The default contact rule (server): a valid email address is enough; do-not-contact records, suppressions and
  // reply/opt-out/bounce holds still stop a contact.
  const usable = (l) => l.contact?.contactable && !l.suppressed?.length && !l.hold;
  const save = async () => {
    setError(null);
    try {
      await api.post('/automation', { campaign: form.campaign, confirm_campaign: form.confirm, sender: form.sender, font: form.font,
        offer: form.offer, enabled_by: form.enabled_by, statement: form.statement, lead_ids: [...chosen],
        limits: Object.fromEntries(Object.entries(form.limits).map(([k, v]) => [k, Number(v)])) });
      onSaved();
    } catch (err) { setError(err); }
  };
  return (
    <Card className="space-y-4">
      <CardTitle>{existing ? `Change the policy of ${existing.campaign} (saves version ${existing.version + 1})` : 'New automatic campaign'}</CardTitle>
      <Note>The policy is the authorization: within it, briefs, mockups, emails and sends need no further approval. Each
        decision is recorded under “Automatic campaign policy {form.campaign || '…'}”, naming you as the person who enabled it. Any
        contact with a valid email address can be included; no separate assessment is needed. This is your authorization to run
        the campaign, not the recipients’ consent. Do-not-contact records, opt-outs, suppressions, replies, bounces, duplicates and
        sending limits are checked again before every send.</Note>
      <div className="grid gap-3 md:grid-cols-3">
        <Field label="Campaign" help="Registered commercial campaign (Campaigns page).">
          <Select value={form.campaign} onChange={set('campaign')} disabled={!!existing}>
            <option value="">Choose…</option>
            {(campaigns.data?.campaigns || []).filter((c) => c.registered !== false && c.purpose === 'commercial').map((c) => <option key={c.campaign} value={c.campaign}>{c.campaign}</option>)}
          </Select>
        </Field>
        <Field label="Sender">
          <Select value={form.sender} onChange={set('sender')}>
            <option value="">Choose…</option>
            {(senders.data?.senders || []).filter((s) => s.valid).map((s) => <option key={s.name} value={s.name}>{s.name} ({s.reply_to})</option>)}
          </Select>
        </Field>
        <Field label="Picture font">
          <Select value={form.font} onChange={set('font')}>{data.fonts.map((f) => <option key={f.id} value={f.id}>{f.family}</option>)}</Select>
        </Field>
      </div>
      <Field label="What to propose" help="Used for every brief; each business still gets its own product from its website evidence.">
        <TextArea value={form.offer} rows={3} maxLength={2000} onChange={set('offer')}
          placeholder="For example: propose the one software tool that best fits the business (customer portal, booking, quoting or staff workspace)." />
      </Field>
      <div>
        <div className="mb-1 flex flex-wrap items-center justify-between gap-2">
          <span className="text-sm font-medium text-gray-700">Contacts ({chosen.size} chosen)</span>
          <div className="flex gap-2">
            <Input className="h-8 w-56" placeholder="Filter" value={filter} onChange={(e) => setFilter(e.target.value)} />
            <Button size="sm" variant="secondary" onClick={() => setChosen(new Set([...chosen, ...list.filter(usable).map((l) => l.id)]))}>Add all contactable shown</Button>
            <Button size="sm" variant="secondary" onClick={() => setChosen(new Set())}>Clear</Button>
          </div>
        </div>
        <div className="max-h-64 overflow-y-auto rounded-md border border-gray-200">
          <table className="w-full text-sm">
            <tbody>
              {list.map((l) => (
                <tr key={l.id} className="border-b border-gray-100">
                  <td className="w-8 p-2"><input type="checkbox" className="rounded" checked={chosen.has(l.id)} disabled={existing?.lead_ids?.includes(l.id)}
                    onChange={(e) => { const next = new Set(chosen); if (e.target.checked) next.add(l.id); else next.delete(l.id); setChosen(next); }} /></td>
                  <td className="p-2">{l.company}<div className="text-xs text-gray-500">{l.email_key} · {l.country || '—'}</div></td>
                  <td className="p-2 text-xs">{usable(l) ? <span className="text-emerald-700">can be contacted</span>
                    : <span className="text-amber-700">{l.suppressed?.length ? 'suppressed' : l.hold ? 'on hold' : (l.contact?.label || 'not contactable').toLowerCase()} (will be skipped)</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
      <div className="grid gap-3 md:grid-cols-3">
        {Object.entries(data.limits).map(([key, range]) => (
          <Field key={key} label={LIMIT_LABEL[key]?.[0] || key} help={`${LIMIT_LABEL[key]?.[1] || ''} (${range.min}–${range.max})`}>
            <Input type="number" min={range.min} max={range.max} value={form.limits[key]}
              onChange={(e) => setForm({ ...form, limits: { ...form.limits, [key]: e.target.value } })} />
          </Field>
        ))}
      </div>
      <div className="grid gap-3 md:grid-cols-2">
        <Field label="Enabled by (your name)"><Input value={form.enabled_by} maxLength={120} onChange={set('enabled_by')} /></Field>
        <Field label="Type the campaign name to confirm"><Input value={form.confirm} onChange={set('confirm')} /></Field>
      </div>
      <Field label="Authorization statement" help="Recorded with every automatic decision of this campaign.">
        <TextArea value={form.statement} rows={2} maxLength={1000} onChange={set('statement')}
          placeholder="For example: I authorize automatic proposals to the chosen businesses within these limits." />
      </Field>
      <ErrorBox error={error} />
      <Button disabled={!form.campaign || !form.sender || chosen.size === 0} onClick={save}>Save policy</Button>
    </Card>
  );
}

function CampaignCard({ item, readiness, onChanged, recs = {}, sendWait = {} }) {
  const limits = item.policy?.limits || {};
  const pacing = readiness.pacing;
  const [operator, setOperator] = useState('');
  const [resumeMailer, setResumeMailer] = useState(false);
  const [editing, setEditing] = useState(false);
  const [error, setError] = useState(null);
  const [requeued, setRequeued] = useState(null);
  const confirm = useConfirm();
  const run = item.run || {};
  const running = run.state === 'running';
  const provider = item.ai_provider || readiness.ai_provider || {};
  const rwait = item.renderer || readiness.renderer_wait || {};
  const skips = (item.skips || []).filter((x) => !x.error);
  const recoverable = skips.filter((x) => x.recoverable);
  const requeue = async () => {
    const ok = await confirm({
      title: `Requeue ${recoverable.length} recoverable contact(s)?`,
      message: `${recoverable.map((x) => `${x.company}: ${x.label}`).join('; ')}. Each is checked again from the start (do-not-contact records, opt-outs, holds, earlier sends); contacts that fail stay skipped. Nothing is sent and the campaign stays stopped until you press Start.`,
      confirmLabel: 'Requeue',
    });
    if (!ok) return;
    setError(null);
    try {
      setRequeued(await api.post(`/automation/${encodeURIComponent(item.campaign)}/requeue`, { operator, execute: true }));
      onChanged();
    } catch (err) { setError(err); }
  };
  const act = async (action) => {
    setError(null);
    try {
      await api.post(`/automation/${encodeURIComponent(item.campaign)}/${action}`,
        action === 'start' ? { operator, resume_mailer: resumeMailer } : { operator });
      onChanged();
    } catch (err) { setError(err); }
  };
  const c = item.counts;
  return (
    <Card className="space-y-4" data-testid="automation-campaign">
      <CardTitle aside={<Badge value={running ? 'running' : run.state === 'paused' ? 'held' : 'draft'} label={run.state || 'stopped'} />}>
        {item.campaign} <span className="text-sm font-normal text-gray-500">policy v{item.policy.version} · enabled by {item.policy.enabled_by}</span>
      </CardTitle>
      {run.reason && <Note tone="warn">{run.reason}</Note>}
      {running && run.waiting && <Note tone="warn"><div className="font-medium">Waiting</div>{run.waiting}</Note>}
      {provider.active && (c.provider_wait > 0 || running) && (
        <Note tone="warn" data-testid="provider-wait"><div className="font-medium">AI provider temporarily unavailable</div>
          {c.provider_wait} contact(s) wait at their current step; the next try is at {when2(provider.backoff_until)} ({provider.failures} failure(s) so far; the wait doubles up to an hour, or follows the provider’s Retry-After). Finished captures, briefs and designs are kept and reused; no attempt is used and no contact is skipped for this. {provider.reason}
        </Note>
      )}
      {rwait.active && (c.renderer_wait > 0 || running) && (
        <Note tone="warn" data-testid="renderer-wait"><div className="font-medium">Mockup renderer unavailable</div>
          {c.renderer_wait} contact(s) wait at their mockup step; the next check is at {when2(rwait.backoff_until)} ({rwait.failures} failure(s) so far; the wait doubles from a minute up to 15 minutes, and no other contact is tried meanwhile). {c.saved_designs} received design(s) are saved and will be rendered without a new model request; no attempt is used and no contact is skipped for this. {rwait.reason}
        </Note>
      )}
      <div className="flex flex-wrap gap-3">
        <Stat label="waiting" value={c.pending} />
        <Stat label="in preparation" value={c.preparing} hint={[c.provider_wait ? `${c.provider_wait} waiting for the AI provider` : null, c.renderer_wait ? `${c.renderer_wait} waiting for the mockup renderer` : null, c.saved_designs ? `${c.saved_designs} saved design(s) to render` : null].filter(Boolean).join('; ') || undefined} />
        <Stat label="ready to send" value={c.ready} />
        <Stat label="sent" value={c.sent} tone="ok" hint={`${item.sends_last_24h} in the last 24 h`} />
        <Stat label="skipped" value={c.skipped} tone={c.skipped ? 'warn' : undefined} hint={c.needs_evidence ? `${c.needs_evidence} need evidence (recoverable)` : undefined} />
        <Stat label="failed / uncertain" value={c.failed + c.uncertain} tone={c.failed + c.uncertain ? 'danger' : undefined} />
        <Stat label="replied / opted out" value={`${c.replied} / ${c.opted_out}`} />
        {c.imported_record > 0 && <Stat label="from imported record" value={c.imported_record} hint="no usable website page; proposal from the contact list facts" />}
      </div>
      {item.send_schedule && (
        <Note tone={item.send_schedule.due ? 'ok' : 'warn'} data-testid="next-send">
          {!running ? 'Ready emails wait until the campaign runs.'
            : item.send_schedule.due ? 'A ready email may go now; the scheduler submits it within seconds (every send check runs again first).'
              : item.send_schedule.at ? `Next send at ${when2(item.send_schedule.at)}, waiting for ${sendWait[item.send_schedule.reason] || item.send_schedule.reason}.`
                : `Sending waits: ${sendWait[item.send_schedule.reason] || item.send_schedule.reason}.`}
        </Note>
      )}
      <details className="text-xs" data-testid="effective-timing">
        <summary className="cursor-pointer font-medium text-gray-700">Effective timing</summary>
        <ul className="mt-2 list-disc space-y-0.5 pl-5 text-gray-600">
          <li>Send spacing (this campaign): {limits.min_interval_seconds} s after its previous submission; at most {limits.daily_sends} sends per 24 hours.</li>
          {pacing && !pacing.error && <li>Mailbox pacing (all campaigns): {pacing.limits.window_limit} per {pacing.limits.window_seconds} s, {pacing.limits.daily_limit} per 24 hours; the stricter of the two spacings applies.</li>}
          <li>Mailbox polling: every {limits.poll_interval_seconds} s while the campaign has sent or ready emails (shared by campaigns on this mailbox); a send reads the mailbox first when the last read is older than {pacing?.limits?.poll_max_age_seconds ?? '—'} s.</li>
          <li>Preparation: {limits.preparation_slots ?? 2} contact(s) at once, never waiting for send or polling timers.</li>
          <li>Authorizations stay valid {limits.authorization_days} day(s); expired ones are renewed under the policy. Gmail errors back off (Retry-After when Gmail sends it); a refusal for rate or authorization pauses the mailer for you to check.</li>
        </ul>
      </details>
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Your name" className="w-56"><Input value={operator} maxLength={120} onChange={(e) => setOperator(e.target.value)} /></Field>
        {!running && readiness.mailer?.paused && (
          <label className="flex items-center gap-2 pb-2 text-sm"><input type="checkbox" className="rounded" checked={resumeMailer} onChange={(e) => setResumeMailer(e.target.checked)} />Also resume the paused mailer</label>
        )}
        {!running && <Button disabled={!operator.trim()} onClick={() => act('start')}>{run.state === 'paused' ? 'Resume' : 'Start'}</Button>}
        {running && <Button variant="destructive" disabled={!operator.trim()} onClick={() => act('pause')}>Pause</Button>}
        {!running && <Button variant="secondary" onClick={() => setEditing(!editing)}>{editing ? 'Close' : 'Change policy / add contacts'}</Button>}
      </div>
      {skips.length > 0 && (
        <details className="text-xs" data-testid="skips" open={!running && recoverable.length > 0}>
          <summary className="cursor-pointer font-medium text-gray-700">Skipped contacts and why ({skips.length}; {recoverable.length} recoverable)</summary>
          <ul className="mt-2 space-y-1">
            {skips.map((x) => (
              <li key={x.lead_id} className={x.recoverable ? 'text-amber-800' : 'text-gray-600'}>
                <span className="font-medium">{x.company}</span> · {x.label}{x.recoverable ? ' (recoverable)' : ''}
                <div className="text-gray-500">{x.reason}</div>
              </li>
            ))}
          </ul>
          {!running && recoverable.length > 0 && (
            <div className="mt-2 flex flex-wrap items-center gap-2" data-testid="requeue-unassessed">
              <Button size="sm" variant="outline" disabled={!operator.trim()} onClick={requeue}>Requeue them</Button>
              <span className="text-gray-500">Each is checked again from the start; contacts with a send attempt are never requeued.</span>
            </div>
          )}
        </details>
      )}
      {requeued && (
        <Note>{requeued.requeued.length} contact(s) requeued; {requeued.not_requeued.length} left as they were. Press Start when ready.
          {requeued.not_requeued.length > 0 && (
            <ul className="mt-1 list-disc pl-5 text-xs">{requeued.not_requeued.map((x) => <li key={x.lead_id}>{x.company}: {x.blockers.join('; ')}</li>)}</ul>
          )}
          {(requeued.readiness?.blockers || []).length > 0 && (
            <div className="mt-1 text-xs"><div className="font-medium">Requeued contacts will wait for:</div>
              <ul className="list-disc pl-5">{requeued.readiness.blockers.map((b) => <li key={b}>{b}</li>)}</ul></div>
          )}</Note>
      )}
      <ErrorBox error={error} />
      {editing && <PolicyEditor existing={item.policy} onSaved={() => { setEditing(false); onChanged(); }} />}
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-left text-xs text-gray-500"><tr><th className="p-2">Contact</th><th className="p-2">Step</th><th className="p-2">State</th><th className="p-2">Details</th></tr></thead>
          <tbody>
            {item.leads.map((l) => (
              <tr key={l.lead_id} className="border-t border-gray-100 align-top">
                <td className="p-2">{l.company}<div className="text-xs text-gray-500">{l.email}</div>{recs[l.lead_id] && <div className="text-xs text-indigo-700" title="Contact-list recommendation (to assess against evidence)">{(recs[l.lead_id].suggested_packages || []).join(' › ')}{recs[l.lead_id].mockup_type ? ` · ${recs[l.lead_id].mockup_type}` : ''}</div>}</td>
                <td className="p-2 text-xs">{STAGE_LABEL[l.stage] || l.stage}</td>
                <td className="p-2"><Badge value={STATUS_BADGE[l.status] || 'draft'} label={STATUS_LABEL[l.status] || l.status} />
                  {l.data?.mailbox && <div className="mt-1 text-xs text-amber-700">{l.data.mailbox}</div>}</td>
                <td className="p-2 text-xs text-gray-600">
                  {l.reason}
                  {l.status === 'ready' && item.send_schedule && !item.send_schedule.due && (
                    <div className="mt-1 text-amber-700">Waiting for its send slot{item.send_schedule.at ? ` (${when2(item.send_schedule.at)})` : ''}: {sendWait[item.send_schedule.reason] || item.send_schedule.reason}.</div>
                  )}
                  {l.data?.provider_wait && l.status === 'pending' && (
                    <div className="mt-1 text-amber-700">Waiting for the AI provider; next try at {when2(provider.active ? provider.backoff_until : l.data.provider_wait.until)} (availability retry {l.data.provider_waits}; attempts unchanged).</div>
                  )}
                  {l.data?.renderer_wait && l.status === 'pending' && (
                    <div className="mt-1 text-amber-700">Waiting for the mockup renderer; next check at {when2(rwait.active ? rwait.backoff_until : l.data.renderer_wait.until)} (renderer retry {l.data.renderer_waits}; attempts unchanged{l.data.pending_design_revision ? `; the received design of revision ${l.data.pending_design_revision} is saved and will be rendered without a new model request` : ''}).</div>
                  )}
                  {!l.data?.renderer_wait && l.data?.pending_design_revision && l.status !== 'skipped' && (
                    <div className="mt-1 text-gray-500">A received design (revision {l.data.pending_design_revision}) is saved and will be rendered without a new model request.</div>
                  )}
                  {l.data?.website_standing && (
                    <div className="mt-1 text-gray-500" title={l.data.website_standing.detail}>
                      Website: {l.data.website_standing.state.replace('_', ' ')}{l.data.evidence_kind === 'imported_record' ? ' · evidence: imported contact record (industry, research notes, published source); mockups labelled illustrative, text-only business name' : ''}
                    </div>
                  )}
                  {l.data?.site_images && l.data.evidence_kind !== 'imported_record' && (
                    <div className="mt-1 text-gray-500">{l.data.site_images.length ? `${l.data.site_images.length} picture(s) from the business’s own website used in the mockups` : 'No suitable product pictures on the website; the mockups use layout and typography only'}</div>
                  )}
                  <div className="mt-1 flex flex-wrap gap-2">
                    {l.data?.generation_id && <Link className="text-primary underline" to={`/ai-concepts?lead=${l.lead_id}&concept=${l.data.generation_id}${l.data.mockup_revision ? `&rev=${l.data.mockup_revision}` : ''}`}>mockups</Link>}
                    {l.data?.outbox_id && <Link className="text-primary underline" to={`/outbox/${l.data.outbox_id}`}>message</Link>}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <details className="text-xs">
        <summary className="cursor-pointer font-medium text-gray-700">Activity ({item.events.length})</summary>
        <ul className="mt-2 max-h-72 space-y-1 overflow-y-auto">
          {item.events.map((e) => <li key={e.id} className={e.level === 'error' ? 'text-red-700' : e.level === 'warning' ? 'text-amber-700' : 'text-gray-600'}>{when(e.at)} · {e.text}</li>)}
        </ul>
      </details>
    </Card>
  );
}

function PolicyEditor({ existing, onSaved }) {
  const view = useResource('/automation');
  return view.data ? <PolicyForm data={view.data} existing={existing} onSaved={onSaved} /> : null;
}

export default function Automation() {
  const view = useResource('/automation', { interval: 5000 });
  const [creating, setCreating] = useState(false);
  return (
    <Page title="Automatic campaigns"
      subtitle="Business → evidence → brief → mockups → email → pictures → checks → paced sending → replies and opt-outs, under one campaign policy."
      actions={<Button variant="outline" onClick={() => setCreating(!creating)}>{creating ? 'Close' : 'New automatic campaign'}</Button>}>
      <Resource resource={view} what="automatic campaigns">
        {(data) => (
          <div className="space-y-6">
            <Readiness readiness={data.readiness} onChanged={view.reload} />
            {creating && <PolicyForm data={data} onSaved={() => { setCreating(false); view.reload(); }} />}
            {data.campaigns.length === 0 && !creating && <Note>No automatic campaign yet. Register a commercial campaign and import contacts (a valid email address is enough), then create one here.</Note>}
            {data.campaigns.map((item) => <CampaignCard key={item.campaign} item={item} readiness={data.readiness} onChanged={view.reload} recs={data.recommendations || {}} sendWait={data.send_wait || {}} />)}
          </div>
        )}
      </Resource>
    </Page>
  );
}
