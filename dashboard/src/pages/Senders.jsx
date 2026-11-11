import { useEffect, useState } from 'react';
import { api } from '../api';
import { Choose, Empty, ErrorBox, KeyValues, Note, Page, Resource, useResource } from '../components/common';
import { Button } from '../components/ui/Button';
import { Card, CardTitle } from '../components/ui/Card';
import { Field, Input, TextArea } from '../components/ui/Field';
import { FileUploadArea } from '../components/ui/FileUploadArea';
import { useNotify } from '../context';

const EMPTY = { config_id: '', reply_to: '', postal_address: '', opt_out_text: 'Reply to this email to opt out of further messages.', signature: '' };

function Footer({ preview, signature }) {
  if (!preview) return null;
  return (
    <div className="space-y-2">
      <div className="text-xs font-semibold uppercase text-gray-500">Plain-text ending of every email</div>
      <pre className="exact max-h-60">{preview.body_text}</pre>
      {signature && (
        <>
          <div className="text-xs font-semibold uppercase text-gray-500">Signature banner (HTML version)</div>
          <img src={`/api/signatures/${encodeURIComponent(signature)}`} alt="Signature banner" className="max-h-24 max-w-full rounded border border-gray-100" />
        </>
      )}
    </div>
  );
}

function Create({ signatures, onDone }) {
  const notify = useNotify();
  const [values, setValues] = useState(EMPTY);
  const [preview, setPreview] = useState(null);
  const [error, setError] = useState(null);
  const set = (key, value) => setValues({ ...values, [key]: value });
  useEffect(() => {
    // Live preview with the materializer's own validation; nothing is written.
    const timer = setTimeout(async () => {
      if (!values.config_id || !values.postal_address || !values.opt_out_text) {
        setPreview(null);
        return;
      }
      try {
        setPreview(await api.post('/senders/preview', { values }));
        setError(null);
      } catch (err) {
        setPreview(null);
        setError(err);
      }
    }, 400);
    return () => clearTimeout(timer);
  }, [values]);
  const save = async () => {
    try {
      const created = await api.post('/senders', { values });
      notify({ message: `Saved ${created.name}. Choose it when you preview emails.` });
      setValues(EMPTY);
      onDone();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>New sender configuration</CardTitle>
      <p className="mb-3 text-sm text-gray-600">
        The footer printed under every email, and the optional signature banner. The from address is the configured
        sender. Saving creates a new file; existing files are never changed, so emails already previewed or approved keep
        exactly what you reviewed. Emails composed with another signature must be composed again.
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        <Field label="Name" help="Letters, digits, dots, dashes; for example spring-2027.">
          <Input value={values.config_id} maxLength={64} onChange={(e) => set('config_id', e.target.value)} />
        </Field>
        <Field label="Reply-To (optional)" help="Empty: replies go to the sender address.">
          <Input value={values.reply_to} onChange={(e) => set('reply_to', e.target.value)} />
        </Field>
        <Field label="Postal address" className="md:col-span-2" help="Required in every footer.">
          <TextArea value={values.postal_address} rows={2} onChange={(e) => set('postal_address', e.target.value)} />
        </Field>
        <Field label="Opt-out sentence" className="md:col-span-2" help="Required in every footer.">
          <Input value={values.opt_out_text} onChange={(e) => set('opt_out_text', e.target.value)} />
        </Field>
        <Field label="Signature banner (optional)" className="md:col-span-2" help="Uploaded PNG files; at most 1.5 MB.">
          <Choose value={values.signature} onChange={(v) => set('signature', v)} placeholder="No banner (plain-text contacts only)"
            options={signatures.filter((s) => s.path).map((s) => ({ value: s.name, label: `${s.name} (${s.width}×${s.height})` }))} />
        </Field>
      </div>
      <ErrorBox error={error} className="mt-3" />
      <div className="mt-4"><Footer preview={preview?.preview} signature={values.signature} /></div>
      <Button className="mt-4" disabled={!preview} onClick={save}>Save as a new sender file</Button>
    </Card>
  );
}

function Signatures({ signatures, onDone }) {
  const [error, setError] = useState(null);
  const upload = async (file) => {
    setError(null);
    try {
      await api.upload(`/signatures?filename=${encodeURIComponent(file.name)}`, file, 'image/png');
      onDone();
    } catch (err) {
      setError(err);
    }
  };
  return (
    <Card>
      <CardTitle>Signature banners</CardTitle>
      <FileUploadArea accept=".png,image/png" onFile={upload}>Choose or drop a PNG banner</FileUploadArea>
      <ErrorBox error={error} className="mt-3" />
      <div className="mt-3 space-y-3">
        {!signatures.length && <Empty>No banner uploaded.</Empty>}
        {signatures.map((s) => (
          <div key={s.name} className="border-b border-gray-100 pb-2 last:border-0">
            {s.path ? <img src={`/api/signatures/${encodeURIComponent(s.name)}`} alt={`Banner ${s.name}`} className="max-h-20 max-w-full" />
              : <p className="text-xs text-red-700">{s.problem}</p>}
            <div className="mt-1 break-all text-xs text-gray-500">{s.name}{s.width ? ` · ${s.width}×${s.height}` : ''}</div>
          </div>
        ))}
      </div>
    </Card>
  );
}

export default function Senders() {
  const resource = useResource('/senders');
  return (
    <Resource resource={resource} what="Loading sender configurations">
      {({ senders, signatures, note }) => (
        <Page title="Senders" subtitle="Footer, reply address and signature banner for the emails you prepare.">
          <Note>{note} Subject template, sign-off and brand colours are part of the business identity in Settings.</Note>
          <div className="grid gap-6 xl:grid-cols-2">
            <Create signatures={signatures} onDone={resource.reload} />
            <Signatures signatures={signatures} onDone={resource.reload} />
          </div>
          <div className="grid gap-6 xl:grid-cols-2">
            {!senders.length && <Empty>No sender configuration yet.</Empty>}
            {senders.map((s) => (
              <Card key={s.name}>
                <CardTitle>{s.name}</CardTitle>
                {!s.valid && <Note tone="danger" className="mb-3">Not usable: {s.problem}</Note>}
                <KeyValues rows={[['Name', s.config_id], ['Reply-To', s.reply_to || 'sender address'], ['Images', s.image_mode],
                  ['Signature banner', s.signature || 'none']]} />
                <div className="mt-3"><Footer preview={s.preview} signature={s.signature} /></div>
              </Card>
            ))}
          </div>
        </Page>
      )}
    </Resource>
  );
}
