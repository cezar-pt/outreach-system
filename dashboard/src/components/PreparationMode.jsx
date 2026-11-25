// Advanced: the preparation mode of one campaign. "Template email only" (the everyday mode: the campaign's email text,
// personalized only from stored contact fields; no AI, website capture, renderer or mockups) or the optional
// AI-assisted emails and mockups. Earlier saved versions of the email can be put back in use. Each change is a new
// policy version (the campaign-level approval; no per-email approval). The conversion preview shows which contacts
// move to the current mode; applying it is explicit. The email text itself is edited on the campaign page.
import { useState } from 'react';
import { api } from '../api';
import { useConfirm } from '../context';
import { ErrorBox, Note, when } from './common';
import { Button } from './ui/Button';
import { Field, Select, TextArea } from './ui/Field';

function Conversion({ campaign, running, onChanged }) {
  const [plan, setPlan] = useState(null);
  const [error, setError] = useState(null);
  const confirm = useConfirm();
  const call = async (execute) => {
    setError(null);
    try {
      if (execute) {
        const ok = await confirm({ title: `Convert ${plan.counts.convert} contact(s)?`,
          message: 'They restart at the first check in the current preparation mode. Unsent messages of their earlier preparation lose their send authorization and are never sent. Sent, uncertain, replied, opted-out, suppressed and otherwise blocked contacts are not changed. Both databases are backed up first; nothing is sent and the campaign stays paused.',
          confirmLabel: 'Convert' });
        if (!ok) return;
      }
      setPlan(await api.post(`/automation/${encodeURIComponent(campaign)}/convert`, { execute }));
      if (execute) onChanged();
    } catch (err) { setError(err); }
  };
  const group = (key, label) => plan && plan[key].length > 0 && (
    <details className="text-xs"><summary className="cursor-pointer">{label} ({plan[key].length})</summary>
      <ul className="mt-1 max-h-48 space-y-0.5 overflow-y-auto pl-4">{plan[key].map((x) => <li key={x.lead_id}>{x.company} · {x.stage}/{x.status}{x.why ? ` · ${x.why}` : ''}{x.blockers ? ` · ${x.blockers.join('; ')}` : ''}</li>)}</ul></details>
  );
  return (
    <div className="space-y-2" data-testid="conversion">
      <div className="flex flex-wrap items-end gap-2">
        <Button size="sm" variant="outline" disabled={running} onClick={() => call(false)}>Preview conversion to this mode</Button>
        {plan && !plan.execute && plan.counts.convert > 0 && (
          <Button size="sm" disabled={running} onClick={() => call(true)}>Convert {plan.counts.convert} contact(s)</Button>
        )}
      </div>
      {plan && (
        <Note tone={plan.execute ? 'ok' : undefined}>
          {plan.execute ? `${plan.converted.length} contact(s) converted to ${plan.target_label}; ${plan.revoked.length} unsent authorization(s) revoked; campaign ${plan.run_state}.`
            : `To ${plan.target_label}: ${plan.counts.convert} to convert, ${plan.counts.on_path} already on this path, ${plan.counts.protected} protected (sent, uncertain, stopped or already contacted in any campaign), ${plan.counts.blocked} blocked by current checks, ${plan.counts.kept} kept for another reason.`}
          {group('convert', 'To convert')}{group('blocked', 'Blocked by current checks')}{group('kept', 'Kept')}{group('protected', 'Protected')}
        </Note>
      )}
      <ErrorBox error={error} />
    </div>
  );
}

export default function PreparationMode({ item, modes, onChanged }) {
  const running = item.run?.state === 'running';
  const templated = item.mode === 'template_email';
  const versions = item.templates || [];
  const [chosen, setChosen] = useState(item.template?.version || versions[versions.length - 1]?.version || '');
  const [offer, setOffer] = useState(item.policy?.offer || '');
  const [error, setError] = useState(null);
  const confirm = useConfirm();
  const readiness = item.readiness || {};
  const activate = async (mode) => {
    const what = mode === 'template_email' ? `email version ${chosen}` : modes.ai_mockups;
    const ok = await confirm({ title: `Use ${what}?`,
      message: 'This saves a new version of the campaign settings (the campaign-level approval; no per-email approval). Unsent emails prepared from another version are prepared again; contacts prepared in the other mode wait for the conversion. Nothing starts or is sent.',
      confirmLabel: 'Use it' });
    if (!ok) return;
    setError(null);
    try {
      await api.post(`/automation/${encodeURIComponent(item.campaign)}/activate`, { mode, confirm_campaign: item.campaign,
        ...(mode === 'template_email' ? { template_version: Number(chosen) } : { offer: offer.trim() || undefined }) });
      onChanged();
    } catch (err) { setError(err); }
  };
  return (
    <div className="space-y-3" data-testid="preparation-mode">
      <div className="text-sm"><span className="font-medium">Preparation: {item.mode_label}</span>
        {templated && <span className="ml-2 text-gray-600">{item.template ? `email version ${item.template.version} in use` : 'no email in use'}</span>}</div>
      {templated ? (
        readiness.blockers?.length > 0 && (
          <Note tone="warn"><div className="font-medium">Preparation waits</div><ul className="list-disc pl-5 text-xs">{readiness.blockers.map((b) => <li key={b}>{b}</li>)}</ul></Note>
        )
      ) : <Note>AI-assisted mode: website evidence, brief, mockups and pictures are prepared with the configured AI model and the isolated renderer before the email.</Note>}
      <div className="flex flex-wrap items-end gap-3">
        <Field label="Earlier email versions" className="w-64">
          <Select value={chosen} onChange={(e) => setChosen(e.target.value)}>
            <option value="">Choose…</option>
            {versions.map((v) => <option key={v.version} value={v.version} disabled={v.integrity === 'failed'}>Version {v.version}{v.version === item.template?.version ? ' (in use)' : ''} · {v.saved_by || 'integrity failed'}{v.created_at ? ` · ${when(v.created_at)}` : ''}</option>)}
          </Select>
        </Field>
        <Button variant="outline" disabled={running || !chosen || (templated && Number(chosen) === item.template?.version)} onClick={() => activate('template_email')}>
          {templated ? 'Use this version' : 'Switch to template email only'}</Button>
      </div>
      {templated && (
        <details className="rounded-md border border-gray-200 p-3">
          <summary className="cursor-pointer text-sm text-gray-700">Optional: AI-assisted emails and mockups</summary>
          <div className="mt-2 space-y-2">
            <p className="text-xs text-gray-600">Proposes a software or website concept (mockups) to each business, written from its website; it is meant for businesses that offer that kind of work, not for every industry. Needs the AI configuration (config/ai.json), its key, the mockup renderer and your business description on the Proposal mockups (AI) page. Not needed for template emails.</p>
            <Field label="What to propose" help="Used for every brief; each business still gets its own product from its website evidence (20 characters or more).">
              <TextArea value={offer} rows={2} maxLength={2000} onChange={(e) => setOffer(e.target.value)} />
            </Field>
            <Button variant="secondary" disabled={running || offer.trim().length < 20} onClick={() => activate('ai_mockups')}>Switch to AI-assisted mode</Button>
          </div>
        </details>
      )}
      {running && <div className="text-xs text-gray-500">Pause the campaign to change its preparation mode or email version.</div>}
      <ErrorBox error={error} />
      <Conversion campaign={item.campaign} running={running} onChanged={onChanged} />
    </div>
  );
}
