import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api';
import { ErrorBox, KeyValues, Note, Page, Resource, useResource, when } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input } from '../components/ui/Field';
import { useConfirm, useNotify, useSession } from '../context';

const FIELDS = [
  ['business_name', 'Business name'],
  ['website', 'Website'],
  ['sender_name', 'Sender name (signs emails)'],
  ['sender_email', 'Sender email'],
  ['phone', 'Phone (may be empty)'],
  ['sign_off', 'Sign-off'],
];
const EXTRA = [
  ['subject_template', 'Subject template', 'Used by generated concepts; may contain {business_name} only.'],
  ['signature_text', 'Signature banner alt text', 'Read aloud and shown when images are blocked.'],
  ['positioning', 'Positioning (AI proposals)', 'Completes "We are <business name>, …" in AI briefs, designs and email drafts; no final full stop.'],
  ['email_language', 'Language of AI-written emails', 'A language name, for example English or German.'],
];
const BRAND = [['text', 'Text'], ['accent', 'Accent'], ['card', 'Cards'], ['panel', 'Panel'], ['canvas', 'Background'], ['muted', 'Captions']];

function Identity({ config, onSaved }) {
  const notify = useNotify();
  const confirm = useConfirm();
  const { refresh } = useSession();
  const [editing, setEditing] = useState(false);
  const [values, setValues] = useState({});
  const [error, setError] = useState(null);
  useEffect(() => {
    setValues({ ...Object.fromEntries([...FIELDS, ...EXTRA].map(([k]) => [k, config.identity[k] ?? ''])),
      brand: { ...(config.identity.brand || {}) } });
  }, [config]);
  const save = async () => {
    const ok = await confirm({
      title: 'Save the business identity?',
      message: 'Newly rendered messages use the new values. Messages already approved are re-verified before sending and may need a new review. The previous file is kept in output/dashboard/config-history/.',
      confirmLabel: 'Save',
    });
    if (!ok) return;
    setError(null);
    const put = (acknowledge) => api.put('/config/business', { expected_sha256: config.business_config.sha256, values,
      ...(acknowledge ? { acknowledge_reapproval: true } : {}) });
    try {
      try {
        await put(false);
      } catch (err) {
        // Approved, unsent messages embed today's wording: confirm that they will need a new preview and approval.
        if (err.status !== 409 || !/approved message/.test(err.message)) throw err;
        const again = await confirm({ title: 'Approved messages will need re-approval', message: err.message, confirmLabel: 'Save anyway' });
        if (!again) return;
        await put(true);
      }
      notify({ message: 'Business identity saved.' });
      setEditing(false);
      refresh();
      onSaved();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle aside={!editing && <Button variant="outline" size="sm" onClick={() => setEditing(true)}>Edit</Button>}>
        Business identity
      </CardTitle>
      {!editing ? (
        <KeyValues rows={[...FIELDS.map(([k, label]) => [label, config.identity[k] || '—']),
          ['Signature alt text', config.identity.signature_text], ['Subject template', config.identity.subject_template],
          ['Positioning (AI proposals)', config.identity.positioning], ['AI email language', config.identity.email_language],
          ['Brand colours', <span key="b" className="flex flex-wrap gap-1">{Object.entries(config.identity.brand || {}).map(([k, v]) => (
            <span key={k} title={`${k} ${v}`} className="inline-block h-4 w-4 rounded border border-gray-300" style={{ background: v }} />))}</span>],
          ['File', config.business_config.path]]} />
      ) : (
        <div className="space-y-3">
          <div className="grid gap-3 md:grid-cols-2">
            {FIELDS.map(([k, label]) => (
              <Field key={k} label={label} help={k === 'sender_email' ? 'Bound to the mailer ledger; it cannot be changed here.' : undefined}>
                <Input value={values[k] ?? ''} disabled={k === 'sender_email'} onChange={(e) => setValues({ ...values, [k]: e.target.value })} />
              </Field>
            ))}
            {EXTRA.map(([k, label, help]) => (
              <Field key={k} label={label} help={help} className="md:col-span-2">
                <Input value={values[k] ?? ''} onChange={(e) => setValues({ ...values, [k]: e.target.value })} />
              </Field>
            ))}
          </div>
          <Field label="Brand colours of generated concept pictures">
            <div className="flex flex-wrap gap-3">
              {BRAND.map(([k, label]) => (
                <label key={k} className="flex items-center gap-1 text-xs">
                  <input type="color" value={values.brand?.[k] || '#000000'}
                    onChange={(e) => setValues({ ...values, brand: { ...values.brand, [k]: e.target.value } })} />
                  {label}
                </label>
              ))}
            </div>
          </Field>
          <ErrorBox error={error} />
          <div className="flex gap-2">
            <Button onClick={save}>Save</Button>
            <Button variant="outline" onClick={() => { setEditing(false); setError(null); }}>Cancel</Button>
          </div>
        </div>
      )}
    </Card>
  );
}

function DashboardSettings({ config, onSaved }) {
  const notify = useNotify();
  const [operator, setOperator] = useState(config.dashboard.operator || '');
  const [error, setError] = useState(null);
  const save = async (body) => {
    setError(null);
    try {
      await api.put('/config/dashboard', body);
      notify({ message: 'Dashboard settings saved.' });
      onSaved();
    } catch (err) {
      setError(err);
    }
  };
  const t = config.dashboard.gmail_token_file;
  return (
    <Card>
      <CardTitle>Dashboard settings</CardTitle>
      <KeyValues rows={[
        ['Gmail token file', t.configured ? `${t.name} (${t.exists ? (t.state === 'expired' ? 'expired' : 'present') : 'missing'})` : 'not configured'],
        ['Sending in this session', config.dashboard.sending_unlocked ? 'unlocked (explicit send runs allowed)' : 'locked'],
        ['Data', config.dashboard.demo ? 'Demo: synthetic records, mocked Gmail' : 'This installation\'s ledger'],
      ]} />
      <p className="my-3 text-xs text-gray-500">
        The token file is used only inside inbox-sync, reconcile and send jobs. Its contents are never read by the browser
        or shown here. Sign in and choose a token on the <Link to="/setup">Setup</Link> page.
      </p>
      <div className="grid gap-3 md:grid-cols-[1fr_auto]">
        <div className="flex items-end gap-2 md:col-span-2">
          {t.configured && <Button variant="ghost" onClick={() => save({ token_file: null })}>Stop using the selected token</Button>}
        </div>
        <Field label="Default operator name">
          <Input value={operator} onChange={(e) => setOperator(e.target.value)} />
        </Field>
        <div className="flex items-end"><Button variant="outline" onClick={() => save({ operator })}>Save</Button></div>
      </div>
      <ErrorBox error={error} className="mt-3" />
    </Card>
  );
}

export default function Settings() {
  const resource = useResource('/config');
  return (
    <Resource resource={resource} what="Loading configuration">
      {(config) => (
        <Page title="Settings" subtitle="Configured identity, sender files and ledger limits. Credentials are never shown.">
          {!config.brand.configured && <Note tone="warn">The business identity is not configured; see SETUP_AND_USAGE.md, Step 2.</Note>}
          <div className="grid gap-6 xl:grid-cols-2">
            <Identity config={config} onSaved={resource.reload} />
            <DashboardSettings config={config} onSaved={resource.reload} />
            <Card>
              <CardTitle aside={<Link to="/senders" className="text-sm">Manage senders</Link>}>Sender configurations</CardTitle>
              {!config.senders.length && <p className="text-sm text-gray-500">No sender file in output/mailer-inputs/.</p>}
              {config.senders.map((s) => (
                <div key={s.name} className="mb-4 border-b border-gray-100 pb-3 last:border-0">
                  <div className="mb-1 font-medium">{s.name} {s.valid ? '' : <span className="text-red-600">(invalid: {s.issues.join(', ')})</span>}</div>
                  <KeyValues rows={[['From', s.from_email], ['Reply-To', s.reply_to || '—'], ['Postal address', s.postal_address],
                    ['Opt-out text', s.opt_out_text], ['Images', s.image_mode],
                    ['Signature banner', s.signature ? `${s.signature.path} (${s.signature.width}×${s.signature.height})` : 'none']]} />
                </div>
              ))}
            </Card>
            <Card>
              <CardTitle>Mailer ledger</CardTitle>
              <KeyValues rows={[
                ['Database', config.ledger?.database], ['Created', when(config.ledger?.created_at)],
                ['Predecessor context', config.ledger?.predecessor || 'none'], ['Inherited stops', config.ledger?.inherited_stops],
                ['Daily limit', config.limits.daily_limit], ['Per window', `${config.limits.window_limit} per ${config.limits.window_seconds} s`],
                ['Mailbox freshness', `${config.limits.poll_max_age_seconds} s`],
              ]} />
              <p className="mt-3 text-xs text-gray-500">Limits are fixed when the ledger is created; changing them means a new ledger.</p>
            </Card>
          </div>
        </Page>
      )}
    </Resource>
  );
}
