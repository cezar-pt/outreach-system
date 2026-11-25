// Signature: who signs, the contact lines, the banner and the footer every email ends with, with a live preview.
// Saving keeps the existing rules: the business identity file is validated, backed up and replaced atomically; a
// changed footer or banner is a NEW signature file (files are never edited). Unsent prepared emails of every campaign
// are prepared again with the new signature; emails already sent keep theirs.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../api';
import { useConfirm, useNotify, useSession } from '../context';
import { ErrorBox, Note, Page, Resource, useResource } from '../components/common';
import { OperatorPrompt, useOperator } from '../components/Operator';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, Select, TextArea } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';

const IDENTITY = [
  ['sender_name', 'Your name (signs the emails)'],
  ['business_name', 'Business name'],
  ['sender_email', 'Email address'],
  ['website', 'Website'],
  ['phone', 'Phone'],
  ['sign_off', 'Closing words (for example “Best regards,”)'],
];

function preview(values, footer) {
  const contacts = [values.business_name, values.show_phone ? values.phone : '', values.sender_email].filter(Boolean).join('\n');
  return `(Your email text…)\n\n${values.sign_off}\n${values.sender_name}\n${contacts}\n\n${footer.postal_address || '(postal address)'}\n${footer.opt_out_text || '(opt-out sentence)'}`;
}

function Form({ view, onSaved }) {
  const notify = useNotify();
  const confirm = useConfirm();
  const { refresh } = useSession();
  const operator = useOperator();
  const initial = useMemo(() => ({
    identity: { ...view.identity, show_phone: view.show_phone },
    footer: { postal_address: view.sender?.postal_address || '', opt_out_text: view.sender?.opt_out_text || 'Reply to this email to opt out of further messages.',
      reply_to: view.sender?.reply_to || '', banner: view.sender?.banner || '' },
  }), [view]);
  const [values, setValues] = useState(initial.identity);
  const [footer, setFooter] = useState(initial.footer);
  const [banners, setBanners] = useState(view.banners);
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  useEffect(() => { setValues(initial.identity); setFooter(initial.footer); setBanners(view.banners); }, [initial, view.banners]);
  const changed = JSON.stringify({ identity: values, footer }) !== JSON.stringify(initial);
  const upload = async (file) => {
    setError(null);
    try {
      const stored = await api.upload(`/signatures?filename=${encodeURIComponent(file.name)}`, file, 'image/png');
      setBanners((list) => (list.some((b) => b.name === stored.name) ? list : [...list, stored]));
      setFooter((f) => ({ ...f, banner: stored.name }));
    } catch (err) { setError(err); }
  };
  const save = async () => {
    const ok = await confirm({ title: 'Save the signature?',
      message: 'New emails use it. Emails that are prepared but not sent yet are prepared again with it (nothing is sent by saving); emails already sent keep their signature.',
      confirmLabel: 'Save' });
    if (!ok) return;
    setError(null);
    setSaving(true);
    try {
      const { sender_email: _, ...identity } = values;
      const result = await api.post('/signature', { identity, footer, expected_sha256: view.config_sha256 });
      const again = Object.values(result.prepared_again || {}).reduce((a, b) => a + b, 0);
      notify({ message: 'Signature saved.' + (result.campaigns.length ? ` In use for ${result.campaigns.join(', ')}.` : '') + (again ? ` ${again} unsent email(s) will be prepared again.` : '') });
      refresh();
      onSaved();
    } catch (err) { setError(err); } finally { setSaving(false); }
  };
  const banner = footer.banner;
  return (
    <div className="grid gap-6 xl:grid-cols-2">
      <Card className="space-y-4">
        <CardTitle>Signature</CardTitle>
        <div className="grid gap-3 md:grid-cols-2">
          {IDENTITY.map(([key, label]) => (
            <Field key={key} label={label} help={key === 'sender_email' ? 'The sending account; it cannot be changed here.' : undefined}>
              <Input value={values[key] ?? ''} disabled={key === 'sender_email'} onChange={(e) => setValues({ ...values, [key]: e.target.value })} />
            </Field>
          ))}
        </div>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="rounded" checked={!!values.show_phone} onChange={(e) => setValues({ ...values, show_phone: e.target.checked })} />
          Show the phone number in emails
        </label>
        <Field label="Banner image (PNG)" help="Shown under your name in the HTML version, linked to your website.">
          <Select value={banner} onChange={(e) => setFooter({ ...footer, banner: e.target.value })}>
            <option value="">No banner (contact lines as text)</option>
            {banners.map((b) => <option key={b.name} value={b.name}>{b.name}{b.width ? ` (${b.width}×${b.height})` : ''}</option>)}
          </Select>
        </Field>
        <FileUploadArea accept=".png,image/png" onFile={upload}>Upload another banner (PNG, at most 1.5 MB)</FileUploadArea>
        <Field label="Banner description" help="Read aloud and shown when images are blocked. Empty: built from your business name, website and email.">
          <Input value={values.signature_text ?? ''} onChange={(e) => setValues({ ...values, signature_text: e.target.value })} />
        </Field>
        <Field label="Postal address (required in every email)">
          <TextArea value={footer.postal_address} rows={2} onChange={(e) => setFooter({ ...footer, postal_address: e.target.value })} />
        </Field>
        <Field label="Opt-out sentence (required in every email)">
          <Input value={footer.opt_out_text} onChange={(e) => setFooter({ ...footer, opt_out_text: e.target.value })} />
        </Field>
        <Field label="Reply-to address (optional)" help="Empty: replies go to the sending address.">
          <Input value={footer.reply_to} onChange={(e) => setFooter({ ...footer, reply_to: e.target.value })} />
        </Field>
        <OperatorPrompt />
        {view.running.length > 0 && <Note tone="warn">Pause the running campaign(s) first ({view.running.join(', ')}); unsent emails are then prepared again with the new signature.</Note>}
        <ErrorBox error={error} />
        <div className="flex gap-2">
          <Button disabled={!changed || saving || !operator || view.running.length > 0} onClick={save}>{saving ? 'Saving…' : 'Save signature'}</Button>
          {changed && <Button variant="outline" onClick={() => { setValues(initial.identity); setFooter(initial.footer); }}>Undo changes</Button>}
        </div>
      </Card>
      <Card className="space-y-3" data-testid="signature-preview">
        <CardTitle>Preview</CardTitle>
        <div className="rounded-md border border-gray-200 bg-white p-4 text-sm">
          <p className="mb-3 text-gray-500">(Your email text…)</p>
          <p className="mb-1">{values.sign_off}<br />{values.sender_name}</p>
          {banner ? (
            <a href={values.website} target="_blank" rel="noreferrer" className="block">
              <img src={`/api/signatures/${encodeURIComponent(banner)}`} alt={values.signature_text || 'Signature banner'} className="max-w-full" style={{ width: 480 }} />
            </a>
          ) : (
            <p className="whitespace-pre-line">{[values.business_name, values.show_phone ? values.phone : '', values.sender_email].filter(Boolean).join('\n')}<br /><a href={values.website}>{values.website}</a></p>
          )}
          <p className="mt-3 whitespace-pre-line text-xs text-gray-500">{footer.postal_address}{'\n'}{footer.opt_out_text}</p>
        </div>
        <div className="text-xs font-semibold uppercase text-gray-500">Plain-text version</div>
        <pre className="whitespace-pre-wrap rounded bg-gray-50 p-3 font-sans text-xs">{preview(values, footer)}</pre>
        <p className="text-xs text-gray-500">
          {values.show_phone ? 'The phone number is shown.' : 'The phone number is hidden in the contact lines and the banner description.'}
          {' '}Signature file in use: {view.sender?.name || 'none yet'}.
        </p>
      </Card>
    </div>
  );
}

export default function Signature() {
  const resource = useResource('/signature');
  return (
    <Page title="Signature" subtitle="How every email ends: your name, contact lines, banner and the required footer.">
      <Resource resource={resource} what="Loading the signature">
        {(view) => (
          <>
            {view.problem && <Note tone="danger">{view.problem}</Note>}
            {!view.sender && !view.problem && <Note tone="warn">No signature file yet: fill in the postal address and opt-out sentence, then save.</Note>}
            <Form view={view} onSaved={resource.reload} />
          </>
        )}
      </Resource>
    </Page>
  );
}
